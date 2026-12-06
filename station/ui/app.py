# SPDX-License-Identifier: GPL-2.0-only
import collections
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path



def _head_at_load():
    """The commit of the checkout, read before this process imports the station
    modules. A sync that changes the checkout after this point leaves a
    difference to this commit, so the code watch (_code_watch_once) sees it.
    Read later, the commit could be newer than the code that was loaded."""
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return None
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def _read_install_record(path):
    """(record, missing) for var/requirements-installed. ``missing`` is True
    only when the read itself found no file: pip removes the record before it
    starts. An empty file gives ("", False). A read error, or a file that is
    not UTF-8, gives (None, False)."""
    try:
        return path.read_text().strip(), False
    except FileNotFoundError:
        return "", True
    except (OSError, ValueError):
        return None, False


def _requirements_at_load():
    """The record of the last pip install (var/requirements-installed) when this
    process starts. The packages this process imports are the ones installed by
    then. A later install changes the record, and the code watch sees it.
    None when the file exists but cannot be read: the code watch takes the
    first record it can read as the start value."""
    record, _missing = _read_install_record(
        Path(__file__).resolve().parents[2] / "var" / "requirements-installed")
    return record


_PROCESS_START = time.time()
_LOADED_HEAD = _head_at_load()
_LOADED_REQUIREMENTS = _requirements_at_load()

from flask import Flask, Response, render_template, jsonify, request  # noqa: E402
from flask_socketio import SocketIO  # noqa: E402

from station import ci_sync, rig_lock, stop_points  # noqa: E402
from station import timeouts as T  # noqa: E402
from station.config import (  # noqa: E402
    FIRMWARE_DIR, UI_HOST, UI_PORT, UI_CORS_ORIGINS, GITHUB_REPO, GITHUB_TOKEN,
    RUNNER_LABELS, UPDATE_BRANCH,
)

# Background pollers run unattended; log their failures (to journald via systemd)
# instead of swallowing them silently, so a wedged poller is diagnosable.
# Named _log to avoid colliding with the `log` emit-callback param used widely below.
_log = logging.getLogger("polykybd-ctnd")

app = Flask(__name__)
app.config["SECRET_KEY"] = "polykybd-ctnd"
socketio = SocketIO(app, cors_allowed_origins=UI_CORS_ORIGINS, async_mode="threading")

# Labels the HIL job requires (case-insensitive). GitHub adds `self-hosted`,
# `Linux`, `ARM64` automatically; `polykybd-ctnd` comes from the runner config.
REQUIRED_LABELS = {label.lower() for label in RUNNER_LABELS}

# This repo's root — the install can live anywhere (setup.sh --local), so derive
# it from __file__ rather than hardcoding /opt/polykybd-ctnd in user-facing hints.
REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTER_SCRIPT = REPO_ROOT / "scripts" / "register-runner.sh"
UPDATE_SCRIPT   = REPO_ROOT / "scripts" / "self-update.sh"
UPDATE_SERVICE  = "polykybd-update.service"   # oneshot unit that runs self-update.sh
CTND_SERVICE    = "polykybd-ctnd.service"     # this very service (restarted to apply)
# Written by station/ci_sync.py when a checkout failed twice: the files can be a
# mix of two commits. Removed by the next sync that succeeds.
CHECKOUT_BROKEN = REPO_ROOT / "var" / "checkout-broken"
# The requirements.txt blob id of the last pip install that succeeded, written
# by station/ci_sync.py and scripts/self-update.sh.
REQ_INSTALLED = REPO_ROOT / "var" / "requirements-installed"

# Written by scripts/self-update.sh when it updated the code and left the
# restart to its next run (a manual control was at work).
RESTART_PENDING = REPO_ROOT / "var" / "restart-pending"

_status         = {"value": "idle"}
_ci_state       = {"running": False, "url": None}
_runner_state   = {"status": "unknown"}            # unknown|online|busy|offline|missing|noauth
_update_state   = {"state": "unknown", "behind": None, "branch": UPDATE_BRANCH}  # unknown|current|behind|updating
_usb_state      = {"left": None,  "right": None}   # None = unknown
_bootsel_state  = {"left": False, "right": False}   # False = released (HIGH)
_run_state      = {"left": False, "right": False}   # False = released (HIGH)


def emit_log(msg: str) -> None:
    socketio.emit("log", {"msg": msg})
    _stop_point()


# ── Stop run ──────────────────────────────────────────────────────────────────
# The actions that _run_exclusive() starts (Flash, Run Tests, Measure Perf,
# Measure phase) run in this process, on one worker thread each. "Stop run"
# sets a flag. The worker thread sees it at its next log line (_stop_point(),
# called by emit_log) and gets _RunStopped there. The action's own ``finally``
# blocks then run (GPIO cleanup, HID close), and the worker of _run_exclusive()
# releases the locks.
#
# So an action stops at a log line, not in the middle of a call. A command
# that runs at that moment is waited for: a firmware load through sudo ends by
# itself, or gets SIGTERM at its time limit and is then waited for without a
# limit (station/timeouts.py), and run_bounded() keeps an exception of the log
# until the command has ended. Restore code of the tests is not cut either:
# station/stop_points.py.

class _RunStopped(BaseException):
    """The user stopped the run. Not an Exception: the ``except Exception``
    clauses of the runners (one failed test, one failed step) must not take
    it for a failure and go on."""


# what: the name of the action that runs, or None. thread: its worker thread.
# stop: the user asked for a stop. delivered: the worker got _RunStopped (it is
# raised once, so the cleanup that follows can log).
# cleanup: the action's work has ended and its cleanup runs (_stop_disarm()).
_run_ctl = {"what": None, "thread": None, "stop": False, "delivered": False,
            "cleanup": False}
_run_ctl_lock = threading.Lock()


def _stop_point() -> None:
    """Raise _RunStopped in the worker thread of the action when a stop was
    requested. Other threads (the firmware console reader, socket handlers)
    log through emit_log too and are not touched."""
    if not _run_ctl["stop"] or _run_ctl["delivered"]:
        return
    if _run_ctl["thread"] != threading.get_ident():
        return
    # Restore code of a test (station/stop_points.py): the request stays set
    # and is delivered at the first log line after that code.
    if stop_points.is_held():
        return
    with _run_ctl_lock:
        if not _run_ctl["stop"] or _run_ctl["delivered"]:
            return
        _run_ctl["delivered"] = True
    raise _RunStopped()


def _stop_disarm() -> None:
    """Called by an action when its work has ended and only its cleanup is
    left: a stop that comes now must not cut the cleanup."""
    with _run_ctl_lock:
        if _run_ctl["thread"] == threading.get_ident() and not _run_ctl["delivered"]:
            _run_ctl["stop"] = False
            _run_ctl["thread"] = None
            _run_ctl["cleanup"] = True


def set_status(s: str) -> None:
    _status["value"] = s
    socketio.emit("status", {"value": s})


# ── GitHub API helper ─────────────────────────────────────────────────────────

def _gh_api(path: str, timeout: int = 10, method: str = "GET"):
    """Call https://api.github.com{path}. Returns (status_code|None, parsed_json|None).

    Never raises: on a transport error returns (None, None); on an HTTP error
    returns (code, None) so callers can distinguish 401/403/404 from a dead network.
    A success with an empty body (a 202 from a cancel) returns (code, {}).
    """
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=b"" if method != "GET" else None,
        method=method,
        headers={
            "User-Agent": "polykybd-ctnd/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    if GITHUB_TOKEN:
        req.add_header("Authorization", f"Bearer {GITHUB_TOKEN}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        _GH_LAST_ERROR.message = _gh_error_message(exc)
        return exc.code, None
    except Exception:
        return None, None


_GH_LAST_ERROR = threading.local()   # .message: GitHub's text for this thread's last HTTP error


def _gh_error_message(exc) -> str:
    """GitHub's own "message" from an error response, or "" when there is none."""
    try:
        return str(json.loads(exc.read() or b"{}").get("message") or "")[:200]
    except Exception:
        return ""


# ── CI status poller ──────────────────────────────────────────────────────────

def _ci_poll_once():
    # A stale run (all its jobs ended, the run never did) kept the badge on
    # "running" from 2026-08-09 to 2026-11-26. Page on until a live run shows
    # up or the runs end, so stale runs on page 1 cannot hide a live one.
    live, page = None, 1
    while live is None:
        _, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs"
                          f"?status=in_progress&per_page=100&page={page}")
        if data is None:
            return
        runs = data.get("workflow_runs", [])
        live = next((r for r in runs if not _is_stale(r)), None)
        if live is None and len(runs) < 100:
            break
        page += 1
    running = live is not None
    run_url = live.get("html_url") if live else None
    _ci_state.update({"running": running, "url": run_url})
    socketio.emit("ci_status", dict(_ci_state))


def _ci_poll_loop():
    import time
    while True:
        try:
            _ci_poll_once()
        except Exception:
            _log.warning("CI poll failed", exc_info=True)
        time.sleep(60)


# ── Self-hosted runner status poller ──────────────────────────────────────────

def _runner_status() -> str:
    """Summarise self-hosted runner availability for the header badge.

    Returns one of: online (a matching runner is online & idle), busy (matching
    runner online but running a job), offline (matching runner registered but
    offline), missing (no runner advertises all REQUIRED_LABELS), noauth (token
    can't read runner status), unknown (couldn't reach the API).
    """
    code, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runners")
    if code in (401, 403, 404):
        return "noauth"
    if data is None:
        return "unknown"
    matching = [
        r for r in data.get("runners", [])
        if REQUIRED_LABELS <= {l["name"].lower() for l in r.get("labels", [])}
    ]
    if not matching:
        return "missing"
    if any(r.get("status") == "online" and not r.get("busy") for r in matching):
        return "online"
    if any(r.get("status") == "online" and r.get("busy") for r in matching):
        return "busy"
    return "offline"


def _ci_job_on_rig(proc: str = "/proc") -> bool:
    """True while the self-hosted runner runs a job on this Pi.

    The runner starts a Runner.Worker process for each job and ends it with the
    job, so this answers at once; GitHub's busy flag (polled) is the fallback.
    The UI's rig lock does not cover the CI runner, which is a separate process:
    a "Measure phase now" during a HIL job (2026-11-26) left a staging session
    open that failed two CI tests, and took the camera from the CI phase check."""
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                if b"Runner.Worker" in f.read():
                    return True
        except OSError:
            continue
    return _runner_state.get("status") == "busy"


def _runner_poll_once():
    _runner_state["status"] = _runner_status()
    socketio.emit("runner_status", dict(_runner_state))


def _runner_poll_loop():
    import time
    while True:
        try:
            _runner_poll_once()
        except Exception:
            _log.warning("runner poll failed", exc_info=True)
        time.sleep(30)


if GITHUB_REPO:
    threading.Thread(target=_ci_poll_loop, daemon=True).start()
    threading.Thread(target=_runner_poll_loop, daemon=True).start()


# ── Self-update status poller ───────────────────────────────────────────────
# Shows an UPDATE header badge: current / N-behind / updating. The badge is
# informational + a manual trigger; the *automatic* apply is done out-of-process
# by polykybd-update.timer → self-update.sh (so it survives the app restart and
# defers while the rig is busy). This poller just fetches the tracked branch and
# counts how far behind the checkout is.

def _git(*args, timeout=T.GIT_LOCAL_TIMEOUT_S):
    """Run git in the repo root. Returns stdout (stripped) or None on any error,
    a timeout included."""
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return out.stdout.strip() if out.returncode == 0 else None
    except subprocess.TimeoutExpired:
        _log.warning("git %s: no answer within %s s", args[0] if args else "", timeout)
        return None
    except Exception:
        return None


def _git_rc(*args, timeout=T.GIT_LOCAL_TIMEOUT_S):
    """Exit code of git in the repo root, or None on a timeout or when git
    could not start."""
    try:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True, text=True, timeout=timeout,
        ).returncode
    except subprocess.TimeoutExpired:
        _log.warning("git %s: no answer within %s s", args[0] if args else "", timeout)
        return None
    except Exception:
        return None


def _update_status() -> dict:
    """Fetch the tracked branch and report how far HEAD is behind it.

    Returns {state, behind, branch}: 'current' (0 behind), 'behind' (N>0),
    or 'unknown' (not a git checkout / fetch failed / detached) — mirroring the
    other badges' graceful-degradation style.
    """
    # Fetch is best-effort; if it fails we still report against the last-known ref.
    _git("fetch", "--quiet", "origin", UPDATE_BRANCH, timeout=T.GIT_FETCH_TIMEOUT_S)
    behind = _git("rev-list", "--count", f"HEAD..origin/{UPDATE_BRANCH}")
    if behind is None or not behind.isdigit():
        return {"state": "unknown", "behind": None, "branch": UPDATE_BRANCH}
    n = int(behind)
    return {"state": "current" if n == 0 else "behind", "behind": n, "branch": UPDATE_BRANCH}


# How long the 'updating' state is trusted without asking systemd: the time the
# queued start needs until the unit shows as activating.
UPDATING_GRACE_S = 30


def _update_unit_running() -> bool:
    """True while polykybd-update.service (the oneshot updater) runs."""
    try:
        out = subprocess.run(["systemctl", "is-active", UPDATE_SERVICE],
                             capture_output=True, text=True,
                             timeout=T.SYSTEMCTL_QUERY_TIMEOUT_S).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out in ("activating", "active", "reloading", "deactivating")


def _update_in_progress() -> bool:
    """True while an update that the Update button started still runs.

    The button sets the state to 'updating'. The updater ends this process when
    it restarts the service. It can also end without a restart (it deferred, or
    the checkout was up to date); then the state must not stay 'updating',
    because the badge would show it without end and the code watch would never
    restart."""
    if _update_state.get("state") != "updating":
        return False
    since = _update_state.get("since")
    if since is not None and time.monotonic() - since < UPDATING_GRACE_S:
        return True
    return _update_unit_running()


def _update_refresh():
    """Read the update status and send it, whatever the state was."""
    _update_state.pop("since", None)
    _update_state.update(_update_status())
    socketio.emit("update_status", dict(_update_state))


def _update_poll_once():
    # Don't clobber a transient 'updating' state we set when the button is pressed.
    if _update_in_progress():
        return
    _update_state.pop("since", None)
    _update_state.update(_update_status())
    socketio.emit("update_status", dict(_update_state))


def _update_poll_loop():
    import time
    while True:
        try:
            _update_poll_once()
        except Exception:
            _log.warning("update poll failed", exc_info=True)
        time.sleep(120)


# Only run the poller on a real git checkout (skip e.g. a tarball install).
if (REPO_ROOT / ".git").exists():
    threading.Thread(target=_update_poll_loop, daemon=True).start()


# ── On-demand runner diagnostics ──────────────────────────────────────────────
# Streams a full troubleshooting report to the log panel: local runner service /
# process, GitHub-side registration + labels, queued jobs (and the labels they
# request), connectivity, then a plain-language verdict. Triggered by the RUNNER
# badge or the "Diagnose Runner" button.

def _runner_dir(unit=None):
    """Best-effort location of the actions-runner install (for the .runner check).
    Prefers the systemd unit's WorkingDirectory (most reliable, no sudo); falls
    back to common paths. Returns a Path or None."""
    candidates = []
    env_dir = os.environ.get("CTND_RUNNER_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    if unit and shutil.which("systemctl"):
        try:
            wd = subprocess.run(
                ["systemctl", "show", "-p", "WorkingDirectory", "--value", unit],
                capture_output=True, text=True,
                timeout=T.SYSTEMCTL_QUERY_TIMEOUT_S).stdout.strip()
            if wd:
                candidates.append(Path(wd))
        except Exception:
            pass
    home = Path.home()
    candidates += [home / "actions-runner", home / "polykybd-ctnd" / "actions-runner",
                   REPO_ROOT / "actions-runner",
                   Path("/opt/actions-runner"), Path("/opt/polykybd-ctnd/actions-runner"),
                   Path("/home/pi/actions-runner")]
    for c in candidates:
        try:
            if (c / "config.sh").exists():
                return c
        except Exception:
            pass
    return None


def _diag_local_runner(log) -> dict:
    """Report the local runner systemd service + process. Returns
    {"systemctl": bool, "unit": str|None, "active": bool, "process_running": bool,
     "configured": bool|None, "runner_dir": str|None, "active_secs": float|None}
    so the verdict can tell "just stopped" (start it) from "Not configured" (must
    re-register), quote the real install path, and avoid crying "offline!" about a
    runner that only started seconds ago. configured=None means unknown."""
    info = {"systemctl": bool(shutil.which("systemctl")),
            "unit": None, "active": False, "process_running": False,
            "configured": None, "runner_dir": None, "active_secs": None}
    if info["systemctl"]:
        try:
            out = subprocess.run(
                ["systemctl", "list-units", "--all", "--no-legend", "--plain",
                 "--type=service", "actions.runner.*"],
                capture_output=True, text=True,
                timeout=T.SYSTEMCTL_QUERY_TIMEOUT_S).stdout
            units = [ln.split() for ln in out.splitlines() if ln.strip()]
            if units:
                for parts in units:
                    name   = parts[0]
                    active = parts[2] if len(parts) > 2 else "?"
                    sub    = parts[3] if len(parts) > 3 else "?"
                    mark   = "✓" if sub == "running" else "✗"
                    log(f"    [{mark}] {name}  {active}/{sub}")
                    info["unit"] = info["unit"] or name
                    if sub == "running":
                        info["active"] = True
            else:
                log("    [✗] no actions.runner.*.service installed (run svc.sh install)")
        except Exception as exc:
            log(f"    [?] systemctl: {exc}")

    # How long has the unit been active? A runner that just started hasn't had
    # time to connect to the Actions broker, so GitHub legitimately still shows
    # it offline for ~15-60s — don't misdiagnose that as a network block.
    if info["active"] and info["unit"]:
        try:
            ts = subprocess.run(
                ["systemctl", "show", "-p", "ActiveEnterTimestampMonotonic",
                 "--value", info["unit"]],
                capture_output=True, text=True,
                timeout=T.SYSTEMCTL_QUERY_TIMEOUT_S).stdout.strip()
            mono = int(ts) / 1_000_000  # microseconds → seconds since boot
            with open("/proc/uptime") as f:
                uptime = float(f.read().split()[0])
            if mono > 0:
                info["active_secs"] = max(0.0, uptime - mono)
        except Exception:
            pass

    rdir = _runner_dir(info["unit"])
    if rdir is not None:
        info["runner_dir"] = str(rdir)
        info["configured"] = (rdir / ".runner").exists()
        if info["configured"]:
            log(f"    [✓] runner configured ({rdir}/.runner present)")
        else:
            log(f"    [✗] runner NOT configured — {rdir}/.runner missing "
                f"(→ Re-register, not Restart)")

    try:
        proc = subprocess.run(["pgrep", "-af", "Runner.Listener"],
                              capture_output=True, text=True,
                              timeout=T.PROCESS_LIST_TIMEOUT_S)
        if proc.returncode == 0 and proc.stdout.strip():
            log(f"    [✓] Runner.Listener running (pid {proc.stdout.split()[0]})")
            info["process_running"] = True
        else:
            log("    [✗] Runner.Listener process not running")
    except Exception as exc:
        log(f"    [?] pgrep: {exc}")
    return info


def _diag_github_runners(log) -> dict:
    """Report GitHub-side runner registration + labels. Returns
    {"runners": <raw list or None>, "have_match": bool}; runners=None means the
    query failed (auth/network)."""
    code, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runners")
    if code == 401:
        log("    [✗] 401 Unauthorized — github.token missing or invalid")
        return {"runners": None, "have_match": False}
    if code == 403:
        log("    [✗] 403 Forbidden — token needs repo-admin (administration:read) scope")
        return {"runners": None, "have_match": False}
    if code == 404:
        log("    [✗] 404 — repo not found, or token lacks Administration access")
        return {"runners": None, "have_match": False}
    if data is None:
        log(f"    [?] could not query runners (status {code})")
        return {"runners": None, "have_match": False}

    runners = data.get("runners", [])
    if not runners:
        log("    [✗] NO self-hosted runners registered on this repo")
        log("        → on the Pi: scripts/register-runner.sh --token <TOKEN>")
        return {"runners": [], "have_match": False}

    have_match = False
    for r in runners:
        labels  = {l["name"].lower() for l in r.get("labels", [])}
        online  = r.get("status") == "online"
        busy    = bool(r.get("busy"))
        missing = REQUIRED_LABELS - labels
        state   = ("online·busy" if busy else "online") if online else "OFFLINE"
        mark    = "✓" if (online and not missing) else "✗"
        names   = ", ".join(sorted(l["name"] for l in r.get("labels", [])))
        log(f"    [{mark}] {r.get('name')}  {state}")
        log(f"        labels: {names}")
        if missing:
            log(f"        ✗ missing required label(s): {', '.join(sorted(missing))}")
        if online and not missing:
            have_match = True
    return {"runners": runners, "have_match": have_match}


def _diag_queued(log) -> bool:
    """List queued workflow runs and the labels each waiting job requests.
    Returns True if anything is queued, so the verdict can stay quiet when the
    queue is empty (a healthy, idle station)."""
    code, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs?status=queued&per_page=100")
    if data is None:
        log(f"    [?] could not query queued runs (status {code})")
        return False
    runs = _visible(data.get("workflow_runs", []), 5)
    if not runs:
        log("    none queued")
        return False
    for run in runs:
        log(f"    #{run.get('run_number')} '{run.get('name')}'  "
            f"{run.get('event')} on {run.get('head_branch')}")
        _, jdata = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs/{run.get('id')}/jobs")
        for job in (jdata or {}).get("jobs", []):
            if job.get("status") in ("queued", "waiting"):
                labels = job.get("labels", [])
                log(f"        ⏳ job '{job.get('name')}' wants [{', '.join(labels)}]")
    return True


def _diag_network(log) -> None:
    code, _ = _gh_api("/rate_limit", timeout=8)
    if code == 200:
        log("    [✓] api.github.com reachable, token valid")
    elif code == 401:
        log("    [✗] api.github.com reachable but token INVALID (401)")
    elif code is None:
        log("    [✗] cannot reach api.github.com (network / DNS / proxy?)")
    else:
        log(f"    [?] api.github.com returned {code}")


def _diag_verdict(facts) -> list:
    """Turn the collected facts into a short, plain-language likely-cause list."""
    out = []
    local = facts.get("local") or {}

    ssh_hint = f"cd {REPO_ROOT} && ./scripts/register-runner.sh"

    # Local runner state is the most common and most actionable cause — lead with it.
    if local.get("unit") and not local.get("active") and local.get("configured") is False:
        # Service installed but no .runner identity → start/restart can't help.
        out.append("Root cause (local): the runner is installed but NOT configured —")
        out.append("it has no registration, so starting the service just exits with")
        out.append("'Not configured'. You must RE-REGISTER (not Restart):")
        out.append("  • touchscreen: Runner ↻ Re-register, or")
        out.append(f"  • SSH:  {ssh_hint}")
        out.append("    (needs a PAT in config.yaml, or pass --token <TOKEN>)")
    elif local.get("unit") and not local.get("active"):
        out.append("Root cause (local): the runner service is installed but NOT running —")
        out.append("nothing on this Pi will ever pick up the job. Start it:")
        out.append(f"  sudo systemctl start {local['unit']}")
        out.append("  (or: touchscreen Runner ⟳ Restart)")
        out.append(f"  why it stopped:  sudo journalctl -u {local['unit']} -n 50 --no-pager")
    elif local.get("systemctl") and not local.get("unit") and not local.get("process_running"):
        out.append("Root cause (local): no runner service is installed on this Pi.")
        out.append("  install/register:  scripts/register-runner.sh --token <TOKEN>")

    if not facts["repo"]:
        out.append("github.repo not set in config.yaml — GitHub-side checks skipped.")
    if not facts["token"]:
        out.append("github.token not set — runner status needs a PAT with repo-admin")
        out.append("(administration:read) scope.")

    gh = facts.get("gh") or {}
    runners = gh.get("runners")
    if runners is None:
        if local.get("process_running"):
            out.append("Runner.Listener is up locally but GitHub status couldn't be read.")
            out.append("Fix the token scope above to confirm it's registered and online.")
        return out
    if not runners:
        out.append("Root cause: no runner registered. On the Pi run:")
        out.append("  scripts/register-runner.sh --token <TOKEN>")
        return out

    def has_labels(r):
        return REQUIRED_LABELS <= {l["name"].lower() for l in r.get("labels", [])}

    if gh.get("have_match"):
        # facts["queued"] is True/False from _diag_queued; None if not checked.
        nothing_queued = facts.get("queued") is False
        if all((not has_labels(r)) or r.get("status") != "online" or r.get("busy")
               for r in runners):
            out.append("A matching runner exists but is BUSY — it will pick up the job")
            out.append("as soon as the current one finishes.")
        elif nothing_queued:
            out.append("All good: a matching runner is online & idle and nothing is")
            out.append("queued. The station is ready to pick up the next HIL job.")
        else:
            out.append("A matching online runner exists, so if the job still waits it is")
            out.append("most likely one of:")
            out.append(" • PR is from a fork — Actions needs manual approval; open the")
            out.append("   run on GitHub and click 'Approve and run'.")
            out.append(" • a label typo: compare the job's requested labels above with")
            out.append("   the runner's labels.")
        return out

    if all(not has_labels(r) for r in runners):
        out.append("Root cause: LABEL MISMATCH. The job needs "
                   f"[{', '.join(sorted(REQUIRED_LABELS))}]")
        out.append("but no registered runner advertises all of them. Add the label in")
        out.append("GitHub (Settings → Actions → Runners → ⚙) or re-run")
        out.append("scripts/register-runner.sh (it sets --labels polykybd-ctnd).")
    else:
        rdir = local.get("runner_dir") or "~/actions-runner"
        out.append("Root cause: the matching runner is registered but OFFLINE.")
        if local.get("configured") is False:
            # GitHub still lists a stale registration, but the Pi lost its
            # credentials → start/restart can't reconnect it. Must re-register.
            out.append("GitHub still lists this runner, but the Pi has no local")
            out.append("registration (.runner missing) — a stale split-brain. Starting")
            out.append("the service won't reconnect it. RE-REGISTER to replace it:")
            out.append("  • touchscreen: Runner ↻ Re-register, or")
            out.append(f"  • SSH:  {ssh_hint}")
        elif local.get("process_running"):
            secs = local.get("active_secs")
            if secs is not None and secs < 60:
                out.append(f"The runner only started {int(secs)}s ago and is still")
                out.append("connecting to GitHub's Actions broker — this is normal. Wait")
                out.append("~30s and re-run Diagnose; it should flip to online (queued")
                out.append("jobs are then picked up automatically).")
            else:
                out.append("It runs locally but GitHub sees it offline → outbound HTTPS to")
                out.append("*.actions.githubusercontent.com may be blocked, or it is a duplicate")
                out.append(f"registration. Check {rdir}/_diag/ logs.")
        else:
            out.append("Start it on the Pi (touchscreen Runner ⟳ Restart, or")
            out.append(f"cd {rdir} && sudo ./svc.sh start). If it then exits with")
            out.append("'Not configured', RE-REGISTER instead (↻ Re-register).")
    return out


def _run_diagnostics():
    log = emit_log
    log("")
    log("════════ RUNNER DIAGNOSTICS ════════")
    log(f"• required labels : {', '.join(sorted(REQUIRED_LABELS))}")
    log(f"• target repo     : {GITHUB_REPO or '(not set)'}")

    facts = {"repo": bool(GITHUB_REPO), "token": bool(GITHUB_TOKEN)}

    log("• local runner")
    facts["local"] = _diag_local_runner(log)

    if GITHUB_REPO:
        log("• github registration")
        facts["gh"] = _diag_github_runners(log)
        log("• queued jobs")
        facts["queued"] = _diag_queued(log)
        log("• connectivity")
        _diag_network(log)

    log("• verdict")
    verdict = _diag_verdict(facts)
    if not verdict:
        log("    no obvious problem detected from the station's side.")
    for line in verdict:
        log(f"    {line}")
    log("═════════════════════════")
    log("")

    try:
        _runner_poll_once()
    except Exception:
        pass


def _query_usb_state_at_startup():
    try:
        from station.flash import FlashController
        fc = FlashController()
        try:
            for side in ("left", "right"):
                state = fc.query_usb_state(side)
                if state is not None:
                    _usb_state[side] = state
        finally:
            fc.cleanup()
        socketio.emit("usb_state", dict(_usb_state))
    except Exception:
        # Expected on a dev machine without GPIO / uhubctl; debug-level only.
        _log.debug("startup USB-state query unavailable", exc_info=True)


threading.Thread(target=_query_usb_state_at_startup, daemon=True).start()


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/status")
def status():
    """Current station status as JSON. Polled by scripts/self-update.sh so the
    updater can defer a pull+restart while the rig is mid flash/test (any value
    other than 'idle'/'error' means busy). ``manual_action`` is true while a
    manual control (USB power, BOOTSEL, reset, handedness) works on the
    hardware: these set no status, and one that runs at once takes no lock.
    The updater defers for them too. It is also true while a click on such a control waits in
    the queue (``queued_controls``, in the order they will run)."""
    return jsonify({"status": _status["value"],
                    "manual_action": bool(_manual_action_running()),
                    "queued_controls": _queued_controls(),
                    "queued_keys": _queued_keys()})


CI_FINISHED_SHOWN = 5   # finished runs kept in the Runner tab to look back at


def _ci_job(run: dict) -> dict:
    """The fields the Runner tab shows. created_at is when the run came in,
    run_started_at when it started, updated_at when a finished run ended."""
    return {
        "id":             run.get("id"),
        "name":           run.get("name"),
        "run_number":     run.get("run_number"),
        "status":         run.get("status"),
        "conclusion":     run.get("conclusion"),
        "head_branch":    run.get("head_branch"),
        # What the run tests: the PR title, or the commit's first line.
        "title":          run.get("display_title"),
        "head_sha":       (run.get("head_sha") or "")[:7],
        "pr":             next((p.get("number") for p in run.get("pull_requests") or []
                                if isinstance(p, dict)), None),
        "event":          run.get("event"),
        "html_url":       run.get("html_url"),
        "created_at":     run.get("created_at"),
        "run_started_at": run.get("run_started_at"),
        "updated_at":     run.get("updated_at"),
        "run_attempt":    run.get("run_attempt"),
    }


# A run GitHub will never finish, judged this long after its last change:
#  - "queued" with no jobs: GitHub creates a run's jobs within seconds. Nine
#    such runs from 6 and 11 Nov 2026 stayed queued for weeks.
#  - "in_progress" with every job completed: #57230 (Automatic Approve) ran
#    its one job on 2026-08-09 and still read "in progress" in November.
# Agreed with the maintainer 2026-11-26.
STALE_RUN_MIN_AGE_S = 3600
_STALE_VERDICT: dict = {}   # _stale_key(run) -> verdict for that exact run state

# A stale run created this long ago is left out of the Runner tab, the Diagnose
# queue listing and Cancel stale runs. The runs of 6 and 11 Nov 2026 refused
# cancel, force-cancel and delete, and GitHub Support closed the ticket without
# help (2026-11-26). Agreed with the maintainer 2026-11-27.
HIDE_STALE_AFTER_S = 14 * 24 * 3600


def _gh_time(value) -> float | None:
    """A GitHub timestamp ('2026-11-11T20:55:18Z') as epoch seconds, or None."""
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _stale_key(run: dict) -> tuple:
    """The run state a verdict holds for. A re-run keeps the run id but changes
    run_attempt, status and updated_at, so it is judged again."""
    return (run.get("id"), run.get("run_attempt"), run.get("status"), run.get("updated_at"))


def _is_stale(run: dict, now: float | None = None) -> bool:
    """True for a run GitHub will never finish (see STALE_RUN_MIN_AGE_S): a
    queued run with no jobs, or a run in progress whose jobs have all
    completed, unchanged for STALE_RUN_MIN_AGE_S.

    A True verdict, and False for a queued run with jobs, is cached for the
    run's exact state (_stale_key); a change of attempt, status or updated_at
    asks again. False for a running run is not cached, since its jobs end
    without the run changing. A failed jobs query gives False and is not cached.
    A run with more than 100 jobs (one page) is never stale; the rig's
    workflows have far fewer."""
    status = run.get("status")
    if status not in ("queued", "in_progress"):
        return False
    run_id, key = run.get("id"), _stale_key(run)
    if key in _STALE_VERDICT:
        return _STALE_VERDICT[key]
    changed = _gh_time(run.get("updated_at") or run.get("created_at"))
    now = time.time() if now is None else now
    if changed is None or now - changed < STALE_RUN_MIN_AGE_S:
        return False
    _, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs/{run_id}/jobs?per_page=100")
    if data is None:
        return False
    jobs = data.get("jobs", [])
    if status == "queued":
        verdict = data.get("total_count", 0) == 0
        _STALE_VERDICT[key] = verdict
        return verdict
    verdict = bool(jobs) and data.get("total_count", 0) == len(jobs) and all(
        j.get("status") == "completed" for j in jobs)
    if verdict:
        _STALE_VERDICT[key] = True
    return verdict


def _visible(runs: list, count: int, now: float | None = None) -> list:
    """The first ``count`` runs that are not hidden (_is_hidden), in order. Stops
    there, so later runs cost no jobs request."""
    out = []
    for run in runs:
        if len(out) >= count:
            break
        if not _is_hidden(run, now):
            out.append(run)
    return out


def _is_hidden(run: dict, now: float | None = None) -> bool:
    """True for a stale run created more than HIDE_STALE_AFTER_S ago."""
    created = _gh_time(run.get("created_at"))
    now = time.time() if now is None else now
    return (created is not None and now - created >= HIDE_STALE_AFTER_S
            and _is_stale(run, now))


# The rig jobs of qmk-test.yml by name prefix, as short tags for the Runner tab.
# Only "HIL test" stages a .bin, so only it runs the camera's RGB phase check.
RIG_JOB_TAGS = (
    ("HIL test", ("HIL suite", "cam")),
    ("Firmware apply", ("fw apply",)),
    ("Performance", ("perf",)),
    ("First-run tutorial", ("tutorial",)),
    ("Debug probe", ("probe",)),
    ("DOOM", ("DOOM",)),
)
_RIG_JOBS_CACHE: dict = {}   # (id, run_attempt, updated_at) -> tags, finished runs only


def _rig_jobs(run: dict) -> list[dict]:
    """The run's jobs on the rig (self-hosted), skipped ones left out, as
    [{"tag", "status", "conclusion"}]. Cached only for a finished run, keyed
    by its exact state: a running run's jobs change without its updated_at
    changing. A failed query gives [] and is not cached."""
    key = (run.get("id"), run.get("run_attempt"), run.get("updated_at"))
    cached = _RIG_JOBS_CACHE.get(key)   # get: another request may prune meanwhile
    if cached is not None:
        return cached
    _, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs/{run.get('id')}/jobs?per_page=100")
    if data is None:
        return []
    tags = []
    for job in data.get("jobs", []):
        if "self-hosted" not in (job.get("labels") or []) or job.get("conclusion") == "skipped":
            continue
        name = job.get("name") or ""
        labels = next((t for prefix, t in RIG_JOB_TAGS if name.startswith(prefix)), (name,))
        for tag in labels:
            tags.append({"tag": tag, "status": job.get("status"),
                         "conclusion": job.get("conclusion")})
    if run.get("status") == "completed":
        _RIG_JOBS_CACHE[key] = tags
    return tags


@app.route("/ci-jobs")
def list_ci_jobs():
    """Queued and running workflow runs, then the last CI_FINISHED_SHOWN finished ones.
    A queued run that will never start has "stale": true."""
    if not GITHUB_REPO:
        return jsonify([])
    jobs, now = [], time.time()
    for status, count in (("queued", 10), ("in_progress", 10), ("completed", CI_FINISHED_SHOWN)):
        # Hidden runs (_is_hidden) take places on the page, so ask for more.
        ask = count if status == "completed" else 100
        code, data = _gh_api(f"/repos/{GITHUB_REPO}/actions/runs?status={status}&per_page={ask}")
        if data is None:
            return jsonify({"error": "GitHub API failure", "status": code}), 502
        runs = data.get("workflow_runs", [])
        if status != "completed":
            runs = _visible(runs, count, now)
        for run in runs:
            job = _ci_job(run)
            job["stale"] = _is_stale(run)
            job["rig"] = [] if job["stale"] else _rig_jobs(run)
            jobs.append(job)
    # Keep only the cache entries of the runs listed now.
    shown = {(j["id"], j.get("run_attempt"), j.get("updated_at")) for j in jobs}
    for k in list(_RIG_JOBS_CACHE):
        if k not in shown:
            _RIG_JOBS_CACHE.pop(k, None)   # another request may have removed it
    return jsonify(jobs)


_CANCEL_LOCK = threading.Lock()


def _cancel_run(run_id) -> str:
    """End one stale run: cancel it, force-cancel it on a 409, and delete it
    when GitHub refuses both with 409. On 2026-11-26 GitHub answered 409 to
    cancel and force-cancel for all nine stale runs (no jobs, or every job
    done). Deleting removes the run and its logs; a stale run has none worth
    keeping. Returns a short outcome with each step's status code."""
    base = f"/repos/{GITHUB_REPO}/actions/runs/{run_id}"
    steps = []
    for what, path, method, ok in (("cancel", "/cancel", "POST", 202),
                                   ("force-cancel", "/force-cancel", "POST", 202),
                                   ("delete", "", "DELETE", 204)):
        if method == "DELETE":
            # The run may have finished since it was listed; a finished run's
            # logs are worth keeping. Delete only what is still stale now.
            _, cur = _gh_api(base)
            if cur is None or not _is_stale(cur):
                state = cur.get("status") if cur else "unknown"
                return f"not deleted ({', '.join(steps)}; the run is {state} and not stale now)"
        _GH_LAST_ERROR.message = ""
        code, _ = _gh_api(base + path, method=method)
        steps.append(f"{what} {code if code is not None else 'no answer'}")
        if code == ok:
            return ("cancelled" if method == "POST" else "deleted") + f" ({', '.join(steps)})"
        if code != 409:
            break
    # GitHub's own reason for the last refusal. A 403 is not always the token:
    # the cancel calls need the same permission, and a 409 from them shows it.
    why = getattr(_GH_LAST_ERROR, "message", "")
    # Only a refusal of the first call points at the token.
    hint = (" — check that the token has Actions: Read and write"
            if len(steps) == 1 and code in (401, 403, 404) else "")
    return f"refused ({', '.join(steps)})" + (f": GitHub says \"{why}\"" if why else "") + hint


@socketio.on("cancel_stale_runs")
def on_cancel_stale_runs(_data=None):
    """Cancel every run GitHub will never finish (see _is_stale).

    Lists the queued and running runs again instead of trusting the UI's copy,
    so only runs that are stale now are touched. Does not use the rig lock: it changes
    GitHub only, not the rig."""
    if not GITHUB_REPO:
        emit_log("[ui] no github.repo set in config.yaml")
        return
    if not _CANCEL_LOCK.acquire(blocking=False):
        emit_log("[ui] already cancelling stale runs")
        return

    def _do():
        try:
            now, stale = time.time(), []
            for status in ("queued", "in_progress"):
                code, data = _gh_api(
                    f"/repos/{GITHUB_REPO}/actions/runs?status={status}&per_page=100")
                if data is None:
                    emit_log(f"[ui] could not list {status} runs (status {code})")
                    return
                stale += [r for r in data.get("workflow_runs", [])
                          if _is_stale(r, now) and not _is_hidden(r, now)]
            if not stale:
                emit_log("[ui] no stale runs to cancel")
                return
            emit_log(f"[ui] ending {len(stale)} stale run(s) (cancel, else delete)…")
            done = 0
            for run in stale:
                outcome = _cancel_run(run.get("id"))
                done += outcome.startswith(("cancelled", "deleted"))
                emit_log(f"  #{run.get('run_number')} {run.get('name')} "
                         f"({run.get('head_branch')}, {run.get('created_at')}): {outcome}")
                if "check that the token" in outcome:
                    break   # the same token fails for every run
            emit_log(f"[ui] stale runs ended: {done} of {len(stale)}")
        finally:
            _CANCEL_LOCK.release()
            socketio.emit("ci_jobs_changed")

    threading.Thread(target=_do, daemon=True).start()


@app.route("/firmware")
def list_firmware():
    base = Path(FIRMWARE_DIR)
    if not base.exists():
        return jsonify([])
    files = sorted(p.name for p in base.iterdir() if p.suffix.lower() in (".uf2", ".bin"))
    return jsonify(files)


@app.route("/firmware/bins")
def list_firmware_bins():
    """The .bin images for "Measure phase now", newest first, each with the
    firmware version compiled into it, plus the version the keyboard runs.

    The running version is asked over HID only while neither the UI nor the CI
    runner uses the rig, so the query cannot interleave with a test. Then
    "running" is null and "running_note" says why.
    """
    from datetime import datetime, timezone
    from station.fw_update import caps_from_image, running_version
    base = Path(FIRMWARE_DIR)
    bins = []
    if base.exists():
        for p in base.iterdir():
            if p.suffix.lower() != ".bin" or not p.is_file():
                continue
            try:
                st = p.stat()
                caps = caps_from_image(p.read_bytes())
            except OSError:
                continue
            bins.append({"name": p.name, "size": st.st_size, "_mtime": st.st_mtime,
                         "mtime": datetime.fromtimestamp(st.st_mtime, timezone.utc)
                                          .isoformat(timespec="seconds"),
                         "fw": caps["fw"] if caps else None,
                         "board": caps["board"] if caps else None})
    # Sort on the exact st_mtime; the ISO string is rounded to whole seconds.
    bins.sort(key=lambda b: b.pop("_mtime"), reverse=True)

    running, note = None, ""
    if _status["value"] not in ("idle", "error"):
        note = f"rig busy ({_status['value']})"
    elif _ci_job_on_rig():
        note = "a CI job is running on the rig"
    elif not _RIG_LOCK.acquire(blocking=False):
        note = "rig busy"
    else:
        rig_fd = None
        try:
            rig_fd = _try_rig_lock()
            if rig_fd is None:
                note = "a CI job is running on the rig"
            else:
                v = running_version()
                running = v["version"] if v else None
                note = "" if v else "keyboard did not answer FW_UP_GET_VERSION"
        except Exception as exc:
            note = f"version query failed: {exc}"
        finally:
            rig_lock.release(rig_fd)
            _RIG_LOCK.release()
    return jsonify({"bins": bins, "running": running, "running_note": note})


@app.route("/camera/info")
def camera_info():
    """Camera availability and the orientation settings the camera view draws."""
    from station import camera
    ok, why = camera.availability()
    st = camera.SETTINGS
    return jsonify({"available": ok, "detail": why, "rotation": st.rotation,
                    "hflip": st.hflip, "vflip": st.vflip, "split_x": st.split_x,
                    "master_on_left": st.master_on_left, "roi": st.roi,
                    "quads": ({k: [list(p) for p in q] for k, q in zip(camera.QUAD_SIDES, st.quads)}
                              if st.quads else None),
                    "boards": camera.BOARDS,
                    "lens_k": st.lens_k, "lens_k_max": camera.LENS_K_MAX,
                    "sensor_aspect": camera.SENSOR_ASPECT,
                    "view_override": bool(camera.load_view_override())})


@app.route("/camera/last")
def camera_last():
    """The last RGB phase measurement (CI run or "Measure phase now"), with traces."""
    from station import camera
    data = camera.load_last()
    return jsonify(data or {})


@app.route("/camera/history")
def camera_history():
    """The last phase measurements (newest first) with firmware version and source."""
    from station import camera
    return jsonify(camera.load_history())


@app.route("/camera/snapshot.jpg")
def camera_snapshot():
    """One JPEG from the rig camera, rotated and flipped as config.yaml says.

    It needs only the camera (camera.CAMERA_LOCK_PATH), not the rig, so it works
    while a CI job runs. While a recording holds the camera (the phase check, from
    CI or the UI), it answers with the recording's newest frame as PNG instead,
    and the X-Camera-Label header names what records (URL-encoded).
    """
    from station import camera
    # ?full=1: the whole field of view, without the ROI, for "Adjust view".
    full = request.args.get("full") == "1"
    try:
        jpg = camera.snapshot_jpeg(crop=not full)
    except camera.CameraBusy as exc:
        live = None if full else camera.live_frame()
        if live is None:
            return Response(str(exc), status=503, mimetype="text/plain")
        png, meta = live
        text = (meta.get("label") or {}).get("text") or "a recording"
        caption = f"{text} · frame {meta.get('frame')} · {meta.get('elapsed_s')} s"
        return Response(png, mimetype="image/png", headers={
            "Cache-Control": "no-store",
            "X-Camera-Label": urllib.parse.quote(caption)})
    except Exception as exc:
        return Response(str(exc), status=503, mimetype="text/plain")
    return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.route("/camera/frames")
def camera_frames():
    """The three frames kept from the last recording: label and time of each."""
    from station import camera
    return jsonify(camera.load_frames() or {})


@app.route("/camera/frames/<int:index>.png")
def camera_frame(index: int):
    from station import camera
    if not 0 <= index < camera.FRAMES_KEPT:
        return Response("no such frame", status=404, mimetype="text/plain")
    path = camera.FRAMES_DIR / f"frame{index}.png"
    try:
        data = path.read_bytes()
    except OSError:
        return Response("no such frame", status=404, mimetype="text/plain")
    return Response(data, mimetype="image/png", headers={"Cache-Control": "no-store"})


# ── SocketIO events ───────────────────────────────────────────────────────────

@socketio.on("connect")
def on_connect(_auth=None):
    socketio.emit("status",        {"value": _status["value"]})
    _emit_rig_lock_problem()
    socketio.emit("usb_state",     dict(_usb_state))
    socketio.emit("bootsel_state", dict(_bootsel_state))
    socketio.emit("run_state",     dict(_run_state))
    socketio.emit("runner_status", dict(_runner_state))
    socketio.emit("update_status", dict(_update_state))
    if GITHUB_REPO:
        socketio.emit("ci_status", dict(_ci_state))


@socketio.on("run_diagnostics")
def on_run_diagnostics(_data=None):
    threading.Thread(target=_run_diagnostics, daemon=True).start()


def _session_pids(sid: int, proc_dir: str = "/proc") -> list[int]:
    """The pids of the session ``sid`` (field 6 of /proc/<pid>/stat)."""
    found = []
    try:
        entries = [e for e in os.listdir(proc_dir) if e.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            with open(os.path.join(proc_dir, entry, "stat")) as f:
                # The command name (field 2) can contain spaces and brackets.
                fields = f.read().rsplit(")", 1)[1].split()
            if int(fields[3]) == sid and fields[0] != "Z":
                found.append(int(entry))
        except (OSError, IndexError, ValueError):
            continue
    return sorted(found)


def _end_session(proc, poll_s: float = 0.2) -> None:
    """Stop a script that reached its time limit, with every process of its
    session, and return when all of them have ended.

    The script holds the rig lock (self-update.sh, fd 9) and its children
    inherit it. A pip that still ran after this function returned would change
    the venv with nothing left to record the result. So: SIGTERM to all,
    SIGKILL after TERMINATE_GRACE_S to those that remain, then wait. A process
    of another user (a root child of sudo) cannot be signalled from here; the
    wait is then for its own end, with one log line that names it."""
    sid = proc.pid
    said = False
    deadline = time.monotonic() + T.TERMINATE_GRACE_S
    sig = signal.SIGTERM
    while True:
        if proc.poll() is None:
            pids = sorted(set(_session_pids(sid)) | {proc.pid})
        else:
            pids = _session_pids(sid)
        if not pids:
            return
        refused = []
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
            except OSError:
                refused.append(pid)
        if sig == signal.SIGKILL and refused and not said:
            said = True
            emit_log(f"[ui] the script's process(es) {', '.join(map(str, refused))} cannot be "
                     "stopped from the UI. The rig stays locked until they have ended. "
                     f"To end them by hand: sudo kill {' '.join(map(str, refused))}")
        time.sleep(poll_s)
        if time.monotonic() >= deadline:
            sig = signal.SIGKILL


def _stream_script(argv: list[str], timeout: float) -> int | None:
    """Run a script, send each output line to the log panel, and return its
    exit code. Returns None when the script did not end within ``timeout``
    seconds: it is then stopped, with the processes it started, and this
    function returns when they have ended.

    The script gets its own session, and the stop goes to every process of
    that session (_end_session()). The process group of the script is not
    enough: ``timeout`` puts the command it runs (git, pip) into a group of
    its own. A child can keep the output pipe open, so the lines are read on a
    second thread and this function does not wait for the end of the pipe."""
    # Audit: the two callers pass ["bash", <script>, <flag>]. The script is
    # REGISTER_SCRIPT or UPDATE_SCRIPT (paths inside this checkout) and the flag
    # is a literal in this file. No Socket.IO payload reaches argv. No shell.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, start_new_session=True,
    )

    def _pump():
        try:
            for line in proc.stdout:
                emit_log(line.rstrip())
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _end_session(proc)
        return None
    # The last lines. A child can still hold the pipe, so this wait is bounded.
    reader.join(timeout=T.STREAM_DRAIN_TIMEOUT_S)
    return rc


def _run_runner_script(flag: str, banner: str, ok_msg: str, fail_msg: str):
    """Stream `register-runner.sh <flag>` output to the log panel and reflect the
    result in the status dot + RUNNER badge. Runs on a background thread."""
    if _status["value"] == "registering":
        return
    set_status("registering")

    def _do():
        script = str(REGISTER_SCRIPT)
        emit_log("")
        emit_log(f"════════ {banner} ════════")
        rc = None
        try:
            rc = _stream_script(["bash", script, flag], T.RUNNER_SCRIPT_TIMEOUT_S)
        except Exception as exc:
            emit_log(f"[ui] {fail_msg}: {exc}")
            set_status("error")
        else:
            if rc is None:
                emit_log(f"[ui] {fail_msg}: register-runner.sh did not end within "
                         f"{T.RUNNER_SCRIPT_TIMEOUT_S} s and was stopped")
                set_status("error")
            elif rc == 0:
                emit_log(f"[ui] {ok_msg}")
                set_status("idle")
            else:
                emit_log(f"[ui] {fail_msg} (exit {rc})")
                set_status("error")
        finally:
            emit_log("════════════════════════════════════")
            try:
                _runner_poll_once()
            except Exception:
                pass

    threading.Thread(target=_do, daemon=True).start()


@socketio.on("reregister_runner")
def on_reregister_runner(_data=None):
    _run_runner_script("--no-reinstall", "RE-REGISTER RUNNER",
                       "runner re-registered ✓", "re-register failed")


@socketio.on("restart_runner")
def on_restart_runner(_data=None):
    _run_runner_script("--restart-only", "RESTART RUNNER",
                       "runner restarted ✓", "restart failed")


def _diagnose_unit_start_failure(stderr: str) -> list[str]:
    """Explain why `systemctl start polykybd-update.service` was refused.

    The two causes need opposite fixes, so guessing one is worse than saying
    nothing: a MISSING UNIT means the rig was provisioned before the self-update
    units existed (re-run setup.sh — and note the *timer* is missing too, so the
    rig has not been auto-updating at all), while a sudo refusal means the unit
    is there but /etc/sudoers.d/polykybd-update isn't.
    """
    s = (stderr or "").lower()
    if "not found" in s or "no such file" in s:
        return [
            f"[ui] {UPDATE_SERVICE} is not installed on this rig — it was provisioned",
            "[ui] before the self-update units landed. polykybd-update.timer is missing",
            "[ui] too, so unattended updates have never been running here.",
            f"[ui] fix over SSH: cd {REPO_ROOT} && sudo bash ./scripts/setup.sh --units-only",
        ]
    if "password" in s or "not allowed" in s or "sudo" in s:
        return [
            "[ui] sudo refused — the NOPASSWD grant is missing.",
            f"[ui] fix over SSH: cd {REPO_ROOT} && sudo bash ./scripts/setup.sh --units-only",
        ]
    return [f"[ui] fix over SSH: cd {REPO_ROOT} && sudo bash ./scripts/setup.sh --units-only"]


def _update_in_process() -> None:
    """Apply the update from THIS process when the oneshot unit can't be started.

    Runs the same actuator with ``--no-restart`` so the pull finishes while we are
    still alive, then restarts the station separately. The split is the whole
    point: letting the script issue its own restart would tear down our cgroup —
    which is fine *after* the fast-forward, but would kill it mid-pull otherwise.
    Losing this process to the restart is the expected end state, so everything
    worth reading is logged before it is issued.
    """
    if not UPDATE_SCRIPT.exists():
        emit_log(f"[ui] {UPDATE_SCRIPT} is missing — cannot update from the UI.")
        return

    emit_log("[ui] falling back to running scripts/self-update.sh directly.")
    head_before = _git("rev-parse", "HEAD")
    record_before = ci_sync.installed_requirements(REPO_ROOT)
    try:
        rc = _stream_script(["bash", str(UPDATE_SCRIPT), "--no-restart"],
                            T.UPDATE_SCRIPT_TIMEOUT_S)
    except Exception as exc:
        emit_log(f"[ui] self-update.sh failed: {exc}")
        return
    if rc is None:
        emit_log(f"[ui] self-update.sh did not end within {T.UPDATE_SCRIPT_TIMEOUT_S} s "
                 "and was stopped — not restarting the station.")
        return
    if rc != 0:
        emit_log(f"[ui] self-update.sh exited {rc} — not restarting the station.")
        return

    # Exit 0 also means "up to date" or "deferred": the script does not update
    # while a CI job runs or holds the rig lock. Only a moved HEAD is an applied
    # update, and only that needs a restart.
    # The same holds for an install on an unchanged checkout (the script
    # repaired the dependencies): this process still has the old packages
    # loaded. The code watch would also see the new install record, but only
    # at its next check.
    head_after = _git("rev-parse", "HEAD")
    record_after = ci_sync.installed_requirements(REPO_ROOT)
    installed = bool(record_after) and record_after != record_before
    if head_before is not None and head_after == head_before and installed:
        emit_log("[ui] the script installed the dependencies of this checkout — "
                 "restarting to load them.")
    elif head_before is not None and head_after == head_before:
        emit_log("[ui] the script applied no update (see its lines above) — no restart. "
                 "If it deferred, press Update again when the run has finished.")
        return

    result = _restart_station()
    if result == "busy":
        # The script applied the update and another process took the rig
        # before the restart. _code_watch_once() restarts when the rig is free.
        # After an install alone the record can equal the one this process
        # started with (it was lost, and the script wrote the same one again):
        # an empty start value makes the code watch see the install.
        if installed:
            _forget_install_record()
        emit_log("[ui] the update IS applied. The station restarts itself when the "
                 "rig is free.")


def _rig_in_use() -> str:
    """Why the station must not restart now, or "" when the rig is free as
    far as this process can see without taking a lock."""
    if _status["value"] not in ("idle", "error"):
        return f"status '{_status['value']}'"
    if _ci_job_on_rig():
        return "a CI job is running on the rig"
    return _manual_action_running() or _checkout_incomplete()


# The manual controls (USB power, BOOTSEL, reset, handedness) set no status,
# and one that runs at once takes no lock (a queued one does: _reserve_rig()).
# This count is only for the restart: the service does not
# restart itself while one of them works on the hardware.
_manual_actions = {"count": 0}
_manual_actions_lock = threading.Lock()


def _start_manual_action(body) -> None:
    """Run a manual control on a worker thread and count it while it runs."""
    with _manual_actions_lock:
        _manual_actions["count"] += 1

    def _wrapped():
        try:
            body()
        finally:
            with _manual_actions_lock:
                _manual_actions["count"] -= 1

    try:
        threading.Thread(target=_wrapped, daemon=True).start()
    except BaseException:
        with _manual_actions_lock:
            _manual_actions["count"] -= 1
        raise


def _manual_action_running() -> str:
    with _manual_actions_lock:
        if _manual_actions["count"]:
            return "a manual control action is running"
    with _control_queue_lock:
        if _control_queue or _control_queue_state["draining"]:
            return "a manual control waits in the queue"
    return ""


# ── Manual controls during a run: the queue ───────────────────────────────────
# A click on USB power, BOOTSEL, reset or handedness while a run uses the rig
# is not executed at once (it would change the hardware under the run) and not
# refused: it is stored and executed when the rig is free again. "A run uses
# the rig" means that this process holds _RIG_LOCK (an action started through
# _run_exclusive(), or a restart), or that another process holds var/rig.lock
# (a CI job, the CI sync, the updater).
#
# One entry per control (key), so no size limit is needed: a second click on
# the same control replaces the entry and keeps its place. The entries run in
# the order of their first click. The queue is in memory only: a click that
# still waits when the process ends is lost (logged in _on_sigterm).
_control_queue: "collections.OrderedDict[str, tuple]" = collections.OrderedDict()
_control_queue_lock = threading.Lock()
_control_queue_state = {"draining": False}


def _queued_controls() -> list[str]:
    with _control_queue_lock:
        return [label for label, _body in _control_queue.values()]


def _rig_used_by_a_run() -> str:
    """Who uses the rig, or "" when a manual control can run now.

    The rig lock is tried without waiting and released at once. That try is
    made with _RIG_LOCK held: two descriptors of one process conflict in
    flock(), so without it the try could make an action of this UI, started
    at the same moment, see a foreign holder. When the lock file cannot be
    opened, nothing is known and the control runs, as it did before.

    A CI job counts for its whole duration (_ci_job_on_rig()), as it does for
    _run_exclusive(): between its steps the job holds no lock, and a control
    in that gap would change the state its test step starts from."""
    if _ci_job_on_rig():
        return "a CI job"
    if not _RIG_LOCK.acquire(blocking=False):
        return "an action of this UI"
    try:
        try:
            fd = _try_rig_lock()
        except OSError:
            return ""
        if fd is None:
            return rig_lock.holder() or "another process"
        rig_lock.release(fd)
        return ""
    finally:
        _RIG_LOCK.release()


def _queued_keys() -> list[str]:
    with _control_queue_lock:
        return list(_control_queue)


def _emit_control_queue() -> None:
    # keys: the page inverts the queued value on a second click of a toggle.
    with _control_queue_lock:
        payload = {"queued": [label for label, _body in _control_queue.values()],
                   "keys": list(_control_queue)}
    socketio.emit("control_queue", payload)


def _submit_control(key: str, label: str, body) -> str:
    """Run a manual control now, or queue it while a run uses the rig.
    Returns "started", "queued" or "replaced".

    The click is counted as a manual action from before the check of the rig
    until it runs or is in the queue. A restart (the updater, the code watch)
    takes the rig lock first and asks for manual actions second, so it either
    sees this click, or this click sees its lock and waits in the queue."""
    with _manual_actions_lock:
        _manual_actions["count"] += 1
    try:
        with _control_queue_lock:
            waiting = bool(_control_queue) or _control_queue_state["draining"]
            if key in _control_queue:
                _control_queue[key] = (label, body)        # same place, last request
                result = "replaced"
            else:
                who = "" if waiting else _rig_used_by_a_run()
                if not waiting and not who:
                    result = "started"
                else:
                    _control_queue[key] = (label, body)
                    result = "queued"
        if result == "started":
            _start_manual_action(body)
            return result
    finally:
        with _manual_actions_lock:
            _manual_actions["count"] -= 1
    if result == "replaced":
        emit_log(f"[ui] queued: {label} replaces the earlier click on this control.")
    else:
        emit_log(f"[ui] queued: {label} runs after the current run"
                 + (f" (the rig is used by {who})." if who else " (after the controls queued before it)."))
    _emit_control_queue()
    # Other entries were waiting and the rig can be free already.
    _drain_control_queue()
    return result


def _reserve_rig():
    """Take the rig for one queued control, without waiting: _RIG_LOCK and
    the rig lock file, as _run_exclusive() does. Returns a one-element tuple
    with the descriptor, or None when a run uses the rig. Also None when the
    lock file cannot be opened: _RIG_LOCK alone would not keep a CI job away,
    so every queued entry is dropped, with one log line that names them.
    _run_exclusive() refuses a run in the same case. A control that runs at
    once is different: it takes no lock at all, with or without this error.
    Also None while a CI job runs on the rig, between its steps too."""
    if _ci_job_on_rig():
        return None
    if not _RIG_LOCK.acquire(blocking=False):
        return None
    try:
        fd = _try_rig_lock()
    except BaseException as exc:
        _RIG_LOCK.release()
        if not isinstance(exc, OSError):
            raise
        with _control_queue_lock:
            dropped = [label for label, _body in _control_queue.values()]
            _control_queue.clear()
        if dropped:
            emit_log(f"[ui] cannot open the rig lock ({exc}) — the queued controls are "
                     f"dropped: {', '.join(dropped)}. Check {rig_lock.LOCK_PATH}, then "
                     "click again.")
        return None
    if fd is None:
        _RIG_LOCK.release()
        return None
    return (fd,)


def _release_rig(reserved) -> None:
    try:
        rig_lock.release(reserved[0])
    finally:
        _RIG_LOCK.release()


def _drain_control_queue() -> bool:
    """Run the queued controls, in order, when no run uses the rig. Called at
    the end of an action of this UI and by _control_queue_loop() (for a
    foreign holder of the rig lock). True when a worker was started.

    The worker holds the rig (_reserve_rig()) from before it takes an entry
    out of the queue until that control has ended, so no run of this UI and
    no CI job starts in between or during the control. The control bodies
    must not take _RIG_LOCK or the rig lock file themselves."""
    with _control_queue_lock:
        if _control_queue_state["draining"] or not _control_queue:
            return False
        if _rig_used_by_a_run():
            return False
        _control_queue_state["draining"] = True

    def _work():
        try:
            while True:
                # A run can have started after the last control: the entries
                # then stay in the queue for the next call.
                reserved = _reserve_rig()
                if reserved is None:
                    break
                try:
                    with _control_queue_lock:
                        if not _control_queue:
                            break
                        _key, (label, body) = _control_queue.popitem(last=False)
                    # The gate of a run (_run_exclusive()), read with the rig
                    # lock: a CI sync that held the rig can have failed. The
                    # entry is dropped like a refused run, not kept: a waiting
                    # entry would make the updater defer the repair.
                    try:
                        why = _checkout_incomplete() or _dependencies_missing()
                    except Exception as exc:
                        why = f"the check of the checkout failed ({exc})"
                    if why:
                        emit_log(f"[ui] the queued control {label} is dropped: {why}. "
                                 "Click again when the next CI job or update has "
                                 "repaired it.")
                        continue
                    emit_log(f"[ui] running the queued control: {label}")
                    try:
                        body()
                    except Exception as exc:
                        emit_log(f"[ui] the queued control {label} failed: {exc}")
                finally:
                    _release_rig(reserved)
        finally:
            with _control_queue_lock:
                _control_queue_state["draining"] = False
            try:
                _emit_control_queue()
            except Exception:
                _log.debug("control_queue emit failed", exc_info=True)

    try:
        _start_manual_action(_work)
    except BaseException:
        with _control_queue_lock:
            _control_queue_state["draining"] = False
        raise
    return True


# ── The rig lock file cannot be opened ────────────────────────────────────────
# Flash, Run Tests, Measure Perf, the queued controls and the self-restart all
# need var/rig.lock. When the file cannot be opened (an owner other than the
# service user, a full or read-only card), each refusal writes one log line,
# and the next line replaces it in the closed log drawer. So the UI also shows
# a red banner above the tabs (app.js, 'rig_lock'). Every attempt to take the
# lock sets or clears it, and _control_queue_loop() checks the file every
# CODE_WATCH_INTERVAL_S, so the banner goes away without a click once the file
# opens again.
_rig_lock_problem = {"error": ""}
_rig_lock_problem_lock = threading.Lock()


def _emit_rig_lock_problem() -> None:
    """Send the current state, for a browser that connects. Under the same
    lock as a change, so this snapshot cannot overtake a newer state."""
    with _rig_lock_problem_lock:
        socketio.emit("rig_lock", {"error": _rig_lock_problem["error"],
                                   "path": str(rig_lock.LOCK_PATH)})


def _set_rig_lock_problem(error: str) -> None:
    """Show the banner with ``error`` (the OSError text), or hide it with "".
    Emits only when the value changes. The change and its emit are under one
    lock, so the browser gets the changes in the order they were made. Never
    raises: a caller can hold the rig lock descriptor, and an error here
    must not keep it from being released or replace the caller's OSError."""
    try:
        with _rig_lock_problem_lock:
            if _rig_lock_problem["error"] == error:
                return
            _rig_lock_problem["error"] = error
            socketio.emit("rig_lock", {"error": error, "path": str(rig_lock.LOCK_PATH)})
    except Exception:
        _log.warning("could not send the rig lock state", exc_info=True)


def _try_rig_lock():
    """rig_lock.try_acquire(), which also sets or clears the banner. Raises
    the OSError of a lock file that cannot be opened, as try_acquire() does."""
    try:
        fd = rig_lock.try_acquire()
    except OSError as exc:
        _set_rig_lock_problem(str(exc) or type(exc).__name__)
        raise
    _set_rig_lock_problem("")
    return fd


def _check_rig_lock_file() -> None:
    """Open and close the lock file without taking the lock, and set or clear
    the banner."""
    _set_rig_lock_problem(rig_lock.check_open())


def _control_queue_loop():
    """The check for a foreign holder: nothing in this process says when a CI
    job has released the rig lock. The same interval as the code watch."""
    while True:
        time.sleep(T.CODE_WATCH_INTERVAL_S)
        try:
            _check_rig_lock_file()
        except Exception:
            _log.warning("rig lock file check failed", exc_info=True)
        try:
            _drain_control_queue()
        except Exception:
            _log.warning("control queue check failed", exc_info=True)


def _start_control_queue_loop() -> None:
    """Called once when the app is started as a program, not on import."""
    threading.Thread(target=_control_queue_loop, daemon=True).start()


def _checkout_incomplete() -> str:
    """Why the files of the checkout cannot be used, or ""."""
    if CHECKOUT_BROKEN.exists():
        return f"a sync left the checkout incomplete, {CHECKOUT_BROKEN.name}"
    return ""


def _dependencies_missing() -> str:
    """Why the service must not restart on the checked-out code, or "".

    station/ci_sync.py and scripts/self-update.sh write the requirements.txt
    blob of the last pip install that succeeded to var/requirements-installed.
    When the checked-out requirements.txt is another one, an install failed or
    has not run yet, and a restart could start a service that cannot import
    its modules. The next sync or timer run installs and records it."""
    if not (REPO_ROOT / ".git").exists():
        return ""    # not a git checkout: no sync or update installs here
    want = ci_sync.req_blob(REPO_ROOT)
    if want is None:
        # Not "no file": the next check asks git again.
        return "git could not read requirements.txt of the checkout"
    if not want:
        return ""    # the commit has no requirements.txt
    try:
        have = REQ_INSTALLED.read_text().strip()
    except (OSError, ValueError):
        have = ""    # ValueError: not UTF-8, so not a record of an install
    if have == want:
        return ""
    return ("the dependencies of the checked-out requirements.txt are not installed "
            f"({REQ_INSTALLED.name} does not match)")


def _restart_station(busy_log=None) -> str:
    """Restart this service, but never during a run.

    Takes the UI's own run lock and the rig lock first. A run started from the
    UI holds both, a CI run or self-update.sh holds the rig lock, and a CI job
    between two of its steps is seen through its Runner.Worker process. Both
    locks stay held while systemd stops this process, so no run can start in
    that time.

    ``busy_log`` receives the line that says why the rig is in use (default:
    the log panel).

    Returns "busy" (nothing done: the rig is in use, or the rig lock file
    cannot be opened), "failed" (the restart
    command did not work), "timeout" (the command ran into its time limit;
    both locks stay held until systemd has no job for the unit, and a later
    call may try again), or "restarted" (the command returned; systemd
    normally ends this process before that)."""
    log = emit_log
    busy_log = busy_log or emit_log
    why = _rig_in_use() or _dependencies_missing()
    if why:
        busy_log(f"[ui] no restart now ({why}) — not restarting {CTND_SERVICE}.")
        return "busy"
    if not _RIG_LOCK.acquire(blocking=False):
        busy_log(f"[ui] the rig is in use (a run from this UI) — not restarting {CTND_SERVICE} now.")
        return "busy"
    rig_fd = None
    keep_locks = False
    try:
        try:
            rig_fd = _try_rig_lock()
        except OSError as exc:
            # Not "failed": the code watch remembers a failed restart and does
            # not try again. Once the lock file can be opened, it restarts.
            busy_log(f"[ui] cannot open the rig lock ({exc}) — not restarting "
                     f"{CTND_SERVICE} until {rig_lock.LOCK_PATH} can be opened.")
            return "busy"
        if rig_fd is None:
            busy_log(f"[ui] the rig is in use ({rig_lock.holder() or 'holder unknown'}) — "
                f"not restarting {CTND_SERVICE} now.")
            return "busy"
        # Again, now with the rig lock: a CI sync that held it until a moment
        # ago can have checked out another commit, failed its pip install, or
        # marked the checkout incomplete after the check above.
        why = _manual_action_running() or _checkout_incomplete() or _dependencies_missing()
        if why:
            busy_log(f"[ui] no restart now ({why}) — not restarting {CTND_SERVICE}.")
            return "busy"
        log(f"[ui] restarting {CTND_SERVICE} to load the new code — the UI will reconnect.")
        try:
            res = T.run_bounded(["sudo", "-n", "systemctl", "restart", CTND_SERVICE],
                                T.SERVICE_RESTART_TIMEOUT_S,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except subprocess.TimeoutExpired:
            # run_bounded returned, so the systemctl command has ended. The
            # restart can still happen: systemd keeps the queued job. Releasing the locks now would let a run
            # start that the late restart then stops. A thread keeps them until
            # systemd has no job for the unit and the command has ended.
            log(f"[ui] restart failed: systemctl gave no answer within "
                f"{T.SERVICE_RESTART_TIMEOUT_S} s. The rig stays locked until systemd "
                f"has no restart job for {CTND_SERVICE} any more.")
            log(f"[ui] check over SSH:  systemctl status {CTND_SERVICE}")
            threading.Thread(target=_release_after_restart_job, args=(rig_fd,),
                             daemon=True).start()
            keep_locks = True
            return "timeout"
        except Exception as exc:
            log(f"[ui] restart failed: {exc}")
            res = None
        if res is not None and res.returncode == 0:
            return "restarted"
        if res is not None:
            log(f"[ui] could not restart: {(res.stderr or '').strip() or res.returncode}")
        log("[ui] the code IS updated — it runs after the next restart or reboot:")
        log(f"[ui]   sudo systemctl restart {CTND_SERVICE}")
        return "failed"
    finally:
        # Reached only when the restart did not end this process.
        if not keep_locks:
            rig_lock.release(rig_fd)
            _RIG_LOCK.release()


def _restart_job_pending() -> bool:
    """True while systemd has a queued or running job for this service, and
    when systemd does not answer (then nothing is known, so nothing is
    released). False where there is no systemctl."""
    try:
        res = subprocess.run(["systemctl", "show", "-p", "Job", "--value", CTND_SERVICE],
                             capture_output=True, text=True,
                             timeout=T.SYSTEMCTL_QUERY_TIMEOUT_S)
    except FileNotFoundError:
        return False
    except (OSError, subprocess.TimeoutExpired):
        return True
    if res.returncode != 0:
        return True
    return res.stdout.strip() not in ("", "0")


def _release_after_restart_job(rig_fd, poll_s: float = T.LINGER_POLL_S) -> None:
    """Hold the UI lock and the rig lock while a restart that reached its time
    limit can still happen, then release both. systemd normally ends this
    process before that. Afterwards the code watch may try the restart again."""
    while _restart_job_pending():
        time.sleep(poll_s)
    emit_log(f"[ui] systemd has no restart job for {CTND_SERVICE} any more — the rig is free. "
             f"To load the new code:  sudo systemctl restart {CTND_SERVICE}")
    rig_lock.release(rig_fd)
    _RIG_LOCK.release()


# ── Restart after the checkout changed ────────────────────────────────────────
# A CI job syncs this checkout to origin/main (station/ci_sync.py), and the
# fallback above can apply an update while the rig is in use. Neither restarts
# this process, which then runs the old code. So the process remembers the
# commit it started on and restarts itself when the checkout has moved to a
# commit with other station code, at a time when nothing uses the rig.

# Paths the running service loads. A commit that changes only docs, tests or
# scripts needs no restart.
SERVICE_CODE_PATHS = ("station", "requirements.txt")

# started: commit this process loaded. announced / failed: checkout commit for
# which the log panel already has the "changed" line / the failed restart.
_code_watch = {"started": _LOADED_HEAD, "requirements": _LOADED_REQUIREMENTS,
               "announced": None, "failed": None, "not_service": False}


def _in_station_service(cgroup_file: str = "/proc/self/cgroup") -> bool:
    """True when this process runs as polykybd-ctnd.service. A development
    server started by hand must not restart the installed service."""
    try:
        with open(cgroup_file) as f:
            return f"/{CTND_SERVICE}" in f.read()
    except OSError:
        return False


def _head_moved_since_start(reflog: Path | None = None) -> bool:
    """True when git recorded a HEAD change after this process started (the
    time of .git/logs/HEAD). When that file cannot be read: True, so a doubt
    ends in one restart and not in old code that keeps running."""
    reflog = reflog or REPO_ROOT / ".git" / "logs" / "HEAD"
    try:
        return reflog.stat().st_mtime >= _PROCESS_START
    except OSError:
        return True


def _requirements_changed() -> str:
    """The record of the last pip install when it differs from the one this
    process started with, else "". A record that is now missing is no
    change: only a pip install that succeeded writes it. A missing record
    also clears the start value: pip removes the record before it starts, so
    a failed pip may have changed packages, and the next install that writes
    the same record again must count as a change."""
    if "requirements" not in _code_watch:
        return ""
    now, missing = _read_install_record(REQ_INSTALLED)
    if missing:
        _forget_install_record()
        return ""
    if now is None:
        # A read error leaves the start value: the same record readable again
        # is no install.
        return ""
    if _code_watch["requirements"] is None:
        # The record could not be read at the start: take this one, also an
        # empty one, so the next install is seen.
        _code_watch["requirements"] = now
        return ""
    if not now:
        return ""    # an empty file: a record being written
    return now if now != _code_watch["requirements"] else ""


def _forget_install_record():
    """The install record was lost or written again: the next record is a new
    install, also when it has the same value. Clear the start value, and the
    announced and failed keys of an install (``<head>:<record>``), so that
    install is announced and its restart is tried again. A key of a commit
    alone stays: a record that stays missing must not repeat a failed
    restart every check."""
    _code_watch["requirements"] = ""
    for name in ("announced", "failed"):
        if ":" in (_code_watch.get(name) or ""):
            _code_watch[name] = None


def _code_changed() -> tuple[str, str, str, bool] | None:
    """(start commit, checkout commit, key, dependencies only) when the
    checkout now holds other station code than this process loaded, or the
    dependencies were installed again since the start, else None. The key
    names the change for the "announced" and "failed" memory."""
    started = _code_watch["started"]
    head = _git("rev-parse", "HEAD")
    if not head:
        return None
    requirements = _requirements_changed()
    key = f"{head}:{requirements}" if requirements else head
    if not started:
        # git gave no commit when this process started. Take the commit now,
        # unless HEAD moved after the start: then the loaded code is older than
        # the checkout, and which commit it was is not known.
        if _head_moved_since_start():
            return "unknown", head, key, False
        _code_watch["started"] = started = head
    # Exit 0: no difference in the service's files. 1: a difference. Anything
    # else (the start commit is unknown to git, a timeout): assume a difference.
    if head != started and _git_rc("diff", "--quiet", started, head, "--",
                                   *SERVICE_CODE_PATHS) != 0:
        return started, head, key, False
    if requirements:
        return started, head, key, True
    return None


def _code_watch_once() -> str:
    """One check. Returns what it did: "same", "not-service", "busy",
    "failed", "timeout" or "restarted". Only "failed" is remembered for the
    commit; after "timeout" the next check tries again when the locks are
    free."""
    change = _code_changed()
    if change is None:
        return "same"
    started, head, key, dependencies_only = change
    what = ("the dependencies were installed again" if dependencies_only
            else f"the checkout changed ({started[:7]} → {head[:7]})")
    if not _in_station_service():
        if not _code_watch["not_service"]:
            _code_watch["not_service"] = True
            emit_log(f"[ui] {what}. This process "
                     f"is not {CTND_SERVICE}, so it does not restart itself.")
        return "not-service"
    if _update_in_progress():
        return "busy"    # the updater restarts the service itself

    if _code_watch["failed"] == key:
        return "failed"   # said once, with the command; do not repeat every check
    busy_log = _log.debug
    if _code_watch["announced"] != key:
        # Only the first check for a change writes the "in use" reason to the
        # log panel; the rig can stay in use for many checks.
        _code_watch["announced"] = key
        busy_log = emit_log
        emit_log(f"[ui] {what}; "
                 "the station restarts itself when the rig is free.")
    result = _restart_station(busy_log=busy_log)
    if result == "failed":
        _code_watch["failed"] = key
    return result


def _code_watch_loop():
    while True:
        time.sleep(T.CODE_WATCH_INTERVAL_S)
        try:
            _code_watch_once()
        except Exception:
            _log.warning("code watch failed", exc_info=True)


def _start_code_watch() -> bool:
    """Start the watch thread. Called once when the app is started as a
    program, not on import, so a test that imports this module has no watch
    thread. Only on a real git checkout, like the update poller. The start
    commit is _LOADED_HEAD, read before the station modules were imported; when
    git gave none then, _code_changed() takes it later."""
    if not (REPO_ROOT / ".git").exists():
        return False
    threading.Thread(target=_code_watch_loop, daemon=True).start()
    return True


@socketio.on("update_now")
def on_update_now(_data=None):
    """Manual "Update" button: check the tracked branch and, if behind, kick the
    out-of-process updater (polykybd-update.service → self-update.sh). The updater
    runs in its own cgroup, so it survives the service restart it performs at the
    end; this handler returns immediately. Progress lands in journald; the browser
    reconnects after the restart and the UPDATE badge re-polls to 'current'."""

    def _do():
        emit_log("")
        emit_log("════════ UPDATE STATION ════════")
        emit_log(f"[ui] checking origin/{UPDATE_BRANCH}…")
        st = _update_status()
        _update_state.update(st)
        behind = st.get("behind")
        if st["state"] == "unknown":
            emit_log("[ui] could not determine update status (not a git checkout, or fetch failed).")
            socketio.emit("update_status", dict(_update_state))
            emit_log("════════════════════════════════════")
            return
        if not behind:
            emit_log(f"[ui] already up to date with origin/{UPDATE_BRANCH}.")
            socketio.emit("update_status", dict(_update_state))
            emit_log("════════════════════════════════════")
            return

        for line in (_git("--no-pager", "log", "--oneline", "--no-decorate",
                          f"HEAD..origin/{UPDATE_BRANCH}") or "").splitlines():
            emit_log(f"    {line}")
        emit_log(f"[ui] {behind} commit(s) behind — pulling and restarting the station.")
        emit_log("[ui] the UI will drop and reconnect automatically.")
        _update_state["state"] = "updating"
        _update_state["since"] = time.monotonic()
        socketio.emit("update_status", dict(_update_state))

        # Fire the oneshot updater in its own unit/cgroup (--no-block: don't wait;
        # it will restart this very service). Needs the NOPASSWD sudoers grant that
        # setup.sh installs for `systemctl start polykybd-update.service`.
        try:
            rc = T.run_bounded(
                ["sudo", "-n", "systemctl", "start", "--no-block", UPDATE_SERVICE],
                T.SYSTEMCTL_START_TIMEOUT_S,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            if rc.returncode != 0:
                emit_log(f"[ui] could not start {UPDATE_SERVICE}: {rc.stderr.strip() or rc.returncode}")
                for line in _diagnose_unit_start_failure(rc.stderr):
                    emit_log(line)
                # The unit is only the preferred *carrier*; the actuator is a plain
                # script this process can run itself. So a missing unit / missing
                # sudoers grant degrades the button to "slower and it takes the UI
                # down with it", not to "does nothing".
                _update_in_process()
                # The fallback has ended, so no updater runs. _update_poll_once()
                # returns early while the state is 'updating': set the state
                # directly, or the badge stays and the code watch never restarts.
                _update_refresh()
        except Exception as exc:
            emit_log(f"[ui] update trigger failed: {exc}")
            # The start can have been queued before the error. Without the
            # grace time, the poll asks systemd whether the updater runs.
            _update_state["since"] = None
            _update_poll_once()

    threading.Thread(target=_do, daemon=True).start()


def _selected_firmware(name) -> str | None:
    """Resolve a UI-selected firmware filename to a real path inside FIRMWARE_DIR.

    The name arrives in a Socket.IO payload, so it is untrusted input. Joining it
    onto FIRMWARE_DIR directly would let an absolute path or a ``..`` component
    escape the directory and have the flasher copy some *other* local file onto
    the keyboard's bootloader drive. So accept a bare filename only, and require
    it to resolve to an existing file sitting directly in FIRMWARE_DIR.

    Returns the absolute path, or None if the selection is not acceptable.
    """
    if not isinstance(name, str) or not name or Path(name).name != name:
        return None
    root = Path(FIRMWARE_DIR).resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        return None
    return str(path)


# The rig drives exactly one keyboard pair, so the long-running device-owning
# operations — a manual flash, a HIL run, a perf run — must not overlap. Two of
# them at once would flash, reset and read HID on the same hardware
# simultaneously and interleave their GPIO cleanup. `set_status()` alone does not
# prevent that: nothing reads it as a gate. This single process-wide lock does.
_RIG_LOCK = threading.Lock()


def _run_exclusive(what: str, busy_status: str, body) -> bool:
    """Run ``body()`` on a worker thread while holding the rig lock.

    A second request while one is running is **rejected with a log line, not
    queued** — on a touch UI a queued run would fire minutes later with the
    operator long gone, and a double-tap would silently start two. The lock is
    released in a ``finally`` inside the worker, so every path frees it,
    exceptions included."""
    if _ci_job_on_rig():
        emit_log(f"[ui] a CI job is running on the rig — {what} ignored; "
                 "try again when the Runner tab shows it finished")
        return False
    if CHECKOUT_BROKEN.exists():
        emit_log(f"[ui] a CI sync left the checkout incomplete ({CHECKOUT_BROKEN}) — "
                 f"{what} ignored. The next CI job repairs it, or over SSH: "
                 f"cd {REPO_ROOT} && venv/bin/python -m station.ci_sync")
        return False
    if not _RIG_LOCK.acquire(blocking=False):
        emit_log(f"[ui] rig busy — {what} ignored "
                 "(a flash / test / perf run is already active)")
        return False
    # The cross-process lock: a CI job that starts now waits for it.
    try:
        rig_fd = _try_rig_lock()
    except OSError as exc:
        _RIG_LOCK.release()
        emit_log(f"[ui] cannot open the rig lock ({exc}) — {what} ignored")
        return False
    if rig_fd is None:
        _RIG_LOCK.release()
        who = rig_lock.holder()
        emit_log(f"[ui] the rig is held by another process"
                 f"{f' (pid {who})' if who else ''} — {what} ignored. If no CI job runs: "
                 f"sudo fuser -v {rig_lock.LOCK_PATH}")
        return False
    # With the rig lock: a CI sync can have written the file and released the
    # lock between the check above and this point. The same sync can have
    # checked out new code and failed its pip install: the venv is then not
    # the one of any requirements.txt, and a run on it proves nothing.
    try:
        why = _checkout_incomplete() or _dependencies_missing()
    except Exception as exc:
        # No worker thread exists yet that would release the locks.
        _log.warning("the check of the checkout failed", exc_info=True)
        why = f"the check of the checkout failed ({exc})"
    if why:
        rig_lock.release(rig_fd)
        _RIG_LOCK.release()
        emit_log(f"[ui] {what} ignored: {why}. The next CI job or update repairs it, or "
                 f"over SSH: cd {REPO_ROOT} && venv/bin/python -m station.ci_sync")
        return False
    set_status(busy_status)

    def _wrapped():
        with _run_ctl_lock:
            _run_ctl.update(what=what, thread=threading.get_ident(),
                            stop=False, delivered=False, cleanup=False)
        stopped = False
        try:
            body()
        except _RunStopped:
            stopped = True
        finally:
            with _run_ctl_lock:
                _run_ctl.update(what=None, thread=None, stop=False, delivered=False,
                                cleanup=False)
            if stopped:
                try:
                    emit_log(f"[ui] {what}: stopped by the user. {_after_stop_note(what)}")
                    set_status("idle")
                except Exception:
                    _log.warning("could not report the stop", exc_info=True)
            rig_lock.release(rig_fd)
            _RIG_LOCK.release()
            # The controls that were clicked during this action.
            try:
                _drain_control_queue()
            except Exception:
                _log.warning("control queue check failed", exc_info=True)

    threading.Thread(target=_wrapped, daemon=True).start()
    return True


def _after_stop_note(what: str) -> str:
    """What the user must know about the hardware after a stopped action."""
    if what.startswith("flash-"):
        return ("The half can be in BOOTSEL mode or without complete firmware: "
                "flash it again before the next run.")
    if what in ("run_tests", "run_perf"):
        return ("The run stopped inside a step, so the keyboard can be in the state of "
                "that step (BOOTSEL mode, a half without firmware, a test setting): "
                "flash both halves, or reset them, before the next run.")
    return "The keyboard can be in the state of the step that was cut: reset both halves."


@socketio.on("stop_run")
def on_stop_run(_data=None) -> str:
    """The "Stop run" button. Stops an action that this UI started. Returns
    what it did: "stopping", "already", "foreign" or "nothing"."""
    with _run_ctl_lock:
        what = _run_ctl["what"]
        already = _run_ctl["stop"]
        if what and _run_ctl.get("cleanup"):
            what = None
            finishing = True
        else:
            finishing = False
        if what and not already:
            _run_ctl["stop"] = True
    if finishing:
        emit_log("[ui] stop: the action has ended and releases the hardware; nothing to stop.")
        return "nothing"
    if what and already:
        emit_log(f"[ui] stop: already requested for {what}; it stops at its next step.")
        return "already"
    if what:
        emit_log(f"[ui] stop requested: {what} stops at its next log line. A command that "
                 "runs now is waited for, and the rig stays locked until it has ended. A "
                 f"firmware load gets SIGTERM after {T.PICOTOOL_LOAD_TIMEOUT_S} s; when it "
                 "does not end then, the log names the 'sudo kill <pid>' that ends it.")
        return "stopping"
    who = _rig_used_by_a_run()
    if who:
        emit_log(f"[ui] stop: no action of this UI runs. The rig is used by {who}, which "
                 "the UI cannot stop. For a CI job: cancel the run on GitHub.")
        return "foreign"
    emit_log("[ui] stop: nothing runs.")
    return "nothing"


@socketio.on("flash")
def on_flash(data):
    if not isinstance(data, dict):
        return
    side = data.get("side")
    if side not in ("left", "right"):
        return
    uf2_path = _selected_firmware(data.get("uf2"))
    if not uf2_path:
        emit_log(f"[ui] firmware not found in {FIRMWARE_DIR}: {data.get('uf2')!r}")
        return

    def _do():
        from station.flash import FlashController
        fc = FlashController()
        try:
            fc.flash(side, uf2_path, log=emit_log)
        except Exception as exc:
            emit_log(f"[ui] flash error: {exc}")
            set_status("error")
        else:
            set_status("idle")
        finally:
            _stop_disarm()
            fc.cleanup()

    _run_exclusive(f"flash-{side}", f"flashing-{side}", _do)


@socketio.on("usb_power")
def on_usb_power(data):
    side = data.get("side")
    on   = data.get("on")
    if side not in ("left", "right") or not isinstance(on, bool):
        return

    def _do():
        from station.flash import FlashController
        fc = FlashController()
        try:
            fc.usb_power(side, on, log=emit_log)
            _usb_state[side] = on
            socketio.emit("usb_state", dict(_usb_state))
        except Exception as exc:
            emit_log(f"[ui] USB error: {exc}")
        finally:
            fc.cleanup()

    # The result is the answer to the page (nextToggle() in app.js).
    return _submit_control(f"usb_power:{side}", f"USB power {side} {'on' if on else 'off'}", _do)


@socketio.on("bootsel")
def on_bootsel(data):
    side     = data.get("side")
    asserted = data.get("asserted")
    if side not in ("left", "right") or not isinstance(asserted, bool):
        return

    def _do():
        from station.flash import FlashController
        fc = FlashController()
        try:
            fc.set_bootsel(side, asserted, log=emit_log)
            _bootsel_state[side] = asserted
            socketio.emit("bootsel_state", dict(_bootsel_state))
        except Exception as exc:
            emit_log(f"[ui] BOOTSEL error: {exc}")
        finally:
            fc.cleanup()

    # The result is the answer to the page (nextToggle() in app.js).
    return _submit_control(f"bootsel:{side}",
                    f"BOOTSEL {side} {'asserted' if asserted else 'released'}", _do)


@socketio.on("reset_board")
def on_reset_board(data):
    side     = data.get("side")
    asserted = data.get("asserted")
    if side not in ("left", "right") or not isinstance(asserted, bool):
        return

    def _do():
        from station.flash import FlashController
        fc = FlashController()
        try:
            fc.set_run(side, asserted, log=emit_log)
            _run_state[side] = asserted
            socketio.emit("run_state", dict(_run_state))
        except Exception as exc:
            emit_log(f"[ui] reset error: {exc}")
        finally:
            fc.cleanup()

    # The result is the answer to the page (nextToggle() in app.js).
    return _submit_control(f"reset_board:{side}",
                    f"reset {side} {'asserted' if asserted else 'released'}", _do)


@socketio.on("set_handedness")
def on_set_handedness(data):
    """Set the keyboard's EE_HANDS marker (cmd 25) so a half shows the correct
    side. master_is_left=True ⇒ the USB/master half is the left half. Sent to
    the master half, which syncs the opposite to the slave; both then reboot."""
    master_is_left = data.get("master_is_left")
    if not isinstance(master_is_left, bool):
        return

    def _do():
        from station.set_handedness import set_handedness
        try:
            set_handedness(master_is_left, log=emit_log)
        except Exception as exc:
            emit_log(f"[ui] set-handedness error: {exc}")

    # The result is the answer to the page (nextToggle() in app.js).
    return _submit_control("set_handedness",
                    f"handedness: USB half = {'left' if master_is_left else 'right'}", _do)


@socketio.on("run_tests")
def on_run_tests(data):
    if not isinstance(data, dict):
        return
    left_path  = _selected_firmware(data.get("left_uf2"))
    right_path = _selected_firmware(data.get("right_uf2"))
    if not left_path or not right_path:
        emit_log("[ui] select a valid left and right firmware file first")
        return

    # The Extended toggle adds the slow tier (see hil_tests.TIER_EXTENDED).
    extended = bool(data.get("extended"))

    def _do():
        # ⚠️ The test LIST has to be passed explicitly — `flash_and_test(tests=None)`
        # flashes, blanks the displays and reports `{"passed": True, "results": []}`,
        # i.e. a green run that asserted nothing. This button said "Run Tests" and
        # did exactly that until 2026-08-20; the CLI has always passed TESTS, so the
        # gap was invisible from CI.
        from station.hil_tests import TESTS
        from station.test_runner import TestRunner
        runner = TestRunner(log=emit_log)
        try:
            result = runner.flash_and_test(left_path, right_path, tests=TESTS,
                                           extended=extended)
            socketio.emit("test_result", result)
            set_status("idle")
        except Exception as exc:
            emit_log(f"[ui] test error: {exc}")
            set_status("error")
        finally:
            _stop_disarm()
            runner.cleanup()

    # Busy status marks the whole flash+test run — the self-update timer reads
    # it to defer a pull+restart until the rig is idle.
    _run_exclusive("run_tests", "testing", _do)


@socketio.on("camera_set_view")
def on_camera_set_view(data):
    """Store the view set in the Camera tab ("Adjust view").

    Either one four-corner outline per half (quads, sensor fractions; the crop
    and split_x are derived from them) or a crop and split line (roi, split_x).
    Validated like config.yaml and written to var/camera_view.json. The CI
    runner reads it on its next run.
    """
    from station import camera
    if not isinstance(data, dict):
        return
    quads = data.get("quads")
    lens_k = data.get("lens_k", 0.0)
    if not isinstance(lens_k, (int, float)) or isinstance(lens_k, bool):
        emit_log("[ui] camera view not saved: lens_k must be a number")
        socketio.emit("camera_view", {"ok": False, "error": "lens_k must be a number"}, to=request.sid)
        return
    if quads is not None:
        # The crop and split line come from the quads (camera.view_from_quads).
        data = {"roi": "", "split_x": 0.5, "quads": quads}
    roi, split_x = data.get("roi"), data.get("split_x")
    if not isinstance(roi, str) or not isinstance(split_x, (int, float)) or isinstance(split_x, bool):
        emit_log("[ui] camera view not saved: roi must be text and split_x a number")
        socketio.emit("camera_view", {"ok": False, "error": "roi must be text and split_x a number"},
                      to=request.sid)
        return
    err = camera.save_view_override(roi, float(split_x), quads=quads, lens_k=float(lens_k))
    if err:
        emit_log(f"[ui] camera view not saved: {err}")
        socketio.emit("camera_view", {"ok": False, "error": err}, to=request.sid)
        return
    emit_log(f"[ui] camera view saved: roi {camera.SETTINGS.roi or '(none)'}, "
             f"split_x {camera.SETTINGS.split_x:.3f}"
             + (", one outline per half" if camera.SETTINGS.quads else "")
             + (f", lens k {camera.SETTINGS.lens_k:+.3f}" if camera.SETTINGS.lens_k else ""))
    socketio.emit("camera_view", {"ok": True}, to=request.sid)   # the saving browser only
    socketio.emit("camera_view_changed", {}, skip_sid=request.sid)   # others reload, unless adjusting


@socketio.on("camera_clear_view")
def on_camera_clear_view(_data=None):
    from station import camera
    err = camera.clear_view_override()
    emit_log(f"[ui] camera view override not removed: {err}" if err
             else "[ui] camera view override removed; config.yaml roi and split_x apply")
    socketio.emit("camera_view", {"ok": not err, "error": err}, to=request.sid)
    if not err:
        socketio.emit("camera_view_changed", {}, skip_sid=request.sid)


# "Measure phase now" resets both halves first and releases the master (left)
# this long after the slave. The halves then boot a known time apart: firmware
# whose flash cue uses each half's own timer shows an offset near +-1000 ms (half
# the 2048 ms cue period), firmware on the shared timer shows about 0. A plain
# measurement shows a random offset that can be near 0 by chance.
# Agreed with the maintainer 2026-11-26.
PHASE_RESET_STAGGER_S = 1.0


def _staggered_reset(log) -> bool:
    """Reset both halves, release the right (slave) first and the left (master)
    PHASE_RESET_STAGGER_S later, then wait until the master answers and the
    split link has settled. Returns False when the master never settled."""
    from station.console_log import console_sink
    from station.flash import FlashController
    from station.hid import HIDConsole
    from station.test_runner import TestRunner
    fc = FlashController()
    runner = TestRunner(log)
    try:
        log(f"[ui] resetting both halves, the left (master) "
            f"{PHASE_RESET_STAGGER_S * 1000:.0f} ms after the right")
        fc.set_run("left", True, log=log)
        fc.set_run("right", True, log=log)
        time.sleep(0.1)
        fc.set_run("right", False, log=log)
        time.sleep(PHASE_RESET_STAGGER_S)
        fc.set_run("left", False, log=log)
        _run_state.update(left=False, right=False)
        socketio.emit("run_state", dict(_run_state))
        if not runner.wait_for_master_ready():
            return False
        # The firmware console while the split link comes up: it prints the
        # slave's state, which a later BEGIN timeout does not show. Best-effort,
        # and stopped before staging (BEGIN can drop USB during the master's erase).
        console = HIDConsole()
        try:
            console.start(console_sink(lambda msg: log(f"[qmk] {msg}")))
        except Exception as exc:
            console = None
            log(f"[ui] firmware console unavailable (continuing without it): {exc}")
        try:
            # Inside the block that stops the console: this log line is a stop
            # point (emit_log), and a stop here must not leave the reader running.
            if console is not None:
                log("[ui] firmware console recorded until staging starts")
            return runner.settle_master()
        finally:
            if console is not None:
                console.stop()
    finally:
        runner.raw.close()
        fc.cleanup()


@socketio.on("measure_phase")
def on_measure_phase(data):
    """Stage a .bin over HID (the flash cue breathes on both halves meanwhile)
    and measure the RGB phase between the halves with the camera.

    Resets both halves first with a known stagger (PHASE_RESET_STAGGER_S).
    Non-destructive: stage + verify only, no APPLY. The .bin must be the build
    the rig runs, or the version cross-check refuses it.
    """
    if not isinstance(data, dict):
        return
    path = _selected_firmware(data.get("bin"))
    if not path or not str(path).lower().endswith(".bin"):
        emit_log("[ui] select a .bin firmware file of the running build first")
        return

    def _do():
        from station import camera
        try:
            def _prepare():
                if not _staggered_reset(emit_log):
                    # Staging would only run into the 90 s BEGIN timeout: a master
                    # that stays slow after a reset means the split link is down,
                    # and a reset does not clear that (2026-11-26, after a
                    # firmware-apply run; a fresh flash of both halves did).
                    raise camera.PrepareRefused(
                        "the master did not settle after the reset, so the split link is "
                        "likely down: flash both halves (BOOTSEL), then measure again")
                emit_log(f"[ui] measuring the RGB phase while staging {Path(path).name}…")

            rec = camera.measure_now(str(path), emit_log, prepare=_prepare)
            emit_log(f"[ui] RGB phase: {rec['status'].upper()} — "
                     f"{rec.get('reason') or rec.get('info', '')}")
            socketio.emit("phase_result", rec)   # this run's result, not the file
            set_status("idle")
        except Exception as exc:
            emit_log(f"[ui] phase measurement error: {exc}")
            set_status("error")

    _run_exclusive("measure_phase", "measuring", _do)


@socketio.on("run_perf")
def on_run_perf(data):
    """Measure firmware performance from the touch UI.

    The selected images must be a **profiling** pair (built with
    ``-e POLYKYBD_LOOP_PROFILE=yes``); a normal build NACKs the profiler command
    and the run reports that instead of guessing. Same flash+settle path as a
    HIL run, so it is safe to launch from the kiosk."""
    if not isinstance(data, dict):
        return
    left_path  = _selected_firmware(data.get("left_uf2"))
    right_path = _selected_firmware(data.get("right_uf2"))
    if not left_path or not right_path:
        emit_log("[ui] select a valid left and right firmware file first")
        return

    def _do():
        from station.perf_runner import (
            PerfRunner, compare_to_baseline, format_markdown, load_baseline,
        )
        from station.test_runner import _derive_label
        label = _derive_label(left_path) or "split72"
        runner = PerfRunner(log=emit_log)
        try:
            report = runner.run(left_path, right_path, label=label)
            baseline = load_baseline(
                str(Path(__file__).resolve().parents[2] / "perf" / "baselines" / f"{label}.json"),
                log=emit_log)
            comparison = compare_to_baseline(report, baseline) if baseline else []
            for line in format_markdown(report, comparison).splitlines():
                emit_log(f"[perf] {line}")
            socketio.emit("perf_result", {"report": report, "comparison": comparison})
            set_status("idle")
        except Exception as exc:
            emit_log(f"[ui] perf error: {exc}")
            set_status("error")
        finally:
            _stop_disarm()
            runner.cleanup()

    # Same busy marker as a test run, so the self-update timer defers a
    # pull+restart until the measurement is finished rather than killing it.
    _run_exclusive("run_perf", "testing", _do)


def _on_sigterm(signum, frame):
    try:
        # The queue is in memory only. No lock here: this is a signal handler.
        lost = [label for label, _body in list(_control_queue.values())]
        if lost:
            _log.warning("the station stops; queued controls that did not run: %s",
                         ", ".join(lost))
    except Exception:
        pass
    try:
        from station.flash import FlashController
        fc = FlashController()
        for side in ("left", "right"):
            try:
                fc.usb_power(side, True)
            except Exception:
                pass
        fc.cleanup()
        FlashController.gpio_cleanup_final()
    except Exception:
        pass
    raise SystemExit(0)


signal.signal(signal.SIGTERM, _on_sigterm)


def _clear_restart_pending() -> None:
    """This process has started on the files that are in the checkout now, so
    a restart that the updater left for its next run is done. Without this,
    a restart by the code watch would be followed by one more from the timer."""
    try:
        RESTART_PENDING.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log.warning("cannot remove %s (%s): the next update run restarts the "
                     "service once more", RESTART_PENDING, exc)


if __name__ == "__main__":
    _clear_restart_pending()
    _start_code_watch()
    _start_control_queue_loop()
    socketio.run(app, host=UI_HOST, port=UI_PORT, allow_unsafe_werkzeug=True)

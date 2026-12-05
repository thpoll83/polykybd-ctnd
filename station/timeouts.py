# SPDX-License-Identifier: GPL-2.0-only
"""Time limits for the external commands the rig runs, in one place.

Every value is in seconds. Each one is several times the normal duration of the
call on a Raspberry Pi 4 with an SD card on a home network, so a limit is only
reached when the call hangs. The shell scripts cannot import this module:
``scripts/self-update.sh`` and ``scripts/register-runner.sh`` repeat the values
they use, and ``tests/timeouts_test.py`` compares the copies.
"""
import logging
import subprocess
import time

# ── git ───────────────────────────────────────────────────────────────────────
# rev-parse, rev-list, log, diff: local, normally under 0.1 s. A busy SD card
# can stretch that to a few seconds.
GIT_LOCAL_TIMEOUT_S = 20
# Fetch of one branch from GitHub: normally 1 to 3 s, 10 to 20 s on a slow
# link or a slow DNS answer.
GIT_FETCH_TIMEOUT_S = 60
# checkout -f / merge --ff-only: normally under 1 s, a few seconds when the
# whole tree is rewritten on the SD card.
GIT_CHECKOUT_TIMEOUT_S = 60

# ── pip ───────────────────────────────────────────────────────────────────────
# Reinstall after requirements.txt changed: 1 to 3 min with prebuilt wheels,
# longer when a wheel is built on the Pi.
PIP_INSTALL_TIMEOUT_S = 900

# ── systemd ───────────────────────────────────────────────────────────────────
# show, list-units, is-active: normally under 0.5 s.
SYSTEMCTL_QUERY_TIMEOUT_S = 10
# start --no-block only queues the job: normally under 1 s.
SYSTEMCTL_START_TIMEOUT_S = 15
# restart/stop/start of a service: normally 2 to 5 s. systemd waits up to 90 s
# (its default stop timeout) for the old process and then kills it, so the
# limit is above that.
SERVICE_RESTART_TIMEOUT_S = 120

# ── other tools ───────────────────────────────────────────────────────────────
# pgrep, lsusb: normally under 0.2 s.
PROCESS_LIST_TIMEOUT_S = 5
# One operation of the root wrapper polykybd-usb-suspend (a sysfs write, or a
# driver unbind/bind that can take 1 to 2 s).
SUDO_WRAPPER_TIMEOUT_S = 15
# uhubctl port switch or query: normally under 1 s.
UHUBCTL_TIMEOUT_S = 15
# picotool load --update: 10 to 20 s for a 1 to 2 MB image, about 90 s when
# most of a 16 MB flash is rewritten.
PICOTOOL_LOAD_TIMEOUT_S = 300
# picotool reboot: normally under 1 s.
PICOTOOL_REBOOT_TIMEOUT_S = 15

# ── scripts the UI starts ─────────────────────────────────────────────────────
# register-runner.sh --no-reinstall: stop, config.sh (10 to 30 s, network),
# start. Normally 30 to 60 s. --restart-only: about 5 s.
RUNNER_SCRIPT_TIMEOUT_S = 300
# config.sh inside register-runner.sh (registration with GitHub).
RUNNER_CONFIG_TIMEOUT_S = 180
# The token request to api.github.com in register-runner.sh: normally 1 s.
HTTP_REQUEST_TIMEOUT_S = 30
# self-update.sh fetch attempts and the pauses between them.
UPDATE_FETCH_ATTEMPTS = 4
# self-update.sh --no-restart, worst case: every fetch attempt, the pauses
# (2 + 4 + 6 + 8 s), the fast-forward and a pip reinstall, plus one minute.
UPDATE_SCRIPT_TIMEOUT_S = (UPDATE_FETCH_ATTEMPTS * GIT_FETCH_TIMEOUT_S + 20
                           + GIT_CHECKOUT_TIMEOUT_S + PIP_INSTALL_TIMEOUT_S + 60)

# ── the rig lock ──────────────────────────────────────────────────────────────
# How long the CI sync (station/ci_sync.py) waits for the rig lock. A test run
# started from the UI takes about 7 min, with the extended checks about 8 min.
# 15 min covers one full run. The HIL job's own limit is 30 min, so a job that
# waited this long can still finish its run.
CI_SYNC_LOCK_WAIT_S = 900
# Pause between two attempts while waiting.
LOCK_POLL_S = 2
# How often the UI checks whether the checkout changed under it (a local
# git rev-parse).
CODE_WATCH_INTERVAL_S = 30


# After a time limit: how long a command gets to end after SIGTERM before
# SIGKILL. sudo passes SIGTERM on to the command it started; SIGKILL would end
# only sudo.
TERMINATE_GRACE_S = 5
# The reader thread of a script the UI started: time for its last lines.
STREAM_DRAIN_TIMEOUT_S = 5
# Pause between two checks for a command, or a systemd job, that is still
# there after its time limit.
LINGER_POLL_S = 5

_log = logging.getLogger("polykybd-ctnd")


def _default_log(msg: str) -> None:
    """To the journal (logging) and to the job log (stdout)."""
    _log.error(msg)
    print(msg, flush=True)


def _stop(proc) -> bool:
    """Ask a command that reached its time limit to end: SIGTERM, then
    SIGKILL. True when it has ended."""
    for send in (proc.terminate, proc.kill):
        try:
            send()
        except OSError:
            pass   # PermissionError: a root process; or it has ended already
        try:
            proc.wait(timeout=TERMINATE_GRACE_S)
            return True
        except subprocess.TimeoutExpired:
            continue
    return proc.poll() is not None


def run_bounded(argv, timeout, check=False, log=None, **kwargs):
    """``subprocess.run(argv, timeout=timeout)`` for a ``sudo`` command.

    The rule: a time limit never lets the caller continue while the command
    may still run. The callers hold the rig lock, and a root ``picotool load``
    that still writes while the next run starts is worse than a run that
    waits. So after the limit the command gets SIGTERM, then SIGKILL. A child
    of ``sudo`` runs as root and this user's signal can be refused; then this
    function logs one line with the command and its pid and waits until the
    command has really ended. Only then it raises subprocess.TimeoutExpired.
    The limit therefore turns a silent hang into a logged one, and the
    operation counts as failed when the command is gone.

    With ``check``, a non-zero exit raises subprocess.CalledProcessError, like
    ``subprocess.run``. A command that runs into the limit counts as failed
    also when it ends with exit 0 afterwards."""
    log = log or _default_log
    # Audit: every caller passes a literal argv list with no shell. The
    # variable parts are module constants, config.yaml values of the rig owner
    # (hub location, port number), a firmware path that _selected_firmware()
    # confined to FIRMWARE_DIR, and bus/address integers parsed from lsusb.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    proc = subprocess.Popen(argv, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if not _stop(proc):
            log(f"[rig] '{' '.join(map(str, argv))}' (pid {proc.pid}) reached its time limit "
                f"of {timeout:g} s and could not be stopped. The rig stays locked until it "
                f"has ended. To end it by hand: sudo kill {proc.pid}")
            while proc.poll() is None:
                time.sleep(LINGER_POLL_S)
            log(f"[rig] pid {proc.pid} has ended")
        _close_pipes(proc)
        raise
    except BaseException:
        _stop(proc)
        _close_pipes(proc)
        raise
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, output=out, stderr=err)
    # Audit: CompletedProcess is a result object. It starts no process.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _close_pipes(proc) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass

# SPDX-License-Identifier: GPL-2.0-only
"""Sync the installed station to ``origin/main`` before a CI job, under the rig lock.

    cd /opt/polykybd-ctnd && venv/bin/python -u -m station.ci_sync [--lock-wait SECONDS]

The CI jobs run the installed checkout, and this step forces it to the current
ctnd ``main`` first. The checkout is also the code a run started from the UI
executes, and the code ``scripts/self-update.sh`` replaces. So the sync holds
the rig lock (``station/rig_lock.py``) while it changes files:

* The lock is free: sync at once.
* The lock is held (a UI run, or self-update.sh): wait up to
  ``CI_SYNC_LOCK_WAIT_S`` (or ``--lock-wait``), then exit 1 with a message that names the holder.
  The job fails; re-run it when the rig is free.

A failed fetch does not fail the job: the run continues on the installed code,
with a WARNING line. A failed checkout is done a second time. When that fails
too, the job fails (exit 1) and ``var/checkout-broken`` marks the checkout,
because the files can then be a mix of two commits. ``var/requirements-installed``
holds the requirements.txt blob of the last pip install that succeeded. pip
runs whenever the checked-out file differs from it; a failed install fails the
job, and the next sync installs again.

This module does not restart the UI service. The UI compares its start commit
with the checkout and restarts itself when the rig is free (``station/ui/app.py``,
``_code_watch_once``), which is after the CI job has ended.

Everything is imported at the top: the checkout replaces this file while it runs.
"""
import argparse
import math
import os
import subprocess
import sys
from pathlib import Path

from . import rig_lock
from .timeouts import (
    CI_SYNC_LOCK_WAIT_S, GIT_CHECKOUT_TIMEOUT_S, GIT_FETCH_TIMEOUT_S,
    GIT_LOCAL_TIMEOUT_S, LOCK_POLL_S, PIP_INSTALL_TIMEOUT_S,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXIT_OK = 0
EXIT_FAILED = 1

# State files under the checkout (var/ is not tracked). scripts/self-update.sh
# and station/ui/app.py use the same requirements-installed path;
# station/ui/app.py reads checkout-broken.
REQ_INSTALLED = "var/requirements-installed"
CHECKOUT_BROKEN = "var/checkout-broken"


def _git(repo: Path, *args: str, timeout: float):
    """(exit code, stdout). Exit code None means the call ran into its time
    limit or could not start."""
    try:
        res = subprocess.run(["git", "-C", str(repo), *args],
                             capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"no answer within {timeout:.0f} s"
    except OSError as exc:
        return None, str(exc)
    return res.returncode, (res.stdout.strip() or res.stderr.strip())


def req_blob(repo: Path):
    """The blob id of requirements.txt in the commit that is checked out.
    "" when the commit has no requirements.txt (git answers with exit 1).
    None when git could not say: its time limit, or another error. The
    callers must not read None as "no file"."""
    rc, out = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD:requirements.txt",
                   timeout=GIT_LOCAL_TIMEOUT_S)
    if rc == 0:
        return out
    return "" if rc == 1 else None


def installed_requirements(repo: Path) -> str:
    """The requirements.txt blob id of the last pip install that succeeded
    (``var/requirements-installed``), or "" when none is recorded."""
    try:
        return (repo / REQ_INSTALLED).read_text().strip()
    except (OSError, ValueError):
        return ""    # ValueError: not UTF-8, so not a record of an install


def _pip_install(repo: Path, blob: str, log) -> bool:
    """Install requirements.txt into the venv. True when pip succeeded and
    the record was written; only then ``var/requirements-installed`` gets the blob id. So an install that
    failed, or was cut off, is done again by the next sync (and by
    scripts/self-update.sh, which uses the same file), also when
    requirements.txt does not change again."""
    pip = repo / "venv" / "bin" / "pip"
    state = repo / REQ_INSTALLED
    # Remove the record before pip starts. A pip that changed some packages and
    # then failed leaves a venv that matches no requirements.txt, also not the
    # one of the old record: a later checkout back to that file must install.
    try:
        state.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log(f"ERROR: cannot remove {state} ({exc}); not installing over a record that "
            "would stay valid after a failed install")
        return False
    try:
        # Audit: a literal argv with no shell. Both paths are built from the
        # location of this checkout; no input from the network or the CI job
        # reaches them.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        res = subprocess.run([str(pip), "install", "-q", "-r",
                              str(repo / "requirements.txt")],
                             timeout=PIP_INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log(f"ERROR: pip install did not end within {PIP_INSTALL_TIMEOUT_S} s")
        return False
    except OSError as exc:
        log(f"ERROR: could not run pip ({exc})")
        return False
    if res.returncode != 0:
        log(f"ERROR: pip install failed (exit {res.returncode})")
        return False
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(blob + "\n")
    except OSError as exc:
        # Not a success: the UI refuses runs without the record, and the
        # updater would install and restart again at every run.
        log(f"ERROR: pip succeeded, but {state} cannot be written ({exc}); "
            "the install is not recorded. Make var/ writable for the station user.")
        return False
    return True


def _git_running(repo: Path, proc: str = "/proc") -> bool:
    """True when a git process works in this checkout (its working directory
    is inside it, or its command line names it), and True whenever that cannot
    be ruled out: the process list cannot be read, or a process cannot be
    inspected (a git of another user, whose working directory this user may
    not read). Only a process that has ended in the meantime is skipped."""
    root = str(repo.resolve())
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return True
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = f.read().decode("utf-8", "replace").split("\0")
            if not os.path.basename(argv[0]).startswith("git"):
                continue    # also a kernel thread: its command line is empty
            if any(root in a for a in argv[1:]):
                return True
            cwd = os.path.realpath(os.readlink(os.path.join(proc, pid, "cwd")))
            if cwd == root or cwd.startswith(root + os.sep):
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue        # ended between the listing and the read
        except OSError:
            return True     # cannot be inspected: do not rule it out
    return False


def _lock_id(lock: Path):
    """What identifies one index.lock file, or None when there is none."""
    try:
        st = lock.stat()
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _remove_stale_index_lock(repo: Path, log) -> bool:
    """Remove ``.git/index.lock`` when no git process works in the checkout.

    A git that was killed at its time limit cannot remove its lock, and every
    later checkout then fails. Called only while this process holds the rig
    lock. The lock stays when a git process works in the checkout, or when
    that cannot be ruled out; the checkout then fails and so does the sync.

    The file is moved aside and compared before it is deleted. If a git
    process created a new lock after the scan, the file that was moved is that
    new one: it is linked back. A lock of a running git is never deleted: when
    it cannot be linked back (a second git made a lock in the meantime), the
    moved file stays where it is and this function returns False. The caller
    then stops without a checkout. True in every other case."""
    lock = repo / ".git" / "index.lock"
    before = _lock_id(lock)
    if before is None:
        return True
    if _git_running(repo):
        log(f"WARNING: {lock} exists and a git process works in the checkout, or one "
            "cannot be inspected; not removing it")
        return True
    aside = lock.with_name(f"index.lock.stale.{os.getpid()}")
    try:
        os.rename(lock, aside)
    except OSError as exc:
        log(f"WARNING: cannot remove {lock} ({exc})")
        return True
    if _lock_id(aside) != before:
        # Not the file that was examined: a git process made it after the scan.
        try:
            os.link(aside, lock)      # fails when there is a lock again
        except OSError as exc:
            log(f"ERROR: {lock} was replaced by a git process during the check and "
                f"cannot be put back ({exc}). It is kept as {aside}. Two git processes "
                "work in the checkout; not checking out.")
            return False
        try:
            os.unlink(aside)          # the second name only; the lock exists again
        except OSError:
            pass
        log(f"WARNING: {lock} was replaced by a git process during the check; left in place")
        return True
    try:
        os.unlink(aside)
        log(f"[ci-sync] removed {lock}, left by a git process that has ended")
    except OSError as exc:
        log(f"WARNING: cannot remove {aside} ({exc})")
    return True


def sync(repo: Path = REPO_ROOT, branch: str = "main", log=print,
         lock_path: Path | None = None,
         lock_wait_s: float = CI_SYNC_LOCK_WAIT_S,
         lock_poll_s: float = LOCK_POLL_S) -> int:
    """Run the sync. Returns the process exit code."""
    if not (repo / ".git").exists():
        log(f"WARNING: {repo} is not a git checkout; running the installed station as it is")
        return EXIT_OK

    lock_path = lock_path or repo / "var" / "rig.lock"
    try:
        fd = rig_lock.acquire_timeout(lock_wait_s, log=log, path=lock_path,
                                      poll_s=lock_poll_s, what="ci-sync")
    except OSError as exc:
        log(f"ERROR: cannot open the rig lock {lock_path} ({exc}); the station code is NOT synced")
        return EXIT_FAILED
    if fd is None:
        who = rig_lock.holder(lock_path)
        log(f"ERROR: the rig lock {lock_path} was still held after {lock_wait_s:.0f} s"
            + (f" by: {who}" if who else "") + ".")
        log("ERROR: the station code is NOT synced and this job stops here, so it cannot "
            "change the code under a run started from the station UI.")
        log("ERROR: re-run this job when that run has finished. If nothing runs on the "
            f"rig, find the holder with: sudo fuser -v {lock_path}")
        return EXIT_FAILED

    try:
        return _sync_locked(repo, branch, log)
    finally:
        rig_lock.release(fd)


def _checkout(repo: Path, branch: str, log) -> bool:
    """Force the checkout to origin/<branch>. True when the files are that
    commit. A failed or cut-off checkout can leave files of two commits, so it
    is done a second time. When that fails too, ``var/checkout-broken`` is
    written before the rig lock is released: the UI then refuses runs and does
    not restart on these files, and this job fails. The next sync that
    succeeds removes the file."""
    marker = repo / CHECKOUT_BROKEN
    # A lock left by a checkout that an earlier sync had to kill.
    if not _remove_stale_index_lock(repo, log):
        log("ERROR: the station code is NOT synced (nothing was changed). This job stops here.")
        return False
    for attempt in (1, 2):
        rc, out = _git(repo, "checkout", "-q", "-f", "-B", branch, f"origin/{branch}",
                       timeout=GIT_CHECKOUT_TIMEOUT_S)
        if rc == 0:
            if attempt == 2:
                log("[ci-sync] the second checkout succeeded; the files are consistent")
            try:
                marker.unlink()
            except OSError:
                pass
            return True
        log(f"WARNING: git checkout of origin/{branch} failed "
            f"({out or f'exit {rc}'}), attempt {attempt} of 2")
        if not _remove_stale_index_lock(repo, log):
            break
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"git checkout of origin/{branch} failed; "
                          "the files can be a mix of two commits\n")
    except OSError as exc:
        log(f"ERROR: cannot write {marker} ({exc})")
    log(f"ERROR: could not check out origin/{branch}. The checkout can hold files of two "
        f"commits. {CHECKOUT_BROKEN} marks it: the station UI refuses runs and does not "
        "restart until a sync succeeds. This job stops here.")
    return False


def _sync_locked(repo: Path, branch: str, log) -> int:
    rc, before = _git(repo, "rev-parse", "--short", "HEAD", timeout=GIT_LOCAL_TIMEOUT_S)
    if rc != 0:
        before = "none"
    broken = (repo / CHECKOUT_BROKEN).exists()

    rc, out = _git(repo, "fetch", "--quiet", "origin", branch, timeout=GIT_FETCH_TIMEOUT_S)
    if rc != 0:
        if not broken:
            log(f"WARNING: could not fetch origin/{branch} ({out or f'exit {rc}'}); "
                "running the installed station as it is")
            return _pip_if_needed(repo, log)
        log(f"WARNING: could not fetch origin/{branch} ({out or f'exit {rc}'}); an earlier "
            f"checkout failed ({CHECKOUT_BROKEN}), so the last fetched commit is checked out")

    if not _checkout(repo, branch, log):
        return EXIT_FAILED

    rc, after = _git(repo, "rev-parse", "--short", "HEAD", timeout=GIT_LOCAL_TIMEOUT_S)
    if rc != 0:
        after = "unknown"
    log(f"station synced to origin/{branch}: {before} -> {after}")
    if before != after:
        log("[ci-sync] the station UI restarts itself when the rig is free, "
            "if the sync changed its code")
    return _pip_if_needed(repo, log)


def _pip_if_needed(repo: Path, log) -> int:
    """Install the requirements when the checked-out requirements.txt is not
    the one of the last install that succeeded."""
    blob = req_blob(repo)
    if blob is None:
        log("ERROR: git could not read requirements.txt of the checkout, so it is not "
            "known whether the station dependencies are installed. This job stops here.")
        return EXIT_FAILED
    if not blob or blob == installed_requirements(repo):
        return EXIT_OK
    # pip reads the file, and the record gets the id of the committed one. After
    # a checkout they are the same. After a failed fetch there was no checkout,
    # and the file can have a local change.
    rc, file_id = _git(repo, "hash-object", "--", str(repo / "requirements.txt"),
                       timeout=GIT_LOCAL_TIMEOUT_S)
    if rc != 0 or file_id != blob:
        log("ERROR: requirements.txt in the checkout is not the committed file (a local "
            "change), so it is not installed. This job stops here. To undo the change: "
            f"git -C {repo} checkout -- requirements.txt")
        return EXIT_FAILED
    log("[ci-sync] requirements.txt is not the one that was last installed: "
        "installing the station dependencies")
    if _pip_install(repo, blob, log):
        return EXIT_OK
    log("ERROR: the station dependencies do NOT match requirements.txt. This job stops "
        "here, the station UI does not restart on this code, and the next sync installs "
        "again.")
    return EXIT_FAILED


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--branch", default="main",
                    help="branch of origin to sync to (default: main)")
    ap.add_argument("--lock-wait", type=float, default=CI_SYNC_LOCK_WAIT_S, metavar="SECONDS",
                    help="how long to wait for the rig lock (default: %(default)s). "
                         "Keep it below the job's own time limit, so the job ends with "
                         "the message of this step and not with a cancelled job.")
    args = ap.parse_args(argv)
    if not math.isfinite(args.lock_wait) or args.lock_wait < 0:
        ap.error("--lock-wait must be a finite number of seconds, 0 or more")

    def log(msg):
        print(msg, flush=True)

    return sync(branch=args.branch, log=log, lock_wait_s=args.lock_wait)


if __name__ == "__main__":
    sys.exit(main())

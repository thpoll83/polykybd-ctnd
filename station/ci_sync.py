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
with a WARNING line. A checkout that ran into its time limit does fail the job
(exit 1), because the files can then be a mix of two commits.

This module does not restart the UI service. The UI compares its start commit
with the checkout and restarts itself when the rig is free (``station/ui/app.py``,
``_code_watch_once``), which is after the CI job has ended.

Everything is imported at the top: the checkout replaces this file while it runs.
"""
import argparse
import hashlib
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


def _req_hash(repo: Path) -> str:
    try:
        return hashlib.sha1((repo / "requirements.txt").read_bytes()).hexdigest()
    except OSError:
        return ""


def _pip_install(repo: Path, log) -> None:
    pip = repo / "venv" / "bin" / "pip"
    log("[ci-sync] requirements.txt changed: reinstalling station dependencies")
    try:
        res = subprocess.run([str(pip), "install", "-q", "-r",
                              str(repo / "requirements.txt")],
                             timeout=PIP_INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log(f"WARNING: pip install did not end within {PIP_INSTALL_TIMEOUT_S} s; "
            "continuing with the installed dependencies")
        return
    except OSError as exc:
        log(f"WARNING: could not run pip ({exc}); continuing with the installed dependencies")
        return
    if res.returncode != 0:
        log(f"WARNING: pip install failed (exit {res.returncode}); "
            "continuing with the installed dependencies")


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


def _sync_locked(repo: Path, branch: str, log) -> int:
    rc, before = _git(repo, "rev-parse", "--short", "HEAD", timeout=GIT_LOCAL_TIMEOUT_S)
    if rc != 0:
        before = "none"
    req_before = _req_hash(repo)

    rc, out = _git(repo, "fetch", "--quiet", "origin", branch, timeout=GIT_FETCH_TIMEOUT_S)
    if rc != 0:
        log(f"WARNING: could not fetch origin/{branch} ({out or f'exit {rc}'}); "
            "running the installed station as it is")
        return EXIT_OK

    rc, out = _git(repo, "checkout", "-q", "-f", "-B", branch, f"origin/{branch}",
                   timeout=GIT_CHECKOUT_TIMEOUT_S)
    if rc is None:
        log(f"ERROR: git checkout of origin/{branch} did not end ({out}). The checkout "
            "can hold files of two commits; the next sync repairs it. This job stops here.")
        return EXIT_FAILED
    if rc != 0:
        log(f"WARNING: could not check out origin/{branch} ({out or f'exit {rc}'}); "
            "running the installed station as it is")
        return EXIT_OK

    rc, after = _git(repo, "rev-parse", "--short", "HEAD", timeout=GIT_LOCAL_TIMEOUT_S)
    if rc != 0:
        after = "unknown"
    log(f"station synced to origin/{branch}: {before} -> {after}")
    if before != after:
        log("[ci-sync] the station UI restarts itself when the rig is free, "
            "if the sync changed its code")

    if _req_hash(repo) != req_before:
        _pip_install(repo, log)
    return EXIT_OK


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--branch", default="main",
                    help="branch of origin to sync to (default: main)")
    ap.add_argument("--lock-wait", type=float, default=CI_SYNC_LOCK_WAIT_S, metavar="SECONDS",
                    help="how long to wait for the rig lock (default: %(default)s). "
                         "Keep it below the job's own time limit, so the job ends with "
                         "the message of this step and not with a cancelled job.")
    args = ap.parse_args(argv)
    if args.lock_wait < 0:
        ap.error("--lock-wait must not be negative")

    def log(msg):
        print(msg, flush=True)

    return sync(branch=args.branch, log=log, lock_wait_s=args.lock_wait)


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: GPL-2.0-only
"""Offline tests for scripts/self-update.sh.

The script works on the checkout it is in, so each test builds a small git
checkout with its own `origin` and runs a copy of the script from there. A fake
`curl` answers the /status request and a fake `sudo` records the restart, both
first on PATH. The rig lock is the real one (station/rig_lock.py), held by a
second process the way a CI job holds it.
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from station import rig_lock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "self-update.sh"
RESTART = "systemctl restart polykybd-ctnd.service"

FAKE_CURL = """#!/usr/bin/env bash
[[ -n "${FAKE_STATUS:-}" ]] || exit 7
printf '{"status": "%s"}' "$FAKE_STATUS"
"""

# Records its arguments (without -n), then exits with $FAKE_SUDO_RC.
FAKE_SUDO = """#!/usr/bin/env bash
[[ "$1" == "-n" ]] && shift
printf '%s\\n' "$*" >> "$FAKE_LOG"
exit "${FAKE_SUDO_RC:-0}"
"""

# Holds the rig lock like `python -m station.test_runner` until stdin closes.
HOLDER = """
import sys
from pathlib import Path
from station import rig_lock
fd = rig_lock.try_acquire(Path(sys.argv[1]))
print("locked" if fd is not None else "refused", flush=True)
sys.stdin.read()
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("flock"),
                     "needs git and flock(1)")
class SelfUpdateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in (("curl", FAKE_CURL), ("sudo", FAKE_SUDO)):
            f = self.bin / name
            f.write_text(body)
            f.chmod(f.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.log = tmp / "sudo.log"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "idle",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        # upstream: where new commits are made. origin: what the rig fetches.
        self.origin = tmp / "origin.git"
        self.upstream = tmp / "upstream"
        self.repo = tmp / "repo"
        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "init", "-q", "-b", "main", str(self.upstream))
        self.git(self.upstream, "remote", "add", "origin", str(self.origin))
        self.commit("first")
        self.git(tmp, "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / "scripts").mkdir()
        shutil.copy(SCRIPT, self.repo / "scripts" / "self-update.sh")
        self.lock = self.repo / "var" / "rig.lock"
        self.stamp = self.repo / "var" / "service-restart.commit"

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        """A new commit on origin/main."""
        (self.upstream / "file.txt").write_text(text)
        self.git(self.upstream, "add", "file.txt")
        self.git(self.upstream, "commit", "-q", "-m", text)
        self.git(self.upstream, "push", "-q", "origin", "main")
        return self.git(self.upstream, "rev-parse", "HEAD")

    def head(self):
        return self.git(self.repo, "rev-parse", "HEAD")

    def set_stamp(self, commit):
        self.stamp.parent.mkdir(exist_ok=True)
        self.stamp.write_text(commit + "\n")

    def read_stamp(self):
        return self.stamp.read_text().strip() if self.stamp.exists() else None

    def run_update(self, *args, **env):
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "self-update.sh"), *args],
            env={**self.env, **env}, capture_output=True, text=True, timeout=60,
        )

    def restarts(self):
        if not self.log.exists():
            return 0
        lines = self.log.read_text().splitlines()
        self.assertEqual(set(lines), {RESTART})
        return len(lines)

    def hold_lock(self):
        """Take the rig lock in a second process until the test ends."""
        proc = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(self.lock)], cwd=ROOT,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

        def stop():
            proc.stdin.close()
            proc.wait(timeout=10)
            proc.stdout.close()
        self.addCleanup(stop)
        self.assertEqual(proc.stdout.readline().strip(), "locked")

    # ── the script and the station agree on the lock ──────────────────────────

    def test_lock_file_is_the_station_rig_lock(self):
        self.assertEqual(rig_lock.LOCK_PATH, ROOT / "var" / "rig.lock")
        self.assertIn('LOCK_FILE="$REPO_DIR/var/rig.lock"', SCRIPT.read_text())

    # ── behind origin ─────────────────────────────────────────────────────────

    def test_behind_and_idle_applies_and_restarts(self):
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.read_stamp(), new)

    def test_ui_unreachable_counts_as_idle(self):
        new = self.commit("second")
        r = self.run_update(FAKE_STATUS="")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    def test_behind_defers_while_the_ui_reports_a_run(self):
        old = self.head()
        self.commit("second")
        r = self.run_update(FAKE_STATUS="testing")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("station busy", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)

    def test_behind_defers_while_the_rig_lock_is_held(self):
        old = self.head()
        self.commit("second")
        self.hold_lock()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rig lock held", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)
        self.assertIsNone(self.read_stamp())

    def test_free_lock_file_does_not_defer(self):
        """A lock file left by an earlier run, with no holder, is not busy."""
        fd = rig_lock.try_acquire(self.lock)
        rig_lock.release(fd)
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    def test_holds_the_rig_lock_while_it_restarts(self):
        """The fake sudo asks for the lock during the restart and is refused."""
        probe = self.repo / "var" / "probe"
        sudo = self.bin / "sudo"
        sudo.write_text(FAKE_SUDO.replace(
            'exit "', f'flock -n "{self.lock}" true 9<&- ; echo $? > "{probe}"\nexit "'))
        self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(probe.read_text().strip(), "1")
        # Released again when the script has ended.
        fd = rig_lock.try_acquire(self.lock)
        self.assertIsNotNone(fd)
        rig_lock.release(fd)

    def test_check_reports_behind_without_applying(self):
        old = self.head()
        self.commit("second")
        r = self.run_update("--check")
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)

    def test_no_restart_applies_and_records_nothing(self):
        new = self.commit("second")
        r = self.run_update("--no-restart")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 0)
        self.assertIsNone(self.read_stamp())

    def test_failed_restart_is_not_recorded(self):
        self.commit("second")
        r = self.run_update(FAKE_SUDO_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIsNone(self.read_stamp())
        self.assertFalse(self.stamp.with_name(self.stamp.name + ".new").exists())

    # ── up to date with origin ────────────────────────────────────────────────

    def test_up_to_date_and_restart_recorded_does_nothing(self):
        self.set_stamp(self.head())
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 0)

    def test_checkout_moved_by_ci_sync_restarts_the_service(self):
        """The CI job moves the checkout to origin/main and restarts nothing."""
        self.set_stamp(self.head())
        new = self.commit("second")
        self.git(self.repo, "fetch", "-q", "origin", "main")
        self.git(self.repo, "checkout", "-q", "-f", "-B", "main", "origin/main")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.read_stamp(), new)
        # The next cycle has nothing to do.
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)

    def test_no_recorded_restart_restarts_once(self):
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.read_stamp(), self.head())

    def test_stale_service_waits_for_the_rig_lock(self):
        self.set_stamp("0" * 40)
        self.hold_lock()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rig lock held", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertEqual(self.read_stamp(), "0" * 40)

    def test_stale_service_waits_for_the_ui_run(self):
        self.set_stamp("0" * 40)
        r = self.run_update(FAKE_STATUS="flashing")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 0)

    def test_check_and_no_restart_never_restart_when_up_to_date(self):
        self.set_stamp("0" * 40)
        for flag in ("--check", "--no-restart"):
            with self.subTest(flag=flag):
                r = self.run_update(flag)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.restarts(), 0)
                self.assertEqual(self.read_stamp(), "0" * 40)

    def test_stale_service_failed_restart_keeps_the_old_record(self):
        self.set_stamp("0" * 40)
        r = self.run_update(FAKE_SUDO_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.read_stamp(), "0" * 40)


if __name__ == "__main__":
    unittest.main()

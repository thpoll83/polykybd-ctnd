# SPDX-License-Identifier: GPL-2.0-only
"""Offline tests for scripts/self-update.sh.

The script works on the checkout it is in, so each test builds a small git
checkout with its own `origin` and runs a copy of the script from there. A fake
`curl` answers the /status request and a fake `sudo` records the restart, both
first on PATH. The rig lock is the real one (station/rig_lock.py), held by a
second process the way a CI job holds it. The process list the script searches
for a CI job is an empty directory (CTND_PROC_DIR), because these tests also run
inside a CI job.
"""

import os
import re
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
        self.proc = tmp / "proc"
        self.proc.mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "idle",
            "CTND_PROC_DIR": str(self.proc),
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

    def run_update(self, *args, repo=None, **env):
        return subprocess.run(
            ["bash", str((repo or self.repo) / "scripts" / "self-update.sh"), *args],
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
        self.assertIn('LOCK_FILE="$REPO_PHYS/var/rig.lock"', SCRIPT.read_text())

    # ── behind origin ─────────────────────────────────────────────────────────

    def test_behind_and_idle_applies_and_restarts(self):
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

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

    def test_symlinked_checkout_sees_the_held_lock(self):
        """The script is started through a symlink to the checkout. The station
        takes the lock under the physical path."""
        link = Path(self._tmp.name) / "link"
        link.symlink_to(self.repo, target_is_directory=True)
        old = self.head()
        self.commit("second")
        self.hold_lock()
        r = self.run_update(repo=link)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rig lock held", r.stdout)
        self.assertNotIn(str(link), r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)

    # ── the lock cannot be checked: continue, and say so ──────────────────────

    def test_without_flock_it_applies_and_logs_a_warning(self):
        """PATH holds only the tools the script needs, and no flock."""
        only = Path(self._tmp.name) / "only"
        only.mkdir()
        for tool in ("bash", "git", "dirname", "sed", "grep", "head", "sleep", "mkdir",
                     "timeout"):
            (only / tool).symlink_to(shutil.which(tool))
        for fake in ("curl", "sudo"):
            (only / fake).symlink_to(self.bin / fake)
        new = self.commit("second")
        self.hold_lock()
        r = self.run_update(PATH=str(only))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("flock is not installed — the rig lock is NOT checked", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    def test_unopenable_lock_file_applies_and_logs_a_warning(self):
        """var is a file, so var/rig.lock cannot be created or opened."""
        (self.repo / "var").write_text("")
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"cannot open {self.lock} — the rig lock is NOT checked", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    def test_flock_error_applies_and_logs_a_warning(self):
        """flock ends with an exit code that does not mean "held"."""
        fake = self.bin / "flock"
        fake.write_text("#!/usr/bin/env bash\nexit 1\n")
        fake.chmod(0o755)
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("failed (exit 1) — the rig lock is NOT held", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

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

    def test_no_restart_applies_without_a_restart(self):
        new = self.commit("second")
        r = self.run_update("--no-restart")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 0)

    def test_failed_restart_exits_1(self):
        new = self.commit("second")
        r = self.run_update(FAKE_SUDO_RC="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)

    # ── a CI job between two of its steps ─────────────────────────────────────

    def add_process(self, pid, cmdline):
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(cmdline)

    def test_behind_defers_while_a_ci_job_runs(self):
        """The runner's job process exists; nothing holds the rig lock."""
        old = self.head()
        self.commit("second")
        self.add_process(41, b"/usr/bin/python3\0-m\0station.ui.app\0")
        self.add_process(42, b"/home/pi/actions-runner/bin/Runner.Worker\0spawnclient\0")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("a CI job is running on the rig", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)

    def test_other_processes_do_not_defer(self):
        new = self.commit("second")
        self.add_process(41, b"/usr/bin/python3\0-m\0station.ui.app\0")
        self.add_process(42, b"/home/pi/actions-runner/bin/Runner.Listener\0run\0")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    # ── calls that hang ───────────────────────────────────────────────────────

    def shorten(self, name, seconds):
        """Set one time limit in the copy of the script."""
        script = self.repo / "scripts" / "self-update.sh"
        text = script.read_text()
        self.assertEqual(text.count(f"\n{name}="), 1)
        script.write_text(re.sub(rf"\n{name}=\d+", f"\n{name}={seconds}", text))

    def test_a_fetch_that_hangs_is_stopped_and_tried_again(self):
        """The first `git fetch` sleeps; the second attempt is the real git."""
        real = shutil.which("git")
        state = Path(self._tmp.name) / "fetch-hung"
        fake = self.bin / "git"
        fake.write_text(f"""#!/usr/bin/env bash
if [[ "$1" == "fetch" && ! -e "{state}" ]]; then
    touch "{state}"
    exec sleep 60
fi
exec "{real}" "$@"
""")
        fake.chmod(0o755)
        self.shorten("GIT_FETCH_TIMEOUT_S", 1)
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("git fetch gave no answer within 1 s (attempt 1)", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.restarts(), 1)

    def test_a_restart_that_hangs_ends_the_script_and_frees_the_lock(self):
        sudo = self.bin / "sudo"
        sudo.write_text(FAKE_SUDO.replace('exit "', 'exec sleep 20\nexit "'))
        self.shorten("SERVICE_RESTART_TIMEOUT_S", 1)
        new = self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("gave no answer within 1 s", r.stdout)
        self.assertEqual(self.head(), new)
        # The script has ended, so the lock is free, also when the restart
        # command could not be killed and still runs.
        fd = rig_lock.try_acquire(self.lock)
        self.assertIsNotNone(fd)
        rig_lock.release(fd)

    def test_the_restart_command_does_not_inherit_the_lock(self):
        """The fake sudo outlives the script. Without the lock descriptor it
        cannot keep the rig lock held."""
        sudo = self.bin / "sudo"
        probe = Path(self._tmp.name) / "fd9"
        sudo.write_text(FAKE_SUDO.replace(
            'exit "', f'[[ -e /proc/$$/fd/9 ]] && echo open > "{probe}" || echo closed > "{probe}"\nexit "'))
        self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(probe.read_text().strip(), "closed")

    # ── up to date with origin ────────────────────────────────────────────────

    def test_up_to_date_does_nothing(self):
        for args in ((), ("--check",), ("--no-restart",)):
            with self.subTest(args=args):
                r = self.run_update(*args)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("up to date", r.stdout)
                self.assertEqual(self.restarts(), 0)
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()

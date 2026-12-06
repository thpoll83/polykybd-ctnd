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
import time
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

# Answers `systemctl show -p Job --value <unit>`: the job id in the file
# $FAKE_JOB_FILE (no file: no job). Each call removes one line of the file, so
# a job "ends" after as many queries as the file has lines.
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
f="${FAKE_JOB_FILE:-}"
[[ -n "$f" && -s "$f" ]] || exit 0
head -1 "$f"
sed -i 1d "$f"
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
        for name, body in (("curl", FAKE_CURL), ("sudo", FAKE_SUDO),
                           ("systemctl", FAKE_SYSTEMCTL)):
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
                     "timeout", "rm"):
            (only / tool).symlink_to(shutil.which(tool))
        for fake in ("curl", "sudo", "systemctl"):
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

    def test_the_lock_stays_held_while_systemd_still_has_the_restart_job(self):
        """The restart reached its limit, and systemd reports a job for two
        more queries. The script must hold the rig lock during that time."""
        sudo = self.bin / "sudo"
        sudo.write_text(FAKE_SUDO.replace('exit "', 'exec sleep 20\nexit "'))
        self.shorten("SERVICE_RESTART_TIMEOUT_S", 1)
        self.shorten("LINGER_POLL_S", 1)
        jobs = Path(self._tmp.name) / "jobs"
        jobs.write_text("4711\n4711\n")
        self.commit("second")
        proc = subprocess.Popen(
            ["bash", str(self.repo / "scripts" / "self-update.sh")],
            env={**self.env, "FAKE_JOB_FILE": str(jobs)},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(proc.stdout.close)
        held_during_job = None
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline:
            if jobs.read_text().count("\n") == 1:      # one query answered
                fd = rig_lock.try_acquire(self.lock)
                held_during_job = fd is None
                rig_lock.release(fd)
                break
            time.sleep(0.05)
        out = proc.communicate(timeout=30)[0]
        self.assertEqual(proc.returncode, 1, out)
        self.assertIs(held_during_job, True, out)
        self.assertIn("the rig lock stays held until systemd has no restart job", out)
        self.assertEqual(jobs.read_text(), "")
        fd = rig_lock.try_acquire(self.lock)
        self.assertIsNotNone(fd)
        rig_lock.release(fd)

    def test_local_git_calls_have_a_time_limit(self):
        """Every git call of the script is a fetch or merge under `timeout`, or
        goes through git_local."""
        code = [ln.split("#")[0] for ln in SCRIPT.read_text().splitlines()
                if not ln.lstrip().startswith("#")]
        bare = [ln for ln in code
                if re.search(r"(^|[\s(|;&])git\s+(-\S+\s+)*[a-z]", ln)
                and "timeout " not in ln and "log " not in ln and "git_local()" not in ln]
        self.assertEqual(bare, [])
        self.assertIn('git_local() { timeout "$GIT_LOCAL_TIMEOUT_S" git "$@"; }',
                      SCRIPT.read_text())

    def test_a_local_git_call_that_hangs_ends_the_script(self):
        self.commit("second")    # before the fake git: the test calls git too
        real = shutil.which("git")
        fake = self.bin / "git"
        fake.write_text(f"""#!/usr/bin/env bash
[[ "$1" == "rev-parse" ]] && exec sleep 60
exec "{real}" "$@"
""")
        fake.chmod(0o755)
        self.shorten("GIT_LOCAL_TIMEOUT_S", 1)
        start = time.monotonic()
        r = self.run_update()
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(r.returncode, 124, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 0)

    # ── the fetched commit ────────────────────────────────────────────────────

    def test_another_fetch_cannot_change_the_commit_that_is_applied(self):
        """A second fetch (the CI sync fetches main) replaces FETCH_HEAD right
        after the script's own fetch. The script tracks `side`."""
        self.git(self.upstream, "checkout", "-q", "-b", "side")
        (self.upstream / "side.txt").write_text("side")
        self.git(self.upstream, "add", "side.txt")
        self.git(self.upstream, "commit", "-q", "-m", "side")
        self.git(self.upstream, "push", "-q", "origin", "side")
        side = self.git(self.upstream, "rev-parse", "HEAD")
        self.git(self.upstream, "checkout", "-q", "main")
        main_new = self.commit("main moves on")
        self.git(self.repo, "fetch", "-q", "origin", "side")
        self.git(self.repo, "checkout", "-q", "-b", "side", "origin/side~1")
        real = shutil.which("git")
        fake = self.bin / "git"
        fake.write_text(f"""#!/usr/bin/env bash
"{real}" "$@"
rc=$?
if [[ "$1" == "fetch" ]]; then "{real}" fetch --quiet origin main; fi
exit $rc
""")
        fake.chmod(0o755)
        script = self.repo / "scripts" / "self-update.sh"
        script.write_text(script.read_text().replace("\nBRANCH=main\n", "\nBRANCH=side\n", 1))
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), side)
        self.assertNotEqual(self.head(), main_new)

    # ── a dependency install that did not complete ────────────────────────────

    def fake_pip(self, body):
        pip = self.repo / "venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True, exist_ok=True)
        pip.write_text("#!/usr/bin/env bash\n" + body)
        pip.chmod(0o755)

    def commit_requirements(self, text):
        (self.upstream / "requirements.txt").write_text(text)
        self.git(self.upstream, "add", "requirements.txt")
        return self.commit(text)

    def installed(self):
        f = self.repo / "var" / "requirements-installed"
        return f.read_text().strip() if f.exists() else ""

    def blob(self):
        return self.git(self.repo, "rev-parse", "HEAD:requirements.txt")

    def test_a_record_that_cannot_be_written_is_a_failed_install(self):
        """pip succeeded, the record did not. No restart: with a silent
        success every later run would install and restart again."""
        record = self.repo / "var" / "requirements-installed"
        self.fake_pip(f'mkdir -p "{record}"\n')       # a directory: the write fails
        self.commit_requirements("flask\n")
        for _ in range(2):
            r = self.run_update()
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("the install is not recorded", r.stdout)
            self.assertIn("not restarting", r.stdout)
            self.assertEqual(self.restarts(), 0)
            record.rmdir()

    def test_failed_pip_does_not_restart_and_is_tried_again(self):
        self.fake_pip("exit 3\n")
        new = self.commit_requirements("flask\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pip install failed (exit 3)", r.stdout)
        self.assertIn("not restarting", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.installed(), "")
        self.assertEqual(self.restarts(), 0)
        # Up to date now. --check does not install; a normal run does.
        r = self.run_update("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is not the one that was last installed", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.fake_pip("exit 0\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.installed(), self.blob())
        self.assertEqual(self.restarts(), 1)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)

    def test_failed_install_then_a_revert_installs_again(self):
        ran = self.repo / "pip.log"
        self.fake_pip(f'echo x >> "{ran}"\n')
        self.commit_requirements("flask\n")
        self.assertEqual(self.run_update().returncode, 0)
        good = self.installed()
        self.assertEqual(good, self.blob())
        self.fake_pip("exit 3\n")
        self.commit_requirements("flask\npyyaml\n")
        self.assertEqual(self.run_update().returncode, 1)
        self.assertEqual(self.installed(), "")              # removed before pip ran
        self.fake_pip(f'echo x >> "{ran}"\n')
        self.commit_requirements("flask\n")                 # the revert
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.blob(), good)
        self.assertEqual(ran.read_text(), "x\nx\n")
        self.assertEqual(self.installed(), good)

    def fake_git(self, body):
        """A git on PATH that runs ``body`` first and then the real git.
        ``$real`` is the real git."""
        fake = self.bin / "git"
        fake.write_text(f'#!/usr/bin/env bash\nreal="{shutil.which("git")}"\n{body}\n'
                        'exec "$real" "$@"\n')
        fake.chmod(0o755)

    def test_a_failed_requirements_lookup_does_not_restart(self):
        """git gives no answer for HEAD:requirements.txt after the
        fast-forward. That is not "no requirements.txt": no restart."""
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        new = self.commit_requirements("flask\n")
        self.fake_git('for a in "$@"; do [[ "$a" == HEAD:requirements.txt ]] && exit 128; done')
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("git could not read requirements.txt of the checkout (exit 128)", r.stdout)
        self.assertEqual(self.head(), new)
        self.assertFalse(ran.exists())
        self.assertEqual(self.restarts(), 0)
        # The next run asks again, installs and restarts.
        (self.bin / "git").unlink()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(ran.exists())
        self.assertEqual(self.restarts(), 1)

    def test_a_local_change_of_requirements_is_not_installed(self):
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        self.commit_requirements("flask\npyyaml\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        (self.repo / "requirements.txt").write_text("flask\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("requirements.txt has a local change", r.stdout)
        self.assertFalse(ran.exists())
        self.assertEqual(self.installed(), "")
        self.assertEqual(self.restarts(), 0)

    def test_pending_install_waits_while_the_checkout_is_marked_incomplete(self):
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        self.commit_requirements("flask\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        marker = self.repo / "var" / "checkout-broken"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("x\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the checkout is marked incomplete", r.stdout)
        self.assertFalse(ran.exists())
        self.assertEqual(self.restarts(), 0)
        marker.unlink()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(ran.exists())
        self.assertEqual(self.restarts(), 1)

    def test_no_update_while_the_checkout_is_marked_incomplete(self):
        old = self.head()
        self.commit("second")
        marker = self.repo / "var" / "checkout-broken"
        marker.parent.mkdir(exist_ok=True)
        marker.write_text("x\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the checkout is marked incomplete", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)

    def _merge_that_writes_a_file_and_hangs(self):
        """`git merge` changes a tracked file, does not move HEAD, and sleeps
        past its time limit: a fast-forward that was cut off."""
        self.shorten("GIT_CHECKOUT_TIMEOUT_S", 2)
        return ('if [[ "$1" == merge ]]; then echo half > file.txt; exec sleep 30; fi')

    def test_a_fast_forward_at_its_time_limit_restores_the_old_files(self):
        old = self.head()
        self.commit("second")
        self.fake_git(self._merge_that_writes_a_file_and_hangs())
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("fast-forward gave no answer within 2 s", r.stdout)
        self.assertIn("are restored", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual((self.repo / "file.txt").read_text(), "first")
        self.assertFalse((self.repo / "var" / "checkout-broken").exists())
        self.assertEqual(self.restarts(), 0)

    def test_a_fast_forward_that_cannot_be_undone_marks_the_checkout(self):
        self.commit("second")
        self.fake_git(self._merge_that_writes_a_file_and_hangs()
                      + '\nif [[ "$1" == reset ]]; then echo "fatal: cannot" >&2; exit 128; fi')
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("could not restore the files", r.stdout)
        self.assertTrue((self.repo / "var" / "checkout-broken").exists())
        self.assertEqual(self.restarts(), 0)
        # The mark stops the next run before it changes anything.
        (self.bin / "git").unlink()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the checkout is marked incomplete", r.stdout)
        self.assertEqual(self.restarts(), 0)

    def test_a_cut_off_fast_forward_keeps_local_edits_and_marks_the_checkout(self):
        """A tracked file has a local edit, which a fast-forward keeps. A reset
        would remove it: no reset, the checkout is marked."""
        (self.upstream / "other.txt").write_text("one")
        self.git(self.upstream, "add", "other.txt")
        self.commit("second")
        self.git(self.repo, "pull", "-q", "origin", "main")
        (self.repo / "other.txt").write_text("a local edit")
        self.commit("third")
        self.fake_git(self._merge_that_writes_a_file_and_hangs()
                      + '\nif [[ "$1" == reset ]]; then touch reset-ran; fi')
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("tracked files have local edits", r.stdout)
        self.assertFalse((self.repo / "reset-ran").exists())
        self.assertEqual((self.repo / "other.txt").read_text(), "a local edit")
        self.assertTrue((self.repo / "var" / "checkout-broken").exists())
        self.assertEqual(self.restarts(), 0)

    def test_a_cut_off_fast_forward_keeps_staged_edits(self):
        """The edit is staged and the file in the working tree is the one of
        HEAD again: only the index differs. No reset."""
        (self.upstream / "other.txt").write_text("one")
        self.git(self.upstream, "add", "other.txt")
        self.commit("second")
        self.git(self.repo, "pull", "-q", "origin", "main")
        (self.repo / "other.txt").write_text("a staged edit")
        self.git(self.repo, "add", "other.txt")
        (self.repo / "other.txt").write_text("one")
        self.commit("third")
        self.fake_git(self._merge_that_writes_a_file_and_hangs()
                      + '\nif [[ "$1" == reset ]]; then touch reset-ran; fi')
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("tracked files have local edits", r.stdout)
        self.assertFalse((self.repo / "reset-ran").exists())
        self.assertEqual(self.git(self.repo, "show", ":other.txt"), "a staged edit")
        self.assertTrue((self.repo / "var" / "checkout-broken").exists())

    def test_no_reset_without_the_rig_lock(self):
        """flock(1) fails, so the script goes on without the lock. A cut-off
        fast-forward is then marked and not reset."""
        flock = self.bin / "flock"
        flock.write_text("#!/usr/bin/env bash\nexit 1\n")
        flock.chmod(0o755)
        self.commit("second")
        self.fake_git(self._merge_that_writes_a_file_and_hangs()
                      + '\nif [[ "$1" == reset ]]; then touch reset-ran; fi')
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("the rig lock is NOT held", r.stdout)
        self.assertIn("the rig lock is not held, so the files are not reset", r.stdout)
        self.assertFalse((self.repo / "reset-ran").exists())
        self.assertTrue((self.repo / "var" / "checkout-broken").exists())

    def test_the_restore_goes_to_the_commit_read_with_the_rig_lock(self):
        """A CI sync moves the checkout after the script read HEAD and before
        it took the rig lock (here: during the /status request). The files go
        back to the commit of the sync, not to the one read first."""
        first = self.head()
        second = self.commit("second")
        third = self.commit("third")
        curl = self.bin / "curl"
        curl.write_text(f'#!/usr/bin/env bash\n"{shutil.which("git")}" -C "{self.repo}" '
                        f'reset -q --hard {second}\n' + FAKE_CURL.split("\n", 1)[1])
        self.fake_git(self._merge_that_writes_a_file_and_hangs())
        r = self.run_update()
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("are restored", r.stdout)
        self.assertEqual(self.head(), second)
        self.assertNotEqual(self.head(), first)
        self.assertEqual((self.repo / "file.txt").read_text(), "second")
        self.assertNotEqual(third, second)

    def test_a_manual_control_defers_the_update_and_the_pending_install(self):
        """/status reports a manual control at work (it sets no status and
        takes no lock). No pull, no install, no restart."""
        curl = self.bin / "curl"
        curl.write_text('#!/usr/bin/env bash\n'
                        'printf \'{"manual_action":true,"status":"idle"}\'\n')
        old = self.head()
        self.commit("second")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("a manual control of the station UI is at work", r.stdout)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.restarts(), 0)
        # The same when the checkout is current and only an install is pending.
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        self.commit_requirements("flask\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("a manual control of the station UI is at work", r.stdout)
        self.assertFalse(ran.exists())
        self.assertEqual(self.restarts(), 0)
        # false does not defer.
        curl.write_text('#!/usr/bin/env bash\n'
                        'printf \'{"manual_action":false,"status":"idle"}\'\n')
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(ran.exists())
        self.assertEqual(self.restarts(), 1)

    def _status_answers(self, *answers):
        """A curl that gives one answer per request, and the last one again."""
        count = Path(self._tmp.name) / "status-requests"
        lines = "\n".join(f"    {n}) printf '%s' '{a}' ;;" for n, a in enumerate(answers))
        (self.bin / "curl").write_text(
            f'#!/usr/bin/env bash\nn=$(cat "{count}" 2>/dev/null || echo 0)\n'
            f'echo $((n + 1)) > "{count}"\ncase $n in\n{lines}\n'
            f"    *) printf '%s' '{answers[-1]}' ;;\nesac\n")
        return count

    BUSY = '{"manual_action":true,"status":"idle"}'
    FREE = '{"manual_action":false,"status":"idle"}'

    def test_a_control_that_starts_during_the_update_delays_the_restart(self):
        """The first /status request is free, the one directly before the
        restart is not. The code is updated, the restart waits for the next
        run, and that run restarts although the checkout is up to date."""
        new = self.commit("second")
        count = self._status_answers(self.FREE, self.BUSY)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(count.read_text().strip(), "2")
        self.assertIn("not restarting polykybd-ctnd.service now; the next run restarts it",
                      r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())
        # The control still works at the next run: nothing.
        self._status_answers(self.BUSY)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())
        # --check does not restart.
        self._status_answers(self.FREE)
        r = self.run_update("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 0)
        # Free: the restart is done and the file is removed.
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("an earlier run did not restart", r.stdout)
        self.assertEqual(self.restarts(), 1)
        self.assertFalse((self.repo / "var" / "restart-pending").exists())
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)

    def _second_status_request_exits(self, code):
        count = self.repo / "curl.count"
        (self.bin / "curl").write_text(
            f'#!/usr/bin/env bash\nn=$(cat "{count}" 2>/dev/null || echo 0)\n'
            f'echo $((n + 1)) > "{count}"\n'
            f"[ \"$n\" = 0 ] || exit {code}\nprintf '%s' '{self.FREE}'\n")

    def test_no_answer_before_the_restart_delays_it(self):
        """The UI answered the first request and not the second (curl exit
        28, its time limit): the service runs, and a control can be at work."""
        new = self.commit("second")
        self._second_status_request_exits(28)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("did not answer the /status request (curl exit 28)", r.stdout)
        self.assertIn("not restarting polykybd-ctnd.service now", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())

    def test_an_http_error_before_the_restart_delays_it(self):
        self.commit("second")
        self._second_status_request_exits(22)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("curl exit 22", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())

    def test_a_refused_connection_before_the_restart_does_not_delay_it(self):
        """curl exit 7: the UI service does not run, so no control can run.
        The restart starts it."""
        self.commit("second")
        self._second_status_request_exits(7)
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.restarts(), 1)
        self.assertFalse((self.repo / "var" / "restart-pending").exists())

    def test_a_restart_that_cannot_be_recorded_is_reported(self):
        """The restart is delayed and var/restart-pending cannot be written:
        exit 1 and the command for the restart by hand, not "the next run"."""
        self.commit("second")
        self._status_answers(self.FREE, self.BUSY)
        (self.repo / "var").mkdir(exist_ok=True)
        # A directory at the path: the write fails. It is made after the
        # script has looked for a pending restart (by the second request).
        pending = self.repo / "var" / "restart-pending"
        curl = self.bin / "curl"
        curl.write_text(curl.read_text().replace(
            "case $n in", f'[ "$n" = 0 ] || mkdir -p "{pending}"\ncase $n in'))
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("cannot be written: no later run restarts it", r.stdout)
        self.assertIn("sudo systemctl restart polykybd-ctnd.service", r.stdout)
        self.assertNotIn("the next run restarts it", r.stdout)
        self.assertEqual(self.restarts(), 0)

    def test_a_pending_restart_waits_while_the_rig_lock_is_held(self):
        (self.repo / "var").mkdir(exist_ok=True)
        (self.repo / "var" / "restart-pending").write_text("")
        self.hold_lock()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rig lock held", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())

    def test_the_pending_install_is_checked_again_with_the_rig_lock(self):
        """Another updater installs the dependencies while this run asks for
        /status (before it has the rig lock). No second install, no restart."""
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        self.commit_requirements("flask\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        record = self.repo / "var" / "requirements-installed"
        (self.bin / "curl").write_text(
            f'#!/usr/bin/env bash\nmkdir -p "{record.parent}"\n'
            f'printf "%s\\n" "{self.blob()}" > "{record}"\n'
            + FAKE_CURL.split("\n", 1)[1])
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the dependencies were installed in the meantime", r.stdout)
        self.assertFalse(ran.exists())
        self.assertEqual(self.restarts(), 0)

    def _record_removed_at_the_status_request(self):
        """The checkout is up to date and its dependencies are recorded. The
        /status request (made before the rig lock is taken) removes the
        record, as a CI sync with a failed pip install does."""
        self.commit_requirements("flask\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        record = self.repo / "var" / "requirements-installed"
        record.parent.mkdir(exist_ok=True)
        record.write_text(self.blob() + "\n")
        (self.repo / "var" / "restart-pending").write_text("")
        (self.bin / "curl").write_text(
            f'#!/usr/bin/env bash\n'
            # Only at the first request: the one before the restart comes later.
            f'[ -e "{record}.once" ] || rm -f "{record}"\n: > "{record}.once"\n'
            + FAKE_CURL.split("\n", 1)[1])

    def test_a_pending_restart_installs_first_when_the_record_changed(self):
        ran = self.repo / "pip.log"
        self.fake_pip(f'touch "{ran}"\n')
        self._record_removed_at_the_status_request()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("an earlier run did not restart", r.stdout)
        self.assertIn("is not the one that was last installed — installing", r.stdout)
        self.assertTrue(ran.exists())
        self.assertEqual(self.installed(), self.blob())
        self.assertEqual(self.restarts(), 1)

    def test_a_pending_restart_does_not_restart_when_that_install_fails(self):
        self.fake_pip("exit 3\n")
        self._record_removed_at_the_status_request()
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pip install failed (exit 3)", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertTrue((self.repo / "var" / "restart-pending").exists())

    def test_the_marker_is_the_one_of_the_ci_sync(self):
        from station import ci_sync
        self.assertIn(f'CHECKOUT_BROKEN="$REPO_DIR/{ci_sync.CHECKOUT_BROKEN}"', SCRIPT.read_text())

    def test_pip_that_does_not_end_does_not_restart(self):
        self.fake_pip("exec sleep 30\n")
        self.shorten("PIP_INSTALL_TIMEOUT_S", 1)
        self.commit_requirements("flask\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pip install did not end within 1 s", r.stdout)
        self.assertEqual(self.restarts(), 0)
        self.assertEqual(self.installed(), "")

    def test_pending_install_defers_while_the_rig_lock_is_held(self):
        self.fake_pip(f'touch "{self.repo}/pip-ran"\n')
        self.commit_requirements("flask\n")
        self.git(self.repo, "pull", "-q", "origin", "main")
        self.hold_lock()
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rig lock held", r.stdout)
        self.assertFalse((self.repo / "pip-ran").exists())

    def test_successful_pip_records_the_blob_and_restarts(self):
        self.fake_pip("exit 0\n")
        self.commit_requirements("flask\n")
        r = self.run_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.installed(), self.blob())
        self.assertEqual(self.restarts(), 1)

    def test_the_state_file_is_the_one_of_the_ci_sync(self):
        from station import ci_sync
        self.assertIn(f'REQ_INSTALLED="$REPO_DIR/{ci_sync.REQ_INSTALLED}"', SCRIPT.read_text())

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

# SPDX-License-Identifier: GPL-2.0-only
"""Offline tests for the CI sync (station/ci_sync.py).

Each test builds a small git checkout with its own `origin`, as
tests/self_update_test.py does. The rig lock is the real one, held by a second
process the way a run started from the UI holds it.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from station import ci_sync, rig_lock

ROOT = Path(__file__).resolve().parent.parent

# Holds the rig lock until stdin closes.
HOLDER = """
import sys
from pathlib import Path
from station import rig_lock
fd = rig_lock.try_acquire(Path(sys.argv[1]))
print("locked" if fd is not None else "refused", flush=True)
sys.stdin.read()
"""


@unittest.skipUnless(shutil.which("git"), "needs git")
class CiSyncTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        env = mock.patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        self.origin = tmp / "origin.git"
        self.upstream = tmp / "upstream"
        self.repo = tmp / "repo"
        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "init", "-q", "-b", "main", str(self.upstream))
        self.git(self.upstream, "remote", "add", "origin", str(self.origin))
        self.commit("first")
        self.git(tmp, "clone", "-q", str(self.origin), str(self.repo))
        self.lock = self.repo / "var" / "rig.lock"
        self.logs = []

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text, name="file.txt"):
        (self.upstream / name).write_text(text)
        self.git(self.upstream, "add", name)
        self.git(self.upstream, "commit", "-q", "-m", text)
        self.git(self.upstream, "push", "-q", "origin", "main")
        return self.git(self.upstream, "rev-parse", "HEAD")

    def head(self):
        return self.git(self.repo, "rev-parse", "HEAD")

    def sync(self, **kw):
        kw.setdefault("lock_wait_s", 0.3)
        kw.setdefault("lock_poll_s", 0.05)
        return ci_sync.sync(repo=self.repo, log=self.logs.append, **kw)

    @property
    def text(self):
        return "\n".join(self.logs)

    def hold_lock(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(self.lock)], cwd=ROOT,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

        def stop():
            if not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=10)
            proc.stdout.close()
        self.addCleanup(stop)
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        return stop

    def assert_lock_free(self):
        fd = rig_lock.try_acquire(self.lock)
        self.assertIsNotNone(fd)
        rig_lock.release(fd)

    # ── the lock is free ──────────────────────────────────────────────────────

    def test_free_lock_syncs_to_origin_main(self):
        new = self.commit("second")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), new)
        self.assertIn("station synced to origin/main:", self.text)
        self.assertIn("restarts itself when the rig is free", self.text)
        self.assert_lock_free()

    def test_up_to_date_checkout_stays(self):
        old = self.head()
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), old)
        self.assertNotIn("restarts itself", self.text)

    def test_sync_is_forced_over_local_changes_and_another_branch(self):
        self.git(self.repo, "checkout", "-q", "-b", "other")
        (self.repo / "file.txt").write_text("local edit")
        new = self.commit("second")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual((self.repo / "file.txt").read_text(), "second")

    def test_the_lock_is_held_during_the_checkout(self):
        self.commit("second")
        seen = []
        real = ci_sync._git

        def spy(repo, *args, **kw):
            if args[0] == "checkout":
                seen.append(rig_lock.try_acquire(self.lock))
            return real(repo, *args, **kw)

        with mock.patch.object(ci_sync, "_git", spy):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(seen, [None])
        self.assert_lock_free()

    # ── the lock is held ──────────────────────────────────────────────────────

    def test_held_lock_fails_after_the_wait_and_changes_nothing(self):
        old = self.head()
        self.commit("second")
        self.hold_lock()
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.head(), old)
        self.assertIn("waiting up to", self.text)
        self.assertIn("was still held after", self.text)
        self.assertIn("NOT synced", self.text)
        self.assertIn("re-run this job", self.text)

    def test_lock_released_during_the_wait_syncs(self):
        new = self.commit("second")
        stop = self.hold_lock()
        threading.Timer(0.3, stop).start()
        self.assertEqual(self.sync(lock_wait_s=20), 0)
        self.assertEqual(self.head(), new)
        self.assertIn("rig free after", self.text)

    def test_unopenable_lock_fails(self):
        old = self.head()
        self.commit("second")
        (self.repo / "var").write_text("")   # var is a file
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.head(), old)
        self.assertIn("cannot open the rig lock", self.text)

    # ── git problems ──────────────────────────────────────────────────────────

    def test_not_a_checkout_continues(self):
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        self.assertEqual(ci_sync.sync(repo=plain, log=self.logs.append), 0)
        self.assertIn("is not a git checkout", self.text)

    def test_failed_fetch_continues_on_the_installed_code(self):
        old = self.head()
        self.commit("second")
        self.git(self.repo, "remote", "set-url", "origin", str(self.origin) + ".missing")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), old)
        self.assertIn("WARNING: could not fetch origin/main", self.text)
        self.assert_lock_free()

    def _with_git_result(self, verb, result):
        real = ci_sync._git

        def fake(repo, *args, **kw):
            return result if args[0] == verb else real(repo, *args, **kw)
        return mock.patch.object(ci_sync, "_git", fake)

    def test_fetch_without_answer_continues(self):
        old = self.head()
        self.commit("second")
        with self._with_git_result("fetch", (None, "no answer within 60 s")):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), old)
        self.assertIn("could not fetch origin/main (no answer within 60 s)", self.text)

    def _failing_checkouts(self, results):
        """ci_sync._git whose checkout calls give `results` in turn, then the
        real git. Returns (patcher, list of the checkout calls)."""
        real = ci_sync._git
        left = list(results)
        calls = []

        def fake(repo, *args, **kw):
            if args[0] == "checkout":
                calls.append(args)
                if left:
                    return left.pop(0)
            return real(repo, *args, **kw)
        return mock.patch.object(ci_sync, "_git", fake), calls

    def test_a_failed_checkout_is_done_a_second_time(self):
        for first in ((None, "no answer within 60 s"), (1, "error: refused")):
            with self.subTest(first=first):
                new = self.commit(f"next {first[0]}")
                patcher, calls = self._failing_checkouts([first])
                with patcher:
                    self.assertEqual(self.sync(), 0)
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.head(), new)
                self.assertIn("the second checkout succeeded", self.text)
                self.assertFalse((self.repo / "var" / "checkout-broken").exists())

    def test_a_checkout_that_fails_twice_fails_the_job_and_marks_the_checkout(self):
        for results in ([(None, "no answer within 60 s")] * 2, [(1, "error: refused")] * 2):
            with self.subTest(results=results):
                self.commit(f"next {results[0][0]}")
                marker = self.repo / "var" / "checkout-broken"
                seen = []
                real_release = rig_lock.release

                def release(fd):
                    seen.append(marker.exists())    # written before the lock is free
                    real_release(fd)

                patcher, calls = self._failing_checkouts(results)
                with patcher, mock.patch.object(ci_sync.rig_lock, "release", release):
                    self.assertEqual(self.sync(), 1)
                self.assertEqual(len(calls), 2)
                self.assertEqual(seen, [True])
                self.assertIn("could not check out origin/main", self.text)
                self.assert_lock_free()
                # The next sync repairs the checkout and removes the marker.
                self.assertEqual(self.sync(), 0)
                self.assertFalse(marker.exists())

    def test_a_cut_off_checkout_leaves_no_index_lock_for_the_second(self):
        new = self.commit("second")
        lock = self.repo / ".git" / "index.lock"
        real = ci_sync._git
        first = []

        def fake(repo, *args, **kw):
            if args[0] == "checkout" and not first:
                first.append(1)
                lock.write_text("")          # what a killed git leaves
                return None, "no answer within 60 s"
            return real(repo, *args, **kw)

        with mock.patch.object(ci_sync, "_git", fake), \
             mock.patch.object(ci_sync, "_git_running", return_value=False):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), new)

    def test_a_marked_checkout_is_repaired_also_when_the_fetch_fails(self):
        (self.repo / "var").mkdir()
        marker = self.repo / "var" / "checkout-broken"
        marker.write_text("")
        (self.repo / "file.txt").write_text("half written")
        self.git(self.repo, "remote", "set-url", "origin", str(self.origin) + ".missing")
        self.assertEqual(self.sync(), 0)
        self.assertEqual((self.repo / "file.txt").read_text(), "first")
        self.assertFalse(marker.exists())

    def test_git_calls_have_their_limits(self):
        limits = {}
        real = subprocess.run

        def spy(argv, **kw):
            limits[argv[3]] = kw.get("timeout")
            return real(argv, **kw)

        self.commit("second")
        with mock.patch.object(ci_sync.subprocess, "run", spy):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(limits, {"rev-parse": ci_sync.GIT_LOCAL_TIMEOUT_S,
                                  "fetch": ci_sync.GIT_FETCH_TIMEOUT_S,
                                  "checkout": ci_sync.GIT_CHECKOUT_TIMEOUT_S})

    def test_git_helper_reports_a_timeout_as_none(self):
        with mock.patch.object(ci_sync.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("git", 60)):
            self.assertEqual(ci_sync._git(self.repo, "fetch", timeout=60),
                             (None, "no answer within 60 s"))

    # ── requirements.txt ──────────────────────────────────────────────────────

    def _fake_pip(self, body):
        pip = self.repo / "venv" / "bin" / "pip"
        pip.parent.mkdir(parents=True, exist_ok=True)
        pip.write_text("#!/usr/bin/env bash\n" + body)
        pip.chmod(0o755)

    def _blob(self):
        return self.git(self.repo, "rev-parse", "HEAD:requirements.txt")

    def test_changed_requirements_run_pip_and_record_the_blob(self):
        marker = self.repo / "pip.log"
        self._fake_pip(f'printf "%s\\n" "$*" > "{marker}"\n')
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(marker.read_text().strip(),
                         f"install -q -r {self.repo / 'requirements.txt'}")
        self.assertEqual(ci_sync.installed_requirements(self.repo), self._blob())

    def test_installed_requirements_do_not_run_pip_again(self):
        ran = self.repo / "pip.log"
        self._fake_pip(f'echo x >> "{ran}"\n')
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        self.commit("second")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.sync(), 0)
        self.assertEqual(ran.read_text(), "x\n")

    def test_a_failed_requirements_lookup_fails_the_sync(self):
        """git gives no answer for HEAD:requirements.txt. That is not "the
        commit has no requirements.txt": the sync fails and pip does not run."""
        ran = self.repo / "pip.log"
        self._fake_pip(f'touch "{ran}"\n')
        self.commit("flask\n", name="requirements.txt")
        real = ci_sync._git

        def git(repo, *args, timeout):
            if "HEAD:requirements.txt" in args:
                return None, "no answer within 20 s"
            return real(repo, *args, timeout=timeout)

        with mock.patch.object(ci_sync, "_git", git):
            self.assertEqual(self.sync(), 1)
        self.assertFalse(ran.exists())
        self.assertIn("git could not read requirements.txt", "\n".join(self.logs))
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")

    def test_req_blob_tells_no_file_from_a_failed_lookup(self):
        self.assertEqual(ci_sync.req_blob(self.repo), "")           # no file: exit 1
        with mock.patch.object(ci_sync, "_git", return_value=(None, "no answer")):
            self.assertIsNone(ci_sync.req_blob(self.repo))
        with mock.patch.object(ci_sync, "_git", return_value=(128, "fatal: not a repository")):
            self.assertIsNone(ci_sync.req_blob(self.repo))
        self._fake_pip("exit 0\n")
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(ci_sync.req_blob(self.repo), self._blob())

    def test_a_local_change_of_requirements_is_not_installed_or_recorded(self):
        """The fetch fails, so there is no checkout, and requirements.txt has
        a local change. pip would read the file while the record would get the
        id of the committed one."""
        ran = self.repo / "pip.log"
        self._fake_pip(f'touch "{ran}"\n')
        self.commit("flask\npyyaml\n", name="requirements.txt")
        self.git(self.repo, "pull", "-q", "origin", "main")
        (self.repo / "requirements.txt").write_text("flask\n")
        self.git(self.repo, "remote", "set-url", "origin", str(self.repo / "missing.git"))
        self.assertEqual(self.sync(), 1)
        self.assertFalse(ran.exists())
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")
        self.assertIn("is not the committed file", "\n".join(self.logs))
        # Without the local change the same sync installs and records.
        self.git(self.repo, "checkout", "--", "requirements.txt")
        self.assertEqual(self.sync(), 0)
        self.assertTrue(ran.exists())
        self.assertEqual(ci_sync.installed_requirements(self.repo), self._blob())

    def test_no_requirements_file_runs_no_pip(self):
        ran = self.repo / "pip.log"
        self._fake_pip(f'touch "{ran}"\n')
        self.commit("second")
        self.assertEqual(self.sync(), 0)
        self.assertFalse(ran.exists())

    def test_requirements_without_a_record_are_installed(self):
        """The file is already checked out (a cut-off checkout wrote it, or the
        rig is older than the record): nothing changes in this sync, pip runs."""
        ran = self.repo / "pip.log"
        self._fake_pip(f'touch "{ran}"\n')
        self.commit("flask\n", name="requirements.txt")
        self.git(self.repo, "pull", "-q", "origin", "main")
        self.assertEqual(self.sync(), 0)
        self.assertTrue(ran.exists())
        self.assertEqual(ci_sync.installed_requirements(self.repo), self._blob())

    def test_failed_pip_fails_the_job_and_is_tried_again(self):
        self._fake_pip("exit 3\n")
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 1)
        self.assertIn("ERROR: pip install failed (exit 3)", self.text)
        self.assertIn("do NOT match requirements.txt", self.text)
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")
        self.assert_lock_free()
        # Nothing new on origin: the next sync still installs, and fails again.
        self.assertEqual(self.sync(), 1)
        # Also when the fetch fails.
        self.git(self.repo, "remote", "set-url", "origin", str(self.origin) + ".missing")
        self.assertEqual(self.sync(), 1)
        self.git(self.repo, "remote", "set-url", "origin", str(self.origin))
        # pip works again: installed and recorded, no install after that.
        ran = self.repo / "pip.log"
        self._fake_pip(f'echo x >> "{ran}"\n')
        self.assertEqual(self.sync(), 0)
        self.assertEqual(ci_sync.installed_requirements(self.repo), self._blob())
        self.assertEqual(self.sync(), 0)
        self.assertEqual(ran.read_text(), "x\n")

    def test_failed_install_then_a_revert_installs_again(self):
        """pip fails after it changed packages. Then origin goes back to the
        requirements.txt of the last good install: pip must still run."""
        ran = self.repo / "pip.log"
        self._fake_pip(f'echo x >> "{ran}"\n')
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        good = ci_sync.installed_requirements(self.repo)
        self.assertEqual(good, self._blob())
        self._fake_pip("exit 3\n")
        self.commit("flask\npyyaml\n", name="requirements.txt")
        self.assertEqual(self.sync(), 1)
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")
        self._fake_pip(f'echo x >> "{ran}"\n')
        self.commit("flask\n", name="requirements.txt")     # the revert
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self._blob(), good)
        self.assertEqual(ran.read_text(), "x\nx\n")
        self.assertEqual(ci_sync.installed_requirements(self.repo), good)

    def test_the_record_is_removed_before_pip_starts(self):
        seen = self.repo / "seen"
        state = self.repo / "var" / "requirements-installed"
        self._fake_pip("exit 0\n")
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        self._fake_pip(f'[[ -e "{state}" ]] && echo present > "{seen}" || echo absent > "{seen}"\n')
        self.commit("flask\npyyaml\n", name="requirements.txt")
        self.assertEqual(self.sync(), 0)
        self.assertEqual(seen.read_text().strip(), "absent")

    def test_a_record_that_cannot_be_written_fails_the_job(self):
        """pip succeeded, the record did not: without the record the UI
        refuses runs and the updater would install again at every run."""
        state = self.repo / "var" / "requirements-installed"
        self._fake_pip(f'mkdir -p "{state}"\n')       # a directory: write_text fails
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 1)
        self.assertIn("pip succeeded, but", self.text)
        self.assertIn("the install is not recorded", self.text)
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")

    def test_slow_or_missing_pip_fails_the_job(self):
        self.commit("flask\n", name="requirements.txt")
        self.assertEqual(self.sync(), 1)                 # no venv/bin/pip
        self.assertIn("ERROR: could not run pip", self.text)
        self._fake_pip("exec sleep 30\n")
        with mock.patch.object(ci_sync, "PIP_INSTALL_TIMEOUT_S", 0.5):
            self.assertEqual(self.sync(), 1)
        self.assertIn("pip install did not end within 0.5 s", self.text)
        self.assertEqual(ci_sync.installed_requirements(self.repo), "")

    # ── a git index lock that a killed git left ───────────────────────────────

    def test_stale_index_lock_is_removed_when_no_git_runs(self):
        new = self.commit("second")
        (self.repo / ".git" / "index.lock").write_text("")
        with mock.patch.object(ci_sync, "_git_running", return_value=False):
            self.assertEqual(self.sync(), 0)
        self.assertEqual(self.head(), new)
        self.assertIn("removed", self.text)

    def test_index_lock_of_a_running_git_is_left_alone(self):
        self.commit("second")
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")
        with mock.patch.object(ci_sync, "_git_running", return_value=True):
            self.assertEqual(self.sync(), 1)
        self.assertTrue(lock.exists())
        self.assertIn("a git process works in the checkout", self.text)

    def _proc(self):
        proc = Path(self._tmp.name) / "proc"
        other = Path(self._tmp.name) / "other"
        other.mkdir(exist_ok=True)

        def add(pid, argv, cwd=None):
            d = proc / str(pid)
            d.mkdir(parents=True)
            (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0" if argv else b"")
            if cwd is not None:
                (d / "cwd").symlink_to(cwd)
        return proc, other, add

    def test_git_running_finds_a_git_process_of_this_checkout_only(self):
        proc, other, add = self._proc()
        add(9, [], other)                                   # a kernel thread
        add(10, ["python3", "-m", "station.ci_sync"], self.repo)
        add(11, ["/usr/bin/git", "fetch"], other)
        self.assertFalse(ci_sync._git_running(self.repo, str(proc)))
        add(12, ["git", "status"], self.repo)
        self.assertTrue(ci_sync._git_running(self.repo, str(proc)))
        shutil.rmtree(proc / "12")
        add(13, ["/usr/lib/git-core/git", "-C", str(self.repo), "checkout", "x"], other)
        self.assertTrue(ci_sync._git_running(self.repo, str(proc)))
        self.assertTrue(ci_sync._git_running(self.repo, str(proc / "missing")))

    def test_git_running_is_true_for_a_git_that_cannot_be_inspected(self):
        """A git of another user with relative arguments: its working directory
        cannot be read. It can hold the lock, so it is not ruled out."""
        proc, other, add = self._proc()
        add(20, ["git", "checkout", "main"], other)
        real = os.readlink

        def readlink(path, *a, **k):
            if str(path).endswith("/20/cwd"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **k)

        with mock.patch.object(ci_sync.os, "readlink", readlink):
            self.assertTrue(ci_sync._git_running(self.repo, str(proc)))
        # A process that ended between the listing and the read is skipped.
        proc2 = Path(self._tmp.name) / "proc2"
        (proc2 / "30").mkdir(parents=True)                  # no cmdline: gone
        self.assertFalse(ci_sync._git_running(self.repo, str(proc2)))

    def test_git_running_is_true_when_a_command_line_cannot_be_read(self):
        proc, other, add = self._proc()
        add(40, ["bash"], other)
        real = open

        def fake_open(path, *a, **k):
            if str(path).endswith("/40/cmdline"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **k)

        with mock.patch("builtins.open", fake_open):
            self.assertTrue(ci_sync._git_running(self.repo, str(proc)))

    def test_an_uninspectable_git_keeps_the_lock_and_fails_the_sync(self):
        self.commit("second")
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")
        real = os.readlink

        def readlink(path, *a, **k):
            raise PermissionError(13, "Permission denied", str(path))

        proc, other, add = self._proc()
        add(20, ["git", "checkout", "main"], other)
        real_running = ci_sync._git_running
        with mock.patch.object(ci_sync.os, "readlink", readlink), \
             mock.patch.object(ci_sync, "_git_running",
                               lambda repo: real_running(repo, str(proc))):
            self.assertEqual(self.sync(), 1)
        self.assertTrue(lock.exists())
        self.assertIn("cannot be inspected; not removing it", self.text)

    def test_a_lock_replaced_during_the_check_is_left_in_place(self):
        """After the scan found no git, a git process starts and makes a new
        lock. That file must stay."""
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")

        def scan(repo):
            lock.unlink()
            lock.write_text("the lock of a new git process")
            return False

        with mock.patch.object(ci_sync, "_git_running", scan):
            ci_sync._remove_stale_index_lock(self.repo, self.logs.append)
        self.assertEqual(lock.read_text(), "the lock of a new git process")
        self.assertIn("was replaced by a git process during the check", self.text)
        self.assertEqual([p.name for p in (self.repo / ".git").glob("index.lock*")],
                         ["index.lock"])

    def test_a_replaced_lock_that_cannot_be_put_back_is_kept_and_fails_the_sync(self):
        """Git A made a new lock after the scan; it was moved aside. Before it
        can be linked back, git B makes a lock. A's lock must not be deleted:
        it stays under the other name, B's lock stays, and there is no
        checkout."""
        git_dir = self.repo / ".git"
        lock = git_dir / "index.lock"
        lock.write_text("")
        self.commit("second")
        old = self.head()

        def scan(repo):
            lock.unlink()
            lock.write_text("the lock of git A")
            return False

        real_link = os.link

        def link(src, dst):
            Path(dst).write_text("the lock of git B")     # B is faster
            return real_link(src, dst)

        with mock.patch.object(ci_sync, "_git_running", scan), \
             mock.patch.object(ci_sync.os, "link", link):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(lock.read_text(), "the lock of git B")
        aside = [p for p in git_dir.glob("index.lock.stale.*")]
        self.assertEqual(len(aside), 1)
        self.assertEqual(aside[0].read_text(), "the lock of git A")
        self.assertIn("cannot be put back", self.text)
        self.assertIn("NOT synced", self.text)
        self.assertEqual(self.head(), old)
        self.assertFalse((self.repo / ci_sync.CHECKOUT_BROKEN).exists())

    # ── the command line ──────────────────────────────────────────────────────

    def test_module_runs_from_the_checkout_and_fails_on_a_held_lock(self):
        """`python -m station.ci_sync` in a copy of the station package."""
        shutil.copytree(ROOT / "station", self.repo / "station",
                        ignore=shutil.ignore_patterns("__pycache__", "ui"))
        new = self.commit("second")

        def run(*args):
            return subprocess.run([sys.executable, "-u", "-m", "station.ci_sync", *args],
                                  cwd=self.repo, env=self.env, capture_output=True,
                                  text=True, timeout=60)

        for bad in ("-1", "inf", "nan"):
            r = run("--lock-wait", bad)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("finite number", r.stderr)
        stop = self.hold_lock()
        r = run("--lock-wait", "1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("was still held after 1 s", r.stdout)
        self.assertNotEqual(self.head(), new)
        stop()
        r = run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)


class CiSyncArgsTest(unittest.TestCase):
    def test_default_wait_is_the_constant_and_the_flag_replaces_it(self):
        with mock.patch.object(ci_sync, "sync", return_value=0) as sync:
            self.assertEqual(ci_sync.main([]), 0)
            self.assertEqual(sync.call_args.kwargs["lock_wait_s"], ci_sync.CI_SYNC_LOCK_WAIT_S)
            self.assertEqual(sync.call_args.kwargs["branch"], "main")
            ci_sync.main(["--lock-wait", "600"])
            self.assertEqual(sync.call_args.kwargs["lock_wait_s"], 600)


if __name__ == "__main__":
    unittest.main()

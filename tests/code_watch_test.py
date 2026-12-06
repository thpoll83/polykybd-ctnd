#!/usr/bin/env python3
"""The UI restarts itself after the checkout changed (station/ui/app.py,
_code_watch_once).

A CI job syncs the checkout to origin/main and does not restart the UI
service. The service compares the commit it started on with the checkout and
restarts when the rig is free.

Skipped where Flask is not installed (the app module needs it).
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import station.ui.app as app
except ModuleNotFoundError as exc:
    # Only a missing Flask skips the tests. Any other import error is a defect.
    if exc.name not in ("flask", "flask_socketio"):
        raise
    app = None

OLD = "a" * 40
NEW = "b" * 40


@unittest.skipIf(app is None, "Flask not installed")
class CodeWatchTest(unittest.TestCase):
    def _patch(self, target, name, new):
        p = mock.patch.object(target, name, new)
        p.start()
        self.addCleanup(p.stop)
        return new

    def setUp(self):
        self.logs = []
        self.head = NEW
        self.diff_rc = 1
        self.results = ["restarted"]
        self._patch(app, "emit_log", self.logs.append)
        self._patch(app, "_code_watch", {"started": OLD, "announced": None,
                                         "failed": None, "not_service": False})
        self._patch(app, "_update_state", {"state": "current"})
        self._patch(app, "_git", lambda *a, **k: self.head)
        self.git_rc = self._patch(app, "_git_rc", mock.Mock(side_effect=lambda *a, **k: self.diff_rc))
        self.in_service = self._patch(app, "_in_station_service", mock.Mock(return_value=True))
        self.restart = self._patch(app, "_restart_station",
                                   mock.Mock(side_effect=lambda **k: self.results.pop(0)))

    @property
    def text(self):
        return "\n".join(self.logs)

    def test_same_commit_does_nothing(self):
        self.head = OLD
        self.assertEqual(app._code_watch_once(), "same")
        self.restart.assert_not_called()
        self.git_rc.assert_not_called()
        self.assertEqual(self.logs, [])

    def test_unknown_head_does_nothing(self):
        self.head = None
        self.assertEqual(app._code_watch_once(), "same")
        self.restart.assert_not_called()

    def test_changed_station_code_restarts(self):
        self.assertEqual(app._code_watch_once(), "restarted")
        self.restart.assert_called_once()
        self.assertEqual(self.git_rc.call_args[0],
                         ("diff", "--quiet", OLD, NEW, "--", "station", "requirements.txt"))
        self.assertIn("the checkout changed (aaaaaaa → bbbbbbb)", self.text)

    def test_a_commit_without_station_code_does_not_restart(self):
        self.diff_rc = 0
        self.assertEqual(app._code_watch_once(), "same")
        self.restart.assert_not_called()
        self.assertEqual(self.logs, [])

    def test_a_failed_diff_counts_as_changed(self):
        for rc in (128, None):
            with self.subTest(rc=rc):
                self.diff_rc = rc
                self.results = ["restarted"]
                self.assertEqual(app._code_watch_once(), "restarted")

    def test_a_busy_rig_delays_the_restart_until_it_is_free(self):
        self.results = ["busy", "busy", "restarted"]
        self.assertEqual(app._code_watch_once(), "busy")
        self.assertEqual(app._code_watch_once(), "busy")
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertEqual(self.restart.call_count, 3)
        # Announced once; only the first check sends the reason to the log panel.
        self.assertEqual(self.text.count("the checkout changed"), 1)
        self.assertIs(self.restart.call_args_list[0].kwargs["busy_log"], app.emit_log)
        self.assertIsNot(self.restart.call_args_list[1].kwargs["busy_log"], app.emit_log)

    def test_a_failed_restart_is_not_repeated_for_the_same_commit(self):
        self.results = ["failed"]
        self.assertEqual(app._code_watch_once(), "failed")
        self.assertEqual(app._code_watch_once(), "failed")
        self.restart.assert_called_once()
        # A newer commit is tried again.
        self.head = "c" * 40
        self.results = ["restarted"]
        self.assertEqual(app._code_watch_once(), "restarted")

    def test_a_restart_at_its_time_limit_is_tried_again(self):
        """ "timeout" is not remembered for the commit: when the locks are
        free again the next check restarts."""
        self.results = ["timeout", "restarted"]
        self.assertEqual(app._code_watch_once(), "timeout")
        self.assertIsNone(app._code_watch["failed"])
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertEqual(self.restart.call_count, 2)

    def test_a_process_outside_the_service_does_not_restart(self):
        self.in_service.return_value = False
        self.assertEqual(app._code_watch_once(), "not-service")
        self.assertEqual(app._code_watch_once(), "not-service")
        self.restart.assert_not_called()
        self.assertEqual(self.text.count("does not restart itself"), 1)

    def test_no_restart_while_the_updater_runs(self):
        with mock.patch.object(app, "_update_in_progress", return_value=True):
            self.assertEqual(app._code_watch_once(), "busy")
        self.restart.assert_not_called()

    def test_an_updating_state_without_a_running_updater_does_not_block(self):
        # The oneshot updater deferred and ended; the state was left behind.
        app._update_state.update(state="updating", since=0.0)
        with mock.patch.object(app, "_update_unit_running", return_value=False):
            self.assertEqual(app._code_watch_once(), "restarted")

    # ── a pip install on an unchanged checkout ────────────────────────────────

    def _install_record(self, start, now):
        app._code_watch["requirements"] = start
        self._set_record(now)

    def _set_record(self, now, missing=None):
        """What the read of var/requirements-installed gives. By default ""
        is a file that does not exist; missing=False makes it a read error."""
        self._patch(app, "_read_install_record", mock.Mock(
            return_value=(now, now == "" if missing is None else missing)))

    def test_an_install_on_the_same_commit_restarts(self):
        """A CI sync or the Update button installed the dependencies again on
        an unchanged checkout: this process still has the old packages."""
        self.head = OLD
        app._code_watch["started"] = OLD
        self._install_record("r1", "r2")
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertIn("the dependencies were installed again; the station restarts "
                      "itself when the rig is free", self.text)
        self.git_rc.assert_not_called()

    def test_an_install_without_a_code_change_restarts(self):
        self.diff_rc = 0                            # HEAD moved, station code did not
        self._install_record("r1", "r2")
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertIn("the dependencies were installed again", self.text)

    def test_the_same_or_a_missing_record_does_nothing(self):
        self.head = OLD
        for now in ("r1", ""):
            with self.subTest(now=now):
                self._install_record("r1", now)
                self.assertEqual(app._code_watch_once(), "same")
        self.restart.assert_not_called()

    def test_a_lost_record_written_again_with_the_same_value_restarts(self):
        """pip removes the record before it starts. A failed pip may have
        changed packages; the next install writes the start value again."""
        self.head = OLD
        self._install_record("r1", "")
        self.assertEqual(app._code_watch_once(), "same")
        self.assertEqual(app._code_watch["requirements"], "")
        self._set_record("r1")
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertIn("the dependencies were installed again", self.text)

    def test_a_record_that_cannot_be_read_keeps_the_start_value(self):
        """A read error is no removal by pip: the same record readable again
        is no install."""
        self.head = OLD
        self._install_record("r1", "")
        self._set_record(None, missing=False)
        self.assertEqual(app._code_watch_once(), "same")
        self.assertEqual(app._code_watch["requirements"], "r1")
        self._set_record("r1")
        self.assertEqual(app._code_watch_once(), "same")
        self.restart.assert_not_called()

    def test_a_record_unreadable_at_the_start_takes_the_first_readable_one(self):
        self.head = OLD
        self._install_record(None, "r1")
        self.assertEqual(app._code_watch_once(), "same")
        self.assertEqual(app._code_watch["requirements"], "r1")
        self._set_record("r2")
        self.assertEqual(app._code_watch_once(), "restarted")

    def test_an_empty_record_after_an_unreadable_start_is_the_start_value(self):
        self.head = OLD
        self._install_record(None, "")
        self._set_record("", missing=False)
        self.assertEqual(app._code_watch_once(), "same")
        self.assertEqual(app._code_watch["requirements"], "")
        self._set_record("r2")
        self.assertEqual(app._code_watch_once(), "restarted")

    def test_only_a_read_error_at_the_start_gives_no_start_value(self):
        for read, start in ((("", False), ""), (("", True), ""),
                            ((None, False), None), (("r1", False), "r1")):
            with self.subTest(read=read):
                with mock.patch.object(app, "_read_install_record", return_value=read):
                    self.assertEqual(app._requirements_at_load(), start)

    def test_the_read_reports_a_missing_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "requirements-installed"
            self.assertEqual(app._read_install_record(path), ("", True))
            path.write_text("r1\n")
            self.assertEqual(app._read_install_record(path), ("r1", False))
            path.write_text("")
            self.assertEqual(app._read_install_record(path), ("", False))
            path.write_bytes(b"\xff")
            self.assertEqual(app._read_install_record(path), (None, False))

    def test_a_failed_install_restart_is_tried_again_after_the_record_is_written_again(self):
        self.head = OLD
        self.results = ["failed"]
        self._install_record("r1", "r2")
        self.assertEqual(app._code_watch_once(), "failed")
        self._set_record("")      # pip runs again
        self.assertEqual(app._code_watch_once(), "same")
        self._set_record("r2")    # and succeeds
        self.results = ["restarted"]
        self.assertEqual(app._code_watch_once(), "restarted")
        self.assertEqual(self.restart.call_count, 2)

    def test_a_missing_record_keeps_a_failed_commit_restart(self):
        self.results = ["failed"]
        self._install_record("r1", "")
        self.assertEqual(app._code_watch_once(), "failed")      # the commit changed
        self.assertEqual(app._code_watch_once(), "failed")
        self.restart.assert_called_once()

    def test_a_failed_restart_is_remembered_per_install(self):
        self.head = OLD
        self.results = ["failed"]
        self._install_record("r1", "r2")
        self.assertEqual(app._code_watch_once(), "failed")
        self.assertEqual(app._code_watch_once(), "failed")
        self.restart.assert_called_once()
        # A newer install is tried again.
        self._install_record("r1", "r3")
        self.results = ["restarted"]
        self.assertEqual(app._code_watch_once(), "restarted")

    # ── no start commit (git gave none when the process started) ─────────────

    def test_without_a_start_commit_an_unmoved_head_becomes_the_baseline(self):
        app._code_watch["started"] = None
        with mock.patch.object(app, "_head_moved_since_start", return_value=False):
            self.assertEqual(app._code_watch_once(), "same")
            self.assertEqual(app._code_watch["started"], NEW)
            self.restart.assert_not_called()
            # From now on a change is seen.
            self.head = "c" * 40
            self.assertEqual(app._code_watch_once(), "restarted")

    def test_without_a_start_commit_a_moved_head_restarts(self):
        app._code_watch["started"] = None
        with mock.patch.object(app, "_head_moved_since_start", return_value=True):
            self.assertEqual(app._code_watch_once(), "restarted")
        self.assertIn("the checkout changed (unknown → bbbbbbb)", self.text)
        self.git_rc.assert_not_called()

    def test_head_moved_since_start_reads_the_reflog_time(self):
        with tempfile.NamedTemporaryFile() as f:
            reflog = Path(f.name)
            now = reflog.stat().st_mtime
            with mock.patch.object(app, "_PROCESS_START", now + 100):
                self.assertFalse(app._head_moved_since_start(reflog))
            with mock.patch.object(app, "_PROCESS_START", now - 100):
                self.assertTrue(app._head_moved_since_start(reflog))
        self.assertTrue(app._head_moved_since_start(Path("/nonexistent/logs/HEAD")))


@unittest.skipIf(app is None, "Flask not installed")
class StartCodeWatchTest(unittest.TestCase):
    def test_the_start_commit_is_read_before_the_station_modules_load(self):
        """A sync between the module load and the start of the watch must leave
        a difference to the start commit. So the commit is read at the top of
        the module, before the station imports, and the watch uses it."""
        src = Path(app.__file__).read_text()
        self.assertLess(src.index("_LOADED_HEAD = _head_at_load()"),
                        src.index("from station import"))
        self.assertLess(src.index("_LOADED_HEAD = _head_at_load()"),
                        src.index("from flask import"))
        self.assertIn('_code_watch = {"started": _LOADED_HEAD, '
                      '"requirements": _LOADED_REQUIREMENTS,', src)
        self.assertLess(src.index("_LOADED_REQUIREMENTS = _requirements_at_load()"),
                        src.index("from station import"))
        if (app.REPO_ROOT / ".git").exists():
            self.assertRegex(app._LOADED_HEAD, r"^[0-9a-f]{40}$")

    def test_start_does_not_take_a_later_commit_as_baseline(self):
        thread = mock.Mock()
        with mock.patch.object(app, "_code_watch", {"started": OLD}), \
             mock.patch.object(app, "_git", return_value=NEW) as git, \
             mock.patch.object(app.threading, "Thread", return_value=thread) as cls:
            self.assertTrue(app._start_code_watch())
            self.assertEqual(app._code_watch["started"], OLD)
        git.assert_not_called()
        self.assertIs(cls.call_args.kwargs["target"], app._code_watch_loop)
        thread.start.assert_called_once()

    def test_head_at_load_gives_none_when_git_fails(self):
        with mock.patch.object(app.subprocess, "run",
                               side_effect=app.subprocess.TimeoutExpired("git", 20)):
            self.assertIsNone(app._head_at_load())

    def test_no_watch_outside_a_git_checkout(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(app, "REPO_ROOT", Path(d)), \
             mock.patch.object(app.threading, "Thread") as cls:
            self.assertFalse(app._start_code_watch())
        cls.assert_not_called()

    def test_the_program_entry_starts_the_watch(self):
        src = Path(app.__file__).read_text()
        entry = src[src.index('if __name__ == "__main__":'):]
        self.assertLess(entry.index("_start_code_watch()"), entry.index("socketio.run("))


@unittest.skipIf(app is None, "Flask not installed")
class InStationServiceTest(unittest.TestCase):
    def _check(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".cgroup") as f:
            f.write(text)
            f.flush()
            return app._in_station_service(f.name)

    def test_cgroup_of_the_service(self):
        self.assertTrue(self._check("0::/system.slice/polykybd-ctnd.service\n"))
        self.assertTrue(self._check(
            "1:name=systemd:/system.slice/polykybd-ctnd.service\n0::/\n"))

    def test_other_cgroups(self):
        self.assertFalse(self._check("0::/user.slice/user-1000.slice/session-3.scope\n"))
        self.assertFalse(self._check("0::/system.slice/polykybd-update.service\n"))
        self.assertFalse(self._check("0::/system.slice/actions.runner.x.service\n"))

    def test_missing_file(self):
        self.assertFalse(app._in_station_service("/nonexistent/cgroup"))


@unittest.skipIf(app is None, "Flask not installed")
class GitHelperTest(unittest.TestCase):
    def test_a_git_call_without_answer_returns_none(self):
        boom = mock.Mock(side_effect=app.subprocess.TimeoutExpired("git", 1))
        with mock.patch.object(app.subprocess, "run", boom):
            self.assertIsNone(app._git("fetch", "--quiet", "origin", "main",
                                       timeout=app.T.GIT_FETCH_TIMEOUT_S))
            self.assertIsNone(app._git_rc("diff", "--quiet", "a", "b"))
        self.assertEqual(boom.call_args_list[0].kwargs["timeout"], app.T.GIT_FETCH_TIMEOUT_S)
        self.assertEqual(boom.call_args_list[1].kwargs["timeout"], app.T.GIT_LOCAL_TIMEOUT_S)

    def test_update_status_fetch_has_the_fetch_limit(self):
        calls = []

        def git(*args, **kw):
            calls.append((args, kw))
            return "0"

        with mock.patch.object(app, "_git", git):
            app._update_status()
        self.assertEqual(calls[0][0][0], "fetch")
        self.assertEqual(calls[0][1], {"timeout": app.T.GIT_FETCH_TIMEOUT_S})


if __name__ == "__main__":
    unittest.main()

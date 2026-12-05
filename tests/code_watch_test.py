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

    def test_unknown_start_or_head_does_nothing(self):
        self.head = None
        self.assertEqual(app._code_watch_once(), "same")
        self.head = NEW
        app._code_watch["started"] = None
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

    def test_a_process_outside_the_service_does_not_restart(self):
        self.in_service.return_value = False
        self.assertEqual(app._code_watch_once(), "not-service")
        self.assertEqual(app._code_watch_once(), "not-service")
        self.restart.assert_not_called()
        self.assertEqual(self.text.count("does not restart itself"), 1)

    def test_no_restart_while_the_updater_runs(self):
        app._update_state["state"] = "updating"
        self.assertEqual(app._code_watch_once(), "busy")
        self.restart.assert_not_called()


@unittest.skipIf(app is None, "Flask not installed")
class StartCodeWatchTest(unittest.TestCase):
    def test_import_does_not_start_the_watch(self):
        self.assertIsNone(app._code_watch["started"])

    def test_start_records_the_commit_and_starts_the_thread(self):
        thread = mock.Mock()
        with mock.patch.object(app, "_code_watch", {"started": None}), \
             mock.patch.object(app, "_git", return_value=OLD), \
             mock.patch.object(app.threading, "Thread", return_value=thread) as cls:
            self.assertTrue(app._start_code_watch())
            self.assertEqual(app._code_watch["started"], OLD)
        self.assertIs(cls.call_args.kwargs["target"], app._code_watch_loop)
        thread.start.assert_called_once()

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

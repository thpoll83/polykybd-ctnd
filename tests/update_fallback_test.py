#!/usr/bin/env python3
"""The UI's fallback update and its restart (station/ui/app.py).

self-update.sh exits 0 when it applied an update, when the checkout was up to
date and when it deferred. The fallback (_update_in_process) restarts the
station service only after an applied update, and _restart_station never
restarts while the rig is in use.

Skipped where Flask is not installed (the app module needs it).
"""
import subprocess
import sys
import threading
import time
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


class _Env:
    """Patches around one call: the script result, the rig state, the restart."""

    def __init__(self, test, *, script_rc=0, lock=7, heads=("aaa", "bbb"),
                 status="idle", ci_job=False, restart=None):
        self.logs = []
        self.restart = mock.Mock(
            side_effect=restart if isinstance(restart, BaseException) else None,
            return_value=restart if restart is not None and not isinstance(restart, BaseException)
            else subprocess.CompletedProcess([], 0, "", ""))
        self.release = mock.Mock()
        self.try_acquire = (mock.Mock(side_effect=lock) if isinstance(lock, Exception)
                            else mock.Mock(return_value=lock))
        self.stream = (mock.Mock(side_effect=script_rc) if isinstance(script_rc, Exception)
                       else mock.Mock(return_value=script_rc))
        for target, name, new in (
            (app, "emit_log", self.logs.append),
            (app, "_git", mock.Mock(side_effect=list(heads))),
            (app, "_stream_script", self.stream),
            (app.T, "run_bounded", self.restart),
            (app.rig_lock, "try_acquire", self.try_acquire),
            (app.rig_lock, "holder", mock.Mock(return_value="123 test_runner")),
            (app.rig_lock, "release", self.release),
            (app, "_ci_job_on_rig", mock.Mock(return_value=ci_job)),
            (app, "_status", {"value": status}),
            (app, "_RIG_LOCK", threading.Lock()),
        ):
            p = mock.patch.object(target, name, new)
            p.start()
            test.addCleanup(p.stop)

    @property
    def text(self):
        return "\n".join(self.logs)


@unittest.skipIf(app is None, "Flask not installed")
class UpdateFallbackTest(unittest.TestCase):
    def test_an_applied_update_restarts_when_the_rig_is_free(self):
        env = _Env(self)
        app._update_in_process()
        env.stream.assert_called_once()
        self.assertEqual(env.stream.call_args[0][0][-1], "--no-restart")
        self.assertEqual(env.stream.call_args[0][1], app.T.UPDATE_SCRIPT_TIMEOUT_S)
        env.restart.assert_called_once()
        self.assertEqual(env.restart.call_args[0][0],
                         ["sudo", "-n", "systemctl", "restart", app.CTND_SERVICE])
        self.assertEqual(env.restart.call_args[0][1], app.T.SERVICE_RESTART_TIMEOUT_S)

    def test_no_restart_when_the_script_applied_nothing(self):
        # Exit 0 with an unchanged HEAD: up to date, or deferred.
        env = _Env(self, heads=("aaa", "aaa"))
        app._update_in_process()
        env.restart.assert_not_called()
        env.try_acquire.assert_not_called()
        self.assertIn("applied no update", env.text)

    def test_an_applied_update_with_the_lock_held_waits_for_the_free_rig(self):
        # The script moved HEAD, then another process took the lock.
        env = _Env(self, lock=None)
        app._update_in_process()
        env.restart.assert_not_called()
        env.release.assert_called_once_with(None)
        self.assertIn("the rig is in use (123 test_runner)", env.text)
        self.assertIn("the code IS updated", env.text)
        self.assertIn("restarts itself when the rig is free", env.text)
        self.assertIn(f"sudo systemctl restart {app.CTND_SERVICE}", env.text)

    def test_no_restart_during_a_ci_job(self):
        env = _Env(self, ci_job=True)
        app._update_in_process()
        env.restart.assert_not_called()
        env.try_acquire.assert_not_called()
        self.assertIn("a CI job is running on the rig", env.text)

    def test_no_restart_when_the_lock_cannot_be_opened(self):
        env = _Env(self, lock=OSError("denied"))
        app._update_in_process()
        env.restart.assert_not_called()
        self.assertIn("cannot open the rig lock", env.text)

    def test_script_failure_does_not_restart(self):
        env = _Env(self, script_rc=1)
        app._update_in_process()
        env.restart.assert_not_called()
        env.try_acquire.assert_not_called()
        self.assertIn("exited 1", env.text)

    def test_a_script_that_does_not_end_does_not_restart(self):
        env = _Env(self, script_rc=None)
        app._update_in_process()
        env.restart.assert_not_called()
        env.try_acquire.assert_not_called()
        self.assertIn(f"did not end within {app.T.UPDATE_SCRIPT_TIMEOUT_S} s", env.text)


@unittest.skipIf(app is None, "Flask not installed")
class RestartStationTest(unittest.TestCase):
    def test_free_rig_restarts_with_both_locks_held(self):
        env = _Env(self)
        seen = {}

        def restart(argv, timeout, **kw):
            seen["ui_lock_held"] = app._RIG_LOCK.locked()
            seen["rig_lock_released"] = env.release.called
            return subprocess.CompletedProcess(argv, 0, "", "")

        env.restart.side_effect = restart
        self.assertEqual(app._restart_station(), "restarted")
        self.assertEqual(seen, {"ui_lock_held": True, "rig_lock_released": False})
        # The process survived the restart command in this test: both are free again.
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_busy_status_does_not_restart(self):
        for status in ("flashing", "testing", "registering"):
            with self.subTest(status=status):
                env = _Env(self, status=status)
                self.assertEqual(app._restart_station(), "busy")
                env.restart.assert_not_called()
                env.try_acquire.assert_not_called()

    def test_error_status_counts_as_free(self):
        env = _Env(self, status="error")
        self.assertEqual(app._restart_station(), "restarted")
        env.restart.assert_called_once()

    def test_a_run_from_this_ui_does_not_restart(self):
        env = _Env(self)
        app._RIG_LOCK.acquire()
        self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        self.assertTrue(app._RIG_LOCK.locked())   # still the run's lock

    def test_held_rig_lock_does_not_restart(self):
        env = _Env(self, lock=None)
        self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        self.assertFalse(app._RIG_LOCK.locked())

    def test_busy_reason_goes_to_busy_log(self):
        env = _Env(self, lock=None)
        quiet = []
        self.assertEqual(app._restart_station(busy_log=quiet.append), "busy")
        self.assertEqual(env.logs, [])
        self.assertIn("the rig is in use", quiet[0])

    def test_refused_restart_names_the_command(self):
        env = _Env(self, restart=subprocess.CompletedProcess([], 1, "", "a password is required"))
        self.assertEqual(app._restart_station(), "failed")
        self.assertIn("could not restart: a password is required", env.text)
        self.assertIn(f"sudo systemctl restart {app.CTND_SERVICE}", env.text)
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_a_restart_without_answer_is_logged_and_releases_the_locks(self):
        env = _Env(self, restart=subprocess.TimeoutExpired("systemctl", 120))
        self.assertEqual(app._restart_station(), "failed")
        self.assertIn(f"no answer within {app.T.SERVICE_RESTART_TIMEOUT_S} s", env.text)
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())


@unittest.skipIf(app is None, "Flask not installed")
class StreamScriptTest(unittest.TestCase):
    def _run(self, code, timeout):
        logs = []
        with mock.patch.object(app, "emit_log", logs.append):
            rc = app._stream_script([sys.executable, "-c", code], timeout)
        return rc, logs

    def test_returns_the_exit_code_and_the_lines(self):
        rc, logs = self._run("print('one'); print('two'); raise SystemExit(3)", 30)
        self.assertEqual(rc, 3)
        self.assertEqual(logs, ["one", "two"])

    def test_a_script_that_does_not_end_is_killed(self):
        rc, logs = self._run("import time; print('start', flush=True); time.sleep(60)", 1)
        self.assertIsNone(rc)
        self.assertEqual(logs, ["start"])

    def test_a_child_that_keeps_the_pipe_open_does_not_block(self):
        # The script ends at once; its child holds stdout for 8 s, the way a
        # root child that cannot be killed would.
        code = ("import subprocess, sys; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); "
                "print('done', flush=True)")
        start = time.monotonic()
        with mock.patch.object(app.threading.Thread, "join",
                               lambda self, timeout=None: None):
            rc, _ = self._run(code, 30)
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()

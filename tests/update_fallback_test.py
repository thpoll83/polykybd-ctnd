#!/usr/bin/env python3
"""The UI's fallback update and its restart (station/ui/app.py).

self-update.sh exits 0 when it applied an update, when the checkout was up to
date and when it deferred. The fallback (_update_in_process) restarts the
station service only after an applied update, and _restart_station never
restarts while the rig is in use.

Skipped where Flask is not installed (the app module needs it).
"""
import os
import subprocess
import sys
import tempfile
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
                 status="idle", ci_job=False, restart=None, deps=""):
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
            (app, "_dependencies_missing", mock.Mock(return_value=deps)),
            (app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")),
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

    def test_a_refused_restart_after_an_install_is_left_to_the_code_watch(self):
        """The record was lost after the start and the script wrote the start
        value again. With the rig taken, the code watch must still see it."""
        env = _Env(self, heads=("aaa", "aaa"), lock=None)
        with mock.patch.object(app, "_code_watch", {"requirements": "blob1"}):
            with mock.patch.object(app.ci_sync, "installed_requirements",
                                   side_effect=["", "blob1", "blob1"]):
                app._update_in_process()
                env.restart.assert_not_called()
                self.assertIn("restarts itself when the rig is free", env.text)
            with mock.patch.object(app, "_read_install_record",
                                   return_value=("blob1", False)):
                self.assertEqual(app._requirements_changed(), "blob1")

    def test_an_install_on_an_unchanged_checkout_restarts(self):
        """The script repaired the dependencies (the record changed) and HEAD
        did not move. The process must restart to load the new packages; the
        code watch compares commits and would not."""
        env = _Env(self, heads=("aaa", "aaa"))
        with mock.patch.object(app.ci_sync, "installed_requirements",
                               side_effect=["", "blob1"]):
            app._update_in_process()
        env.restart.assert_called_once()
        self.assertIn("installed the dependencies of this checkout", env.text)
        self.assertNotIn("applied no update", env.text)

    def test_no_restart_when_the_record_did_not_change_or_is_missing(self):
        for records in (["blob1", "blob1"], ["blob1", ""], ["", ""]):
            with self.subTest(records=records):
                env = _Env(self, heads=("aaa", "aaa"))
                with mock.patch.object(app.ci_sync, "installed_requirements",
                                       side_effect=records):
                    app._update_in_process()
                env.restart.assert_not_called()
                self.assertIn("applied no update", env.text)

    def test_an_applied_update_with_the_lock_held_waits_for_the_free_rig(self):
        # The script moved HEAD, then another process took the lock.
        env = _Env(self, lock=None)
        app._update_in_process()
        env.restart.assert_not_called()
        env.release.assert_called_once_with(None)
        self.assertIn("the rig is in use (123 test_runner)", env.text)
        self.assertIn("the update IS applied", env.text)
        self.assertIn("restarts itself when the rig is free", env.text)
        # The code watch also restarts after an install alone: no hand restart.
        self.assertNotIn("restart by hand", env.text)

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

    def test_a_lock_that_cannot_be_opened_is_busy_not_failed(self):
        """The code watch remembers "failed" and does not try again; after
        "busy" it restarts once the lock file can be opened."""
        _Env(self, lock=OSError("denied"))
        self.assertEqual(app._restart_station(), "busy")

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

    def test_no_restart_on_code_whose_dependencies_are_not_installed(self):
        env = _Env(self, deps="the dependencies of the checked-out requirements.txt "
                              "are not installed")
        self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        env.try_acquire.assert_not_called()
        self.assertIn("are not installed", env.text)

    def test_no_restart_on_an_incomplete_checkout(self):
        env = _Env(self)
        with tempfile.NamedTemporaryFile() as marker, \
             mock.patch.object(app, "CHECKOUT_BROKEN", Path(marker.name)):
            self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        self.assertIn("left the checkout incomplete", env.text)

    def test_no_restart_while_a_manual_control_works(self):
        """USB power, BOOTSEL, reset and handedness take no lock. The restart
        waits until their worker thread has ended."""
        env = _Env(self)
        started, go = threading.Event(), threading.Event()

        def body():
            started.set()
            go.wait(5)

        with mock.patch.object(app, "_manual_actions", {"count": 0}):
            app._start_manual_action(body)
            self.assertTrue(started.wait(5))
            self.assertEqual(app._restart_station(), "busy")
            env.restart.assert_not_called()
            env.try_acquire.assert_not_called()
            self.assertIn("a manual control action is running", env.text)
            go.set()
            for _ in range(250):
                if not app._manual_action_running():
                    break
                time.sleep(0.02)
            self.assertEqual(app._manual_action_running(), "")
            self.assertEqual(app._restart_station(), "restarted")

    def test_status_reports_a_manual_control_in_the_form_the_updater_reads(self):
        import re
        client = app.app.test_client()
        pattern = r'"manual_action"[[:space:]]*:[[:space:]]*true'.replace("[[:space:]]", r"\s")
        self.assertIn(pattern.replace(r"\s", "[[:space:]]"),
                      (app.REPO_ROOT / "scripts" / "self-update.sh").read_text())
        with mock.patch.object(app, "_manual_actions", {"count": 1}):
            body = client.get("/status").get_data(as_text=True)
            self.assertRegex(body, pattern)
            self.assertRegex(body, r'"status"\s*:\s*"')
        with mock.patch.object(app, "_manual_actions", {"count": 0}):
            self.assertNotRegex(client.get("/status").get_data(as_text=True), pattern)

    def test_a_manual_control_that_raises_is_not_counted_for_ever(self):
        with mock.patch.object(app, "_manual_actions", {"count": 0}), \
             mock.patch.object(app.threading, "excepthook", lambda a: None):
            app._start_manual_action(mock.Mock(side_effect=RuntimeError("boom")))
            for _ in range(250):
                if not app._manual_action_running():
                    break
                time.sleep(0.02)
            self.assertEqual(app._manual_action_running(), "")

    def test_the_manual_controls_are_counted(self):
        import inspect
        for handler in (app.on_usb_power, app.on_bootsel, app.on_reset_board,
                        app.on_set_handedness):
            with self.subTest(handler=handler.__name__):
                self.assertIn("_submit_control(", inspect.getsource(handler))
        # _submit_control() runs the control, now or from the queue, as a
        # counted manual action.
        src = inspect.getsource(app._submit_control) + inspect.getsource(app._drain_control_queue)
        self.assertIn("_start_manual_action(body)", src)
        self.assertIn("_start_manual_action(_work)", src)

    def test_dependencies_are_checked_again_with_the_rig_lock(self):
        """A CI sync checked out another commit and its pip failed, between
        the first check and the rig lock. No restart; both locks are free."""
        env = _Env(self)
        app._dependencies_missing.side_effect = ["", "are not installed (B)"]
        self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())
        self.assertIn("are not installed (B)", env.text)

    def test_the_marker_is_read_again_with_the_rig_lock(self):
        env = _Env(self)
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "checkout-broken"

            def try_acquire():
                marker.write_text("x\n")
                return 7

            env.try_acquire.side_effect = try_acquire
            with mock.patch.object(app, "CHECKOUT_BROKEN", marker):
                self.assertEqual(app._restart_station(), "busy")
        env.restart.assert_not_called()
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())
        self.assertIn("left the checkout incomplete", env.text)

    def test_a_restart_at_its_time_limit_keeps_the_locks_while_systemd_has_the_job(self):
        """systemctl gave no answer in time. The job can still restart the
        service, so both locks stay held until systemd reports no job."""
        env = _Env(self, restart=subprocess.TimeoutExpired("systemctl", 120))
        pending = [True, True, False]
        state = []

        def job_pending():
            state.append((app._RIG_LOCK.locked(), env.release.called))
            return pending.pop(0)

        started = []

        class _Thread:
            def __init__(self, target, args, daemon):
                self.run = lambda: target(*args, poll_s=0)
            def start(self):
                started.append(self)

        with mock.patch.object(app, "_restart_job_pending", job_pending), \
             mock.patch.object(app.threading, "Thread", _Thread), \
             mock.patch.object(app, "_code_watch", {"failed": "abc"}):
            # "timeout", not "failed": the code watch does not remember it.
            self.assertEqual(app._restart_station(), "timeout")
            self.assertIn(f"no answer within {app.T.SERVICE_RESTART_TIMEOUT_S} s", env.text)
            # Returned, and nothing is released yet.
            self.assertTrue(app._RIG_LOCK.locked())
            env.release.assert_not_called()
            self.assertEqual(len(started), 1)
            started[0].run()
            self.assertEqual(app._code_watch["failed"], "abc")   # not touched by the thread
        self.assertEqual(state, [(True, False)] * 3)
        env.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_restart_job_pending_reads_the_job_property(self):
        def run(stdout="", rc=0, exc=None):
            m = mock.Mock(side_effect=exc) if exc else mock.Mock(
                return_value=subprocess.CompletedProcess([], rc, stdout, ""))
            with mock.patch.object(app.subprocess, "run", m):
                return app._restart_job_pending()
        self.assertFalse(run(""))
        self.assertFalse(run("0\n"))
        self.assertTrue(run("4711\n"))
        self.assertTrue(run("", rc=1))                                   # no answer: not known
        self.assertTrue(run(exc=subprocess.TimeoutExpired("systemctl", 10)))
        self.assertFalse(run(exc=FileNotFoundError("systemctl")))        # no systemd here


@unittest.skipIf(app is None, "Flask not installed")
class DependenciesTest(unittest.TestCase):
    def _check(self, blob, recorded):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "requirements-installed"
            if recorded is not None:
                state.write_text(recorded + "\n")
            with mock.patch.object(app, "REQ_INSTALLED", state), \
                 mock.patch.object(app.ci_sync, "req_blob", return_value=blob):
                return app._dependencies_missing()

    def test_recorded_blob_equals_the_checked_out_one(self):
        self.assertEqual(self._check("abc123", "abc123"), "")

    def test_another_or_no_record_blocks(self):
        self.assertIn("are not installed", self._check("abc123", "old999"))
        self.assertIn("are not installed", self._check("abc123", None))

    def test_no_requirements_file_in_the_commit(self):
        self.assertEqual(self._check("", None), "")

    def test_a_failed_lookup_is_not_read_as_no_file(self):
        """git gave no answer (None): the restart waits for the next check."""
        self.assertIn("git could not read requirements.txt", self._check(None, None))
        self.assertIn("git could not read requirements.txt", self._check(None, "abc123"))

    def test_the_state_file_is_the_one_ci_sync_writes(self):
        from station import ci_sync
        self.assertEqual(app.REQ_INSTALLED, app.REPO_ROOT / ci_sync.REQ_INSTALLED)
        self.assertEqual(app.CHECKOUT_BROKEN, app.REPO_ROOT / ci_sync.CHECKOUT_BROKEN)


@unittest.skipIf(app is None, "Flask not installed")
class RunExclusiveTest(unittest.TestCase):
    def test_a_run_is_refused_on_an_incomplete_checkout(self):
        logs = []
        body = mock.Mock()
        with tempfile.NamedTemporaryFile() as marker, \
             mock.patch.object(app, "CHECKOUT_BROKEN", Path(marker.name)), \
             mock.patch.object(app, "_ci_job_on_rig", return_value=False), \
             mock.patch.object(app, "emit_log", logs.append), \
             mock.patch.object(app, "_RIG_LOCK", threading.Lock()):
            self.assertFalse(app._run_exclusive("run_tests", "testing", body))
            self.assertFalse(app._RIG_LOCK.locked())
        body.assert_not_called()
        self.assertIn("left the checkout incomplete", logs[0])

    def test_the_marker_is_read_again_with_the_rig_lock(self):
        """A CI sync writes the marker and releases the rig lock after the
        first check. The run must not start, and both locks are free again."""
        logs = []
        body = mock.Mock()
        release = mock.Mock()
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "checkout-broken"

            def try_acquire():
                marker.write_text("x\n")     # the sync, just before it released
                return 7

            with mock.patch.object(app, "CHECKOUT_BROKEN", marker), \
                 mock.patch.object(app, "_ci_job_on_rig", return_value=False), \
                 mock.patch.object(app, "emit_log", logs.append), \
                 mock.patch.object(app.rig_lock, "try_acquire", try_acquire), \
                 mock.patch.object(app.rig_lock, "release", release), \
                 mock.patch.object(app, "_dependencies_missing", return_value=""), \
                 mock.patch.object(app, "set_status") as set_status, \
                 mock.patch.object(app, "_RIG_LOCK", threading.Lock()):
                self.assertFalse(app._run_exclusive("run_tests", "testing", body))
                self.assertFalse(app._RIG_LOCK.locked())
        body.assert_not_called()
        set_status.assert_not_called()
        release.assert_called_once_with(7)
        self.assertIn("left the checkout incomplete", logs[0])

    def _run_with_deps(self, deps):
        logs = []
        ran = threading.Event()
        release = mock.Mock()
        seen = {}

        def missing():
            seen["rig_lock_taken"] = try_acquire.called
            return deps

        try_acquire = mock.Mock(return_value=7)
        with mock.patch.object(app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")), \
             mock.patch.object(app, "_ci_job_on_rig", return_value=False), \
             mock.patch.object(app, "emit_log", logs.append), \
             mock.patch.object(app.rig_lock, "try_acquire", try_acquire), \
             mock.patch.object(app.rig_lock, "release", release), \
             mock.patch.object(app, "_dependencies_missing", missing), \
             mock.patch.object(app, "set_status") as set_status, \
             mock.patch.object(app, "_RIG_LOCK", threading.Lock()):
            started = app._run_exclusive("run_tests", "testing", ran.set)
            if started:
                self.assertTrue(ran.wait(5))
                for _ in range(100):
                    if release.called:
                        break
                    time.sleep(0.02)
            locked = app._RIG_LOCK.locked()
        return started, logs, release, set_status, seen, locked

    def test_a_run_is_refused_while_the_dependencies_are_not_installed(self):
        """A sync checked out new code and its pip failed. The check is made
        with the rig lock held; both locks are free afterwards."""
        started, logs, release, set_status, seen, locked = self._run_with_deps(
            "the dependencies of the checked-out requirements.txt are not installed")
        self.assertFalse(started)
        self.assertTrue(seen["rig_lock_taken"])
        set_status.assert_not_called()
        release.assert_called_once_with(7)
        self.assertFalse(locked)
        self.assertIn("run_tests ignored", logs[0])
        self.assertIn("are not installed", logs[0])

    def test_a_run_starts_when_the_dependencies_are_installed(self):
        started, logs, release, set_status, seen, locked = self._run_with_deps("")
        self.assertTrue(started)
        set_status.assert_called_once_with("testing")
        release.assert_called_once_with(7)

    def test_a_record_that_is_not_utf8_counts_as_no_record(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "requirements-installed"
            state.write_bytes(b"\xff\xfe\x00abc\n")
            (Path(d) / ".git").mkdir()
            with mock.patch.object(app, "REQ_INSTALLED", state), \
                 mock.patch.object(app, "REPO_ROOT", Path(d)), \
                 mock.patch.object(app.ci_sync, "req_blob", return_value="abc123"):
                self.assertIn("are not installed", app._dependencies_missing())
            from station import ci_sync
            (Path(d) / "var").mkdir()
            (Path(d) / ci_sync.REQ_INSTALLED).write_bytes(b"\xff\xfe\n")
            self.assertEqual(ci_sync.installed_requirements(Path(d)), "")

    def test_a_check_that_raises_releases_both_locks(self):
        logs = []
        release = mock.Mock()
        body = mock.Mock()
        with mock.patch.object(app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")), \
             mock.patch.object(app, "_ci_job_on_rig", return_value=False), \
             mock.patch.object(app, "emit_log", logs.append), \
             mock.patch.object(app.rig_lock, "try_acquire", return_value=7), \
             mock.patch.object(app.rig_lock, "release", release), \
             mock.patch.object(app, "_dependencies_missing", side_effect=RuntimeError("boom")), \
             mock.patch.object(app, "set_status") as set_status, \
             mock.patch.object(app, "_RIG_LOCK", threading.Lock()):
            with self.assertLogs(app._log, "WARNING"):
                self.assertFalse(app._run_exclusive("run_tests", "testing", body))
            self.assertFalse(app._RIG_LOCK.locked())
        release.assert_called_once_with(7)
        body.assert_not_called()
        set_status.assert_not_called()
        self.assertIn("the check of the checkout failed (boom)", logs[0])

    def test_no_dependency_check_outside_a_git_checkout(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(app, "REPO_ROOT", Path(d)), \
             mock.patch.object(app.ci_sync, "req_blob") as blob:
            self.assertEqual(app._dependencies_missing(), "")
        blob.assert_not_called()


@unittest.skipIf(app is None, "Flask not installed")
class UpdateStateTest(unittest.TestCase):
    """The 'updating' state must end when no updater runs any more."""

    def setUp(self):
        self.emitted = []
        for name, new in (("_update_state", {"state": "updating", "behind": 2,
                                             "since": time.monotonic()}),
                          ("_update_status", lambda: {"state": "behind", "behind": 2,
                                                      "branch": "main"})):
            p = mock.patch.object(app, name, new)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(app.socketio, "emit", lambda ev, data: self.emitted.append((ev, data)))
        p.start()
        self.addCleanup(p.stop)

    def test_within_the_grace_time_the_poll_keeps_updating(self):
        with mock.patch.object(app, "_update_unit_running", return_value=False):
            app._update_poll_once()
        self.assertEqual(app._update_state["state"], "updating")

    def test_after_the_grace_time_a_running_updater_keeps_updating(self):
        app._update_state["since"] = time.monotonic() - app.UPDATING_GRACE_S - 1
        with mock.patch.object(app, "_update_unit_running", return_value=True):
            self.assertTrue(app._update_in_progress())
            app._update_poll_once()
        self.assertEqual(app._update_state["state"], "updating")

    def test_an_updater_that_ended_without_a_restart_clears_updating(self):
        """The oneshot deferred (rig busy) and ended."""
        app._update_state["since"] = time.monotonic() - app.UPDATING_GRACE_S - 1
        with mock.patch.object(app, "_update_unit_running", return_value=False):
            self.assertFalse(app._update_in_progress())
            app._update_poll_once()
        self.assertEqual(app._update_state["state"], "behind")
        self.assertNotIn("since", app._update_state)
        self.assertEqual(self.emitted[-1][1]["state"], "behind")

    def test_refresh_clears_updating_at_once(self):
        app._update_refresh()
        self.assertEqual(app._update_state["state"], "behind")
        self.assertFalse(app._update_in_progress())

    def test_the_fallback_ends_with_a_refresh(self):
        """Update button: the unit cannot be started, the fallback runs and the
        rig is busy. The state must not stay 'updating'."""
        app._update_state.update(state="unknown")
        app._update_state.pop("since")
        refused = subprocess.CompletedProcess([], 1, "", "Unit not found")

        class _Now:
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                self.target()

        with mock.patch.object(app.T, "run_bounded", return_value=refused), \
             mock.patch.object(app, "_git", return_value="abc one"), \
             mock.patch.object(app, "emit_log", lambda m: None), \
             mock.patch.object(app, "_update_in_process") as fallback, \
             mock.patch.object(app.threading, "Thread", _Now):
            app.on_update_now()
        fallback.assert_called_once()
        self.assertEqual(app._update_state["state"], "behind")
        self.assertFalse(app._update_in_progress())

    def test_unit_running_states(self):
        def run(out):
            with mock.patch.object(app.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, out, "")):
                return app._update_unit_running()
        self.assertTrue(run("activating\n"))
        self.assertFalse(run("inactive\n"))
        self.assertFalse(run("failed\n"))
        with mock.patch.object(app.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("systemctl", 10)):
            self.assertFalse(app._update_unit_running())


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

    @staticmethod
    def _alive(pid):
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def _gone(self, pid, within=5.0):
        end = time.monotonic() + within
        while self._alive(pid) and time.monotonic() < end:
            time.sleep(0.05)
        return not self._alive(pid)

    def test_a_script_that_does_not_end_is_killed_with_its_children(self):
        code = ("import os, subprocess, sys, time; "
                "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "print(os.getpid(), c.pid, flush=True); time.sleep(60)")
        rc, logs = self._run(code, 1)
        self.assertIsNone(rc)
        script_pid, child_pid = (int(x) for x in logs[0].split())
        self.assertTrue(self._gone(script_pid), "the script still runs")
        self.assertTrue(self._gone(child_pid), "the script's child still runs")

    def test_a_child_in_another_process_group_is_ended_before_the_return(self):
        """`timeout` in the script puts git and pip into a process group of
        their own. Such a child is in the script's session all the same; it
        must have ended when the function returns, also when it ignores
        SIGTERM."""
        child = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 "print('ready', flush=True); time.sleep(60)")
        code = ("import os, subprocess, sys, time; "
                f"c = subprocess.Popen([sys.executable, '-c', {child!r}], "
                "process_group=0, stdout=subprocess.PIPE); c.stdout.readline(); "
                "print(os.getpid(), c.pid, os.getpgid(c.pid), flush=True); time.sleep(60)")
        with mock.patch.object(app.T, "TERMINATE_GRACE_S", 0.5):
            rc, logs = self._run(code, 1)
        self.assertIsNone(rc)
        script_pid, child_pid, child_pgid = (int(x) for x in logs[0].split())
        self.assertNotEqual(child_pgid, script_pid)
        # No wait here: both are gone at the return.
        self.assertFalse(self._alive(child_pid), "the child in the other group still runs")
        self.assertFalse(self._alive(script_pid), "the script still runs")

    def test_session_pids_reads_field_six(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, name, state, sid in ((10, "bash", "S", 10), (11, "a b) c", "S", 10),
                                          (12, "pip", "Z", 10), (13, "x", "S", 99)):
                os.makedirs(os.path.join(d, str(pid)))
                Path(d, str(pid), "stat").write_text(
                    f"{pid} ({name}) {state} 1 {pid} {sid} 0 -1 0\n")
            os.makedirs(os.path.join(d, "self"))
            self.assertEqual(app._session_pids(10, d), [10, 11])
            self.assertEqual(app._session_pids(10, d + "/missing"), [])

    def test_a_child_that_keeps_the_pipe_open_does_not_block(self):
        # The script ends at once; its child holds stdout for 8 s, the way a
        # root child that cannot be killed would. The real join runs, with a
        # shorter limit, and must return at that limit.
        code = ("import subprocess, sys; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); "
                "print('done', flush=True)")
        start = time.monotonic()
        with mock.patch.object(app.T, "STREAM_DRAIN_TIMEOUT_S", 0.5):
            rc, logs = self._run(code, 30)
        waited = time.monotonic() - start
        self.assertEqual(rc, 0)
        self.assertEqual(logs, ["done"])
        self.assertGreaterEqual(waited, 0.5)     # it did wait for the reader
        self.assertLess(waited, 5)               # and not for the end of the pipe


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
""""Stop run" for an action that the UI started (station/ui/app.py, on_stop_run).

The actions run in the UI process on a worker thread. A stop is delivered at
the worker's next log line; a command that runs at that moment is waited for.

Skipped where Flask is not installed (the app module needs it).
"""
import collections
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from station import timeouts  # noqa: E402

try:
    import station.ui.app as app
except ModuleNotFoundError as exc:
    # Only a missing Flask skips the tests. Any other import error is a defect.
    if exc.name not in ("flask", "flask_socketio"):
        raise
    app = None


@unittest.skipIf(app is None, "Flask not installed")
class StopRunTest(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.foreign = None
        self.release = mock.Mock()
        self.status = mock.Mock()
        emit = mock.Mock(side_effect=lambda event, data=None, **kw:
                         self.logs.append(data["msg"]) if event == "log" else None)
        for target, name, new in (
            (app.socketio, "emit", emit),
            (app, "_control_queue", collections.OrderedDict()),
            (app, "_control_queue_state", {"draining": False}),
            (app, "_manual_actions", {"count": 0}),
            (app, "_run_ctl", {"what": None, "thread": None, "stop": False,
                               "delivered": False}),
            (app, "_RIG_LOCK", threading.Lock()),
            (app.rig_lock, "try_acquire", lambda: None if self.foreign else 7),
            (app.rig_lock, "holder", lambda: self.foreign),
            (app.rig_lock, "release", self.release),
            (app, "_ci_job_on_rig", mock.Mock(return_value=False)),
            (app, "_dependencies_missing", mock.Mock(return_value="")),
            (app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")),
            (app, "set_status", self.status),
        ):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    @property
    def text(self):
        return "\n".join(self.logs)

    def wait_free(self, within=10.0):
        end = time.monotonic() + within
        while time.monotonic() < end:
            if not app._RIG_LOCK.locked() and app._run_ctl["what"] is None \
                    and not app._manual_action_running():
                return
            time.sleep(0.01)
        self.fail("the action did not end")

    def start(self, body, what="run_tests", status="testing"):
        self.assertTrue(app._run_exclusive(what, status, body))

    def stepping_action(self, steps, cleanup):
        """An action like the test runner: one log line per test, a failed
        test is caught and the run goes on, cleanup at the end."""
        started, go = threading.Event(), threading.Event()

        def body():
            try:
                for n in range(1, 6):
                    try:
                        app.emit_log(f"test {n}")
                        steps.append(n)
                        if n == 2:
                            started.set()
                            go.wait(5)
                    except Exception as exc:        # one failed test
                        app.emit_log(f"test {n} failed: {exc}")
                app.set_status("idle")
            finally:
                app._stop_disarm()
                app.emit_log("cleanup")             # logs, and must not be cut
                cleanup.append(True)

        return body, started, go

    def test_stop_during_the_test_runner_ends_at_the_next_step(self):
        steps, cleanup = [], []
        body, started, go = self.stepping_action(steps, cleanup)
        self.start(body)
        self.assertTrue(started.wait(5))
        self.assertEqual(app.on_stop_run(), "stopping")
        self.assertTrue(app._RIG_LOCK.locked())      # test 2 still runs
        go.set()
        self.wait_free()
        self.assertEqual(steps, [1, 2])              # test 2 ended, test 3 did not start
        self.assertEqual(cleanup, [True])            # the action's own cleanup ran
        self.assertIn("stop requested: run_tests stops at its next log line", self.text)
        self.assertIn("run_tests: stopped by the user.", self.text)
        self.assertIn("flash both halves, or reset them", self.text)
        self.status.assert_called_with("idle")
        self.release.assert_called_with(7)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_a_second_stop_click_is_ignored_with_a_log_line(self):
        steps, cleanup = [], []
        body, started, go = self.stepping_action(steps, cleanup)
        self.start(body)
        self.assertTrue(started.wait(5))
        self.assertEqual(app.on_stop_run(), "stopping")
        self.assertEqual(app.on_stop_run(), "already")
        self.assertIn("stop: already requested for run_tests", self.text)
        go.set()
        self.wait_free()
        self.assertEqual(self.text.count("stopped by the user"), 1)

    def test_stop_with_nothing_running(self):
        self.assertEqual(app.on_stop_run(), "nothing")
        self.assertIn("stop: nothing runs.", self.text)
        self.assertFalse(app._RIG_LOCK.locked())
        # A later action is not stopped by that click.
        ran = []
        self.start(lambda: (app.emit_log("step"), ran.append(1)))
        self.wait_free()
        self.assertEqual(ran, [1])

    def test_stop_while_a_foreign_process_holds_the_lock(self):
        self.foreign = "456 station.test_runner"
        self.assertEqual(app.on_stop_run(), "foreign")
        self.assertIn("The rig is used by 456 station.test_runner, which the UI cannot stop",
                      self.text)
        self.assertIn("cancel the run on GitHub", self.text)

    def test_only_the_worker_thread_is_stopped(self):
        """The firmware console reader logs from another thread. A stop must
        not end that thread and count as delivered."""
        started, go = threading.Event(), threading.Event()
        other = []

        def body():
            started.set()
            go.wait(5)
            app.emit_log("next step")
            other.append("not reached")

        self.start(body)
        self.assertTrue(started.wait(5))
        app.on_stop_run()
        t = threading.Thread(target=lambda: (app.emit_log("[qmk] line"), other.append("console")))
        t.start()
        t.join()
        self.assertEqual(other, ["console"])
        go.set()
        self.wait_free()
        self.assertEqual(other, ["console"])
        self.assertIn("stopped by the user", self.text)

    def test_a_stop_during_the_cleanup_does_not_cut_it(self):
        in_cleanup, go = threading.Event(), threading.Event()
        done = []

        def body():
            try:
                app.emit_log("work")
                app.set_status("idle")
            finally:
                app._stop_disarm()
                in_cleanup.set()
                go.wait(5)
                app.emit_log("releasing the pins")
                done.append(True)

        self.start(body)
        self.assertTrue(in_cleanup.wait(5))
        self.assertEqual(app.on_stop_run(), "nothing")
        go.set()
        self.wait_free()
        self.assertEqual(done, [True])
        self.assertNotIn("stopped by the user", self.text)

    def test_a_stop_is_not_delivered_inside_restore_code(self):
        """The log lines of a held section do not raise. The stop comes at
        the first log line after it."""
        from station import stop_points
        in_restore, go = threading.Event(), threading.Event()
        done = []

        def body():
            app.emit_log("work")
            try:
                pass
            finally:
                with stop_points.held():
                    in_restore.set()
                    go.wait(5)
                    app.emit_log("restore OS setting: ok")
                    done.append("idle style restored")
            app.emit_log("next test")
            done.append("went on")

        self.start(body)
        self.assertTrue(in_restore.wait(5))
        self.assertEqual(app.on_stop_run(), "stopping")
        go.set()
        self.wait_free()
        self.assertEqual(done, ["idle style restored"])
        self.assertIn("restore OS setting: ok", self.text)
        self.assertIn("run_tests: stopped by the user", self.text)
        self.assertFalse(stop_points.is_held())

    def test_held_sections_nest_and_are_per_thread(self):
        from station import stop_points
        other = []
        with stop_points.held():
            with stop_points.held():
                pass
            self.assertTrue(stop_points.is_held())
            t = threading.Thread(target=lambda: other.append(stop_points.is_held()))
            t.start()
            t.join()
        self.assertFalse(stop_points.is_held())
        self.assertEqual(other, [False])

    def test_every_finally_block_of_the_runners_that_logs_is_held(self):
        """A ``finally`` block in the test code that writes a log line has a
        stop point in it. It must be one ``with stop_points.held():`` block,
        or a stop there skips the rest of the restore."""
        import ast
        station = Path(app.__file__).resolve().parents[1]
        # Helpers of the runner that log and are called from a finally block.
        helpers = {"_apply_cue_release", "_apply_cue_report", "_stop_watch_if_recording"}

        def name(call):
            f = call.func
            return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")

        def is_held(stmt):
            return (isinstance(stmt, ast.With) and len(stmt.items) == 1
                    and ast.unparse(stmt.items[0].context_expr) == "stop_points.held()")

        checked = 0
        for file in ("hil_tests.py", "test_runner.py"):
            tree = ast.parse((station / file).read_text())
            held = {id(n) for w in ast.walk(tree) if is_held(w) for n in ast.walk(w)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Try) or not node.finalbody or id(node) in held:
                    continue
                calls = {name(c) for b in node.finalbody for c in ast.walk(b)
                         if isinstance(c, ast.Call)}
                if not calls & ({"log"} | helpers):
                    continue
                checked += 1
                with self.subTest(file=file, line=node.finalbody[0].lineno):
                    self.assertEqual(len(node.finalbody), 1)
                    self.assertTrue(is_held(node.finalbody[0]))
        self.assertGreater(checked, 0)

    def test_a_stop_at_the_console_line_of_the_reset_stops_the_console(self):
        """Measure phase: the log line after the console start is a stop
        point. The console reader must not stay running."""
        console = mock.Mock()
        runner = mock.Mock()
        runner.wait_for_master_ready.return_value = True

        def log(msg):
            if "firmware console recorded" in msg:
                raise app._RunStopped()

        with mock.patch.dict(sys.modules, {
                "station.flash": mock.Mock(),
                "station.hid": mock.Mock(HIDConsole=mock.Mock(return_value=console)),
                "station.test_runner": mock.Mock(TestRunner=mock.Mock(return_value=runner)),
                "station.console_log": mock.Mock()}), \
             mock.patch.object(app.time, "sleep"):
            with self.assertRaises(app._RunStopped):
                app._staggered_reset(log)
        console.start.assert_called_once()
        console.stop.assert_called_once()
        runner.settle_master.assert_not_called()
        runner.raw.close.assert_called_once()

    def test_the_stop_message_does_not_promise_an_end_at_the_time_limit(self):
        started, release = threading.Event(), threading.Event()

        def body():
            started.set()          # _run_ctl names this action from before body()
            release.wait()         # no limit: the finally below sets it

        self.start(body)
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(app.on_stop_run(), "stopping")
        finally:
            release.set()
        self.wait_free()
        self.assertIn(f"gets SIGTERM after {app.T.PICOTOOL_LOAD_TIMEOUT_S} s", self.text)
        self.assertIn("sudo kill <pid>", self.text)
        self.assertNotIn("ends by itself or at its time limit", self.text)

    def test_after_the_stop_the_queued_controls_run(self):
        steps, cleanup = [], []
        body, started, go = self.stepping_action(steps, cleanup)
        ran = []
        self.start(body)
        self.assertTrue(started.wait(5))
        self.assertEqual(app._submit_control("reset_board:left", "reset left asserted",
                                             lambda: ran.append("reset")), "queued")
        app.on_stop_run()
        go.set()
        end = time.monotonic() + 5
        while not ran and time.monotonic() < end:
            time.sleep(0.01)
        self.wait_free()
        self.assertEqual(ran, ["reset"])
        self.assertLess(self.text.index("stopped by the user"),
                        self.text.index("running the queued control: reset left asserted"))

    def test_stop_during_a_sudo_command_waits_for_it(self):
        """The action runs a sudo command (a firmware load) whose log line is
        written while the command still runs. The stop does not leave
        run_bounded() before sudo has ended, and it takes effect afterwards."""
        events = []
        in_command, go = threading.Event(), threading.Event()
        polls = iter([None, None, 0])
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)

        def communicate(timeout):
            in_command.set()
            go.wait(5)
            raise subprocess.TimeoutExpired("sudo", timeout)   # the load hangs
        proc.communicate.side_effect = communicate
        proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)

        def poll():
            r = next(polls)
            events.append(("poll", r))
            return r
        proc.poll.side_effect = poll

        def body():
            try:
                timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                     log=app.emit_log)
            finally:
                events.append(("left run_bounded", proc.poll.call_count))
            events.append(("not reached", None))

        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[4243]), \
             mock.patch.object(timeouts.time, "sleep", lambda s: None):
            self.start(body, what="flash-left", status="flashing-left")
            self.assertTrue(in_command.wait(5))
            self.assertEqual(app.on_stop_run(), "stopping")
            self.assertIn("A command that runs now is waited for", self.text)
            go.set()
            self.wait_free()
        # run_bounded() was left only after the third poll said "ended".
        self.assertEqual([e for e in events if e[0] != "poll"], [("left run_bounded", 3)])
        self.assertEqual(events[-2], ("poll", 0))
        proc.kill.assert_not_called()
        self.assertIn("did not end on SIGTERM", self.text)     # the stuck line was written
        self.assertIn("flash-left: stopped by the user.", self.text)
        self.assertIn("can be in BOOTSEL mode or without complete firmware", self.text)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_run_bounded_raises_an_exception_of_the_log_after_the_command(self):
        class Stop(BaseException):
            pass
        order = []
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 300)
        proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)
        proc.poll.side_effect = lambda: order.append("poll") or (0 if order.count("poll") > 1 else None)

        def log(msg):
            order.append("log")
            raise Stop()

        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[]), \
             mock.patch.object(timeouts.time, "sleep", lambda s: None):
            with self.assertRaises(Stop):
                timeouts.run_bounded(["sudo", "x"], 300, log=log)
        self.assertEqual(order, ["log", "poll", "poll", "log"])

    def test_the_actions_disarm_the_stop_before_their_cleanup(self):
        import inspect
        for handler, cleanup in ((app.on_flash, "fc.cleanup()"),
                                 (app.on_run_tests, "runner.cleanup()"),
                                 (app.on_run_perf, "runner.cleanup()")):
            with self.subTest(handler=handler.__name__):
                src = inspect.getsource(handler)
                self.assertLess(src.index("_stop_disarm()"), src.index(cleanup))

    def test_the_stop_button_is_enabled_for_the_actions_of_this_ui(self):
        root = Path(app.__file__).parent
        self.assertIn('id="btn-stop-run"', (root / "templates" / "index.html").read_text())
        js = (root / "static" / "app.js").read_text()
        self.assertIn("document.getElementById('btn-stop-run').disabled = !ownRun;", js)
        self.assertIn("socket.emit('stop_run', {});", js)


if __name__ == "__main__":
    unittest.main()

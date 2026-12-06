#!/usr/bin/env python3
"""Manual controls during a run are queued (station/ui/app.py, _submit_control).

A click on USB power, BOOTSEL, reset or handedness while a run uses the rig is
stored and executed when the rig is free again. On a free rig it runs at once.

Skipped where Flask is not installed (the app module needs it).
"""
import collections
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


@unittest.skipIf(app is None, "Flask not installed")
class ControlQueueTest(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.ran = []
        self.foreign = None            # holder text while another process has the lock
        self.release = mock.Mock()
        for target, name, new in (
            (app, "emit_log", self.logs.append),
            (app, "_control_queue", collections.OrderedDict()),
            (app, "_control_queue_state", {"draining": False}),
            (app, "_manual_actions", {"count": 0}),
            (app, "_RIG_LOCK", threading.Lock()),
            (app.rig_lock, "try_acquire", lambda: None if self.foreign else 7),
            (app.rig_lock, "holder", lambda: self.foreign),
            (app.rig_lock, "release", self.release),
            (app.socketio, "emit", mock.Mock()),
            (app, "_ci_job_on_rig", mock.Mock(return_value=False)),
            (app, "_dependencies_missing", mock.Mock(return_value="")),
            (app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")),
            (app, "set_status", mock.Mock()),
        ):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    @property
    def text(self):
        return "\n".join(self.logs)

    def control(self, name):
        return lambda: self.ran.append(name)

    def settle(self, within=5.0):
        """Wait until no control runs and no drain is in progress."""
        end = time.monotonic() + within
        while time.monotonic() < end:
            with app._control_queue_lock:
                draining = app._control_queue_state["draining"]
            if not draining and not app._manual_actions["count"]:
                return
            time.sleep(0.01)
        self.fail("the controls did not end")

    def test_a_click_on_a_free_rig_runs_at_once(self):
        self.assertEqual(app._submit_control("usb_power:left", "USB power left on",
                                             self.control("usb")), "started")
        self.settle()
        self.assertEqual(self.ran, ["usb"])
        self.assertEqual(app._queued_controls(), [])
        self.assertNotIn("queued", self.text)
        # The try of the rig lock was released at once.
        self.release.assert_called_once_with(7)
        self.assertFalse(app._RIG_LOCK.locked())

    def test_a_click_during_a_run_of_this_ui_is_queued_and_runs_after_it(self):
        in_run, end_run = threading.Event(), threading.Event()

        def run():
            in_run.set()
            end_run.wait(5)
            self.ran.append("run")

        self.assertTrue(app._run_exclusive("run_tests", "testing", run))
        self.assertTrue(in_run.wait(5))
        self.assertEqual(app._submit_control("reset_board:left", "reset left asserted",
                                             self.control("reset")), "queued")
        self.assertEqual(self.ran, [])
        self.assertEqual(app._queued_controls(), ["reset left asserted"])
        self.assertIn("queued: reset left asserted runs after the current run", self.text)
        self.assertIn("an action of this UI", self.text)
        end_run.set()
        end = time.monotonic() + 5
        while self.ran != ["run", "reset"] and time.monotonic() < end:
            time.sleep(0.01)
        self.settle()
        self.assertEqual(self.ran, ["run", "reset"])       # after the run, with no tick
        self.assertEqual(app._queued_controls(), [])
        self.assertIn("running the queued control: reset left asserted", self.text)

    def test_the_same_control_twice_keeps_one_entry_with_the_last_state(self):
        self.foreign = "123 test_runner"
        self.assertEqual(app._submit_control("usb_power:left", "USB power left off",
                                             self.control("off")), "queued")
        self.assertEqual(app._submit_control("bootsel:left", "BOOTSEL left asserted",
                                             self.control("bootsel")), "queued")
        self.assertEqual(app._submit_control("usb_power:left", "USB power left on",
                                             self.control("on")), "replaced")
        # One entry per control; the place of the first click is kept.
        self.assertEqual(app._queued_controls(), ["USB power left on", "BOOTSEL left asserted"])
        self.assertIn("replaces the earlier click", self.text)
        self.foreign = None
        self.assertTrue(app._drain_control_queue())
        self.settle()
        self.assertEqual(self.ran, ["on", "bootsel"])

    def test_the_two_sides_are_two_controls(self):
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "USB power left off", self.control("l"))
        app._submit_control("usb_power:right", "USB power right off", self.control("r"))
        self.assertEqual(len(app._queued_controls()), 2)

    def test_two_controls_run_in_the_order_of_their_first_click(self):
        self.foreign = "123 test_runner"
        for key in ("set_handedness", "reset_board:right", "bootsel:left", "usb_power:left"):
            app._submit_control(key, key, self.control(key))
        self.foreign = None
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["set_handedness", "reset_board:right", "bootsel:left",
                                    "usb_power:left"])

    def test_a_foreign_lock_holder_queues_and_the_check_drains(self):
        """A CI job holds var/rig.lock. The click waits; the periodic check
        runs it when the lock is free."""
        self.foreign = "456 station.test_runner"
        self.assertEqual(app._submit_control("bootsel:right", "BOOTSEL right asserted",
                                             self.control("bootsel")), "queued")
        self.assertIn("the rig is used by 456 station.test_runner", self.text)
        self.assertFalse(app._drain_control_queue())       # still held
        self.assertEqual(self.ran, [])
        self.foreign = None
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            if len(sleeps) > 1:
                raise SystemExit      # ends the loop of this test

        with mock.patch.object(app.time, "sleep", sleep):
            with self.assertRaises(SystemExit):
                app._control_queue_loop()
        self.assertEqual(sleeps[0], app.T.CODE_WATCH_INTERVAL_S)   # no new interval
        self.settle()
        self.assertEqual(self.ran, ["bootsel"])

    def test_a_click_behind_waiting_entries_is_queued_also_on_a_free_rig(self):
        """The rig is free again and the check has not run yet. A new click
        does not overtake the entries that wait: it is added, and the queue is
        drained at once."""
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "first", self.control("first"))
        self.foreign = None
        self.assertEqual(app._submit_control("bootsel:left", "second", self.control("second")),
                         "queued")
        self.settle()
        self.assertEqual(self.ran, ["first", "second"])

    def test_manual_action_is_true_while_a_click_waits(self):
        client = app.app.test_client()
        self.assertFalse(client.get("/status").get_json()["manual_action"])
        self.assertEqual(client.get("/status").get_json()["queued_controls"], [])
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "USB power left off", self.control("usb"))
        body = client.get("/status").get_json()
        self.assertTrue(body["manual_action"])
        self.assertEqual(body["queued_controls"], ["USB power left off"])
        self.assertEqual(app._manual_action_running(), "a manual control waits in the queue")
        # The form self-update.sh reads.
        self.assertRegex(client.get("/status").get_data(as_text=True),
                         r'"manual_action"\s*:\s*true')
        # The restart of the service waits too.
        self.assertIn("a manual control waits in the queue", app._rig_in_use())
        self.foreign = None
        app._drain_control_queue()
        self.settle()
        self.assertFalse(client.get("/status").get_json()["manual_action"])

    def test_an_action_that_raises_does_not_block_the_rest(self):
        self.foreign = "123 test_runner"
        app._submit_control("bootsel:left", "BOOTSEL left asserted",
                            mock.Mock(side_effect=RuntimeError("boom")))
        app._submit_control("usb_power:left", "USB power left on", self.control("usb"))
        self.foreign = None
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["usb"])
        self.assertIn("the queued control BOOTSEL left asserted failed: boom", self.text)
        self.assertEqual(app._queued_controls(), [])
        self.assertEqual(app._manual_action_running(), "")

    def test_a_run_that_starts_during_the_drain_stops_it(self):
        self.foreign = "123 test_runner"

        def first():
            self.ran.append("first")
            self.foreign = "789 station.ci_sync"       # a CI job took the rig

        app._submit_control("bootsel:left", "first", first)
        app._submit_control("usb_power:left", "second", self.control("second"))
        self.foreign = None
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["first"])
        self.assertEqual(app._queued_controls(), ["second"])

    def test_a_queued_control_holds_the_rig_while_it_runs(self):
        """A run of this UI that is requested during a queued control is
        refused, and the rig lock file is held for a CI job to wait on."""
        self.foreign = "123 test_runner"
        seen = {}

        def body():
            seen["ui_lock"] = app._RIG_LOCK.locked()
            seen["releases"] = self.release.call_count
            seen["run"] = app._run_exclusive("run_tests", "testing", lambda: None)
            self.ran.append("usb")

        app._submit_control("usb_power:left", "USB power left off", body)
        self.foreign = None
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["usb"])
        self.assertTrue(seen["ui_lock"])
        self.assertFalse(seen["run"])
        self.assertIn("rig busy — run_tests ignored", self.text)
        # The lock file of the reservation is released after the control.
        self.release.assert_called_with(7)
        self.assertGreater(self.release.call_count, seen["releases"])
        self.assertFalse(app._RIG_LOCK.locked())

    def test_the_rig_is_reserved_before_the_entry_leaves_the_queue(self):
        """A run takes the rig between the check that starts the worker and
        the worker's reservation. The entry stays in the queue."""
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "USB power left off", self.control("usb"))
        self.foreign = None
        real = app._reserve_rig

        def taken_meanwhile():
            app._RIG_LOCK.acquire()                # a run of this UI started
            try:
                return real()
            finally:
                app._RIG_LOCK.release()

        with mock.patch.object(app, "_reserve_rig", taken_meanwhile):
            app._drain_control_queue()
            self.settle()
        self.assertEqual(self.ran, [])
        self.assertEqual(app._queued_controls(), ["USB power left off"])
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["usb"])

    def test_a_queued_control_that_raises_releases_the_rig(self):
        self.foreign = "123 test_runner"
        app._submit_control("bootsel:left", "BOOTSEL left asserted",
                            mock.Mock(side_effect=RuntimeError("boom")))
        self.foreign = None
        held = []
        with mock.patch.object(app, "_release_rig",
                               side_effect=lambda r: (held.append(r), app._RIG_LOCK.release())):
            app._drain_control_queue()
            self.settle()
        self.assertEqual(held[0], (7,))            # the reservation of the failed control
        self.assertFalse(app._RIG_LOCK.locked())

    def test_queued_controls_are_dropped_when_the_lock_file_cannot_be_opened(self):
        """The UI lock alone does not keep a CI job away: no entry is executed,
        every entry leaves the queue, and one log line names them."""
        with app._RIG_LOCK:                        # a run of this UI
            app._submit_control("usb_power:left", "x", self.control("usb"))
            app._submit_control("bootsel:left", "y", self.control("bootsel"))
        with mock.patch.object(app.rig_lock, "try_acquire", side_effect=OSError("denied")):
            app._drain_control_queue()
            self.settle()
            app._drain_control_queue()             # nothing left: no second line
            self.settle()
        self.assertEqual(self.ran, [])
        self.assertEqual(app._queued_controls(), [])
        self.assertFalse(app._RIG_LOCK.locked())
        self.assertEqual(self.text.count("cannot open the rig lock (denied) — the queued "
                                         "controls are dropped: x, y."), 1)
        # A new click after the lock works again runs.
        app._submit_control("usb_power:left", "x", self.control("usb"))
        self.settle()
        self.assertEqual(self.ran, ["usb"])

    def test_a_click_is_counted_before_its_check_of_the_rig(self):
        """The updater takes the rig lock first and asks /status second. A
        click that found the rig free before that must be visible then."""
        seen = []
        real = app._rig_used_by_a_run

        def check():
            seen.append(app._manual_action_running())
            return real()

        with mock.patch.object(app, "_rig_used_by_a_run", check):
            app._submit_control("usb_power:left", "x", self.control("usb"))
        self.settle()
        self.assertEqual(seen, ["a manual control action is running"])
        self.assertEqual(app._manual_actions["count"], 0)
        # Queued: visible without a gap, through the queue.
        self.foreign = "123 test_runner"
        app._submit_control("bootsel:left", "y", self.control("boot"))
        self.assertEqual(app._manual_actions["count"], 0)
        self.assertEqual(app._manual_action_running(), "a manual control waits in the queue")

    def test_the_page_gets_the_keys_of_the_queued_controls(self):
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "USB power left off", self.control("usb"))
        app.socketio.emit.assert_called_with(
            "control_queue", {"queued": ["USB power left off"], "keys": ["usb_power:left"]})
        self.assertEqual(app.app.test_client().get("/status").get_json()["queued_keys"],
                         ["usb_power:left"])

    def test_the_page_shows_the_queue_and_inverts_a_queued_toggle(self):
        root = Path(app.__file__).parent
        self.assertIn('id="control-queue"', (root / "templates" / "index.html").read_text())
        js = (root / "static" / "app.js").read_text()
        self.assertIn("socket.on('control_queue', ({ queued, keys }) => "
                      "showControlQueue(queued, keys));", js)
        self.assertIn("const waits = queuedKeys.has(key) || unconfirmed.has(key);", js)
        self.assertIn("(waits && key in pendingToggle) ? !pendingToggle[key] : !shown", js)
        self.assertIn("if (!queuedKeys.has(key)) unconfirmed.add(key);", js)
        self.assertIn("if (result === 'queued' || result === 'replaced') return;", js)
        for key in ("`usb_power:${side}`", "`bootsel:${side}`", "`reset_board:${side}`"):
            self.assertIn(f"nextToggle({key},", js)
            self.assertIn(f"', {key}, {{ side, ", js)          # sendToggle with the same key

    def test_the_handlers_answer_the_page_with_the_result(self):
        with mock.patch.object(app, "_submit_control", return_value="queued"):
            self.assertEqual(app.on_usb_power({"side": "left", "on": False}), "queued")
            self.assertEqual(app.on_bootsel({"side": "left", "asserted": True}), "queued")
            self.assertEqual(app.on_reset_board({"side": "right", "asserted": False}), "queued")
            self.assertEqual(app.on_set_handedness({"master_is_left": True}), "queued")

    def test_the_start_removes_the_pending_restart_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "restart-pending"
            with mock.patch.object(app, "RESTART_PENDING", f):
                app._clear_restart_pending()           # no file: nothing
                f.write_text("")
                app._clear_restart_pending()
                self.assertFalse(f.exists())
            with mock.patch.object(app, "RESTART_PENDING", Path(d)), \
                 self.assertLogs(app._log, "WARNING") as cm:
                app._clear_restart_pending()           # cannot be removed: a warning
            self.assertIn("restarts the service once more", cm.output[0])
        src = Path(app.__file__).read_text()
        entry = src[src.index('if __name__ == "__main__":'):]
        self.assertLess(entry.index("_clear_restart_pending()"), entry.index("socketio.run("))
        # The same file as in the updater.
        script = (Path(app.__file__).resolve().parents[2] / "scripts" / "self-update.sh").read_text()
        self.assertIn('RESTART_PENDING="$REPO_DIR/var/restart-pending"', script)
        self.assertEqual(app.RESTART_PENDING, app.REPO_ROOT / "var" / "restart-pending")

    def test_a_queued_control_is_dropped_on_an_incomplete_checkout(self):
        """A CI sync held the rig, failed, and released it. The gate of a new
        run applies to the queued controls too: they are dropped with a log
        line, and the rig is released."""
        for gate, why in (("_checkout_incomplete", "the checkout is incomplete"),
                          ("_dependencies_missing", "the dependencies are not installed")):
            with self.subTest(gate=gate):
                self.foreign = "789 station.ci_sync"
                app._submit_control("usb_power:left", "USB power left off", self.control("usb"))
                app._submit_control("bootsel:left", "BOOTSEL left asserted", self.control("boot"))
                self.foreign = None
                with mock.patch.object(app, gate, return_value=why):
                    app._drain_control_queue()
                    self.settle()
                self.assertEqual(self.ran, [])
                self.assertEqual(app._queued_controls(), [])
                self.assertIn(f"the queued control USB power left off is dropped: {why}", self.text)
                self.assertIn(f"the queued control BOOTSEL left asserted is dropped: {why}", self.text)
                self.assertFalse(app._RIG_LOCK.locked())
                self.assertEqual(app._manual_action_running(), "")
                self.logs.clear()

    def test_a_control_waits_for_the_whole_ci_job(self):
        """Between two steps of a CI job nothing holds the rig lock. A control
        clicked or queued then still waits: it would change the state the
        job's test step starts from."""
        with mock.patch.object(app, "_ci_job_on_rig", return_value=True):
            self.assertEqual(app._submit_control("reset_board:left", "reset left asserted",
                                                 self.control("reset")), "queued")
            app._drain_control_queue()
            self.settle()
            self.assertEqual(self.ran, [])
            self.assertEqual(app._queued_controls(), ["reset left asserted"])
        app._drain_control_queue()
        self.settle()
        self.assertEqual(self.ran, ["reset"])
        self.assertFalse(app._RIG_LOCK.locked())

    def test_an_unreadable_lock_file_runs_the_control_as_before(self):
        with mock.patch.object(app.rig_lock, "try_acquire", side_effect=OSError("denied")):
            self.assertEqual(app._submit_control("usb_power:left", "x", self.control("usb")),
                             "started")
        self.settle()
        self.assertEqual(self.ran, ["usb"])

    def test_the_handlers_submit_one_entry_per_control(self):
        calls = []
        with mock.patch.object(app, "_submit_control",
                               lambda key, label, body: calls.append((key, label))):
            app.on_usb_power({"side": "left", "on": False})
            app.on_usb_power({"side": "right", "on": True})
            app.on_bootsel({"side": "left", "asserted": True})
            app.on_reset_board({"side": "right", "asserted": False})
            app.on_set_handedness({"master_is_left": True})
            app.on_usb_power({"side": "up", "on": True})          # not valid: ignored
        self.assertEqual(calls, [
            ("usb_power:left", "USB power left off"),
            ("usb_power:right", "USB power right on"),
            ("bootsel:left", "BOOTSEL left asserted"),
            ("reset_board:right", "reset right released"),
            ("set_handedness", "handedness: USB half = left"),
        ])

    def test_the_program_entry_starts_the_check(self):
        src = Path(app.__file__).read_text()
        entry = src[src.index('if __name__ == "__main__":'):]
        self.assertLess(entry.index("_start_control_queue_loop()"), entry.index("socketio.run("))

    def test_queued_controls_are_logged_when_the_station_stops(self):
        self.foreign = "123 test_runner"
        app._submit_control("usb_power:left", "USB power left off", self.control("usb"))
        fc = mock.Mock()
        with mock.patch.dict(sys.modules, {"station.flash": mock.Mock(FlashController=fc)}), \
             self.assertLogs(app._log, "WARNING") as cm:
            with self.assertRaises(SystemExit):
                app._on_sigterm(15, None)
        self.assertIn("queued controls that did not run: USB power left off", cm.output[0])


if __name__ == "__main__":
    unittest.main()

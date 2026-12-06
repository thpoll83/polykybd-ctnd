#!/usr/bin/env python3
"""The red banner for a rig lock file that cannot be opened.

rig_lock.check_open() opens and closes var/rig.lock without taking the lock.
station/ui/app.py shows the banner ('rig_lock' event) when an attempt to take
the lock, or the check every CODE_WATCH_INTERVAL_S, cannot open the file, and
hides it once the file opens again.

The app tests are skipped where Flask is not installed.
"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from station import rig_lock  # noqa: E402

try:
    import station.ui.app as app
except ModuleNotFoundError as exc:
    # Only a missing Flask skips the tests. Any other import error is a defect.
    if exc.name not in ("flask", "flask_socketio"):
        raise
    app = None


class CheckOpenTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_a_file_that_opens_gives_empty_text(self):
        self.assertEqual(rig_lock.check_open(self.dir / "var" / "rig.lock"), "")

    def test_a_file_that_cannot_be_opened_gives_the_error(self):
        # A regular file where the var/ folder should be: mkdir and open fail,
        # also for root (the rig runs the service as root on some setups).
        (self.dir / "var").write_text("not a folder")
        error = rig_lock.check_open(self.dir / "var" / "rig.lock")
        self.assertTrue(error)
        self.assertIn("var", error)

    def test_the_check_does_not_release_a_held_lock(self):
        path = self.dir / "rig.lock"
        fd = rig_lock.try_acquire(path)
        self.assertIsNotNone(fd)
        try:
            self.assertEqual(rig_lock.check_open(path), "")
            # flock is per open file description: a second descriptor of this
            # process is refused while the first one holds the lock.
            self.assertIsNone(rig_lock.try_acquire(path))
        finally:
            rig_lock.release(fd)


@unittest.skipIf(app is None, "Flask not installed")
class BannerTest(unittest.TestCase):
    def setUp(self):
        self.emit = mock.Mock()
        self.logs = []
        for target, name, new in (
            (app.socketio, "emit", self.emit),
            (app, "emit_log", self.logs.append),
            (app, "_rig_lock_problem", {"error": ""}),
            (app, "_RIG_LOCK", threading.Lock()),
            (app, "_ci_job_on_rig", mock.Mock(return_value=False)),
            (app, "CHECKOUT_BROKEN", Path("/nonexistent/checkout-broken")),
            (app, "set_status", mock.Mock()),
        ):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def banner_events(self):
        return [c.args[1] for c in self.emit.call_args_list if c.args[0] == "rig_lock"]

    def test_a_refused_run_shows_the_banner_once(self):
        err = PermissionError(13, "Permission denied")
        with mock.patch.object(app.rig_lock, "try_acquire", side_effect=err):
            self.assertFalse(app._run_exclusive("Flash", "flashing-left", lambda: None))
            self.assertFalse(app._run_exclusive("Flash", "flashing-left", lambda: None))
        events = self.banner_events()
        self.assertEqual(len(events), 1)          # only a change is sent
        self.assertIn("Permission denied", events[0]["error"])
        self.assertEqual(events[0]["path"], str(app.rig_lock.LOCK_PATH))
        self.assertIn("cannot open the rig lock", "\n".join(self.logs))

    def test_a_lock_that_opens_again_hides_the_banner(self):
        app._set_rig_lock_problem("No space left on device")
        self.emit.reset_mock()
        with mock.patch.object(app.rig_lock, "try_acquire", return_value=None), \
             mock.patch.object(app.rig_lock, "holder", return_value="123 ci"):
            self.assertFalse(app._run_exclusive("Flash", "flashing-left", lambda: None))
        self.assertEqual(self.banner_events(), [{"error": "", "path": str(app.rig_lock.LOCK_PATH)}])

    def test_the_periodic_check_sets_and_clears_the_banner(self):
        with mock.patch.object(app.rig_lock, "check_open", return_value="Read-only file system"):
            app._check_rig_lock_file()
            app._check_rig_lock_file()
        with mock.patch.object(app.rig_lock, "check_open", return_value=""):
            app._check_rig_lock_file()
        self.assertEqual([e["error"] for e in self.banner_events()],
                         ["Read-only file system", ""])

    def test_a_queued_control_that_cannot_take_the_lock_shows_the_banner(self):
        with mock.patch.object(app.rig_lock, "try_acquire", side_effect=OSError(30, "Read-only file system")):
            self.assertIsNone(app._reserve_rig())
        self.assertIn("Read-only file system", self.banner_events()[0]["error"])

    def test_a_failed_send_does_not_lose_the_lock_descriptor(self):
        self.emit.side_effect = RuntimeError("socket down")
        app._rig_lock_problem["error"] = "old error"     # the success path sends a change
        with mock.patch.object(app.rig_lock, "try_acquire", return_value=7):
            self.assertEqual(app._try_rig_lock(), 7)

    def test_a_failed_send_keeps_the_original_oserror(self):
        self.emit.side_effect = RuntimeError("socket down")
        with mock.patch.object(app.rig_lock, "try_acquire",
                               side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(PermissionError):
                app._try_rig_lock()

    def test_the_state_is_sent_under_the_state_lock(self):
        held = []
        self.emit.side_effect = lambda event, *a, **k: (
            held.append(app._rig_lock_problem_lock.locked()) if event == "rig_lock" else None)
        app._set_rig_lock_problem("Permission denied")
        with mock.patch.object(app, "GITHUB_REPO", ""):
            app.on_connect()
        self.assertEqual(held, [True, True])

    def test_a_new_browser_gets_the_banner_state(self):
        app._set_rig_lock_problem("Permission denied")
        self.emit.reset_mock()
        with mock.patch.object(app, "GITHUB_REPO", ""):
            app.on_connect()
        self.assertEqual(self.banner_events(),
                         [{"error": "Permission denied", "path": str(app.rig_lock.LOCK_PATH)}])


if __name__ == "__main__":
    unittest.main()

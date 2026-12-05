#!/usr/bin/env python3
"""The UI's fallback update (station/ui/app.py, _update_in_process).

self-update.sh exits 0 when it applied an update and also when it deferred
because a CI job holds the rig lock. The fallback must not restart the station
service while another process holds that lock.

Skipped where Flask is not installed (the app module needs it).
"""
import sys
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


class _Proc:
    def __init__(self, rc):
        self.stdout = iter(["[self-update] line\n"])
        self._rc = rc

    def wait(self):
        return self._rc


@unittest.skipIf(app is None, "Flask not installed")
class UpdateFallbackTest(unittest.TestCase):
    def _run(self, rc, lock, heads=("aaa", "aaa")):
        """Run the fallback with a script exit code and a try_acquire result.
        `heads` is HEAD before the script and HEAD after it."""
        logs = []
        restart = mock.Mock(return_value=mock.Mock(returncode=0, stderr=""))
        release = mock.Mock()
        try_acquire = mock.Mock(side_effect=lock) if isinstance(lock, Exception) \
            else mock.Mock(return_value=lock)
        with mock.patch.object(app, "emit_log", logs.append), \
             mock.patch.object(app, "_git", mock.Mock(side_effect=list(heads))), \
             mock.patch.object(app.subprocess, "Popen", return_value=_Proc(rc)), \
             mock.patch.object(app.subprocess, "run", restart), \
             mock.patch.object(app.rig_lock, "try_acquire", try_acquire), \
             mock.patch.object(app.rig_lock, "holder", return_value="123 test_runner"), \
             mock.patch.object(app.rig_lock, "release", release):
            app._update_in_process()
        return restart, release, try_acquire, "\n".join(logs)

    def test_restarts_when_the_lock_is_free(self):
        restart, release, _, _ = self._run(0, 7)
        restart.assert_called_once()
        self.assertEqual(restart.call_args[0][0][-2:], ["restart", app.CTND_SERVICE])
        release.assert_called_once_with(7)

    def test_no_restart_while_another_process_holds_the_lock(self):
        restart, release, _, logs = self._run(0, None)
        restart.assert_not_called()
        release.assert_not_called()
        self.assertIn("the rig is in use (123 test_runner)", logs)
        self.assertIn("press Update again", logs)
        self.assertNotIn("systemctl restart", logs)

    def test_an_applied_update_names_the_restart_command(self):
        # The script moved HEAD, then another process took the lock.
        restart, _, _, logs = self._run(0, None, heads=("aaa", "bbb"))
        restart.assert_not_called()
        self.assertIn("the code IS updated", logs)
        self.assertIn(f"sudo systemctl restart {app.CTND_SERVICE}", logs)
        self.assertNotIn("press Update again", logs)

    def test_no_restart_when_the_lock_cannot_be_opened(self):
        restart, _, _, logs = self._run(0, OSError("denied"))
        restart.assert_not_called()
        self.assertIn("cannot open the rig lock", logs)

    def test_script_failure_does_not_take_the_lock(self):
        restart, _, try_acquire, _ = self._run(1, 7)
        restart.assert_not_called()
        try_acquire.assert_not_called()


if __name__ == "__main__":
    unittest.main()

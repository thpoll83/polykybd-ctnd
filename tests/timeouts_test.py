# SPDX-License-Identifier: GPL-2.0-only
"""The time limits (station/timeouts.py) and run_bounded.

The shell scripts cannot import the Python constants, so they repeat the values
they use. The copies must stay equal.
"""
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from station import timeouts

ROOT = Path(__file__).resolve().parent.parent

# script → the constants it repeats
SHELL_COPIES = {
    "scripts/self-update.sh": (
        "GIT_FETCH_TIMEOUT_S", "GIT_CHECKOUT_TIMEOUT_S", "PIP_INSTALL_TIMEOUT_S",
        "SERVICE_RESTART_TIMEOUT_S", "UPDATE_FETCH_ATTEMPTS",
    ),
    "scripts/register-runner.sh": (
        "SYSTEMCTL_QUERY_TIMEOUT_S", "HTTP_REQUEST_TIMEOUT_S", "RUNNER_CONFIG_TIMEOUT_S",
    ),
    "scripts/runner-ctl.sh": ("SERVICE_RESTART_TIMEOUT_S",),
}


class ShellCopiesTest(unittest.TestCase):
    def test_shell_values_equal_the_python_constants(self):
        for script, names in SHELL_COPIES.items():
            text = (ROOT / script).read_text()
            for name in names:
                with self.subTest(script=script, name=name):
                    found = re.findall(rf"^(?:readonly )?{name}=(\d+)\s*$", text, re.M)
                    self.assertEqual(len(found), 1, f"{name} is set {len(found)} times")
                    self.assertEqual(int(found[0]), getattr(timeouts, name))

    def test_the_inline_python_in_register_runner_uses_the_http_limit(self):
        text = (ROOT / "scripts/register-runner.sh").read_text()
        self.assertIn(f"urlopen(req, timeout={timeouts.HTTP_REQUEST_TIMEOUT_S})", text)

    def test_every_limit_is_a_positive_number(self):
        for name, value in vars(timeouts).items():
            if name.endswith(("_TIMEOUT_S", "_WAIT_S", "_POLL_S", "_INTERVAL_S")):
                with self.subTest(name=name):
                    self.assertGreater(value, 0)

    def test_the_update_script_limit_covers_its_steps(self):
        t = timeouts
        steps = (t.UPDATE_FETCH_ATTEMPTS * t.GIT_FETCH_TIMEOUT_S
                 + t.GIT_CHECKOUT_TIMEOUT_S + t.PIP_INSTALL_TIMEOUT_S)
        self.assertGreater(t.UPDATE_SCRIPT_TIMEOUT_S, steps)

    def test_the_restart_limit_is_above_the_systemd_stop_timeout(self):
        self.assertGreater(timeouts.SERVICE_RESTART_TIMEOUT_S, 90)


class RunBoundedTest(unittest.TestCase):
    PIPES = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}

    def test_returns_code_and_output(self):
        res = timeouts.run_bounded(
            [sys.executable, "-c", "import sys; print('out'); sys.exit(3)"], 30, **self.PIPES)
        self.assertEqual((res.returncode, res.stdout.strip()), (3, "out"))

    def test_check_raises_on_a_non_zero_exit(self):
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            timeouts.run_bounded(
                [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(2)"],
                30, check=True, **self.PIPES)
        self.assertEqual((ctx.exception.returncode, ctx.exception.stderr), (2, "bad"))

    def test_a_command_that_does_not_end_raises_and_is_killed(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            timeouts.run_bounded([sys.executable, "-c", "import time; time.sleep(60)"],
                                 0.5, **self.PIPES)
        self.assertLess(time.monotonic() - start, 10)

    def test_a_command_that_cannot_be_killed_does_not_block(self):
        """A root child of sudo: kill is refused. run_bounded must still return."""
        proc = mock.Mock()
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 1)
        proc.kill.side_effect = PermissionError(1, "Operation not permitted")
        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc):
            with self.assertRaises(subprocess.TimeoutExpired):
                timeouts.run_bounded(["sudo", "-n", "true"], 1)
        proc.kill.assert_called_once()
        proc.wait.assert_not_called()
        self.assertEqual(proc.communicate.call_count, 1)


if __name__ == "__main__":
    unittest.main()

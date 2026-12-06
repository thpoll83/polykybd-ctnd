# SPDX-License-Identifier: GPL-2.0-only
"""The time limits (station/timeouts.py) and run_bounded.

The shell scripts cannot import the Python constants, so they repeat the values
they use. The copies must stay equal.
"""
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from station import timeouts

ROOT = Path(__file__).resolve().parent.parent

# script → the constants it repeats
SHELL_COPIES = {
    "scripts/self-update.sh": (
        "GIT_LOCAL_TIMEOUT_S", "GIT_FETCH_TIMEOUT_S", "GIT_CHECKOUT_TIMEOUT_S",
        "PIP_INSTALL_TIMEOUT_S", "SERVICE_RESTART_TIMEOUT_S", "SYSTEMCTL_QUERY_TIMEOUT_S",
        "LINGER_POLL_S", "UPDATE_FETCH_ATTEMPTS",
    ),
    "scripts/register-runner.sh": (
        "SYSTEMCTL_QUERY_TIMEOUT_S", "HTTP_REQUEST_TIMEOUT_S", "RUNNER_CONFIG_TIMEOUT_S",
    ),
    "scripts/runner-ctl.sh": ("SERVICE_RESTART_TIMEOUT_S", "SYSTEMCTL_QUERY_TIMEOUT_S"),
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

    def test_reregistration_stops_when_the_runner_did_not_stop(self):
        """register-runner.sh --no-reinstall: exit 124 of the wrapper (its time
        limit), or a unit that is still active, ends the script before the
        credentials are removed. Read from the text: the script needs a runner
        install and a token to run."""
        text = (ROOT / "scripts/register-runner.sh").read_text()
        stop = text.index('runner_ctl stop "$RUNNER_UNIT" 2>/dev/null || stop_rc=$?')
        check = text.index('timeout "$SYSTEMCTL_QUERY_TIMEOUT_S" '
                           'systemctl is-active --quiet "$RUNNER_UNIT" || active_rc=$?')
        wipe = text.index("rm -f .runner .credentials .credentials_rsaparams")
        self.assertLess(stop, check)
        self.assertLess(check, wipe)
        self.assertIn("exit 1", text[check:wipe])

    def _stop_block(self, stop_rc, active_rc):
        """Run the stop block of register-runner.sh --no-reinstall with a
        wrapper that exits ``stop_rc`` and a `systemctl is-active` that exits
        ``active_rc``. Returns the result; "wipe" on stdout means the script
        would go on to remove the credentials."""
        text = (ROOT / "scripts/register-runner.sh").read_text()
        start = text.index("        stop_rc=0\n")
        end = text.index("    else\n", start)
        block = text[start:end]
        self.assertIn("active_rc", block)
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "systemctl"
            fake.write_text(f"#!/usr/bin/env bash\nexit {active_rc}\n")
            fake.chmod(0o755)
            script = ("set -euo pipefail\nSYSTEMCTL_QUERY_TIMEOUT_S=10\nRUNNER_UNIT=x.service\n"
                      f"runner_ctl() {{ return {stop_rc}; }}\n" + block + "    fi\necho wipe\n")
            script = "if true; then\n" + script
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                  env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}"},
                                  timeout=30)

    def test_credentials_are_removed_only_when_the_runner_is_known_to_be_stopped(self):
        r = self._stop_block(0, 3)                  # inactive
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "wipe"), r.stderr)
        r = self._stop_block(1, 3)                  # stop failed, the unit is stopped
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "wipe"), r.stderr)
        for stop_rc, active_rc, text in ((0, 0, "did not stop"),
                                         (124, 3, "did not stop"),
                                         (0, 124, "could not read the state"),
                                         (1, 124, "could not read the state"),
                                         (0, 1, "could not read the state")):
            with self.subTest(stop_rc=stop_rc, active_rc=active_rc):
                r = self._stop_block(stop_rc, active_rc)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertNotIn("wipe", r.stdout)
                self.assertIn(text, r.stderr)
                self.assertIn("The registration is unchanged", r.stderr)

    def test_every_limit_is_a_positive_number(self):
        for name, value in vars(timeouts).items():
            if name.endswith(("_TIMEOUT_S", "_WAIT_S", "_POLL_S", "_INTERVAL_S")):
                with self.subTest(name=name):
                    self.assertGreater(value, 0)

    def test_the_update_script_limit_covers_its_steps(self):
        """The limit for the whole script is the sum of the limits of its
        calls, each counted from the text of the script."""
        t = timeouts
        text = (ROOT / "scripts/self-update.sh").read_text()
        code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
        body = "\n".join(code)
        # Calls with the local limit: git_local, and the config.yaml read.
        local = len(re.findall(r"\bgit_local\s+[-\w]", body))
        local += len(re.findall(r'timeout "\$GIT_LOCAL_TIMEOUT_S" "\$PY"', body))
        self.assertEqual(local, t.UPDATE_LOCAL_CALLS)
        self.assertEqual(body.count('timeout "$GIT_LOCAL_TIMEOUT_S"'), 2)   # + git_local()
        self.assertEqual(body.count('timeout "$GIT_CHECKOUT_TIMEOUT_S"'), t.UPDATE_CHECKOUT_CALLS)
        self.assertEqual(body.count('timeout "$GIT_FETCH_TIMEOUT_S"'), 1)
        self.assertEqual(body.count('timeout "$PIP_INSTALL_TIMEOUT_S"'), 1)
        # Two requests; the second, before the restart, is not on the
        # --no-restart path that this limit is for.
        self.assertEqual(re.findall(r"curl .*--max-time (\d+)", body),
                         [str(t.UPDATE_STATUS_REQUEST_S)] * 2)
        restart = body.index("if $NO_RESTART; then")
        self.assertEqual(body[restart:].count("manual_control_at_work"), 1)
        self.assertNotIn("curl", body[restart:])
        # The pause after attempt n is 2 n seconds, and none after the last.
        self.assertIn("(( attempt < UPDATE_FETCH_ATTEMPTS )) && sleep $(( attempt * 2 ))", body)
        self.assertEqual(t.UPDATE_FETCH_PAUSES_S, 12)
        steps = (t.UPDATE_FETCH_ATTEMPTS * t.GIT_FETCH_TIMEOUT_S + t.UPDATE_FETCH_PAUSES_S
                 + t.UPDATE_LOCAL_CALLS * t.GIT_LOCAL_TIMEOUT_S + t.UPDATE_STATUS_REQUEST_S
                 + t.UPDATE_CHECKOUT_CALLS * t.GIT_CHECKOUT_TIMEOUT_S
                 + t.PIP_INSTALL_TIMEOUT_S)
        self.assertEqual(steps, 1595)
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

    def test_a_command_that_ignores_sigterm_gets_sigkill(self):
        code = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(60)")
        with mock.patch.object(timeouts, "TERMINATE_GRACE_S", 0.5):
            start = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                timeouts.run_bounded([sys.executable, "-c", code], 1.0, **self.PIPES)
        self.assertLess(time.monotonic() - start, 10)

    # ── sudo commands: SIGTERM only, and a wait for the real exit ─────────────

    # Stands in for sudo: starts the command as its child, passes SIGTERM on to
    # it, and exits when the command has exited. Writes a file when it ends in
    # the normal way, which a SIGKILL would prevent.
    FAKE_SUDO = """#!/usr/bin/env bash
# The trap first: a SIGTERM that comes before it would end this script.
trap 'kill -TERM "$child" 2>/dev/null' TERM
"$@" &
child=$!
# Only now can the trap pass a SIGTERM on: a test waits for this file.
if [ -n "${FAKE_SUDO_READY:-}" ]; then echo "$child" > "$FAKE_SUDO_READY"; fi
while kill -0 "$child" 2>/dev/null; do wait "$child"; done
echo ended > "$FAKE_SUDO_DONE"
"""
    # The root command: ignores SIGTERM, records it, runs 3 s in all. With two
    # more arguments (a file and a number of seconds) it runs until that file
    # exists instead, and at most that many seconds.
    STUBBORN = ("import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *a: open(sys.argv[1] + '.term', 'w').close())\n"
                # The pid file after the handler: it says that the command is ready.
                "open(sys.argv[1] + '.tmp', 'w').write(str(__import__('os').getpid()))\n"
                "__import__('os').replace(sys.argv[1] + '.tmp', sys.argv[1] + '.pid')\n"
                "go = sys.argv[2] if len(sys.argv) > 3 else None\n"
                "end = time.time() + (float(sys.argv[3]) if go else 3)\n"
                "while time.time() < end and not (go and __import__('os').path.exists(go)):\n"
                "    time.sleep(0.05)\n"
                "open(sys.argv[1] + '.end', 'w').write(str(time.time()))\n")

    def test_a_sudo_command_that_ignores_sigterm_is_waited_for_and_never_killed(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sudo = tmp / "sudo"
            sudo.write_text(self.FAKE_SUDO)
            sudo.chmod(0o755)
            base = tmp / "cmd"
            logs = []
            kills = []
            real_kill = subprocess.Popen.kill

            def kill(proc):
                kills.append(proc.pid)
                real_kill(proc)

            with mock.patch.dict(os.environ, {"FAKE_SUDO_DONE": str(tmp / "sudo.done")}), \
                 mock.patch.object(subprocess.Popen, "kill", kill), \
                 mock.patch.object(timeouts, "TERMINATE_GRACE_S", 0.5), \
                 mock.patch.object(timeouts, "LINGER_POLL_S", 0.05):
                with self.assertRaises(subprocess.TimeoutExpired):
                    timeouts.run_bounded(
                        [str(sudo), sys.executable, "-c", self.STUBBORN, str(base)],
                        0.5, log=logs.append)
                returned = time.time()
            # SIGTERM reached the command (passed on by the wrapper).
            self.assertTrue(Path(str(base) + ".term").exists())
            # run_bounded returned only after the command had ended.
            ended = float(Path(str(base) + ".end").read_text())
            self.assertGreaterEqual(returned, ended)
            # No SIGKILL: none was sent, and the wrapper ended in the normal way.
            self.assertEqual(kills, [])
            self.assertEqual((tmp / "sudo.done").read_text().strip(), "ended")
            # One line names the command's own pid for a kill by hand.
            cmd_pid = Path(str(base) + ".pid").read_text()
            self.assertEqual(len(logs), 2)
            self.assertIn(f"command pid {cmd_pid}", logs[0])
            self.assertIn(f"sudo kill {cmd_pid}", logs[0])
            self.assertIn("did not end on SIGTERM", logs[0])
            self.assertIn("has ended", logs[1])

    def test_an_interrupt_during_a_sudo_command_waits_for_its_end(self):
        """KeyboardInterrupt while the command runs. The exception goes on
        only after sudo has ended, also when terminate() is refused, and there
        is no SIGKILL."""
        for refused in (False, True):
            with self.subTest(terminate_refused=refused):
                events = []
                polls = iter([None, None, 0])
                proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)
                proc.communicate.side_effect = KeyboardInterrupt()
                if refused:
                    proc.terminate.side_effect = PermissionError(1, "Operation not permitted")
                proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)

                def poll():
                    r = next(polls)
                    events.append(("poll", r))
                    return r
                proc.poll.side_effect = poll

                with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
                     mock.patch.object(timeouts, "_child_pids", return_value=[4243]), \
                     mock.patch.object(timeouts.time, "sleep",
                                       lambda s: events.append(("sleep", s))):
                    with self.assertRaises(KeyboardInterrupt):
                        timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                             log=lambda m: events.append(("log", m)))
                proc.terminate.assert_called_once()
                proc.kill.assert_not_called()
                # Polled until the process had ended (the third poll).
                self.assertEqual([e for e in events if e[0] == "poll"],
                                 [("poll", None), ("poll", None), ("poll", 0)])
                logs = [e[1] for e in events if e[0] == "log"]
                self.assertEqual(len(logs), 2)
                self.assertIn("was interrupted and did not end on SIGTERM", logs[0])
                self.assertIn("sudo kill 4243", logs[0])
                self.assertIn("has ended", logs[1])

    def test_a_second_interrupt_does_not_end_the_wait_for_sudo(self):
        """Ctrl-C twice: the second one arrives during the wait. The call
        still returns only when sudo has ended, closes the pipes, and raises
        the first interrupt."""
        events = []
        first = KeyboardInterrupt("first")
        polls = iter([None, None, None, 0])
        pipe = mock.Mock()
        proc = mock.Mock(pid=4242, stdin=None, stdout=pipe, stderr=None)
        proc.communicate.side_effect = first
        proc.wait.side_effect = KeyboardInterrupt("during the grace wait")

        def poll():
            r = next(polls)
            events.append(("poll", r))
            return r
        proc.poll.side_effect = poll
        sleeps = iter([KeyboardInterrupt("second"), None, None])

        def sleep(s):
            r = next(sleeps)
            if r is not None:
                raise r

        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[4243]), \
             mock.patch.object(timeouts.time, "sleep", sleep):
            with self.assertRaises(KeyboardInterrupt) as cm:
                timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                     log=lambda m: events.append(("log", m)))
        self.assertIs(cm.exception, first)
        proc.kill.assert_not_called()
        self.assertEqual(events[-2], ("poll", 0))            # waited until the end
        pipe.close.assert_called_once()
        logs = [e[1] for e in events if e[0] == "log"]
        self.assertEqual(len(logs), 3)
        self.assertIn("was interrupted and did not end on SIGTERM", logs[0])
        self.assertIn("interrupt ignored: sudo pid 4242 still runs", logs[1])
        self.assertIn("sudo kill 4243", logs[1])
        self.assertIn("has ended", logs[2])

    def _fake_sudo(self, tmp):
        sudo = tmp / "sudo"
        sudo.write_text(self.FAKE_SUDO)
        sudo.chmod(0o755)
        return sudo

    def test_two_real_sigints_wait_for_the_command_and_raise_afterwards(self):
        """Ctrl-C while the command runs, and again right after it. The first
        sends SIGTERM to sudo (the command ignores it), the second is logged.
        No KeyboardInterrupt before the command has ended; one afterwards."""
        import signal
        import threading
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            sudo = self._fake_sudo(tmp)
            base = tmp / "cmd"
            logs = []

            READY_S = 10       # local to this test: time for a file to appear
            problems = []

            def wait_for(path, what):
                end = time.time() + READY_S
                while not path.exists():
                    if time.time() >= end:
                        problems.append(f"{what} did not appear within {READY_S} s")
                        return False
                    time.sleep(0.02)
                return True

            def interrupts():
                # The command writes its pid file after it set its handler,
                # the wrapper its file after it knows the command's pid. The
                # command runs until this thread has written the "go" file.
                try:
                    if not wait_for(Path(str(base) + ".pid"), "the command's pid file"):
                        return
                    if not wait_for(tmp / "sudo.ready", "the wrapper's ready file"):
                        return
                    os.kill(os.getpid(), signal.SIGINT)
                    # The first one was handled when the command got SIGTERM. Only
                    # then the second: two signals at once can be delivered as one.
                    if not wait_for(Path(str(base) + ".term"), "the SIGTERM at the command"):
                        return
                    os.kill(os.getpid(), signal.SIGINT)
                    # The command must still run when the second one is handled.
                    end = time.time() + READY_S
                    while len(logs) < 2:
                        if time.time() >= end:
                            problems.append("the second interrupt was not logged "
                                            f"within {READY_S} s")
                            return
                        time.sleep(0.02)
                finally:
                    (tmp / "go").write_text("")

            before = signal.getsignal(signal.SIGINT)
            sender = threading.Thread(target=interrupts)
            with mock.patch.dict(os.environ, {"FAKE_SUDO_DONE": str(tmp / "sudo.done"),
                                              "FAKE_SUDO_READY": str(tmp / "sudo.ready")}):
                sender.start()
                with self.assertRaises(KeyboardInterrupt):
                    # The last argument is the command's own limit, for a sender
                    # thread that failed: shorter than run_bounded's limit.
                    timeouts.run_bounded(
                        [str(sudo), sys.executable, "-c", self.STUBBORN, str(base),
                         str(tmp / "go"), str(4 * READY_S)],
                        60, log=logs.append)
                returned = time.time()
                sender.join()
            self.assertEqual(problems, [])
            self.assertIs(signal.getsignal(signal.SIGINT), before)
            self.assertTrue(Path(str(base) + ".term").exists())       # SIGTERM was passed on
            ended = float(Path(str(base) + ".end").read_text())
            self.assertGreaterEqual(returned, ended)                  # waited for the end
            self.assertEqual((tmp / "sudo.done").read_text().strip(), "ended")   # no SIGKILL
            cmd_pid = Path(str(base) + ".pid").read_text()
            self.assertEqual(len(logs), 2)
            self.assertIn("interrupt: SIGTERM sent to sudo pid", logs[0])
            self.assertIn(f"sudo kill {cmd_pid}", logs[0])
            self.assertIn("The rig stays locked", logs[0])
            self.assertIn("interrupt ignored:", logs[1])       # the second delivery

    def test_an_interrupted_command_that_reaches_its_limit_gets_the_stuck_line(self):
        """After the Ctrl-C the command ignores SIGTERM up to its time limit.
        Then the same line as without an interrupt is logged, the wait goes
        on, and KeyboardInterrupt (not TimeoutExpired) is raised at the end."""
        import signal
        events = []
        polls = iter([None, 0])
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)

        def communicate(timeout):
            os.kill(os.getpid(), signal.SIGINT)        # Ctrl-C while it runs
            for _ in range(100):
                if proc.terminate.called:
                    break
                time.sleep(0.01)
            raise subprocess.TimeoutExpired("sudo", timeout)
        proc.communicate.side_effect = communicate
        proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)
        proc.poll.side_effect = lambda: next(polls)

        before = signal.getsignal(signal.SIGINT)
        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[4243]), \
             mock.patch.object(timeouts.time, "sleep", lambda s: None):
            with self.assertRaises(KeyboardInterrupt):
                timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                     log=lambda m: events.append(m))
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        proc.terminate.assert_called_once()            # by the handler; not sent again
        proc.kill.assert_not_called()
        self.assertIn("interrupt: SIGTERM sent to sudo pid 4242", events[0])
        self.assertIn("reached its time limit of 300 s and did not end on SIGTERM", events[1])
        self.assertIn("sudo kill 4243", events[1])
        self.assertIn("has ended", events[2])

    def test_a_real_sigint_during_terminate_does_not_end_the_wait(self):
        """The command is at its time limit; a real SIGINT arrives while
        terminate() runs, and one more during the wait. Neither raises before
        sudo has ended. KeyboardInterrupt is raised at the end."""
        import signal
        events = []
        polls = iter([None, None, 0])
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 300)
        proc.terminate.side_effect = lambda: os.kill(os.getpid(), signal.SIGINT)
        proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)

        def poll():
            r = next(polls)
            events.append(("poll", r))
            return r
        proc.poll.side_effect = poll

        def sleep(s):
            if not any(e[0] == "sleep" for e in events):
                os.kill(os.getpid(), signal.SIGINT)
            events.append(("sleep", s))

        before = signal.getsignal(signal.SIGINT)
        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[4243]), \
             mock.patch.object(timeouts.time, "sleep", sleep):
            with self.assertRaises(KeyboardInterrupt):
                timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                     log=lambda m: events.append(("log", m)))
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()
        self.assertEqual([e for e in events if e[0] == "poll"][-1], ("poll", 0))
        logs = [e[1] for e in events if e[0] == "log"]
        self.assertEqual(sum("interrupt ignored:" in m for m in logs), 2)
        self.assertEqual(sum("did not end on SIGTERM" in m for m in logs), 1)
        self.assertIn("has ended", logs[-1])

    def _handler_after(self, communicate=None, popen_error=None, previous=None):
        """The SIGINT handler after one run_bounded() call of a sudo command,
        and the handler that was set before it."""
        import signal
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None, returncode=0)
        proc.communicate.side_effect = communicate
        proc.communicate.return_value = ("", "")
        proc.wait.return_value = 0
        seen = {}

        def popen(argv, **kw):
            seen["during"] = signal.getsignal(signal.SIGINT)
            if popen_error:
                raise popen_error
            return proc

        old = signal.getsignal(signal.SIGINT)
        if previous is not None:
            signal.signal(signal.SIGINT, previous)
        try:
            before = signal.getsignal(signal.SIGINT)
            with mock.patch.object(timeouts.subprocess, "Popen", popen):
                try:
                    timeouts.run_bounded(["sudo", "-n", "true"], 5, log=lambda m: None)
                except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError) as exc:
                    seen["raised"] = type(exc)
            return before, seen.get("during"), signal.getsignal(signal.SIGINT), seen.get("raised")
        finally:
            signal.signal(signal.SIGINT, old)

    def test_the_previous_sigint_handler_is_put_back_on_every_path(self):
        import signal

        def interrupt(timeout):
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(100):
                time.sleep(0.01)
            return ("", "")

        def custom(signum, frame):
            raise AssertionError("the previous handler must not run during the call")

        cases = (("success", {}, None),
                 ("time limit", {"communicate": subprocess.TimeoutExpired("sudo", 5)},
                  subprocess.TimeoutExpired),
                 ("interrupt", {"communicate": interrupt}, KeyboardInterrupt),
                 ("Popen raises", {"popen_error": FileNotFoundError("sudo")}, FileNotFoundError))
        for name, kw, raised in cases:
            for previous in (None, custom):
                with self.subTest(case=name, custom=previous is not None):
                    before, during, after, exc = self._handler_after(previous=previous, **kw)
                    self.assertIs(after, before)
                    self.assertIsNot(during, before)        # held during the call
                    self.assertIs(exc, raised)
                    if previous is not None:
                        self.assertIs(after, custom)

    def test_an_ignored_sigint_stays_ignored(self):
        """SIG_IGN before the call: the process ignores Ctrl-C. It is not
        replaced, so no KeyboardInterrupt comes out of the call."""
        import signal
        before, during, after, exc = self._handler_after(previous=signal.SIG_IGN)
        self.assertIs(before, signal.SIG_IGN)
        self.assertIs(during, signal.SIG_IGN)
        self.assertIs(after, signal.SIG_IGN)
        self.assertIsNone(exc)

    def test_a_handler_that_fails_raises_nothing(self):
        held = timeouts._SigintHeld(log=mock.Mock(side_effect=RuntimeError("log failed")))
        proc = mock.Mock(pid=4242)
        proc.terminate.side_effect = PermissionError(1, "Operation not permitted")
        held.attach(proc, ["sudo", "x"])
        held._handler(2, None)
        held._handler(2, None)
        self.assertEqual(held.count, 2)
        proc.terminate.assert_called_once()

    def test_a_sigint_before_the_process_exists_is_not_lost(self):
        held = timeouts._SigintHeld(log=lambda m: None)
        held._handler(2, None)
        proc = mock.Mock(pid=4242)
        held.attach(proc, ["sudo", "x"])
        proc.terminate.assert_called_once()
        self.assertEqual(held.count, 1)

    def test_sigint_is_not_held_outside_the_main_thread(self):
        import signal
        import threading
        seen = {}

        def work():
            with timeouts._SigintHeld() as held:
                seen["active"] = held.active
                seen["handler"] = signal.getsignal(signal.SIGINT)

        before = signal.getsignal(signal.SIGINT)
        t = threading.Thread(target=work)
        t.start()
        t.join()
        self.assertEqual(seen, {"active": False, "handler": before})
        with timeouts._SigintHeld() as held:
            self.assertTrue(held.active)
            os.kill(os.getpid(), signal.SIGINT)
            for _ in range(100):
                if held.count:
                    break
                time.sleep(0.01)
            self.assertEqual(held.count, 1)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_sudo_runs_in_its_own_session_and_other_commands_do_not(self):
        """sudo drops a signal that comes from its command's process group."""
        proc = mock.Mock(returncode=0)
        proc.communicate.return_value = ("", "")
        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc) as popen:
            timeouts.run_bounded(["sudo", "-n", "true"], 5)
            self.assertIs(popen.call_args.kwargs["start_new_session"], True)
            timeouts.run_bounded(["/usr/bin/sudo", "-n", "true"], 5)
            self.assertIs(popen.call_args.kwargs["start_new_session"], True)
            timeouts.run_bounded(["git", "status"], 5)
            self.assertNotIn("start_new_session", popen.call_args.kwargs)

    def test_a_sudo_command_whose_signal_is_refused_is_waited_for(self):
        """sudo ran the command directly: the process is root's and SIGTERM is
        refused. No kill; the call returns when the process has ended, and the
        log names the sudo pid (it has no child)."""
        events = []
        polls = iter([None, None, 0])
        proc = mock.Mock(pid=4242, stdin=None, stdout=None, stderr=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired("sudo", 1)
        proc.terminate.side_effect = PermissionError(1, "Operation not permitted")
        proc.wait.side_effect = subprocess.TimeoutExpired("sudo", 1)

        def poll():
            r = next(polls)
            events.append(("poll", r))
            return r
        proc.poll.side_effect = poll

        with mock.patch.object(timeouts.subprocess, "Popen", return_value=proc), \
             mock.patch.object(timeouts, "_child_pids", return_value=[]), \
             mock.patch.object(timeouts.time, "sleep", lambda s: events.append(("sleep", s))):
            with self.assertRaises(subprocess.TimeoutExpired):
                timeouts.run_bounded(["sudo", "picotool", "load", "fw.uf2"], 300,
                                     log=lambda m: events.append(("log", m)))
        proc.kill.assert_not_called()
        logs = [e[1] for e in events if e[0] == "log"]
        self.assertEqual(len(logs), 2)
        self.assertIn("'sudo picotool load fw.uf2' (sudo pid 4242)", logs[0])
        self.assertIn("sudo kill 4242", logs[0])
        self.assertEqual(events[-2], ("poll", 0))    # raised after the exit was seen

    def test_child_pids_reads_the_parent_field(self):
        with tempfile.TemporaryDirectory() as d:
            for pid, comm, ppid in ((10, "sudo", 1), (11, "pico tool) x", 10), (12, "bash", 11)):
                (Path(d) / str(pid)).mkdir()
                (Path(d) / str(pid) / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0\n")
            (Path(d) / "self").mkdir()
            self.assertEqual(timeouts._child_pids(10, d), [11])
            self.assertEqual(timeouts._child_pids(99, d), [])
        self.assertEqual(timeouts._child_pids(1, "/nonexistent"), [])

    def test_a_stopped_command_is_not_reported_as_stuck(self):
        logs = []
        with self.assertRaises(subprocess.TimeoutExpired):
            timeouts.run_bounded([sys.executable, "-c", "import time; time.sleep(60)"],
                                 0.3, log=logs.append, **self.PIPES)
        self.assertEqual(logs, [])


if __name__ == "__main__":
    unittest.main()

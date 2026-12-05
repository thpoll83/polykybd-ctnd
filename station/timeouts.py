# SPDX-License-Identifier: GPL-2.0-only
"""Time limits for the external commands the rig runs, in one place.

Every value is in seconds. Each one is several times the normal duration of the
call on a Raspberry Pi 4 with an SD card on a home network, so a limit is only
reached when the call hangs. The shell scripts cannot import this module:
``scripts/self-update.sh`` and ``scripts/register-runner.sh`` repeat the values
they use, and ``tests/timeouts_test.py`` compares the copies.
"""
import logging
import os
import signal
import subprocess
import threading
import time

# ── git ───────────────────────────────────────────────────────────────────────
# rev-parse, rev-list, log, diff: local, normally under 0.1 s. A busy SD card
# can stretch that to a few seconds.
GIT_LOCAL_TIMEOUT_S = 20
# Fetch of one branch from GitHub: normally 1 to 3 s, 10 to 20 s on a slow
# link or a slow DNS answer.
GIT_FETCH_TIMEOUT_S = 60
# checkout -f / merge --ff-only: normally under 1 s, a few seconds when the
# whole tree is rewritten on the SD card.
GIT_CHECKOUT_TIMEOUT_S = 60

# ── pip ───────────────────────────────────────────────────────────────────────
# Reinstall after requirements.txt changed: 1 to 3 min with prebuilt wheels,
# longer when a wheel is built on the Pi.
PIP_INSTALL_TIMEOUT_S = 900

# ── systemd ───────────────────────────────────────────────────────────────────
# show, list-units, is-active: normally under 0.5 s.
SYSTEMCTL_QUERY_TIMEOUT_S = 10
# start --no-block only queues the job: normally under 1 s.
SYSTEMCTL_START_TIMEOUT_S = 15
# restart/stop/start of a service: normally 2 to 5 s. systemd waits up to 90 s
# (its default stop timeout) for the old process and then kills it, so the
# limit is above that.
SERVICE_RESTART_TIMEOUT_S = 120

# ── other tools ───────────────────────────────────────────────────────────────
# pgrep, lsusb: normally under 0.2 s.
PROCESS_LIST_TIMEOUT_S = 5
# One operation of the root wrapper polykybd-usb-suspend (a sysfs write, or a
# driver unbind/bind that can take 1 to 2 s).
SUDO_WRAPPER_TIMEOUT_S = 15
# uhubctl port switch or query: normally under 1 s.
UHUBCTL_TIMEOUT_S = 15
# picotool load --update: 10 to 20 s for a 1 to 2 MB image, about 90 s when
# most of a 16 MB flash is rewritten.
PICOTOOL_LOAD_TIMEOUT_S = 300
# picotool reboot: normally under 1 s.
PICOTOOL_REBOOT_TIMEOUT_S = 15

# ── scripts the UI starts ─────────────────────────────────────────────────────
# register-runner.sh --no-reinstall: stop, config.sh (10 to 30 s, network),
# start. Normally 30 to 60 s. --restart-only: about 5 s.
RUNNER_SCRIPT_TIMEOUT_S = 300
# config.sh inside register-runner.sh (registration with GitHub).
RUNNER_CONFIG_TIMEOUT_S = 180
# The token request to api.github.com in register-runner.sh: normally 1 s.
HTTP_REQUEST_TIMEOUT_S = 30
# self-update.sh fetch attempts and the pauses between them.
UPDATE_FETCH_ATTEMPTS = 4
# The calls in self-update.sh that have GIT_LOCAL_TIMEOUT_S: every git_local
# call and the config.yaml read. tests/timeouts_test.py counts them.
UPDATE_LOCAL_CALLS = 16
# The calls in self-update.sh that have GIT_CHECKOUT_TIMEOUT_S: the
# fast-forward, and the reset after a fast-forward that was cut off.
UPDATE_CHECKOUT_CALLS = 2
# `curl --max-time` of the /status request in self-update.sh. The second
# request, directly before the restart, is not on the --no-restart path.
UPDATE_STATUS_REQUEST_S = 3
# The pauses of self-update.sh between two fetch attempts: 2 s after the
# first, 4 s after the second, and so on (2 + 4 + 6 = 12 s for 4 attempts).
UPDATE_FETCH_PAUSES_S = sum(2 * n for n in range(1, UPDATE_FETCH_ATTEMPTS))
# self-update.sh --no-restart, upper bound: every call of the script once at
# its own limit (no call is in a loop but the fetch), plus one minute.
# 4*60 + 12 + 16*20 + 3 + 2*60 + 900 + 60 = 1655 s.
UPDATE_SCRIPT_TIMEOUT_S = (UPDATE_FETCH_ATTEMPTS * GIT_FETCH_TIMEOUT_S
                           + UPDATE_FETCH_PAUSES_S
                           + UPDATE_LOCAL_CALLS * GIT_LOCAL_TIMEOUT_S
                           + UPDATE_STATUS_REQUEST_S
                           + UPDATE_CHECKOUT_CALLS * GIT_CHECKOUT_TIMEOUT_S
                           + PIP_INSTALL_TIMEOUT_S + 60)

# ── the rig lock ──────────────────────────────────────────────────────────────
# How long the CI sync (station/ci_sync.py) waits for the rig lock. A test run
# started from the UI takes about 7 min, with the extended checks about 8 min.
# 15 min covers one full run. The HIL job's own limit is 30 min, so a job that
# waited this long can still finish its run.
CI_SYNC_LOCK_WAIT_S = 900
# Pause between two attempts while waiting.
LOCK_POLL_S = 2
# How often the UI checks whether the checkout changed under it (a local
# git rev-parse).
CODE_WATCH_INTERVAL_S = 30


# After a time limit: how long a command gets to end after SIGTERM before
# SIGKILL. sudo passes SIGTERM on to the command it started; SIGKILL would end
# only sudo.
TERMINATE_GRACE_S = 5
# The reader thread of a script the UI started: time for its last lines.
STREAM_DRAIN_TIMEOUT_S = 5
# Pause between two checks for a command, or a systemd job, that is still
# there after its time limit.
LINGER_POLL_S = 5

_log = logging.getLogger("polykybd-ctnd")


def _default_log(msg: str) -> None:
    """To the journal (logging) and to the job log (stdout)."""
    _log.error(msg)
    print(msg, flush=True)


def _stop(proc) -> bool:
    """Ask a command that is NOT run through sudo to end: SIGTERM, then
    SIGKILL. True when it has ended."""
    for send in (proc.terminate, proc.kill):
        try:
            send()
        except OSError:
            pass   # it has ended already
        try:
            proc.wait(timeout=TERMINATE_GRACE_S)
            return True
        except subprocess.TimeoutExpired:
            continue
    return proc.poll() is not None


def _is_sudo(argv) -> bool:
    return bool(argv) and os.path.basename(str(argv[0])) == "sudo"


def _child_pids(pid: int, proc_dir: str = "/proc") -> list:
    """The pids whose parent is ``pid`` (field 4 of /proc/<pid>/stat)."""
    found = []
    try:
        entries = [e for e in os.listdir(proc_dir) if e.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            with open(os.path.join(proc_dir, entry, "stat")) as f:
                # The command name (field 2) can contain spaces and brackets.
                fields = f.read().rsplit(")", 1)[1].split()
            if int(fields[1]) == pid:
                found.append(int(entry))
        except (OSError, IndexError, ValueError):
            continue
    return sorted(found)


class _SigintHeld:
    """While this context is open, SIGINT (Ctrl-C) raises no KeyboardInterrupt.
    The previous handler is put back at the end, whatever it was.

    run_bounded() opens it before it starts a sudo command and closes it when
    the command has ended and the pipes are closed. A KeyboardInterrupt can
    otherwise arrive between any two statements, leave the function before
    the command has ended, and let the caller release the rig lock.

    The handler counts the signal (``count``). On the first one it sends
    SIGTERM to the sudo process (attach() names it), which sudo passes on to
    its command, and logs that the call waits for the end. Each later one is
    logged as ignored. run_bounded() raises KeyboardInterrupt afterwards.

    Python runs signal handlers only in the main thread, and only the main
    thread may set one: in another thread this context does nothing, and no
    KeyboardInterrupt can arrive there. ``active`` says whether the handler
    is set."""

    def __init__(self, log=None):
        self.count = 0
        self.signalled = False     # SIGTERM was sent to the process
        self.active = False
        self._previous = None
        self._proc = None
        self._argv = ()
        self._log = log or _default_log

    def attach(self, proc, argv) -> None:
        self._argv = argv
        self._proc = proc
        if self.count and not self.signalled:
            self._terminate()      # a SIGINT arrived before the process existed

    def _terminate(self) -> None:
        self.signalled = True
        try:
            self._proc.terminate()
        except OSError:
            pass   # PermissionError: the root command itself; or it has ended

    def _handler(self, signum, frame):
        # Nothing may leave a signal handler: an exception would be raised in
        # the code that the handler interrupted.
        try:
            self.count += 1
            proc = self._proc
            if proc is None:
                return
            first = not self.signalled
            if first:
                self._terminate()
            what = ("interrupt: SIGTERM sent to" if first else "interrupt ignored:")
            self._log(f"[rig] {what} sudo pid {proc.pid} ('{' '.join(map(str, self._argv))}'). "
                      "The rig stays locked until the command has ended. If it does not "
                      f"end on SIGTERM, end it by hand: sudo kill "
                      f"{(_child_pids(proc.pid) or [proc.pid])[0]}")
        except Exception:
            pass

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            try:
                previous = signal.getsignal(signal.SIGINT)
                # None: not set from Python, cannot be put back. SIG_IGN: the
                # process ignores Ctrl-C already, and that stays so.
                if previous is not None and previous is not signal.SIG_IGN:
                    signal.signal(signal.SIGINT, self._handler)
                    self._previous = previous
                    self.active = True
            except (ValueError, OSError):
                pass
        return self

    def __exit__(self, *exc):
        if self.active:
            self.active = False
            signal.signal(signal.SIGINT, self._previous)
        return False


def _end_sudo(proc, argv, why, log, held=None) -> None:
    """A sudo command reached its time limit, or this process was interrupted
    (``why`` says which): return when the command has really ended.

    Only SIGTERM is sent, and never SIGKILL. sudo passes SIGTERM on to the
    command it started and exits when that command has exited, so the exit of
    the sudo process is the exit of the root command. SIGKILL cannot be passed
    on: it would end sudo, the wait would return, and the root command (a
    picotool load, a driver unbind) could still run while the caller releases
    the rig lock. Where sudo runs the command directly, without a child, the
    process is the command itself and the signal can be refused; the wait is
    then for that process. Either way the wait has no time limit.

    A second Ctrl-C does not end the wait: the caller would release the rig
    lock, or the process would exit and free it, while the command still runs.
    run_bounded() calls this function inside _SigintHeld (``held``), so the
    signal raises nothing here; the handler counts and logs it.
    The ``except KeyboardInterrupt`` clauses below are the second line, for a
    caller without that context. The way out is to end the command (the log
    line has the pid)."""
    logged = held.count if held is not None else 0
    if held is None or not held.signalled:
        if held is not None:
            held.signalled = True     # the handler does not send it again
        try:
            proc.terminate()
        except OSError:
            pass   # PermissionError: the root command itself; or it has ended
    try:
        proc.wait(timeout=TERMINATE_GRACE_S)
        return
    except subprocess.TimeoutExpired:
        pass
    except KeyboardInterrupt:
        pass   # the wait below goes on
    said = False
    target = proc.pid
    while True:
        try:
            if not said:
                children = _child_pids(proc.pid)
                target = children[0] if children else proc.pid
                log(f"[rig] '{' '.join(map(str, argv))}' (sudo pid {proc.pid}"
                    + (f", command pid {target}" if children else "")
                    + f") {why} and did not end on SIGTERM. The rig stays locked "
                    f"until it has ended. To end it by hand: sudo kill {target}")
                said = True
            while proc.poll() is None:
                time.sleep(LINGER_POLL_S)
            break
        except KeyboardInterrupt:
            try:
                log(f"[rig] interrupt ignored: sudo pid {proc.pid} still runs and the rig "
                    f"stays locked. To end it by hand: sudo kill {target}")
            except KeyboardInterrupt:
                pass
    log(f"[rig] sudo pid {proc.pid} has ended")


def run_bounded(argv, timeout, check=False, log=None, **kwargs):
    """``subprocess.run(argv, timeout=timeout)`` for a ``sudo`` command.

    The rule: a time limit never lets the caller continue while the command
    may still run. The callers hold the rig lock, and a root ``picotool load``
    that still writes while the next run starts is worse than a run that
    waits. After the limit a sudo command gets SIGTERM only (see _end_sudo()),
    one line with the command and its pid is logged, and this function waits
    until sudo has ended, which is when its command has ended. Only then it
    raises subprocess.TimeoutExpired. The limit therefore turns a silent hang
    into a logged one, and the operation counts as failed when the command is
    gone. A command that is not run through sudo gets SIGTERM, then SIGKILL.

    sudo runs in its own session (``start_new_session``). sudo does not pass
    on a signal that comes from the process group of its command, and without
    a pty the command is in sudo's group. In the caller's group the SIGTERM
    above would be dropped. A new session also means sudo cannot ask for a
    password on the terminal; the rig's commands have NOPASSWD grants.

    With ``check``, a non-zero exit raises subprocess.CalledProcessError, like
    ``subprocess.run``. A command that runs into the limit counts as failed
    also when it ends with exit 0 afterwards.

    ``log`` cannot end the wait either. An exception that it raises (the
    station UI's log raises one when the user stopped the run) is kept and
    raised when the command has ended."""
    raised = []
    user_log = log or _default_log

    def log(msg):
        try:
            user_log(msg)
        except BaseException as exc:    # noqa: B902 - kept, raised after the command
            raised.append(exc)

    sudo = _is_sudo(argv)
    if sudo:
        kwargs.setdefault("start_new_session", True)
    # Audit: every caller passes a literal argv list with no shell. The
    # variable parts are module constants, config.yaml values of the rig owner
    # (hub location, port number), a firmware path that _selected_firmware()
    # confined to FIRMWARE_DIR, and bus/address integers parsed from lsusb.
    if not sudo:
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        proc = subprocess.Popen(argv, **kwargs)
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            # The time limit, or an interrupt of this process. This user's
            # own process: SIGTERM, then SIGKILL, with SIGINT held meanwhile.
            with _SigintHeld():
                _stop(proc)
                _close_pipes(proc)
            raise
    else:
        # SIGINT is held from before the start of the command until it has
        # ended and the pipes are closed. So no Ctrl-C can leave this block
        # early; the handler sends SIGTERM to sudo on the first one, and the
        # KeyboardInterrupt is raised below, after the block.
        with _SigintHeld(log) as held:
            # Audit: the same call as above, see there.
            # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            proc = subprocess.Popen(argv, **kwargs)
            held.attach(proc, argv)
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _end_sudo(proc, argv, f"reached its time limit of {timeout:g} s", log, held)
                _close_pipes(proc)
                if raised:
                    raise raised[0]
                if not held.count:
                    raise
            except BaseException:
                # Another exception (SystemExit), or a KeyboardInterrupt where
                # SIGINT is not held (a handler that was not set from Python). The
                # same rule: it goes on only when the command has ended.
                _end_sudo(proc, argv, "was interrupted", log, held)
                _close_pipes(proc)
                raise
        if raised:
            raise raised[0]
        if held.count:
            raise KeyboardInterrupt
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, output=out, stderr=err)
    # Audit: CompletedProcess is a result object. It starts no process.
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _close_pipes(proc) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass

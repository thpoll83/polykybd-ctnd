# SPDX-License-Identifier: GPL-2.0-only
"""Time limits for the external commands the rig runs, in one place.

Every value is in seconds. Each one is several times the normal duration of the
call on a Raspberry Pi 4 with an SD card on a home network, so a limit is only
reached when the call hangs. The shell scripts cannot import this module:
``scripts/self-update.sh`` and ``scripts/register-runner.sh`` repeat the values
they use, and ``tests/timeouts_test.py`` compares the copies.
"""
import subprocess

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
# self-update.sh --no-restart, worst case: every fetch attempt, the pauses
# (2 + 4 + 6 + 8 s), the fast-forward and a pip reinstall, plus one minute.
UPDATE_SCRIPT_TIMEOUT_S = (UPDATE_FETCH_ATTEMPTS * GIT_FETCH_TIMEOUT_S + 20
                           + GIT_CHECKOUT_TIMEOUT_S + PIP_INSTALL_TIMEOUT_S + 60)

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


def run_bounded(argv, timeout, check=False, **kwargs):
    """``subprocess.run(argv, timeout=timeout)`` for a ``sudo`` command: it
    also returns when the child cannot be killed.

    ``subprocess.run`` kills the child on a timeout and then waits for it. A
    child started through ``sudo`` runs as root, so the kill can be refused
    with PermissionError, and then that wait does not end. Here the child is
    left running in that case. Raises subprocess.TimeoutExpired on a timeout
    and, with ``check``, subprocess.CalledProcessError on a non-zero exit,
    like ``subprocess.run``."""
    proc = subprocess.Popen(argv, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.communicate(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass   # not ours to kill, or it ignores the kill: leave it
        raise
    except BaseException:
        try:
            proc.kill()
        except OSError:
            pass
        raise
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, output=out, stderr=err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)

# SPDX-License-Identifier: GPL-2.0-only
import re
import subprocess
import time
from pathlib import Path

import RPi.GPIO as GPIO

from .config import (
    LEFT_BOOTSEL_PIN, LEFT_RUN_PIN, LEFT_USB_PORT,
    RIGHT_BOOTSEL_PIN, RIGHT_RUN_PIN, RIGHT_USB_PORT,
    USB_HUB_LOCATION, GPIO_INVERTED,
)
from .timeouts import (
    PICOTOOL_LOAD_TIMEOUT_S, PICOTOOL_REBOOT_TIMEOUT_S, PROCESS_LIST_TIMEOUT_S,
    UHUBCTL_TIMEOUT_S, run_bounded,
)

_PIPES = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}

# Signal levels for asserting / releasing active-low pins.
# Inverted (2N2222 NPN BJT low-side switch, default):
#   GPIO HIGH → BJT saturated → pin ~0.1 V = asserted.
#   GPIO LOW  → BJT off → pin held HIGH by RP2040 internal pull-up = released.
# Direct (open-drain or direct wire, gpio.inverted: false):
#   GPIO LOW  = pin LOW = asserted.
#   GPIO HIGH = pin HIGH = released.
_ASSERT  = GPIO.HIGH if GPIO_INVERTED else GPIO.LOW
_RELEASE = GPIO.LOW  if GPIO_INVERTED else GPIO.HIGH

_SIDES = {
    "left":  (LEFT_RUN_PIN,  LEFT_BOOTSEL_PIN,  LEFT_USB_PORT),
    "right": (RIGHT_RUN_PIN, RIGHT_BOOTSEL_PIN, RIGHT_USB_PORT),
}

# Persist BOOTSEL and RUN pin state across FlashController instances so that
# asserting either pin via the UI survives subsequent calls.
_bootsel_asserted = {"left": False, "right": False}
_run_asserted     = {"left": False, "right": False}
_gpio_ready = False


def _ensure_gpio():
    global _gpio_ready
    if _gpio_ready:
        return
    # Quiet the "channel already in use" RuntimeWarning RPi.GPIO emits when the
    # pins were configured by a previous run/instance. Besides being noise, the
    # warning text includes this file's absolute path (leaking the rig's home
    # directory) into stdout — which the CI captures into the HIL log.
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    # All pins idle at _RELEASE so boards run freely and BOOTSEL is up.
    for pin in [LEFT_RUN_PIN, RIGHT_RUN_PIN, LEFT_BOOTSEL_PIN, RIGHT_BOOTSEL_PIN]:
        GPIO.setup(pin, GPIO.OUT, initial=_RELEASE)
    _gpio_ready = True


_LSUSB_BOOTSEL = re.compile(r"^Bus (\d+) Device (\d+): ID 2e8a:0003\b", re.I)


def parse_bootsel_devices(lsusb_output: str) -> set:
    """(bus, address) pairs of the RP2040 bootroms in ``lsusb`` output."""
    found = set()
    for line in lsusb_output.splitlines():
        m = _LSUSB_BOOTSEL.match(line.strip())
        if m:
            found.add((int(m.group(1)), int(m.group(2))))
    return found


def _picotool_target(device) -> list:
    """picotool's device-selection arguments for one (bus, address), or none."""
    if device is None:
        return []
    bus, address = device
    return ["--bus", str(bus), "--address", str(address)]


class FlashController:
    def __init__(self):
        _ensure_gpio()

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _usb_power(self, port: int, on: bool) -> None:
        try:
            run_bounded(
                ["sudo", "uhubctl", "-l", USB_HUB_LOCATION, "-p", str(port), "-a", "on" if on else "off"],
                UHUBCTL_TIMEOUT_S, check=True, **_PIPES,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"uhubctl gave no answer within {UHUBCTL_TIMEOUT_S} s (port {port})") from exc

    def _flash_with_picotool(self, firmware_path: str, log, device=None) -> None:
        # picotool talks to the RP2040 bootrom over the PICOBOOT USB interface
        # (VID:PID 2e8a:0003), which the bootrom exposes whenever the chip is in
        # BOOTSEL mode. This is independent of whether valid firmware is already
        # flashed (a blank board powers straight into BOOTSEL) and independent of
        # any OS mass-storage auto-mount — so it works even when no firmware is
        # present, and is not affected by the desktop "Removable Medium Found"
        # prompt that prevents /media/**/RPI-RP2 from appearing.
        #
        # picotool accepts .uf2, .bin and .elf. It writes diagnostics to stdout,
        # not stderr.
        #
        # ``device`` is the (bus, address) of the half this flash put into
        # BOOTSEL. Without it picotool refuses to choose when the OTHER half is in
        # BOOTSEL too ("Command requires a single RP-series device to be
        # targeted", exit 248), and every run then aborts at the first flash
        # until someone resets that half by hand (qmk#363, 2026-10-29).
        target = _picotool_target(device)
        log(f"[flash] loading with picotool: {firmware_path}"
            + (f" (bus {device[0]} address {device[1]})" if device else ""))
        try:
            run_bounded(
                ["sudo", "picotool", "load", firmware_path, "--update", *target],
                PICOTOOL_LOAD_TIMEOUT_S, check=True, log=log, **_PIPES,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"picotool load did not end within {PICOTOOL_LOAD_TIMEOUT_S} s") from exc
        except subprocess.CalledProcessError as exc:
            out = (exc.stdout or b"").decode(errors="replace").strip()
            err = (exc.stderr or b"").decode(errors="replace").strip()
            raise RuntimeError(
                f"picotool exited {exc.returncode}: {err or out or '(no output)'}"
            ) from exc
        try:
            run_bounded(["sudo", "picotool", "reboot", *target],
                        PICOTOOL_REBOOT_TIMEOUT_S, check=True, **_PIPES)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"picotool reboot did not end within {PICOTOOL_REBOOT_TIMEOUT_S} s") from exc

    def _scan_bootsel(self) -> set:
        """(bus, address) of every RP-series chip currently in BOOTSEL — the
        PICOBOOT interface enumerates as USB VID:PID 2e8a:0003 (the same probe the
        CI failure diagnostics use). lsusb needs no root.

        Raises RuntimeError when lsusb fails, times out or exits non-zero: an
        empty set must mean "no bootrom", never "could not look". flash() takes
        its baseline from here, and an empty baseline taken while the other half
        sits in BOOTSEL would make that half look new and get this half's image."""
        try:
            res = subprocess.run(["lsusb"], capture_output=True, text=True,
                                 timeout=PROCESS_LIST_TIMEOUT_S)
        except Exception as exc:
            raise RuntimeError(f"lsusb failed: {exc}") from exc
        if res.returncode != 0:
            raise RuntimeError(f"lsusb exited {res.returncode}: {res.stderr.strip()}")
        return parse_bootsel_devices(res.stdout)

    def _bootsel_devices(self) -> set:
        """Best-effort _scan_bootsel(): an empty set when lsusb cannot be read."""
        try:
            return self._scan_bootsel()
        except RuntimeError:
            return set()

    def _count_bootsel_devices(self) -> int:
        return len(self._bootsel_devices())

    def _wait_for_bootsel(self, side: str, run_pin: int, bootsel_pin: int,
                          log=print, timeout: float = 10.0, poll: float = 0.25,
                          before=frozenset()):
        """Block until an RP2040 appears in BOOTSEL that was not in ``before``,
        and return its (bus, address); raise a clear, side-specific error if none
        shows within ``timeout``.

        ``before`` is the BOOTSEL set taken just before this half was reset. The
        reset re-enumerates the half, so it comes back at a new address even when
        it was in BOOTSEL already, and the new entry is this half whatever state
        the other one is in.

        Replaces a blind ``sleep`` before picotool: a board enumerates ~0.5–2 s
        after reset, but the second half flashed (the first reboots and churns the
        shared USB) can take longer, and a disconnected / held-in-reset half never
        shows at all. Polling tolerates the slow case and turns the latter into an
        actionable message instead of picotool's generic 'no RP-series devices'.
        The caller keeps BOOTSEL asserted throughout so the bootrom keeps
        sampling it."""
        deadline = time.monotonic() + timeout
        scanned, scan_error = False, None
        while time.monotonic() < deadline:
            try:
                new = self._scan_bootsel() - set(before)
                scanned = True
            except RuntimeError as exc:
                scan_error = exc   # a failed read says nothing; poll again
                time.sleep(poll)
                continue
            if len(new) == 1:
                device = next(iter(new))
                others = f", {len(before)} other(s) already in BOOTSEL" if before else ""
                log(f"[flash:{side}] BOOTSEL device present (bus {device[0]} "
                    f"address {device[1]}{others})")
                return device
            if len(new) > 1:
                raise RuntimeError(
                    f"{len(new)} RP2040s entered BOOTSEL while flashing the {side} "
                    f"half; cannot tell which one is this half: {sorted(new)}"
                )
            time.sleep(poll)
        if not scanned:
            # Every poll failed: the half may be in BOOTSEL, nobody could look.
            # Say so, rather than send the operator to check the cable.
            raise RuntimeError(
                f"could not read USB while waiting for the {side} half to enter "
                f"BOOTSEL: {scan_error}"
            ) from scan_error
        already = f"; {len(before)} other RP2040(s) were in BOOTSEL before" if before else ""
        raise RuntimeError(
            f"{side} half never entered BOOTSEL within {timeout:.0f}s "
            f"(no new 2e8a:0003 on USB{already}). Check that half's USB cable/power and its "
            f"RUN/BOOTSEL wiring (BCM{run_pin}/BCM{bootsel_pin}); if the other "
            f"half flashes OK the fault is specific to this half."
        )

    # ── Public API ────────────────────────────────────────────────────────────

    def flash(self, side: str, firmware_path: str, log=print) -> None:
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}' — expected 'left' or 'right'")
        ext = Path(firmware_path).suffix.lower()
        if ext not in (".uf2", ".bin"):
            raise ValueError(f"Unsupported firmware format '{ext}' — expected .uf2 or .bin")

        run_pin, bootsel_pin, usb_port = _SIDES[side]

        # RP2040 BOOTSEL entry sequence (direct drive, active-low pins):
        #   1. Assert RESET (RUN LOW)
        #   2. Assert BOOTSEL while RESET is held (BOOTSEL LOW)
        #   3. Release RESET (RUN HIGH) — board boots with BOOTSEL held → BOOTSEL mode
        #   4. Release BOOTSEL after enumeration
        # Strict: without a trustworthy baseline the new device cannot be told
        # apart from the other half, so refuse to flash rather than guess.
        before = self._scan_bootsel()
        log(f"[flash:{side}] entering BOOTSEL (RUN=BCM{run_pin}, BOOTSEL=BCM{bootsel_pin})")
        GPIO.output(run_pin, _ASSERT)      # 1. assert reset
        time.sleep(0.05)
        GPIO.output(bootsel_pin, _ASSERT)  # 2. assert BOOTSEL while reset held
        time.sleep(0.05)
        GPIO.output(run_pin, _RELEASE)     # 3. release reset → board boots into BOOTSEL mode

        log(f"[flash:{side}] waiting for BOOTSEL enumeration")
        # Poll for the RP2 bootrom (PICOBOOT 2e8a:0003) instead of a blind sleep,
        # holding BOOTSEL asserted while we wait so the bootrom keeps sampling it.
        # Raises a clear, side-specific error if the half never shows up.
        device = self._wait_for_bootsel(side, run_pin, bootsel_pin, log, before=before)

        # 4. Restore BOOTSEL to whatever the user has set, not necessarily released.
        GPIO.output(bootsel_pin, _ASSERT if _bootsel_asserted[side] else _RELEASE)

        # Both .uf2 and .bin are loaded via picotool over the PICOBOOT interface
        # (the 2 s hold above covers USB enumeration). This avoids any dependency
        # on the OS auto-mounting the RP2040 mass-storage volume, which on the
        # kiosk desktop is intercepted by the file manager's "Removable Medium
        # Found" prompt and never lands under /media.
        self._flash_with_picotool(firmware_path, log, device)

        log(f"[flash:{side}] complete — waiting for reboot")
        time.sleep(2.5)

    def set_bootsel(self, side: str, asserted: bool, log=print) -> None:
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}'")
        _, bootsel_pin, _ = _SIDES[side]
        _bootsel_asserted[side] = asserted
        GPIO.output(bootsel_pin, _ASSERT if asserted else _RELEASE)
        log(f"[bootsel:{side}] BCM{bootsel_pin} → {'asserted' if asserted else 'released'}")

    def set_run(self, side: str, asserted: bool, log=print) -> None:
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}'")
        run_pin, _, _ = _SIDES[side]
        _run_asserted[side] = asserted
        GPIO.output(run_pin, _ASSERT if asserted else _RELEASE)
        log(f"[run:{side}] BCM{run_pin} → {'asserted (reset held)' if asserted else 'released'}")

    def usb_power(self, side: str, on: bool, log=print) -> None:
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}'")
        _, _, usb_port = _SIDES[side]
        log(f"[usb:{side}] port {usb_port} → {'on' if on else 'off'}")
        self._usb_power(usb_port, on)

    def query_usb_state(self, side: str) -> bool | None:
        """Return True/False for the current USB power state, or None if unreadable."""
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}'")
        _, _, usb_port = _SIDES[side]
        try:
            result = run_bounded(
                ["sudo", "uhubctl", "-l", USB_HUB_LOCATION, "-p", str(usb_port)],
                UHUBCTL_TIMEOUT_S, text=True, **_PIPES,
            )
        except subprocess.TimeoutExpired:
            return None
        for line in result.stdout.splitlines():
            if f"Port {usb_port}:" in line:
                return "power" in line
        return None

    def reset(self, side: str, log=print) -> None:
        if side not in _SIDES:
            raise ValueError(f"Unknown side '{side}'")
        run_pin, _, _usb_port = _SIDES[side]

        # USB data cut/restore is available via usb_power() if a clean
        # host-side disconnect is needed:
        #   self._usb_power(_usb_port, False); time.sleep(0.3)

        log(f"[reset:{side}] asserting reset (BCM{run_pin})")
        GPIO.output(run_pin, _ASSERT)
        _run_asserted[side] = True
        time.sleep(0.1)
        log(f"[reset:{side}] releasing reset (BCM{run_pin})")
        GPIO.output(run_pin, _RELEASE)
        _run_asserted[side] = False
        time.sleep(0.8)
        log(f"[reset:{side}] done")

    def cleanup(self) -> None:
        # Restore each pin to its current tracked toggle state so that a
        # user-held BOOTSEL or RUN pin survives the end of a flash/reset call.
        # GPIO stays initialised for the service's lifetime — only
        # gpio_cleanup_final() does the actual GPIO.cleanup().
        for side, (run_pin, bootsel_pin, _) in _SIDES.items():
            try:
                GPIO.output(run_pin,     _ASSERT if _run_asserted[side]     else _RELEASE)
            except Exception:
                pass
            try:
                GPIO.output(bootsel_pin, _ASSERT if _bootsel_asserted[side] else _RELEASE)
            except Exception:
                pass

    @staticmethod
    def gpio_cleanup_final() -> None:
        """Release all GPIO — call only on service exit."""
        global _gpio_ready
        try:
            GPIO.cleanup()
        except Exception:
            pass
        _gpio_ready = False

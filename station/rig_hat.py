# SPDX-License-Identifier: GPL-2.0-only
"""Drivers for the rig HAT (hardware/rig-hat, rev A).

- KeyMatrix: presses keys on both halves. Ten 74HC595 in one chain drive one
  optocoupler per matrix position; an opto that is on connects its row line to
  its column line, like the key.
- DebugSwitch: connects the Pi to the DBG3 port of the left or the right half.
- SupplyMonitor: reads VDD and VSUP of both halves with the ADS1115.
- Light: switches the 5 V light (on/off, or dimmed with hardware PWM).

The Pi pins are fixed by the board, so they are constants here, not config.
hardware/rig-hat/README.md has the circuits and the wiring.

A phototransistor that is on also conducts a little in reverse, so the optos
are not diodes. The keyboard scans ROW2COL and leaves the other columns as
inputs with pull-ups, so a row and a column that are connected through other
held keys can read as pressed: (A,c1), (B,c1) and (B,c2) held make (A,c2) read
as pressed. KeyMatrix refuses a set of keys that has such a ghost.

    python3 -m station.rig_hat check left:5:1 left:4:1 left:5:3
    python3 -m station.rig_hat tap left:5:1 right:4:8 left:2:4 --hold 0.1
    python3 -m station.rig_hat release
    python3 -m station.rig_hat supplies
    python3 -m station.rig_hat debug left|right|off
    python3 -m station.rig_hat light 0.5
"""
import argparse
import fcntl
import glob
import os
import sys
import time
from collections import namedtuple
from contextlib import contextmanager

from . import rig_lock
from .config import HAT_ENABLED, HAT_MAX_KEYS

# ── Pi pins (BCM), fixed by the board ────────────────────────────────────────
SR_DATA, SR_CLK, SR_LATCH, SR_OE_N = 10, 11, 8, 25
DBG_SEL, DBG_OE_N = 16, 24
DBG_LINES = {"sclk": 21, "sdin": 20, "dc": 19, "reset": 26,
             "sr_clock": 5, "sr_data": 6, "sr_latch": 13}
LIGHT = 12
I2C_BUS, ADC_ADDRESS = 1, 0x48

SIDES = ("left", "right")
ROWS, COLS = 5, 8              # per half; numbered from 1, as on the silkscreen
CHIPS = len(SIDES) * ROWS      # one 74HC595 per row: U1-U5 left, U6-U10 right

Key = namedtuple("Key", "side row col")


def _gpio():
    import RPi.GPIO as GPIO   # imported late: the offline tests and `check` need no Pi
    return GPIO


# ── Keys ─────────────────────────────────────────────────────────────────────

def key(side, row, col):
    """A validated Key. row 1-5 and col 1-8 are the HAT's ROWn/COLn lines."""
    if side not in SIDES:
        raise ValueError(f"side must be left or right, not {side!r}")
    if not (1 <= row <= ROWS and 1 <= col <= COLS):
        raise ValueError(f"row 1-{ROWS} and col 1-{COLS}, not {row},{col}")
    return Key(side, row, col)


def from_matrix(row, col):
    """The Key of a QMK matrix position (split72: rows 0-4 left, 5-9 right)."""
    side = "left" if row < ROWS else "right"
    return key(side, row % ROWS + 1, col + 1)


def parse_key(text):
    """'left:5:1' -> Key('left', 5, 1)."""
    try:
        side, row, col = text.split(":")
        return key(side, int(row), int(col))
    except ValueError as e:
        raise ValueError(f"{text!r}: expected side:row:col, e.g. left:5:1 ({e})") from None


def ghosts(keys):
    """The keys that read as pressed although they are not in `keys`.

    The keyboard sees row r and column c as connected when a chain of held keys
    on the same half joins them (row - col - row - col ...). The rows and columns
    of each half form a graph with one edge per held key; every (row, col) pair
    in one connected part reads as pressed."""
    keys = tuple(keys)          # read once per half, so an iterator must not run out
    out = set()
    for side in SIDES:
        held = {k for k in keys if k.side == side}
        parent = {}

        def find(n, parent=parent):
            while parent.setdefault(n, n) != n:
                parent[n] = parent[parent[n]]
                n = parent[n]
            return n

        for k in held:
            parent[find(("r", k.row))] = find(("c", k.col))
        rows = {k.row for k in held}
        cols = {k.col for k in held}
        for r in rows:
            for c in cols:
                if find(("r", r)) == find(("c", c)) and Key(side, r, c) not in held:
                    out.add(Key(side, r, c))
    return out


def frame(keys):
    """The 80 bits for the chain, in shifting order: the first bit ends in U10 QH
    (right row 5, col 8), the last in U1 QA (left row 1, col 1)."""
    on = {(SIDES.index(k.side) * ROWS + k.row - 1, k.col - 1) for k in keys}
    return [(chip, q) in on for chip in reversed(range(CHIPS)) for q in reversed(range(COLS))]


class GhostError(ValueError):
    pass


class KeyMatrix:
    """Holds a set of keys pressed. Call setup() first, close() at the end."""

    def __init__(self, gpio=None, max_keys=None, allow_ghosts=False):
        self._g = gpio
        self.max_keys = HAT_MAX_KEYS if max_keys is None else max_keys
        self.allow_ghosts = allow_ghosts    # only for the bench test of the ghost limit
        self.held = frozenset()

    def setup(self):
        g = self._g = self._g or _gpio()
        g.setwarnings(False)
        g.setmode(g.BCM)
        # outputs off (the board's pull-up does the same) until the chain holds zeros
        g.setup(SR_OE_N, g.OUT, initial=g.HIGH)
        for pin in (SR_DATA, SR_CLK, SR_LATCH):
            g.setup(pin, g.OUT, initial=g.LOW)
        self._write(frozenset())
        g.output(SR_OE_N, g.LOW)

    def _write(self, keys):
        g = self._g
        for bit in frame(keys):
            g.output(SR_DATA, g.HIGH if bit else g.LOW)
            g.output(SR_CLK, g.HIGH)    # 74HC595: shift on the rising edge
            g.output(SR_CLK, g.LOW)
        g.output(SR_LATCH, g.HIGH)      # copy to the outputs on the rising edge
        g.output(SR_LATCH, g.LOW)
        self.held = frozenset(keys)

    def set_keys(self, keys):
        """Hold exactly `keys`. Refuses more than max_keys, and any set in which a
        key that is not held would read as pressed (unless allow_ghosts)."""
        keys = frozenset(keys)
        if len(keys) > self.max_keys:
            raise ValueError(f"{len(keys)} keys held, the limit is {self.max_keys} "
                             f"(hat.max_keys: each key draws about 6 mA from the Pi's 3.3 V)")
        bad = set() if self.allow_ghosts else ghosts(keys)
        if bad:
            names = ", ".join(f"{k.side}:{k.row}:{k.col}" for k in sorted(bad))
            raise GhostError(f"these keys would also read as pressed: {names}. "
                             f"Use keys that do not share rows and columns this way, "
                             f"e.g. a modifier on the other half")
        self._write(keys)

    def press(self, *keys):
        self.set_keys(self.held | set(keys))

    def release(self, *keys):
        self.set_keys(self.held - set(keys))

    def release_all(self):
        self.set_keys(())

    def tap(self, keys, hold_s=0.05):
        """Press `keys` together, hold them for hold_s, release them."""
        keys = tuple(keys)      # used twice: press and release
        self.press(*keys)
        try:
            time.sleep(hold_s)
        finally:
            self.release(*keys)

    def close(self):
        if self._g:
            try:
                self._write(frozenset())
            finally:            # outputs off even when the zero frame failed
                self._g.output(SR_OE_N, self._g.HIGH)


# ── Debug port switch ────────────────────────────────────────────────────────

class DebugSwitch:
    """The Pi's debug pins stay inputs: the Pi only listens unless a caller sets
    one up as an output on purpose."""

    def __init__(self, gpio=None):
        self._g = gpio
        self.side = None

    def setup(self):
        g = self._g = self._g or _gpio()
        g.setwarnings(False)
        g.setmode(g.BCM)
        g.setup(DBG_OE_N, g.OUT, initial=g.HIGH)    # both halves disconnected
        g.setup(DBG_SEL, g.OUT, initial=g.LOW)
        for pin in DBG_LINES.values():
            g.setup(pin, g.IN, pull_up_down=g.PUD_OFF)

    def connect(self, side):
        """Connect the debug pins to `side` ('left', 'right'), or to neither (None)."""
        g = self._g
        g.output(DBG_OE_N, g.HIGH)                   # break before make
        if side is None:
            self.side = None
            return
        if side not in SIDES:
            raise ValueError(f"side must be left, right or None, not {side!r}")
        g.output(DBG_SEL, g.HIGH if side == "right" else g.LOW)
        g.output(DBG_OE_N, g.LOW)
        self.side = side

    def read(self):
        """The level of each debug line, 0 or 1."""
        return {name: int(self._g.input(pin)) for name, pin in DBG_LINES.items()}


# ── Supply voltages (ADS1115) ────────────────────────────────────────────────

I2C_SLAVE = 0x0703
ADC_CHANNELS = {("left", "vdd"): 0, ("left", "vsup"): 1,
                ("right", "vdd"): 2, ("right", "vsup"): 3}
DIVIDER = 2.0          # 47k/47k
FULL_SCALE = 4.096     # PGA setting 001: the inputs reach at most VSUP / 2, about 2.5 V


class I2CDevice:
    """One device on a Linux i2c-dev bus (needs dtparam=i2c_arm=on)."""

    def __init__(self, bus=I2C_BUS, address=ADC_ADDRESS):
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self._fd, I2C_SLAVE, address)

    def write(self, data):
        os.write(self._fd, bytes(data))

    def read(self, n):
        return os.read(self._fd, n)

    def close(self):
        os.close(self._fd)


class SupplyMonitor:
    def __init__(self, device=None):
        self._dev = device or I2CDevice()

    def _config(self, channel):
        return (1 << 15                 # start one conversion
                | (0b100 + channel) << 12   # AINn against GND
                | 0b001 << 9            # +-4.096 V
                | 1 << 8                # single shot
                | 0b100 << 5            # 128 samples/s
                | 0b11)                 # comparator off

    def read_volts(self, side, rail):
        """The rail voltage at the keyboard: 'vdd' (3.3 V) or 'vsup' (about 5 V)."""
        cfg = self._config(ADC_CHANNELS[(side, rail)])
        self._dev.write([0x01, cfg >> 8, cfg & 0xFF])
        deadline = time.monotonic() + 0.1
        while True:                      # wait for "not converting" (bit 15)
            time.sleep(0.002)
            self._dev.write([0x01])
            if self._dev.read(2)[0] & 0x80:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("ADS1115 conversion did not finish")
        self._dev.write([0x00])
        hi, lo = self._dev.read(2)
        raw = int.from_bytes(bytes([hi, lo]), "big", signed=True)
        return raw * FULL_SCALE / 32768 * DIVIDER

    def read_all(self):
        return {f"{side}_{rail}": round(self.read_volts(side, rail), 3)
                for side, rail in ADC_CHANNELS}


# ── Light ────────────────────────────────────────────────────────────────────

PWM_PERIOD_NS = 40000      # 25 kHz
PWM_DEVICE = "fe20c000.pwm"   # BCM2711 PWM0; dtoverlay=pwm,pin=12,func=4 uses it


class Light:
    """Dimmed by hardware PWM when the pwm overlay is loaded
    (dtoverlay=pwm,pin=12,func=4), otherwise only on or off."""

    def __init__(self, gpio=None, sysfs="/sys/class/pwm"):
        self._g = gpio
        # only the BCM2711 PWM block that the overlay routes to BCM 12 (PWM0 channel 0)
        chips = [c for c in sorted(glob.glob(os.path.join(sysfs, "pwmchip*")))
                 if PWM_DEVICE in os.path.realpath(c)]
        self._chip = chips[0] if chips else None

    def _pwm(self, name, value):
        with open(os.path.join(self._chip, "pwm0", name), "w") as f:
            f.write(str(value))

    def set(self, level):
        """level 0.0 (off) to 1.0 (full)."""
        if not 0.0 <= level <= 1.0:
            raise ValueError("level is 0.0 to 1.0")
        if self._chip:
            if not os.path.isdir(os.path.join(self._chip, "pwm0")):
                with open(os.path.join(self._chip, "export"), "w") as f:
                    f.write("0")
            self._pwm("period", PWM_PERIOD_NS)
            self._pwm("duty_cycle", round(level * PWM_PERIOD_NS))
            self._pwm("enable", 1)
            return
        if level not in (0.0, 1.0):
            raise RuntimeError("dimming needs the pwm overlay: dtoverlay=pwm,pin=12,func=4")
        g = self._g = self._g or _gpio()
        g.setwarnings(False)
        g.setmode(g.BCM)
        g.setup(LIGHT, g.OUT)
        g.output(LIGHT, g.HIGH if level else g.LOW)


# ── Claiming the rig ─────────────────────────────────────────────────────────

class HatUnavailable(RuntimeError):
    pass


@contextmanager
def claim():
    """Use the HAT only inside `with claim():`. Raises HatUnavailable when
    hat.enabled is false, or when another process (the UI, a CI runner, another
    HAT user) holds the rig lock (station/rig_lock.py). Releases the lock after."""
    if not HAT_ENABLED:
        raise HatUnavailable("the rig HAT is not enabled: set hat.enabled: true in config/config.yaml")
    lock = rig_lock.try_acquire()
    if lock is None:
        who = rig_lock.holder()
        raise HatUnavailable("the rig is in use" + (f" ({who})" if who else "")
                             + "; try again when it is free")
    try:
        yield
    finally:
        rig_lock.release(lock)


# ── CLI ──────────────────────────────────────────────────────────────────────

MAX_HOLD_S = 10.0   # longest `tap --hold`; a longer press is `press` and `release` in Python


def _hold(text):
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0 <= v <= MAX_HOLD_S:     # also refuses nan and inf
        raise argparse.ArgumentTypeError(f"must be 0 to {MAX_HOLD_S:g} seconds, got {text}")
    return v

def main(argv=None):
    p = argparse.ArgumentParser(prog="station.rig_hat", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="list the ghost keys of a key set (no hardware)")
    c.add_argument("keys", nargs="+")
    t = sub.add_parser("tap", help="press keys together, then release them")
    t.add_argument("keys", nargs="+")
    t.add_argument("--hold", type=_hold, default=0.05,
                   help=f"seconds, 0 to {MAX_HOLD_S:g} (default 0.05)")
    t.add_argument("--allow-ghosts", action="store_true",
                   help="press a key set with ghosts anyway (bench test of the ghost limit)")
    sub.add_parser("release", help="release all keys (also keys left pressed by a killed process)")
    sub.add_parser("supplies", help="read VDD and VSUP of both halves")
    d = sub.add_parser("debug", help="connect the debug pins to a half")
    d.add_argument("side", choices=["left", "right", "off"])
    li = sub.add_parser("light", help="set the light, 0.0 to 1.0")
    li.add_argument("level", type=float)
    a = p.parse_args(argv)

    if a.cmd == "check":
        keys = [parse_key(k) for k in a.keys]
        bad = ghosts(keys)
        for k in sorted(bad):
            print(f"ghost: {k.side}:{k.row}:{k.col}")
        return 1 if bad else 0
    try:
        with claim():
            _run(a)
    except HatUnavailable as e:
        sys.exit(str(e))
    return 0


def _run(a):
    if a.cmd == "tap":
        m = KeyMatrix(allow_ghosts=a.allow_ghosts)
        m.setup()
        try:
            m.tap([parse_key(k) for k in a.keys], a.hold)
        finally:
            m.close()
    elif a.cmd == "release":
        m = KeyMatrix()
        m.setup()                       # shifts in zeros: every key released
        m.close()
    elif a.cmd == "supplies":
        for name, volts in SupplyMonitor().read_all().items():
            print(f"{name}: {volts:.3f} V")
    elif a.cmd == "debug":
        s = DebugSwitch()
        s.setup()
        s.connect(None if a.side == "off" else a.side)
        if s.side:
            for name, level in s.read().items():
                print(f"{name}: {level}")
    elif a.cmd == "light":
        Light().set(a.level)


if __name__ == "__main__":
    sys.exit(main())

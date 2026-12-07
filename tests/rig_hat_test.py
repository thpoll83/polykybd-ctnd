# SPDX-License-Identifier: GPL-2.0-only
"""Offline tests for the rig HAT drivers (no GPIO, no I2C, no PWM)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

from station import rig_hat
from station.rig_hat import Key


class FakeGPIO:
    BCM, OUT, IN, HIGH, LOW, PUD_OFF = "BCM", "OUT", "IN", 1, 0, "PUD_OFF"

    def __init__(self):
        self.log = []          # ("setup"|"out", pin, value)
        self.level = {}

    def setwarnings(self, _):
        pass

    def setmode(self, _):
        pass

    def setup(self, pin, mode, initial=None, pull_up_down=None):
        self.log.append(("setup", pin, mode if initial is None else initial))
        if initial is not None:
            self.level[pin] = initial

    def output(self, pin, value):
        self.log.append(("out", pin, value))
        self.level[pin] = value

    def input(self, pin):
        return self.level.get(pin, 0)


class ChainGPIO(FakeGPIO):
    """FakeGPIO that models the 74HC595 chain: shift on the SR_CLK rising edge,
    latch on the SR_LATCH rising edge. Position 0 = U1 QA ... 79 = U10 QH."""

    def __init__(self):
        super().__init__()
        self._data = 0
        self.shift, self.latched = [0] * 80, [0] * 80

    def output(self, pin, value):
        prev = self.level.get(pin, 0)
        super().output(pin, value)
        if pin == rig_hat.SR_DATA:
            self._data = value
        elif pin == rig_hat.SR_CLK and value and not prev:
            self.shift = [self._data] + self.shift[:-1]
        elif pin == rig_hat.SR_LATCH and value and not prev:
            self.latched = list(self.shift)


def position(k):
    """Chain position of a key: U1 QA = 0 ... U10 QH = 79."""
    return (rig_hat.SIDES.index(k.side) * rig_hat.ROWS + k.row - 1) * 8 + k.col - 1


class KeyTest(unittest.TestCase):
    def test_parse_and_validate(self):
        self.assertEqual(rig_hat.parse_key("left:5:1"), Key("left", 5, 1))
        for bad in ("left:0:1", "left:6:1", "left:1:9", "top:1:1", "left:1"):
            with self.assertRaises(ValueError):
                rig_hat.parse_key(bad)

    def test_from_matrix(self):
        self.assertEqual(rig_hat.from_matrix(0, 0), Key("left", 1, 1))
        self.assertEqual(rig_hat.from_matrix(4, 2), Key("left", 5, 3))
        self.assertEqual(rig_hat.from_matrix(5, 0), Key("right", 1, 1))
        self.assertEqual(rig_hat.from_matrix(8, 7), Key("right", 4, 8))


class GhostTest(unittest.TestCase):
    def k(self, *specs):
        return [rig_hat.parse_key(s) for s in specs]

    def test_three_corners_make_the_fourth(self):
        # split72 default keymap: LCtrl (4,0), LShift (3,0), LAlt (4,2) -> X (3,2)
        keys = [rig_hat.from_matrix(4, 0), rig_hat.from_matrix(3, 0), rig_hat.from_matrix(4, 2)]
        self.assertEqual(rig_hat.ghosts(keys), {rig_hat.from_matrix(3, 2)})

    def test_shift_on_the_other_half_has_no_ghost(self):
        keys = [rig_hat.from_matrix(4, 0), rig_hat.from_matrix(8, 7),
                rig_hat.from_matrix(4, 2), rig_hat.from_matrix(1, 3)]
        self.assertEqual(rig_hat.ghosts(keys), set())

    def test_one_row_or_one_column_is_safe(self):
        self.assertEqual(rig_hat.ghosts(self.k("left:1:1", "left:1:2", "left:1:8")), set())
        self.assertEqual(rig_hat.ghosts(self.k("left:1:3", "left:2:3", "left:5:3")), set())

    def test_all_four_corners_have_no_ghost(self):
        self.assertEqual(rig_hat.ghosts(self.k("left:1:1", "left:1:2", "left:2:1", "left:2:2")), set())

    def test_longer_chain(self):
        # (1,1)-(2,1)-(2,2)-(3,2): row 1 reaches col 2, row 3 reaches col 1
        got = rig_hat.ghosts(self.k("left:1:1", "left:2:1", "left:2:2", "left:3:2"))
        self.assertEqual(got, set(self.k("left:1:2", "left:3:1")))

    def test_iterator_input(self):
        got = rig_hat.ghosts(iter(self.k("right:1:1", "right:2:1", "right:2:2")))
        self.assertEqual(got, set(self.k("right:1:2")))

    def test_halves_are_separate(self):
        self.assertEqual(rig_hat.ghosts(self.k("left:1:1", "right:1:2", "right:2:1")), set())


class KeyMatrixTest(unittest.TestCase):
    def setUp(self):
        self.g = ChainGPIO()
        self.m = rig_hat.KeyMatrix(gpio=self.g, max_keys=10)
        self.m.setup()

    def test_setup_keeps_outputs_off_until_zeros_are_latched(self):
        oe = [i for i, e in enumerate(self.g.log) if e[1] == rig_hat.SR_OE_N]
        latch = [i for i, e in enumerate(self.g.log) if e == ("out", rig_hat.SR_LATCH, 1)]
        self.assertEqual(self.g.log[oe[0]], ("setup", rig_hat.SR_OE_N, 1))   # first: off
        self.assertLess(latch[0], oe[-1])                                   # zeros latched
        self.assertEqual(self.g.log[oe[-1]], ("out", rig_hat.SR_OE_N, 0))  # then on
        self.assertEqual(sum(self.g.latched), 0)

    def test_each_key_lights_its_own_output(self):
        for k in (Key("left", 1, 1), Key("left", 5, 8), Key("right", 1, 1), Key("right", 5, 8),
                  Key("left", 3, 4), Key("right", 2, 7)):
            self.m.set_keys([k])
            on = [i for i, b in enumerate(self.g.latched) if b]
            self.assertEqual(on, [position(k)], k)

    def test_press_release(self):
        a, b = Key("left", 2, 4), Key("right", 4, 8)
        self.m.press(a)
        self.m.press(b)
        self.assertEqual({i for i, v in enumerate(self.g.latched) if v}, {position(a), position(b)})
        self.m.release(a)
        self.assertEqual(self.m.held, {b})
        self.m.release_all()
        self.assertEqual(sum(self.g.latched), 0)

    def test_refuses_a_ghost_and_keeps_the_old_keys(self):
        self.m.press(Key("left", 5, 1))
        with self.assertRaises(rig_hat.GhostError) as e:
            self.m.press(Key("left", 4, 1), Key("left", 5, 3))
        self.assertIn("left:4:3", str(e.exception))
        self.assertEqual(self.m.held, {Key("left", 5, 1)})
        self.assertEqual([i for i, v in enumerate(self.g.latched) if v], [position(Key("left", 5, 1))])

    def test_allow_ghosts_presses_the_set_anyway(self):
        m = rig_hat.KeyMatrix(gpio=self.g, max_keys=10, allow_ghosts=True)
        keys = {Key("left", 5, 1), Key("left", 4, 1), Key("left", 5, 3)}
        m.set_keys(keys)
        self.assertEqual({i for i, v in enumerate(self.g.latched) if v}, {position(k) for k in keys})

    def test_refuses_more_than_max_keys(self):
        keys = [Key("left", 1, c) for c in range(1, 9)] + [Key("right", 1, c) for c in range(1, 4)]
        with self.assertRaises(ValueError):
            self.m.set_keys(keys)
        self.m.set_keys(keys[:10])

    def test_tap_releases_after_hold(self):
        with mock.patch.object(rig_hat.time, "sleep") as sleep:
            self.m.tap([Key("left", 2, 4)], hold_s=0.2)
        sleep.assert_called_once_with(0.2)
        self.assertEqual(self.m.held, frozenset())

    def test_tap_with_an_iterator_releases(self):
        with mock.patch.object(rig_hat.time, "sleep"):
            self.m.tap(iter([Key("left", 2, 4), Key("right", 1, 1)]))
        self.assertEqual(self.m.held, frozenset())
        self.assertEqual(sum(self.g.latched), 0)

    def test_close_turns_outputs_off_when_the_write_fails(self):
        self.m.press(Key("left", 2, 4))
        with mock.patch.object(self.m, "_write", side_effect=OSError("gpio")), \
                self.assertRaises(OSError):
            self.m.close()
        self.assertEqual(self.g.level[rig_hat.SR_OE_N], 1)

    def test_close_turns_everything_off(self):
        self.m.press(Key("left", 2, 4))
        self.m.close()
        self.assertEqual(sum(self.g.latched), 0)
        self.assertEqual(self.g.level[rig_hat.SR_OE_N], 1)


class DebugSwitchTest(unittest.TestCase):
    def test_connect_breaks_before_make(self):
        g = FakeGPIO()
        s = rig_hat.DebugSwitch(gpio=g)
        s.setup()
        self.assertEqual(g.level[rig_hat.DBG_OE_N], 1)
        for pin in rig_hat.DBG_LINES.values():
            self.assertIn(("setup", pin, "IN"), g.log)
        g.log.clear()
        s.connect("right")
        self.assertEqual(g.log, [("out", rig_hat.DBG_OE_N, 1), ("out", rig_hat.DBG_SEL, 1),
                                 ("out", rig_hat.DBG_OE_N, 0)])
        g.log.clear()
        s.connect("left")
        self.assertEqual(g.log, [("out", rig_hat.DBG_OE_N, 1), ("out", rig_hat.DBG_SEL, 0),
                                 ("out", rig_hat.DBG_OE_N, 0)])
        s.connect(None)
        self.assertEqual(g.level[rig_hat.DBG_OE_N], 1)
        self.assertIsNone(s.side)


class FakeADC:
    """ADS1115 register model: answers the conversion register with `raw`."""

    def __init__(self, raw):
        self.raw, self.writes, self._ptr = raw, [], 0

    def write(self, data):
        self.writes.append(list(data))
        self._ptr = data[0]

    def read(self, n):
        if self._ptr == 0x01:
            return bytes([0x80, 0x00])            # conversion done
        return self.raw.to_bytes(2, "big", signed=True)


class SupplyMonitorTest(unittest.TestCase):
    def test_config_word_and_scaling(self):
        adc = FakeADC(raw=13200)                  # 13200 * 4.096 / 32768 = 1.65 V at the pin
        mon = rig_hat.SupplyMonitor(device=adc)
        with mock.patch.object(rig_hat.time, "sleep"):
            volts = mon.read_volts("right", "vsup")
        self.assertAlmostEqual(volts, 3.3, places=3)
        # AIN3 single-ended (MUX 111), +-4.096 V, single shot, 128 SPS, comparator off
        self.assertEqual(adc.writes[0], [0x01, 0b11110011, 0b10000011])
        self.assertEqual(adc.writes[-1], [0x00])

    def test_negative_reading(self):
        mon = rig_hat.SupplyMonitor(device=FakeADC(raw=-16))
        with mock.patch.object(rig_hat.time, "sleep"):
            self.assertLess(mon.read_volts("left", "vdd"), 0)


class LightTest(unittest.TestCase):
    def test_pwm_sysfs(self):
        with tempfile.TemporaryDirectory() as d:
            chip = os.path.join(d, "devices", "fe20c000.pwm", "pwm", "pwmchip0")
            os.makedirs(os.path.join(chip, "pwm0"))
            os.makedirs(os.path.join(d, "class"))
            os.symlink(chip, os.path.join(d, "class", "pwmchip0"))
            rig_hat.Light(sysfs=os.path.join(d, "class")).set(0.25)

            def read(name):
                with open(os.path.join(chip, "pwm0", name)) as f:
                    return f.read()
            self.assertEqual(read("period"), "40000")
            self.assertEqual(read("duty_cycle"), "10000")
            self.assertEqual(read("enable"), "1")

    def test_other_pwm_controller_is_not_used(self):
        with tempfile.TemporaryDirectory() as d:
            chip = os.path.join(d, "devices", "other.pwm", "pwm", "pwmchip0")
            os.makedirs(os.path.join(chip, "pwm0"))
            os.makedirs(os.path.join(d, "class"))
            os.symlink(chip, os.path.join(d, "class", "pwmchip0"))
            g = FakeGPIO()
            rig_hat.Light(gpio=g, sysfs=os.path.join(d, "class")).set(1.0)
            self.assertEqual(g.level[rig_hat.LIGHT], 1)
            self.assertFalse(os.path.exists(os.path.join(chip, "pwm0", "enable")))

    def test_gpio_without_pwm(self):
        with tempfile.TemporaryDirectory() as d:
            g = FakeGPIO()
            light = rig_hat.Light(gpio=g, sysfs=d)
            light.set(1.0)
            self.assertEqual(g.level[rig_hat.LIGHT], 1)
            with self.assertRaises(RuntimeError):
                light.set(0.5)


def _over_int_limit():
    """A digit string one longer than Python's int conversion limit, when the
    limit is on (Python 3.11+, sys.get_int_max_str_digits() > 0)."""
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    return ("9" * (limit + 1),) if limit else ()


class ConfigTest(unittest.TestCase):
    def test_max_keys_parse(self):
        from station import config
        self.assertEqual(config._max_keys(None), 10)
        self.assertEqual(config._max_keys(4), 4)
        self.assertEqual(config._max_keys("12"), 12)
        with self.assertLogs("polykybd-ctnd", "WARNING"):
            for bad in ("", "many", 0, -3, True, [1], 3.7, float("inf"), float("-inf"),
                        float("nan"), "-2", "²", "１２") + _over_int_limit():
                self.assertEqual(config._max_keys(bad), 10, bad)


class ClaimTest(unittest.TestCase):
    def test_disabled(self):
        with mock.patch.object(rig_hat, "HAT_ENABLED", False), \
                self.assertRaises(rig_hat.HatUnavailable), rig_hat.claim():
            pass

    def test_takes_and_releases_the_lock(self):
        with mock.patch.object(rig_hat, "HAT_ENABLED", True), \
                mock.patch.object(rig_hat.rig_lock, "try_acquire", return_value=5), \
                mock.patch.object(rig_hat.rig_lock, "release") as rel:
            with rig_hat.claim():
                rel.assert_not_called()
            rel.assert_called_once_with(5)


class CliTest(unittest.TestCase):
    def test_check_needs_no_hardware(self):
        self.assertEqual(rig_hat.main(["check", "left:5:1", "right:4:8", "left:5:3"]), 0)
        self.assertEqual(rig_hat.main(["check", "left:5:1", "left:4:1", "left:5:3"]), 1)

    def test_tap_hold_is_limited(self):
        for bad in ("10.01", "-1", "nan", "inf", "x"):
            with self.subTest(hold=bad), mock.patch.object(rig_hat, "_run") as run, \
                    mock.patch("sys.stderr"), self.assertRaises(SystemExit) as e:
                rig_hat.main(["tap", "left:1:1", "--hold", bad])
            self.assertEqual(e.exception.code, 2)
            run.assert_not_called()
        for good in ("0", "10"):
            with self.subTest(hold=good), mock.patch.object(rig_hat, "HAT_ENABLED", True), \
                    mock.patch.object(rig_hat.rig_lock, "try_acquire", return_value=1), \
                    mock.patch.object(rig_hat.rig_lock, "release"), \
                    mock.patch.object(rig_hat, "_run") as run:
                self.assertEqual(rig_hat.main(["tap", "left:1:1", "--hold", good]), 0)
            self.assertEqual(run.call_args.args[0].hold, float(good))

    def test_refuses_while_the_rig_is_in_use(self):
        with mock.patch.object(rig_hat, "HAT_ENABLED", True), \
                mock.patch.object(rig_hat.rig_lock, "try_acquire", return_value=None), \
                mock.patch.object(rig_hat.rig_lock, "holder", return_value="123 test_runner"), \
                mock.patch.object(rig_hat, "_run") as run, \
                self.assertRaises(SystemExit) as e:
            rig_hat.main(["supplies"])
        self.assertIn("in use", str(e.exception))
        run.assert_not_called()

    def test_releases_the_lock(self):
        with mock.patch.object(rig_hat, "HAT_ENABLED", True), \
                mock.patch.object(rig_hat.rig_lock, "try_acquire", return_value=7), \
                mock.patch.object(rig_hat.rig_lock, "release") as rel, \
                mock.patch.object(rig_hat, "_run", side_effect=RuntimeError("x")), \
                self.assertRaises(RuntimeError):
            rig_hat.main(["supplies"])
        rel.assert_called_once_with(7)

    def test_release_clears_the_chain_and_turns_outputs_off(self):
        g = ChainGPIO()
        g.latched = [1] * 80                       # keys left by a killed process
        with mock.patch.object(rig_hat, "HAT_ENABLED", True), \
                mock.patch.object(rig_hat.rig_lock, "try_acquire", return_value=3), \
                mock.patch.object(rig_hat.rig_lock, "release"), \
                mock.patch.object(rig_hat, "_gpio", return_value=g):
            self.assertEqual(rig_hat.main(["release"]), 0)
        self.assertEqual(sum(g.latched), 0)
        self.assertEqual(g.level[rig_hat.SR_OE_N], 1)

    def test_hardware_commands_need_the_hat_enabled(self):
        with mock.patch.object(rig_hat, "HAT_ENABLED", False), self.assertRaises(SystemExit):
            rig_hat.main(["supplies"])


if __name__ == "__main__":
    unittest.main()

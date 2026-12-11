# SPDX-License-Identifier: GPL-2.0-only
"""Offline tests for the USB suspend/wake check (no hardware, no sysfs).

Two layers:

* :mod:`station.usb_suspend` against a fake sysfs tree whose ``runtime_status``
  follows the kernel's rule: the port suspends only with ``control=auto`` and no
  interface bound to a driver.
* :meth:`TestRunner.suspend_wake_eden` against a fake keyboard with separate RAM
  and EEPROM idle styles. Only the fake suspend copies RAM to EEPROM, and only
  the fake RUN-pin reset copies EEPROM back, so the read-back assertion is
  exercised for real: a flush that never runs must FAIL the test.
"""
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

if "hid" not in sys.modules:  # pragma: no cover - environment shim
    _hid = types.ModuleType("hid")
    _hid.enumerate = lambda *a, **k: []
    _hid.Device = object
    sys.modules["hid"] = _hid
if "RPi" not in sys.modules:  # pragma: no cover - environment shim
    _rpi, _gpio = types.ModuleType("RPi"), types.ModuleType("RPi.GPIO")
    for _name in ("setmode", "setup", "output", "cleanup", "setwarnings"):
        setattr(_gpio, _name, lambda *a, **k: None)
    for _name in ("BCM", "OUT", "HIGH", "LOW"):
        setattr(_gpio, _name, 0)
    _rpi.GPIO = _gpio
    sys.modules["RPi"], sys.modules["RPi.GPIO"] = _rpi, _gpio

from station import usb_suspend                        # noqa: E402
from station.usb_suspend import (HeldAwake, UsbSuspend, bound_interfaces,  # noqa: E402
                                 find_device, interface_drivers)


class FakeSysfs:
    """A /sys/bus/usb tree with one keyboard and a hub.

    The keyboard has three HID interfaces; ``full=True`` adds the real keyboard's
    other two pairs: USB MIDI (1.3 control + 1.4 streaming, snd-usb-audio) and the
    bulk pipe (1.5 control + 1.6 data, cdc_acm). As in the kernel, unbinding a
    pair's first interface releases its partner, and binding it claims it back.
    ``old_wrapper=True`` refuses any driver but usbhid, like the wrapper installed
    before cdc_acm and snd-usb-audio support."""

    DEV = "1-1.3"
    PAIRS = {"1.3": "1.4", "1.5": "1.6"}

    def __init__(self, root: str, control: str = "on", delay: str = "2000",
                 holds_awake: bool = False, full: bool = False,
                 old_wrapper: bool = False, unbind_releases_partner: bool = True):
        self.root = root
        self.holds_awake = holds_awake   # something besides a driver keeps it awake
        self.old_wrapper = old_wrapper
        self.unbind_releases_partner = unbind_releases_partner
        self.writes = []
        devices = os.path.join(root, "devices")
        self.drivers = os.path.join(root, "drivers", "usbhid")
        for drv in ("usbhid", "cdc_acm", "snd-usb-audio"):
            os.makedirs(os.path.join(root, "drivers", drv))
        for name, vid, pid in (("usb1", "1d6b", "0002"), ("1-1", "2109", "3431"),
                               (self.DEV, "2021", "2007")):
            d = os.path.join(devices, name)
            os.makedirs(os.path.join(d, "power"))
            self._put(os.path.join(d, "idVendor"), vid + "\n")
            self._put(os.path.join(d, "idProduct"), pid + "\n")
        power = os.path.join(devices, self.DEV, "power")
        self._put(os.path.join(power, "control"), control + "\n")
        self._put(os.path.join(power, "autosuspend_delay_ms"), delay + "\n")
        self._put(os.path.join(power, "runtime_status"), "active\n")
        layout = {"1.0": "usbhid", "1.1": "usbhid", "1.2": "usbhid"}
        if full:
            layout.update({"1.3": "snd-usb-audio", "1.4": "snd-usb-audio",
                           "1.5": "cdc_acm", "1.6": "cdc_acm"})
        self.layout = layout
        for i, drv in layout.items():
            intf = os.path.join(devices, f"{self.DEV}:{i}")
            os.makedirs(intf)
            os.symlink(os.path.join(root, "drivers", drv), os.path.join(intf, "driver"))

    @staticmethod
    def _put(path, text):
        with open(path, "w", encoding="ascii") as f:
            f.write(text)

    def _get(self, *parts):
        with open(os.path.join(self.root, *parts), encoding="ascii") as f:
            return f.read().strip()

    def control(self):
        return self._get("devices", self.DEV, "power", "control")

    def delay(self):
        return self._get("devices", self.DEV, "power", "autosuspend_delay_ms")

    def bound(self):
        """Every interface that has a driver, with the driver's name."""
        return {i: d for i, d in interface_drivers(self.DEV, root=self.root).items() if d}

    def ctl(self, op, target, value=None):
        """The sudo_ctl stand-in: apply the wrapper operation the way the kernel
        would. ``fail_unbind`` makes the unbind of that interface fail."""
        self.writes.append((op, target, value))
        if op == "unbind" and target == getattr(self, "fail_unbind", None):
            raise RuntimeError(f"unbind {target} failed")
        devices = os.path.join(self.root, "devices")
        if op in ("unbind", "bind"):
            drv = value or "usbhid"
            if self.old_wrapper and drv != "usbhid":
                raise RuntimeError(f"polykybd-usb-suspend {op} {target} {drv} failed: "
                                   "usage")
            intf = target.split(":")[1]
            group = [intf]
            if intf in self.PAIRS and (op == "bind" or self.unbind_releases_partner):
                group.append(self.PAIRS[intf])
            for member in group:
                link = os.path.join(devices, f"{self.DEV}:{member}", "driver")
                if op == "unbind":
                    if not os.path.islink(link):
                        raise RuntimeError(f"unbind {self.DEV}:{member}: ENODEV")
                    os.unlink(link)
                else:
                    if os.path.islink(link):
                        raise RuntimeError(f"bind {self.DEV}:{member}: EBUSY")
                    os.symlink(os.path.join(self.root, "drivers", drv), link)
        else:
            attr = {"control": "control", "delay": "autosuspend_delay_ms"}[op]
            self._put(os.path.join(devices, target, "power", attr), value + "\n")
        self._update_status()

    def _update_status(self):
        asleep = self.control() == "auto" and not self.bound() and not self.holds_awake
        self._put(os.path.join(self.root, "devices", self.DEV, "power",
                               "runtime_status"),
                  ("suspended" if asleep else "active") + "\n")


class UsbSuspendTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def _clock(self):
        t = {"now": 0.0}

        def sleep(s):
            t["now"] += s
        return sleep, (lambda: t["now"])

    def test_find_device_matches_vid_pid_and_skips_interfaces(self):
        FakeSysfs(self.root)
        self.assertEqual(find_device(0x2021, 0x2007, root=self.root), "1-1.3")
        self.assertIsNone(find_device(0x2021, 0x9999, root=self.root))

    def test_two_masters_is_an_error_not_a_pick(self):
        fs = FakeSysfs(self.root)
        d = os.path.join(self.root, "devices", "1-1.4")
        os.makedirs(d)
        fs._put(os.path.join(d, "idVendor"), "2021\n")
        fs._put(os.path.join(d, "idProduct"), "2007\n")
        with self.assertRaises(RuntimeError):
            find_device(0x2021, 0x2007, root=self.root)

    def test_suspend_reads_suspended_and_resume_restores_everything(self):
        fs = FakeSysfs(self.root, control="on", delay="2000")
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend()
        self.assertEqual(usb_suspend.runtime_status(fs.DEV, self.root), "suspended")
        self.assertEqual(bound_interfaces(fs.DEV, root=self.root), [])
        s.resume()
        self.assertEqual(usb_suspend.runtime_status(fs.DEV, self.root), "active")
        self.assertEqual(len(bound_interfaces(fs.DEV, root=self.root)), 3)
        self.assertEqual((fs.control(), fs.delay()), ("on", "2000"))

    def test_resume_rebinds_before_restoring_control_auto(self):
        # Restoring control=auto before the bind would let the port suspend again
        # with nothing bound.
        fs = FakeSysfs(self.root, control="auto", delay="2000")
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend()
        fs.writes.clear()
        s.resume()
        ops = [w[0] for w in fs.writes]
        self.assertEqual(fs.writes[0], ("control", fs.DEV, "on"))
        self.assertLess(max(i for i, op in enumerate(ops) if op == "bind"),
                        ops.index("delay"))
        self.assertEqual(fs.writes[-1], ("control", fs.DEV, "auto"))
        self.assertEqual(usb_suspend.runtime_status(fs.DEV, self.root), "active")

    def test_a_failed_unbind_rebinds_only_what_was_unbound(self):
        fs = FakeSysfs(self.root, control="on", delay="2000")
        fs.fail_unbind = f"{fs.DEV}:1.1"
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        with self.assertRaises(RuntimeError):
            s.suspend()
        s.resume()   # would raise EBUSY on a still-bound interface
        self.assertEqual(len(bound_interfaces(fs.DEV, root=self.root)), 3)
        self.assertEqual((fs.control(), fs.delay()), ("on", "2000"))
        self.assertEqual([w[1] for w in fs.writes if w[0] == "bind"], [f"{fs.DEV}:1.0"])

    def test_a_device_held_awake_raises_and_resume_still_cleans_up(self):
        fs = FakeSysfs(self.root, holds_awake=True)
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        with self.assertRaises(RuntimeError):
            s.suspend(timeout_s=2.0)
        s.resume()
        self.assertEqual(len(bound_interfaces(fs.DEV, root=self.root)), 3)
        self.assertEqual(fs.control(), "on")

    def test_a_device_held_by_usbhid_alone_is_not_HeldAwake(self):
        fs = FakeSysfs(self.root, holds_awake=True)
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        with self.assertRaises(RuntimeError) as cm:
            s.suspend(timeout_s=2.0)
        self.assertNotIsInstance(cm.exception, HeldAwake)

    def test_the_full_keyboard_suspends_and_every_driver_comes_back(self):
        # HID, the MIDI pair and the CDC pair: all unbound, then all bound again
        # by the driver they had, with each pair's partner handled by the kernel.
        fs = FakeSysfs(self.root, full=True)
        before = fs.bound()
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend(timeout_s=2.0)
        self.assertEqual(fs.bound(), {})
        s.resume()
        self.assertEqual(fs.bound(), before)
        self.assertIn(("unbind", f"{fs.DEV}:1.3", "snd-usb-audio"), fs.writes)
        self.assertIn(("bind", f"{fs.DEV}:1.5", "cdc_acm"), fs.writes)
        # The partners were released and claimed by their pair, never written.
        for op in ("unbind", "bind"):
            for partner in ("1.4", "1.6"):
                self.assertFalse([w for w in fs.writes
                                  if w[0] == op and w[1] == f"{fs.DEV}:{partner}"])

    def test_a_partner_claimed_by_its_pair_is_not_bound_twice(self):
        # Where unbinding leaves the partner to be unbound on its own, binding the
        # pair's first interface still claims it: a second bind would be EBUSY.
        fs = FakeSysfs(self.root, full=True, unbind_releases_partner=False)
        before = fs.bound()
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend(timeout_s=2.0)
        s.resume()
        self.assertEqual(fs.bound(), before)
        self.assertFalse([w for w in fs.writes if w[0] == "bind"
                          and w[1] in (f"{fs.DEV}:1.4", f"{fs.DEV}:1.6")])

    def test_an_old_wrapper_leaves_the_others_bound_and_raises_HeldAwake(self):
        fs = FakeSysfs(self.root, full=True, old_wrapper=True)
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        with self.assertRaises(HeldAwake) as cm:
            s.suspend(timeout_s=2.0)
        self.assertEqual(set(cm.exception.others.values()), {"cdc_acm", "snd-usb-audio"})
        self.assertIn("cdc_acm", str(cm.exception))
        s.resume()
        self.assertEqual(len(bound_interfaces(fs.DEV, root=self.root)), 3)

    def test_interface_drivers_lists_every_interface(self):
        fs = FakeSysfs(self.root, full=True)
        self.assertEqual(interface_drivers(fs.DEV, root=self.root),
                         {f"{fs.DEV}:1.0": "usbhid", f"{fs.DEV}:1.1": "usbhid",
                          f"{fs.DEV}:1.2": "usbhid", f"{fs.DEV}:1.3": "snd-usb-audio",
                          f"{fs.DEV}:1.4": "snd-usb-audio", f"{fs.DEV}:1.5": "cdc_acm",
                          f"{fs.DEV}:1.6": "cdc_acm"})

    def test_a_failed_bind_on_wake_is_retried_by_the_next_resume(self):
        fs = FakeSysfs(self.root, control="on", delay="2000")
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend()
        real = fs.ctl
        failed = {"done": False}

        def flaky(op, target, value=None):
            if op == "bind" and target.endswith(":1.1") and not failed["done"]:
                failed["done"] = True
                raise RuntimeError("bind failed")
            return real(op, target, value)
        s._ctl = flaky
        with self.assertRaises(RuntimeError):
            s.resume()
        s.resume()
        self.assertEqual(len(bound_interfaces(fs.DEV, root=self.root)), 3)
        self.assertEqual((fs.control(), fs.delay()), ("on", "2000"))

    def test_an_unbind_that_fails_after_it_happened_is_bound_again(self):
        """The wrapper reached its time limit: sudo_ctl raises, but the unbind
        was done. resume() must bind the interface again."""
        fs = FakeSysfs(self.root)
        sleep, clock = self._clock()
        real = fs.ctl

        def ctl(op, target, value=None):
            real(op, target, value)
            if op == "unbind":
                raise RuntimeError(f"polykybd-usb-suspend unbind {target} gave no answer "
                                   "within 15 s")

        before = fs.bound()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=ctl, sleep=sleep, clock=clock)
        with self.assertRaises(RuntimeError):
            s.suspend()
        self.assertNotEqual(fs.bound(), before)
        s._ctl = real
        s.resume()
        self.assertEqual(fs.bound(), before)

    def test_a_non_hid_unbind_at_its_time_limit_fails_the_suspend(self):
        """The unbind of a cdc_acm or audio interface took effect and the
        wrapper then reached its time limit. suspend() must raise, not go on
        and return a time; resume() binds the interface again."""
        from station.usb_suspend import CtlTimeout
        fs = FakeSysfs(self.root, full=True)
        sleep, clock = self._clock()
        real = fs.ctl

        def ctl(op, target, value=None):
            real(op, target, value)
            if op == "unbind" and value is not None:
                raise CtlTimeout(f"polykybd-usb-suspend unbind {target} gave no answer")

        before = fs.bound()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=ctl, sleep=sleep, clock=clock)
        with self.assertRaises(CtlTimeout):
            s.suspend()
        self.assertNotIn("control", [w[0] for w in fs.writes])   # it did not go on
        self.assertNotEqual(fs.bound(), before)
        s._ctl = real
        s.resume()
        self.assertEqual(fs.bound(), before)

    def test_sudo_ctl_raises_ctl_timeout_at_the_time_limit(self):
        from station import usb_suspend
        with mock.patch.object(usb_suspend, "run_bounded",
                               side_effect=subprocess.TimeoutExpired("sudo", 15)):
            with self.assertRaises(usb_suspend.CtlTimeout):
                usb_suspend.sudo_ctl("unbind", "1-1.3:1.5", "cdc_acm")
        self.assertTrue(issubclass(usb_suspend.CtlTimeout, RuntimeError))

    def test_an_unbind_that_failed_and_did_not_happen_gets_no_bind(self):
        fs = FakeSysfs(self.root)
        sleep, clock = self._clock()
        fs.fail_unbind = sorted(fs.bound())[0]
        before = fs.bound()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        with self.assertRaises(RuntimeError):
            s.suspend()
        s.resume()
        self.assertEqual(fs.bound(), before)
        self.assertNotIn("bind", [w[0] for w in fs.writes])

    def test_resume_twice_writes_nothing_the_second_time(self):
        fs = FakeSysfs(self.root)
        sleep, clock = self._clock()
        s = UsbSuspend(fs.DEV, root=self.root, ctl=fs.ctl, sleep=sleep, clock=clock)
        s.suspend()
        s.resume()
        n = len(fs.writes)
        s.resume()
        self.assertEqual(len(fs.writes), n)


# --- the runner check -----------------------------------------------------------

from station import test_runner as tr      # noqa: E402
from station.hil_tests import (            # noqa: E402
    ACK, CMD_GET_ID, CMD_IDLE_STATE, IDLE_STYLE_EDEN, POLY_CHANNEL,
)

CMD_IDLE_STYLE = tr.CMD_IDLE_STYLE
CMD_SAVE_EEPROM = tr.CMD_SAVE_EEPROM


class FakeKeyboard:
    """RAM vs EEPROM idle style; suspend flushes, RUN reset reloads."""

    def __init__(self, style=0, flush_works=True, os_value=3, os_auto=True):
        self.ram = style
        self.eeprom = style
        self.flush_works = flush_works
        self.idle_starts = 0
        self.os = [os_value, os_auto]          # RAM
        self.os_eeprom = list(self.os)
        self.flush_writes = []                  # per suspend: did a byte change?

    def send(self, data, **_kw):
        cmd = data[1]
        if cmd == CMD_IDLE_STYLE:
            if data[2] != 0xFF:
                self.ram = data[2]
            return bytes([POLY_CHANNEL, cmd, ACK, self.ram])
        if cmd == CMD_SAVE_EEPROM:
            self.eeprom = self.ram
            self.os_eeprom = list(self.os)
            return bytes([POLY_CHANNEL, cmd, ACK])
        if cmd == CMD_IDLE_STATE:
            if data[2]:
                self.idle_starts += 1
            return bytes([POLY_CHANNEL, cmd, ACK])
        if cmd == tr.CMD_SET_OS:
            if data[2] == 0xFE:
                self.os[1] = True
            elif data[2] != 0xFF:
                self.os = [data[2], False]
            return bytes([POLY_CHANNEL, cmd, ACK, self.os[0], int(self.os[1])])
        if cmd == CMD_GET_ID:
            return bytes([POLY_CHANNEL, cmd, ACK]) + b"fw 1.9.1"
        return None

    def suspend_flush(self):
        if self.flush_works:
            changed = (self.eeprom, self.os_eeprom) != (self.ram, self.os)
            self.flush_writes.append(changed)
            self.eeprom = self.ram
            self.os_eeprom = list(self.os)

    def power_cycle(self):
        self.ram = self.eeprom


class SuspendWakeEdenTest(unittest.TestCase):

    def setUp(self):
        self._saved = {n: getattr(tr, n) for n in
                       ("time", "TAP", "find_device", "UsbSuspend",
                        "_crash_record_body", "_wait_for_reboot", "grant_missing",
                        "interface_drivers")}
        self.addCleanup(lambda: [setattr(tr, n, v) for n, v in self._saved.items()])
        tr.grant_missing = lambda: None   # a provisioned rig
        tr.interface_drivers = lambda *_a: {"1-1.3:1.0": "usbhid"}
        tr.time = types.SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0)
        self.idle_line = "Transition to idle [style=eden] - eden screensaver"
        self.stall_lines = []
        self.stall_checks = 0
        def mark():
            self.stall_checks = 0    # each round starts its own console window
            return 0
        tr.TAP = types.SimpleNamespace(
            mark=mark,
            wait_for=lambda *a, **k: self.idle_line,
            find_all=lambda *a, **k: self._stall_lines_now(),
            flush=lambda: None)
        tr.find_device = lambda *_a: "1-1.3"
        self.wake_state = "back"
        tr._wait_for_reboot = lambda *_a: self.wake_state
        self.crash_clean = bytes(49)      # flags 0: no record
        self.crash_after = self.crash_clean
        self.crash_before = self.crash_clean
        self.crash_reads = 0

        def crash_body(_raw, _which):
            self.crash_reads += 1
            return self.crash_after if self.crash_reads > 2 else self.crash_before
        tr._crash_record_body = crash_body

    def _stall_lines_now(self):
        """``stall_lines`` appear only after ``stall_after`` console checks, the
        way the second report copy arrives seconds after the wake."""
        self.stall_checks += 1
        if self.stall_checks > getattr(self, "stall_after", 0):
            return list(self.stall_lines)
        return []

    def _run(self, kb, fw="1.9.1", log=None, held_awake=False):
        seen = {"suspends": 0, "resumed": 0}

        class FakeSuspend:
            def __init__(self, _dev):
                pass

            def suspend(self):
                seen["suspends"] += 1
                if held_awake:
                    raise tr.HeldAwake("1-1.3 still reads runtime_status=active",
                                       {"1-1.3:1.3": "cdc_acm"})
                kb.suspend_flush()
                return 0.2

            def resume(self):
                seen["resumed"] += 1

        tr.UsbSuspend = FakeSuspend
        runner = tr.TestRunner(log=log or (lambda _m: None))
        runner._raw = kb
        runner._flash = types.SimpleNamespace(reset=lambda *_a: kb.power_cycle())
        runner.wait_for_master_ready = lambda *a, **k: True
        runner.settle_master = lambda *a, **k: True
        runner._device_caps = lambda: {"fw": fw, "protocol": 23}
        return runner.suspend_wake_eden(), seen

    def test_a_clean_run_passes_and_restores_the_style(self):
        kb = FakeKeyboard(style=0)
        result, seen = self._run(kb)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(seen["suspends"], tr.SUSPEND_ROUNDS)
        self.assertEqual(kb.idle_starts, tr.SUSPEND_ROUNDS)
        self.assertEqual((kb.ram, kb.eeprom), (0, 0))

    def test_a_device_held_by_another_driver_skips_and_restores(self):
        # The wrapper unbinds only usbhid, so the rig cannot tell whether cdc_acm
        # or the firmware kept the device awake: SKIP, never a firmware FAIL.
        kb = FakeKeyboard(style=0)
        result, seen = self._run(kb, held_awake=True)
        self.assertEqual(result["status"], "skip", result)
        self.assertIn("cdc_acm", result["reason"])
        self.assertGreaterEqual(seen["resumed"], 1)
        self.assertEqual((kb.ram, kb.eeprom), (0, 0))

    def test_a_recorded_core1_stall_FAILS_even_when_the_device_stays_awake(self):
        self.stall_lines = ["WARNING core1 stalled: no answer for 500 ms at suspend"]
        result, seen = self._run(FakeKeyboard(style=0), held_awake=True)
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("core1 stall", result["error"])
        self.assertGreaterEqual(seen["resumed"], 1)

    def test_every_round_gives_the_suspend_flush_something_to_write(self):
        for os_value, os_auto in ((3, True), (1, False), (2, False)):
            with self.subTest(os=os_value, auto=os_auto):
                kb = FakeKeyboard(style=0, os_value=os_value, os_auto=os_auto)
                result, _seen = self._run(kb)
                self.assertEqual(result["status"], "pass", result)
                self.assertEqual(kb.flush_writes, [True] * tr.SUSPEND_ROUNDS)
                self.assertEqual((kb.os, kb.os_eeprom),
                                 ([os_value, os_auto], [os_value, os_auto]))

    def _lose_pin_replies(self, kb, reply, first=False):
        """After the first suspend (or, with ``first``, from the start), apply the
        next cmd 29 pin but answer ``reply`` to it, and count it as lost replies the
        way ``RawHID.send()`` does."""
        real, flush = kb.send, kb.suspend_flush
        kb.lost_replies = kb.stale_replies = kb.timeouts_failed = kb.handle_opens = 0
        state = {"woke": first}

        def suspend_flush():
            state["woke"] = True
            flush()
        kb.suspend_flush = suspend_flush

        def send(data, **kw):
            answer = real(data, **kw)
            if state["woke"] and data[1] == tr.CMD_SET_OS and data[2] not in (0xFE, 0xFF):
                state["woke"] = False      # the cleanup's pins answer normally
                if reply is None:
                    kb.lost_replies += 3
                    kb.timeouts_failed += 1
                return reply
            return answer
        kb.send = send

    def test_a_lost_pin_reply_after_a_wake_is_reported_as_lost_not_refused(self):
        # qmk run 48733539491: the keyboard logged "Set OS to 2" three times and
        # the rig reported a refusal. The error must say no reply came, and that
        # the keyboard took the pin.
        kb = FakeKeyboard(style=0)
        self._lose_pin_replies(kb, None)
        lines = []
        result, _seen = self._run(kb, log=lines.append)
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("after the wake of round 1 got no reply", result["error"])
        self.assertIn("lost replies 3", result["error"])
        self.assertIn("failed sends 1", result["error"])
        self.assertIn("GET_ID now: ACK", result["error"])
        self.assertIn("OS now 2 pinned, before the pin 1 pinned: the pin was applied", result["error"])
        self.assertTrue(any("reply diagnosis" in line for line in lines), lines)

    def test_a_round_1_pin_the_OS_already_held_is_not_credited(self):
        # The start state is OS 1 pinned and round 1 pins 1: an unchanged state says
        # nothing about the lost request.
        kb = FakeKeyboard(style=0, os_value=1, os_auto=False)
        self._lose_pin_replies(kb, None, first=True)
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("before the first suspend got no reply", result["error"])
        self.assertIn("does not show whether the pin was applied", result["error"])

    def test_a_pin_left_in_auto_mode_is_not_applied(self):
        # Round 1 pins 1 while the start state is OS 1 in auto: auto must clear.
        kb = FakeKeyboard(style=0, os_value=1, os_auto=True)
        real = kb.send

        def send(data, **kw):
            if data[1] == tr.CMD_SET_OS and data[2] not in (0xFE, 0xFF) and not kb.dropped:
                kb.dropped = True          # lost, and not applied
                return None
            return real(data, **kw)
        kb.dropped = False
        kb.send = send
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("OS now 1 auto, before the pin 1 auto: the pin was NOT applied",
                      result["error"])

    def test_a_NACKed_pin_is_reported_as_a_NACK(self):
        kb = FakeKeyboard(style=0)
        self._lose_pin_replies(kb, bytes([POLY_CHANNEL, tr.CMD_SET_OS, ord("!")]))
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("got NACK", result["error"])
        self.assertIn("lost replies 0", result["error"])

    def test_a_failure_after_the_park_restores_the_original_style_in_EEPROM(self):
        # Original Eden; the park writes 0; the crash read then fails before any
        # suspend. RAM reads Eden again after the cleanup's set, EEPROM must too.
        self.crash_before = None
        kb = FakeKeyboard(style=IDLE_STYLE_EDEN)
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail")
        self.assertEqual((kb.ram, kb.eeprom), (IDLE_STYLE_EDEN, IDLE_STYLE_EDEN))

    def test_a_failing_OS_restore_still_restores_the_idle_style(self):
        kb = FakeKeyboard(style=0)
        real = kb.send
        state = {"rounds_done": False}

        def send(data, **kw):
            # Refuse cmd 29 only in the cleanup (after the reset reloaded RAM).
            if data[1] == tr.CMD_SET_OS and state["rounds_done"] and data[2] != 0xFF:
                raise RuntimeError("interface gone")
            return real(data, **kw)
        kb.send = send
        orig_cycle = kb.power_cycle

        def cycle():
            state["rounds_done"] = True
            orig_cycle()
        kb.power_cycle = cycle
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual((kb.ram, kb.eeprom), (0, 0))

    def test_a_refused_OS_restore_is_logged_as_FAILED(self):
        kb = FakeKeyboard(style=0)
        real = kb.send
        state = {"after_reset": False}

        def send(data, **kw):
            if data[1] == tr.CMD_SET_OS and state["after_reset"] and data[2] != 0xFF:
                return bytes([POLY_CHANNEL, data[1], ord("!")])
            return real(data, **kw)
        kb.send = send
        orig_cycle = kb.power_cycle

        def cycle():
            state["after_reset"] = True
            orig_cycle()
        kb.power_cycle = cycle
        logs = []
        result, _seen = self._run(kb, log=logs.append)
        self.assertEqual(result["status"], "pass", result)
        self.assertTrue(any("restore OS setting" in m and "FAILED" in m for m in logs),
                        logs)

    def test_a_flush_that_never_runs_FAILS(self):
        kb = FakeKeyboard(style=0, flush_works=False)
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail")
        self.assertIn("suspend flush", result["error"])

    def test_original_eden_is_parked_first_so_the_read_back_still_means_something(self):
        kb = FakeKeyboard(style=IDLE_STYLE_EDEN, flush_works=False)
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail", "Eden already in EEPROM hid the "
                         "missing flush")
        kb = FakeKeyboard(style=IDLE_STYLE_EDEN)
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual((kb.ram, kb.eeprom), (IDLE_STYLE_EDEN, IDLE_STYLE_EDEN))

    def test_eden_left_in_eeprom_by_an_earlier_session_cannot_fake_a_pass(self):
        # RAM says pulse, EEPROM still says Eden, and the suspend flush is broken.
        kb = FakeKeyboard(style=0, flush_works=False)
        kb.eeprom = IDLE_STYLE_EDEN
        result, _seen = self._run(kb)
        self.assertEqual(result["status"], "fail", "a stale Eden in EEPROM hid the "
                         "missing flush")

    def test_a_reset_while_suspended_FAILS(self):
        self.wake_state = "fresh"
        result, seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertIn("reset while suspended", result["error"])
        self.assertGreaterEqual(seen["resumed"], 1)

    def test_a_core1_stall_line_FAILS(self):
        self.stall_lines = ["WARNING core1 stalled: no answer for 500 ms at suspend"]
        result, _seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertIn("core1 stall", result["error"])

    def test_a_stall_line_that_arrives_late_still_FAILS(self):
        # The first report copy is lost to the console reattaching; the second
        # comes on a later host report, about 10 s on.
        self.stall_lines = ["WARNING core1 stalled: no answer for 500 ms at suspend"]
        self.stall_after = 8
        result, _seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertIn("core1 stall", result["error"])

    def test_unreadable_crash_records_FAIL_rather_than_pass(self):
        self.crash_before = None
        result, _seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.crash_before, self.crash_reads = self.crash_clean, 0
        self.crash_after = None
        result, _seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertIn("unreadable", result["error"])

    def test_a_new_crash_record_FAILS(self):
        self.crash_after = bytes([1]) + bytes(48)
        result, _seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertIn("NEW crash record", result["error"])

    def test_eden_that_never_engages_FAILS_rather_than_suspending_idle(self):
        self.idle_line = None
        result, seen = self._run(FakeKeyboard())
        self.assertEqual(result["status"], "fail")
        self.assertEqual(seen["suspends"], 0)

    def test_firmware_before_the_fix_SKIPS(self):
        result, seen = self._run(FakeKeyboard(), fw="1.9.0")
        self.assertEqual(result["status"], "skip")
        self.assertEqual(seen["suspends"], 0)

    def test_a_rig_without_the_grant_SKIPS_before_touching_anything(self):
        # 2026-10-14: the grant had never been installed, the check FAILED on
        # every apply run, and the release gate refused firmware 1.9.2.
        tr.grant_missing = lambda: "no passwordless sudo grant for x"
        lines = []
        result, seen = self._run(FakeKeyboard(), log=lines.append)
        self.assertEqual(result["status"], "skip")
        self.assertIn("setup.sh --units-only", result["reason"])
        self.assertEqual(seen["suspends"], 0)
        self.assertTrue(any(line.startswith("[test] SKIP:") for line in lines))


class GrantMissingTest(unittest.TestCase):

    def setUp(self):
        fd, self.ctl = tempfile.mkstemp()
        os.close(fd)
        self.addCleanup(os.unlink, self.ctl)
        self.calls = []

    def _sudo(self, returncode, stderr):
        """A fake subprocess.run that answers the way real sudo does: a result
        with a return code, never an exception (the probe passes no check=)."""
        def run(argv, **kw):
            self.calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, returncode, None, stderr)
        return run

    def test_a_passwordless_grant_runs_the_wrapper_bare_and_is_not_missing(self):
        usage = (b"usage: polykybd-usb-suspend {unbind|bind} <dev:cfg.intf> | "
                 b"control <dev> {on|auto} | delay <dev> <ms>\n")
        self.assertIsNone(usb_suspend.grant_missing(self.ctl, run=self._sudo(2, usage)))
        (argv, kw), = self.calls
        self.assertEqual(argv, ["sudo", "-k", "-n", self.ctl])   # no operation: writes nothing
        self.assertIn("timeout", kw)

    def test_a_password_required_rule_is_missing(self):
        # %sudo ALL=(ALL:ALL) ALL allows the command but wants a password:
        # `sudo -l` would have called this granted (Greptile, ctnd#116).
        reason = usb_suspend.grant_missing(
            self.ctl, run=self._sudo(1, b"sudo: a password is required\n"))
        self.assertIn("no passwordless sudo grant", reason)
        self.assertIn("a password is required", reason)

    def test_exit_2_without_the_usage_line_is_missing(self):
        # Exit 2 alone could be anything; only the wrapper's own line counts.
        self.assertIsNotNone(usb_suspend.grant_missing(
            self.ctl, run=self._sudo(2, b"sudo: something else\n")))

    def test_a_hung_probe_is_missing_rather_than_hanging_the_run(self):
        def hangs(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        self.assertIn("did not answer", usb_suspend.grant_missing(self.ctl, run=hangs))

    def test_no_sudo_binary_is_missing(self):
        def no_sudo(argv, **_kw):
            raise FileNotFoundError("sudo")
        self.assertIsNotNone(usb_suspend.grant_missing(self.ctl, run=no_sudo))

    def test_an_uninstalled_wrapper_is_missing_and_sudo_is_not_asked(self):
        reason = usb_suspend.grant_missing(self.ctl + ".absent", run=self._sudo(2, b""))
        self.assertIn("is not installed", reason)
        self.assertEqual(self.calls, [])

    def test_the_real_wrapper_answers_a_bare_call_with_the_usage_line_and_exit_2(self):
        # The probe's success signal, taken from the script itself rather than
        # restated. Run as the test user: a bare call exits before any write.
        script = os.path.join(os.path.dirname(__file__), "..", "scripts",
                              "usb-suspend-ctl.sh")
        res = subprocess.run(["bash", script], capture_output=True, timeout=10)
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"usage: polykybd-usb-suspend", res.stderr)


class SuspendWiringTest(unittest.TestCase):
    """flash_and_test runs the check only on an extended run, with the console
    LIVE at the call (it asserts on a console line)."""

    def _flash_and_test(self, extended=True, console_ok=True):
        seen = {"called": False, "console_live": None}

        class FakeConsole:
            live = False

            def start(self, _cb):
                if not console_ok:
                    raise RuntimeError("no console")
                FakeConsole.live = True

            def stop(self):
                FakeConsole.live = False

        runner = tr.TestRunner(log=lambda _m: None)
        runner._console = FakeConsole()
        runner._flash = types.SimpleNamespace(flash=lambda *a, **k: None,
                                              cleanup=lambda: None)
        runner.wait_for_master_ready = lambda *a, **k: True
        runner.settle_master = lambda *a, **k: True
        runner._reset_keymap = lambda: None
        runner._turn_off_displays = lambda: None
        runner.reboot_persistence = lambda: {"name": "rp", "status": "pass"}

        def fake_check():
            seen["called"] = True
            seen["console_live"] = FakeConsole.live
            return {"name": tr.SUSPEND_TEST_NAME, "status": "pass"}
        runner.suspend_wake_eden = fake_check
        saved = tr.time, tr.TAP
        tr.time = types.SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: 0.0)
        tr.TAP = types.SimpleNamespace(flush=lambda: None)
        try:
            out = runner.flash_and_test("left.uf2", "right.uf2",
                                        tests=[{"name": "noop", "fn": lambda r, l: True}],
                                        extended=extended)
        finally:
            tr.time, tr.TAP = saved
        names = {r["name"]: r["status"] for r in out["results"]}
        return seen, names

    def test_extended_run_calls_it_with_the_console_live(self):
        seen, names = self._flash_and_test()
        self.assertTrue(seen["called"])
        self.assertTrue(seen["console_live"])
        self.assertEqual(names[tr.SUSPEND_TEST_NAME], "pass")

    def test_default_run_records_a_skip(self):
        seen, names = self._flash_and_test(extended=False)
        self.assertFalse(seen["called"])
        self.assertEqual(names[tr.SUSPEND_TEST_NAME], "skip")
        # The reboot cue check reboots the board, so it is extended only too.
        self.assertEqual(names[tr.cue_checks.RESET_TEST_NAME], "skip")

    def test_no_console_records_a_skip(self):
        seen, names = self._flash_and_test(console_ok=False)
        self.assertFalse(seen["called"])
        self.assertEqual(names[tr.SUSPEND_TEST_NAME], "skip")


class VerdictTest(unittest.TestCase):

    def test_states(self):
        from station.hil_tests import suspend_round_verdict as v
        self.assertIsNone(v("back", []))
        self.assertIsNone(v("not-rebooted", []))
        self.assertIn("reset while suspended", v("fresh", []))
        self.assertIn("did not answer", v("no-reply", []))
        self.assertIn("core1 stall", v("back", ["x"]))


# --- the root wrapper (scripts/usb-suspend-ctl.sh) -------------------------------

import shutil      # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

CTL = Path(__file__).resolve().parent.parent / "scripts" / "usb-suspend-ctl.sh"


@unittest.skipUnless(os.geteuid() != 0 or shutil.which("setpriv"),
                     "as root the wrapper ignores the fake tree; needs setpriv to drop it")
class UsbSuspendCtlTest(unittest.TestCase):
    """The wrapper's value is what it REFUSES, so the refusals are pinned here.

    It honours POLYKYBD_SYSFS_USB only when not root, so as root (this container)
    the script runs under setpriv as nobody."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fs = FakeSysfs(self._tmp.name)
        # usb-storage exists too, so only the wrapper's driver list can refuse it.
        for drv in ("usbhid", "cdc_acm", "snd-usb-audio", "usb-storage"):
            os.makedirs(os.path.join(self._tmp.name, "drivers", drv), exist_ok=True)
            for f in ("bind", "unbind"):
                FakeSysfs._put(os.path.join(self._tmp.name, "drivers", drv, f), "")
        # A second HID device that is not the keyboard.
        d = os.path.join(self._tmp.name, "devices", "1-1.4")
        os.makedirs(os.path.join(d, "power"))
        FakeSysfs._put(os.path.join(d, "idVendor"), "046d\n")
        FakeSysfs._put(os.path.join(d, "idProduct"), "c52b\n")
        FakeSysfs._put(os.path.join(d, "power", "control"), "on\n")
        os.chmod(self._tmp.name, 0o777)
        for dirpath, dirs, files in os.walk(self._tmp.name):
            for n in dirs + files:
                p = os.path.join(dirpath, n)
                if not os.path.islink(p):
                    os.chmod(p, 0o777)

    def run_ctl(self, *args):
        cmd = ["bash", str(CTL), *args]
        if os.geteuid() == 0:
            cmd = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"] + cmd
        env = {**os.environ, "POLYKYBD_SYSFS_USB": self._tmp.name}
        return subprocess.run(cmd, env=env, capture_output=True, text=True)

    def read(self, *parts):
        with open(os.path.join(self._tmp.name, *parts), encoding="ascii") as f:
            return f.read()

    def test_the_four_operations_write_their_file(self):
        dev = self.fs.DEV
        for args, path, want in (
                (("unbind", f"{dev}:1.0"), ("drivers", "usbhid", "unbind"), f"{dev}:1.0"),
                (("bind", f"{dev}:1.2"), ("drivers", "usbhid", "bind"), f"{dev}:1.2"),
                (("unbind", f"{dev}:1.0", "usbhid"), ("drivers", "usbhid", "unbind"),
                 f"{dev}:1.0"),
                (("unbind", f"{dev}:1.1", "cdc_acm"), ("drivers", "cdc_acm", "unbind"),
                 f"{dev}:1.1"),
                (("bind", f"{dev}:1.1", "cdc_acm"), ("drivers", "cdc_acm", "bind"),
                 f"{dev}:1.1"),
                (("unbind", f"{dev}:1.2", "snd-usb-audio"),
                 ("drivers", "snd-usb-audio", "unbind"), f"{dev}:1.2"),
                (("bind", f"{dev}:1.2", "snd-usb-audio"),
                 ("drivers", "snd-usb-audio", "bind"), f"{dev}:1.2"),
                (("control", dev, "auto"), ("devices", dev, "power", "control"), "auto"),
                (("delay", dev, "0"), ("devices", dev, "power", "autosuspend_delay_ms"), "0")):
            with self.subTest(args=args):
                r = self.run_ctl(*args)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.read(*path), want)

    def test_refusals(self):
        dev = self.fs.DEV
        for args in (
                (),
                ("unbind",),
                ("unbind", "1-1.4:1.0"),                 # another vendor's device
                ("control", "1-1.4", "auto"),
                ("unbind", f"{dev}:1.0", "extra"),       # not a driver of the PolyKybd
                ("unbind", f"{dev}:1.0", "usb-storage"),
                ("unbind", f"{dev}:1.0", "../usbhid"),
                ("unbind", f"{dev}:1.0", "usbhid/../../x"),
                ("unbind", f"{dev}:1.0", "cdc_acm", "extra"),
                ("unbind", "1-1.4:1.0", "cdc_acm"),      # another vendor's device
                ("unbind", "../../../etc/passwd"),
                ("control", f"{dev}/../1-1.4", "auto"),
                ("control", dev, "suspend"),
                ("delay", dev, "0; rm -rf /"),
                ("delay", dev, "99999999"),
                ("tee", "/etc/sudoers", "x"),
                ("control", "9-9", "on")):              # no such device
            with self.subTest(args=args):
                r = self.run_ctl(*args)
                self.assertNotEqual(r.returncode, 0, f"accepted {args}")
        self.assertEqual(self.read("devices", "1-1.4", "power", "control"), "on\n")
        self.assertEqual(self.read("drivers", "usb-storage", "unbind"), "")


class CommitConsoleTest(unittest.TestCase):
    """The runner's console window around the firmware-staging COMMIT."""

    def _runner(self):
        runner = tr.TestRunner.__new__(tr.TestRunner)   # no hardware set-up
        runner.lines = []
        runner.log = runner.lines.append
        calls = []
        runner._console = types.SimpleNamespace(
            stop=lambda: calls.append("stop"),
            start=lambda cb: calls.append("start"))
        return runner, calls

    def test_no_console_means_no_hooks(self):
        runner, _calls = self._runner()
        self.assertEqual(runner._commit_console(False), {})

    def test_the_hooks_reopen_then_stop_the_console(self):
        runner, calls = self._runner()
        flushed = []
        saved = tr.TAP
        tr.TAP = types.SimpleNamespace(flush=lambda: flushed.append(True))
        self.addCleanup(setattr, tr, "TAP", saved)
        hooks = runner._commit_console(True)
        hooks["before_commit"]()
        self.assertEqual(calls, ["stop", "start"])     # _reattach_console: stop, start
        self.assertTrue(any("console open for the signature and COMMIT" in line
                            for line in runner.lines), runner.lines)
        hooks["after_commit"]()
        self.assertEqual(calls[-1], "stop")
        self.assertEqual(flushed, [True])


if __name__ == "__main__":
    unittest.main()

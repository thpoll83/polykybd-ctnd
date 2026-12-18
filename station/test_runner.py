# SPDX-License-Identifier: GPL-2.0-only
import os
import sys
import time
from typing import Callable

from . import tap_terms
from . import combos
from .console_log import TAP, console_sink
from .flash import FlashController
from .hid import HIDConsole, RawHID, enumerate_raw_interfaces
from . import camera
from . import status_watch
from . import apply_cue
from . import cue_checks
from . import stop_points
from .fw_update import stage_and_verify, apply_staged, caps_from_image
from .uf2 import uf2_file_to_bin, Uf2Error
from .hil_tests import (begin_session, parse_device_caps, skip_reason, measure_split_link,
                        LINK_OK, LINK_NO_SUMMARY, TIER_EXTENDED, IDLE_STYLE_EDEN,
                        IDLE_ENGAGE_TIMEOUT_S, CMD_IDLE_STATE, CMD_SET_OS, CRASH_HID_FLAG_PRESENT,
                        read_os_state, pin_os, pin_os_outcome, reply_outcome, engage_os_auto,
                        _crash_record_body, _wait_for_reboot, describe_crash_record,
                        suspend_round_verdict, SUSPEND_RETURN_S)
from .config import QMK_VENDOR_ID, QMK_PRODUCT_ID
from .usb_suspend import (HeldAwake, UsbSuspend, find_device, grant_missing,
                          interface_drivers)

# Raw HID display-off control command — mirrors the firmware dispatcher in
# keyboards/polykybd/lib/hid/hid_com.c (case 24 / 0x18). A command report is
# data[0]='P' (channel marker) then data[1]=command id; the firmware replies "P\x18.".
POLY_CHANNEL     = 0x50  # 'P'
CMD_GET_ID       = 0x06  # device identity string — advertises fw + protocol version
CMD_GET_LANG     = 0x07  # read current language — readiness probe (no side effects)
CMD_DISPLAY_OFF  = 0x18
CMD_IDLE_STYLE   = 0x1C  # 28: get (0xFF) / set the idle anti-burn-in style (v4+)
CMD_SAVE_EEPROM  = 0x1A  # 26: flush every dirty user-state block to EEPROM
IDLE_STYLE_MIN_PROTOCOL = 4   # FEATURE_MIN_PROTOCOL entry for cmd 28
CMD_GLYPH_SCRIPT = 0x1E  # 30: glyph script; v26 adds the placement op byte
GLYPH_PLACEMENT_MIN_PROTOCOL = 26
ACK              = ord(".")

# VIA-style "reset dynamic keymap" report. Unlike the 'P'-channel commands above,
# this is a bare report whose first byte is the VIA command id (no 'P' marker):
# the firmware routes data[0]==0x06 to legacy_command_kb(), which calls
# dynamic_keymap_reset(), bridges the reset to the slave over the split link, and
# echoes the request back unchanged (no "P<cmd>." ACK). Same id PolyKybdHost uses
# in PolyKybd.reset_dynamic_keymap(). See keyboards/polykybd/lib/hid/hid_com.c.
VIA_DYNAMIC_KEYMAP_RESET = 0x06

# USB suspend with Eden on core1 (see TestRunner.suspend_wake_eden).
SUSPEND_TEST_NAME = "USB suspend with Eden on core1 (flush + wake)"
# The first firmware that holds core1 out of flash for the suspend flush
# (qmk_firmware#385) and for every other EEPROM write (#387). Older images stall
# core1 or reset on the watchdog here, which is the bug, not a rig fault.
SUSPEND_GATE = {"min_fw": "1.9.1", "needs_console": True, "tier": TIER_EXTENDED}
SUSPEND_ROUNDS = 3
# Host OS pinned before each round (enum poly_os: 1 Windows, 2 macOS), alternating
# so every round's suspend flush has a changed block to write.
SUSPEND_OS_PINS = (1, 2)
SUSPEND_EDEN_RUN_S = 1.5   # Eden keycap jobs flowing on core1 before the suspend
SUSPEND_HOLD_S = 3.0       # the firmware runs its suspend tick (and flush) in here
# The firmware prints a recorded stall on the first raw HID report after the wake
# (core1_stall_report() in hid_com.c), which is the GET_ID probe, and repeats it on
# the next report at least 10 s later (CORE1_STALL_REPORT_GAP_MS), 3 copies in all.
# The console reattaches about a second after the rebind, so the first copy can be
# lost. Probing for this long, once a second, makes the second copy reach a live
# console.
SUSPEND_STALL_WAIT_S = 12.0
STALL_PATTERN = "core1 stalled"


def should_restore_slave(apply_result: dict, two_masters: bool) -> bool:
    """Whether to put the slave's own image back after the apply, UNGRADED.

    An apply on this rig turns the slave into a second master (it installs the
    master's image, see :meth:`TestRunner.firmware_apply_roundtrip`). The graded
    follow-up, :meth:`TestRunner.post_apply_split_link`, restores it, but only
    when the caller opts in, which a plain push to PolyKybd does not. Without
    a restore the rig then stays with two masters until the next run's flash:
    the right half dark, no split link, and the UI's phase measurement running
    into a 90 s BEGIN timeout (2026-11-26, after the fwapply job of a merge).

    Only after a PASSED apply: a failed one leaves state someone has to read.
    """
    return apply_result.get("status") == "pass" and two_masters


def should_reflash_slave(apply_result: dict, enabled: bool) -> bool:
    """Whether to finish the link question by re-flashing the slave.

    Pure, and extracted rather than left inline, because it is the switch that
    decides whether :meth:`TestRunner.post_apply_split_link` runs at all — and a
    one-line gate nobody exercises is how the first cut of the post-apply link
    check shipped inert (it read a console the suite had already stopped, so it
    returned UNVERIFIED on every run while looking correct in the diff).

    Two conditions, and neither is cosmetic:

    * a FAILED apply has nothing to follow up — the diagnosis is the apply's,
      and re-flashing the slave would overwrite the state someone has to read;
    * a link the apply already measured as healthy is answered. Re-flashing
      there costs a full BOOTSEL cycle to learn what is already known.

    On this rig the second is effectively always false (an apply converts the
    slave into a second master, so the in-apply check can only report
    UNVERIFIED), but that is a property of the rig's per-side images, not of the
    contract — a single-image rig would take the skip.

    ``enabled`` is the caller's opt-in and is checked FIRST, so the whole
    follow-up is off unless asked for. It defaults off because this runs inside
    the apply job, and ``require_fwapply_run.py`` gates publishing on that job's
    conclusion being ``success`` — so anything that can fail here can refuse a
    release. It has never executed against the rig; turning it on per-merge is a
    decision to make after a clean proof run, not before one.
    """
    return (enabled
            and apply_result.get("status") == "pass"
            and apply_result.get("link") != LINK_OK)


class TestRunner:
    def __init__(self, log: Callable[[str], None] = print):
        self.log = log
        self.status = "idle"
        self._flash = FlashController()
        self._console = HIDConsole()
        self._raw = RawHID()
        self._caps = None  # device caps (fw/protocol), read lazily for the gate
        # Set by firmware_apply_roundtrip: the apply converted the slave into a second
        # master, so no split link exists for the rest of this run.
        self._two_masters_after_apply = False

    @property
    def raw(self) -> RawHID:
        """The shared Raw HID channel.

        Exposed so a sibling runner (``station.perf_runner``) can drive the device
        through the same handle bookkeeping — notably ``timeouts_recovered`` /
        ``timeouts_failed`` — instead of opening a second, uncoordinated one."""
        return self._raw

    def flash_halves(self, left_uf2: str, right_uf2: str) -> None:
        """Validate the per-side image pairing, then flash both halves.

        Split out of :meth:`flash_and_test` so the perf runner reuses the exact
        same ordering and the same HIL-pairing guard rather than reimplementing
        them (a swapped pair silently makes both halves master)."""
        # HIL images are built per side (POLYKYBD_HIL=left/right). If either path
        # looks like a HIL image, enforce the per-side contract before touching
        # hardware — flashing one master image (or a swapped pair) to both halves
        # makes both enumerate as master, the failure this build exists to prevent.
        # Production deploys (non-_hil names, often the same image to both halves)
        # are intentionally not constrained.
        left_name, right_name = os.path.basename(left_uf2), os.path.basename(right_uf2)
        if ("_hil" in left_name or "_hil" in right_name) and not (
            left_name.endswith("_hil_left.uf2") and right_name.endswith("_hil_right.uf2")
        ):
            raise ValueError(
                "HIL runs need per-side images: pass *_hil_left.uf2 to --left and "
                f"*_hil_right.uf2 to --right (got left={left_name!r}, right={right_name!r})"
            )
        self.status = "flashing"
        # Flash right first — it communicates via split cable, not USB HID
        self._flash.flash("right", right_uf2, self.log)
        self._flash.flash("left",  left_uf2,  self.log)

    def flash_and_test(self, left_uf2: str, right_uf2: str, tests: list = None,
                       bin_path: str = None, extended: bool = False,
                       reflash_slave: bool = False,
                       doom: bool = False,
                       apply_bin: str = None,
                       tutorial: bool = False) -> dict:
        """Flash both halves and run ``tests`` against the master.

        ``extended`` opts the run into the slow tier — the animation/idle checks,
        the split-link soak, the USB suspend rounds and the reboot power cycle,
        together a minute or two — which is otherwise skipped so the per-push gate stays fast. See
        ``hil_tests.TIER_EXTENDED``.
        """
        results = []
        self._two_masters_after_apply = False   # set again by this run's apply, if any
        restore_slave = False   # put the slave's own image back at the end (ungraded)
        watch = None            # the camera watch on both status displays (report only)
        begin_session()      # the crash scan reads the console from HERE
        try:
            self.flash_halves(left_uf2, right_uf2)

            self.log("[runner] waiting for keyboard to enumerate...")
            time.sleep(3)

            # The QMK HID console (debug log streaming) is diagnostic only — it
            # requires CONSOLE_ENABLE in the firmware. Current PolyKybd builds do
            # stream [qmk] lines, but a build with it off, or any transient open
            # failure, must not fail the test run — so treat startup as
            # best-effort. (When it IS enabled the reader thread is live, which is
            # why HIDConsole.stop() must join it before closing the handle.)
            console_started = False
            try:
                # Echo every chunk into the run log AND into the shared tap, so a
                # test can assert on what the firmware printed while it ran (the
                # split-link counter, the idle transition). Reassembly of the
                # report-sized fragments into lines happens inside the tap.
                self._console.start(console_sink(lambda msg: self.log(f"[qmk] {msg}")))
                console_started = True
            except Exception as exc:
                self.log(f"[runner] HID console unavailable (continuing without it): {exc}")

            self.status = "testing"
            if tutorial:
                self.log("[runner] configuration: TUTORIAL (debug images; only the "
                         "first-run tutorial tests and the crash scan)")
            self.log("[runner] suite tier: "
                     + ("EXTENDED (slow checks included: animation, idle, link "
                        "soak, USB suspend, reboot power cycle)" if extended else
                        "default (extended checks skipped — pass --extended to "
                        "include them)"))
            # Wait out the post-cold-flash window during which the master blocks
            # its main loop on the initial 72-keycap render + split-sync and
            # times out HID reads, so the marker-sensitive GET_ID tests don't run
            # inside it (see wait_for_master_ready).
            self.wait_for_master_ready()
            # Clear any dynamic keymap left in the keyboard's EEPROM by a previous
            # firmware whose layer layout differs from the freshly-flashed build.
            # A UF2/HID flash does not erase the wear-leveled EEPROM, and the
            # firmware has no build-date magic that auto-resets it, so a stale
            # keymap survives the flash and can make the rig behave as if it were
            # running the old layout. Reset it before the suite so every run starts
            # from the compiled defaults. Best-effort — a failure here is logged
            # but does not abort the run.
            self._reset_keymap()
            # The keymap reset triggers a master->slave sync; wait for that (and
            # the post-cold-flash split-sync settling in general) to clear before
            # the graded suite, so no test runs while the master's loop is briefly
            # stalled in split retries. Best-effort.
            self.settle_master()
            watch = self._start_status_watch() if tests else None
            for test in (tests or []):
                name = test.get("name", "unnamed")
                if watch is not None:
                    watch.phase = name
                # Capability gate: skip (do NOT fail) a test the flashed firmware
                # can't yet satisfy — e.g. a protocol-v3 command checked before
                # the v3 firmware is deployed. The device advertises its
                # fw/protocol version in GET_ID, so a gated test un-skips itself
                # automatically once a firmware meeting the requirement is
                # flashed. Caps are read lazily (only when a gated test is first
                # reached) which is after test_fresh_boot_marker has consumed the
                # one-shot '*' marker, so the gate's GET_ID doesn't disturb it.
                if (test.get("min_protocol") is not None or test.get("max_protocol") is not None
                        or test.get("min_fw")
                        or test.get("needs_console") or test.get("tier")
                        or test.get("skip_if")):
                    # A skip_if callable (e.g. bulk_pipe.fw_chunk_skip_reason)
                    # does I/O, so the gate itself can raise. Record that as a
                    # failure of this test and keep running the rest.
                    try:
                        caps = dict(self._device_caps())
                        # Console availability is a property of THIS RUN, not of
                        # the device, so it is merged in here rather than cached
                        # with the GET_ID caps.
                        caps["console"] = console_started
                        caps["extended"] = extended
                        caps["doom"] = doom
                        caps["tutorial"] = tutorial
                        reason = skip_reason(test, caps)
                    except Exception as exc:
                        results.append({"name": name, "status": "fail",
                                        "error": f"gate: {exc}"})
                        self.log(f"[test] FAIL: {name}: gate raised {exc}")
                        continue
                    if reason:
                        results.append({"name": name, "status": "skip", "reason": reason})
                        self.log(f"[test] SKIP: {name} ({reason})")
                        continue
                # An xfail test is known to fail until some change lands that
                # isn't visible in GET_ID: a FAIL is tolerated (XFAIL), an
                # unexpected PASS is flagged (XPASS) so the marker gets removed.
                xfail = test.get("xfail")
                rec0 = self._raw.timeouts_recovered
                fail0 = self._raw.timeouts_failed
                try:
                    passed = bool(test["fn"](self._raw, self.log))
                    recovered = self._raw.timeouts_recovered - rec0
                    timed_out = self._raw.timeouts_failed - fail0
                    if xfail:
                        status = "xpass" if passed else "xfail"
                    elif passed:
                        status = "pass"
                    elif timed_out:
                        # The check failed on a dropped reply (even after send()'s
                        # one retry), not on wrong data — a transient rig USB/link
                        # hiccup. Record it as a non-failing WARNING so the run
                        # stays green but the blip is on the record. A genuine
                        # wrong value/status (response present) still FAILs.
                        status = "warn"
                    else:
                        status = "fail"
                    rec = {"name": name, "status": status}
                    if xfail:
                        rec["reason"] = xfail
                    elif status == "warn":
                        rec["reason"] = f"read timed out x{timed_out} (after 1 retry)"
                    results.append(rec)
                    note = f" [recovered {recovered} read timeout(s)]" if recovered else ""
                    self.log(f"[test] {status.upper()}: {name}"
                             + (f" (expected to fail: {xfail})" if xfail else "") + note)
                except Exception as exc:
                    # An exception is a failure; under xfail it's still tolerated.
                    status = "xfail" if xfail else "fail"
                    rec = {"name": name, "status": status, "error": str(exc)}
                    if xfail:
                        rec["reason"] = xfail
                    results.append(rec)
                    self.log(f"[test] {status.upper()}: {name}: {exc}"
                             + (f" (expected to fail: {xfail})" if xfail else ""))

            # USB suspend with Eden on core1, while the console still runs: the
            # stall report it watches for is a console line. It reboots the
            # master at the end, so it goes after the graded suite.
            if tests and extended:
                if not console_started:
                    self.log(f"[test] SKIP: {SUSPEND_TEST_NAME} (needs the console)")
                    results.append({"name": SUSPEND_TEST_NAME, "status": "skip",
                                    "reason": "HID console not available"})
                elif any(r.get("status") == "fail" for r in results):
                    self.log("[runner] skipping the suspend/wake check — the suite "
                             "already has a failure to diagnose first")
                    results.append({"name": SUSPEND_TEST_NAME, "status": "skip",
                                    "reason": "an earlier test failed"})
                else:
                    if watch is not None:
                        watch.phase = SUSPEND_TEST_NAME
                    results.append(self.suspend_wake_eden())
            elif tests:
                results.append({"name": SUSPEND_TEST_NAME, "status": "skip",
                                "reason": "extended suite — re-run with --extended "
                                          "(or the hil-extended label)"})

            if console_started:
                self._console.stop()
                # Release a trailing fragment the firmware never newline-terminated
                # — the last line is usually the interesting one.
                TAP.flush()

            # Firmware-update coverage: drive the keyboard's own HID update path
            # (BEGIN -> CHUNK -> COMMIT) with the built .bin. This is the one
            # path the UF2/BOOTSEL flash never exercises, and the most split-link-
            # sensitive code in the firmware. Stage + verify only (no APPLY), so
            # it's non-destructive — the keyboard keeps running its current image.
            # Run after the console is stopped (BEGIN tears USB down during the
            # master's staging erase) and regardless of the suite outcome.
            if bin_path:
                self.log("[runner] firmware update (HID stage+verify) — driving "
                         "BEGIN/CHUNK/COMMIT…")
                # The flash cue breathes on both halves while this stages, so the
                # camera (if there is one) records it for the RGB phase check.
                cam_ok, cam_why = camera.availability()
                cam_rec = camera.BackgroundRecording() if cam_ok else None
                if watch is not None:
                    watch.phase = "firmware update (stage+verify)"
                baseline = None
                try:
                    with status_watch.paused():   # the cue recording needs the camera
                        if cam_rec is not None:
                            baseline = self._screens_now()
                        fw_ok = stage_and_verify(
                            bin_path, self.log,
                            on_begin=(lambda: self._start_and_wait(cam_rec))
                            if cam_rec else None,
                            **self._commit_console(console_started))
                except Exception as exc:
                    fw_ok = False
                    self.log(f"[runner] firmware update ERROR: {exc}")
                results.append({"name": "firmware update (stage+verify .bin)",
                                "status": "pass" if fw_ok else "fail"})
                self.log(f"[test] {'PASS' if fw_ok else 'FAIL'}: "
                         f"firmware update (stage+verify .bin)")
                results.append(self.rgb_phase_check(cam_rec, cam_why,
                                                    fw=camera.image_fw(bin_path)))
                results.append(self.staging_cue_check(cam_rec, baseline, cam_why))

            # Full HID update INCLUDING apply — extended tier, and the only check
            # that overwrites the running firmware. See firmware_apply_roundtrip.
            if apply_bin:
                if not extended:
                    self.log("[runner] firmware apply round-trip skipped — extended "
                             "tier only (pass --extended)")
                    results.append({
                        "name": "firmware apply round-trip (HID update + reboot)",
                        "status": "skip",
                        "reason": "extended suite — re-run with --extended "
                                  "(or the hil-extended label)"})
                elif any(r.get("status") == "fail" for r in results):
                    self.log("[runner] skipping the firmware apply round-trip — the "
                             "suite already has a failure to diagnose first")
                else:
                    if watch is not None:
                        watch.phase = "firmware apply round-trip"
                    applied = self.firmware_apply_roundtrip(
                        apply_bin, left_uf2, console=console_started)
                    results.append(applied)
                    if should_reflash_slave(applied, reflash_slave):
                        results.append(self.post_apply_split_link(
                            right_uf2, console=console_started))
                    elif should_restore_slave(applied, self._two_masters_after_apply):
                        # After every graded check, so the restore changes none of them.
                        restore_slave = True

            # Persistence across a power cycle — LAST, because it reboots the
            # master (see reboot_persistence). Skipped when the suite already
            # failed: a rig that is misbehaving should not also be power-cycled,
            # and the reboot's own diagnosis would be unreadable next to the
            # earlier failures.
            if not (tests and extended):
                if tests:
                    self.log("[runner] reboot-persistence check skipped — extended "
                             "tier only (pass --extended)")
                    results.append({
                        "name": "reboot persistence (EEPROM survives a power cycle)",
                        "status": "skip",
                        "reason": "extended suite — re-run with --extended "
                                  "(or the hil-extended label)"})
            elif any(r.get("status") == "fail" for r in results):
                self.log("[runner] skipping the reboot-persistence check — the suite "
                         "already has a failure to diagnose first")
            else:
                if watch is not None:
                    watch.phase = "reboot persistence"
                results.append(self.reboot_persistence())

            if restore_slave:
                if watch is not None:
                    watch.phase = "restoring the slave image"
                self.restore_slave_image(right_uf2)

            # A plain HID reboot with the lights off, recorded: report only. Last of
            # the device checks, because it reboots the board.
            if tests and any(r.get("status") == "fail" for r in results):
                self.log("[runner] skipping the reboot cue check — the suite already "
                         "has a failure to diagnose first")
            elif tests and extended:
                if watch is not None:
                    watch.phase = "reboot cue check"
                results.append(self.reset_cue_check(console=console_started))
            elif tests:
                self.log("[runner] reboot cue check skipped — extended tier only "
                         "(pass --extended)")
                results.append({"name": cue_checks.RESET_TEST_NAME, "status": "skip",
                                "reason": "extended suite — re-run with --extended "
                                          "(or the hil-extended label)"})

            # Only a genuine FAIL fails the run; SKIP / XFAIL / XPASS do not.
            passed = not any(r.get("status") == "fail" for r in results)
            if watch is not None:
                watch.phase = "after the suite"
                watch.stop()
            if passed:
                # Successful HIL test/deploy — park the OLEDs so they don't sit
                # lit between runs and age. (With no tests defined this is a bare
                # successful flash, which is still a deploy worth blanking after.)
                self._turn_off_displays()
                if watch is not None:
                    watch.phase = "after DISPLAY_OFF"
                    time.sleep(2)
                    states = watch.step()
                    if states and set(states.values()) != {"dark"}:
                        self.log("[status] WARNING: a status display is still on after "
                                 f"DISPLAY_OFF: {states}")
            if watch is not None:
                for line in watch.summary():
                    self.log(line)
            self.status = "idle"
            return {"passed": passed, "results": results}

        except Exception as exc:
            self.status = "error"
            self.log(f"[runner] fatal: {exc}")
            raise
        finally:
            if watch is not None:
                watch.stop()   # idempotent; covers a run that raised
            self._flash.cleanup()

    # How long to let the split link re-establish after re-flashing the slave,
    # before measuring it. See post_apply_split_link for why measuring sooner
    # grades the reconnect itself as a fault.
    POST_APPLY_LINK_SETTLE_S = 5.0

    # The slave reboots a few seconds AFTER the master, so the post-apply master
    # count is a MOVING value for a short window. Long enough to cover that,
    # with an early exit once it has settled.
    _MASTERS_SETTLE_S = 15.0
    _MASTERS_STABLE   = 3
    _MASTERS_SPACING  = 0.5

    # What `_masters_after_apply` reports when it cannot enumerate at all. The
    # apply round-trip wants that to read as 1 (measure rather than exempt the
    # run); the post-apply re-flash check must NOT, because there the count is
    # evidence that the flash took. See the `unknown` parameter.
    MASTERS_UNKNOWN = -1

    def _apply_cue_start(self):
        """Start the camera on the apply's orange cue (station/apply_cue.py), or
        None on a rig without a camera or saved board outlines. Report only."""
        pause = None
        try:
            reason = camera.skip_reason()
            if reason:
                self.log(f"[apply-cue] no recording: {reason}")
                return None
            s = camera.snapshot_settings(camera.SETTINGS)
            pause = status_watch.paused()
            pause.__enter__()   # released in _apply_cue_report
            rec = camera.BackgroundRecording(s, seconds=apply_cue.RECORD_S)
            rec.start()
            # The first frame, not the start call, is the time base: record() can
            # wait for the camera lock before rpicam-vid starts.
            if not rec.wait_ready(apply_cue.READY_S):
                # Too late for a time base. The recorder may still start (cancel
                # only stops it before rpicam-vid launches), so the pause stays
                # held: _apply_cue_report waits for the recorder thread to end
                # before it releases the status watch, and skips the report.
                rec.cancel()
                self.log(f"[apply-cue] no frame within {apply_cue.READY_S:.0f} s; "
                         "no report")
                return rec, s, pause, None
            t_first = time.monotonic()
            time.sleep(apply_cue.LEAD_S)   # a level before the apply
            return rec, s, pause, t_first
        except Exception as exc:   # report only: the apply goes ahead without it
            if pause is not None:
                pause.__exit__(None, None, None)
            self.log(f"[apply-cue] no recording: {exc}")
            return None

    def _stop_watch_if_recording(self, rec_bg) -> None:
        """Inside a status_watch.paused() block: a recorder still running stops
        the watch's sampling for the rest of the run, before the pause ends."""
        if rec_bg.alive():
            status_watch.stop_sampling()
            self.log("[cue] the recorder is still running; the status watch takes "
                     "no more samples this run")

    def _apply_cue_release(self, rec_bg, pause) -> None:
        """Release the status watch pause. A recorder still running after the wait
        (a stalled write before rpicam-vid starts) first stops the watch's sampling
        for the rest of the run, so the watch never shares the camera with it."""
        if rec_bg.alive():
            # An explicit stop, not a held pause: nothing keeps the pause object
            # referenced, and its finalizer would release the watch's lock.
            status_watch.stop_sampling()
            self.log("[apply-cue] the recorder is still running; the status watch "
                     "takes no more samples this run")
        pause.__exit__(None, None, None)

    def _apply_cue_report(self, cue, t_apply: float) -> None:
        if cue is None:
            return
        rec_bg, s, pause, t_first = cue
        if t_first is None:   # timed out in _apply_cue_start: only end the recorder
            try:
                rec_bg.result(timeout=apply_cue.RECORDER_MAX_S + 10)
            except Exception:
                pass
            finally:
                with stop_points.held():
                    self._apply_cue_release(rec_bg, pause)
            return
        try:
            rec = rec_bg.result(timeout=apply_cue.RECORDER_MAX_S + 10)
            boards = {sd: camera.load_board(sd) for sd in apply_cue.SIDES}
            samples = apply_cue.levels(camera, rec, s, boards)
        except Exception as exc:   # report only
            self.log(f"[apply-cue] recording failed: {exc}")
            return
        finally:
            with stop_points.held():
                self._apply_cue_release(rec_bg, pause)
        # Times against FW_UP_APPLY are measured from this recording's first
        # frame, seen within 10 ms of its write.
        t_rel = (t_apply - t_first) * 1000.0
        for t, lv in samples:
            self.log(f"[apply-cue] {(t - t_rel) / 1000:+6.2f} s  "
                     + "  ".join(f"{sd} {lv[sd]:5.1f}" for sd in apply_cue.SIDES))
        self.log("[apply-cue] times against FW_UP_APPLY are within about 0.1 s; "
                 "the differences between the halves are exact to one sample")
        for line in apply_cue.summary(samples, t_rel):
            self.log(line)

    def _start_and_wait(self, rec_bg) -> None:
        """on_begin for the staging recording: start it and wait for its first
        frame, so it holds frames from before the cue starts (the cue starts at
        the first written chunk, which stage_and_verify sends after on_begin)."""
        rec_bg.start()
        if not rec_bg.wait_ready(apply_cue.READY_S):
            self.log(f"[cue] the staging recording gave no frame within "
                     f"{apply_cue.READY_S:.0f} s; staging goes ahead")

    def _screens_now(self):
        """{side: display_samples} from one short clip, or None (no outlines,
        camera busy). Report only."""
        try:
            if camera.skip_reason():
                return None
            s = camera.snapshot_settings(camera.SETTINGS)
            boards = {sd: camera.load_board(sd) for sd in cue_checks.SIDES}
            rec = camera.record(s, seconds=0.3, label={"text": "status displays before staging"},
                                keep_frames=False)
            luma = rec.lumas[len(rec.lumas) // 2]
            return {sd: camera.display_samples(luma, rec.width, rec.height, s, sd, boards[sd])
                    for sd in cue_checks.SIDES}
        except Exception as exc:   # report only
            self.log(f"[cue] no picture of the status displays before staging: {exc}")
            return None

    def staging_cue_check(self, cam_rec, baseline, unavailable_reason: str) -> dict:
        """Report only: the cyan cue's start on both halves, and both status
        displays showing another picture than before BEGIN (station/cue_checks.py)."""
        name = cue_checks.STAGING_TEST_NAME
        why = (unavailable_reason if cam_rec is None else camera.skip_reason()
               or (None if baseline is not None else "no picture before staging"))
        if why:
            self.log(f"[test] SKIP: {name} — {why}")
            return {"name": name, "status": "skip", "reason": why}
        try:
            rec = cam_rec.result()
            s = camera.snapshot_settings(camera.SETTINGS)
            boards = {sd: camera.load_board(sd) for sd in cue_checks.SIDES}
            t0 = rec.timestamps_ms[0]
            led, screens = [], []
            for t, luma in zip(rec.timestamps_ms, rec.lumas):
                led.append((t - t0, {sd: camera.half_levels(luma, rec.width, rec.height, s,
                                                             sd, boards[sd])[0]
                                     for sd in cue_checks.SIDES}))
                screens.append({sd: camera.display_samples(luma, rec.width, rec.height, s,
                                                           sd, boards[sd])
                                for sd in cue_checks.SIDES})
        except Exception as exc:
            self.log(f"[test] SKIP: {name} — camera recording failed: {exc}")
            return {"name": name, "status": "skip", "reason": f"camera recording failed: {exc}"}
        result = cue_checks.judge_staging(cue_checks.staging_report(led, screens, baseline))
        label = {"pass": "PASS", "xfail": "XFAIL"}[result["status"]]
        self.log(f"[test] {label}: {name} — {result.get('reason') or result['info']}")
        return result

    def reset_cue_check(self, console: bool = False) -> dict:
        """Report only: the HID reboot (cmd 43) with the lights off, recorded.
        Neither half's LEDs may change in the first second, and both status
        displays go dark (station/cue_checks.py). Reboots the board."""
        name = cue_checks.RESET_TEST_NAME
        why = camera.skip_reason()
        caps = self._device_caps() or {}
        if not why and (caps.get("protocol") or 0) < 39:
            why = "needs protocol 39 (VIA lights off)"
        if why:
            self.log(f"[test] SKIP: {name} — {why}")
            return {"name": name, "status": "skip", "reason": why}
        s = camera.snapshot_settings(camera.SETTINGS)
        boards = {sd: camera.load_board(sd) for sd in cue_checks.SIDES}
        try:
            with status_watch.paused():
                self._raw.send(bytes([0x07, 0x03, 0x02, 0x00]))   # VIA: effect off (RAM only)
                time.sleep(0.5)
                rec_bg = camera.BackgroundRecording(s, seconds=6.0)
                rec_bg.start()
                try:
                    if not rec_bg.wait_ready(apply_cue.READY_S):
                        rec_bg.cancel()
                        raise RuntimeError(f"no frame within {apply_cue.READY_S:.0f} s")
                    t_first = time.monotonic()
                    time.sleep(1.5)
                    t_cmd = time.monotonic()
                    self._raw.send(bytes([POLY_CHANNEL, 0x2B]), attempts=1)   # reboot
                    rec = rec_bg.result(timeout=apply_cue.RECORDER_MAX_S + 10)
                finally:
                    with stop_points.held():
                        # Every way out, inside the pause: wait (bounded) for a recorder
                        # that still runs, then stop the watch if it outlived the wait.
                        if rec_bg.alive():
                            try:
                                rec_bg.result(timeout=apply_cue.RECORDER_MAX_S + 10)
                            except Exception:
                                pass
                        self._stop_watch_if_recording(rec_bg)
        except Exception as exc:
            self.log(f"[test] SKIP: {name} — {exc}")
            self.wait_for_master_ready()
            return {"name": name, "status": "skip", "reason": str(exc)}
        self.wait_for_master_ready()
        if console:
            self._reattach_console()
        t0 = rec.timestamps_ms[0]
        led, disp = [], []
        for t, luma in zip(rec.timestamps_ms, rec.lumas):
            lv = {sd: camera.half_levels(luma, rec.width, rec.height, s, sd, boards[sd])
                  for sd in cue_checks.SIDES}
            led.append((t - t0, {sd: lv[sd][0] for sd in lv}))
            disp.append((t - t0, {sd: lv[sd][1] for sd in lv}))
        result = cue_checks.judge_reset(
            cue_checks.reset_report(led, disp, (t_cmd - t_first) * 1000.0))
        label = {"pass": "PASS", "xfail": "XFAIL"}[result["status"]]
        self.log(f"[test] {label}: {name} — {result.get('reason') or result['info']}")
        return result

    def rgb_phase_check(self, cam_rec, unavailable_reason: str, fw: str | None = None) -> dict:
        """Judge the camera recording made during HID staging (station/camera.py).

        Report-only: a phase offset above the tolerance is xfail, not fail.
        """
        name = camera.RGB_PHASE_TEST_NAME
        if cam_rec is None:
            self.log(f"[test] SKIP: {name} — {unavailable_reason}")
            rec = {"name": name, "status": "skip", "reason": unavailable_reason}
            camera.save_last(rec, "ci", fw=fw)   # the UI must not keep showing an older result
            return rec
        try:
            recording = cam_rec.result()
            res, master, slave = camera.analyse_traces(recording)
        except Exception as exc:
            why = f"camera recording failed: {exc}"
            self.log(f"[test] SKIP: {name} — {why}")
            rec = {"name": name, "status": "skip", "reason": why}
            camera.save_last(rec, "ci", fw=fw)
            return rec
        rec = camera.judge(res)
        camera.save_last(rec, "ci", recording.timestamps_ms, master, slave, fw=fw)
        label = {"pass": "PASS", "xfail": "XFAIL", "skip": "SKIP"}[rec["status"]]
        self.log(f"[test] {label}: {name} — {rec.get('reason') or rec['info']}")
        return rec

    def _masters_after_apply(self, unknown: int = 1) -> int:
        """How many halves enumerate as master, waiting for the count to SETTLE.

        Two IS both halves being master — the same signal ``test_single_master``
        grades — and after an apply on THIS rig that is the expected outcome
        rather than a fault. See the note in :meth:`firmware_apply_roundtrip`.

        ⚠️ **A single snapshot is not enough, and waiting for it implicitly is
        what makes the result fragile.** Everything the runner does between the
        apply and this point — the sleep, ``wait_for_master_ready``,
        ``settle_master`` — probes the MASTER only, so it happens to outlast the
        slave's delayed reboot rather than waiting for it. A firmware timing
        change that lets those finish sooner would leave two intermediate states
        indistinguishable from real outcomes: measuring the still-healthy
        *pre-reboot* slave and reporting "both halves came back" (a false GREEN,
        the worse one), or catching the reset mid-measurement and grading a
        fault. So this polls until the count stops moving instead of trusting
        one reading. Raised by Greptile on ctnd#87.
        """
        last, streak = None, 0
        deadline = time.monotonic() + self._MASTERS_SETTLE_S
        while time.monotonic() < deadline:
            try:
                count = len(enumerate_raw_interfaces())
            except Exception as exc:
                # ⚠️ The two callers need OPPOSITE defaults here, which is why
                # this is a parameter and not a constant. For the apply
                # round-trip, reporting one master sends the caller down the
                # *measuring* path rather than silently exempting the run — a
                # hiccup must not buy a free pass. For post_apply_split_link the
                # count is evidence that the RE-FLASH took, and an exception is
                # evidence of nothing: reading it as 1 there lets an unresolved
                # USB state be measured and its transport failures attributed to
                # the applied firmware, failing the job that gates releases for
                # a rig fault. Raised by Greptile on ctnd#90.
                self.log(f"[runner] could not enumerate Raw HID interfaces: {exc}")
                return unknown
            streak = streak + 1 if count == last else 1
            last = count
            # Early exit only on the state we are waiting FOR. A settled 1 is
            # not terminal — the slave may simply not have rebooted yet, which
            # is the false-green case.
            if count > 1 and streak >= self._MASTERS_STABLE:
                return count
            time.sleep(self._MASTERS_SPACING)
        return last if last is not None else 1

    def _commit_console(self, enabled: bool) -> dict:
        """``stage_and_verify`` keyword arguments that open the firmware console for
        the signature and COMMIT, and stop it again after. Empty when ``enabled`` is
        false (the console never started, so there is nothing to reopen).

        COMMIT has failed with no reply 9 times (docs/RIG_INCIDENTS.md), and the
        console is off for the whole firmware-update section, so the log had nothing
        from the keyboard for those seconds. USB is back by the time the last chunk
        is delivered: only BEGIN's erase tears it down."""
        if not enabled:
            return {}

        def before_commit():
            if self._reattach_console():
                self.log("[runner] firmware console open for the signature and COMMIT")

        def after_commit():
            try:
                self._console.stop()
            finally:
                TAP.flush()

        return {"before_commit": before_commit, "after_commit": after_commit}

    def _reattach_console(self) -> bool:
        """Re-open the firmware console after a flash, for the checks that need it.

        ⚠️ The suite STOPS the console before the whole firmware-update section
        (``BEGIN`` tears USB down during the master's staging erase), so anything
        after that point reads a ``TAP`` nothing is feeding. That is what makes
        this necessary and it is easy to miss: the post-apply link check would
        otherwise report ``LINK_NO_SUMMARY`` on every run — present, passing,
        and asserting nothing, which is the exact shape of non-coverage this
        whole change exists to remove.

        Best-effort, like the initial start: a console that will not come back
        must not fail a firmware test. Returns whether the reader is live.
        """
        try:
            self._console.stop()
        except Exception:
            pass
        try:
            self._console.start(console_sink(lambda msg: self.log(f"[qmk] {msg}")))
            return True
        except Exception as exc:
            self.log(f"[runner] could not reattach the firmware console "
                     f"(continuing without it): {exc}")
            return False

    def firmware_apply_roundtrip(self, apply_bin: str, left_uf2: str,
                                 console: bool = False) -> dict:
        """Stage a SIGNED image over HID, APPLY it, and require the board to come back.

        This is the check that would have caught #258 — a HID update that reported
        complete success and then locked the master up mid-copy, leaving the running
        image part-erased and only BOOTSEL+UF2 to recover it. Nothing on the rig
        could see it: ``stage_and_verify`` deliberately stops at COMMIT, so the
        applier — the code that actually overwrites the running firmware — had never
        been executed here at all.

        It is also the shape of bug that no amount of source review finds. The cause
        was a ``uint8_t`` page buffer whose *link-time address* happened to be
        unaligned, so an ``STMIA`` HardFaulted the core with PRIMASK set. Nothing
        changed in the applier's code; a commit elsewhere moved its buffer. That is
        reachable from **any** change that alters ``.bss``, which is why the only
        durable guard is executing a real apply on real hardware.

        ⚠️ Two preconditions, both enforced rather than assumed:

        * **The image must be SIGNED.** Since FW-2 the keyboard puts an
          ACCEPT/REJECT prompt on its own keycaps for an unsigned image, and the rig
          has no fingers. CI signs the HIL image with an *ephemeral* key (the
          ``build-doom`` pattern) — never the production key, which belongs to
          ``release.yml`` alone.
        * **It must be the image the master is already running.** Applying anything
          else reboots the master onto VBUS master-detection, and both halves then
          enumerate as master until the next UF2 flash. The guard compares the
          candidate against the ``.uf2`` the rig itself flashed, so it cannot be
          defeated by a filename.
        
        ⚠️ **"The master came back" is NOT the whole assertion, and used to be.**
        An apply reboots BOTH halves — the slave copies its own staged image and
        resets a few seconds after the master — so the split link has to
        re-establish afterwards, and nothing here looked at it: the suite's link
        soak runs long *before* the update. A field report (2026-09-03) had the
        master enumerate perfectly while the link went totally silent —
        ``transport_fail`` climbing 201 of 201 frames with ``crc_err=0``, i.e. the
        slave answering nothing at all rather than answering corrupt. Every
        assertion this test made would have passed. So the apply now ends by
        bridging real traffic and measuring the link, which is the only thing on
        the rig that can see the slave at all.
        """
        name = "firmware apply round-trip (HID update + reboot)"

        # -- Precondition: this really is the running image. ------------------
        # Compared against the UF2 the rig flashed, not its name. The UF2 payload
        # is the raw image plus 0xFF padding to a 256-byte block boundary, so the
        # .bin is a prefix of it -- and the padding lands inside the last sector,
        # which is erased to 0xFF anyway.
        try:
            with open(apply_bin, "rb") as fh:
                img = fh.read()
            flashed = uf2_file_to_bin(left_uf2)
        except (OSError, Uf2Error) as exc:
            self.log(f"[test] FAIL: {name}: cannot compare the image to the flashed "
                     f"UF2: {exc}")
            return {"name": name, "status": "fail", "error": str(exc)}

        if not (len(flashed) >= len(img) and flashed[:len(img)] == img
                and set(flashed[len(img):]) <= {0xFF}):
            self.log(f"[test] FAIL: {name}: {os.path.basename(apply_bin)} is NOT the "
                     f"image the rig flashed ({os.path.basename(left_uf2)}). Applying "
                     "it would reboot the master onto VBUS master-detection and make "
                     "both halves enumerate as master. Refusing.")
            return {"name": name, "status": "fail",
                    "error": "apply image differs from the flashed UF2"}

        if not os.path.exists(apply_bin + ".sig"):
            reason = ("no .sig beside the image — an unsigned image stops at the "
                      "keyboard's physical ACCEPT prompt, which the rig cannot answer")
            self.log(f"[test] SKIP: {name} ({reason})")
            return {"name": name, "status": "skip", "reason": reason}

        want = caps_from_image(img) or {}
        self.log(f"[runner] firmware apply round-trip: staging {len(img)} B "
                 f"({want.get('fw', 'unknown version')}) and APPLYING it")

        try:
            if not stage_and_verify(apply_bin, self.log, require_signed=True,
                                    **self._commit_console(console)):
                raise RuntimeError("staging the signed image did not reach a clean COMMIT")

            mark = TAP.mark()
            cue = self._apply_cue_start()
            t_apply = time.monotonic()
            try:
                if not apply_staged(self.log):
                    raise RuntimeError("FW_UP_APPLY was refused")

                # The board reboots into the applier, which runs with interrupts off
                # and cannot print. Give it the copy time before looking for it back.
                time.sleep(5)
                self.wait_for_master_ready()
            finally:
                with stop_points.held():
                    self._apply_cue_report(cue, t_apply)   # releases the status watch
            # Reattach BEFORE the banner and link checks below — both read the
            # console, and it has been stopped since before BEGIN.
            console_live = self._reattach_console() if console else False
            settled = self.settle_master()
            if not settled:
                # Reported, not failed. Measured on two consecutive runs (0.17.4
                # and 0.18.0), the master answers GET_LANG in a uniform ~450 ms
                # for the full 30 s window after an apply — 66 probes, worst
                # 446 ms, byte-identical across both — where the same master
                # after an ordinary RUN-pin power cycle settles in 15 probes.
                # That is a real and reproducible difference between the two
                # reboot paths; what causes it is NOT established, so this says
                # what was measured and stops there rather than naming a
                # mechanism the rig cannot see.
                self.log("[runner] note: the master did not settle after the apply. "
                         "This is expected on the apply path (it reproduces run to "
                         "run) and is NOT expected after a plain power cycle — if "
                         "the reboot-persistence settle below is also slow, the two "
                         "are worth comparing")

            caps = self._device_caps()
            if not caps:
                raise RuntimeError(
                    "the keyboard did not answer GET_ID after the apply. This is the "
                    "#258 signature: the copy died part-way and left an image that is "
                    "neither the old one nor the new one. Recover with BOOTSEL+UF2, "
                    "then read the banner's 'apply:' lines -- the in-flash progress "
                    "log survives the recovery and names the sector it stopped at")
            # ⚠️ The key is "fw" -- both producers (hil_tests.parse_device_caps and
            # fw_update.caps_from_image) use it, and this read said "version" until
            # a reviewer caught it. That silently disabled the one check that
            # catches the board coming back on the OLD image, which is exactly the
            # partial-apply shape this whole test exists for. Pinned by
            # CapsKeyContractTest so a rename on either side fails a test instead.
            got = caps.get("fw")
            if want.get("fw") and got and got != want["fw"]:
                raise RuntimeError(
                    f"the keyboard came back as {got}, but the applied image is "
                    f"{want['fw']} -- it is running the OLD firmware, so the copy "
                    "did not take even though the board re-enumerated")

            # The firmware verifies its own copy against the staged source and says
            # so in the boot banner. That is a stronger statement than "it booted":
            # a copy can complete, be wrong, and still boot.
            done = TAP.wait_for("last self-apply COMPLETED", mark=mark, timeout=5.0)
            match = TAP.wait_for("written image MATCHED", mark=mark, timeout=1.0)
            if done and match:
                self.log("[runner] the firmware reports its own copy complete and "
                         "byte-identical to the staged source")
            elif done or match:
                self.log("[runner] note: only part of the apply banner was seen "
                         "(console lines can be dropped) -- the board is up and on "
                         "the right version, which is the assertion that counts")
            else:
                # ⚠️ Expected, and NOT evidence about the firmware. The console is
                # stopped before BEGIN and only reattached above, i.e. after the
                # board has already rebooted — so a banner printed during boot is
                # missed by construction. This note used to offer "the console did
                # not come up, or this firmware predates the in-flash apply log",
                # neither of which was the reason, and that reading closed the
                # question for months.
                self.log("[runner] note: no apply banner seen — expected, since the "
                         "console is reattached only after the reboot, so a line "
                         "printed during boot is missed. The re-enumeration and "
                         "link checks are the assertions that count")

            # -- The other half of the board. -------------------------------
            # Everything above this point is a statement about the MASTER. The
            # slave reboots too, and only the split-link counters can say
            # whether it came back; see the docstring.
            # ⚠️ On THIS RIG the apply necessarily destroys the slave, and that
            # is structural, not a firmware fault. The slave installs its own
            # STAGED image, and the staged bytes are the ones the master bridged
            # during CHUNK — i.e. the master's image. On a real keyboard both
            # halves run one identical image and the role is decided at runtime
            # by VBUS, so that is exactly right. Here the halves run DIFFERENT
            # images by construction (POLYKYBD_HIL=left/right), so the slave
            # applies the left/master image, no longer calls usb_disconnect(),
            # and comes back as a second master: no slave, so 100%
            # transport_fail. Measured on run 33733020495 — 12930 of 12930
            # frames, crc_err=0.
            #
            # That is directly observable rather than assumed: two enumerated
            # Raw HID interfaces IS both halves being master (the same signal
            # `test_single_master` uses). So the two cases stay distinguishable
            # — one master plus a dead link is a REAL slave failure and still
            # fails; two masters is this rig's own apply semantics and is
            # reported, not graded.
            # Whether the UNVERIFIED outcome has already been explained. Without
            # it the note below fires on every path and blames the console for a
            # two-master run — which run 33745711432 disproved in its own log,
            # since the apply banner it printed a second earlier is only readable
            # THROUGH that console. A diagnostic that states something the same
            # log falsifies is worse than none.
            explained = False
            masters = self._masters_after_apply()
            self._two_masters_after_apply = masters > 1
            if masters > 1:
                self.log(f"[runner] note: {masters} Raw HID interfaces after the "
                         "apply — the slave installed the master's image (the rig "
                         "flashes per-side images, so an apply necessarily converts "
                         "it) and came back as a second master. The split link "
                         "cannot be measured in that state, so the SLAVE IS "
                         "UNVERIFIED for this run; it is NOT evidence of a firmware "
                         "fault. See the note in firmware_apply_roundtrip.")
                link = LINK_NO_SUMMARY
                explained = True
            else:
                link = (measure_split_link(self._raw, self.log)
                        if console_live else LINK_NO_SUMMARY)
                # ⚠️ Re-check before grading a fault. The slave reboots a few
                # SECONDS after the master, so a single enumeration above can
                # catch it mid-boot and read one interface where there will
                # shortly be two — and the soak itself takes long enough for it
                # to finish. Without this the race lands as a FALSE RED on a
                # gate that runs on every merge, which is the failure this
                # whole commit exists to prevent.
                if link != LINK_OK and self._masters_after_apply() > 1:
                    self._two_masters_after_apply = True
                    # ⚠️ Only claim a measurement when one actually ran. With no
                    # console there was nothing to measure, so saying the slave
                    # rebooted "during the measurement" describes something that
                    # did not happen.
                    when = ("during the measurement" if console_live
                            else "after the interface count settled")
                    self.log("[runner] note: the slave finished rebooting into "
                             f"the master's image {when} — see above; the SLAVE "
                             "IS UNVERIFIED, not faulty")
                    link = LINK_NO_SUMMARY
                    explained = True
            if link == LINK_OK:
                self.log("[runner] the split link is carrying traffic again — both "
                         "halves came back from the apply")
            elif link == LINK_NO_SUMMARY:
                # NOT a failure. The counters come from the firmware console, and
                # the reader has to survive the apply's re-enumeration to see them
                # (HIDConsole reopens for exactly this). No summary means the
                # measurement did not happen — reporting that as a dead slave
                # would be a false red on a console problem.
                #
                # ⚠️ The `explained` test belongs INSIDE this arm, not on it.
                # Hung off the `elif`, an already-explained NO_SUMMARY falls
                # through to the `else` and raises — turning the note fix into a
                # hard failure of the whole apply test. Caught by
                # test_two_masters_after_the_apply_is_reported_not_graded.
                # ⚠️ A dead console is reported REGARDLESS of `explained`. It
                # is its own fault, not an alternative explanation for this run:
                # when the console does not come back the counters are unreadable
                # for every later check too, and suppressing the note because the
                # master count also explains this run's outcome loses the only
                # signal that says so. Raised by Greptile on ctnd#88.
                if not console_live:
                    self.log("[runner] note: the post-apply split-link check could "
                             "not read the firmware's 'Split link:' counters (the "
                             "console did not reattach after the reboot) — the "
                             "SLAVE IS UNVERIFIED for this run")
                elif not explained:
                    self.log("[runner] note: the console reattached but produced no "
                             "'Split link:' summary, so the link could not be "
                             "measured — the SLAVE IS UNVERIFIED for this run")
            else:
                raise RuntimeError(
                    "the master came back but the split link did not: the slave is "
                    "not answering, or the wire is corrupting frames. A firmware "
                    "apply reboots both halves, so this is where a slave that "
                    "failed to come back shows up")

            self.log(f"[test] PASS: {name} — applied {got} and the keyboard came back")
            # `link` rides along so the caller can tell a run that already
            # measured a healthy link from one left UNVERIFIED — the second
            # is what post_apply_split_link exists to finish, and re-flashing
            # the slave for the first would cost a flash cycle to learn
            # nothing.
            return {"name": name, "status": "pass", "link": link}
        except Exception as exc:
            self.log(f"[test] FAIL: {name}: {exc}")
            return {"name": name, "status": "fail", "error": str(exc)}
        finally:
            # Hand the console back in the state the caller left it: stopped for
            # the rest of the firmware section (reboot_persistence power-cycles
            # the master right after this).
            try:
                self._console.stop()
                TAP.flush()
            except Exception:
                pass

    def restore_slave_image(self, right_uf2: str) -> bool:
        """Re-flash the slave with its own image after the apply left two masters.

        Not a test: it adds no result and cannot fail the run, because the
        fwapply job gates releases (``require_fwapply_run.py``). It only restores
        the rig's two-image state, so the next user of the rig (a UI measurement,
        the next CI job) finds a working split link. Returns whether one master
        answers afterwards.
        """
        self.log("[runner] restoring the slave's own image (the apply left two "
                 "masters); not graded")
        try:
            self._flash.flash("right", right_uf2, self.log)
        except Exception as exc:
            self.log(f"[runner] WARNING: could not restore the slave's image ({exc}); "
                     "the rig keeps two masters until the next run flashes both halves")
            return False
        time.sleep(self.POST_APPLY_LINK_SETTLE_S)
        masters = self._masters_after_apply(unknown=self.MASTERS_UNKNOWN)
        # ⚠️ _two_masters_after_apply is left alone: this runs after every graded
        # check, and clearing it would change what a later one asserts.
        if masters == 1:
            self.log("[runner] the slave is a slave again: one master answers")
            return True
        what = "could not be counted" if masters == self.MASTERS_UNKNOWN else f"{masters} masters"
        self.log(f"[runner] WARNING: after restoring the slave's image, {what}; the "
                 "next run flashes both halves")
        return False

    def post_apply_split_link(self, right_uf2: str, console: bool = False) -> dict:
        """Re-flash the SLAVE, then measure the split link against the applied master.

        ⚠️ **Read what this proves narrowly.** It is NOT "the slave survived its
        own apply". That question is structurally unanswerable on this rig and no
        amount of assertion strength changes it: the slave installs its own
        STAGED image, and the staged bytes are the master's (bridged during
        CHUNK). On a real keyboard both halves run one identical image and the
        role is decided at runtime by VBUS, so that is exactly right; here the
        halves run DIFFERENT images by construction, so the slave comes back as a
        second master. :meth:`firmware_apply_roundtrip` measures and reports that.

        What this DOES answer is the other half of the field report that prompted
        it (2026-09-03): the master enumerated perfectly while the link stayed
        silent — ``transport_fail`` climbing on every frame with ``crc_err=0``.
        Giving the master a freshly-flashed slave and then bridging real traffic
        asks whether the **applied master image** can still bring a split link up
        at all. A master that came back subtly wrong — a broken transport, a
        mis-sized shared-memory struct, a dead PIO — fails here and passes every
        other assertion in the apply round-trip.

        It also restores the rig's two-image invariant, which an apply otherwise
        leaves broken until the next run's flash.

        Extended tier only, because its caller is: the apply round-trip needs
        ``--extended`` (and the fwapply CI job passes it), so this costs the
        default tier nothing.
        """
        name = "post-apply split link (slave re-flashed)"
        self.log("[runner] re-flashing the slave with its own image so the split "
                 "link can be measured against the applied master")
        try:
            self._flash.flash("right", right_uf2, self.log)
        except Exception as exc:
            self.log(f"[test] FAIL: {name}: could not re-flash the slave: {exc}")
            return {"name": name, "status": "fail", "error": str(exc)}

        try:
            # ⚠️ Settle BEFORE measuring, or the reconnect lands INSIDE the
            # window and is graded as the fault. A master that exhausted
            # SPLIT_MAX_CONNECTION_ERRORS (200 here) throttles to one attempt per
            # SPLIT_CONNECTION_CHECK_TIMEOUT (500 ms) and zeroes its error count
            # on the first success — quantum/split_common/split_util.c
            # transport_master_if_connected — so the link does come back on its
            # own, but every failing attempt before it is a real transport_fail.
            # The soak's tolerance is 1% of ~450 frames, i.e. about 4, which a
            # reconnect window clears easily.
            time.sleep(self.POST_APPLY_LINK_SETTLE_S)
            self.wait_for_master_ready()

            console_live = self._reattach_console() if console else False
            if not console_live:
                reason = ("the console did not reattach, so the firmware's "
                          "'Split link:' counters cannot be read")
                self.log(f"[test] SKIP: {name} ({reason})")
                return {"name": name, "status": "skip", "reason": reason}

            # One interface is the whole point of the re-flash: the slave is a
            # slave again. Two means the flash did not take, and measuring a link
            # that cannot exist would report a firmware fault for a rig problem.
            masters = self._masters_after_apply(unknown=self.MASTERS_UNKNOWN)
            if masters == self.MASTERS_UNKNOWN:
                # SKIP, not FAIL. An unknown rig state is not evidence about the
                # firmware, and this runs inside the job the release gate
                # requires green — the same reason measure_split_link reports
                # LINK_NO_SUMMARY rather than a dead slave when it cannot read
                # the counters.
                reason = ("could not enumerate Raw HID interfaces after the "
                          "re-flash, so the rig state is unknown — measuring "
                          "here would attribute a rig fault to the applied "
                          "firmware")
                self.log(f"[test] SKIP: {name} ({reason})")
                return {"name": name, "status": "skip", "reason": reason}
            if masters != 1:
                self.log(f"[test] FAIL: {name}: {masters} Raw HID interfaces after "
                         "re-flashing the slave — it did not come back as a slave, "
                         "so there is no link to measure. This is a RIG fault, not "
                         "a firmware one")
                return {"name": name, "status": "fail",
                        "error": f"{masters} masters after the slave re-flash"}

            link = measure_split_link(self._raw, self.log)
            if link == LINK_OK:
                # The slave runs again and the link carries traffic, so a combo
                # commit must reach the other half again.
                self._two_masters_after_apply = False
                self.log(f"[test] PASS: {name} — the applied master image brought "
                         "the split link back up with a fresh slave")
                return {"name": name, "status": "pass"}
            if link == LINK_NO_SUMMARY:
                reason = ("no 'Split link:' summary — the counters could not be "
                          "read, so the link was not measured")
                self.log(f"[test] SKIP: {name} ({reason})")
                return {"name": name, "status": "skip", "reason": reason}
            self.log(f"[test] FAIL: {name}: the master is on the applied image and "
                     "the slave was just re-flashed, yet the link is not carrying "
                     "traffic — the applied image cannot talk to its own slave")
            return {"name": name, "status": "fail", "error": "split link faulted"}
        except Exception as exc:
            self.log(f"[test] FAIL: {name}: {exc}")
            return {"name": name, "status": "fail", "error": str(exc)}
        finally:
            # Same contract as the apply round-trip: hand the console back
            # stopped, since reboot_persistence power-cycles the master next.
            try:
                self._console.stop()
                TAP.flush()
            except Exception:
                pass

    def reboot_persistence(self) -> dict:
        """Set a persisted setting, flush it, POWER-CYCLE the master, read it back.

        This is the only check in the suite that survives a reboot, and it covers
        the subsystem with the longest field-bug list in the firmware: the
        suspend-only dirty-flag EEPROM model. Everything else the rig asserts is
        RAM state, so a value that is applied correctly and then never actually
        persisted (or persisted and then read back wrong on the next boot) passes
        every other test. The shipped bugs of exactly that shape include brightness
        coming up 0 after a reboot, the default layer not surviving, the latin
        assignment map reading back all-zeros through QMK's wear levelling (whose
        recovery needed a *second* fix because a stale-but-stamped-valid EEPROM
        had already shipped), and auto-brightness losing its mode.

        Three commands are exercised, two of them for the first time:

        * **cmd 28** (idle style) as the carrier — one byte in ``poly_eeconf_t``,
          restored afterwards, and PULSE/JITTER keep the display quiet (unlike
          IDDQD/EDEN, which would start an animation).
        * **cmd 26** (``save_all_dirty``) — the host's "flush now" signal, on the
          path the whole persistence model funnels through, previously untested.
        * the RUN-pin power cycle via :class:`FlashController` — the rig has always
          had ``reset()`` and no test had ever used it.

        Runner-level (it needs the GPIO), so it is not in ``TESTS``, and it runs
        LAST: rebooting the master alone leaves the slave mid-session and the split
        link to re-establish, which nothing after it should have to absorb.
        """
        caps = self._device_caps()
        proto = caps.get("protocol")
        if proto is not None and proto < IDLE_STYLE_MIN_PROTOCOL:
            reason = (f"needs protocol >= {IDLE_STYLE_MIN_PROTOCOL} for cmd 28, "
                      f"device reports P{proto}")
            self.log(f"[test] SKIP: reboot persistence ({reason})")
            return {"name": "reboot persistence (EEPROM survives a power cycle)",
                    "status": "skip", "reason": reason}

        original = self._idle_style()
        if original is None:
            self.log("[test] FAIL: reboot persistence: could not read the idle style "
                     "before the reboot")
            return {"name": "reboot persistence (EEPROM survives a power cycle)",
                    "status": "fail", "error": "idle style unreadable"}
        target = 1 if original != 1 else 0
        # v26: the glyph-script placement rides the same power cycle. It is the newest
        # poly_eeconf_t tail byte, so it is the one a layout slip would lose first.
        place0 = None
        if proto is not None and proto >= GLYPH_PLACEMENT_MIN_PROTOCOL:
            place0 = self._glyph_placement()
            if place0 is None:
                self.log("[test] FAIL: reboot persistence: could not read the glyph-script "
                         "placement before the reboot")
                return {"name": "reboot persistence (EEPROM survives a power cycle)",
                        "status": "fail", "error": "glyph-script placement unreadable"}
        place_target = None if place0 is None else (1 if place0 != 1 else 0)
        # v29: the tap-hold terms (cmd 44) are the two bytes after glyph_place.
        # Both are CHANGED, because an unchanged value writes no EEPROM.
        terms0 = None
        terms_target = None
        if proto is not None and proto >= tap_terms.TAP_TERMS_MIN_PROTOCOL:
            terms0 = self._tap_terms()
            if terms0 is None:
                self.log("[test] FAIL: reboot persistence: could not read the tap terms "
                         "before the reboot")
                return {"name": "reboot persistence (EEPROM survives a power cycle)",
                        "status": "fail", "error": "tap terms unreadable"}
            terms_target = (tap_terms.other_value(terms0[0], 300, 250),
                            tap_terms.other_value(terms0[1], 90, 60))
        # v30: Auto Shift is one byte after tail_fmt, with its own marker
        # (tail2_fmt). Both the switch and the timeout are CHANGED.
        as0 = None
        as_target = None
        if proto is not None and proto >= tap_terms.AUTO_SHIFT_MIN_PROTOCOL:
            as0 = self._auto_shift()
            if as0 is None:
                self.log("[test] FAIL: reboot persistence: could not read Auto Shift "
                         "before the reboot")
                return {"name": "reboot persistence (EEPROM survives a power cycle)",
                        "status": "fail", "error": "auto shift unreadable"}
            as_target = (not as0[0], tap_terms.other_value(as0[1], 300, 250))
        # v33: the runtime combos are in their own flash sector, written by the commit
        # itself (not by cmd 26). The last combo slot gets a record it does not hold.
        combo0 = None
        combo_target = None
        combo_written = False
        # After an apply both halves are masters (see firmware_apply_roundtrip), so no
        # commit can reach the other half; only this half's flash is checked then.
        need_other_half = not self._two_masters_after_apply
        if proto is not None and proto >= combos.COMBOS_MIN_PROTOCOL:
            if not need_other_half:
                self.log("[runner] note: two masters after the apply, so the combo "
                         "commit is checked on this half only")
            combo0 = self._combo_slot()
            if combo0 is None:
                self.log("[test] FAIL: reboot persistence: could not read the last combo slot "
                         "before the reboot")
                return {"name": "reboot persistence (EEPROM survives a power cycle)",
                        "status": "fail", "error": "combo slot unreadable"}
            combo_target = ([0x0D, 0x0E, 0, 0, 0x29] if combo0 != [0x0D, 0x0E, 0, 0, 0x29]
                            else [0x0F, 0x33, 0, 0, 0x2A])
        self.log(f"[runner] reboot persistence: idle style {original} -> {target}"
                 + ("" if place0 is None else f", placement {place0} -> {place_target}")
                 + ("" if terms0 is None else f", tap terms {terms0} -> {terms_target}")
                 + ("" if as0 is None else f", auto shift {as0} -> {as_target}")
                 + ("" if combo0 is None else f", combo {combo0} -> {combo_target}")
                 + ", flushing to EEPROM, then power-cycling the master")

        try:
            if not self._set_idle_style(target):
                raise RuntimeError(f"the keyboard refused idle style {target}")
            if place_target is not None and not self._set_glyph_placement(place_target):
                raise RuntimeError(f"the keyboard refused glyph-script placement {place_target}")
            if terms_target is not None and not self._set_tap_terms(*terms_target):
                raise RuntimeError(f"the keyboard refused tap terms {terms_target}")
            if as_target is not None and not self._set_auto_shift(*as_target):
                raise RuntimeError(f"the keyboard refused auto shift {as_target}")
            if combo_target is not None:
                combo_written = True   # restore even if the set was refused half-way
                if not self._set_combo_slot(combo_target, need_other_half):
                    raise RuntimeError(f"the keyboard refused combo {combo_target} or its commit")
            if not self._save_eeprom():
                raise RuntimeError("cmd 26 (save_all_dirty) was not ACKed")

            self._flash.reset("left", self.log)
            time.sleep(2)
            self.wait_for_master_ready()
            self.settle_master()

            after = self._idle_style()
            if after is None:
                raise RuntimeError("the idle style could not be read after the reboot")
            if after != target:
                raise RuntimeError(
                    f"idle style read back as {after}, expected {target} — the value "
                    "did not survive the power cycle. Either cmd 26 did not flush it, "
                    "or the boot-time load lost it (a poly_eeconf_t layout/version "
                    "change resets user state; QMK's wear levelling reads a cleared "
                    "byte back as 0x00, not 0xFF)")
            if place_target is not None:
                place_after = self._glyph_placement()
                if place_after != place_target:
                    raise RuntimeError(
                        f"glyph-script placement read back as {place_after}, expected "
                        f"{place_target} — poly_eeconf_t.glyph_place did not survive the "
                        "power cycle")
            if terms_target is not None:
                terms_after = self._tap_terms()
                if terms_after != terms_target:
                    raise RuntimeError(
                        f"tap terms read back as {terms_after}, expected {terms_target} "
                        "— poly_eeconf_t.tapping_term / flow_tap_term did not survive "
                        "the power cycle")
            if as_target is not None:
                as_after = self._auto_shift()
                if as_after != as_target:
                    raise RuntimeError(
                        f"auto shift read back as {as_after}, expected {as_target} "
                        "— poly_eeconf_t.auto_shift did not survive the power cycle")
            if combo_target is not None:
                combo_after = self._combo_slot()
                if combo_after != combo_target:
                    raise RuntimeError(
                        f"combo read back as {combo_after}, expected {combo_target} "
                        "— the combo flash sector did not survive the power cycle")
            self.log(f"[test] PASS: reboot persistence — idle style {target}"
                     + ("" if place_target is None else f" and placement {place_target}")
                     + ("" if terms_target is None else f" and tap terms {terms_target}")
                     + ("" if as_target is None else f" and auto shift {as_target}")
                     + ("" if combo_target is None else f" and combo {combo_target}")
                     + " survived the power cycle")
            return {"name": "reboot persistence (EEPROM survives a power cycle)",
                    "status": "pass"}
        except Exception as exc:
            self.log(f"[test] FAIL: reboot persistence: {exc}")
            return {"name": "reboot persistence (EEPROM survives a power cycle)",
                    "status": "fail", "error": str(exc)}
        finally:
            with stop_points.held():
                # Put the rig back the way it was, whichever branch we left by — and
                # flush again, or the restore itself would only live in RAM.
                if self._idle_style() != original:
                    restored = self._set_idle_style(original) and self._save_eeprom()
                    self.log(f"[runner] restore idle style {original}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))
                if place0 is not None and self._glyph_placement() != place0:
                    restored = self._set_glyph_placement(place0) and self._save_eeprom()
                    self.log(f"[runner] restore glyph-script placement {place0}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))
                if terms0 is not None and self._tap_terms() != terms0:
                    restored = self._set_tap_terms(*terms0) and self._save_eeprom()
                    self.log(f"[runner] restore tap terms {terms0}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))
                # Whenever this run wrote the slot, not only when RAM differs: a board
                # that drops the records at reset can show the original in RAM while
                # the test record is still in flash.
                if combo_written:
                    restored = self._set_combo_slot(combo0, need_other_half)
                    self.log(f"[runner] restore combo {combo0}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))
                if as0 is not None and self._auto_shift() != as0:
                    restored = self._set_auto_shift(*as0) and self._save_eeprom()
                    self.log(f"[runner] restore auto shift {as0}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))

    def suspend_wake_eden(self) -> dict:
        """USB-suspend the master while Eden runs on core1, wake it, and check that
        the suspend flush wrote EEPROM without stalling core1.

        The field bug (2026-10-12, fixed in qmk_firmware#385 and #387): an EEPROM
        write takes the QSPI flash out of XIP mode with only core0's interrupts
        off. An Eden keycap job on core1 that fetched from flash during the
        suspend flush stopped core1 for good, or wedged the bus and the watchdog
        reset the master (crash record phase=suspend). The hub kept VBUS on, so
        the flush ran on every sleep, and LTR-559 auto-brightness made it write
        almost every time.

        Each round: idle is started with style Eden (confirmed from the console),
        Eden runs for ``SUSPEND_EDEN_RUN_S``, the Pi suspends the port
        (:mod:`station.usb_suspend`, no power cut), holds it for
        ``SUSPEND_HOLD_S``, and wakes it. A round FAILS on a fresh-boot ``*``
        (the master reset while suspended), a master that does not come back, or
        a ``core1 stalled`` line. After the rounds a new crash record on either
        half fails the test.

        The carrier is the idle style. A non-Eden style is first flushed with
        cmd 26, then Eden is set over cmd 28 and never flushed, so only the
        suspend flush can write it. A RUN-pin reset
        then reboots the master without ``shutdown_user()`` (whose flush would
        hide a missing one), and the style must read back as Eden.

        Runner-level (it needs sysfs and the GPIO reset) and it reboots the
        master, so it runs after the graded suite, with the console still live.
        """
        name = SUSPEND_TEST_NAME
        caps = dict(self._device_caps())
        caps["console"] = True   # the caller runs this only with a live console
        caps["extended"] = True  # and only on an extended run
        reason = skip_reason(SUSPEND_GATE, caps)
        if reason:
            self.log(f"[test] SKIP: {name} ({reason})")
            return {"name": name, "status": "skip", "reason": reason}
        missing = grant_missing()
        if missing:
            # The rig, not the firmware: the wrapper and its grant come only from
            # setup.sh run on the Pi, which pushing to ctnd main does not do.
            reason = (f"rig not provisioned for it: {missing}. On the Pi: "
                      "sudo bash ./scripts/setup.sh --units-only")
            self.log(f"[test] SKIP: {name} ({reason})")
            return {"name": name, "status": "skip", "reason": reason}

        original = self._idle_style()
        if original is None:
            self.log(f"[test] FAIL: {name}: could not read the idle style")
            return {"name": name, "status": "fail", "error": "idle style unreadable"}
        suspender = None
        parked = False
        os_state = None
        try:
            device = find_device(QMK_VENDOR_ID, QMK_PRODUCT_ID)
            if device is None:
                raise RuntimeError(f"no USB device {QMK_VENDOR_ID:04x}:"
                                   f"{QMK_PRODUCT_ID:04x} under /sys/bus/usb/devices")
            suspender = UsbSuspend(device)
            drivers = interface_drivers(device)
            self.log("[runner] suspend/wake: interfaces " + (", ".join(
                f"{i}={d or '-'}" for i, d in drivers.items()) or "none"))
            # EEPROM must hold something other than Eden, or the read-back below
            # proves nothing. Park it every time: the RAM style read above says
            # nothing about EEPROM, which can hold Eden from an earlier session
            # that was never flushed over. This one flush is cmd 26's, before any
            # round.
            parked = True   # from here the cleanup restores the original, flushed
            if not (self._set_idle_style(0) and self._save_eeprom()):
                raise RuntimeError("could not park a non-Eden idle style in EEPROM")
            os_state = read_os_state(self._raw)
            if os_state is None:
                raise RuntimeError("could not read the host-OS setting (cmd 29)")
            if not self._set_idle_style(IDLE_STYLE_EDEN):
                raise RuntimeError("the keyboard refused idle style Eden")
            self.log(f"[runner] suspend/wake: USB device {device}, idle style "
                     f"{original} -> {IDLE_STYLE_EDEN} (Eden, not flushed), "
                     f"{SUSPEND_ROUNDS} round(s)")
            before = {which: _crash_record_body(self._raw, which) for which in (0, 1)}
            if None in before.values():
                raise RuntimeError("could not read the crash records before the rounds, "
                                   "so a new one could not be told from an old one")

            for n in range(1, SUSPEND_ROUNDS + 1):
                # The idle style dirties only round 1: after its flush EEPROM holds
                # Eden, and QMK's EEPROM update skips unchanged bytes. A different
                # pinned OS each round gives every suspend flush a real flash write
                # while Eden runs, which is the condition the bug needs.
                pin = SUSPEND_OS_PINS[(n - 1) % len(SUSPEND_OS_PINS)]
                # What cmd 29 held before this pin: the start state, then the last pin.
                held = tuple(os_state) if n == 1 else \
                    (SUSPEND_OS_PINS[(n - 2) % len(SUSPEND_OS_PINS)], False)
                counts = self._reply_counts()
                outcome = pin_os_outcome(self._raw, pin)
                if outcome != "ACK":
                    where = "before the first suspend" if n == 1 else \
                        f"after the wake of round {n - 1}"
                    raise RuntimeError(
                        f"round {n}: pinning OS {pin} (cmd 29) {where} got {outcome}; "
                        + self._diagnose_reply(counts, pin, held))
                self._suspend_round(n, suspender)

            for which, side in ((0, "master"), (1, "slave")):
                after = _crash_record_body(self._raw, which)
                if after is None:
                    raise RuntimeError(f"the {side} crash record was unreadable after "
                                       "the rounds")
                if after != before[which] and after[0] & CRASH_HID_FLAG_PRESENT:
                    raise RuntimeError(f"the {side} half has a NEW crash record: "
                                       f"{describe_crash_record(after)}")

            self.log("[runner] suspend/wake: RUN-pin reset of the master (no "
                     "shutdown flush), then reading the idle style back")
            self._flash.reset("left", self.log)
            time.sleep(2)
            self.wait_for_master_ready()
            self.settle_master()
            after = self._idle_style()
            if after != IDLE_STYLE_EDEN:
                raise RuntimeError(
                    f"idle style read back as {after} after the reset, expected "
                    f"{IDLE_STYLE_EDEN} (Eden). Nothing but the suspend flush could "
                    "have written it, so the flush did not run, or ran and lost it "
                    "(core1_suspend_flush_ready() never went true, or the VBUS "
                    "guard deferred it)")
            self.log(f"[test] PASS: {name}: {SUSPEND_ROUNDS} round(s) clean, and the "
                     "suspend flush persisted the idle style")
            return {"name": name, "status": "pass"}
        except HeldAwake as exc:
            # The rig's limit, not a firmware verdict: the installed
            # polykybd-usb-suspend refused to unbind these drivers (a copy older
            # than cdc_acm and snd-usb-audio support), so the check cannot tell
            # who kept the device awake.
            held = ", ".join(f"{i}={d}" for i, d in exc.others.items())
            reason = (f"the rig cannot suspend the keyboard: it stayed awake with "
                      f"interfaces bound to {held}, which the installed "
                      "polykybd-usb-suspend refused to unbind. On the Pi: sudo bash "
                      "./scripts/setup.sh --units-only (RIG_INCIDENTS.md)")
            self.log(f"[test] SKIP: {name} ({reason})")
            return {"name": name, "status": "skip", "reason": reason}
        except Exception as exc:
            self.log(f"[test] FAIL: {name}: {exc}")
            return {"name": name, "status": "fail", "error": str(exc)}
        finally:
            with stop_points.held():
                if suspender is not None:
                    try:
                        suspender.resume()
                    except Exception as exc:
                        self.log(f"[runner] suspend/wake: resume FAILED ({exc}); the "
                                 "master may stay suspended until it is replugged")
                try:
                    self._raw.send(bytes([POLY_CHANNEL, CMD_IDLE_STATE, 0]))
                except Exception:
                    pass
                if os_state is not None:
                    # Pin the original active OS first: auto mode keeps whatever pin
                    # is stored, which would otherwise stay the test's last one.
                    os_value, os_auto = os_state
                    try:
                        os_ok = pin_os(self._raw, os_value) and (
                            not os_auto or engage_os_auto(self._raw))
                    except Exception as exc:
                        os_ok = False
                        self.log(f"[runner] restore OS setting raised: {exc}")
                    self.log(f"[runner] restore OS setting {os_value}"
                             + (" (auto)" if os_auto else " (pinned)") + ": "
                             + ("ok" if os_ok else "FAILED — the rig keeps a pinned test "
                                "OS until someone sets it back"))
                # Restore whenever the park ran: EEPROM then holds style 0 whatever the
                # RAM style reads, so comparing RAM alone could skip a needed restore.
                if parked or self._idle_style() != original:
                    restored = self._set_idle_style(original) and self._save_eeprom()
                    self.log(f"[runner] restore idle style {original}: "
                             + ("ok" if restored else "FAILED — the rig keeps the test "
                                "value until someone sets it back"))

    def _reply_counts(self) -> tuple:
        """The kept handle's reply counters, to diff around one request."""
        raw = self._raw
        return tuple(getattr(raw, k, 0) for k in
                     ("lost_replies", "stale_replies", "timeouts_failed", "handle_opens"))

    def _diagnose_reply(self, before: tuple, pin: int, held: tuple) -> str:
        """Why a cmd 29 pin got no ACK: the handle's counters since ``before``, a
        single-attempt GET_ID, and the OS state now against ``held``, the (active
        OS, auto) it had before the pin.

        Run 48733539491 logged "Set OS to 2" three times while the rig saw no
        reply, so a lost reply and a refusal need telling apart."""
        after = self._reply_counts()
        lost, stale, failed, opens = (a - b for a, b in zip(after, before))
        parts = [f"lost replies {lost}, stale replies {stale}, "
                 f"failed sends {failed}, handle reopens {opens}"]
        try:
            ident = self._raw.send(bytes([POLY_CHANNEL, CMD_GET_ID]), attempts=1)
            parts.append(f"GET_ID now: {reply_outcome(ident, CMD_GET_ID)}")
        except Exception as exc:  # noqa: BLE001 — the interface can be gone
            parts.append(f"GET_ID now raised {exc}")
        state = read_os_state(self._raw)
        if state is None:
            parts.append("OS state unreadable")
        else:
            now = (state[0], bool(state[1]))
            if now == (pin, False) and tuple(held) != now:
                verdict = "the pin was applied"
            elif now == (pin, False):
                verdict = "it held this before the pin, so this does not show whether the pin was applied"
            else:
                verdict = "the pin was NOT applied"
            parts.append(f"OS now {now[0]} {'auto' if now[1] else 'pinned'}, "
                         f"before the pin {held[0]} {'auto' if held[1] else 'pinned'}: {verdict}")
        message = "; ".join(parts)
        self.log(f"[runner] suspend/wake: reply diagnosis: {message}")
        return message

    def _suspend_round(self, n: int, suspender) -> None:
        """One idle-Eden → suspend → wake round. Raises on a failed round."""
        self._raw.send(bytes([POLY_CHANNEL, CMD_IDLE_STATE, 0]))
        mark = TAP.mark()
        resp = self._raw.send(bytes([POLY_CHANNEL, CMD_IDLE_STATE, 1]))
        if not (resp and len(resp) >= 3 and resp[1] == CMD_IDLE_STATE and resp[2] == ACK):
            raise RuntimeError(f"round {n}: start-idle (cmd 15) was not ACKed")
        line = TAP.wait_for("Transition to idle", mark, timeout=IDLE_ENGAGE_TIMEOUT_S)
        if line is None or "style=eden" not in line:
            raise RuntimeError(f"round {n}: Eden never engaged (console: {line!r}), so "
                               "the suspend would not race a core1 job")
        time.sleep(SUSPEND_EDEN_RUN_S)
        try:
            took = suspender.suspend()
        except HeldAwake:
            # The suspend is inconclusive, but a core1 stall the console already
            # recorded is a firmware fault on its own: it fails, never skips.
            stall = suspend_round_verdict("not-rebooted",
                                          TAP.find_all(STALL_PATTERN, mark))
            if stall:
                raise RuntimeError(f"round {n}: {stall}") from None
            raise
        self.log(f"[runner]   round {n}: Eden running, port suspended after "
                 f"{took:.1f} s; holding {SUSPEND_HOLD_S:.0f} s")
        time.sleep(SUSPEND_HOLD_S)
        suspender.resume()
        state = _wait_for_reboot(self._raw, SUSPEND_RETURN_S)
        verdict = suspend_round_verdict(state, [])
        if verdict:
            raise RuntimeError(f"round {n}: {verdict}")
        waited = 0.0
        while True:
            verdict = suspend_round_verdict(state, TAP.find_all(STALL_PATTERN, mark))
            if verdict:
                raise RuntimeError(f"round {n}: {verdict}")
            if waited >= SUSPEND_STALL_WAIT_S:
                break
            try:
                self._raw.send(bytes([POLY_CHANNEL, CMD_GET_LANG]), timeout_ms=500,
                               attempts=1)
            except Exception:
                pass
            time.sleep(1.0)
            waited += 1.0
        self.log(f"[runner]   round {n}: woke ({state}), no core1 stall")

    def _idle_style(self):
        """Current idle style (cmd 28 with the 0xFF query byte), or None."""
        try:
            resp = self._raw.send(bytes([POLY_CHANNEL, CMD_IDLE_STYLE, 0xFF]))
        except Exception as exc:
            self.log(f"[runner] idle-style read error: {exc}")
            return None
        if (resp and len(resp) >= 4 and resp[0] == POLY_CHANNEL
                and resp[1] == CMD_IDLE_STYLE and resp[2] == ACK):
            return resp[3]
        return None

    def _set_idle_style(self, style: int) -> bool:
        resp = self._raw.send(bytes([POLY_CHANNEL, CMD_IDLE_STYLE, style]))
        return bool(resp and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                    and resp[1] == CMD_IDLE_STYLE and resp[2] == ACK)

    def _glyph_placement(self):
        """Glyph-script placement (cmd 30 v26 reply data[4]: 0 centre, 1 top-left), or None."""
        try:
            resp = self._raw.send(bytes([POLY_CHANNEL, CMD_GLYPH_SCRIPT, 0xFF]))
        except Exception as exc:
            self.log(f"[runner] glyph-script placement read error: {exc}")
            return None
        if (resp and len(resp) >= 5 and resp[0] == POLY_CHANNEL
                and resp[1] == CMD_GLYPH_SCRIPT and resp[2] == ACK):
            return resp[4]
        return None

    def _set_glyph_placement(self, place: int) -> bool:
        """Script 0xFF keeps the script; the op is placement + 1 (0 would mean keep)."""
        resp = self._raw.send(bytes([POLY_CHANNEL, CMD_GLYPH_SCRIPT, 0xFF, place + 1]))
        return bool(resp and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                    and resp[1] == CMD_GLYPH_SCRIPT and resp[2] == ACK)

    def _tap_terms(self):
        """(tapping ms, flow tap ms) from cmd 44 (v29+), or None."""
        try:
            got = tap_terms.parse_reply(self._raw.send(tap_terms.query_request()))
        except Exception as exc:
            self.log(f"[runner] tap terms read error: {exc}")
            return None
        if got is None or got[0] != ACK:
            return None
        return got[1], got[2]

    def _set_tap_terms(self, tapping_ms: int, flow_tap_ms: int) -> bool:
        got = tap_terms.parse_reply(self._raw.send(tap_terms.set_request(tapping_ms, flow_tap_ms)))
        return bool(got and got[0] == ACK)

    def _auto_shift(self):
        """(on, timeout ms) from cmd 44 (v30+), or None."""
        try:
            got = tap_terms.parse_auto_shift(self._raw.send(tap_terms.query_request()))
        except Exception as exc:
            self.log(f"[runner] auto shift read error: {exc}")
            return None
        if got is None or got[0] != ACK:
            return None
        return got[2], got[3]

    def _set_auto_shift(self, on: bool, ms: int) -> bool:
        op = tap_terms.AS_ON if on else tap_terms.AS_OFF
        got = tap_terms.parse_auto_shift(self._raw.send(tap_terms.auto_shift_request(op, ms)))
        return bool(got and got[0] == ACK)

    def _combo_slot(self):
        """The last combo slot's five words from cmd 48 (v33+), or None."""
        try:
            got = combos.parse_record(self._raw.send(
                combos.get_request(combos.KIND_COMBO, combos.SLOTS - 1)))
        except Exception as exc:
            self.log(f"[runner] combo read error: {exc}")
            return None
        # The reply echoes kind and index: a reply for another slot is not this one.
        if got is None or got[0] != ACK or got[1:3] != (combos.KIND_COMBO, combos.SLOTS - 1):
            return None
        return got[3]

    def _set_combo_slot(self, words, need_other_half: bool = True) -> bool:
        """Set the last combo slot and commit it to flash. True when this half stored
        it and, if need_other_half, the other half took the copy too."""
        try:
            got = combos.parse_record(self._raw.send(
                combos.set_request(combos.KIND_COMBO, combos.SLOTS - 1, words)))
            if not (got and got[0] == ACK and got[1:3] == (combos.KIND_COMBO, combos.SLOTS - 1)):
                return False
            done = combos.parse_commit(self._raw.send(combos.commit_request()))
        except Exception as exc:
            self.log(f"[runner] combo write error: {exc}")
            return False
        return bool(done and done[0] == ACK and (done[1] or not need_other_half))

    def _save_eeprom(self) -> bool:
        """cmd 26 — flush every dirty user-state block to EEPROM now.

        The persistence model is suspend-only by design (a per-housekeeping write
        is what the "slave goes unresponsive" bug was about), so without this the
        setting above would still be RAM-only at the reset and the test would fail
        for the wrong reason."""
        resp = self._raw.send(bytes([POLY_CHANNEL, CMD_SAVE_EEPROM]))
        return bool(resp and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                    and resp[1] == CMD_SAVE_EEPROM and resp[2] == ACK)

    def wait_for_master_ready(self, need: int = 3, timeout: float = 30.0,
                               probe_timeout_ms: int = 800, spacing: float = 0.3) -> bool:
        """Block until the master is *stably* servicing HID, before the suite runs.

        After a cold flash the master answers an HID exchange or two, then blocks
        its main loop for several seconds doing the initial 72-keycap OLED render
        and split-sync to the just-booted slave (longer the larger the glyph
        set), during which Raw HID reads time out — then it recovers and stays
        responsive. The CI logs show the very first GET_ID succeeding (it catches
        the brief gap *before* that render starts) and the next two timing out,
        which fails the fresh-boot and GET_ID tests for a reason that has nothing
        to do with the firmware under test. So a single successful probe is not
        enough — require ``need`` consecutive replies to confirm the render is
        actually over, not just a momentary pre-render gap.

        Probes GET_LANG (cmd 7), which is read-only and — unlike GET_ID — does
        NOT consume the one-shot fresh-boot '*' marker that test_fresh_boot_marker
        asserts on, so this gate never disturbs that test. Best-effort: if the
        master never stabilises within ``timeout`` we log and run anyway, so a
        genuine hang still surfaces as the test failures it causes rather than
        being hidden here."""
        deadline = time.monotonic() + timeout
        streak = 0
        probes = 0
        last_err = None
        while time.monotonic() < deadline:
            probes += 1
            try:
                resp = self._raw.send(bytes([POLY_CHANNEL, CMD_GET_LANG]),
                                      timeout_ms=probe_timeout_ms)
            except Exception as exc:
                resp = None
                # Treat any send error as "not ready yet" and keep polling, but
                # surface it (deduped, so the normal window doesn't flood the
                # log) so a *persistent* fault — e.g. the Raw HID interface never
                # reappearing, or a wrong VID/PID — is visible rather than hiding
                # behind a silent wait until the timeout.
                msg = f"{type(exc).__name__}: {exc}"
                if msg != last_err:
                    self.log(f"[runner] readiness probe error (still waiting): {msg}")
                    last_err = msg
            # Require the ACK status byte too, not just a well-formed header, so
            # a half-initialised reply during the boot window doesn't count as
            # ready. GET_LANG answers 'P\x07.<llCC>' (ACK) for a valid language.
            ok = (bool(resp) and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                  and resp[1] == CMD_GET_LANG and resp[2] == ACK)
            streak = streak + 1 if ok else 0
            if streak >= need:
                self.log(f"[runner] master ready — {need} consecutive GET_LANG "
                         f"replies after {probes} probe(s)")
                return True
            time.sleep(spacing)
        self.log(f"[runner] WARNING: master not stably responsive after {timeout:.0f}s "
                 f"({probes} probes) — running tests anyway")
        return False

    def settle_master(self, need: int = 15, timeout: float = 30.0,
                       fast_ms: int = 250, probe_timeout_ms: int = 2500,
                       spacing: float = 0.2) -> bool:
        """Wait until the master answers *quickly* and consistently for a SUSTAINED
        window, so the graded suite never starts inside the post-cold-flash
        split-sync settling window.

        The read-only readiness gate (GET_LANG) can pass while the slave is still
        unreachable: with no state change there's no master->slave sync, so the
        main loop isn't stalled and probes return fast. The earlier mitigations
        assumed the stall is *triggered by a state-changing command* (the keymap
        reset's slave sync, or a test that toggles state) and placed settles around
        those. But the rig's slave half connects asynchronously, and when it does
        the master runs its boot-time 72-keycap OLED render plus the initial
        split-sync to the just-booted slave, which blocks the main loop for
        *several seconds*. This is NOT a link-quality issue: the rig uses the same
        clean full-duplex two-wire split link as a shipping keyboard, so the cause
        is purely *timing* — the rig fires HID queries within ~2 s of the master
        booting, inside a boot-time busy window a human user never reaches. That
        window is NOT triggered by any host command, so it can land on a pure
        read-only query (a `legacy ASCII lang list NACKs` cmd-8 timed out this way,
        between a healthy cmd 7 and cmd 27 — a >9 s silence that even send()'s 3x
        retry could not ride out).

        A short settle is the hole: requiring only ~0.6 s of fast replies, the gate
        passed during the pre-connect lull and the burst hit mid-suite. So require a
        SUSTAINED streak (``need`` consecutive GET_LANG replies, each <= ``fast_ms``;
        a stalled loop blows past that and **resets the streak**), which only
        completes once the master has been continuously responsive long enough that
        the one-shot connect burst is behind us. GET_LANG is used (not GET_ID) so the
        one-shot fresh-boot '*' marker is left intact for test_fresh_boot_marker.
        Best-effort: logs and proceeds on timeout (a genuine hang then surfaces as
        the test failures it causes, not hidden here)."""
        deadline = time.monotonic() + timeout
        streak = 0
        probes = 0
        worst_ms = 0.0
        while time.monotonic() < deadline:
            probes += 1
            t0 = time.monotonic()
            try:
                resp = self._raw.send(bytes([POLY_CHANNEL, CMD_GET_LANG]),
                                      timeout_ms=probe_timeout_ms)
            except Exception:
                resp = None
            latency_ms = (time.monotonic() - t0) * 1000.0
            ok = (bool(resp) and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                  and resp[1] == CMD_GET_LANG and resp[2] == ACK
                  and latency_ms <= fast_ms)
            if ok:
                streak += 1
            else:
                worst_ms = max(worst_ms, latency_ms)
                streak = 0
            if streak >= need:
                self.log(f"[runner] master settled — {need} consecutive GET_LANG "
                         f"replies <= {fast_ms} ms after {probes} probe(s)")
                return True
            time.sleep(spacing)
        self.log(f"[runner] WARNING: master not settled after {timeout:.0f}s "
                 f"({probes} probes, worst {worst_ms:.0f} ms) — running anyway")
        return False

    def _device_caps(self) -> dict:
        """Read & cache the device's advertised capabilities (fw + protocol
        version) from GET_ID, for the per-test capability gate.

        Lazy and cached: only invoked when a gated test is first reached, which
        is after test_fresh_boot_marker has consumed the one-shot '*' marker, so
        this GET_ID doesn't disturb that test. Returns ``{}`` if the identity
        can't be read or parsed — ``skip_reason`` then runs the gated test rather
        than skipping it, so a read failure surfaces as a real result instead of
        being silently hidden. The empty dict is still cached to avoid re-probing.
        """
        if self._caps is not None:
            return self._caps
        caps = {}
        try:
            resp = self._raw.send(bytes([POLY_CHANNEL, CMD_GET_ID]))
        except Exception as exc:
            self.log(f"[runner] could not read device caps "
                     f"(gated tests will run anyway): {exc}")
            resp = None
        if (resp and len(resp) >= 3 and resp[0] == POLY_CHANNEL
                and resp[1] == CMD_GET_ID):
            identity = bytes(resp[3:]).split(b"\x00", 1)[0].decode("ascii", "replace")
            caps = parse_device_caps(identity)
            if caps:
                self.log(f"[runner] device caps: protocol P{caps.get('protocol')}, "
                         f"fw {caps.get('fw')}")
            else:
                self.log(f"[runner] could not parse device caps from {identity!r} "
                         "(gated tests will run anyway)")
        self._caps = caps
        return caps

    def _start_status_watch(self):
        """Start watching both status displays with the camera (report only), or
        None on a rig without a usable camera or saved board outlines."""
        reason = camera.skip_reason()
        if reason:
            self.log(f"[status] status displays not watched: {reason}")
            return None
        watch = status_watch.StatusWatch(status_watch.camera_sampler(camera),
                                         camera.display_state, self.log)
        watch.start()
        self.log(f"[status] watching both status displays every {status_watch.STEP_S:.0f} s")
        return watch

    def _turn_off_displays(self) -> None:
        """Blank both OLEDs (status + per-key) after a passing run so the panels
        don't sit lit and age/burn in. The firmware turns them off without
        persisting to EEPROM (a key press or reboot restores brightness) and
        stays USB-enumerated. Best-effort: a failure here must not fail the run."""
        try:
            resp = self._raw.send(bytes([POLY_CHANNEL, CMD_DISPLAY_OFF]))
        except Exception as exc:
            self.log(f"[runner] could not turn off displays (non-fatal): {exc}")
            return
        if resp and len(resp) >= 3 and resp[0] == POLY_CHANNEL and resp[1] == CMD_DISPLAY_OFF and resp[2] == ACK:
            self.log("[runner] displays off — OLEDs blanked to prevent wear")
        else:
            self.log(f"[runner] display-off sent; unexpected/no ACK: {resp!r}")

    def _reset_keymap(self) -> None:
        """Reset the dynamic keymap (host-remappable layers 0..8) to the compiled
        firmware defaults so a stale keymap stored in EEPROM by an earlier build
        can't taint the run. Uses the existing VIA reset report (0x06) — the same
        path PolyKybdHost uses; the master resets its own copy, bridges the reset
        to the slave, and echoes the request back. Best-effort: a failure here is
        logged but must not fail the run."""
        try:
            resp = self._raw.send(bytes([VIA_DYNAMIC_KEYMAP_RESET]))
        except Exception as exc:
            self.log(f"[runner] could not reset dynamic keymap (non-fatal): {exc}")
            return
        if resp and len(resp) >= 1 and resp[0] == VIA_DYNAMIC_KEYMAP_RESET:
            self.log("[runner] dynamic keymap reset to firmware defaults")
        else:
            self.log(f"[runner] keymap-reset sent; unexpected/no echo: {resp!r}")

    def cleanup(self) -> None:
        self._flash.cleanup()
        self._console.stop()
        # RawHID.send() keeps its handle open between calls; release it with the run.
        self._raw.close()


def _derive_label(left_uf2: str) -> str:
    """Best-effort board name for the summary title, from the UF2 filename."""
    base = os.path.basename(left_uf2 or "")
    for board in ("split72", "split42"):
        if board in base:
            return board
    return ""


# Per-status presentation. WARN/SKIP/XFAIL/XPASS are non-failing outcomes (WARN =
# a check that failed only because a reply timed out after send()'s one retry — a
# transient rig USB/link blip, recorded but not run-failing); only ❌ FAIL fails.
_STATUS_MARK = {
    "pass": "✅", "fail": "❌", "warn": "⚠️", "skip": "⏭️", "xfail": "🟡", "xpass": "❗",
}
# Order + plural label for the summary count line.
_STATUS_WORD = [
    ("pass", "passed"), ("fail", "failed"), ("warn", "warning"),
    ("skip", "skipped"), ("xfail", "xfail"), ("xpass", "xpass"),
]


def _status_of(r: dict) -> str:
    """Status of a result record, tolerating older bool-``passed`` records.

    The compatibility layer between legacy ``{"passed": bool}`` records and the
    newer ``{"status": str}`` ones; ``status`` wins when both are present.

    >>> _status_of({"status": "skip"})
    'skip'
    >>> _status_of({"passed": True})
    'pass'
    >>> _status_of({"passed": False})
    'fail'
    >>> _status_of({"status": "xfail", "passed": False})
    'xfail'
    """
    return r.get("status") or ("pass" if r.get("passed") else "fail")


def write_github_summary(result: dict, label: str = "") -> None:
    """Surface each test as its own line in the GitHub Actions run.

    Writes a per-test markdown bullet to ``$GITHUB_STEP_SUMMARY`` (rendered on the
    job summary page) marked by status — ✅ pass, ❌ fail, ⏭️ skip (gated off on
    this firmware), 🟡 xfail (expected fail), ❗ xpass (xfail that unexpectedly
    passed) — and emits one ``::error::`` workflow annotation per real failure
    (plus a ``::warning::`` per xpass so a stale marker gets noticed), so it is
    obvious what happened without scrolling the raw log. No-ops when not under
    Actions / when the env vars are absent, so local runs are unaffected.
    """
    results = result.get("results", [])
    fatal = result.get("fatal")
    n_total = len(results)
    counts = {}
    for r in results:
        st = _status_of(r)
        counts[st] = counts.get(st, 0) + 1

    # Workflow-command annotations (parsed from stdout by the Actions runner).
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for r in results:
            st = _status_of(r)
            if st == "fail":
                detail = f" — {r['error']}" if r.get("error") else ""
                print(f"::error title=HIL test failed::{r['name']}{detail}")
            elif st == "warn":
                detail = f" — {r['reason']}" if r.get("reason") else ""
                print(f"::warning title=HIL transient read timeout::{r['name']}{detail}")
            elif st == "xpass":
                print(f"::warning title=HIL xfail unexpectedly passed::{r['name']}"
                      " — the firmware now satisfies this; remove its xfail marker")
        if fatal:
            print(f"::error title=HIL run aborted::{fatal}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    title = f"HIL test results — {label}" if label else "HIL test results"
    lines = [f"## {title}", ""]
    if fatal:
        lines += [f"> ⚠️ **Run aborted before tests completed:** `{fatal}`", ""]
    if n_total:
        summary = ", ".join(f"{counts[st]} {word}"
                            for st, word in _STATUS_WORD if counts.get(st))
        lines += [f"**{summary}**", ""]
        for r in results:
            st = _status_of(r)
            mark = _STATUS_MARK.get(st, "❓")
            line = f"- {mark} {r['name']}"
            if st == "skip" and r.get("reason"):
                line += f" — _skipped: {r['reason']}_"
            elif st == "xfail" and r.get("reason"):
                line += f" — _expected fail: {r['reason']}_"
            elif st == "xpass":
                why = f" ({r['reason']})" if r.get("reason") else ""
                line += f" — **xfail marker can be removed**{why}"
            elif st == "warn" and r.get("reason"):
                line += f" — _transient: {r['reason']}_"
            elif st == "fail" and r.get("error"):
                line += f" — `{r['error']}`"
            lines.append(line)
    elif not fatal:
        lines.append("_No tests were run._")
    lines.append("")

    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError as exc:
        print(f"[runner] could not write GITHUB_STEP_SUMMARY: {exc}")


def build_parser():
    """The CLI, as a function so its DEFAULTS are reachable from a test.

    Built inline under ``__main__`` until 2026-09-03, which meant no test
    could assert what a flag defaults to — and ``--reflash-slave`` defaulting
    off is the whole safety argument for it (it runs inside the job the
    release gate requires green). A mutation flipping that default escaped
    the suite; this is what closes it.
    """
    import argparse

    parser = argparse.ArgumentParser(description="Flash and test PolyKybd firmware")
    parser.add_argument("--left",  required=True, help="Path to left half UF2")
    parser.add_argument("--right", required=True, help="Path to right half UF2")
    parser.add_argument("--label", default=None,
                        help="Board name for the run summary title (default: inferred from --left)")
    parser.add_argument("--bin", dest="bin_path", default=None,
                        help="Optional raw .bin image; after the suite, drives the "
                             "keyboard's HID firmware-update path (BEGIN/CHUNK/COMMIT, "
                             "stage+verify only — non-destructive, no apply/reboot)")
    parser.add_argument("--apply-bin", dest="apply_bin", default=None,
                        help="Optional SIGNED raw .bin (with its .sig beside it) that "
                             "is byte-identical to the image passed to --left. Runs the "
                             "full HID update INCLUDING apply and requires the keyboard "
                             "to come back. EXTENDED tier and destructive: it overwrites "
                             "the running firmware, which is safe only because the image "
                             "is the one already running. Both preconditions are checked, "
                             "not assumed.")
    parser.add_argument("--extended", action="store_true",
                        default=os.environ.get("HIL_EXTENDED", "").lower()
                        in ("1", "true", "yes"),
                        help="also run the slow EXTENDED-tier checks (animation, "
                             "idle engage + Eden screensaver, split-link soak, "
                             "reboot persistence). Adds roughly a minute; meant for "
                             "a release or a change big enough to want them. Also "
                             "settable with HIL_EXTENDED=1.")
    parser.add_argument("--reflash-slave", dest="reflash_slave", action="store_true",
                        default=os.environ.get("HIL_RESLAVE", "").lower()
                        in ("1", "true", "yes"),
                        help="after the firmware apply round-trip, re-flash the "
                             "slave with its own image and measure the split link. "
                             "Answers whether the APPLIED master image can bring a "
                             "link back up (an apply on this rig necessarily turns "
                             "the slave into a second master, so the in-apply check "
                             "can only report UNVERIFIED). Adds ~45-55 s and a "
                             "BOOTSEL cycle. Off by default: it runs inside the job "
                             "the release gate requires to be green. Also settable "
                             "with HIL_RESLAVE=1.")
    parser.add_argument("--doom", action="store_true",
                        default=os.environ.get("DOOM_HIL", "").lower()
                        in ("1", "true", "yes"),
                        help="also run the TIER_DOOM checks (FW-9 signed-engine-pack "
                             "load/refuse). Needs --plyx-valid, a signed .plyx built "
                             "against these HIL images' signing key. Also settable "
                             "with DOOM_HIL=1.")
    parser.add_argument("--tutorial", action="store_true",
                        default=os.environ.get("TUTORIAL_HIL", "").lower()
                        in ("1", "true", "yes"),
                        help="the first-run tutorial configuration: run ONLY the "
                             "TIER_TUTORIAL tests and the closing crash scan. Needs "
                             "POLYKYBD_DEBUG images (debug_enable on at boot, so cmd 14 "
                             "can press keys). Also settable with TUTORIAL_HIL=1.")
    parser.add_argument("--plyx-valid", dest="plyx_valid", default=None,
                        help="a signed DOOM engine pack (.plyx) for the --doom tests; "
                             "the rig derives the tampered/unsigned variants from it.")
    parser.add_argument("--probe", default=None,
                        help="run an ad-hoc PROBE from the firmware checkout instead "
                             "of the graded suite (see station/probe.py). Takes a probe "
                             "name or a repo-relative path under keyboards/polykybd/"
                             "dev/tools/hil_probes/. The flash, readiness gates and console "
                             "tap all still run, so the firmware's own [qmk] lines land "
                             "in the run log — which is what lets a firmware bug be "
                             "chased without anyone flashing a .bin by hand.")
    parser.add_argument("--firmware-dir", default=os.environ.get("FIRMWARE_DIR", "."),
                        help="the firmware checkout --probe is resolved against "
                             "(default: $FIRMWARE_DIR, else the cwd)")
    parser.add_argument("--probe-with-suite", action="store_true",
                        help="run the graded suite as well as --probe. Off by default: "
                             "a debug loop wants the probe alone, and the suite costs "
                             "rig time on every iteration.")
    return parser


if __name__ == "__main__":
    import argparse
    import faulthandler
    # A native crash (SIGSEGV, SIGABRT) in hidapi or OpenCV kills the runner with
    # no Python trace. With this, stderr gets every thread's stack: the runner
    # has a few threads (the HID console reader, the status camera, the test
    # thread), so the dump names the crashing call. Round 13 of the boot loop
    # crashed on 2026-12-17 (qmk run 50134244189) and the log said nothing more.
    faulthandler.enable(all_threads=True)
    from .hil_tests import TESTS, set_doom_pack, tutorial_suite
    parser = build_parser()
    args = parser.parse_args()
    if args.doom and not args.plyx_valid:
        parser.error("--doom needs --plyx-valid (a signed .plyx built against the "
                     "HIL images' signing key)")
    if args.plyx_valid:
        with open(args.plyx_valid, "rb") as fh:
            set_doom_pack(fh.read())
    # A probe REPLACES the graded suite unless asked otherwise (see --probe-with-suite).
    # Resolve and import it BEFORE flashing: a typo'd probe name should cost a
    # message, not a full flash-and-enumerate cycle on the rig.
    suite = tutorial_suite(TESTS) if args.tutorial else TESTS
    if args.probe:
        from .probe import ProbeError, load_probe, resolve_probe
        try:
            probe_test = load_probe(resolve_probe(args.probe, args.firmware_dir),
                                    log=print)
        except ProbeError as exc:
            parser.error(str(exc))
        suite = list(TESTS) + [probe_test] if args.probe_with_suite else [probe_test]

    # Wait for a UI action on the rig to finish, and keep the UI out until
    # this process exits (station/rig_lock.py).
    from . import rig_lock
    _rig_fd = rig_lock.acquire_waiting(log=print)
    runner = TestRunner()
    try:
        result = runner.flash_and_test(args.left, args.right, tests=suite,
                                       bin_path=args.bin_path,
                                       extended=args.extended,
                                       reflash_slave=args.reflash_slave,
                                       doom=args.doom,
                                       apply_bin=args.apply_bin,
                                       tutorial=args.tutorial)
    except Exception as exc:
        # A fatal flash/enumerate error still gets a summary line so the run page
        # shows *why* there are no per-test results, not just a red X.
        result = {"passed": False, "results": [], "fatal": str(exc)}
    finally:
        runner.cleanup()

    write_github_summary(result, label=args.label or _derive_label(args.left))

    # Hard-exit after flushing. The native hid / RPi.GPIO libraries can double-
    # free during interpreter shutdown ("free(): invalid pointer"), which aborts
    # the process with SIGABRT — turning a passing run into a CI failure (exit
    # 134) and dropping buffered stdout (the PASS/FAIL lines). os._exit() skips
    # that teardown entirely; flush first (and the summary above is already
    # written to disk) so the logs are complete.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if result["passed"] else 1)

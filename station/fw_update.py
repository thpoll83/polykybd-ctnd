# SPDX-License-Identifier: GPL-2.0-only
"""HID firmware-update (stage + verify) client for the HIL rig.

UF2 flashing never uses the keyboard's own HID update path, the one users hit
from PolyKybdHost and the most timing-sensitive split-link code (hence
SPLIT_MAX_CONNECTION_ERRORS 200). This module drives it.

**Stage + verify** only: ``BEGIN -> N*CHUNK -> COMMIT``. COMMIT checks the CRC32
of the staged image but does not activate it, so the keyboard keeps its
firmware. :func:`apply_staged` (FW_UP_APPLY) is separate and destructive.

Protocol mirrors PolyKybdHost ``polyhost/device/hid_fw_up.py`` and the firmware
``keyboards/polykybd/lib/fw_update/hid_fw_up.c``.
"""
import binascii
import re
import struct
import os
import termios
import time
from typing import Callable

import hid

from . import bulk_pipe, usb_midi

from .hid import _find_path, _frame, open_device
from .config import QMK_VENDOR_ID, QMK_PRODUCT_ID, HID_RAW_USAGE_PAGE, HID_RAW_USAGE

HID_POLYKYBD          = 0x50   # ord('P')
CMD_FW_UP_BEGIN       = 0x40
CMD_FW_UP_CHUNK       = 0x41
CMD_FW_UP_COMMIT      = 0x42
CMD_FW_UP_APPLY       = 0x44   # install the staged image on both halves and reboot
CMD_FW_UP_GET_VERSION = 0x43
CMD_FW_UP_SIGNATURE   = 0x45   # FW-2: 64-byte Ed25519 signature, two 32-byte halves

FW_UP_CHUNK_SIZE  = 56
FW_UP_VERSION_LEN = 16
FW_SIG_LEN        = 64
ACK   = ord(".")
NACK  = ord("!")
# FW-2 COMMIT statuses beyond ACK/NACK: '?' = the keyboard is showing its
# ACCEPT/REJECT keycap prompt for an unsigned image, 'S' = refused as unsigned
# (kept distinct from NACK's "staged CRC mismatch" so a refusal is not misread as
# a corrupt transfer).
AWAITING_CONFIRM  = ord("?")
REFUSED_UNSIGNED  = ord("S")
BUSY  = ord("~")   # BEGIN: still erasing — re-poll


class _FwLink:
    """A persistent Raw HID handle that can reopen itself across a USB dropout.

    The master tears USB down during its staging erase, and the path can change
    after re-enumeration, so the handle is reacquired by path.
    """

    def __init__(self, vid: int, pid: int):
        self._vid = vid
        self._pid = pid
        self._dev = None
        self.last_error = None   # last hid.Device() failure, surfaced on hard failure

    def is_open(self) -> bool:
        return self._dev is not None

    def open(self, timeout_s: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            path = _find_path(self._vid, self._pid, HID_RAW_USAGE_PAGE, HID_RAW_USAGE)
            if path is not None:
                try:
                    self._dev = open_device(path)
                    return True
                except Exception as exc:
                    # During fw-update the device is legitimately absent for
                    # stretches (USB torn down across the erase), so logging every
                    # attempt would spam. Keep the last error so a *hard* failure
                    # (open() returns False) can report why, not just "timed out".
                    self.last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.2)
        return False

    def close(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    def drain(self, max_reports: int = 64) -> int:
        """Discard the input reports queued on this handle; returns how many.

        hidraw gives every input report to EVERY open handle, so a reply to a
        RawHID.send() made meanwhile is queued here too. Call after such a send
        and before the first xfer()."""
        if self._dev is None:
            return 0
        drained = 0
        try:
            while drained < max_reports and self._dev.read(64, timeout=0):
                drained += 1
        except Exception:
            self.close()
        return drained

    def read_reply(self, cmd: int, timeout_ms: int) -> tuple[bytes | None, int]:
        """(the next 'P' reply to ``cmd``, how many other reports came first).

        None after ``timeout_ms``. A report for another command is a late reply:
        counted and skipped."""
        if self._dev is None:
            return None, 0
        deadline = time.monotonic() + timeout_ms / 1000.0
        skipped = 0
        try:
            while True:
                left_ms = int((deadline - time.monotonic()) * 1000)
                if left_ms <= 0:
                    return None, skipped
                chunk = self._dev.read(64, timeout=left_ms)
                if not chunk:
                    return None, skipped
                reply = bytes(chunk)
                if len(reply) >= 2 and reply[0] == HID_POLYKYBD and reply[1] == cmd:
                    return reply, skipped
                skipped += 1
        except Exception:
            self.close()
            return None, skipped

    def xfer_cmd(self, payload: bytes, timeout_ms: int) -> tuple[bytes | None, int]:
        """Write one report, then :meth:`read_reply` for its command byte."""
        if self._dev is None:
            return None, 0
        try:
            self._dev.write(_frame(payload))
        except Exception:
            self.close()
            return None, 0
        return self.read_reply(payload[1], timeout_ms)

    def xfer(self, payload: bytes, timeout_ms: int) -> bytes | None:
        """Write one report and read one reply. Returns None on timeout/error
        and drops the handle so the caller can reopen()."""
        if self._dev is None:
            return None
        try:
            self._dev.write(_frame(payload))
            chunk = self._dev.read(64, timeout=timeout_ms)
            return bytes(chunk) if chunk else None
        except Exception:
            self.close()
            return None


# The GET_ID reply is one compile-time literal (hid_com.c: "P\x06." POLY_KB_NAME
# " " FW_VERSION " P" PROTOCOL_VERSION " HW" ...), so it is in the .bin. Reading
# it lets stage_and_verify check that the keyboard runs this build.
_IMAGE_CAPS_RE = re.compile(rb"(Split\d+) (\d+(?:\.\d+)*[\w.\-]*) P(\d+) HW(\d+)")


def caps_from_image(image: bytes) -> dict | None:
    """Extract ``{'board','fw','protocol'}`` from the GET_ID literal inside a .bin.

    ``None`` when not found, so the caller skips the comparison.

    >>> caps_from_image(b"junk...Split72 0.15.5 P12 HW1 ...more")
    {'board': 'Split72', 'fw': '0.15.5', 'protocol': 12}
    >>> caps_from_image(b"nothing to see here") is None
    True
    """
    m = _IMAGE_CAPS_RE.search(image or b"")
    if not m:
        return None
    return {"board": m.group(1).decode("ascii", "replace"),
            "fw": m.group(2).decode("ascii", "replace"),
            "protocol": int(m.group(3))}


# COMMIT relays to the other half, then checks the CRC and the signature: about
# 1 s on the rig (2026-12-11). Two runs got no reply within this timeout at all.
COMMIT_TIMEOUT_MS = 8000
# After a COMMIT timeout: how much longer to listen for a late reply, so a slow
# COMMIT can be told from one whose reply was lost.
COMMIT_LATE_WAIT_MS = 20000


def _status_text(reply: bytes | None) -> str:
    """'ACK', 'NACK', 'no reply' or the status byte of one reply. Pure."""
    if not reply or len(reply) < 3:
        return "no reply"
    if reply[2] == ACK:
        return "ACK"
    if reply[2] == NACK:
        return "NACK"
    return f"status {reply[2]:#04x}"


def _diagnose_commit_silence(link: _FwLink, log: Callable[[str], None],
                             sent: float) -> None:
    """After a COMMIT without a reply: listen ``COMMIT_LATE_WAIT_MS`` longer for a
    late one, then ask FW_UP_GET_VERSION (no side effects) whether the master still
    answers. COMMIT is not re-sent: it would run the other half's finalize again.

    Runs 47494566038 and 48739795626 timed out here; passing COMMITs answer in ~1 s."""
    if not link.is_open() and not link.open(timeout_s=5.0):
        log("  COMMIT diagnosis: the raw HID interface is gone (the keyboard "
            "re-enumerated or reset)")
        return
    late, skipped = link.read_reply(CMD_FW_UP_COMMIT, COMMIT_LATE_WAIT_MS)
    waited = time.monotonic() - sent
    if late is not None:
        log(f"  COMMIT diagnosis: a late reply came {waited:.1f} s after the request: "
            f"{_status_text(late)}" + (f", after {skipped} other report(s)" if skipped else ""))
    else:
        log(f"  COMMIT diagnosis: no reply {waited:.1f} s after the request"
            + (f" ({skipped} report(s) for other commands)" if skipped else ""))
    if not link.is_open() and not link.open(timeout_s=5.0):
        log("  COMMIT diagnosis: the raw HID interface is gone after the wait")
        return
    ver, skipped = link.xfer_cmd(bytes([HID_POLYKYBD, CMD_FW_UP_GET_VERSION]), timeout_ms=2000)
    if ver is None:
        log("  COMMIT diagnosis: FW_UP_GET_VERSION got no reply either: the master "
            "does not answer raw HID")
    else:
        log(f"  COMMIT diagnosis: FW_UP_GET_VERSION answered {_status_text(ver)}: "
            "the master answers raw HID"
            + (", so the COMMIT reply was lost or never sent" if late is None else ""))


def _get_version(link: _FwLink, log: Callable[[str], None]) -> dict | None:
    reply = link.xfer(bytes([HID_POLYKYBD, CMD_FW_UP_GET_VERSION]), timeout_ms=5000)
    if (reply is None or len(reply) < 3 + FW_UP_VERSION_LEN + 8
            or reply[0] != HID_POLYKYBD or reply[1] != CMD_FW_UP_GET_VERSION
            or reply[2] != ACK):
        return None
    version = bytes(reply[3:3 + FW_UP_VERSION_LEN]).rstrip(b"\x00").decode("utf-8", "replace")
    size = struct.unpack_from("<I", bytes(reply), 3 + FW_UP_VERSION_LEN)[0]
    crc  = struct.unpack_from("<I", bytes(reply), 3 + FW_UP_VERSION_LEN + 4)[0]
    return {"version": version, "size": size, "crc": crc}


def running_version(vid: int = QMK_VENDOR_ID, pid: int = QMK_PRODUCT_ID,
                    timeout_s: float = 3.0) -> dict | None:
    """FW_UP_GET_VERSION (cmd 0x43) from the running keyboard: {"version",
    "size", "crc"}, or None when it is not reachable. Read-only."""
    link = _FwLink(vid, pid)
    if not link.open(timeout_s=timeout_s):
        return None
    try:
        return _get_version(link, lambda _m: None)
    finally:
        link.close()


def missing_keyboard_hint(vid: int = QMK_VENDOR_ID, pid: int = QMK_PRODUCT_ID,
                          sys_usb: str = usb_midi.SYS_USB) -> str:
    """Why no Raw HID interface was found, from what sysfs shows on USB.

    BOOTSEL needs a UF2 flash; a keyboard without the interface runs a build
    without Raw HID; no keyboard means USB power off or a hang."""
    boot = len(usb_midi.keyboard_devices(sys_usb, "2e8a", "0003"))
    kbd = len(usb_midi.keyboard_devices(sys_usb, f"{vid:04x}", f"{pid:04x}"))
    if boot:
        return (f"{boot} half(s) sit in BOOTSEL (RP2040 bootrom on USB): "
                "flash a .uf2 first (Test tab)")
    if kbd:
        return ("the keyboard is on USB but has no Raw HID interface: "
                "the running build may not enable Raw HID")
    return ("no PolyKybd on USB: check that the left (master) USB port is on "
            "(Hardware tab), or reset the left half")


def _sign_and_commit(link: _FwLink, log: Callable[[str], None], bin_path: str,
                     require_signed: bool) -> bool:
    """FW_UP_SIGNATURE (when a .sig is beside the image), then FW_UP_COMMIT.
    Returns what stage_and_verify returns. Split out so the caller can open a
    console window around exactly this part."""
    # -- FW_UP_SIGNATURE (FW-2): send it when the build shipped one. --
    # Mirrors PolyKybdHost: a detached <bin>.sig next to the image, 64 raw
    # Ed25519 bytes, in two 32-byte halves (64 don't fit one report).
    signed = False
    sig_path = bin_path + ".sig"
    if os.path.exists(sig_path):
        with open(sig_path, "rb") as fh:
            sig = fh.read()
        if len(sig) == FW_SIG_LEN:
            half = FW_SIG_LEN // 2
            answers = []
            for part in (0, 1):
                reply, skipped = link.xfer_cmd(
                    bytes([HID_POLYKYBD, CMD_FW_UP_SIGNATURE, part])
                    + sig[part * half:part * half + half], timeout_ms=2000)
                answers.append(_status_text(reply)
                               + (f" after {skipped} other report(s)" if skipped else ""))
            signed = True
            log("  signature sent (detached .sig found beside the image): "
                f"part 0 {answers[0]}, part 1 {answers[1]}")
        else:
            log(f"  ignoring {os.path.basename(sig_path)} — "
                f"expected {FW_SIG_LEN} bytes, got {len(sig)}")
    else:
        log("  no .sig beside the image — staging UNSIGNED")

    # -- COMMIT: verify the keyboard's accumulated CRC32. No apply/reboot. --
    sent = time.monotonic()
    reply, skipped = link.xfer_cmd(bytes([HID_POLYKYBD, CMD_FW_UP_COMMIT]),
                                   timeout_ms=COMMIT_TIMEOUT_MS)
    if skipped:
        log(f"  COMMIT: skipped {skipped} report(s) for other commands before its reply")
    if reply is None or len(reply) < 3:
        log("  FAIL: FW_UP_COMMIT — no reply")
        _diagnose_commit_silence(link, log, sent)
        return False

    if reply[2] == ACK:
        log("  COMMIT ok — staged image CRC verified on the keyboard (not applied)")
        return True

    # ⚠️ A non-ACK here is NOT necessarily a CRC failure. Since FW-2 (qmk #184)
    # an unsigned image puts an ACCEPT/REJECT prompt on the keycaps and COMMIT
    # answers AWAITING_CONFIRM ('?'). The rig CANCELS it (COMMIT with 'x'); the
    # firmware then answers REFUSED_UNSIGNED ('S').
    if reply[2] == AWAITING_CONFIRM:
        log("  COMMIT: keyboard is asking for physical ACCEPT/REJECT (unsigned "
            "image) — cancelling the prompt, the rig cannot press a key")
        reply = link.xfer(bytes([HID_POLYKYBD, CMD_FW_UP_COMMIT, ord('x')]),
                          timeout_ms=8000)
        if reply is None or len(reply) < 3:
            log("  FAIL: FW_UP_COMMIT (cancel) — no reply")
            return False

    # CI builds are unsigned, so a refusal is the correct outcome here: BEGIN,
    # every CHUNK and the split link have already been exercised.
    if not signed:
        if require_signed:
            log(f"  FAIL: COMMIT refused (status {reply[2]:#04x}) — this image is "
                "UNSIGNED and the keyboard enforces FW_REQUIRE_SIGNATURE, so it can "
                "never be applied. The apply test needs an image signed with an "
                "ephemeral key (the build-doom pattern), not the production key.")
            return False
        log(f"  COMMIT refused (status {reply[2]:#04x}) — expected for an UNSIGNED "
            "image on a firmware built with FW_REQUIRE_SIGNATURE. Staging path "
            "itself is verified: all chunks delivered and the keyboard answered.")
        return True

    log(f"  FAIL: FW_UP_COMMIT NACK (status {reply[2]:#04x}) — a SIGNED image was "
        "refused, so this is a real staged-CRC or signature-verification failure")
    return False


def stage_and_verify(bin_path: str, log: Callable[[str], None],
                     vid: int = QMK_VENDOR_ID, pid: int = QMK_PRODUCT_ID,
                     require_signed: bool = False,
                     on_begin: Callable[[], None] | None = None,
                     require_identity: bool = False,
                     before_commit: Callable[[], None] | None = None,
                     after_commit: Callable[[], None] | None = None) -> bool:
    """Run BEGIN -> CHUNK* -> COMMIT for ``bin_path`` against the live keyboard.

    Returns True iff COMMIT ACKs (the keyboard's accumulated CRC matched the
    image we streamed). Non-destructive: no APPLY, no reboot.

    ``require_signed``: an unsigned refusal is not a pass (the apply test sets it;
    an image the keyboard refuses is never installed).

    ``require_identity``: refuse an image without a GET_ID literal instead of
    skipping the version check ("Measure phase now" sets it).

    ``on_begin`` runs after BEGIN succeeded, when both halves show the flash cue.
    ``before_commit`` runs after the last chunk, ``after_commit`` after COMMIT
    whatever its result; the runner opens the console in between (COMMIT has
    failed with no reply 9 times, docs/RIG_INCIDENTS.md). Exceptions in the
    callbacks are logged and change nothing.
    """
    try:
        with open(bin_path, "rb") as f:
            fw = f.read()
    except OSError as exc:
        log(f"  FAIL: cannot read firmware image {bin_path!r}: {exc}")
        return False

    fw_size = len(fw)
    if fw_size < 264:
        log(f"  FAIL: image too small ({fw_size} bytes) to be an RP2040 .bin")
        return False
    fw_crc = binascii.crc32(fw) & 0xFFFFFFFF
    total_chunks = (fw_size + FW_UP_CHUNK_SIZE - 1) // FW_UP_CHUNK_SIZE
    log(f"  staging {fw_size} bytes ({fw_size // 1024} KB), CRC32 0x{fw_crc:08X}, "
        f"{total_chunks} chunks")

    link = _FwLink(vid, pid)
    if not link.open():
        why = f" (last error: {link.last_error})" if link.last_error else ""
        log(f"  FAIL: Raw HID interface not found{why}")
        try:
            log(f"  {missing_keyboard_hint(vid, pid)}")
        except Exception as exc:   # a hint must never hide the failure above
            log(f"  (could not read USB devices: {exc})")
        return False
    try:
        running = _get_version(link, log)
        if running:
            log(f"  running firmware: {running['version']!r} "
                f"(size {running['size']}, crc 0x{running['crc']:08X})")
        else:
            log("  FW_UP_GET_VERSION (cmd 0x43) did not answer — the host's "
                "`polyctl fw version` reads exactly this")
            return False

        # The running version must match the version compiled into this image;
        # otherwise the flash did not take (the UF2 names carry no version).
        # ⚠️ The running image is the HIL build and this .bin the plain one: same
        # FW_VERSION, but fw_size/fw_crc differ. Do not compare those.
        image_caps = caps_from_image(fw)
        if image_caps is None and require_identity:
            log("  FAIL: no GET_ID literal in the image, so it cannot be checked "
                "against the running build — refusing to stage it")
            return False
        if image_caps is None:
            log("  (no GET_ID literal in the image — skipping the version "
                "cross-check)")
        elif image_caps["fw"] != running["version"]:
            log(f"  FAIL: the keyboard is running {running['version']!r} but this "
                f"image is {image_caps['fw']!r} ({image_caps['board']}, "
                f"P{image_caps['protocol']}). The rig is not running the build "
                "under test — a flash that did not take, or the wrong artifact")
            return False
        else:
            log(f"  version cross-check ok — device and image both "
                f"{running['version']} (P{image_caps['protocol']})")

        # -- BEGIN: erase staging on both halves. '.' ready / '~' erasing / '!'
        #    error / no reply (master tore USB down during its erase -> reopen). --
        begin = bytes([HID_POLYKYBD, CMD_FW_UP_BEGIN]) + struct.pack("<II", fw_size, fw_crc)
        deadline = time.monotonic() + 90.0
        timeout_ms = 15000   # first send covers the master's ~6 s synchronous erase
        ready = False
        last_busy = False   # the last reply was '~': the master waits for the slave's erase
        while not ready:
            if time.monotonic() > deadline:
                if last_busy:
                    log("  FAIL: FW_UP_BEGIN timed out (>90 s erasing): the slave half never "
                        "confirmed its erase. Check that the right half runs (its LEDs light) "
                        "and the split cable.")
                else:
                    log("  FAIL: FW_UP_BEGIN timed out (>90 s erasing)")
                return False
            reply = link.xfer(begin, timeout_ms)
            timeout_ms = 5000
            last_busy = bool(reply) and len(reply) >= 3 and reply[2] == BUSY
            if reply is None or len(reply) < 3:
                # No reply: either the master tore USB down during its synchronous
                # staging erase (handle now dead -> reopen by path), or it's simply
                # still busy (handle alive -> just re-poll).
                if not link.is_open():
                    log("  BEGIN: USB dropped during master erase; reopening…")
                    if not link.open():
                        why = f" (last error: {link.last_error})" if link.last_error else ""
                        log(f"  FAIL: keyboard did not re-enumerate after BEGIN erase{why}")
                        return False
                else:
                    log("  BEGIN: no reply yet (still erasing); re-polling…")
                    time.sleep(0.3)
                continue
            if reply[2] == ACK:
                ready = True
            elif reply[2] == BUSY:
                time.sleep(0.3)   # slave still erasing; let the split loop run
            else:
                log("  FAIL: FW_UP_BEGIN NACK — slave half could not be prepared "
                    "(disconnected / old firmware?)")
                return False
        log("  BEGIN ok — staging erased on both halves")
        if on_begin is not None:
            try:
                on_begin()
            except Exception as exc:
                log(f"  (on_begin hook failed: {exc})")

        # -- CHUNKs over the bulk pipe when the firmware has one (protocol 2+),
        #    else over HID. A pipe that stops hands the rest to HID from the
        #    keyboard's cursor; the firmware only requires the cursor, not a
        #    chunk boundary. --
        offset = 0
        rewinds = 0
        pipe_reason = bulk_pipe.fw_chunk_skip_reason()
        if pipe_reason is None:
            port = bulk_pipe.find_port()
            t0 = time.monotonic()
            # A port that vanished, cannot be opened, or raises mid-stream is a
            # stopped pipe: HID continues from offset 0, and the keyboard ACKs
            # every chunk behind its cursor as a duplicate.
            try:
                if port is None:
                    raise OSError("CDC port vanished before the stream")
                fd = bulk_pipe.open_raw(port)
                try:
                    pipe = bulk_pipe.Pipe(fd)
                    ok, offset, why = bulk_pipe.stream_firmware(pipe, fw, log=log)
                finally:
                    os.close(fd)
            except (OSError, termios.error) as exc:
                ok, offset, why = False, 0, f"pipe error: {exc}"
            dt = time.monotonic() - t0
            if ok:
                log(f"  all {fw_size} bytes staged over the bulk pipe ({port}) in {dt:.1f} s "
                    f"({fw_size / 1024 / dt if dt > 0 else 0:.0f} KB/s, "
                    f"{bulk_pipe.FW_CHUNK_MAX}-byte frames)")
            else:
                log(f"  bulk pipe stopped at {offset} of {fw_size} bytes after {dt:.1f} s ({why}); "
                    "continuing over HID")
        else:
            log(f"  chunks over HID ({pipe_reason})")

        # -- CHUNK x N over HID. ACK '.' advances; NACK '!' may carry a resume
        #    offset (bytes 3..6) — rewind to it; otherwise back off and re-send. --
        CHUNK_TIMEOUT = 8000
        CHUNK_ATTEMPTS = 8
        MAX_REWINDS = 200
        attempts = 0
        while offset < fw_size:
            i = offset // FW_UP_CHUNK_SIZE
            raw = fw[offset:offset + FW_UP_CHUNK_SIZE]
            padded = raw + b"\xff" * (FW_UP_CHUNK_SIZE - len(raw))
            pkt = bytes([HID_POLYKYBD, CMD_FW_UP_CHUNK]) + struct.pack("<I", offset) + padded
            reply = link.xfer(pkt, CHUNK_TIMEOUT)

            if reply is not None and len(reply) >= 3 and reply[2] == ACK:
                attempts = 0
                offset += len(raw)
                if (i + 1) % 500 == 0 or offset >= fw_size:
                    log(f"  chunk {i + 1}/{total_chunks} ({offset // 1024} KB)")
                continue

            resume = (struct.unpack_from("<I", bytes(reply), 3)[0]
                      if reply is not None and len(reply) >= 7 else 0)
            if (reply is not None and len(reply) >= 7 and reply[2] == NACK
                    and 0 < resume < offset and rewinds < MAX_REWINDS):
                rewinds += 1
                attempts = 0
                offset = resume
                log(f"  halves resynced — rewinding to chunk {offset // FW_UP_CHUNK_SIZE + 1} "
                    f"(offset {resume}, resync {rewinds})")
                time.sleep(0.05)
                continue

            attempts += 1
            if attempts >= CHUNK_ATTEMPTS:
                why = "rejected" if reply is not None else "no reply"
                log(f"  FAIL: chunk at offset {offset} {why} after {CHUNK_ATTEMPTS} attempts")
                return False
            if not link.is_open() and not link.open():
                why = f" (last error: {link.last_error})" if link.last_error else ""
                log(f"  FAIL: lost the keyboard mid-stream and it did not re-enumerate{why}")
                return False
            time.sleep(min(0.05 * (2 ** (attempts - 1)), 1.0))

        log(f"  all {fw_size} bytes delivered "
            f"({rewinds} HID resync rewind(s)) — verifying CRC…")

        if before_commit is not None:
            try:
                before_commit()
            except Exception as exc:  # noqa: BLE001 — diagnostics must not stop the staging
                log(f"  before_commit hook failed (continuing): {exc}")
        try:
            return _sign_and_commit(link, log, bin_path, require_signed)
        finally:
            if after_commit is not None:
                try:
                    after_commit()
                except Exception as exc:  # noqa: BLE001
                    log(f"  after_commit hook failed: {exc}")
    finally:
        link.close()


def apply_staged(log: Callable[[str], None],
                 vid: int = QMK_VENDOR_ID, pid: int = QMK_PRODUCT_ID) -> bool:
    """Send FW_UP_APPLY (cmd 0x44) — install the staged image and reboot.

    ⚠️ Destructive. Safe only because the caller verified the staged image equals
    the running one (:func:`station.uf2.uf2_to_bin` and the runner's guard). Any
    other image makes both halves master until the next UF2 flash.

    Returns True if the keyboard acknowledged. A missing reply is NOT a failure:
    the board may reset first. The re-enumeration check judges the outcome.
    """
    link = _FwLink(vid, pid)
    if not link.open(timeout_s=10.0):
        log("  FAIL: FW_UP_APPLY — the keyboard is not open")
        return False
    try:
        reply = link.xfer(bytes([HID_POLYKYBD, CMD_FW_UP_APPLY]), timeout_ms=3000)
        if reply is None:
            log("  FW_UP_APPLY sent, no reply — expected, the board reboots on the "
                "spot. The re-enumeration check decides this one.")
            return True
        if len(reply) >= 3 and reply[2] == NACK:
            log("  FAIL: FW_UP_APPLY NACKed — no valid staged image, or this build "
                "has FW_UP_INAPP_APPLY=no")
            return False
        log("  FW_UP_APPLY acknowledged — the keyboard is installing and rebooting")
        return True
    finally:
        link.close()

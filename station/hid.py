# SPDX-License-Identifier: GPL-2.0-only
import threading
import time
from typing import Callable

import hid

from .config import (
    QMK_VENDOR_ID, QMK_PRODUCT_ID,
    HID_CONSOLE_USAGE_PAGE, HID_CONSOLE_USAGE,
    HID_RAW_USAGE_PAGE, HID_RAW_USAGE,
)

# The `hid` package (apmorton/pyhidapi) binds libhidapi's hidraw backend, which
# fills usage_page/usage in hid.enumerate(). The `hidapi` package's libusb
# backend leaves them 0, so enumeration by usage finds nothing. Open with
# hid.Device(path=...).


# ⚠️ ONE lock for every libhidapi call that touches process-wide state. The
# hidraw backend has one global error string: hid_enumerate() and hid_open_path()
# reallocate it and `hid` reads it via hid_error(NULL) after a failed open. Two
# threads doing that is a double free. HIDConsole's reopen and RawHID.send()'s
# polling both do it across every reboot (SIGSEGV, exit 139, qmk run 42829271627
# attempt 2, 2026-11-10). Per-handle calls (read, write, close) stay unlocked.
_HIDAPI_GLOBAL_LOCK = threading.Lock()


def _enumerate(vendor_id: int, product_id: int) -> list:
    """hid.enumerate(), serialised with every other enumerate and open."""
    with _HIDAPI_GLOBAL_LOCK:
        return list(hid.enumerate(vendor_id, product_id))


def open_device(path: bytes):
    """hid.Device(path=...), serialised with every other enumerate and open.
    Raises what hid.Device raises."""
    with _HIDAPI_GLOBAL_LOCK:
        return hid.Device(path=path)


def _find_path(vendor_id: int, product_id: int, usage_page: int, usage: int) -> bytes | None:
    for d in _enumerate(vendor_id, product_id):
        if d["usage_page"] == usage_page and d["usage"] == usage:
            return d["path"]
    return None


def _frame(data: bytes) -> bytes:
    """Wrap a command payload as the 65-byte numbered Raw HID report we write:
    report id ``0x00`` + the 64-byte data block, zero-padded. Rejects an
    oversized payload with a clear message.
    """
    if len(data) > 64:
        raise ValueError(f"raw HID payload too large: {len(data)} > 64 bytes")
    return bytes([0x00]) + data + bytes(64 - len(data))


def enumerate_raw_interfaces(
    vendor_id: int = QMK_VENDOR_ID, product_id: int = QMK_PRODUCT_ID
) -> list[dict]:
    """Return every enumerated Raw HID interface for the PolyKybd VID/PID.

    On the rig the slave calls usb_disconnect(), so a correct pair exposes one
    interface. More than one means both halves are master.
    """
    return [
        d
        for d in _enumerate(vendor_id, product_id)
        if d["usage_page"] == HID_RAW_USAGE_PAGE and d["usage"] == HID_RAW_USAGE
    ]


class HIDConsole:
    """Reads QMK's built-in HID console output (equivalent to hid-listen)."""

    # Consecutive read errors before the handle is treated as dead rather than
    # hiccuping, and how long to wait between reopen attempts.
    _REOPEN_AFTER_ERRORS = 5
    _REOPEN_POLL_S = 0.5
    # Comfortably above the loop's own worst-case wait (a 200 ms read plus one
    # _REOPEN_POLL_S), but see stop() for why it is not treated as a guarantee.
    _STOP_JOIN_S = 2.0

    def __init__(self, vendor_id: int = QMK_VENDOR_ID, product_id: int = QMK_PRODUCT_ID):
        self._vid = vendor_id
        self._pid = product_id
        self._dev = None
        self._thread: threading.Thread | None = None
        self._running = False
        # Handles stop() declined to close because the reader was still alive.
        # Non-zero means a reader thread overran its join — worth knowing, since
        # the alternative to leaking was aborting the process.
        self.abandoned_handles = 0

    def start(self, callback: Callable[[str], None]) -> None:
        path = _find_path(self._vid, self._pid, HID_CONSOLE_USAGE_PAGE, HID_CONSOLE_USAGE)
        if path is None:
            raise RuntimeError("QMK HID console not found — is the keyboard plugged in?")
        self._dev = open_device(path)
        self._running = True
        self._thread = threading.Thread(target=self._loop, args=(callback,), daemon=True)
        self._thread.start()

    def _loop(self, callback: Callable[[str], None]) -> None:
        """Read forever, REOPENING the handle when the keyboard re-enumerates.

        ⚠️ Without the reopen the reader dies silently at the first reboot (the
        hidraw node disappears). That is why the apply test's banner check
        (``last self-apply COMPLETED`` / ``written image MATCHED``) never fired in
        the 0.17.4 and 0.18.0 apply runs.

        The reopen needs ``_REOPEN_AFTER_ERRORS`` consecutive failures, then a
        poll, so a momentary USB error does not reopen during normal traffic.
        (``RawHID`` reopens its own handle only when a write fails.)

        Lines printed while the device is away are lost and always will be: the
        firmware drops console output nobody is draining.
        """
        errors = 0
        while self._running:
            dev = self._dev
            try:
                data = dev.read(64, timeout=200) if dev is not None else None
                errors = 0
                if data:
                    msg = bytes(data).rstrip(b"\x00").decode("utf-8", errors="replace")
                    if msg.strip():
                        callback(msg)
            except Exception:
                errors += 1
                if errors >= self._REOPEN_AFTER_ERRORS:
                    self._reopen()
                    errors = 0
                else:
                    time.sleep(0.1)
            if dev is None:
                self._reopen()

    def _reopen(self) -> None:
        """Close the dead handle and try to acquire a fresh one.

        Reader thread ONLY: ``stop()`` touches ``_dev`` only after this thread
        has ended, so the two closes cannot race.
        """
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
        time.sleep(self._REOPEN_POLL_S)
        if not self._running:
            return
        try:
            path = _find_path(self._vid, self._pid,
                              HID_CONSOLE_USAGE_PAGE, HID_CONSOLE_USAGE)
            if path is not None:
                self._dev = open_device(path)
        except Exception:
            self._dev = None

    def stop(self) -> None:
        """Stop the reader thread and close the device, in that order."""
        self._running = False
        # Join the reader thread BEFORE closing the device: closing a hidapi
        # handle during a read is a use-after-free in the hidraw backend
        # ("free(): invalid pointer", SIGABRT, exit 134), which turned green HIL
        # runs red. The read timeout is 200 ms; join with a margin.
        #
        # ⚠️ A TIMED join is not a guarantee: the callback runs on the reader
        # thread (a SocketIO emit in the UI) and `_reopen` sleeps and enumerates.
        # So when the thread is still alive the handle is ABANDONED, not closed:
        # one leaked fd against SIGABRT. The thread is a daemon. (CodeRabbit,
        # ctnd#86.)
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._STOP_JOIN_S)
            if thread.is_alive():
                self.abandoned_handles += 1
                return
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None


# hidraw keeps 64 reports per open handle, so a drain longer than that only means
# reports are still arriving; stop there rather than loop.
_DRAIN_MAX_REPORTS = 64


def _answers(report: bytes, reply: bytes) -> bool:
    """Whether ``reply`` can be the answer to the framed ``report``. A 'P'
    request is answered by a 'P' reply with the same command byte (hid_com.c
    echoes it in every reply); anything else (legacy keymap commands) is not
    checked."""
    channel, cmd = report[1], report[2]
    if channel != 0x50 or len(reply) < 2 or reply[0] != 0x50:
        return True
    return reply[1] == cmd


class RawHID:
    """Sends and receives Raw HID reports (same protocol as PolyKybdHost)."""

    def __init__(self, vendor_id: int = QMK_VENDOR_ID, product_id: int = QMK_PRODUCT_ID):
        self._vid = vendor_id
        self._pid = product_id
        # Link-blip bookkeeping (read by the runner to classify outcomes). A lone
        # dropped/late HID reply on the rig is a transient USB read hiccup, not a
        # firmware fault, so send() retries the read once; these record whether
        # that retry rescued the reply (recovered) or not (failed).
        self.timeouts_recovered = 0
        self.timeouts_failed = 0
        # Every attempt whose reply never came, including those a retry recovered.
        # timeouts_recovered counts a request once however many writes it took, so
        # it cannot say how long a caller actually waited.
        self.lost_replies = 0
        # Reports found waiting on the kept handle before a write and discarded:
        # late replies to an earlier request, or replies to another handle's
        # request (every open hidraw handle receives every input report).
        self.stale_replies = 0
        # How often send() had to open the interface (the first call, and again
        # after the board went away or a leftover handle failed).
        self.handle_opens = 0
        self._dev = None
        self._lock = threading.Lock()

    def send(self, data: bytes, timeout_ms: int = 3000, attempts: int = 3) -> bytes | None:
        """Write one report and read one reply (or None after all attempts time out).

        **Retry for every caller.** The firmware's main loop can stall for a
        moment (EEPROM write + keycap refresh, boot window) and miss a reply, so
        send() re-writes the request up to ``attempts`` times. Total tolerance is
        ~attempts x timeout_ms. A real hang still returns None.

        **One handle, kept open**, like PolyKybdHost's. A new handle per call cost
        ~75 ms on the Pi and lost replies (2 of 20 GET_IDs, 2026-10-21). A report
        waiting before the write, or a 'P' reply to another command, is counted in
        ``stale_replies`` and never returned. A stale handle fails its write; send()
        reopens once and writes again. A read that fails AFTER the write drops the
        handle and raises, without writing again.

        ⚠️ **The retry is safe only for idempotent commands.** A call that observes
        a one-shot effect passes ``attempts=1``: GET_ID (consumes the fresh-boot
        marker: a retry returns '.' and a lost reply reads as wrong data), REBOOT,
        set-handedness, key presses and toggles. Do not special-case them here.

        Raises ``RuntimeError("QMK Raw HID interface not found")`` when the
        interface is missing; ``_wait_for_reboot`` reads that as the board having
        gone away."""
        report = _frame(data)
        with self._lock:
            for attempt in range(max(1, attempts)):
                dev = self._write(report)
                try:
                    response = self._read_reply(dev, report, timeout_ms)
                except Exception:
                    self._drop()
                    raise
                if response:
                    if attempt:
                        self.timeouts_recovered += 1
                    return bytes(response)
                self.lost_replies += 1
            self.timeouts_failed += 1
            return None

    def _read_reply(self, dev, report: bytes, timeout_ms: int) -> bytes | None:
        """The reply to ``report``, or None when ``timeout_ms`` passes without one.

        A 'P' reply to a different command is a late reply: counted and skipped."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            left_ms = int((deadline - time.monotonic()) * 1000)
            if left_ms <= 0:
                return None
            chunk = dev.read(64, timeout=left_ms)
            if not chunk:
                return None
            reply = bytes(chunk)
            if _answers(report, reply):
                return reply
            self.stale_replies += 1

    def close(self) -> None:
        """Close the kept handle; the next send() opens a new one."""
        with self._lock:
            self._drop()

    def _open(self):
        path = _find_path(self._vid, self._pid, HID_RAW_USAGE_PAGE, HID_RAW_USAGE)
        if path is None:
            raise RuntimeError("QMK Raw HID interface not found")
        self._dev = open_device(path)
        self.handle_opens += 1
        return self._dev

    def _drop(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None

    def _write(self, report: bytes):
        """Write ``report`` on the kept handle, after draining what waits on it.

        A failed write means the request never left, so reopen and write once
        more; a failure on the new handle propagates."""
        if self._dev is not None:
            try:
                self._drain(self._dev)
                self._dev.write(report)
                return self._dev
            except Exception:
                self._drop()
        dev = self._open()
        try:
            dev.write(report)
        except Exception:
            self._drop()
            raise
        return dev

    def _drain(self, dev) -> None:
        for _ in range(_DRAIN_MAX_REPORTS):
            if not dev.read(64, timeout=0):
                return
            self.stale_replies += 1

    def send_and_read_all(
        self,
        data: bytes,
        first_timeout_ms: int = 1000,
        next_timeout_ms: int = 250,
        max_reports: int = 32,
    ) -> list[bytes]:
        """Write one command, then read *every* input report it produces.

        For multi-report replies. One handle for the whole exchange, so the
        per-open hidraw queue keeps the back-to-back replies. Reads until an empty
        read or ``max_reports``.

        ``max_reports`` is only a safety stop; keep it well above the largest
        reply. A too-low cap once truncated a 143-language list (10 packets) to
        120 codes.
        """
        path = _find_path(self._vid, self._pid, HID_RAW_USAGE_PAGE, HID_RAW_USAGE)
        if path is None:
            raise RuntimeError("QMK Raw HID interface not found")
        dev = open_device(path)
        try:
            dev.write(_frame(data))
            packets: list[bytes] = []
            timeout = first_timeout_ms
            for _ in range(max_reports):
                chunk = dev.read(64, timeout=timeout)
                if not chunk:
                    break
                packets.append(bytes(chunk))
                timeout = next_timeout_ms
            return packets
        finally:
            dev.close()

    def write_reports(self, reports: list[bytes]) -> None:
        """Write several command reports on one handle without reading replies.

        For bursts without replies (overlay/ROI uploads, cmd 10/16/17/18/19), as
        PolyKybdHost's ``send_multiple`` does.
        """
        path = _find_path(self._vid, self._pid, HID_RAW_USAGE_PAGE, HID_RAW_USAGE)
        if path is None:
            raise RuntimeError("QMK Raw HID interface not found")
        dev = open_device(path)
        try:
            for data in reports:
                dev.write(_frame(data))
        finally:
            dev.close()

    def send_repeated(
        self,
        data: bytes,
        count: int,
        timeout_ms: int = 1000,
        retries: int = 2,
    ) -> tuple[list[bytes | None], list[float], int]:
        """Send the same report ``count`` times on ONE persistent handle.

        Returns ``(responses, latencies_ms, transient_errors)``. Reopening per call
        trips a host-side EPROTO on the Pi. A transient error or empty read is
        retried up to ``retries`` times (reopening after an exception); a freeze
        still gives a ``None`` response. Used by the GET_ID stress test.
        """
        path = _find_path(self._vid, self._pid, HID_RAW_USAGE_PAGE, HID_RAW_USAGE)
        if path is None:
            raise RuntimeError("QMK Raw HID interface not found")
        report = _frame(data)
        dev = open_device(path)
        responses: list[bytes | None] = []
        latencies: list[float] = []
        transient = 0
        try:
            for _ in range(count):
                t0 = time.perf_counter()
                resp: bytes | None = None
                for attempt in range(retries + 1):
                    try:
                        dev.write(report)
                        chunk = dev.read(64, timeout=timeout_ms)
                        resp = bytes(chunk) if chunk else None
                    except Exception:
                        resp = None
                        # Transient host-side USB error — reopen and retry.
                        try:
                            dev.close()
                        except Exception:
                            pass
                        try:
                            dev = open_device(path)
                        except Exception:
                            pass
                    if resp is not None:
                        break
                    if attempt < retries:
                        transient += 1
                latencies.append((time.perf_counter() - t0) * 1000.0)
                responses.append(resp)
            return responses, latencies, transient
        finally:
            try:
                dev.close()
            except Exception:
                pass

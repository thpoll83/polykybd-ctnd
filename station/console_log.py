# SPDX-License-Identifier: GPL-2.0-only
"""Capture and parse the keyboard's QMK HID console output.

* :class:`ConsoleTap` — a thread-safe rolling buffer of *reassembled* console
  lines, with ``mark()``/``since()`` so a test can read what the firmware printed
  while it ran.
* pure parsers/classifiers for the ``Split link:`` health counter (printed every
  200 bridged frames), tested in ``tests/console_log_test.py``.

⚠️ **A console read is a report-sized FRAGMENT, not a line.** A long line arrives
over several reads and can split mid-word. Buffer and reassemble: matching a raw
chunk drops continuations and truncates what it keeps. :meth:`ConsoleTap.feed`
emits only ``\\n``-terminated lines (plus what :meth:`ConsoleTap.flush` releases).

⚠️ **Most firmware diagnostics are gated on ``debug_enable``, which defaults
false.** ``Bridge sync retry`` and ``Failed to sync … for transaction X`` do
**not** appear on the rig. The ``Split link:`` summary is ungated
(``bridge_helper.c``), so the link health check reads it.
"""
import re
import threading
import time
from collections import deque
from typing import Callable

# keyboards/polykybd/lib/split_link/bridge_helper.c:
#   "Split link: %lu tx crc_err=%lu nack=%lu transport_fail=%lu giveup=%lu err=%lu.%lu%%\n"
_LINK_RE = re.compile(
    r"Split link:\s*(?P<tx>\d+)\s+tx\s+crc_err=(?P<crc_err>\d+)\s+nack=(?P<nack>\d+)"
    r"\s+transport_fail=(?P<transport_fail>\d+)\s+giveup=(?P<giveup>\d+)"
)

# Counter fields of a Split link: summary, in the order the firmware prints them.
LINK_FIELDS = ("tx", "crc_err", "nack", "transport_fail", "giveup")


def parse_link_stats(line: str):
    """Decode one ``Split link:`` summary line into a dict of cumulative counters.

    Returns ``None`` for any other line, so it doubles as the filter. Counters are
    cumulative since boot; use a *delta* (:func:`link_delta`), because the boot
    burst inflates the absolutes.

    >>> parse_link_stats("Split link: 800 tx crc_err=39 nack=11 "
    ...                  "transport_fail=1 giveup=13 err=5.0%")["tx"]
    800
    >>> parse_link_stats("Overlay mapping data received.") is None
    True
    """
    m = _LINK_RE.search(line or "")
    if not m:
        return None
    return {f: int(m.group(f)) for f in LINK_FIELDS}


def link_delta(before: dict, after: dict) -> dict:
    """Counter growth between two ``Split link:`` summaries.

    Clamped at 0 per field: a reboot resets the counters, and a negative delta
    must not read as a repaired link.

    >>> link_delta({"tx": 200, "crc_err": 39, "nack": 0, "transport_fail": 1, "giveup": 13},
    ...            {"tx": 600, "crc_err": 39, "nack": 4, "transport_fail": 1, "giveup": 13})
    {'tx': 400, 'crc_err': 0, 'nack': 4, 'transport_fail': 0, 'giveup': 0}
    """
    return {f: max(0, after.get(f, 0) - before.get(f, 0)) for f in LINK_FIELDS}


def classify_link_health(delta: dict) -> tuple:
    """Pass/fail decision for one window of split-link traffic.

    Returns ``(passed, errors, tolerance)``. Errors are ``crc_err`` +
    ``transport_fail``.

    ⚠️ ``nack`` is NOT an error, as in the firmware's ``err%``: ``SYNC_BUSY`` /
    ``SYNC_NACK_REFUSED`` means the wire worked, and ``SYNC_BUSY`` arrives on every
    erase re-poll. ``giveup`` is excluded because it double-counts the other two.

    Tolerance ``max(1, tx // 100)`` (1%); the measured steady state is zero.

    >>> classify_link_health({"tx": 400, "crc_err": 0, "nack": 9, "transport_fail": 0, "giveup": 0})
    (True, 0, 4)
    >>> classify_link_health({"tx": 400, "crc_err": 7, "nack": 0, "transport_fail": 2, "giveup": 9})
    (False, 9, 4)
    >>> classify_link_health({"tx": 50, "crc_err": 1, "nack": 0, "transport_fail": 0, "giveup": 1})
    (True, 1, 1)
    """
    errors = delta.get("crc_err", 0) + delta.get("transport_fail", 0)
    tolerance = max(1, delta.get("tx", 0) // 100)
    return errors <= tolerance, errors, tolerance


class ConsoleTap:
    """Thread-safe rolling buffer of reassembled QMK console lines.

    The reader thread feeds chunks; tests read lines. Marks are *monotonic line
    counts*, so ``since(mark)`` stays correct after eviction (it returns fewer
    lines, never wrong ones).
    """

    def __init__(self, maxlen: int = 4000):
        self._lock = threading.Lock()
        self._lines = deque(maxlen=maxlen)
        self._pending = ""
        self._produced = 0     # total lines ever appended (mark space)
        # Pinned patterns: pattern -> deque of (line number, line). A pinned line
        # outlives the ring buffer, see pin().
        self._pins = {}

    def pin(self, pattern, keep: int = 256) -> None:
        """Keep the latest ``keep`` lines matching ``pattern``, past ring eviction.

        ⚠️ The ring EVICTS: a doom-tier run prints more than ``maxlen`` lines, so
        the ``hand:`` banner was gone before the handedness test (2026-10-07), and
        an early ``crash:`` line could be missed. ``find_all()`` on a pinned
        pattern reads the pinned store.

        BOUNDED: the tap lives as long as the UI process. Both pinned lines print
        once per boot, so 256 is plenty. Pin before the lines arrive; pinning
        again is a no-op."""
        with self._lock:
            if pattern not in self._pins:
                self._pins[pattern] = deque(maxlen=keep)

    # -- writer side (console reader thread) --
    def feed(self, chunk: str) -> None:
        """Add one raw console read, emitting whatever completed lines it finishes."""
        with self._lock:
            buf = self._pending + (chunk or "")
            parts = buf.split("\n")
            # The trailing element is an unterminated fragment — hold it for the
            # next read rather than treating it as a line.
            self._pending = parts.pop()
            for line in parts:
                self._append(line)

    def flush(self) -> None:
        """Release a trailing fragment the firmware never newline-terminated.

        The most interesting line is often the last one, and without this it sits
        in the buffer forever."""
        with self._lock:
            pending, self._pending = self._pending, ""
            if pending:
                self._append(pending)

    def _append(self, line: str) -> None:
        line = line.rstrip("\r")
        if line:
            self._lines.append(line)
            self._produced += 1
            for pattern, store in self._pins.items():
                if _matches(pattern, line):
                    store.append((self._produced, line))

    # -- reader side (test / runner thread) --
    def mark(self) -> int:
        """A token for "everything from here on", for :meth:`since`."""
        with self._lock:
            return self._produced

    def since(self, mark: int) -> list:
        """Lines produced after ``mark`` (oldest first), best-effort if evicted."""
        with self._lock:
            available = len(self._lines)
            produced = self._produced
        want = max(0, produced - max(0, mark))
        return list(self._lines)[-min(want, available):] if want else []

    def wait_for(self, pattern, mark: int = 0, timeout: float = 10.0,
                 poll: float = 0.1):
        """Block until a line after ``mark`` matches ``pattern``; return it or None.

        ``pattern`` is a substring or a compiled regex. ``None`` on timeout; the
        caller decides whether that is a failure (the console is best-effort).
        """
        deadline = time.monotonic() + timeout
        while True:
            for line in self.since(mark):
                if _matches(pattern, line):
                    return line
            if time.monotonic() >= deadline:
                return None
            time.sleep(poll)

    def find_all(self, pattern, mark: int = 0) -> list:
        """Every line after ``mark`` matching ``pattern`` (substring or regex).

        A pinned pattern is answered from the pinned store, so it also finds
        lines the ring buffer has already evicted."""
        with self._lock:
            store = self._pins.get(pattern)
            if store is not None:
                return [ln for idx, ln in store if idx > mark]
        return [ln for ln in self.since(mark) if _matches(pattern, ln)]

    def link_stats(self, mark: int = 0) -> list:
        """Every parsed ``Split link:`` summary after ``mark``, in order."""
        out = []
        for line in self.since(mark):
            stats = parse_link_stats(line)
            if stats:
                out.append(stats)
        return out


def _matches(pattern, line: str) -> bool:
    if hasattr(pattern, "search"):
        return bool(pattern.search(line))
    return pattern in line


# Module-level singleton: a test's signature is ``(raw_hid, log)`` with no
# context object. Tests that read it MUST carry ``"needs_console": True``.
TAP = ConsoleTap()


def console_sink(echo: Callable[[str], None]) -> Callable[[str], None]:
    """Build the HIDConsole callback: echo each chunk *and* feed the tap."""
    def sink(chunk: str) -> None:
        TAP.feed(chunk)
        echo(chunk)
    return sink

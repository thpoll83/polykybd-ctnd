"""Cmd 51 (protocol v41+): user language slots. Request packing, reply parsing and the
legend bytes, shared by the HIL test and unit-tested offline.

Mirrors qmk_firmware keyboards/polykybd/keys_com/user_lang.c and base/user_lang_store.h:
  request  data[2] op: 0 INFO, 1 BEGIN, 2 DATA, 3 COMMIT, 4 CLEAR, 5 READ; data[3] slot.
           BEGIN [4] flags (bit 0 override), [5..8] code, [9] ISO 639 index, [10] ISO
           3166 index. DATA [4..5] offset LE, [6] length (1..56), [7..] bytes. COMMIT
           [4..7] CRC32 LE of the legend bytes. READ [4..5] offset LE, [6] length.
  reply    [3] status (0 OK), [4] slot. INFO [5] slots, [6] keys, [7] variants, [8] words
           per cell, [9] flags (bit 0 available, 1 filled, 2 override, 3 other half
           matches), [10..13] code, [14] ISO 639, [15] ISO 3166, [16] overridden
           built-in, [17..20] legend CRC32 LE, [21] language number. READ [5..6]
           offset, [7] length, [8..] bytes.
"""

import struct
import zlib
from typing import Iterator, Optional, Tuple

CMD_USER_LANG = 51
USER_LANG_MIN_PROTOCOL = 41

POLY_CHANNEL = ord("P")
OP_INFO, OP_BEGIN, OP_DATA, OP_COMMIT, OP_CLEAR, OP_READ = 0, 1, 2, 3, 4, 5
FLAG_OVERRIDE = 0x01
INFO_AVAILABLE, INFO_FILLED, INFO_OVERRIDE, INFO_OTHER_HALF = 0x01, 0x02, 0x04, 0x08
SLOTS, KEYS, VARIANTS, CELL_WORDS = 3, 54, 4, 4
CELLS_BYTES = KEYS * VARIANTS * CELL_WORDS * 4      # 3456
MAX_CHUNK = 56
ST_OK, ST_CELL, ST_TAKEN = 0, 5, 8
KC_A = 0x04


def info_request(slot: int) -> bytes:
    return bytes([POLY_CHANNEL, CMD_USER_LANG, OP_INFO, slot])


def begin_request(slot: int, code: str, iso: bytes, override: bool = False) -> bytes:
    return (bytes([POLY_CHANNEL, CMD_USER_LANG, OP_BEGIN, slot, FLAG_OVERRIDE if override else 0])
            + code.encode("ascii") + bytes(iso))


def data_requests(slot: int, cells: bytes) -> Iterator[bytes]:
    for off in range(0, len(cells), MAX_CHUNK):
        chunk = cells[off:off + MAX_CHUNK]
        yield bytes([POLY_CHANNEL, CMD_USER_LANG, OP_DATA, slot, off & 0xFF, off >> 8, len(chunk)]) + chunk


def commit_request(slot: int, cells: bytes) -> bytes:
    return bytes([POLY_CHANNEL, CMD_USER_LANG, OP_COMMIT, slot]) + struct.pack("<I", crc(cells))


def clear_request(slot: int) -> bytes:
    return bytes([POLY_CHANNEL, CMD_USER_LANG, OP_CLEAR, slot])


def read_requests(slot: int) -> Iterator[bytes]:
    for off in range(0, CELLS_BYTES, MAX_CHUNK):
        n = min(MAX_CHUNK, CELLS_BYTES - off)
        yield bytes([POLY_CHANNEL, CMD_USER_LANG, OP_READ, slot, off & 0xFF, off >> 8, n])


def crc(cells: bytes) -> int:
    return zlib.crc32(cells) & 0xFFFFFFFF


def cells_for(legends: dict) -> bytes:
    """Legend bytes from {keycode: (normal, shift, caps, altgr)}; strings of up to three
    characters, "" for an empty legend."""
    words = [0] * (KEYS * VARIANTS * CELL_WORDS)
    for keycode, variants in legends.items():
        row = keycode - KC_A
        for v, text in enumerate(variants):
            for i, ch in enumerate(text):
                words[(row * VARIANTS + v) * CELL_WORDS + i] = ord(ch)
    return struct.pack(f"<{len(words)}I", *words)


def _is_reply(resp, n) -> bool:
    return bool(resp) and len(resp) >= n and resp[0] == POLY_CHANNEL and resp[1] == CMD_USER_LANG


def parse_status(resp) -> Optional[Tuple[int, int, int]]:
    """(ack byte, status, slot), or None."""
    if not _is_reply(resp, 5):
        return None
    return resp[2], resp[3], resp[4]


def parse_info(resp) -> Optional[dict]:
    """{"available", "filled", "override", "other_half", "code", "iso", "lang_number"},
    or None."""
    if not _is_reply(resp, 22) or resp[3] != ST_OK:
        return None
    flags = resp[9]
    return {"available": bool(flags & INFO_AVAILABLE), "filled": bool(flags & INFO_FILLED),
            "override": bool(flags & INFO_OVERRIDE), "other_half": bool(flags & INFO_OTHER_HALF),
            "code": bytes(resp[10:14]).decode("ascii", "replace"), "iso": bytes(resp[14:16]),
            "lang_number": resp[21], "slots": resp[5]}


def parse_read(resp) -> Optional[bytes]:
    """The bytes of one READ reply, or None."""
    if not _is_reply(resp, 8) or resp[3] != ST_OK:
        return None
    n = resp[7]
    return bytes(resp[8:8 + n]) if len(resp) >= 8 + n else None

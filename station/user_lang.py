"""Cmd 51 (protocol v48 form): user language slots. Request packing, reply parsing and
the legend bytes, shared by the HIL test and unit-tested offline.

Mirrors qmk_firmware keyboards/polykybd/keys_com/user_lang.c and base/user_lang_store.h:
  request  data[2] op: 0 INFO, 1 BEGIN, 2 DATA, 3 COMMIT, 4 CLEAR, 5 READ; data[3] slot.
           BEGIN [4] flags (bit 0 override), [5..13] the 9-byte language tag. DATA
           [4..5] offset LE, [6] length (1..56), [7..] bytes. COMMIT [4..7] CRC32 LE of
           the legend bytes. READ [4..5] offset LE, [6] length.
  reply    [3] status (0 OK), [4] slot. INFO [5] slots, [6] keys, [7] variants, [8] words
           per cell, [9] flags (bit 0 available, 1 filled, 2 override, 3 other half
           matches), [10..18] tag, [19] overridden built-in, [20..23] legend CRC32 LE,
           [24] language number (252 + slot). READ [5..6] offset, [7] length, [8..] bytes.

A slot with a new language has the fixed code of its slot on cmd 7, 9 and 27
(slot_code: "qaZZ" .. "qpZZ"); an override has its built-in's code.

Protocol 51 has 16 user languages instead of 3. User language i is number 8176 + i, so
the last one is 8191 on every protocol (lang_number16()), and the byte form 252..254
belongs to the last three (byte_form()). cmd 27 and cmd 53 op 0/3 list indices 0..2 only;
cmd 53 op 4 lists them all (list_request(), parse_list()).
"""

import re
import struct
import zlib
from typing import Iterator, Optional, Tuple

CMD_USER_LANG = 51
USER_LANG_MIN_PROTOCOL = 48
FIRST_LANG = 252            # the slots' byte form, info [24] (their numbers in v48)
FIRST_LANG16 = 8189         # the slots' language numbers from protocol 49, info [28..29]
LANG16_MIN_PROTOCOL = 49
TAG_BYTES = 9
_TAG_RE = re.compile(r"([a-z]{2,3})(?:-([A-Z][a-z]{3}))?-([A-Z]{2})")

POLY_CHANNEL = ord("P")
OP_INFO, OP_BEGIN, OP_DATA, OP_COMMIT, OP_CLEAR, OP_READ = 0, 1, 2, 3, 4, 5
FLAG_OVERRIDE = 0x01
INFO_AVAILABLE, INFO_FILLED, INFO_OVERRIDE, INFO_OTHER_HALF = 0x01, 0x02, 0x04, 0x08
SLOTS_V48 = 3              # user languages before protocol 51
SLOTS = 16                 # from protocol 51; also the most slot codes a list can hold
SLOTS16_MIN_PROTOCOL = 51
KEYS, VARIANTS, CELL_WORDS = 54, 4, 4
CMD_LANG_SET, LANG_SET_OP_USER_LANGS = 53, 4
LIST_ENTRY_BYTES = 14
CELLS_BYTES = KEYS * VARIANTS * CELL_WORDS * 4      # 3456
MAX_CHUNK = 56
ST_OK, ST_CELL, ST_TAKEN = 0, 5, 8
KC_A = 0x04


def info_request(slot: int) -> bytes:
    return bytes([POLY_CHANNEL, CMD_USER_LANG, OP_INFO, slot])


def slot_code(slot: int) -> str:
    """The fixed code of a slot with a new language: "qaZZ" .. "qpZZ"."""
    return f"q{chr(ord('a') + slot)}ZZ"


def slot_count(protocol: Optional[int]) -> int:
    return SLOTS if protocol is not None and protocol >= SLOTS16_MIN_PROTOCOL else SLOTS_V48


def lang_number16(slot: int, slots: int) -> int:
    """The 16-bit language number of a slot: 8189 + slot with 3 slots, 8176 + slot with 16."""
    return 8192 - slots + slot


def byte_form(slot: int, slots: int) -> int:
    """info [24]: 252..254 for the numbers 8189..8191, else 0xFF."""
    n = lang_number16(slot, slots)
    return FIRST_LANG + (n - 8189) if n >= 8189 else 0xFF


def list_request(first: int) -> bytes:
    """cmd 53 op 4 (protocol 51): the user languages from index `first`."""
    return bytes([POLY_CHANNEL, CMD_LANG_SET, LANG_SET_OP_USER_LANGS, first & 0xFF, first >> 8])


def parse_list(resp) -> Optional[Tuple[int, int, list]]:
    """(first, count, [(index, filled, override, code, tag record)]) of one op 4 reply,
    or None."""
    if not resp or len(resp) < 6 or resp[0] != POLY_CHANNEL or resp[1] != CMD_LANG_SET \
            or resp[2] != ord("."):
        return None
    first, count, n = resp[3], resp[4], resp[5]
    if len(resp) < 6 + n * LIST_ENTRY_BYTES:
        return None
    out = []
    for i in range(n):
        e = bytes(resp[6 + i * LIST_ENTRY_BYTES:6 + (i + 1) * LIST_ENTRY_BYTES])
        out.append((first + i, bool(e[0] & 1), bool(e[0] & 2), e[1:5].decode("ascii", "replace"), e[5:14]))
    return first, count, out


def tag_record(tag: str) -> bytes:
    """The 9-byte record of a tag ("haw-US"): language 3, script 4, country 2, NUL-padded.
    The same as PolyKybdHost services/lang_sets.tag_record()."""
    m = _TAG_RE.fullmatch(tag)
    if not m:
        raise ValueError(f"{tag!r} is not a language tag")
    lang, script, country = m.group(1), m.group(2) or "", m.group(3)
    return (lang.ljust(3, "\0") + script.ljust(4, "\0") + country).encode("ascii")


def begin_request(slot: int, tag, override: bool = False) -> bytes:
    """`tag` is a tag string or its 9-byte record."""
    record = tag_record(tag) if isinstance(tag, str) else bytes(tag)
    return (bytes([POLY_CHANNEL, CMD_USER_LANG, OP_BEGIN, slot, FLAG_OVERRIDE if override else 0])
            + record)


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
    """{"available", "filled", "override", "other_half", "tag" (the 9-byte record),
    "base_lang", "lang_number", "base_lang16", "lang_number16", "slots"}, or None.

    "base_lang" and "lang_number" are the byte form ([19], [24]: 0xFF none, 252 + slot).
    From protocol 49 the reply also has the 16-bit values at [26..27] and [28..29]
    (0xFFFF none, 8189 + slot); before that those bytes are 0 and both are None. A
    slot's 16-bit number is never 0, so a 0 there means an older firmware."""
    if not _is_reply(resp, 25) or resp[3] != ST_OK:
        return None
    flags = resp[9]
    wide = len(resp) >= 30 and (resp[28] | resp[29]) != 0
    return {"available": bool(flags & INFO_AVAILABLE), "filled": bool(flags & INFO_FILLED),
            "override": bool(flags & INFO_OVERRIDE), "other_half": bool(flags & INFO_OTHER_HALF),
            "tag": bytes(resp[10:19]), "base_lang": resp[19],
            "lang_number": resp[24], "slots": resp[5],
            "base_lang16": (resp[26] | resp[27] << 8) if wide else None,
            "lang_number16": (resp[28] | resp[29] << 8) if wide else None}


def parse_read(resp) -> Optional[bytes]:
    """The bytes of one READ reply, or None."""
    if not _is_reply(resp, 8) or resp[3] != ST_OK:
        return None
    n = resp[7]
    return bytes(resp[8:8 + n]) if len(resp) >= 8 + n else None

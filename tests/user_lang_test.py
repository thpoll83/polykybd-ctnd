"""station/user_lang.py: cmd 51 request packing and reply parsing (offline)."""
import struct
import sys
import types
import unittest

for _mod in ("hid", "evdev"):
    sys.modules.setdefault(_mod, types.ModuleType(_mod))
from station import user_lang as ul  # noqa: E402


class UserLangPackingTest(unittest.TestCase):
    def test_begin_and_commit(self):
        req = ul.begin_request(2, "haw-US", override=True)
        self.assertEqual(req, bytes([ord("P"), 51, ul.OP_BEGIN, 2, ul.FLAG_OVERRIDE]) + b"haw\0\0\0\0US")
        self.assertEqual(ul.begin_request(0, b"la\0\0\0\0\0VA")[5:], b"la\0\0\0\0\0VA")
        cells = ul.cells_for({0x04: ("á", "Á", "", "")})
        self.assertEqual(len(cells), ul.CELLS_BYTES)
        self.assertEqual(struct.unpack_from("<4I", cells, 0), (0xE1, 0, 0, 0))
        self.assertEqual(struct.unpack_from("<4I", cells, 16), (0xC1, 0, 0, 0))
        commit = ul.commit_request(0, cells)
        self.assertEqual(commit[4:8], struct.pack("<I", ul.crc(cells)))

    def test_tags_and_slot_codes(self):
        self.assertEqual(ul.tag_record("sr-Latn-RS"), b"sr\0LatnRS")
        for bad in ("laVA", "LA-va", "la-latn-VA"):
            with self.assertRaises(ValueError):
                ul.tag_record(bad)
        self.assertEqual([ul.slot_code(s) for s in range(ul.SLOTS)], ["qaZZ", "qbZZ", "qcZZ"])

    def test_chunks_cover_the_legends_in_order(self):
        cells = bytes(range(256)) * (ul.CELLS_BYTES // 256) + bytes(ul.CELLS_BYTES % 256)
        reqs = list(ul.data_requests(1, cells))
        self.assertEqual(len(reqs), 62)
        joined = b"".join(r[7:] for r in reqs)
        self.assertEqual(joined, cells)
        self.assertEqual(reqs[1][4:7], bytes([56, 0, 56]))
        self.assertEqual(len(list(ul.read_requests(0))), 62)

    def test_parse_info(self):
        resp = bytearray(64)
        resp[0:5] = bytes([ord("P"), 51, ord("."), 0, 1])
        resp[5], resp[9] = 3, ul.INFO_AVAILABLE | ul.INFO_FILLED | ul.INFO_OTHER_HALF
        resp[10:19], resp[19], resp[24] = ul.tag_record("la-VA"), 0xFF, 253
        info = ul.parse_info(bytes(resp))
        self.assertEqual((info["filled"], info["override"], info["other_half"], info["tag"],
                          info["base_lang"], info["lang_number"]),
                         (True, False, True, b"la\0\0\0\0\0VA", 0xFF, 253))
        self.assertIsNone(info["lang_number16"])
        self.assertIsNone(ul.parse_info(bytes(resp[:10])))

    def test_parse_info_16_bit_numbers(self):
        resp = bytearray(64)
        resp[0:5] = bytes([ord("P"), 51, ord("."), 0, 2])
        resp[5], resp[9] = 3, ul.INFO_AVAILABLE | ul.INFO_FILLED | ul.INFO_OVERRIDE
        resp[19], resp[24] = 5, 254
        resp[26:30] = bytes([0x2C, 0x01, 0xFF, 0x1F])   # base 300, number 8191
        info = ul.parse_info(bytes(resp))
        self.assertEqual((info["base_lang16"], info["lang_number16"]), (300, ul.FIRST_LANG16 + 2))
        self.assertIsNone(ul.parse_info(b"P\x30." + bytes(61)))


if __name__ == "__main__":
    unittest.main()

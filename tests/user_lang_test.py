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
        self.assertEqual([ul.slot_code(s) for s in range(ul.SLOTS_V48)], ["qaZZ", "qbZZ", "qcZZ"])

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



class UserLang16Test(unittest.TestCase):
    """Protocol 51: 16 user languages, number 8176 + index."""

    def test_count_follows_the_protocol(self):
        self.assertEqual(ul.slot_count(50), 3)
        self.assertEqual(ul.slot_count(None), 3)
        self.assertEqual(ul.slot_count(51), 16)

    def test_the_last_slot_is_8191_on_every_protocol(self):
        self.assertEqual(ul.lang_number16(2, 3), 8191)
        self.assertEqual(ul.lang_number16(15, 16), 8191)
        self.assertEqual(ul.lang_number16(0, 16), 8176)
        self.assertEqual(ul.lang_number16(0, 3), 8189)

    def test_byte_form_only_for_8189_to_8191(self):
        self.assertEqual([ul.byte_form(s, 3) for s in range(3)], [252, 253, 254])
        self.assertEqual([ul.byte_form(s, 16) for s in (12, 13, 14, 15)], [0xFF, 252, 253, 254])
        self.assertEqual(ul.byte_form(0, 16), 0xFF)

    def test_codes_reach_qp(self):
        self.assertEqual(ul.slot_code(15), "qpZZ")

    def test_list_request_and_reply(self):
        self.assertEqual(ul.list_request(4), bytes([ord("P"), 53, 4, 4, 0]))
        entry = bytes([1]) + b"qeZZ" + ul.tag_record("la-VA")
        empty = bytes(14)
        resp = bytes([ord("P"), 53, ord("."), 4, 16, 2]) + entry + empty + bytes(64 - 34)
        first, count, items = ul.parse_list(resp)
        self.assertEqual((first, count), (4, 16))
        self.assertEqual(items[0], (4, True, False, "qeZZ", ul.tag_record("la-VA")))
        self.assertEqual(items[1][:3], (5, False, False))
        self.assertIsNone(ul.parse_list(resp[:20]))
        self.assertIsNone(ul.parse_list(resp[:2] + b"!" + resp[3:]))   # a NACK never counts


class UserLangOutputsTest(unittest.TestCase):
    """Protocol 52: what the keys of a user language type."""

    def test_the_section_is_the_firmware_format(self):
        section = ul.outputs_for({(0x1C, 0): (0x1D, 0), (0x1C, 1): (0x1D, 2)},
                                 {(0x04, 0): None, (0x04, 1): None, (0x08, 0): "ks"})
        self.assertEqual(section[:8], b"PKLO\x01\x00" + bytes([len(section), 0]))
        kinds = bytearray(54)
        kinds[0], kinds[4], kinds[24] = 0b0101, 0b01, 0b1010
        self.assertEqual(section[8:62], kinds)
        self.assertEqual(section[62:-4], bytes([96, 0x1D, 0, 97, 0x1D, 2, 16, 2]) + b"k\0\0s\0\0")
        self.assertEqual(section[-4:], ul.crc(section[:-4]).to_bytes(4, "little"))

    def test_requests(self):
        self.assertEqual(ul.out_begin_request(15, 0x123), bytes([ord("P"), 51, 6, 15, 0x23, 1]))
        self.assertEqual(ul.out_commit_request(15, b"abcdWXYZ"), b"P\x33\x08\x0fWXYZ")
        self.assertEqual(ul.typing_request(), bytes([ord("P"), 51, 10, 0, 0xFF]))
        self.assertEqual([r[2:7] for r in ul.data_requests(1, bytes(60), ul.OP_OUT_DATA)],
                         [bytes([7, 1, 0, 0, 56]), bytes([7, 1, 56, 0, 4])])
        self.assertEqual([r[2:7] for r in ul.read_requests(1, ul.OP_OUT_READ, 60)],
                         [bytes([9, 1, 0, 0, 56]), bytes([9, 1, 56, 0, 4])])
        self.assertEqual(list(ul.read_requests(1, ul.OP_OUT_READ, 0)), [])

    def test_replies(self):
        resp = bytearray(64)
        resp[0:6] = bytes([ord("P"), 51, ord("."), 0, 15, 2])
        self.assertEqual(ul.parse_typing(bytes(resp)), 2)
        self.assertIsNone(ul.parse_typing(bytes(resp[:2]) + b"!" + bytes(resp[3:])))
        resp[30:37] = bytes([0x23, 1, 1, 2, 3, 4, 1])
        info = ul.parse_info(bytes(resp))
        self.assertEqual((info["output_length"], info["output_crc"], info["typing"]),
                         (0x123, 0x04030201, 1))


if __name__ == "__main__":
    unittest.main()

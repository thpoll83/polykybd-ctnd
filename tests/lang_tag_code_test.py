"""Which language tag fits which 4-letter code (cmd 53 op 2)."""
import unittest

from station.hil_tests import _tag_fits_code


class TagFitsCodeTest(unittest.TestCase):

    def test_tags_that_fit(self):
        for tag, code in (("de-DE", "deDE"), ("sr-Cyrl-RS", "srRS"), ("haw-US", "hwUS"),
                          ("sr-Latn-RS", "rlRS"), ("tr-Fkey-TR", "tfTR"),
                          ("bg-Phon-BG", "bpBG"), ("el-Poly-GR", "gpGR")):
            self.assertTrue(_tag_fits_code(tag, code), f"{tag} {code}")

    def test_tags_that_do_not_fit(self):
        for tag, code in (("de-AT", "deDE"), ("fr-DE", "deDE"), ("sr-Latn-BA", "rlRS"),
                          ("haw-NZ", "hwUS")):
            self.assertFalse(_tag_fits_code(tag, code), f"{tag} {code}")


if __name__ == "__main__":
    unittest.main()

"""Which language tag fits which 4-letter code (cmd 53 op 2)."""
import sys
import types
import unittest

if "hid" not in sys.modules:  # pragma: no cover - environment shim
    _hid = types.ModuleType("hid")
    _hid.enumerate = lambda *a, **k: []
    _hid.Device = object
    sys.modules["hid"] = _hid

from station.hil_tests import _tag_fits_code  # noqa: E402


class TagFitsCodeTest(unittest.TestCase):

    def test_tags_that_fit(self):
        for tag, code in (("de-DE", "deDE"), ("sr-Cyrl-RS", "srRS"), ("haw-US", "hwUS"),
                          ("sr-Latn-RS", "rlRS"), ("tr-Fkey-TR", "tfTR"),
                          ("bg-Phon-BG", "bpBG"), ("el-Poly-GR", "gpGR"),
                          ("iu-Latn-CA", "ilCA"), ("jv-Java-ID", "jwID"),
                          # Language set 10
                          ("uz-Cyrl-UZ", "ucUZ"), ("syr-SY", "sySY"), ("sat-IN", "olIN"),
                          ("sah-RU", "ykRU"), ("az-Cyrl-AZ", "acAZ"), ("osa-US", "ozUS"),
                          ("mni-Mtei-IN", "mmIN"), ("ms-Arab-MY", "mjMY"),
                          ("bs-Cyrl-BA", "bcBA"), ("nso-ZA", "nsZA"),
                          # Language set 11
                          ("smj-SE", "ljSE"), ("sma-SE", "ajSE"), ("smn-FI", "njFI"),
                          ("sms-FI", "tjFI"), ("kok-IN", "kqIN"), ("brx-IN", "bxIN"),
                          ("doi-IN", "dgIN"), ("mai-IN", "mqIN"),
                          # Language set 12
                          ("kv-RU", "kvRU"), ("chm-RU", "maRU"), ("xal-RU", "xlRU"),
                          ("udm-RU", "umRU"), ("inh-RU", "ihRU"), ("ab-GE", "abGE"),
                          ("az-Arab-IR", "azIR"), ("ht-HT", "htHT"),
                          # Language set 13
                          ("cho-US", "cwUS"), ("cic-US", "ciUS"), ("mus-US", "muUS"),
                          ("apw-US", "apUS"), ("nez-US", "npUS"), ("lut-US", "lsUS"),
                          ("mic-CA", "mcCA"), ("pqm-CA", "pqCA"),
                          # Language set 14
                          ("sat-Deva-IN", "jhIN"), ("ks-Deva-IN", "jkIN"),
                          ("sd-Deva-IN", "sdIN"), ("mni-Beng-IN", "mbIN"),
                          ("gag-MD", "gzMD"), ("rsk-RS", "ryRS"), ("sgs-LT", "zmLT"),
                          ("eo-XW", "eoXW"),
                          # Language set 17
                          ("bug-ID", "buID"), ("rej-ID", "rjID"), ("fil-Tglg-PH", "fbPH"),
                          ("mid-IQ", "mdIQ"), ("so-Osma-SO", "oySO"), ("mnc-CN", "mzCN"),
                          ("sjo-CN", "xbCN"), ("xal-Mong-CN", "oiCN"),
                          # Language set 18
                          ("cnr-Cyrl-ME", "meME"), ("iu-Natt-CA", "ntCA"), ("iu-Nvik-CA", "nkCA"),
                          ("kut-CA", "ktCA"), ("shs-CA", "spCA"), ("crd-US", "cdUS"),
                          ("ats-US", "axUS"), ("cst-US", "ohUS"), ("hch-MX", "wxMX"),
                          ("lld-IT", "ldIT"), ("ovd-SE", "ovSE"), ("crh-RO", "ctRO"),
                          ("fox-TW", "fxTW"), ("xsy-TW", "xsTW"), ("cv-Latn-RU", "cxRU"),
                          ("be-Latn-BY", "blBY"), ("id-Arab-ID", "peID"), ("ga-Latg-IE", "gcIE"),
                          ("cu-RU", "cuRU"), ("cu-Glag-BG", "clBG"), ("cop-EG", "cpEG"),
                          ("ota-TR", "otTR"), ("ae-IR", "aeIR"), ("otk-MN", "okMN"),
                          ("hu-Hung-HU", "rvHU"), ("ett-IT", "ecIT"), ("ka-Geok-GE", "gkGE"),
                          ("lzh-Phag-CN", "pgCN"), ("mr-Modi-IN", "mvIN"), ("sq-Vith-AL", "vqAL"),
                          ("fr-TG", "frTG"), ("tzm-Latn-DZ", "tzDZ"), ("gaa-GH", "ghGH"), ("avn-GH", "vnGH"),
                          ("rif-MA", "rfMA"), ("bai-CM", "mxCM"), ("mul-CM", "agCM")):
            self.assertTrue(_tag_fits_code(tag, code), f"{tag} {code}")

    def test_tags_that_do_not_fit(self):
        for tag, code in (("de-AT", "deDE"), ("fr-DE", "deDE"), ("sr-Latn-BA", "rlRS"),
                          ("haw-NZ", "hwUS"),
                          ("en-TR", "tfTR"), ("rl-RS", "rlRS")):
            self.assertFalse(_tag_fits_code(tag, code), f"{tag} {code}")


if __name__ == "__main__":
    unittest.main()

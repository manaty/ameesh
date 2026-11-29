# SPDX-License-Identifier: AGPL-3.0-only
"""#8510 : un surrogate littéral dans un document YAML fait lever au lecteur C
un UnicodeEncodeError, hors de la famille YAMLError. `load_yaml` doit le
ramener dans le repli du lecteur Python puis sortir en YamlError (régression
de #8474)."""
import unittest
from unittest import mock

from ameesh import canon

HAS_PYYAML = canon._yaml is not None
HAS_C_LOADER = False
if HAS_PYYAML:
    HAS_C_LOADER = (getattr(canon._yaml, "CSafeLoader", None) is not None
                    and canon._StrictLoader is not canon._PortableStrictLoader)


class SurrogateLitteralTest(unittest.TestCase):
    @unittest.skipUnless(HAS_PYYAML, "PyYAML absent : lecteur minimal seul")
    def test_un_surrogate_litteral_sort_en_yamlerror(self):
        for use_pyyaml in (None, True):
            with self.subTest(use_pyyaml=use_pyyaml):
                with self.assertRaises(canon.YamlError):
                    canon.load_yaml("a: x\ud800y\n", use_pyyaml=use_pyyaml)

    @unittest.skipUnless(HAS_C_LOADER, "lecteur C absent : pas de repli")
    def test_un_unicodeerror_du_lecteur_c_retombe_sur_le_lecteur_python(self):
        seen = []

        def load(text, Loader=None):
            seen.append(Loader)
            if Loader is canon._PortableStrictLoader:
                return {"a": 1}
            raise UnicodeEncodeError("utf-8", text, 0, 1, "surrogate")

        with mock.patch.object(canon._yaml, "load", side_effect=load):
            self.assertEqual(canon.load_yaml("a: 1\n", use_pyyaml=True), {"a": 1})
        self.assertEqual(seen, [canon._StrictLoader, canon._PortableStrictLoader])

    @unittest.skipUnless(HAS_C_LOADER, "lecteur C absent : pas de repli")
    def test_un_unicodeerror_du_repli_sort_aussi_en_yamlerror(self):
        def load(text, Loader=None):
            raise UnicodeEncodeError("utf-8", text, 0, 1, "surrogate")

        with mock.patch.object(canon._yaml, "load", side_effect=load):
            with self.assertRaises(canon.YamlError):
                canon.load_yaml("a: 1\n", use_pyyaml=True)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11406 : lecteur du réglage `projects.<projet>.prod_request`.

Heure locale et fuseau de la demande de prod quotidienne (canon §17). Le
lecteur entre avant le bloc du canon : absent, aucune demande automatique ;
présent mais incomplet ou inconnu, refus — jamais une heure supposée."""
from __future__ import annotations

import unittest

from ameesh import mechanics
from tests.test_l1616_mechanics import MECHANICS


def _with(block: str) -> str:
    return MECHANICS.replace("projects: {}", "projects:\n" + block)


class TestProdRequestReader(unittest.TestCase):
    def test_declared_setting_is_compiled(self):
        doc = mechanics.compile_document(_with("""  nexlink:
    prod_request:
      time: "17:00"
      timezone: Asia/Manila
"""))
        self.assertEqual(doc.prod_request("nexlink"),
                         mechanics.ProdRequest(time="17:00", timezone="Asia/Manila"))
        self.assertEqual(doc.prod_request("nexlink").to_dict(),
                         {"time": "17:00", "timezone": "Asia/Manila"})

    def test_absent_setting_means_no_request(self):
        doc = mechanics.compile_document(_with("""  nexlink:
    timezone: Asia/Manila
"""))
        self.assertIsNone(doc.prod_request("nexlink"))
        self.assertIsNone(doc.prod_request("ameesh"))

    def test_incomplete_or_unknown_setting_is_refused(self):
        for block in ("    prod_request: {time: \"17:00\"}\n",
                      "    prod_request: {timezone: Asia/Manila}\n",
                      "    prod_request: {time: \"5pm\", timezone: Asia/Manila}\n",
                      "    prod_request: {time: \"17:00\", timezone: Mars/Olympus}\n",
                      "    prod_request: {time: \"17:00\", timezone: UTC, days: [mon]}\n",
                      "    prod_request: \"17:00\"\n"):
            with self.subTest(block=block), self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(_with("  nexlink:\n" + block))


if __name__ == "__main__":
    unittest.main()

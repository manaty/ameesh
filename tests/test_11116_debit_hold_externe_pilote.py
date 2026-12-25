# SPDX-License-Identifier: AGPL-3.0-only
"""#11116 : une attente externe posée par un non-pilote vise le pilote.

Constat du 25/12 : sur #10792, un développeur a posé « hold: attente bureau :
… ». Le débit refuse la déclaration (#3498 : geste de pilote) mais prescrivait
« relancer le détenteur du hold », qui ne peut que la réécrire. Le geste nomme
désormais le pilote du projet ; le même hold posé par le pilote reste une
attente externe.
"""
from __future__ import annotations

import unittest

from .test_3437_debit_dependance import H, T
from .test_3498_hold_externe import event, item, run

NOTE = "hold: attente avatar : poser le backup 011"


def holds(*, pilot):
    by = "mty-amh-pilote" if pilot else "mty-amh-impl-12"
    return {10792: {by: {"what": "hold", "by": by, "since": T - 3 * H,
                         "note": NOTE, "pilot": pilot}}}


class GestureTest(unittest.TestCase):
    def test_non_pilote_geste_au_pilote(self):
        report = run(items=[item(10792)],
                     events=[event(10792, 1, T - 3 * H, NOTE)],
                     holds=holds(pilot=False),
                     review_pilots={"ameesh": "mty-amh-pilote"})
        self.assertEqual(report["external_waits"], [])
        [row] = [row for row in report["slow_waits"] if row["kind"] == "hold"]
        self.assertEqual(row["who"], "mty-amh-pilote")
        self.assertEqual(row["holder"], "mty-amh-impl-12")
        self.assertIn("le pilote mty-amh-pilote", row["gesture"])
        self.assertIn("`hold: attente avatar : poser le backup 011`",
                      row["gesture"])
        self.assertNotIn("relancer le détenteur", row["gesture"])

    def test_pilote_inconnu_reste_adresse_au_pilote(self):
        report = run(items=[item(10792)],
                     events=[event(10792, 1, T - 3 * H, NOTE)],
                     holds=holds(pilot=False))
        [row] = [row for row in report["slow_waits"] if row["kind"] == "hold"]
        self.assertEqual(row["who"], "pilote")
        self.assertIn("le pilote du projet", row["gesture"])

    def test_pilote_attente_externe_inchangee(self):
        report = run(items=[item(10792)],
                     events=[event(10792, 1, T - 3 * H, NOTE,
                                   actor="mty-amh-pilote")],
                     holds=holds(pilot=True),
                     review_pilots={"ameesh": "mty-amh-pilote"})
        self.assertEqual([row["kind"] for row in report["slow_waits"]], [])
        [external] = report["external_waits"]
        self.assertEqual(external["kind"], "hold_external")
        self.assertEqual(external["who"], "avatar")


if __name__ == "__main__":
    unittest.main()

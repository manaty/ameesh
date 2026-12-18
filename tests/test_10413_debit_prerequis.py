# SPDX-License-Identifier: AGPL-3.0-only
"""#10413 (constat auditeur #255037 sur #10379) : un lot retenu par un
prérequis déclaré encore ouvert compte « en attente de prérequis #N » ; le
découpage n'est désigné, ni son repli dû, qu'en son absence.

V4/V5 attendaient seulement V3 : le débit affichait « ouvrir le découpage ».
"""
from __future__ import annotations

import unittest

from ameesh import debit

from .test_3256_debit_capacity import H, T, measure, split_lot, team

V3, V4, V5 = 301, 302, 303


def lots():
    return [{"id": V3, "app": "ameesh", "state": "build", "created_ts": T - H},
            {"id": V4, "app": "ameesh", "state": "intake", "created_ts": T - H},
            {"id": V5, "app": "ameesh", "state": "intake", "created_ts": T - H}]


class PrerequisiteTest(unittest.TestCase):
    def test_sans_lot_de_decoupage_le_geste_nomme_le_prerequis(self):
        cap = measure(team(2, 8), open_lots=lots(),
                      prerequisites={V4: [V3], V5: [V3]})
        gesture = cap["alerts"][0]["gesture"]
        self.assertIn("#302 (intake) en attente de prérequis #301 (build)", gesture)
        self.assertIn("#303", gesture)
        self.assertNotIn("l'ouvrir au pilote", gesture)
        self.assertEqual([row["lot"] for row in cap["projects"][0]["prerequisite_lots"]],
                         [V4, V5])
        text = "\n".join(debit._capacity_text(cap))
        self.assertIn("#302 en attente de prérequis #301", text)

    def test_le_repli_du_decoupage_n_est_pas_du(self):
        cap = measure(team(2, 8), open_lots=lots() + [split_lot()],
                      prerequisites={V4: [V3]})
        alert = cap["alerts"][0]
        self.assertFalse(alert["fallback"])
        self.assertNotIn("l'auditeur crée les lots", alert["gesture"])
        self.assertIn("en attente de prérequis #301", alert["gesture"])

    def test_sans_prerequis_le_decoupage_reste_designe(self):
        cap = measure(team(2, 8), open_lots=lots() + [split_lot()])
        alert = cap["alerts"][0]
        self.assertTrue(alert["fallback"])
        self.assertIn("l'auditeur crée les lots", alert["gesture"])

    def test_un_lot_sous_empreinte_n_est_pas_compte_deux_fois(self):
        cap = measure(team(2, 8), open_lots=lots(), prerequisites={V4: [V3]},
                      footprint={V4: [{"id": V3, "state": "build"}]})
        self.assertEqual(cap["projects"][0]["prerequisite_lots"], [])
        self.assertEqual([row["lot"] for row in cap["projects"][0]["footprint_lots"]], [V4])


if __name__ == "__main__":
    unittest.main()

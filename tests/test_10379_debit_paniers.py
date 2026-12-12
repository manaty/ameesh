# SPDX-License-Identifier: AGPL-3.0-only
"""#10379 — un panier (`improvement`) ouvert sans assigné est du travail dû.

Constat de l'auditeur (12/12) : le débit affichait « 0 lot(s) démarrable(s) »
et désignait le découpage alors que trois paniers attendaient sans assigné.
La prise spontanée (L165, porte 0037) ne change pas ; le débit et l'alerte
« Idle capacity » demandent au pilote d'« assigner les paniers », avant tout
découpage. Un panier retenu par l'empreinte reste « en attente d'empreinte ».
"""
from __future__ import annotations

import unittest

from ameesh import backlog, debit, sous_utilisation, storage, work

from .test_3256_debit_capacity import H, T, measure, split_lot, team
from .test_l94_underuse import _Base


def basket(ident, **extra):
    row = {"id": ident, "app": "ameesh", "type": "improvement",
           "state": "intake", "assignee": None, "created_ts": T - H}
    row.update(extra)
    return row


class OpenBasketsTest(unittest.TestCase):
    def test_un_panier_libre_est_lu_hors_de_la_porte_de_prise(self):
        lots = [basket(1), basket(2, assignee="dev1"),
                basket(3, external_executor="system:x"),
                {"id": 4, "app": "ameesh", "type": "bug", "state": "intake"}]
        self.assertEqual([lot["id"] for lot in sous_utilisation.open_baskets(lots)], [1])
        # la prise spontanée reste inchangée : le panier n'y entre pas
        self.assertEqual([lot["id"] for lot in sous_utilisation.waiting_project_lots(lots)],
                         [4])


class CapacityTest(unittest.TestCase):
    def test_paniers_libres_assigner_les_paniers_pas_de_decoupage(self):
        lots = [split_lot(created_ts=T - 48 * H, moved_ts=T - 2 * H),
                basket(10171), basket(10322)]
        cap = measure(team(10, 6), open_lots=lots,
                      startable=[basket(10171), basket(10322)])
        alert = cap["alerts"][0]
        self.assertEqual(alert["startable_lots"], [10171, 10322])
        self.assertEqual(alert["basket_lots"], [10171, 10322])
        self.assertFalse(alert["fallback"])
        self.assertIn("assigner les paniers : #10171, #10322", alert["gesture"])
        self.assertNotIn("l'auditeur crée", alert["gesture"])
        self.assertEqual(cap["mesh"]["basket_lots"], 2)
        text = " ".join(debit._capacity_text(cap))
        self.assertIn("2 lot(s) démarrable(s) (dont 2 panier(s))", text)
        self.assertIn("dont 2 panier(s) à assigner", text)

    def test_un_lot_et_un_panier_confier_puis_assigner(self):
        cap = measure(team(2, 8), open_lots=[split_lot()],
                      startable=[{"id": 12, "app": "ameesh", "type": "bug"},
                                 basket(13)])
        gesture = cap["alerts"][0]["gesture"]
        self.assertIn("confier les lots démarrables", gesture)
        self.assertIn("assigner les paniers : #13", gesture)

    def test_panier_retenu_par_l_empreinte_reste_en_attente(self):
        lots = [split_lot(created_ts=T - 48 * H, moved_ts=T - 2 * H), basket(13)]
        cap = measure(team(2, 8), open_lots=lots,
                      footprint={13: [{"id": 9, "state": "build"}]},
                      startable=[basket(13)])
        alert = cap["alerts"][0]
        self.assertEqual(alert["startable_lots"], [])
        self.assertEqual(alert["basket_lots"], [])
        self.assertEqual(alert["footprint_lots"][0]["lot"], 13)
        self.assertTrue(alert["fallback"])
        self.assertNotIn("paniers", alert["gesture"])
        self.assertIn("empreinte", alert["gesture"])

    def test_aucun_panier_le_decoupage_comme_avant(self):
        cap = measure(team(2, 8),
                      open_lots=[split_lot(created_ts=T - 48 * H, moved_ts=T - 2 * H)])
        alert = cap["alerts"][0]
        self.assertTrue(alert["fallback"])
        self.assertEqual(alert["basket_lots"], [])
        self.assertIn("l'auditeur crée", alert["gesture"])
        self.assertNotIn("panier", " ".join(debit._capacity_text(cap)))


class IdleCapacityTest(_Base):
    def alerte(self, orchestrators=()):
        out = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, list(orchestrators), paid=())
        self.assertLessEqual(len(out), 1)
        return out[0] if out else None

    def panier(self, title):
        return backlog.add(self.db, title=title, expected_value="valeur",
                           value_score=40, app="ameesh", new_project=True)

    def test_panier_libre_leve_l_alerte_et_demande_de_l_assigner(self):
        self.agent("dev1")
        self.agent("orch")
        item = self.panier("panier")
        alerte = self.alerte(orchestrators=["orch"])
        self.assertIsNotNone(alerte)
        self.assertEqual(alerte["basket_lots"], [item["id"]])
        self.assertEqual(alerte["startable_lots"], [])
        self.assertIn("assign the baskets: #%d" % item["id"], alerte["detail"])
        brief = sous_utilisation.orchestrator_briefs(
            alerte, self.listing(), {item["id"]: "panier"})["orch"]
        self.assertIn('Open baskets (improvement) without an agent: #%d "panier"'
                      % item["id"], brief)
        self.assertIn("Assign the baskets before any split", brief)
        self.assertNotIn("No open lot without an agent", brief)

    def test_panier_retenu_par_l_empreinte_ne_leve_rien(self):
        self.agent("dev1")
        self.agent("dev2")
        occupe = work.add(self.db, title="occupe", app="ameesh", assignee="dev2")
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (occupe["id"],))
        item = self.panier("panier")
        for lot in (occupe, item):
            storage.of(self.db).work_footprints.replace(
                int(lot["id"]), "manual", ["src/ameesh/x.py"], actor="test")
        self.assertIsNone(self.alerte())


if __name__ == "__main__":
    unittest.main()

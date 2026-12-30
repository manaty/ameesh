# SPDX-License-Identifier: AGPL-3.0-only
"""#11529 : un lot de roadmap que la prise ne peut pas donner (rendu deux fois
après prise spontanée, #10369) ne retient pas le panier de son équipe.

Constat du 30/12 : le panier #11469, rendu à la file en `build`, est resté
10 h sans assigné, noté « prêt mais non pris », derrière #11410 hors portée
des preneurs spontanés : la porte de roadmap de `auto_take` le comptait, le
journal des refus non."""
from __future__ import annotations

import time
import unittest
import unittest.mock

from ameesh import backlog, take_refusals, work
from ameesh.storage import interface

from .test_2584_backlog_panier import _Base


class PanierDerriereLotHorsPorteeTest(_Base):
    def _rendu_deux_fois(self, lot_id):
        for name in ("pris1", "pris2"):
            for note, actor in (("%s par %s, au repos" % (backlog.LOT_TAKE_NOTE, name),
                                 backlog.SENDER),
                                ("%s %s" % (interface.RETURNED_NOTE, name), name)):
                self.db.execute(
                    "INSERT INTO work_item_events (work_item_id, state, note, actor)"
                    " VALUES (%s, 'intake', %s, %s)", (lot_id, note, actor))

    def _take(self):
        return backlog.auto_take(self.cfg, self.db, now=time.time(), paid=("deepseek",),
                                 budget_check=lambda agent: "", lot_idle_s=0,
                                 review_max_per_hour=0)

    def test_lot_hors_portee_ne_retient_pas_le_panier(self):
        self.agent("dev1")
        roadmap = self.lot("Roadmap : migrations horodatées")
        self._rendu_deux_fois(roadmap["id"])
        basket = self.element("N : finitions des garde-fous", 20)
        rows = {row["id"]: row for row in take_refusals.explain(
            self.cfg, self.db, now=time.time())}
        self.assertEqual(rows[roadmap["id"]]["reason"], "returned")
        taken = self._take()
        self.assertEqual([t["item"]["id"] for t in taken], [basket["id"]])
        self.assertEqual(work.get(self.db, basket["id"])["assignee"], "dev1")
        self.assertIsNone(work.get(self.db, roadmap["id"])["assignee"])

    def test_lot_prenable_retient_toujours_le_panier(self):
        self.agent("dev1")
        self.lot("Roadmap : migrations horodatées")
        basket = self.element("N : finitions des garde-fous", 20)
        self.assertNotIn(basket["id"], [t["item"]["id"] for t in self._take()])
        self.assertIsNone(work.get(self.db, basket["id"])["assignee"])

    def test_journal_illisible_garde_le_lot_compte(self):
        self.agent("dev1")
        roadmap = self.lot("Roadmap : migrations horodatées")
        self._rendu_deux_fois(roadmap["id"])
        basket = self.element("N : finitions des garde-fous", 20)
        with unittest.mock.patch.object(take_refusals, "explain",
                                        side_effect=RuntimeError("illisible")):
            taken = self._take()
        self.assertNotIn(basket["id"], [t["item"]["id"] for t in taken])


if __name__ == "__main__":
    unittest.main()

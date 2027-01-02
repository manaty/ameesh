# SPDX-License-Identifier: AGPL-3.0-only
"""#9663 — un panier retenu par la garde d'empreinte de la prise n'est plus
noté « prêt mais non pris (cas anormal) ».

Le 01/12, le panier #9631 a attendu 5 h 07 derrière l'empreinte de #9620
(lot validé, non fusionné, `storage/interface.py` en commun) : `assign_capped`
refusait la prise, mais le classeur des refus ne testait l'empreinte que pour
les lots d'équipe.
"""
from __future__ import annotations

from ameesh import backlog, storage, take_refusals

from .test_8119_take_refusals import Base


class BasketGuardsTest(Base):
    def basket(self, title="panier"):
        item = backlog.add(self.db, title=title, expected_value="gain",
                           value_score=25, team="ameesh", app="ameesh",
                           actor="test", estimate="30m")
        self.db.execute(
            "UPDATE work_items SET created_at = now() - interval '2 hours'"
            " WHERE id = %s", (int(item["id"]),))
        return item

    def test_a_basket_behind_a_validated_lot_footprint_names_it(self):
        self.agent("dev0")
        holder = self.lot("tenant")
        # #11743 : un occupant validated est empilé d'office ; un occupant en qa retient encore
        self.db.execute("UPDATE work_items SET state = 'qa', assignee = 'devb0'"
                        " WHERE id = %s", (int(holder["id"]),))
        storage.of(self.db).work_footprints.replace(
            int(holder["id"]), "manual", ["src/ameesh/storage/interface.py"],
            actor="test")
        basket = self.basket()
        storage.of(self.db).work_footprints.replace(
            int(basket["id"]), "manual", ["src/ameesh/storage/interface.py"],
            actor="test")
        rows = take_refusals.explain(self.cfg, self.db, now=self.now)
        row = self.row(rows, basket["id"])
        self.assertEqual(row["reason"], "footprint")
        self.assertIn("#%d" % int(holder["id"]), row["detail"])
        self.assertFalse(row["startable"])

    def test_a_basket_without_overlap_stays_ready(self):
        self.agent("dev0")
        holder = self.lot("tenant")
        self.db.execute("UPDATE work_items SET state = 'validated', assignee = 'devb0'"
                        " WHERE id = %s", (int(holder["id"]),))
        storage.of(self.db).work_footprints.replace(
            int(holder["id"]), "manual", ["src/ameesh/runner.py"], actor="test")
        basket = self.basket()
        storage.of(self.db).work_footprints.replace(
            int(basket["id"]), "manual", ["src/ameesh/storage/interface.py"],
            actor="test")
        rows = take_refusals.explain(self.cfg, self.db, now=self.now)
        row = self.row(rows, basket["id"])
        self.assertNotEqual(row["reason"], "footprint")
        self.assertTrue(row["startable"])


if __name__ == "__main__":
    import unittest
    unittest.main()

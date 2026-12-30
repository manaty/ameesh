# SPDX-License-Identifier: AGPL-3.0-only
"""#11503 (constat de revue de #11418) : sous `chained_sublots`, le balayage
§4 (`wip.sweep`) et sa revalidation (`unassign_surplus`) comptent les unités
— les sous-lots d'une fonctionnalité pour un —, comme la prise. Un agent
tenant deux sous-lots d'une fonctionnalité et un autre lot (deux unités pour
un plafond de deux) n'est pas en surplus ; un sous-lot dont la
fonctionnalité garde un autre lot en `build` n'est jamais rendu.

Projet sans réglage : le compte par lot d'avant."""
from __future__ import annotations

from ameesh import feature_chain, storage, wip, work

from .test_11418_sous_lots_plafond_releve import _Plafond


class BalayageUnitesTest(_Plafond):
    def aged(self, item, hours):
        self.db.execute("UPDATE work_items SET updated_at = now() - make_interval("
                        "hours => %s) WHERE id = %s", (int(hours), item["id"]))
        self.db.execute("UPDATE work_item_events SET created_at = now() - make_interval("
                        "hours => %s) WHERE work_item_id = %s", (int(hours), item["id"]))

    def scene(self, autres=1):
        """claude1 : deux sous-lots (les moins récemment actifs) d'une
        fonctionnalité, plus `autres` lots d'ailleurs."""
        self.agent("claude1", team="nexlink")
        a, b = self.lot("sous-lot a"), self.lot("sous-lot b")
        self.subfeature(a, b)
        others = [self.lot("autre %d" % i) for i in range(autres)]
        for item in (a, b, *others):
            self.build(item, "claude1")
        self.aged(a, 30)
        self.aged(b, 20)
        for i, item in enumerate(others):
            self.aged(item, 10 - i)
        return a, b, others

    def surplus(self, item, **kw):
        return storage.of(self.db).work.unassign_surplus(
            int(item["id"]), current="claude1", marker=work.WIP_EXCEPTION_MARK,
            prefixes=work.ASSIGN_NOTES, max_build=2, note="restitution",
            actor="ameesh", **kw)

    def assignee(self, item):
        return work.get(self.db, item["id"])["assignee"]

    def test_deux_unites_au_plafond_rien_n_est_rendu(self):
        self.chained("nexlink")
        a, b, (autre,) = self.scene()
        self.assertEqual(wip.sweep(self.cfg, self.db, dry_run=True), [])
        self.assertEqual(wip.sweep(self.cfg, self.db), [])
        for item in (a, b, autre):
            self.assertEqual(self.assignee(item), "claude1")
        # la revalidation seule refuse aussi
        self.assertIsNone(self.surplus(a, chain_apps=["nexlink"]))
        self.assertEqual(self.assignee(a), "claude1")

    def test_sans_reglage_le_surplus_par_lot_reste(self):
        a, _b, _ = self.scene()
        out = wip.sweep(self.cfg, self.db)
        self.assertEqual([int(r["item"]["id"]) for r in out], [int(a["id"])])
        self.assertIsNone(self.assignee(a))

    def test_le_surplus_rend_une_unite_pas_un_sous_lot(self):
        self.chained("nexlink")
        a, b, (x, y) = self.scene(autres=2)
        # trois unités pour deux : le sous-lot le moins actif n'en retire pas
        self.assertIsNone(self.surplus(a, chain_apps=["nexlink"]))
        out = wip.sweep(self.cfg, self.db)
        self.assertEqual([int(r["item"]["id"]) for r in out], [int(x["id"])])
        self.assertIsNone(self.assignee(x))
        for item in (a, b, y):
            self.assertEqual(self.assignee(item), "claude1")
        self.assertEqual(storage.of(self.db).work.count_builds(
            "claude1", chain_apps=feature_chain.apps_of(self.cfg)), 2)
        # idempotent : un second passage ne trouve plus rien
        self.assertEqual(wip.sweep(self.cfg, self.db), [])

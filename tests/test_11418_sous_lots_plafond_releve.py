# SPDX-License-Identifier: AGPL-3.0-only
"""#11418 (#11407 b) : sous `chained_sublots`, les sous-lots d'une
fonctionnalité comptent pour UN lot aux plafonds du §4 (`build`, lot non
démarré) ; un agent arrêté rend la fonctionnalité entière et le premier
preneur la reprend (réservation `chain_owner` déplacée) ; les lecteurs
restants du réglage le lisent.

Projet sans réglage : aucun changement."""
from __future__ import annotations

import unittest

from ameesh import feature_chain, host_release, project_plan, storage, work
from ameesh.storage.postgres.work import WorkItems

from .test_11407_sous_lots_enchaines import _Chaine


class _Plafond(_Chaine):
    def build(self, item, agent):
        self.db.execute("UPDATE work_items SET assignee = %s, state = 'build',"
                        " started_at = now() WHERE id = %s", (agent, item["id"]))

    def capped(self, item, agent, *, max_build=2, queued=False):
        return WorkItems(self.db).assign_capped(
            item["id"], agent, current=None, note="assigned to %s" % agent, actor="t",
            max_build=max_build, ready_only=True,
            take=queued, chain_apps=feature_chain.apps_of(self.cfg))

    def subfeature(self, *items):
        if not hasattr(self, "_parent"):
            self._parent = self.feature()
        for item in items:
            self.part_of(item, self._parent)


class PlafondTest(_Plafond):
    def scene(self):
        """claude1 tient deux sous-lots en `build` de la même fonctionnalité,
        et un troisième, libre, en est la suite."""
        self.agent("claude1", team="nexlink")
        a, b, c = self.lot("sous-lot a"), self.lot("sous-lot b"), self.lot("sous-lot c")
        self.subfeature(a, b, c)
        self.build(a, "claude1")
        self.build(b, "claude1")
        return a, b, c

    def test_la_fonctionnalite_compte_une_fois_au_plafond_build(self):
        self.chained("nexlink")
        _a, _b, c = self.scene()
        autre = self.lot("autre lot")
        # deux `build`, une seule unité : un lot d'ailleurs passe sous 2
        self.assertIsNotNone(self.capped(autre, "claude1"))
        # deux unités désormais : la suite de la fonctionnalité n'en ajoute pas
        self.assertIsNotNone(self.capped(c, "claude1"))

    def test_sans_reglage_le_compte_est_celui_d_avant(self):
        _a, _b, c = self.scene()
        autre = self.lot("autre lot")
        self.assertIsNone(self.capped(autre, "claude1"))
        self.assertIsNone(self.capped(c, "claude1"))

    def test_une_autre_unite_reste_retenue_au_plafond(self):
        self.chained("nexlink")
        a, b, _c = self.scene()
        self.build(self.lot("en cours ailleurs"), "claude1")
        # deux unités (la fonctionnalité, l'autre lot) : un troisième attend
        self.assertIsNone(self.capped(self.lot("troisième"), "claude1"))

    def test_lot_non_demarre_de_la_fonctionnalite_ne_retient_pas(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        b, c = self.lot("sous-lot b"), self.lot("sous-lot c")
        self.subfeature(b, c)
        # b est à claude1, pas démarré : c, de la même fonctionnalité, passe
        self.db.execute("UPDATE work_items SET assignee = 'claude1' WHERE id = %s", (b["id"],))
        self.assertIsNotNone(self.capped(c, "claude1", max_build=5, queued=True))
        # un lot d'ailleurs reste derrière le lot non démarré (#540)
        with self.assertRaises(storage.interface.PendingLot):
            self.capped(self.lot("autre"), "claude1", max_build=5, queued=True)

    def test_sans_reglage_le_lot_non_demarre_retient(self):
        self.agent("claude1", team="nexlink")
        b, c = self.lot("sous-lot b"), self.lot("sous-lot c")
        self.subfeature(b, c)
        self.db.execute("UPDATE work_items SET assignee = 'claude1' WHERE id = %s", (b["id"],))
        with self.assertRaises(storage.interface.PendingLot):
            self.capped(c, "claude1", max_build=5, queued=True)


class UniteTest(_Plafond):
    """Revues B de mty-amh-impl-11 et mty-amh-docs-01 (a8a26237f75a) : l'unité
    est la relation du contrat (`same_feature_sql`), pas une clé à un niveau."""

    def test_hierarchie_imbriquee_une_unite(self):
        # P parent, B part_of P, S part_of B : same_feature(B, S) — une unité
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        parent = self.feature("P")
        b, s, autre = self.lot("B"), self.lot("S"), self.lot("ailleurs")
        self.part_of(b, parent)
        self.part_of(s, b)
        self.build(b, "claude1")
        self.build(autre, "claude1")
        self.assertEqual(storage.of(self.db).work.count_builds(
            "claude1", chain_apps=["nexlink"]), 2)
        self.assertIsNotNone(self.capped(s, "claude1"))
        self.build(s, "claude1")
        self.assertEqual(storage.of(self.db).work.count_builds(
            "claude1", chain_apps=["nexlink"]), 2)
        self.assertEqual(storage.of(self.db).work.count_builds("claude1"), 3)

    def test_plusieurs_parents_un_parent_commun_suffit(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        p1, p2 = self.feature("P1"), self.feature("P2")
        a, c = self.lot("A"), self.lot("C")
        # A est partie de P1 et P2, C de P2 seul : P2 commun (min(parent) = P1
        # les séparait)
        for parent in (p1, p2):
            self.part_of(a, parent)
        self.part_of(c, p2)
        self.build(a, "claude1")
        self.build(self.lot("ailleurs"), "claude1")
        self.assertIsNotNone(self.capped(c, "claude1"))
        with self.subTest("lot non démarré"):
            d = self.lot("D")
            self.part_of(d, p2)
            self.db.execute("UPDATE work_items SET assignee = 'claude1' WHERE id = %s",
                            (d["id"],))
            e = self.lot("E")
            self.part_of(e, p2)
            self.assertIsNotNone(self.capped(e, "claude1", max_build=5, queued=True))

    def test_sans_reglage_le_compte_reste_par_lot(self):
        self.agent("claude1", team="nexlink")
        a, b = self.lot("a"), self.lot("b")
        self.subfeature(a, b)
        self.build(a, "claude1")
        self.build(b, "claude1")
        self.assertEqual(storage.of(self.db).work.count_builds("claude1"), 2)
        self.assertEqual(storage.of(self.db).work.count_builds(
            "claude1", chain_apps=["ailleurs"]), 2)


class ClotureTest(_Plafond):
    """Revues B de mty-amh-impl-11 et mty-amh-docs-01 (35d8f2101153) : A et B
    parties de P, B et C parties de Q — une seule unité, quel que soit l'ordre
    des identifiants (composante connexe, pas « un lot plus ancien »)."""

    def chaine(self, ordre):
        """Une scène par ordre, à son agent (`self.qui`)."""
        if not hasattr(self, "_reglage"):
            self._reglage = self.chained("nexlink")
        self.qui = "claude-" + ordre.lower()
        self.agent(self.qui, team="nexlink")
        p, q = self.feature("P"), self.feature("Q")
        lots = {nom: self.lot(nom) for nom in ordre}
        self.part_of(lots["A"], p)
        self.part_of(lots["B"], p)
        self.part_of(lots["B"], q)
        self.part_of(lots["C"], q)
        return lots

    def units(self):
        return storage.of(self.db).work.count_builds(self.qui, chain_apps=["nexlink"])

    def test_une_unite_dans_les_deux_ordres(self):
        for ordre in ("ABC", "ACB", "BAC", "CBA"):
            with self.subTest(ordre=ordre):
                lots = self.chaine(ordre)
                for lot in lots.values():
                    self.build(lot, self.qui)
                self.assertEqual(self.units(), 1)
                self.assertEqual(storage.of(self.db).work.count_builds(self.qui), 3)

    def test_le_lot_qui_relie_deux_unites_n_en_ajoute_pas(self):
        # A et C en build : deux unités (aucun parent commun) ; B les relie
        for ordre in ("ABC", "ACB"):
            with self.subTest(ordre=ordre):
                lots = self.chaine(ordre)
                self.build(lots["A"], self.qui)
                self.build(lots["C"], self.qui)
                self.assertEqual(self.units(), 2)
                autre = self.lot("ailleurs")
                self.assertIsNone(self.capped(autre, self.qui))
                self.assertIsNotNone(self.capped(lots["B"], self.qui))
                self.build(lots["B"], self.qui)
                self.assertEqual(self.units(), 1)

    def test_suite_atteinte_par_la_cloture_rejoint(self):
        # A et B en build (une unité, P), plus un autre lot : C (Q, avec B)
        # rejoint l'unité au plafond 2, dans les deux ordres
        for ordre in ("ABC", "ACB"):
            with self.subTest(ordre=ordre):
                lots = self.chaine(ordre)
                self.build(lots["A"], self.qui)
                self.build(lots["B"], self.qui)
                self.build(self.lot("ailleurs"), self.qui)
                self.assertIsNotNone(self.capped(lots["C"], self.qui))

    def test_lot_non_demarre_relie_par_la_cloture(self):
        # A non démarré à claude1 ; C n'a pas de parent commun avec A mais B,
        # ouvert à claude1, les relie : A ne retient pas la prise de C
        for ordre in ("ABC", "ACB"):
            with self.subTest(ordre=ordre):
                lots = self.chaine(ordre)
                self.db.execute("UPDATE work_items SET assignee = %s WHERE id IN (%s, %s)",
                                (self.qui, lots["A"]["id"], lots["B"]["id"]))
                self.build(lots["B"], self.qui)
                self.assertIsNotNone(self.capped(lots["C"], self.qui, max_build=5,
                                                 queued=True))

    def test_sans_reglage_trois_lots(self):
        self.agent("claude1", team="nexlink")
        p, q = self.feature("P"), self.feature("Q")
        a, b, c = self.lot("A"), self.lot("B"), self.lot("C")
        self.part_of(a, p)
        self.part_of(b, p)
        self.part_of(b, q)
        self.part_of(c, q)
        for lot in (a, b, c):
            self.build(lot, "claude1")
        self.assertEqual(storage.of(self.db).work.count_builds(
            "claude1", chain_apps=feature_chain.apps_of(self.cfg)), 3)


class PassePriseTest(_Plafond):
    """Revue B de mty-amh-docs-01 : la passe de prise (`auto_take`) relit le
    plafond avant `assign_capped` — elle compte les unités aussi."""

    def scene(self):
        """Deux sous-lots en `build` parqués (réveil futur : l'agent est au
        repos, #5037) ; un lot d'ailleurs est libre."""
        self.agent("claude1", team="nexlink")
        a, b = self.lot("sous-lot a"), self.lot("sous-lot b")
        self.subfeature(a, b)
        self.build(a, "claude1")
        self.build(b, "claude1")
        self.db.execute("UPDATE work_items SET wake_at = now() + interval '1 hour'"
                        " WHERE id = ANY(%s)", ([a["id"], b["id"]],))
        return self.lot("autre lot", priority=1)

    def test_deux_sous_lots_en_build_laissent_prendre(self):
        self.chained("nexlink")
        autre = self.scene()
        self.assertEqual(self.taken(), [autre["id"]])

    def test_sans_reglage_le_plafond_retient(self):
        self.scene()
        self.assertEqual(self.taken(), [])


class ReleveTest(_Plafond):
    def scene(self):
        """A gelé (qa) → B (build) → C (intake), tous de claude1 ; claude1
        s'arrête : ses lots sont rendus ensemble (#753)."""
        self.agent("claude2", team="nexlink")
        base, suite, fin = self.lot("sous-lot A"), self.lot("sous-lot B"), self.lot("sous-lot C")
        self.dependency(suite, base)
        self.dependency(fin, suite)
        self.freeze(base, "claude1")
        self.build(suite, "claude1")
        self.db.execute("UPDATE work_items SET assignee = 'claude1' WHERE id = %s",
                        (fin["id"],))
        returned = work.release_lots(self.db, "claude1", reason="agent stopped",
                                     actor="test")
        self.assertEqual(sorted(int(r["id"]) for r in returned),
                         sorted([base["id"], suite["id"], fin["id"]]))
        return base, suite, fin

    def test_la_fonctionnalite_passe_entiere_au_preneur(self):
        self.chained("nexlink")
        base, suite, fin = self.scene()
        # la base rendue ne réserve plus : B s'offre à tous, sans chain_owner
        offered = self.offered()
        self.assertIn(suite["id"], offered)
        self.assertIsNone(offered[suite["id"]])
        self.assertIsNotNone(self.guard(suite, "claude2"))
        holders = {i: work.get(self.db, i)["assignee"]
                   for i in (base["id"], suite["id"], fin["id"])}
        # la prise reprend la base gelée et la fin rendues : la réservation
        # passe au preneur
        self.assertEqual(holders, {base["id"]: "claude2", suite["id"]: "claude2",
                                   fin["id"]: "claude2"})
        journal = [e["note"] for e in work.events(self.db, base["id"])]
        self.assertTrue(any("handed over whole with lot #%d" % suite["id"] in n
                            for n in journal), journal)

    def test_sans_reglage_la_base_rendue_retient_comme_avant(self):
        base, suite, fin = self.scene()
        self.assertNotIn(suite["id"], self.offered())
        self.assertIsNone(self.guard(suite, "claude2"))
        self.assertIsNone(work.get(self.db, base["id"])["assignee"])

    def test_un_lot_jamais_attribue_n_est_pas_repris(self):
        self.chained("nexlink")
        base, suite, fin = self.scene()
        neuf = self.lot("sous-lot D, jamais attribué")
        self.subfeature(neuf)
        self.assertIsNotNone(self.guard(suite, "claude2"))
        self.assertIsNone(work.get(self.db, neuf["id"])["assignee"])


class LecteursTest(_Plafond):
    def test_plan_nomme_la_reservation(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base, suite = self.lot("sous-lot 1"), self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.freeze(base, "claude1")
        rows = {int(r["id"]): r for r in project_plan.report(
            self.db, "nexlink", cfg=self.cfg)["lots"]}
        self.assertTrue(rows[suite["id"]]["ready"])
        self.assertEqual(rows[suite["id"]]["reserved_to"], "claude1")

        self.chained()
        rows = {int(r["id"]): r for r in project_plan.report(
            self.db, "nexlink", cfg=self.cfg)["lots"]}
        self.assertFalse(rows[suite["id"]]["ready"])
        self.assertNotIn("reserved_to", rows[suite["id"]])

    def startable(self):
        lots = storage.of(self.db).operations.open_lots_activity(None)
        return {int(lot["id"]) for lot in host_release.startable_unassigned_lots(
            self.db, lots, now=self.now)}

    def test_reveil_d_hote_relève_seulement(self):
        """host_release : un sous-lot réservé ne réveille pas d'hôte (un agent
        libre ne le prend pas) ; après la relève, il le peut."""
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base, suite = self.lot("sous-lot 1"), self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.freeze(base, "claude1")
        self.assertNotIn(suite["id"], self.startable())
        work.release_lots(self.db, "claude1", reason="agent stopped", actor="test")
        self.assertIn(suite["id"], self.startable())
        self.chained()
        self.assertNotIn(suite["id"], self.startable())


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11407 : une fonctionnalité, un agent — le sous-lot suivant se prend sur un
prérequis GELÉ (`qa`/`validated`) porté par le même agent, sans attendre avis
ni fusion, derrière le réglage de projet `chained_sublots`.

Projet sans réglage : aucun changement (#2252, fusion seulement)."""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import feature_chain, mail, mechanics, storage, take_refusals, work
from ameesh.storage.postgres.work import WorkItems

from .test_4173_empreinte import _Empreintes
from .test_l1616_mechanics import MECHANICS


def canon(*apps, value="true"):
    """Le document du canon de banc (`MECHANICS`), `projects.<app>` réglé :
    la vraie compilation stricte, pas un objet fabriqué."""
    if not apps:
        return MECHANICS
    block = "projects:\n" + "".join(
        "  %s:\n    chained_sublots: %s\n" % (app, value) for app in apps)
    assert "projects: {}\n" in MECHANICS
    return MECHANICS.replace("projects: {}\n", block)


class _Chaine(_Empreintes):
    def chained(self, *apps):
        """Le réglage au canon appliqué : `mechanics.configured` rend le
        document compilé (même patch que `support.patch_mechanics`)."""
        patcher = mock.patch.object(mechanics, "configured",
                                    return_value=mechanics.compile_document(canon(*apps)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def feature(self, title="fonctionnalité"):
        """Le lot parent d'une fonctionnalité, tenu par un humain : il n'est
        ni offert ni pris par la passe."""
        parent = self.lot(title)
        self.db.execute("UPDATE work_items SET state = 'build', assignee = 'human:proprio',"
                        " started_at = now() WHERE id = %s", (parent["id"],))
        return parent

    def part_of(self, item, parent):
        storage.of(self.db).work_dependencies.add_link(
            int(item["id"]), int(parent["id"]), "part_of", actor="test")

    def dependency(self, item, blocker, *, feature=True):
        """La dépendance ; `feature` (défaut) range les deux lots dans la même
        fonctionnalité (`part_of` d'un même parent, revue B de 4ffa95ef7)."""
        storage.of(self.db).work_dependencies.add(
            int(item["id"]), int(blocker["id"]), actor="test")
        if feature:
            if not hasattr(self, "_parent"):
                self._parent = self.feature()
            self.part_of(item, self._parent)
            self.part_of(blocker, self._parent)

    def freeze(self, item, agent, *, state="qa", milestone=True):
        """Le jalon `frozen` écrit par le stockage, sans la porte du gel (qui
        interroge la forge), comme les témoins de #7760. `milestone=False` :
        l'état seul, sans gel (#6066, `work move` vers `qa`)."""
        if milestone:
            storage.of(self.db).work.add_milestone(
                int(item["id"]), "frozen", sha="%040x" % int(item["id"]), actor="test",
                verdict=None, note="")
        self.db.execute("UPDATE work_items SET assignee = %s, state = %s,"
                        " started_at = coalesce(started_at, now()),"
                        " branch = %s WHERE id = %s",
                        (agent, state, "lot/%d" % item["id"], item["id"]))

    def rest(self, agent):
        """L'agent a lu le courrier de sa prise et revient au repos."""
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()"
                        " WHERE recipient = %s", (agent,))
        self.agent(agent, team="nexlink")

    def offered(self):
        apps = feature_chain.apps_of(self.cfg)
        return {int(row["id"]): row.get("chain_owner")
                for row in storage.of(self.db).work.unassigned_lots(10, chain_apps=apps)}

    def guard(self, item, agent):
        return WorkItems(self.db).assign_capped(
            item["id"], agent, current=None, note="t", actor="t", max_build=5,
            ready_only=True, chain_apps=feature_chain.apps_of(self.cfg))


class ReglageTest(unittest.TestCase):
    def test_lecture_du_reglage_au_canon(self):
        """Revue B de ameesh-dev3 : le réglage vit au document du canon, lu par
        le lecteur strict ; `release.projects` (configuration d'hôte) n'est
        plus touché."""
        doc = mechanics.compile_document(canon("Nexlink"))
        self.assertTrue(doc.override("Nexlink").chained_sublots)
        self.assertEqual(feature_chain.of_document(doc).apps, ("nexlink",))
        # absent : false, la règle d'avant
        doc = mechanics.compile_document(canon())
        self.assertIsNone(feature_chain.of_document(doc))
        plain = MECHANICS.replace("projects: {}\n",
                                  "projects:\n  nexlink:\n    production:\n      branch: main\n")
        self.assertFalse(mechanics.compile_document(plain).override("nexlink").chained_sublots)
        # une valeur non booléenne est refusée en dur
        with self.assertRaises(mechanics.MechanicsError) as ctx:
            mechanics.compile_document(canon("nexlink", value="oui"))
        self.assertIn("chained_sublots", str(ctx.exception))

    def test_canon_illisible_n_enchaine_pas(self):
        with mock.patch.object(mechanics, "configured",
                               side_effect=mechanics.MechanicsError("illisible")):
            self.assertIsNone(feature_chain.apps_of(object()))
        self.assertIsNone(feature_chain.apps_of(None))

    def test_sql_sans_reglage_et_preneur_douteux(self):
        self.assertEqual(feature_chain.exempt_sql("i", "b", None), "false")
        chain = feature_chain.Chain(("nexlink",), taker="a' OR true --")
        self.assertEqual(feature_chain.exempt_sql("i", "b", chain), "false")

    def test_reservation(self):
        self.assertTrue(feature_chain.may_take({}, "claude2"))
        self.assertTrue(feature_chain.may_take({"chain_owner": "claude1"}, "claude1"))
        self.assertFalse(feature_chain.may_take({"chain_owner": "claude1"}, "claude2"))


class PriseTest(_Chaine):
    def test_sans_reglage_rien_ne_change(self):
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.dependency(suite, base)
        self.freeze(base, "claude1")

        self.assertNotIn(suite["id"], self.offered())
        self.assertIsNone(self.guard(suite, "claude1"))
        self.assertEqual(self.taken(), [])
        # un autre projet porte le réglage : celui-ci reste inchangé
        self.chained("ailleurs")
        self.assertNotIn(suite["id"], self.offered())
        self.assertEqual(self.taken(), [])

    def test_le_porteur_prend_la_suite_sur_un_prerequis_gele(self):
        self.chained("nexlink")
        self.agent("claude2", team="nexlink")
        self.agent("claude1", team="nexlink")
        for state in ("qa", "validated"):
            with self.subTest(state=state):
                base = self.lot("sous-lot 1 %s" % state)
                suite = self.lot("sous-lot 2 %s" % state, priority=1)
                self.dependency(suite, base)
                self.freeze(base, "claude1", state=state)

                self.assertEqual(self.offered().get(suite["id"]), "claude1")
                taken = self.take()
                self.assertEqual([(t["item"]["id"], t["agent"]) for t in taken],
                                 [(suite["id"], "claude1")])
                # la fusion reste retenue : la base n'est pas fusionnée
                edge = storage.of(self.db).work_dependencies.for_items([suite["id"]])[0]
                self.assertTrue(edge["blocking"])
                self.rest("claude1")
                self.db.execute("UPDATE work_items SET state = 'merged',"
                                " started_at = now() WHERE id = ANY(%s)",
                                ([base["id"], suite["id"]],))

    def test_une_lecture_du_canon_par_passage(self):
        # #5005 (CI du paquet h-20261229-07) : la file enchaînée est lue au
        # document de la prise, une fois, à la première prise tentée.
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.dependency(suite, base)
        self.freeze(base, "claude1")
        with mock.patch.object(mechanics, "configured",
                               return_value=mechanics.compile_document(canon("nexlink"))) as read:
            taken = self.take()
        self.assertEqual([(t["item"]["id"], t["agent"]) for t in taken],
                         [(suite["id"], "claude1")])
        read.assert_called_once()

    def test_aucun_autre_agent_ne_prend_le_sous_lot_reserve(self):
        self.chained("nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.dependency(suite, base)
        self.freeze(base, "claude1")

        self.assertEqual(self.taken(), [])
        self.assertIsNone(self.guard(suite, "claude2"))
        self.assertIsNotNone(self.guard(suite, "claude1"))

    def test_motif_affiche_n_est_plus_le_prerequis(self):
        self.chained("nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.dependency(suite, base)
        self.freeze(base, "claude1")
        rows = {int(r["id"]): r for r in take_refusals.explain(
            self.cfg, self.db, now=self.now, min_age=0)}
        self.assertNotEqual(rows[suite["id"]]["reason"], "prerequisite")

        self.chained()
        rows = {int(r["id"]): r for r in take_refusals.explain(
            self.cfg, self.db, now=self.now, min_age=0)}
        self.assertEqual(rows[suite["id"]]["reason"], "prerequisite")

    def test_motif_affiche_sur_empreinte_chevauchee(self):
        """Revue P2 de ameesh-dev3 : base gelée `qa` qui chevauche l'empreinte
        — le motif est celui du seul preneur, ni `footprint` ni `prerequisite`."""
        self.chained("nexlink")
        self.agent("claude2", team="nexlink")
        self.agent("claude1", team="nexlink")
        mail.send(self.db, "orchestrateur", "claude1", "un courrier non lu : occupé")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.footprint(base, "src/ameesh/backlog.py")
        self.footprint(suite, "src/ameesh")
        self.dependency(suite, base)
        self.freeze(base, "claude1")
        rows = {int(r["id"]): r for r in take_refusals.explain(
            self.cfg, self.db, now=self.now, min_age=0)}
        self.assertNotIn(rows[suite["id"]]["reason"], ("footprint", "prerequisite"))

        self.chained()
        rows = {int(r["id"]): r for r in take_refusals.explain(
            self.cfg, self.db, now=self.now, min_age=0)}
        self.assertIn(rows[suite["id"]]["reason"], ("footprint", "prerequisite"))

    def test_prerequis_en_cours_ou_deux_porteurs_retiennent(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1, en cours", assignee="claude1")
        suite = self.lot("sous-lot 2", priority=1)
        self.dependency(suite, base)
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s", (base["id"],))
        self.assertNotIn(suite["id"], self.offered())
        self.assertIsNone(self.guard(suite, "claude1"))

        self.freeze(base, "claude1")
        autre = self.lot("autre base")
        self.dependency(suite, autre)
        self.freeze(autre, "claude3")
        self.assertNotIn(suite["id"], self.offered())
        self.assertIsNone(self.guard(suite, "claude1"))
        self.assertIsNone(self.guard(suite, "claude3"))

    def test_sans_fonctionnalite_commune_ou_hors_projet_retient(self):
        """Revue B de mty-amh-impl-11 : témoins négatifs de la preuve commune
        de fonctionnalité et de projet."""
        self.chained("nexlink", "ailleurs")
        self.agent("claude1", team="nexlink")
        cases = {}
        # aucune fonctionnalité déclarée
        base, suite = self.lot("base sans parent"), self.lot("suite sans parent")
        self.dependency(suite, base, feature=False)
        self.freeze(base, "claude1")
        cases["sans parent"] = suite
        # deux fonctionnalités distinctes
        base, suite = self.lot("base de A"), self.lot("suite de B")
        self.dependency(suite, base, feature=False)
        self.part_of(base, self.feature("A"))
        self.part_of(suite, self.feature("B"))
        self.freeze(base, "claude1")
        cases["deux parents"] = suite
        # même parent, mais la base est d'un autre projet (réglé lui aussi)
        parent = self.feature("C")
        base, suite = self.lot("base ailleurs", app="ailleurs"), self.lot("suite nexlink")
        self.dependency(suite, base, feature=False)
        self.part_of(base, parent)
        self.part_of(suite, parent)
        self.freeze(base, "claude1")
        cases["autre projet"] = suite

        offered = self.offered()
        for name, item in cases.items():
            with self.subTest(case=name):
                self.assertNotIn(item["id"], offered)
                self.assertIsNone(self.guard(item, "claude1"))
        self.assertEqual(self.taken(), [])

    def test_suite_partie_du_lot_decoupe(self):
        """Le lot découpé reste le premier sous-lot : sa suite, `part_of` de
        lui et dépendante, s'enchaîne sur sa tête gelée."""
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("lot découpé, tranche 1")
        suite = self.lot("suite a", priority=1)
        self.dependency(suite, base, feature=False)
        self.part_of(suite, base)
        self.freeze(base, "claude1")
        self.assertEqual(self.offered().get(suite["id"]), "claude1")
        self.assertEqual([t["item"]["id"] for t in self.take()], [suite["id"]])

    def test_qa_sans_gel_retient(self):
        """Revue B de mty-amh-impl-11 et mty-amh-docs-01 : un état `qa` sans
        jalon `frozen` n'offre aucune tête où empiler — liste, garde, plan et
        motif d'empreinte retiennent comme avant."""
        from ameesh import project_plan
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("base en qa sans gel")
        suite = self.lot("suite", priority=1)
        self.footprint(base, "src/ameesh/backlog.py")
        self.footprint(suite, "src/ameesh")
        self.dependency(suite, base)
        self.freeze(base, "claude1", milestone=False)

        self.assertNotIn(suite["id"], self.offered())
        self.assertIsNone(self.guard(suite, "claude1"))
        rows = {int(r["id"]): r for r in storage.of(self.db).work.project_plan_rows(
            "nexlink", chain_apps=feature_chain.apps_of(self.cfg))}
        self.assertIsNone(rows[suite["id"]]["chain_owner"])
        self.assertIn(base["id"], rows[suite["id"]]["blocking_dependencies"])
        self.assertTrue(rows[suite["id"]]["footprint_overlap"])
        report = project_plan.report(self.db, "nexlink", cfg=self.cfg, now=self.now)
        self.assertNotIn(suite["id"], report["ready"])
        explained = {int(r["id"]): r for r in take_refusals.explain(
            self.cfg, self.db, now=self.now, min_age=0)}
        self.assertIn(explained[suite["id"]]["reason"], ("prerequisite", "footprint"))
        self.assertEqual(self.taken(), [])

        # le gel arrive : la suite s'enchaîne
        storage.of(self.db).work.add_milestone(
            int(base["id"]), "frozen", sha="%040x" % int(base["id"]), actor="test",
            verdict=None, note="")
        self.assertEqual(self.offered().get(suite["id"]), "claude1")

    def test_porteur_humain_n_enchaine_pas(self):
        self.chained("nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.freeze(base, "human:proprio")
        self.assertNotIn(suite["id"], self.offered())

    def test_empreinte_chevauchee_du_prerequis_gele(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2", priority=1)
        self.footprint(base, "src/ameesh/backlog.py")
        self.footprint(suite, "src/ameesh")
        self.dependency(suite, base)
        self.freeze(base, "claude1")

        self.assertEqual(self.offered().get(suite["id"]), "claude1")
        self.assertEqual([t["item"]["id"] for t in self.take()], [suite["id"]])

    def test_chaine_de_trois_sous_lots(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.agent("claude2", team="nexlink")
        un, deux, trois = (self.lot("sous-lot %d" % i, priority=1) for i in (1, 2, 3))
        self.dependency(deux, un)
        self.dependency(trois, deux)
        self.freeze(un, "claude1")

        self.assertNotIn(trois["id"], self.offered())
        self.assertEqual([(t["item"]["id"], t["agent"]) for t in self.take()],
                         [(deux["id"], "claude1")])
        self.freeze(deux, "claude1")
        self.rest("claude1")
        self.assertEqual(self.offered().get(trois["id"]), "claude1")
        self.assertEqual([(t["item"]["id"], t["agent"]) for t in self.take()],
                         [(trois["id"], "claude1")])


if __name__ == "__main__":
    unittest.main()

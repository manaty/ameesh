# SPDX-License-Identifier: AGPL-3.0-only
"""#10240 — un agent déclaré codex exécuté en repli deepseek reste sur un siège
codex : la désignation et les alertes le comptent encore codex.

Constat de mty-amh-impl-11 (#251225, 10/12 20:43Z) : profil `harness: codex`,
session réelle `deepseek-flash`. La porte comptait bien son avis comme
deepseek (reçu exact), mais la marque du gel le nommait codex : la désignation
gardait le siège, et l'alerte « famille codex en pause » le comptait comme un
relecteur codex joignable.

Attendu :
1. la désignation lit la famille **vivante** (`registry.live_harness`) comme la
   sélection le fait déjà ;
2. un siège dont le tenant a changé de famille est libéré et remplacé ; sans
   remplaçant il est retiré de la désignation (marque `waiting`), jamais
   laissé sur un siège qu'il ne peut plus couvrir ;
3. l'avis d'un tel agent compte pour la famille de son reçu exact, donc
   l'alerte de pause ne voit plus codex couvert par lui.
"""
from __future__ import annotations

import unittest

from ameesh import debit, registry, work
from ameesh import review_designation as rd
from ameesh import review_designation_activation as act
from ameesh import review_family_paused as pause

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture
from .test_3292_debit import H, T, event, frozen, verdict
from .test_4779_reviewer_profile import agent_row
from .test_5430_debit_waiting_mark import FAMILIES, HEAD, designated_mark


class FamilyDriftReseatTest(_ActivationFixture, PgTestCase):
    """Le siège dont le tenant a changé de famille, sur une vraie base."""

    def _agent(self, name, harness):
        registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                        cwd=self.repo.root, status="idle")
        self.db.execute("UPDATE agent_registry SET team = 'ameesh' WHERE name = %s",
                        (name,))

    def _drift(self, name, harness="deepseek"):
        """Le profil reste `harness`, la session vivante passe à `harness`."""
        self.db.execute(
            "UPDATE agent_registry SET session_id = %s, session_origin = %s,"
            " session_harness = %s WHERE name = %s",
            ("s-" + name, "s-" + name, harness, name))

    def _column(self):
        return sorted(self.db.query(
            "SELECT reviewers FROM work_items WHERE id = %s",
            (self.lot,))[0]["reviewers"] or [])

    def _verdict(self, actor, harness):
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor=actor, verdict="ok", repo=self.repo.root,
                              after_commit=[])
        # La porte sensible ne lit qu'un avis porté par son reçu exact (#1465).
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)",
            ("milestone:" + str(int(mark["id"])), self.frozen, actor,
             "s-" + harness, harness, self.lot))
        return mark

    def _designated(self):
        return act.reviewers(self.cfg, self.db, self.lot)["designation"]

    def test_un_siege_en_derive_est_remplace_par_sa_famille(self):
        _, out = self.freeze()
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r1", "r2"], out)
        # r2 déclare codex mais tourne en repli deepseek (famille de l'auteur) ;
        # r3, vraiment codex, peut reprendre le siège.
        self._agent("r3", "codex")
        self._drift("r2")
        report = act.reassign_unreachable(self.cfg, self.db)
        self.assertEqual(report["examined"], 1, report)
        self.assertEqual(report["reassigned"], 1, report)
        self.assertEqual(report["released"], 0, report)
        noted = self._designated()
        self.assertEqual(noted["state"], rd.DESIGNATED, noted)
        self.assertEqual(sorted(r["name"] for r in noted["reviewers"]),
                         ["r1", "r3"])
        self.assertEqual(self._column(), ["r1", "r3"])
        self.assertIn("family changed: codex -> deepseek",
                      self.notes(act.REASSIGN_PREFIX)[-1])
        self.assertIn("r3", self.notes(act.REASSIGN_PREFIX)[-1])
        # Le siège déplacé ne revient pas : la marque et la colonne sont à jour.
        again = act.reassign_unreachable(self.cfg, self.db)
        self.assertEqual(again["examined"], 0, again)
        self.assertEqual(again["reassigned"], 0, again)
        self.assertEqual([m["recipient"] for m in self.mailbox()
                          if m["kind"] == rd.REQUEST_KIND].count("r3"), 1)

    def test_un_siege_en_derive_sans_remplacant_est_libere(self):
        _, out = self.freeze()
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r1", "r2"], out)
        # Aucun autre codex : le siège ne peut pas être repourvu. Il est
        # libéré au lieu de rester désigné pour une famille qu'il ne rend pas.
        self._drift("r2")
        report = act.reassign_unreachable(self.cfg, self.db)
        self.assertEqual(report["examined"], 1, report)
        self.assertEqual(report["released"], 1, report)
        self.assertEqual(report["waiting"], 0, report)
        noted = self._designated()
        self.assertEqual(noted["state"], rd.WAITING, noted)
        self.assertEqual([r["name"] for r in noted["reviewers"]], ["r1"], noted)
        self.assertEqual(self._column(), ["r1"])
        self.assertIn("family changed: codex -> deepseek",
                      self.notes(act.REASSIGN_PREFIX)[-1])
        self.assertIn("released", self.notes(act.REASSIGN_PREFIX)[-1])
        alert = [m for m in self.mailbox() if m["recipient"] == "pilot"][-1]
        self.assertIn("family change", alert["body"])
        self.assertTrue((alert["payload"] or {}).get("review_designation", {})
                        .get("released"))
        # La marque d'attente est l'état effectif : la passe suivante ne
        # redésigne ni ne relance le siège.
        again = act.reassign_unreachable(self.cfg, self.db)
        self.assertEqual(again["examined"], 0, again)
        self.assertEqual(again["released"], 0, again)
        self.assertEqual(self._column(), ["r1"])

    def test_un_avis_rendu_sous_la_famille_enregistree_garde_le_siege(self):
        # L'inverse du constat : r2 a voté codex **avant** de passer deepseek.
        # La porte lit ce reçu exact ; remplacer le siège ne rendrait rien.
        _, out = self.freeze()
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r1", "r2"], out)
        self._verdict("r2", "codex")
        self._drift("r2")
        report = act.reassign_unreachable(self.cfg, self.db)
        self.assertEqual(report["examined"], 0, report)
        self.assertEqual(report["skipped"], 1, report)
        self.assertEqual(self._column(), ["r1", "r2"])
        self.assertEqual(act.reviewers(self.cfg, self.db, self.lot)
                         ["designation"]["state"], rd.DESIGNATED)


class FamilyDriftCountingTest(unittest.TestCase):
    """Le compte d'avis et l'alerte lisent le reçu exact, pas la marque."""

    def rows(self):
        rows = [agent_row("author", harness="deepseek")]
        for name, harness in (("r1", "claude"), ("r2", "codex")):
            rows.append(agent_row(name, harness=harness))
        # r2 déclare codex mais sa session vivante est deepseek : le vivier de
        # l'alerte le voit comme un agent deepseek (famille de l'auteur).
        rows[-1]["session_harness"] = "deepseek"
        paused = agent_row("cx1", harness="codex", status="blocked")
        paused.update(session_account="primary", status_text=(
            "budget : pause (account primary, seven_day 80%%) until reset@%d; cap"
            % (T + H)))
        rows.append(paused)
        return rows

    def inputs(self):
        ident = 4242
        item = {"id": ident, "title": "dérive de famille", "app": "ameesh",
                "assignee": "author", "priority": 2}
        milestone = frozen(ident, ident + 100, T - 4 * H, sha=HEAD)
        noted = event(ident, ident + 200, T - 4 * H, designated_mark(
            ident, ident + 100, reviewers=(("r2", "codex"), ("r1", "claude")),
            authors=(("author", "deepseek"),)))
        # r2 a rendu son avis sous deepseek (reçu exact), alors que la marque
        # l'avait désigné codex ; r1 a rendu le sien sous claude.
        return (item, [milestone,
                       verdict(ident, ident + 300, T - H, "r2", "ok", sha=HEAD),
                       verdict(ident, ident + 301, T - H, "r1", "ok", sha=HEAD)],
                noted)

    def designation(self, resolver):
        _item, milestones, noted = self.inputs()
        return debit.designations(
            milestones, [noted],
            agent_families={"author": "deepseek", "r1": "claude",
                            "r2": "codex"},
            verdict_family=resolver)

    def test_le_verdict_ne_couvre_plus_la_famille_de_la_marque(self):
        # Sans la preuve du reçu, la marque nomme codex : le compte historique
        # reste celui d'avant #10240 (et la porte, elle, lit le reçu).
        before = self.designation(None)
        self.assertEqual(before["acquired"], 2, before)
        self.assertEqual(before["acquired_families"], ["claude", "codex"])
        # Avec le reçu exact, r2 est deepseek — la famille de l'auteur : une
        # seule famille indépendante reste acquise.
        after = self.designation(
            lambda mark: "deepseek" if mark.get("actor") == "r2" else "claude")
        self.assertEqual(after["acquired"], 1, after)
        self.assertEqual(after["shortfall"], 1, after)
        # Le détail nomme la famille du reçu (deepseek, famille de l'auteur,
        # écartée du compte) et plus codex ; `blocked` retranche les auteurs.
        self.assertNotIn("codex", after["acquired_families"])
        self.assertIn("claude", after["acquired_families"])

    def test_l_alerte_ne_croit_plus_codex_couvert(self):
        designation = self.designation(
            lambda mark: "deepseek" if mark.get("actor") == "r2" else "claude")
        pauses = pause.blocked(designation, self.rows(), project="ameesh",
                               families=FAMILIES, now=T)
        self.assertEqual([entry["family"] for entry in pauses], ["codex"])
        # Témoin de la régression : sans le reçu, la marque fait croire codex
        # couvert et l'alerte disparaît.
        self.assertEqual(pause.blocked(self.designation(None), self.rows(),
                                       project="ameesh", families=FAMILIES,
                                       now=T), [])


if __name__ == "__main__":
    unittest.main()

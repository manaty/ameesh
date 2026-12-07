# SPDX-License-Identifier: AGPL-3.0-only
"""#9943 : regeler un lot validé quand l'écart gel → tête publiée ne touche
que des tests et que `verdict_carry` reporterait les avis.

Constat #9909/#9914 du 06/12 : le pilote adapte un test après le gel, la CI
tourne sur la nouvelle tête, mais le gel reste l'ancienne. Le report des avis
(canon §2) ne s'applique qu'au gel : sans regel, le composeur écarte le lot
`freeze-not-head` et la CI verte est perdue. Le passage de l'exécuteur doit
poser le regel sur la **tête publiée**, reporter les verdicts et journaliser.

Ce fichier réutilise la fixture de #2487 (dépôt, canon, deux relecteurs
indépendants) : `adapt_test` ajoute une adaptation de test sur la branche du
lot, exactement le cas du constat.
"""
from __future__ import annotations

from ameesh import plan_git, storage, verdict_carry, work

from .test_2487_designation_carry import _Fixture


class AutoRefreezeTest(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        # la mémoire des règles examinées est celle du processus (#9943)
        verdict_carry._refreeze_seen.clear()
        self.addCleanup(verdict_carry._refreeze_seen.clear)

    # -- helpers ----------------------------------------------------------
    def _validated(self):
        _, outcome = self.freeze(self.repo.reviewed)
        self.assertEqual(outcome["state"], "designated", outcome)
        self.verdict("rev1", self.repo.reviewed)
        self.verdict("rev2", self.repo.reviewed)
        # les reçus de provenance sont écrits après le jalon ; la validation
        # du jalon les a donc lus absents. On relit la porte avec les reçus.
        storage.of(self.db).work._sync_validation(self.lot, "ameesh")
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.db.execute("DELETE FROM agent_mailbox")

    def _observe(self, head: str) -> None:
        storage.of(self.db).work.set_branch_head(
            self.lot, "lot/9-x", head)

    def _adapt(self) -> str:
        """L'adaptation de test poussée, avec sa preuve de provenance.

        Un vrai push d'agent écrit le reçu du commit ; sans lui, la porte
        sensible refuse la tête (« author provenance unknown »), et le test
        mesurerait ce défaut au lieu du regel."""
        head = self.repo.adapt_test()
        self.receipt(head)
        return head

    def _freeze(self) -> dict:
        return plan_git.latest_freeze(work.milestones(self.db, self.lot))

    def _verdicts_on(self, sha: str) -> list:
        return [mark for mark in work.milestones(self.db, self.lot)
                if mark.get("kind") == "verdict"
                and plan_git.same_commit(mark.get("sha"), sha)]

    def _mine(self, report) -> list:
        return [entry for entry in report if entry.get("lot") == self.lot]

    # -- witnesses --------------------------------------------------------
    def test_a_test_adaptation_is_refrozen_and_its_verdicts_carried(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt()
        self._observe(head)

        report = verdict_carry.run_pass(self.cfg, self.db)

        mine = self._mine(report)
        self.assertEqual([entry["result"] for entry in mine], ["refrozen"], report)
        self.assertEqual(mine[0]["frozen"][:12], frozen[:12])
        self.assertEqual(mine[0]["published"], head)
        latest = self._freeze()
        self.assertEqual(latest["sha"], head)
        # le lot revient en validated par le quorum reporté, pas par un avis
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(sorted(mark["actor"] for mark in self._verdicts_on(head)),
                         ["rev1", "rev2"])
        self.assertEqual(self.review_mail(), [])
        self.assertTrue(self.gate(head)["ok"], self.gate(head)["why"])
        # la ligne de journal porte la preuve et le motif du lot
        notes = self.notes(verdict_carry.AUTO_REGEL)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("tests only", notes[0])
        self.assertIn("verdicts carried", notes[0])
        self.assertIn("#9943", notes[0])
        # une fois regelé, le passage ne refait ni récupération ni preuve
        self.assertEqual(self._mine(verdict_carry.run_pass(self.cfg, self.db)), [])

    def test_a_non_test_delta_is_not_refrozen(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self.repo.author_commit("contenu du lot, corrigé\n")
        self._observe(head)

        report = verdict_carry.run_pass(self.cfg, self.db)

        self.assertEqual(self._mine(report), [])
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

    def test_a_dry_run_proves_the_refreeze_without_writing(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt()
        before = (len(self.notes()), len(self.review_mail()))

        result = verdict_carry.auto_refreeze(
            self.cfg, self.db, self.lot, dry_run=True)

        self.assertEqual(result["result"], "would-refreeze", result)
        self.assertEqual(result["published"], head)
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual((len(self.notes()), len(self.review_mail())), before)

    def test_a_test_commit_without_provenance_is_not_refrozen(self):
        # Un commit de test poussé sans reçu ferait refuser la tête par la
        # porte sensible (« author provenance unknown ») : le regel
        # n'échangerait une validation acquise contre un lot en qa.
        self._validated()
        frozen = self._freeze()["sha"]
        head = self.repo.adapt_test()
        self._observe(head)

        report = verdict_carry.run_pass(self.cfg, self.db)

        self.assertEqual(self._mine(report), [])
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

    def test_an_unobserved_head_is_not_guessed(self):
        # Le tri du passage est sans git : une tête que le relevé n'a pas vue
        # ne déclenche aucune récupération. Le composeur, lui, la nommera
        # `freeze-not-head` ; c'est le prix d'un passage qui ne fetch pas
        # chaque lot validé à chaque tour.
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt()

        report = verdict_carry.run_pass(self.cfg, self.db)

        self.assertEqual(self._mine(report), [])
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertNotEqual(frozen, head)


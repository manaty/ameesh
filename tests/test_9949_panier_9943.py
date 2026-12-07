# SPDX-License-Identifier: AGPL-3.0-only
"""#9949 : les suites N de la relecture #9943 (panier des défauts non bloquants).

Trois défauts relevés sur le regel automatique (#9943) :

1. `planned["provisional"]` : la marque écrite au gel est une provision que
   `carry` accomplit (#5481). Le témoin la lit dans la ligne de journal du gel
   et prouve l'effet, au lieu de supposer le drapeau inerte ;
2. un commit de test poussé par un **relecteur désigné** ferait de lui un
   auteur de la nouvelle tête : la porte refuserait la tête et la validation
   serait perdue. Le regel doit s'abstenir ;
3. un refus durable de la porte (ex. `guard_ownership`) était rejoué à chaque
   passage (~300 s) : il est mémorisé comme les autres issues sans suite.

La fixture est celle de #2487/#9943 : un lot gelé, un canon actif, deux
relecteurs indépendants.
"""
from __future__ import annotations

from unittest import mock

from ameesh import plan_git, storage, verdict_carry, work
from ameesh import review_designation_activation as act

from .test_2487_designation_carry import _Fixture


class Panier9943Test(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        verdict_carry._refreeze_seen.clear()
        self.addCleanup(verdict_carry._refreeze_seen.clear)

    # -- helpers (mêmes gestes que tests/test_9943_auto_regel.py) ----------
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
        storage.of(self.db).work.set_branch_head(self.lot, "lot/9-x", head)

    def _adapt(self, actor: str = "author", harness: str = "deepseek") -> str:
        """L'adaptation de test poussée, avec le reçu de son auteur.

        `actor` nomme le reçu : `author` pour un vrai push d'auteur, un
        relecteur (`rev1`) pour le cas #9949."""
        head = self.repo.adapt_test()
        self._receipt(head, actor, harness)
        return head

    def _receipt(self, sha: str, actor: str, harness: str) -> None:
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("commit:" + sha, sha, actor, "s-" + harness, harness, self.lot))

    def _freeze(self) -> dict:
        return plan_git.latest_freeze(work.milestones(self.db, self.lot))

    def _mine(self, report) -> list:
        return [entry for entry in report if entry.get("lot") == self.lot]

    # -- 1. la marque du gel est bien une provision -----------------------
    def test_the_carried_mark_written_at_the_freeze_is_provisional(self):
        # Le commentaire du regel promet que la marque écrite au gel est une
        # provision que `carry` accomplit (#5481). On empêche le report de
        # l'accomplir pour lire la marque telle que le gel l'a écrite.
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt()
        self._observe(head)
        not_carried = {"lot": self.lot, "result": "not-carried",
                       "detail": "refus simulé pour lire la marque du gel",
                       "carried": [], "refused": [], "frozen": head,
                       "tip": head, "target": "main"}

        with mock.patch.object(verdict_carry, "carry", return_value=not_carried), \
                mock.patch.object(act, "carried_plan", return_value=None), \
                mock.patch.object(act, "designate_deferred") as deferred:
            result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot)

        self.assertEqual(result["result"], "refrozen", result)
        self.assertEqual(self._freeze()["sha"], head)
        marks = [verdict_carry.carried_mark_of(note)
                 for note in self.notes(verdict_carry.CARRIED_MARK_PREFIX)]
        self.assertTrue(marks, self.notes())
        self.assertTrue(marks[0].get("provisional"), marks[0])
        # la reprise de repli a bien été demandée : c'est elle qui remplace
        # une provision restée sans report par une désignation réelle.
        deferred.assert_called_once()
        self.assertEqual(self._freeze()["sha"], head)

    # -- 2. un commit de test d'un relecteur désigné n'est pas regelé ------
    def test_a_test_commit_written_by_a_designated_reviewer_is_not_refrozen(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt(actor="rev1", harness="claude")
        self._observe(head)

        result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot)

        self.assertEqual(result["result"], "not-applicable", result)
        self.assertIn("designated reviewer", result["detail"], result)
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

    # -- 3. un refus durable est mémorisé, pas rejoué à chaque passage -----
    def test_a_durable_refusal_is_memorized(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._adapt()
        self._observe(head)
        refusal = work.WorkError(
            "freeze refused (owned-by-open-lot): head %s belongs to open lot "
            "#9999" % head[:12])

        with mock.patch.object(verdict_carry.work, "milestone",
                               side_effect=refusal) as milestone:
            first = verdict_carry.run_pass(self.cfg, self.db)

        mine = self._mine(first)
        self.assertEqual([entry["result"] for entry in mine], ["refused"], first)
        self.assertIn("re-freeze refused", verdict_carry.describe(mine[0]))
        self.assertEqual(milestone.call_count, 1)
        self.assertIn(self.lot, verdict_carry._refreeze_seen)
        # le refus n'a rien écrit : le gel et la validation sont intacts
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

        # deuxième passage : l'empreinte n'a pas bougé, rien n'est rejoué
        with mock.patch.object(verdict_carry.work, "milestone") as again:
            second = verdict_carry.run_pass(self.cfg, self.db)

        self.assertEqual(self._mine(second), [])
        again.assert_not_called()

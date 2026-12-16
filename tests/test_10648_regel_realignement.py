# SPDX-License-Identifier: AGPL-3.0-only
"""#10648 : regeler un lot validé quand la tête publiée n'est qu'un
réalignement du gel sur la cible (fusion de la cible ou rebase).

Constat nexlink #10493 du 15/12 : la tête publiée fusionne `develop`, le gel
reste l'ancienne tête ; ~1 h perdue et une demande d'avis sur un contenu
identique. `auto_refreeze` (#9943) ne regelait que le delta « tests seuls » en
avance rapide ; il regèle désormais un réalignement prouvé par le report
(`realigned`), jamais une adaptation ni un contenu d'auteur.
"""
from __future__ import annotations

from ameesh import verdict_carry, work

from .test_2487_designation_carry import _Fixture, _git
from . import test_9943_auto_regel as base


class RealignmentRefreezeTest(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        verdict_carry._refreeze_seen.clear()
        self.addCleanup(verdict_carry._refreeze_seen.clear)

    # mêmes aides que #9943, sans en rejouer les témoins
    _validated = base.AutoRefreezeTest._validated
    _observe = base.AutoRefreezeTest._observe
    _adapt = base.AutoRefreezeTest._adapt
    _freeze = base.AutoRefreezeTest._freeze
    _verdicts_on = base.AutoRefreezeTest._verdicts_on
    _mine = base.AutoRefreezeTest._mine

    def _replayed(self) -> str:
        """Le rebase de la tête relue sur la cible, publié sur la branche du lot."""
        head = self.repo.replay_reviewed()
        _git(self.repo.root, "branch", "-f", "lot/9-x", head)
        return head

    def _refrozen(self, head: str) -> None:
        report = verdict_carry.run_pass(self.cfg, self.db)
        mine = self._mine(report)
        self.assertEqual([entry["result"] for entry in mine], ["refrozen"], report)
        self.assertEqual(mine[0]["kind"], "realignment")
        self.assertEqual(self._freeze()["sha"], head)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(sorted(mark["actor"] for mark in self._verdicts_on(head)),
                         ["rev1", "rev2"])
        self.assertEqual(self.review_mail(), [])
        self.assertTrue(self.gate(head)["ok"], self.gate(head)["why"])
        notes = self.notes(verdict_carry.AUTO_REGEL)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("realigned on the target", notes[0])
        self.assertIn("#10648", notes[0])
        self.assertIn("realignment on the target", verdict_carry.describe(mine[0]))
        self.assertEqual(self._mine(verdict_carry.run_pass(self.cfg, self.db)), [])

    def _kept(self, frozen: str) -> None:
        self.assertEqual(self._mine(verdict_carry.run_pass(self.cfg, self.db)), [])
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

    # -- witnesses --------------------------------------------------------
    def test_a_merge_of_the_target_is_refrozen(self):
        # le commit de la cible n'a pas de reçu : relu sous son propre lot,
        # il n'est pas un commit du lot
        self._validated()
        head = self.repo.merge_target()
        self._observe(head)
        self._refrozen(head)

    def test_a_rebase_on_the_target_is_refrozen(self):
        self._validated()
        head = self._replayed()
        self.receipt(head)
        self._observe(head)
        self._refrozen(head)

    def test_a_rebased_commit_without_provenance_is_not_refrozen(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._replayed()
        self._observe(head)
        result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot, dry_run=True)
        self.assertEqual(result["result"], "not-applicable", result)
        self.assertIn("no provenance receipt", result["detail"])
        self._kept(frozen)

    def test_an_author_commit_after_the_merge_is_not_refrozen(self):
        self._validated()
        frozen = self._freeze()["sha"]
        self.repo.merge_target()
        head = self.repo.author_commit()
        self.receipt(head)
        self._observe(head)
        self._kept(frozen)

    def test_an_adaptation_after_the_merge_is_not_refrozen(self):
        # l'adaptation garde l'avis favorable au report, mais n'est pas un
        # réalignement : le delta publié porte aussi la cible, hors tests
        self._validated()
        frozen = self._freeze()["sha"]
        self.repo.merge_target()
        head = self._adapt()
        self._observe(head)
        result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot, dry_run=True)
        self.assertEqual(result["result"], "not-applicable", result)
        self.assertIn("adaptation", result["detail"])
        self._kept(frozen)


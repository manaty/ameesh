# SPDX-License-Identifier: AGPL-3.0-only
"""#11677 — un quorum à deux avis impossible est un refus explicite.

Constat #11666 (01/01) : la désignation porte « required 2 » (classe
sensible), l'auteur mty-amh-impl-05 a écrit en claude et en deepseek, seule
codex reste éligible. La porte validait sur le seul avis codex : la borne
#10062 (`needed_verdicts`) ramenait en silence le besoin du delta mixte au
nombre de familles éligibles. Le besoin n'est plus abaissé sans décision
tracée sur la tête (`review_provenance_exit`, `lifted`) ; sans elle, la porte
et le train refusent avec `SHORT_FAMILIES` et nomment la sortie.

Témoin : un commit écrit en claude, committé en deepseek, relu par codex seul,
required 2 → pas de validation ; le geste tracé du pilote sur la tête exacte
la lève.
"""
from __future__ import annotations

import unittest

from ameesh import merge_queue, registry, review_deltas as rdl, work
from ameesh import review_provenance_exit as rpe

from . import test_10062_train_gate_multi_family_delta as base

FAMILIES = ("claude", "codex", "deepseek")


class ShortFamiliesRuleTest(unittest.TestCase):
    """La règle pure : jamais de réduction sans levée explicite."""

    def test_mixed_delta_with_one_eligible_family_is_not_covered(self):
        delta = [{"claude", "deepseek"}]
        self.assertTrue(rdl.short_families(delta[0], FAMILIES, 2))
        self.assertEqual(rdl.needed_verdicts(delta[0], FAMILIES, 2), 2)
        self.assertFalse(rdl.covered(delta, ["codex"], 2, policy_families=FAMILIES))
        gap = rdl.uncovered(delta, ["codex"], 2, policy_families=FAMILIES)[0]
        self.assertEqual(gap["missing"], 1)
        self.assertEqual(gap["impossible_provenance"], rdl.SHORT_FAMILIES)
        self.assertIsNone(rdl.minimal_seats(delta, ["codex"], 2,
                                            policy_families=FAMILIES))

    def test_the_traced_exit_restores_the_bound(self):
        delta = [{"claude", "deepseek"}]
        self.assertEqual(rdl.needed_verdicts(delta[0], FAMILIES, 2, lifted=True), 1)
        self.assertTrue(rdl.covered(delta, ["codex"], 2, policy_families=FAMILIES,
                                    lifted=True))
        self.assertEqual(rdl.uncovered(delta, ["codex"], 2,
                                       policy_families=FAMILIES, lifted=True), [])

    def test_single_family_and_one_review_are_unchanged(self):
        self.assertFalse(rdl.short_families({"claude"}, FAMILIES, 2))
        self.assertFalse(rdl.short_families({"claude", "deepseek"}, FAMILIES, 1))
        self.assertTrue(rdl.covered([{"claude", "deepseek"}], ["codex"], 1,
                                    policy_families=FAMILIES))


class ShortFamiliesGateTest(base.MultiFamilyDeltaTest):
    """La porte et le train sur la tête mixte (fixture #10062)."""

    def setUp(self):
        super(base.MultiFamilyDeltaTest, self).setUp()
        self.git("checkout", "-q", "-B", "mixed", self.base)
        self.head = self.mixed_commit("claude wrote, deepseek committed",
                                      author="impl-05", committer="impl-05b")
        for name, harness in (("impl-05", "claude"), ("impl-05b", "deepseek"),
                              ("cx2", "codex"), ("cx3", "codex")):
            registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                            cwd=self.repo, status="idle")
        self.turn("impl-05", "claude")
        self.turn("impl-05b", "deepseek")
        self.frozen = self.freeze(self.head, actor="author")
        self.turn("author", "deepseek")
        self.entry = dict(self.entry, frozen_id=self.frozen["id"],
                          frozen_sha=self.head)
        self.klass = {"class": "sensitive",
                      "files": ({"path": base.PATH, "class": "sensitive",
                                 "rule": [base.PATH]},),
                      "base_sha": self.base, "target": "main"}

    # Les témoins #10062 hérités lisent l'ancienne tête claude+codex.
    test_one_deepseek_verdict_opens_the_gate_and_the_train = None
    test_a_second_declared_eligible_family_is_still_due = None
    test_no_reduction_when_families_need_not_be_distinct = None
    test_no_eligible_family_is_an_explicit_refusal_everywhere = None

    def test_one_codex_verdict_does_not_validate_a_two_review_lot(self):
        self.verdict(self.head, "cx2", "codex")
        gate = self.gate()
        self.assertFalse(gate["ok"], gate)
        self.assertEqual(gate["required"], 2)
        rows = {row["sha"]: row for row in gate["deltas"]}
        self.assertEqual(rows[self.head]["families"], ["claude", "deepseek"])
        self.assertEqual(rows[self.head]["missing"], 1)
        self.assertIn(rdl.SHORT_FAMILIES, gate["why"])
        self.assertIn("--provenance-exit %s" % self.head, gate["why"])
        # Un second avis codex ne compte pas : les familles restent distinctes.
        self.verdict(self.head, "cx3", "codex")
        self.assertFalse(self.gate()["ok"])
        with self.assertRaisesRegex(Exception, "1 missing"):
            self.qualify()

    def test_the_pilot_traced_exit_on_the_exact_head_lifts_it(self):
        self.verdict(self.head, "cx2", "codex")
        rpe.record(self.cfg, self.db, self.lot, self.head,
                   reason="auteur claude + deepseek, seule codex éligible",
                   target="current", actor="human:smichea")
        gate = merge_queue.review_gate(
            self.db, self.marks(), self.head, repo=self.repo,
            klass=self.klass, item=work.get(self.db, self.lot),
            families=FAMILIES)
        self.assertTrue(gate["ok"], gate)
        self.assertTrue(gate["provenance_exit"]["applies"])


if __name__ == "__main__":
    unittest.main()

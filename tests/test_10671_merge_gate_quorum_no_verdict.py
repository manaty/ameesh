# SPDX-License-Identifier: AGPL-3.0-only
"""#10671 — la porte exige deux familles par delta d'auteur, familles reportées comprises.

Constat nexlink #10137 : gel #55683 (commit codex1, contenu deepseek reporté
d'un gel antérieur), verdict claude2 `ok` sur ce gel, puis le lot passe
`qa → validated` sans le second avis. La famille reportée deepseek était
fondue dans chaque delta de commit ; le delta devenait « mixte » et #10062
ramenait son besoin à un avis. Chaque famille reportée (#2924) forme
désormais son propre delta d'auteur : le delta codex demande claude+deepseek,
le delta deepseek demande claude+codex. Un seul avis courant ne couvre rien ;
la désignation ne dit plus « missing 0 » avec un seul relecteur ; la porte
nomme le delta reporté découvert. Les verdicts du gel antérieur ne comptent
pas pour la nouvelle tête.
"""
from __future__ import annotations

import unittest

from ameesh import merge_queue, review_deltas as rdl, review_designation as rd, work

from .support import PgTestCase
from .test_9758_familles_delta import FAMILIES, _FamiliesFixture

CODEX = "a" * 40
AUTHORS = ({"name": "codex1", "family": "codex"},
           {"name": "rel-01", "family": "deepseek"})
CRITICAL = "src/ameesh/work.py"


class CarriedDeltaUnitTest(unittest.TestCase):
    """La règle pure : un delta d'auteur reporté garde ses deux avis."""

    def test_carried_family_is_own_delta_and_one_verdict_does_not_cover(self):
        deltas = rdl.delta_families([CODEX], {CODEX: {"codex"}},
                                    {"deepseek"})
        self.assertEqual(deltas, [frozenset({"codex"}),
                                  frozenset({"deepseek"})])
        self.assertFalse(rdl.covered(deltas, {"claude"}, 2))
        missing = rdl.uncovered(deltas, {"claude"}, 2)
        self.assertEqual([row["missing"] for row in missing], [1, 1])
        # claude+codex couvre le delta deepseek, pas le delta codex ;
        # claude+deepseek couvre codex, pas le delta deepseek.
        self.assertFalse(rdl.covered(deltas, {"claude", "codex"}, 2))
        self.assertFalse(rdl.covered(deltas, {"claude", "deepseek"}, 2))
        self.assertTrue(rdl.covered(deltas,
                                    {"claude", "codex", "deepseek"}, 2))

    def test_one_available_family_waits_for_the_carried_delta(self):
        deltas = rdl.delta_families([CODEX], {CODEX: {"codex"}},
                                    {"deepseek"})
        out = rd.select(
            required=2, authors=AUTHORS, families=FAMILIES,
            candidates=[rd.Candidate("claude-r", "claude", True, 0)],
            deltas=deltas, global_families={"deepseek"})
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["missing"], 1)
        self.assertEqual([row["family"] for row in out["reviewers"]],
                         ["claude"])
        self.assertEqual(out["forbidden"], [])
        self.assertIn("2 independent review(s) missing by author delta",
                      out["why"])

    def test_three_families_cover_both_author_deltas(self):
        deltas = rdl.delta_families([CODEX], {CODEX: {"codex"}},
                                    {"deepseek"})
        out = rd.select(
            required=2, authors=AUTHORS, families=FAMILIES,
            candidates=[rd.Candidate("claude-r", "claude", True, 0),
                        rd.Candidate("codex-r", "codex", True, 0),
                        rd.Candidate("deepseek-r", "deepseek", True, 0)],
            deltas=deltas, global_families={"deepseek"})
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual({row["family"] for row in out["reviewers"]},
                         {"claude", "codex", "deepseek"})

    def test_mixed_current_commit_keeps_the_10062_reduction(self):
        # Une tête à un seul commit écrit par claude et codex garde #10062 :
        # seule deepseek est éligible, un avis suffit.
        delta = [{"claude", "codex"}]
        self.assertEqual(rdl.needed_verdicts({"claude", "codex"}, FAMILIES, 2),
                         1)
        self.assertTrue(rdl.covered(delta, {"deepseek"}, 2,
                                    policy_families=FAMILIES))


class CarriedFamilyQuorumGateTest(_FamiliesFixture, PgTestCase):
    """Le cas #10137 en base : gel codex1, contenu deepseek reporté."""

    def setUp(self):
        super().setUp()
        self.repo.write(CRITICAL, "lot\nauteur deepseek\n")
        self.first_head = self.repo.commit("author: tête gelée", agent="author")
        self.receipts(commits=[self.first_head])
        self.freeze_raw(self.first_head)
        # Un verdict du gel antérieur : il ne doit pas compter sur la
        # nouvelle tête (le report a été refusé, « not carried »).
        self.verdict("r1", "claude", sha=self.first_head)
        # Réécriture à contenu identique signée codex1 : le contenu deepseek
        # survit (#2924) sans commit deepseek dans la plage courante.
        tree = self.repo.git("rev-parse", self.first_head + "^{tree}")
        self.frozen = self.commit_as("codex1", "codex1: contenu repris",
                                     tree=tree, parent=self.base)
        self.receipts(actor="codex1", harness="codex", commits=[self.frozen])
        self.second = self.freeze_raw(self.frozen, actor="codex1")

    def verdict(self, actor, harness, sha=None):
        sha = sha or self.frozen
        mark = work.milestone(self.db, self.lot, "verdict", sha=sha,
                              actor=actor, verdict="ok")
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("milestone:%d" % int(mark["id"]), sha, actor, "s-" + harness,
             harness, self.lot))
        return mark

    def gate(self):
        klass = {"class": "sensitive", "project": "ameesh",
                 "repo": self.repo.root, "target": self.base,
                 "base_sha": self.base,
                 "files": [{"path": CRITICAL, "class": "sensitive",
                            "rule": [CRITICAL]}]}
        return merge_queue.review_gate(
            self.db, work.milestones(self.db, self.lot), self.frozen,
            repo=self.repo.root, klass=klass,
            item=work.get(self.db, self.lot), families=FAMILIES)

    def test_one_current_verdict_does_not_open_the_gate(self):
        inputs = self.reread(self.frozen)
        self.assertEqual(inputs.commit_families[self.frozen], {"codex"})
        self.assertIn("deepseek", inputs.global_families)
        self.verdict("r1", "claude")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        rows = {row["sha"]: row for row in out["deltas"] if row["sha"]}
        self.assertEqual(rows[self.frozen]["families"], ["codex"])
        self.assertFalse(rows[self.frozen]["covered"])
        carried = [row for row in out["deltas"] if row.get("carried")]
        self.assertEqual([row["families"] for row in carried], [["deepseek"]])
        self.assertFalse(carried[0]["covered"])
        self.assertIn("carried (deepseek)", out["why"])
        # claude+codex laisse encore le delta codex sans deepseek.
        self.verdict("r2", "codex")
        self.assertFalse(self.gate()["ok"])
        # Les trois familles couvrent les deux deltas d'auteur.
        self.verdict("ds-reviewer", "deepseek")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"r1", "r2", "ds-reviewer"})

    def test_designation_does_not_report_zero_missing_with_one_reviewer(self):
        import dataclasses
        inputs = self.reread(self.frozen)
        out = self.designation(inputs)
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual({row["family"] for row in out["reviewers"]},
                         {"claude", "codex", "deepseek"})
        claude_only = dataclasses.replace(
            inputs,
            candidates=[c for c in inputs.candidates
                        if str(c.family or "").lower() == "claude"][:1])
        self.assertTrue(claude_only.candidates)
        out = self.designation(claude_only)
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertGreater(out["missing"], 0)
        self.assertEqual({row["family"] for row in out["reviewers"]},
                         {"claude"})
        self.assertIn("2 independent review(s) missing by author delta",
                      out["why"])

    def test_old_freeze_verdicts_alone_never_open_the_gate(self):
        # Aucun verdict sur la nouvelle tête : le verdict ok du gel antérieur
        # n'est pas reporté et ne compte pas.
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["on_freeze"], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

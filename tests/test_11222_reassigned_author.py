# SPDX-License-Identifier: AGPL-3.0-only
"""#11222: a reassignment never erases the proven author of a lot's commits.

Nexlink #11204: every commit of the frozen range came from codex1 (tests only);
the lot was reassigned to codex3 (codex1's host drained) and frozen there. The
reading took codex3 as reference and codex1 as a third party adapting a test
(#6103): codex1 became an excluded corrector, the range named no author and the
gate refused an independent ok verdict ("names no author"). A holder of the lot
(current or past assignee) is the producer of its commits, never that third.
"""
from __future__ import annotations

from ameesh import work
from . import test_3518_test_only_corrector as base


class ReassignedAuthorTest(base.TestOnlyCorrectorTest):

    def setUp(self):
        super().setUp()
        # the range under review starts after the fixture's product commit:
        # every commit of the lot is the author's test-only fix
        self.base = self.author_commit
        self.db.execute("UPDATE work_items SET branch_target = %s WHERE id = %s",
                        (self.base, self.lot))
        self.repo.write("tests/test_product.py", "deterministic\n")
        self.frozen = self.repo.commit("author: deterministic test")
        self.receipt("author", "deepseek", [self.frozen])

    def reassign_and_freeze(self, to="cx3"):
        work.assign(self.db, self.lot, to, actor="orchestrateur", force="host drained")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor=to)
        # the new holder's freezing turn is traced: it is the reference author
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES (%s, 'codex', 's-codex', now())", (to,))
        for name, family in (("cx2", "codex"), ("dev1", "claude")):
            mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                                  actor=name, verdict="ok")
            self.verdict_receipt(mark, family)

    def test_reassigned_lot_keeps_its_author_and_the_gate_opens(self):
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["author_families"], ["deepseek"])
        self.assertEqual(out["corrections"], [])
        self.assertEqual({row["actor"] for row in out["accepted"]}, {"cx2", "dev1"})

    def test_lot_handed_back_after_the_freeze_keeps_its_author(self):
        # the workaround on #11204: the lot returned to codex1 after the freeze
        self.reassign_and_freeze()
        work.assign(self.db, self.lot, "author", actor="orchestrateur",
                    force="workaround")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])

    def test_former_holder_also_designated_reviewer_stays_author(self):
        # avis cx2 : un ancien détenteur que la colonne nomme aussi relecteur
        # (désignation historique) écrit des commits d'auteur, pas des
        # corrections : sa famille reste auteur et la porte s'ouvre
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['cx2', 'author']"
                        " WHERE id = %s", (self.lot,))
        self.reassign_and_freeze()
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['cx2', 'author']"
                        " WHERE id = %s", (self.lot,))
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["author_families"], ["deepseek"])
        self.assertEqual(out["corrections"], [])

    def test_author_family_stays_excluded_after_reassignment(self):
        # the proven author's family never reviews its own delta, reassigned or not
        self.reassign_and_freeze()
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor="author", verdict="ok")
        self.verdict_receipt(mark, "deepseek")
        out = self.gate()
        self.assertNotIn("author", {row["actor"] for row in out["accepted"]})


class ReviewerCorrectionThenReassignedTest(base.TestOnlyCorrectorTest):
    """Avis cx2/docs-01 sur 7dfad056ae70 : le rôle se lit à l'instant du
    commit. Une correction de relecteur reste une correction quand le lot est
    ensuite confié à son auteur sans nouveau commit."""

    def test_reassignment_without_commit_changes_nothing(self):
        self.freeze(["tests/test_product.py"])
        before = self.gate()
        self.assertTrue(before["ok"], before)
        self.assertEqual(before["corrections"], ["cx2"])
        work.assign(self.db, self.lot, "cx2", actor="orchestrateur",
                    force="host drained")
        after = self.gate()
        self.assertTrue(after["ok"], after)
        self.assertEqual(after["corrections"], ["cx2"])
        self.assertEqual([row["name"] for row in after["authors"]], ["author"])
        self.assertEqual({row["actor"] for row in after["accepted"]},
                         {row["actor"] for row in before["accepted"]})


def load_tests(loader, tests, pattern):
    """Only this module's witnesses: the fixture's own tests run in #3518."""
    import unittest

    suite = unittest.TestSuite()
    for case in (ReassignedAuthorTest, ReviewerCorrectionThenReassignedTest):
        own = [name for name in vars(case) if name.startswith("test_")]
        suite.addTests(case(name) for name in sorted(own))
    return suite

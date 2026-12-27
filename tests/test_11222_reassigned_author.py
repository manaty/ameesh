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
        # avis docs-01 sur 8776025d3b91 : une seconde passation sans commit
        # ne réécrit pas la détention de cx2 depuis toujours
        work.assign(self.db, self.lot, "cx3", actor="orchestrateur",
                    force="host drained")
        again = self.gate()
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["corrections"], ["cx2"])
        self.assertEqual([row["name"] for row in again["authors"]], ["author"])

    def shift(self, minutes: int, table: str, where: str = "") -> None:
        """Décale les instants du journal : la seconde du commit n'est pas
        ambiguë (même seconde = lecture d'avant #11222)."""
        column = "at" if table == "work_item_milestones" else "created_at"
        self.db.execute(
            "UPDATE %s SET %s = %s + make_interval(mins => %%s)"
            " WHERE work_item_id = %%s %s" % (table, column, column, where),
            (minutes, self.lot))

    def test_verdict_before_holding_keeps_later_author_commit(self):
        # avis cx2 sur 8776025d3b91 : cx2 relit (B), reçoit le lot, écrit un
        # commit de tests en détenteur, puis le lot repart : ce commit est
        # d'auteur, son verdict antérieur ne l'interdit pas
        self.frozen = self.author_commit
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.author_commit,
                              actor="cx2", verdict="blocked")
        self.verdict_receipt(mark, "codex")
        work.assign(self.db, self.lot, "cx2", actor="orchestrateur",
                    force="host drained")
        self.shift(-2, "work_item_events")
        self.shift(-2, "work_item_milestones")
        self.repo.write("tests/test_product.py", "holder\n")
        self.frozen = self.repo.commit("cx2: holder test")
        self.receipt("cx2", "codex", [self.frozen])
        work.assign(self.db, self.lot, "author", actor="orchestrateur",
                    force="handed back")
        self.shift(2, "work_item_events", "AND note LIKE 'assigned to author%%'")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor="dev1", verdict="ok")
        self.verdict_receipt(mark, "claude")
        out = self.gate()
        self.assertEqual({row["name"] for row in out["authors"]}, {"author", "cx2"})
        self.assertEqual(out["corrections"], [])


def load_tests(loader, tests, pattern):
    """Only this module's witnesses: the fixture's own tests run in #3518."""
    import unittest

    suite = unittest.TestSuite()
    for case in (ReassignedAuthorTest, ReviewerCorrectionThenReassignedTest):
        own = [name for name in vars(case) if name.startswith("test_")]
        suite.addTests(case(name) for name in sorted(own))
    return suite

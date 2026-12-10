# SPDX-License-Identifier: AGPL-3.0-only
"""#10170: train admission refuses a lot missing a required review.

The train applies the merge review gate before it allocates a queue row: a
lot whose latest freeze lacks a required review is refused, names the missing
family, and leaves no allocation. A complete lot still enrolls.

A refusal that happens after the allocation (qualification re-read) keeps the
row retryable: the next pass re-reads the same row and admits it as soon as
the condition is lifted, without a manual `queue remove` or a new freeze. An
infrastructure failure never ejects either (the #6625 block was an authors
sweep deadline, not a missing review: #10143).
"""
import os
import subprocess
import types
import unittest
from unittest import mock

from ameesh import (resolutions, storage, train, train_admissions, train_candidates,
                    train_git, work)
from .support import PgTestCase
from . import test_1467_train_history as history_tests


class TrainAdmissionReviewTest(history_tests.HistoryFixture, PgTestCase):
    def setUp(self):
        super().setUp()
        self.git("branch", "main", self.base)
        self.git("branch", "lot/member", self.head)
        origin = os.path.join(self.repo, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, origin],
                       check=True, capture_output=True)
        self.git("remote", "add", "origin", origin)
        self.project = types.SimpleNamespace(name="nexlink", repo=self.repo, target="main")
        self.db.execute("UPDATE work_items SET app = %s, branch = %s,"
                        " branch_target = %s WHERE id = %s",
                        ("nexlink", "lot/member", "origin/main", self.lot))
        self.item = work.get(self.db, self.lot)
        clone = resolutions.Replayer(self.repo, os.path.join(self.repo, "private.clone"))
        self.repository = train_git.Repository(self.project, clone)
        self.history.path = clone.path
        self.requirement = train_admissions.Requirement(
            self.lot, self.base, self.head, "sensitive", 2, self.base,
            files=({"path": "content", "class": "sensitive", "rule": None},))
        self.policy = mock.Mock(return_value=self.requirement)
        self.preparation = train_candidates.Preparation(
            self.db, self.project, repository=self.repository,
            history=self.history, policy=self.policy)
        self.admissions = train_admissions.Admissions(
            self.db, self.project, self.history, policy=self.policy)
        self.enrollment = train_candidates.Enrollment(
            self.preparation, self.admissions, initial=lambda db, subject: True)
        self.candidate = dict(work_item_id=self.lot, branch="lot/member",
            target="main", causes=[],
            candidate=dict(sha=self.head, origin="frozen", declared=self.frozen))

    def rows(self):
        return [row for row in storage.of(self.db).work.queue(None)
                if row["work_item_id"] == self.lot]

    def test_missing_required_review_is_refused_without_allocation(self):
        # r1 (claude) alone cannot cover two independent families for an
        # author of the deepseek family: the latest freeze lacks codex.
        self.db.execute("DELETE FROM work_item_milestones WHERE id = %s",
                        (self.r2["id"],))
        with self.assertRaises(train.TrainError) as refused:
            self.enrollment.enroll(self.candidate, self.base, actor="train")
        message = str(refused.exception)
        self.assertIn("review", message)
        self.assertIn("codex", message)
        self.assertEqual(self.rows(), [])

        # The complete lot is unaffected: its own allocation still succeeds.
        self.verdict(self.head, "r2", "codex")
        admitted = self.enrollment.enroll(self.candidate, self.base, actor="train")
        self.assertTrue(admitted["proof"]["members"][0]["history"]["reviews"]["gate"]["ok"])
        rows = self.rows()
        self.assertEqual([row["state"] for row in rows], ["queued"])

    def test_refusal_after_allocation_keeps_the_row_retryable(self):
        refused = train.TrainError(
            "no review verdict ok on the freeze %s" % self.head[:12])
        with mock.patch.object(self.admissions, "qualify", side_effect=refused):
            with self.assertRaises(train.TrainError) as raised:
                self.enrollment.enroll(self.candidate, self.base, actor="train")
        self.assertIs(raised.exception, refused)
        rows = self.rows()
        self.assertEqual([row["state"] for row in rows], ["queued"])
        generation = rows[0]["generation"]

        # The condition is lifted: the next pass re-reads the same row and
        # admits it without `queue remove` or a new freeze.
        admitted = self.enrollment.enroll(self.candidate, self.base, actor="train")
        self.assertTrue(admitted["proof"]["members"][0]["history"]["reviews"]["gate"]["ok"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["generation"], generation)
        self.assertEqual(rows[0]["state"], "queued")

    def test_infrastructure_failure_does_not_eject_the_row(self):
        # #10143: a sweep deadline (or any transient read) is not a refusal.
        with mock.patch.object(self.repository, "check_members",
                               side_effect=RuntimeError("sweep deadline")):
            with self.assertRaisesRegex(RuntimeError, "sweep deadline"):
                self.enrollment.enroll(self.candidate, self.base, actor="train")
        self.assertEqual([row["state"] for row in self.rows()], ["queued"])

        admitted = self.enrollment.enroll(self.candidate, self.base, actor="train")
        self.assertTrue(admitted["proof"]["members"][0]["history"]["reviews"]["gate"]["ok"])


if __name__ == "__main__":
    unittest.main()

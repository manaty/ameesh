# SPDX-License-Identifier: AGPL-3.0-only
"""#11800 — une échéance de balayage au gel n'empêche pas les avis.

Le gel est écrit et garde sa marque de reprise (`review-designation-deferred`
ou la marque provisoire d'un report). Si la désignation qui suit dépasse
l'échéance du balayage d'auctorialité (`SweepDeadline`), elle rend un état
`unavailable` sans exception : la passe suivante rejoue la même tête et envoie
les courriers aux relecteurs désignés.
"""
from __future__ import annotations

import contextlib
import io
from unittest import mock

from ameesh import merge_queue, mesh_cli, plan_git, review_authors, work
from ameesh import review_designation_activation as act

from .test_5481_report_before_designation import _Reviewed


class SweepDeadlineDesignationTest(_Reviewed):
    def _forced_sweep(self):
        return mock.patch.object(
            review_authors, "reading",
            side_effect=review_authors.SweepDeadline("forced sweep deadline"))

    def test_a_deferred_designation_tripped_by_the_sweep_mails_on_the_next_pass(self):
        self.reviewed_freeze()
        changed = self.repo.author_commit("vraie correction\n")
        self.receipt(changed)
        self.db.cfg = self.cfg
        outcome: dict = {}
        work.milestone(self.db, self.lot, "frozen", sha=changed,
                       actor="author", outcome=outcome, repo=self.repo.root,
                       defer_designation=True)
        self.assertEqual(outcome.get("state"), "deferred", outcome)
        self.assertTrue(self.notes(act.DEFERRED_PREFIX))
        self.db.execute("DELETE FROM agent_mailbox")
        freeze = plan_git.latest_freeze(work.milestones(self.db, self.lot))

        with self._forced_sweep():
            first = act.designate_deferred(self.cfg, self.db, self.lot, freeze)
        self.assertEqual(first.get("state"), "unavailable", first)
        self.assertIn("SweepDeadline", first.get("why") or "")
        self.assertEqual(self.review_mail(), [])

        with mock.patch.object(act, "DEFERRED_GRACE_S", 0.0):
            report = act.finish_deferred(self.cfg, self.db)
        mine = [row for row in report["results"] if row["lot"] == self.lot]
        self.assertEqual(len(mine), 1, report)
        self.assertEqual(mine[0]["result"], "designated", mine)
        self.assertEqual([row["recipient"] for row in self.review_mail()],
                         ["rev1", "rev2"])
        self.assertEqual(self.designated(), ["rev1", "rev2"])

    def test_the_cli_freeze_under_an_exhausted_sweep_recovers_on_the_next_pass(self):
        self.reviewed_freeze()
        changed = self.repo.author_commit("vraie correction\n")
        self.receipt(changed)
        args = mesh_cli.build_parser().parse_args([
            "work", "milestone", str(self.lot), "frozen", "--sha", changed,
            "--actor", "author", "--repo", self.repo.root])
        with mock.patch.object(mesh_cli, "_work_actor"), \
                mock.patch.object(merge_queue, "AUTHORS_SWEEP_BUDGET_S", 0.0), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = mesh_cli.cmd_work(self.cfg, args)
        self.assertEqual(code, 0)
        self.assertTrue(self.notes(act.DEFERRED_PREFIX))
        self.db.execute("DELETE FROM agent_mailbox")
        with mock.patch.object(act, "DEFERRED_GRACE_S", 0.0):
            report = act.finish_deferred(self.cfg, self.db)
        mine = [row for row in report["results"] if row["lot"] == self.lot]
        self.assertEqual(len(mine), 1, report)
        self.assertEqual(mine[0]["result"], "designated", mine)
        self.assertEqual([row["recipient"] for row in self.review_mail()],
                         ["rev1", "rev2"])

    def test_a_provisional_carried_mark_survives_the_sweep_and_is_replayed(self):
        self.reviewed_freeze()
        frozen = self.repo.adapt_test()
        self.receipt(frozen)
        _, outcome = self.freeze(frozen)
        self.assertEqual(outcome.get("state"), "carried", outcome)
        freeze = plan_git.latest_freeze(work.milestones(self.db, self.lot))
        before = act._effective_mark(self.db, self.lot, int(freeze["id"]))
        self.assertEqual(before[1], "carried")
        self.assertTrue(before[2].get("provisional"), before[2])
        self.db.execute("DELETE FROM agent_mailbox")

        with self._forced_sweep():
            first = act.designate_deferred(self.cfg, self.db, self.lot, freeze,
                                           force=True)
        self.assertEqual(first.get("state"), "unavailable", first)
        self.assertEqual(self.review_mail(), [])
        after = act._effective_mark(self.db, self.lot, int(freeze["id"]))
        self.assertEqual(after[0], before[0])
        self.assertTrue(after[2].get("provisional"), after[2])

        replayed = act.designate_deferred(self.cfg, self.db, self.lot, freeze,
                                          force=True)
        self.assertEqual(replayed.get("state"), "designated", replayed)
        self.assertEqual([row["recipient"] for row in self.review_mail()],
                         ["rev1", "rev2"])

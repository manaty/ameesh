# SPDX-License-Identifier: AGPL-3.0-only
"""#11812 : un gel dont l'échéance d'auteurs est épuisée désigne quand même.

Constat (gel #61676 de #11770, hôte chargé) : `work milestone frozen` partage
une échéance de 300 s (#11264) ; les contrôles du gel l'ont épuisée, la
désignation différée a levé « the authorship sweep exceeded 300 s at step git
show » et le gel est resté sans relecteur. `work reviewers --apply` a désigné
juste après, sans délai : les balayages faits étaient au cache de l'hôte.
"""
from __future__ import annotations

import argparse
import contextlib
import io
from unittest import mock

from ameesh import merge_queue, mesh_cli, review_authors
from ameesh import review_designation_activation as act
from ameesh import work

from .test_5481_report_before_designation import _Reviewed


class DesignationAfterExhaustedSweepTest(_Reviewed):

    def _deferred_freeze(self) -> tuple:
        self.reviewed_freeze()
        changed = self.repo.author_commit("vraie correction\n")
        self.receipt(changed)
        outcome: dict = {}
        row = work.milestone(self.db, self.lot, "frozen", sha=changed,
                             actor="author", outcome=outcome,
                             repo=self.repo.root, defer_designation=True)
        self.assertTrue(outcome.get("deferred"), outcome)
        self.db.execute("DELETE FROM agent_mailbox")
        return row, changed, outcome

    def _after_freeze(self, row, sha, outcome) -> tuple:
        args = argparse.Namespace(id=self.lot, repo=self.repo.root)
        out = io.StringIO()
        # l'échéance de la commande est déjà épuisée par les contrôles du gel
        with contextlib.redirect_stdout(out), \
                review_authors.sweep_deadline(0.0, "work milestone #%d" % self.lot):
            result = mesh_cli._designate_after_freeze(
                self.cfg, self.db, args, row, sha, outcome)
        return result, out.getvalue()

    def test_an_exhausted_freeze_budget_still_designates(self):
        row, sha, outcome = self._deferred_freeze()
        result, printed = self._after_freeze(row, sha, outcome)
        self.assertEqual(result.get("state"), "designated", (result, printed))
        self.assertIn("retried once on a fresh budget", printed)
        self.assertEqual([r["recipient"] for r in self.review_mail()],
                         ["rev1", "rev2"])

    def test_a_retry_out_of_budget_is_resumed_by_the_runner(self):
        row, sha, outcome = self._deferred_freeze()
        with mock.patch.object(merge_queue, "AUTHORS_SWEEP_BUDGET_S", 0.0):
            result, printed = self._after_freeze(row, sha, outcome)
        self.assertEqual(result.get("state"), "deferred", (result, printed))
        self.assertIn("the runner resumes the deferred designation", printed)
        self.assertEqual(self.review_mail(), [])
        # la reprise de l'exécuteur, hors de toute échéance de commande
        with mock.patch.object(act, "DEFERRED_GRACE_S", 0.0):
            report = act.finish_deferred(self.cfg, self.db)
        mine = [r for r in report["results"] if r["lot"] == self.lot]
        self.assertEqual([r["result"] for r in mine], ["designated"], report)
        self.assertEqual([r["recipient"] for r in self.review_mail()],
                         ["rev1", "rev2"])


if __name__ == "__main__":
    import unittest
    unittest.main()

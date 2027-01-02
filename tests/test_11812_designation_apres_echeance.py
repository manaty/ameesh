# SPDX-License-Identifier: AGPL-3.0-only
"""#11812 : un gel dont l'échéance d'auteurs est épuisée désigne quand même.

Constat (gel #61676 de #11770, hôte chargé) : `work milestone frozen` partage
une échéance de 300 s (#11264) ; les contrôles du gel l'ont épuisée, la
désignation différée a levé « the authorship sweep exceeded 300 s at step git
show » et le gel est resté sans relecteur. `work reviewers --apply` a désigné
juste après, sans délai : les balayages faits étaient au cache de l'hôte.

Cause mesurée (02/01/2027, AG3, charge ~5, cache froid) : sur la tête
13ac4a71f876 de #11770, `scripts/freeze-checks.py` prend 126 s (dont 126 s de
« client confidentiality » sur 12 900 fichiers) et la lecture d'auteurs de la
désignation 9 s (97 appels git, 2,6 s de git). Sous charge 16, le script
mangeait les 300 s de l'échéance d'auteurs, ouverte avant lui : son temps est
désormais rendu au balayage (`sweep_paused`).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import time
import unittest
from unittest import mock

from ameesh import freeze_checks, merge_queue, mesh_cli, review_authors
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


    def test_static_checks_longer_than_the_budget_leave_it_to_the_designation(self):
        # Le constat réel : les contrôles statiques durent plus que toute
        # l'échéance d'auteurs ; la désignation conclut au premier essai.
        self.reviewed_freeze()
        changed = self.repo.author_commit("vraie correction\n")
        self.receipt(changed)
        real = freeze_checks.before_freeze

        def slow_checks(*args, **kwargs):
            time.sleep(6.0)
            return real(*args, **kwargs)

        env = self.env(AMEESH_CONFIG=self.config_without_radar(),
                       AGENT_MAIL_NAME="author")
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(merge_queue, "AUTHORS_SWEEP_BUDGET_S", 5.0), \
                mock.patch.object(freeze_checks, "before_freeze", slow_checks), \
                contextlib.redirect_stdout(out):
            code = mesh_cli.main(["work", "milestone", str(self.lot), "frozen",
                                  "--sha", changed, "--actor", "author",
                                  "--repo", self.repo.root])
        printed = out.getvalue()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("retried once on a fresh budget", printed)
        self.assertEqual([r["recipient"] for r in self.review_mail()],
                         ["rev1", "rev2"], printed)


class SweepPausedTest(unittest.TestCase):

    def test_time_outside_the_reads_is_given_back(self):
        with review_authors.sweep_deadline(0.3, "t", pausable=5.0) as sweep:
            with review_authors.sweep_paused():
                time.sleep(0.5)
            sweep.check("git show")
            self.assertGreater(sweep.deadline.remaining(), 0.1)

    def test_without_pausable_nothing_is_given_back(self):
        with review_authors.sweep_deadline(0.3, "t") as sweep:
            with review_authors.sweep_paused():
                time.sleep(0.5)
            with self.assertRaises(review_authors.SweepDeadline):
                sweep.check("git show")

    def test_the_pause_stops_at_its_wall(self):
        with review_authors.sweep_deadline(0.2, "t", pausable=0.2) as sweep:
            with review_authors.sweep_paused():
                time.sleep(0.6)
            with self.assertRaises(review_authors.SweepDeadline):
                sweep.check("git show")


if __name__ == "__main__":
    unittest.main()

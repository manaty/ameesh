# SPDX-License-Identifier: AGPL-3.0-only
"""#10406 : un lot du canon relu attend la fusion de sa PR par le pilote.

Témoins #10171 et #10383 : relus et validés, leur PR de canon (manaty/home)
attendait le pilote, mais le débit les comptait « qa_merge, en attente du
paquet ». Or paquet-candidats les écarte (#9754), ou les refusait
« branch-not-published » quand la branche ne porte pas `canon/…`
(#10383, `auditeur/10383-…`). Le dernier gel nomme alors le dépôt de sa
tête (`ameesh-freeze-repo: manaty/home`) : l'attente devient `canon_merge`,
dont le geste nomme la fusion à la tête gelée.
"""
from __future__ import annotations

import unittest

from .test_6423_debit_qa_merge_wake import H, T, item, kinds, reviewed, run


def _report(*, branch, note="", canon_repos=("manaty/home",)):
    milestones, events = reviewed(10383, 100, T - 6 * H)
    milestones[0] = dict(milestones[0], note=note)
    return run(items=[item(10383, app="ameesh", branch=branch,
                           assignee="auditeur")],
               milestones=milestones, events=events, canon_repos=canon_repos)


class CanonMergeTest(unittest.TestCase):
    def test_a_canon_freeze_mark_waits_for_the_pilot_merge(self):
        report = _report(branch="auditeur/10383-budgets-paquet",
                         note="ameesh-freeze-absent: main\n"
                              "ameesh-freeze-repo: manaty/home")
        self.assertEqual(kinds(report), [(10383, "canon_merge")])
        row = report["slow_waits"][0]
        self.assertEqual(row["who"], "pilote")
        self.assertEqual(row["level"], 2)
        self.assertIn("--match-head-commit", row["gesture"])
        self.assertIn("a" * 12, row["gesture"])

    def test_a_canon_branch_waits_for_the_pilot_merge(self):
        report = _report(branch="canon/10171-preuve-poste-appareil",
                         canon_repos=())
        self.assertEqual(kinds(report), [(10383, "canon_merge")])

    def test_a_mark_of_another_repo_still_waits_for_the_packet(self):
        report = _report(branch="auditeur/10383-budgets-paquet",
                         note="ameesh-freeze-repo: manaty/ameesh")
        self.assertEqual(kinds(report), [(10383, "qa_merge")])

    def test_without_readable_canons_the_mark_proves_nothing(self):
        report = _report(branch="auditeur/10383-budgets-paquet",
                         note="ameesh-freeze-repo: manaty/home",
                         canon_repos=())
        self.assertEqual(kinds(report), [(10383, "qa_merge")])


if __name__ == "__main__":
    unittest.main()

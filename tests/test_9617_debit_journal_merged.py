# SPDX-License-Identifier: AGPL-3.0-only
"""#9617 : un lot livré dont le journal finit sur `merged`, sans jalon
terminal, ne ressort pas « qa · aucun relecteur ».

Témoin du 30/11 11:05:42Z : une note « historique des refus L165 » a écrit
l'état `merged` (la phase `legacy_state` d'un lot `delivered`, `_event`) sur
23 lots livrés sans jalon terminal ; le débit les a rendus en qa, sans
relecteur. Le journal dit la fin du lot : `merged` y est terminal pour la qa.
"""
from __future__ import annotations

import unittest

from .test_6423_debit_qa_merge_wake import H, T, event, frozen, item, kinds, run


class JournalMergedTest(unittest.TestCase):
    def _report(self, *, note_state):
        events = [event(9001, 1, T - 5 * H, "gel", state="qa")]
        if note_state:
            events.append(event(
                9001, 2, T - H, "historique des refus L165 : …",
                actor="ameesh", state=note_state))
        return run(items=[item(9001, app="ameesh",
                               branch="lot/9001-x", branch_target="main")],
                   milestones=[frozen(9001, 100, T - 5 * H)], events=events)

    def test_a_delivered_lot_noted_merged_is_not_in_qa(self):
        report = self._report(note_state="merged")
        self.assertEqual([row["lot"] for row in report["qa"]], [])
        self.assertNotIn(9001, [lot for lot, _ in kinds(report)])

    def test_a_frozen_lot_still_in_qa_waits_for_its_reviewer(self):
        report = self._report(note_state=None)
        self.assertEqual([row["lot"] for row in report["qa"]], [9001])
        self.assertTrue(report["qa"][0]["missing_reviewer"])

    def test_a_rework_after_the_merged_note_reopens_the_review(self):
        report = run(items=[item(9001, app="ameesh",
                                 branch="lot/9001-x", branch_target="main")],
                     milestones=[frozen(9001, 100, T - 5 * H)],
                     events=[event(9001, 1, T - 5 * H, "gel", state="qa"),
                             event(9001, 2, T - 2 * H, "note", state="merged"),
                             event(9001, 3, T - H, "reprise", state="build")])
        self.assertEqual([row["lot"] for row in report["qa"]], [9001])


if __name__ == "__main__":
    unittest.main()

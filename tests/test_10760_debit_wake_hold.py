# SPDX-License-Identifier: AGPL-3.0-only
"""#10760 : un réveil échu n'est pas compté deux fois.

Témoins du 18/12 : #10539 (réveil échu, hold de pilote reposé après
l'échéance, puis rendu à la file avec `wake_at` armé) et #10729 (réveil
reporté par le runner tant que la décision owner #260041 est ouverte).
"""
import unittest

from .test_6423_debit_qa_merge_wake import H, T, event, item, kinds, run

LOT = 10539
WAKE = "wake: reprise (due 2026-11-08 22:00 UTC)"   # échu à T - 3 h


def pilot_hold(since, note="hold: attendre le paquet", by="orchestrateur"):
    return {LOT: {by: {"by": by, "since": since, "note": note,
                       "pilot": True}}}


class WakeHoldTest(unittest.TestCase):
    def report(self, *, assignee="author", holds=None, decisions=(),
               wake_at=T - 5 * H):
        return run(items=[item(LOT, app="ameesh", assignee=assignee)],
                   events=[event(LOT, 1, wake_at, WAKE, actor="author",
                                 state="build")],
                   holds=holds, decisions=decisions)

    def test_hold_after_due_answers_wake(self):
        report = self.report(holds=pilot_hold(T - 2.9 * H))
        lines = [kind for lot, kind in kinds(report) if lot == LOT]
        self.assertEqual(lines, ["hold"])

    def test_hold_before_due_keeps_wake(self):
        report = self.report(holds=pilot_hold(T - 6 * H, by="pilote"))
        self.assertIn((LOT, "wake_overdue"), kinds(report))

    def test_unassigned_lot_has_no_wake_overdue(self):
        report = self.report(assignee=None)
        self.assertNotIn(LOT, [row["lot"] for row in report["slow_waits"]
                               + report["human_waits"]])
        self.assertEqual(report["totals"]["orphan_wakes"], 1)
        self.assertEqual(report["orphan_wakes"][0]["lot"], LOT)
        self.assertIn("--cancel", report["orphan_wakes"][0]["gesture"])

    def test_open_owner_decision_is_a_human_wait(self):
        report = self.report(decisions=[
            {"id": 260041, "lot": LOT, "owner": "owner", "state": "pending"}])
        self.assertNotIn((LOT, "wake_overdue"), kinds(report))
        human = [row for row in report["human_waits"] if row["lot"] == LOT]
        self.assertEqual([row["kind"] for row in human], ["wake_overdue"])
        self.assertEqual(human[0]["who"], "owner")
        self.assertIn("#260041", human[0]["gesture"])

    def test_decision_gate_expires_like_the_runner(self):
        # échu depuis plus de FROZEN_WAKE_MAX_DEFER_S : le runner le délivre,
        # le débit le rend à l'assigné.
        report = run(items=[item(LOT, app="ameesh", assignee="author")],
                     events=[event(LOT, 1, T - 30 * H,
                                   "wake: reprise (due 2026-11-07 22:00 UTC)",
                                   actor="author", state="build")],
                     decisions=[{"id": 260041, "lot": LOT, "owner": "owner",
                                 "state": "pending"}])
        self.assertIn((LOT, "wake_overdue"), kinds(report))

if __name__ == "__main__":
    unittest.main()

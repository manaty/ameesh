# SPDX-License-Identifier: AGPL-3.0-only
"""#9885 : l'âge `qa_merge` ne compte pas le temps passé en `waiting_human`.

Témoin #9762 (05/12) : gelé 13:18Z, verdict `ok` 13:20Z, en attente d'une
décision owner jusqu'à 17:20Z ; à 17:26Z le débit affichait 4 h 06 d'attente
du paquet au lieu de 6 min.
"""
from __future__ import annotations

import unittest

from ameesh import debit

from .test_6423_debit_qa_merge_wake import event, frozen, item, mark, run, verdict
from .test_8320_debit_mesures import _qa_merge, _ts


def _report(*, back_at: float | None, now: str = "2026-12-05 17:26"):
    lot = 9762
    events = [event(lot, 100, _ts("2026-12-05 13:18"),
                    mark(lot, 100, ["orchestrateur"])),
              event(lot, 101, _ts("2026-12-05 13:19"), "décision owner",
                    state="waiting_human")]
    if back_at is not None:
        events.append(event(lot, 102, back_at, "décision signée",
                            state="validated"))
    return run(items=[item(lot, app="ameesh", assignee="auteur")],
               milestones=[frozen(lot, 100, _ts("2026-12-05 13:18")),
                           verdict(lot, 101, _ts("2026-12-05 13:20"))],
               events=events, now=_ts(now), wait_s=60)


class QaMergeWaitingHumanTest(unittest.TestCase):
    def test_age_restarts_when_the_lot_leaves_waiting_human(self):
        row = _qa_merge(_report(back_at=_ts("2026-12-05 17:20")))
        self.assertAlmostEqual(row["age_s"], 6 * 60, delta=1)
        self.assertEqual(row["since"], "2026-12-05T17:20:00Z")

    def test_without_waiting_human_the_ok_verdict_still_counts(self):
        lot = 9762
        report = run(items=[item(lot, app="ameesh", assignee="auteur")],
                     milestones=[frozen(lot, 100, _ts("2026-12-05 13:18")),
                                 verdict(lot, 101, _ts("2026-12-05 13:20"))],
                     events=[event(lot, 100, _ts("2026-12-05 13:18"),
                                   mark(lot, 100, ["orchestrateur"]))],
                     now=_ts("2026-12-05 17:26"), wait_s=60)
        self.assertEqual(_qa_merge(report)["since"], "2026-12-05T13:20:00Z")

    def test_left_state_dates_the_last_exit_only(self):
        events = [{"state": "qa", "at_ts": 1.0},
                  {"state": "waiting_human", "at_ts": 2.0},
                  {"state": "qa", "at_ts": 3.0},
                  {"state": "waiting_human", "at_ts": 4.0},
                  {"state": None, "at_ts": 4.5},
                  {"state": "validated", "at_ts": 5.0},
                  {"state": "validated", "at_ts": 6.0}]
        self.assertEqual(debit._left_state(events, "waiting_human"), 5.0)
        self.assertIsNone(debit._left_state(events[:4], "waiting_human"))
        self.assertIsNone(debit._left_state(events[:1], "waiting_human"))


if __name__ == "__main__":
    unittest.main()

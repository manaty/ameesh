# SPDX-License-Identifier: AGPL-3.0-only
"""#10749 : journaliser les pénuries évaluées et refusées par review_pace_relief.

La revue d'échéance de #249994 n'a vu que les usages (`review_pace_relief`),
aucune trace des pénuries évaluées puis refusées pour un motif autre que
l'allure (crédits fournisseur épuisés, plafond dur, authentification, arrêt...)
ou faute de lots. Le compteur `review_pace_relief_refused` nomme la famille,
le motif et le nombre de lots, dédoublonné par fenêtre.
"""
from __future__ import annotations

import tempfile
import types
import unittest
from unittest import mock

from ameesh import fil
from ameesh import review_pace_relief as relief
from tests.test_10172_review_pace_relief import HARD, PACE, lots, registry
from tests.test_4779_reviewer_profile import agent_row
from tests.test_5430_debit_waiting_mark import FAMILIES
from tests.test_3292_debit import T


class RefusedReportTest(unittest.TestCase):
    def report(self, count=3, rows=None, **extra):
        items, milestones, events = lots(count)
        return relief.compute_report(
            items, milestones, events,
            registry() if rows is None else rows,
            families=FAMILIES, now=T, **extra)

    def test_three_pace_only_lots_are_starved_not_refused(self):
        report = self.report()
        self.assertEqual(report["starved"], {"codex": [1, 2, 3]})
        self.assertEqual(report["refused"], {})

    def test_hard_cap_is_refused_with_its_motif_and_lots(self):
        rows = registry()
        for row in rows[2:]:
            row["status_text"] = HARD
        report = self.report(rows=rows)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"],
                         {"codex": {"reason": "hard_cap", "lots": [1, 2, 3]}})

    def test_provider_credits_exhaustion_is_refused(self):
        rows = registry()
        for row in rows[2:]:
            row["status_text"] = "provider_credits_exhausted: codex/secondary"
        report = self.report(rows=rows)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"]["codex"]["reason"],
                         "provider_credits_exhausted")
        self.assertEqual(report["refused"]["codex"]["lots"], [1, 2, 3])

    def test_one_mixed_hold_refuses_the_whole_family(self):
        rows = registry()
        rows[-2]["status_text"] = "auth_blocked: credential failing"
        report = self.report(rows=rows)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"]["codex"]["reason"], "auth_blocked")

    def test_a_stopped_reviewer_refuses_the_family(self):
        rows = registry()
        rows[-1].update(status="stopped", status_text="")
        report = self.report(rows=rows)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"]["codex"]["reason"], "stopped")

    def test_below_min_lots_is_refused_as_such(self):
        report = self.report(count=2)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"],
                         {"codex": {"reason": "below_min_lots", "lots": [1, 2]}})

    def test_an_available_reviewer_is_not_a_refusal(self):
        rows = registry() + [agent_row("cx3", harness="codex")]
        report = self.report(rows=rows)
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"], {})

    def test_closed_host_only_is_refused(self):
        rows = registry()
        for row in rows[2:]:
            row["host"] = "closed-h"
        report = self.report(rows=rows, closed_hosts=("closed-h",))
        self.assertEqual(report["starved"], {})
        self.assertEqual(report["refused"],
                         {"codex": {"reason": "host_closed", "lots": [1, 2, 3]}})

    def test_compute_keeps_returning_only_the_starved_mapping(self):
        items, milestones, events = lots(3)
        self.assertEqual(
            relief.compute(items, milestones, events, registry(),
                           families=FAMILIES, now=T),
            {"codex": [1, 2, 3]})
        rows = registry()
        for row in rows[2:]:
            row["status_text"] = HARD
        self.assertEqual(relief.compute(items, milestones, events, rows,
                                        families=FAMILIES, now=T), {})


class RefusedJournalTest(unittest.TestCase):
    def setUp(self):
        relief._cache.clear()
        relief._refused_seen.clear()
        self.cfg = types.SimpleNamespace(
            state_dir=tempfile.mkdtemp(prefix="ameesh-10749-"),
            project="ameesh", host="ameesh-agents-1")

    def test_the_counter_names_action_family_reason_and_lot_count(self):
        meta = relief.refusal_meta(family="codex", reason="hard_cap",
                                   lots=[9, 7, 7], window_start=3600.0)
        self.assertEqual(meta["action"], relief.REFUSED_ACTION)
        self.assertEqual(meta["action"], "review_pace_relief_refused")
        self.assertEqual(meta["decision"], "#249994")
        self.assertEqual(meta["family"], "codex")
        self.assertEqual(meta["reason"], "hard_cap")
        self.assertEqual(meta["motif"], "hard_cap")
        self.assertEqual(meta["lots"], [7, 9])
        self.assertEqual(meta["count"], 2)
        self.assertEqual(meta["review_by"], relief.NEXT_REVIEW_BY)

    def test_refusals_are_written_once_per_family_reason_and_window(self):
        refused = {"codex": {"reason": "provider_credits_exhausted",
                             "lots": [1, 2, 3]},
                   "claude": {"reason": "hard_cap", "lots": [4]}}
        with mock.patch.object(fil, "record", return_value="thread-id") as record:
            first = relief.record_refusals(self.cfg, None, refused, now=10000.0)
            again = relief.record_refusals(self.cfg, None, refused, now=10001.0)
            later = relief.record_refusals(
                self.cfg, None, refused, now=10000.0 + relief.REFUSED_WINDOW_S + 1)
        self.assertEqual(first, ["claude", "codex"])
        self.assertEqual(again, [])
        self.assertEqual(later, ["claude", "codex"])
        self.assertEqual(record.call_count, 4)
        metas = [call.kwargs["meta"] for call in record.call_args_list[:2]]
        self.assertEqual(sorted(meta["family"] for meta in metas),
                         ["claude", "codex"])
        for meta in metas:
            self.assertEqual(meta["action"], relief.REFUSED_ACTION)
            self.assertIn(meta["count"], (1, 3))
        self.assertIn("Review pace relief refused",
                      record.call_args_list[0].kwargs["text"])

    def test_starved_journals_refusals_without_changing_its_result(self):
        items, milestones, events = lots(3)
        for item in items:
            item["state"] = "qa"
        rows = registry()
        for row in rows[2:]:
            row["status_text"] = "provider_credits_exhausted: codex/secondary"
        operations = types.SimpleNamespace(
            listing=lambda: rows, open_lots_activity=lambda _limit: items)
        progress = types.SimpleNamespace(
            lot_milestones=lambda ids: milestones,
            lot_events=lambda ids: events)
        st = types.SimpleNamespace(operations=operations, progress=progress)
        cfg = types.SimpleNamespace(
            state_dir=self.cfg.state_dir, project="ameesh", host="ameesh-agents-1")
        db = object()
        from ameesh import mechanics, review_family_paused, storage
        configured = types.SimpleNamespace(families=FAMILIES)
        with mock.patch.object(mechanics, "configured", return_value=configured), \
                mock.patch.object(storage, "of", return_value=st), \
                mock.patch.object(review_family_paused, "exclusions",
                                  return_value=({}, set())), \
                mock.patch.object(fil, "record", return_value="thread-id") as record:
            result = relief.starved(cfg, db, now=T, fresh=True)
            second = relief.starved(cfg, db, now=T + 1, fresh=True)
        self.assertEqual(result, {})
        self.assertEqual(second, {})
        self.assertEqual(record.call_count, 1)
        meta = record.call_args.kwargs["meta"]
        self.assertEqual(meta["action"], relief.REFUSED_ACTION)
        self.assertEqual(meta["family"], "codex")
        self.assertEqual(meta["reason"], "provider_credits_exhausted")
        self.assertEqual(meta["count"], 3)


if __name__ == "__main__":
    unittest.main()

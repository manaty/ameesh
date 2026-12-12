# SPDX-License-Identifier: AGPL-3.0-only
"""#10185 — the planning metric carries effort and delay as distinct fields.

Owner decision #250096 (manaty/ameesh#7369, #7323 §1d): both, in distinct
fields — the effort (agent minutes) for the load, the delay for the dates,
never one read as the other. The module persists its delay beside its effort;
the Gantt exposes them separately; planned dates use the delay.

The pure tests pin the separation; the database test stores a module estimate
with its delay and checks the schedule, `work show --json` and the Gantt read.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import (estimates, lot_schedule, roadmap_gantt, storage, versions,
                    work, work_estimate)

from .support import PgTestCase


class ModuleDelayTest(unittest.TestCase):
    def test_module_of_keeps_effort_and_delay_apart(self):
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort", "delay_minutes": 8640,
             "delay_p80_minutes": 8700,
             "estimated_by": "module"}])
        self.assertEqual((module["minutes"], module["p80_minutes"]), (45, 78))
        self.assertEqual((module["delay_minutes"], module["delay_p80_minutes"]),
                         (8640, 8700))

    def test_an_old_module_row_has_no_delay(self):
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort"}])
        self.assertIsNone(module["delay_minutes"])
        self.assertIsNone(module["delay_p80_minutes"])

    def test_a_newer_row_without_delay_does_not_inherit_the_old_one(self):
        # A previous-version writer appends its module row without the delay
        # columns. After a reassignment the older delay was the previous
        # assignee's: the latest row decides, and it has no delay.
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort", "delay_minutes": 8640,
             "delay_p80_minutes": 8700,
             "estimated_by": "module"},
            {"kind": "module", "minutes": 60, "p80_minutes": 90,
             "metric": "effort",
             "estimated_by": "module"}])
        self.assertEqual((module["minutes"], module["p80_minutes"]), (60, 90))
        self.assertIsNone(module["delay_minutes"])
        self.assertIsNone(module["delay_p80_minutes"])

    def test_a_newer_explicit_unknown_delay_does_not_reuse_the_old_one(self):
        # A new estimate for another assignee whose corpus gives no delay
        # must not present the previous agent's delay as in force.
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort", "delay_minutes": 8640,
             "delay_p80_minutes": 8700,
             "estimated_by": "module"},
            {"kind": "module", "minutes": 60, "p80_minutes": 90,
             "metric": "effort", "delay_minutes": None,
             "delay_p80_minutes": None,
             "estimated_by": "module"}])
        self.assertEqual((module["minutes"], module["p80_minutes"]), (60, 90))
        self.assertIsNone(module["delay_minutes"])
        self.assertIsNone(module["delay_p80_minutes"])

    def test_module_delay_only_for_a_module_in_force(self):
        lot = {"estimate_source": "module", "module_delay_minutes": 8640,
               "module_delay_p80_minutes": 8700}
        self.assertEqual(estimates.module_delay(lot), (8640.0, 8700.0))
        self.assertIsNone(estimates.module_delay(
            dict(lot, estimate_source="design")))
        self.assertIsNone(estimates.module_delay(
            {"estimate_source": "module", "module_delay_minutes": None}))

    def test_the_p80_never_precedes_the_p50(self):
        self.assertEqual(
            estimates.module_delay({"estimate_source": "module",
                                    "module_delay_minutes": 90,
                                    "module_delay_p80_minutes": 60}),
            (90.0, 90.0))

    def test_view_exposes_the_in_force_delay_only(self):
        history = [{"kind": "module", "minutes": 45, "p80_minutes": 78,
                    "metric": "effort", "delay_minutes": 8640,
                    "delay_p80_minutes": 8700, "estimated_by": "module"}]
        item = {"estimate_minutes": 45, "estimate_source": "module",
                "state": "intake"}
        view = estimates.view(item, estimates=history, now=1000)
        self.assertEqual((view["minutes"], view["delay_minutes"]), (45, 8640))
        self.assertIn("6 d 0 h p50", estimates.delay_line(view))
        human = estimates.view(dict(item, estimate_minutes=240,
                                    estimate_source="design"),
                               estimates=history, now=1000)
        self.assertIsNone(human["delay_minutes"])
        self.assertIsNone(human["delay_p80_minutes"])
        self.assertIsNone(estimates.delay_line(human))


class ScheduleDelayTest(unittest.TestCase):
    def test_module_delay_dates_the_lot_not_its_effort(self):
        lot = {"id": 1, "estimate_minutes": 45, "estimate_source": "module",
               "module_delay_minutes": 8640, "module_delay_p80_minutes": 8700}
        duration = lot_schedule.duration(lot, None, {})
        self.assertEqual((duration["median_minutes"], duration["p80_minutes"]),
                         (8640.0, 8700.0))
        self.assertEqual(duration["basis"], "module delay")

    def test_an_old_module_row_does_not_date_by_effort(self):
        # before 0661 (or written by the previous version after it), a module
        # row has no delay: its effort must never become a calendar duration.
        lot = {"id": 1, "estimate_minutes": 45, "estimate_source": "module",
               "module_delay_minutes": None}
        self.assertIsNone(lot_schedule.duration(lot, None, {}))

    def test_a_human_estimate_stays_a_duration(self):
        lot = {"id": 1, "estimate_minutes": 120, "estimate_source": "design"}
        duration = lot_schedule.duration(lot, None, {})
        self.assertEqual((duration["median_minutes"], duration["basis"]),
                         (120.0, "estimate"))

    def test_without_estimate_the_lot_stays_unplanned(self):
        self.assertIsNone(lot_schedule.duration({"id": 1}, None, {}))


class ScheduleDelayOriginTest(unittest.TestCase):
    """#10185/B2: a module delay runs request → delivery, so it must not be
    added to the work start (the wait before the start would count twice)."""

    DAY = 86400.0
    DAY_MIN = 1440.0

    def _lot(self, **extra):
        lot = {"id": 1, "title": "lot", "state": "build", "assignee": "a",
               "created_ts": 0.0, "started_ts": None,
               "estimate_minutes": 45, "estimate_source": "module",
               "module_delay_minutes": 10 * self.DAY_MIN,
               "module_delay_p80_minutes": 10 * self.DAY_MIN}
        lot.update(extra)
        return lot

    def test_a_started_lot_ends_at_request_plus_delay(self):
        lot = self._lot(started_ts=8 * self.DAY)
        entry = lot_schedule.plan_queue([lot], {}, None, {},
                                        now=9 * self.DAY)[0]
        self.assertEqual(entry["start_ts"], 8 * self.DAY)
        self.assertEqual(entry["end_ts"], 10 * self.DAY)

    def test_a_long_created_lot_is_not_dated_from_now(self):
        lot = self._lot(state="intake")
        entry = lot_schedule.plan_queue([lot], {}, None, {},
                                        now=20 * self.DAY)[0]
        self.assertEqual(entry["start_ts"], 20 * self.DAY)
        self.assertEqual(entry["end_ts"], 20 * self.DAY)

    def test_a_queued_lot_ends_at_the_later_of_start_and_delay(self):
        human = {"id": 1, "title": "human", "state": "intake", "assignee": "a",
                 "created_ts": 0.0, "estimate_minutes": 2 * self.DAY_MIN,
                 "estimate_source": "design"}
        delayed = self._lot(id=2, state="intake")
        entries = lot_schedule.plan_queue([human, delayed], {}, None, {},
                                          now=0.0)
        self.assertEqual((entries[1]["start_ts"], entries[1]["end_ts"]),
                         (2 * self.DAY, 10 * self.DAY))


class VersionsDelayOriginTest(unittest.TestCase):
    """#10185/B1: the version forecast must use the same request origin as
    the schedule for a module delay, for started and not-started lots."""

    DAY = 86400.0
    DAY_MIN = 1440.0

    def _row(self, **extra):
        row = {"id": 1, "title": "lot", "state": "build", "assignee": None,
               "created_ts": 0.0, "started_ts": None,
               "estimate_source": "module",
               "module_delay_minutes": 10 * self.DAY_MIN,
               "module_delay_p80_minutes": 10 * self.DAY_MIN}
        row.update(extra)
        return row

    def test_a_started_lot_is_dated_from_the_request(self):
        row = self._row(started_ts=8 * self.DAY)
        out = versions._p80([row], None, None, now=9 * self.DAY)
        self.assertEqual(out[1]["date"], versions._local_day(10 * self.DAY))

    def test_a_not_started_lot_is_dated_from_the_request(self):
        out = versions._p80([self._row()], None, None, now=9 * self.DAY)
        self.assertEqual(out[1]["date"], versions._local_day(10 * self.DAY))

    def test_a_past_deadline_is_not_forecast_before_now(self):
        out = versions._p80([self._row()], None, None, now=20 * self.DAY)
        self.assertEqual(out[1]["date"], versions._local_day(20 * self.DAY))


class PlanningMetricPgTest(PgTestCase):
    def test_module_delay_is_stored_read_and_used_for_dates(self):
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        lot = work.add(self.db, title="effort and delay", type="evolution",
                       app="ameesh", actor="orch", assignee="dev-a")
        work_storage = storage.of(self.db).work
        updated = work_storage.record_module_estimate(
            lot["id"], minutes=45, p80=78, metric="effort",
            delay=8640, delay_p80=8700)
        self.assertEqual(updated["estimate_minutes"], 45)
        rows = work_storage.estimates(lot["id"])
        self.assertEqual((rows[-1]["delay_minutes"],
                          rows[-1]["delay_p80_minutes"]), (8640, 8700))
        bulk = work_storage.module_estimates([lot["id"]])
        self.assertEqual((bulk[0]["delay_minutes"],
                          bulk[0]["delay_p80_minutes"]), (8640, 8700))

        schedule = lot_schedule.build(self.db, assignee="dev-a", now=1000.0)
        entry = next(e for queue in schedule["queues"] if queue["assignee"] == "dev-a"
                     for e in queue["lots"] if e["id"] == lot["id"])
        self.assertEqual((entry["basis"], entry["median_minutes"],
                          entry["p80_minutes"]), ("module delay", 8640.0, 8700.0))
        written = lot_schedule.apply(self.db, schedule, only={lot["id"]},
                                     actor="orch")
        self.assertEqual(written[0]["source"], "reference p80 (module delay)")

        proc = self.mesh("work", "show", str(lot["id"]), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = json.loads(proc.stdout)["estimate"]
        self.assertEqual((view["minutes"], view["delay_minutes"]), (45, 8640))
        self.assertEqual(view["module"]["delay_p80_minutes"], 8700)
        self.assertIn("6 d 0 h p50", estimates.delay_line(view))

    def test_a_previous_version_reassignment_does_not_reuse_the_old_delay(self):
        # #10185: an N-1 writer after 0661 reassigns the lot and appends its
        # module row without the delay columns. The previous assignee's delay
        # is not presented as the new assignee's; the lot stays undated.
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.register("dev-b", "codex", model="gpt-6.1-sol", cwd=self.tmp)
        lot = work.add(self.db, title="old writer reassigns", type="evolution",
                       app="ameesh", actor="orch", assignee="dev-a")
        work_storage = storage.of(self.db).work
        work_storage.record_module_estimate(
            lot["id"], minutes=45, p80=78, metric="effort",
            delay=8640, delay_p80=8700)
        # The previous version changes the holder, then writes its module row
        # (its record_module_estimate knows no delay columns).
        work_storage.assign(lot["id"], "dev-b", current="dev-a",
                            note="reassigned (previous version)", actor="orch")
        work_storage.record_module_estimate(
            lot["id"], minutes=60, p80=90, metric="effort")
        bulk = work_storage.module_estimates([lot["id"]])
        self.assertEqual((bulk[0]["minutes"], bulk[0]["delay_minutes"]),
                         (60, None))
        history = estimates.module_of(work_storage.estimates(lot["id"]))
        self.assertEqual((history["minutes"], history["delay_minutes"]), (60, None))
        schedule = lot_schedule.build(self.db, assignee="dev-b", now=1000.0)
        entry = next(e for queue in schedule["queues"] if queue["assignee"] == "dev-b"
                     for e in queue["lots"] if e["id"] == lot["id"])
        self.assertIsNone(entry["basis"])
        self.assertIsNone(entry["p80_minutes"])
        proc = self.mesh("work", "show", str(lot["id"]), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = json.loads(proc.stdout)["estimate"]
        self.assertIsNone(view["delay_minutes"])
        self.assertIsNone(view["module"]["delay_minutes"])

    def test_reassignment_without_a_delay_does_not_reuse_the_old_agent_delay(self):
        # #10185/B2: a new module estimate for another assignee whose corpus
        # gives no delay must not present the previous agent's delay as in
        # force; the latest row decides and it has no delay.
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.register("dev-b", "codex", model="gpt-6.1-sol", cwd=self.tmp)
        lot = work.add(self.db, title="reassigned", type="evolution",
                       app="ameesh", actor="orch", assignee="dev-a")
        work_storage = storage.of(self.db).work
        work_storage.record_module_estimate(
            lot["id"], minutes=45, p80=78, metric="effort",
            delay=8640, delay_p80=8700)
        module = {"minutes": 60, "p80_minutes": 90, "metric": "effort",
                  "delay_minutes": None, "delay_p80_minutes": None,
                  "samples": 0, "group": {}}
        with mock.patch.object(work_estimate, "automatic", return_value=module):
            out = work.assign(self.db, lot["id"], "dev-b", actor="orch",
                              cfg=self.cfg)
        self.assertEqual(out["item"]["assignee"], "dev-b")
        self.assertEqual(out["item"]["estimate_source"], "module")
        bulk = work_storage.module_estimates([lot["id"]])
        self.assertEqual((bulk[0]["minutes"], bulk[0]["delay_minutes"]),
                         (60, None))
        history = estimates.module_of(work_storage.estimates(lot["id"]))
        self.assertEqual((history["minutes"], history["delay_minutes"]), (60, None))
        schedule = lot_schedule.build(self.db, assignee="dev-b", now=1000.0)
        entry = next(e for queue in schedule["queues"] if queue["assignee"] == "dev-b"
                     for e in queue["lots"] if e["id"] == lot["id"])
        self.assertIsNone(entry["basis"])
        self.assertIsNone(entry["p80_minutes"])
        proc = self.mesh("work", "show", str(lot["id"]), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = json.loads(proc.stdout)["estimate"]
        self.assertIsNone(view["delay_minutes"])
        self.assertIsNone(view["module"]["delay_minutes"])

    def test_the_gantt_exposes_the_two_fields_separately(self):
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        lot = work.add(self.db, title="gantt metric", type="evolution",
                       app="ameesh", actor="orch", assignee="dev-a")
        storage.of(self.db).work.record_module_estimate(
            lot["id"], minutes=45, p80=78, metric="effort",
            delay=8640, delay_p80=8700)
        row = self.db.query(
            "SELECT w.id, w.estimate_minutes,"
            " CASE WHEN w.estimate_source = 'module' THEN 'module' END"
            "   AS estimate_kind,"
            " m.minutes AS module_minutes, m.p80_minutes AS module_p80_minutes,"
            " m.metric AS module_metric, m.delay_minutes AS module_delay_minutes,"
            " m.delay_p80_minutes AS module_delay_p80_minutes"
            " FROM work_items w"
            " LEFT JOIN LATERAL (SELECT e.minutes, e.p80_minutes, e.metric,"
            "   e.delay_minutes, e.delay_p80_minutes"
            "   FROM work_item_estimates e WHERE e.work_item_id = w.id"
            "   AND e.kind = 'module' ORDER BY e.at DESC, e.id DESC LIMIT 1)"
            "   m ON true WHERE w.id = %s", (lot["id"],))[0]
        estimate = roadmap_gantt._estimate(dict(row))["estimate"]
        self.assertEqual((estimate["effort_minutes"],
                          estimate["delay_minutes"]), (45, 8640))
        self.assertEqual((estimate["effort_p80_minutes"],
                          estimate["delay_p80_minutes"]), (78, 8700))


if __name__ == "__main__":
    unittest.main()

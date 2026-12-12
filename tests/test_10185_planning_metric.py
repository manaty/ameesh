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

from ameesh import estimates, lot_schedule, roadmap_gantt, storage, work

from .support import PgTestCase


class ModuleDelayTest(unittest.TestCase):
    def test_module_of_keeps_effort_and_delay_apart(self):
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort", "delay_minutes": 8640,
             "delay_p80_minutes": 8700, "estimated_by": "module"}])
        self.assertEqual((module["minutes"], module["p80_minutes"]), (45, 78))
        self.assertEqual((module["delay_minutes"], module["delay_p80_minutes"]),
                         (8640, 8700))

    def test_an_old_module_row_has_no_delay(self):
        module = estimates.module_of([
            {"kind": "module", "minutes": 45, "p80_minutes": 78,
             "metric": "effort"}])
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

    def test_an_old_module_row_falls_back_to_its_estimate(self):
        lot = {"id": 1, "estimate_minutes": 45, "estimate_source": "module",
               "module_delay_minutes": None}
        duration = lot_schedule.duration(lot, None, {})
        self.assertEqual((duration["median_minutes"], duration["basis"]),
                         (45.0, "estimate"))

    def test_a_human_estimate_stays_a_duration(self):
        lot = {"id": 1, "estimate_minutes": 120, "estimate_source": "design"}
        duration = lot_schedule.duration(lot, None, {})
        self.assertEqual((duration["median_minutes"], duration["basis"]),
                         (120.0, "estimate"))

    def test_without_estimate_the_lot_stays_unplanned(self):
        self.assertIsNone(lot_schedule.duration({"id": 1}, None, {}))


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

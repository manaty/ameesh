# SPDX-License-Identifier: AGPL-3.0-only
"""#9791: human calendars, hourly budget, host hours and p50/p80 milestones."""
from datetime import datetime, timezone
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ameesh import capacity_plan as plan

UTC = timezone.utc
#: Friday 4 December 2026, 16:00 Europe/Paris (15:00 UTC).
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC).timestamp()
ALICE = {
    "timezone": "Europe/Paris",
    "working_hours": {day: ["09:00-17:00"] for day in
                      ("monday", "tuesday", "wednesday", "thursday", "friday")},
    "capacity": 100,
    "absences": [],
}


def at(year, month, day, hour, minute=0, zone=UTC):
    return datetime(year, month, day, hour, minute, tzinfo=zone).timestamp()


def lot(i, **extra):
    return dict({"id": i, "estimate_minutes": 60, "created_ts": i,
                 "project": "acme", "repository": "acme/repo",
                 "footprint_paths": ["src/module%s" % i]}, **extra)


def snapshot(rows, *, slots=1, **extra):
    return dict(now=NOW, hosts=[{"name": "worker", "slots": slots}],
                lots=rows, **extra)


def by_id(out):
    return {row["id"]: row for row in out["lots"]}


REFERENCE = {
    "schema": "ameesh-estimate-reference/1",
    "min_lots": 1,
    "groups": [{"level": "type,size,host,harness", "type": "evolution",
                "size": "m", "host": "worker", "harness": "deepseek",
                "median_minutes": 60, "p80_minutes": 120, "lots": 5}],
}

PACKAGES = [
    {"id": "phase-1", "kind": "milestone", "title": "Phase 1",
     "responsible": "human:alice"},
    {"id": "epic-1", "kind": "epic", "title": "Epic 1", "parent": "phase-1"},
    {"id": "phase-2", "kind": "milestone", "title": "Phase 2",
     "responsible": "human:alice"},
]


class HumanCalendarTest(unittest.TestCase):
    def test_human_gate_is_dated_on_the_member_calendar(self):
        data = snapshot([lot(1, gates=[{"approver": "alice",
                                      "response_minutes": 120}])],
                        members={"alice": ALICE})
        row = by_id(plan.forecast(data))[1]
        # Friday 16:00 -> 17:00 (1 h), then Monday 09:00 -> 10:00 (1 h).
        self.assertEqual(row["start_ts"], at(2026, 12, 7, 9))
        self.assertEqual(row["gate_waits"][0]["basis"], "calendar")
        self.assertAlmostEqual(row["gate_wait_minutes"],
                               (at(2026, 12, 7, 9) - NOW) / 60)

    def test_absence_moves_the_gate_to_the_next_working_day(self):
        alice = dict(ALICE, absences=[{"start": "2026-12-07",
                                       "end": "2026-12-07"}])
        data = snapshot([lot(1, gates=[{"approver": "alice",
                                      "response_minutes": 120}])],
                        members={"alice": alice})
        row = by_id(plan.forecast(data))[1]
        self.assertEqual(row["start_ts"], at(2026, 12, 8, 9))

    def test_gate_elapsed_wait_reduces_the_remaining_delay(self):
        # Requested at 15:00 Paris, 2 h of work: ends at 17:00 Paris. The lot
        # becomes ready at 16:00 Paris, so the approver had one hour left.
        data = snapshot([lot(1, gates=[{"approver": "alice",
                                      "response_minutes": 120,
                                      "requested_ts": at(2026, 12, 4, 14)}])],
                        members={"alice": ALICE})
        row = by_id(plan.forecast(data))[1]
        self.assertEqual(row["start_ts"], at(2026, 12, 4, 16))

    def test_human_lot_is_dated_without_occupying_an_agent_slot(self):
        data = snapshot([
            lot(1, assignee="human:alice", estimate_minutes=120),
            lot(2),
        ], members={"alice": ALICE})
        rows = by_id(plan.forecast(data))
        self.assertIsNone(rows[1]["host"])
        self.assertEqual(rows[1]["executor"], "human:alice")
        self.assertTrue(rows[1]["human_calendar"])
        self.assertEqual(rows[1]["start_ts"], NOW)
        self.assertEqual(rows[1]["end_ts"], at(2026, 12, 7, 9))
        # The agent lot still gets the only slot at once.
        self.assertEqual(rows[2]["host"], "worker")
        self.assertEqual(rows[2]["start_ts"], NOW)
        self.assertEqual(rows[2]["end_ts"], NOW + 3600)

    def test_in_progress_human_lot_subtracts_working_time(self):
        started = at(2026, 12, 4, 9)          # 10:00 Paris
        data = snapshot([lot(1, assignee="human:alice", estimate_minutes=480,
                             started_ts=started)],
                        members={"alice": ALICE})
        row = by_id(plan.forecast(data))[1]
        # Six hours worked; two remain: Friday 16-17 and Monday 09-10.
        self.assertEqual(row["end_ts"], at(2026, 12, 7, 9))

    def test_missing_calendar_is_reported_not_invented(self):
        data = snapshot([lot(1, gates=[{"approver": "unknown",
                                      "response_minutes": 120}])])
        out = plan.forecast(data)
        row = by_id(out)[1]
        self.assertEqual(row["gate_waits"][0]["basis"], "flat")
        self.assertEqual(row["start_ts"], NOW + 7200)
        self.assertIn("human-calendar-missing",
                      {warning["code"] for warning in out["warnings"]})


class BudgetTest(unittest.TestCase):
    def test_hourly_budget_bounds_concurrent_slots(self):
        data = snapshot([lot(i) for i in range(1, 5)], slots=4,
                        budget={"usd_per_hour": 2, "slot_cost_usd_hour": 1})
        out = plan.forecast(data)
        rows = by_id(out)
        self.assertEqual(out["budget"]["modelled"], True)
        self.assertEqual({rows[i]["start_ts"] for i in (1, 2)}, {NOW})
        self.assertEqual({rows[i]["start_ts"] for i in (3, 4)}, {NOW + 3600})
        self.assertEqual(out["end_ts"], NOW + 7200)

    def test_without_budget_all_slots_run_at_once(self):
        out = plan.forecast(snapshot([lot(i) for i in range(1, 5)], slots=4))
        self.assertEqual({row["start_ts"] for row in out["lots"]}, {NOW})
        self.assertEqual(out["end_ts"], NOW + 3600)
        self.assertNotIn("budget", out)

    def test_budget_without_a_slot_cost_is_reported_as_unmodelled(self):
        data = snapshot([lot(1), lot(2)], slots=2,
                        budget={"usd_per_hour": 1})
        out = plan.forecast(data)
        self.assertFalse(out["budget"]["modelled"])
        self.assertEqual({row["start_ts"] for row in out["lots"]}, {NOW})
        self.assertIn("budget-unpriced",
                      {warning["code"] for warning in out["warnings"]})

    def test_a_slot_above_the_budget_never_fits(self):
        data = snapshot([lot(1)], budget={"usd_per_hour": 2,
                                          "slot_cost_usd_hour": 3})
        with self.assertRaisesRegex(plan.PlanningError, "above the"):
            plan.forecast(data)

    def test_a_partially_priced_budget_is_refused(self):
        # B (ameesh-cx2): an unpriced host must not be free under a budget.
        data = snapshot([lot(1)], slots=1,
                        budget={"usd_per_hour": 2})
        data["hosts"].append({"name": "priced", "slots": 1,
                              "cost_usd_hour": 1})
        with self.assertRaisesRegex(plan.PlanningError, "cannot be priced"):
            plan.forecast(data)

    def test_an_explicit_zero_cost_host_is_priced(self):
        data = snapshot([lot(1), lot(2)], slots=2,
                        budget={"usd_per_hour": 1})
        data["hosts"][0]["cost_usd_hour"] = 0
        out = plan.forecast(data)
        self.assertTrue(out["budget"]["modelled"])
        self.assertEqual({row["start_ts"] for row in out["lots"]}, {NOW})

    def test_deadline_does_not_add_unpriced_slots(self):
        # B (ameesh-cx2): extra capacity has no per-host cost; without the
        # default rate it would bypass the budget, so sizing is refused.
        data = snapshot([lot(1), lot(2)], slots=1,
                        budget={"usd_per_hour": 1},
                        deadline_ts=NOW + 3600)
        data["hosts"][0]["cost_usd_hour"] = 1
        out = plan.forecast(data)
        self.assertFalse(out["deadline"]["met"])
        self.assertIsNone(out["deadline"]["required_slots"])
        self.assertIn("slot_cost_usd_hour", out["deadline"]["reason"])

    def test_deadline_sizes_extra_slots_at_the_default_rate(self):
        data = snapshot([lot(1), lot(2)], slots=1,
                        budget={"usd_per_hour": 2, "slot_cost_usd_hour": 1},
                        deadline_ts=NOW + 3600)
        out = plan.forecast(data)
        # `met` describes the current capacity; the sizing names what it takes.
        self.assertFalse(out["deadline"]["met"])
        self.assertEqual(out["deadline"]["additional_slots"], 1)
        self.assertEqual(out["deadline"]["required_slots"], 2)
        self.assertEqual(out["deadline"]["achievable_end_ts"], NOW + 3600)


class HostHoursTest(unittest.TestCase):
    def test_host_windows_pause_a_run(self):
        data = snapshot([lot(1, estimate_minutes=120)])
        data["hosts"][0]["windows"] = ["mon-fri 09:00-17:00 Europe/Paris"]
        row = by_id(plan.forecast(data))[1]
        # Friday 16:00 Paris, one hour, then Monday 09:00-10:00.
        self.assertEqual(row["start_ts"], NOW)
        self.assertEqual(row["end_ts"], at(2026, 12, 7, 9))

    def test_a_run_never_starts_before_the_window_opens(self):
        data = snapshot([lot(1)])
        data["hosts"][0]["windows"] = ["mon-fri 09:00-17:00 Europe/Paris"]
        data["now"] = at(2026, 12, 5, 12)       # Saturday 13:00 Paris
        row = by_id(plan.forecast(data))[1]
        self.assertEqual(row["start_ts"], at(2026, 12, 7, 8))  # Monday 09:00 Paris
        self.assertEqual(row["end_ts"], at(2026, 12, 7, 9))


class MilestoneForecastTest(unittest.TestCase):
    def test_p50_p80_per_workpackage_milestone_and_portfolio(self):
        rows = [
            lot(1, type="evolution", change_size="m", package_id="epic-1",
                executor_host="worker", executor_harness="deepseek"),
            lot(2, type="evolution", change_size="m", package_id="epic-1",
                executor_host="worker", executor_harness="deepseek"),
            lot(3, type="evolution", change_size="m", package_id="phase-2",
                executor_host="worker", executor_harness="deepseek"),
        ]
        data = snapshot(rows, slots=2, reference=REFERENCE, packages=PACKAGES,
                        project="acme", members={"alice": ALICE})
        out = plan.forecast(data)
        milestones = {row["id"]: row for row in out["milestones"]}
        self.assertEqual(out["reference"]["published"], True)
        self.assertEqual(milestones["phase-1"]["basis"], "reference")
        self.assertEqual(milestones["phase-1"]["p50"]["end_ts"], NOW + 3600)
        self.assertEqual(milestones["phase-1"]["p80"]["end_ts"], NOW + 7200)
        self.assertEqual(milestones["phase-2"]["p50"]["end_ts"], NOW + 7200)
        self.assertEqual(milestones["phase-2"]["p80"]["end_ts"], NOW + 14400)
        self.assertEqual(out["portfolio"]["p50"]["end_ts"], NOW + 7200)
        self.assertEqual(out["portfolio"]["p80"]["end_ts"], NOW + 14400)
        self.assertEqual(out["portfolio"]["milestones"], ["phase-1", "phase-2"])

    def test_published_v2_table_is_read_like_v1(self):
        # #9774: `estimates.publish` writes the v2 table, which keeps the v1
        # `groups`; the forecast must date on it, not report it missing.
        from ameesh import estimates
        self.assertEqual(plan.REFERENCE_SCHEMAS, estimates.REFERENCE_SCHEMAS)
        reference = dict(REFERENCE, schema=estimates.REFERENCE_SCHEMA_V2,
                         engine={"private_groups_omitted": 0})
        rows = [lot(1, type="evolution", change_size="m", package_id="epic-1",
                    executor_host="worker", executor_harness="deepseek")]
        out = plan.forecast(snapshot(rows, reference=reference,
                                     packages=PACKAGES, project="acme",
                                     members={"alice": ALICE}))
        milestones = {row["id"]: row for row in out["milestones"]}
        self.assertTrue(out["reference"]["published"])
        self.assertNotIn("reference-missing",
                         {warning["code"] for warning in out["warnings"]})
        self.assertEqual(milestones["phase-1"]["basis"], "reference")
        self.assertEqual(milestones["phase-1"]["p50"]["end_ts"], NOW + 3600)
        self.assertEqual(milestones["phase-1"]["p80"]["end_ts"], NOW + 7200)

    def test_missing_reference_is_said_plainly(self):
        rows = [lot(1, package_id="phase-1")]
        out = plan.forecast(snapshot(rows, packages=PACKAGES,
                                     members={"alice": ALICE}))
        self.assertFalse(out["reference"]["published"])
        self.assertIn("no reference table published", out["reference"]["message"])
        self.assertIn("reference-missing",
                      {warning["code"] for warning in out["warnings"]})
        # Without a table the p80 is not invented: it stays the p50.
        self.assertEqual(out["milestones"][0]["p50"]["end_ts"],
                         out["milestones"][0]["p80"]["end_ts"])

    def test_milestone_without_a_dated_lot_is_reported(self):
        data = snapshot([lot(1)], packages=PACKAGES, members={"alice": ALICE},
                        milestones=[{"id": "phase-9", "title": "Empty"}])
        out = plan.forecast(data)
        empty = next(row for row in out["milestones"] if row["id"] == "phase-9")
        self.assertIsNone(empty["p50"])
        self.assertEqual(empty["reason"], "no lot attached")
        self.assertIn("milestone-undated",
                      {warning["code"] for warning in out["warnings"]})

    def test_revise_forecast_proposals_are_published_for_roadmap_milestones(self):
        roadmap = {"id": "acme/snap", "revision": "canon:projects/snap.md@abc",
                   "version": 3,
                   "milestones": [{"id": "phase-1", "title": "Phase 1",
                                   "kind": "phase"}],
                   "delivery_milestone": "phase-1"}
        data = snapshot([lot(1, package_id="phase-1")], packages=PACKAGES,
                        members={"alice": ALICE}, roadmap=roadmap)
        out = plan.forecast(data)
        self.assertEqual(len(out["proposals"]), 1)
        proposal = out["proposals"][0]
        self.assertEqual(proposal["operation"], "propose-target")
        self.assertEqual(proposal["expected_version"], 3)
        self.assertEqual(proposal["data"]["milestone"], "phase-1")
        self.assertEqual(proposal["data"]["date"],
                         {"precision": "day", "value": "2026-12-04"})
        self.assertIn("capacity-plan-", proposal["decision_id"])
        self.assertEqual(out["milestones"][0]["proposal"], proposal)

    def test_six_roadmaps_each_produce_a_proposal(self):
        roadmaps = [{"id": "acme/project-%s" % i, "revision": "rev-%s" % i,
                     "version": i, "milestones": [{"id": "phase-1"}],
                     "delivery_milestone": "phase-1"} for i in range(6)]
        data = snapshot([lot(1, package_id="phase-1")], packages=PACKAGES,
                        members={"alice": ALICE}, roadmaps=roadmaps)
        out = plan.forecast(data)
        self.assertEqual(len(out["proposals"]), 6)
        self.assertEqual([p["revision"] for p in out["proposals"]],
                         ["rev-%s" % i for i in range(6)])
        self.assertEqual(len(out["milestones"][0]["proposals"]), 6)


class ProjectSnapshotTest(unittest.TestCase):
    def test_canon_selection_and_implicit_declarations(self):
        definitions = [{"id": "acme/p%s" % i, "revision": "r%s" % i,
                        "active": True, "execution_project": "acme"} for i in range(6)]
        app = SimpleNamespace(id="acme", valid=True,
                              fiche=SimpleNamespace(data={"roadmap_projects":
                                                         [d["id"] for d in definitions]}))
        canon = SimpleNamespace(applications=[app])
        status = {"version": 1, "milestones": [{"id": "phase-1"}],
                  "delivery_milestone": "phase-1"}
        with patch("ameesh.roadmap_projects.list_definitions", return_value=definitions), \
             patch("ameesh.roadmap_projects.get_definition",
                   side_effect=lambda db, key: next(d for d in definitions if d["id"] == key)), \
             patch("ameesh.roadmap_project_lifecycle.read", return_value=status):
            selected, errors, legacy = plan._roadmap_projects("db", None, "acme", [canon])
            implicit, _, _ = plan._roadmap_projects("db", None, "acme", [])
        self.assertEqual([d["id"] for d in selected], [d["id"] for d in definitions])
        self.assertEqual(implicit, selected)
        data = snapshot([lot(1, package_id="phase-1")], packages=PACKAGES,
                        members={"alice": ALICE}, roadmaps=selected)
        self.assertEqual(len(plan.forecast(data)["proposals"]), 6)
        self.assertEqual(errors, [])
        self.assertFalse(legacy)

    def test_project_execution_declaration_is_retained_and_validated(self):
        from collections import Counter
        from ameesh import roadmap_projects
        canon = SimpleNamespace(id="acme", resolve_human=lambda value: value)
        card = SimpleNamespace(data={"id": "one", "title": "One", "outcome": "Done",
                                    "acceptance_criterion": "Accepted", "beneficiaries": ["users"],
                                    "responsible": "human:alice", "execution_project": "acme"})
        definition = roadmap_projects._definition(canon, card, Counter({"one": 1}))
        self.assertEqual(definition["execution_project"], "acme")
        card.data["execution_project"] = ["acme"]
        with self.assertRaises(ValueError):
            roadmap_projects._definition(canon, card, Counter({"one": 1}))

    def test_explicit_empty_selection_disables_host_fallback(self):
        app = SimpleNamespace(id="acme", valid=True,
                              fiche=SimpleNamespace(data={"roadmap_projects": []}))
        cfg = SimpleNamespace(project_planning={"acme": {"roadmap_project": "acme/old"}})
        selected, errors, legacy = plan._roadmap_projects(
            "db", cfg, "acme", [SimpleNamespace(applications=[app])])
        self.assertEqual((selected, errors, legacy), ([], [], False))

    def test_unreadable_selection_does_not_fall_back(self):
        cfg = SimpleNamespace(project_planning={"acme": {"roadmap_project": "acme/old"}})
        with patch("ameesh.roadmap_projects.list_definitions", side_effect=RuntimeError("offline")):
            selected, errors, legacy = plan._roadmap_projects("db", cfg, "acme", [])
        self.assertEqual(selected, [])
        self.assertIn("offline", errors[0])
        self.assertFalse(legacy)

    def test_live_members_packages_reference_and_roadmap_are_read(self):
        rows = [dict(id=1, type="evolution", change_size="m",
                     estimate_minutes=60, created_ts=1, app="acme/repo",
                     blocking_dependencies=[], open_conflicts=[], state="intake",
                     package_id="epic-1", package_parent="phase-1",
                     assignee="human:alice")]
        member = SimpleNamespace(title="alice", timezone="Europe/Paris",
                                 working_hours={"monday": [(540, 1020)]},
                                 capacity=50, absences=[])
        canons = [SimpleNamespace(members=[member])]
        store = SimpleNamespace()
        store.work = SimpleNamespace(
            project_plan_rows=lambda project: rows,
            packages=lambda: PACKAGES,
            reference=lambda: {"id": 12, "published_ts": NOW - 3600,
                               "published_by": "auditeur", "body": REFERENCE})
        cfg = SimpleNamespace(project_planning={
            "acme": {"roadmap_project": "acme/snap"}})
        with patch("ameesh.storage.of", return_value=store), \
                patch("ameesh.work_dependencies.links", return_value={}), \
                patch("ameesh.estimates.report", return_value={"lots": []}), \
                patch("ameesh.roadmap_projects.list_definitions", return_value=[]), \
                patch("ameesh.roadmap_projects.get_definition",
                      return_value={"revision": "canon:projects/snap.md@abc"}), \
                patch("ameesh.roadmap_project_lifecycle.read",
                      return_value={"version": 2, "milestones": [
                          {"id": "phase-1", "title": "Phase 1"}],
                          "delivery_milestone": None}):
            data = plan.project_snapshot(
                "db", "acme", {"now": NOW, "hosts": [{"name": "worker", "slots": 1}]},
                canons=canons, cfg=cfg)
            out = plan.forecast(data)
        self.assertEqual(data["members"]["alice"]["capacity"], 50)
        self.assertEqual(data["members"]["alice"]["working_hours"]["monday"],
                         [[540, 1020]])
        self.assertEqual([row["id"] for row in data["packages"]],
                         ["epic-1", "phase-1"])
        self.assertEqual(data["reference"]["schema"], "ameesh-estimate-reference/1")
        self.assertEqual(data["reference_meta"]["id"], 12)
        self.assertEqual(data["roadmap"]["version"], 2)
        self.assertIn("roadmap-host-fallback", {w["code"] for w in out["warnings"]})
        self.assertEqual(out["reference"]["published"], True)
        self.assertEqual([row["id"] for row in out["milestones"]], ["phase-1"])
        self.assertEqual(len(out["proposals"]), 1)


if __name__ == "__main__":
    unittest.main()

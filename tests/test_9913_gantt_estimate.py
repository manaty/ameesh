# SPDX-License-Identifier: AGPL-3.0-only
"""#9913: the Gantt snapshot carries each lot's estimate in force, its p80
and metric, and the latest module estimate."""
import json
import unittest

from ameesh import roadmap_gantt, storage

from . import test_6881_bureau_role_limite as limited_login_tests
from . import test_9654_roadmap_project_links as project_links_tests


class EstimateFoldTest(unittest.TestCase):
    def fold(self, **row):
        return roadmap_gantt._estimate(dict({"id": 1}, **row))

    def test_module_in_force_carries_its_p80_metric_and_delay(self):
        row = self.fold(estimate_minutes=17, estimate_kind="module", module_minutes=17,
                        module_p80_minutes=37, module_metric="effort",
                        module_delay_minutes=8640, module_delay_p80_minutes=8700)
        self.assertEqual(row, {"id": 1, "estimate_minutes": 17, "estimate": {
            "minutes": 17, "kind": "module", "source": None, "p80_minutes": 37,
            "metric": "effort",
            "effort_minutes": 17, "effort_p80_minutes": 37,
            "delay_minutes": 8640, "delay_p80_minutes": 8700,
            "module": {"minutes": 17, "p80_minutes": 37, "metric": "effort",
                       "delay_minutes": 8640, "delay_p80_minutes": 8700,
                       "level": None, "key": None, "samples": None}}})

    def test_human_in_force_has_no_p80_but_keeps_the_module_row(self):
        row = self.fold(estimate_minutes=240, estimate_kind="human", module_minutes=17,
                        module_p80_minutes=37, module_metric="effort",
                        module_delay_minutes=8640, module_delay_p80_minutes=8700)
        self.assertEqual(row["estimate"], {
            "minutes": 240, "kind": "human", "source": None, "p80_minutes": None,
            "metric": None,
            "effort_minutes": None, "effort_p80_minutes": None,
            "delay_minutes": None, "delay_p80_minutes": None,
            "module": {"minutes": 17, "p80_minutes": 37, "metric": "effort",
                       "delay_minutes": 8640, "delay_p80_minutes": 8700,
                       "level": None, "key": None, "samples": None}})

    def test_no_estimate(self):
        row = self.fold(estimate_minutes=None, estimate_kind=None, module_minutes=None,
                        module_p80_minutes=None, module_metric=None,
                        module_delay_minutes=None, module_delay_p80_minutes=None)
        self.assertEqual(row["estimate"], {
            "minutes": None, "kind": None, "source": None, "p80_minutes": None,
            "metric": None,
            "effort_minutes": None, "effort_p80_minutes": None,
            "delay_minutes": None, "delay_p80_minutes": None, "module": None})


def attach(db, project, lots):
    # Historical accepted links, as in test_9736_gantt: both guards are
    # disabled for the fixture only.
    db.execute("ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_insert_guard")
    db.execute("ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_authority_contract")
    try:
        for version, lot in enumerate(lots, 1):
            db.execute("INSERT INTO roadmap_project_link_events "
                       "(project_id,version,request_id,revision,action,relation,lot_id,actor,authority_version) "
                       "VALUES (%s,%s,%s,'main@abc','attach','contribution',%s,'human:alex',NULL)",
                       (project, version, "r%d" % lot, lot))
    finally:
        db.execute("ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_authority_contract")
        db.execute("ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_insert_guard")


class GanttEstimatePostgresTest(project_links_tests.ProjectLinksTest):
    def test_estimates_in_snapshot(self):
        self.db.execute("UPDATE roadmap_projects SET definition = "
                        "'{\"title\":\"A\",\"responsible\":\"human:alex\"}'::jsonb")
        work = storage.of(self.db).work
        module, human, none, cleared = (self.lot(t) for t in ("module", "human", "none", "cleared"))
        work.record_module_estimate(module, minutes=20, p80=30, metric="effort",
                                    delay=4320, delay_p80=5000)
        work.record_module_estimate(module, minutes=25, p80=50, metric="effort",
                                    delay=5000, delay_p80=6000)
        # The module row is older than the human estimate, which stays in force.
        work.record_module_estimate(human, minutes=17, p80=37, metric="effort",
                                    delay=8640, delay_p80=8700)
        work.set_estimate(human, 240, source="triage", actor="human:alex")
        work.set_estimate(cleared, 60, source="tool", actor="some-agent")
        self.assertEqual(work.clear_estimate(cleared, source="tool", actor="some-agent")["status"],
                         "cleared")
        attach(self.db, "acme/routing", [module, human, none, cleared])
        self.db.execute("INSERT INTO work_item_dependencies(work_item_id, blocker_id, created_by) "
                        "VALUES (%s, %s, 'agent')", (human, module))
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, ["acme/routing"])
        lots = {item["id"]: item for item in view["projects"][0]["lots"]}
        self.assertEqual(lots[module]["estimate_minutes"], 25)
        # Rows written without a group (before #10181) read back as null.
        legacy = {"level": None, "key": None, "samples": None}
        self.assertEqual(lots[module]["estimate"], {
            "minutes": 25, "kind": "module", "source": "module", "p80_minutes": 50,
            "metric": "effort",
            "effort_minutes": 25, "effort_p80_minutes": 50,
            "delay_minutes": 5000, "delay_p80_minutes": 6000,
            "module": dict({"minutes": 25, "p80_minutes": 50, "metric": "effort",
                            "delay_minutes": 5000, "delay_p80_minutes": 6000}, **legacy)})
        self.assertEqual(lots[human]["estimate"], {
            "minutes": 240, "kind": "human", "source": "triage", "p80_minutes": None,
            "metric": None,
            "effort_minutes": None, "effort_p80_minutes": None,
            "delay_minutes": None, "delay_p80_minutes": None,
            "module": dict({"minutes": 17, "p80_minutes": 37, "metric": "effort",
                            "delay_minutes": 8640, "delay_p80_minutes": 8700}, **legacy)})
        empty = {"minutes": None, "kind": None, "source": None, "p80_minutes": None,
                 "metric": None,
                 "effort_minutes": None, "effort_p80_minutes": None,
                 "delay_minutes": None, "delay_p80_minutes": None, "module": None}
        self.assertEqual(lots[none]["estimate"], empty)
        self.assertEqual(lots[cleared]["estimate"], empty)
        self.assertEqual([(e["work_item_id"], e["blocker_id"]) for e in view["dependencies"]],
                         [(human, module)])
        json.dumps(view)


    def test_an_explicit_unknown_delay_does_not_reuse_the_old_one(self):
        # #10185/B2: the latest module row decides; an explicit delay=None
        # (new estimate, no corpus delay) is not the previous agent's delay.
        self.db.execute("UPDATE roadmap_projects SET definition = "
                        "'{\"title\":\"A\",\"responsible\":\"human:alex\"}'::jsonb")
        work = storage.of(self.db).work
        lot = self.lot("reassigned")
        work.record_module_estimate(lot, minutes=45, p80=78, metric="effort",
                                    delay=8640, delay_p80=8700)
        work.record_module_estimate(lot, minutes=60, p80=90, metric="effort",
                                    delay=None, delay_p80=None)
        attach(self.db, "acme/routing", [lot])
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, ["acme/routing"])
        item = {item["id"]: item for item in view["projects"][0]["lots"]}[lot]
        self.assertEqual(item["estimate"]["minutes"], 60)
        self.assertIsNone(item["estimate"]["delay_minutes"])
        self.assertIsNone(item["estimate"]["delay_p80_minutes"])
        self.assertIsNone(item["estimate"]["module"]["delay_minutes"])
        json.dumps(view)


    def test_a_previous_version_reassignment_leaves_the_lot_undated(self):
        # #10185: the previous version reassigns the lot and appends a module
        # row without the delay columns; the Gantt must not carry the old
        # assignee's delay over to the new estimate.
        self.db.execute("UPDATE roadmap_projects SET definition = "
                        "'{\"title\":\"A\",\"responsible\":\"human:alex\"}'::jsonb")
        work = storage.of(self.db).work
        lot = self.lot("old-writer-reassigned")
        work.assign(lot, "dev-a", current=None, note="taken", actor="orch")
        work.record_module_estimate(lot, minutes=45, p80=78, metric="effort",
                                    delay=8640, delay_p80=8700)
        work.assign(lot, "dev-b", current="dev-a",
                    note="reassigned (previous version)", actor="orch")
        work.record_module_estimate(lot, minutes=60, p80=90, metric="effort")
        attach(self.db, "acme/routing", [lot])
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, ["acme/routing"])
        item = {item["id"]: item for item in view["projects"][0]["lots"]}[lot]
        self.assertEqual(item["estimate"]["minutes"], 60)
        self.assertIsNone(item["estimate"]["delay_minutes"])
        self.assertIsNone(item["estimate"]["delay_p80_minutes"])
        self.assertIsNone(item["estimate"]["module"]["delay_minutes"])
        json.dumps(view)


class GanttEstimateLimitedLoginTest(limited_login_tests.BureauRoleLimiteTest):
    def test_limited_login_reads_the_estimate_columns(self):
        # The reviewed limited-login contract already grants SELECT on
        # work_item_estimates: no new grant is needed for the Gantt read.
        lot = self.db.query("INSERT INTO work_items(title) VALUES ('gantt') RETURNING id")[0]["id"]
        storage.of(self.db).work.record_module_estimate(
            lot, minutes=17, p80=37, metric="effort", delay=4320, delay_p80=5000)
        result = self.sql("SELECT m.p80_minutes, m.metric, m.delay_minutes,"
                          " m.delay_p80_minutes FROM work_items w "
                          "LEFT JOIN LATERAL (SELECT e.p80_minutes, e.metric,"
                          " e.delay_minutes, e.delay_p80_minutes"
                          " FROM work_item_estimates e "
                          "WHERE e.work_item_id = w.id AND e.kind = 'module' "
                          "ORDER BY e.at DESC, e.id DESC LIMIT 1) m ON true WHERE w.id = %d" % lot)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "37|effort|4320|5000")


def load_tests(loader, tests, pattern):
    names = ["EstimateFoldTest", "GanttEstimatePostgresTest.test_estimates_in_snapshot",
             "GanttEstimatePostgresTest.test_an_explicit_unknown_delay_does_not_reuse_the_old_one",
             "GanttEstimatePostgresTest.test_a_previous_version_reassignment_leaves_the_lot_undated",
             "GanttEstimateLimitedLoginTest.test_limited_login_reads_the_estimate_columns"]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

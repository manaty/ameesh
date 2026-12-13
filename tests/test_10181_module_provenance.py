# SPDX-License-Identifier: AGPL-3.0-only
"""#10181 (manaty/ameesh#7323 §1a, §1b, §3): the module's estimate keeps the
fallback group that computed it (level, key, samples), and the Gantt exposes
it beside the lot's `estimate_source`."""
from __future__ import annotations

import pathlib
import unittest
from unittest import mock

from ameesh import roadmap_gantt, storage, work, work_estimate

from . import test_9775_auto_estimate as auto_tests
from . import test_9913_gantt_estimate as gantt_tests
from . import test_9654_roadmap_project_links as project_links_tests

MIGRATION = (pathlib.Path(work_estimate.__file__).parent / "migrations"
             / "0662_work_item_estimates_module_group.sql")

# The N-1 write, verbatim from `_estimate_row` and `record_module_estimate`
# before #10181 (main 1ba59648c, with the #10185 delay): it names none of
# the three new columns.
N1_MODULE_ROW = (
    "INSERT INTO work_item_estimates (work_item_id, minutes, source,"
    " estimated_by, kind, p80_minutes, metric, delay_minutes,"
    " delay_p80_minutes)"
    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)")
N1_IN_FORCE = (
    "UPDATE work_items SET estimate_minutes = %s,"
    "       estimate_source = 'module', estimate_by = 'module',"
    "       estimate_at = now() WHERE id = %s")


def n1_module_estimate(db, item_id, minutes, p80, metric, delay=None, delay_p80=None):
    """Replays an N-1 module write against the new schema."""
    db.execute(N1_MODULE_ROW, (int(item_id), int(minutes), "module", "module",
                               "module", int(p80), metric, delay, delay_p80))
    db.execute(N1_IN_FORCE, (int(minutes), int(item_id)))


class GroupKeyTest(unittest.TestCase):
    def test_key_follows_the_level_order(self):
        self.assertEqual(work_estimate.group_key(
            "project,type", {"type": "bug", "project": "acme"}), "project=acme,type=bug")
        self.assertEqual(work_estimate.group_key("type", {"type": "bug"}), "type=bug")
        self.assertIsNone(work_estimate.group_key(None, None))

    def test_automatic_returns_level_and_key(self):
        engine = mock.Mock()
        engine.estimate.return_value = {"effort": {
            "p50": 45, "p80": 90, "samples": 54, "level": "type",
            "group": {"type": "evolution"}}}
        with (mock.patch.object(work_estimate, "observations", return_value=[]),
              mock.patch.object(work_estimate.engine, "build", return_value=engine)):
            result = work_estimate.automatic(object(), project="acme", type="evolution")
        self.assertEqual(result, {"minutes": 45, "p80_minutes": 90, "metric": "effort",
                                  "delay_minutes": None, "delay_p80_minutes": None,
                                  "samples": 54, "group": {"type": "evolution"},
                                  "level": "type", "key": "type=evolution"})


class ModuleRowTest(auto_tests.AutoEstimateTest):
    """The 9775 corpus: five delivered `ameesh/evolution/s` lots of dev-a."""

    def test_creation_stores_the_selected_group(self):
        item = self._new()
        row = storage.of(self.db).work.estimates(item["id"])[0]
        self.assertEqual((row["kind"], row["level"], row["group_key"], row["samples"]),
                         ("module", "project,type,size",
                          "project=ameesh,type=evolution,size=s", 5))

    def test_human_in_force_keeps_the_module_group_beside_it(self):
        item = self._new(estimate="3h", estimate_source="design")
        human, module = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual((human["level"], human["group_key"], human["samples"]),
                         (None, None, None))
        self.assertEqual((module["level"], module["samples"]), ("project,type,size", 5))

    def test_widest_fallback_is_told_apart(self):
        item = self._new(title="other project", app="elsewhere")
        row = storage.of(self.db).work.estimates(item["id"])[0]
        self.assertEqual((row["level"], row["group_key"], row["samples"]),
                         ("type", "type=evolution", 5))

    def test_assignment_stores_the_group_of_the_real_assignee(self):
        item = self._new(title="assigned lot")
        out = work.assign(self.db, item["id"], "dev-a", actor="orch", cfg=self.cfg)
        self.assertEqual(out["module_estimate"]["level"], "project,type,size,profile")
        row = storage.of(self.db).work.estimates(item["id"])[-1]
        self.assertEqual(row["level"], "project,type,size,profile")
        self.assertEqual(row["group_key"], out["module_estimate"]["key"])
        self.assertTrue(row["group_key"].startswith("project=ameesh,type=evolution,size=s,profile="))
        self.assertEqual(row["samples"], 5)


class GanttProvenanceTest(project_links_tests.ProjectLinksTest):
    def test_gantt_exposes_level_samples_and_source(self):
        self.db.execute("UPDATE roadmap_projects SET definition = "
                        "'{\"title\":\"A\",\"responsible\":\"human:alex\"}'::jsonb")
        st = storage.of(self.db).work
        module, board, legacy = (self.lot(t) for t in ("module", "board", "legacy"))
        st.record_module_estimate(module, minutes=45, p80=90, metric="effort",
                                  level="type", group_key="type=evolution", samples=54)
        st.record_module_estimate(board, minutes=20, p80=40, metric="effort",
                                  level="project,type", group_key="project=acme,type=bug",
                                  samples=7)
        st.set_estimate(board, 480, source="github-board", actor="human:alex")
        # a module row written by N-1 code, which knows none of the new columns
        n1_module_estimate(self.db, legacy, 30, 60, "effort", 600, 900)
        gantt_tests.attach(self.db, "acme/routing", [module, board, legacy])
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, ["acme/routing"])
        lots = {item["id"]: item for item in view["projects"][0]["lots"]}
        self.assertEqual(lots[module]["estimate"], {
            "minutes": 45, "kind": "module", "source": "module", "p80_minutes": 90,
            "metric": "effort", "effort_minutes": 45, "effort_p80_minutes": 90,
            "delay_minutes": None, "delay_p80_minutes": None,
            "module": {"minutes": 45, "p80_minutes": 90, "metric": "effort",
                       "delay_minutes": None, "delay_p80_minutes": None,
                       "level": "type", "key": "type=evolution", "samples": 54}})
        self.assertEqual(lots[board]["estimate"]["source"], "github-board")
        self.assertEqual(lots[board]["estimate"]["kind"], "human")
        self.assertEqual(lots[board]["estimate"]["module"]["level"], "project,type")
        self.assertEqual(lots[board]["estimate"]["module"]["samples"], 7)
        self.assertEqual(lots[legacy]["estimate"]["module"],
                         {"minutes": 30, "p80_minutes": 60, "metric": "effort",
                          "delay_minutes": 600, "delay_p80_minutes": 900,
                          "level": None, "key": None, "samples": None})

    def test_n1_write_reads_back_with_null_group(self):
        lot = self.lot("n-1 writer")
        n1_module_estimate(self.db, lot, 30, 60, "effort")
        row = storage.of(self.db).work.estimates(lot)[0]
        self.assertEqual((row["kind"], row["minutes"], row["p80_minutes"], row["metric"]),
                         ("module", 30, 60, "effort"))
        self.assertEqual((row["level"], row["group_key"], row["samples"]),
                         (None, None, None))

    def test_migration_replays(self):
        sql = MIGRATION.read_text()
        self.db.execute(sql)
        self.db.execute(sql)
        lot = self.lot("replayed")
        storage.of(self.db).work.record_module_estimate(
            lot, minutes=10, p80=20, metric="effort", level="type",
            group_key="type=bug", samples=3)
        self.assertEqual(storage.of(self.db).work.estimates(lot)[0]["samples"], 3)


def load_tests(loader, tests, pattern):
    names = ["GroupKeyTest", "GanttProvenanceTest.test_gantt_exposes_level_samples_and_source",
             "GanttProvenanceTest.test_n1_write_reads_back_with_null_group",
             "GanttProvenanceTest.test_migration_replays"]
    names += ["ModuleRowTest.%s" % name for name in sorted(vars(ModuleRowTest))
              if name.startswith("test_")]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

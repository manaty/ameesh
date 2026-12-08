# SPDX-License-Identifier: AGPL-3.0-only
"""#10057: `work plan --project` repeated reads several projects in one
invocation; each read project carries the single-project payload, an unknown
or unreadable project is an error entry, never an empty plan."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from unittest.mock import patch

from ameesh import capacity_replan, plan_cli, project_plan, storage, work

from . import test_3447_prise_externe as prise_externe
from .test_l119_backlog import _Base

PROJECTS = ["proj-%02d" % n for n in range(12)]


class PlanMultiProjectsTest(_Base):
    external_agent = prise_externe.PriseExterneTest.external_agent
    reserve = prise_externe.PriseExterneTest.reserve

    def setUp(self):
        super().setUp()
        self.parser = argparse.ArgumentParser()
        plan_cli.add_parsers(self.parser.add_subparsers(dest="work_command"), lambda: None)
        self.add_projects(PROJECTS[:3])
        # A known project without an open lot: its plan is empty, not an error.
        empty = work.add(self.db, title="closed", app="vide", actor="human:proprio", cfg=self.cfg)
        work.close(self.db, empty["id"], abandoned=True, actor="t", note="fixture")
        storage.of(self.db).events.record(
            capacity_replan.EVENT, PROJECTS[3], PROJECTS[3],
            {"fingerprint": "f", "forecast": {"end": "2026-12-20", "lots": []},
             "publication": {}})

    def add_projects(self, projects):
        for project in projects:
            work.add(self.db, title="evolution %s" % project, app=project,
                     actor="human:proprio", cfg=self.cfg)

    def run_plan(self, *argv):
        args = self.parser.parse_args(["plan", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = plan_cli.run(self.db, args, cfg=self.cfg)
        return code, out.getvalue()

    def single(self, project, *extra):
        code, text = self.run_plan("--project", project, "--json", *extra)
        self.assertEqual(code, 0)
        return json.loads(text)

    def many(self, projects, *extra):
        argv = [a for p in projects for a in ("--project", p)]
        code, text = self.run_plan(*argv, "--json", *extra)
        return code, json.loads(text)

    def test_twelve_projects_match_twelve_single_reads(self):
        self.add_projects(PROJECTS[3:])
        code, out = self.many(PROJECTS)
        self.assertEqual(code, 0)
        self.assertEqual(out["schema"], plan_cli.PLANS_SCHEMA)
        self.assertEqual(out["failed"], [])
        self.assertEqual([e["project"] for e in out["projects"]], PROJECTS)
        for entry in out["projects"]:
            self.assertTrue(entry["ok"])
            self.assertEqual(entry["plan"], self.single(entry["project"]))
            self.assertEqual(entry["plan"]["schema"], project_plan.SCHEMA)
        self.assertEqual(out["projects"][3]["plan"]["capacity_forecast"]["end"], "2026-12-20")

    def test_unknown_project_is_an_error_not_an_empty_plan(self):
        code, out = self.many(["vide", "inconnu", PROJECTS[0]])
        self.assertEqual(code, 1)
        empty, unknown, served = out["projects"]
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["plan"]["lots"], [])
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"]["code"], "unknown-project")
        self.assertNotIn("plan", unknown)
        self.assertEqual(served["plan"], self.single(PROJECTS[0]))
        self.assertEqual(out["failed"], ["inconnu"])

    def test_read_failure_isolated_among_successes(self):
        real = project_plan.report

        def report(db, project, **kw):
            if project == PROJECTS[1]:
                raise RuntimeError("connection reset")
            return real(db, project, **kw)

        with patch.object(project_plan, "report", side_effect=report):
            code, out = self.many(PROJECTS[:3])
        self.assertEqual(code, 1)
        self.assertEqual([e["ok"] for e in out["projects"]], [True, False, True])
        self.assertEqual(out["projects"][1]["error"]["code"], "read-error")
        self.assertIn("connection reset", out["projects"][1]["error"]["message"])

    def test_executor_reaches_every_project(self):
        self.external_agent()
        lot = self.reserve()
        code, out = self.many(["nexlink", PROJECTS[0]], "--executor", "bureau")
        self.assertEqual(code, 0)
        self.assertEqual(out["executor"], "bureau")
        self.assertIn(lot["id"], out["projects"][0]["plan"]["ready"])
        self.assertEqual(out["projects"][0]["plan"],
                         self.single("nexlink", "--executor", "bureau"))
        self.assertNotIn(lot["id"], self.single("nexlink")["ready"])

    def test_bound_refused_before_reading_and_duplicates_kept_once(self):
        too_many = ["p%d" % n for n in range(plan_cli.MAX_PLAN_PROJECTS + 1)]
        with patch.object(project_plan, "report") as report, \
                self.assertRaisesRegex(work.WorkError, "at most %d" % plan_cli.MAX_PLAN_PROJECTS):
            self.many(too_many)
        report.assert_not_called()
        # A repeated name is read once, at its first position.
        code, out = self.many([PROJECTS[0], PROJECTS[1], PROJECTS[0]])
        self.assertEqual(code, 0)
        self.assertEqual([e["project"] for e in out["projects"]], PROJECTS[:2])

    def test_single_project_output_and_code_unchanged(self):
        code, text = self.run_plan("--project", "inconnu", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["lots"], [])
        code, text = self.run_plan("--project", PROJECTS[0])
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("%s: evolutions\n" % PROJECTS[0]))

    def test_text_form_lists_errors(self):
        code, text = self.run_plan("--project", PROJECTS[0], "--project", "inconnu")
        self.assertEqual(code, 1)
        self.assertIn("%s: evolutions" % PROJECTS[0], text)
        self.assertIn("inconnu: error unknown-project", text)

    def test_capacity_plan_takes_one_project(self):
        with self.assertRaisesRegex(work.WorkError, "single --project"):
            self.run_plan("--capacity-plan", "x.json", "--project", "a", "--project", "b")

    def test_public_cli_one_process(self):
        proc = self.mesh("work", "plan", "--project", PROJECTS[0], "--project", "inconnu",
                         "--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["failed"], ["inconnu"])
        self.assertEqual(out["projects"][0]["plan"]["schema"], project_plan.SCHEMA)

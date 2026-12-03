# SPDX-License-Identifier: AGPL-3.0-only
"""Gantt projection retains paths and cross-project dependency direction."""
import unittest
from unittest.mock import patch

from ameesh import roadmap_gantt


class GanttTest(unittest.TestCase):
    def test_project_and_cross_project_edges(self):
        definition = {"id": "c/a", "title": "A", "responsible": "human:a", "revision": "r"}
        membership = [{"project_id": "c/a", "lot_id": 1},
                      {"project_id": "c/b", "lot_id": 2}]
        state = {"state": "engaged", "milestones": [{"id": "s", "kind": "start"}],
                 "delivery_milestone": None}
        item = {"id": 1, "title": "one", "state": "build", "paths": [{"relation": "contribution"}]}
        work = {"link_version": 3, "lots": [item], "prerequisites": []}

        class DB:
            def query(self, sql, params):
                if "FROM work_items" in sql:
                    return [{"id": 1, "issue_ref": "o/r#1", "planned_start": None,
                             "planned_end": None, "estimate_minutes": 60,
                             "started_at": None, "closed_at": None}]
                return [{"work_item_id": 1, "blocker_id": 2}]

        with patch.object(roadmap_gantt.projects, "list_definitions", return_value=[definition]), \
             patch.object(roadmap_gantt.link_store, "work_rows", return_value=membership), \
             patch.object(roadmap_gantt.lifecycle, "read", return_value=state), \
             patch.object(roadmap_gantt.links, "project_work", return_value=work):
            result = roadmap_gantt.read(DB(), ["c/a"])
        self.assertEqual(result["schema"], "ameesh-portfolio-gantt/1")
        self.assertEqual(result["projects"][0]["lots"][0]["issue_ref"], "o/r#1")
        self.assertEqual(result["projects"][0]["milestones"][0]["kind"], "start")
        self.assertEqual(result["dependencies"], [{"work_item_id": 1, "blocker_id": 2,
                          "project_ids": ["c/a"], "blocker_project_ids": ["c/b"]}])

from . import test_9654_roadmap_project_links as project_links_tests
from ameesh import roadmap_project_links as links


class GanttPostgresTest(project_links_tests.ProjectLinksTest):
    def test_snapshot_with_cross_project_edge(self):
        self.db.execute("UPDATE roadmap_projects SET definition = "
                        "'{\"title\":\"A\",\"responsible\":\"human:alex\"}'::jsonb")
        first = self.lot("One")
        second = self.lot("Two")
        self.change("lot", first, 0, "first")
        self.change("lot", second, 0, "second", project_id="acme/inspection")
        self.db.execute("INSERT INTO work_item_dependencies(work_item_id, blocker_id, created_by) "
                        "VALUES (%s, %s, 'agent')", (first, second))
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, ["acme/routing"])
        self.assertEqual(view["projects"][0]["lots"][0]["id"], first)
        self.assertEqual(view["dependencies"][0]["blocker_id"], second)
        self.assertEqual(view["dependencies"][0]["blocker_project_ids"], ["acme/inspection"])

from . import test_9657_roadmap_project_lifecycle as lifecycle_tests
from ameesh import roadmap_project_lifecycle as lifecycle


class DelegatedDatePostgresTest(lifecycle_tests.ProjectLifecycleTest):
    def test_delegate_only_accepts_or_revises_date(self):
        self.db.execute("UPDATE roadmap_projects SET definition = definition || "
                        "'{\"delegates\":{\"dates\":[\"human:cto\"]}}'::jsonb WHERE id=%s",
                        (self.project,))
        self.apply("milestone", {"id": "start", "title": "Start", "kind": "start"})
        date = {"precision": "day", "value": "2027-01-02"}
        event = self.apply("accept-target", {"milestone": "start", "date": date}, actor="human:cto")
        self.assertEqual(event["actor"], "human:cto")
        self.assertEqual(event["authority"], "date-delegate")
        self.assertEqual(self.view()["milestones"][0]["initial_target"], date)
        revised = {"precision": "day", "value": "2027-01-03"}
        event = self.apply("revise-forecast", {"milestone": "start", "date": revised},
                           actor="human:cto", reason="Updated estimate")
        self.assertEqual(event["actor"], "human:cto")
        self.assertEqual(self.view()["milestones"][0]["forecast"], revised)
        with self.assertRaises(lifecycle.LifecycleError):
            self.apply("engage", actor="human:cto")

class DelegationCanonTest(unittest.TestCase):
    def test_delegates_are_resolved_and_invalid_principals_refused(self):
        from collections import Counter
        from types import SimpleNamespace
        from ameesh import roadmap_projects
        class Canon:
            id = "acme"
            def resolve_human(self, name):
                return name if name in {"human:jo", "human:cto"} else None
            def agent(self, name):
                return SimpleNamespace(title="ima") if name == "ima" else None
        data = {"id": "a", "title": "A", "outcome": "done", "acceptance_criterion": "done",
                "beneficiaries": ["team"], "responsible": "human:jo",
                "delegates": {"links": ["human:cto", "agent:ima"], "dates": ["human:cto"]}}
        result = roadmap_projects._definition(Canon(), SimpleNamespace(data=data), Counter({"a": 1}))
        self.assertEqual(result["delegates"], data["delegates"])
        data["delegates"] = {"links": ["agent:unknown"]}
        with self.assertRaises(ValueError):
            roadmap_projects._definition(Canon(), SimpleNamespace(data=data), Counter({"a": 1}))
        data["delegates"] = {"dates": ["human:cto", "human:cto"]}
        with self.assertRaises(ValueError):
            roadmap_projects._definition(Canon(), SimpleNamespace(data=data), Counter({"a": 1}))

class LinkAuthorityPostgresTest(project_links_tests.ProjectLinksTest):
    def test_agent_proposes_human_verifies_and_unauthorized_is_denied(self):
        lot = self.lot("One")
        with self.assertRaises(links.LinkError):
            self.change("lot", lot, 0, "bad", actor="human:outsider")
        proposed = self.change("lot", lot, 0, "propose", actor="p9654-alpha")
        self.assertEqual(proposed["verification"], "proposed")
        self.assertEqual(links.project_work(self.db, "acme/routing")["lots"][0]["paths"][0]["verification"], "proposed")
        with self.assertRaises(links.LinkError):
            self.change("lot", lot, 1, "agent-verify", actor="p9654-alpha", action="verify")
        verified = self.change("lot", lot, 1, "verify", action="verify")
        self.assertEqual(verified["verification"], "verified")
        self.assertEqual(links.project_work(self.db, "acme/routing")["lots"][0]["paths"][0]["verification"], "verified")

from . import test_6881_bureau_role_limite as limited_login_tests


class LimitedLinkPostgresTest(limited_login_tests.BureauRoleLimiteTest):
    def test_bound_limited_agent_cannot_forge_human_or_verify(self):
        from ameesh import db as db_mod
        role = db_mod.quote_ident(self.login)
        self.db.execute("INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
                        "VALUES ('acme/test', 'acme', 'test', 'r', "
                        "'{\"responsible\":\"human:jo\",\"delegates\":{\"links\":[\"agent:bureau\"]}}', true)")
        lot = self.db.query("INSERT INTO work_items(title) VALUES ('gantt') RETURNING id")[0]["id"]
        self.db.execute(f"GRANT EXECUTE ON FUNCTION ameesh_roadmap_link_agent_authorized(text,text,text) TO {role}")
        self.db.execute(f"GRANT SELECT, INSERT ON roadmap_project_link_events TO {role}")
        self.db.execute(f"GRANT SELECT, UPDATE (id) ON roadmap_projects TO {role}")
        template = ("INSERT INTO roadmap_project_link_events "
                    "(project_id,version,request_id,revision,action,relation,lot_id,actor,verification) "
                    "VALUES ('acme/test',{version},'{request}','r','{action}','contribution'," + str(lot) + ",'{actor}','verified')")
        self.refused("SELECT ameesh_roadmap_link_agent_authorized('pg_catalog','acme/test','bureau')",
                     "invalid project link schema")
        self.refused(template.format(version=1, request="unbound", action="attach", actor="bureau"))
        self.bind("gantt-session")
        self.refused(template.format(version=1, request="forgery", action="attach", actor="human:jo"))
        self.refused(template.format(version=1, request="other", action="attach", actor="other"))
        result = self.sql(template.format(version=1, request="proposal", action="attach", actor="bureau"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.db.query("SELECT verification FROM roadmap_project_link_events "
                                      "WHERE request_id='proposal'")[0]["verification"], "proposed")
        self.refused(template.format(version=2, request="verify", action="verify", actor="bureau"))
        self.refused(template.format(version=2, request="verify-human", action="verify", actor="human:jo"))


def load_tests(loader, tests, pattern):
    # The PostgreSQL cases reuse established fixtures; do not replay all of
    # their inherited suites when unittest discovers this module.
    names = ["GanttTest", "DelegationCanonTest",
             "GanttPostgresTest.test_snapshot_with_cross_project_edge",
             "DelegatedDatePostgresTest.test_delegate_only_accepts_or_revises_date",
             "LinkAuthorityPostgresTest.test_agent_proposes_human_verifies_and_unauthorized_is_denied",
             "LimitedLinkPostgresTest.test_bound_limited_agent_cannot_forge_human_or_verify"]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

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
        # Historical accepted links existed before the new insert guard and
        # before the 0634 contract trigger: both are disabled for the fixture.
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_insert_guard")
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_authority_contract")
        try:
            self.db.execute("INSERT INTO roadmap_project_link_events "
                            "(project_id,version,request_id,revision,action,relation,lot_id,actor,authority_version) "
                            "VALUES ('acme/routing',1,'first','main@abc','attach','contribution',%s,'human:alex',NULL), "
                            "('acme/inspection',1,'second','main@abc','attach','contribution',%s,'human:alex',NULL)",
                            (first, second))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_authority_contract")
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_insert_guard")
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
        with self.assertRaisesRegex(lifecycle.LifecycleError, "signed owner decision"):
            self.apply("accept-target", {"milestone": "start", "date": date}, actor="human:cto")
        self.assertIsNone(self.view()["milestones"][0]["initial_target"])
        from ameesh import db as database
        from ameesh.storage.postgres import roadmap_project_lifecycle as store
        with self.assertRaisesRegex(database.DbError, "signed owner decision"):
            store.append(self.db, self.project, 2, "forged-date",
                         {"operation": "accept-target", "actor": "human:cto", "revision": self.rev,
                          "data": {"milestone": "start", "date": date}, "source": self.source,
                          "expected_version": 1}, {}, {})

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
                return SimpleNamespace(title="contoso") if name == "contoso" else None
        data = {"id": "a", "title": "A", "outcome": "done", "acceptance_criterion": "done",
                "beneficiaries": ["team"], "responsible": "human:jo",
                "delegates": {"links": ["human:cto", "agent:contoso"], "dates": ["human:cto"]}}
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
        with self.assertRaisesRegex(links.LinkError, "L41"):
            self.change("lot", lot, 0, "propose", actor="p9654-alpha")
        receipt = self.change("lot", lot, 0, "human", actor="human:alex")
        self.assertEqual(receipt["verification"], "verified")
        with self.assertRaisesRegex(links.LinkError, "cannot detach a verified link"):
            self.change("lot", lot, 1, "agent-detach", actor="p9654-alpha", action="detach", binding_id=1)
        self.assertEqual(links.project_work(self.db, "acme/routing")["lots"][0]["id"], lot)
        with self.assertRaisesRegex(links.LinkError, "signed"):
            self.change("lot", lot, 1, "verify", actor="human:alex", action="verify")

    def test_previous_writer_is_refused_and_historical_rows_stay_visible(self):
        from ameesh import db as database
        lot = self.lot("N-1")
        # A row recorded before the contraction keeps its null marker: no
        # historical row is rewritten, and readers still see it. The fixture
        # disables both the insert guard and the 0634 contract trigger.
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_insert_guard")
        self.db.execute("ALTER TABLE roadmap_project_link_events "
                        "DISABLE TRIGGER roadmap_project_link_authority_contract")
        try:
            self.db.execute("INSERT INTO roadmap_project_link_events "
                            "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                            " authority_version) VALUES "
                            "('acme/routing',1,'previous','main@abc','attach','contribution',%s,"
                            "'legacy-agent',NULL)", (lot,))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_authority_contract")
            self.db.execute("ALTER TABLE roadmap_project_link_events "
                            "ENABLE TRIGGER roadmap_project_link_insert_guard")
        self.assertEqual(self.db.query("SELECT authority_version FROM roadmap_project_link_events WHERE request_id='previous'")[0]["authority_version"], None)
        view = links.project_work(self.db, "acme/routing")
        self.assertEqual(view["lots"][0]["id"], lot)
        self.assertEqual(view["lots"][0]["paths"][0]["verification"], "verified")
        # The previous writer itself is no longer accepted, even by the storage owner.
        with self.assertRaisesRegex(database.DbError, "authority version is required"):
            self.previous_insert("roadmap_project_link_events", {
                "project_id": "acme/routing", "version": 2, "request_id": "previous-2",
                "revision": "main@abc", "action": "detach", "relation": "contribution",
                "lot_id": lot, "actor": "legacy-agent"},
                added=("verification", "binding_id", "authority_version"))
        self.assertEqual(len(links.link_history(self.db, "acme/routing")), 1)

from . import test_6881_bureau_role_limite as limited_login_tests


class LimitedLinkPostgresTest(limited_login_tests.BureauRoleLimiteTest):
    def test_bound_limited_agent_cannot_forge_human_or_verify(self):
        self.db.execute("INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
                        "VALUES ('acme/test', 'acme', 'test', 'r', "
                        "'{\"responsible\":\"human:jo\",\"delegates\":{\"links\":[\"agent:bureau\"]}}', true)")
        lot = self.db.query("INSERT INTO work_items(title) VALUES ('gantt') RETURNING id")[0]["id"]
        # #9768: the limited-login contract itself carries the project and link
        # reads and the append; no SECURITY DEFINER helper is executable.
        self.assertEqual(self.db.query(
            "SELECT p.oid::regprocedure::text AS fn FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = %s AND p.prosecdef"
            "   AND has_function_privilege(%s, p.oid, 'EXECUTE')",
            (self.schema, self.login)), [])
        self.refused("UPDATE roadmap_projects SET id='acme/changed' WHERE id='acme/test'")
        template = ("INSERT INTO roadmap_project_link_events "
                    "(project_id,version,request_id,revision,action,relation,lot_id,actor,verification,binding_id,authority_version) "
                    "VALUES ('acme/test',{version},'{request}','r','{action}','contribution',{lot},'{actor}','verified',{binding},1)")
        legacy_template = template.replace(",authority_version)", ")").replace(",{binding},1)", ",{binding})")
        self.refused(legacy_template.format(version=1, request="unbound-legacy", action="attach", actor="bureau", binding=999999, lot=lot))
        self.refused(template.format(version=1, request="unbound", action="attach", actor="bureau", binding=999999, lot=lot))
        with self.assertRaisesRegex(Exception, "authorized bound agent"):
            self.db.execute(template.format(version=1, request="owner-unbound", action="attach", actor="bureau", binding=999999, lot=lot))
        self.bind("gantt-session")
        binding = self.db.query("SELECT id FROM session_bindings WHERE session_id='gantt-session'")[0]["id"]
        self.db.execute("INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
                        "SELECT 'acme/verified', canon, 'verified', revision, definition, active "
                        "FROM roadmap_projects WHERE id='acme/test'")
        verified_lot = self.db.query("INSERT INTO work_items(title) VALUES ('verified') RETURNING id")[0]["id"]
        self.db.execute("INSERT INTO roadmap_project_link_events "
                        "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
                        "authority_version) "
                        "VALUES ('acme/verified',1,'human','r','attach','contribution',%s,'human:jo',1)",
                        (verified_lot,))
        detach_verified = template.replace('acme/test', 'acme/verified').format(
            version=2, request="detach-verified", action="detach", actor="bureau", binding=binding, lot=verified_lot)
        self.refused(detach_verified, "cannot detach a verified link")
        self.refused(legacy_template.replace("acme/test", "acme/verified").format(
            version=2, request="detach-verified-legacy", action="detach", actor="bureau", binding=binding, lot=verified_lot))
        self.refused(legacy_template.format(version=1, request="forgery-legacy", action="attach", actor="human:jo", binding=binding, lot=lot))
        self.assertEqual([item["id"] for item in links.project_work(self.db, "acme/verified")["lots"]], [verified_lot])
        self.refused(template.format(version=1, request="forgery", action="attach", actor="human:jo", binding=binding, lot=lot))
        self.refused(template.format(version=1, request="other", action="attach", actor="other", binding=binding, lot=lot))
        result = self.sql(template.format(version=1, request="proposal", action="attach", actor="bureau", binding=binding, lot=lot))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.db.query("SELECT verification FROM roadmap_project_link_events "
                                      "WHERE request_id='proposal'")[0]["verification"], "proposed")
        self.refused(template.format(version=2, request="verify", action="verify", actor="bureau", binding=binding, lot=lot))
        self.refused(template.format(version=2, request="verify-human", action="verify", actor="human:jo", binding=binding, lot=lot))
        # A synchronized project card may still contain the former agent name.
        self.db.execute("UPDATE agent_registry SET aliases=ARRAY['bureau-before-rename'] WHERE name='bureau'")
        self.db.execute("UPDATE roadmap_projects SET definition=jsonb_set(definition, "
                        "'{delegates,links}', '[\"agent:bureau-before-rename\"]'::jsonb) "
                        "WHERE id='acme/test'")
        result = self.sql(template.format(version=2, request="after-rename", action="detach", actor="bureau", binding=binding, lot=lot))
        self.assertEqual(result.returncode, 0, result.stderr)


def load_tests(loader, tests, pattern):
    # The PostgreSQL cases reuse established fixtures; do not replay all of
    # their inherited suites when unittest discovers this module.
    names = ["GanttTest", "DelegationCanonTest",
             "GanttPostgresTest.test_snapshot_with_cross_project_edge",
             "DelegatedDatePostgresTest.test_delegate_only_accepts_or_revises_date",
             "LinkAuthorityPostgresTest.test_agent_proposes_human_verifies_and_unauthorized_is_denied",
             "LinkAuthorityPostgresTest.test_previous_writer_is_refused_and_historical_rows_stay_visible",
             "LimitedLinkPostgresTest.test_bound_limited_agent_cannot_forge_human_or_verify"]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

# SPDX-License-Identifier: AGPL-3.0-only
"""#9768: limited-login link proposals without an executable SECURITY DEFINER.

The bureau login is the shipped limited login: it is enrolled in
`limited_logins`, bound to an L41 session, and its reviewed contract is
replayed and audited by `role-bureau.sql`. The same contract carries the
project and link reads and the append, so the insert guard runs with the
invoker's rights and reads only tables the login may read.
"""
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import json
import os
import uuid
from threading import Barrier

from ameesh import db as database
from ameesh import roadmap_project_links as links
from . import test_6881_bureau_role_limite as limited_login_tests


PROJECT = "acme/links"


class LinkBoundaryPostgresTest(limited_login_tests.BureauRoleLimiteTest):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE roadmap_projects CASCADE")
        self.db.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)"
            " VALUES (%s, 'acme', 'links', 'r',"
            " '{\"responsible\":\"human:jo\",\"delegates\":{\"links\":[\"agent:bureau\"]}}'::jsonb, true)",
            (PROJECT,))
        self.lot_id = self.db.query(
            "INSERT INTO work_items (title) VALUES ('boundary') RETURNING id")[0]["id"]
        self.bind("boundary-session")
        self.binding = self.db.query(
            "SELECT id FROM session_bindings WHERE session_id='boundary-session'")[0]["id"]

    # -- helpers -----------------------------------------------------------

    def insert(self, *, project=PROJECT, version=1, request="request", revision="r",
               action="attach", lot=None, actor="bureau", verification="verified",
               binding=None, authority=1):
        return (
            "INSERT INTO roadmap_project_link_events "
            "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
            " verification,binding_id,authority_version) VALUES "
            "('%s',%d,'%s','%s','%s','contribution',%d,'%s','%s',%s,%s)"
            % (project, version, request, revision, action, lot or self.lot_id, actor,
               verification, "NULL" if binding is None else binding,
               "NULL" if authority is None else authority))

    def decision(self, lot=None, *, request="proposal", operation="attach",
                 version=0, revision="r"):
        return {
            "schema": "ameesh-project-decision/1",
            "decision_id": request,
            "revision": revision,
            "expected_version": version,
            "operation": operation,
            "data": {"relation": "contribution", "target_kind": "lot",
                     "target_id": lot or self.lot_id},
        }

    def apply(self, doc, *args):
        path = os.path.join(self.tmp, "decision-%s-%s.json"
                            % (doc["decision_id"], uuid.uuid4().hex[:6]))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        return self.as_bureau("portfolio", "apply", PROJECT, path, *args)

    # -- allowed paths -----------------------------------------------------

    def test_limited_login_proposes_through_the_cli(self):
        result = self.apply(self.decision())
        self.assertEqual(result.returncode, 0, result.stderr)
        event = json.loads(result.stdout)["event"]
        self.assertEqual(event["verification"], "proposed")
        self.assertEqual(event["actor"], "bureau")
        row = self.db.query("SELECT verification, binding_id FROM roadmap_project_link_events"
                            " WHERE request_id='proposal'")[0]
        self.assertEqual(row["verification"], "proposed")
        self.assertEqual(row["binding_id"], self.binding)

    def test_replayed_proposal_returns_the_same_receipt(self):
        first = self.apply(self.decision())
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.apply(self.decision())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["event"],
                         json.loads(first.stdout)["event"])
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM roadmap_project_link_events")[0]["n"], 1)

    def test_withdrawn_project_refuses_new_and_replayed_requests(self):
        first = self.apply(self.decision())
        self.assertEqual(first.returncode, 0, first.stderr)
        self.db.execute("UPDATE roadmap_projects SET active=false WHERE id=%s", (PROJECT,))
        new = self.apply(self.decision(request="after-withdrawal", version=1))
        self.assertNotEqual(new.returncode, 0)
        self.assertIn("project unavailable", new.stderr)
        replay = self.apply(self.decision())
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("project unavailable", replay.stderr)

    def test_agent_can_detach_its_own_unverified_proposal(self):
        first = self.apply(self.decision())
        self.assertEqual(first.returncode, 0, first.stderr)
        result = self.apply(self.decision(request="detach", operation="detach", version=1))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["event"]["action"], "detach")
        self.assertEqual(links.project_work(self.db, PROJECT)["links"], [])

    # -- refusals ----------------------------------------------------------

    def test_forged_rows_are_refused(self):
        self.refused(self.insert(request="unbound", binding=999999),
                     "authorized bound agent")
        self.refused(self.insert(request="human", actor="human:jo", binding=self.binding),
                     "trusted storage owner")
        self.refused(self.insert(request="verify", version=1, action="verify",
                                 actor="bureau", binding=self.binding),
                     "verification is applied by the storage owner")
        self.refused(self.insert(request="stale-version", version=5, binding=self.binding),
                     "revision or version changed")
        self.refused(self.insert(request="stale-revision", revision="old",
                                 binding=self.binding),
                     "revision or version changed")
        self.refused(self.insert(request="forged-verification", verification="proposed",
                                 actor="orchestrateur", binding=self.binding),
                     "authorized bound agent")
        self.refused(self.insert(request="no-marker", binding=self.binding, authority=None))
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM roadmap_project_link_events")[0]["n"], 0)

    def test_another_agent_binding_or_host_is_refused(self):
        other = self.db.query(
            "INSERT INTO session_bindings (session_id,harness,host,agent,created_by)"
            " VALUES ('other-agent-session','claude',%s,'orchestrateur','test')"
            " RETURNING id", (self.cfg.host,))[0]["id"]
        self.refused(self.insert(request="other-binding", binding=other),
                     "authorized bound agent")
        elsewhere = self.db.query(
            "INSERT INTO session_bindings (session_id,harness,host,agent,created_by)"
            " VALUES ('other-host-session','claude','elsewhere','bureau','test')"
            " RETURNING id")[0]["id"]
        self.refused(self.insert(request="other-host", binding=elsewhere),
                     "authorized bound agent")

    def test_undelegated_or_inactive_project_is_refused(self):
        self.db.execute("UPDATE roadmap_projects SET definition=jsonb_set("
                        "definition, '{delegates,links}', '[]'::jsonb) WHERE id=%s", (PROJECT,))
        self.refused(self.insert(request="undelegated"), "authorized bound agent")
        self.db.execute("UPDATE roadmap_projects SET active=false WHERE id=%s", (PROJECT,))
        self.refused(self.insert(request="inactive"), "revision or version changed")

    def test_agent_cannot_detach_a_verified_link(self):
        self.db.execute(
            "INSERT INTO roadmap_project_link_events "
            "(project_id,version,request_id,revision,action,relation,lot_id,actor,"
            " authority_version) VALUES (%s,1,'human','r','attach','contribution',%s,"
            " 'human:jo',1)", (PROJECT, self.lot_id))
        self.refused(self.insert(version=2, request="detach", action="detach",
                                 binding=self.binding),
                     "cannot detach a verified link")
        self.assertEqual(links.project_work(self.db, PROJECT)["lots"][0]["id"],
                         self.lot_id)

    def test_actor_verification_is_forced_to_proposed(self):
        result = self.sql(self.insert(request="forced", verification="verified",
                                      binding=self.binding))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.db.query(
            "SELECT verification FROM roadmap_project_link_events"
            " WHERE request_id='forced'")[0]["verification"], "proposed")

    def test_former_delegate_spelling_is_resolved(self):
        self.db.execute("UPDATE agent_registry SET aliases=ARRAY['bureau-before-rename']"
                        " WHERE name='bureau'")
        self.db.execute("UPDATE roadmap_projects SET definition=jsonb_set("
                        "definition, '{delegates,links}', "
                        "'[\"agent:bureau-before-rename\"]'::jsonb) WHERE id=%s", (PROJECT,))
        result = self.sql(self.insert(request="alias", binding=self.binding))
        self.assertEqual(result.returncode, 0, result.stderr)

    # -- serialization -----------------------------------------------------

    def test_two_limited_clients_serialize_versions(self):
        start = Barrier(2, timeout=10)

        def attempt(request):
            db = database.connect(dataclasses.replace(self.cfg, dsn=self.dsn))
            try:
                start.wait()
                return links.change_link(
                    db, PROJECT, target_kind="lot", target_id=self.lot_id,
                    relation="contribution", action="attach", actor="bureau",
                    expected_revision="r", expected_version=0, request_id=request,
                    binding_id=self.binding)
            except links.LinkError:
                return None
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ("first", "second")))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(links.project_work(self.db, PROJECT)["link_version"], 1)

    def test_direct_sql_serializes_on_the_guard_lock_too(self):
        # No lock_project here: the invoker guard itself must order two
        # writers that bypass the Python path.
        start = Barrier(2, timeout=10)

        def attempt(request):
            db = database.connect(dataclasses.replace(self.cfg, dsn=self.dsn))
            try:
                start.wait()
                db.execute(self.insert(request=request, binding=self.binding))
                return True
            except database.DbError as exc:
                self.assertIn("revision or version changed", str(exc))
                return False
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ("direct-first", "direct-second")))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM roadmap_project_link_events")[0]["n"], 1)

    # -- the contract itself ----------------------------------------------

    def test_the_limited_contract_has_no_executable_security_definer(self):
        self.assertEqual(self.db.query(
            "SELECT p.oid::regprocedure::text AS fn FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace"
            " WHERE n.nspname = %s AND p.prosecdef"
            "   AND has_function_privilege(%s, p.oid, 'EXECUTE')",
            (self.schema, self.login)), [])
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
            " WHERE c.relnamespace = %s::regnamespace"
            "   AND c.relname = 'roadmap_project_link_events'"
            "   AND t.tgname = 'zz_ameesh_limited_login'"
            "   AND t.tgenabled = 'O'", (self.schema,))[0]["n"], 1)


def load_tests(loader, tests, pattern):
    # Keep discovery to this module's cases; inheriting the bureau suite would
    # replay unrelated fixtures.
    names = ["LinkBoundaryPostgresTest." + name for name in (
        "test_limited_login_proposes_through_the_cli",
        "test_replayed_proposal_returns_the_same_receipt",
        "test_withdrawn_project_refuses_new_and_replayed_requests",
        "test_agent_can_detach_its_own_unverified_proposal",
        "test_forged_rows_are_refused",
        "test_another_agent_binding_or_host_is_refused",
        "test_undelegated_or_inactive_project_is_refused",
        "test_agent_cannot_detach_a_verified_link",
        "test_actor_verification_is_forced_to_proposed",
        "test_former_delegate_spelling_is_resolved",
        "test_two_limited_clients_serialize_versions",
        "test_direct_sql_serializes_on_the_guard_lock_too",
        "test_the_limited_contract_has_no_executable_security_definer")]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

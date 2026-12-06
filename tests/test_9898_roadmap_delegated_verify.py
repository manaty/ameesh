# SPDX-License-Identifier: AGPL-3.0-only
"""#9898: a bound link delegate verifies a proposal with a PM approval.

The Project card's `delegates.links` is the authority for the agent, the
approval names the responsible human or a human link delegate, and the SQL
guard rechecks the delegation, the enrolled limited login, the registered host,
the active L41 binding and the exact approval shape. The human signed path and
the N-1 refusal are unchanged.
"""
from __future__ import annotations

import dataclasses
import json
import os
import secrets
import subprocess
import unittest
import uuid

from ameesh import db as database, registry, roadmap_portfolio
from ameesh import roadmap_project_links as links
from ameesh.storage.postgres import roadmap_project_links as link_store

from .role_acl import serialize_role_acl
from .support import PgTestCase, REPO, TEST_DSN

REV = "canonical-1"
APPROVAL = {"human": "human:jo", "at": "2026-12-04T18:30:00Z",
            "ref": "https://github.com/acme/route/issues/1#issuecomment-2"}


class _LinkFixture(PgTestCase):
    """One project with a bound agent link delegate and a human link delegate."""

    agent = "p9898"

    def setUp(self):
        super().setUp()
        self.project = "test/delegated-link-" + uuid.uuid4().hex[:8]
        self.lot = self.db.query(
            "INSERT INTO work_items(title) VALUES ('delegated link') RETURNING id")[0]["id"]
        self.db.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
            "VALUES (%s, 'test', %s, %s, %s::jsonb, true)",
            (self.project, self.project.split("/", 1)[1], REV,
             json.dumps({"responsible": "human:jo",
                         "acceptance_criterion": "link verified",
                         "delegates": {"links": ["agent:p9898", "human:pm"]}})))
        registry.upsert(self.db, "p9898", host=self.cfg.host, harness="deepseek")
        registry.upsert(self.db, "p9898-other", host=self.cfg.host, harness="deepseek")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name IN ('p9898', 'p9898-other')")
        self.binding = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES ('s9898','deepseek',%s,'p9898','test') RETURNING id",
            (self.cfg.host,))[0]["id"]
        self.addCleanup(self.db.execute,
                        "DELETE FROM session_bindings WHERE id = %s", (self.binding,))

    def propose_raw(self, *, lot=None, version=1, request="proposal"):
        """A proposal written like the legacy owner path (guard disabled)."""
        lot = self.lot if lot is None else lot
        self.db.execute(
            "ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
                "action,relation,lot_id,actor,verification,binding_id,authority_version) "
                "VALUES (%s,%s,%s,%s,'attach','contribution',%s,'p9898','proposed',%s,1)",
                (self.project, version, request, REV, lot, self.binding))
        finally:
            self.db.execute(
                "ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_insert_guard")

    def verify_python(self, *, approval=APPROVAL, actor=None, binding=None, version=1,
                      request="verify", signed_decision=None):
        return links.change_link(
            self.db, self.project, target_kind="lot", target_id=self.lot,
            relation="contribution", action="verify", actor=actor or self.agent,
            expected_revision=REV, expected_version=version, request_id=request,
            binding_id=self.binding if binding is None else binding,
            signed_decision=signed_decision, approval=approval)


class LinkApprovalValidationTest(_LinkFixture, PgTestCase):
    """Python-side shape and authorization before any journal write."""

    def test_approval_shape_and_human_are_checked(self):
        self.propose_raw()
        cases = (
            ("extra key", dict(APPROVAL, extra="x")),
            ("not an object", "human:jo"),
            ("not human", dict(APPROVAL, human="agent:p9898")),
            ("wrong human", dict(APPROVAL, human="human:other")),
            ("no timezone", dict(APPROVAL, at="2026-12-04T18:30:00")),
            ("not a string instant", dict(APPROVAL, at=7)),
            ("empty ref", dict(APPROVAL, ref=" ")),
            ("ref too long", dict(APPROVAL, ref="x" * 501)),
        )
        for label, approval in cases:
            with self.subTest(label=label), self.assertRaises(links.LinkError):
                self.verify_python(approval=approval)
        self.assertEqual(link_store.version(self.db, self.project), 1)
        self.assertEqual(
            self.db.query("SELECT revision FROM roadmap_projects WHERE id=%s",
                          (self.project,))[0]["revision"], REV)

    def test_the_human_link_delegate_may_be_the_approver(self):
        """The card's human link delegate is an allowed approval human (#9898)."""
        self.propose_raw()
        approval = dict(APPROVAL, human="human:pm")
        # The owner connection cannot enroll as the agent; the delegation and
        # approval checks pass first and the guard then names the missing
        # enrolled login, which proves the human was authorized.
        with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
            self.verify_python(approval=approval)

    def test_agent_never_uses_a_signed_decision(self):
        self.propose_raw()
        with self.assertRaisesRegex(links.LinkError, "storage-owner connection"):
            self.verify_python(approval=None, signed_decision=7)
        with self.assertRaisesRegex(links.LinkError, "exactly one"):
            self.verify_python(approval=APPROVAL, signed_decision=7)
        with self.assertRaisesRegex(links.LinkError, "exactly one"):
            self.verify_python(approval=None)

    def test_human_verification_is_signed_not_an_approval(self):
        self.propose_raw()
        with self.assertRaisesRegex(links.LinkError, "signed, not an approval"):
            self.verify_python(actor="human:jo", approval=APPROVAL, binding=False)

    def test_a_non_verify_action_never_carries_an_authorization(self):
        with self.assertRaisesRegex(links.LinkError, "only to verify"):
            links.change_link(self.db, self.project, target_kind="lot", target_id=self.lot,
                              relation="contribution", action="attach", actor="p9898",
                              expected_revision=REV, expected_version=0, request_id="a",
                              binding_id=self.binding, approval=APPROVAL)
        with self.assertRaisesRegex(links.LinkError, "only to verify"):
            links.change_link(self.db, self.project, target_kind="lot", target_id=self.lot,
                              relation="contribution", action="attach", actor="p9898",
                              expected_revision=REV, expected_version=0, request_id="b",
                              binding_id=self.binding, signed_decision=7)

    def test_parse_and_scope_admit_an_approval_only_on_verify(self):
        self.propose_raw()
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "verify",
            "decision_id": "v", "revision": REV, "expected_version": 1,
            "approval": APPROVAL,
            "data": {"relation": "contribution", "target_kind": "lot",
                     "target_id": self.lot}}))
        self.assertEqual(doc["approval"], APPROVAL)
        with self.assertRaisesRegex(ValueError, "no signed decision clause"):
            roadmap_portfolio.scope(self.db, self.project, doc, None)
        with self.assertRaisesRegex(ValueError, "not both"):
            roadmap_portfolio.parse_decision(json.dumps({
                "schema": "ameesh-project-decision/1", "operation": "verify",
                "decision_id": "v", "revision": REV, "expected_version": 1,
                "signed_decision": 7, "approval": APPROVAL,
                "data": {"relation": "contribution", "target_kind": "lot",
                         "target_id": self.lot}}))
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            roadmap_portfolio.parse_decision(json.dumps({
                "schema": "ameesh-project-decision/1", "operation": "attach",
                "decision_id": "a", "revision": REV, "expected_version": 0,
                "approval": APPROVAL,
                "data": {"relation": "contribution", "target_kind": "lot",
                         "target_id": self.lot}}))
        # The signed flow still asks for the clause before the decision exists.
        unsigned = dict(doc)
        unsigned.pop("approval")
        self.assertRegex(roadmap_portfolio.scope(self.db, self.project, unsigned, None),
                         r"^roadmap-verify:test/delegated-link-.+#1@[0-9a-f]{64}$")


class DelegatedLinkGuardTest(_LinkFixture, PgTestCase):
    """The reviewed limited-login contract, then the real invoker guard."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        serialize_role_acl(cls)
        cls.schema_quoted = database.quote_ident(cls.schema)
        cls.db.execute(
            "DO $m$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles"
            " WHERE rolname = 'ameesh_login_limite') THEN"
            " CREATE ROLE ameesh_login_limite NOLOGIN NOINHERIT NOSUPERUSER"
            " NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; END IF; END $m$")
        cls.roles = {}
        for label, agent in (("limited", "p9898"), ("other", "p9898-other"),
                             ("unenrolled", None)):
            role = "t_9898_" + uuid.uuid4().hex[:10]
            password = secrets.token_hex(16)
            quoted = database.quote_ident(role)
            cls.db.execute(
                f"CREATE ROLE {quoted} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB"
                f" NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
            cls.db.execute(f"GRANT USAGE ON SCHEMA {cls.schema_quoted} TO {quoted}")
            cls.db.execute(f"GRANT ameesh_login_limite TO {quoted}"
                           " WITH INHERIT FALSE, SET FALSE")
            cls.db.execute("INSERT INTO limited_logins(rolname, agent, host)"
                           " VALUES (%s, %s, %s)",
                           (role, agent or "p9898-unenrolled", cls.cfg.host))
            proc = cls._script("rejeu-droits-limites.sql", role=role)
            if proc.returncode:
                raise AssertionError(proc.stderr)
            if agent is None:
                cls.db.execute("DELETE FROM limited_logins WHERE rolname = %s", (role,))
            cls.roles[label] = (role, password)
            cls.addClassCleanup(cls._drop_role, role)

    @classmethod
    def _script(cls, name, **variables):
        args = ["psql", "-X", "-w", TEST_DSN, "-q", "-v", "ON_ERROR_STOP=1"]
        for key, value in variables.items():
            args += ["-v", "%s=%s" % (key, value)]
        env = dict(os.environ, PGOPTIONS="-c search_path=" + cls.schema)
        return subprocess.run(args + ["-f", os.path.join(REPO, "deploy", "sql", name)],
                              capture_output=True, text=True, timeout=120, env=env)

    @classmethod
    def _drop_role(cls, role):
        quoted = database.quote_ident(role)
        env = dict(os.environ)
        env.pop("PGOPTIONS", None)
        subprocess.run(["psql", "-X", "-w", TEST_DSN, "-q", "-c",
                        f"DROP OWNED BY {quoted} CASCADE; DROP ROLE IF EXISTS {quoted};"],
                       capture_output=True, text=True, timeout=30, env=env)

    def setUp(self):
        super().setUp()
        from .test_6881_bureau_role_limite import _dsn_for
        self._dsn_for = _dsn_for
        self.limited = self._connect("limited")
        self.other = self._connect("other")
        self.unenrolled = self._connect("unenrolled")
        self.other_binding = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES ('s9898-other','deepseek',%s,'p9898-other','test') RETURNING id",
            (self.cfg.host,))[0]["id"]
        self.addCleanup(self.db.execute,
                        "DELETE FROM session_bindings WHERE id = %s", (self.other_binding,))

    def _connect(self, label):
        role, password = self.roles[label]
        connection = database.connect(dataclasses.replace(
            self.cfg, dsn=self._dsn_for(role, password)))
        self.addCleanup(connection.close)
        return connection

    def propose(self, db=None):
        return links.change_link(
            db or self.limited, self.project, target_kind="lot", target_id=self.lot,
            relation="contribution", action="attach", actor="p9898",
            expected_revision=REV, expected_version=0, request_id="proposal",
            binding_id=self.binding)

    def verify(self, db=None, *, approval=APPROVAL, actor="p9898", binding=None,
               version=1, request="verify", signed_decision=None):
        return links.change_link(
            db or self.limited, self.project, target_kind="lot", target_id=self.lot,
            relation="contribution", action="verify", actor=actor,
            expected_revision=REV, expected_version=version, request_id=request,
            binding_id=self.binding if binding is None else binding,
            signed_decision=signed_decision, approval=approval)

    def raw_verify(self, *, approval=APPROVAL, delegated=True, signed_decision=None,
                   actor="p9898", binding=None, request=None):
        """One INSERT through the storage layer, so the SQL guard judges it."""
        with self.limited.transaction() as tx:
            return link_store.append(
                tx, self.project, 2, request or "raw-" + uuid.uuid4().hex, REV,
                "verify", "contribution", self.lot, None, None, actor, "verified",
                self.binding if binding is None else binding, signed_decision, None,
                approval=approval, delegated=delegated)

    def test_bound_link_delegate_verifies_with_the_pm_approval(self):
        proposed = self.propose()
        self.assertEqual((proposed["action"], proposed["verification"],
                          proposed["delegated"], proposed["approval"]),
                         ("attach", "proposed", False, None))
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "verify",
            "decision_id": "verify", "revision": REV, "expected_version": 1,
            "approval": APPROVAL,
            "data": {"relation": "contribution", "target_kind": "lot",
                     "target_id": self.lot}}))
        receipt = roadmap_portfolio.apply(self.limited, self.project, doc, "p9898",
                                          binding_id=self.binding)
        self.assertEqual((receipt["action"], receipt["verification"], receipt["delegated"],
                          receipt["approval"], receipt["binding_id"], receipt["signed_decision"],
                          receipt["signed_by"]),
                         ("verify", "verified", True, APPROVAL, self.binding, None, None))
        self.assertEqual(roadmap_portfolio.apply(self.limited, self.project, doc, "p9898",
                                                 binding_id=self.binding), receipt)
        path = links.project_work(self.db, self.project)["lots"][0]["paths"][0]
        self.assertEqual(path["verification"], "verified")
        self.assertEqual(link_store.version(self.db, self.project), 2)
        with self.assertRaisesRegex(links.LinkError, "already used"):
            self.verify(request="verify", approval=dict(APPROVAL, ref="other-ref"))
        with self.assertRaisesRegex(links.LinkError, "not awaiting verification"):
            self.verify(request="again", version=2)
        # The verified attachment stays closed to the agent.
        with self.assertRaisesRegex(links.LinkError, "cannot detach a verified"):
            links.change_link(self.limited, self.project, target_kind="lot", target_id=self.lot,
                              relation="contribution", action="detach", actor="p9898",
                              expected_revision=REV, expected_version=2, request_id="detach",
                              binding_id=self.binding)

    def test_the_guard_refuses_forged_or_incomplete_approvals(self):
        self.propose()
        cases = (
            ("missing approval", dict(approval=None, delegated=True)),
            ("extra key", dict(approval=dict(APPROVAL, extra="x"))),
            ("wrong human", dict(approval=dict(APPROVAL, human="human:other"))),
            ("agent human", dict(approval=dict(APPROVAL, human="agent:p9898"))),
            ("bad instant", dict(approval=dict(APPROVAL, at="2026-12-04 18:30:00"))),
            ("long ref", dict(approval=dict(APPROVAL, ref="x" * 501))),
            ("not delegated", dict(delegated=False)),
            ("signed too", dict(signed_decision=7)),
        )
        for label, changes in cases:
            with self.subTest(label=label), self.assertRaises(database.DbError):
                self.raw_verify(**changes)
        self.assertEqual(link_store.version(self.db, self.project), 1)
        self.assertEqual(
            self.db.query("SELECT revision FROM roadmap_projects WHERE id=%s",
                          (self.project,))[0]["revision"], REV)

    def test_only_the_agents_own_enrolled_login_and_binding_verify(self):
        self.propose()
        with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
            self.verify(db=self.other, request="other-login")
        with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
            self.verify(db=self.unenrolled, request="unenrolled")
        wrong_host = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES ('s9898-away','deepseek','elsewhere','p9898','test') RETURNING id")[0]["id"]
        self.addCleanup(self.db.execute,
                        "DELETE FROM session_bindings WHERE id = %s", (wrong_host,))
        with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
            self.verify(binding=wrong_host, request="wrong-host")
        self.db.execute("UPDATE session_bindings SET revoked_at = now() WHERE id = %s",
                        (self.binding,))
        try:
            with self.assertRaisesRegex(database.DbError, "authorized bound agent"):
                self.verify(request="revoked")
        finally:
            self.db.execute("UPDATE session_bindings SET revoked_at = NULL WHERE id = %s",
                            (self.binding,))
        self.assertEqual(link_store.version(self.db, self.project), 1)

    def test_python_checks_the_delegation_and_the_approver(self):
        self.propose()
        with self.assertRaisesRegex(links.LinkError, "declared delegate"):
            self.verify(actor="p9898-other", binding=self.other_binding, request="not-delegated")
        with self.assertRaisesRegex(links.LinkError, "responsible human or a human link delegate"):
            self.verify(approval=dict(APPROVAL, human="human:other"), request="wrong-human")
        self.assertEqual(link_store.version(self.db, self.project), 1)

    def test_agent_signed_decision_is_still_refused_by_the_guard(self):
        self.propose()
        with self.assertRaisesRegex(database.DbError, "storage owner"):
            with self.limited.transaction() as tx:
                link_store.append(
                    tx, self.project, 2, "signed", REV, "verify", "contribution",
                    self.lot, None, None, "p9898", "verified", self.binding, 7, None,
                    approval=None, delegated=False)

    def test_owner_n1_write_without_authority_version_is_unchanged(self):
        # 0634 already closed the N-1 owner path: the refusing default wins.
        with self.assertRaisesRegex(database.DbError, "authority version is required"):
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
                "action,relation,lot_id,actor,verification,binding_id) "
                "VALUES (%s,1,'n1',%s,'attach','contribution',%s,'p9898','proposed',%s)",
                (self.project, REV, self.lot, self.binding))
        # The owner path that writes the marker still attaches as before.
        other = self.db.query(
            "INSERT INTO work_items(title) VALUES ('owner link') RETURNING id")[0]["id"]
        self.db.execute(
            "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
            "action,relation,lot_id,actor,verification,binding_id,authority_version) "
            "VALUES (%s,1,'owner',%s,'attach','contribution',%s,'human:jo','verified',NULL,1)",
            (self.project, REV, other))

    def test_the_human_signed_verification_still_needs_its_decision(self):
        self.propose()
        with self.assertRaisesRegex(database.DbError, "approval reference or a signed decision"):
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
                "action,relation,lot_id,actor,verification,binding_id,authority_version) "
                "VALUES (%s,2,'human',%s,'verify','contribution',%s,'human:jo','verified',NULL,1)",
                (self.project, REV, self.lot))


def load_tests(loader, tests, pattern):
    names = ["LinkApprovalValidationTest", "DelegatedLinkGuardTest"]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

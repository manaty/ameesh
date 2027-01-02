# SPDX-License-Identifier: AGPL-3.0-only
"""#11801: attachment revision, scope gap and explicit re-attachment reason."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import secrets
import subprocess
import uuid

from ameesh import db as database
from ameesh import mesh_cli
from ameesh import registry
from ameesh import roadmap_portfolio as portfolio
from ameesh import roadmap_project_lifecycle as lifecycle
from ameesh import roadmap_project_links as links
from ameesh.storage.postgres import roadmap_project_links as link_store
from .role_acl import serialize_role_acl
from .support import PgTestCase, REPO, TEST_DSN


class _AttachmentFixture(PgTestCase):
    project_id = "test/11801"
    r1 = "main@r1"
    r2 = "main@r2"
    owner = "human:jo"
    source = {"kind": "decision", "ref": "plan-11801"}

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE roadmap_projects CASCADE")
        self.definition = {
            "title": "Collect offline",
            "outcome": "Operators survive a network outage",
            "acceptance_criterion": "Field trial passes",
            "beneficiaries": ["Field team"],
            "responsible": self.owner,
            "delegates": {"links": ["agent:p11801"]},
            "first_milestone": "Kickoff",
            "target": "2027-Q1",
            "products": [],
            "documents": [],
            "related_projects": [],
            "predecessors": [],
        }
        self.db.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)"
            " VALUES (%s, 'test', '11801', %s, %s::jsonb, true)",
            (self.project_id, self.r1, json.dumps(self.definition)))
        self.db.execute(
            "INSERT INTO roadmap_project_revisions (project_id, revision, definition, active)"
            " VALUES (%s, %s, %s::jsonb, true)",
            (self.project_id, self.r1, json.dumps(self.definition)))
        self.lot_id = self.db.query(
            "INSERT INTO work_items (title) VALUES ('Field trial lot') RETURNING id"
        )[0]["id"]

    def make_milestone(self, *, expected_version=0, revision=None,
                       decision_id="milestone-1", milestone_id="trial",
                       title="Field trial", kind="acceptance"):
        return lifecycle.apply(
            self.db, self.project_id, actor=self.owner,
            revision=revision or self.r1, expected_version=expected_version,
            decision_id=decision_id, operation="milestone",
            data={"id": milestone_id, "title": title, "kind": kind},
            source=self.source)

    def attach(self, *, version=0, revision=None, request="attach-1", **kwargs):
        return links.change_link(
            self.db, self.project_id, target_kind="lot", target_id=self.lot_id,
            relation="contribution", action="attach", actor=self.owner,
            expected_revision=revision or self.r1, expected_version=version,
            request_id=request, **kwargs)

    def rewrite(self, **changes):
        definition = dict(self.definition, **changes)
        self.db.execute(
            "INSERT INTO roadmap_project_revisions (project_id, revision, definition, active)"
            " VALUES (%s, %s, %s::jsonb, true)",
            (self.project_id, self.r2, json.dumps(definition)))
        self.db.execute(
            "UPDATE roadmap_projects SET revision=%s, definition=%s::jsonb WHERE id=%s",
            (self.r2, json.dumps(definition), self.project_id))
        return definition

    def observe(self, *, expected_version=1, revision=None):
        return lifecycle.apply(
            self.db, self.project_id, actor=self.owner,
            revision=revision or self.r2, expected_version=expected_version,
            decision_id="observe-1", operation="observe",
            data={"milestone": "trial", "date": "2027-02-09",
                  "proof": {"kind": "evidence", "ref": "trial-report"}},
            source=self.source)

    def read(self, command, **kwargs):
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            return portfolio.read(tx, argparse.Namespace(command=command, **kwargs))


class AttachmentRevisionTest(_AttachmentFixture):
    def test_rewritten_contract_lists_gap_blocks_milestone_and_reattach_clears_it(self):
        self.make_milestone()
        receipt = self.attach()
        self.assertEqual(receipt["revision"], self.r1)
        self.rewrite(acceptance_criterion="Field trial passes without data loss")

        view = links.project_work(self.db, self.project_id)
        lot = view["lots"][0]
        self.assertEqual(lot["attached_revision"], self.r1)
        self.assertEqual(lot["attached_revisions"], [self.r1])
        self.assertEqual(lot["scope_gap"], ["acceptance_criterion"])
        path = lot["paths"][0]
        self.assertEqual(path["attached_revision"], self.r1)
        self.assertEqual(path["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(view["links"][0]["attached_revision"], self.r1)
        self.assertEqual(view["links"][0]["scope_gap"], ["acceptance_criterion"])

        affected = links.affected_projects(self.db, self.lot_id)
        self.assertEqual(affected[0]["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(affected[0]["attached_revisions"], [self.r1])
        self.assertEqual(affected[0]["paths"][0]["attached_revision"], self.r1)
        self.assertEqual(affected[0]["paths"][0]["scope_gap"], ["acceptance_criterion"])

        detail = self.read("get", project=self.project_id)
        self.assertEqual(detail["work"]["lots"][0]["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(detail["work"]["lots"][0]["attached_revision"], self.r1)
        inverse = self.read("affected", lot=self.lot_id)
        self.assertEqual(inverse["projects"][0]["paths"][0]["scope_gap"],
                         ["acceptance_criterion"])
        gantt = self.read("gantt", id=[self.project_id])
        gantt_lot = gantt["projects"][0]["lots"][0]
        self.assertEqual(gantt_lot["attached_revision"], self.r1)
        self.assertEqual(gantt_lot["scope_gap"], ["acceptance_criterion"])

        shown = mesh_cli.work_detail(self.cfg, self.db, self.lot_id)
        self.assertEqual(shown["roadmap_projects"][0]["project_id"], self.project_id)
        shown_path = shown["roadmap_projects"][0]["paths"][0]
        self.assertEqual(shown_path["attached_revision"], self.r1)
        self.assertEqual(shown_path["scope_gap"], ["acceptance_criterion"])

        with self.assertRaisesRegex(lifecycle.LifecycleError,
                                    "scope changed.*re-attach.*reason"):
            self.observe()
        self.assertEqual(lifecycle.read(self.db, self.project_id)["version"], 1)

        reattached = self.attach(version=1, revision=self.r2, request="reattach-1",
                                 reason="Accept revised acceptance criterion")
        self.assertEqual((reattached["revision"], reattached["action"],
                          reattached["reason"]), (self.r2, "attach",
                                                  "Accept revised acceptance criterion"))
        cleared = links.project_work(self.db, self.project_id)
        self.assertEqual(cleared["lots"][0]["attached_revision"], self.r2)
        self.assertEqual(cleared["lots"][0]["scope_gap"], [])
        self.assertEqual(links.link_history(self.db, self.project_id)[-1]["reason"],
                         "Accept revised acceptance criterion")

        # Idempotent replay returns the original receipt; a different reason
        # under the same request ID is refused.
        self.assertEqual(
            self.attach(version=1, revision=self.r2, request="reattach-1",
                        reason="Accept revised acceptance criterion"),
            reattached)
        with self.assertRaisesRegex(links.LinkError, "different change"):
            self.attach(version=1, revision=self.r2, request="reattach-1",
                        reason="Another reason")
        observed = self.observe(expected_version=1, revision=self.r2)
        self.assertEqual(observed["data"]["milestone"], "trial")

    def test_revision_without_contract_change_has_no_gap(self):
        self.make_milestone()
        self.attach()
        self.rewrite(title="Collect offline — renamed", beneficiaries=["Field team", "Support"])

        lot = links.project_work(self.db, self.project_id)["lots"][0]
        self.assertEqual(lot["attached_revision"], self.r1)
        self.assertEqual(lot["scope_gap"], [])
        self.assertEqual(lot["paths"][0]["scope_gap"], [])
        self.assertEqual(links.affected_projects(self.db, self.lot_id)[0]["scope_gap"], [])
        observed = self.observe(expected_version=1, revision=self.r2)
        self.assertEqual(observed["data"]["milestone"], "trial")

    def test_reattach_requires_a_reason_and_initial_attach_forbids_one(self):
        self.make_milestone()
        self.attach()
        self.rewrite(acceptance_criterion="Revised criterion")
        with self.assertRaisesRegex(links.LinkError, "requires a reason"):
            self.attach(version=1, revision=self.r2, request="no-reason")
        with self.assertRaisesRegex(links.LinkError, "nonempty"):
            self.attach(version=1, revision=self.r2, request="blank", reason="  ")
        other = self.db.query(
            "INSERT INTO work_items (title) VALUES ('Second lot') RETURNING id")[0]["id"]
        with self.assertRaisesRegex(links.LinkError, "only accompanies a reattachment"):
            links.change_link(
                self.db, self.project_id, target_kind="lot", target_id=other,
                relation="contribution", action="attach", actor=self.owner,
                expected_revision=self.r2, expected_version=1,
                request_id="fresh-with-reason", reason="not a reattachment")
        self.attach(version=1, revision=self.r2, request="reattach-1", reason="Adopt r2")
        with self.assertRaisesRegex(links.LinkError, "already attached"):
            self.attach(version=2, revision=self.r2, request="same-revision",
                        reason="Nothing changed")

    def test_reattach_keeps_milestone_and_replay_accepts_an_omitted_milestone(self):
        self.make_milestone()
        self.make_milestone(expected_version=1, decision_id="milestone-2",
                            milestone_id="second", title="Second phase", kind="phase")
        receipt = self.attach(milestone="trial")
        self.assertEqual((receipt["milestone"], receipt["verification"]),
                         ("trial", "verified"))
        self.rewrite(acceptance_criterion="Field trial passes without data loss")

        with self.assertRaisesRegex(links.LinkError, "keeps the link's milestone"):
            self.attach(version=1, revision=self.r2, request="move", milestone="second",
                        reason="Adopt r2")
        self.assertEqual(links.link_history(self.db, self.project_id)[-1]["version"], 1)

        reattached = self.attach(version=1, revision=self.r2, request="keep",
                                 reason="Adopt r2")
        self.assertEqual(
            (reattached["milestone"], reattached["verification"], reattached["revision"]),
            ("trial", "verified", self.r2))
        self.assertEqual(
            self.attach(version=1, revision=self.r2, request="keep", reason="Adopt r2"),
            reattached)
        self.assertEqual(
            self.attach(version=1, revision=self.r2, request="keep", milestone="trial",
                        reason="Adopt r2"),
            reattached)
        with self.assertRaisesRegex(links.LinkError, "different change"):
            self.attach(version=1, revision=self.r2, request="keep", milestone="second",
                        reason="Adopt r2")
        lot = links.project_work(self.db, self.project_id)["lots"][0]
        self.assertEqual((lot["milestone"], lot["attached_revision"], lot["scope_gap"]),
                         ("trial", self.r2, []))

    def test_python_agent_cannot_reattach_a_verified_link(self):
        self.make_milestone()
        self.attach(milestone="trial")
        self.rewrite(acceptance_criterion="Revised criterion")
        with self.assertRaisesRegex(links.LinkError, "agent cannot re-attach a verified link"):
            links.change_link(
                self.db, self.project_id, target_kind="lot", target_id=self.lot_id,
                relation="contribution", action="attach", actor="p11801",
                expected_revision=self.r2, expected_version=1, request_id="agent",
                binding_id=1, reason="Adopt r2")
        self.assertEqual(links.link_history(self.db, self.project_id)[-1]["version"], 1)

    def test_sql_guard_refuses_reattach_without_reason(self):
        self.make_milestone()
        self.attach()
        self.rewrite(acceptance_criterion="Revised criterion")
        with self.assertRaisesRegex(database.DbError, "reattachment requires a reason"):
            with self.db.transaction() as tx:
                link_store.append(
                    tx, self.project_id, 2, "raw-no-reason", self.r2, "attach",
                    "contribution", self.lot_id, None, None, self.owner,
                    "verified", None, reason=None)
        with self.db.transaction() as tx:
            receipt = link_store.append(
                tx, self.project_id, 2, "raw-with-reason", self.r2, "attach",
                "contribution", self.lot_id, None, None, self.owner,
                "verified", None, reason="Acknowledge revised criterion")
        self.assertEqual((receipt["revision"], receipt["reason"]),
                         (self.r2, "Acknowledge revised criterion"))
        self.assertEqual(links.project_work(self.db, self.project_id)["lots"][0]["scope_gap"], [])

    def test_decision_contract_carries_reason_only_on_attach(self):
        base = {
            "schema": portfolio.DECISION_SCHEMA, "operation": "attach",
            "decision_id": "attach-1", "revision": self.r2, "expected_version": 1,
            "reason": "Accept revised criterion",
            "data": {"relation": "contribution", "target_kind": "lot",
                     "target_id": self.lot_id},
        }
        self.assertEqual(portfolio.parse_decision(json.dumps(base)), base)
        for operation in ("detach", "verify"):
            doc = dict(base, operation=operation)
            if operation == "verify":
                doc["approval"] = {"human": self.owner, "at": "2026-12-04T18:30:00Z",
                                   "ref": "approval-1"}
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    ValueError, "unknown fields"):
                portfolio.parse_decision(json.dumps(doc))


class DelegatedReattachGuardTest(_AttachmentFixture):
    """The limited-login contract and the SQL guard for a delegated agent."""

    agent = "p11801"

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
        role = "t_11801_" + uuid.uuid4().hex[:10]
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
                       (role, cls.agent, cls.cfg.host))
        proc = cls._script("rejeu-droits-limites.sql", role=role)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        cls.role = (role, password)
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
        registry.upsert(self.db, self.agent, host=self.cfg.host, harness="deepseek")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = %s", (self.agent,))
        self.binding = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by)"
            " VALUES ('s11801','deepseek',%s,%s,'test') RETURNING id",
            (self.cfg.host, self.agent))[0]["id"]
        self.addCleanup(self.db.execute,
                        "DELETE FROM session_bindings WHERE id = %s", (self.binding,))
        from .test_6881_bureau_role_limite import _dsn_for
        role, password = self.role
        self.limited = database.connect(dataclasses.replace(
            self.cfg, dsn=_dsn_for(role, password)))
        self.addCleanup(self.limited.close)

    def second_lot(self):
        return self.db.query(
            "INSERT INTO work_items (title) VALUES ('Second field trial lot') RETURNING id"
        )[0]["id"]

    def limited_attach(self, *, lot, version, revision, request, **kwargs):
        return links.change_link(
            self.limited, self.project_id, target_kind="lot", target_id=lot,
            relation="contribution", action="attach", actor=self.agent,
            expected_revision=revision, expected_version=version, request_id=request,
            binding_id=self.binding, **kwargs)

    def raw_attach(self, db, *, lot, version, revision, request, actor, milestone=None,
                   reason=None, binding_id=None, verification="proposed"):
        with db.transaction() as tx:
            return link_store.append(
                tx, self.project_id, version, request, revision, "attach",
                "contribution", lot, None, None, actor, verification,
                binding_id, None, milestone, reason=reason)

    def test_agent_python_refuses_verified_reattach_and_milestone_change_before_write(self):
        self.make_milestone()
        self.make_milestone(expected_version=1, decision_id="milestone-2",
                            milestone_id="second", title="Second phase", kind="phase")
        links.change_link(
            self.db, self.project_id, target_kind="lot", target_id=self.lot_id,
            relation="contribution", action="attach", actor=self.owner,
            expected_revision=self.r1, expected_version=0,
            request_id="human-attach", milestone="trial")
        other = self.second_lot()
        self.limited_attach(lot=other, version=1, revision=self.r1,
                            request="agent-propose", milestone="trial")
        self.rewrite(acceptance_criterion="Field trial passes without data loss")

        with self.assertRaisesRegex(links.LinkError, "agent cannot re-attach a verified link"):
            self.limited_attach(lot=self.lot_id, version=2, revision=self.r2,
                                request="agent-reattach-verified", reason="Adopt r2")
        with self.assertRaisesRegex(links.LinkError, "keeps the link's milestone"):
            self.limited_attach(lot=other, version=2, revision=self.r2,
                                request="agent-move", milestone="second", reason="Adopt r2")
        self.assertEqual(link_store.version(self.db, self.project_id), 2)

        receipt = self.limited_attach(lot=other, version=2, revision=self.r2,
                                      request="agent-reattach", reason="Adopt r2")
        self.assertEqual(
            (receipt["milestone"], receipt["verification"], receipt["revision"],
             receipt["reason"]),
            ("trial", "proposed", self.r2, "Adopt r2"))
        self.assertEqual(
            self.limited_attach(lot=other, version=2, revision=self.r2,
                                request="agent-reattach", reason="Adopt r2"),
            receipt)
        with self.assertRaisesRegex(links.LinkError, "different change"):
            self.limited_attach(lot=other, version=2, revision=self.r2,
                                request="agent-reattach", milestone="second",
                                reason="Adopt r2")

        verified = link_store.latest_state(
            self.db, self.project_id, "contribution", self.lot_id, None, None)
        self.assertEqual((verified["verification"], verified["milestone"],
                          verified["revision"]), ("verified", "trial", self.r1))
        lots = {lot["id"]: lot for lot in
                links.project_work(self.db, self.project_id)["lots"]}
        lot = lots[other]
        self.assertEqual((lot["paths"][0]["verification"], lot["milestone"],
                          lot["attached_revision"], lot["scope_gap"]),
                         ("proposed", "trial", self.r2, []))

    def test_sql_guard_refuses_agent_reattach_of_verified_and_milestone_change(self):
        self.make_milestone()
        self.make_milestone(expected_version=1, decision_id="milestone-2",
                            milestone_id="second", title="Second phase", kind="phase")
        self.attach(milestone="trial")
        other = self.second_lot()
        self.limited_attach(lot=other, version=1, revision=self.r1,
                            request="agent-propose", milestone="trial")
        self.rewrite(acceptance_criterion="Field trial passes without data loss")

        with self.assertRaisesRegex(database.DbError,
                                    "agent cannot re-attach a verified link"):
            self.raw_attach(
                self.limited, lot=self.lot_id, version=3, revision=self.r2,
                request="raw-agent-verified", actor=self.agent, reason="Adopt r2",
                binding_id=self.binding)
        with self.assertRaisesRegex(database.DbError, "reattachment keeps the milestone"):
            self.raw_attach(
                self.limited, lot=other, version=3, revision=self.r2,
                request="raw-agent-move", actor=self.agent, milestone="second",
                reason="Adopt r2", binding_id=self.binding)
        self.assertEqual(link_store.version(self.db, self.project_id), 2)

        reattached = self.raw_attach(
            self.limited, lot=other, version=3, revision=self.r2,
            request="raw-agent-keep", actor=self.agent, reason="Adopt r2",
            binding_id=self.binding)
        self.assertEqual(
            (reattached["milestone"], reattached["verification"],
             reattached["revision"], reattached["reason"]),
            ("trial", "proposed", self.r2, "Adopt r2"))

        with self.assertRaisesRegex(database.DbError, "reattachment keeps the milestone"):
            self.raw_attach(
                self.db, lot=self.lot_id, version=4, revision=self.r2,
                request="raw-human-move", actor=self.owner, milestone="second",
                reason="Adopt r2", verification="verified")
        human = self.raw_attach(
            self.db, lot=self.lot_id, version=4, revision=self.r2,
            request="raw-human-keep", actor=self.owner, reason="Adopt r2",
            verification="verified")
        self.assertEqual(
            (human["milestone"], human["verification"], human["revision"], human["reason"]),
            ("trial", "verified", self.r2, "Adopt r2"))
        verified = link_store.latest_state(
            self.db, self.project_id, "contribution", self.lot_id, None, None)
        self.assertEqual((verified["verification"], verified["milestone"],
                          verified["revision"]), ("verified", "trial", self.r2))
        proposed = link_store.latest_state(
            self.db, self.project_id, "contribution", other, None, None)
        self.assertEqual((proposed["verification"], proposed["milestone"],
                          proposed["revision"]), ("proposed", "trial", self.r2))

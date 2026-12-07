# SPDX-License-Identifier: AGPL-3.0-only
"""#9802: bound agent project decisions and lot ↔ milestone membership."""
from __future__ import annotations

import dataclasses
import json
import os
import secrets
import subprocess
import unittest
import uuid

from ameesh import db as database, registry
from ameesh import roadmap_gantt, roadmap_portfolio, roadmap_project_lifecycle as lifecycle
from ameesh import roadmap_project_links as links, roadmap_signed, storage
from ameesh.storage.postgres import roadmap_project_lifecycle as lifecycle_store
from .role_acl import serialize_role_acl
from .support import PgTestCase, REPO, TEST_DSN

SOURCE = {"kind": "decision", "ref": "contoso:approval:7"}
APPROVAL = {"human": "human:jo", "at": "2026-12-04T18:30:00Z", "ref": "contoso:approval:7"}
DATE = {"precision": "day", "value": "2027-01-02"}


class _ProjectFixture:
    owner = "human:jo"
    rev = "canonical-12"

    def setUp(self):
        super().setUp()
        self.project = "test/delegated-" + uuid.uuid4().hex[:8]
        self.db.execute(
            "INSERT INTO roadmap_projects (id,canon,local_id,revision,definition,active) "
            "VALUES (%s,'test',%s,%s,%s::jsonb,true)",
            (self.project, self.project.split("/", 1)[1], self.rev,
             json.dumps({"responsible": self.owner,
                         "acceptance_criterion": "offline submission",
                         "delegates": {"dates": ["agent:p9802"]}})))
        registry.upsert(self.db, "p9802", host=self.cfg.host, harness="deepseek")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = 'p9802'")
        self.binding = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES ('s9802','deepseek',%s,'p9802','test') RETURNING id",
            (self.cfg.host,))[0]["id"]
        self.addCleanup(self.db.execute,
                        "DELETE FROM session_bindings WHERE id = %s", (self.binding,))

    def view(self):
        return lifecycle.read(self.db, self.project)

    def apply(self, operation, data, *, actor="p9802", approval=APPROVAL, binding=True,
              decision_id=None, version=None, **kwargs):
        version = self.view()["version"] if version is None else version
        return lifecycle.apply(
            self.db, self.project, actor=actor, revision=self.rev,
            expected_version=version,
            decision_id=decision_id or "d%d" % version,
            operation=operation, data=data, source=SOURCE, approval=approval,
            binding_id=self.binding if binding else None, **kwargs)


class DelegatedAgentDecisionTest(_ProjectFixture, PgTestCase):
    def test_bound_agent_records_a_milestone_and_delegated_dates(self):
        event = self.apply("milestone", {"id": "phase-1", "title": "Phase 1",
                                         "kind": "phase", "scope": "1/3"})
        self.assertTrue(event["delegated"])
        self.assertEqual(event["approval"], APPROVAL)
        self.assertEqual(event["binding_id"], self.binding)
        target = self.apply("accept-target", {"milestone": "phase-1", "date": DATE})
        self.assertTrue(target["delegated"])
        self.assertEqual(self.view()["milestones"][0]["initial_target"], DATE)
        forecast = {"precision": "month", "value": "2027-02"}
        revised = self.apply("revise-forecast",
                             {"milestone": "phase-1", "date": forecast},
                             reason="new evidence")
        self.assertTrue(revised["delegated"])
        self.assertEqual(self.view()["milestones"][0]["forecast"], forecast)
        self.assertEqual([item["operation"] for item in self.view()["history"]],
                         ["milestone", "accept-target", "revise-forecast"])

    def test_agent_delegate_needs_approval_binding_and_delegation(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        with self.assertRaisesRegex(lifecycle.LifecycleError, "approval reference"):
            self.apply("milestone", data, approval=None)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "responsible human"):
            self.apply("milestone", data,
                       approval=dict(APPROVAL, human="human:other"))
        with self.assertRaisesRegex(lifecycle.LifecycleError, "L41"):
            self.apply("milestone", data, binding=False)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "approval instant"):
            self.apply("milestone", data,
                       approval=dict(APPROVAL, at="2026-12-04 18:30:00"))
        with self.assertRaisesRegex(lifecycle.LifecycleError, "authorized date delegate"):
            self.apply("milestone", data, actor="p9802-other", approval=None, binding=False)
        self.assertEqual(self.view()["version"], 0)

    def test_agent_delegate_cannot_ride_an_observation_or_a_signature(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        with self.assertRaisesRegex(lifecycle.LifecycleError, "only makes a delegated"):
            self.apply("observe", {"milestone": "phase-1", "date": "2027-01-02",
                                   "proof": SOURCE}, approval=APPROVAL)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "session binding"):
            self.apply("milestone", data, actor=self.owner, approval=None)
        self.apply("milestone", data)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "not a signed decision"):
            self.apply("accept-target", {"milestone": "phase-1", "date": DATE},
                       signed_decision=7)

    def test_human_date_delegate_still_needs_a_signed_decision(self):
        self.db.execute(
            "UPDATE roadmap_projects SET definition = jsonb_set(definition, "
            "'{delegates,dates}', '[\"human:cto\"]'::jsonb) WHERE id=%s",
            (self.project,))
        self.apply("milestone", {"id": "phase-1", "title": "Phase 1", "kind": "phase"},
                   actor=self.owner, approval=None, binding=False)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "signed owner decision"):
            self.apply("accept-target", {"milestone": "phase-1", "date": DATE},
                       actor="human:cto", approval=None, binding=False)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "bound agent delegate"):
            self.apply("milestone", {"id": "phase-2", "title": "Phase 2", "kind": "phase"},
                       actor="human:cto", approval=None, binding=False)

    def test_bound_agent_designates_the_milestones_it_created(self):
        self.apply("milestone", {"id": "field-trial", "title": "Field trial",
                                 "kind": "delivery", "scope": "first sites"})
        receipt = self.apply("designate", {"next_milestone": "field-trial",
                                           "delivery_milestone": "field-trial"})
        self.assertTrue(receipt["delegated"])
        self.assertEqual(receipt["approval"], APPROVAL)
        self.assertEqual(receipt["binding_id"], self.binding)
        view = self.view()
        self.assertEqual(view["next_milestone"], "field-trial")
        self.assertEqual(view["delivery_milestone"], "field-trial")
        self.apply("milestone", {"id": "ga", "title": "General availability",
                                 "kind": "delivery"})
        changed = self.apply("designate", {"next_milestone": "ga"}, reason="next phase")
        self.assertTrue(changed["delegated"])
        self.assertEqual(self.view()["next_milestone"], "ga")
        self.assertEqual(self.view()["delivery_milestone"], "field-trial")

    def test_agent_delegate_cannot_designate_a_foreign_or_cleared_milestone(self):
        self.apply("milestone", {"id": "owner-phase", "title": "Owner phase",
                                 "kind": "phase"},
                   actor=self.owner, approval=None, binding=False)
        self.apply("milestone", {"id": "agent-phase", "title": "Agent phase",
                                 "kind": "delivery"})
        with self.assertRaisesRegex(lifecycle.LifecycleError, "milestone it created"):
            self.apply("designate", {"delivery_milestone": "owner-phase"})
        self.apply("designate", {"next_milestone": "agent-phase"})
        with self.assertRaisesRegex(lifecycle.LifecycleError, "cleared or foreign"):
            self.apply("designate", {"next_milestone": None}, reason="drop the phase")
        self.assertEqual(self.view()["next_milestone"], "agent-phase")
        self.assertIsNone(self.view()["delivery_milestone"])
        with self.assertRaisesRegex(lifecycle.LifecycleError, "approval reference"):
            self.apply("designate", {"delivery_milestone": "agent-phase"}, approval=None)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "L41"):
            self.apply("designate", {"delivery_milestone": "agent-phase"}, binding=False)

    def test_human_date_delegate_cannot_designate(self):
        self.db.execute(
            "UPDATE roadmap_projects SET definition = jsonb_set(definition, "
            "'{delegates,dates}', '[\"human:cto\"]'::jsonb) WHERE id=%s",
            (self.project,))
        self.apply("milestone", {"id": "phase-1", "title": "Phase 1", "kind": "phase"},
                   actor=self.owner, approval=None, binding=False)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "reserved"):
            self.apply("designate", {"next_milestone": "phase-1"},
                       actor="human:cto", approval=None, binding=False)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "reserved"):
            self.apply("designate", {"next_milestone": "phase-1"},
                       actor="human:cto", approval=None, binding=False,
                       signed_decision=7)

    def test_designation_ownership_follows_an_agent_rename(self):
        from unittest import mock
        from ameesh import agent_rename, work
        self.apply("milestone", {"id": "field-trial", "title": "Field trial",
                                 "kind": "delivery"})
        with mock.patch.object(work, "corrector", return_value="human:owner"):
            agent_rename.rename(self.cfg, self.db, "p9802", "p9802-new",
                                reason="test #9896")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = 'p9802-new'")
        receipt = self.apply("designate", {"delivery_milestone": "field-trial"},
                             actor="p9802-new")
        self.assertTrue(receipt["delegated"])
        self.assertEqual(self.view()["delivery_milestone"], "field-trial")

    def test_portfolio_decision_forwards_a_delegated_designation(self):
        self.apply("milestone", {"id": "field-trial", "title": "Field trial",
                                 "kind": "delivery"})
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "designate",
            "decision_id": "designate-field-trial", "revision": self.rev,
            "expected_version": 1, "source": SOURCE,
            "data": {"delivery_milestone": "field-trial"}, "approval": APPROVAL}))
        receipt = roadmap_portfolio.apply(self.db, self.project, doc, "p9802",
                                          binding_id=self.binding)
        self.assertTrue(receipt["delegated"])
        self.assertEqual(self.view()["delivery_milestone"], "field-trial")

    def test_previous_event_writer_leaves_the_binding_empty(self):
        decision = {"operation": "engage", "actor": self.owner, "revision": self.rev,
                    "data": {}, "source": SOURCE, "expected_version": 0, "reason": None}
        self.previous_insert(
            "roadmap_project_events",
            {"project_id": self.project, "version": 1, "decision_id": "legacy",
             "decision": json.dumps(decision), "before_value": "{}", "after_value": "{}"},
            added=("binding_id",))
        event = lifecycle_store.history(self.db, self.project)[0]
        self.assertIsNone(event["binding_id"])
        self.assertNotIn("delegated", event)

    def test_agent_date_delegate_cannot_record_owner_only_operations(self):
        for operation in ("abandon", "deliver", "target-version"):
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(lifecycle.LifecycleError,
                                            "requires the project's responsible human"):
                    self.apply(operation, {}, approval=None, binding=False)
                with self.assertRaisesRegex(lifecycle.LifecycleError,
                                            "approval reference"):
                    self.apply(operation, {}, approval=APPROVAL)
        self.assertEqual(self.view()["version"], 0)

    def test_replay_returns_the_original_delegated_receipt(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        first = self.apply("milestone", data, decision_id="same", version=0)
        self.assertEqual(self.apply("milestone", data, decision_id="same", version=0), first)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "already used"):
            self.apply("milestone", data,
                       approval=dict(APPROVAL, ref="contoso:approval:other"),
                       decision_id="same", version=0)


class DelegatedAgentSqlGuardTest(_ProjectFixture, PgTestCase):
    """The reviewed limited-login contract, then the non-owner event guard."""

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
        for label, agent in (("limited", "p9802"), ("other", "p9802-other"),
                             ("unenrolled", None)):
            role = "t_9802_" + uuid.uuid4().hex[:10]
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
                           (role, agent or "p9802-unenrolled", cls.cfg.host))
            # The actual staged replay: the reviewed grants then the contract
            # audit, exactly as `droits_limites` runs them after migrate.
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
        # The admin bench password stays in the environment: a guest offload
        # (prevalidation) carries it as PGPASSWORD, without ~/.pgpass (#9896).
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

    def _connect(self, label):
        role, password = self.roles[label]
        connection = database.connect(dataclasses.replace(
            self.cfg, dsn=self._dsn_for(role, password)))
        self.addCleanup(connection.close)
        return connection

    def apply_as_limited(self, operation, data, *, decision_id=None, version=None, **kwargs):
        version = self.view()["version"] if version is None else version
        return lifecycle.apply(
            self.limited, self.project, actor="p9802", revision=self.rev,
            expected_version=version,
            decision_id=decision_id or "limited-%d" % version,
            operation=operation, data=data, source=SOURCE, approval=APPROVAL,
            binding_id=self.binding, **kwargs)

    def test_the_reviewed_contract_writes_a_delegated_decision(self):
        milestone = self.apply_as_limited(
            "milestone", {"id": "field-trial", "title": "Field trial",
                          "kind": "delivery", "scope": "first sites"})
        self.assertTrue(milestone["delegated"])
        self.assertEqual(milestone["binding_id"], self.binding)
        designated = self.apply_as_limited(
            "designate", {"next_milestone": "field-trial",
                          "delivery_milestone": "field-trial"})
        self.assertTrue(designated["delegated"])
        target = self.apply_as_limited(
            "accept-target", {"milestone": "field-trial", "date": DATE})
        self.assertTrue(target["delegated"])
        view = self.view()
        self.assertEqual(view["next_milestone"], "field-trial")
        self.assertEqual(view["delivery_milestone"], "field-trial")
        self.assertEqual(view["milestones"][0]["initial_target"], DATE)

    def raw(self, decision, before, after, *, binding=None, version=None, db=None):
        version = (lifecycle.read(self.db, self.project)["version"] + 1
                   if version is None else version)
        with (db or self.limited).transaction() as tx:
            return lifecycle_store.append(
                tx, self.project, version, "raw-" + uuid.uuid4().hex, decision,
                before, after, binding_id=binding)

    def decision(self, operation, data, *, version, approval=APPROVAL, delegated=True,
                 reason=None):
        return {"operation": operation, "actor": "p9802", "revision": self.rev,
                "data": data, "source": SOURCE, "expected_version": version,
                "reason": reason, "approval": approval, "delegated": delegated}

    def test_guard_accepts_a_delegated_milestone_and_refuses_forgeries(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        after = {"milestone": {"id": "phase-1", "title": "Phase 1", "kind": "phase",
                               "scope": None, "initial_target": None, "forecast": None,
                               "actual": None}}
        receipt = self.raw(self.decision("milestone", data, version=0),
                           {"milestone": None}, after, binding=self.binding)
        self.assertTrue(receipt["delegated"])
        for label, decision, before, after, binding in (
                ("no approval", self.decision("milestone", data, version=1, approval=None),
                 {"milestone": None}, after, self.binding),
                ("wrong human", self.decision("milestone", data, version=1,
                                              approval=dict(APPROVAL, human="human:x")),
                 {"milestone": None}, after, self.binding),
                ("no binding", self.decision("milestone", data, version=1),
                 {"milestone": None}, after, None),
                ("not delegated", self.decision("milestone", data, version=1,
                                                delegated=False),
                 {"milestone": None}, after, self.binding),
                ("human actor", dict(self.decision("milestone", data, version=1),
                                     actor="human:jo"),
                 {"milestone": None}, after, self.binding),
                ("bad before", self.decision("milestone", data, version=1),
                 {}, after, self.binding)):
            with self.subTest(label=label), self.assertRaises(database.DbError):
                self.raw(decision, before, after, binding=binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 1)

    def test_guard_accepts_a_delegated_date_only_with_the_exact_event(self):
        self.apply("milestone", {"id": "phase-1", "title": "Phase 1", "kind": "phase"})
        milestone = self.view()["milestones"][0]
        before = {"milestone": milestone}
        after = {"milestone": dict(milestone, initial_target=DATE, forecast=DATE)}
        decision = self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                                 version=1)
        receipt = self.raw(decision, before, after, binding=self.binding)
        self.assertTrue(receipt["delegated"])
        self.assertEqual(self.view()["milestones"][0]["initial_target"], DATE)
        for label, broken in (
                ("signed field", dict(decision, signed_decision=3)),
                ("unknown proposal", self.decision(
                    "accept-target", {"milestone": "phase-1", "proposal": "missing"},
                    version=2)),
                ("wrong milestone", self.decision(
                    "accept-target", {"milestone": "other", "date": DATE}, version=2))):
            with self.subTest(label=label), self.assertRaises(database.DbError):
                self.raw(broken, before, after, binding=self.binding)
        malformed = {"precision": "day", "value": "2027-01-02", "note": "x"}
        current = self.view()["milestones"][0]
        malformed_after = {"milestone": dict(current, initial_target=malformed,
                                             forecast=malformed)}
        with self.assertRaisesRegex(database.DbError, "invalid delegated date"):
            self.raw(self.decision("accept-target",
                                   {"milestone": "phase-1", "date": malformed}, version=2),
                     {"milestone": current}, malformed_after, binding=self.binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 2)

    def test_guard_takes_the_date_base_from_the_latest_observation(self):
        self.apply("milestone", {"id": "phase-1", "title": "Phase 1", "kind": "phase"})
        evidence = {"date": "2026-12-10", "proof": {"kind": "evidence", "ref": "trial"}}
        lifecycle.apply(self.db, self.project, actor="p9802", revision=self.rev,
                        expected_version=1, decision_id="observe-1",
                        operation="observe", data={"milestone": "phase-1", **evidence},
                        source=SOURCE)
        milestone = self.view()["milestones"][0]
        self.assertEqual(milestone["actual"], evidence)
        before = {"milestone": milestone}
        after = {"milestone": dict(milestone, initial_target=DATE, forecast=DATE)}
        receipt = self.raw(self.decision("accept-target",
                                         {"milestone": "phase-1", "date": DATE},
                                         version=2), before, after, binding=self.binding)
        self.assertTrue(receipt["delegated"])
        self.assertEqual(self.view()["milestones"][0]["initial_target"], DATE)
        stale = {"milestone": dict(milestone, actual=None)}
        with self.assertRaisesRegex(database.DbError,
                                    "does not match the current milestone"):
            self.raw(self.decision("accept-target",
                                   {"milestone": "phase-1", "date": DATE}, version=3),
                     stale, {"milestone": dict(stale["milestone"], initial_target=DATE,
                                               forecast=DATE)},
                     binding=self.binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 3)

    def test_guard_requires_the_agents_own_enrolled_login(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        after = {"milestone": {"id": "phase-1", "title": "Phase 1", "kind": "phase",
                               "scope": None, "initial_target": None, "forecast": None,
                               "actual": None}}
        decision = self.decision("milestone", data, version=0)
        for label, connection in (("other agent", self.other),
                                  ("unenrolled", self.unenrolled)):
            with self.subTest(label=label), self.assertRaisesRegex(
                    database.DbError, "authorized bound agent"):
                self.raw(decision, {"milestone": None}, after, binding=self.binding,
                         db=connection)
        wrong = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES ('s9802-away','deepseek','elsewhere','p9802','test') RETURNING id")[0]["id"]
        self.addCleanup(self.db.execute, "DELETE FROM session_bindings WHERE id=%s", (wrong,))
        with self.assertRaisesRegex(database.DbError, "active L41 binding"):
            self.raw(decision, {"milestone": None}, after, binding=wrong)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 0)

    def test_guard_refuses_extra_state_in_a_delegated_milestone(self):
        data = {"id": "phase-1", "title": "Phase 1", "kind": "phase"}
        after = {"milestone": {"id": "phase-1", "title": "Phase 1", "kind": "phase",
                               "scope": None, "initial_target": None, "forecast": None,
                               "actual": None}}
        self.raw(self.decision("milestone", data, version=0),
                 {"milestone": None}, after, binding=self.binding)
        extra = {"milestone": dict(after["milestone"], state="delivered")}
        with self.assertRaisesRegex(database.DbError, "invalid delegated milestone"):
            self.raw(self.decision("milestone", data, version=1),
                     {"milestone": None}, extra, binding=self.binding)
        with self.assertRaisesRegex(database.DbError, "already defined"):
            self.raw(self.decision("milestone", data, version=1),
                     {"milestone": None}, after, binding=self.binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 1)

    def test_guard_accepts_a_delegated_designation_of_its_own_milestone(self):
        self.apply_as_limited(
            "milestone", {"id": "field-trial", "title": "Field trial",
                          "kind": "delivery", "scope": "first sites"})
        current = self.view()["version"]
        receipt = self.raw(
            self.decision("designate", {"next_milestone": "field-trial"}, version=current),
            {"next_milestone": None}, {"next_milestone": "field-trial"},
            binding=self.binding)
        self.assertTrue(receipt["delegated"])
        self.assertEqual(lifecycle.read(self.db, self.project)["next_milestone"], "field-trial")
        self.apply("milestone", {"id": "owner-phase", "title": "Owner phase",
                                 "kind": "phase"},
                   actor=self.owner, approval=None, binding=False)
        current = self.view()["version"]
        with self.assertRaisesRegex(database.DbError, "created by the delegate"):
            self.raw(self.decision("designate", {"next_milestone": "owner-phase"},
                                   version=current),
                     {"next_milestone": "field-trial"}, {"next_milestone": "owner-phase"},
                     binding=self.binding)
        with self.assertRaisesRegex(database.DbError, "invalid delegated designation"):
            self.raw(self.decision("designate", {"delivery_milestone": None},
                                   version=current),
                     {"delivery_milestone": None}, {"delivery_milestone": None},
                     binding=self.binding)
        with self.assertRaisesRegex(database.DbError, "invalid delegated designation"):
            self.raw(self.decision("designate", {"next_milestone": "field-trial"},
                                   version=current),
                     {"next_milestone": "other"}, {"next_milestone": "field-trial"},
                     binding=self.binding)
        self.apply_as_limited("milestone", {"id": "agent-phase", "title": "Agent phase",
                                            "kind": "delivery"})
        current = self.view()["version"]
        with self.assertRaisesRegex(database.DbError, "designation change requires a reason"):
            self.raw(self.decision("designate", {"next_milestone": "agent-phase"},
                                   version=current),
                     {"next_milestone": "field-trial"}, {"next_milestone": "agent-phase"},
                     binding=self.binding)
        changed = self.raw(
            self.decision("designate", {"next_milestone": "agent-phase"}, version=current,
                          reason="next phase"),
            {"next_milestone": "field-trial"}, {"next_milestone": "agent-phase"},
            binding=self.binding)
        self.assertTrue(changed["delegated"])
        self.assertEqual(lifecycle.read(self.db, self.project)["next_milestone"], "agent-phase")
        current = self.view()["version"]
        with self.assertRaisesRegex(database.DbError, "invalid delegated designation"):
            self.raw(self.decision("designate", {"next_milestone": "agent-phase",
                                                 "extra": "state"}, version=current),
                     {"next_milestone": "agent-phase"},
                     {"next_milestone": "agent-phase", "extra": "state"},
                     binding=self.binding)

    def test_guard_refuses_state_and_a_forged_base_in_a_delegated_date(self):
        self.apply("milestone", {"id": "phase-1", "title": "Phase 1", "kind": "phase"},
                   actor=self.owner, approval=None, binding=False)
        milestone = self.view()["milestones"][0]
        before = {"milestone": milestone}
        wrong = {"milestone": dict(milestone, initial_target=DATE,
                                   forecast={"precision": "month", "value": "2028-01"})}
        with self.assertRaisesRegex(database.DbError, "invalid delegated date decision"):
            self.raw(self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                                   version=1), before, wrong, binding=self.binding)
        after = {"milestone": dict(milestone, initial_target=DATE, forecast=DATE)}
        self.raw(self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                              version=1), before, after, binding=self.binding)
        current = self.view()["milestones"][0]
        base = {"milestone": current}
        extra = {"milestone": dict(current, state="delivered")}
        with self.assertRaisesRegex(database.DbError, "invalid delegated date decision"):
            self.raw(self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                                   version=2), base, extra, binding=self.binding)
        forged = {"milestone": dict(current, forecast={"precision": "month",
                                                       "value": "2028-01"})}
        forged_after = {"milestone": dict(forged["milestone"], initial_target=DATE)}
        with self.assertRaisesRegex(database.DbError, "does not match the current milestone"):
            self.raw(self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                                   version=2), forged, forged_after, binding=self.binding)
        with self.assertRaisesRegex(database.DbError, "initial target already accepted"):
            self.raw(self.decision("accept-target", {"milestone": "phase-1", "date": DATE},
                                   version=2), base,
                     {"milestone": dict(current, initial_target=DATE)}, binding=self.binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 2)


class LinkMilestoneTest(PgTestCase):
    rev = "main@abc"

    def setUp(self):
        super().setUp()
        self.project = "acme/phase-" + uuid.uuid4().hex[:6]
        self.db.execute(
            "INSERT INTO roadmap_projects (id,canon,local_id,revision,definition,active) "
            "VALUES (%s,'acme',%s,%s,%s::jsonb,true)",
            (self.project, self.project.split("/", 1)[1], self.rev,
             json.dumps({"title": "Phase project", "outcome": "phased delivery",
                         "beneficiaries": ["human:alex"],
                         "responsible": "human:alex",
                         "acceptance_criterion": "done"})))
        lifecycle.apply(self.db, self.project, actor="human:alex", revision=self.rev,
                        expected_version=0, decision_id="phase",
                        operation="milestone",
                        data={"id": "phase-1", "title": "Phase 1", "kind": "phase"},
                        source=SOURCE)
        self.lot = self.db.query(
            "INSERT INTO work_items(title, state) VALUES ('phase lot', 'build') RETURNING id"
        )[0]["id"]

    def attach(self, *, target_kind="lot", target_id=None, milestone="phase-1",
               version=0, request=None):
        return links.change_link(
            self.db, self.project, target_kind=target_kind,
            target_id=self.lot if target_id is None else target_id,
            relation="contribution", action="attach", actor="human:alex",
            expected_revision=self.rev, expected_version=version,
            request_id=request or "attach-" + uuid.uuid4().hex, milestone=milestone)

    def test_attachment_names_a_phase_and_the_gantt_counts_it(self):
        receipt = self.attach()
        self.assertEqual(receipt["milestone"], "phase-1")
        work = links.project_work(self.db, self.project)
        self.assertEqual(work["lots"][0]["milestone"], "phase-1")
        self.assertEqual(work["lots"][0]["milestones"], ["phase-1"])
        self.assertEqual(work["lots"][0]["paths"][0]["milestone"], "phase-1")
        self.assertEqual(work["links"][0]["milestone"], "phase-1")
        self.db.execute("UPDATE work_items SET started_at = now(), closed_at = now()"
                        " WHERE id = %s", (self.lot,))
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            view = roadmap_gantt.read(tx, [self.project])
        milestone = view["projects"][0]["milestones"][0]
        self.assertEqual(milestone["lots"], [self.lot])
        self.assertEqual(milestone["progress"]["lots"], 1)
        self.assertEqual(milestone["progress"]["started"], 1)
        self.assertEqual(milestone["progress"]["closed"], 1)
        self.assertEqual(milestone["progress"]["states"], {"build": 1})
        self.assertEqual(view["projects"][0]["lots"][0]["milestone"], "phase-1")

    def test_unknown_milestone_and_milestone_on_detach_are_refused(self):
        with self.assertRaisesRegex(links.LinkError, "unknown project milestone"):
            self.attach(milestone="missing")
        self.attach()
        with self.assertRaisesRegex(links.LinkError, "only an attachment"):
            links.change_link(
                self.db, self.project, target_kind="lot", target_id=self.lot,
                relation="contribution", action="detach", actor="human:alex",
                expected_revision=self.rev, expected_version=1,
                request_id="detach-with-milestone", milestone="phase-1")

    def test_previous_link_writer_leaves_the_phase_empty(self):
        self.previous_insert(
            "roadmap_project_link_events",
            {"project_id": self.project, "version": 1, "request_id": "legacy",
             "revision": self.rev, "action": "attach", "relation": "contribution",
             "lot_id": self.lot, "actor": "human:alex", "verification": "verified",
             "authority_version": 1},
            added=("milestone",))
        work = links.project_work(self.db, self.project)
        self.assertIsNone(work["lots"][0]["milestone"])
        self.assertEqual(work["lots"][0]["milestones"], [])

    def test_portfolio_decision_forwards_the_phase(self):
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "attach",
            "decision_id": "attach-phase", "revision": self.rev, "expected_version": 0,
            "data": {"target_kind": "lot", "target_id": self.lot,
                     "relation": "contribution", "milestone": "phase-1"}}))
        receipt = roadmap_portfolio.apply(self.db, self.project, doc, "human:alex")
        self.assertEqual(receipt["milestone"], "phase-1")
        with self.assertRaisesRegex(ValueError, "only attach names a milestone"):
            roadmap_portfolio.parse_decision(json.dumps({
                "schema": "ameesh-project-decision/1", "operation": "detach",
                "decision_id": "detach-phase", "revision": self.rev,
                "expected_version": 1,
                "data": {"target_kind": "lot", "target_id": self.lot,
                         "relation": "contribution", "milestone": "phase-1"}}))

    def test_package_attachment_lends_its_phase_to_child_lots(self):
        storage.of(self.db).packages.upsert(dict(id="epic", kind="epic", title="epic",
                                                 parent=None, canon="acme",
                                                 canon_ref="acme:work.md@abc"))
        self.db.execute("UPDATE work_items SET package_id='epic' WHERE id=%s", (self.lot,))
        self.attach(target_kind="package", target_id="epic")
        work = links.project_work(self.db, self.project)
        self.assertEqual([lot["id"] for lot in work["lots"]], [self.lot])
        self.assertEqual(work["lots"][0]["milestone"], "phase-1")
        self.assertEqual(work["lots"][0]["milestones"], ["phase-1"])


class SignedMilestoneScopeTest(unittest.TestCase):
    def test_link_content_names_the_milestone_only_when_present(self):
        proposal = {"version": 1, "revision": "r", "relation": "contribution",
                    "lot_id": 3, "package_canon": "", "actor": "a",
                    "milestone": "phase-1"}
        self.assertTrue(roadmap_signed.link_content("p", proposal).endswith("|phase-1"))
        self.assertNotIn("phase-1", roadmap_signed.link_content(
            "p", dict(proposal, milestone=None)))

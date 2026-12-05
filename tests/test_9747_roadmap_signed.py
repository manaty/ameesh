# SPDX-License-Identifier: AGPL-3.0-only
"""#9747: an owner-signed decision verifies a proposed link or makes a delegated date effective.

The answered option names `roadmap-verify:…@sha256` or `roadmap-date:…@sha256`
for the exact content. Python checks the proof; the SQL guards of 0635 recompute
the clause, check the answered decision and its consumed owner approval, and
record the signer. Human attachments of #9654 are unchanged.
"""
from __future__ import annotations

import json

from ameesh import authority, db as database, roadmap_project_lifecycle as lifecycle
from ameesh import roadmap_portfolio, roadmap_project_links as links, roadmap_signed, signing
from ameesh.storage.postgres import roadmap_project_lifecycle as lifecycle_store
from ameesh.storage.postgres import roadmap_project_links as link_store

from .test_330_owner_key import _Keys
from .test_l124_decisions import ALICE

PROJECT = "acme/routing"
REV = "main@abc"


class _Signed(_Keys):
    def setUp(self):
        super().setUp()
        self.private, public = self.keypair("alice")
        authority.register_human_key(self.db, ALICE, signing.read_public(public), role="owner")
        self.db.execute("TRUNCATE roadmap_projects CASCADE")
        self.db.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
            "VALUES (%s, 'acme', 'routing', %s, %s::jsonb, true)",
            (PROJECT, REV, json.dumps({
                "responsible": "human:alex", "acceptance_criterion": "done",
                "delegates": {"links": ["agent:p9654-alpha"], "dates": ["human:cto"]}})))

    def signed(self, scope, *, sign=True, label=None):
        view = self.ask(question="Approuver ce changement de feuille de route ?",
                        options=["ok=%s" % (label or "approuver " + scope), "no=refuser"],
                        needs_signature=sign)
        self.answer(view["id"], "ok", key_path=self.private if sign else None)
        return int(view["id"])


class SignedLinkTest(_Signed):
    def propose(self):
        """A bound agent's proposal (the L41 path is covered by test_9736)."""
        lot = self.db.query("INSERT INTO work_items (title) VALUES ('tours') RETURNING id")[0]["id"]
        self.db.execute("ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,action,"
                "relation,lot_id,actor,verification,binding_id,authority_version) "
                "VALUES (%s,1,'proposal',%s,'attach','contribution',%s,'p9654-alpha','proposed',1,1)",
                (PROJECT, REV, lot))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_insert_guard")
        proposal = link_store.latest_state(self.db, PROJECT, "contribution", lot, None, None)
        return lot, roadmap_signed.link_scope(PROJECT, proposal)

    def verify(self, lot, decision, request="verify", version=1):
        return links.change_link(self.db, PROJECT, target_kind="lot", target_id=lot,
                                 relation="contribution", action="verify", actor="human:alex",
                                 expected_revision=REV, expected_version=version,
                                 request_id=request, signed_decision=decision)

    def forge(self, lot, decision, *, authority_version=1, request="forged"):
        columns = "project_id,version,request_id,revision,action,relation,lot_id,actor,signed_decision"
        values = "%s,2,%s,%s,'verify','contribution',%s,'human:alex',%s"
        if authority_version is not None:
            columns += ",authority_version"
            values += ",1"
        self.db.execute("INSERT INTO roadmap_project_link_events (%s) VALUES (%s)" % (columns, values),
                        (PROJECT, request, REV, lot, decision))

    def test_signed_decision_verifies_the_exact_proposal(self):
        lot, scope = self.propose()
        self.assertRegex(scope, r"^roadmap-verify:acme/routing#1@[0-9a-f]{64}$")
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "verify", "decision_id": "v",
            "revision": REV, "expected_version": 1, "signed_decision": 7,
            "data": {"relation": "contribution", "target_kind": "lot", "target_id": lot}}))
        self.assertEqual(roadmap_portfolio.scope(self.db, PROJECT, doc, None), scope)
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            roadmap_portfolio.parse_decision(json.dumps(dict(doc, operation="attach")))
        decision = self.signed(scope)
        receipt = self.verify(lot, decision)
        self.assertEqual((receipt["action"], receipt["verification"], receipt["signed_decision"],
                          receipt["signed_by"]), ("verify", "verified", decision, "alice"))
        self.assertEqual(self.verify(lot, decision), receipt)  # identical retry: same receipt
        path = links.project_work(self.db, PROJECT)["lots"][0]["paths"][0]
        self.assertEqual(path["verification"], "verified")
        with self.assertRaisesRegex(links.LinkError, "not awaiting verification"):
            self.verify(lot, decision, request="again", version=2)

    def test_python_refuses_without_matching_signed_decision(self):
        lot, scope = self.propose()
        with self.assertRaisesRegex(links.LinkError, "required to verify"):
            self.verify(lot, None)
        other = self.signed(scope.replace("#1@", "#2@"))
        with self.assertRaisesRegex(links.LinkError, "does not approve this change"):
            self.verify(lot, other)
        good = self.signed(scope)
        with self.assertRaisesRegex(links.LinkError, "storage-owner connection"):
            links.change_link(self.db, PROJECT, target_kind="lot", target_id=lot, relation="contribution",
                              action="verify", actor="p9654-alpha", binding_id=1, expected_revision=REV,
                              expected_version=1, request_id="agent-verify", signed_decision=good)
        unsigned = self.signed(scope, sign=False)
        with self.assertRaisesRegex(links.LinkError, "not an answered signed decision"):
            self.verify(lot, unsigned)
        # attach and detach never carry a signed decision
        with self.assertRaisesRegex(links.LinkError, "only to verify"):
            links.change_link(self.db, PROJECT, target_kind="lot", target_id=lot, relation="contribution",
                              action="detach", actor="human:alex", expected_revision=REV,
                              expected_version=1, request_id="d", signed_decision=other)
        self.assertEqual(links.project_work(self.db, PROJECT)["lots"][0]["paths"][0]["verification"],
                         "proposed")

    def test_sql_guard_refuses_forged_verification(self):
        lot, scope = self.propose()
        wrong = self.signed(scope.replace("@", "@0", 1)[:-1])
        for decision in (None, wrong, self.signed(scope, sign=False), 999999):
            with self.subTest(decision=decision), self.assertRaises(database.DbError):
                self.forge(lot, decision)
        good = self.signed(scope)
        # #9762 closes the N-1 storage-owner path: an insert that omits the
        # marker is refused by the contract default before the link guard,
        # even with a valid decision.
        with self.assertRaisesRegex(database.DbError,
                                    "project link authority version is required"):
            self.forge(lot, good, authority_version=None)
        # a valid decision does not ride on an attach
        other = self.db.query("INSERT INTO work_items (title) VALUES ('other') RETURNING id")[0]["id"]
        with self.assertRaisesRegex(database.DbError, "only verifies"):
            self.db.execute("INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
                            "action,relation,lot_id,actor,signed_decision,authority_version) "
                            "VALUES (%s,2,'ride',%s,'attach','contribution',%s,'human:alex',%s,1)",
                            (PROJECT, REV, other, good))
        # a forged signer is overwritten by the guard
        self.db.execute("INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,"
                        "action,relation,lot_id,actor,signed_decision,signed_by,authority_version) "
                        "VALUES (%s,2,'sql',%s,'verify','contribution',%s,'human:alex',%s,'mallory',1)",
                        (PROJECT, REV, lot, good))
        row = self.db.query("SELECT verification, signed_by FROM roadmap_project_link_events "
                            "WHERE request_id='sql'")[0]
        self.assertEqual((row["verification"], row["signed_by"]), ("verified", "alice"))

    def test_revoked_owner_key_no_longer_verifies(self):
        lot, scope = self.propose()
        decision = self.signed(scope)
        self.assertTrue(authority.revoke_key(self.db, "alice"))
        with self.assertRaises(database.DbError):
            self.forge(lot, decision)
        with self.assertRaises(links.LinkError):
            self.verify(lot, decision)

    def test_scope_and_verify_pick_the_package_current_canon(self):
        """Avis #50589 : two open attachments of a redeclared package; scope and
        change_link both address the one under the package's current canon."""
        from ameesh import storage
        storage.of(self.db).packages.upsert(dict(id="pkg", kind="epic", title="pkg", parent=None,
                                                 canon="other", canon_ref="other:work.md@abc"))
        self.db.execute("ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,action,"
                "relation,package_id,package_canon,actor,verification,binding_id,authority_version) VALUES "
                "(%s,1,'p-acme',%s,'attach','contribution','pkg','acme','p9654-alpha','proposed',1,1),"
                "(%s,2,'p-other',%s,'attach','contribution','pkg','other','p9654-alpha','proposed',1,1)",
                (PROJECT, REV, PROJECT, REV))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_insert_guard")
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "verify", "decision_id": "v",
            "revision": REV, "expected_version": 2,
            "data": {"relation": "contribution", "target_kind": "package", "target_id": "pkg"}}))
        # Through the CLI path: its read-only transaction (avis #50599).
        from types import SimpleNamespace
        args = SimpleNamespace(command="scope", project=PROJECT, actor=None)
        scope = roadmap_portfolio.run(self.db, self.cfg, args, doc)["scope"]
        self.assertTrue(scope.startswith("roadmap-verify:acme/routing#2@"), scope)
        receipt = links.change_link(self.db, PROJECT, target_kind="package", target_id="pkg",
                                    relation="contribution", action="verify", actor="human:alex",
                                    expected_revision=REV, expected_version=2, request_id="v",
                                    signed_decision=self.signed(scope))
        self.assertEqual((receipt["action"], receipt["verification"]), ("verify", "verified"))

    def test_signed_verification_covers_the_phase(self):
        from ameesh import roadmap_project_lifecycle as lifecycle
        lifecycle.apply(self.db, PROJECT, actor="human:alex", revision=REV,
                        expected_version=0, decision_id="phase", operation="milestone",
                        data={"id": "phase-1", "title": "Phase 1", "kind": "phase"},
                        source={"kind": "decision", "ref": "plan"})
        lot = self.db.query("INSERT INTO work_items (title) VALUES ('phase lot') RETURNING id")[0]["id"]
        self.db.execute("ALTER TABLE roadmap_project_link_events DISABLE TRIGGER roadmap_project_link_insert_guard")
        try:
            self.db.execute(
                "INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,action,"
                "relation,lot_id,actor,verification,binding_id,authority_version,milestone) "
                "VALUES (%s,1,'phase-proposal',%s,'attach','contribution',%s,"
                "'p9654-alpha','proposed',1,1,'phase-1')",
                (PROJECT, REV, lot))
        finally:
            self.db.execute("ALTER TABLE roadmap_project_link_events ENABLE TRIGGER roadmap_project_link_insert_guard")
        proposal = link_store.latest_state(self.db, PROJECT, "contribution", lot, None, None)
        self.assertEqual(proposal["milestone"], "phase-1")
        self.assertTrue(roadmap_signed.link_content(PROJECT, proposal).endswith("|phase-1"))
        scope = roadmap_signed.link_scope(PROJECT, proposal)
        # A signature for the same proposal without its phase does not verify it.
        wrong = self.signed(roadmap_signed.link_scope(
            PROJECT, dict(proposal, milestone=None)))
        with self.assertRaisesRegex(links.LinkError, "does not approve"):
            self.verify(lot, wrong, request="wrong-phase")
        receipt = self.verify(lot, self.signed(scope))
        self.assertEqual((receipt["verification"], receipt["milestone"]),
                         ("verified", "phase-1"))

    def test_human_attachment_unchanged(self):
        lot = self.db.query("INSERT INTO work_items (title) VALUES ('direct') RETURNING id")[0]["id"]
        receipt = links.change_link(self.db, PROJECT, target_kind="lot", target_id=lot,
                                    relation="contribution", action="attach", actor="human:alex",
                                    expected_revision=REV, expected_version=0, request_id="h")
        self.assertEqual((receipt["verification"], receipt["signed_decision"], receipt["signed_by"]),
                         ("verified", None, None))


class SignedDateTest(_Signed):
    SOURCE = {"kind": "decision", "ref": "ameesh-decide"}
    DATE = {"precision": "day", "value": "2027-01-02"}

    def setUp(self):
        super().setUp()
        self.apply("milestone", {"id": "start", "title": "Start", "kind": "start"}, actor="human:alex")

    def version(self):
        return lifecycle.read(self.db, PROJECT)["version"]

    def apply(self, operation, data, *, actor, request=None, **kwargs):
        version = self.version()
        return lifecycle.apply(self.db, PROJECT, actor=actor, revision=REV, expected_version=version,
                               decision_id=request or "d%d" % version, operation=operation,
                               data=data, source=self.SOURCE, **kwargs)

    def scope(self, operation="accept-target", date=None, actor="human:cto"):
        decision = {"operation": operation, "actor": actor, "revision": REV,
                    "data": {"milestone": "start", "date": date or self.DATE}}
        return roadmap_signed.date_scope(PROJECT, self.version() + 1, decision)

    def test_delegate_date_effective_with_signed_decision(self):
        scope = self.scope()
        self.assertRegex(scope, r"^roadmap-date:acme/routing#2@[0-9a-f]{64}$")
        doc = roadmap_portfolio.parse_decision(json.dumps({
            "schema": "ameesh-project-decision/1", "operation": "accept-target", "decision_id": "d1",
            "revision": REV, "expected_version": 1, "source": self.SOURCE,
            "data": {"milestone": "start", "date": self.DATE}}))
        self.assertEqual(roadmap_portfolio.scope(self.db, PROJECT, doc, "human:cto"), scope)
        decision = self.signed(scope)
        event = self.apply("accept-target", {"milestone": "start", "date": self.DATE},
                           actor="human:cto", signed_decision=decision)
        self.assertEqual((event["signed_decision"], event["signed_by"]), (decision, "alice"))
        self.assertEqual(lifecycle.read(self.db, PROJECT)["milestones"][0]["initial_target"], self.DATE)
        # identical retry returns the receipt
        again = lifecycle.apply(self.db, PROJECT, actor="human:cto", revision=REV, expected_version=1,
                                decision_id="d1", operation="accept-target",
                                data={"milestone": "start", "date": self.DATE}, source=self.SOURCE,
                                signed_decision=decision)
        self.assertEqual(again["version"], event["version"])

    def test_delegate_date_refused_without_matching_decision(self):
        data = {"milestone": "start", "date": self.DATE}
        with self.assertRaisesRegex(lifecycle.LifecycleError, "signed owner decision ID is required"):
            self.apply("accept-target", data, actor="human:cto")
        other_date = self.signed(self.scope(date={"precision": "day", "value": "2027-02-01"}))
        with self.assertRaisesRegex(lifecycle.LifecycleError, "does not approve"):
            self.apply("accept-target", data, actor="human:cto", signed_decision=other_date)
        other_actor = self.signed(self.scope(actor="human:alex"))
        with self.assertRaisesRegex(lifecycle.LifecycleError, "does not approve"):
            self.apply("accept-target", data, actor="human:cto", signed_decision=other_actor)
        with self.assertRaisesRegex(lifecycle.LifecycleError, "only makes a delegated date"):
            self.apply("accept-target", data, actor="human:alex", signed_decision=other_actor)
        self.assertIsNone(lifecycle.read(self.db, PROJECT)["milestones"][0]["initial_target"])

    def test_sql_guard_refuses_forged_delegated_date(self):
        data = {"milestone": "start", "date": self.DATE}
        good = self.signed(self.scope())
        def raw(decision_extra):
            decision = {"operation": "accept-target", "actor": "human:cto", "revision": REV,
                        "data": data, "source": self.SOURCE, "expected_version": 1, "reason": None}
            decision.update(decision_extra)
            lifecycle_store.append(self.db, PROJECT, 2, "raw", decision, {}, {})
        for extra in ({}, {"signed_decision": 999999},
                      {"signed_decision": self.signed(self.scope(), sign=False)},
                      {"signed_decision": good, "data": {"milestone": "start",
                                                         "date": {"precision": "unknown"}}},
                      {"signed_decision": good, "actor": "human:outsider"}):
            with self.subTest(extra=extra), self.assertRaises(database.DbError):
                raw(extra)
        with self.assertRaisesRegex(database.DbError, "only makes a delegated date"):
            lifecycle_store.append(self.db, PROJECT, 2, "obs", {
                "operation": "milestone", "actor": "human:alex", "revision": REV, "signed_by": "x",
                "data": {"id": "end", "title": "End", "kind": "delivery"}, "source": self.SOURCE,
                "expected_version": 1, "reason": None}, {}, {})
        raw({"signed_decision": good, "signed_by": "mallory"})
        row = self.db.query("SELECT decision FROM roadmap_project_events WHERE decision_id='raw'")[0]
        self.assertEqual(row["decision"]["signed_by"], "alice")


import os
from unittest import mock

from ameesh import decisions

from . import test_6881_bureau_role_limite as limited_login_tests
from .test_l124_decisions import _IDENTITY


class LimitedSignedVerifyTest(limited_login_tests.BureauRoleLimiteTest):
    """A bound limited-login agent proposes; it cannot apply a signed verification (avis #243432)."""

    def test_bound_agent_cannot_verify_even_with_signed_decision(self):
        env = {k: v for k, v in os.environ.items() if k not in _IDENTITY}
        env["USER"] = "alice"
        with mock.patch.dict(os.environ, env, clear=True):
            self._run()

    def _run(self):
        from ameesh import db as db_mod
        private, public, _fp = signing.write_keypair(os.path.join(self.tmp, "keys-alice"), "alice")
        self.db.execute("TRUNCATE key_holders, key_events RESTART IDENTITY")
        authority.register_human_key(self.db, ALICE, signing.read_public(public), role="owner")
        role = db_mod.quote_ident(self.login)
        self.db.execute("INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active) "
                        "VALUES ('acme/signed', 'acme', 'signed', 'r', "
                        "'{\"responsible\":\"human:jo\",\"delegates\":{\"links\":[\"agent:bureau\"]}}', true)")
        lot = self.db.query("INSERT INTO work_items(title) VALUES ('signed') RETURNING id")[0]["id"]
        # Only the #9736 link enrollment (docs/api/portfolio-v1.md); nothing for #9747.
        self.db.execute(f"GRANT EXECUTE ON FUNCTION ameesh_roadmap_link_agent_authorized(text,text,text,bigint), "
                        f"ameesh_roadmap_link_lock_project(text,text) TO {role}")
        self.db.execute(f"GRANT SELECT, INSERT ON roadmap_project_link_events TO {role}")
        self.bind("signed-session")
        binding = self.db.query("SELECT id FROM session_bindings WHERE session_id='signed-session'")[0]["id"]
        template = ("INSERT INTO roadmap_project_link_events (project_id,version,request_id,revision,action,"
                    "relation,lot_id,actor,binding_id,signed_decision,authority_version) VALUES "
                    "('acme/signed',{version},'{request}','r','{action}','contribution',%d,'bureau',%d,{decision},1)"
                    % (lot, binding))
        proposed = self.sql(template.format(version=1, request="proposal", action="attach", decision="NULL"))
        self.assertEqual(proposed.returncode, 0, proposed.stderr)
        proposal = link_store.latest_state(self.db, "acme/signed", "contribution", lot, None, None)
        scope = roadmap_signed.link_scope("acme/signed", proposal)
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'orchestrateur'", (ALICE,))
        view = decisions.ask(self.cfg, self.db, requester="orchestrateur", question="Vérifier le lien ?",
                             options=["ok=vérifier %s" % scope, "no=refuser"], needs_signature=True,
                             lot=str(lot))
        decisions.answer(self.cfg, self.db, view["id"], "ok", human=ALICE, channel="cli", key_path=private)
        self.refused(template.format(version=2, request="verify", action="verify", decision=view["id"]),
                     "applied by the storage owner")
        self.refused(template.replace("'bureau'", "'human:jo'").format(
            version=2, request="verify-human", action="verify", decision=view["id"]))
        self.refused("SELECT ameesh_roadmap_signed_decision(current_schema(), %d, '%s')" % (view["id"], scope))
        self.refused("SELECT count(*) FROM mesh_approvals")
        # The owner connection applies the same decision for the responsible human.
        receipt = links.change_link(self.db, "acme/signed", target_kind="lot", target_id=lot,
                                    relation="contribution", action="verify", actor="human:jo",
                                    expected_revision="r", expected_version=1, request_id="owner-verify",
                                    signed_decision=view["id"])
        self.assertEqual((receipt["verification"], receipt["signed_by"]), ("verified", "alice"))
        # The executor and limited-login contracts: no executable SECURITY DEFINER added.
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM pg_proc WHERE proname LIKE 'ameesh_roadmap_signed%%' AND prosecdef")[0]["n"], 0)


def load_tests(loader, tests, pattern):
    # Only this module's cases: the inherited fixtures' suites are not replayed.
    names = ["SignedLinkTest", "SignedDateTest",
             "LimitedSignedVerifyTest.test_bound_agent_cannot_verify_even_with_signed_decision"]
    return loader.loadTestsFromNames(names, module=__import__(__name__, fromlist=["*"]))

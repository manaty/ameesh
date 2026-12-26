# SPDX-License-Identifier: AGPL-3.0-only
"""#11044: the release cutoff evaluates the staging-migration guard before tagging.

The guard is the applicator's single `staging_migrations.check_inventory` on
the frozen candidate tree: declarations, checksums, restores, trigger fields
and signed decisions (including `approved_sha256`). A pending decision is a
refusal. Both the generic semver cutoff and the Nexlink preflight/retag path
refuse before any tag, naming the refused migration and what is missing.

With `staging_handoff`, the pending staging inventory is proven before the tag
by a complete inventory snapshot of both target ledgers, written by the
staging agent on a durable preflight lot bound to the candidate and cutoff.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import decisions
from ameesh import estimates
from ameesh import storage
from ameesh import release_cutoff as rc
from ameesh import staging_migrations as sm
from ameesh import work
from ameesh.db import DbError
from ameesh.modules.nexlink import release as nx
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris


RELAXATION = "ALTER TABLE public.commands DROP CONSTRAINT fk;\n"
DESTRUCTIVE = "DROP TABLE legacy;\n"
ADDITIVE = "CREATE TABLE fresh (id integer);\n"
SHA = "a" * 40
OLD_SHA = "b" * 40


class FakeConnection:
    def __init__(self):
        self.queries = []
        self.closed = False

    def query(self, sql, params=None):
        self.queries.append(sql)
        if "to_regclass" in sql:
            return [{"present": True}]
        raise AssertionError(sql)

    def close(self):
        self.closed = True


class GitFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        self.put("README", "fixture\n")
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args],
            stderr=subprocess.STDOUT).decode().strip()

    def put(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message="fixture"):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def policy(self, declarations):
        self.put(sm.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1",
            "declarations": declarations,
        }))
        return self.commit("policy")


def journal_request(event_id, *, actor=work.SYSTEM_SENDER, project="nexlink",
                    version="11ac", sha=SHA, cutoff_at=100, created_ts=900,
                    label=""):
    note = "%s%s:%s %s" % (
        nx.INVENTORY_PREFIX, project, version,
        json.dumps({"kind": "request", "sha": sha,
                    "cutoff_at": float(cutoff_at), "label": label},
                   sort_keys=True, separators=(",", ":")))
    evidence = {"schema": nx.INVENTORY_SCHEMA, "kind": "request",
                "project": project, "version": version, "sha": sha,
                "cutoff_at": float(cutoff_at), "label": label, "actor": actor}
    return {"id": event_id, "actor": actor, "note": note,
            "evidence": evidence, "created_ts": created_ts}


def inventory_targets(rows=None):
    rows = rows or {}
    return {
        target: {
            "project_ref": nx.STAGING_DATABASES[target],
            "complete": True,
            "rows": sorted(rows.get(target) or [],
                           key=lambda row: row.get("version", 0)),
        }
        for target in sorted(nx.STAGING_DATABASES)}


def make_proof(sha=SHA, *, project="nexlink", version="11ac", cutoff_at=100,
               rows=None, request_event=1, snapshot_event=2,
               requested_at=900, taken_at=950, digest=None):
    """A validated proof shape as returned by `_proof_from_events`."""
    targets = inventory_targets(rows)
    digest = nx._inventory_digest(targets) if digest is None else digest
    return {
        "schema": nx.INVENTORY_SCHEMA, "project": project, "version": version,
        "sha": sha, "cutoff_at": float(cutoff_at),
        "request_event": request_event, "snapshot_event": snapshot_event,
        "requested_at": requested_at, "taken_at": taken_at,
        "targets": {target: nx.STAGING_DATABASES[target]
                    for target in sorted(nx.STAGING_DATABASES)},
        "digest": digest,
        "rows": {target: targets[target]["rows"] for target in targets},
    }


def journal_proof(event_id, *, actor="bureau", project="nexlink",
                  version="11ac", sha=SHA, cutoff_at=100, request_event=1,
                  rows=None, created_ts=950, digest=None, tamper=None):
    targets = inventory_targets(rows)
    digest = nx._inventory_digest(targets) if digest is None else digest
    evidence = {"schema": nx.INVENTORY_SCHEMA, "kind": "inventory",
                "project": project, "version": version, "sha": sha,
                "cutoff_at": float(cutoff_at), "request_event": request_event,
                "actor": actor, "targets": targets, "digest": digest}
    if tamper is not None:
        tamper(evidence)
    note = "%s%s:%s %s" % (
        nx.INVENTORY_PREFIX, project, version,
        json.dumps({"kind": "inventory", "sha": sha,
                    "cutoff_at": float(cutoff_at),
                    "request_event": request_event,
                    "targets": {target: len(targets[target]["rows"])
                                for target in sorted(targets)}},
                   sort_keys=True, separators=(",", ":")))
    return {"id": event_id, "actor": actor, "note": note,
            "evidence": evidence, "created_ts": created_ts}


def complete_payload(proof, migrations, *, migration_sha=None, safety=None):
    return {"migration_safety": safety or [],
            "migrations": migrations,
            "staging_migration_guard": True,
            "migration_inventory": nx.INVENTORY_PROOF,
            "migration_sha": migration_sha or proof["sha"],
            "inventory_proof": nx._proof_metadata(proof)}


class SharedGuardTests(GitFixture):
    PATH = "src/ameesh/migrations/9001_relax.sql"
    RESTORE = "src/ameesh/migrations/rollback/9001_restore.sql"

    def test_guard_calls_the_applicator_inventory_and_maps_refusals(self):
        paths = [self.PATH]
        cfg, db = object(), object()
        report = {"schema": "ameesh-staging-migration-check/1",
                  "allowed": True, "files": [{"path": self.PATH, "allowed": True}]}
        with mock.patch.object(sm, "check_inventory", return_value=report) as check:
            self.assertEqual(rc.staging_migration_guard(
                "ameesh", str(self.repo), "a" * 40, paths, cfg=cfg, db=db), report)
        check.assert_called_once_with(
            str(self.repo), "a" * 40, "ameesh", paths, cfg=cfg, connection=db)

        with mock.patch.object(sm, "check_inventory",
                               side_effect=sm.Refused("boom refusal")):
            with self.assertRaisesRegex(rc.ReleaseError,
                                        "staging migrations refused before tag: boom refusal"):
                rc.staging_migration_guard("ameesh", str(self.repo), "a" * 40, paths)
        with mock.patch.object(sm, "check_inventory", side_effect=DbError("proof store down")):
            with self.assertRaisesRegex(rc.TransientReleaseError,
                                        "proof store unreadable: proof store down"):
                rc.staging_migration_guard("ameesh", str(self.repo), "a" * 40, paths)
        refused = {"allowed": False, "files": [
            {"path": self.PATH, "allowed": False, "reason": "missing carrier lot"}]}
        with mock.patch.object(sm, "check_inventory", return_value=refused):
            with self.assertRaises(rc.ReleaseError) as caught:
                rc.staging_migration_guard("ameesh", str(self.repo), "a" * 40, paths)
        self.assertIn(self.PATH + ": missing carrier lot", str(caught.exception))

    def test_frozen_relaxation_requires_declaration_checksum_and_restore(self):
        self.put(self.PATH, RELAXATION)
        sha = self.commit("relaxation")
        with self.assertRaises(rc.ReleaseError) as caught:
            rc.staging_migration_guard("ameesh", str(self.repo), sha, [self.PATH])
        message = str(caught.exception)
        self.assertIn(self.PATH, message)
        self.assertIn("relaxation", message)
        self.assertIn("missing declaration for this checksum", message)

        checksum = hashlib.sha256(RELAXATION.encode()).hexdigest()
        self.put(self.RESTORE, "-- restore\n")
        self.policy({self.PATH: {"checksum": "0" * 64, "lot": 11044,
                                 "restore": self.RESTORE}})
        sha = self.git("rev-parse", "HEAD").strip()
        with self.assertRaises(rc.ReleaseError) as caught:
            rc.staging_migration_guard("ameesh", str(self.repo), sha, [self.PATH])
        self.assertIn("missing declaration for this checksum", str(caught.exception))

        self.policy({self.PATH: {"checksum": checksum, "lot": 11044,
                                 "restore": self.RESTORE}})
        sha = self.git("rev-parse", "HEAD").strip()
        allowed = rc.staging_migration_guard(
            "ameesh", str(self.repo), sha, [self.PATH])
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["files"][0]["classification"], "relaxation")

    def test_frozen_relaxation_with_declaration_needs_restore_file(self):
        self.put(self.PATH, RELAXATION)
        checksum = hashlib.sha256(RELAXATION.encode()).hexdigest()
        self.policy({self.PATH: {"checksum": checksum, "lot": 11044,
                                 "restore": self.RESTORE}})
        sha = self.git("rev-parse", "HEAD").strip()
        with self.assertRaises(rc.ReleaseError) as caught:
            rc.staging_migration_guard("ameesh", str(self.repo), sha, [self.PATH])
        self.assertIn("regular frozen file required", str(caught.exception))

        self.put(self.RESTORE, "  \n")
        sha = self.commit("empty restore")
        with self.assertRaises(rc.ReleaseError) as caught:
            rc.staging_migration_guard("ameesh", str(self.repo), sha, [self.PATH])
        self.assertIn("nonempty frozen *_restore.sql required", str(caught.exception))

    def test_pending_decision_counts_as_refusal_and_approved_sha256_is_bound(self):
        path = "src/ameesh/migrations/9001_drop.sql"
        self.put(path, DESTRUCTIVE)
        checksum = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
        self.policy({path: {"checksum": checksum, "lot": 11044, "decision": 42,
                            "approval_option": "a"}})
        sha = self.git("rev-parse", "HEAD").strip()
        view = {"id": 42, "state": "waiting_human", "project": "nexlink",
                "lot": 11044, "options": [{"key": "a", "label": "oui"}],
                "answer": {"option": "a", "text": "a"}}
        connection = FakeConnection()
        with mock.patch.object(decisions, "get", return_value=view):
            with self.assertRaises(rc.ReleaseError) as caught:
                rc.staging_migration_guard("nexlink", str(self.repo), sha, [path],
                                           cfg=object(), db=connection)
        message = str(caught.exception)
        self.assertIn(path, message)
        self.assertIn("decision #42 is not answered", message)
        self.assertIn("waiting_human", message)
        self.assertFalse(connection.closed)

        answered = dict(view, state="answered", created_ts=sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 60,
                        options=[{"key": "a", "label": "oui", "approved_sha256": checksum}])
        with mock.patch.object(decisions, "get", return_value=answered), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof", return_value=(True, "verified")):
            report = rc.staging_migration_guard(
                "nexlink", str(self.repo), sha, [path], cfg=object(), db=connection)
        self.assertTrue(report["allowed"])
        self.assertEqual(report["files"][0]["classification"], "destructive")
        self.assertEqual(report["files"][0]["checksum"], checksum)
        self.assertFalse(connection.closed)

        wrong = dict(answered, options=[
            {"key": "a", "label": "oui", "approved_sha256": "0" * 64}])
        with mock.patch.object(decisions, "get", return_value=wrong), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof", return_value=(True, "verified")):
            with self.assertRaises(rc.ReleaseError) as caught:
                rc.staging_migration_guard("nexlink", str(self.repo), sha, [path],
                                           cfg=object(), db=connection)
        self.assertIn(path, str(caught.exception))
        self.assertIn("0" * 64, str(caught.exception))
        self.assertIn(checksum, str(caught.exception))


class StagingPreflightSharedTests(unittest.TestCase):
    def setUp(self):
        self.project = rc.ProjectRelease("nexlink", "/repo", target="develop",
                                         model="nexlink")

    def test_preflight_delegates_to_the_shared_guard_once(self):
        required = {"hub": [{"version": 540, "name": "540_x", "checksum": "c" * 64}],
                    "content": [{"version": 540, "name": "540_x", "checksum": "c" * 64}]}
        report = {"allowed": True, "files": [
            {"path": "supabase/migrations/540_x.sql", "checksum": "c" * 64,
             "classification": "additive", "reasons": ["additive"]}]}
        cfg, db = object(), object()
        with mock.patch.object(rc, "staging_migration_guard", return_value=report) as guard:
            rows = nx.staging_migration_preflight(
                self.project, {"sha": "a" * 40}, required, cfg=cfg, db=db)
        guard.assert_called_once_with(
            "nexlink", "/repo", "a" * 40, ["supabase/migrations/540_x.sql"],
            cfg=cfg, db=db, allow_deferrals=True)
        self.assertEqual(rows, [{"path": "supabase/migrations/540_x.sql",
                                 "checksum": "c" * 64, "classification": "additive",
                                 "reasons": ["additive"], "warning": ""}])

    def test_empty_requirements_never_touch_the_guard(self):
        with mock.patch.object(rc, "staging_migration_guard") as guard:
            self.assertEqual(nx.staging_migration_preflight(
                self.project, {"sha": "a" * 40}, {}), [])
        guard.assert_not_called()


class NexlinkPreflightTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.project = rc.ProjectRelease("nexlink", str(self.repo), target="develop",
                                         model="nexlink")

    def test_refused_relaxation_raises_and_additive_passes(self):
        name = "supabase/migrations/796_relax.sql"
        self.put(name, RELAXATION)
        sha = self.commit("relaxation")
        pending = {"sha": sha, "main": self.base}
        required = nx.migration_requirements(self.project, sha, self.base)
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.staging_migration_preflight(self.project, pending, required)
        self.assertIn(name, str(caught.exception))
        self.assertIn("missing declaration", str(caught.exception))

        # The frozen tree is read, not a working copy.
        (self.repo / name).write_text(ADDITIVE)
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.staging_migration_preflight(self.project, pending, required)
        self.assertIn(name, str(caught.exception))

        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("additive tree")
        pending["sha"] = sha
        required = nx.migration_requirements(self.project, sha, self.base)
        rows = nx.staging_migration_preflight(self.project, pending, required)
        self.assertEqual({row["path"] for row in rows}, {name,
                         "supabase/migrations/798_new.sql"})
        self.assertTrue(all(row["classification"] == "additive" for row in rows))
        self.assertTrue(all(row["warning"] == "" for row in rows))


class NexlinkCompleteInventoryPreflightTests(GitFixture):
    """#11044: the guard sees the real pending staging inventory proven by the
    staging agent's complete snapshot, even when the migration already sits in
    `main` (outside the pinned-main Git delta)."""

    def setUp(self):
        super().setUp()
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")

    def test_refused_migration_already_in_main_is_guarded_before_tag(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": main, "version": "11ac",
                   "cutoff_at": 100}
        proof = make_proof(sha, rows={"hub": [], "content": []})
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]):
            with self.assertRaises(rc.ReleaseError) as caught:
                nx.handoff_preflight(self.project, pending,
                                     cfg=object(), db=object(), proof=proof)
        message = str(caught.exception)
        self.assertIn("supabase/migrations/796_relax.sql", message)
        self.assertIn("missing declaration", message)

    def test_inventory_rows_remove_applied_and_refuse_divergence(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        checksum = hashlib.sha256(RELAXATION.encode()).hexdigest()
        self.put("supabase/migrations/rollback/796_restore.sql", "-- restore\n")
        self.policy({"supabase/migrations/796_relax.sql": {
            "checksum": checksum, "lot": 11044,
            "restore": "supabase/migrations/rollback/796_restore.sql"}})
        sha = self.git("rev-parse", "HEAD").strip()
        applied = [{"version": 796, "name": "796_relax", "checksum": checksum}]
        self.assertEqual(
            nx.complete_inventory_requirements(
                self.project, sha, {"hub": applied, "content": applied}), {})
        with self.assertRaisesRegex(rc.ReleaseError, "divergence"):
            nx.complete_inventory_requirements(
                self.project, sha,
                {"hub": [{"version": 796, "name": "796_relax",
                          "checksum": "0" * 64}], "content": applied})

    def test_payload_and_attestation_use_the_same_pending_inventory(self):
        checksum = hashlib.sha256(RELAXATION.encode()).hexdigest()
        self.put("supabase/migrations/rollback/796_restore.sql", "-- restore\n")
        self.policy({"supabase/migrations/796_relax.sql": {
            "checksum": checksum, "lot": 11044,
            "restore": "supabase/migrations/rollback/796_restore.sql"}})
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        self.commit("main brings the declared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "version": "11ac", "cutoff_at": 100}
        proof = make_proof(sha, rows={"hub": [], "content": []})
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]):
            payload = nx.handoff_preflight(
                self.project, pending, cfg=object(), db=object(), proof=proof)
        self.assertEqual(payload["migration_inventory"], nx.INVENTORY_PROOF)
        self.assertEqual(payload["migration_sha"], sha)
        self.assertNotIn("migration_base", payload)
        self.assertEqual(payload["inventory_proof"], nx._proof_metadata(proof))
        self.assertNotIn("rows", payload["inventory_proof"])
        self.assertEqual({row["name"] for row in payload["migrations"]},
                         {"796_relax", "798_new"})
        self.assertEqual({row["path"] for row in payload["migration_safety"]},
                         {"supabase/migrations/796_relax.sql",
                          "supabase/migrations/798_new.sql"})
        # An attestation that omits the pending 796 migration is refused
        # before any run lookup.
        data = {"sha": sha,
                "runs": {workflow: index + 1 for index, workflow
                         in enumerate(nx.STAGING_WORKFLOWS)},
                "migrations": [{"target": target, "version": 798,
                                "checksum": hashlib.sha256(
                                    ADDITIVE.encode()).hexdigest()}
                               for target in ("hub", "content")]}
        verdict, why = nx.verify_attestation(
            self.project, dict(pending, handoff_preflight=payload), data)
        self.assertEqual(verdict, "reject")
        self.assertIn("migration 796_relax on content not attested", why)

    def test_handoff_preflight_without_complete_proof_refuses_before_tag(self):
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate")
        pending = {"sha": sha, "version": "11ac", "cutoff_at": 100}
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]), \
                mock.patch.object(nx, "read_inventory_proof", return_value=None):
            with self.assertRaisesRegex(
                    rc.ReleaseError,
                    "no complete staging inventory proof"):
                nx.handoff_preflight(self.project, pending,
                                     cfg=object(), db=object())

    def test_legacy_pinned_main_payload_is_not_a_staging_proof(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        self.commit("main")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": self.base, "version": "11ac",
                   "cutoff_at": 100,
                   "handoff_preflight": {
                       "migration_base": self.base, "migrations": [],
                       "migration_safety": [],
                       "staging_migration_guard": True,
                       "migration_inventory": "attested-anchor"}}
        verdict, why = nx.verify_attestation(
            self.project, pending, {"sha": sha, "runs": {}, "migrations": []},
            db=object())
        self.assertEqual(verdict, "reject")
        self.assertIn("no verified complete staging inventory proof", why)

    def test_without_handoff_the_live_ledger_is_the_pending_proof(self):
        project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink",
            github="acme/nexlink")
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": main}
        # The pinned-main delta contains only the additive 798; the live
        # staging ledger says nothing is applied, so 796 is pending too.
        self.assertEqual(
            {row["name"] for rows in nx.migration_requirements(
                project, sha, main).values() for row in rows},
            {"798_new"})
        calls = []

        def applied(where, target):
            calls.append(target)
            return set()
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]), \
                mock.patch.object(nx, "ledger_versions", side_effect=applied):
            with self.assertRaises(rc.ReleaseError) as caught:
                nx.handoff_preflight(project, pending,
                                     cfg=object(), db=object())
        self.assertIn("supabase/migrations/796_relax.sql", str(caught.exception))
        self.assertIn("missing declaration", str(caught.exception))
        self.assertEqual(sorted(calls), ["content", "hub"])


class NexlinkInventoryJournalTests(GitFixture):
    """Validation of the complete inventory proof read from the durable lot."""

    def setUp(self):
        super().setUp()
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")
        self.pending = {"sha": SHA, "version": "11ac", "cutoff_at": 100,
                        "main": self.base}

    def proof(self, events, now=1000):
        return nx._proof_from_events(self.project, self.pending, events, now=now)

    def test_valid_complete_proof_is_read_and_bound(self):
        rows = {"hub": [{"version": 2, "name": "2_b", "checksum": "b" * 64},
                        {"version": 1, "name": "1_a", "checksum": "a" * 64}],
                "content": [{"version": 1, "name": "1_a", "checksum": "a" * 64}]}
        events = [journal_request(1), journal_proof(2, rows=rows)]
        proof = self.proof(events)
        self.assertEqual(proof["sha"], SHA)
        self.assertEqual(proof["request_event"], 1)
        self.assertEqual(proof["snapshot_event"], 2)
        self.assertEqual(proof["requested_at"], 900)
        self.assertEqual(proof["taken_at"], 950)
        self.assertEqual(proof["targets"], nx.STAGING_DATABASES)
        self.assertEqual(proof["rows"]["hub"], [
            {"version": 1, "name": "1_a", "checksum": "a" * 64},
            {"version": 2, "name": "2_b", "checksum": "b" * 64}])
        self.assertEqual(sorted(nx._proof_metadata(proof)), [
            "cutoff_at", "digest", "project", "request_event", "requested_at",
            "schema", "sha", "snapshot_event", "taken_at", "targets", "version"])

    def test_absent_proof_returns_none_while_request_open(self):
        self.assertIsNone(self.proof([]))
        self.assertIsNone(self.proof([journal_request(1)]))

    def test_proof_from_another_author_is_never_trusted(self):
        self.assertIsNone(self.proof([
            journal_request(1),
            journal_proof(2, actor="intruder", tamper=lambda e: e.update(
                actor="intruder"))]))
        # An untrusted later note neither becomes proof nor supersedes it.
        valid = self.proof([
            journal_request(1), journal_proof(2),
            journal_proof(3, actor="intruder", tamper=lambda e: e.update(
                actor="intruder"))])
        self.assertEqual(valid["snapshot_event"], 2)

    def test_unreadable_authorized_proof_is_refused(self):
        bad = journal_proof(2)
        bad["evidence"] = {"schema": "other/1"}
        with self.assertRaisesRegex(rc.ReleaseError, "unreadable"):
            self.proof([journal_request(1), bad])
        no_evidence = journal_proof(2)
        del no_evidence["evidence"]
        with self.assertRaisesRegex(rc.ReleaseError, "unreadable"):
            self.proof([journal_request(1), no_evidence])
        wrong_kind = journal_request(2, actor="bureau")
        with self.assertRaisesRegex(rc.ReleaseError, "unreadable"):
            self.proof([journal_request(1), wrong_kind])

    def test_proof_missing_target_or_incomplete_or_bad_ref_is_refused(self):
        tampered = [
            lambda e: e["targets"].pop("content"),
            lambda e: e["targets"]["hub"].update(complete=False),
            lambda e: e["targets"]["hub"].update(project_ref="another-ref"),
            lambda e: e["targets"]["hub"].update(rows="not-a-list"),
            lambda e: e["targets"]["hub"].update(rows=[
                {"version": 1, "name": "1_a", "checksum": "a" * 64},
                {"version": 1, "name": "1_b", "checksum": "b" * 64}]),
            lambda e: e.update(digest="0" * 64),
        ]
        for change in tampered:
            with self.subTest(change=change):
                with self.assertRaises(rc.ReleaseError):
                    self.proof([journal_request(1),
                                journal_proof(2, tamper=change)])

    def test_proof_answering_wrong_request_or_sha_or_cutoff_is_refused(self):
        cases = [
            (journal_proof(2, request_event=99), "answers request"),
            (journal_proof(2, sha=OLD_SHA), "names candidate"),
            (journal_proof(2, cutoff_at=101), "another cutoff"),
        ]
        for proof, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(rc.ReleaseError, message):
                    self.proof([journal_request(1), proof])

    def test_proof_predating_request_or_stale_or_future_is_refused(self):
        predating = [journal_proof(1, created_ts=800),
                     journal_request(2, created_ts=900)]
        with self.assertRaisesRegex(rc.ReleaseError, "predates its request"):
            self.proof(predating)
        early = [journal_request(1, created_ts=900),
                 journal_proof(2, created_ts=899)]
        with self.assertRaisesRegex(rc.ReleaseError, "predates its request"):
            self.proof(early)
        with self.assertRaisesRegex(rc.ReleaseError, "stale"):
            self.proof([journal_request(1, created_ts=1),
                        journal_proof(2, created_ts=2)],
                       now=2 + nx.INVENTORY_MAX_AGE_S + 1)
        with self.assertRaisesRegex(rc.ReleaseError, "future"):
            self.proof([journal_request(1, created_ts=900),
                        journal_proof(2, created_ts=2000)], now=1000)

    def test_newer_proof_wins_and_later_request_or_bad_attempt_refuses(self):
        with self.assertRaisesRegex(rc.ReleaseError, "predates its request"):
            self.proof([journal_request(1), journal_proof(2),
                        journal_request(3, created_ts=960)])
        later = self.proof([journal_request(1), journal_proof(2),
                            journal_proof(3, created_ts=960)])
        self.assertEqual(later["snapshot_event"], 3)
        later_bad = journal_proof(3, created_ts=960)
        later_bad["evidence"] = {"schema": "other/1"}
        with self.assertRaisesRegex(rc.ReleaseError, "unreadable"):
            self.proof([journal_request(1), journal_proof(2), later_bad])

    def test_newer_request_for_another_candidate_is_not_answered_by_older(self):
        events = [journal_request(1),
                  journal_proof(2, request_event=1),
                  journal_request(3, sha=OLD_SHA, created_ts=970)]
        self.assertIsNone(self.proof(events))
        events = [journal_request(1),
                  journal_proof(2, request_event=1),
                  journal_request(3, cutoff_at=200, created_ts=970)]
        self.assertIsNone(self.proof(events))


class NexlinkInventoryProviderTests(GitFixture):
    """`inventory()` reads both staging ledgers and signs the complete proof."""

    def setUp(self):
        super().setUp()
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")
        self.sha = "a" * 40
        self.events = [journal_request(1, sha=self.sha)]
        self.appended = []
        self.ledger = {
            "hub": [{"version": 2, "name": "2_b", "checksum": "b" * 64},
                    {"version": 1, "name": "1_a", "checksum": "a" * 64}],
            "content": [{"version": 1, "name": "1_a", "checksum": "a" * 64}],
        }
        self.queries = []

        def append(db, lot_id, note, actor, evidence):
            event = {"id": 2 + len(self.appended), "work_item_id": lot_id,
                     "actor": actor, "note": note, "evidence": evidence,
                     "created_ts": 950.0}
            self.appended.append(event)
            self.events.append(event)
            return {"id": event["id"], "created_ts": 950.0}

        def ledger(project, target, sql):
            self.queries.append((target, sql))
            return list(self.ledger[target])

        self.started = []
        store = mock.Mock()
        store.work.mark_started.side_effect = (
            lambda agent, ids, note: self.started.append((agent, ids, note))
            or list(ids))

        for patcher in (
                mock.patch.object(storage, "of", return_value=store),
                mock.patch.object(work, "open_with_source",
                                  return_value={"id": 42, "state": "in_progress"}),
                mock.patch.object(work, "events_noted",
                                  side_effect=lambda db, lot, prefix:
                                  list(self.events)),
                mock.patch.object(nx, "_ledger_query", side_effect=ledger),
                mock.patch.object(nx, "_append_preflight_event",
                                  side_effect=append)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_inventory_reads_both_targets_and_records_bound_proof(self):
        result = nx.inventory(object(), self.project, version="11ac",
                              sha=self.sha, actor="bureau")
        self.assertEqual(result["lot"], 42)
        # The signed proof is the holder's measured start on the preflight
        # lot: the SLO step "ready -> started" stops counting (false P1
        # alerts on the 11fl and 11fn preflight lots).
        self.assertEqual(len(self.started), 1)
        agent, ids, note = self.started[0]
        self.assertEqual((agent, ids), ("bureau", [42]))
        self.assertTrue(note.startswith(estimates.START_NOTE))
        self.assertEqual(len(self.queries), 2)
        self.assertEqual([target for target, _sql in self.queries],
                         ["content", "hub"])
        self.assertTrue(all("public.schema_migrations" in sql
                            for _target, sql in self.queries))
        evidence = self.appended[0]["evidence"]
        self.assertEqual(evidence["schema"], nx.INVENTORY_SCHEMA)
        self.assertEqual((evidence["kind"], evidence["project"],
                          evidence["version"], evidence["sha"],
                          evidence["actor"], evidence["request_event"]),
                         ("inventory", "nexlink", "11ac", self.sha, "bureau", 1))
        self.assertEqual(evidence["cutoff_at"], 100.0)
        self.assertEqual(set(evidence["targets"]), {"hub", "content"})
        for target, entry in evidence["targets"].items():
            self.assertIs(entry["complete"], True)
            self.assertEqual(entry["project_ref"],
                             nx.STAGING_DATABASES[target])
        self.assertEqual(evidence["targets"]["hub"]["rows"], [
            {"version": 1, "name": "1_a", "checksum": "a" * 64},
            {"version": 2, "name": "2_b", "checksum": "b" * 64}])
        self.assertEqual(evidence["digest"],
                         nx._inventory_digest(evidence["targets"]))
        self.assertTrue(self.appended[0]["note"].startswith(
            nx.INVENTORY_PREFIX + "nexlink:11ac "))
        # The written event is immediately a valid proof for the cutoff.
        pending = {"sha": self.sha, "version": "11ac", "cutoff_at": 100}
        proof = nx._proof_from_events(self.project, pending, self.events,
                                      now=1000)
        self.assertEqual(proof["snapshot_event"], 2)

    def test_inventory_refuses_wrong_actor_missing_lot_request_and_ledger(self):
        with self.assertRaisesRegex(rc.ReleaseError, "signed by the staging agent"):
            nx.inventory(object(), self.project, version="11ac",
                         sha=self.sha, actor="someone")
        with mock.patch.object(work, "open_with_source", return_value=None):
            with self.assertRaisesRegex(rc.ReleaseError, "no open staging"):
                nx.inventory(object(), self.project, version="11ac",
                             sha=self.sha, actor="bureau")
        self.events.clear()
        with self.assertRaisesRegex(rc.ReleaseError, "no staging inventory request"):
            nx.inventory(object(), self.project, version="11ac",
                         sha=self.sha, actor="bureau")
        self.events.extend([journal_request(1, sha=self.sha),
                            journal_request(2, sha=OLD_SHA, created_ts=910)])
        with self.assertRaisesRegex(rc.ReleaseError, "latest staging inventory request"):
            nx.inventory(object(), self.project, version="11ac",
                         sha=self.sha, actor="bureau")
        self.appended.clear()
        self.ledger["hub"] = [{"version": 1, "name": "1_a", "checksum": "a" * 64}]
        self.events[:] = [journal_request(1, sha=self.sha)]
        with mock.patch.object(nx, "_ledger_query",
                               return_value=[{"version": "x", "name": "n",
                                              "checksum": "c"}]):
            with self.assertRaisesRegex(rc.ReleaseError, "malformed"):
                nx.inventory(object(), self.project, version="11ac",
                             sha=self.sha, actor="bureau")
        self.assertEqual(self.appended, [])


class NexlinkAcquireProofTests(unittest.TestCase):
    """The cutoff's request/read loop on its durable preflight lot."""

    def setUp(self):
        self.project = rc.ProjectRelease(
            "nexlink", "/repo", target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")
        self.pending = {"sha": SHA, "version": "11ac", "cutoff_at": 100,
                        "label": "11:00", "main": "c" * 40}
        self.events = []
        self.announcements = []
        self.saves = []
        self.next_id = 1

        def announce(cfg, db, project, body, report, **kwargs):
            self.announcements.append((body, report, kwargs))
            return {"bureau": True}

        def write_request(db, project, pending, *, lot_id=None):
            self.next_id = max([row["id"] for row in self.events], default=0) + 1
            event = journal_request(self.next_id, sha=pending["sha"],
                                    version=pending["version"],
                                    cutoff_at=pending["cutoff_at"],
                                    created_ts=1000 + self.next_id)
            self.next_id += 1
            self.events.append(event)
            return dict(event, created_ts=event["created_ts"])

        self.write = write_request
        for patcher in (
                mock.patch.object(nx, "_announce", side_effect=announce),
                mock.patch.object(nx, "open_preflight_lot", return_value=90),
                mock.patch.object(nx, "write_inventory_request",
                                  side_effect=write_request)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def save(self):
        self.saves.append(dict(self.pending))

    def acquire(self, *, lot=90, now=1000):
        with mock.patch.object(nx, "_preflight_lot_events",
                               return_value=(lot, list(self.events))):
            return nx.acquire_inventory_proof(
                object(), object(), self.project, self.pending,
                now=now, save=self.save)

    def test_acquire_requests_once_announces_and_waits(self):
        self.assertEqual(self.acquire(), {"waiting": True})
        state = self.pending["inventory_request"]
        self.assertEqual((state["event"], state["lot"], state["sha"]),
                         (1, 90, SHA))
        self.assertEqual(self.pending["preflight_lot"], 90)
        self.assertTrue(state["reported"])
        self.assertEqual(len(self.events), 1)
        body, _report, kwargs = self.announcements[0]
        self.assertIn("ameesh release inventory --project nexlink --version 11ac "
                      "--sha " + SHA, body)
        self.assertIn("lecture seule", body)
        self.assertIn("aucune migration staging ne doit changer entre la lecture "
                      "et le tag", body)
        self.assertEqual((kwargs["urgent"], kwargs["info"], kwargs["also"]),
                         (False, True, ("bureau",)))
        # Next tick with the same open request neither duplicates the request
        # nor re-announces it.
        self.assertEqual(self.acquire(now=1010), {"waiting": True})
        self.assertEqual(len(self.events), 1)
        self.assertEqual(len(self.announcements), 1)
        # Timeout warns once, urgently, without writing a second request.
        self.assertEqual(self.acquire(
            now=1000 + nx.INVENTORY_TIMEOUT_S + 1), {"waiting": True})
        self.assertEqual(len(self.announcements), 2)
        self.assertTrue(self.announcements[1][2]["urgent"])
        self.assertIn("toujours absente", self.announcements[1][0])
        self.assertEqual(len(self.events), 1)
        self.acquire(now=1000 + nx.INVENTORY_TIMEOUT_S + 2)
        self.assertEqual(len(self.announcements), 2)

    def test_acquire_returns_valid_proof_and_saves_sha(self):
        self.events[:] = [journal_request(1), journal_proof(2)]
        result = self.acquire(now=1000)
        proof = result["proof"]
        self.assertEqual(proof["snapshot_event"], 2)
        self.assertEqual(self.pending["inventory_proof_sha"], SHA)
        self.assertEqual(self.pending["preflight_lot"], 90)
        self.assertTrue(self.saves)

    def test_acquire_refuses_invalid_authorized_proof(self):
        self.events[:] = [journal_request(1),
                          journal_proof(2, tamper=lambda e: e.update(
                              digest="0" * 64))]
        with self.assertRaisesRegex(rc.ReleaseError, "digest"):
            self.acquire(now=1000)
        self.assertEqual(len(self.events), 2)

    def test_request_retried_until_delivered(self):
        delivery = iter([{}, {"bureau": True}])
        with mock.patch.object(nx, "_announce",
                               side_effect=lambda *a, **k: next(delivery)):
            self.acquire(now=1000)
        self.assertFalse(self.pending["inventory_request"]["reported"])
        self.assertEqual(len(self.events), 1)
        with mock.patch.object(nx, "_announce",
                               side_effect=lambda *a, **k: {"bureau": True}):
            self.acquire(now=1010)
        self.assertTrue(self.pending["inventory_request"]["reported"])
        self.assertEqual(len(self.events), 1)

    def test_latest_request_for_other_candidate_gets_a_new_request(self):
        self.events[:] = [journal_request(1, sha=OLD_SHA)]
        self.assertEqual(self.acquire(now=1000), {"waiting": True})
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[-1]["evidence"]["sha"], SHA)
        self.assertEqual(self.pending["inventory_request"]["event"], 2)


class NexlinkExecuteGuardTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        self.sha = self.commit("relaxation")
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=temp.name)
        self.db = object()
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", github="acme/nexlink",
            model="nexlink", staging_handoff="bureau", attestation_timeout_s=3600)
        self.pending = dict(
            sha=self.sha, main=self.base, base=self.base, tag="release-11at",
            version="11at", cutoff_at=100, label="11:00",
            integration="integration/release-11at", empty=False,
            ci_max_inflight=3, ci_parts=[{"workflow": "backend-suite.yml"}])
        self.announcements = []
        patches = [
            mock.patch.object(rc, "compiled_rules",
                              return_value=(object(), types.SimpleNamespace(commit="d" * 40))),
            mock.patch.object(rc, "cutoff_slot",
                              side_effect=lambda rules, now: (100, "23:00")),
            mock.patch.object(rc, "fetch"),
            mock.patch.object(rc, "write_report", return_value="report.json"),
            mock.patch.object(rc, "canonical_handoff",
                              side_effect=lambda cfg, db, name: name),
            mock.patch.object(nx, "ensure_ref"),
            mock.patch.object(nx, "release_tags", return_value={}),
            mock.patch.object(nx, "staging_jobs", return_value=["deploy"]),
            mock.patch.object(nx, "drop_abandoned"),
            mock.patch.object(nx, "workflow_step", return_value=True),
            mock.patch.object(nx, "publish", return_value="https://example/pr/1"),
            mock.patch.object(nx, "_announce",
                              side_effect=lambda cfg, db, project, body, report, **kw:
                              self.announcements.append((body, report))),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def save_pending(self, extra=None):
        pending = dict(self.pending)
        if extra:
            pending.update(extra)
        rc.save_state(self.cfg, {"schema": rc.SCHEMA, "projects": {
            "nexlink": {"pending_nexlink": pending}}})

    def test_missing_or_legacy_preflight_requests_proof_and_never_tags(self):
        legacy = {"migrations": [], "migration_safety": [],
                  "staging_migration_guard": True, "migration_base": self.base}
        for stored in (None, legacy):
            with self.subTest(legacy=stored is not None):
                self.save_pending({"handoff_preflight": stored} if stored else None)
                self.announcements.clear()
                with mock.patch.object(nx, "acquire_inventory_proof",
                                       return_value={"waiting": True}) as acquire, \
                     mock.patch.object(rc, "staging_migration_guard") as guard, \
                     mock.patch.object(nx, "publish") as publish:
                    report = nx.execute(self.cfg, self.db, self.project, now=1000)
                self.assertEqual(report["result"], "waiting-inventory")
                acquire.assert_called_once()
                publish.assert_not_called()
                guard.assert_not_called()
                slot = rc.load_state(self.cfg)["projects"]["nexlink"]
                self.assertIn("pending_nexlink", slot)
                self.assertNotEqual(slot.get("last_result"), "refused-preflight")

    def test_invalid_or_stale_proof_refuses_and_closes_before_publish(self):
        self.save_pending({"preflight_lot": 90})
        refusal = rc.ReleaseError(
            "staging inventory proof is stale: read 4000 s before the tag "
            "(max 3600 s)")
        with mock.patch.object(nx, "acquire_inventory_proof",
                               side_effect=refusal), \
             mock.patch.object(rc, "staging_migration_guard") as guard, \
             mock.patch.object(nx, "publish") as publish, \
             mock.patch.object(work, "_close") as close:
            with self.assertRaisesRegex(
                    rc.ReleaseError,
                    "staging inventory proof is stale"):
                nx.execute(self.cfg, self.db, self.project, now=5000)
        publish.assert_not_called()
        guard.assert_not_called()
        close.assert_called_once()
        self.assertEqual(close.call_args.args[1], 90)
        self.assertTrue(close.call_args.kwargs["release_preflight"])
        slot = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertNotIn("pending_nexlink", slot)
        self.assertEqual(slot["last_result"], "refused-preflight")
        self.assertEqual(len(self.announcements), 1)
        body = self.announcements[0][0]
        self.assertIn("refusée avant le tag", body)
        self.assertIn("stale", body)
        self.assertIn("--force", body)

    def test_refused_migration_closes_before_publish_and_names_the_refusal(self):
        refusal = rc.ReleaseError(
            "staging migrations refused before tag: supabase/migrations/796_relax.sql: "
            "relaxation (x); missing declaration for this checksum")
        proof = make_proof(self.sha, version="11at", rows={"hub": [], "content": []})
        for stored in (None, {"migrations": [], "migration_safety": []}):
            with self.subTest(stored=stored is not None):
                self.save_pending({"handoff_preflight": stored} if stored else None)
                self.announcements.clear()
                with mock.patch.object(nx, "acquire_inventory_proof",
                                       return_value={"proof": proof}), \
                     mock.patch.object(rc, "staging_migration_guard",
                                       side_effect=refusal) as guard, \
                     mock.patch.object(nx, "publish") as publish:
                    with self.assertRaisesRegex(
                            rc.ReleaseError,
                            "staging migrations refused before tag"):
                        nx.execute(self.cfg, self.db, self.project, now=1000)
                publish.assert_not_called()
                guard.assert_called_once()
                args, kwargs = guard.call_args
                self.assertEqual(args, (
                    "nexlink", str(self.repo), self.sha,
                    ["supabase/migrations/796_relax.sql"]))
                self.assertIs(kwargs["cfg"], self.cfg)
                self.assertIs(kwargs["db"], self.db)
                slot = rc.load_state(self.cfg)["projects"]["nexlink"]
                self.assertNotIn("pending_nexlink", slot)
                self.assertEqual((slot["last_result"], slot["last_cutoff"]),
                                 ("refused-preflight", 100))
                self.assertEqual(len(self.announcements), 1)
                body = self.announcements[0][0]
                self.assertIn("refusée avant le tag", body)
                self.assertIn("796_relax", body)
                self.assertIn("missing declaration", body)
                self.assertIn("--force", body)

    def test_valid_proof_publishes_and_stores_complete_inventory_payload(self):
        self.save_pending()
        proof = make_proof(self.sha, version="11at", rows={"hub": [], "content": []})
        report = {"allowed": True, "files": [
            {"path": "supabase/migrations/796_relax.sql", "checksum": "c" * 64,
             "classification": "additive", "reasons": ["additive"]}]}
        with mock.patch.object(nx, "acquire_inventory_proof",
                               return_value={"proof": proof}), \
             mock.patch.object(rc, "staging_migration_guard",
                               return_value=report) as guard, \
             mock.patch.object(nx, "_handoff_open",
                               side_effect=lambda cfg, db, project, pending, now, save:
                               dict(pending, result="waiting-attestation")) as handoff, \
             mock.patch.object(nx, "publish", return_value="https://example/pr/1") as publish:
            result = nx.execute(self.cfg, self.db, self.project, now=1000)
        self.assertEqual(result["result"], "waiting-attestation")
        publish.assert_called_once()
        handoff.assert_called_once()
        guard.assert_called_once()
        stored = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        payload = stored["handoff_preflight"]
        self.assertEqual(payload["migration_inventory"], nx.INVENTORY_PROOF)
        self.assertEqual(payload["migration_sha"], self.sha)
        self.assertEqual(payload["inventory_proof"], nx._proof_metadata(proof))
        self.assertEqual(payload["migrations"], [
            {"target": "content", "version": 796, "name": "796_relax",
             "checksum": hashlib.sha256(RELAXATION.encode()).hexdigest()},
            {"target": "hub", "version": 796, "name": "796_relax",
             "checksum": hashlib.sha256(RELAXATION.encode()).hexdigest()}])


class CoreInventoryCommandTests(unittest.TestCase):
    def setUp(self):
        from ameesh import release
        self.release = release
        self.project = rc.ProjectRelease(
            "nexlink", "/repo", target="develop", model="nexlink",
            staging_handoff="bureau")
        self.args = types.SimpleNamespace(project="nexlink", version="11ac",
                                          sha="a" * 40)

    def run_inventory(self, args=None, *, binding=None, result=None,
                      projects=None):
        from ameesh import identity
        args = args or self.args
        binding = binding or types.SimpleNamespace(ok=True, name="bureau", reason="")
        result = result or {"lot": 90, "id": 3, "targets": {
            "hub": {"rows": [{"version": 1}]},
            "content": {"rows": []}}}
        projects = {"nexlink": self.project} if projects is None else projects
        with mock.patch("ameesh.db.open_db"), \
                mock.patch.object(identity, "resolve_binding", return_value=binding), \
                mock.patch.object(rc, "projects", return_value=projects), \
                mock.patch.object(rc, "canonical_handoff", return_value="bureau"), \
                mock.patch.object(nx, "inventory", return_value=result) as inventory, \
                mock.patch("builtins.print"):
            status = self.release._inventory(object(), args)
        return status, inventory

    def test_inventory_is_signed_by_the_bound_staging_agent(self):
        status, inventory = self.run_inventory()
        self.assertEqual(status, 0)
        db, project, kwargs = inventory.call_args.args[0], \
            inventory.call_args.args[1], inventory.call_args.kwargs
        self.assertEqual(kwargs, {"version": "11ac", "sha": "a" * 40,
                                  "actor": "bureau"})
        self.assertEqual(project.staging_handoff, "bureau")
        self.assertIsNotNone(db)

    def test_inventory_refuses_unbound_wrong_actor_bad_sha_and_no_handoff(self):
        status, inventory = self.run_inventory(
            binding=types.SimpleNamespace(ok=False, name="", reason="unbound"))
        self.assertEqual(status, 1)
        inventory.assert_not_called()
        status, inventory = self.run_inventory(
            binding=types.SimpleNamespace(ok=True, name="intruder", reason=""))
        self.assertEqual(status, 1)
        inventory.assert_not_called()
        status, inventory = self.run_inventory(types.SimpleNamespace(
            project="nexlink", version="11ac", sha="abc"))
        self.assertEqual(status, 1)
        inventory.assert_not_called()
        status, inventory = self.run_inventory(
            projects={"nexlink": rc.ProjectRelease(
                "nexlink", "/repo", target="develop", model="nexlink")})
        self.assertEqual(status, 1)
        inventory.assert_not_called()

    def test_reserved_inventory_notes_refused_by_work_note(self):
        with mock.patch.object(work, "get", return_value={"id": 1, "state": "intake"}):
            for text in (
                    journal_request(1)["note"],
                    journal_proof(2)["note"]):
                with self.assertRaisesRegex(work.WorkError, "reserved"):
                    work.note(object(), 1, text, actor="bureau")


class CoreCutoffStagingGuardTests(ReleaseFixtureMixin, unittest.TestCase):
    def advance(self, path, text, message):
        self.write(path, text)
        self.head = self.commit(message)
        self.git(self.seed, "push", "-q", "origin", "main")

    def test_refused_migration_prevents_tag_staging_and_returns_main(self):
        self.advance("src/ameesh/migrations/0499_relax.sql", RELAXATION,
                     "undeclared relaxation")
        report = self.execute()
        self.assertEqual(report["result"], "refused-staging-migrations", report)
        deviations = " ".join(report["deviations"])
        self.assertIn("0499_relax.sql", deviations)
        self.assertIn("missing declaration", deviations)
        self.assertEqual(self.git(self.clone, "tag", "--list"), "v1.11.7")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"), self.head)
        self.assertTrue(Path(report["report_path"]).exists())
        state = rc.load_state(self.cfg)["projects"]["ameesh"]
        self.assertEqual(state["last_result"], "refused-staging-migrations")
        self.assertEqual(state["last_cutoff"], _paris(11))

    def test_additive_migration_still_releases_normally(self):
        self.advance("src/ameesh/migrations/0499_new.sql", ADDITIVE,
                     "additive migration")
        report = self.execute()
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         report["release_sha"])
        self.assertIn(report["tag"], self.git(self.clone, "tag", "--list").split())


if __name__ == "__main__":
    unittest.main()

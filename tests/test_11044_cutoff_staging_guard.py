# SPDX-License-Identifier: AGPL-3.0-only
"""#11044: the release cutoff evaluates the staging-migration guard before tagging.

The guard is the applicator's single `staging_migrations.check_inventory` on
the frozen candidate tree: declarations, checksums, restores, trigger fields
and signed decisions (including `approved_sha256`). A pending decision is a
refusal. Both the generic semver cutoff and the Nexlink preflight/retag path
refuse before any tag, naming the refused migration and what is missing.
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
from ameesh import release_cutoff as rc
from ameesh import staging_migrations as sm
from ameesh.db import DbError
from ameesh.modules.nexlink import release as nx
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris


RELAXATION = "ALTER TABLE public.commands DROP CONSTRAINT fk;\n"
DESTRUCTIVE = "DROP TABLE legacy;\n"
ADDITIVE = "CREATE TABLE fresh (id integer);\n"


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
            cfg=cfg, db=db)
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


class NexlinkPendingInventoryTests(GitFixture):
    """#11044 B cx2: the guard sees migrations pending on staging even when
    they already sit in `main` (outside the pinned-main Git delta)."""

    def setUp(self):
        super().setUp()
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")
        self.anchor = self.base
        self.note = {
            "id": 7, "actor": "bureau",
            "note": nx.attestation_text(
                "nexlink", "11ab", sha=self.anchor,
                runs={workflow: index + 1 for index, workflow
                      in enumerate(nx.STAGING_WORKFLOWS)},
                migrations=[]),
            "evidence": {"schema": nx.DECISION_SCHEMA, "kind": "attested",
                         "project": "nexlink", "version": "11ab",
                         "actor": "bureau"}}

    def anchor_mocks(self, tags, lots_for=None, note=None):
        from ameesh import work
        lots_for = lots_for or (lambda source: [{"id": 42, "state": "closed"}])
        stack = [
            mock.patch.object(nx, "staging_jobs", return_value=["deploy"]),
            mock.patch.object(nx, "release_tags", return_value=tags),
            mock.patch.object(work, "with_source",
                              side_effect=lambda db, source: lots_for(source)),
            mock.patch.object(work, "events_noted",
                              return_value=[note or self.note]),
        ]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_refused_migration_already_in_main_is_guarded_before_tag(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": main, "version": "11ac"}
        self.assertEqual(
            set(nx.migration_requirements(self.project, sha, main)),
            {"hub", "content"})
        self.assertEqual(
            [row["name"] for rows in nx.migration_requirements(
                self.project, sha, main).values() for row in rows],
            ["798_new", "798_new"])
        self.anchor_mocks({"11ab": self.anchor})
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.handoff_preflight(self.project, pending, cfg=object(), db=object())
        message = str(caught.exception)
        self.assertIn("supabase/migrations/796_relax.sql", message)
        self.assertIn("missing declaration", message)

    def test_payload_and_attestation_use_the_same_pending_inventory(self):
        checksum = hashlib.sha256(RELAXATION.encode()).hexdigest()
        self.put("supabase/migrations/rollback/796_restore.sql", "-- restore\n")
        self.policy({"supabase/migrations/796_relax.sql": {
            "checksum": checksum, "lot": 11044,
            "restore": "supabase/migrations/rollback/796_restore.sql"}})
        anchor = self.git("rev-parse", "HEAD").strip()
        self.note = dict(self.note, note=nx.attestation_text(
            "nexlink", "11ab", sha=anchor,
            runs={workflow: index + 1 for index, workflow
                  in enumerate(nx.STAGING_WORKFLOWS)},
            migrations=[]))
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings the declared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": main, "version": "11ac"}
        self.anchor_mocks({"11ab": anchor})
        payload = nx.handoff_preflight(self.project, pending,
                                       cfg=object(), db=object())
        self.assertEqual(payload["migration_base"], anchor)
        self.assertEqual({row["name"] for row in payload["migrations"]},
                         {"796_relax", "798_new"})
        self.assertEqual({row["path"] for row in payload["migration_safety"]},
                         {"supabase/migrations/796_relax.sql",
                          "supabase/migrations/798_new.sql"})
        # An attestation that only lists the main-delta migration omits the
        # pending one and is refused before any run lookup.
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
        self.assertIn("migration 796_relax on hub not attested", why)

    def test_newest_tag_without_accepted_attestation_is_skipped(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("unattested release candidate")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate")
        pending = {"sha": sha, "main": main, "version": "11ad"}
        self.anchor_mocks(
            {"11ac": main, "11ab": self.anchor},
            lots_for=lambda source: ([{"id": 42, "state": "closed"}]
                                     if source.endswith(":11ab") else []))
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.handoff_preflight(self.project, pending, cfg=object(), db=object())
        self.assertIn("supabase/migrations/796_relax.sql", str(caught.exception))

    def test_open_attestation_lot_is_not_a_staging_proof(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate")
        pending = {"sha": sha, "main": main, "version": "11ac"}
        self.anchor_mocks(
            {"11ab": self.anchor},
            lots_for=lambda source: [{"id": 42, "state": "intake"}])
        # No accepted proof: main does not prove staging state, so the cutoff
        # refuses before tag instead of falling back to the pinned-main delta.
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.handoff_preflight(self.project, pending,
                                 cfg=object(), db=object())
        self.assertIn("no verified staging inventory anchor",
                      str(caught.exception))

    def test_no_anchor_refuses_before_tag_even_with_refused_migration_in_main(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate")
        pending = {"sha": sha, "main": main, "version": "11ac"}
        self.anchor_mocks({}, lots_for=lambda source: [])
        with self.assertRaises(rc.ReleaseError) as caught:
            nx.handoff_preflight(self.project, pending,
                                 cfg=object(), db=object())
        self.assertIn("no verified staging inventory anchor",
                      str(caught.exception))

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

    def test_legacy_pinned_main_payload_is_not_a_staging_proof(self):
        self.put("supabase/migrations/796_relax.sql", RELAXATION)
        main = self.commit("main brings an undeclared relaxation")
        self.put("supabase/migrations/798_new.sql", ADDITIVE)
        sha = self.commit("candidate adds another migration")
        pending = {"sha": sha, "main": main, "version": "11ac",
                   "handoff_preflight": {
                       "migration_base": main, "migrations": [],
                       "migration_safety": [],
                       "staging_migration_guard": True}}
        self.anchor_mocks({}, lots_for=lambda source: [])
        verdict, why = nx.verify_attestation(
            self.project, pending, {"sha": sha, "runs": {}, "migrations": []},
            db=object())
        self.assertEqual(verdict, "reject")
        self.assertIn("no verified staging inventory anchor", why)

    def test_attested_anchor_fetches_a_tag_commit_missing_locally(self):
        pending = {"sha": self.base, "main": self.base, "version": "11ac"}
        calls = []

        def git(repo, *args, **kwargs):
            calls.append(args)
            if args[0] == "cat-file":
                missing = sum(1 for row in calls if row[0] == "cat-file") == 1
                return types.SimpleNamespace(returncode=1 if missing else 0,
                                             stdout="", stderr="")
            if args[0] == "fetch":
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(args)

        with mock.patch.object(nx, "release_tags",
                               return_value={"11ab": "a" * 40}), \
             mock.patch.object(nx, "_authentic_attested_release",
                               return_value=True), \
             mock.patch.object(rc, "_git", side_effect=git):
            self.assertEqual(
                nx.attested_staging_anchor(self.project, pending, db=object()),
                "a" * 40)
        self.assertIn(("fetch", "--no-tags", "origin",
                       "refs/tags/release-11ab"), calls)

    def test_attested_anchor_fetch_failure_stays_transient(self):
        pending = {"sha": self.base, "main": self.base, "version": "11ac"}

        def git(repo, *args, **kwargs):
            if args[0] == "cat-file":
                return types.SimpleNamespace(returncode=1, stdout="", stderr="")
            if args[0] == "fetch":
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="network down")
            raise AssertionError(args)

        with mock.patch.object(nx, "release_tags",
                               return_value={"11ab": "a" * 40}), \
             mock.patch.object(rc, "_git", side_effect=git):
            with self.assertRaises(rc.TransientReleaseError) as caught:
                nx.attested_staging_anchor(self.project, pending, db=object())
        self.assertIn("network down", str(caught.exception))


class NexlinkHandoffGuardTests(unittest.TestCase):
    def setUp(self):
        self.project = rc.ProjectRelease("nexlink", "/repo", target="develop",
                                         github="acme/nexlink", model="nexlink",
                                         staging_handoff="bureau")
        self.pending = {"sha": "a" * 40, "main": "b" * 40}
        anchor = mock.patch.object(nx, "attested_staging_anchor",
                                   return_value=self.pending["main"])
        anchor.start()
        self.addCleanup(anchor.stop)
        self.required = {"hub": [{"version": 796, "name": "796_relax",
                                  "checksum": "c" * 64}]}
        self.report = {"allowed": True, "files": [
            {"path": "supabase/migrations/796_relax.sql", "checksum": "c" * 64,
             "classification": "additive", "reasons": ["additive"]}]}

    def test_handoff_preflight_guards_and_marks_the_payload(self):
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]), \
             mock.patch.object(nx, "migration_requirements", return_value=self.required), \
             mock.patch.object(rc, "staging_migration_guard",
                               return_value=self.report) as guard:
            payload = nx.handoff_preflight(self.project, self.pending,
                                           cfg="cfg", db="db")
        guard.assert_called_once_with(
            "nexlink", "/repo", "a" * 40, ["supabase/migrations/796_relax.sql"],
            cfg="cfg", db="db")
        self.assertTrue(payload["staging_migration_guard"])
        self.assertEqual(payload["migrations"], [
            {"target": "hub", "version": 796, "name": "796_relax",
             "checksum": "c" * 64}])
        self.assertEqual(payload["migration_safety"][0]["warning"], "")
        self.assertEqual(payload["migration_safety"][0]["classification"], "additive")

    def test_handoff_preflight_propagates_refusal_before_tag(self):
        refusal = rc.ReleaseError(
            "staging migrations refused before tag: supabase/migrations/796_relax.sql: "
            "relaxation (x); missing declaration for this checksum")
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]), \
             mock.patch.object(nx, "migration_requirements", return_value=self.required), \
             mock.patch.object(rc, "staging_migration_guard", side_effect=refusal):
            with self.assertRaises(rc.ReleaseError) as caught:
                nx.handoff_preflight(self.project, self.pending, cfg="cfg", db="db")
        self.assertIn("796_relax.sql", str(caught.exception))
        self.assertIn("missing declaration", str(caught.exception))


class NexlinkExecuteGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=temp.name)
        self.db = object()
        self.project = rc.ProjectRelease(
            "nexlink", "/unused", target="develop", github="acme/nexlink",
            model="nexlink", staging_handoff="bureau", attestation_timeout_s=3600)
        self.pending = dict(
            sha="a" * 40, main="b" * 40, base="c" * 40, tag="release-11at",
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
            mock.patch.object(nx, "attested_staging_anchor", return_value="b" * 40),
            mock.patch.object(nx, "drop_abandoned"),
            mock.patch.object(nx, "migration_requirements", return_value={
                "hub": [{"version": 796, "name": "796_relax",
                         "checksum": "c" * 64}]}),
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

    def test_missing_anchor_refuses_before_publish_even_with_legacy_payload(self):
        for stored in (None, {"migrations": [], "migration_safety": [],
                              "staging_migration_guard": True,
                              "migration_base": "b" * 40}):
            with self.subTest(legacy=stored is not None):
                self.save_pending({"handoff_preflight": stored} if stored else None)
                self.announcements.clear()
                with mock.patch.object(nx, "workflow_step", return_value=True), \
                     mock.patch.object(nx, "attested_staging_anchor",
                                       return_value=None), \
                     mock.patch.object(nx, "publish") as publish, \
                     mock.patch.object(rc, "staging_migration_guard") as guard:
                    with self.assertRaisesRegex(
                            rc.ReleaseError,
                            "no verified staging inventory anchor"):
                        nx.execute(self.cfg, self.db, self.project, now=1000)
                publish.assert_not_called()
                guard.assert_not_called()
                slot = rc.load_state(self.cfg)["projects"]["nexlink"]
                self.assertNotIn("pending_nexlink", slot)
                self.assertEqual(slot["last_result"], "refused-preflight")

    def test_refused_migration_closes_before_publish_and_names_the_refusal(self):
        refusal = rc.ReleaseError(
            "staging migrations refused before tag: supabase/migrations/796_relax.sql: "
            "relaxation (x); missing declaration for this checksum")
        for stored in (None, {"migrations": [], "migration_safety": []}):
            with self.subTest(stored=stored is not None):
                self.save_pending({"handoff_preflight": stored} if stored else None)
                self.announcements.clear()
                with mock.patch.object(nx, "workflow_step", return_value=True), \
                     mock.patch.object(nx, "publish") as publish, \
                     mock.patch.object(rc, "staging_migration_guard",
                                       side_effect=refusal) as guard:
                    with self.assertRaisesRegex(rc.ReleaseError,
                                                "staging migrations refused before tag"):
                        nx.execute(self.cfg, self.db, self.project, now=1000)
                publish.assert_not_called()
                guard.assert_called_once()
                args, kwargs = guard.call_args
                self.assertEqual(args, (
                    "nexlink", "/unused", "a" * 40,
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

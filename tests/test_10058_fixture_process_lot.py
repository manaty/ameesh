# SPDX-License-Identifier: AGPL-3.0-only
"""#10058 (manaty/ameesh#7299): a Process lot prepared by the public fixture.

A consumer needs a lot pinned on its Pipeline card, sometimes at a stage past
the initial one, to test its own guards.  ``work add`` alone leaves the lot
without a workflow (``workflow-absent``), and ``transfer_revision`` is the
path of a *later* revision, behind the exact approval.  The documented
sequence is ``canon`` + ``canon sync`` + ``work add`` + ``module <name>
adopt``; ``Fixture.process_lot`` runs it and, for a non-initial stage, places
the pinned lot at that stage on the disposable database only.

The boundary tests run without a database.  The database test proves: the
initial sequence pins the lot; a non-initial stage is prepared, then a real
transition is accepted, replayed from a second connection (another process)
and a refused command leaves state and version alone; a transfer without the
exact approval stays ``verifier-refused``; no replacement verifier appears;
the consumer's own database is never written; database and root are gone
after ``close()``.
"""
from __future__ import annotations

import json
import os
import unittest
import uuid
from importlib import util
from unittest import mock

from tests import support  # isolate host config before product imports
from tests.test_7701_public_fixture import (ADMIN, DATABASE_NAME, WITNESS_FILE,
                                            bench_can_create_database, psql)
from ameesh import config as config_mod
from ameesh import pipeline_cli, process_registry, process_verifiers
from ameesh.public import _fixture_process as process_mod
from ameesh.public import fixture as fixture_mod

SECRET_DSN = "postgresql://witness:s3cr3t@127.0.0.1:1/consumer"


def _witness():
    """The external witness module, for its consumer canon."""
    spec = util.spec_from_file_location("fixture_witness_10058", WITNESS_FILE)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WITNESS = _witness()


class ProcessLotBoundaryTest(unittest.TestCase):
    """Refusals of ``process_lot`` before any database."""

    def setUp(self):
        self.fixture = fixture_mod.Fixture(SECRET_DSN)

    def call(self, **overrides):
        options = {"project": "witness", "assignee": "orchestre", "lot_type": "docs"}
        options.update(overrides)
        module = options.pop("module", "witness-delivery")
        return self.fixture.process_lot(module, **options)

    def test_the_report_schema_is_published(self):
        self.assertEqual(fixture_mod.PROCESS_LOT_SCHEMA, "ameesh-fixture-process-lot/1")
        self.assertEqual(fixture_mod.PROCESS_LOT_SCHEMA, process_mod.REPORT_SCHEMA)

    def test_an_uncreated_fixture_refuses(self):
        with self.assertRaises(fixture_mod.FixtureRefused):
            self.call()

    def test_non_plain_names_are_refused_before_any_command(self):
        self.fixture._created = True
        cases = ({"module": "x;drop"}, {"module": ""}, {"project": "a b"},
                 {"assignee": "../agent"}, {"lot_type": "--json"}, {"lot_type": None},
                 {"stage": "-to"}, {"stage": "a'b"}, {"title": ""},
                 {"title": "two\nlines"}, {"title": "--json"})
        with mock.patch.object(process_mod, "prepare") as prepare:
            for case in cases:
                with self.subTest(case=case), \
                        self.assertRaises(fixture_mod.FixtureRefused):
                    self.call(**case)
            prepare.assert_not_called()


@unittest.skipUnless(support.REQUIRE_DB, "banc Postgres requis (AMEESH_REQUIRE_DB=0)")
class ProcessLotDatabaseTest(unittest.TestCase):
    """The documented sequence and a prepared stage, on a disposable database."""

    MODULE = WITNESS.PIPELINE
    PROJECT = WITNESS.PROJECT
    ACTOR = WITNESS.ACTOR

    @classmethod
    def setUpClass(cls):
        if not bench_can_create_database():
            raise unittest.SkipTest("bench role has no CREATEDB")
        cls.fixture = fixture_mod.Fixture(ADMIN).create()
        cls.fixture.canon(WITNESS.canon_files())
        done = cls.fixture.cli("canon", "sync", "--json", "--host", WITNESS.HOST)
        if done.returncode != 0:
            cls.fixture.close()
            raise AssertionError("canon sync: %s%s" % (done.stdout[-500:], done.stderr[-500:]))
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def setUp(self):
        # The core keeps at most one not-started lot per agent (#540): each
        # test signs with its own registered agent.
        type(self).count += 1
        self.actor = "%s-%d" % (self.ACTOR, self.count)
        self.fixture.agent(self.actor)
        self.actor_env = {"AGENT_MAIL_NAME": self.actor}

    def lot(self, stage=None, **options):
        options.setdefault("lot_type", "docs")
        return self.fixture.process_lot(self.MODULE, project=self.PROJECT,
                                        assignee=self.actor, stage=stage, **options)

    def show(self, lot):
        done = self.fixture.cli("work", "show", str(lot), "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def advance(self, lot, *args):
        return self.fixture.cli("module", self.MODULE, "advance", str(lot), *args,
                                env=self.actor_env)

    def state(self, lot):
        return process_registry.registry_state(self.fixture.db, lot)

    def test_work_add_alone_leaves_the_lot_without_a_workflow(self):
        done = self.fixture.cli(
            "work", "add", "--title", "unpinned", "--app", self.PROJECT, "--new-project",
            "--assignee", self.actor, "--estimate", "1h", "--type", "docs", "--json",
            "--actor", self.actor)
        self.assertEqual(done.returncode, 0, done.stderr)
        lot = json.loads(done.stdout)["lot"]["id"]
        self.assertIsNone(self.state(lot).workflow_ref)
        refused = self.advance(lot, "--to", "review", "--guard", "planning")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pipeline-ref", refused.stderr)

    def test_the_documented_sequence_pins_the_initial_stage(self):
        report = self.lot()
        self.assertEqual(report["schema"], fixture_mod.PROCESS_LOT_SCHEMA)
        self.assertEqual((report["initial"], report["workflow_stage"], report["state"]),
                         ("draft", "draft", "intake"))
        self.assertFalse(report["prepared"])
        self.assertEqual(report["receipts"], 0)
        self.assertEqual(report["workflow_version"], 0)
        self.assertIn("pipelines/%s.md" % self.MODULE, report["workflow_ref"])
        shown = self.show(report["lot"])
        for key in ("workflow_ref", "workflow_stage", "workflow_version"):
            self.assertEqual(shown[key], report[key], key)
        notes = [event.get("note", "") for event in shown["events"]]
        self.assertTrue(any("pipeline adopted" in note for note in notes), notes)
        self.assertFalse(any(process_mod.NOTE_PREFIX in note for note in notes), notes)
        # The pinned lot takes a real transition at once.
        accepted = self.advance(report["lot"], "--to", "review", "--guard", "planning")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(self.state(report["lot"]).workflow_stage, "review")

    def test_a_prepared_stage_takes_a_real_transition_replays_and_refuses_cleanly(self):
        report = self.lot("review")
        lot = report["lot"]
        self.assertTrue(report["prepared"])
        self.assertEqual((report["workflow_stage"], report["state"]), ("review", "qa"))
        self.assertEqual(report["receipts"], 0)
        shown = self.show(lot)
        self.assertEqual((shown["workflow_stage"], shown["state"]), ("review", "qa"))
        self.assertEqual(shown["workflow_version"], report["workflow_version"])
        notes = [event.get("note", "") for event in shown["events"]]
        self.assertTrue(any(process_mod.NOTE_PREFIX in note for note in notes), notes)
        before = self.state(lot)
        self.assertEqual(before.version, report["version"])

        # A refused command writes nothing: state, stage and version stay.
        refused = self.advance(lot, "--to", "done", "--guard", "work_completed",
                               "--command-id", str(uuid.uuid4()))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("verifier-refused", refused.stderr)
        self.assertEqual(self.state(lot), before)
        bad_reason = self.advance(lot, "--to", "stopped", "--guard", "stop_work",
                                  "--ref", "reason=bogus")
        self.assertNotEqual(bad_reason.returncode, 0)
        self.assertEqual(self.state(lot), before)
        undeclared = self.advance(lot, "--to", "draft", "--guard", "planning")
        self.assertNotEqual(undeclared.returncode, 0)
        self.assertEqual(self.state(lot), before)

        # The real transition from the prepared stage, then its replay from
        # another process (a second connection): one receipt, the same result.
        command = ("--to", "stopped", "--guard", "stop_work", "--ref", "reason=abandoned",
                   "--command-id", str(uuid.uuid4()))
        first = self.advance(lot, *command)
        self.assertEqual(first.returncode, 0, first.stderr)
        accepted = json.loads(first.stdout)
        self.assertEqual((accepted["workflow_stage"], accepted["state"]),
                         ("stopped", "closed"))
        self.assertTrue(accepted["accepted"])
        after = self.state(lot)
        replay = self.advance(lot, *command)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        replayed = json.loads(replay.stdout)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["event_id"], accepted["event_id"])
        self.assertEqual(self.state(lot), after)
        self.assertEqual(after.receipts, 1)

    def test_a_transfer_without_the_exact_approval_stays_refused(self):
        installed = dict(process_registry.installed_verifiers())

        def restore():
            # #10359: install_verifiers writes the process-global registry;
            # restoring it keeps the verifiers of this test from leaking into
            # the next test module (test_process_registry).
            process_registry.INSTALLED_VERIFIERS.clear()
            process_registry.INSTALLED_VERIFIERS.update(installed)

        self.addCleanup(restore)
        report = self.lot("review")
        # The helper installs and replaces no verifier.
        self.assertEqual(process_registry.installed_verifiers(), installed)
        lot = report["lot"]
        before = self.state(lot)
        process_verifiers.install_verifiers()
        cfg = config_mod.load(env=self.fixture.env())
        _name, spec, _encoding = pipeline_cli.pipeline_at(
            report["workflow_ref"], cfg=cfg, version=report["workflow_version"] + 1)
        with self.assertRaises(process_registry.RegistryRefusal) as caught:
            process_registry.transfer_revision(
                self.fixture.db, work_item_id=lot, command_id=str(uuid.uuid4()),
                expected_version=before.version, workflow_ref=report["workflow_ref"],
                workflow_version=report["workflow_version"] + 1,
                authority=process_registry.Authority(self.actor, source="explicit"),
                spec=spec)
        self.assertEqual(caught.exception.code, "verifier-refused")
        self.assertEqual(self.state(lot), before)

    def test_released_unknown_stages_and_uncovered_types_leave_no_lot(self):
        lots = len(self.fixture.db.query("SELECT id FROM work_items"))
        for stage in ("done", "stopped", "nowhere"):
            with self.subTest(stage=stage), \
                    self.assertRaises(fixture_mod.FixtureStateError) as caught:
                self.lot(stage)
            self.assertNotIn(self.fixture.dsn, str(caught.exception))
        with self.assertRaises(fixture_mod.FixtureStateError) as caught:
            self.lot(lot_type="evolution")
        self.assertIn("pipeline-type", str(caught.exception))
        with self.assertRaises(fixture_mod.FixtureStateError) as caught:
            self.fixture.process_lot(self.MODULE, project=self.PROJECT,
                                     assignee="never-registered-10058", lot_type="docs")
        self.assertIn("not registered", str(caught.exception))
        with self.assertRaises(fixture_mod.FixtureStateError) as caught:
            self.fixture.process_lot("no-such-module", project=self.PROJECT,
                                     assignee=self.actor, lot_type="docs")
        self.assertIn("no valid Pipeline card", str(caught.exception))
        self.assertEqual(len(self.fixture.db.query("SELECT id FROM work_items")), lots)
        # The assignee is still free for a lot of its own.
        self.assertEqual(self.lot("review")["workflow_stage"], "review")

    def test_a_second_not_started_lot_of_one_assignee_is_named(self):
        self.lot()
        with self.assertRaises(fixture_mod.FixtureStateError) as caught:
            self.lot()
        self.assertIn("not started", str(caught.exception))

    def test_the_consumer_database_is_never_written(self):
        report = self.lot("review")
        if psql("SELECT to_regclass('public.work_items') IS NOT NULL") == "t":
            self.assertEqual(psql(
                "SELECT count(*) FROM work_items WHERE title = 'fixture process lot'"
                " AND app = '%s'" % self.PROJECT), "0")
        self.assertTrue(report["lot"])


@unittest.skipUnless(support.REQUIRE_DB, "banc Postgres requis (AMEESH_REQUIRE_DB=0)")
class ProcessLotTeardownTest(unittest.TestCase):
    """The prepared lot goes with the database and the private root."""

    def test_database_and_root_are_removed(self):
        if not bench_can_create_database():
            self.skipTest("bench role has no CREATEDB")
        fixture = fixture_mod.Fixture(ADMIN).create()
        try:
            fixture.canon(WITNESS.canon_files())
            done = fixture.cli("canon", "sync", "--json", "--host", WITNESS.HOST)
            self.assertEqual(done.returncode, 0, done.stderr)
            report = fixture.process_lot(WITNESS.PIPELINE, project=WITNESS.PROJECT,
                                         assignee=WITNESS.ACTOR, lot_type="docs",
                                         stage="review")
            self.assertEqual(report["workflow_stage"], "review")
            database, root = fixture.database, fixture.root
        finally:
            fixture.close()
        self.assertTrue(DATABASE_NAME.match(database), database)
        self.assertEqual(psql("SELECT count(*) FROM pg_database WHERE datname = '%s'"
                              % database), "0")
        self.assertFalse(os.path.exists(root))


if __name__ == "__main__":
    unittest.main()

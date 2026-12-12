# SPDX-License-Identifier: AGPL-3.0-only
"""#10234 (manaty/ameesh#7334): the public fixture attached to a restored database.

A consumer rehearses an upgrade on a disposable database it restored and keeps
owning, in a schema of its choice.  ``Fixture.attach`` gives it the fixture's
isolated process state on that database: no ``CREATE DATABASE``, no ``ameesh
migrate``, no ``DROP DATABASE``; ``close()`` removes only the private root,
and compatibility stays the installed writer admission's decision.

The boundary tests run without a database: the schema and DSN refusals happen
before any connection, an attached fixture never reaches the create, migrate,
admin or drop paths, and ``close()`` leaves the database alone.  The database
test runs the external restored-database witness (non-public schema and
marker, a bounded runner pass with a mail receipt and a lease, the database
intact after ``close()``, the absent-schema and incompatible-writer refusals)
and proves the operator's database is gone only after the operator dropped it.
"""
from __future__ import annotations

import ast
import configparser
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import support  # isolate host config before product imports
from tests.test_7701_public_fixture import ADMIN, ROOT, bench_can_create_database, psql
from ameesh.public import fixture as fixture_mod

SECRET_DSN = "postgresql://rehearsal:s3cr3t@127.0.0.1:1/restored"
WITNESS = ROOT / "examples" / "fixtures" / "restored-database-witness"
WITNESS_FILE = WITNESS / "restored_witness.py"
#: the restored witness plays the operator too: its own psql, never a driver
ALLOWED_IMPORTS = {"json", "os", "secrets", "shutil", "subprocess", "sys", "tempfile"}
ALLOWED_FROM = {("__future__", "annotations"), ("ameesh.public", "fixture"),
                ("ameesh.public", "mail")}


def _probe(database="restored", schema="rehearsal"):
    return {"schema": fixture_mod.ATTACH_SCHEMA, "database": database,
            "database_schema": schema, "migrations": 3, "latest": 654}


class AttachBoundaryTest(unittest.TestCase):
    """Refusals and ownership of ``Fixture.attach`` without a database."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="w10234-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def attached(self, **options):
        with mock.patch.object(fixture_mod.Fixture, "_probe_attached",
                               lambda fixture: _probe(schema=fixture.schema)):
            return fixture_mod.Fixture.attach(SECRET_DSN, schema="rehearsal", **options)

    def test_the_feature_probe_is_published(self):
        self.assertEqual(fixture_mod.ATTACH_SCHEMA, "ameesh-fixture-attach/1")
        self.assertEqual(fixture_mod.CONTRACT_VERSION, "1.7")

    def test_an_invalid_schema_or_dsn_is_refused_before_any_connection(self):
        probe = mock.Mock(side_effect=AssertionError("connected"))
        with mock.patch.object(fixture_mod.db_mod, "connect", probe):
            for schema in ("", "Rehearsal", "re-hearsal", "a b", "1abc",
                           "rehearsal; DROP SCHEMA public", '"x"', "a" * 64, None, 3):
                with self.subTest(schema=schema):
                    with self.assertRaises(fixture_mod.FixtureRefused):
                        fixture_mod.Fixture.attach(SECRET_DSN, schema=schema)
            for dsn in (None, "", "  "):
                with self.subTest(dsn=dsn):
                    with self.assertRaises(fixture_mod.FixtureRefused):
                        fixture_mod.Fixture.attach(dsn)
        probe.assert_not_called()

    def test_the_child_environment_selects_the_restored_schema_and_dsn(self):
        fixture = self.attached()
        self.addCleanup(fixture.close)
        with mock.patch.dict(os.environ, {"AMEESH_DSN": "postgresql://host/live",
                                          "AMEESH_SCHEMA": "public"}):
            env = fixture.env()
        self.assertEqual(env["AMEESH_DSN"], SECRET_DSN)
        self.assertEqual(env["AMEESH_SCHEMA"], "rehearsal")
        for key in ("AMEESH_CONFIG", "AMEESH_STATE", "AGENT_MAIL_STATE", "AGENT_MAIL_CONFIG"):
            self.assertTrue(env[key].startswith(fixture.root), key)
        self.assertTrue(fixture.attached)
        self.assertEqual(fixture.schema, "rehearsal")
        self.assertEqual(fixture.database, "restored")
        self.assertEqual(fixture.attachment["database_schema"], "rehearsal")
        self.assertEqual(fixture.dsn, SECRET_DSN)
        self.assertNotIn("s3cr3t", repr(fixture))
        self.assertNotIn("s3cr3t", fixture._redact("boom %s" % SECRET_DSN))
        self.assertNotIn("s3cr3t", fixture._redact("password s3cr3t"))

    def test_the_attached_schema_is_pinned_even_for_public(self):
        # B codex3 : public n'était pas imposé ; un search_path du DSN, de
        # PGOPTIONS ou du rôle détournait sonde et enfants
        fixture = self.attached()
        self.addCleanup(fixture.close)
        with mock.patch.dict(os.environ, {"AMEESH_PIN_SCHEMA": "0"}):
            env = fixture.env()
        self.assertEqual(env["AMEESH_PIN_SCHEMA"], "1")
        cfg = fixture_mod.config_mod.load(env=dict(env, AMEESH_SCHEMA="public"))
        self.assertTrue(cfg.pin_schema)
        options = fixture_mod.db_mod.startup_options(cfg, "-c search_path=decoy")
        self.assertTrue(options.startswith("-c search_path=decoy "), options)
        self.assertIn('-c search_path="public"', options.split("decoy", 1)[1])
        created = fixture_mod.Fixture(SECRET_DSN)
        created._created = True
        created._make_root()
        self.addCleanup(shutil.rmtree, created.root, True)
        self.assertNotIn("AMEESH_PIN_SCHEMA", created.env())
        unpinned = fixture_mod.config_mod.load(env=created.env())
        self.assertNotIn("search_path", fixture_mod.db_mod.startup_options(unpinned))

    def test_a_created_fixture_keeps_public_and_no_attachment(self):
        fixture = fixture_mod.Fixture(SECRET_DSN)
        self.assertFalse(fixture.attached)
        self.assertEqual(fixture.schema, "public")
        self.assertIsNone(fixture.attachment)

    def test_an_attached_fixture_never_creates_migrates_or_drops(self):
        fixture = self.attached()
        self.addCleanup(fixture.close)
        for call in (fixture.create, fixture._migrate, fixture._drop,
                     lambda: fixture._admin("DROP DATABASE restored")):
            with self.subTest(call):
                with self.assertRaises(fixture_mod.FixtureRefused):
                    call()

    def test_close_removes_only_its_root_and_never_drops(self):
        run = mock.Mock(side_effect=AssertionError("a command ran"))
        with mock.patch("subprocess.run", run):
            fixture = self.attached()
            root = fixture.root
            with fixture as entered:
                self.assertIs(entered, fixture)
            self.assertFalse(os.path.exists(root))
            fixture.close()  # idempotent
        run.assert_not_called()
        with self.assertRaises(fixture_mod.FixtureRefused):
            fixture.env()
        with self.assertRaises(fixture_mod.FixtureRefused):
            fixture.__enter__()

    def test_a_given_root_is_kept(self):
        root = os.path.join(self.tmp, "kept")
        fixture = self.attached(root=root)
        fixture.close()
        self.assertTrue(os.path.isdir(root))

    def test_a_refused_probe_leaves_no_root(self):
        def refuse(fixture):
            self.seen = fixture.root
            raise fixture_mod.FixtureRefused("schema 'rehearsal' does not exist")
        with mock.patch.object(fixture_mod.Fixture, "_probe_attached", refuse):
            with self.assertRaises(fixture_mod.FixtureRefused):
                fixture_mod.Fixture.attach(SECRET_DSN, schema="rehearsal")
        self.assertFalse(os.path.exists(self.seen))

    def test_the_probe_connection_is_a_reader(self):
        seen = {}

        def connect(cfg, driver=None, *, writer=True):
            seen.update(writer=writer, schema=cfg.schema)
            raise fixture_mod.db_mod.Unavailable("cannot reach %s" % SECRET_DSN)
        with mock.patch.object(fixture_mod.db_mod, "connect", connect):
            with self.assertRaises(fixture_mod.FixtureError) as caught:
                fixture_mod.Fixture.attach(SECRET_DSN, schema="rehearsal")
        self.assertEqual(seen, {"writer": False, "schema": "rehearsal"})
        self.assertNotIn("s3cr3t", str(caught.exception))
        self.assertEqual(caught.exception.code, "fixture")


class PinnedSchemaTest(unittest.TestCase):
    """B codex3 : attached to public, a divergent initial search_path (DSN
    options, inherited PGOPTIONS) reaches neither the probe nor a child."""

    def setUp(self):
        if not bench_can_create_database():
            self.skipTest("bench role has no CREATEDB: the restored database is "
                          "the test's own")
        token = os.urandom(4).hex()
        self.database, self.decoy = "w10234_%s" % token, "decoy_%s" % token
        psql('CREATE DATABASE "%s"' % self.database)
        self.addCleanup(psql, 'DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % self.database)
        self.dsn = fixture_mod.dsn_mod.with_database(ADMIN, self.database)
        # public carries the real inventory, the decoy a version no schema has
        done = subprocess.run(
            ["psql", "-w", "-v", "ON_ERROR_STOP=1", "-d", self.dsn, "-Atc",
             'CREATE TABLE public.schema_migrations (version int);'
             ' INSERT INTO public.schema_migrations VALUES (1);'
             ' CREATE SCHEMA "%s"; CREATE TABLE "%s".schema_migrations (version int);'
             ' INSERT INTO "%s".schema_migrations VALUES (99999)'
             % (self.decoy, self.decoy, self.decoy)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.tmp = tempfile.mkdtemp(prefix="w10234-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def child_schema(self, fixture, **extra):
        code = ("from ameesh import config, db\n"
                "c = db.connect(config.load(), writer=False)\n"
                "print(c.query('SELECT current_schema() AS s')[0]['s'])\n"
                "c.close()\n")
        env = fixture.env(**extra) if extra else fixture.env()
        env["PYTHONPATH"] = os.pathsep.join(
            [str(ROOT / "src")] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
        done = subprocess.run([sys.executable, "-c", code], env=env, cwd=self.tmp,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        return done.stdout.strip()

    def check(self, dsn, **environ):
        with mock.patch.dict(os.environ, environ):
            fixture = fixture_mod.Fixture.attach(dsn, schema="public")
            self.addCleanup(fixture.close)
            self.assertEqual(fixture.attachment["latest"], 1)
            self.assertEqual(self.child_schema(fixture), "public")

    def test_dsn_options(self):
        # A URI takes the option percent-encoded; a keyword DSN (the bench of
        # a composition run) takes it as is, quoted by _with_parameter.
        option = "-c search_path=%s" % self.decoy
        if self.dsn.startswith(("postgresql://", "postgres://")):
            option = option.replace(" ", "%20").replace("=", "%3D")
        self.check(fixture_mod.dsn_mod._with_parameter(self.dsn, "options", option))

    def test_inherited_pgoptions(self):
        self.check(self.dsn, PGOPTIONS="-c search_path=%s" % self.decoy)

    def test_role_setting(self):
        psql('ALTER ROLE CURRENT_USER IN DATABASE "%s" SET search_path = "%s"'
             % (self.database, self.decoy))
        self.check(self.dsn)


class RestoredWitnessBoundaryTest(unittest.TestCase):
    """The restored witness is an installed consumer and its own operator."""

    def test_only_the_standard_library_and_ameesh_public_are_imported(self):
        tree = ast.parse(WITNESS_FILE.read_text(encoding="utf-8"), str(WITNESS_FILE))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name, ALLOWED_IMPORTS, alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, node)
                for alias in node.names:
                    self.assertIn((node.module, alias.name), ALLOWED_FROM,
                                  (node.module, alias.name))

    def test_it_is_its_own_distribution(self):
        self.assertNotIn(ROOT / "src", WITNESS.parents)
        self.assertNotIn(ROOT / "tests", WITNESS.parents)
        self.assertTrue((WITNESS / "README.md").is_file())
        parser = configparser.ConfigParser()
        parser.read(WITNESS / "pyproject.toml")
        project = {key: json.loads(value) for key, value in parser["project"].items()}
        self.assertEqual(project["name"], "ameesh-restored-database-witness")


@unittest.skipUnless(support.REQUIRE_DB, "banc Postgres requis (AMEESH_REQUIRE_DB=0)")
class RestoredWitnessTest(unittest.TestCase):
    """The external witness attaches, smokes and leaves the restored database."""

    maxDiff = None

    def witness_env(self):
        env = dict(os.environ)
        for name in ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID"):
            env.pop(name, None)
        # Host pollution a consumer may carry: none may reach a child.
        env.update({"AMEESH_FIXTURE_ADMIN_DSN": ADMIN, "AMEESH_DSN": ADMIN,
                    "AMEESH_SCHEMA": "public", "AMEESH_CANON": "/nonexistent/canon"})
        parts = [str(ROOT / "src"), str(ROOT), str(WITNESS)]
        parts += [part for part in os.environ.get("PYTHONPATH", "").split(os.pathsep) if part]
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
        return env

    def test_the_restored_database_survives_the_attached_smoke(self):
        if not bench_can_create_database():
            self.skipTest("bench role has no CREATEDB: the witness's operator "
                          "creates its own disposable database")
        done = subprocess.run([sys.executable, str(WITNESS_FILE)], env=self.witness_env(),
                              cwd=str(WITNESS), capture_output=True, text=True,
                              timeout=support.scaled(900))
        try:
            report = json.loads(done.stdout)
        except ValueError:
            self.fail("witness printed no JSON (exit %d): %s%s"
                      % (done.returncode, (done.stdout or "")[-1000:],
                         (done.stderr or "")[-1000:]))
        database = (report.get("operator") or {}).get("database", "")
        if database.startswith("rehearsal_"):
            self.addCleanup(psql, 'DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % database)
        self.assertEqual(done.returncode, 0, json.dumps(report, indent=1)[-3000:])
        self.assertTrue(report["ok"], report.get("error"))
        self.assertEqual(report["checks"], ["operator", "attach", "runner", "close",
                                            "refusals", "incompatible"])
        # Attached on the restored schema, not on a database of the fixture.
        self.assertFalse(database.startswith(fixture_mod.DATABASE_PREFIX), database)
        self.assertEqual(report["attach"]["database"], database)
        self.assertEqual(report["attach"]["schema"], "rehearsal")
        self.assertTrue(report["attach"]["marker"])
        self.assertGreater(report["attach"]["migrations"], 0)
        # A bounded runner pass held a lease on that schema and delivered mail.
        self.assertTrue(report["runner"]["delivered"])
        self.assertEqual(report["runner"]["lease"],
                         {"agent": "relecteur", "epoch": True, "schema": "rehearsal"})
        # close() left the database, the schema and the marker; only the
        # operator dropped the database afterwards.
        self.assertEqual(report["close"], {"root_removed": True, "schema": True,
                                           "marker": ["restored"]})
        self.assertTrue(report["operator"]["kept"])
        self.assertTrue(report["operator"]["dropped"])
        self.assertEqual(psql("SELECT count(*) FROM pg_database WHERE datname = '%s'"
                              % database), "0")
        self.assertEqual(report["refusals"]["invalid"], {"error": "FixtureRefused",
                                                         "code": "refused"})
        self.assertEqual(report["refusals"]["absent"], {"error": "FixtureRefused",
                                                        "code": "refused"})
        # Compatibility is the writer admission's: attached, then refused.
        self.assertEqual(report["incompatible"], {"attached": True, "writer_refused": True,
                                                  "latest": 9999})


if __name__ == "__main__":
    unittest.main()

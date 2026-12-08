# SPDX-License-Identifier: AGPL-3.0-only
"""#8339 : `ameesh migrate --dry-run --json`, un objet stable, pas du texte.

Contoso#1803 retire ses appels privés à `cli.cmd_migrate`, `migrations.check` et
`migrations.non_additive` : le dry-run doit rendre les migrations en attente
(version, libellé, empreinte, raisons non additives), les migrations
appliquées puis modifiées (les deux empreintes) et les versions inconnues,
sans texte mêlé sur stdout, en gardant les codes 0/3/1.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from ameesh import cli, db as db_mod, migrations
from ameesh.modules import registry

from .support import PgTestCase

SCHEMA = "ameesh-migrate-dry-run/1"


class MigrateDryRunJsonTest(PgTestCase):
    def report(self, *options: str):
        """Lance la commande et rend l'objet ; stdout ne porte que lui."""
        out = self.mesh("migrate", "--dry-run", "--json", *options)
        document = json.loads(out.stdout)
        self.assertEqual(document["schema"], SCHEMA)
        self.assertTrue(document["dry_run"])
        return out, document

    def _restore(self, migration: migrations.Migration) -> None:
        self.db.execute(
            "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s,%s,%s) "
            "ON CONFLICT (version) DO NOTHING",
            (migration.version, migration.name, migration.checksum))

    def _restore_checksum(self, migration: migrations.Migration) -> None:
        self.db.execute(
            "UPDATE schema_migrations SET checksum = %s WHERE version = %s",
            (migration.checksum, migration.version))

    def test_up_to_date_renders_an_empty_object(self):
        out, document = self.report()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(document["additive_only"])
        self.assertEqual(document["pending"], [])
        self.assertEqual(document["modified"], [])
        self.assertEqual(document["unknown"], [])
        # #10047 : le high-water appliqué est la version la plus haute posée.
        self.assertEqual(document["applied"]["core"],
                         max(migration.version for migration in migrations.discover()))
        self.assertIsInstance(document["applied"]["modules"], dict)

    def test_a_missing_additive_migration_is_data(self):
        last = next(m for m in migrations.discover() if m.version == 51)
        self.assertEqual(migrations.non_additive(last), [])
        self.db.execute("DELETE FROM schema_migrations WHERE version = %s",
                        (last.version,))
        self.addCleanup(self._restore, last)
        out, document = self.report()
        self.assertEqual(out.returncode, 0, out.stderr)
        entry = next(row for row in document["pending"] if row["version"] == last.version)
        self.assertIsNone(entry["module"])
        self.assertEqual(entry["label"], last.label)
        self.assertEqual(entry["checksum"], last.checksum)
        self.assertEqual(entry["non_additive"], [])
        # Le dry-run n'applique rien, même avec --additive-only.
        out = self.mesh("migrate", "--dry-run", "--additive-only", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["additive_only"])
        self.assertNotIn(last.version, migrations.applied(self.db))

    def test_a_non_additive_migration_names_the_guard_verdict(self):
        switch = next(m for m in migrations.discover() if m.version == 518)
        self.db.execute("DELETE FROM schema_migrations WHERE version = %s",
                        (switch.version,))
        self.addCleanup(self._restore, switch)
        # `--dry-run` seul reste un diagnostic (code 0) et nomme la raison.
        out, document = self.report()
        self.assertEqual(out.returncode, 0, out.stderr)
        entry = next(row for row in document["pending"] if row["version"] == switch.version)
        self.assertIn("marked non-additive", entry["non_additive"])
        # Le verdict du garde garde le code 3, et le JSON nomme la migration.
        out = self.mesh("migrate", "--dry-run", "--additive-only", "--json")
        self.assertEqual(out.returncode, 3, out.stdout + out.stderr)
        document = json.loads(out.stdout)
        self.assertTrue(document["additive_only"])
        entry = next(row for row in document["pending"] if row["version"] == switch.version)
        self.assertIn("marked non-additive", entry["non_additive"])
        self.assertNotIn(switch.version, migrations.applied(self.db))

    def test_a_modified_migration_lists_both_checksums_and_reasons(self):
        # 518 est le témoin noyau d'un fichier non additif : l'entrée modified
        # porte aussi ses raisons, pas seulement les entrées pending (#8370).
        known = next(m for m in migrations.discover() if m.version == 518)
        self.assertIn("marked non-additive", migrations.non_additive(known))
        applied = "deadbeef"
        self.db.execute(
            "UPDATE schema_migrations SET checksum = %s WHERE version = %s",
            (applied, known.version))
        self.addCleanup(self._restore_checksum, known)
        out, document = self.report()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        entry = next(row for row in document["modified"] if row["version"] == known.version)
        self.assertIsNone(entry["module"])
        self.assertEqual(entry["label"], known.label)
        self.assertEqual(entry["checksum"], known.checksum)
        self.assertEqual(entry["non_additive"], migrations.non_additive(known))
        self.assertEqual(entry["applied_checksum"], applied)
        self.assertEqual(document["pending"], [])

    def test_a_modified_module_migration_is_tagged_and_never_raised(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "0001_creer.sql"), "w",
                      encoding="utf-8") as stream:
                stream.write("create table w (id int);")
            module = registry.Module(
                name="dev", version="test", source="external", capabilities=(),
                cli=None, storage=(), schema="dev",
                migrations=tuple(migrations.discover(directory, module="dev")),
                requires=())
            physical = migrations.module_schemas([module], self.schema)[0].schema_name
            migrations.migrate(self.db, modules=[module])
            self.addCleanup(self.db.execute,
                            "DELETE FROM module_schemas WHERE module = 'dev'")
            self.addCleanup(self.db.execute,
                            "DELETE FROM module_schema_migrations WHERE module = 'dev'")
            self.addCleanup(self.db.execute,
                            "DROP SCHEMA IF EXISTS %s CASCADE"
                            % db_mod.quote_ident(physical))
            migration = module.migrations[0]
            self.db.execute(
                "UPDATE module_schema_migrations SET checksum = 'deadbeef' "
                "WHERE module = 'dev' AND version = %s", (migration.version,))
            with mock.patch.object(migrations, "installed_modules",
                                   return_value=(module,)):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr):
                    code = cli.cmd_migrate(self.cfg, dry_run=True, json_output=True)
        self.assertEqual(code, 1, stderr.getvalue())
        document = json.loads(stdout.getvalue())
        entry = next(row for row in document["modified"] if row["module"] == "dev")
        self.assertEqual(entry["label"], migration.label)
        self.assertEqual(entry["checksum"], migration.checksum)
        self.assertEqual(entry["non_additive"], [])
        self.assertEqual(entry["applied_checksum"], "deadbeef")
        self.assertEqual([row for row in document["pending"]
                          if row["module"] == "dev"], [])

    # -- #10047 : version appliquée par espace de noms ---------------------

    def _migration_directory(self, stem: str, versions) -> str:
        """Un dossier de migrations synthétiques, hors du noyau installé."""
        directory = tempfile.mkdtemp(dir=self.tmp)
        for version in versions:
            with open(os.path.join(directory, "%04d_%s.sql" % (version, stem)), "w",
                      encoding="utf-8") as stream:
                stream.write("select %d;\n" % version)
        return directory

    def _registry_schema(self, applied):
        """Schéma annexe neuf : le seul registre noyau, avec `applied` posé."""
        schema = self.schema + "_applied"
        self.create_schema(schema)
        self.addCleanup(self.db.execute,
                        'DROP SCHEMA IF EXISTS "%s" CASCADE' % schema)
        db = self.connect(schema)
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE schema_migrations ("
            "version integer primary key, name text not null, checksum text not null, "
            "applied_at timestamptz not null default now())")
        for migration in applied:
            db.execute(
                "INSERT INTO schema_migrations (version, name, checksum) "
                "VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum))
        return schema, db

    def test_applied_high_water_distinguishes_a_backport_from_the_sequence(self):
        # Noyau 1, 2, 4 appliqués ; le code connu va de 1 à 5 : 3 est un
        # rétroportage, 5 la suite. Aucune lecture privée du registre.
        directory = self._migration_directory("etape", (1, 2, 3, 4, 5))
        known = {migration.version: migration
                 for migration in migrations.discover(directory)}
        schema, db = self._registry_schema([known[version] for version in (1, 2, 4)])
        report = migrations.dry_run(db, directory=directory, modules=[],
                                    core_schema=schema)
        document = report.as_dict()
        self.assertEqual(document["schema"], SCHEMA)
        self.assertTrue(document["dry_run"])
        self.assertFalse(document["additive_only"])
        self.assertEqual([row["version"] for row in document["pending"]], [3, 5])
        self.assertEqual(document["modified"], [])
        self.assertEqual(document["unknown"], [])
        self.assertEqual(document["applied"], {"core": 4, "modules": {}})
        backport = next(row for row in document["pending"] if row["version"] == 3)
        sequence = next(row for row in document["pending"] if row["version"] == 5)
        self.assertLess(backport["version"], document["applied"]["core"])
        self.assertGreater(sequence["version"], document["applied"]["core"])
        # Lecture seule : ni registre de module créé, ni ligne déplacée.
        self.assertFalse(db.query(
            "SELECT to_regclass('module_schemas') IS NOT NULL AS ok")[0]["ok"])
        self.assertEqual(db.query(
            "SELECT count(*) AS n FROM schema_migrations")[0]["n"], 3)

    def test_module_high_water_stays_scoped_to_its_namespace(self):
        # Un module à sa version 20 ne doit ni fixer le high-water du noyau ni
        # se confondre avec lui : 19, sous 20, est son propre rétroportage.
        core_directory = self._migration_directory("etape", (1, 2, 3, 4, 5))
        core = {migration.version: migration
                for migration in migrations.discover(core_directory)}
        module_directory = self._migration_directory("module", (19, 20))
        module = registry.Module(
            name="dev", version="test", source="external", capabilities=(),
            cli=None, storage=(), schema="dev",
            migrations=tuple(migrations.discover(module_directory, module="dev")),
            requires=())
        schema, db = self._registry_schema([core[version] for version in (1, 2, 4)])
        db.execute(
            "CREATE TABLE module_schema_migrations ("
            "module text not null, version integer not null, name text not null, "
            "checksum text not null, applied_at timestamptz not null default now(), "
            "primary key (module, version))")
        applied = module.migrations[-1]
        self.assertEqual(applied.version, 20)
        db.execute(
            "INSERT INTO module_schema_migrations (module, version, name, checksum) "
            "VALUES (%s, %s, %s, %s)",
            (module.name, applied.version, applied.name, applied.checksum))
        report = migrations.dry_run(db, directory=core_directory, modules=[module],
                                    core_schema=schema)
        document = report.as_dict()
        self.assertEqual(document["applied"], {"core": 4, "modules": {"dev": 20}})
        self.assertEqual([row["version"] for row in document["pending"]
                          if row["module"] is None], [3, 5])
        entry = next(row for row in document["pending"] if row["module"] == "dev")
        self.assertEqual(entry["version"], 19)
        self.assertLess(entry["version"],
                        document["applied"]["modules"]["dev"])

    def test_a_fresh_schema_lists_everything_and_creates_no_registry(self):
        schema = self.schema + "_jsonvide"
        self.create_schema(schema)
        self.addCleanup(self.db.execute, 'DROP SCHEMA IF EXISTS "%s" CASCADE' % schema)
        out = self.mesh("migrate", "--dry-run", "--json",
                        env=self.env(AMEESH_SCHEMA=schema))
        self.assertEqual(out.returncode, 0, out.stderr)
        document = json.loads(out.stdout)
        self.assertEqual([row["version"] for row in document["pending"]],
                         [migration.version for migration in migrations.discover()])
        created = self.db.query(
            "SELECT to_regclass(%s) IS NOT NULL AS ok",
            ('"%s".schema_migrations' % schema,))[0]["ok"]
        self.assertFalse(created, "le dry-run a créé le registre des migrations")

    def test_json_without_dry_run_is_refused_before_any_write(self):
        out = self.mesh("migrate", "--json")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertEqual(out.stdout, "")
        self.assertIn("--json requires --dry-run", out.stderr)

    def test_the_agent_mail_alias_accepts_the_option(self):
        out = self.cli("migrate", "--dry-run", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["schema"], SCHEMA)


if __name__ == "__main__":
    unittest.main()

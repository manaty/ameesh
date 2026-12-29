"""#11409 (manaty/ameesh#8424): with the project policy `created_here:
"history"`, gestures on an object created by the migration itself are
additive, the creation being proven by its absence from every earlier
migration, even with IF NOT EXISTS. A project without the setting keeps
the previous behaviour; a pre-existing object never benefits."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ameesh import staging_migrations as sm


REGISTRY = {"table": "ops.table_domains", "key_column": "table_name",
            "reason": "domain inventory"}

NEW_TABLE = (
    "BEGIN;\n"
    "SET LOCAL lock_timeout = '5s';\n"
    "CREATE TABLE IF NOT EXISTS public.receipts (id uuid PRIMARY KEY, state text NOT NULL);\n"
    "CREATE TABLE IF NOT EXISTS public.receipt_marks (id uuid PRIMARY KEY);\n"
    "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
    "  ('receipts', 'org'), ('receipt_marks', 'org')\n"
    "  ON CONFLICT (table_name) DO NOTHING;\n"
    "ALTER TABLE public.receipts ENABLE ROW LEVEL SECURITY;\n"
    "REVOKE ALL ON public.receipts FROM PUBLIC, anon, authenticated, service_role;\n"
    "GRANT SELECT ON public.receipts TO service_role;\n"
    "CREATE OR REPLACE FUNCTION ops.guard_receipts() RETURNS trigger LANGUAGE plpgsql\n"
    "  SECURITY DEFINER SET search_path = '' AS $$ BEGIN RETURN NEW; END $$;\n"
    "REVOKE ALL ON FUNCTION ops.guard_receipts() FROM PUBLIC, anon, authenticated;\n"
    "DROP TRIGGER IF EXISTS guard_receipts ON public.receipts;\n"
    "CREATE TRIGGER guard_receipts BEFORE UPDATE ON public.receipts\n"
    "  FOR EACH ROW EXECUTE FUNCTION ops.guard_receipts();\n"
    "COMMIT;\n")

EARLIER = (
    "CREATE SCHEMA ops;\n"
    "CREATE TABLE ops.table_domains (table_name text PRIMARY KEY, domain text NOT NULL);\n"
    "CREATE TABLE public.messages (id uuid PRIMARY KEY);\n")


class HistoryProofTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@localhost')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args],
                                       text=True).strip()

    def classify(self, sql, *, earlier=EARLIER, policy=None):
        directory = self.repo / 'supabase' / 'migrations'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / '001_base.sql').write_text(earlier)
        (directory / '002_new.sql').write_text(sql)
        if policy is not None:
            (self.repo / '.ameesh').mkdir(exist_ok=True)
            (self.repo / sm.POLICY_PATH).write_text(json.dumps(
                dict({"schema": "ameesh-staging-migrations/1"}, **policy)))
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'frozen', '--allow-empty')
        tree = sm.GitTree(str(self.repo), self.git('rev-parse', 'HEAD'))
        path = 'supabase/migrations/002_new.sql'
        proves_new, proves_revoke = sm._history_prover(tree, path)
        return sm.classify(tree.read(path).decode(), tree.policy(),
                           proves_new=proves_new, proves_revoke=proves_revoke)

    def test_new_objects_are_additive_with_history(self):
        result = self.classify(NEW_TABLE, policy={"created_here": "history",
                                                  "registries": [REGISTRY]})
        self.assertEqual(result.kind, 'additive', result.reasons)
        self.assertFalse(result.creates_trigger)

    def test_schema_must_be_effectively_created_by_an_earlier_migration(self):
        policy = {"created_here": "history"}
        sql = ("CREATE TABLE IF NOT EXISTS ops.receipt_audit (id uuid PRIMARY KEY);\n"
               "ALTER TABLE ops.receipt_audit ENABLE ROW LEVEL SECURITY;\n"
               "REVOKE ALL ON ops.receipt_audit FROM anon;\n")
        self.assertEqual(self.classify(sql, policy=policy).kind, 'additive')
        for statement in (
                "CREATE SCHEMA IF NOT EXISTS ops;",
                "-- CREATE SCHEMA ops;",
                "/* CREATE SCHEMA ops; */",
                "SELECT 'CREATE SCHEMA ops;';",
                "DO $$ BEGIN CREATE SCHEMA ops; END $$;"):
            with self.subTest(statement=statement):
                earlier = EARLIER.replace("CREATE SCHEMA ops;", statement)
                result = self.classify(sql, earlier=earlier, policy=policy)
                self.assertNotEqual(result.kind, 'additive', result)

    def test_without_setting_behaviour_is_unchanged(self):
        self.assertNotEqual(self.classify(NEW_TABLE, policy={"registries": [REGISTRY]}).kind,
                            'additive')
        self.assertNotEqual(self.classify(NEW_TABLE).kind, 'additive')

    def test_table_named_by_an_earlier_migration_is_not_new(self):
        earlier = EARLIER + "-- receipts: planned later\n"
        result = self.classify(NEW_TABLE, earlier=earlier,
                               policy={"created_here": "history", "registries": [REGISTRY]})
        self.assertNotEqual(result.kind, 'additive')

    def test_pre_existing_table_keeps_its_class(self):
        policy = {"created_here": "history", "registries": [REGISTRY]}
        for gesture in ("REVOKE ALL ON public.messages FROM anon;\n",
                        "ALTER TABLE public.messages ENABLE ROW LEVEL SECURITY;\n",
                        "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
                        "  ('receipts', 'org'), ('messages', 'org')\n"
                        "  ON CONFLICT (table_name) DO NOTHING;\n",
                        "CREATE TRIGGER g BEFORE UPDATE ON public.messages\n"
                        "  FOR EACH ROW EXECUTE FUNCTION ops.guard_receipts();\n",
                        "DELETE FROM public.receipts;\n"):
            sql = NEW_TABLE.replace("COMMIT;\n", gesture + "COMMIT;\n")
            with self.subTest(gesture=gesture):
                result = self.classify(sql, policy=policy)
                self.assertTrue(result.kind != 'additive' or result.creates_trigger,
                                result)

    def test_creation_must_be_first_mention(self):
        # A rename onto the new name before the IF NOT EXISTS: the table exists.
        sql = NEW_TABLE.replace(
            "CREATE TABLE IF NOT EXISTS public.receipts",
            "ALTER TABLE public.messages RENAME TO receipts;\n"
            "CREATE TABLE IF NOT EXISTS public.receipts")
        result = self.classify(sql, policy={"created_here": "history",
                                            "registries": [REGISTRY]})
        self.assertNotEqual(result.kind, 'additive')

    def test_platform_schema_is_never_proven(self):
        sql = ("CREATE TABLE IF NOT EXISTS auth.receipts (id uuid PRIMARY KEY);\n"
               "REVOKE ALL ON auth.receipts FROM anon;\n")
        self.assertEqual(self.classify(sql, policy={"created_here": "history"}).kind,
                         'destructive')

    def test_explicit_search_path_never_proves_unqualified_names(self):
        policy = {"created_here": "history", "registries": [REGISTRY]}
        setup = ("BEGIN;\n"
                 "SET LOCAL search_path = auth;\n"
                 "CREATE TABLE IF NOT EXISTS secret_tokens (id uuid PRIMARY KEY);\n")
        gestures = (
            "ALTER TABLE secret_tokens ENABLE ROW LEVEL SECURITY;\n",
            "REVOKE ALL ON secret_tokens FROM anon;\n",
            "CREATE TRIGGER guard_tokens BEFORE UPDATE ON secret_tokens\n"
            "  FOR EACH ROW EXECUTE FUNCTION secret_fn();\n",
            "CREATE OR REPLACE FUNCTION secret_fn() RETURNS void LANGUAGE plpgsql\n"
            "  AS $$ BEGIN RETURN; END $$;\n",
        )
        for path in ("auth", "auth, public", "pg_catalog, public"):
            for gesture in gestures:
                with self.subTest(path=path, gesture=gesture):
                    sql = setup.replace("SET LOCAL search_path = auth;",
                                        "SET LOCAL search_path = %s;" % path)
                    result = self.classify(sql + gesture + "COMMIT;\n", policy=policy)
                    self.assertNotEqual(result.kind, 'additive', result)

    def test_explicit_search_path_transaction_keeps_doubt(self):
        sql = ("BEGIN;\n"
               "SET LOCAL search_path = auth;\n"
               "CREATE TABLE IF NOT EXISTS secret_tokens (id uuid PRIMARY KEY);\n"
               "ALTER TABLE secret_tokens ENABLE ROW LEVEL SECURITY;\n"
               "REVOKE ALL ON secret_tokens FROM anon;\n"
               "CREATE OR REPLACE FUNCTION secret_fn() RETURNS void LANGUAGE plpgsql\n"
               "  AS $$ BEGIN RETURN; END $$;\n"
               "COMMIT;\n")
        result = self.classify(sql, policy={"created_here": "history"})
        self.assertNotEqual(result.kind, 'additive', result)

    def test_explicit_search_path_qualified_public_names_stay_proven(self):
        sql = ("BEGIN;\n"
               "SET LOCAL search_path = auth;\n"
               "CREATE TABLE IF NOT EXISTS public.tokens (id uuid PRIMARY KEY);\n"
               "ALTER TABLE public.tokens ENABLE ROW LEVEL SECURITY;\n"
               "REVOKE ALL ON public.tokens FROM anon;\n"
               "CREATE TRIGGER guard_tokens BEFORE UPDATE ON public.tokens\n"
               "  FOR EACH ROW EXECUTE FUNCTION public.secret_fn();\n"
               "CREATE OR REPLACE FUNCTION public.secret_fn() RETURNS void LANGUAGE plpgsql\n"
               "  AS $$ BEGIN RETURN; END $$;\n"
               "COMMIT;\n")
        result = self.classify(sql, policy={"created_here": "history"})
        self.assertEqual(result.kind, 'additive', result.reasons)

    def test_public_first_search_path_still_proves_unqualified_names(self):
        sql = ("SET LOCAL search_path = public, pg_temp;\n"
               "CREATE TABLE IF NOT EXISTS receipts (id uuid PRIMARY KEY);\n"
               "ALTER TABLE receipts ENABLE ROW LEVEL SECURITY;\n"
               "REVOKE ALL ON receipts FROM anon;\n"
               "CREATE OR REPLACE FUNCTION guard_receipts() RETURNS trigger LANGUAGE plpgsql\n"
               "  AS $$ BEGIN RETURN NEW; END $$;\n"
               "CREATE TRIGGER guard_receipts BEFORE UPDATE ON receipts\n"
               "  FOR EACH ROW EXECUTE FUNCTION guard_receipts();\n")
        result = self.classify(sql, policy={"created_here": "history"})
        self.assertEqual(result.kind, 'additive', result.reasons)

    def test_do_block_keeps_doubt(self):
        sql = NEW_TABLE.replace("COMMIT;\n", "DO $$ BEGIN NULL; END $$;\nCOMMIT;\n")
        self.assertNotEqual(self.classify(sql, policy={"created_here": "history",
                                                       "registries": [REGISTRY]}).kind,
                            'additive')

    def test_policy_value_is_closed(self):
        with self.assertRaises(sm.Refused):
            sm.load_policy(json.dumps({"schema": "ameesh-staging-migrations/1",
                                       "created_here": "always"}))


if __name__ == '__main__':
    unittest.main()

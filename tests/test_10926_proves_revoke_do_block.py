"""#10926 (manaty/ameesh#8023): REVOKE on routines proven new or already
revoked, despite DO blocks in earlier migrations, a COMMENT ON FUNCTION in
between, or a routine outside `public` created bare in the same file."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ameesh import staging_migrations as sm


SWEEP_DO = (
    "DO $$\nDECLARE f record;\nBEGIN\n"
    "  FOR f IN SELECT p.oid::regprocedure AS sig FROM pg_proc p\n"
    "   WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef LOOP\n"
    "    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated', f.sig);\n"
    "    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO service_role', f.sig);\n"
    "  END LOOP;\nEND $$;\n")

BASE = (
    "CREATE OR REPLACE FUNCTION public.dir_set_role(p_page uuid, p_role text)\n"
    "RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS $$\n"
    "BEGIN RETURN 'ok'; END $$;\n"
    "REVOKE ALL ON FUNCTION public.dir_set_role(uuid, text) FROM PUBLIC, anon, authenticated;\n"
    "GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO service_role;\n")

LATER = (
    "CREATE OR REPLACE FUNCTION public.dir_set_role(p_page uuid, p_role text)\n"
    "RETURNS text LANGUAGE plpgsql SECURITY DEFINER AS $$\n"
    "BEGIN RETURN 'new'; END $$;\n"
    "REVOKE ALL ON FUNCTION public.dir_set_role(uuid, text) FROM PUBLIC, anon, authenticated;\n"
    "GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO service_role;\n")


class SameFileProofTests(unittest.TestCase):
    def test_bare_create_in_other_schema_then_revoke_is_additive(self):
        # Nexlink 860: ops.audit_* created bare, then revoked.
        sql = ("CREATE FUNCTION ops.audit_region() RETURNS trigger LANGUAGE plpgsql "
               "SECURITY DEFINER SET search_path = '' AS $$ BEGIN RETURN NEW; END $$;\n"
               "REVOKE ALL ON FUNCTION ops.audit_region() FROM PUBLIC, anon, authenticated;\n")
        self.assertEqual(sm.classify(sql).kind, 'additive')
        # Another schema's routine of the same name is not the one created.
        other = sql.replace("REVOKE ALL ON FUNCTION ops.", "REVOKE ALL ON FUNCTION public.")
        self.assertEqual(sm.classify(other).kind, 'destructive')
        # OR REPLACE outside public is never proven new.
        replace = sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
        self.assertEqual(sm.classify(replace, proves_new=lambda *a: True,
                                     proves_revoke=lambda *a: True).kind, 'destructive')

    def test_comment_between_create_and_revoke_is_inert(self):
        # Nexlink 854: COMMENT ON FUNCTION between the CREATE and the REVOKE.
        sql = ("CREATE FUNCTION public.search_members(p_viewer uuid, p_q text, p_limit int)\n"
               "RETURNS SETOF uuid LANGUAGE sql STABLE AS $$ SELECT p_viewer $$;\n"
               "COMMENT ON FUNCTION public.search_members(uuid, text, int) IS\n"
               "  'recherche d''un membre';\n"
               "REVOKE ALL ON FUNCTION public.search_members(uuid, text, int) "
               "FROM PUBLIC, anon, authenticated;\n"
               "GRANT EXECUTE ON FUNCTION public.search_members(uuid, text, int) TO service_role;\n")
        self.assertEqual(sm.classify(sql).kind, 'additive')
        # An ALTER on the routine between them still cancels the proof.
        altered = sql.replace(
            "COMMENT ON FUNCTION public.search_members(uuid, text, int) IS\n"
            "  'recherche d''un membre';\n",
            "ALTER FUNCTION public.search_members(uuid, text, int) OWNER TO postgres;\n")
        self.assertNotEqual(sm.classify(altered).kind, 'additive')


class HistoryDoBlockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@localhost')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args],
                                       stderr=subprocess.STDOUT).decode().strip()

    def put(self, path, text):
        target = self.repo / 'supabase/migrations' / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def classify_later(self):
        self.put('858_later.sql', LATER)
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        tree = sm.GitTree(str(self.repo), self.git('rev-parse', 'HEAD'))
        path = 'supabase/migrations/858_later.sql'
        proves_new, proves_revoke = sm._history_prover(tree, path)
        return sm.classify(LATER, proves_new=proves_new, proves_revoke=proves_revoke)

    def assertProven(self, result):
        self.assertNotIn('privilege removed', result.reasons)
        self.assertEqual(result.kind, 'relaxation')

    def assertRefused(self, result):
        self.assertIn('privilege removed', result.reasons)
        self.assertEqual(result.kind, 'destructive')

    def test_unrelated_do_sweep_before_creation_keeps_the_proof(self):
        # Nexlink 092: a dynamic sweep over all definer routines, earlier than
        # the routine's creation, names it nowhere.
        self.put('092_revoke_definer_execute.sql', SWEEP_DO)
        self.put('850_base.sql', BASE)
        self.assertProven(self.classify_later())

    def test_inert_do_after_creation_keeps_the_proof(self):
        self.put('850_base.sql', BASE)
        self.put('855_notice.sql',
                 "DO $$ BEGIN RAISE NOTICE 'functions checked'; END $$;\n")
        self.assertProven(self.classify_later())

    def test_dynamic_do_after_creation_cancels_the_proof(self):
        self.put('850_base.sql', BASE)
        self.put('855_sweep.sql', SWEEP_DO.replace(
            "REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated",
            "GRANT EXECUTE ON FUNCTION %s TO anon"))
        self.assertRefused(self.classify_later())

    def test_string_body_do_cancels_the_proof(self):
        for prefix in ("DO ", "DO LANGUAGE plpgsql "):
            with self.subTest(prefix=prefix):
                self.put('850_base.sql', BASE)
                self.put('855_dynamic.sql', prefix +
                         "'BEGIN EXECUTE ''GRANT EXECUTE ON FUNCTION "
                         "public.dir_set_role(uuid, text) TO anon''; END';")
                self.assertRefused(self.classify_later())

    def test_unexplained_do_forms_never_hide_dynamic_acl(self):
        bodies = (
            "DO 'BEGIN EXECUTE ''GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO anon''; END' LANGUAGE 'plpgsql';",
            "DO 'BEGIN EXECUTE ''GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO anon''; END' LANGUAGE plpython3u;",
            "DO LANGUAGE \"plpgsql\" 'BEGIN EXECUTE ''GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO anon''; END';",
            "DO LANGUAGE 'plpgsql' 'BEGIN EXECUTE ''CREATE FUNCTION public.dir_set_role(uuid, text) RETURNS text''; END';",
            "DO 'BEGIN '\n'EXECUTE ''CREATE FUNCTION public.dir_set_role(uuid, text) RETURNS text''; END';",
        )
        for body in bodies:
            for filename in ('100_dynamic.sql', '855_dynamic.sql'):
                with self.subTest(body=body, filename=filename):
                    for old in ('100_dynamic.sql', '855_dynamic.sql'):
                        (self.repo / 'supabase/migrations' / old).unlink(missing_ok=True)
                    self.put('850_base.sql', BASE)
                    self.put(filename, body)
                    self.assertRefused(self.classify_later())

    def test_unknown_procedural_actions_cancel_the_proof(self):
        for body in ("PERFORM dangerous()", "UPDATE pg_proc SET proacl = NULL WHERE oid = 1"):
            with self.subTest(body=body):
                self.put('850_base.sql', BASE)
                self.put('855_dynamic.sql', 'DO $$ BEGIN ' + body + '; END $$;')
                self.assertRefused(self.classify_later())

    def test_comment_before_do_does_not_hide_dynamic_acl(self):
        self.put('850_base.sql', BASE)
        self.put('855_dynamic.sql', "/* header */ DO $$ BEGIN EXECUTE "
                 "format('GRANT EXECUTE ON FUNCTION %s TO anon', 'x'); END $$;")
        self.assertRefused(self.classify_later())

    def test_do_naming_the_routine_after_creation_cancels_the_proof(self):
        self.put('850_base.sql', BASE)
        self.put('855_grant.sql',
                 "DO $$ BEGIN IF to_regprocedure('public.dir_set_role(uuid, text)') "
                 "IS NOT NULL THEN GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) "
                 "TO anon; END IF; END $$;\n")
        self.assertRefused(self.classify_later())

    def test_do_creating_the_routine_before_the_replace_cancels_the_proof(self):
        # A DO naming the routine before its first OR REPLACE may have
        # created it with an unknown ACL: the OR REPLACE keeps that ACL.
        self.put('100_dynamic_create.sql',
                 "DO $$ BEGIN EXECUTE 'CREATE FUNCTION public.dir_set_role(uuid, text) "
                 "RETURNS text LANGUAGE sql AS ''SELECT 1''';\n"
                 "EXECUTE 'GRANT EXECUTE ON FUNCTION public.dir_set_role(uuid, text) TO anon';"
                 " END $$;\n")
        self.put('850_base.sql', BASE)
        self.assertRefused(self.classify_later())
        # A later bare CREATE (after a DROP) restores a proven state.
        self.put('850_base.sql',
                 "DROP FUNCTION IF EXISTS public.dir_set_role(uuid, text);\n"
                 + BASE.replace("CREATE OR REPLACE FUNCTION", "CREATE FUNCTION"))
        self.assertProven(self.classify_later())


if __name__ == '__main__':
    unittest.main()

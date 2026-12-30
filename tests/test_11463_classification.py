"""#11463 (manaty/ameesh#8453, note of 30/12 00:59): three shapes measured on
Nexlink are additive on an object the migration creates itself (§17), and
stay refused on an existing object."""

import unittest

from tests import test_11409_created_here as base

REGISTRY = base.REGISTRY

HISTORY = {"created_here": "history", "registries": [REGISTRY]}
BARE = {"registries": [REGISTRY]}


class CreatedHereShapes(unittest.TestCase):
    setUp = base.HistoryProofTests.setUp
    git = base.HistoryProofTests.git
    classify = base.HistoryProofTests.classify

    def kind(self, sql, policy=HISTORY):
        return self.classify(sql, policy=policy).kind

    # 1) bare registry value for a table created qualified
    def test_bare_registry_name_resolves_to_public(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES ('receipts', 'org')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertEqual(self.kind(sql), "additive")
        self.assertEqual(self.kind(sql, BARE), "additive")

    def test_bare_registry_name_of_existing_table_is_refused(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES ('messages', 'org')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertNotEqual(self.kind(sql), "additive")
        self.assertNotEqual(self.kind(sql, BARE), "additive")

    # 2) plain INSERT without ON CONFLICT in a declared registry
    def test_plain_registry_insert_for_new_table_is_additive(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "CREATE TABLE public.receipt_marks (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('public.receipts', 'org'), ('receipt_marks', 'org');\n")
        self.assertEqual(self.kind(sql), "additive")

    def test_plain_single_registry_insert_without_history_is_additive(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES ('public.receipts', 'org');\n")
        self.assertEqual(self.kind(sql, BARE), "additive")

    def test_plain_registry_insert_for_existing_table_is_refused(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES ('public.messages', 'org');\n")
        self.assertNotEqual(self.kind(sql), "additive")
        self.assertNotEqual(self.kind(sql, BARE), "additive")

    def test_plain_insert_in_undeclared_table_is_refused(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "INSERT INTO public.messages (id) VALUES ('x');\n")
        self.assertNotEqual(self.kind(sql), "additive")

    # 3) REVOKE / GRANT on a table created by the same migration
    def test_revoke_on_new_table_without_history_is_additive(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "REVOKE ALL ON public.receipts FROM PUBLIC, anon, authenticated;\n"
               "GRANT SELECT ON public.receipts TO service_role;\n")
        self.assertEqual(self.kind(sql, BARE), "additive")
        self.assertEqual(self.kind(sql), "additive")

    def test_revoke_on_existing_table_is_refused(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "REVOKE ALL ON public.messages FROM anon;\n")
        self.assertEqual(self.kind(sql, BARE), "destructive")
        self.assertEqual(self.kind(sql), "destructive")

    def test_revoke_on_new_and_existing_table_is_refused(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "REVOKE ALL ON public.receipts, public.messages FROM anon;\n")
        self.assertEqual(self.kind(sql, BARE), "destructive")

    def test_revoke_inside_do_block_is_not_proven(self):
        sql = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
               "DO $$ BEGIN REVOKE ALL ON public.receipts FROM anon; END $$;\n")
        self.assertNotEqual(self.kind(sql, BARE), "additive")


if __name__ == "__main__":
    unittest.main()

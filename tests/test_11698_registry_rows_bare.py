"""#11698: a multi-row registry INSERT is additive under the default policy
(created_here=bare) when every key designates a table created by the same
migration; one unproven row, or another conflict target, keeps it refused."""

import unittest

from tests import test_11409_created_here as base

REGISTRY = base.REGISTRY

HISTORY = {"created_here": "history", "registries": [REGISTRY]}
BARE = {"registries": [REGISTRY]}

TWO_NEW = ("CREATE TABLE public.receipts (id uuid PRIMARY KEY);\n"
           "CREATE TABLE public.receipt_marks (id uuid PRIMARY KEY);\n")


class MultiRowRegistryUnderBare(unittest.TestCase):
    setUp = base.HistoryProofTests.setUp
    git = base.HistoryProofTests.git
    classify = base.HistoryProofTests.classify

    def kind(self, sql, policy=BARE):
        return self.classify(sql, policy=policy).kind

    def test_all_rows_new_is_additive_bare_and_history(self):
        sql = (TWO_NEW + "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('receipts', 'org'), ('public.receipt_marks', 'org')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertEqual(self.kind(sql), "additive")
        self.assertEqual(self.kind(sql, HISTORY), "additive")

    def test_one_row_on_existing_table_is_refused(self):
        sql = (TWO_NEW + "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('receipts', 'org'), ('messages', 'org')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertNotEqual(self.kind(sql), "additive")
        self.assertNotEqual(self.kind(sql, HISTORY), "additive")

    def test_conflict_on_another_column_is_refused(self):
        sql = (TWO_NEW + "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('receipts', 'org'), ('receipt_marks', 'org')\n"
               "  ON CONFLICT (domain) DO NOTHING;\n")
        self.assertNotEqual(self.kind(sql), "additive")

    def test_replayable_creation_stays_unproven_under_bare(self):
        sql = ("CREATE TABLE IF NOT EXISTS public.receipts (id uuid PRIMARY KEY);\n"
               "CREATE TABLE public.receipt_marks (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('receipts', 'org'), ('receipt_marks', 'org');\n")
        self.assertNotEqual(self.kind(sql), "additive")
        self.assertEqual(self.kind(sql, HISTORY), "additive")

    def test_repeated_key_is_refused(self):
        sql = (TWO_NEW + "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('receipts', 'org'), ('public.receipts', 'staff')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertNotEqual(self.kind(sql), "additive")
        self.assertNotEqual(self.kind(sql, HISTORY), "additive")

    def test_nexlink_911_shape_is_additive(self):
        sql = ("CREATE TABLE public.page_app_data_rights (id uuid PRIMARY KEY);\n"
               "CREATE TABLE public.page_app_documents (id uuid PRIMARY KEY);\n"
               "INSERT INTO ops.table_domains (table_name, domain) VALUES\n"
               "  ('page_app_data_rights','content'), ('page_app_documents','content')\n"
               "  ON CONFLICT (table_name) DO NOTHING;\n")
        self.assertEqual(self.kind(sql), "additive")


if __name__ == "__main__":
    unittest.main()

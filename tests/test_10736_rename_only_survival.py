# SPDX-License-Identifier: AGPL-3.0-only
"""#10736 — un commit de pure renumérotation dont tous les ajouts ont disparu
ne survit plus par les retraits de ses propres anciens chemins.

Cas réel Nexlink #10137 (tête 7bfae706) : 77e3438 (rel-01) renumérote la
migration 830 → 831 (renommages, « 830 » changés en « 831 », checksum
rafraîchi). La tête réécrit tout sous 847 : aucune ligne ajoutée par 77e3438
n'y est. Le retrait des chemins 830, qui n'est que le renommage, gardait le
doute #3220/B8 et faisait survivre la famille deepseek.

Témoins : (1) renumérotation dont tous les ajouts ont disparu → ne survit
plus, et la lecture le trace ; (2) renumérotation dont un ajout survit →
survit ; (3) commit mixte (renommage plus un retrait pur, ou plus un fichier
ajouté) → règle #3220 inchangée, l'auteur survit.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from unittest import TestCase

from ameesh import review_authors

from .test_2447_review_designation_activation import _Repo
from .test_2924_history_rewrite_provenance import FAMILIES, _RewriteFixture

DECLARATIONS = ".ameesh/staging-migrations.json"


def _sql(number: int) -> str:
    return ("-- %d — #10137 : réenrôlement d'un serveur de page révoqué\n"
            "BEGIN;\n"
            "ALTER TABLE public.page_host_members ADD COLUMN revoked_by uuid;\n"
            "COMMENT ON COLUMN public.page_host_members.revoked_by IS\n"
            "  'Compte admin qui a révoqué ce membre serveur (%d)';\n"
            "CREATE TABLE public.page_host_server_key_events (\n"
            "  event_id bigserial PRIMARY KEY,\n"
            "  previous_fingerprint text NOT NULL\n"
            ");\n"
            "COMMIT;\n" % (number, number))


def _rollback(number: int) -> str:
    return ("-- Rollback of %d (#10137): the key replacement trace is removed\n"
            "BEGIN;\n"
            "LOCK TABLE public.page_host_server_key_events IN ACCESS EXCLUSIVE MODE;\n"
            "DO $$\n"
            "BEGIN\n"
            "  IF EXISTS (SELECT 1 FROM public.page_host_server_key_events) THEN\n"
            "    RAISE EXCEPTION '%d_ROLLBACK_REFUSED: a key replacement exists';\n"
            "  END IF;\n"
            "END $$;\n"
            "DROP TABLE IF EXISTS public.page_host_server_key_events;\n"
            "ALTER TABLE public.page_host_members DROP COLUMN revoked_by;\n"
            "COMMIT;\n"
            % (number, number))


def _policy(number: int, checksum: str, name="page_host_server_reenrol_repair"):
    return json.dumps({"schema": "ameesh-staging-migrations/1",
                       "declarations": {
                           "supabase/migrations/%d_%s.sql" % (number, name): {
                               "checksum": checksum, "lot": 10137,
                               "decision": 250472, "approval_option": "a",
                               "restore": "supabase/rollback/%d_restore.sql"
                                          % number}}},
                      indent=2) + "\n"


def _migration(number: int, name="page_host_server_reenrol_repair") -> str:
    return "supabase/migrations/%d_%s.sql" % (number, name)


def _restore(number: int) -> str:
    return "supabase/rollback/%d_restore.sql" % number


REWRITE_SQL = ("-- 847 — #10137 : journal des clés d'un serveur réenrôlé\n"
               "BEGIN;\n"
               "CREATE TABLE public.page_host_server_key_journal (\n"
               "  journal_id bigserial PRIMARY KEY,\n"
               "  server_key text NOT NULL,\n"
               "  previous_fingerprint text NOT NULL\n"
               ");\n"
               "COMMIT;\n")
# La réécriture garde des lignes héritées du fichier d'origine (comme les
# corps de fonction de 827 dans le cas réel) : lu sans renommages, le pur
# renommage les « déplaçait » et survivait par elles.
REWRITE_ROLLBACK = ("DROP TABLE IF EXISTS public.page_host_server_key_journal;\n"
                    "ALTER TABLE public.page_host_members DROP COLUMN revoked_by;\n")


class RenameOnlySurvivalTest(TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10736-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.repo.write(_migration(830), _sql(830))
        self.repo.write(_restore(830), _rollback(830))
        self.repo.write(DECLARATIONS, _policy(830, "40" * 32))
        self.repo.write("src/page_host.ts", "export const base = true;\n")
        self.base = self.repo.commit("rel-01: migration 830", agent="rel01")
        self.cache: dict = {}

    def survives(self, head, sha):
        return review_authors._commit_survives(
            self.repo.root, head, sha, self.cache, self.base)

    def renumber(self, *, extra=None):
        """rel-01 : 830 → 831, renommages et numéros changés ligne à ligne."""
        self.repo.git("mv", _migration(830), _migration(831))
        self.repo.git("mv", _restore(830), _restore(831))
        self.repo.write(_migration(831), _sql(831))
        self.repo.write(_restore(831), _rollback(831))
        self.repo.write(DECLARATIONS, _policy(831, "0f" * 32))
        if extra:
            extra()
        return self.repo.commit("rel-01: renumber 830 to 831", agent="rel01")

    def rewrite(self, *, sql=REWRITE_SQL):
        """claude2 repart de la base et réécrit tout sous 847."""
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("rm", "-q", _migration(830), _restore(830))
        name = "page_host_server_key_journal"
        self.repo.write(_migration(847, name), sql)
        self.repo.write(_restore(847), REWRITE_ROLLBACK)
        self.repo.write(DECLARATIONS, _policy(847, "ea" * 32, name))
        self.repo.write("src/page_host.ts", "export const rewritten = true;\n")
        return self.repo.commit("claude2: réécriture complète", agent="claude2")

    def test_a_pure_renumbering_is_recognised(self):
        renumber = self.renumber()
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, renumber, {}),
            {_migration(830): _migration(831), _restore(830): _restore(831)})

    def test_a_renumbering_whose_additions_all_vanished_does_not_survive(self):
        renumber = self.renumber()
        head = self.rewrite()
        self.assertFalse(self.survives(head, renumber))
        self.assertEqual(
            self.cache[("rename-only-ignored", head, renumber)]["renames"],
            {_migration(830): _migration(831), _restore(830): _restore(831)})

    def test_a_renumbering_with_a_surviving_addition_survives(self):
        renumber = self.renumber()
        head = self.rewrite(
            sql=REWRITE_SQL + "  'Compte admin qui a révoqué ce membre "
                              "serveur (831)';\n")
        self.assertTrue(self.survives(head, renumber))

    def test_a_rename_with_a_pure_removal_keeps_the_3220_rule(self):
        # Le renommage retire aussi une ligne sans la remplacer : c'est un
        # contenu d'auteur, le doute #3220/B8 garde l'auteur.
        def drop_comment():
            text = _sql(831).replace(
                "COMMENT ON COLUMN public.page_host_members.revoked_by IS\n"
                "  'Compte admin qui a révoqué ce membre serveur (831)';\n", "")
            self.repo.write(_migration(831), text)
        mixed = self.renumber(extra=drop_comment)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, mixed, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, mixed))
        self.assertNotIn(("rename-only-ignored", head, mixed), self.cache)

    def test_a_rename_with_an_added_file_keeps_the_3220_rule(self):
        def add_test():
            self.repo.write("supabase/tests/831_reenrol_test.sql",
                            "SELECT plan(1);\nSELECT ok(true, 'reenrol');\n")
        mixed = self.renumber(extra=add_test)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, mixed, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, mixed))

    def test_a_deletion_without_rename_keeps_the_3220_rule(self):
        self.repo.git("rm", "-q", _restore(830))
        deletion = self.repo.commit("rel-01: drop rollback", agent="rel01")
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, deletion, {}),
            {})


class RenameOnlyReadingTest(_RewriteFixture):
    """La lecture des auteurs ne reporte plus la famille d'une pure
    renumérotation disparue, et la nomme (#10736)."""

    def _build_head_a(self):
        self.repo.write(_migration(830), _sql(830))
        self.repo.write(_restore(830), _rollback(830))
        self.repo.write(DECLARATIONS, _policy(830, "40" * 32))
        self.base = self.repo.commit("base: migration 830")
        self.repo.write("src/page_host.ts", "export const lot = true;\n")
        self.author = self.repo.commit("impl: lot", agent="impl")
        self.receipt("impl", "deepseek", [self.author])
        self.repo.git("mv", _migration(830), _migration(831))
        self.repo.git("mv", _restore(830), _restore(831))
        self.repo.write(_migration(831), _sql(831))
        self.repo.write(_restore(831), _rollback(831))
        self.repo.write(DECLARATIONS, _policy(831, "0f" * 32))
        self.fix = self.repo.commit("rel-01: renumber", agent="rel01")
        self.receipt("rel01", "codex", [self.fix])
        self.head_a = self.fix
        self.db.execute("UPDATE work_items SET branch_target = %s WHERE id = %s",
                        (self.base, self.lot))
        self.freeze(self.head_a)

    def test_the_vanished_renumbering_no_longer_carries_its_family(self):
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("rm", "-q", _migration(830), _restore(830))
        name = "page_host_server_key_journal"
        self.repo.write(_migration(847, name), REWRITE_SQL)
        self.repo.write(_restore(847), REWRITE_ROLLBACK)
        self.repo.write(DECLARATIONS, _policy(847, "ea" * 32, name))
        head = self.repo.commit("impl: réécriture", agent="impl")
        self.receipt("impl", "deepseek", [head])
        freeze = self.freeze(head)
        milestone = {"id": int(freeze["id"]), "sha": head, "actor": "impl",
                     "at_ts": freeze.get("at_ts")}
        exclusions: list = []
        authors, unknown, _correctors = review_authors.reading(
            self.db, self.lot_item(), milestone, [head], self.repo.root,
            FAMILIES, base=self.base, head=head, exclusions_out=exclusions)
        self.assertEqual(unknown, [])
        self.assertNotIn("codex", {row["family"] for row in authors})
        traced = [row for row in exclusions if row.get("renames")]
        self.assertEqual(len(traced), 1, exclusions)
        self.assertEqual(traced[0]["commit"], self.fix)
        self.assertIn("#10736", traced[0]["reason"])

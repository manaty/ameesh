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

import hashlib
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


def _sum(text: str) -> str:
    """Le checksum staging d'un SQL (sha256 de ses octets)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
        self.repo.write(DECLARATIONS, _policy(830, _sum(_sql(830))))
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
        self.repo.write(DECLARATIONS, _policy(831, _sum(_sql(831))))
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

    def test_a_rename_with_a_business_substitution_keeps_the_3220_rule(self):
        # B cx2/dev5 : une ligne remplacée 1:1 qui change autre chose que le
        # numéro est un contenu métier ; le commit n'est pas un pur renommage.
        def substitute():
            text = _sql(831).replace(
                "  previous_fingerprint text NOT NULL\n",
                "  replaced_fingerprint text NOT NULL\n")
            self.repo.write(_migration(831), text)
        mixed = self.renumber(extra=substitute)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, mixed, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, mixed))
        self.assertNotIn(("rename-only-ignored", head, mixed), self.cache)

    def test_a_rename_without_any_line_change_survives_by_its_path_only(self):
        # B dev5 : `git mv` seul. Tête réécrite sans le chemin renommé : il ne
        # survit pas ; tête qui porte le nouveau chemin : il survit.
        self.repo.git("mv", _restore(830), _restore(831))
        renamed = self.repo.commit("rel-01: rename rollback", agent="rel01")
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, renamed, {}),
            {_restore(830): _restore(831)})
        head = self.rewrite()
        self.assertFalse(self.survives(head, renamed))
        self.assertIn(("rename-only-ignored", head, renamed), self.cache)
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("mv", _restore(830), _restore(831))
        self.repo.write("src/page_host.ts", "export const other = true;\n")
        kept = self.repo.commit("claude2: même renommage", agent="claude2")
        self.assertTrue(self.survives(kept, renamed))

    def test_renumbered_lines_of_the_real_case(self):
        # Mesuré sur Nexlink 77e3438 : littéral et checksum prouvé. Sa ligne
        # 28 réécrit un commentaire (texte d'auteur ajouté) : elle n'est pas
        # une renumérotation, et 77e3438 garde la règle #3220 (arbitrage
        # mesh-design #259856 ; 7bfae706 sort par provenance-exit/1).
        number = ("830", "831")
        ok = review_authors._renumbered_line
        proven = {("40" * 32, "0f" * 32)}
        self.assertTrue(ok("x.sql", "SELECT ('83000000-0001-4000'||n)::uuid $$;",
                           "SELECT ('83100000-0001-4000'||n)::uuid $$;", number))
        self.assertTrue(ok("x.sql", "-- 830 : trace du réenrôlement",
                           "-- 831 : trace du réenrôlement", number))
        self.assertTrue(ok(DECLARATIONS, '      "checksum": "%s",' % ("40" * 32),
                           '      "checksum": "%s",' % ("0f" * 32), number,
                           proven))
        # B cx2/dev5 : checksum non prouvé, commentaire réécrit.
        self.assertFalse(ok(DECLARATIONS, '      "checksum": "%s",' % ("40" * 32),
                            '      "checksum": "%s",' % ("ab" * 32), number,
                            proven))
        self.assertFalse(ok("x.sql", "-- 830 autorise acces",
                            "-- 831 interdit acces", number))
        self.assertFalse(ok("x.sql",
                            "-- release suivante. Numéro 830 (828 est pris par #10291).",
                            "-- release suivante. Numéro 831 (828 = #10291, 830 = #10313).",
                            number))
        self.assertFalse(ok("x.sql", "SELECT alpha_from_original;",
                            "SELECT delta_changed;", number))
        self.assertFalse(ok("x.sql", "SELECT 830, alpha;", "SELECT 831, delta;",
                            number))

    def test_a_rewritten_comment_keeps_the_3220_rule(self):
        # B cx2/dev5 : « -- 830 autorise acces » → « -- 831 interdit acces ».
        def reword():
            self.repo.write(_migration(831), _sql(831).replace(
                "-- 831 — #10137 : réenrôlement", "-- 831 — #10137 : refus du réenrôlement"))
            self.repo.write(DECLARATIONS, _policy(831, _sum(_sql(831).replace(
                "-- 831 — #10137 : réenrôlement", "-- 831 — #10137 : refus du réenrôlement"))))
        mixed = self.renumber(extra=reword)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, mixed, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, mixed))

    def test_an_unproven_checksum_keeps_the_3220_rule(self):
        # B cx2/dev5 : un checksum qui n'est pas celui du fichier renuméroté.
        def forge():
            self.repo.write(DECLARATIONS, _policy(831, "ab" * 32))
        mixed = self.renumber(extra=forge)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, mixed, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, mixed))

    def test_a_rename_without_number_is_recognised(self):
        # B dev5 : `git mv src/foo.py src/bar.py` seul ; la tête n'a plus ni
        # le chemin ni le contenu : il ne survit pas.
        self.repo.write("src/foo.py", "def page_host_reenrol_helper():\n"
                                      "    return 'page host reenrol helper'\n")
        self.base = self.repo.commit("base: foo", agent="rel01")
        self.repo.git("mv", "src/foo.py", "src/bar.py")
        renamed = self.repo.commit("rel-01: rename", agent="rel01")
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, renamed, {}),
            {"src/foo.py": "src/bar.py"})
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("rm", "-q", "src/foo.py")
        self.repo.write("src/page_host.ts", "export const other = true;\n")
        head = self.repo.commit("claude2: retrait", agent="claude2")
        self.assertFalse(self.survives(head, renamed))

    def test_the_real_77e3438_comment_keeps_the_3220_rule(self):
        # Reproduction fidèle de 77e3438 : renumérotation complète (noms,
        # numéros, checksum prouvé) plus sa ligne 28, qui ajoute du texte
        # d'auteur. Hors périmètre (mesh-design #259856) : règle #3220.
        real_before = ("-- release suivante. Numéro 830 (828 est pris par "
                       "#10291). Rollback :\n")
        real_after = ("-- release suivante. Numéro 831 (828 = #10291, "
                      "829 = #10295, 830 = #10313). Rollback :\n")
        self.repo.write(_migration(830), _sql(830) + real_before)
        self.repo.write(DECLARATIONS, _policy(830, _sum(_sql(830) + real_before)))
        self.base = self.repo.commit("rel-01: migration 830", agent="rel01")

        def real_line():
            self.repo.write(_migration(831), _sql(831) + real_after)
            self.repo.write(DECLARATIONS,
                            _policy(831, _sum(_sql(831) + real_after)))
        real = self.renumber(extra=real_line)
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, real, {}), {})
        head = self.rewrite()
        self.assertTrue(self.survives(head, real))

    def test_a_numbered_and_a_plain_rename_together_are_recognised(self):
        # B dev5 : 830_x.sql → 831_x.sql et src/foo.py → src/bar.py dans le
        # même commit, sans ligne changée ; tout a disparu de la tête.
        self.repo.write("src/foo.py", "def page_host_reenrol_helper():\n"
                                      "    return 'page host reenrol helper'\n")
        self.base = self.repo.commit("base: foo", agent="rel01")
        self.repo.git("mv", _restore(830), _restore(831))
        self.repo.git("mv", "src/foo.py", "src/bar.py")
        renamed = self.repo.commit("rel-01: renames", agent="rel01")
        self.assertEqual(
            review_authors._rename_only_sources(self.repo.root, renamed, {}),
            {_restore(830): _restore(831), "src/foo.py": "src/bar.py"})
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("rm", "-q", _restore(830), "src/foo.py")
        self.repo.write("src/page_host.ts", "export const other = true;\n")
        head = self.repo.commit("claude2: retrait", agent="claude2")
        self.assertFalse(self.survives(head, renamed))

    def test_a_reused_new_path_with_other_content_does_not_survive(self):
        # B dev5 : `git mv` seul ; la tête porte le nouveau chemin avec un
        # contenu entièrement différent : aucune ligne ne survit.
        self.repo.git("mv", _restore(830), _restore(831))
        renamed = self.repo.commit("rel-01: rename rollback", agent="rel01")
        self.repo.git("reset", "-q", "--hard", self.base)
        self.repo.git("rm", "-q", _restore(830))
        self.repo.write(_restore(831),
                        "DROP TABLE IF EXISTS public.page_host_server_key_journal;\n")
        head = self.repo.commit("claude2: autre rollback", agent="claude2")
        self.assertFalse(self.survives(head, renamed))


class RenameOnlyReadingTest(_RewriteFixture):
    """La lecture des auteurs ne reporte plus la famille d'une pure
    renumérotation disparue, et la nomme (#10736)."""

    def _build_head_a(self):
        self.repo.write(_migration(830), _sql(830))
        self.repo.write(_restore(830), _rollback(830))
        self.repo.write(DECLARATIONS, _policy(830, _sum(_sql(830))))
        self.base = self.repo.commit("base: migration 830")
        self.repo.write("src/page_host.ts", "export const lot = true;\n")
        self.author = self.repo.commit("impl: lot", agent="impl")
        self.receipt("impl", "deepseek", [self.author])
        self.repo.git("mv", _migration(830), _migration(831))
        self.repo.git("mv", _restore(830), _restore(831))
        self.repo.write(_migration(831), _sql(831))
        self.repo.write(_restore(831), _rollback(831))
        self.repo.write(DECLARATIONS, _policy(831, _sum(_sql(831))))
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

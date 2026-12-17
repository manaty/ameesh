# SPDX-License-Identifier: AGPL-3.0-only
"""#10717 — les lignes structurelles d'une déclaration staging ne font plus
survivre l'auteur d'un lot entièrement réécrit.

Cas réel Nexlink #10137 : claude2 réécrit seul tout le lot (SQL, rollback,
nouveau nom de migration). Trois lignes de l'entrée de
`.ameesh/staging-migrations.json`, imposées par le format (`"lot": 10137,`,
`"decision": 250472,`, `"restore": "supabase/rollback/847_restore.sql"`),
faisaient survivre le commit codex : la sortie (a) de #10676 était
inatteignable pour tout lot SQL déclaré au staging.

Témoins : (1) réécriture complète d'un lot déclaré : le commit reporté ne
survit plus, et la lecture trace les clés ignorées ; (2) une ligne de
justification identique survit toujours ; (3) un SQL ou un rollback
identique survit toujours ; (4) une entrée intacte dans la tête garde la
règle normale, un renommage n'est pas une réécriture ; un commit qui ne
porte que des lignes structurelles d'une entrée réécrite ne survit plus ; (5) la lecture des auteurs ne reporte plus la famille et
nomme l'exclusion.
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
OTHER = {"supabase/migrations/846_other.sql": {
    "checksum": "1" * 64, "lot": 9000,
    "restore": "supabase/rollback/846_restore.sql"}}
JUSTIFICATION = "#10137: the trigger only journals the reenrolled key"


def _policy(entries) -> str:
    declared = dict(OTHER)
    declared.update(entries)
    return json.dumps({"schema": "ameesh-staging-migrations/1",
                       "declarations": declared}, indent=2) + "\n"


def _entry(checksum, **extra):
    entry = {"checksum": checksum, "lot": 10137, "decision": 250472,
             "approval_option": "a",
             "restore": "supabase/rollback/847_restore.sql"}
    entry.update(extra)
    return entry


CODEX_SQL = ("CREATE TABLE page_host_reenrol_repair (\n"
             "  server_id uuid PRIMARY KEY REFERENCES page_hosts(id)\n"
             ");\n")
CODEX_ROLLBACK = "DROP TABLE IF EXISTS page_host_reenrol_repair;\n"
CLAUDE_SQL = ("CREATE TABLE page_host_server_key_journal (\n"
              "  journal_id bigserial PRIMARY KEY,\n"
              "  server_key text NOT NULL\n"
              ");\n")
CLAUDE_ROLLBACK = "DROP TABLE IF EXISTS page_host_server_key_journal;\n"


def _write_base(repo):
    repo.write(DECLARATIONS, _policy({}))
    repo.write("src/page_host.ts", "export const base = true;\n")
    return repo.commit("base")


def _write_codex(repo, **extra):
    repo.write("supabase/migrations/847_page_host_server_reenrol_repair.sql",
               CODEX_SQL)
    repo.write("supabase/rollback/847_restore.sql", CODEX_ROLLBACK)
    repo.write(DECLARATIONS, _policy({
        "supabase/migrations/847_page_host_server_reenrol_repair.sql":
            _entry("4f" * 32, **extra)}))
    return repo.commit("codex1: preserve reenrolment audit", agent="codex1")


def _write_rewrite(repo, *, sql=CLAUDE_SQL, rollback=CLAUDE_ROLLBACK, **extra):
    repo.write("supabase/migrations/847_page_host_server_key_journal.sql", sql)
    repo.write("supabase/rollback/847_restore.sql", rollback)
    repo.write(DECLARATIONS, _policy({
        "supabase/migrations/847_page_host_server_key_journal.sql":
            _entry("ea" * 32, **extra)}))
    repo.write("src/page_host.ts", "export const rewritten = true;\n")
    return repo.commit("claude2: réécriture complète", agent="claude2")


class StructuralDeclarationSurvivalTest(TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10717-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.base = _write_base(self.repo)
        self.cache: dict = {}

    def survives(self, head, sha):
        return review_authors._commit_survives(
            self.repo.root, head, sha, self.cache, self.base)

    def rewrite(self, **kwargs):
        self.repo.git("reset", "-q", "--hard", self.base)
        old = "supabase/migrations/847_page_host_server_reenrol_repair.sql"
        if os.path.exists(os.path.join(self.repo.root, old)):
            self.repo.git("rm", "-q", old)      # réécriture : l'ancien SQL part
        return _write_rewrite(self.repo, **kwargs)

    def test_a_full_rewrite_of_a_declared_lot_drops_the_carried_commit(self):
        codex = _write_codex(self.repo)
        head = self.rewrite()
        self.assertFalse(self.survives(head, codex))
        self.assertEqual(self.cache[("structural-ignored", head, codex)],
                         {"path": DECLARATIONS,
                          "keys": ["approval_option", "decision", "lot",
                                   "restore"]})

    def test_an_identical_justification_line_still_survives(self):
        codex = _write_codex(self.repo,
                             previous_writes_justification=JUSTIFICATION)
        head = self.rewrite(previous_writes_justification=JUSTIFICATION)
        self.assertTrue(self.survives(head, codex))

    def test_an_identical_sql_line_still_survives(self):
        codex = _write_codex(self.repo)
        head = self.rewrite(sql=CLAUDE_SQL + CODEX_SQL.splitlines()[1] + "\n")
        self.assertTrue(self.survives(head, codex))

    def test_an_identical_rollback_still_survives(self):
        codex = _write_codex(self.repo)
        head = self.rewrite(rollback=CODEX_ROLLBACK)
        self.assertTrue(self.survives(head, codex))

    def test_an_intact_entry_keeps_the_normal_rule(self):
        # Une entrée gardée telle quelle (même chemin, même checksum) : ses
        # lignes structurelles ne sont pas ignorées, rien n'est tracé.
        codex = _write_codex(self.repo)
        self.repo.write("src/page_host.ts", "export const kept = true;\n")
        head = self.repo.commit("claude2: suite", agent="claude2")
        self.assertTrue(self.survives(head, codex))
        self.assertNotIn(("structural-ignored", head, codex), self.cache)

    def _declared_base(self, **extra):
        entry = {"checksum": "4f" * 32, "lot": 10137,
                 "restore": "supabase/rollback/847_restore.sql"}
        entry.update(extra)
        self.repo.write(DECLARATIONS, _policy({
            "supabase/migrations/847_page_host_server_reenrol_repair.sql":
                entry}))
        self.repo.write("supabase/migrations/847_page_host_server_reenrol_repair.sql",
                        CODEX_SQL)
        self.base = self.repo.commit("base déclarée")

    def _decide(self, decision=250472):
        self.repo.write(DECLARATIONS, _policy({
            "supabase/migrations/847_page_host_server_reenrol_repair.sql":
                _entry("4f" * 32, decision=decision)}))
        return self.repo.commit("rel-01: décision", agent="rel01")

    def test_a_structural_only_commit_does_not_survive_a_rewrite(self):
        # B cx2/dev3 : un commit qui ne pose que la décision n'a écrit aucun
        # contenu d'auteur ; l'exclusion prouvée n'est pas le diff vide du
        # repli final. Entrée réécrite : la famille ne survit plus.
        self._declared_base()
        decision = self._decide()
        head = self.rewrite()
        self.assertFalse(self.survives(head, decision))
        self.assertEqual(
            self.cache[("structural-ignored", head, decision)]["keys"],
            ["approval_option", "decision"])

    def test_a_changed_decision_does_not_survive_a_rewrite(self):
        # `"decision": 1` → `250472` : le retrait structurel suit l'exclusion.
        self._declared_base(decision=1, approval_option="a")
        decision = self._decide()
        head = self.rewrite()
        self.assertFalse(self.survives(head, decision))

    def test_a_removal_in_an_intact_entry_still_survives(self):
        # B cx2 : le commit ajoute la décision de l'entrée A (réécrite par la
        # tête) et retire celle de l'entrée B (intacte). Seul l'ajout de A
        # est exclu ; le retrait de B reste effectif et garde l'auteur.
        other = "supabase/migrations/846_other.sql"
        a_path = "supabase/migrations/847_page_host_server_reenrol_repair.sql"
        a_entry = {"checksum": "4f" * 32, "lot": 10137,
                   "restore": "supabase/rollback/847_restore.sql"}

        def policy(a, b):
            return json.dumps({"schema": "ameesh-staging-migrations/1",
                               "declarations": {other: b, a_path: a}},
                              indent=2) + "\n"

        self.repo.write(DECLARATIONS, policy(
            a_entry, dict(decision=777001, **OTHER[other])))
        self.repo.write(a_path, CODEX_SQL)
        self.base = self.repo.commit("base déclarée")
        self.repo.write(DECLARATIONS, policy(
            dict(decision=250472, **a_entry), dict(OTHER[other])))
        mixed = self.repo.commit("rel-01: décision A, retrait B", agent="rel01")
        self.repo.git("rm", "-q", a_path)
        self.repo.write("supabase/migrations/847_page_host_server_key_journal.sql",
                        CLAUDE_SQL)
        self.repo.write(DECLARATIONS, policy(
            dict(decision=250472, **dict(a_entry, checksum="ea" * 32)),
            dict(OTHER[other])))
        head = self.repo.commit("claude2: réécriture de A", agent="claude2")
        added, removed, _binary = review_authors._commit_lines(
            self.repo.root, mixed)
        self.assertEqual(added, {DECLARATIONS: ['      "decision": 250472,']})
        self.assertEqual(removed, {DECLARATIONS: ['      "decision": 777001,']})
        self.assertTrue(self.survives(head, mixed))

    def test_a_structural_only_commit_on_an_intact_entry_survives(self):
        self._declared_base()
        decision = self._decide()
        self.repo.write("src/page_host.ts", "export const kept = true;\n")
        head = self.repo.commit("claude2: suite", agent="claude2")
        self.assertTrue(self.survives(head, decision))
        self.assertNotIn(("structural-ignored", head, decision), self.cache)

    def test_a_renamed_declaration_in_a_separate_commit_keeps_its_author(self):
        # B cx2 : le SQL et son entrée sont posés par un commit, la décision
        # par un autre (codex), qui touche aussi un autre fichier. La tête
        # renomme la migration sans changer son contenu (même checksum) et
        # réécrit l'autre fichier : un renommage n'est pas une réécriture, la
        # ligne de décision de codex survit.
        old = "supabase/migrations/831_page_host_server_reenrol_repair.sql"
        new = "supabase/migrations/847_page_host_server_reenrol_repair.sql"
        declared = {"checksum": "4f" * 32, "lot": 10137,
                    "restore": "supabase/rollback/847_restore.sql"}
        self.repo.write(old, CODEX_SQL)
        self.repo.write(DECLARATIONS, _policy({old: dict(declared)}))
        self.base = self.repo.commit("rel-01: SQL et entrée", agent="rel01")
        self.repo.write(DECLARATIONS, _policy({old: _entry("4f" * 32)}))
        self.repo.write("src/page_host.ts",
                        "export const decidedByCodex = true;\n")
        decision = self.repo.commit("codex1: décision", agent="codex1")
        self.repo.git("mv", old, new)
        self.repo.write(DECLARATIONS, _policy({new: _entry("4f" * 32)}))
        self.repo.write("src/page_host.ts", "export const rewritten = true;\n")
        head = self.repo.commit("claude2: renommage", agent="claude2")
        self.assertTrue(self.survives(head, decision))
        self.assertNotIn(("structural-ignored", head, decision), self.cache)

    def test_a_renamed_sql_with_a_new_checksum_is_not_a_rewrite(self):
        # Le blob du SQL déclaré, retrouvé sous un autre chemin de la tête,
        # garde l'entrée même si son checksum a changé.
        codex = _write_codex(self.repo)
        self.repo.git("mv",
                      "supabase/migrations/847_page_host_server_reenrol_repair.sql",
                      "supabase/migrations/848_page_host_server_reenrol_repair.sql")
        self.repo.write(DECLARATIONS, _policy({
            "supabase/migrations/848_page_host_server_reenrol_repair.sql":
                _entry("ab" * 32)}))
        head = self.repo.commit("claude2: renumérotation", agent="claude2")
        self.assertTrue(self.survives(head, codex))
        self.assertNotIn(("structural-ignored", head, codex), self.cache)

    def test_free_text_and_checksum_are_never_structural(self):
        for line in ('"checksum": "%s",' % ("ea" * 32),
                     '"previous_writes_justification": "x",',
                     '"rejects_previous_writes": false,',
                     '"lot": "10137 et suivants",'):
            self.assertIsNone(
                review_authors._STRUCTURAL_DECLARATION_LINE.match(line), line)


class StructuralDeclarationReadingTest(_RewriteFixture):
    """La lecture des auteurs ne reporte plus la famille d'une entrée
    réécrite, et nomme les clés ignorées (#10717)."""

    def _build_head_a(self):
        self.base = _write_base(self.repo)
        self.repo.write("src/page_host.ts", "export const lot = true;\n")
        self.author = self.repo.commit("impl: lot", agent="impl")
        self.receipt("impl", "deepseek", [self.author])
        self.fix = _write_codex(self.repo)
        self.receipt("cx3", "codex", [self.fix])
        self.head_a = self.fix
        self.db.execute("UPDATE work_items SET branch_target = %s WHERE id = %s",
                        (self.base, self.lot))
        self.freeze(self.head_a)

    def test_the_rewritten_declaration_no_longer_carries_codex(self):
        self.repo.git("reset", "-q", "--hard", self.base)
        head = _write_rewrite(self.repo)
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
        traced = [row for row in exclusions if row.get("keys")]
        self.assertEqual(len(traced), 1, exclusions)
        self.assertEqual(traced[0]["commit"], self.fix)
        self.assertEqual(traced[0]["path"], DECLARATIONS)
        self.assertEqual(traced[0]["keys"],
                         ["approval_option", "decision", "lot", "restore"])
        self.assertIn("#10717", traced[0]["reason"])

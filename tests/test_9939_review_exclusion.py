# SPDX-License-Identifier: AGPL-3.0-only
"""#9939 — l'exclusion de famille par lot est honorée par la désignation.

Constat #9935 : l'orchestrateur avait écrit « DeepSeek est exclu pour ce lot
confidentiel » dans une note libre ; la désignation automatique du gel ne la
lisait pas et remettait la famille exclue dans le siège, la porte pouvait
compter son avis.

Témoins : la déclaration réservée `reviews-exclude:` n'est écrite que par la
commande du pilote, avec sa preuve structurée (une note libre, même du bon
préfixe, ne compte jamais) ; une famille inconnue ou l'exclusion de toutes les
familles est refusée ; `none` retire l'exclusion ; au gel, la famille exclue
n'est jamais désignée et le compte requis reste inchangé (attente explicite) ;
une famille exclue après le gel est retirée de la colonne et remplacée quand
une autre famille est disponible ; la porte de fusion ne compte pas son `ok`.
"""
from __future__ import annotations

import dataclasses
import os
import types
import unittest
from unittest import mock

from ameesh import freeze_families as ff
from ameesh import merge_queue
from ameesh import review_designation as rd
from ameesh import review_designation_pg as pg
from ameesh import review_exclusion, work
from ameesh.work_reviewers import designated

from . import test_2447_review_designation_activation as base
from .support import PgTestCase

SHA = "a" * 40
BASE = "b" * 40


def mark(number: int, actor: str) -> dict:
    return {"kind": "verdict", "id": number, "actor": actor, "verdict": "ok",
            "sha": SHA, "at_ts": 100.0 + number}


class _GateDb:
    """Assez de base pour le refus anticipé de la porte (`query` lisible)."""

    def query(self, *_args, **_kwargs):
        return []


class ReviewExclusionDeclarationTest(base._ActivationFixture, PgTestCase):
    """La déclaration réservée, sa preuve, et les refus du geste."""

    def exclude(self, families, *, reason="clés et prod hors modèle", complete=True):
        return review_exclusion.set_families(
            self.cfg, self.db, self.lot, families, reason=reason,
            actor="human:smichea", complete=complete)

    def evidence_of(self, prefix):
        rows = self.db.query(
            "SELECT evidence FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE %s ORDER BY id DESC LIMIT 1",
            (self.lot, prefix + "%"))
        return (rows[0].get("evidence") if rows else None)

    def test_the_declaration_is_journaled_with_its_evidence_and_read_back(self):
        out = self.exclude(["codex"])

        self.assertTrue(out["changed"])
        self.assertEqual(out["families"], ("codex",))
        self.assertEqual(out["previous"], ())
        self.assertEqual(out["actor"], "human:smichea")
        notes = self.notes(review_exclusion.PREFIX)
        self.assertEqual(len(notes), 1)
        self.assertEqual(review_exclusion.parse(notes[0]), frozenset({"codex"}))
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset({"codex"}))
        evidence = self.evidence_of(review_exclusion.PREFIX)
        self.assertIsInstance(evidence, dict)
        self.assertEqual(evidence["schema"], review_exclusion.EVIDENCE_SCHEMA)
        self.assertEqual(evidence["families"], ["codex"])
        self.assertEqual(evidence["actor"], "human:smichea")

    def test_a_free_text_note_cannot_declare_an_exclusion(self):
        with self.assertRaises(work.WorkError):
            work.note(self.db, self.lot,
                      "reviews-exclude: claude — note libre",
                      actor="human:smichea")
        # Même écrit en contournant la commande, sans preuve structurée, la
        # ligne ne compte pas : le préfixe seul ne fait pas l'exclusion.
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, %s, %s, %s)",
            (self.lot, "build", "reviews-exclude: claude — note libre", "author"))
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset())

    def test_an_unknown_family_and_the_whole_canon_are_refused(self):
        with self.assertRaises(work.WorkError):
            self.exclude(["gemini"])
        with self.assertRaises(work.WorkError):
            self.exclude(["claude", "codex", "deepseek"])
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset())

    def test_clear_withdraws_and_is_idempotent(self):
        self.exclude(["codex"])
        cleared = self.exclude([])

        self.assertTrue(cleared["changed"])
        self.assertEqual(cleared["families"], ())
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset())
        self.assertEqual(review_exclusion.parse(self.notes(
            review_exclusion.PREFIX)[-1]), frozenset())
        again = self.exclude([])
        self.assertFalse(again["changed"])
        self.assertEqual(len(self.notes(review_exclusion.PREFIX)), 2)


class ReviewExclusionDesignationTest(base._ActivationFixture, PgTestCase):
    """Le gel, la colonne des relecteurs et la reprise après déclaration."""

    def exclude(self, families, *, complete=True):
        return review_exclusion.set_families(
            self.cfg, self.db, self.lot, families,
            reason="lot confidentiel", actor="human:smichea",
            complete=complete)

    def test_before_a_freeze_the_excluded_family_is_never_seated(self):
        # Un seul avis requis : sans exclusion, la sélection choisit claude
        # (r1) avant codex ; claude exclu, elle doit désigner codex seul.
        self.canon = base._Canon(
            os.path.join(self.tmp, "canon-exclusion-1"),
            federation=base.FEDERATION.replace("            reviews: 2",
                                               "            reviews: 1"))
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")
        self.exclude(["claude"], complete=False)
        _row, out = self.freeze()

        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(out["required"], 1, out)
        self.assertEqual([r["name"] for r in out.get("reviewers") or ()], ["r2"])
        self.assertEqual([r["family"] for r in out.get("reviewers") or ()],
                         ["codex"])

    def test_excluding_a_seated_family_retires_it_and_it_can_come_back(self):
        _row, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        seated = {r["name"]: r["family"] for r in out["reviewers"]}
        codex = next(name for name, family in seated.items() if family == "codex")

        retired = self.exclude(["codex"])

        completion = retired["designation"]
        self.assertEqual(completion["state"], rd.WAITING, completion)
        self.assertEqual(designated(work.get(self.db, self.lot)), ["r1"])
        self.assertNotIn(codex, designated(work.get(self.db, self.lot)))
        waiting = [pg.designation_of(row) for row in self.marks()]
        waiting = [row for row in waiting if row and row.get("state") == rd.WAITING]
        self.assertTrue(waiting)
        self.assertEqual([r["name"] for r in waiting[-1]["reviewers"]], ["r1"])

        cleared = self.exclude([])
        completed = cleared["designation"]
        self.assertEqual(completed["state"], rd.DESIGNATED, completed)
        self.assertEqual(sorted(r["family"] for r in completed["reviewers"]),
                         ["claude", "codex"])
        self.assertEqual(designated(work.get(self.db, self.lot)), ["r1", codex])

    def test_the_cli_declares_then_clears_the_exclusion(self):
        _row, out = self.freeze()
        codex = next(r["name"] for r in out["reviewers"] if r["family"] == "codex")
        env = self.env(AMEESH_CANON=self.canon.root, AMEESH_CANON_REF="HEAD")

        proc = self.mesh("work", "reviewer", str(self.lot), "--exclude-family",
                         "codex", "--reason", "lot confidentiel", "--actor",
                         "human:smichea", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("model families excluded from review: codex", proc.stdout)
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset({"codex"}))
        self.assertNotIn(codex, designated(work.get(self.db, self.lot)))

        cleared = self.mesh("work", "reviewer", str(self.lot),
                            "--clear-exclusions", "--actor", "human:smichea",
                            env=env)
        self.assertEqual(cleared.returncode, 0, cleared.stdout + cleared.stderr)
        self.assertIn("model families excluded from review: none", cleared.stdout)
        self.assertEqual(review_exclusion.families(self.db, self.lot),
                         frozenset())

        refused = self.mesh("work", "reviewer", str(self.lot),
                            "--exclude-family", "codex", "--floor", "2",
                            "--actor", "human:smichea", env=env)
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertIn("go alone", refused.stderr)


class ReviewGateExclusionTest(unittest.TestCase):
    """La porte ne compte pas un `ok` de la famille exclue (#9939)."""

    FAMILIES = {"author": "deepseek", "r1": "claude", "r2": "deepseek",
                "r3": "codex"}

    def gate(self, marks, excluded, required=2):
        def family_of(name):
            return self.FAMILIES.get(str(name or ""), "")

        with mock.patch.object(merge_queue, "_waiver",
                               return_value=(False, "", {"assignee": "author"})), \
                mock.patch("ameesh.review_exclusion.families",
                           return_value=frozenset(excluded)):
            return merge_queue.review_gate(
                _GateDb(), marks, SHA,
                klass={"class": "normal", "base_sha": BASE},
                item={"id": 1, "assignee": "author"}, required=required,
                family_of=family_of)

    def test_the_excluded_family_ok_is_not_counted(self):
        # Trois avis rendus, deux requis : la porte lit la plage et écarte
        # l'avis de la famille exclue sans bloquer les deux autres.
        out = self.gate([mark(1, "r1"), mark(2, "r2"), mark(3, "r3")],
                        {"deepseek"})

        self.assertTrue(out["ok"], out)
        self.assertEqual([row["actor"] for row in out["accepted"]], ["r1", "r3"])
        self.assertEqual(out["required"], 2)
        self.assertEqual(out["excluded_families"], ["deepseek"])
        self.assertEqual([(row["actor"], row["reason"]) for row in out["rejected"]],
                         [("r2", "excluded-family")])

    def test_an_exclusion_never_lowers_the_required_count(self):
        out = self.gate([mark(1, "r2")], {"deepseek"})

        self.assertFalse(out["ok"], out)
        self.assertEqual(out["required"], 2)
        self.assertEqual(out["accepted"], [])
        self.assertEqual([(row["actor"], row["reason"]) for row in out["rejected"]],
                         [("r2", "excluded-family")])
        self.assertIn("excluded for this lot", out["why"])

    def test_without_a_declaration_the_other_families_still_count(self):
        out = self.gate([mark(1, "r1"), mark(2, "r3")], set())

        self.assertTrue(out["ok"], out)
        self.assertEqual(out["excluded_families"], [])
        self.assertEqual([row["actor"] for row in out["accepted"]], ["r1", "r3"])


def _freeze_inputs(*, authors, excluded=(), required=2):
    return types.SimpleNamespace(
        policy=types.SimpleNamespace(
            required=required, families=("claude", "codex", "deepseek"),
            risk="sensitive", review_independence=(True, True)),
        authors=list(authors), correctors=[], manual_seats=[],
        unknown_authors=[], author_commits={}, commit_families={},
        global_families=set(), excluded_families=set(excluded),
        item={"assignee": "author"})


class FreezeFamiliesExclusionTest(unittest.TestCase):
    """Le gel ne croit pas relisible une tête que l'exclusion vide."""

    def test_an_excluded_family_is_not_available_for_the_freeze(self):
        authors = [{"name": "author", "family": "claude"}]
        open_verdict = ff.assess(_freeze_inputs(authors=authors))
        self.assertEqual(open_verdict["state"], "ok")
        self.assertEqual(open_verdict["eligible"], ["codex", "deepseek"])

        excluded = ff.assess(_freeze_inputs(authors=authors,
                                           excluded={"deepseek"}))
        self.assertEqual(excluded["state"], "short", excluded)
        self.assertEqual(excluded["eligible"], ["codex"])
        self.assertEqual(excluded["excluded_families"], ["deepseek"])
        self.assertIn("excluded by the lot: deepseek",
                      ff.message(_freeze_inputs(authors=authors,
                                                excluded={"deepseek"}),
                                 excluded))

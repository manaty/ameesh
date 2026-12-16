# SPDX-License-Identifier: AGPL-3.0-only
"""#10676 — la sortie tracée quand la provenance #2924 rend deux familles impossibles.

Suite de #10671 (N1/N2 de mty-amh-impl-12) : une famille reportée laisse un
delta de commit avec moins de familles éligibles que `required` ; la porte, le
gel et la désignation échouent fermé. La décision pilote du 16/12 12:19 nomme
la sortie : (a) réécriture réelle par une seule famille, ou (b) décision
tracée. Témoins : porte fermée sans geste ; geste sur une autre tête sans
effet ; geste avec une famille éligible manquante refusé ; un lot SQL ou droits
exige une décision signée ; N2 : le repli `with_carried` unit la famille
reportée aux deltas de commit.
"""
from __future__ import annotations

import dataclasses
import json
import types
import unittest
from unittest import mock

from ameesh import (decisions, freeze_families, merge_queue, review_deltas as rdl,
                    review_designation as rd, review_provenance_exit as rpe, work)

from .support import PgTestCase
from .test_9758_familles_delta import FAMILIES, _FamiliesFixture
from ameesh import review_designation_activation as act

CODEX = "a" * 40
OTHER = "b" * 40
AUTHORS = ({"name": "codex1", "family": "codex"},
           {"name": "rel-01", "family": "deepseek"})
CRITICAL = "src/ameesh/work.py"
SQL = "supabase/migrations/0900_x.sql"
OPTIONS = [{"key": "a", "label": "sortie"}, {"key": "b", "label": "réécrire"}]


def _candidates():
    return [rd.Candidate("claude-r", "claude", True, 0),
            rd.Candidate("codex-r", "codex", True, 0),
            rd.Candidate("deepseek-r", "deepseek", True, 0)]


class PureRuleTest(unittest.TestCase):

    def test_line_round_trip_and_declaration(self):
        text = rpe.line(CODEX.upper(), "  contenu  reporté  ")
        self.assertEqual(rpe.parse(text), CODEX)
        self.assertTrue(rpe.is_note(text))
        self.assertIsNone(rpe.parse("provenance-exit: abc — x"))
        question = "Trancher ?\nprovenance-exit/1 lot=7 sha=%s grant=a\n" % CODEX
        self.assertEqual(rpe.validate_request(question, OPTIONS, 7)["sha"], CODEX)
        with self.assertRaises(rpe.ExitError):
            rpe.validate_request(question, OPTIONS, 8)
        with self.assertRaises(rpe.ExitError):
            rpe.parse_declaration(question.replace("grant=a", "grant=z"), OPTIONS)
        self.assertIsNone(rpe.validate_request("prose", OPTIONS, 7))

    def test_signature_required_for_sql_rights_and_doubt(self):
        def klass(*paths, **over):
            return dict({"files": [{"path": path} for path in paths]}, **over)
        self.assertFalse(rpe.signature_required(klass(CRITICAL)))
        self.assertFalse(rpe.signature_required(klass("deploy/x.sh", "README.md")))
        for name, value in {
                "sql": klass(CRITICAL, SQL),
                "migration": klass("src/ameesh/migrations/0900_x.sql"),
                "rights": klass("src/ameesh/identity.py"),
                "decisions": klass("src/ameesh/decisions.py"),
                "doubt": klass(CRITICAL, doubt=True),
                "no files": klass(),
                "production": klass(CRITICAL, production_reviews_floor=True),
                "unreadable floor": klass(CRITICAL, reviews_floor_unreadable="x"),
                "critical outside the prod scope": {
                    "files": [{"path": "app/api/pay.ts", "critical": True}]},
                "unreadable class": None}.items():
            with self.subTest(name):
                self.assertTrue(rpe.signature_required(value))

    def test_with_carried_is_idempotent_and_unites_the_carried_family(self):
        # N2 : un appelant qui passe des deltas bruts voit la famille reportée
        # unie à chaque delta de commit, plus son propre delta.
        built = rdl.delta_families([CODEX], {CODEX: {"codex"}}, {"deepseek"})
        self.assertEqual(rdl.with_carried(built, {"deepseek"}), built)
        self.assertEqual(rdl.with_carried([{"codex"}], {"deepseek"}), built)
        self.assertEqual(rdl.with_carried([{"codex"}], ()), [frozenset({"codex"})])

    def test_raw_deltas_select_like_delta_families(self):
        built = rdl.delta_families([CODEX], {CODEX: {"codex"}}, {"deepseek"})
        for deltas in (built, [{"codex"}]):
            with self.subTest(deltas=deltas):
                out = rd.select(required=2, authors=AUTHORS, families=FAMILIES,
                                candidates=_candidates(), deltas=deltas,
                                global_families={"deepseek"})
                self.assertEqual(out["state"], rd.WAITING, out)
                self.assertIn(rdl.IMPOSSIBLE_PROVENANCE, out["why"])
                self.assertIn("exit: (a)", out["why"])

    def test_exit_lets_the_designation_seat_every_eligible_family(self):
        deltas = rdl.delta_families([CODEX], {CODEX: {"codex"}}, {"deepseek"})
        out = rd.select(required=2, authors=AUTHORS, families=FAMILIES,
                        candidates=_candidates(), deltas=deltas,
                        global_families={"deepseek"}, provenance_exit=True)
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual({row["family"] for row in out["reviewers"]},
                         {"claude", "codex"})
        self.assertNotIn(rdl.IMPOSSIBLE_PROVENANCE, out["why"])


class SignedDecisionTest(unittest.TestCase):

    FREEZES = [{"id": 1, "at_ts": 10.0, "sha": OTHER},
               {"id": 2, "at_ts": 30.0, "sha": CODEX},
               {"id": 3, "at_ts": 50.0, "sha": CODEX}]

    def view(self, **over):
        base = {"id": 260001, "lot": 7, "state": "answered", "needs_signature": True,
                "created_ts": 20.0,
                "question": "provenance-exit/1 lot=7 sha=%s grant=a" % CODEX,
                "options": OPTIONS, "answer": {"option": "a", "by": "human:smichea"}}
        base.update(over)
        return base

    def read(self, view, *, valid=True, current=True, sha=CODEX, freeze_id=2):
        fake = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: [{"id": view["id"]}]))
        effect = None if current else decisions.DecisionError("replaced")
        with mock.patch.object(rpe.storage, "of", return_value=fake), \
                mock.patch.object(decisions, "view_of", return_value=view), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(valid, "")), \
                mock.patch.object(decisions, "require_current", side_effect=effect):
            return rpe.decision(object(), 7, sha, now=0.0, freeze_id=freeze_id,
                                freezes=self.FREEZES)

    def test_signed_granted_answer_on_the_exact_head(self):
        self.assertEqual(self.read(self.view())["decision"], 260001)

    def test_every_missing_proof_gives_nothing(self):
        for name, kwargs in {"unsigned": dict(valid=False),
                             "replaced": dict(current=False),
                             "other head": dict(sha=OTHER)}.items():
            with self.subTest(name):
                self.assertIsNone(self.read(self.view(), **kwargs))
        # B cx2 : la décision demandée à 20 couvre le gel 2 (premier gel de la
        # tête après elle), jamais le regel 3 de la même tête.
        self.assertIsNone(self.read(self.view(), freeze_id=3))
        self.assertEqual(self.read(self.view(created_ts=55.0), freeze_id=3)
                         ["decision"], 260001)
        for name, view in {"pending": self.view(state="pending"),
                           "no signature": self.view(needs_signature=False),
                           "other option": self.view(answer={"option": "b"}),
                           "other lot": self.view(lot=8)}.items():
            with self.subTest(name):
                self.assertIsNone(self.read(view))


class GateCacheTest(unittest.TestCase):
    """Un geste sur la tête gelée périme le verdict de porte mémorisé."""

    def test_a_new_gesture_reads_the_gate_again(self):
        from ameesh import lot_class, plan_git
        item = {"id": 10676, "app": "ameesh", "assignee": "author", "type": "bug"}
        cfg = types.SimpleNamespace(canon="/canon", canon_ref="")
        marks = [{"id": 10, "kind": "frozen", "sha": CODEX, "actor": "author",
                  "at_ts": 1.0}]
        fake = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: []))
        cache: dict = {}
        gestures = [[], [{"id": 5}]]
        with mock.patch.object(plan_git, "latest_freeze", return_value={"sha": CODEX}), \
                mock.patch.object(lot_class, "repo_for_freeze",
                                  return_value=("/repo", CODEX)), \
                mock.patch.object(lot_class, "default_base", return_value="origin/main"), \
                mock.patch.object(merge_queue, "_class_base", return_value="origin/main"), \
                mock.patch.object(plan_git, "_commit", return_value=OTHER), \
                mock.patch.object(lot_class, "of_lot",
                                  return_value={"class": "sensitive", "files": []}), \
                mock.patch.object(merge_queue.storage, "of", return_value=fake), \
                mock.patch.object(rpe, "gestures", side_effect=lambda *a: gestures[0]), \
                mock.patch.object(merge_queue, "review_gate",
                                  return_value={"ok": False}) as gate:
            for _ in range(2):
                merge_queue.review_gate_for_item(object(), cfg, item, marks,
                                                 gate_cache=cache, now=1000.0)
            self.assertEqual(gate.call_count, 1)
            gestures.pop(0)
            merge_queue.review_gate_for_item(object(), cfg, item, marks,
                                             gate_cache=cache, now=1000.0)
            self.assertEqual(gate.call_count, 2, "un geste neuf relit la porte")


class BoundFreezeTest(unittest.TestCase):

    def test_current_freeze_then_next_freeze_never_a_refreeze(self):
        freezes = [{"id": 1, "at_ts": 10.0, "sha": OTHER, "kind": "frozen"},
                   {"id": 2, "at_ts": 30.0, "sha": CODEX, "kind": "frozen"},
                   {"id": 3, "at_ts": 50.0, "sha": CODEX, "kind": "frozen"},
                   {"id": 4, "at_ts": 60.0, "sha": CODEX, "annulled": True}]
        self.assertEqual(rpe.bound_freeze(freezes, 5.0, CODEX), None)
        self.assertEqual(rpe.bound_freeze(freezes, 20.0, CODEX), 2)
        self.assertEqual(rpe.bound_freeze(freezes, 35.0, CODEX), 2)
        self.assertEqual(rpe.bound_freeze(freezes, 55.0, CODEX), 3)
        self.assertEqual(rpe.bound_freeze(freezes, 20.0, OTHER), 1)
        self.assertEqual(rpe.bound_freeze(freezes, 35.0, OTHER), None)


class ProvenanceExitGateTest(_FamiliesFixture, PgTestCase):
    """Le cas #10137 en base (gel codex1, contenu deepseek reporté)."""

    def setUp(self):
        super().setUp()
        self.repo.write(CRITICAL, "lot\nauteur deepseek\n")
        self.first_head = self.repo.commit("author: tête gelée", agent="author")
        self.receipts(commits=[self.first_head])
        self.freeze_raw(self.first_head)
        tree = self.repo.git("rev-parse", self.first_head + "^{tree}")
        self.frozen = self.commit_as("codex1", "codex1: contenu repris",
                                     tree=tree, parent=self.base)
        self.receipts(actor="codex1", harness="codex", commits=[self.frozen])
        self.second = self.freeze_raw(self.frozen, actor="codex1")

    def verdict(self, actor, harness):
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor=actor, verdict="ok")
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("milestone:%d" % int(mark["id"]), self.frozen, actor, "s-" + harness,
             harness, self.lot))

    def klass(self, *paths):
        return {"class": "sensitive", "project": "ameesh",
                "repo": self.repo.root, "target": self.base,
                "base_sha": self.base,
                "files": [{"path": path, "class": "sensitive", "rule": [path]}
                          for path in paths or (CRITICAL,)]}

    def gate(self, *paths):
        return merge_queue.review_gate(
            self.db, work.milestones(self.db, self.lot), self.frozen,
            repo=self.repo.root, klass=self.klass(*paths),
            item=work.get(self.db, self.lot), families=FAMILIES)

    def record(self, sha, reason="contenu deepseek reporté, réécriture impossible"):
        return rpe.record(self.cfg, self.db, self.lot, sha, reason=reason,
                          actor="human:smichea")

    def test_gate_closed_without_gesture_names_both_exits(self):
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertIn(rdl.IMPOSSIBLE_PROVENANCE, out["why"])
        self.assertIn("exit: (a) a real rewrite by a single family", out["why"])
        self.assertIn("--provenance-exit %s" % self.frozen, out["why"])
        self.assertNotIn("provenance_exit", out)

    def test_gesture_on_another_head_has_no_effect(self):
        self.record(self.first_head)
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertNotIn("provenance_exit", out)
        self.assertIn(rdl.IMPOSSIBLE_PROVENANCE, out["why"])

    def test_gesture_with_an_eligible_family_missing_is_refused(self):
        self.record(self.frozen)
        self.verdict("r2", "codex")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertTrue(out["provenance_exit"]["applies"], out)
        self.assertIn("every eligible family of the delta must still review",
                      out["why"])
        self.assertIn("missing families: claude", out["why"])

    def test_gesture_opens_the_gate_once_every_eligible_family_reviewed(self):
        done = self.record(self.frozen)
        self.assertTrue(done["changed"])
        self.verdict("r1", "claude")
        out = self.gate()
        # Jamais un plancher à un avis : le delta reporté deepseek garde ses
        # deux avis (claude et codex).
        self.assertFalse(out["ok"], out)
        self.verdict("r2", "codex")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["provenance_exit"]["kind"], "pilot")
        self.assertEqual(out["provenance_exit"]["actor"], "human:smichea")

    def test_sql_lot_needs_a_signed_decision(self):
        self.record(self.frozen)
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        out = self.gate(CRITICAL, SQL)
        self.assertFalse(out["ok"], out)
        self.assertFalse(out["provenance_exit"]["applies"])
        self.assertIn("a signed owner decision", out["why"])
        signed = {"decision": 260001, "option": "a", "actor": "human:smichea"}
        with mock.patch.object(rpe, "decision", return_value=signed):
            out = self.gate(CRITICAL, SQL)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["provenance_exit"]["kind"], "decision")

    def test_forged_or_author_gestures_do_not_count(self):
        with self.assertRaises(work.WorkError):
            work.note(self.db, self.lot, rpe.line(self.frozen, "forgé"),
                      actor="human:smichea")
        # Une ligne sans preuve, puis une ligne prouvée d'un auteur de la tête.
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, 'qa', %s, 'human:smichea')",
            (self.lot, rpe.line(self.frozen, "sans preuve")))
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        self.assertNotIn("provenance_exit", self.gate())
        evidence = {"schema": rpe.EVIDENCE_SCHEMA, "sha": self.frozen,
                    "actor": "codex1", "reason": "mon propre contenu"}
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            " evidence) VALUES (%s, 'qa', %s, 'codex1', %s::jsonb)",
            (self.lot, rpe.line(self.frozen, "mon propre contenu"),
             json.dumps(evidence)))
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertFalse(out["provenance_exit"]["applies"])
        self.assertIn("does not decide its own provenance", out["why"])

    def test_refreeze_of_the_same_head_needs_a_new_decision(self):
        # B cx2 : le geste couvre le gel courant de la tête, pas un regel.
        self.record(self.frozen)
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        self.assertTrue(self.gate()["ok"])
        self.freeze_raw(self.frozen, actor="codex1")
        self.verdict("r1", "claude")
        self.verdict("r2", "codex")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertNotIn("provenance_exit", out)
        self.assertIn(rdl.IMPOSSIBLE_PROVENANCE, out["why"])
        self.record(self.frozen, reason="nouvelle décision sur le regel")
        out = self.gate()
        self.assertTrue(out["ok"], out)

    def test_record_refusals(self):
        with self.assertRaises(work.WorkError):
            self.record(self.frozen[:12])
        with self.assertRaises(work.WorkError):
            self.record(self.frozen, reason="  ")

    def test_freeze_names_the_exits_then_passes_on_the_exact_head(self):
        inputs = self.reread(self.frozen)
        policy = dataclasses.replace(inputs.policy, required=2,
                                     families=tuple(FAMILIES))
        inputs = dataclasses.replace(inputs, policy=policy, manual_seats=[])
        verdict = freeze_families.assess(inputs)
        self.assertEqual(verdict["state"], "short", verdict)
        text = freeze_families.message(inputs, verdict)
        self.assertIn("exit: (a)", text)
        self.assertIn("--provenance-exit %s" % self.frozen, text)
        self.record(self.frozen)
        # Le gel courant de la tête est couvert (lecture de sa désignation)…
        inputs = act.prepare(self.cfg, self.db, self.lot, freeze=self.second,
                             fetch=False)
        self.assertTrue(inputs.provenance_exit["applies"], inputs.provenance_exit)
        inputs = dataclasses.replace(inputs, policy=policy, manual_seats=[])
        self.assertEqual(freeze_families.assess(inputs)["state"], "ok")
        # … un nouveau gel de la même tête ne l'est pas (B cx2).
        inputs = self.reread(self.frozen)
        self.assertIsNone(inputs.provenance_exit)
        inputs = dataclasses.replace(inputs, policy=policy, manual_seats=[])
        self.assertEqual(freeze_families.assess(inputs)["state"], "short")

    def test_gesture_before_any_freeze_covers_the_next_freeze(self):
        # Le cas réel : le gel #10671 refuse la tête, le pilote décide avant.
        other = self.commit_as("codex1", "codex1: nouvelle tête",
                               tree=self.repo.git("rev-parse",
                                                  self.frozen + "^{tree}"),
                               parent=self.frozen)
        self.receipts(actor="codex1", harness="codex", commits=[other])
        self.record(other)
        inputs = self.reread(other)
        self.assertIsNotNone(inputs.provenance_exit)
        self.assertEqual(inputs.provenance_exit["freeze"],
                         inputs.freeze["id"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10608 — un lot validé dont le quorum est réellement perdu redevient `qa`.

Constat nexlink #10494 : un regel identique (#5481) garde `validated` et ses
verdicts ; le contrôle du canon réécrit ensuite la désignation en excluant un
correcteur réécrit et en désignant un autre siège. La porte refuse alors
(`ok=False`, famille codex manquante), mais `_owed_read` ignore sans condition
les sièges d'un lot `validated` (#4851) : `pending-reviews --all` reste vide et
la chaîne attend. Le correctif relit la vraie porte d'un lot validé après une
désignation (et pour les lots existants) : un refus définitif le rend à `qa` ;
une porte ouverte, `None` ou illisible ne rouvre aucun siège.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
from unittest import mock

from ameesh import (merge_queue, registry, review_canon_refresh as refresh,
                    review_designation_activation as act, storage, work)
from ameesh.work_reviewers import designated

from . import test_2447_review_designation_activation as base
from .support import PgTestCase


class ValidatedQuorumLossTest(base._ActivationFixture, PgTestCase):
    """Séquence complète : validation, regel identique, correcteur exclu."""

    def setUp(self):
        super().setUp()
        # La connexion du banc est créée avant le canon du fixture : on se
        # reconnecte avec la config qui porte le canon, comme le chemin réel.
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")
        self.db = self.connect()
        self.addCleanup(self.db.close)

    def agent(self, name, harness):
        base.register_agent(self.db, name, harness=harness, host=self.cfg.host,
                            cwd=self.repo.root, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET team = 'ameesh' WHERE name = %s",
            (name,))

    def verdict(self, actor, sha, kind="ok"):
        mark = work.milestone(self.db, self.lot, "verdict", sha=sha, actor=actor,
                              verdict=kind, repo=self.repo.root, after_commit=[])
        harness = str((registry.get(self.db, actor) or {}).get("harness") or "")
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            ("milestone:" + str(int(mark["id"])), sha, actor,
             "s-" + harness, harness, self.lot))
        # Le justificatif arrive après le jalon dans le fixture : la
        # synchronisation de validation relit les avis prouvés, comme le tour
        # réel où le justificatif et le jalon sont écrits ensemble.
        storage.of(self.db).work.sync_validations()
        return mark

    def correction_receipt(self, sha):
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id, at)"
            " VALUES (%s, %s, 'r2', 's-codex', 't', 'codex', %s,"
            "         now() - interval '5 minutes')"
            " ON CONFLICT (subject) DO NOTHING",
            ("commit:" + sha, sha, self.lot))

    def refreeze(self):
        """Regel par le chemin réel (sans hook forcé) : le raccourci #5481 joue."""
        outcome: dict = {}
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                       actor="author", outcome=outcome)
        return outcome

    def validated_then_rewritten_corrector(self):
        head_a = self.frozen
        _, first = self.freeze()
        self.assertEqual(sorted(r["name"] for r in first["reviewers"]),
                         ["r1", "r2"])
        # Le relecteur r2 corrige après le gel de tête A ; l'auteur réécrit
        # depuis A : le commit du correcteur n'est plus ancêtre de la tête B.
        self.verdict("r2", head_a)
        self.repo.write("src/ameesh/mail.py", "lot\nr2 correctif\n")
        fix = self.repo.commit("r2: correctif de relecture", agent="r2")
        self.repo.git("reset", "--hard", head_a)
        self.repo.write("src/ameesh/mail.py", "lot\nauteur reprise\n")
        head_b = self.repo.commit("author: reprise", agent="author")
        self.receipts(commits=[head_b])
        self.frozen = head_b
        _, second = self.freeze()          # F2 : r2 est encore désigné
        self.assertEqual(second["state"], "designated")
        self.assertEqual(sorted(r["name"] for r in second["reviewers"]),
                         ["r1", "r2"])
        self.verdict("r1", head_b)
        self.verdict("r2", head_b)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        # #5481 : un regel identique garde la validation et les relecteurs.
        again = self.refreeze()
        self.assertEqual(again["state"], "carried")
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertTrue(self.notes("same head re-freeze"))
        # Le reçu du correctif apparaît ensuite : la désignation recalculée
        # au contrôle du canon l'exclut et désigne r3 (même famille codex).
        self.agent("r3", "codex")
        self.correction_receipt(fix)
        self.canon.update("index.md", "# canon move 10608\n")
        return head_a, fix, head_b

    def test_quorum_loss_after_canon_refresh_demotes_and_shows_the_seat(self):
        _head_a, _fix, head_b = self.validated_then_rewritten_corrector()
        result = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(result["errors"], [], result)
        self.assertEqual(result["demoted"], 1, result)
        self.assertEqual(work.get(self.db, self.lot)["state"], "qa")
        self.assertEqual(sorted(designated(work.get(self.db, self.lot))),
                         ["r1", "r3"])
        # Le siège neuf est visible dans la file des avis dus ; r1 a déjà
        # rendu son avis sur la tête, r2 n'est plus désigné.
        rows = act.pending_reviews(self.db)
        self.assertEqual([(r["lot"], r["name"], r["sha"]) for r in rows],
                         [(self.lot, "r3", head_b)])
        # La porte refuse toujours le correcteur et garde l'avis valide de r1.
        marks = work.milestones(self.db, self.lot)
        gate = merge_queue.review_gate_for_item(
            self.db, self.cfg, work.get(self.db, self.lot), marks)
        self.assertIsNotNone(gate)
        self.assertFalse(gate.get("ok"), gate)
        self.assertIn("r2", gate.get("corrections") or ())
        self.assertEqual([entry["actor"] for entry in gate.get("accepted") or ()],
                         ["r1"])
        self.assertTrue(any(m["kind"] == "verdict" and m["actor"] == "r2"
                            for m in marks))
        # Le nouvel avis rend le quorum et fait disparaître la demande.
        self.verdict("r3", head_b)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(act.pending_reviews(self.db), [])
        # Non-régression : un regel identique d'un quorum valide reste validé.
        refreeze = self.refreeze()
        self.assertEqual(refreeze["state"], "carried")
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(act.pending_reviews(self.db), [])

    def test_existing_lot_is_reconciled_even_when_policy_check_is_recorded(self):
        _head_a, _fix, head_b = self.validated_then_rewritten_corrector()
        # État d'un lot existant avant le correctif : le contrôle de politique
        # a déjà écrit la nouvelle désignation (sans réconcilier l'état) et
        # sa clé `checked:`. La passe suivante doit relire la porte et rendre
        # le lot à `qa` malgré la clé déjà présente.
        freeze = act._latest_freeze(self.db, self.lot)
        applied = act._designate_impl(self.cfg, self.db, self.lot,
                                      freeze=freeze, refresh_policy=True)
        self.assertEqual(applied["state"], "designated", applied)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(sorted(designated(work.get(self.db, self.lot))),
                         ["r1", "r3"])
        signature = hashlib.sha256(
            "\n".join(["ameesh", *refresh._refs(self.cfg, self.db, "ameesh")]).encode()
        ).hexdigest()
        prefix = "%s%d:%d:%s:" % (refresh.PREFIX, self.lot, freeze["id"], signature)
        storage.of(self.db).work.note(
            self.lot, "validated", prefix + "checked: already recorded",
            act.SENDER)
        result = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(result["errors"], [], result)
        self.assertEqual(result["demoted"], 1, result)
        self.assertEqual(work.get(self.db, self.lot)["state"], "qa")
        self.assertEqual([(r["lot"], r["name"], r["sha"])
                          for r in act.pending_reviews(self.db)],
                         [(self.lot, "r3", head_b)])

    def test_open_gate_with_surplus_seat_stays_validated(self):
        head_a = self.frozen
        _, _first = self.freeze()
        self.verdict("r1", head_a)
        self.verdict("r2", head_a)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        # Un troisième siège reste désigné sans avis (#4851) : le quorum valide
        # ne rouvre pas ce siège et le passage ne rétrograde pas le lot.
        self.agent("r3", "codex")
        self.db.execute(
            "UPDATE work_items SET reviewers = ARRAY['r1', 'r2', 'r3']"
            " WHERE id = %s", (self.lot,))
        result = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(result["errors"], [], result)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(act.pending_reviews(self.db), [])

    def test_open_gate_note_is_written_once_and_read_back(self):
        # #10645 : la note `quorum:` écrite à la première passe doit être
        # relue à la suivante ; sinon chaque passe réécrit la note et relit la
        # porte (1 226 notes sur 20 lots en 8 h, 15/12).
        head_a = self.frozen
        self.freeze()
        self.verdict("r1", head_a)
        self.verdict("r2", head_a)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        first = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(first["errors"], [], first)
        self.assertEqual(len(self.notes(refresh.QUORUM_PREFIX)), 1,
                         self.notes(refresh.QUORUM_PREFIX))
        ops = storage.of(self.db).work
        with mock.patch.object(type(ops), "reconcile_validated_quorum",
                               autospec=True) as reread:
            second = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(second["errors"], [], second)
        reread.assert_not_called()
        self.assertEqual(len(self.notes(refresh.QUORUM_PREFIX)), 1,
                         self.notes(refresh.QUORUM_PREFIX))

    def test_legacy_spaced_quorum_note_is_still_recognised(self):
        # Lots notés avant #10645 : « <préfixe> checked: … » (avec espace).
        head_a = self.frozen
        self.freeze()
        self.verdict("r1", head_a)
        self.verdict("r2", head_a)
        refresh.after_sync(self.cfg, self.db)
        self.db.execute(
            "UPDATE work_item_events SET note = regexp_replace("
            "note, ':checked: ', ': checked: ')"
            " WHERE work_item_id = %s AND note LIKE %s",
            (self.lot, refresh.QUORUM_PREFIX + "%"))
        legacy = self.notes(refresh.QUORUM_PREFIX)
        self.assertEqual(len(legacy), 1, legacy)
        self.assertIn(": checked: ", legacy[0])
        ops = storage.of(self.db).work
        with mock.patch.object(type(ops), "reconcile_validated_quorum",
                               autospec=True) as reread:
            refresh.after_sync(self.cfg, self.db)
        reread.assert_not_called()
        self.assertEqual(len(self.notes(refresh.QUORUM_PREFIX)), 1)

    def test_signed_production_decision_invalidates_open_gate_cache(self):
        # Lot léger validé par un seul avis (#2642) : la porte est ouverte et
        # `after_sync` mémorise la clé `quorum:`. Une décision de production
        # signée liée au lot impose ensuite deux familles sans changer le gel,
        # la marque, les sièges ni les refs : la clé doit changer et la porte
        # réelle refuser, sans quoi le cache `checked:` masquerait la revue.
        self.repo.write("docs/guide.md", "base\n")
        self.base = self.repo.commit("docs base")
        self.repo.write("docs/guide.md", "lot\n")
        self.frozen = self.repo.commit("docs lot")
        self.db.execute(
            "UPDATE work_items SET branch_target = %s WHERE id = %s",
            (self.base, self.lot))
        self.receipts()
        text = base.MECHANICS.replace(
            "  distinct_families: true",
            "  distinct_families: true\n  light_reviews: 1")
        self.canon = base._Canon(
            os.path.join(self.tmp, "canon-light-prod"), mechanics=text)
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")
        self.db = self.connect()
        self.addCleanup(self.db.close)
        _, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        self.assertEqual(out["required"], 1, out)
        reviewer = out["reviewers"][0]["name"]
        self.verdict(reviewer, self.frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        first = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(first["errors"], [], first)
        self.assertEqual(first["demoted"], 0, first)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertTrue(any(note.startswith(refresh.QUORUM_PREFIX)
                            for note in self.notes()), self.notes())
        with mock.patch("ameesh.review_floor.production_decision_floor",
                        return_value="decision #7"):
            second = refresh.after_sync(self.cfg, self.db)
            self.assertEqual(second["errors"], [], second)
            self.assertEqual(second["demoted"], 1, second)
            self.assertEqual(work.get(self.db, self.lot)["state"], "qa")
            gate = merge_queue.review_gate_for_item(
                self.db, self.cfg, work.get(self.db, self.lot),
                work.milestones(self.db, self.lot))
        self.assertIsNotNone(gate)
        self.assertFalse(gate.get("ok"), gate)
        self.assertEqual(gate.get("required"), 2, gate)

    def test_inconclusive_or_unreadable_gate_never_demotes(self):
        head_a = self.frozen
        self.freeze()
        self.verdict("r1", head_a)
        self.verdict("r2", head_a)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        ops = storage.of(self.db).work
        for gate in (None, {"ok": False, "error": "clone unavailable"}):
            with self.subTest(gate=gate), \
                    mock.patch.object(type(ops), "_validation_gate",
                                      return_value=gate):
                result = ops.reconcile_validated_quorum(self.lot)
                self.assertFalse(result["demoted"], result)
                self.assertEqual(work.get(self.db, self.lot)["state"],
                                 "validated")

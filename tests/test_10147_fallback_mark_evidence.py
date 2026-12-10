# SPDX-License-Identifier: AGPL-3.0-only
"""#10147 — la marque de repli `paused-family-review-fallback` est authentifiée.

Constat de mty-nxl-rel-01 (avis bloqué sur #10138, gel #52631, 09/12) : la
marque lue par `review_lot._fallback_claims` était une note libre du journal.
Un agent pouvait l'écrire avant la porte (`work note --actor`) ; une marque
forgée nommant la famille de l'avis d'avant fusion faisait rendre
`already_reviewed` à `open_after_merge`, supprimant la relecture due après
fusion.

Témoins : seule la porte écrit la marque, avec la preuve structurée
(`work_item_events.evidence`) que les écritures à texte libre ne remplissent
jamais ; une note libre, même à l'acteur système, est refusée puis ignorée ;
une preuve qui ne concorde pas avec le texte ne vaut rien ; la marque de la
porte reste lue et ouvre la mission de la famille en pause.

B cx2 (10/12) : les marques écrites avant ce lot restent des index non
authentifiés. Une migration qui remplirait `evidence` sur la seule
concordance avec un gel réel et une désignation « famille indisponible »
authentifierait une note forgée par `work note --actor ameesh` : ces faits
sont publics, pas une admission. Les quatre lignes héritées (#10088,
#10108, #10140, #10143) ont déjà leur lot de relecture après fusion
(#10127, #10128, #10152, #10153) ; aucune n'est perdue.
"""
from __future__ import annotations

import json
import unittest

from ameesh import (merge_queue, registry, review_family_paused, review_lot,
                    storage, work)

from .support import PgTestCase

T = 1792812000.0
H = 3600.0
FROZEN = "a" * 40


def fallback(family="codex"):
    return {"family": family, "resume_ts": T + 30 * H,
            "accounts": ["primary"]}


class FallbackMarkEvidenceTest(PgTestCase):
    """La preuve écrite par la porte, et le refus des marques libres."""

    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "author", harness="deepseek", host=self.cfg.host,
                        cwd=self.tmp, status="idle")
        self.item = work.add(self.db, title="lot de porte", app="ameesh",
                             assignee="author")
        self.lot = int(self.item["id"])
        self.ops = storage.of(self.db).work

    def latest_evidence(self):
        rows = self.db.query(
            "SELECT evidence FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE %s ORDER BY id DESC LIMIT 1",
            (self.lot, review_family_paused.FALLBACK_PREFIX + "%"))
        if not rows:
            return None
        evidence = rows[0].get("evidence")
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        return evidence

    def test_the_gate_mark_is_journaled_with_its_evidence_and_read_back(self):
        merge_queue._record_paused_family_fallback(
            self.db, self.item, FROZEN, fallback())

        claims = review_lot._fallback_claims(self.ops, self.lot)
        self.assertEqual(len(claims), 1, claims)
        self.assertEqual(claims[0]["family"], "codex")
        self.assertEqual(claims[0]["freeze"], FROZEN)
        evidence = self.latest_evidence()
        self.assertIsInstance(evidence, dict)
        self.assertEqual(evidence["schema"], review_family_paused.FALLBACK_SCHEMA)
        self.assertEqual(evidence["family"], "codex")
        self.assertEqual(evidence["freeze"], FROZEN)

    def test_the_gate_mark_is_written_once(self):
        for _ in range(2):
            merge_queue._record_paused_family_fallback(
                self.db, self.item, FROZEN, fallback())
        rows = self.db.query(
            "SELECT id FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE %s", (self.lot, review_family_paused.FALLBACK_PREFIX + "%"))
        self.assertEqual(len(rows), 1)

    def test_a_forged_identical_text_does_not_block_the_gate_mark(self):
        # L'attaquant peut recopier le texte exact (même gel, même famille,
        # même échéance) : la déduplication `once` ne doit pas prendre cette
        # ligne libre pour la marque de la porte et laisser la relecture due
        # sans preuve.
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, %s, %s, %s)",
            (self.lot, "build",
             review_family_paused.fallback_note(fallback(), FROZEN),
             work.SYSTEM_SENDER))
        merge_queue._record_paused_family_fallback(
            self.db, self.item, FROZEN, fallback())
        claims = review_lot._fallback_claims(self.ops, self.lot)
        self.assertEqual(len(claims), 1, claims)
        self.assertEqual(claims[0]["family"], "codex")

    def test_a_free_note_cannot_forge_the_mark(self):
        text = review_family_paused.fallback_note(fallback(), FROZEN)
        for actor in ("author", work.SYSTEM_SENDER):
            with self.subTest(actor=actor):
                with self.assertRaises(work.WorkError):
                    work.note(self.db, self.lot, text, actor=actor)
        self.assertEqual(review_lot._fallback_claims(self.ops, self.lot), [])

    def test_a_text_line_written_outside_the_command_is_ignored(self):
        # Même en contournant `work.note` (écriture directe), une ligne sans
        # preuve structurée ne compte pas : le texte seul ne prouve rien.
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, %s, %s, %s)",
            (self.lot, "build",
             review_family_paused.fallback_note(fallback(), FROZEN),
             work.SYSTEM_SENDER))
        self.assertEqual(review_lot._fallback_claims(self.ops, self.lot), [])

    def test_evidence_that_does_not_match_the_text_is_ignored(self):
        # Une preuve complète d'une autre famille ne couvre pas le texte : le
        # texte (l'index) et la preuve doivent concorder champ pour champ.
        wrong = review_family_paused.fallback_evidence(fallback("claude"), FROZEN)
        work.note(self.db, self.lot,
                  review_family_paused.fallback_note(fallback(), FROZEN),
                  actor=work.SYSTEM_SENDER, evidence=wrong)
        self.assertEqual(review_lot._fallback_claims(self.ops, self.lot), [])

    def test_a_non_system_actor_with_evidence_is_refused(self):
        with self.assertRaises(work.WorkError):
            work.note(self.db, self.lot,
                      review_family_paused.fallback_note(fallback(), FROZEN),
                      actor="author",
                      evidence=review_family_paused.fallback_evidence(
                          fallback(), FROZEN))
        self.assertEqual(review_lot._fallback_claims(self.ops, self.lot), [])

    def test_the_note_stays_stable_and_the_proof_is_its_structured_twin(self):
        note = review_family_paused.fallback_note(fallback(), FROZEN)
        self.assertTrue(note.startswith(review_family_paused.FALLBACK_PREFIX))
        self.assertEqual(note, review_family_paused.fallback_note(
            dict(fallback()), FROZEN))
        (payload,) = review_family_paused.recorded([{"note": note}])
        self.assertEqual(payload,
                         review_family_paused.fallback_evidence(fallback(), FROZEN))


class ForgedMarkTest(unittest.TestCase):
    """La marque forgée n'ouvre ni ne supprime aucune relecture (#10147).

    Le témoin de #6990 (`AfterMergeTest`) monte le journal et les tours : la
    marque forgée y est la même charge utile lisible, sans preuve.
    """

    def test_authentic_ignores_a_text_only_mark(self):
        note = review_family_paused.fallback_note(fallback(), FROZEN)
        rows = [{"actor": work.SYSTEM_SENDER, "note": note}]
        self.assertEqual(review_family_paused.authentic(
            rows, actor=work.SYSTEM_SENDER), [])

    def test_a_legacy_gate_mark_is_not_promoted(self):
        # B cx2 : avant ce lot, la porte écrivait ce même texte, acteur
        # `ameesh`, sans preuve. Un gel réel et une désignation « famille
        # indisponible » sont publics : ils ne prouvent pas l'admission. Ces
        # lignes restent des index inertes (pas de migration de données) ; les
        # quatre lots concernés ont déjà leur relecture après fusion.
        note = review_family_paused.fallback_note(fallback(), FROZEN)
        rows = [{"actor": "ameesh", "note": note}]
        self.assertEqual(review_family_paused.authentic(
            rows, actor=work.SYSTEM_SENDER), [])

    def test_authentic_ignores_a_text_mark_from_another_actor(self):
        note = review_family_paused.fallback_note(fallback(), FROZEN)
        rows = [{"actor": "author", "note": note,
                 "evidence": review_family_paused.fallback_evidence(
                     fallback(), FROZEN)}]
        self.assertEqual(review_family_paused.authentic(
            rows, actor=work.SYSTEM_SENDER), [])

    def test_authentic_keeps_the_gate_mark(self):
        note = review_family_paused.fallback_note(fallback(), FROZEN)
        rows = [{"actor": work.SYSTEM_SENDER, "note": note,
                 "evidence": review_family_paused.fallback_evidence(
                     fallback(), FROZEN)}]
        claims = review_family_paused.authentic(rows, actor=work.SYSTEM_SENDER)
        self.assertEqual([claim["family"] for claim in claims], ["codex"])


if __name__ == "__main__":
    unittest.main()

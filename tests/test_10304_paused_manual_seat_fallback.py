# SPDX-License-Identifier: AGPL-3.0-only
"""#10304 — un siège manuel d'une famille épuisée n'empêche plus le repli.

Incident #10234 : deux sièges codex posés à la main (ameesh-cx1, codex3)
faisaient paraître la désignation complète au gel, alors que leurs tours se
terminaient à 0 jeton (compte fournisseur épuisé). #10283 a retiré ces sièges
du calcul du manque ; la porte, elle, continuait de voir la famille joignable
(`review_family_paused.blocked` ne lisait pas la mesure 0/0) et refusait le
repli #250952 a.

Le témoin ci-dessous couvre le gel avec un siège manuel d'une famille dont les
derniers tours mesurés n'ont rien produit : la désignation attend (manque 1),
puis la porte n'ouvre le repli sur la famille codex qu'avec la retenue pour
quota écrite au registre (#10340 : un tour 0/0 seul n'en est pas la preuve).
Le témoin négatif vérifie
qu'une classe à deux familles du §2 garde le repli fermé (#10304, correction
de l'auditeur du 11/12 14:30Z).
"""
from __future__ import annotations

import dataclasses
import json
import os
import time
import uuid

from ameesh import merge_queue, review_designation_activation as act
from ameesh import review_designation as rd
from ameesh import review_family_paused, work

from . import test_2447_review_designation_activation as t2447
from .support import PgTestCase

HUMAN = "human:smichea"
#: un instant dans la prolongation #250952 a (le témoin ne rougit pas après
#: `EXTENSION_UNTIL`, il garde sa preuve)
IN_EXTENSION = min(time.time(), review_family_paused.EXTENSION_UNTIL - 3600)


class PausedManualSeatFallbackTest(t2447._ActivationFixture, PgTestCase):
    def setUp(self):
        super().setUp()
        # The shared clone is a partial clone: run the designation from the
        # temporary repository so a test SHA never triggers a lazy fetch.
        self._old_cwd = os.getcwd()
        os.chdir(self.repo.root)
        self.addCleanup(os.chdir, self._old_cwd)
        self.db.execute(
            "UPDATE agent_registry SET session_id = 's-codex',"
            " session_account = 'secondaire' WHERE name = 'r2'")

    def _turn(self, agent: str, harness: str, *, input_tokens: int = 0,
              cached: int = 0, output: int = 0, seconds_ago: int = 0,
              outcome: str | None = None, final: str = "") -> None:
        """Un tour au grand livre, avec sa fin durable (`turn_end`)."""
        turn_id = "t-" + uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, turn_id,"
            " recorded_at, turn, input_tokens, cached_input_tokens,"
            " output_tokens, usd, void_reason)"
            " VALUES (%s, %s, %s, %s, now() - (%s * interval '1 second'),"
            "         %s, %s, %s, %s, 0, %s)",
            (agent, harness, "s-" + harness, turn_id, int(seconds_ago),
             None, input_tokens, cached, output, None))
        if outcome is not None:
            seq = self.db.query(
                "INSERT INTO conversation_heads (agent, seq) VALUES (%s, 1)"
                " ON CONFLICT (agent) DO UPDATE"
                " SET seq = conversation_heads.seq + 1"
                " RETURNING seq", (agent,))[0]["seq"]
            self.db.execute(
                "INSERT INTO conversation_log"
                " (agent, seq, session, turn, kind, author, text, truncated,"
                "  meta, event_id, project, lot)"
                " VALUES (%s, %s, NULL, %s, 'turn_end', %s, %s, false,"
                "         %s::jsonb, NULL, 'ameesh', NULL)",
                (agent, seq, turn_id, "agent:" + agent, final,
                 json.dumps({"status": outcome, "_conversation_policy": "2"})))

    def _canon_with_fallback(self):
        mechanics = t2447.MECHANICS.replace(
            "  light_reviews: 1\n",
            "  light_reviews: 1\n  paused_family_min_hours: 12\n")
        federation = t2447.FEDERATION.replace(
            '          - paths:\n              - "src/ameesh/**"\n            reviews: 2',
            '          - paths:\n              - "src/ameesh/**"\n'
            '            reviews: 2\n            paused_family_reviews: 1')
        self.canon = t2447._Canon(
            os.path.join(self.tmp, "canon-fallback"),
            mechanics=mechanics, federation=federation)
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")

    def _new_head(self) -> None:
        self.repo.write("src/ameesh/mail.py",
                        "another lot %s\n" % (self.frozen or "base"))
        self.frozen = self.repo.commit("another lot")
        self.receipts()

    def _fallback(self, klass, frozen=None, now=None):
        now = time.time() if now is None else float(now)
        return merge_queue._paused_family_fallback(
            self.db, work.get(self.db, self.lot),
            self.db.query(
                "SELECT * FROM work_item_milestones WHERE work_item_id = %s"
                " ORDER BY id", (self.lot,)),
            klass, None, self.cfg, frozen or self.frozen, now)

    def _unproductive_manual_seat(self):
        """Un gel en attente, puis un siège codex posé à la main, épuisé."""
        self._turn("r2", "codex", seconds_ago=600, outcome="failed")
        self._turn("r2", "codex", seconds_ago=60, outcome="failed")
        _, first = self.freeze()
        self.assertEqual(first["state"], rd.WAITING, first)
        self.assertEqual([row["name"] for row in first["reviewers"]], ["r1"])
        self.assertIn("r2", act._zero_token_reviewers(self.db, self.listing()))
        work.designate_reviewer(self.cfg, self.db, self.lot, "r2", actor=HUMAN)
        self._canon_with_fallback()
        self._new_head()
        _, out = self.freeze()
        return out

    def listing(self):
        return self.db.query("SELECT * FROM agent_registry")

    def _second_opinion_missing(self):
        out = self._unproductive_manual_seat()
        # Le siège manuel ne masque plus le manque : la famille codex reste
        # sans relecteur disponible, et le gel attend.
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["missing"], 1, out)
        self.assertNotIn("r2", [row["name"] for row in out["reviewers"]])
        self.assertEqual(out["manual"], [])
        # Un avis claude sur la tête : il manque exactement le siège codex.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, actor, sha,"
            " verdict, at) VALUES (%s, 'verdict', 'r1', %s, 'ok', now())",
            (self.lot, self.frozen))

    def test_zero_token_turns_without_quota_proof_keep_it_closed(self):
        # #10340 : les tours 0/0 failed seuls (registre idle) peuvent venir
        # d'une panne de harnais ou de réseau ; le repli reste fermé.
        self._second_opinion_missing()
        self.assertIsNone(self._fallback(
            {"class": "sensitive", "paused_family_min_hours": 12,
             "paused_family_reviews": 1}))

    def _quota_held_r2(self):
        """#10340 : la retenue pour quota du siège manuel, écrite au registre."""
        self.db.execute(
            "UPDATE agent_registry SET status = 'blocked',"
            " status_text = 'provider_credits_exhausted: codex/secondaire'"
            " WHERE name = 'r2'")

    def test_a_manual_seat_of_a_quota_held_family_opens_the_fallback(self):
        # #10304 avec preuve (#10340) : le siège manuel muet porte au
        # registre la retenue pour quota de son compte, le repli s'ouvre.
        # L'instant est pris dans la prolongation #250952 a : le motif sans
        # échéance n'ouvre le repli que jusqu'à `EXTENSION_UNTIL`.
        self._second_opinion_missing()
        self._quota_held_r2()
        evidence = self._fallback(
            {"class": "sensitive", "paused_family_min_hours": 12,
             "paused_family_reviews": 1}, now=IN_EXTENSION)
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence["family"], "codex")
        self.assertEqual(evidence["basis"], "no-resume")
        self.assertEqual(evidence["accounts"], ["secondaire"])
        self.assertIsNone(evidence["resume_ts"])
        self.assertEqual((evidence["required"], evidence["shortfall"]), (2, 1))

    def test_a_two_family_section_2_class_keeps_the_fallback_closed(self):
        # #10304 (correction auditeur) : même preuve, mais la classe n'accorde
        # pas `paused_family_reviews` (SQL, droits, prod...) : le repli reste
        # fermé, le second avis est dû avant fusion.
        # #10340 (B ameesh-dev3) : la retenue du registre est posée, sans quoi
        # le repli serait fermé faute de preuve et le témoin ne prouverait rien.
        self._second_opinion_missing()
        self._quota_held_r2()
        klass = {"class": "sensitive", "paused_family_min_hours": 12}
        self.assertIsNotNone(self._fallback(
            dict(klass, paused_family_reviews=1), now=IN_EXTENSION))
        self.assertIsNone(self._fallback(
            dict(klass, paused_family_reviews=0), now=IN_EXTENSION))

    def test_a_productive_manual_seat_keeps_the_family_active(self):
        # La famille n'est pas en pause quand son siège répond : le dernier
        # tour est productif, le siège manuel garde sa couverture et la porte
        # n'a pas de repli à ouvrir.
        _, first = self.freeze()
        self.assertEqual(first["state"], rd.DESIGNATED, first)
        self._turn("r2", "codex", input_tokens=12, cached=3, output=7)
        work.designate_reviewer(self.cfg, self.db, self.lot, "r2", actor=HUMAN)
        self._canon_with_fallback()
        self._new_head()
        _, out = self.freeze()
        self.assertNotIn("r2", act._zero_token_reviewers(self.db, self.listing()))
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(out["missing"], 0, out)
        self.assertIsNone(self._fallback(
            {"class": "sensitive", "paused_family_min_hours": 12,
             "paused_family_reviews": 1}))

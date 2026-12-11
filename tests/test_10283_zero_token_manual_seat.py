# SPDX-License-Identifier: AGPL-3.0-only
"""#10283 — un relecteur sans jeton n'est pas disponible ; un siège manuel est
reconduit au regel.

Constat de mty-amh-impl-12 (#251995) en marge de #10256 : un relecteur dont
les tours se terminent à 0 jeton (crédit épuisé, `ameesh-cx2`) restait compté
disponible par la désignation, et le siège désigné à la main (`ameesh-dev3`)
n'était pas reconduit à chaque nouveau gel (#252007 : le gel n'avait désigné
que cx2).

Un tour 0/0 ne prouve pas à lui seul l'épuisement : un fil Codex repris au
cumul inchangé peut répondre à 0/0 (#10256, B de cx2). La preuve est donc la
fin durable du tour (`turn_end` de la conversation) : seuls des tours 0/0
consecutifs dont la fin est `failed`/`interrupted` forment une série non
productive. La garde demande deux de ces tours, étalés sur au moins cinq
minutes, et se **borne** : au-delà de deux heures depuis le plus ancien, le
relecteur redevient candidat et la désignation suivante sert de sonde. Un tour
`completed` à 0/0 a répondu et n'exclut jamais ; un compteur illisible, une
fin inconnue, une ligne écartée, un appel fournisseur relayé ou un tour isolé
n'excluent personne. Le siège manuel qui couvre un avis est écrit à part dans
la marque du gel (`manual`) et n'entre jamais dans la marque d'un report :
`_manual`/`_sync_reviewers` ne le lisent donc pas comme un siège automatique
(B P1 de l'auditeur).
"""
from __future__ import annotations

import json
import uuid

from ameesh import review_designation as rd
from ameesh import review_designation_activation as act
from ameesh import review_designation_pg as pg
from ameesh import work
from ameesh.work_reviewers import designated

from . import test_2447_review_designation_activation as t2447
from . import test_2487_designation_carry as t2487
from .support import PgTestCase

HUMAN = "human:smichea"


class ZeroTokenReviewerTest(t2447._ActivationFixture, PgTestCase):
    def _turn(self, agent: str, harness: str, *, input_tokens: int = 0,
              cached: int = 0, output: int = 0, void: str = "",
              label: str = "", seconds_ago: int = 0,
              outcome: str | None = None, final: str = "") -> str:
        """Un tour au grand livre ; `outcome` pose sa fin durable (`turn_end`)."""
        turn_id = "t-" + uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, turn_id,"
            " recorded_at, turn, input_tokens, cached_input_tokens,"
            " output_tokens, usd, void_reason)"
            " VALUES (%s, %s, %s, %s, now() - (%s * interval '1 second'),"
            "         %s, %s, %s, %s, 0, %s)",
            (agent, harness, "s-" + harness, turn_id, int(seconds_ago),
             label or None, input_tokens, cached, output, void or None))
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
                 json.dumps({"status": outcome,
                             "_conversation_policy": "2"})))
        return turn_id

    def _latest_freeze(self) -> int:
        return int(self.db.query(
            "SELECT max(id) AS id FROM work_item_milestones"
            " WHERE work_item_id = %s AND kind = 'frozen'", (self.lot,))[0]["id"])

    def _new_head(self) -> None:
        self.repo.write("src/ameesh/mail.py",
                        "another lot %s\n" % (self.frozen or "base"))
        self.frozen = self.repo.commit("another lot")
        self.receipts()

    def test_two_proven_unproductive_turns_exclude_until_a_productive_turn(self):
        # Deux tours 0/0 dont la fin prouve qu'ils n'ont rien produit (le cas
        # de l'incident) : la famille codex ne peut pas couvrir le second avis,
        # le gel attend et n'écrit pas à r2.
        self._turn("r2", "codex", seconds_ago=600, outcome="failed")
        self._turn("r2", "codex", seconds_ago=60, outcome="failed")
        _, waiting = self.freeze()
        self.assertEqual(waiting["state"], rd.WAITING, waiting)
        self.assertEqual([row["name"] for row in waiting["reviewers"]], ["r1"])
        self.assertIn("0 tokens", waiting["why"])
        self.assertNotIn("r2", [row["recipient"] for row in self.mailbox()])
        # Un tour productif rend r2 candidat : la reprise du même gel le
        # désigne et lui dépose sa demande.
        self._turn("r2", "codex", input_tokens=12, cached=3, output=7)
        replay = act.designate(self.cfg, self.db, self.lot)
        self.assertEqual(replay["state"], rd.DESIGNATED, replay)
        self.assertCountEqual(
            [row["name"] for row in replay["reviewers"]], ["r1", "r2"])
        self.assertIn("r2", [row["recipient"] for row in self.mailbox()])

    def test_an_effective_zero_turn_keeps_the_seat(self):
        # B de cx2 : un fil Codex repris au cumul inchangé répond à 0/0 et sa
        # fin est `completed`. Aucune série non productive n'est prouvée : r2
        # garde son siège et sa demande, même après deux tours à zéro.
        self._turn("r2", "codex", seconds_ago=600, outcome="completed",
                   final="verdict rendu")
        self._turn("r2", "codex", seconds_ago=60, outcome="completed",
                   final="verdict rendu")
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])
        self.assertIn("r2", [row["recipient"] for row in self.mailbox()])

    def test_a_single_unproductive_zero_turn_is_not_excluded(self):
        # Un seul échec 0/0 peut être une panne passagère (429, #4491 B1) : r2
        # reste candidat.
        self._turn("r2", "codex", input_tokens=10, cached=0, output=5,
                   seconds_ago=900)
        self._turn("r2", "codex", seconds_ago=60, outcome="failed")
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])

    def test_a_transient_failure_pair_is_not_excluded(self):
        # Deux échecs rapprochés sont une reprise (429 relancé en 60 s), pas
        # une série durable : le relecteur reste candidat.
        self._turn("r2", "codex", seconds_ago=120, outcome="failed")
        self._turn("r2", "codex", seconds_ago=60, outcome="failed")
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])

    def test_a_zero_streak_is_reprobed_after_the_guard(self):
        # La garde est bornée : deux tours non productifs étalés sur dix
        # minutes mais dont le plus ancien date de plus de deux heures ne
        # retiennent plus le relecteur. La désignation suivante sert de sonde
        # (B de cx2 : pas d'exclusion sans échéance).
        self._turn("r2", "codex", seconds_ago=3 * 3600 + 600, outcome="failed")
        self._turn("r2", "codex", seconds_ago=3 * 3600, outcome="failed")
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])

    def test_an_absent_void_unproven_or_relayed_turn_excludes_nobody(self):
        # Aucune ligne pour r2 : le doute ne l'exclut pas.
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])
        # Deux lignes de grand livre écartées et deux appels fournisseur
        # relayés ne prouvent pas une série de tours à zéro : le dernier
        # **tour** de r2 reste absent.
        self._turn("r2", "codex", void="corrected", seconds_ago=600)
        self._turn("r2", "codex", void="corrected", seconds_ago=60)
        self._turn("r2", "codex", label="provider-response", seconds_ago=600)
        self._turn("r2", "codex", label="provider-response", seconds_ago=60)
        self._new_head()
        _, again = self.freeze()
        self.assertEqual(again["state"], rd.DESIGNATED, again)
        self.assertCountEqual([row["name"] for row in again["reviewers"]],
                              ["r1", "r2"])
        # Deux tours 0/0 sans fin enregistrée ne prouvent pas qu'ils n'ont rien
        # produit (doute) : r2 n'est pas exclu.
        self._turn("r2", "codex", seconds_ago=600)
        self._turn("r2", "codex", seconds_ago=60)
        self._new_head()
        _, doubt = self.freeze()
        self.assertEqual(doubt["state"], rd.DESIGNATED, doubt)
        self.assertCountEqual([row["name"] for row in doubt["reviewers"]],
                              ["r1", "r2"])

    def test_a_zero_token_manual_seat_covers_nothing(self):
        # Le siège manuel de r1 reste dans la colonne, mais sa série 0/0 non
        # productive ne couvre pas un avis : la désignation attend la famille
        # claude au lieu de compter le siège.
        _, first = self.freeze()
        self.assertEqual(first["state"], rd.DESIGNATED, first)
        work.designate_reviewer(self.cfg, self.db, self.lot, "r1", actor=HUMAN)
        self._turn("r1", "claude", seconds_ago=600, outcome="failed")
        self._turn("r1", "claude", seconds_ago=60, outcome="failed")
        self._new_head()
        _, waiting = self.freeze()
        self.assertEqual(waiting["state"], rd.WAITING, waiting)
        self.assertEqual([row["name"] for row in waiting["reviewers"]], ["r2"])
        self.assertNotIn("r1", [row["name"] for row in waiting["reviewers"]])
        self.assertIn("r1", work.get(self.db, self.lot)["reviewers"])

    def test_a_manual_seat_is_recorded_and_not_turned_automatic(self):
        # Après le premier gel, le pilote désigne r1 à la main (le siège
        # manuel réel de #252007). Le regel le garde à part des sièges
        # automatiques : la marque le porte sous `manual`, et la source du
        # report (`_previous_designees`) ne le rend jamais comme automatique.
        _, first = self.freeze()
        self.assertEqual(first["state"], rd.DESIGNATED, first)
        work.designate_reviewer(self.cfg, self.db, self.lot, "r1", actor=HUMAN)
        self._new_head()
        _, second = self.freeze()
        self.assertEqual(second["state"], rd.DESIGNATED, second)
        mark = pg.designation_of(self.marks()[-1])
        self.assertEqual([row["name"] for row in mark["manual"]], ["r1"])
        self.assertEqual([row["name"] for row in mark["reviewers"]], ["r2"])
        self.assertCountEqual([row["to"] for row in mark["sent"]], ["r1", "r2"])
        # Le report ne verse que les sièges automatiques : r1 reste manuel.
        # `_previous_designees` lit le gel qui précède celui qu'on lui donne ;
        # on lui donne l'id du gel suivant pour relire la marque courante.
        previous = act._previous_designees(
            self.db, self.lot, self._latest_freeze() + 1000,
            work.get(self.db, self.lot)["reviewers"])
        self.assertEqual([row["name"] for row in previous], ["r2"])
        self.assertIn("r1", act._manual(self.db, work.get(self.db, self.lot)))


class ManualSeatCarryTest(t2487._Fixture):
    """B P1 de l'auditeur : un siège manuel ne redevient pas automatique sur le
    chemin du report, et reste dans la colonne au gel frais suivant."""

    def test_a_manual_seat_stays_manual_across_a_carried_freeze(self):
        # 1. gel sur la tête relue : rev1 et rev2 automatiques.
        _, first = self.freeze(self.repo.reviewed)
        self.assertEqual(first["state"], rd.DESIGNATED, first)
        # 2. le pilote re-désigne rev1 à la main, après la marque du gel.
        work.designate_reviewer(self.cfg, self.db, self.lot, "rev1", actor=HUMAN)
        self.db.execute("DELETE FROM agent_mailbox")
        # 3. tête d'auteur fraîche : rev1 couvre sa famille à la main.
        head = self.repo.author_commit()
        self.receipt(head)
        _, second = self.freeze(head)
        self.assertEqual(second["state"], rd.DESIGNATED, second)
        mark = pg.designation_of(self.notes(pg.MARK_PREFIX)[-1])
        self.assertEqual([row["name"] for row in mark["manual"]], ["rev1"])
        self.assertEqual([row["name"] for row in mark["reviewers"]], ["rev2"])
        # 4. un avis de rev2 sur cette tête, puis un gel réaligné : le report
        # ne doit pas verser rev1 dans sa liste `reviewers` (il redeviendrait
        # automatique et serait retiré au gel frais suivant).
        self.verdict("rev2", head)
        frozen = self.repo.merge_target()
        _, carried = self.freeze(frozen)
        self.assertEqual(carried["state"], "carried", carried)
        self.assertEqual([row["name"] for row in carried["reviewers"]], ["rev2"])
        # 5. gel frais suivant : rev1 est toujours manuel et dans la colonne.
        fresh = self.repo.author_commit("après report\n")
        self.receipt(fresh)
        _, again = self.freeze(fresh)
        self.assertIn(again["state"], (rd.DESIGNATED, rd.WAITING), again)
        self.assertIn("rev1", designated(work.get(self.db, self.lot)))
        self.assertIn("rev1", act._manual(self.db, work.get(self.db, self.lot)))

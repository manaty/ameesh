# SPDX-License-Identifier: AGPL-3.0-only
"""#10283 — un relecteur sans jeton n'est pas disponible ; un siège manuel est
reconduit au regel.

Constat de mty-amh-impl-12 (#251995) en marge de #10256 : un relecteur dont
les tours se terminent à 0 jeton (crédit épuisé, `ameesh-cx2`) restait compté
disponible par la désignation, et le siège désigné à la main (`ameesh-dev3`)
n'était pas reconduit à chaque nouveau gel (#252007 : le gel n'avait désigné
que cx2).

Le grand livre est la mesure : seul un zéro **lu** sur les trois compteurs du
dernier tour non écarté exclut, et un tour productif rend le relecteur
candidat. Un siège manuel est écrit à part dans la marque du gel et le regel
suivant le relit comme gardé, pas comme un siège automatique.
"""
from __future__ import annotations

from ameesh import review_designation as rd
from ameesh import review_designation_activation as act
from ameesh import review_designation_pg as pg
from ameesh import work

from . import test_2447_review_designation_activation as t2447
from .support import PgTestCase

HUMAN = "human:smichea"


class ZeroTokenReviewerTest(t2447._ActivationFixture, PgTestCase):
    def _turn(self, agent: str, harness: str, *, input_tokens: int = 0,
              cached: int = 0, output: int = 0, void: str = "",
              label: str = "") -> None:
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at, turn,"
            " input_tokens, cached_input_tokens, output_tokens, usd, void_reason)"
            " VALUES (%s, %s, %s, now(), %s, %s, %s, %s, 0, %s)",
            (agent, harness, "s-" + harness, label or None, input_tokens,
             cached, output, void or None))

    def _latest_freeze(self) -> int:
        return int(self.db.query(
            "SELECT max(id) AS id FROM work_item_milestones"
            " WHERE work_item_id = %s AND kind = 'frozen'", (self.lot,))[0]["id"])

    def _new_head(self) -> None:
        self.repo.write("src/ameesh/mail.py",
                        "another lot %s\n" % (self.frozen or "base"))
        self.frozen = self.repo.commit("another lot")
        self.receipts()

    def test_a_measured_zero_token_turn_excludes_until_a_productive_turn(self):
        # Le dernier tour de r2 (codex) est mesuré à zéro : sa famille ne peut
        # pas couvrir le second avis, le gel attend et ne lui écrit pas.
        self._turn("r2", "codex")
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

    def test_an_absent_or_void_turn_measure_excludes_nobody(self):
        # Aucune ligne pour r2 : le doute ne l'exclut pas.
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertCountEqual([row["name"] for row in out["reviewers"]],
                              ["r1", "r2"])
        # Une ligne de grand livre écartée, ou un appel fournisseur relayé,
        # ne prouve pas un tour à zéro : le dernier **tour** de r2 reste
        # absent.
        self._turn("r2", "codex", void="corrected")
        self._turn("r2", "codex", label="provider-response")
        self._new_head()
        _, again = self.freeze()
        self.assertEqual(again["state"], rd.DESIGNATED, again)
        self.assertCountEqual([row["name"] for row in again["reviewers"]],
                              ["r1", "r2"])

    def test_a_zero_token_manual_seat_covers_nothing(self):
        # Le siège manuel de r1 reste dans la colonne, mais son dernier tour
        # mesuré à zéro ne couvre pas un avis : la désignation attend la
        # famille claude au lieu de compter le siège.
        _, first = self.freeze()
        self.assertEqual(first["state"], rd.DESIGNATED, first)
        work.designate_reviewer(self.cfg, self.db, self.lot, "r1", actor=HUMAN)
        self._turn("r1", "claude")
        self._new_head()
        _, waiting = self.freeze()
        self.assertEqual(waiting["state"], rd.WAITING, waiting)
        self.assertEqual([row["name"] for row in waiting["reviewers"]], ["r2"])
        self.assertNotIn("r1", [row["name"] for row in waiting["reviewers"]])
        self.assertIn("r1", work.get(self.db, self.lot)["reviewers"])

    def test_a_manual_seat_is_recorded_and_reconducted_at_re_freeze(self):
        # Après le premier gel, le pilote désigne r1 à la main (le siège
        # manuel réel de #252007). Le regel suivant le garde à part des sièges
        # automatiques : le gel désigne bien r1 **et** r2.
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
        # Le siège gardé est relu pour le gel suivant : `previous_review`
        # connaît les sièges manuels de la marque, pas seulement les
        # automatiques.
        context = pg.PgPort(self.db).previous_review(self.lot,
                                                     self._latest_freeze())
        self.assertIn("r1", [row["name"] for row in context["reviewers"]])

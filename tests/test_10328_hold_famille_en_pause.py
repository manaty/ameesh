# SPDX-License-Identifier: AGPL-3.0-only
"""#10328 — un hold ne masque pas une famille en pause ; le hold récent du
pilote classe le lot.

Constat (auditeur, 11/12) : un lot qa retenu par un pilote, dont l'avis dû est
chez codex en pause sans autre famille admise, sortait en `hold` (niveau 2)
au-delà de 2 h, sans geste possible ; et la consolidation (#10167) gardait le
self-hold de l'assigné plutôt que le hold de pilote posé après lui.
"""
from __future__ import annotations

import unittest

from tests.test_3292_debit import H, T, event, frozen, item, run
from tests.test_4779_reviewer_profile import agent_row
from tests.test_5424_review_family_paused import registry
from tests.test_5430_debit_waiting_mark import FAMILIES, HEAD, waiting_mark
from tests.test_9888_hold_assigne import check


def pilot_hold(since, note="hold: relecture codex attendue", by="pilote"):
    return {by: {"by": by, "since": since, "note": note, "pilot": True}}


def qa_lot(ident=1):
    return dict(items=[item(ident, assignee="author")],
                milestones=[frozen(ident, ident + 100, T - 5 * H, sha=HEAD)],
                events=[event(ident, ident + 200, T - 5 * H,
                              waiting_mark(ident, ident + 100))])


class FamillePauseSousHoldTest(unittest.TestCase):
    def test_hold_de_pilote_et_codex_en_pause_sans_autre_famille(self):
        report = run(**qa_lot(), agents=registry(), families=FAMILIES,
                     holds={1: pilot_hold(T - 4 * H)})
        self.assertEqual(report["slow_waits"], [])
        rows = [row for row in report["window_waits"] if row["lot"] == 1]
        self.assertEqual([row["kind"] for row in rows], ["review_family_paused"])
        self.assertEqual(rows[0]["due_ts"], T + H)      # reprise de codex
        self.assertEqual(rows[0]["who"], "codex")
        self.assertEqual(rows[0]["hold_by"], "pilote")
        self.assertEqual(check(report), 0)

    def test_une_troisieme_famille_disponible_laisse_l_attente_du_hold(self):
        agents = registry() + [agent_row("gm1", harness="gemini")]
        report = run(**qa_lot(), agents=agents,
                     families=FAMILIES + ("gemini",),
                     holds={1: pilot_hold(T - 4 * H)})
        self.assertEqual(report["window_waits"], [])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])
        self.assertEqual(check(report), 2)

    def test_reprise_illisible_laisse_l_attente_du_hold(self):
        agents = registry()
        for row in agents[-2:]:
            row["status_text"] = "budget : pause (account primary, cap)"
        report = run(**qa_lot(), agents=agents, families=FAMILIES,
                     holds={1: pilot_hold(T - 4 * H)})
        self.assertEqual(report["window_waits"], [])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])


class HoldIndependantDeLaPauseTest(unittest.TestCase):
    """B cx2 : seul un hold lié à la pause (pilote, famille nommée) est rangé
    parmi les attentes datées ; un hold indépendant garde son geste."""

    def test_self_hold_de_l_assigne_garde_son_attente(self):
        holds = {1: {"author": {"by": "author", "since": T - 4 * H,
                                "note": "hold: découpage à reprendre", "pilot": False}}}
        report = run(**qa_lot(), agents=registry(), families=FAMILIES, holds=holds)
        self.assertEqual([row for row in report["window_waits"] if row["lot"] == 1], [])
        self.assertEqual([row["who"] for row in report["slow_waits"]], ["author"])
        self.assertEqual(check(report), 2)

    def test_self_hold_a_cote_du_hold_lie_garde_le_geste(self):
        holds = pilot_hold(T - 4 * H)
        holds["author"] = {"by": "author", "since": T - 4.5 * H,
                           "note": "hold: découpage à reprendre", "pilot": False}
        report = run(**qa_lot(), agents=registry(), families=FAMILIES, holds={1: holds})
        self.assertEqual([row for row in report["window_waits"] if row["lot"] == 1], [])
        self.assertTrue([row for row in report["slow_waits"] if row["lot"] == 1])
        self.assertEqual(check(report), 2)

    def test_hold_de_pilote_d_une_autre_cause_garde_son_attente(self):
        report = run(**qa_lot(), agents=registry(), families=FAMILIES,
                     holds={1: pilot_hold(T - 4 * H, note="hold: migration à rejouer")})
        self.assertEqual([row for row in report["window_waits"] if row["lot"] == 1], [])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])

    def test_famille_nommee_en_mot_entier(self):
        from ameesh import debit
        pauses = [{"family": "codex"}]
        self.assertTrue(debit._hold_awaits_family(
            {"pilot": True, "cause": "hold: avis Codex requis"}, pauses))
        self.assertFalse(debit._hold_awaits_family(
            {"pilot": True, "cause": "hold: codexify à revoir"}, pauses))
        self.assertFalse(debit._hold_awaits_family(
            {"pilot": False, "cause": "hold: avis codex requis"}, pauses))


class HoldDePiloteApresSelfHoldTest(unittest.TestCase):
    def holds(self, pilot_since, self_since):
        holds = pilot_hold(pilot_since,
                           note="hold: décision de l'owner attendue sur le périmètre")
        holds["author"] = {"by": "author", "since": self_since,
                           "note": "hold: découpage à reprendre", "pilot": False}
        return {7: holds}

    def test_hold_pilote_posterieur_classe_le_lot(self):
        report = run(items=[item(7, assignee="author")], events=[
            event(7, 1, T - 6 * H, "hold: découpage à reprendre", actor="author")],
            holds=self.holds(T - 3 * H, T - 6 * H))
        self.assertEqual(report["slow_waits"], [])
        rows = [row for row in report["human_waits"] if row["lot"] == 7]
        self.assertEqual([row["who"] for row in rows], ["pilote"])
        self.assertEqual([o["who"] for o in rows[0]["other_holds"]], ["author"])
        self.assertEqual(check(report), 0)

    def test_self_hold_repose_apres_le_pilote_garde_l_attente_d_agent(self):
        report = run(items=[item(7, assignee="author")], events=[
            event(7, 1, T - 2.5 * H, "hold: découpage à reprendre", actor="author")],
            holds=self.holds(T - 3 * H, T - 2.5 * H))
        self.assertEqual([row["who"] for row in report["slow_waits"]], ["author"])
        self.assertEqual(check(report), 2)


if __name__ == "__main__":
    unittest.main()

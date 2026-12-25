# SPDX-License-Identifier: AGPL-3.0-only
"""#9888 — un hold de l'assigné sur son propre travail est une attente d'agent.

Constat (analyse de nuit 05→06/12, angle 3) : codex1 a posé et levé sept fois
un hold sur #6625 le 05/12, chaque pose remettant à zéro le compteur du débit.
18:03Z « le script unique de rejeu reste à construire » est du travail de
l'assigné ; 22:03Z « décision owner » ne cite aucune demande `ameesh decide`
ouverte. Deux relances de l'auditeur ont été nécessaires.

Un hold **de l'assigné** (non pilote) qui ne nomme ni une demande de décision
ouverte pour le lot, ni une dépendance déclarée, reste une attente d'agent :
il est compté depuis le **premier hold de la série** (les cycles hold/unhold
ne remettent pas le compteur à zéro). Une note qui réclame une décision owner
sans demande ouverte est signalée (AUDITEUR point 12.1). Le hold d'un pilote
garde son traitement : une déclaration externe, une fenêtre ou une attente
humaine explicite restent hors `--check`.
"""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from ameesh import debit, planned_waits
from tests.support import PgTestCase

T = 1792812000.0            # 2026-10-24 03:20:00Z
H = 3600.0


def item(ident, *, assignee="codex1", app="nexlink", branch=None,
         branch_target=None, state=None):
    return {"id": ident, "title": "lot %d" % ident, "app": app,
            "assignee": assignee, "priority": 2, "state": state,
            "branch": branch, "branch_target": branch_target}


def event(ident, eid, at, note, *, actor="codex1", state="build"):
    return {"work_item_id": ident, "id": eid, "state": state,
            "at_ts": at, "actor": actor, "note": note}


def run(**extra):
    values = dict(items=[], milestones=[], events=[], agents=[], turns=[],
                  merges=[], ci_runs=[], jobs=[], now=T, installed="2.3.3",
                  devices={"names": [], "phrases": [], "sources": [],
                           "unreadable": []},
                  hours=6, wait_s=2 * H, ci_hours=24, ci_slow_s=30 * 60,
                  decisions=[], decision_history=[])
    values.update(extra)
    return debit.build(**values)


def check(report) -> int:
    """Le code de sortie de `ameesh debit --check` pour ce rapport."""
    db = mock.Mock()
    with mock.patch.object(debit, "read", return_value=report), \
            mock.patch("ameesh.config.load"), \
            mock.patch("ameesh.db.connect", return_value=db), \
            mock.patch("ameesh.db.require_schema"), \
            mock.patch.object(debit, "format_text", return_value=""), \
            redirect_stdout(io.StringIO()):
        return debit.main(["--check"])


class SelfHoldDebitTest(unittest.TestCase):
    def test_hold_de_l_assigne_sur_son_propre_travail_est_une_attente_d_agent(self):
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: le script unique de rejeu reste à construire")])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])
        self.assertEqual(report["human_waits"], [])
        self.assertEqual(report["totals"]["slow_waits"], 1)
        self.assertEqual(check(report), 2)

    def test_hold_de_l_assigne_est_compte_depuis_le_premier_de_la_serie(self):
        # Sept cycles hold/unhold ne doivent pas remettre le compteur à zéro :
        # la série part du premier hold, pas de la dernière pose.
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 5 * H,
                          "hold: le script unique de rejeu reste à construire"),
                    event(6625, 2, T - 4 * H, "unhold: je reprends"),
                    event(6625, 3, T - 3 * H,
                          "hold: le script unique de rejeu reste à construire")])
        row = report["slow_waits"][0]
        self.assertEqual(row["kind"], "hold")
        self.assertAlmostEqual(row["age_s"], 5 * H, delta=1)
        self.assertEqual(row["since_ts"], T - 5 * H)
        held = [entry for entry in report["holds"] if entry["lot"] == 6625][0]
        self.assertAlmostEqual(held["age_s"], 5 * H, delta=1)

    def test_un_changement_d_etat_repart_la_serie(self):
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 6 * H, "hold: travail restant",
                          state="build"),
                    event(6625, 2, T - 5 * H, "unhold: reprise", state="build"),
                    event(6625, 3, T - 4 * H, "fin de construction", state="qa"),
                    event(6625, 4, T - 3 * H, "hold: correctif restant",
                          state="qa")])
        held = [entry for entry in report["holds"] if entry["lot"] == 6625][0]
        self.assertAlmostEqual(held["age_s"], 3 * H, delta=1)

    def test_decision_owner_sans_demande_ouverte_est_signalee(self):
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: décision owner sur première activation prod et "
                          "relevés prod en lecture seule demandés au bureau "
                          "#245202 ; procédure de rattachement en cours")])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])
        self.assertEqual(report["human_waits"], [])
        self.assertEqual(report["totals"]["flagged_holds"], 1)
        row = report["slow_waits"][0]
        self.assertIn("sans demande", row["flag"])
        text = debit.format_text(report)
        self.assertIn("sans demande", text)

    def test_hold_citant_une_decision_ouverte_pour_le_lot_reste_humain(self):
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: attend la décision #246019 sur la prod")],
            decisions=[{"id": 246019, "lot": 6625,
                        "due_ts": T + 2 * H, "state": "pending"}])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [6625])
        self.assertEqual(report["totals"]["flagged_holds"], 0)

    def test_decision_citee_d_un_autre_lot_couvre_le_hold(self):
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: décision owner #246019 sur la prod")],
            decisions=[{"id": 246019, "lot": 1234,
                        "due_ts": T + 2 * H, "state": "pending"}])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [6625])
        self.assertEqual(report["totals"]["flagged_holds"], 0)

    def test_hold_pilote_decision_citee_ouverte_ou_close(self):
        hold = event(6625, 1, T - 3 * H,
                     "hold: attend #246019", actor="pilote")
        decision = {"id": 246019, "lot": 1234, "state": "pending"}
        report = run(items=[item(6625)], events=[hold], decisions=[decision],
                     closure_allowed=lambda who: who == "pilote")
        self.assertEqual([r["lot"] for r in report["decision_waits"]], [6625])
        self.assertEqual(report["slow_waits"], [])
        self.assertNotIn("relancer", report["decision_waits"][0]["gesture"])
        self.assertEqual(check(report), 0)
        report = run(items=[item(6625)], events=[hold],
                     decision_history=[dict(decision, state="closed")],
                     closure_allowed=lambda who: who == "pilote")
        self.assertEqual(report["decision_waits"], [])
        self.assertEqual([r["lot"] for r in report["slow_waits"]], [6625])
        self.assertEqual(check(report), 2)

    def test_decision_compagnon_close_ou_absente_ne_couvre_pas(self):
        for history in ([], [{"id": 246019, "lot": 1234, "state": "closed"}]):
            with self.subTest(history=history):
                report = run(items=[item(6625)], events=[event(
                    6625, 1, T - 3 * H, "hold: décision owner #246019")],
                    decision_history=history)
                self.assertEqual(report["totals"]["flagged_holds"], 1)
                self.assertEqual(check(report), 2)

    def test_decision_ouverte_en_collision_avec_un_numero_de_lot_reste_humaine(self):
        # #9888 : décisions et lots sont deux espaces d'identifiants. Une
        # décision ouverte du lot garde son effet même si un autre lot porte
        # le même numéro ; le filtrage des numéros de lot ne doit pas
        # l'écarter.
        report = run(
            items=[item(6625), item(246019)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: attend la décision #246019 sur la prod")],
            decisions=[{"id": 246019, "lot": 6625,
                        "due_ts": T + 2 * H, "state": "pending"}])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [6625])
        self.assertEqual(report["totals"]["flagged_holds"], 0)

    def test_decision_ouverte_au_numero_du_lot_lui_meme_reste_humaine(self):
        # #9888 : la collision peut porter sur le numéro du lot lui-même ;
        # la demande ouverte du lot tranche de la même façon.
        report = run(
            items=[item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: attend la décision #6625 sur la prod")],
            decisions=[{"id": 6625, "lot": 6625,
                        "due_ts": T + 2 * H, "state": "pending"}])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [6625])
        self.assertEqual(report["totals"]["flagged_holds"], 0)

    def test_une_decision_d_un_autre_lot_ne_fait_pas_d_un_numero_de_lot_une_decision(self):
        # Contrôle de la désambiguïsation : le numéro cité reste un lot
        # (présent dans items) ; une décision d'un autre lot portant le même
        # numéro ne rend pas le self-hold humain.
        report = run(
            items=[item(6624), item(6625)],
            events=[event(6625, 1, T - 3 * H,
                          "hold: attend #6624 avant la bascule")],
            decisions=[{"id": 6624, "lot": 1234,
                        "due_ts": T + 2 * H, "state": "pending"}])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])
        self.assertEqual(report["human_waits"], [])

    def test_dependance_humaine_declaree_couvre_le_hold(self):
        for state, decisions in (("waiting_human", []),
                                 ("build", [{"id": 246019, "lot": 6624}])):
            with self.subTest(state=state):
                report = run(items=[item(6624), item(6625)],
                    events=[event(6624, 1, T - H, "attente", state=state),
                            event(6625, 2, T - 3 * H, "hold: attend #6624")],
                    dependencies={6625: [{"blocking": True, "blocker_id": 6624}]},
                    decisions=decisions)
                self.assertEqual(report["slow_waits"], [])
                row = next(r for r in report["human_waits"] if r["lot"] == 6625)
                self.assertEqual(row["blocking_human"][0]["lot"], 6624)
                self.assertEqual(row["blocking_human"][0]["decisions"],
                                 [246019] if decisions else [])
                self.assertEqual(check(report), 0)

    def test_hold_citant_une_dependance_declaree_n_est_pas_une_attente_d_agent(self):
        report = run(
            items=[item(6624, branch="lot/6624-amont"),
                   item(6625, branch_target="lot/6624-amont")],
            events=[event(6624, 1, T - 5 * H, "construction en cours"),
                    event(6625, 2, T - 3 * H,
                          "hold: attend #6624 avant la bascule")],
            dependencies={6625: [{"blocking": True, "blocker_id": 6624}]})
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["human_waits"], [])

    def test_branche_cible_citee_en_attente_humaine(self):
        report = run(items=[item(6624, branch="lot/6624-amont"),
                            item(6625, branch_target="lot/6624-amont")],
                     events=[event(6624, 1, T - H, "attente owner",
                                   state="waiting_human"),
                             event(6625, 2, T - 3 * H,
                                   "hold: attend #6624 avant la bascule")])
        self.assertEqual(report["slow_waits"], [])
        row = next(r for r in report["human_waits"] if r["lot"] == 6625)
        self.assertEqual(row["blocking_human"][0]["lot"], 6624)
        self.assertEqual(check(report), 0)

    def test_hold_citant_la_branche_cible_d_un_lot_ouvert_n_est_pas_une_attente_d_agent(self):
        report = run(
            items=[item(6624, branch="lot/6624-amont"),
                   item(6625, branch_target="lot/6624-amont")],
            events=[event(6624, 1, T - 5 * H, "construction en cours"),
                    event(6625, 2, T - 3 * H,
                          "hold: attend #6624 avant la bascule")])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["human_waits"], [])

    def test_hold_de_pilote_garde_son_traitement(self):
        report = run(
            items=[item(1783, assignee="orchestrateur")],
            events=[event(1783, 1, T - 3 * H,
                          "hold: go owner signé requis (à demander au retour "
                          "de l'owner)", actor="pilote")])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [1783])
        self.assertEqual(report["totals"]["flagged_holds"], 0)


    def test_hold_renouvele_d_un_pilote_assigne_garde_l_age_de_sa_pose(self):
        # #9933 : un pilote assigné à son lot de veille (#8026) repose son
        # hold à chaque point ; l'âge part de la dernière pose.
        pilote = lambda who: who == "mesh-design"  # noqa: E731
        report = run(
            items=[item(8026, assignee="mesh-design", app="ameesh")],
            events=[event(8026, 1, T - 13 * H, "hold: point de 10:00Z",
                          actor="mesh-design"),
                    event(8026, 2, T - 6 * H, "hold: point de 17:00Z",
                          actor="mesh-design"),
                    event(8026, 3, T - 1 * H, "hold: point de 22:30Z",
                          actor="mesh-design")],
            closure_allowed=pilote)
        self.assertEqual(report["slow_waits"], [])
        rows = [row for row in report["holds"] if row["lot"] == 8026]
        self.assertEqual([row["since_ts"] for row in rows], [T - 1 * H])
        self.assertFalse(rows[0]["self_hold"])


class HoldSeriesTest(unittest.TestCase):
    """#9888 : la série d'un hold, lue directement (le cœur du calcul)."""

    def series(self, events, **extra):
        return planned_waits.hold_series_since(
            events, 1, "codex1", **extra)

    def test_la_levee_du_meme_auteur_ne_finit_pas_la_serie_mais_celle_du_pilote_si(self):
        events = [event(1, 1, 100.0, "hold: travail restant"),
                  event(1, 2, 200.0, "unhold: je reprends"),
                  event(1, 3, 300.0, "hold: encore du travail restant")]
        self.assertEqual(self.series(events), 100.0)
        # Une levée de pilote, elle, finit la série : la suivante repart.
        events.append(event(1, 4, 400.0, "unhold: levé par le pilote",
                            actor="human:smichea"))
        events.append(event(1, 5, 500.0, "hold: nouveau motif"))
        self.assertEqual(
            self.series(events, allowed=lambda who: who.startswith("human:")),
            500.0)

    def test_une_levee_d_un_tiers_ordinaire_ne_finit_pas_la_serie(self):
        events = [event(1, 1, 100.0, "hold: travail restant"),
                  event(1, 2, 200.0, "unhold: avis d'un voisin",
                        actor="voisin"),
                  event(1, 3, 300.0, "hold: travail restant")]
        self.assertEqual(self.series(events, allowed={"human:smichea"}), 100.0)

    def test_un_changement_d_etat_finit_la_serie(self):
        events = [event(1, 1, 100.0, "hold: travail restant", state="build"),
                  event(1, 2, 200.0, "hold: correctif restant", state="qa")]
        self.assertEqual(self.series(events), 200.0)

    def test_les_evenements_d_un_autre_lot_sont_ignores(self):
        events = [event(1, 1, 100.0, "hold: travail restant"),
                  event(2, 2, 200.0, "hold: autre lot")]
        self.assertEqual(self.series(events), 100.0)


class ReadPendingDecisionTest(PgTestCase):
    """La lecture branche les demandes ouvertes sur les holds de l'assigné."""

    def setUp(self):
        super().setUp()
        self.now = T
        self.canons = []

    def _lot(self, ident):
        self.db.execute(
            "INSERT INTO work_items (id, type, source, title, app, state, "
            "assignee) VALUES (%s, 'evolution', 'test', %s, 'ameesh', "
            "'build', 'codex1')", (ident, "lot %d" % ident))

    def _event(self, ident, eid, at, note, actor="codex1", state="build"):
        self.db.execute(
            "INSERT INTO work_item_events "
            "(id, work_item_id, state, note, actor, created_at) "
            "VALUES (%s, %s, %s, %s, %s, to_timestamp(%s))",
            (eid, ident, state, note, actor, at))

    def _decision(self, ident, question="Go prod ?"):
        import json
        payload = {"decision": {"state": "pending", "lot": ident,
                                "project": "ameesh", "question": question,
                                "options": [{"key": "a", "label": "oui"}]}}
        row = self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, "
            "payload, work_item_id, created_at) VALUES "
            "('codex1', 'human:smichea', %s, 'request', %s::jsonb, %s, "
            "to_timestamp(%s)) RETURNING id",
            (question, json.dumps(payload), str(ident), T - 4 * H))
        return int(row[0]["id"])

    def test_hold_citant_une_demande_ouverte_lue_en_base_reste_humain(self):
        self._lot(6625)
        decision = self._decision(6625)
        self._event(6625, 1, T - 3 * H,
                    "hold: attend la décision #%d sur la prod" % decision)
        report = debit.read(self.db, cfg=self.cfg, now=T, canons=self.canons,
                            installed="2.3.3", jobs=False)
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([row["lot"] for row in report["human_waits"]], [6625])
        self.assertEqual(report["totals"]["flagged_holds"], 0)

    def test_decision_owner_sans_demande_ouverte_lue_en_base_est_signalee(self):
        self._lot(6625)
        self._event(6625, 1, T - 3 * H,
                    "hold: décision owner sur la première activation prod")
        report = debit.read(self.db, cfg=self.cfg, now=T, canons=self.canons,
                            installed="2.3.3", jobs=False)
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])
        self.assertEqual(report["totals"]["flagged_holds"], 1)


if __name__ == "__main__":
    unittest.main()

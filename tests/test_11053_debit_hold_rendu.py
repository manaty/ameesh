# SPDX-License-Identifier: AGPL-3.0-only
"""#11053 : un lot rendu à la file ne garde pas l'ancien hold de son détenteur.

Constat du 23/12 : #11039 (nexlink), rendu à la file par codex1 puis non
assigné, restait compté « hold codex1 » dans `slow_waits` et faisait sortir
`--check` 2, avec une réaffectation demandée à tort. Le hold n'est actif que
s'il n'est suivi ni d'une levée, ni d'un rendu, ni d'un changement d'assigné.
"""
from __future__ import annotations

import unittest

from ameesh import debit
from .test_9888_hold_assigne import H, T, check, event, item, run

LOT = 11039
BLOCKER = 10995


def history():
    return [
        event(LOT, 1, T - 7 * H,
              "lot de l'équipe pris de lui-même par codex1, au repos",
              actor="ameesh", state="intake"),
        event(LOT, 2, T - 6 * H,
              "hold: attente de la réponse de l'orchestrateur sur l'effacement",
              actor="codex1", state="intake"),
        event(LOT, 3, T - 5 * H,
              "returned to the queue by codex1 (§4: lots in build per agent, "
              "capped by the canon): Réaffectation",
              actor="codex1", state="intake"),
    ]


class HoldRenduTest(unittest.TestCase):
    def test_hold_suivi_d_un_rendu_absent_des_slow_waits(self):
        report = run(
            items=[item(LOT, assignee=None, app="nexlink")],
            events=history())
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["human_waits"], [])
        self.assertEqual(report["holds"], [])
        self.assertEqual(check(report), 0)

    def test_hold_lu_par_active_holds_est_ecarte_apres_le_rendu(self):
        # Chemin de `read` : `active_holds` (flux ciblé) rend encore le hold ;
        # le débit le relit sur le journal complet.
        holds = {LOT: {"codex1": {
            "by": "codex1", "since": T - 6 * H, "pilot": False,
            "note": "hold: attente de la réponse de l'orchestrateur sur "
                    "l'effacement"}}}
        report = run(
            items=[item(LOT, assignee=None, app="nexlink")],
            events=history(), holds=holds)
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["holds"], [])

    def test_changement_d_assigné_termine_le_hold(self):
        events = [
            event(LOT, 1, T - 6 * H, "hold: attente de la revue",
                  actor="codex1", state="build"),
            event(LOT, 2, T - 4 * H,
                  "assigned to autre (before: codex1)", actor="pilote",
                  state="build"),
        ]
        report = run(items=[item(LOT, assignee="autre")], events=events)
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["holds"], [])

    def test_wip_exception_du_meme_porteur_ne_termine_pas_le_hold(self):
        events = [
            event(LOT, 1, T - 3 * H, "hold: attente de la revue",
                  actor="codex1", state="build"),
            event(LOT, 2, T - 2 * H,
                  "assigned to codex1 (before: codex1); WIP exception (§4, "
                  "pilote): lot commencé", actor="mesh-design", state="build"),
        ]
        report = run(items=[item(LOT, assignee="codex1")], events=events)
        self.assertEqual([row["kind"] for row in report["slow_waits"]],
                         ["hold"])

    def test_hold_repose_apres_rendu_repart_de_sa_nouvelle_pose(self):
        events = [
            event(LOT, 1, T - 8 * H, "hold: attente de la revue",
                  actor="codex1", state="intake"),
            event(LOT, 2, T - 7 * H, "returned to the queue by codex1",
                  actor="codex1", state="intake"),
            event(LOT, 3, T - 5 * H, "assigned to codex1 (before: nobody)",
                  actor="pilote", state="intake"),
            event(LOT, 4, T - 3 * H, "hold: nouvelle attente",
                  actor="codex1", state="intake"),
        ]
        report = run(items=[item(LOT, assignee="codex1")], events=events)
        rows = [row for row in report["slow_waits"] if row["lot"] == LOT]
        self.assertEqual([row["kind"] for row in rows], ["hold"])
        self.assertEqual(rows[0]["since_ts"], T - 3 * H)

    def test_une_levee_d_un_tiers_ne_termine_pas_le_hold(self):
        events = [
            event(LOT, 1, T - 3 * H, "hold: attente de la revue",
                  actor="codex1", state="build"),
            event(LOT, 2, T - 2 * H, "unhold: avis d'un voisin",
                  actor="voisin", state="build"),
        ]
        report = run(items=[item(LOT, assignee="codex1")], events=events)
        self.assertEqual([row["kind"] for row in report["slow_waits"]],
                         ["hold"])

    def test_la_levee_du_detenteur_termine_le_hold(self):
        events = [
            event(LOT, 1, T - 3 * H, "hold: attente de la revue",
                  actor="codex1", state="build"),
            event(LOT, 2, T - 2 * H, "unhold: reprise", actor="codex1",
                  state="build"),
        ]
        report = run(items=[item(LOT, assignee="codex1")], events=events)
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["holds"], [])

    def test_attente_empreinte_d_un_lot_waiting_human_reste_humaine(self):
        report = run(
            items=[item(LOT, assignee=None, app="nexlink"),
                   item(BLOCKER, assignee="rel", app="nexlink",
                        state="waiting_human")],
            events=history() + [
                event(BLOCKER, 1, T - 6 * H, "attente décision owner",
                      actor="ameesh", state="waiting_human")])
        cap = debit.capacity(
            agents=[], now=T, window_s=6 * H,
            repos_part=0.2, repos_s=1800,
            open_lots=[
                {"id": LOT, "app": "nexlink", "state": "intake",
                 "created_ts": T - 8 * H},
                {"id": BLOCKER, "app": "nexlink", "state": "waiting_human",
                 "created_ts": T - 9 * H}],
            footprint={LOT: [{"id": BLOCKER, "state": "waiting_human"}]},
            lot_waits=debit.footprint_waits(report))
        entry = next(project for project in cap["projects"]
                     if project["project"] == "nexlink")
        self.assertEqual(
            [row["lot"] for row in entry["footprint_human_wait_lots"]], [LOT])


if __name__ == "__main__":
    unittest.main()

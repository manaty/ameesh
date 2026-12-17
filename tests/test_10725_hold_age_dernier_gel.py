# SPDX-License-Identifier: AGPL-3.0-only
"""#10725 — l'âge d'un hold d'auteur repart du dernier gel, pas du premier hold.

Constat (analyse de nuit 17/12, angle 3, cause 7) : sur #10649, trois gels en
30 min laissaient le hold de l'auteur âgé de 2 h 51, compté depuis le premier
hold de sa série (#9888). Un nouveau gel (jalon `frozen`, même à état
inchangé) doit couper la série : l'âge repart du dernier gel. Témoin : hold,
puis gel, puis nouveau hold ; l'âge part du dernier gel.
"""
from __future__ import annotations

import unittest

from ameesh import exploitation, planned_waits, work
from tests.support import PgTestCase
from tests.test_3292_debit import frozen
from tests.test_9888_hold_assigne import H, T, event, item, run


def gel(at, lot=1, mid=10):
    return {"work_item_id": lot, "id": mid, "kind": "frozen",
            "at_ts": at, "sha": "a" * 40}


def series(events, **extra):
    return planned_waits.hold_series_since(events, 1, "codex1", **extra)


class HoldSeriesGelTest(unittest.TestCase):
    """Le cœur du calcul : un jalon `frozen` coupe la série du self-hold."""

    def test_temoin_hold_puis_gel_puis_nouveau_hold_part_du_dernier_gel(self):
        events = [event(1, 1, 100.0, "hold: attente des avis"),
                  event(1, 2, 200.0, "hold: gel du nouveau correctif")]
        self.assertEqual(
            series(events, milestones=[gel(150.0)]), 150.0)

    def test_plusieurs_gels_et_poses_repartent_du_dernier_gel(self):
        # Forme #10649 : plusieurs gels et poses en peu de temps.
        events = [event(1, 1, 100.0, "hold: attente des avis"),
                  event(1, 2, 200.0, "hold: gel du correctif"),
                  event(1, 3, 300.0, "hold: gel du correctif suivant")]
        milestones = [gel(150.0, mid=10), gel(250.0, mid=11)]
        self.assertEqual(series(events, milestones=milestones), 250.0)

    def test_un_gel_anterieur_au_hold_ne_change_pas_le_depart(self):
        events = [event(1, 1, 200.0, "hold: attente des avis")]
        self.assertEqual(series(events, milestones=[gel(100.0)]), 200.0)

    def test_un_gel_apres_le_hold_sans_nouvelle_pose_repart_le_compteur(self):
        events = [event(1, 1, 100.0, "hold: attente des avis")]
        self.assertEqual(series(events, milestones=[gel(250.0)]), 250.0)

    def test_un_gel_apres_une_levee_de_pilote_ne_reprend_pas_l_ancienne_serie(self):
        events = [event(1, 1, 100.0, "hold: attente des avis"),
                  event(1, 2, 150.0, "unhold: levé par le pilote",
                        actor="human:smichea"),
                  event(1, 3, 300.0, "hold: nouveau motif")]
        self.assertEqual(
            series(events, allowed=lambda who: who.startswith("human:"),
                   milestones=[gel(250.0)]),
            300.0)

    def test_les_jalons_d_un_autre_lot_ne_coupent_pas_la_serie(self):
        events = [event(1, 1, 100.0, "hold: attente des avis")]
        self.assertEqual(
            series(events, milestones=[gel(150.0, lot=2)]), 100.0)

    def test_un_jalon_non_frozen_ne_coupe_pas_la_serie(self):
        events = [event(1, 1, 100.0, "hold: attente des avis")]
        other = {"work_item_id": 1, "id": 10, "kind": "verdict",
                 "at_ts": 150.0, "sha": "a" * 40}
        self.assertEqual(series(events, milestones=[other]), 100.0)


class DebitHoldGelTest(unittest.TestCase):
    """Le débit lit les jalons du lot : l'âge affiché repart du dernier gel."""

    def test_hold_10649_repart_du_dernier_gel(self):
        report = run(
            items=[item(10649, app="ameesh")],
            milestones=[frozen(10649, 100, T - 3 * H, sha="a" * 40)],
            events=[event(10649, 1, T - 5 * H, "hold: attente des avis"),
                    event(10649, 2, T - 2.5 * H,
                          "hold: gel du nouveau correctif")])
        held = [entry for entry in report["holds"] if entry["lot"] == 10649][0]
        self.assertEqual(held["since_ts"], T - 3 * H)
        self.assertAlmostEqual(held["age_s"], 3 * H, delta=1)
        slow = [row for row in report["slow_waits"] if row["lot"] == 10649]
        self.assertEqual([row["kind"] for row in slow], ["hold"])
        self.assertAlmostEqual(slow[0]["age_s"], 3 * H, delta=1)


class OrphanHoldGelTest(PgTestCase):
    """L'orphelin suit la même lecture : le terme de 24 h repart du gel."""

    def setUp(self):
        super().setUp()
        self.register("dort", "claude", cwd=self.tmp)
        self.lot = work.add(self.db, title="attend la fusion", assignee="dort")

    def _alerts(self):
        return [(a["lot"], a["reason"])
                for a in exploitation.alerts(self.cfg, self.db)
                if a["type"] == "orphan_lot"]

    def _vieillir(self, hours=30):
        for sql in (
            "UPDATE work_items SET created_at = now() - interval '%d hours',"
            " updated_at = now() - interval '%d hours'" % (hours, hours),
            "UPDATE work_item_events SET created_at = now() - interval '%d hours'"
            % hours,
            "UPDATE work_item_milestones SET at = now() - interval '%d hours'"
            % hours,
        ):
            self.db.execute(sql)

    def _note(self, text, actor, *, hours):
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            " created_at) SELECT id, state, %s, %s,"
            " now() - make_interval(hours => %s) FROM work_items WHERE id = %s",
            (text, actor, hours, self.lot["id"]))

    def _gel(self, *, hours):
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, at)"
            " VALUES (%s, 'frozen', %s, %s, now() - make_interval(hours => %s))",
            (self.lot["id"], "a" * 40, "dort", hours))

    def test_le_terme_de_24h_repart_du_dernier_gel(self):
        self._vieillir(30)
        self._note("hold: attente des avis", "dort", hours=26)
        self._gel(hours=10)
        self._note("hold: gel du nouveau correctif", "dort", hours=9)
        self.assertEqual(self._alerts(), [])

    def test_sans_gel_la_serie_garde_le_premier_hold(self):
        self._vieillir(30)
        self._note("hold: attente des avis", "dort", hours=26)
        self._note("hold: attente toujours", "dort", hours=9)
        alerts = [a for a in exploitation.alerts(self.cfg, self.db)
                  if a["type"] == "orphan_lot"]
        self.assertEqual([(a["lot"], a["reason"]) for a in alerts],
                         [(self.lot["id"], "sans_tour")])
        self.assertIn("past the 24h term", alerts[0]["detail"])


if __name__ == "__main__":
    unittest.main()

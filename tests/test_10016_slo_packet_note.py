# SPDX-License-Identifier: AGPL-3.0-only
"""#10016 — la note `packet:` du pilote fraîche passe la remise SLO 2/3 en info.

Constat (auditeur, analyse profonde du 08/12, #247897) : mesures du 07/12,
49 remises SLO, 26 tours, 7,55 $. Les niveaux 2 et 3 relançaient des lots
validés que le pilote venait déjà d'expliquer par une note `packet: <raison>`
(« prochain créneau », « attente de la CI du paquet »…). Le pilote n'avait
rien de neuf à faire : le courrier lui coûtait un tour pour le même constat.

Attendu : sur une note `packet:` d'un pilote de moins d'une heure, la remise
de niveau 2/3 part en `info`, sans réveil. Au-delà de l'heure, l'escalade
reprend ; une note d'un autre agent ne tait rien ; un P1 et une escalade de
secours (#3036) gardent leur réveil.
"""
from __future__ import annotations

import unittest

from ameesh import alert_briefs, work

from .test_4572_slo_candidate_cause import _SloBase

HEURE = 3600.0


class PacketNoteUnitTest(unittest.TestCase):
    """Le mode se décide à la remise, sur la date de la note portée par l'alerte."""

    BY_NAME = {"pilot": {"name": "pilot", "team": "ameesh"}}

    def alert(self, **delta):
        alert = dict(type="slo_breach", level=2, lot=10016,
                     lot_state="validated", step="verdict_merge",
                     agent="dev-1", waiting={"what": "merge",
                                             "who": "human:smichea"})
        alert.update(delta)
        return alert

    def test_fresh_pilot_note_is_info_at_levels_2_and_3(self):
        for level in (2, 3):
            with self.subTest(level=level):
                alert = self.alert(level=level, packet_note_ts=1000.0)
                self.assertTrue(alert_briefs.slo_packet_note_wait(
                    alert, now=1000.0 + 300.0))
                modes = alert_briefs.quiet_modes(
                    alert, ["pilot", "auditor"], self.BY_NAME,
                    now=1000.0 + 300.0)
                self.assertEqual(set(modes), {"pilot", "auditor"})
                for mode in modes.values():
                    self.assertIs(mode["payload"].get("info"), True)
                    self.assertIn("packet", mode["reason"])

    def test_after_one_hour_the_escalation_resumes(self):
        alert = self.alert(level=3, packet_note_ts=1000.0)
        self.assertFalse(alert_briefs.slo_packet_note_wait(
            alert, now=1000.0 + HEURE))
        self.assertEqual(alert_briefs.quiet_modes(
            alert, ["pilot"], self.BY_NAME, now=1000.0 + HEURE), {})

    def test_only_a_validated_lot_at_verdict_merge_is_covered(self):
        fresh = 1000.0
        for delta in ({"level": 1, "step": "blocked_freeze", "waiting": None},
                      {"lot_state": "qa"},
                      {"step": "blocked_freeze", "waiting": None}):
            with self.subTest(delta=delta):
                alert = self.alert(packet_note_ts=fresh, **delta)
                self.assertFalse(alert_briefs.slo_packet_note_wait(
                    alert, now=fresh + 300.0))
                self.assertEqual(alert_briefs.quiet_modes(
                    alert, ["pilot"], self.BY_NAME, now=fresh + 300.0), {})

    def test_an_urgent_or_critical_level_keeps_its_wake(self):
        for delta in ({"urgent": True}, {"critical": True}):
            with self.subTest(delta=delta):
                alert = self.alert(packet_note_ts=1000.0, **delta)
                self.assertFalse(alert_briefs.slo_packet_note_wait(
                    alert, now=1000.0 + 300.0))

    def test_a_fallback_escalation_keeps_its_wake(self):
        briefs = {"pilot": "Escalated from level 1 to level 2. SLO breach"}
        self.assertEqual(alert_briefs.quiet_modes(
            self.alert(packet_note_ts=1000.0), briefs, self.BY_NAME,
            now=1000.0 + 300.0), {})

    def test_a_missing_or_unreadable_date_never_quiets(self):
        for ts in (None, "hier"):
            with self.subTest(ts=ts):
                alert = self.alert(packet_note_ts=ts)
                self.assertFalse(alert_briefs.slo_packet_note_wait(
                    alert, now=1000.0 + 300.0))


class PacketNoteAlertTest(_SloBase):
    """La passe SLO porte la note du pilote ; la remise la relit et la date."""

    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.lot["id"],))

    def note_at(self, text, at, actor="orch"):
        work.note(self.db, self.lot["id"], text, actor=actor)
        self.db.execute(
            "UPDATE work_item_events SET created_at = to_timestamp(%s)"
            " WHERE work_item_id = %s AND note = %s",
            (at, self.lot["id"], text))

    def one_alert(self, now):
        alerts = self.alert(now=now)
        self.assertEqual(len(alerts), 1, alerts)
        return alerts[0]

    def test_the_level_2_alert_carries_a_fresh_pilot_packet_note(self):
        now = self.GO + 2 * HEURE + 1
        written = now - 300.0
        self.note_at("packet: prochain créneau", written)
        alert = self.one_alert(now)
        # La cible de `verdict_merge` peut être le p80 de la CI (repli 30 min) :
        # le palier atteint ici est 2 ou 3, les deux couverts par #10016.
        self.assertIn(alert["level"], (2, 3))
        self.assertEqual(alert["packet_note_ts"], round(written, 3))
        modes = alert_briefs.quiet_modes(alert, ["orch"], {}, now=now)
        self.assertIs(modes["orch"]["payload"].get("info"), True)
        self.assertIn("packet", modes["orch"]["reason"])

    def test_an_hour_old_note_lets_the_escalation_wake_again(self):
        now = self.GO + 3 * HEURE + 1
        self.note_at("packet: prochain créneau", now - 2 * HEURE)
        alert = self.one_alert(now)
        self.assertIn(alert["level"], (2, 3))
        self.assertIn("packet_note_ts", alert)
        self.assertEqual(alert_briefs.quiet_modes(alert, ["orch"], {}, now=now), {})

    def test_a_note_from_another_agent_is_not_the_pilots(self):
        now = self.GO + 2 * HEURE + 1
        self.note_at("packet: prochain créneau", now - 300.0, actor="dev1")
        alert = self.one_alert(now)
        self.assertNotIn("packet_note_ts", alert)
        self.assertEqual(alert_briefs.quiet_modes(alert, ["orch"], {}, now=now), {})

    def test_an_ordinary_note_from_the_pilot_is_not_read(self):
        now = self.GO + 2 * HEURE + 1
        self.note_at("prochain créneau, rien à signaler", now - 300.0)
        alert = self.one_alert(now)
        self.assertNotIn("packet_note_ts", alert)


if __name__ == "__main__":
    unittest.main()

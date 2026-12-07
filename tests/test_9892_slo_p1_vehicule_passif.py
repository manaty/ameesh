# SPDX-License-Identifier: AGPL-3.0-only
"""#9892 (décision owner #245453 a) : un P1 en attente de véhicule, sans CI
rouge, part en `info` au niveau 1, sans réveil ni urgence.

Le 05/12, 6 courriers SLO urgents « late by 0 min » sur `review GO → merge`
pour des lots P1 validés déjà dans la file du paquet : le pilote n'a aucun
geste de plus (une CI de paquet à la fois, §11 bis). Toutes les autres étapes
P1 restent immédiates et urgentes, comme les paliers supérieurs.
"""
from __future__ import annotations

import unittest

from ameesh import alert_briefs

from .support import PgTestCase
from .test_3036_alert_liveness import LivenessFixture, _slo

PASSIVE = {"info": True, "urgent": False}


class P1VehicleWaitTest(unittest.TestCase):
    BY_NAME = {"pilot": {"name": "pilot", "team": "ameesh", "lease_live": True},
               "auditeur": {"name": "auditeur", "team": "ameesh", "lease_live": True}}

    def _alert(self, **delta):
        alert = dict(type="slo_breach", level=1, lot=9875, lot_state="validated",
                     step="verdict_merge", agent="ameesh-cx1",
                     critical=True, urgent=True,
                     waiting={"what": "merge"})
        alert.update(delta)
        return alert

    def test_p1_waiting_for_its_vehicle_is_passive_for_every_recipient(self):
        modes = alert_briefs.quiet_modes(self._alert(), ["pilot", "auditeur"],
                                         self.BY_NAME)
        self.assertEqual({name: mode["payload"] for name, mode in modes.items()},
                         {"pilot": PASSIVE, "auditeur": PASSIVE})
        self.assertIn("P1", modes["pilot"]["reason"])

    def test_p1_carried_by_a_packet_without_red_ci_is_passive(self):
        for state in ("running", "pending", "green", "unknown"):
            with self.subTest(state=state):
                alert = self._alert(waiting={"what": "packet", "ci": {"state": state}})
                self.assertEqual(alert_briefs.quiet_payloads(alert, ["pilot"], self.BY_NAME),
                                 {"pilot": PASSIVE})

    def test_red_or_actionable_p1_waits_keep_the_urgent_wake(self):
        for delta in ({"waiting": {"what": "packet", "ci": {"state": "red"}}},
                      {"packet_pr_stale": "open packet PR #7 (integration/x): its CI is red"},
                      {"waiting": {"what": "merge", "candidate": {"owner": "author"}}},
                      {"waiting": {"what": "packet", "packet_missed": {"slot": 1}}},
                      {"waiting": {"what": "merge", "canon": True}},
                      {"waiting": {"what": "packet", "self": True}},
                      {"waiting": {"what": "unblock"}},
                      {"vehicle_exit_ts": 1},
                      {"level": 2},
                      {"level": 3}):
            with self.subTest(delta=delta):
                self.assertEqual(alert_briefs.quiet_modes(
                    self._alert(**delta), ["pilot"], self.BY_NAME), {})

    def test_other_p1_steps_stay_urgent(self):
        for step, state in (("blocked_freeze", "qa"), ("green_verdict", "qa"),
                            ("intake_started", "intake"), ("build_quiet", "build")):
            with self.subTest(step=step):
                alert = self._alert(step=step, lot_state=state, waiting=None)
                self.assertEqual(alert_briefs.quiet_modes(alert, ["pilot"], self.BY_NAME), {})
                self.assertEqual(alert_briefs.wake_reason(alert, "pilot"), "urgent")

    def test_urgent_without_p1_keeps_the_wake(self):
        alert = self._alert(critical=False)
        self.assertEqual(alert_briefs.quiet_modes(alert, ["pilot"], self.BY_NAME), {})

    def test_an_escalated_fallback_still_wakes(self):
        briefs = {"auditeur": "Escalated from level 1 to level 2. SLO breach"}
        self.assertEqual(alert_briefs.quiet_modes(self._alert(), briefs, self.BY_NAME), {})

    def test_the_named_merger_receiving_it_keeps_the_wake(self):
        alert = self._alert(waiting={"what": "merge", "who": "pilot"})
        self.assertEqual(alert_briefs.quiet_modes(alert, ["pilot"], self.BY_NAME), {})


class OrdinaryStalePacketPrTest(unittest.TestCase):
    """#9892 : une PR de paquet rouge ou immobile garde aussi le réveil d'un
    lot ordinaire (le geste est dû au pilote)."""

    def test_ordinary_lot_with_stale_packet_pr_wakes(self):
        alert = dict(type="slo_breach", level=1, lot=1, lot_state="validated",
                     step="verdict_merge", agent="dev1", waiting={"what": "merge"},
                     packet_pr_stale="its CI is red")
        self.assertFalse(alert_briefs.slo_vehicle_wait(alert, "pilot"))


class VehicleRearmTest(LivenessFixture, PgTestCase):
    """#9892 (B cx2) : de bout en bout par `notify`, un P1 servi en passif
    pendant l'attente du véhicule réveille une fois quand l'attente devient
    actionnable au même palier ; un retour au passif puis une nouvelle bascule
    ne refont pas de rafale."""

    def _p1(self, **waiting):
        return _slo(level=1, targets=("assignee",), lot_state="validated",
                    step="verdict_merge", step_label="review GO -> merge",
                    critical=True, urgent=True,
                    waiting=dict({"what": "packet", "ci": {"state": "running"}},
                                 **waiting))

    def _pass(self, notifier, alert):
        self.now += 60.0
        notifier.run_pass(self.db, current=[alert])
        return self.mails("dev1")

    def test_passif_puis_ci_rouge_reveille_une_seule_fois(self):
        notifier = self.notifier()
        passive, red = self._p1(), self._p1(ci={"state": "red"})
        [first] = self._pass(notifier, passive)
        self.assertTrue(first["payload"].get("info"))
        self.assertFalse(first["payload"].get("urgent"))
        self.assertEqual(len(self._pass(notifier, passive)), 1)   # même palier
        mails = self._pass(notifier, red)
        self.assertEqual(len(mails), 2)                            # réarmé
        self.assertFalse(mails[1]["payload"].get("info"))
        self.assertTrue(mails[1]["payload"].get("urgent"))
        [entry] = notifier.state["briefs"].values()
        self.assertEqual(entry["vehicle_passive"], [])
        # bascules suivantes : ni courrier passif ni second réveil
        self.assertEqual(len(self._pass(notifier, passive)), 2)
        self.assertEqual(len(self._pass(notifier, red)), 2)

    def test_pr_de_paquet_immobile_reveille_aussi(self):
        notifier = self.notifier()
        self._pass(notifier, self._p1())
        stale = dict(self._p1(), packet_pr_stale="open packet PR #7: its CI is red")
        mails = self._pass(notifier, stale)
        self.assertEqual(len(mails), 2)
        self.assertTrue(mails[1]["payload"].get("urgent"))

    def test_attente_toujours_passive_ne_redouble_rien(self):
        notifier = self.notifier()
        for _ in range(3):
            mails = self._pass(notifier, self._p1())
        self.assertEqual(len(mails), 1)


if __name__ == "__main__":
    unittest.main()

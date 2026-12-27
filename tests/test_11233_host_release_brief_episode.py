# SPDX-License-Identifier: AGPL-3.0-only
"""#11233 : un échec de libération d'hôte déjà suivi ne réveille la
conception qu'une fois par épisode.

27/12, 00:32Z → 01:00Z : pour la dette d'AG1 (#11217), `host_release_failed`
(busy, DbError) et `host_release_standby_exit_failed` repartaient à
mesh-design à chaque tick de l'adaptateur, en alternance (#268661, #268676,
#268683, #268693…), même génération (62), même époque (68). L'échec de hook
masquait la dette de veille à sa passe, et l'attente posée entre deux échecs
effaçait `release_error_since` : chaque retour était une clé neuve. Attendu :
un brief par (hôte, état, génération, époque, cause, début), puis la relance
de 6 h ou un changement. Revue B (impl-11) : un succès clôt l'épisode ; l'échec
suivant, même de même clé, est briefé aussitôt — le début de l'échec survit à
l'attente entre deux essais, pas au succès.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import alert_briefs, config, exploitation, host_release, release_progress, storage

from tests.support import PgTestCase
from . import test_5203_pause_host_brief as base

SIX_H = alert_briefs.REMIND_AFTER_S
NOW = 1798314191.0


def control(**extra):
    row = dict(host="ameesh-agents-1", mode="returning", claims_open=False,
               generation=62, release_epoch=68, hook_state="draining",
               release_state="draining", standby_exit_failed_ts=NOW - 600,
               release_error_ts=NOW - 30, release_error_since_ts=NOW - 30,
               release_error_state="busy",
               release_error="DbError: server closed the connection (pid 4242)")
    row.update(extra)
    return row


def alerts_of(*controls):
    store = mock.MagicMock()
    store.host_lifecycle.listing.return_value = list(controls)
    cfg = config.Config()
    with mock.patch.object(storage, "of", return_value=store), \
            mock.patch.object(host_release, "_canon_read", return_value=((), False)), \
            mock.patch.object(release_progress, "due_roles", return_value=([], [])):
        return host_release.alerts(cfg, "db", NOW, listing=[],
                                   orchestrators=["pilot"])


class AlertsTest(unittest.TestCase):
    def test_la_dette_de_veille_reste_visible_pendant_l_echec_de_hook(self):
        self.assertEqual(sorted(a["type"] for a in alerts_of(control())),
                         ["host_release_failed", "host_release_standby_exit_failed"])

    def test_cle_stable_d_un_tick_a_l_autre(self):
        first, = [a for a in alerts_of(control()) if a["type"] == "host_release_failed"]
        later, = [a for a in alerts_of(control(
            release_error_ts=NOW,
            release_error="DbError: server closed the connection (pid 5151)"))
            if a["type"] == "host_release_failed"]
        self.assertEqual(first["cause"], "DbError")
        self.assertEqual(exploitation.alert_key(first), exploitation.alert_key(later))

    def test_un_changement_de_cause_ou_de_generation_est_un_episode_neuf(self):
        def key(**extra):
            alert, = [a for a in alerts_of(control(**extra))
                      if a["type"] == "host_release_failed"]
            return exploitation.alert_key(alert)
        base_key = key()
        self.assertNotEqual(key(release_error="exit 7"), base_key)
        self.assertNotEqual(key(generation=63), base_key)
        self.assertNotEqual(key(release_epoch=69), base_key)
        self.assertNotEqual(key(release_error_state="idle-drained"), base_key)

    def test_deux_debuts_dans_la_meme_seconde_sont_deux_episodes(self):
        # B impl-11 #58904: success then failure within the same second.
        def key(start):
            alert, = [a for a in alerts_of(control(release_error_since_ts=start))
                      if a["type"] == "host_release_failed"]
            return exploitation.alert_key(alert)
        self.assertNotEqual(key(NOW + 0.1), key(NOW + 0.4))
        alert, = [a for a in alerts_of(control(standby_exit_failed_ts=NOW + 0.1))
                  if a["type"] == "host_release_standby_exit_failed"]
        later, = [a for a in alerts_of(control(standby_exit_failed_ts=NOW + 0.4))
                  if a["type"] == "host_release_standby_exit_failed"]
        self.assertNotEqual(exploitation.alert_key(alert), exploitation.alert_key(later))


def succeeded():
    # The hook and the standby exit both succeeded: no debt, no alert.
    return alerts_of(control(release_error_ts=None, release_error_since_ts=None,
                             release_error=None, release_error_state=None,
                             standby_exit_failed_ts=None))


class BriefTest(base.PauseBriefTest):
    def alerts(self, tick):
        # The adapter tick alternates a failed hook and a queued wait: the
        # hook failure leaves the pass, then returns with a fresh `since`.
        if tick % 2:
            return alerts_of(control(release_error_ts=None, release_error_since_ts=None,
                                     release_error=None, release_error_state=None))
        return alerts_of(control(release_error_ts=NOW + tick * 300))

    def designers(self):
        # the alert's orchestrators stand for the design role (mesh-design)
        return [r for r in self.recipients() if r == "pilot"]

    def test_une_dette_suivie_ne_fait_qu_un_brief_par_alerte(self):
        for tick in range(0, 60):                        # toutes les 5 min, 5 h
            self.run_briefs(self.alerts(tick), now=NOW + tick * 300)
        self.assertEqual(self.designers(), ["pilot", "pilot"])

    def test_la_relance_de_six_heures_part(self):
        self.run_briefs(self.alerts(0), now=NOW)
        self.run_briefs(self.alerts(0), now=NOW + SIX_H + 1)
        self.assertEqual(self.designers(), ["pilot"] * 4)

    def test_une_nouvelle_cause_rebriefe(self):
        self.run_briefs(self.alerts(0), now=NOW)
        self.run_briefs(alerts_of(control(release_error="exit 7")), now=NOW + 300)
        self.assertEqual(self.designers(), ["pilot"] * 3)


    def test_un_succes_puis_le_meme_echec_rebriefe(self):
        self.run_briefs(self.alerts(0), now=NOW)
        self.run_briefs(succeeded(), now=NOW + 300)
        # Same state, generation, epoch and cause: a new episode all the same.
        self.run_briefs(alerts_of(control(
            release_error_ts=NOW + 600, release_error_since_ts=NOW + 600,
            standby_exit_failed_ts=NOW + 600)), now=NOW + 600)
        self.assertEqual(self.designers(), ["pilot"] * 4)


class EpisodeStartTest(PgTestCase):
    """The failure start survives the wait between two retries, not a success."""
    STATE = "idle-drained"

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM host_lifecycle")
        self.api = storage.of(self.db).host_lifecycle
        self.api.drain("vm", actor="human:op", close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET hook_state='draining' WHERE host='vm'")

    def attempt(self):
        # The scanner's claim (`begin_transition`) without its pacing gates:
        # it keeps a wait of the same state and clears the wait of another.
        self.db.execute(
            "UPDATE host_lifecycle SET hook_attempt_at=clock_timestamp(),"
            "hook_attempt_state=%s,hook_attempt_generation=generation,"
            "hook_attempt_epoch=release_epoch,"
            "hook_wait_at=CASE WHEN hook_wait_state IS NOT DISTINCT FROM %s "
            "                  THEN hook_wait_at END,"
            "hook_wait_state=CASE WHEN hook_wait_state IS NOT DISTINCT FROM %s "
            "                     THEN hook_wait_state END WHERE host='vm'",
            (self.STATE, self.STATE, self.STATE))
        control = self.api.get("vm")
        return dict(generation=control["generation"], release_epoch=control["release_epoch"])

    def failure(self):
        wave = self.attempt()
        self.api.finish_transition("vm", wave["generation"], self.STATE,
                                   release_epoch=wave["release_epoch"], actor="worker", detail={},
                                   error="DbError: closed (pid 1)")
        return self.api.get("vm")["release_error_since_ts"]

    def wait(self):
        wave = self.attempt()
        self.api.wait_transition("vm", wave["generation"], self.STATE,
                                 release_epoch=wave["release_epoch"], actor="worker", detail={})

    def test_l_attente_garde_le_debut_le_succes_le_clot(self):
        start = self.failure()
        self.assertIsNotNone(start)
        self.wait()
        self.assertIsNone(self.api.get("vm")["release_error"])
        self.assertEqual(self.failure(), start)
        wave = self.attempt()
        self.api.finish_transition("vm", wave["generation"], self.STATE,
                                   release_epoch=wave["release_epoch"], actor="worker", detail={})
        self.assertIsNone(self.api.get("vm")["release_error_since_ts"])
        self.db.execute("UPDATE host_lifecycle SET hook_state='draining' WHERE host='vm'")
        self.assertGreater(self.failure(), start)

    def test_deux_attentes_consecutives_gardent_le_debut(self):
        # B impl-11 #58891: failure → wait → wait → failure is one episode.
        start = self.failure()
        self.wait()
        self.wait()
        self.assertEqual(self.api.get("vm")["release_error_since_ts"], start)
        self.assertEqual(self.failure(), start)

    def test_l_attente_d_un_autre_etat_apres_une_attente_clot_l_episode(self):
        self.failure()
        self.wait()
        self.STATE = "draining"
        self.wait()
        self.assertIsNone(self.api.get("vm")["release_error_since_ts"])

    def test_l_echec_d_un_autre_etat_ouvre_son_episode(self):
        # B qa-01 #58896: failure(A) → wait(A) → failure(B) → failure(A).
        start = self.failure()
        self.wait()
        self.STATE = "draining"
        other = self.failure()
        self.assertGreater(other, start)
        self.STATE = "idle-drained"
        again = self.failure()
        self.assertGreater(again, other)
        # Same state, generation, epoch and cause as the first failure: the
        # alert identity still differs, at the precision the alert keeps.
        self.assertNotEqual(round(again, 3), round(start, 3))

    def test_l_attente_d_un_autre_etat_clot_l_episode(self):
        self.failure()
        self.STATE = "draining"
        self.wait()
        self.assertIsNone(self.api.get("vm")["release_error_since_ts"])


if __name__ == "__main__":
    unittest.main()

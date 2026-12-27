# SPDX-License-Identifier: AGPL-3.0-only
"""#11233 : un échec de libération d'hôte déjà suivi ne réveille la
conception qu'une fois par épisode.

27/12, 00:32Z → 01:00Z : pour la dette d'AG1 (#11217), `host_release_failed`
(busy, DbError) et `host_release_standby_exit_failed` repartaient à
mesh-design à chaque tick de l'adaptateur, en alternance (#268661, #268676,
#268683, #268693…), même génération (62), même époque (68). L'échec de hook
masquait la dette de veille à sa passe, et l'attente posée entre deux échecs
effaçait `release_error_since` : chaque retour était une clé neuve. Attendu :
un brief par (hôte, état, génération, époque, cause), puis la relance de 6 h
ou un changement.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import alert_briefs, config, exploitation, host_release, release_progress, storage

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
            release_error_ts=NOW, release_error_since_ts=NOW,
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


class BriefTest(base.PauseBriefTest):
    def alerts(self, tick):
        # The adapter tick alternates a failed hook and a queued wait: the
        # hook failure leaves the pass, then returns with a fresh `since`.
        if tick % 2:
            return alerts_of(control(release_error_ts=None, release_error_since_ts=None,
                                     release_error=None, release_error_state=None))
        return alerts_of(control(release_error_ts=NOW + tick * 300,
                                 release_error_since_ts=NOW + tick * 300))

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


if __name__ == "__main__":
    unittest.main()

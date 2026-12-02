# SPDX-License-Identifier: AGPL-3.0-only
"""#9694 : la réserve inoccupée d'un hôte ne refait pas briefer à chaque retour.

`host_idle_reserved` sur ameesh-agents-3 quittait une passe puis revenait ;
chaque retour refaisait un brief neuf (#242023 → #242039, 02/12 21:03-21:08Z,
un par minute, CPU 1,15 → 1,81). Même garde que #3236/#5203/#6556 : un brief
par épisode, une relance à 6 h. Un run déclaré (travail invité d'un hôte
prêteur) n'est pas une réserve inoccupée : la libération le refuse.
"""
from __future__ import annotations

import unittest

from ameesh import alert_briefs, host_capacity_alerts

from . import test_5203_pause_host_brief as base

SIX_H = alert_briefs.REMIND_AFTER_S
NOW = 10000


def idle_alert(cpu=1.15):
    return dict(type="host_idle_reserved", agent=None, since=NOW - 2000,
                value=2000, threshold=1800, host="ameesh-agents-3",
                agents=["dev"], orchestrators=["pilot"],
                detail="Host ameesh-agents-3 idle with reserved capacity: "
                       "used CPU %g" % cpu)


class IdleReservedBriefTest(base.PauseBriefTest):
    def test_une_reserve_qui_oscille_ne_fait_qu_un_brief(self):
        self.run_briefs([idle_alert()], now=NOW)
        for step in range(1, 300):                      # chaque minute, 5 h
            now = NOW + step * 60
            self.run_briefs([] if step % 2 else [idle_alert(1 + step / 100)],
                            now=now)
        self.assertEqual(self.recipients(), ["auditeur", "pilot"])

    def test_la_relance_de_six_heures_part(self):
        self.run_briefs([idle_alert()], now=NOW)
        self.run_briefs([], now=NOW + 60)
        self.run_briefs([idle_alert()], now=NOW + 120)
        self.run_briefs([idle_alert()], now=NOW + SIX_H + 1)
        self.assertEqual(self.recipients(), ["auditeur", "auditeur", "pilot", "pilot"])

    def test_un_retour_apres_six_heures_d_absence_est_rebriefe(self):
        self.run_briefs([idle_alert()], now=NOW)
        self.run_briefs([], now=NOW + SIX_H + 1)
        self.run_briefs([idle_alert()], now=NOW + SIX_H + 60)
        self.assertEqual(self.recipients(), ["auditeur", "auditeur", "pilot", "pilot"])


class DeclaredRunTest(unittest.TestCase):
    def footprint(self, **extra):
        return dict(dict(state='idle', capacity='burst', idle_since=NOW - 2000,
                         reserved_cpu=8, reserved_mem_bytes=16000, used_cpu=1.2,
                         used_mem_bytes=1000, active_turns=0, leases=0, runs=0,
                         runs_source='runs_interface: guest (Host card)',
                         cost_eur_h=0.2, unknown=[]), **extra)

    def project(self, fps, **kw):
        return host_capacity_alerts.project(
            fps, [dict(name='dev', host='ameesh-agents-3')], now=NOW,
            orchestrators=['pilot'], **kw)

    def test_un_run_invite_declare_n_est_pas_une_reserve_inoccupee(self):
        self.assertEqual(self.project({'ameesh-agents-3': self.footprint(runs=1)}), [])
        alert, = self.project({'ameesh-agents-3': self.footprint()})
        self.assertEqual(alert['type'], 'host_idle_reserved')

    def test_un_run_declare_ne_compte_pas_dans_la_base_surdimensionnee(self):
        fps = {'a': self.footprint(capacity='baseline'),
               'b': self.footprint(capacity='baseline'),
               'c': self.footprint(capacity='baseline', runs=2)}
        self.assertEqual(self.project(fps, baseline_hosts=2), [])


if __name__ == "__main__":
    unittest.main()

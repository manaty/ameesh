# SPDX-License-Identifier: AGPL-3.0-only
"""#9694 : la réserve inoccupée d'un hôte ne refait pas briefer à chaque retour.

`host_idle_reserved` sur ameesh-agents-3 quittait une passe puis revenait ;
chaque retour refaisait un brief neuf (#242023 → #242039, 02/12 21:03-21:08Z,
un par minute, CPU 1,15 → 1,81). Même garde que #3236/#5203/#6556 : un brief
par épisode, une relance à 6 h. Un run déclaré (travail invité d'un hôte
prêteur) n'est pas une réserve inoccupée : la libération le refuse. Un lot
ouvert d'un agent placé (en relecture, en attente) laisse l'hôte « idle »
mais `ameesh host drain` le refuse (`release_check`, #8384) : aucune
proposition de vidange tant que ce refus dure, même quand le run est fini.
#9797 : la passe lit la même file de reprise que la vidange (`due`, #9696) ;
un hôte aux seuls lots `validated` est alerté, la vidange l'acceptant.
"""
from __future__ import annotations

import unittest

from unittest import mock

from ameesh import alert_briefs, config, host_capacity_alerts, host_idle, storage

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



class DrainRefusedTest(unittest.TestCase):
    """La passe d'alerte suit le refus effectif de `ameesh host drain`."""
    HOST = 'ameesh-agents-3'

    def footprint(self, runs):
        return DeclaredRunTest.footprint(self, runs=runs)

    def pass_(self, runs, lots, due=None):
        store = mock.MagicMock()
        # #9797: the resume queue of `dev` (`author_due_lots`); by default
        # every open lot still owes it a gesture.
        store.lot_sessions.actionable.return_value = lots if due is None else due
        store.host_lifecycle.listing.return_value = [dict(
            host=self.HOST, mode='available', release_state='busy',
            hook_state='busy', claims_open=True)]
        store.operations.open_lots_activity.return_value = lots
        listing = [dict(name='dev', host=self.HOST, mode='execute')]
        reading = dict(sampled_ts=NOW, turns_in_progress=0,
                       cgroup={'limits_readable': True})
        with mock.patch.object(storage, 'of', return_value=store), \
                mock.patch.object(host_idle, 'snapshot',
                                  return_value={self.HOST: self.footprint(runs)}):
            out = host_capacity_alerts.alerts(config.Config(), 'db', listing, NOW,
                                              canons=[], readings={self.HOST: reading})
        store.host_lifecycle.drain.assert_not_called()
        return [a['type'] for a in out]

    def test_run_fini_mais_vidange_toujours_refusee_reste_muet(self):
        waiting = [dict(id=9694, state='qa', assignee='dev', title='relecture')]
        self.assertEqual(self.pass_(1, waiting), [])        # run invité déclaré
        self.assertEqual(self.pass_(0, waiting), [])        # run fini, refus persistant
        self.assertEqual(self.pass_(0, []), ['host_idle_reserved'])  # refus levé

    def test_un_lot_clos_ne_refuse_pas(self):
        done = [dict(id=1, state='closed', assignee='dev', title='fait')]
        self.assertEqual(self.pass_(0, done), ['host_idle_reserved'])

    def test_un_lot_d_un_autre_hote_ne_refuse_pas(self):
        other = [dict(id=2, state='qa', assignee='ailleurs', title='autre')]
        self.assertEqual(self.pass_(0, other), ['host_idle_reserved'])

    def test_hote_aux_seuls_lots_validated_est_alerte(self):
        # #9797: `host drain` accepts a host whose lots only wait for their
        # packet (#9696); the alert reads the same `due` map, it speaks.
        validated = [dict(id=9797, state='validated', assignee='dev', title='paquet')]
        self.assertEqual(self.pass_(0, validated, due=[]), ['host_idle_reserved'])
        self.assertEqual(self.pass_(0, validated), [])      # geste dû : refus

    def test_file_de_reprise_illisible_retient(self):
        # Doubt on the resume queue: every open lot holds, as for the drain.
        store = mock.MagicMock()
        store.operations.open_lots_activity.return_value = [
            dict(id=3, state='validated', assignee='dev', title='paquet')]
        store.lot_sessions.actionable.side_effect = RuntimeError('db')
        listing = [dict(name='dev', host=self.HOST, mode='execute')]
        with mock.patch.object(storage, 'of', return_value=store):
            self.assertEqual(host_capacity_alerts._drain_refused(
                'db', {self.HOST: self.footprint(0)}, listing, []), {self.HOST: [3]})

    def test_liste_des_lots_illisible_garde_l_alerte(self):
        store = mock.MagicMock()
        store.operations.open_lots_activity.side_effect = RuntimeError('db')
        with mock.patch.object(storage, 'of', return_value=store):
            self.assertEqual(host_capacity_alerts._drain_refused(
                'db', {self.HOST: self.footprint(0)}, [], []), {})


if __name__ == "__main__":
    unittest.main()

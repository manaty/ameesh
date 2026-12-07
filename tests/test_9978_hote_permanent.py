# SPDX-License-Identifier: AGPL-3.0-only
"""#9978 : un hôte en veille permanente ne réveille pas pour sa propre réserve.

AG3 déclare `lifecycle_hook` et `runs_interface: guest` (#8418) : le scanner
la retire seul après `idle_after_s` de repos prouvé. L'alerte
`host_idle_reserved` la signalait pourtant toutes les quelques heures
(06-07/12), en proposant un drainage que le scanner allait faire, sans geste
utile. Un hôte dont le hook est déclaré (mode permanent) ne l'émet plus. Un
hôte baseline au repos n'a pas de geste non plus : le constat de coût d'une
VM encore vue running reste, en information sans réveil. Le mode est lu comme
le scanner le lit (#8443) : configuration de l'hôte, puis sa carte ; la
configuration globale d'un autre hôte ne dit rien de celui-ci.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import alert_briefs, config, host_capacity_alerts, host_idle, storage

NOW = 10000
HOOK = "@ameesh-python -m ameesh.vm_adapter request"


def card(host="ameesh-agents-3", hook=None):
    return NS(title=host,
              policy=NS(lifecycle_hook=hook if hook is not None else ""),
              fiche=NS(data={}))


def footprint(**extra):
    return dict(dict(state='idle', capacity='burst', idle_since=NOW - 2000,
                     reserved_cpu=8, reserved_mem_bytes=16000, used_cpu=0.1,
                     used_mem_bytes=1000, active_turns=0, leases=0, runs=0,
                     runs_source='runs_interface: guest (Host card)',
                     cost_eur_h=0.2, unknown=[]), **extra)


def reading():
    return dict(sampled_ts=NOW, turns_in_progress=0,
                cgroup={'container': False, 'limits_readable': True})


class ProjectTest(unittest.TestCase):
    def project(self, hosts=None, **kw):
        return host_capacity_alerts.project(
            hosts or {'ag3': footprint()}, [dict(name='worker', host='ag3')],
            now=NOW, orchestrators=['pilot'], **kw)

    def test_un_hote_permanent_au_repos_n_emet_pas_l_alerte(self):
        self.assertEqual(self.project(permanent_hosts={'ag3'}), [])
        # witness: the same rest without the hook still needs the gesture.
        alert, = self.project()
        self.assertEqual((alert['type'], alert['host']), ('host_idle_reserved', 'ag3'))

    def test_la_base_surdimensionnee_garde_son_sujet(self):
        # The alert's subject is the size of the baseline, not one host's
        # withdrawal: a permanent host still counts there.
        fps = {'a': footprint(capacity='baseline'),
               'b': footprint(capacity='baseline'),
               'ag3': footprint()}
        alert, = self.project(fps, baseline_hosts=2, permanent_hosts={'ag3'})
        self.assertEqual(alert['type'], 'baseline_oversized')
        self.assertEqual(alert['hosts'], ['a', 'ag3', 'b'])
        self.assertEqual(alert['burst_candidates'], ['ag3'])

    def test_une_vm_baseline_sans_hook_reste_un_signal_sans_reveil(self):
        # #9978 : un hôte baseline au repos n'a pas de geste de drainage. Le
        # constat de coût (VM encore vue running) reste, en information sans
        # réveil ; il n'emprunte pas la voie actionnable de l'alerte.
        fps = {'base': footprint(capacity='baseline')}
        alert, = self.project(fps, provider_running={'base'})
        self.assertEqual((alert['type'], alert['host']), ('host_idle_reserved', 'base'))
        self.assertTrue(alert.get('informational'))
        self.assertIn('VM base observed running', alert['detail'])
        names = {'pilot': 'capacity', 'audit': 'capacity'}
        by_name = {name: {'name': name, 'lease_live': True} for name in names}
        modes = alert_briefs.quiet_modes(alert, names, by_name)
        self.assertEqual(set(modes), set(names))
        for decision in modes.values():
            self.assertTrue(decision['payload'].get('info'))
            self.assertNotIn('cc', decision['payload'])
        # A host declared permanent is silent even for this cost signal.
        self.assertEqual(self.project(fps, provider_running={'base'},
                                      permanent_hosts={'base'}), [])

    def test_un_hote_burst_garde_la_voie_actionnable(self):
        alert, = self.project({'burst': footprint()})
        self.assertFalse(alert.get('informational'))
        self.assertIn('propose drainage', alert['detail'])


class AlertsTest(unittest.TestCase):
    """`alerts()` reads the hook exactly as the host's own scanner does."""

    HOST = 'ameesh-agents-3'

    def pass_(self, cfg=None, *, hooks=(HOOK,), canons=None, host=None):
        host = host or self.HOST
        cfg = cfg or config.Config()
        canons = ([NS(hosts=[card(host, hook) for hook in hooks])]
                  if canons is None else canons)
        store = mock.MagicMock()
        store.host_lifecycle.listing.return_value = [dict(
            host=host, mode='available', release_state='busy',
            hook_state='busy', claims_open=True)]
        store.operations.open_lots_activity.return_value = []
        store.lot_sessions.actionable.return_value = []
        listing = [dict(name='worker', host=host, mode='execute')]
        with mock.patch.object(storage, 'of', return_value=store), \
                mock.patch.object(host_idle, 'snapshot',
                                  return_value={host: footprint()}):
            return host_capacity_alerts.alerts(
                cfg, 'db', listing, NOW, canons=canons,
                readings={host: reading()})

    def test_le_hook_de_la_carte_silencie_l_alerte(self):
        self.assertEqual(self.pass_(), [])

    def test_sans_hook_la_meme_reserve_est_signalee(self):
        alert, = self.pass_(hooks=())
        self.assertEqual((alert['type'], alert['host']), ('host_idle_reserved', self.HOST))

    def test_le_hook_de_l_hote_lui_meme_en_configuration_globale_compte(self):
        cfg = config.Config(host=self.HOST, lifecycle_hook=HOOK)
        self.assertEqual(self.pass_(cfg, hooks=()), [])

    def test_le_hook_global_d_un_autre_hote_ne_compte_pas(self):
        # #8443: the reader's global hook makes the reader withdrawable, not
        # this host. AG3 would then be alerted although its scanner has no
        # hook, and the proposed drain would be refused.
        cfg = config.Config(host='ameesh-agents-1', lifecycle_hook=HOOK)
        alert, = self.pass_(cfg, hooks=())
        self.assertEqual((alert['type'], alert['host']), ('host_idle_reserved', self.HOST))

    def test_la_configuration_par_hote_compte(self):
        cfg = config.Config(host='ameesh-agents-1',
                            lifecycle_hooks={self.HOST: HOOK})
        self.assertEqual(self.pass_(cfg, hooks=()), [])

    def test_deux_cartes_contradictoires_ne_prouvent_pas_le_mode_permanent(self):
        # `hook_for` refuses to choose; the scanner refuses the drain too, so
        # the alert (which asks for a gesture) stays.
        alert, = self.pass_(hooks=(HOOK, HOOK + " --other"))
        self.assertEqual((alert['type'], alert['host']), ('host_idle_reserved', self.HOST))


if __name__ == '__main__':
    unittest.main()

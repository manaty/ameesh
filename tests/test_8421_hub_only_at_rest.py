# SPDX-License-Identifier: AGPL-3.0-only
"""#8421 (tranche 4 de #8029) : hub seul au repos.

Décision owner du 21/11 23:01Z, consignée sur #8026 : au repos, seul le hub `manaty-mesh-1`
reste allumé. Une carte Host `capacity: services` (#8030) porte cette base
toujours allumée : elle prend la place du détenteur élu et de sa réserve,
qui peuvent dormir et être réveillés par l'adaptateur (#8028). Sans carte
`services`, l'ancienne garde (détenteur + première réserve prête) reste.
"""
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from ameesh import (config, host_capacity_alerts, host_idle, host_release,
                    storage, vm_adapter as vm)

NOW = 10000


def card(name, **data):
    """A Host card as `canon.load` exposes it to `host_idle`."""
    return NS(title=name, policy=None, fiche=NS(data=data))


def reading():
    return dict(sampled_ts=NOW, turns_in_progress=0, cpu_count=8,
                mem_total_bytes=16000, mem_available_bytes=12000,
                app_cpu=0.25,
                cgroup={'container': False, 'limits_readable': True})


def role():
    return {'holder': 'ag2',
            'candidates': [{'host': 'ag2', 'ready': True},
                           {'host': 'ag1', 'ready': True}]}


class GuardTest(unittest.TestCase):
    def test_service_host_takes_the_elected_guard_place(self):
        self.assertEqual(host_idle.elected_guard(role(), set()), {'ag2', 'ag1'})
        self.assertEqual(host_idle.elected_guard(role(), {'hub'}), {'hub'})
        self.assertEqual(host_idle.elected_guard(
            {'holder': None, 'candidates': []}, set()), set())
        # The holder is not its own reserve.
        self.assertEqual(host_idle.elected_guard(
            {'holder': 'ag2', 'candidates': [{'host': 'ag2', 'ready': True}]},
            set()), {'ag2'})
        # A candidate that is not ready is no reserve.
        self.assertEqual(host_idle.elected_guard(
            {'holder': 'ag2', 'candidates': [
                {'host': 'ag2', 'ready': True},
                {'host': 'ag1', 'ready': False}]}, set()), {'ag2'})

    def test_service_hosts_reads_only_capacity_services_cards(self):
        canons = [NS(hosts=[card('hub', capacity='services'),
                            card('ag1', capacity='burst'),
                            card('ag2', capacity='baseline')])]
        self.assertEqual(host_idle.service_hosts(canons), {'hub'})
        self.assertEqual(host_idle.service_hosts([]), set())
        # A host card that does not declare the class is not a service host.
        self.assertEqual(host_idle.service_hosts(
            [NS(hosts=[card('hub', capacity='baseline')])]), set())

    def test_capacities_keep_services_out_of_the_baseline(self):
        canons = [NS(hosts=[card('hub', capacity='services'),
                            card('ag1', capacity='burst'),
                            card('ag2', capacity='burst')])]
        caps, _ = host_idle.capacities(canons, ['hub', 'ag1', 'ag2'],
                                       protected=['ag2'], baseline_hosts=0)
        self.assertEqual(caps, {'hub': 'services', 'ag1': 'burst',
                                'ag2': 'burst'})


    def test_services_card_does_not_bypass_a_missing_lifecycle_hook(self):
        # mesh-design, 29/11: a holder on a host without the scanner hook is
        # never drained, by construction (no hook, no `_auto_drain`). The
        # services card lifts the guard, not that condition.
        fp = dict(state='idle', capacity='burst', baseline_guard=False,
                  unknown=[], runs=0, runs_source='host measure')
        self.assertEqual(host_release.auto_drain_blocker(fp, None, hook=''),
                         'no lifecycle hook')


class SnapshotTest(unittest.TestCase):
    def snapshot(self, canons):
        store = mock.MagicMock()
        store.operations.listing.return_value = []
        store.hosts.since.return_value = [
            dict(reading(), sampled_ts=t) for t in range(7600, NOW + 1, 60)]
        cfg = config.Config(resource_interval=60)
        with mock.patch.object(storage, 'of', return_value=store), \
                mock.patch('ameesh.host_lifecycle.critical_names',
                           return_value={'auditeur'}), \
                mock.patch('ameesh.election.status', return_value=role()):
            out = host_idle.snapshot(cfg, 'db', canons,
                                     {host: reading() for host in ('hub', 'ag1',
                                                                   'ag2')},
                                     guards=True, now=NOW)
        return out

    def test_services_hub_lifts_the_guard_on_the_elected_burst_host(self):
        out = self.snapshot([NS(hosts=[card('hub', capacity='services'),
                                      card('ag1', capacity='burst'),
                                      card('ag2', capacity='burst')])])
        self.assertEqual(out['hub']['capacity'], 'services')
        self.assertEqual(out['ag2']['capacity'], 'burst')
        self.assertFalse(out['ag2']['baseline_guard'])
        self.assertEqual(out['ag1']['capacity'], 'burst')
        self.assertFalse(out['ag1']['baseline_guard'])

    def test_without_the_hub_the_elected_host_and_its_reserve_stay_guarded(self):
        out = self.snapshot([NS(hosts=[card('ag1', capacity='burst'),
                                      card('ag2', capacity='burst')])])
        self.assertEqual(out['ag2']['capacity'], 'burst')
        self.assertTrue(out['ag2']['baseline_guard'])
        self.assertTrue(out['ag1']['baseline_guard'])


class StopEvidenceTest(unittest.TestCase):
    """The adapter revalidates the same guard at effect time."""

    def footprint(self):
        return dict(capacity='burst', unknown=[], state='idle', runs=0,
                    runs_source='host measure')

    def stop(self, canons):
        store = mock.Mock()
        store.operations.listing.return_value = []
        with mock.patch('ameesh.vm_adapter.host_release._canon_read',
                        return_value=(canons, False)), \
                mock.patch('ameesh.vm_adapter.storage.of', return_value=store), \
                mock.patch('ameesh.vm_adapter.host_idle.snapshot',
                           return_value={'ag2': self.footprint()}), \
                mock.patch('ameesh.vm_adapter.host_lifecycle.critical_names',
                           return_value=['auditeur']), \
                mock.patch('ameesh.vm_adapter.election.status',
                           return_value=role()), \
                mock.patch('ameesh.vm_adapter.host_release.ci_wake_evidence',
                           return_value=None), \
                mock.patch('ameesh.vm_adapter.host_release.release_blocker',
                           return_value=None):
            return vm.stop_evidence(config.Config(), mock.Mock(), 'ag2', {},
                                    now=NOW)

    def test_services_hub_lets_the_elected_burst_host_stop(self):
        out = self.stop([NS(hosts=[card('hub', capacity='services')])])
        self.assertEqual(out['state'], 'idle')

    def test_the_guard_still_refuses_without_a_services_card(self):
        with self.assertRaisesRegex(vm.Refused, 'reserve protected'):
            self.stop([NS(hosts=[card('ag1', capacity='burst')])])


class AlertTest(unittest.TestCase):
    def test_zero_baseline_does_not_raise_a_degenerate_oversized_alert(self):
        # #8421: with no baseline host, `host_idle_reserved` names the idle
        # burst host; `baseline_oversized` (threshold 0) would fire on every
        # single idle host and suggest a reclassification that has no object.
        fp = dict(state='idle', capacity='burst', idle_since=7000, unknown=[],
                  reserved_cpu=8, reserved_mem_bytes=16000, used_cpu=0.1,
                  used_mem_bytes=1000, active_turns=0, leases=0, runs=0,
                  runs_source='aucune interface de déclaration',
                  cost_eur_h=0.08)
        out = host_capacity_alerts.project({'ag1': fp}, [], now=NOW,
                                           idle_after_s=1800, baseline_hosts=0)
        self.assertEqual([alert['type'] for alert in out],
                         ['host_idle_reserved'])


class ConfigTest(unittest.TestCase):
    def test_no_agent_baseline_by_default_and_zero_is_a_value(self):
        self.assertEqual(config.Config().baseline_hosts, 0)
        self.assertEqual(config._as_bounded_non_negative('0', 0), 0)
        self.assertEqual(config._as_bounded_non_negative('3', 0), 3)
        for value in ('-1', 'nan', 'inf', 'garbage'):
            self.assertEqual(config._as_bounded_non_negative(value, 0), 0)


if __name__ == '__main__':
    unittest.main()

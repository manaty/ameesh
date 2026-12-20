# SPDX-License-Identifier: AGPL-3.0-only
"""#8029 : une route épuisée raccourcit le repos d'un hôte avant l'arrêt.

Le canon déclare `veille.repos_epuise_s` (`processus/mecanique.yaml`). Quand
tous les projets servis par un hôte burst ont une route épuisée et qu'aucun
lot démarrable ne les attend (canon §4), ce repos remplace le repos ordinaire
(`idle_after_s`) pour le verdict de repos, le retrait automatique et
l'hystérésis de l'adaptateur VM. Les gardes ne changent pas ; tout doute
garde le repos ordinaire. Bloc absent : rien ne change.
"""
from __future__ import annotations

import types
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import file_decoupage, host_idle, host_release, mechanics
from ameesh import vm_adapter as vm

from tests import test_5925_vm_adapter as adapter_tests
from tests.test_l1616_mechanics import MECHANICS

NOW = 10000
REST = 600


class MechanicsTest(unittest.TestCase):
    def test_absent_block_keeps_the_ordinary_rest(self):
        doc = mechanics.compile_document(MECHANICS)
        self.assertIsNone(doc.veille_repos_epuise_s)
        self.assertNotIn("veille", doc.to_dict())

    def test_declared_rest_is_compiled(self):
        doc = mechanics.compile_document(MECHANICS + "veille:\n  repos_epuise_s: 600\n")
        self.assertEqual(doc.veille_repos_epuise_s, 600)
        self.assertEqual(doc.to_dict()["veille"], {"repos_epuise_s": 600})

    def test_malformed_block_is_refused(self):
        for block in ("veille: {}\n", "veille:\n  repos_epuise_s: 0\n",
                      "veille:\n  repos_epuise_s: dix\n",
                      "veille:\n  repos_epuise_s: 600\n  autre: 1\n", "veille: 600\n"):
            with self.subTest(block=block), self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(MECHANICS + block)


class ProjectTest(unittest.TestCase):
    def reading(self, **extra):
        return dict(dict(sampled_ts=NOW, turns_in_progress=0, cpu_count=8,
                         mem_total_bytes=16000, mem_available_bytes=12000,
                         app_cpu=0.25, cgroup={'container': False, 'limits_readable': True}),
                    **extra)

    def project(self, *, quiet_s, lots=(), **kw):
        agent = dict(name='worker', host='vm', status='idle', lease_live=True,
                     actionable_lots=0, unread=0, status_since_ts=NOW - quiet_s,
                     last_turn_ts=NOW - quiet_s)
        history = [self.reading(sampled_ts=t) for t in range(NOW - quiet_s, NOW + 1, 60)]
        return host_idle.project(self.reading(), history, [agent], list(lots), now=NOW,
                                 idle_after_s=1800, **kw)

    def test_shorter_rest_makes_the_host_idle_sooner(self):
        self.assertEqual(self.project(quiet_s=REST + 60)['state'], 'busy')
        out = self.project(quiet_s=REST + 60, rest_after_s=REST)
        self.assertEqual(out['state'], 'idle')
        self.assertEqual(out['idle_after_s'], REST)
        self.assertEqual(self.project(quiet_s=REST - 60, rest_after_s=REST)['state'], 'busy')

    def test_a_longer_rest_never_lengthens_the_ordinary_one(self):
        out = self.project(quiet_s=1860, rest_after_s=3600)
        self.assertEqual(out['state'], 'idle')
        self.assertEqual(out['idle_after_s'], 1800)

    def test_scheduled_wake_keeps_the_ordinary_horizon(self):
        lots = [dict(state='blocked', wake_ts=NOW + 1200)]
        self.assertEqual(self.project(quiet_s=REST + 60, rest_after_s=REST,
                                      lots=lots)['state'], 'busy')


class ExhaustedRestTest(unittest.TestCase):
    def rest(self, members=None, *, startable=(), exhausted=None, value=REST,
             canon_error=False):
        members = ([dict(name='a', projects=['ameesh']), dict(name='b', projects=['nexlink'])]
                   if members is None else members)
        configured = (mock.patch.object(mechanics, 'configured',
                                        side_effect=mechanics.MechanicsError('x'))
                      if canon_error else
                      mock.patch.object(mechanics, 'configured',
                                        return_value=NS(veille_repos_epuise_s=value)))
        with configured, mock.patch.object(
                file_decoupage, 'exhausted_projects',
                return_value={'ameesh', 'nexlink'} if exhausted is None else exhausted):
            return host_idle.exhausted_rest(
                None, None, members,
                lambda: None if startable is None else list(startable))

    def test_every_served_project_exhausted_and_nothing_waiting(self):
        self.assertEqual(self.rest(), REST)
        # a startable lot of a project this host does not serve changes nothing
        self.assertEqual(self.rest(startable=[dict(id=1, app='utc')]), REST)

    def test_a_waiting_lot_is_no_exhaustion(self):
        self.assertIsNone(self.rest(startable=[dict(id=1, app='nexlink')]))
        # a lot with no known project may be for any of them
        self.assertIsNone(self.rest(startable=[dict(id=1)]))

    def test_one_open_roadmap_keeps_the_ordinary_rest(self):
        self.assertIsNone(self.rest(exhausted={'ameesh'}))

    def test_doubt_keeps_the_ordinary_rest(self):
        self.assertIsNone(self.rest(startable=None))
        self.assertIsNone(self.rest(exhausted=set()))
        with mock.patch.object(mechanics, 'configured',
                               return_value=NS(veille_repos_epuise_s=REST)), \
                mock.patch.object(file_decoupage, 'exhausted_projects', return_value=None):
            self.assertIsNone(host_idle.exhausted_rest(
                None, None, [dict(name='a', projects=['ameesh'])], lambda: []))
        self.assertIsNone(self.rest(canon_error=True))
        self.assertIsNone(self.rest(members=[]))
        self.assertIsNone(self.rest(members=[dict(name='a', projects=['ameesh']),
                                             dict(name='x', projects=[])]))

    def test_absent_canon_block_keeps_the_ordinary_rest(self):
        self.assertIsNone(self.rest(value=None))


class ExhaustedProjectsTest(unittest.TestCase):
    def test_same_rule_as_the_alert(self):
        notes = {1: [dict(note='roadmap: épuisée ameesh', created_ts=1)],
                 2: [dict(note='roadmap: épuisée nexlink', created_ts=1),
                     dict(note='roadmap: rouverte nexlink', created_ts=2)]}
        splits = {'ameesh': {'id': 1}, 'nexlink': {'id': 2}, 'utc': None}
        with mock.patch.object(file_decoupage, '_open_split',
                               side_effect=lambda db, p: splits[p]), \
                mock.patch.object(file_decoupage, 'roadmap_notes',
                                  side_effect=lambda db, i: notes[i]):
            self.assertEqual(file_decoupage.exhausted_projects(
                None, ['ameesh', 'nexlink', 'utc']), {'ameesh'})

    def test_unreadable_split_is_no_verdict(self):
        with mock.patch.object(file_decoupage, '_open_split', side_effect=RuntimeError):
            self.assertIsNone(file_decoupage.exhausted_projects(None, ['ameesh']))


class StartableStrictTest(unittest.TestCase):
    def test_strict_read_raises_instead_of_an_empty_list(self):
        with mock.patch('ameesh.sous_utilisation.waiting_project_lots',
                        side_effect=RuntimeError):
            self.assertEqual(host_release.startable_unassigned_lots(None, [dict(id=1)]), [])
            with self.assertRaises(RuntimeError):
                host_release.startable_unassigned_lots(None, [dict(id=1)], strict=True)


class AutoDrainDueTest(unittest.TestCase):
    def due(self, fp):
        cfg = types.SimpleNamespace(host='hub', lifecycle_hook='', lifecycle_hooks={},
                                    idle_after_s=1800.0, host_release_settle=60.0)
        with mock.patch.object(host_release, '_fresh_reading',
                               return_value={'sampled_ts': NOW}), \
                mock.patch.object(host_release, 'governance_drain_blocker',
                                  return_value=None), \
                mock.patch.object(host_release.host_idle, 'snapshot',
                                  return_value={'vm': fp}):
            return host_release._auto_drain_due(
                cfg, None, [], 'vm', hook='ameesh-host-release', control=None,
                listing=[], holds={}, now=NOW)

    def test_the_take_closes_on_the_rest_the_footprint_applied(self):
        fp = dict(unknown=[], capacity='burst', baseline_guard=False, state='busy',
                  idle_since=NOW - REST, runs=0,
                  runs_source='runs_interface: none (Host card)')
        self.assertFalse(self.due(fp))
        self.assertTrue(self.due(dict(fp, idle_after_s=REST)))


class AdapterHysteresisTest(adapter_tests.AdapterTest):
    def tick_rest(self, fp, target=None):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store):
            return vm.tick_host(self.cfg, self.db,
                                adapter_tests.policy(
                                    min_on_s=60, wake_delay_s=60,
                                    targets={'burst': dict(target or adapter_tests.TARGET)}),
                                'burst', self.provider, probe=self.probe,
                                evidence=lambda *a, **k: dict(fp, idle_since=k['now'] - 700))

    def test_the_adapter_stops_after_the_shorter_rest(self):
        self.request()
        self.observe_old()
        self.assertEqual(self.tick_rest({}), 'on hysteresis')
        self.assertEqual(self.tick_rest({'idle_after_s': REST}), 'stop prepared')


def load_tests(loader, tests, pattern):
    # The adapter harness is inherited for its setUp only, not its own tests.
    suite = unittest.TestSuite()
    for case in (MechanicsTest, ProjectTest, ExhaustedRestTest, ExhaustedProjectsTest,
                 StartableStrictTest, AutoDrainDueTest):
        suite.addTests(loader.loadTestsFromTestCase(case))
    suite.addTest(AdapterHysteresisTest('test_the_adapter_stops_after_the_shorter_rest'))
    return suite


if __name__ == '__main__':
    unittest.main()

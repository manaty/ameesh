# SPDX-License-Identifier: AGPL-3.0-only
"""#11583 : une exécution rouge dont les seuls jobs non verts n'ont jamais eu
de runner hébergé (capacité macOS arm64, run 52733328818 du 30/12) est un
résultat non concluant (canon §3), jamais un rouge de la base."""
import types
import unittest
from unittest import mock

from ameesh import ci
from ameesh.ci import Watcher

ROW = {'run_id': 52733328818, 'run_attempt': 1, 'head_sha': 'c728f2a8',
       'branch': 'main', 'workflow': 'macos.yml'}
RUN = {'id': 52733328818, 'status': 'completed', 'conclusion': 'failure',
       'run_attempt': 1, 'head_sha': 'c728f2a8', 'head_branch': 'main',
       'event': 'schedule', 'path': '.github/workflows/macos.yml'}
STEPS = [{'name': 'Set up job', 'conclusion': 'success'}]


def part(n, conclusion='success', runner='GitHub Actions 1000037030', steps=STEPS,
         labels=('macos-26',)):
    return {'id': 1000 + n, 'name': 'suite macOS complète %d/12' % n,
            'conclusion': conclusion, 'runner_name': runner,
            'steps': list(steps), 'labels': list(labels)}


def lost(n, labels=('macos-26',)):
    # relevé de première source : runner vide, zéro étape
    return part(n, 'cancelled', runner='', steps=(), labels=labels)


NIGHT = [part(1), lost(2), lost(3), lost(4), part(5), lost(6), lost(7), part(8),
         lost(9), part(10), part(11), part(12),
         dict(part(0), name='plan', labels=['ubuntu-latest'])]


class CapacityOnlyTest(unittest.TestCase):
    def test_night_of_30_12_is_capacity_only(self):
        found = ci.capacity_only(NIGHT)
        self.assertEqual(sorted(j['id'] for j in found), [1002, 1003, 1004, 1006, 1007, 1009])

    def test_a_real_failure_or_a_lost_runner_keeps_the_red(self):
        for other in (part(1, 'failure'), part(1, 'timed_out'),
                      # annulé avec un runner : délai ou concurrence, pas capacité
                      part(1, 'cancelled'),
                      lost(1, labels=('self-hosted', 'linux'))):
            with self.subTest(other=other):
                self.assertEqual(ci.capacity_only([lost(2), other]), [])

    def test_flow_check_runs(self):
        flow = {'id': 7, 'name': 'tests (flux) 3/12', 'labels': [], 'steps': [],
                'runner_name': ''}
        self.assertTrue(ci.capacity_only([lost(2), dict(flow, conclusion='cancelled')]))
        self.assertEqual(ci.capacity_only([lost(2), dict(flow, conclusion='failure')]), [])

    def test_nothing_lost_is_not_capacity(self):
        self.assertEqual(ci.capacity_only([part(1)]), [])


class WatcherTest(unittest.TestCase):
    def store(self):
        store = mock.Mock()
        store.ci.failures.return_value = []
        store.ci.conclude.return_value = True
        return store

    def test_conclude_reports_inconclusive_capacity(self):
        watcher = Watcher(types.SimpleNamespace(), api=lambda _: {'jobs': NIGHT})
        store = self.store()
        with mock.patch('ameesh.ci.storage.of', return_value=store), \
                mock.patch.object(watcher, '_verdict', return_value=['v']) as verdict:
            self.assertEqual(watcher._conclude(None, 'manaty/ameesh', ROW, run=RUN), ['v'])
        store.ci.conclude.assert_called_once_with('manaty/ameesh', 52733328818, 'cancelled')
        self.assertEqual(verdict.call_args.args[4], 'inconclusive')
        self.assertEqual(len(verdict.call_args.kwargs['capacity']), 6)

    def test_conclude_keeps_red_with_a_failed_part_or_incomplete_listing(self):
        for listing in ({'jobs': NIGHT + [part(13, 'failure')]},
                        {'jobs': NIGHT, 'total_count': 101}):
            watcher = Watcher(types.SimpleNamespace(), api=lambda _, l=listing: l)
            store = self.store()
            with mock.patch('ameesh.ci.storage.of', return_value=store), \
                    mock.patch.object(watcher, '_verdict') as verdict:
                watcher._conclude(None, 'manaty/ameesh', ROW, run=RUN)
            store.ci.conclude.assert_called_once_with('manaty/ameesh', 52733328818, 'failure')
            self.assertEqual(verdict.call_args.args[4], 'failure')

    def test_conclude_keeps_red_when_a_test_failure_was_recorded(self):
        watcher = Watcher(types.SimpleNamespace(), api=lambda _: {'jobs': NIGHT})
        store = self.store()
        store.ci.failures.return_value = [{'test': 'tests.test_x'}]
        with mock.patch('ameesh.ci.storage.of', return_value=store), \
                mock.patch.object(watcher, '_verdict'):
            watcher._conclude(None, 'manaty/ameesh', ROW, run=RUN)
        store.ci.conclude.assert_called_once_with('manaty/ameesh', 52733328818, 'failure')

    def test_base_records_skip_capacity(self):
        watcher = Watcher(types.SimpleNamespace(), api=lambda _: {'jobs': NIGHT},
                          logs=lambda *_: '')
        store = self.store()
        watcher._record_terminal(store, 'manaty/ameesh', RUN)
        store.ci.open_run.assert_not_called()
        store.ci.conclude.assert_not_called()
        # une tentative 2 encore perdue n'écrase pas le dernier résultat utile
        store.ci.run.return_value = dict(ROW, status='failure')
        watcher._record_attempt(store, 'manaty/ameesh', dict(RUN, run_attempt=2))
        store.ci.reopen_run.assert_not_called()

    def test_verdict_text_names_the_cause(self):
        text = ci.verdict_text(dict(ROW, run_id=52733328818), None, 'inconclusive', [],
                               capacity=[lost(3), lost(6)])
        self.assertIn('inconclusive (hosted runner capacity)', text)
        self.assertIn('2 job(s) never acquired', text)
        self.assertIn('suite macOS complète 3/12', text)
        self.assertNotIn('action archive', text)


if __name__ == '__main__':
    unittest.main()

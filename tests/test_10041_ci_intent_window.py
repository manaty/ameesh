# SPDX-License-Identifier: AGPL-3.0-only
"""#10041: a fenced CI stop intent must outlive the runner scan it waits for.

ameesh-ci-3, 08/12: `poweroff intent` committed at 08:48:41Z. The cycle wants
runner and queue scans made after it, but the guard scans a repository at most
every 600 s (`ci.GUARD_SCAN_S`; 625 s measured). With `halt_deadline_s` = 300
the intent expired first: every tick answered « CI fenced halt ready », every
cycle « CI transition no longer authorized », VM drained and idle until the
`host_release_adapter_stalled` alert at 907 s.
"""
import unittest
from unittest import mock

from tests import test_6074_vm_adapter_halt as halt
from tests.test_9931_ci_transition_recovered import ci_policy
from ameesh import ci, config, vm_adapter as vm


def rest(*_args, **kwargs):
    return {'capacity': 'burst', 'unknown': [], 'state': 'idle',
            'idle_since': kwargs['now'] - 7200}


class IntentWindowTest(halt.HaltTest):
    def tick(self):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store), \
             mock.patch('ameesh.vm_adapter.ci_stop_evidence', side_effect=rest):
            return vm.tick_host(self.cfg, self.db, ci_policy(), 'burst', self.provider,
                                probe=self.probe)

    def prepared(self, age):
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        self.age(age)

    def test_window_covers_the_scan_and_stays_under_the_stall_bound(self):
        self.assertGreaterEqual(vm.CI_INTENT_WINDOW_S, ci.GUARD_SCAN_S + 120)
        self.assertLess(vm.CI_INTENT_WINDOW_S + 60, config.Config.host_release_adapter_stall)
        self.assertEqual(vm.ci_intent_window_s(ci_policy()), vm.CI_INTENT_WINDOW_S)
        self.assertEqual(vm.ci_intent_window_s(dict(ci_policy(), halt_deadline_s=1800)), 1800)

    def test_intent_past_halt_deadline_waits_for_the_scan(self):
        # The observed sequence: 400 s after the intent, past the 300 s
        # deadline, no scan yet since 08:48:41. The intent stays usable.
        self.prepared(400)
        self.assertEqual(self.tick(), 'CI fenced halt ready')
        self.assertEqual(self.stop()['status'], 'pending')
        self.assertIsNone(self.q.control('burst')['return_requested_ts'])
        self.probe.assert_not_called()

    def test_cycle_accepts_the_intent_inside_the_window_only(self):
        initial = self.q.control('burst')
        self.prepared(400)
        policy = ci_policy()
        since = self.q.result_since(self.stop(), vm.STOP_PREPARED)
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store), \
             mock.patch('ameesh.vm_adapter.ci_stop_evidence', side_effect=rest):
            def current(**kw):
                return vm.ci_halt_intent_current(self.cfg, self.db, policy, 'burst',
                                                 self.provider, initial, proof_after=since, **kw)
            self.assertFalse(current())  # the former bound: refused for good
            self.assertTrue(current(window_s=vm.ci_intent_window_s(policy)))
            self.age(vm.CI_INTENT_WINDOW_S)
            since = self.q.result_since(self.stop(), vm.STOP_PREPARED)
            self.assertFalse(current(window_s=vm.ci_intent_window_s(policy)))

    def test_expired_intent_returns_the_host_instead_of_stalling(self):
        self.prepared(vm.CI_INTENT_WINDOW_S + 5)
        self.assertEqual(self.tick(), 'CI stop intent expired; return requested')
        stop = self.stop()
        self.assertEqual((stop['status'], stop['result']),
                         ('obsolete', 'CI stop intent expired before halt'))
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])
        self.probe.assert_not_called()
        self.provider.action.assert_not_called()

    def reconcile(self, age):
        """The next tick's reconcile of a `halt_authorized` slot while the VM
        is still running (B of ameesh-dev3 on cbecd29f909a)."""
        self.prepared(age)
        since = self.q.result_since(self.stop(), vm.STOP_PREPARED)
        lease = mock.Mock()
        lease.current.return_value = {'host': 'burst', 'phase': 'halt_authorized',
                                      'return_requested': False, 'proof_after': since}
        self.provider.state.return_value = 'running'
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store), \
             mock.patch('ameesh.vm_adapter.ci_stop_evidence', side_effect=rest), \
             mock.patch.object(vm, 'ci_transition_settings',
                               return_value={'repo': 'o/r', 'runner_names': ['ci-3']}), \
             mock.patch('ameesh.ci_transition_lease.Lease', return_value=lease), \
             mock.patch('ameesh.ci_transition_guard.after_drain', return_value=True), \
             mock.patch('ameesh.ci_transition_reconcile.reconcile',
                        return_value='reconciled') as reconcile:
            self.assertEqual(vm.reconcile_fenced_ci_halt(self.cfg, self.db, ci_policy(), 'burst',
                                                         self.provider, object()), 'reconciled')
        reconcile.assert_called_once()

    def test_reconcile_keeps_a_halt_in_progress_inside_the_window(self):
        self.reconcile(630)
        self.assertIsNone(self.q.control('burst')['return_requested_ts'])

    def test_reconcile_returns_the_host_past_the_window(self):
        self.reconcile(vm.CI_INTENT_WINDOW_S + 5)
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])


def load_tests(loader, tests, pattern):
    names = sorted(n for n in vars(IntentWindowTest) if n.startswith('test_'))
    return unittest.TestSuite(IntentWindowTest(n) for n in names)


if __name__ == '__main__':
    unittest.main()

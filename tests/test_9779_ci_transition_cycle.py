# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from unittest import mock

from ameesh import ci_transition_cycle as cycle


class CycleTest(unittest.TestCase):
    def setUp(self):
        self.lease = mock.Mock()
        self.lease.acquire.return_value = 7
        self.lease.renew.return_value = True
        self.lease.phase.return_value = True
        self.lease.authorize.return_value = True
        self.lease.halt_started.return_value = True
        self.lease.release.return_value = True
        self.remote = mock.Mock()
        self.intent = mock.Mock(return_value=True)
        self.before = mock.patch.object(cycle.ci_transition_guard, 'before_drain', return_value=True)
        self.after = mock.patch.object(cycle.ci_transition_guard, 'after_drain', return_value=True)
        self.candidates = mock.patch.object(cycle.ci_transition_guard, 'halt_candidates', return_value=[])
        self.addCleanup(self.before.stop)
        self.addCleanup(self.after.stop)
        self.addCleanup(self.candidates.stop)
        self.before_mock = self.before.start()
        self.after_mock = self.after.start()
        self.candidates.start()

    def run_cycle(self):
        return cycle.start('ci-1', 'org/repo', frozenset({'runner'}), mock.Mock(),
                           self.lease, self.remote, self.intent, ttl_s=600)

    def test_orders_evidence_and_operations(self):
        calls = []
        self.before_mock.side_effect = lambda *a: calls.append('before') or True
        self.after_mock.side_effect = lambda *a: calls.append('after') or True
        self.lease.acquire.side_effect = lambda *a: calls.append('acquire') or 7
        self.lease.renew.side_effect = lambda *a: calls.append('renew') or True
        self.lease.authorize.side_effect = lambda *a: calls.append('authorize') or True
        self.lease.halt_started.side_effect = lambda *a: calls.append('halt_started') or True
        self.remote.side_effect = lambda verb, epoch: calls.append(verb)
        self.assertEqual(self.run_cycle(), 7)
        self.assertEqual(calls, ['before', 'acquire', 'renew', 'before', 'renew', 'quiesce',
                                 'after', 'renew', 'status', 'renew', 'renew', 'authorize', 'halt_started', 'halt'])
        self.lease.release.assert_not_called()

    def test_occupied_or_unreadable_never_drains(self):
        self.before_mock.side_effect = RuntimeError('unreadable')
        with self.assertRaises(RuntimeError):
            self.run_cycle()
        self.lease.acquire.assert_not_called()
        self.before_mock.side_effect = None
        self.lease.acquire.return_value = None
        with self.assertRaises(cycle.Refused):
            self.run_cycle()
        self.remote.assert_not_called()

    def test_failed_check_recovers_but_ambiguous_quiesce_keeps_slot(self):
        self.after_mock.return_value = False
        with self.assertRaises(cycle.Refused):
            self.run_cycle()
        self.assertEqual(self.remote.call_args_list, [mock.call('quiesce', 7), mock.call('resume', 7)])
        self.lease.release.assert_called_once_with('ci-1', 7)
        self.remote.reset_mock()
        self.lease.release.reset_mock()
        self.after_mock.return_value = True
        self.remote.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_cycle()
        self.remote.assert_called_once_with('quiesce', 7)
        self.lease.release.assert_not_called()

    def test_refused_intent_marker_resumes_without_halting(self):
        with self.assertRaises(cycle.Refused):
            cycle.start('ci-1', 'org/repo', frozenset({'runner'}), mock.Mock(),
                        self.lease, self.remote, self.intent, ttl_s=600,
                        prepared=lambda epoch: False)
        self.assertEqual(self.remote.call_args_list,
                         [mock.call('quiesce', 7), mock.call('resume', 7)])
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_unconfirmed_sent_marker_keeps_slot_for_reconciliation(self):
        with self.assertRaises(cycle.RecoveryPending):
            cycle.start('ci-1', 'org/repo', frozenset({'runner'}), mock.Mock(),
                        self.lease, self.remote, self.intent, ttl_s=600,
                        prepared=lambda epoch: True, sent=lambda epoch: False)
        self.assertEqual(self.remote.call_args_list[-1], mock.call('halt', 7))
        self.lease.release.assert_not_called()

    def test_revocation_after_status_never_sends_halt(self):
        self.intent.side_effect = [True, True, True, False]
        with self.assertRaises(cycle.Refused):
            self.run_cycle()
        self.assertEqual(self.remote.call_args_list, [mock.call('quiesce', 7), mock.call('status', 7),
                                                       mock.call('resume', 7)])
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_failed_recovery_retains_slot(self):
        self.after_mock.return_value = False
        self.remote.side_effect = lambda verb, epoch: (_ for _ in ()).throw(TimeoutError()) if verb == 'resume' else None
        with self.assertRaises(cycle.RecoveryPending):
            self.run_cycle()
        self.lease.release.assert_not_called()

    def test_halt_timeout_never_recovers_or_releases(self):
        self.remote.side_effect = lambda verb, epoch: (_ for _ in ()).throw(TimeoutError()) if verb == 'halt' else None
        with self.assertRaises(TimeoutError):
            self.run_cycle()
        self.assertEqual(self.remote.call_args_list, [mock.call('quiesce', 7), mock.call('status', 7),
                                                       mock.call('halt', 7)])
        self.lease.release.assert_not_called()

    def test_refusal_before_remote_releases_slot(self):
        self.intent.return_value = False
        with self.assertRaises(cycle.Refused):
            self.run_cycle()
        self.remote.assert_not_called()
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_return_wins_authorization_and_resumes(self):
        self.lease.authorize.return_value = False
        with self.assertRaises(cycle.Refused):
            self.run_cycle()
        self.assertEqual(self.remote.call_args_list, [mock.call('quiesce', 7),
                         mock.call('status', 7), mock.call('resume', 7)])
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_waiting_reservation_revalidated_under_authorization_refuses_halt(self):
        observation = object()
        tx = object()
        validate = mock.Mock(return_value=False)
        self.lease.authorize.side_effect = lambda *args, **kw: kw['validate'](tx)
        with self.assertRaises(cycle.Refused):
            cycle.start('ci-1', 'org/repo', frozenset({'runner'}), mock.Mock(),
                        self.lease, self.remote, self.intent, ttl_s=600,
                        reservation_observe=lambda: observation,
                        reservation_validate=validate)
        validate.assert_called_once_with(tx, observation)
        self.assertNotIn(mock.call('halt', 7), self.remote.call_args_list)
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_unknown_authorization_retains_slot(self):
        self.lease.authorize.side_effect = TimeoutError()
        with self.assertRaises(cycle.RecoveryPending):
            self.run_cycle()
        self.assertEqual(self.remote.call_args_list, [mock.call('quiesce', 7), mock.call('status', 7)])
        self.lease.release.assert_not_called()

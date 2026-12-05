# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from unittest import mock

from ameesh import ci_transition_reconcile as reconciliation


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.lease = mock.Mock()
        self.lease.current.return_value = dict(host='ci-1', epoch=7, phase='draining',
                                               return_requested=False)
        self.lease.phase.return_value = True
        self.lease.release.return_value = True
        self.remote = mock.Mock()
        self.provider = mock.Mock(return_value='running')

    def run_reconcile(self):
        return reconciliation.reconcile(self.lease, self.remote, self.provider)

    def test_interrupted_drain_is_fenced_and_resumed(self):
        self.assertEqual(self.run_reconcile(), 'resumed')
        self.assertEqual(self.lease.phase.call_args_list, [
            mock.call('ci-1', 7, 'draining', 'resuming'),
            mock.call('ci-1', 7, 'resuming', 'idle')])
        self.remote.assert_called_once_with('ci-1', 'resume', 7)
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_authorized_halt_requires_provider_proof_or_replay(self):
        self.lease.current.return_value['phase'] = 'halt_authorized'
        self.assertEqual(self.run_reconcile(), 'halt requested')
        self.assertEqual(self.remote.call_args_list, [mock.call('ci-1', 'status', 7),
                                                      mock.call('ci-1', 'halt', 7)])
        self.lease.release.assert_not_called()
        self.provider.return_value = 'stopped'
        self.assertEqual(self.run_reconcile(), 'halted')
        self.lease.phase.assert_called_once_with('ci-1', 7, 'halt_authorized', 'halted')

    def test_return_after_authorization_fences_inflight_halt(self):
        self.lease.current.return_value.update(phase='halt_authorized', return_requested=True)
        self.assertEqual(self.run_reconcile(), 'resumed')
        self.remote.assert_called_once_with('ci-1', 'resume', 7)
        self.lease.current.return_value['phase'] = 'halted'
        self.provider.return_value = 'stopped'
        self.assertEqual(self.run_reconcile(), 'return after halt')
        self.assertEqual(self.lease.release.call_count, 1)
        self.lease.reset_mock()
        self.lease.phase.return_value = True
        self.lease.release.return_value = True
        self.lease.current.return_value = dict(host='ci-1', epoch=7, phase='halted',
                                               return_requested=True)
        self.remote.reset_mock()
        self.provider.return_value = 'running'
        self.assertEqual(self.run_reconcile(), 'resumed')
        self.assertEqual(self.lease.phase.call_args_list, [
            mock.call('ci-1', 7, 'halted', 'resuming'),
            mock.call('ci-1', 7, 'resuming', 'idle')])
        self.remote.assert_called_once_with('ci-1', 'resume', 7)
        self.lease.release.assert_called_once_with('ci-1', 7)

    def test_stopped_in_place_proves_halt_and_preserves_return(self):
        self.lease.current.return_value.update(phase='halt_authorized', return_requested=True)
        self.provider.return_value = 'stopped in place'
        self.assertEqual(self.run_reconcile(), 'halted')
        self.lease.phase.assert_called_once_with('ci-1', 7, 'halt_authorized', 'halted')
        self.lease.release.assert_not_called()
        self.remote.assert_not_called()

    def test_ambiguous_evidence_or_failed_cas_never_releases(self):
        self.provider.return_value = 'unknown'
        with self.assertRaises(reconciliation.Pending):
            self.run_reconcile()
        self.provider.return_value = 'running'
        self.lease.phase.return_value = False
        with self.assertRaises(reconciliation.Pending):
            self.run_reconcile()
        self.remote.assert_not_called()
        self.lease.release.assert_not_called()

    def test_uncertain_resume_keeps_slot(self):
        self.remote.side_effect = OSError('lost reply')
        with self.assertRaises(reconciliation.Pending):
            self.run_reconcile()
        self.lease.release.assert_not_called()

    def test_return_reserves_new_guard_and_replays_old_epoch_after_crash(self):
        self.lease.acquire_resume.return_value = 9
        self.assertEqual(reconciliation.reserve_return(self.lease, 'ci-1', 7, self.provider,
                                                       ttl_s=600), 9)
        self.lease.current.return_value.update(epoch=9, phase='recovering', resume_epoch=7)
        self.remote.side_effect = TimeoutError()
        with self.assertRaises(reconciliation.Pending):
            reconciliation.reconcile(self.lease, self.remote, self.provider, lambda _: True)
        self.lease.complete_resume.assert_not_called()
        self.remote.side_effect = None
        self.lease.complete_resume.return_value = True
        self.assertEqual(reconciliation.reconcile(self.lease, self.remote, self.provider,
                                                   lambda _: True), 'resumed')
        self.assertEqual(self.remote.call_args_list, [mock.call('ci-1', 'resume', 7),
                                                      mock.call('ci-1', 'resume', 7)])
        self.lease.complete_resume.assert_called_once_with('ci-1', 9, 7)

    def test_return_refuses_reservation_until_provider_running(self):
        self.provider.return_value = 'starting'
        with self.assertRaises(reconciliation.Pending):
            reconciliation.reserve_return(self.lease, 'ci-1', 7, self.provider, ttl_s=600)
        self.lease.acquire_resume.assert_not_called()


if __name__ == '__main__':
    unittest.main()

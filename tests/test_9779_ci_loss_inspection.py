# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from ameesh.ci_loss_inspection import github_candidate, inspect_due


class InspectionTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        self.queue = mock.Mock()
        self.queue.ci_inspection_due.return_value = [dict(
            epoch=1, scans=0, host='ci-1', candidates=[{'job_id': 3}],
            deadline_at=self.now + timedelta(hours=2))]
        self.queue.ci_inspection_complete_scan.side_effect = lambda _epoch, _scans, state: state
        self.queue.ci_inspection_record_loss.return_value = True

    def test_empty_scan_stays_open_then_terminal_loss_is_persisted(self):
        inspect = mock.Mock(return_value=(False, []))
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'open')])
        self.queue.ci_inspection_record_loss.assert_not_called()
        event = {'job_id': 3}
        inspect.return_value = (True, [event])
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'closed')])
        self.queue.ci_inspection_record_loss.assert_called_once_with(1, 'ci-1', event)

    def test_deadline_is_indeterminate_without_network(self):
        inspect = mock.Mock()
        self.assertEqual(inspect_due(self.queue, self.now + timedelta(hours=2), inspect),
                         [(1, 'indeterminate')])
        inspect.assert_not_called()
        self.queue.ci_inspection_record_loss.assert_not_called()

    def test_unreadable_candidate_keeps_obligation_open(self):
        inspect = mock.Mock(side_effect=OSError('unavailable'))
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'open')])
        self.queue.ci_inspection_record_loss.assert_not_called()

    def test_persistence_failure_prevents_completion(self):
        self.queue.ci_inspection_record_loss.side_effect = OSError('database unavailable')
        with self.assertRaises(OSError):
            inspect_due(self.queue, self.now, lambda *_: (True, [{'job_id': 3}]))
        self.queue.ci_inspection_complete_scan.assert_not_called()

    def test_candidate_remains_open_until_a_conclusion_is_read(self):
        candidate = dict(kind='job', run_id=7, run_attempt=2, head_sha='a' * 40,
                         job_id=3, runner_name='ci-1-1',
                         quiesce_started='2026-12-05T00:00:00Z')
        obligation = {'repo': 'example/project'}
        read = mock.Mock(return_value={'id': 3, 'run_id': 7, 'status': 'in_progress'})
        self.assertEqual(github_candidate(read, obligation, candidate), (False, []))
        read.return_value = dict(id=3, run_id=7, status='completed', conclusion='failure',
                                 runner_name='ci-1-1', completed_at='2026-12-05T00:02:00Z',
                                 steps=[])
        done, losses = github_candidate(read, obligation, candidate)
        self.assertTrue(done)
        self.assertEqual((losses[0]['run_attempt'], losses[0]['criterion']),
                         (2, 'annotations unreadable'))

    def test_worker_loads_read_only_credential_and_runs_inspections(self):
        from pathlib import Path
        from ameesh import vm_adapter
        db = mock.Mock()
        with mock.patch.object(vm_adapter, 'github_credential_env', return_value={'token': 'token'}) as credential, \
             mock.patch('ameesh.ci_github_reader.GitHubReader') as reader, \
             mock.patch('ameesh.ci_loss_inspection.inspect_due', return_value=[(1, 'closed')]) as inspect:
            self.assertEqual(vm_adapter.run_ci_inspection_tick(db, '/credentials'), [(1, 'closed')])
        credential.assert_called_once_with(Path('/credentials/github-ci.env'))
        reader.assert_called_once_with('token')
        self.assertIs(inspect.call_args.args[0].db, db)

    def test_ci_enrollment_rejects_ambiguous_or_unsafe_identities(self):
        from ameesh import vm_adapter
        data = dict(repo='example/project', address='192.0.2.1', identity='/etc/ci/key',
                    known_hosts='/etc/ci/known_hosts', runner_names=['ci-1-1'], lease_ttl_s=900,
                    reservation_ttl_s=900)
        self.assertEqual(vm_adapter.ci_transition_settings({'ci_transition': data}), data)
        for field, value in (('address', 'hostname'), ('identity', '/etc/../key'),
                             ('runner_names', ['ci-1-1', 'ci-1-1']), ('lease_ttl_s', True),
                             ('reservation_ttl_s', 0), ('reservation_ttl_s', True)):
            with self.subTest(field=field), self.assertRaises(vm_adapter.Refused):
                vm_adapter.ci_transition_settings({'ci_transition': dict(data, **{field: value})})

    def test_return_scheduler_reserves_before_remote_resume(self):
        from ameesh import vm_adapter
        data = dict(repo='example/project', address='192.0.2.1', identity='/etc/ci/key',
                    known_hosts='/etc/ci/known_hosts', runner_names=['ci-1-1'], lease_ttl_s=900,
                    reservation_ttl_s=900)
        policy = {'targets': {'ci-1': {'ci_transition': data}}}
        queue, lease, provider = mock.Mock(), mock.Mock(), mock.Mock()
        queue.ci_resume_debts.return_value = [{'epoch': 7}]
        lease.current.side_effect = [{'host': None}, {'host': 'ci-1', 'phase': 'recovering',
                                                      'epoch': 9, 'resume_epoch': 7}]
        lease.acquire_resume.return_value = 9
        lease.complete_resume.return_value = True
        provider.state.return_value = 'running'
        read = mock.Mock(return_value={'total_count': 1, 'runners': [
            {'name': 'ci-1-1', 'status': 'online'}]})
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch('ameesh.ci_transition_lease.Lease', return_value=lease), \
             mock.patch('ameesh.ci_transition_ssh.invoke') as remote:
            self.assertEqual(vm_adapter.reconcile_ci_return(None, policy, 'ci-1', provider, read),
                             'resumed')
        lease.acquire_resume.assert_called_once_with('ci-1', 7, 900)
        remote.assert_called_once_with('192.0.2.1', '/etc/ci/key', '/etc/ci/known_hosts', 'resume', 7)
        lease.complete_resume.assert_called_once_with('ci-1', 9, 7)

    def test_worker_does_not_finish_return_while_fence_is_owed(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.ci_resume_debts.return_value = [{'epoch': 7}]
        self.assertEqual(vm_adapter.ci_ready(queue, None, 'ci-1', {}, {}, after=0, now=1),
                         'CI recovery pending')
        queue.complete.assert_not_called()
        queue.ci_resume_debts.return_value = []
        queue.ci_transition_current.return_value = {'host': 'ci-1'}
        self.assertEqual(vm_adapter.ci_ready(queue, None, 'ci-1', {}, {}, after=0, now=1),
                         'CI recovery pending')
        queue.complete.assert_not_called()

    def test_halt_rechecks_generation_return_and_rest(self):
        from ameesh import vm_adapter
        initial = dict(mode='draining', claims_open=False, return_requested_ts=None,
                       generation=2, release_epoch=3, return_ts=None)
        queue, store, provider = mock.Mock(), mock.Mock(), mock.Mock()
        queue.control.return_value = dict(initial)
        queue.pending.return_value = [dict(state='idle-drained', result=vm_adapter.STOP_PREPARED,
                                           generation=2, release_epoch=3)]
        queue.now.return_value = 100
        queue.result_since.return_value = 90
        store.hosts.holds.return_value = []
        provider.state.return_value = 'running'
        policy = {'targets': {'ci-1': {}}, 'wake_delay_s': 30, 'halt_deadline_s': 120}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter.storage, 'of', return_value=store), \
             mock.patch.object(vm_adapter, 'ci_stop_evidence') as proof:
            self.assertTrue(vm_adapter.ci_halt_intent_current(None, None, policy, 'ci-1', provider, initial))
            queue.control.return_value = dict(initial, release_epoch=4)
            self.assertFalse(vm_adapter.ci_halt_intent_current(None, None, policy, 'ci-1', provider, initial))
            queue.control.return_value = dict(initial, return_requested_ts=101)
            self.assertFalse(vm_adapter.ci_halt_intent_current(None, None, policy, 'ci-1', provider, initial))
            queue.control.return_value = dict(initial, return_ts=120)
            self.assertFalse(vm_adapter.ci_halt_intent_current(None, None, policy, 'ci-1', provider, initial))
            queue.control.return_value = dict(initial)
            proof.side_effect = vm_adapter.Refused('CI busy')
            self.assertFalse(vm_adapter.ci_halt_intent_current(None, None, policy, 'ci-1', provider, initial))

    def test_halt_requires_a_committed_current_stop_intent(self):
        from ameesh import vm_adapter
        data = dict(repo='example/project', address='192.0.2.1', identity='/etc/ci/key',
                    known_hosts='/etc/ci/known_hosts', runner_names=['ci-1-1'], lease_ttl_s=900,
                    reservation_ttl_s=900)
        policy = {'targets': {'ci-1': {'ci_transition': data}}}
        queue = mock.Mock()
        queue.control.return_value = {'generation': 2, 'release_epoch': 3,
                                      'claims_open': False, 'mode': 'draining'}
        queue.result_since.return_value = 90
        queue.pending.return_value = [dict(state='idle-drained', result=vm_adapter.STOP_PREPARED,
                                           generation=2, release_epoch=3)]
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch('ameesh.ci_transition_lease.Lease'), \
             mock.patch('ameesh.ci_transition_cycle.start', return_value=7) as start:
            self.assertEqual(vm_adapter.start_fenced_ci_halt(None, None, policy, 'ci-1', None, None), 7)
            queue.pending.return_value[0]['generation'] = 1
            with self.assertRaises(vm_adapter.Refused):
                vm_adapter.start_fenced_ci_halt(None, None, policy, 'ci-1', None, None)
            start.assert_called_once()

    def test_worker_hands_prepared_halt_outside_native_tick(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.control.return_value = {'mode': 'draining', 'claims_open': False}
        policy = {'targets': {'ci-1': {'kind': 'ci', 'ci_transition': {}}}}
        # A nonempty enrollment marks this as a fenced CI target.
        policy['targets']['ci-1']['ci_transition'] = {'repo': 'example/project'}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter, 'ci_transition_settings', return_value={'reservation_ttl_s': 900}), \
             mock.patch.object(vm_adapter.host_release, 'ci_reservation_observe', return_value={'waiting': None}), \
             mock.patch.object(vm_adapter, 'tick_host', return_value='CI fenced halt ready'), \
             mock.patch.object(vm_adapter, 'start_fenced_ci_halt') as start:
            self.assertEqual(vm_adapter.tick_target(None, None, policy, 'ci-1', None, ci_read=object()),
                             'CI halt requested')
        start.assert_called_once()

    def test_worker_reconciles_a_retained_slot_on_the_next_tick(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.control.return_value = {'mode': 'draining', 'claims_open': False}
        policy = {'targets': {'ci-1': {'kind': 'ci', 'ci_transition': {'repo': 'example/project'}}}}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter, 'ci_transition_settings', return_value={'reservation_ttl_s': 900}), \
             mock.patch.object(vm_adapter.host_release, 'ci_reservation_observe', return_value={'waiting': None}), \
             mock.patch.object(vm_adapter, 'tick_host', return_value='CI slot active'), \
             mock.patch.object(vm_adapter, 'reconcile_fenced_ci_halt', return_value='resumed') as reconcile:
            self.assertEqual(vm_adapter.tick_target(None, None, policy, 'ci-1', None, ci_read=object()),
                             'resumed')
        reconcile.assert_called_once()

    def test_waiting_reservation_requests_return_before_tick(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.control.return_value = {'mode': 'draining', 'claims_open': False}
        queue.ci_transition_current.return_value = {'host': None, 'return_requested': False}
        policy = {'targets': {'ci-1': {'kind': 'ci', 'ci_transition': {'repo': 'example/project'}}}}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter, 'ci_transition_settings', return_value={'reservation_ttl_s': 900}), \
             mock.patch.object(vm_adapter.host_release, 'ci_reservation_observe',
                               return_value={'waiting': {'state': 'waiting'}}), \
             mock.patch.object(vm_adapter, 'tick_host', return_value='returning'):
            self.assertEqual(vm_adapter.tick_target(None, None, policy, 'ci-1', None, ci_read=object()),
                             'returning')
        queue.return_intent.assert_called_once_with(
            'ci-1', reason='CI reservation waiting', adapter_cause=True)

    def test_return_intent_survives_unreadable_reservation_evidence(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.control.side_effect = [
            {'mode': 'draining', 'claims_open': False},
            {'mode': 'returning', 'claims_open': False, 'return_requested_ts': 123},
        ]
        queue.ci_transition_current.return_value = {'host': 'ci-1', 'return_requested': True}
        policy = {'targets': {'ci-1': {'kind': 'ci', 'ci_transition': {'repo': 'example/project'}}}}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter, 'ci_transition_settings', return_value={'reservation_ttl_s': 900}), \
             mock.patch.object(vm_adapter.host_release, 'ci_reservation_observe', side_effect=RuntimeError()), \
             mock.patch.object(vm_adapter, 'tick_host', return_value='returning'):
            self.assertEqual(vm_adapter.tick_target(None, None, policy, 'ci-1', None, ci_read=object()),
                             'returning')
        queue.return_intent.assert_called_once()

    def test_return_debt_does_not_prevent_powering_on_stopped_vm(self):
        from ameesh import vm_adapter
        queue, provider = mock.Mock(), mock.Mock()
        queue.ci_resume_debts.return_value = [1]
        provider.state.return_value = 'stopped'
        policy = {'targets': {'ci-1': {}}}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue), \
             mock.patch.object(vm_adapter, 'reconcile_ci_return') as reconcile:
            self.assertFalse(vm_adapter.reconcile_ci_return_if_running(
                None, policy, 'ci-1', provider, object()))
            reconcile.assert_not_called()
            provider.state.return_value = 'running'
            self.assertTrue(vm_adapter.reconcile_ci_return_if_running(
                None, policy, 'ci-1', provider, object()))
            reconcile.assert_called_once()

    def test_pending_return_allows_tick_when_inspection_unavailable(self):
        from ameesh import vm_adapter
        queue = mock.Mock()
        queue.control.return_value = {'mode': 'draining', 'return_requested_ts': None}
        queue.ci_transition_current.return_value = {'host': 'ci-1', 'return_requested': True}
        with mock.patch.object(vm_adapter, 'Queue', return_value=queue):
            self.assertTrue(vm_adapter.ci_return_pending(None, 'ci-1'))
            queue.ci_transition_current.return_value['host'] = 'ci-2'
            self.assertFalse(vm_adapter.ci_return_pending(None, 'ci-1'))


class MissingReservationEvidenceTest(unittest.TestCase):
    """#9989: an unreadable reservation read must not keep a closed CI host
    drained between two transitions.

    With no transition slot held, no halt can be in flight: the durable stop
    intent is settled as a return. A held slot (a halt may still be in flight),
    an open host (a stop must not start on doubt) and a manual drain (an
    operator's intent) keep the strict gate.
    """

    def setUp(self):
        from ameesh import vm_adapter
        self.vm = vm_adapter
        self.queue = mock.Mock()
        self.control = {
            'host': 'ci-1', 'mode': 'draining', 'claims_open': False,
            'automatic': True,
            'generation': 2, 'release_epoch': 3, 'return_requested_ts': None,
            'hook_state': 'draining'}
        self.queue.control.return_value = self.control
        self.queue.ci_transition_current.return_value = {
            'host': None, 'return_requested': False}
        self.queue.pending.return_value = [dict(
            state='idle-drained', result=vm_adapter.STOP_PREPARED,
            generation=2, release_epoch=3)]
        self.policy = {'targets': {'ci-1': {
            'kind': 'ci', 'ci_transition': {'repo': 'example/project'}}}}

    def tick(self, result='return requested'):
        with mock.patch.object(self.vm, 'Queue', return_value=self.queue), \
             mock.patch.object(self.vm, 'settle_obsolete'), \
             mock.patch.object(self.vm, 'ci_transition_settings',
                               return_value={'reservation_ttl_s': 900}), \
             mock.patch.object(self.vm.host_release, 'ci_reservation_observe',
                               side_effect=RuntimeError('github unavailable')), \
             mock.patch.object(self.vm, 'tick_host',
                               return_value=result) as tick:
            observed = self.vm.tick_target(None, None, self.policy, 'ci-1', None,
                                           ci_read=object())
        return observed, tick

    def test_closed_host_between_transitions_requests_the_return(self):
        observed, tick = self.tick()
        self.assertEqual(observed, 'return requested')
        tick.assert_called_once()
        self.queue.return_intent.assert_called_once_with(
            'ci-1', reason='CI reservation evidence unavailable', adapter_cause=True)

    def test_held_transition_slot_keeps_the_strict_gate(self):
        self.queue.ci_transition_current.return_value = {
            'host': 'ci-1', 'return_requested': False}
        observed, tick = self.tick()
        self.assertEqual(observed, 'CI reservation evidence unavailable')
        tick.assert_not_called()
        self.queue.return_intent.assert_not_called()

    def test_open_host_does_not_start_a_stop_on_doubt(self):
        self.control.update(mode='available', claims_open=True)
        observed, tick = self.tick()
        self.assertEqual(observed, 'CI reservation evidence unavailable')
        tick.assert_not_called()
        self.queue.return_intent.assert_not_called()

    def test_a_manual_drain_keeps_its_operator_intent(self):
        self.control.update(automatic=False)
        observed, tick = self.tick()
        self.assertEqual(observed, 'CI reservation evidence unavailable')
        tick.assert_not_called()
        self.queue.return_intent.assert_not_called()

    def test_a_halted_host_is_not_woken_on_doubt(self):
        # A completed halt leaves the control drained, the slot free and no
        # pending stop: only a real reservation wakes it.
        self.queue.pending.return_value = []
        observed, tick = self.tick()
        self.assertEqual(observed, 'CI reservation evidence unavailable')
        tick.assert_not_called()
        self.queue.return_intent.assert_not_called()

    def test_a_sent_halt_keeps_the_strict_gate(self):
        self.queue.pending.return_value[0]['result'] = self.vm.HALT_SENT
        observed, tick = self.tick()
        self.assertEqual(observed, 'CI reservation evidence unavailable')
        tick.assert_not_called()
        self.queue.return_intent.assert_not_called()

    def test_an_already_requested_return_is_not_reissued(self):
        self.control.update(return_requested_ts=123)
        observed, tick = self.tick()
        self.assertEqual(observed, 'return requested')
        tick.assert_called_once()
        self.queue.return_intent.assert_not_called()


class CandidateEvidenceTest(unittest.TestCase):
    def test_idle_runner_needs_no_obligation_candidates(self):
        from ameesh.ci_transition_guard import halt_candidates
        read = mock.Mock(return_value={'total_count': 1, 'runners': [
            {'name': 'ci-1-1', 'busy': False}]})
        self.assertEqual(halt_candidates(read, 'example/project', {'ci-1-1'},
                                        datetime.now(timezone.utc)), [])
        self.assertEqual(read.call_count, 1)

    def test_unidentified_busy_runner_keeps_in_progress_runs(self):
        from ameesh.ci_transition_guard import halt_candidates
        def read(path):
            if '/actions/runners?' in path:
                return {'total_count': 1, 'runners': [{'name': 'ci-1-1', 'busy': True}]}
            if 'status=in_progress' in path:
                return {'total_count': 1, 'workflow_runs': [{'id': 7, 'run_attempt': 2,
                                                             'head_sha': 'a' * 40}]}
            if 'status=queued' in path:
                return {'total_count': 0, 'workflow_runs': []}
            return {'total_count': 0, 'jobs': []}
        candidates = halt_candidates(read, 'example/project', {'ci-1-1'},
                                     datetime.now(timezone.utc))
        self.assertEqual([(c['kind'], c['run_id']) for c in candidates], [('run', 7)])


if __name__ == '__main__':
    unittest.main()

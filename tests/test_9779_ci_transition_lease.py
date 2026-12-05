# SPDX-License-Identifier: AGPL-3.0-only
"""The CI transition slot remains fenced across worker transactions."""
from tests.support import PgTestCase
from ameesh.storage.postgres.vm_adapter import Queue


class TransitionLeaseTest(PgTestCase):
    def test_confirmed_resume_closes_inspection_when_halt_was_never_sent(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-abort', 60)
        self.assertTrue(q.ci_transition_authorize('ci-abort', epoch, 'example/project', [{'job_id': 8}], 7200))
        self.assertTrue(q.ci_transition_phase('ci-abort', epoch, 'halt_authorized', 'resuming'))
        self.assertFalse(q.ci_transition_phase('ci-other', epoch, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_phase('ci-abort', epoch, 'resuming', 'idle'))
        rows = self.db.query('SELECT state FROM ci_vm_loss_inspection WHERE epoch=%s', (epoch,))
        self.assertEqual(rows[0]['state'], 'closed')
        self.assertEqual(q.ci_resume_debts('ci-abort'), [])
        self.assertTrue(q.ci_transition_release('ci-abort', epoch))

    def test_failed_obligation_insert_rolls_back_halt_authorization(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-rollback', 60)
        self.db.execute("INSERT INTO ci_vm_loss_inspection(epoch,host,repo,candidates,state,timeout_s) "
                        "VALUES (%s,'ci-rollback','example/project','[]','closed',7200)", (epoch,))
        with self.assertRaises(Exception):
            q.ci_transition_authorize('ci-rollback', epoch, 'example/project', [], 7200)
        self.assertEqual(q.ci_transition_current()['phase'], 'draining')
        self.assertTrue(q.ci_transition_phase('ci-rollback', epoch, 'draining', 'resuming'))
        self.assertTrue(q.ci_transition_phase('ci-rollback', epoch, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_release('ci-rollback', epoch))

    def test_expired_inspection_does_not_enqueue_a_late_loss(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-late', 60)
        self.assertTrue(q.ci_transition_authorize('ci-late', epoch, 'example/project', [{'job_id': 9}], 7200))
        self.assertTrue(q.ci_inspection_halt_started('ci-late', epoch))
        self.db.execute("UPDATE ci_vm_loss_inspection SET deadline_at=clock_timestamp()-interval '1 second' WHERE epoch=%s", (epoch,))
        event = {'repo': 'example/project', 'run_id': 99, 'run_attempt': 1,
                 'head_sha': 'a' * 40, 'job_id': 9, 'runner_name': 'ci-late',
                 'criterion': 'annotations unreadable'}
        self.assertFalse(q.ci_inspection_record_loss(epoch, 'ci-late', event))
        self.assertEqual(q.ci_inspection_complete_scan(epoch, 0, 'closed'), 'indeterminate')
        self.assertTrue(q.ci_transition_phase('ci-late', epoch, 'halt_authorized', 'halted'))
        self.assertTrue(q.ci_transition_release('ci-late', epoch))

    def test_loss_observation_is_idempotent_across_rescans(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-retry', 60)
        self.assertTrue(q.ci_transition_authorize('ci-retry', epoch, 'example/project', [{'job_id': 90}], 7200))
        self.assertTrue(q.ci_inspection_halt_started('ci-retry', epoch))
        event = {'repo': 'example/project', 'run_id': 100, 'run_attempt': 1,
                 'head_sha': 'a' * 40, 'job_id': 90, 'runner_name': 'ci-retry',
                 'criterion': 'annotations unreadable'}
        self.assertTrue(q.ci_inspection_record_loss(epoch, 'ci-retry', event))
        self.assertTrue(q.ci_inspection_record_loss(epoch, 'ci-retry', event))
        rows = self.db.query('SELECT state FROM ci_vm_runner_loss WHERE repo=%s AND run_id=%s',
                             ('example/project', 100))
        self.assertEqual([row['state'] for row in rows], ['pending'])
        self.assertEqual(q.ci_inspection_complete_scan(epoch, 0, 'closed'), 'closed')
        self.assertTrue(q.ci_transition_phase('ci-retry', epoch, 'halt_authorized', 'halted'))
        self.assertTrue(q.ci_transition_release('ci-retry', epoch))

    def test_halt_authorization_atomically_records_idle_inspection(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-1', 60)
        self.assertTrue(q.ci_transition_authorize('ci-1', epoch, 'example/project', [], 8100))
        rows = self.db.query('SELECT epoch,host,state,candidates FROM ci_vm_loss_inspection WHERE epoch=%s',
                             (epoch,))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['epoch'], rows[0]['host'], rows[0]['state']),
                         (epoch, 'ci-1', 'closed'))
        self.assertEqual(rows[0]['candidates'], [])
        self.assertFalse(q.ci_transition_authorize('ci-1', epoch, 'example/project', [], 8100))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'halt_authorized', 'halted'))
        self.assertTrue(q.ci_transition_release('ci-1', epoch))
        self.assertEqual([row['epoch'] for row in q.ci_resume_debts('ci-1')], [epoch])
        from ameesh.storage.postgres.host_lifecycle import HostLifecycle
        generation = q.control('ci-1')['generation']
        self.assertFalse(HostLifecycle(self.db).open_claims('ci-1', generation, require_busy=False))
        self.assertIsNone(q.ci_transition_acquire('ci-1', 60))
        guard = q.ci_resume_acquire('ci-1', epoch, 60)
        self.assertGreater(guard, epoch)
        self.assertFalse(q.ci_resume_complete('ci-1', guard + 1, epoch))
        self.assertEqual(q.ci_transition_current()['phase'], 'recovering')
        self.assertTrue(q.ci_resume_complete('ci-1', guard, epoch))
        self.assertEqual(q.ci_resume_debts('ci-1'), [])
        self.db.execute("UPDATE host_lifecycle SET mode='draining' WHERE host='ci-1'")

    def test_expired_slot_requires_reconciliation_and_fences_old_epoch(self):
        q = Queue(self.db)
        first = q.ci_transition_acquire('ci-1', 60)
        self.assertIsNotNone(first)
        self.assertIsNone(q.ci_transition_acquire('ci-2', 60))
        self.db.execute("UPDATE ci_vm_transition_lease SET expires_at=clock_timestamp()-interval '1 second'")
        self.assertFalse(q.ci_transition_renew('ci-1', first, 60))
        self.assertIsNone(q.ci_transition_acquire('ci-2', 60))
        self.assertFalse(q.ci_transition_current()['valid'])
        self.assertFalse(q.ci_transition_release('ci-1', first))
        self.assertTrue(q.ci_transition_phase('ci-1', first, 'draining', 'resuming'))
        self.assertTrue(q.ci_transition_phase('ci-1', first, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_release('ci-1', first))
        second = q.ci_transition_acquire('ci-2', 60)
        self.assertGreater(second, first)
        self.assertFalse(q.ci_transition_release('ci-1', first))
        self.assertTrue(q.ci_transition_renew('ci-2', second, 60))
        self.assertTrue(q.ci_transition_authorize('ci-2', second, 'example/project', [], 7200))
        self.assertTrue(q.ci_transition_phase('ci-2', second, 'halt_authorized', 'halted'))
        self.assertTrue(q.ci_transition_release('ci-2', second))

    def test_return_and_halt_authorization_are_ordered_on_same_row(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-1', 60)
        self.assertTrue(q.ci_transition_request_return('ci-1'))
        self.assertFalse(q.ci_transition_authorize('ci-1', epoch, 'example/project', [], 7200))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'draining', 'resuming'))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_release('ci-1', epoch))
        epoch = q.ci_transition_acquire('ci-1', 60)
        self.assertTrue(q.ci_transition_authorize('ci-1', epoch, 'example/project', [], 7200))
        self.assertTrue(q.ci_transition_request_return('ci-1'))
        self.assertTrue(q.ci_transition_current()['return_requested'])
        self.assertFalse(q.ci_transition_release('ci-1', epoch))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'halt_authorized', 'halted'))
        self.assertFalse(q.ci_transition_release('ci-1', epoch))
        self.assertTrue(q.ci_transition_current()['return_requested'])
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'halted', 'resuming'))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_release('ci-1', epoch))

    def test_loss_event_is_durable_and_duplicate_does_not_change_evidence(self):
        q = Queue(self.db)
        event = {'repo': 'example/project', 'run_id': 12, 'run_attempt': 1,
                 'head_sha': 'a' * 40, 'job_id': 34,
                 'runner_name': 'ci-1-1', 'criterion': 'annotations unreadable'}
        self.assertTrue(q.ci_runner_loss_emit('ci-1', event))
        self.assertFalse(q.ci_runner_loss_emit('ci-1', dict(event, criterion='no completed step')))
        rows = self.db.query('SELECT * FROM ci_vm_runner_loss WHERE repo=%s AND run_id=%s',
                             ('example/project', 12))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['criterion'], 'annotations unreadable')
        self.assertEqual(rows[0]['host'], 'ci-1')
        self.assertEqual(rows[0]['state'], 'pending')
        self.assertTrue(q.ci_runner_loss_emit('ci-1', dict(event, run_attempt=2)))
        with self.assertRaises(ValueError):
            q.ci_runner_loss_emit('ci-1', dict(event, run_id=True))

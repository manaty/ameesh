# SPDX-License-Identifier: AGPL-3.0-only
"""The CI transition slot remains fenced across worker transactions."""
from tests.support import PgTestCase
from ameesh.storage.postgres.vm_adapter import Queue


class TransitionLeaseTest(PgTestCase):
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
        self.assertTrue(q.ci_transition_phase('ci-2', second, 'draining', 'halt_authorized'))
        self.assertTrue(q.ci_transition_phase('ci-2', second, 'halt_authorized', 'halted'))
        self.assertTrue(q.ci_transition_release('ci-2', second))

    def test_return_and_halt_authorization_are_ordered_on_same_row(self):
        q = Queue(self.db)
        epoch = q.ci_transition_acquire('ci-1', 60)
        self.assertTrue(q.ci_transition_request_return('ci-1'))
        self.assertFalse(q.ci_transition_phase('ci-1', epoch, 'draining', 'halt_authorized'))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'draining', 'resuming'))
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'resuming', 'idle'))
        self.assertTrue(q.ci_transition_release('ci-1', epoch))
        epoch = q.ci_transition_acquire('ci-1', 60)
        self.assertTrue(q.ci_transition_phase('ci-1', epoch, 'draining', 'halt_authorized'))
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
        rows = self.db.query('SELECT * FROM ci_vm_runner_loss')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['criterion'], 'annotations unreadable')
        self.assertEqual(rows[0]['host'], 'ci-1')
        self.assertEqual(rows[0]['state'], 'pending')
        self.assertTrue(q.ci_runner_loss_emit('ci-1', dict(event, run_attempt=2)))
        with self.assertRaises(ValueError):
            q.ci_runner_loss_emit('ci-1', dict(event, run_id=True))

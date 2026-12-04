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
        self.assertTrue(q.ci_transition_release('ci-1', first))
        second = q.ci_transition_acquire('ci-2', 60)
        self.assertGreater(second, first)
        self.assertFalse(q.ci_transition_release('ci-1', first))
        self.assertTrue(q.ci_transition_renew('ci-2', second, 60))
        self.assertTrue(q.ci_transition_release('ci-2', second))

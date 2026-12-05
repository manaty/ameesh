# SPDX-License-Identifier: AGPL-3.0-only
"""Autocommit storage interface for the CI transition controller.

Construct with the worker's autocommit connection, never a transaction handle:
remote and GitHub calls must happen after each storage operation commits.
"""
from .storage.postgres.vm_adapter import Queue


class Lease:
    def __init__(self, db):
        self.queue = Queue(db)

    def acquire(self, host, ttl_s, proof_after=None):
        return self.queue.ci_transition_acquire(host, ttl_s, proof_after)

    def renew(self, host, epoch, ttl_s):
        return self.queue.ci_transition_renew(host, epoch, ttl_s)

    def phase(self, host, epoch, expected, target):
        return self.queue.ci_transition_phase(host, epoch, expected, target)

    def authorize(self, host, epoch, repo, candidates, timeout_s, *, validate=None):
        return self.queue.ci_transition_authorize(host, epoch, repo, candidates, timeout_s,
                                                  validate=validate)

    def halt_started(self, host, epoch):
        return self.queue.ci_inspection_halt_started(host, epoch)

    def release(self, host, epoch):
        return self.queue.ci_transition_release(host, epoch)

    def current(self):
        return self.queue.ci_transition_current()

    def acquire_resume(self, host, epoch, ttl_s):
        return self.queue.ci_resume_acquire(host, epoch, ttl_s)

    def complete_resume(self, host, guard_epoch, epoch):
        return self.queue.ci_resume_complete(host, guard_epoch, epoch)

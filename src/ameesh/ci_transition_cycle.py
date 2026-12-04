# SPDX-License-Identifier: AGPL-3.0-only
"""Fail-closed sequencing for a CI VM transition (#9779).

The lease operations supplied here must commit independently before returning.
The caller must serialize this sequence with changes to its stop intent. This
module does not install or activate the endpoint and does not release a slot:
the caller must first prove a halt or reconcile a completed recovery.
"""
from . import ci_transition_guard


class Refused(RuntimeError):
    pass


def start(host, repo, runner_names, read, lease, remote, still_requested, *, ttl_s):
    """Drain and request halt, retaining the durable slot for reconciliation.

    ``remote(verb, epoch)`` has an ambiguous outcome on any exception. In
    particular, never infer from a timeout that a remote command stopped, and
    never automatically release the lease in an exception handler.
    """
    if not ci_transition_guard.before_drain(read, repo, runner_names):
        raise Refused('CI not idle before drain')
    epoch = lease.acquire(host, ttl_s)
    if epoch is None:
        raise Refused('CI transition slot occupied')
    if type(epoch) is not int or epoch < 1:
        raise Refused('invalid transition epoch')
    if not still_requested() or not lease.renew(host, epoch, ttl_s):
        raise Refused('CI transition no longer authorized')
    # The slot may have been occupied during the first read; repeat the
    # evidence after acquisition so it describes this serialized transition.
    if not ci_transition_guard.before_drain(read, repo, runner_names):
        raise Refused('CI not idle before drain')
    if not still_requested() or not lease.renew(host, epoch, ttl_s):
        raise Refused('CI transition no longer authorized')
    remote('quiesce', epoch)
    if not ci_transition_guard.after_drain(read, repo, runner_names):
        raise Refused('CI busy after drain')
    if not still_requested() or not lease.renew(host, epoch, ttl_s):
        raise Refused('CI transition no longer authorized')
    remote('status', epoch)
    # Status and network reads can take time. Revalidate the caller's stop
    # intent and lease immediately before sending the irreversible request.
    if not still_requested() or not lease.renew(host, epoch, ttl_s):
        raise Refused('CI transition no longer authorized')
    remote('halt', epoch)
    return epoch

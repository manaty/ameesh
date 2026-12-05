# SPDX-License-Identifier: AGPL-3.0-only
"""Fail-closed sequencing for a CI VM transition (#9779).

The lease operations supplied here must commit independently before returning.
The return path must serialize its intent with the phase CAS. This module does
not install or activate the endpoint. A sent halt retains its slot
until the caller proves the halt or reconciles a completed recovery.
"""
from . import ci_transition_guard
from datetime import datetime, timezone


class Refused(RuntimeError):
    pass


class RecoveryPending(RuntimeError):
    """The slot remains held; remote recovery could not be proved."""


def start(host, repo, runner_names, read, lease, remote, still_requested, *, ttl_s, proof_after=None,
          prepared=None, sent=None, reservation_observe=None, reservation_validate=None):
    """Drain and request halt, retaining the durable slot after halt is sent.

    ``remote(verb, epoch)`` has an ambiguous outcome on any exception. A
    failed quiesce or halt therefore retains the slot for reconciliation. If
    quiesce returned successfully and halt has not been sent, a failed proof
    or revoked intent invokes recovery; only its confirmed success permits
    release. A process killed at any point leaves its committed slot intact.
    """
    if not ci_transition_guard.before_drain(read, repo, runner_names):
        raise Refused('CI not idle before drain')
    epoch = (lease.acquire(host, ttl_s) if proof_after is None
             else lease.acquire(host, ttl_s, proof_after))
    if epoch is None:
        raise Refused('CI transition slot occupied')
    if type(epoch) is not int or epoch < 1:
        raise Refused('invalid transition epoch')
    quiesce_started = quiesce_done = halt_started = authorization_uncertain = False
    try:
        if not still_requested() or not lease.renew(host, epoch, ttl_s):
            raise Refused('CI transition no longer authorized')
        # The slot may have been occupied during the first read; repeat the
        # evidence after acquisition so it describes this serialized transition.
        if not ci_transition_guard.before_drain(read, repo, runner_names):
            raise Refused('CI not idle before drain')
        if not still_requested() or not lease.renew(host, epoch, ttl_s):
            raise Refused('CI transition no longer authorized')
        quiesce_at = datetime.now(timezone.utc)
        quiesce_started = True
        remote('quiesce', epoch)
        quiesce_done = True
        if prepared is not None and not prepared(epoch):
            raise Refused('CI halt intent superseded')
        if not ci_transition_guard.after_drain(read, repo, runner_names):
            raise Refused('CI busy after drain')
        if not still_requested() or not lease.renew(host, epoch, ttl_s):
            raise Refused('CI transition no longer authorized')
        remote('status', epoch)
        if not still_requested() or not lease.renew(host, epoch, ttl_s):
            raise Refused('CI transition no longer authorized')
        candidates = ci_transition_guard.halt_candidates(read, repo, runner_names, quiesce_at)
        observation = reservation_observe() if reservation_observe is not None else None
        if not still_requested() or not lease.renew(host, epoch, ttl_s):
            raise Refused('CI transition no longer authorized')
        # This committed CAS is the linearization point against return intent.
        # If its outcome is unknown, recovery must inspect the durable phase.
        authorization_uncertain = True
        timeout_s = 60 * (15 + max((candidate.get('timeout_minutes') or 120
                                    for candidate in candidates), default=120))
        if reservation_observe is None:
            authorized = lease.authorize(host, epoch, repo, candidates, timeout_s)
        else:
            if reservation_validate is None:
                raise Refused('CI reservation validation unavailable')
            authorized = lease.authorize(
                host, epoch, repo, candidates, timeout_s,
                validate=lambda tx: reservation_validate(tx, observation))
        authorization_uncertain = False
        if not authorized:
            raise Refused('CI halt authorization refused')
        halt_started = True
        if not lease.halt_started(host, epoch):
            raise RecoveryPending('CI halt inspection deadline unconfirmed')
        remote('halt', epoch)
        if sent is not None and not sent(epoch):
            raise RecoveryPending('CI halt marker unconfirmed')
        return epoch
    except Exception:
        if authorization_uncertain:
            raise RecoveryPending('CI halt authorization outcome unknown') from None
        if not quiesce_started or (quiesce_done and not halt_started):
            # The quiesce command has exited; no halt can be in flight.
            # The remote lock excludes the watchdog and any local halt.
            try:
                if not lease.phase(host, epoch, 'draining', 'resuming'):
                    raise RecoveryPending('CI recovery phase unconfirmed')
                if quiesce_started:
                    remote('resume', epoch)
                if not lease.phase(host, epoch, 'resuming', 'idle'):
                    raise RecoveryPending('CI recovery completion unconfirmed')
                released = lease.release(host, epoch)
            except Exception:
                raise RecoveryPending('CI transition recovery unconfirmed') from None
            if not released:
                raise RecoveryPending('CI transition slot release unconfirmed') from None
        # A quiesce or halt with an unknown outcome is never inferred complete.
        raise

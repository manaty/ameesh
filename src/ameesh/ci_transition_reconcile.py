# SPDX-License-Identifier: AGPL-3.0-only
"""Reconcile a committed CI transition after a lost worker or SSH reply.

Lease methods commit before returning; provider and remote calls run outside
database transactions. A nonterminal or uncertain result always keeps the slot.
"""


class Pending(RuntimeError):
    """The transition could not be proved complete; keep the slot."""


def reserve_return(lease, host, resume_epoch, provider_state, *, ttl_s):
    """Reserve a new guard only after the provider proves this VM running."""
    try:
        state = provider_state(host)
    except Exception as exc:
        raise Pending('provider state unavailable') from exc
    if state != 'running':
        raise Pending('VM is not proven running')
    guard = lease.acquire_resume(host, resume_epoch, ttl_s)
    if guard is None:
        raise Pending('CI recovery slot unavailable')
    return guard


def reconcile(lease, remote, provider_state, runners_online=None, halt_sent=None):
    """Advance at most one observed transition using fresh provider evidence.

    ``remote(host, verb, epoch)`` must implement the VM epoch fence. Provider
    state is ``running``, ``stopped`` or ``stopped in place``; other values
    prove nothing.
    A stopped host with a pending return is left for the normal power-on path.
    """
    slot = lease.current()
    host, epoch, phase = slot['host'], slot['epoch'], slot['phase']
    if host is None:
        return 'idle'
    if phase == 'idle':
        if not lease.release(host, epoch):
            raise Pending('slot release unconfirmed')
        return 'released'
    if phase == 'halted' and not slot['return_requested']:
        if not lease.release(host, epoch):
            raise Pending('slot release unconfirmed')
        return 'released'
    if phase not in ('draining', 'halt_authorized', 'halted', 'resuming', 'recovering'):
        raise Pending('unknown transition phase')
    try:
        state = provider_state(host)
    except Exception as exc:
        raise Pending('provider state unavailable') from exc
    if phase == 'halted' and state in ('stopped', 'stopped in place', 'starting'):
        return 'return after halt'
    if state in ('stopped', 'stopped in place') and phase == 'halt_authorized':
        if not lease.halt_started(host, epoch):
            raise Pending('inspection deadline unconfirmed')
        if halt_sent is not None and not slot['return_requested'] and not halt_sent(epoch):
            raise Pending('CI halt marker unconfirmed')
        if not lease.phase(host, epoch, 'halt_authorized', 'halted'):
            raise Pending('halt proof superseded')
        return 'halted'
    if state != 'running':
        raise Pending('VM is not proven running or halted')
    if phase == 'recovering':
        resume_epoch = slot.get('resume_epoch')
        if type(resume_epoch) is not int or resume_epoch < 1:
            raise Pending('recovery epoch unavailable')
        try:
            remote(host, 'resume', resume_epoch)
            if runners_online is None or runners_online(host) is not True:
                raise Pending('runners not proven online')
        except Exception as exc:
            raise Pending('CI recovery proof unavailable') from exc
        if not lease.complete_resume(host, epoch, resume_epoch):
            raise Pending('CI recovery completion unconfirmed')
        return 'resumed'
    if phase == 'halt_authorized' and not slot['return_requested']:
        try:
            remote(host, 'status', epoch)
            if not lease.halt_started(host, epoch):
                raise Pending('inspection deadline unconfirmed')
            remote(host, 'halt', epoch)
            if halt_sent is not None and not halt_sent(epoch):
                raise Pending('CI halt marker unconfirmed')
        except Exception as exc:
            raise Pending('halt outcome unconfirmed') from exc
        return 'halt requested'
    if phase != 'resuming':
        if not lease.phase(host, epoch, phase, 'resuming'):
            raise Pending('resume phase superseded')
    try:
        remote(host, 'resume', epoch)
        if runners_online is not None and runners_online(host) is not True:
            raise Pending('runners not proven online')
    except Exception as exc:
        raise Pending('resume outcome unconfirmed') from exc
    if not lease.phase(host, epoch, 'resuming', 'idle'):
        raise Pending('resume completion unconfirmed')
    if not lease.release(host, epoch):
        raise Pending('slot release unconfirmed')
    return 'resumed'

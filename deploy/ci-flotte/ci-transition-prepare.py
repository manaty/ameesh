#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Prepare the local recovery obligation before a CI drain (#9779).

These helpers are called by the future privileged dispatch. They do not
acquire the durable, cross-host lease or initiate a shutdown.
"""


def prepare(epoch, delay_s, journal, watchdog, exclusion):
    # Serializes journal creation and timer arming with recovery. A failure
    # leaves the journal in place for reconciliation; no drain has begun.
    with exclusion.transition_lock():
        exclusion.ensure_not_stopping()
        journal.begin(epoch)
        watchdog.arm(epoch, delay_s)


def before_stop(epoch, journal, watchdog):
    """Return the hook called while the drain holds the shared local lock."""
    def record(unit):
        watchdog.require_armed(epoch)
        journal.record(epoch, unit)
    return record


def drain_once(epoch, delay_s, expected, journal, watchdog, exclusion, drain, host):
    """Prepare recovery and perform one bounded pass over the enrolled units.

    Any refusal after preparation leaves the journal and watchdog intact;
    the caller must request recovery. The caller must independently hold the
    durable transition lease and obtain both GitHub proofs before any halt.
    """
    if (not isinstance(expected, (set, frozenset)) or not expected
            or any(not isinstance(unit, str) or not drain.UNIT_RE.fullmatch(unit)
                   for unit in expected)):
        raise ValueError('invalid enrolled runner units')
    if set(drain.runner_units(host.active_units())) != expected:
        raise RuntimeError('active runners differ from enrollment')
    prepare(epoch, delay_s, journal, watchdog, exclusion)
    host.before_stop = before_stop(epoch, journal, watchdog)
    remaining = drain.one_pass(host, True, 'stop', False, lambda _message: None)
    if remaining:
        raise RuntimeError('runner drain incomplete')
    # Recovery and this proof share the same lock. If the watchdog has fired,
    # the caller must not interpret a completed pass as permission to halt.
    with exclusion.transition_lock():
        exclusion.ensure_not_stopping()
        watchdog.require_armed(epoch)
        data = journal.read()
        if data['epoch'] != epoch or set(data['units']) != expected:
            raise RuntimeError('drain journal differs from enrollment')
        if drain.runner_units(host.active_units()):
            raise RuntimeError('runner remains active after drain')


def ready_check(epoch, expected, journal, watchdog, drain, host, systemd):
    """Check local obligations while the caller holds the shared lock."""
    if (type(epoch) is not int or epoch < 1
            or not isinstance(expected, (set, frozenset)) or not expected
            or any(not isinstance(unit, str) or not drain.UNIT_RE.fullmatch(unit)
                   for unit in expected)):
        raise ValueError('invalid transition or enrolled runner units')

    data = journal.read()
    if data['epoch'] != epoch or set(data['units']) != expected:
        raise RuntimeError('drain journal differs from enrollment')
    if drain.runner_units(host.active_units()):
        raise RuntimeError('runner remains active after drain')
    # state() refuses unloaded units and pending systemd jobs.
    if any(systemd.state(unit) != 'inactive' for unit in expected):
        raise RuntimeError('runner stop is not complete')
    watchdog.require_armed(epoch)
    return True


def halt_once(epoch, expected, journal, watchdog, exclusion, drain, host, systemd):
    """Enqueue halt under the recovery lock after repeating local proofs.

    The caller must independently hold the durable transition lease and have
    obtained the final GitHub proof. The watchdog remains armed until shutdown.
    """
    exclusion.enqueue_poweroff(lambda: ready_check(epoch, expected, journal,
                                                   watchdog, drain, host, systemd))

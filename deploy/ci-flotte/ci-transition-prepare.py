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

# SPDX-License-Identifier: AGPL-3.0-only
"""#10097: a staging sequence wakes the agent VMs drained at rest first.

Canon §4 drains an idle burst host (claims closed, then `idle-drained`, the
adapter stops its compute); canon §14 requires every agent VM in the staging
sequence. Without this step the sequence met a stopped VM and its preflight
ended on a mute `verifier/ko` (release 2.13.6).

Before the sequence, the executor asks the return of every agent VM drained
automatically, by the same path as `ameesh host undrain`
(`host_release.request_return`: return intent, `busy` hook, claims reopened
only after a fresh reading), and waits within a bound until each one is back
(claims open, a reading taken after the request). Otherwise the refusal names
it (« hôte drainé non revenu »), before any host operation, instead of a mute
`verifier/ko`.

The woken host is not drained again while the request is live: #10031's
`host_release._staging_hold` refuses the automatic drain for a pending or
running request without a blocked reason. It goes back to the ordinary idle
drain once the sequence ends (or the wait is refused). Only automatic drains
are reversed here: a drain a human asked for, an owner hold and a lost host
are left as before (reported by #9984 when the adapter proved the stop,
required otherwise). The server and the workstation stay reportable as
before: only the `agents` hosts of the canon topology are read.
"""
from __future__ import annotations

import time

from . import host_holds, host_release, storage

#: bound of the wait for every woken VM (boot, runner, first reading)
WAKE_TIMEOUT_S = 1200.0
WAKE_POLL_S = 15.0
NOT_RETURNED = "hôte drainé non revenu"


def drained(row) -> bool:
    """The host is withdrawn and its claims are not open again."""
    if not row:
        return False
    mode = row.get("mode")
    if mode == "draining":
        return True
    return mode == "returning" and not row.get("claims_open")


def back(cfg, db, host, row, *, since: float, now: float) -> bool:
    """Claims open again and a reading taken after `since`."""
    if row is not None and row.get("mode") not in (None, "available") and not (
            row.get("mode") == "returning" and row.get("claims_open")):
        return False
    return host_release._fresh_reading(cfg, db, host, now=now, after=since) is not None


def _describe(row) -> str:
    if not row:
        return "aucun contrôle"
    text = "mode %s, hook %s" % (row.get("mode"), row.get("hook_state") or "-")
    if row.get("release_error"):
        text += ", erreur %s" % str(row["release_error"])[:120]
    return text


def targets(db, agents) -> list:
    """The sequence's agent VMs drained automatically, outside an owner hold."""
    api = storage.of(db).host_lifecycle
    holds = host_holds.live(db)
    wake = []
    for host in agents:
        row = api.get(host)
        if drained(row) and row.get("automatic") and not holds.get(host):
            wake.append(host)
    return wake


def wake(cfg, db, hosts, *, actor: str, timeout_s: float = WAKE_TIMEOUT_S,
         interval_s: float = WAKE_POLL_S, clock=time.time, sleep=time.sleep,
         stopped=lambda: False) -> str | None:
    """Ask the return of `hosts` and wait until each is back; the refusal or None.

    The return is asked again at every poll: `request_return` is idempotent,
    and it is the step that reopens the claims once the fresh reading exists
    (the release scanner of the runners does the same)."""
    api = storage.of(db).host_lifecycle
    since = clock()
    deadline = since + max(0.0, float(timeout_s))
    errors: dict = {}
    while True:
        waiting = []
        for host in hosts:
            row = api.get(host)
            if back(cfg, db, host, row, since=since, now=clock()):
                continue
            try:
                row = host_release.request_return(cfg, db, host, actor=actor)
                errors.pop(host, None)
            except (ValueError, OSError) as exc:
                errors[host] = str(exc)[:160]
            if not back(cfg, db, host, row, since=since, now=clock()):
                waiting.append((host, row))
        if not waiting:
            return None
        if stopped():
            return "execution lease lost while waking " + ", ".join(h for h, _ in waiting)
        if clock() >= deadline:
            return "%s en %.0f s: %s" % (NOT_RETURNED, float(timeout_s), "; ".join(
                "%s (%s)" % (host, errors.get(host) or _describe(row))
                for host, row in waiting))
        sleep(max(0.0, min(float(interval_s), deadline - clock())))

# SPDX-License-Identifier: AGPL-3.0-only
"""#9660 (manaty/ameesh#6891): the host-canon pass of `ameesh notify`.

Case: mac-ellietpk stayed silently dead for 14 days. Its `canon_state` was
`invalid` (an unknown installed module), its runner kept publishing readings
so `ameesh hosts` looked healthy, and its gate never let an admitted agent
take a lease again. No pass said so.

For each host with fresh readings and admitted agents (placed on the host,
run by a runner, neither stopped, retired nor operator-paused), two alerts
go to the responsible human of the host, and to the fleet operator when one
is configured:

* `host_canon_invalid`: a canon these agents follow is not `ok` (`invalid`,
  `unreadable`, or refused by a module) for longer than the grace period
  (30 min by default), measured from `canon_state.status_since` (0628). The
  alert carries the reason code and the canon commit.
* `host_gate_closed`: none of these agents has held a lease (lease expiry or
  turn) for longer than N hours (24 h by default). It is left out for a host
  that already has `host_canon_invalid`: one cause, one mail.

The pass writes nothing. An alert lasts as long as its cause: it is resolved
once the canon is back `ok` and the host holds its leases again. Each host
gives at most one alert per canon and per recipient, and the pass stops at
`MAX_HOSTS` hosts.
"""
from __future__ import annotations

import re

from . import resources, storage

TYPES = ("host_canon_invalid", "host_gate_closed")

#: grace before a non-`ok` canon is alerted (a sync that fails once and
#: succeeds at its next attempt says nothing)
DEFAULT_GRACE_S = 30 * 60.0
#: how long admitted agents may hold no lease on a living host
DEFAULT_NO_LEASE_S = 24 * 3600.0
#: bound of the pass: hosts considered, in name order
MAX_HOSTS = 64

_REASON = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def reason_code(state: dict) -> str:
    """`refused` for a module refusal, else the first word of the diagnostic
    (`project-modules-invalid`), else the status."""
    if state.get("refused_commit"):
        return "refused"
    match = _REASON.match(str(state.get("diagnostic") or "").strip())
    return match.group(0) if match else str(state.get("status") or "unknown")


def admitted_agents(listing, host: str) -> list[dict]:
    """The agents a runner of `host` should be holding leases for."""
    out = []
    for row in listing:
        if (row.get("host") or "") != host:
            continue
        if (row.get("mode") or "execute") != "execute":
            continue                    # `externe`: no runner, no lease
        if row.get("status") == "stopped" or row.get("retired_ts") is not None \
                or row.get("operator_paused"):
            continue
        out.append(row)
    return out


def last_lease(agents, now: float) -> float | None:
    """The last instant one of `agents` held a lease: a lease expiry (never
    later than now), a turn, or its creation; None when nothing is known."""
    seen = []
    for row in agents:
        for key in ("lease_expires_ts", "last_turn_ts", "created_ts"):
            value = resources.finite_float(row.get(key))
            if value is not None:
                seen.append(min(value, now))
    return max(seen) if seen else None


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 86400:
        return "%dd%02dh" % (seconds // 86400, seconds % 86400 // 3600)
    if seconds >= 3600:
        return "%dh%02d" % (seconds // 3600, seconds % 3600 // 60)
    return "%d min" % (seconds // 60)


def project(states, readings, listing, now: float, *, grace_s: float = DEFAULT_GRACE_S,
            no_lease_s: float = DEFAULT_NO_LEASE_S, fresh_s: float = 600.0,
            responsibles=None, operator: str | None = None, excluded=()) -> list:
    """The alerts over already read evidence (no read, no write).

    `states`: `canon_state` rows (`status_rows`); `readings`: {host: last
    reading}; `responsibles`: {host: responsible human of its Host card};
    `excluded`: hosts held, drained or released (their silence is wanted)."""
    from .exploitation import _alert
    responsibles = responsibles or {}
    by_host: dict[str, list] = {}
    for state in states or ():
        by_host.setdefault(str(state.get("host") or ""), []).append(state)
    out = []
    hosts = sorted(h for h, r in (readings or {}).items()
                   if h and h not in excluded
                   and resources.finite_float((r or {}).get("sampled_ts")) is not None
                   and 0 <= now - float(r["sampled_ts"]) <= fresh_s)
    for host in hosts[:MAX_HOSTS]:
        agents = admitted_agents(listing, host)
        if not agents:
            continue
        names = sorted(str(a.get("name")) for a in agents)
        keys = {str(a.get("canon") or "") for a in agents}
        # (human, role): None lets notify route by the host (canon card,
        # then the default human)
        recipients = [(responsibles.get(host), "host")]
        if operator and operator != responsibles.get(host):
            recipients.append((operator, "operator"))
        raised = []
        for state in by_host.get(host, ()):
            if state.get("status") == "ok" or str(state.get("canon") or "") not in keys:
                continue
            since = resources.finite_float(state.get("status_since_ts"))
            if since is None or now - since < grace_s:
                continue
            code = reason_code(state)
            commit = state.get("refused_commit") or state.get("last_good_commit") or None
            canon = str(state.get("canon") or "")
            detail = ("host %s: canon %s is %s for %s (%s; commit %s) while its runner "
                      "publishes readings; its gate admits no turn for %s. Fix the "
                      "cause on the host (diagnostic: %s), then check `ameesh hosts %s`"
                      % (host, canon or "default", state.get("status"),
                         _duration(now - since), code, (commit or "none")[:12],
                         ", ".join(names), str(state.get("diagnostic") or "—")[:300],
                         host))
            raised.append(canon)
            for human, role in recipients:
                out.append(_alert(
                    "host_canon_invalid", None, since, int(now - since), int(grace_s),
                    detail, host=host, canon=canon, status=state.get("status"),
                    reason=code, commit=commit, agents=names, responsible=human,
                    recipient=role))
        if raised:
            continue
        last = last_lease(agents, now)
        if last is None or now - last < no_lease_s:
            continue
        detail = ("host %s publishes readings but none of its admitted agents (%s) has "
                  "held a lease for %s (threshold %s): its gate lets no turn through. "
                  "Look at `ameesh hosts %s` and the runner's journal on the host"
                  % (host, ", ".join(names), _duration(now - last), _duration(no_lease_s),
                     host))
        for human, role in recipients:
            out.append(_alert(
                "host_gate_closed", None, last, int(now - last), int(no_lease_s), detail,
                host=host, agents=names, responsible=human, recipient=role))
    return out


def alerts(cfg, db, listing, now: float, *, canons, readings, held_hosts=(),
           grace_s: float = DEFAULT_GRACE_S, no_lease_s: float = DEFAULT_NO_LEASE_S,
           operator: str | None = None) -> list:
    """Read the canon states and the lifecycle controls, then `project`."""
    if (grace_s <= 0 and no_lease_s <= 0) or not readings:
        return []
    try:
        states = storage.of(db).canon.status_rows()
    except Exception:  # noqa: BLE001 - schema behind (0628): no grace, no alert
        states = []
    if grace_s <= 0:
        states = []
    if no_lease_s <= 0:
        no_lease_s = float("inf")
    try:
        controls = storage.of(db).host_lifecycle.listing()
    except Exception:  # noqa: BLE001 - an unreadable control silences nothing
        controls = []
    excluded = set(held_hosts) | {
        row["host"] for row in controls
        if row.get("mode") != "available" or not row.get("claims_open", True)}
    from . import canon as canon_mod
    responsibles = {}
    for host in readings:
        fiche = canon_mod.find_host(canons or [], host)
        if fiche is not None and fiche.responsible:
            responsibles[host] = fiche.responsible
    from .exploitation import host_unsampled_after_s
    return project(states, readings, listing, now, grace_s=grace_s, no_lease_s=no_lease_s,
                   fresh_s=host_unsampled_after_s(cfg), responsibles=responsibles,
                   operator=operator, excluded=excluded)

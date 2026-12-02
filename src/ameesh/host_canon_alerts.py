# SPDX-License-Identifier: AGPL-3.0-only
"""#9660 (manaty/ameesh#6891): the host-canon pass of `ameesh notify`.

Case: mac-ellietpk stayed silently dead for 14 days. Its `canon_state` was
`invalid` (an unknown installed module), its runner kept publishing readings
so `ameesh hosts` looked healthy, and its gate never let an admitted agent
take a lease again. No pass said so.

For each host with admitted agents (placed on the host, run by a runner,
neither stopped, retired nor operator-paused), two alerts go to the responsible human of the host, and to the fleet operator when one
is configured:

* `host_canon_invalid`: a canon these agents follow is not `ok` (`invalid`,
  `unreadable`, or refused by a module) for longer than the grace period
  (30 min by default), measured from `canon_state.status_since` (0628). The
  alert carries the reason code and the canon commit.
* `host_gate_closed`: the host publishes fresh readings, yet none of these
  agents has held a lease (lease expiry or turn) for longer than N hours (24 h by default). It is left out for a host
  that already has `host_canon_invalid`: one cause, one mail.

The pass writes nothing. An alert lasts as long as its cause: it is resolved
once the canon is back `ok` and the host holds its leases again. Each host
gives at most one alert per canon and per recipient. Every host is examined;
at most `MAX_HOSTS` hosts are alerted one by one (oldest episodes first); the
others go in one overflow alert per responsible human (and one for the
operator), each cause with its reason and commit.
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


def admitted_agents(listing, host: str | None) -> list[dict]:
    """The agents a runner of `host` (None: of any host) should be holding
    leases for."""
    out = []
    for row in listing:
        if host is not None and (row.get("host") or "") != host:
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
    admitted: dict[str, list] = {}
    for row in admitted_agents(listing, None):
        admitted.setdefault(str(row.get("host")), []).append(row)
    fresh = {h for h, r in (readings or {}).items()
             if resources.finite_float((r or {}).get("sampled_ts")) is not None
             and 0 <= now - float(r["sampled_ts"]) <= fresh_s}
    # Every host with admitted agents is examined (in memory, no read): the
    # bound applies to the alerts, never to the hosts looked at (B cx #9660).
    # (since, host, kind, detail fields) per cause
    causes = []
    for host in sorted(h for h in admitted if h and h not in excluded):
        agents = admitted[host]
        names = sorted(str(a.get("name")) for a in agents)
        keys = {str(a.get("canon") or "") for a in agents}
        raised = False
        # (a) needs no fresh reading: a canon refused on a host whose runner
        # went silent too is still a canon refused (B cx #9660)
        for state in by_host.get(host, ()):
            if state.get("status") == "ok" or str(state.get("canon") or "") not in keys:
                continue
            since = resources.finite_float(state.get("status_since_ts"))
            if since is None or now - since < grace_s:
                continue
            raised = True
            causes.append((since, host, "host_canon_invalid", names, state))
        if raised or host not in fresh:
            continue
        last = last_lease(agents, now)
        if last is None or now - last < no_lease_s:
            continue
        causes.append((last, host, "host_gate_closed", names, None))
    # oldest episodes first: the order is stable while the causes last, so
    # the cut does not make alerts come and go from one pass to the next
    causes.sort(key=lambda c: (c[0], c[1], c[2]))
    kept_hosts: list[str] = []
    #: causes beyond the bound, grouped by recipient below
    overflow: list[tuple] = []
    out = []
    for since, host, kind, names, state in causes:
        if host not in kept_hosts:
            if len(kept_hosts) >= MAX_HOSTS:
                overflow.append((since, host, kind, state))
                continue
            kept_hosts.append(host)
        # (human, role): None lets notify route by the host (canon card,
        # then the default human)
        recipients = [(responsibles.get(host), "host")]
        if operator and operator != responsibles.get(host):
            recipients.append((operator, "operator"))
        if kind == "host_canon_invalid":
            code = reason_code(state)
            commit = state.get("refused_commit") or state.get("last_good_commit") or None
            canon = str(state.get("canon") or "")
            detail = ("host %s: canon %s is %s for %s (%s; commit %s); its gate admits "
                      "no turn for %s%s. Fix the cause on the host (diagnostic: %s), then "
                      "check `ameesh hosts %s`"
                      % (host, canon or "default", state.get("status"),
                         _duration(now - since), code, (commit or "none")[:12],
                         ", ".join(names),
                         "" if host in fresh else " (and its runner publishes no fresh "
                         "reading)",
                         str(state.get("diagnostic") or "—")[:300], host))
            extra = dict(canon=canon, status=state.get("status"), reason=code,
                         commit=commit, threshold=int(grace_s))
        else:
            detail = ("host %s publishes readings but none of its admitted agents (%s) "
                      "has held a lease for %s (threshold %s): its gate lets no turn "
                      "through. Look at `ameesh hosts %s` and the runner's journal on "
                      "the host" % (host, ", ".join(names), _duration(now - since),
                                    _duration(no_lease_s), host))
            extra = dict(threshold=int(no_lease_s))
        threshold = extra.pop("threshold")
        for human, role in recipients:
            out.append(_alert(kind, None, since, int(now - since), threshold, detail,
                              host=host, agents=names, responsible=human, recipient=role,
                              **extra))
    if overflow:
        # B cx/ds (#9660): beyond the bound, each responsible human still gets
        # its own hosts, with reason and commit — one alert per human (and one
        # for the operator, who sees all). The host set is in the key: a host
        # entering the overflow makes a new mail.
        groups: dict = {}
        for since, host, kind, state in overflow:
            human = responsibles.get(host)
            groups.setdefault((human, "overflow"), []).append((since, host, kind, state))
            if operator and operator != human:
                groups.setdefault((operator, "overflow-operator"), []).append(
                    (since, host, kind, state))
        for (human, role), items in sorted(groups.items(),
                                           key=lambda kv: (kv[0][0] or "", kv[0][1])):
            lines = []
            for since, host, kind, state in items:
                if kind == "host_canon_invalid":
                    commit = (state.get("refused_commit") or state.get("last_good_commit")
                              or "none")
                    lines.append("%s: canon %s %s for %s (%s; commit %s)" % (
                        host, state.get("canon") or "default", state.get("status"),
                        _duration(now - since), reason_code(state), commit[:12]))
                else:
                    lines.append("%s: no lease for %s" % (host, _duration(now - since)))
            hosts = sorted({host for _s, host, _k, _st in items})
            out.append(_alert(
                "host_canon_invalid", None, min(i[0] for i in items), len(hosts),
                MAX_HOSTS,
                "%d host(s) with a canon refused or a closed gate, beyond the %d alerted "
                "one by one: %s. See `ameesh hosts <host>`"
                % (len(hosts), MAX_HOSTS, "; ".join(lines)),
                host=None, hosts=hosts, responsible=human, recipient=role,
                # one identity per cause: a cause added, replaced, or whose
                # refused commit changes is a new mail; unchanged causes keep
                # the key from one pass to the next (B cx #9660)
                episodes=sorted(
                    [host, kind, str(state.get("canon") or "") if state else None,
                     round(float(since)),
                     (state.get("refused_commit") or state.get("last_good_commit"))
                     if state else None]
                    for since, host, kind, state in items),
                causes=[{"host": host, "type": kind,
                         "reason": reason_code(state) if state else None,
                         "commit": (state.get("refused_commit")
                                    or state.get("last_good_commit")) if state else None}
                        for _s, host, kind, state in items]))
    return out


def alerts(cfg, db, listing, now: float, *, canons, readings, held_hosts=(),
           grace_s: float = DEFAULT_GRACE_S, no_lease_s: float = DEFAULT_NO_LEASE_S,
           operator: str | None = None) -> list:
    """Read the canon states and the lifecycle controls, then `project`."""
    if grace_s <= 0 and no_lease_s <= 0:
        return []
    readings = readings or {}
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
    for host in {str(row.get("host")) for row in listing if row.get("host")}:
        fiche = canon_mod.find_host(canons or [], host)
        if fiche is not None and fiche.responsible:
            responsibles[host] = fiche.responsible
    from .exploitation import host_unsampled_after_s
    return project(states, readings, listing, now, grace_s=grace_s, no_lease_s=no_lease_s,
                   fresh_s=host_unsampled_after_s(cfg), responsibles=responsibles,
                   operator=operator, excluded=excluded)

# SPDX-License-Identifier: AGPL-3.0-only
"""#11710 — placement priority between hosts.

The canonical placement order is the one the owner fixed for #11705/#11710:

1. the host that already carries the governance roles, within its caps;
2. the other agent hosts (baseline/capacity), lighter load first;
3. the `burst` hosts last, lighter load first; a free agent on a burst host
   neither keeps it awake nor stays attached to it when another host has room.

The host load is read from the last host reading (`load1 / cpu_count` plus the
CPU and memory PSI `some` averages, 0..1), never guessed: a host without a
readable reading sorts after a measured one inside the same class, and the
name breaks the remaining ties. No host name is hard-coded here: governance
comes from the elected roles, burst from the Host cards (`host_idle.capacities`).
"""
from __future__ import annotations

import math
from typing import Iterable, Mapping

#: rank of the governance host(s): tried first
GOVERNANCE_RANK = 0
#: rank of the other agent hosts
DEFAULT_RANK = 1
#: rank of the burst hosts: woken / filled last
BURST_RANK = 2

#: a host without a readable reading sorts after measured hosts of its class
UNKNOWN_LOAD = float("inf")


def load_score(reading: Mapping | None) -> float | None:
    """Normalised load of one host reading, lower is lighter; None if unreadable.

    CPU load per core and the CPU/memory PSI `some` averages (percent) are
    summed: each term is comparable, and any partial measure is still a
    usable prefix. A missing or malformed field contributes nothing; a
    reading with no usable field at all has no score (never a zero).
    """
    if not isinstance(reading, Mapping):
        return None
    parts: list[float] = []
    load = reading.get("load1")
    cpus = reading.get("cpu_count")
    if isinstance(load, (int, float)) and not isinstance(load, bool) \
            and math.isfinite(float(load)) and float(load) >= 0:
        value = float(load)
        if isinstance(cpus, (int, float)) and not isinstance(cpus, bool) \
                and math.isfinite(float(cpus)) and float(cpus) > 0:
            value /= float(cpus)
        parts.append(value)
    for key in ("psi_cpu_some", "psi_mem_some"):
        value = reading.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and math.isfinite(float(value)) and float(value) >= 0:
            parts.append(float(value) / 100.0)
    return sum(parts) if parts else None


def reading_scores(readings: Iterable[Mapping] | Mapping | None) -> dict:
    """`{host: score}` from an iterable or `{host: reading}` mapping."""
    out: dict = {}
    if not readings:
        return out
    rows = readings.items() if isinstance(readings, Mapping) else (
        (row.get("host"), row) for row in readings if isinstance(row, Mapping))
    for host, reading in rows:
        if not host:
            continue
        score = load_score(reading)
        if score is not None:
            out[str(host)] = score
    return out


def host_key(host, *, governance: Iterable[str] = (), burst: Iterable[str] = (),
             loads: Mapping | None = None) -> tuple:
    """Sort key: governance, other hosts, burst; then lighter load; then name."""
    name = str(host or "")
    gov = {str(value) for value in governance or () if value}
    bst = {str(value) for value in burst or () if value}
    if name in gov:
        rank = GOVERNANCE_RANK
    elif name in bst:
        rank = BURST_RANK
    else:
        rank = DEFAULT_RANK
    load = (loads or {}).get(name, UNKNOWN_LOAD)
    if not isinstance(load, (int, float)) or isinstance(load, bool):
        load = UNKNOWN_LOAD
    return (rank, float(load), name)


def ranker(*, governance: Iterable[str] = (), burst: Iterable[str] = (),
           loads: Mapping | None = None):
    """A `host -> key` callable binding one placement reading."""
    gov = tuple(governance or ())
    bst = tuple(burst or ())
    scores = dict(loads or {})

    def key(host):
        return host_key(host, governance=gov, burst=bst, loads=scores)
    return key


def governance_hosts(db) -> set:
    """Hosts holding at least one live elected governance role.

    An unreadable election is doubt but never a placement crash: no host is
    preferred rather than refusing to dispatch work.
    """
    try:
        from . import election
        names = election.governance_names(db)
    except Exception:  # noqa: BLE001 - unreadable election: neutral order
        return set()
    out: set = set()
    for name in names:
        try:
            status = election.status(db, name)
        except Exception:  # noqa: BLE001
            continue
        if status and not status.get("stopped") and status.get("holder"):
            out.add(str(status["holder"]))
    return out


def governance_hosts_from_listing(listing: Iterable[Mapping]) -> set:
    """Fallback when the election is not read: hosts carrying an elected row.

    Only rows that are not retired, stopped or ephemeral count; a `preference`
    avatar is not an elected governance role (same reading as `election`).
    """
    out: set = set()
    for row in listing or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("releve") != "election":
            continue
        if row.get("retired_ts") is not None or row.get("ephemeral"):
            continue
        if str(row.get("status") or "").strip().lower() == "stopped":
            continue
        host = str(row.get("host") or "").strip()
        if host:
            out.add(host)
    return out


def burst_hosts(*, cfg=None, canons=(), hosts: Iterable[str] = ()) -> set:
    """Hosts declared `capacity: burst` by the Host cards (`host_idle`)."""
    names = sorted({str(name) for name in hosts or () if name})
    if not names:
        return set()
    canons = list(canons or ())
    if cfg is not None and not canons:
        try:
            from . import host_release
            canons = list(host_release._canon_read(cfg)[0] or ())
        except Exception:  # noqa: BLE001 - no readable cards: no burst preference
            canons = []
    try:
        from . import host_idle
        out = set()
        for host in names:
            for card in host_idle.host_cards(canons, host):
                data = getattr(getattr(card, "fiche", None), "data", None) or {}
                if data.get("capacity") == "burst":
                    out.add(str(host))
                    break
        return out
    except Exception:  # noqa: BLE001 - unreadable cards: no burst preference
        return set()


def load_scores(db, *, now: float | None = None) -> dict:
    """`{host: score}` from the latest host readings; empty if unreadable."""
    try:
        from . import storage
        rows = storage.of(db).hosts.current(None, now=now)
        return reading_scores(rows)
    except Exception:  # noqa: BLE001 - unreadable readings: neutral order
        return {}


def priority(ctx, *, db=None, cfg=None, canons=(), listing=(), hosts=(),
             now: float | None = None) -> dict:
    """Read the placement priority once: governance, burst and host loads.

    `ctx` is an optional explicit mapping with `governance`, `burst` and
    `loads` (tests or callers that already read them); each missing entry is
    read from the live sources when `db` is given, else stays empty.
    """
    explicit = ctx if isinstance(ctx, Mapping) else {}
    listing = list(listing or ())
    all_hosts = {str(value) for value in hosts or () if value}
    all_hosts.update(str(row.get("host")) for row in listing
                     if isinstance(row, Mapping) and row.get("host"))
    governance = explicit.get("governance")
    if governance is None:
        governance = governance_hosts(db) if db is not None else set()
        if not governance:
            governance = governance_hosts_from_listing(listing)
    else:
        governance = set(governance or ())
    all_hosts.update(governance)
    burst = explicit.get("burst")
    if burst is None:
        burst = burst_hosts(cfg=cfg, canons=canons, hosts=all_hosts)
    else:
        burst = set(burst or ())
    loads = explicit.get("loads")
    if loads is None:
        loads = load_scores(db, now=now) if db is not None else {}
    else:
        loads = dict(loads or {})
    return {"governance": set(governance), "burst": set(burst),
            "loads": loads,
            "key": ranker(governance=governance, burst=burst, loads=loads)}

# SPDX-License-Identifier: AGPL-3.0-only
"""#9759 — bounded deferral of the hourly packet composition for a P1 lot.

Night of 03→04/12: a packet composed a few minutes before a lot's verdict
pushed that lot back one cycle, 1 h 05 to 1 h 17 (#9736 validated at 00:18Z,
packet at 00:20Z; #9746 validated at 23:54Z, packet at 23:51Z). mesh-design
#243142 (b) bounds the remedy, and canon §11 bis carries it:

* only a **P1** lot (`priority` 1);
* only while its verdict is **awaited on a frozen head** — the inventory
  refuses it for the verdict alone (`verdicts-missing` on the frozen head,
  or `freeze-after-verdict`), the declared freeze is its published head and
  is **less than 10 minutes old** when the deferral starts;
* at most **10 minutes**, **once per cutoff**.

A cutoff runs from one hourly carrier's creation to the next: the deferral
is spent by the first carrier created after it, whatever its outcome. The
state lives in the shared event log (`ameesh_events`, like `packet.pause`),
never in a local file: the tick runs on whichever host holds the
`mesh-design` lease, and a lease move must not grant a second deferral.
One event type, `packet.defer`, object ``paquet-horaire:<project>:<target>``:
``{"since": <epoch>, "until": <epoch>, "lots": [..], "heads": {lot: sha},
"base": <target head>, "by": …}``.

The tick runs every `PAQUET_INTERVAL_S` (600 s): the tick that starts a
deferral skips one composition and the next regular tick composes. A tick
inside the window (lease takeover, manual tick) keeps waiting only while a
deferred lot still awaits its verdict and `until - MARGIN_S` is not reached,
so timer jitter never stretches the deferral past `MAX_S`.
"""
from __future__ import annotations

import time

from . import storage

EVENT = "packet.defer"
#: only this priority defers a composition (#243142 (b))
PRIORITY = 1
#: the freeze must be younger than this when the deferral starts
FRESH_S = 600
#: a deferral lasts at most this long
MAX_S = 600
#: a later tick keeps waiting only before `until - MARGIN_S` (timer jitter)
MARGIN_S = 30
#: inventory refusals that only a verdict on the frozen head lifts
VERDICT_CAUSES = frozenset({"verdicts-missing", "freeze-after-verdict"})


def key(project: str, target: str) -> str:
    return "paquet-horaire:%s:%s" % (project, target)


def _priority(entry: dict) -> int | None:
    try:
        return int(entry.get("priority"))
    except (TypeError, ValueError):
        return None


def _same_commit(a: str, b: str) -> bool:
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def verdict_awaited(entry: dict) -> tuple[str, float] | None:
    """(frozen head, freeze time) if `entry` waits for a verdict alone, else None.

    `entry` is a candidate of `packet_candidates.inventory`. Any other
    refusal (conflict, hold, blocking verdict, unpublished freeze…) or an
    unreadable entry is not lifted by a verdict: no deferral for it.
    """
    if entry.get("ready") or entry.get("error"):
        return None
    if _priority(entry) != PRIORITY:
        return None
    codes = {str(cause.get("code") or "") for cause in entry.get("causes") or ()}
    if not codes or not codes <= VERDICT_CAUSES:
        return None
    declared = (entry.get("freeze") or {}).get("declared") or {}
    if str(declared.get("kind") or "frozen") != "frozen":
        return None
    sha = str(declared.get("sha") or "")
    head = str(entry.get("published_head") or "")
    if not _same_commit(sha, head):
        return None
    try:
        at = float(declared.get("at_ts"))
    except (TypeError, ValueError):
        return None
    return head, at


def awaited(payload: dict, now: float, *, fresh_s: float | None = FRESH_S) -> dict:
    """{lot: (head, frozen at)} of the P1 lots awaiting a verdict.

    `fresh_s` keeps the freezes younger than it (start of a deferral);
    None keeps them all (a deferral already running)."""
    found = {}
    for entry in payload.get("candidates") or ():
        seen = verdict_awaited(entry)
        if seen is None:
            continue
        head, at = seen
        if fresh_s is not None and not (now - fresh_s < at <= now + MARGIN_S):
            continue
        found[int(entry["work_item"])] = (head, at)
    return found


def current(data: dict | None, last_carrier_ts: float) -> dict | None:
    """The deferral of the running cutoff: `data` unless a carrier came after it."""
    if not isinstance(data, dict):
        return None
    try:
        since = float(data.get("since"))
    except (TypeError, ValueError):
        return None
    return data if since > float(last_carrier_ts or 0) else None


def decide(data: dict | None, payload: dict, *, now: float,
           last_carrier_ts: float) -> tuple[str, dict]:
    """("defer", state) to record or keep, ("wait", state) to keep waiting,
    ("compose", state or {}) to compose now.

    * no deferral in this cutoff, a fresh P1 freeze awaits its verdict:
      "defer" with a new state (to record);
    * a deferral in this cutoff, before `until - MARGIN_S`, one of its lots
      still awaiting its verdict: "wait";
    * otherwise "compose" (the running deferral, if any, is spent).
    """
    running = current(data, last_carrier_ts)
    if running is not None:
        lots = {int(lot) for lot in running.get("lots") or ()}
        still = sorted(set(awaited(payload, now, fresh_s=None)) & lots)
        if still and now < float(running.get("until") or 0) - MARGIN_S:
            return "wait", dict(running, waiting=still)
        return "compose", dict(running, waiting=still)
    fresh = awaited(payload, now)
    if not fresh:
        return "compose", {}
    lots = sorted(fresh)
    return "defer", {
        "since": int(now), "until": int(now + MAX_S), "lots": lots,
        "heads": {str(lot): fresh[lot][0] for lot in lots},
        "base": str(payload.get("target_head") or payload.get("base") or ""),
    }


def _events(db):
    return storage.of(db).events


def latest(db, *, project: str, target: str) -> dict | None:
    rows = _events(db).recent_type(EVENT, None, 1, object=key(project, target))
    for row in rows or ():
        data = row.get("data") if isinstance(row, dict) else None
        if isinstance(data, dict):
            return dict(data, event=row["id"])
    return None


def record(db, *, project: str, target: str, state: dict, by: str) -> dict:
    data = {name: state[name] for name in ("since", "until", "lots", "heads", "base")}
    data.update(by=by, target=target)
    data["event"] = _events(db).record(EVENT, key(project, target), project, data)
    return data


def describe(state: dict, zone=None) -> str:
    """One line for the tick's journal and the lots' notes."""
    from datetime import datetime
    until = datetime.fromtimestamp(float(state.get("until") or time.time()), zone)
    lots = ", ".join("#%s" % lot for lot in state.get("lots") or ())
    return ("composition reportée jusqu'à %s (P1 %s, verdict attendu sur une tête "
            "gelée depuis moins de %d min ; §11 bis, une fois par coupure)"
            % (until.strftime("%H:%M"), lots, FRESH_S // 60))

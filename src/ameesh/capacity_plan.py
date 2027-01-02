# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic capacity forecast; no dispatch, network or database mutations.

Times are UTC epoch seconds; estimates and gate delays are elapsed minutes.
A fresh snapshot is the event boundary: completed_ts, answered_ts, estimates
and host capacity are read again, never incrementally patched into old dates.

#9791 (manaty/ameesh#7030) extends the first forecast with the facts that a
24/7 AI schedule ignored:

* human gates and human-executed lots are dated on the Member calendar
  (``working_hours``, ``capacity``, ``absences``, ``timezone`` from #9787);
* agent slots are bounded by the hourly budget when a per-slot cost is
  configured, and host admission windows bound when a run may start;
* a p50 and a p80 date are produced per WorkPackage milestone and for the
  whole portfolio, with an explicit message when the reference duration
  table is missing, and optional ``propose-target`` documents for the
  portfolio milestones (the proposals a ``revise-forecast`` applies).
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
from statistics import median
from zoneinfo import ZoneInfo

from . import member_availability, slot_reservations
from .work_footprints import held_pairs

SCHEMA = "ameesh-capacity-plan/1"
#: The published duration table; a missing table is reported, never silently
#: replaced by a promise. The v2 table (#9774) keeps the v1 ``groups`` and
#: ``min_lots``, so both are read alike (kept equal to
#: ``estimates.REFERENCE_SCHEMAS``, which this module imports lazily).
REFERENCE_SCHEMAS = ("ameesh-estimate-reference/1", "ameesh-estimate-reference/2")
#: Explicit human actor prefix (assignee, external executor, gate approver).
HUMAN_PREFIX = "human:"
#: Bounded walk of a calendar: ten years is far beyond any open plan, and it
#: stops an unreadable card from looping.
CALENDAR_DAYS = 3660


class PlanningError(ValueError):
    """Invalid or incomplete planning inputs; never fabricate an ETA."""


def number(value, label, *, positive=False):
    if isinstance(value, bool):
        raise PlanningError("%s must be a finite number" % label)
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise PlanningError("%s must be a finite number" % label) from None
    if not math.isfinite(result) or (result <= 0 if positive else result < 0):
        raise PlanningError("%s must be %s" % (label, "positive" if positive else "nonnegative"))
    return result


def integer(value, label):
    result = number(value, label)
    if result != int(result):
        raise PlanningError("%s must be an integer" % label)
    return int(result)


def calibrated_minutes(lot, history):
    """Median actual/estimated ratio, same type/size, then type, then overall.

    Late estimates do not calibrate earlier predictions. Return the cohort
    size and ratio with every duration so the forecast remains inspectable.
    #10087 (B de docs-01) : seules les estimations de même grandeur que la
    cible calibrent — durée/effort pour un effort du module, durée/durée pour
    une estimation humaine ; une cohorte mixte ne mesure ni l'un ni l'autre.
    """
    from .estimates import estimate_metric
    metric = estimate_metric(lot)
    samples = [h for h in history if not h.get("late")
               and h.get("estimate_minutes") and h.get("actual_minutes") is not None
               and (h.get("metric") or estimate_metric(h)) == metric]
    for h in samples:
        number(h["estimate_minutes"], "historical estimate", positive=True)
        number(h["actual_minutes"], "actual duration")
    cohort = next((group for group in (
        [h for h in samples if (h.get("type"), h.get("change_size")) ==
         (lot.get("type"), lot.get("change_size"))],
        [h for h in samples if h.get("type") == lot.get("type")], samples) if group), [])
    ratio = median([float(h["actual_minutes"]) / float(h["estimate_minutes"])
                    for h in cohort]) if cohort else 1.0
    estimate = number(lot.get("estimate_minutes"), "lot #%s estimate" % lot["id"], positive=True)
    # A measured zero is valid history, but a run always occupies some time.
    return {"estimate_minutes": estimate, "estimate_metric": metric, "calibration_ratio": ratio,
            "calibration_samples": len(cohort), "duration_minutes": max(estimate * ratio, 1 / 60)}


def _slots(hosts):
    slots = []
    names = set()
    for host in hosts:
        name = str(host["name"])
        if name in names:
            raise PlanningError("duplicate host %s" % name)
        names.add(name)
        count = integer(host["slots"], "host slots")
        reserved = host.get("reservations", {})
        if sum(integer(n, "reservation") for n in reserved.values()) > count:
            raise PlanningError("reservations exceed capacity on %s" % name)
        # #5601: `project:<app>` and `class:<p>` are the live dispatcher's
        # keys (`slot_reservations`); a bare name stays a project/repository
        owners = [slot_reservations.normalize_key(owner) or str(owner)
                  for owner, n in sorted(reserved.items())
                  for _ in range(integer(n, "reservation"))]
        owners += [None] * (count - len(owners))
        slots.extend({"host": name, "slot": i + 1, "reservation": owner}
                     for i, owner in enumerate(owners))
    if not slots:
        raise PlanningError("at least one run slot is required")
    return slots


def _stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _local_day(ts, zone_name):
    try:
        zone = ZoneInfo(zone_name or "UTC")
    except Exception:  # noqa: BLE001 - an unreadable zone never dates a plan
        zone = timezone.utc
    return datetime.fromtimestamp(float(ts), zone).date().isoformat()


def _warn(code, message, **extra):
    return dict({"code": code, "message": message}, **extra)


# -- calendars ---------------------------------------------------------------

def _normalize_calendar(value, label="member calendar"):
    """A Member calendar from a canon card or from a JSON snapshot.

    The canon has already validated its fields (#9787); a standalone snapshot
    may write `working_hours` as `HH:MM-HH:MM` lists or as minute pairs.
    """
    if not isinstance(value, dict):
        raise PlanningError("%s must be an object" % label)
    zone_name = value.get("timezone")
    if not isinstance(zone_name, str) or not zone_name.strip():
        raise PlanningError("%s needs a timezone" % label)
    try:
        ZoneInfo(zone_name)
        hours = member_availability.normalized_hours(value.get("working_hours"))
        dates = member_availability.absences(value.get("absences") or [])
        capacity = member_availability.capacity(value.get("capacity"))
    except Exception as exc:  # noqa: BLE001 - ValueError, unknown zone
        raise PlanningError("%s: %s" % (label, exc)) from None
    return {"timezone": zone_name, "working_hours": hours, "absences": dates,
            "capacity": capacity}


def _calendars(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PlanningError("members must be an object")
    out = {}
    for name, calendar in value.items():
        out[str(name)] = _normalize_calendar(calendar, "member %s" % name)
    return out


def _calendar_for(name, calendars, inline=None):
    if inline is not None:
        return _normalize_calendar(inline, "gate calendar")
    if not isinstance(name, str):
        return None
    keys = [name]
    if name.startswith(HUMAN_PREFIX):
        keys.append(name[len(HUMAN_PREFIX):])
    else:
        keys.append(HUMAN_PREFIX + name)
    for key in keys:
        if key in calendars:
            return calendars[key]
    return None


def _human_calendar(human, calendars):
    return calendars.get(human) or calendars.get(HUMAN_PREFIX + human)


def _human_of(row, calendars):
    """The Member who executes a lot, or None.

    `human:<id>` is the explicit form (assignee or external executor). A bare
    name that resolves to a Member card is accepted too, as `work assign`
    does. A gate approver is handled separately (`_calendar_for`).
    """
    for key in ("executor", "assignee", "external_executor"):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value:
            continue
        if value.startswith(HUMAN_PREFIX):
            return value[len(HUMAN_PREFIX):]
        if value in calendars or HUMAN_PREFIX + value in calendars:
            return value
    return None


# -- host admission windows --------------------------------------------------

def _host_windows(host):
    """Parsed admission windows of a host: None means 24/7, [] means closed."""
    raw = host.get("windows")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise PlanningError("host %s: windows must be a list" % host.get("name"))
    if not raw:
        return []
    from . import capacity_guard
    parsed = []
    for entry in raw:
        if not isinstance(entry, str):
            raise PlanningError("host %s: windows must be strings like "
                                "\"mon-fri 09:00-17:00 Europe/Paris\"" % host.get("name"))
        window = capacity_guard.parse_window(entry)
        if window is None:
            raise PlanningError("host %s: unreadable window %r"
                                % (host.get("name"), entry))
        parsed.append(window)
    return parsed


def _host_timeline(windows, now):
    """Merged open intervals of a host for the planning horizon."""
    if windows is None:
        return None
    if not windows:
        return []
    from . import capacity_guard
    intervals = []
    first = datetime.fromtimestamp(float(now), timezone.utc).date() - timedelta(days=1)
    for window in windows:
        try:
            zone = ZoneInfo(window.get("tz") or "UTC")
        except Exception as exc:  # noqa: BLE001
            raise PlanningError("host window has an unreadable timezone") from exc
        days = set(window.get("days") or capacity_guard.DAYS)
        for offset in range(CALENDAR_DAYS + 2):
            day = first + timedelta(days=offset)
            if capacity_guard.DAYS[day.weekday()] not in days:
                continue
            midnight = datetime.combine(day, datetime.min.time(), tzinfo=zone)
            if window.get("start") is None:
                begin, finish = midnight, midnight + timedelta(days=1)
            else:
                begin = midnight + timedelta(minutes=int(window["start"]))
                finish = midnight + timedelta(minutes=int(window["end"]))
                if finish <= begin:      # a window that runs past midnight
                    finish += timedelta(days=1)
            intervals.append((begin.timestamp(), finish.timestamp()))
    intervals.sort()
    merged = []
    for begin, finish in intervals:
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged


def _host_snap(timeline, start, host):
    if timeline is None:
        return start
    for begin, finish in timeline:
        if finish <= start:
            continue
        return max(begin, start)
    raise PlanningError("host %s has no open window in the planning horizon" % host)


def _host_advance(timeline, start, seconds, host):
    if timeline is None:
        return start + seconds
    left = float(seconds)
    for begin, finish in timeline:
        if finish <= start:
            continue
        begin = max(begin, start)
        take = min(left, finish - begin)
        if take > 0:
            left -= take
            if left <= 1e-9:
                return begin + take
    raise PlanningError("host %s has no open window for this run" % host)


# -- budget ------------------------------------------------------------------

def _budget(snapshot):
    """The hourly slot budget, or None when it is not configured.

    `usd_per_hour` is the mesh budget (#L70); `slot_cost_usd_hour` is what one
    concurrent agent costs per hour (a host may override it with
    `cost_usd_hour`). Without any per-slot cost, the budget cannot bound slots:
    the plan says so instead of inventing a bound. A *partial* price model is
    refused: an unpriced host would otherwise be free, under a budget the
    caller believes enforced.
    """
    raw = snapshot.get("budget")
    if raw is None and snapshot.get("budget_usd_per_hour") is not None:
        raw = {"usd_per_hour": snapshot.get("budget_usd_per_hour")}
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PlanningError("budget must be an object")
    limit = raw.get("usd_per_hour", raw.get("per_hour_usd"))
    if limit is None:
        return None
    limit = number(limit, "budget usd_per_hour", positive=True)
    default = raw.get("slot_cost_usd_hour", raw.get("agent_cost_usd_hour"))
    default = number(default, "budget slot_cost_usd_hour", positive=True) \
        if default is not None else 0.0
    hosts = snapshot.get("hosts", [])
    # An explicit cost_usd_hour (including 0 for a deliberately free host)
    # prices that host; only hosts with no rate and no default are unpriced.
    missing = [str(host.get("name")) for host in hosts
               if host.get("cost_usd_hour") is None and default <= 0]
    priced = any(host.get("cost_usd_hour") is not None for host in hosts)
    if missing and priced:
        raise PlanningError(
            "budget usd_per_hour is configured but host(s) %s have no "
            "cost_usd_hour and budget.slot_cost_usd_hour is not set: their "
            "slots cannot be priced" % ", ".join(missing))
    modelled = default > 0 or priced
    return {"usd_per_hour": limit, "default_slot_cost_usd_hour": default,
            "modelled": modelled,
            "reason": None if modelled else
            "budget usd_per_hour is configured without a per-slot cost "
            "(budget.slot_cost_usd_hour or hosts[].cost_usd_hour): slots are not bounded"}


def _host_cost(host, budget):
    if budget is None or not budget.get("modelled"):
        return 0.0
    value = host.get("cost_usd_hour")
    if value is None:
        value = budget.get("default_slot_cost_usd_hour")
    return number(value or 0, "host %s cost_usd_hour" % host.get("name"))


def _budget_block(start, end, cost, intervals, limit):
    """Earliest start at which the candidate fits, or None.

    A run consumes its host's hourly cost for the whole interval. The bound is
    the sum of the concurrent runs; a run that would push the sum above the
    budget waits for an overlapping interval to end.
    """
    if cost <= 0 or limit is None:
        return None
    if cost > limit + 1e-9:
        raise PlanningError("a run costs %.2f $/h, above the %.2f $/h budget"
                            % (cost, limit))
    points = {start}
    for begin, finish, _ in intervals:
        if begin < end and finish > start:
            if begin > start:
                points.add(begin)
            if finish < end:
                points.add(finish)
    for point in sorted(points):
        total = cost + sum(rate for begin, finish, rate in intervals
                           if begin <= point < finish)
        if total > limit + 1e-9:
            ends = [finish for begin, finish, _ in intervals
                    if begin <= point < finish]
            return max(ends) if ends else point
    return None


# -- durations and milestones ------------------------------------------------

def _duration(lot, snapshot, history, human, quantity):
    """p50/p80 duration of one lot and the evidence behind it.

    The published reference table wins when it has a group for the lot. A
    human lot uses its estimate: the v1 table groups agents by host/harness
    and has no human profile yet. Without a table, recorded actuals calibrate
    the p50 and the p80 stays equal to it (no dispersion is invented).
    """
    ident = lot["id"]
    explicit_p50 = lot.get("p50_minutes")
    explicit_p80 = lot.get("p80_minutes")
    calibration = None
    group = None
    if explicit_p50 is not None or explicit_p80 is not None:
        p50 = number(explicit_p50 if explicit_p50 is not None else explicit_p80,
                     "lot #%s p50_minutes" % ident, positive=True)
        p80 = number(explicit_p80 if explicit_p80 is not None else explicit_p50,
                     "lot #%s p80_minutes" % ident, positive=True)
        basis = "explicit"
    elif human:
        p50 = number(lot.get("estimate_minutes"), "lot #%s estimate" % ident, positive=True)
        p80 = p50
        basis = "estimate"
    else:
        reference = snapshot.get("reference")
        if isinstance(reference, dict) and reference.get("schema") in REFERENCE_SCHEMAS:
            from . import estimates
            group = estimates.lookup(
                reference, type=lot.get("type"), size=lot.get("change_size"),
                host=lot.get("executor_host") or lot.get("host"),
                harness=lot.get("executor_harness"))
        if group is not None:
            p50 = number(group.get("median_minutes"), "reference median", positive=True)
            p80 = number(group.get("p80_minutes"), "reference p80", positive=True)
            basis = "reference"
        else:
            calibration = calibrated_minutes(lot, history)
            p50 = p80 = calibration["duration_minutes"]
            basis = "calibrated"
    p80 = max(p80, p50)
    chosen = p50 if quantity == "p50" else p80
    out = {"estimate_minutes": lot.get("estimate_minutes"),
           "p50_minutes": p50, "p80_minutes": p80,
           "duration_minutes": chosen, "duration_basis": basis,
           "p80_basis": "same as p50" if p80 == p50 else basis}
    if calibration is not None:
        out.update(calibration_ratio=calibration["calibration_ratio"],
                   calibration_samples=calibration["calibration_samples"],
                   estimate_metric=calibration["estimate_metric"])
    else:
        out.update(calibration_ratio=None, calibration_samples=0)
    if group is not None:
        out["reference_group"] = {key: group.get(key)
                                  for key in ("level", "lots", "type", "size", "host", "harness")}
    return out


def _first_block(start, end, blockers):
    hits = [block for block in blockers
            if start < block["end_ts"] and end > block["start_ts"]]
    if not hits:
        return None
    return max(hits, key=lambda block: (block["end_ts"], block["id"]))


def _milestone_timezone(package, calendars):
    responsible = (package or {}).get("responsible") or ""
    name = responsible[len(HUMAN_PREFIX):] if responsible.startswith(HUMAN_PREFIX) else responsible
    calendar = _human_calendar(name, calendars) if name else None
    return (calendar or {}).get("timezone") or "UTC"


def _span(entries, ids, timezone_name):
    rows = [entries[ident] for ident in ids if ident in entries]
    if not rows:
        return None
    start = min(row["start_ts"] for row in rows)
    end = max(row["end_ts"] for row in rows)
    return {"start_ts": start, "end_ts": end, "start": _stamp(start),
            "end": _stamp(end), "date": _local_day(end, timezone_name)}


def _milestone_forecast(snapshot, p50_entries, p80_entries, calendars):
    """p50/p80 per WorkPackage milestone (phase), plus the portfolio span."""
    packages = {str(row["id"]): row for row in snapshot.get("packages") or []
                if isinstance(row, dict) and row.get("id")}
    groups = {}
    for lot in snapshot.get("lots", []):
        ident = int(lot["id"])
        if p50_entries.get(ident) is None:
            continue
        milestone = lot.get("milestone")
        if not milestone:
            current = lot.get("package_id") or lot.get("package")
            seen = set()
            while current and current not in seen:
                seen.add(current)
                package = packages.get(str(current))
                if package is None:
                    break
                if package.get("kind") == "milestone":
                    milestone = package["id"]
                    break
                current = package.get("parent")
        if milestone:
            groups.setdefault(str(milestone), set()).add(ident)
    declared = [row for row in snapshot.get("milestones") or [] if isinstance(row, dict)]
    for row in declared:
        if row.get("id"):
            groups.setdefault(str(row["id"]), set()).update(
                int(i) for i in row.get("lots") or [] if int(i) in p50_entries)
    out = []
    for ident in sorted(groups):
        ids = sorted(groups[ident])
        package = packages.get(ident) or next(
            (row for row in declared if str(row.get("id")) == ident), {})
        zone = _milestone_timezone(package, calendars)
        p50 = _span(p50_entries, ids, zone)
        p80 = _span(p80_entries, ids, zone)
        bases = {p50_entries[i].get("duration_basis") for i in ids
                 if i in p50_entries}
        if not bases or None in bases:
            basis = "partial"
        elif len(bases) == 1:
            basis = next(iter(bases))
        else:
            basis = "mixed"
        entry = {"id": ident, "title": package.get("title") or ident,
                 "kind": package.get("kind") or "milestone",
                 "responsible": package.get("responsible"),
                 "lots": ids, "timezone": zone,
                 "p50": p50, "p80": p80, "basis": basis,
                 "reference": basis == "reference"}
        if p50 is None:
            entry["reason"] = "no lot attached"
        out.append(entry)
    # Portfolio span: every open lot of the project, not just attached ones.
    all_ids = sorted(p50_entries)
    portfolio = {"id": str(snapshot.get("project") or "portfolio"),
                 "title": str(snapshot.get("project") or "portfolio"),
                 "kind": "portfolio", "lots": all_ids,
                 "p50": _span(p50_entries, all_ids, "UTC"),
                 "p80": _span(p80_entries, all_ids, "UTC"),
                 "milestones": [row["id"] for row in out]}
    return out, portfolio


def _period(start, end):
    if start == end:
        return {"precision": "day", "value": start}
    return {"precision": "window", "start": start, "end": end}


def _proposals(snapshot, milestones, portfolio):
    """`propose-target` documents for the roadmap Project milestones.

    A `revise-forecast` consumes a published proposal (its `proposal` ID) or a
    date; these documents are the proposal side, never applied here. The
    roadmap project is read by `project_snapshot` from the live portfolio, or
    supplied directly in a standalone snapshot.
    """
    roadmaps = snapshot.get("roadmaps")
    if roadmaps is None:
        roadmaps = [snapshot.get("roadmap")]
    docs, notes = [], []
    for roadmap in roadmaps:
        if not isinstance(roadmap, dict) or not roadmap.get("id"):
            continue
        project_docs, project_notes = _project_proposals(roadmap, snapshot, milestones, portfolio)
        docs.extend(project_docs)
        notes.extend(project_notes)
    return docs, notes


def _project_proposals(roadmap, snapshot, milestones, portfolio):
    project = str(roadmap["id"])
    by_id = {row["id"]: row for row in milestones}
    meta = snapshot.get("reference_meta")
    table = meta.get("id") if isinstance(meta, dict) else None
    docs, notes = [], []
    for target in roadmap.get("milestones") or []:
        if not isinstance(target, dict) or not target.get("id"):
            continue
        ident = str(target["id"])
        source = by_id.get(ident)
        if source is None and ident == roadmap.get("delivery_milestone"):
            source = portfolio
        if source is None:
            notes.append({"milestone": ident, "reason": "no matching capacity milestone"})
            continue
        p50, p80 = source.get("p50"), source.get("p80")
        if not p50 or not p80:
            notes.append({"milestone": ident, "reason": "undated capacity milestone"})
            continue
        date = _period(p50["date"], p80["date"])
        key = "%s-%s-%s-%s" % (project, ident, p50["date"], p80["date"])
        reference = "reference table #%s" % table if table is not None \
            else "no reference table"
        doc = {"schema": "ameesh-project-decision/1",
               "decision_id": "capacity-plan-" + key.replace("/", "-"),
               "revision": roadmap.get("revision"),
               "expected_version": roadmap.get("version", 0),
               "operation": "propose-target",
               "source": {"kind": "document", "ref": "capacity-plan"},
               "data": {"milestone": ident, "date": date},
               "reason": "capacity plan p50/p80 forecast (%s)" % reference}
        docs.append(doc)
        source.setdefault("proposal", doc)
        source.setdefault("proposals", []).append(doc)
    return docs, notes


def _reference_status(snapshot):
    reference = snapshot.get("reference")
    meta = snapshot.get("reference_meta")
    meta = meta if isinstance(meta, dict) else {}
    if isinstance(reference, dict) and reference.get("schema") in REFERENCE_SCHEMAS:
        ident = meta.get("id") or reference.get("id")
        return {"published": True, "id": ident,
                "published_ts": meta.get("published_ts") or reference.get("published_ts"),
                "published_by": meta.get("published_by") or reference.get("published_by"),
                "min_lots": reference.get("min_lots"),
                "message": ("reference table #%s: p50/p80 durations by "
                            "type/size/host/harness" % ident)
                           if ident is not None else
                           "reference table (unidentified): p50/p80 durations by "
                           "type/size/host/harness"}
    return {"published": False,
            "message": "no reference table published: p50/p80 use recorded actuals or lot "
                       "estimates, and p80 equals p50"}


# -- the scheduler -----------------------------------------------------------

def _compute(snapshot, quantity="p50"):
    if not isinstance(snapshot, dict):
        raise PlanningError("snapshot must be a JSON object")
    now = number(snapshot.get("now"), "now")
    slots = _slots(snapshot["hosts"])
    calendars = _calendars(snapshot.get("members"))
    warnings = []
    host_windows = {str(host["name"]): _host_windows(host) for host in snapshot["hosts"]}
    host_timelines = {name: _host_timeline(windows, now)
                      for name, windows in host_windows.items()}
    budget = _budget(snapshot)
    if budget is not None and not budget["modelled"]:
        warnings.append(_warn("budget-unpriced", budget["reason"]))
    host_costs = {str(host["name"]): _host_cost(host, budget) for host in snapshot["hosts"]}
    rows = deepcopy(snapshot.get("lots", []))
    lots = {}
    for row in rows:
        ident = integer(row["id"], "lot id")
        if ident in lots:
            raise PlanningError("duplicate lot #%s" % ident)
        row["id"] = ident
        lots[ident] = row
    deps = {i: set(integer(d, "dependency") for d in r.get("depends_on", []))
            for i, r in lots.items()}
    conflicts = {i: set(integer(d, "conflict") for d in r.get("conflicts_with", []))
                 for i, r in lots.items()}
    for link in snapshot.get("links", []):
        left, right = integer(link["source"], "link source"), integer(link["target"], "link target")
        if left not in lots or right not in lots:
            raise PlanningError("typed link references an unknown lot")
        kind = link["kind"]
        if kind == "depends_on":
            deps[left].add(right)
        elif kind == "conflicts_with":
            conflicts[left].add(right)
        elif kind == "part_of":
            lots[left]["epic"] = right
        elif kind not in ("duplicates", "supersedes"):
            raise PlanningError("unknown link kind %s" % kind)
    # #9790 (manaty/ameesh#7044, point 2): a lot with `part_of` children in
    # the snapshot is a container. It occupies no slot and its own flat
    # estimate is ignored: it ends with its last part, and its parts wait for
    # its own prerequisites (an epic blocked by another blocks its parts).
    children = {}
    for ident, row in lots.items():
        parent = row.get("epic")
        if isinstance(parent, int) and not isinstance(parent, bool) \
                and parent in lots and parent != ident:
            children.setdefault(parent, set()).add(ident)
    containers = {i for i in children if lots[i].get("completed_ts") is None}

    def inherited(ident, seen=()):
        parent = lots[ident].get("epic")
        if parent not in containers or parent in seen:
            return set()
        return deps[parent] | inherited(parent, (*seen, ident))

    for ident in lots:
        deps[ident] |= {d for d in inherited(ident) if d != ident}
    for ident in containers:
        deps[ident] |= children[ident]
    for ident in lots:
        unknown = (deps[ident] | conflicts[ident]) - lots.keys()
        if unknown or ident in deps[ident] or ident in conflicts[ident]:
            raise PlanningError("invalid dependencies/conflicts for #%s: %s" % (ident, sorted(unknown)))
        for other in list(conflicts[ident]):
            conflicts[other].add(ident)
    # Reject cycles even when their nodes have already completed.
    topo, pending = [], set(lots)
    while pending:
        roots = sorted(i for i in pending if not deps[i] & pending)
        if not roots:
            raise PlanningError("dependency cycle: %s" % sorted(pending))
        topo.extend(roots)
        pending.difference_update(roots)
    history = snapshot.get("history", [])
    durations = {}
    for ident, row in lots.items():
        if row.get("completed_ts") is not None or ident in containers:
            continue
        human = _human_of(row, calendars)
        durations[ident] = _duration(row, snapshot, history, human, quantity)
    policies = snapshot.get("policies", {})
    classes = snapshot.get("project_classes", {})
    scheduled = {}
    intervals = [[] for _ in slots]
    budget_intervals = []

    def clashing(a, b):
        if b["id"] in conflicts[a["id"]]:
            return True
        repo = a.get("repository")
        if not repo or repo != b.get("repository"):
            return False
        policy = policies.get(repo, {})
        unknown = ["."] if policy.get("unknown_footprint") == "repository" else []
        return bool(held_pairs(a.get("footprint_paths") or unknown,
                               b.get("footprint_paths") or unknown,
                               policy.get("shared_paths", [])))

    def priority_class(row):
        return integer(row.get("priority_class", classes.get(str(row.get("project", "")), 2)),
                       "priority class")

    def admission(i):
        row = lots[i]
        return (row.get("started_ts") is None, priority_class(row),
                number(row.get("created_ts", 0), "created_ts"), i)

    def gate_bounds(row, release):
        """End of the human gates of a lot and the details behind it."""
        gate_end = release
        waits = []
        for gate in row.get("gates", []):
            approver = gate.get("approver")
            if gate.get("answered_ts") is not None:
                end = number(gate["answered_ts"], "answered_ts")
                if end > now:
                    raise PlanningError("answered_ts cannot be in the future")
                waits.append({"approver": approver, "answered": True, "end_ts": end})
            else:
                delay = gate.get("response_minutes",
                                 snapshot.get("approver_minutes", {}).get(approver))
                delay = number(delay, "response_minutes for %s" % approver)
                requested = number(gate.get("requested_ts", release), "requested_ts")
                calendar = _calendar_for(approver, calendars, gate.get("calendar"))
                if calendar is not None:
                    # The delay is working time on the approver's card, counted
                    # from the request (elapsed wait reduces what is left). A
                    # gate cannot end before its lot is ready.
                    if delay <= 0:
                        end = max(release, requested)
                    else:
                        end = max(release, member_availability.advance(
                            calendar["timezone"], requested, delay,
                            calendar["working_hours"], calendar["absences"],
                            calendar["capacity"]))
                    basis = "calendar"
                else:
                    end = max(release, requested + delay * 60)
                    basis = "flat"
                    warnings.append(_warn(
                        "human-calendar-missing",
                        "gate approver %r has no Member calendar: flat response_minutes"
                        % (approver,), lot=row["id"]))
                waits.append({"approver": approver, "answered": False, "end_ts": end,
                              "basis": basis, "response_minutes": delay})
            gate_end = max(gate_end, end)
        return gate_end, waits

    def schedule_human(ident, row, release, gate_end, causes, gate_waits):
        human = _human_of(row, calendars)
        calendar = _human_calendar(human, calendars)
        if calendar is None:
            warnings.append(_warn(
                "human-calendar-missing",
                "human lot #%s (%s) has no Member calendar: flat duration"
                % (ident, human), lot=ident))
        duration = durations[ident]["duration_minutes"] * 60.0
        if row.get("started_ts") is not None:
            started = number(row["started_ts"], "started_ts")
            if started > now:
                raise PlanningError("started_ts cannot be in the future")
            if calendar is not None:
                elapsed = member_availability.elapsed_minutes(
                    calendar["timezone"], started, now,
                    calendar["working_hours"], calendar["absences"])
                duration = max(duration - elapsed * 60, 1.0)
            else:
                duration = max(duration - (now - started), 1.0)
        start = gate_end
        blockers = [entry for entry in scheduled.values()
                    if not entry.get("completed") and not entry.get("container")
                    and clashing(row, lots[entry["id"]])]
        why = list(causes)
        for _ in range(len(blockers) + 5):
            if calendar is not None:
                start = member_availability.next_start(
                    calendar["timezone"], start,
                    calendar["working_hours"], calendar["absences"])
                end = member_availability.advance(
                    calendar["timezone"], start, duration / 60.0,
                    calendar["working_hours"], calendar["absences"],
                    calendar["capacity"])
            else:
                end = start + duration
            block = _first_block(start, end, blockers)
            if block is None:
                break
            start, why = block["end_ts"], [block["id"]]
        else:
            raise PlanningError("no feasible human start for lot #%s" % ident)
        scheduled[ident] = dict(
            id=ident, start_ts=start, end_ts=end, start=_stamp(start), end=_stamp(end),
            host=None, slot=None, reservation=None, causes=why,
            gate_wait_minutes=(gate_end - release) / 60,
            epic=row.get("epic"), completed=False, executor=HUMAN_PREFIX + human,
            human_calendar=calendar is not None,
            gate_waits=gate_waits, **durations[ident])

    def schedule_agent(ident, row, release, gate_end, causes, gate_waits):
        duration = durations[ident]["duration_minutes"] * 60.0
        if row.get("started_ts") is not None:
            started = number(row["started_ts"], "started_ts")
            if started > now:
                raise PlanningError("started_ts cannot be in the future")
            duration = max(duration - (now - started), 1.0)
        project, repository = str(row.get("project", "")), str(row.get("repository", ""))
        owners = {None, project, repository, "project:" + repository,
                  *slot_reservations.keys_for(project, priority_class(row))}
        options = []
        for index, slot in enumerate(slots):
            if slot["reservation"] not in owners:
                continue
            if row.get("host") and row["host"] != slot["host"]:
                continue
            if row.get("slot") is not None and integer(row["slot"], "pinned slot") != slot["slot"]:
                continue
            # Earliest gap on this slot, plus all cross-slot footprint blockers.
            blockers = list(intervals[index])
            blockers += [entry for entry in scheduled.values()
                         if not entry.get("completed") and not entry.get("container")
                         and clashing(row, lots[entry["id"]])]
            start, why = gate_end, list(causes)
            timeline = host_timelines[slot["host"]]
            cost = host_costs[slot["host"]]
            for _ in range(len(blockers) + len(budget_intervals) + 10):
                start = _host_snap(timeline, start, slot["host"])
                end = _host_advance(timeline, start, duration, slot["host"])
                block = _first_block(start, end, blockers)
                if block is not None:
                    start, why = block["end_ts"], [block["id"]]
                    continue
                over = _budget_block(start, end, cost, budget_intervals,
                                     budget["usd_per_hour"] if budget else None)
                if over is not None:
                    start, why = over, []
                    continue
                break
            else:
                raise PlanningError("no feasible slot for lot #%s (host/reservations)" % ident)
            options.append((start, index, why))
        if not options:
            raise PlanningError("no eligible slot for lot #%s (host/reservations)" % ident)
        start, index, why = min(options, key=lambda o: (o[0], o[1]))
        if row.get("started_ts") is not None and start > now:
            raise PlanningError("in-progress lot #%s cannot fit current capacity/gates" % ident)
        start = _host_snap(host_timelines[slots[index]["host"]], start, slots[index]["host"])
        end = _host_advance(host_timelines[slots[index]["host"]], start, duration,
                            slots[index]["host"])
        entry = dict(id=ident, start_ts=start, end_ts=end,
                     start=_stamp(start), end=_stamp(end),
                     host=slots[index]["host"], slot=slots[index]["slot"],
                     reservation=slots[index]["reservation"], causes=why,
                     gate_wait_minutes=(gate_end - release) / 60,
                     epic=row.get("epic"), completed=False,
                     gate_waits=gate_waits, **durations[ident])
        cost = host_costs[slots[index]["host"]]
        if cost > 0:
            budget_intervals.append((start, end, cost))
        scheduled[ident] = entry
        intervals[index].append(entry)

    pending = set(lots)
    while pending:
        ready = [i for i in pending if deps[i] <= scheduled.keys()]
        ident = min(ready, key=admission)
        row = lots[ident]
        pending.remove(ident)
        if row.get("completed_ts") is not None:
            end = number(row["completed_ts"], "completed_ts")
            if end > now:
                raise PlanningError("completed_ts cannot be in the future")
            scheduled[ident] = dict(id=ident, start_ts=end, end_ts=end, start=_stamp(end),
                                    end=_stamp(end), completed=True,
                                    host=None, slot=None, causes=[], epic=row.get("epic"))
            continue
        if ident in containers:
            # its parts, and its own prerequisites (already done when the
            # parts started after them, but kept for parts already completed)
            waits = [scheduled[c] for c in sorted(deps[ident])]
            end = max(e["end_ts"] for e in waits)
            start = min(scheduled[c]["start_ts"] for c in children[ident])
            scheduled[ident] = dict(id=ident, start_ts=start, end_ts=end, start=_stamp(start),
                                    end=_stamp(end), container=True, completed=False,
                                    host=None, slot=None, epic=row.get("epic"),
                                    parts=sorted(children[ident]),
                                    causes=[e["id"] for e in waits if e["end_ts"] == end])
            continue
        release = max(now, number(row.get("not_before_ts", now), "not_before_ts"))
        causes = []
        for dep in sorted(deps[ident]):
            end = scheduled[dep]["end_ts"]
            if end > release:
                release, causes = end, [dep]
            elif end == release:
                causes.append(dep)
        gate_end, gate_waits = gate_bounds(row, release)
        human = _human_of(row, calendars)
        if human:
            schedule_human(ident, row, release, gate_end, causes, gate_waits)
        else:
            schedule_agent(ident, row, release, gate_end, causes, gate_waits)
    entries = sorted(scheduled.values(), key=lambda e: (e["start_ts"], e["id"]))
    finish = max([now] + [e["end_ts"] for e in entries])
    path = []
    if entries:
        cursor = max(entries, key=lambda e: (e["end_ts"], -e["id"]))
        while not cursor.get("completed"):
            path.append(cursor["id"])
            if not cursor["causes"]:
                break
            cursor = scheduled[min(cursor["causes"])]
    epics = {}
    for e in entries:
        if e["epic"] is not None:
            key = str(e["epic"])
            group = epics.setdefault(key, {"start_ts": e["start_ts"], "end_ts": e["end_ts"], "lots": []})
            group["start_ts"] = min(group["start_ts"], e["start_ts"])
            group["end_ts"] = max(group["end_ts"], e["end_ts"])
            group["lots"].append(e["id"])
    for group in epics.values():
        group.update(start=_stamp(group["start_ts"]), end=_stamp(group["end_ts"]))
    waves = {}
    for e in entries:
        if not e.get("completed") and not e.get("container"):
            waves.setdefault(e["start_ts"], []).append(e["id"])
    out = dict(schema=SCHEMA, now=now, end_ts=finish, end=_stamp(finish), lots=entries,
               epics=epics, critical_path=list(reversed(path)),
               waves=[{"start_ts": ts, "lots": ids} for ts, ids in sorted(waves.items())],
               slots=len(slots), quantity=quantity,
               method="deterministic earliest-gap list scheduling; feasible, not optimal")
    if budget is not None:
        out["budget"] = {"usd_per_hour": budget["usd_per_hour"],
                         "default_slot_cost_usd_hour": budget["default_slot_cost_usd_hour"],
                         "modelled": budget["modelled"],
                         "reason": budget["reason"]}
    out["warnings"] = warnings
    return out


def target_holds(date, period):
    """Does a p80 local day (`YYYY-MM-DD`) hold an accepted roadmap period?"""
    if not isinstance(period, dict) or not isinstance(date, str) or not date:
        return False
    precision = period.get("precision")
    if precision == "day":
        value = period.get("value")
        return isinstance(value, str) and bool(value) and date <= value
    if precision == "month":
        value = period.get("value")
        return isinstance(value, str) and bool(value) and date[:7] <= value
    if precision == "window":
        end = period.get("end")
        return isinstance(end, str) and bool(end) and date <= end
    return False


def _card_day(value):
    """A Project card `target` that is an ISO day (`YYYY-MM-DD`), or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 10:
        return None
    day = text[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    return day


def roadmap_constraint(roadmap):
    """The accepted delivery target of one roadmap Project, or its card target.

    #11710 cadrage: the date compared is the `accept-target` of the Project's
    delivery milestone (`initial_target`, written by `accept-target`), never a
    proposal or a forecast. A missing accepted delivery target falls back to
    the Project card's `target` note when it is an ISO day, and says so in the
    returned note (motif). Returns `(constraint, note)`; `constraint` is
    `{"milestone", "target", "source"}` or None.
    """
    if not isinstance(roadmap, dict):
        return None, "no roadmap project configured"
    delivery = roadmap.get("delivery_milestone")
    by_id = {str(row.get("id")): row for row in roadmap.get("milestones") or ()
             if isinstance(row, dict) and row.get("id")}
    source = by_id.get(str(delivery)) if delivery else None
    period = (source or {}).get("initial_target")
    if isinstance(period, dict) and period.get("precision") in (
            "day", "month", "window"):
        return ({"milestone": str(delivery), "target": period,
                 "source": "accept-target"}, "")
    day = _card_day(roadmap.get("card_target"))
    if day is not None:
        return ({"milestone": str(delivery) if delivery else "card",
                 "target": {"precision": "day", "value": day},
                 "source": "card"},
                "delivery milestone missing an accepted target: "
                "card target %s used" % day)
    return None, "no accepted delivery target and no usable card target"


def _accepted_constraints(snapshot):
    """The accepted delivery constraint of a snapshot, as a list."""
    constraint, _note = roadmap_constraint(snapshot.get("roadmap"))
    return [constraint] if constraint is not None else []


def _late_milestones(constraints, delivery, milestones, portfolio):
    """Late accepted milestones for one projected capacity."""
    by_id = {str(row.get("id")): row for row in milestones or ()}
    late = []
    for item in constraints:
        ident = str(item.get("milestone"))
        period = item.get("target")
        source = by_id.get(ident)
        if source is None and (ident == delivery or delivery is None):
            source = portfolio
        p80 = ((source or {}).get("p80") or {}).get("date")
        if not target_holds(p80, period):
            late.append({"milestone": ident, "target": period, "p80": p80,
                         "source": item.get("source")})
    return late


def _target_capacity(snapshot, out):
    """#11710: smallest declared capacity whose p80 holds accepted dates.

    The hosts are tried as nested prefixes in their declared placement order
    (the caller orders them governance first, burst last, `host_priority`);
    the capacity is the retained hosts with their declared slots, and `agents`
    counts the total slots. The date of each Project is the accepted delivery
    target, falling back to the Project card's `target` with an explicit
    reason; an accepted date the full declared capacity cannot hold is
    reported as `over-capacity` (the owner alert of #11705), never silently
    lowered.
    """
    roadmap = snapshot.get("roadmap")
    constraint, note = roadmap_constraint(roadmap)
    constraints = [constraint] if constraint is not None else []
    if not constraints:
        return {"status": "no-accepted-date", "found": False,
                "reason": note}
    delivery = (roadmap or {}).get("delivery_milestone")
    hosts = [deepcopy(host) for host in snapshot.get("hosts") or ()
             if isinstance(host, dict) and host.get("name")]
    full_late = _late_milestones(constraints, delivery,
                                 out.get("milestones", []), out.get("portfolio"))
    if full_late:
        return {"status": "over-capacity", "found": False,
                "reason": ("the full declared capacity does not hold the "
                           "accepted dates" + ("; " + note if note else "")),
                "late": full_late, "accepted": constraints}
    if not hosts:
        return {"status": "no-accepted-date", "found": False,
                "reason": "no declared host to size the capacity"}
    calendar = _calendars(snapshot.get("members"))
    chosen = hosts
    for size in range(1, len(hosts) + 1):
        if size == len(hosts):
            break                         # the full capacity already holds
        candidate = deepcopy(snapshot)
        candidate["hosts"] = deepcopy(hosts[:size])
        try:
            p50 = _compute(candidate, "p50")
            p80 = _compute(candidate, "p80")
        except PlanningError:
            # a host pin or reservation this smaller capacity cannot admit:
            # it does not hold the accepted date, try the next capacity
            continue
        milestones, portfolio = _milestone_forecast(
            candidate, {row["id"]: row for row in p50["lots"]},
            {row["id"]: row for row in p80["lots"]}, calendar)
        if not _late_milestones(constraints, delivery, milestones, portfolio):
            chosen = hosts[:size]
            break
    target_hosts = [{"name": str(host["name"]),
                     "slots": integer(host["slots"], "host slots")}
                    for host in chosen]
    reason = "smallest declared capacity holding the accepted delivery date"
    if note:
        reason += "; " + note
    return {"status": "found", "found": True, "reason": reason,
            "target": {"hosts": target_hosts,
                       "hosts_count": len(target_hosts),
                       "agents": sum(row["slots"] for row in target_hosts)},
            "accepted": constraints,
            "late": []}


def forecast(snapshot, *, previous=None):
    """Recompute and publish a JSON view; optionally size extra slots.

    Extra capacity is unreserved and available to any host-unpinned run.
    Report the smallest *tested* feasible capacity; do not claim optimality.
    Dependencies, human waits and footprints can make a deadline impossible.
    The p50 schedule is the published `lots`; the p80 schedule only feeds the
    milestone dates and the cautious deadline test.
    """
    out = _compute(snapshot, "p50")
    high = _compute(snapshot, "p80")
    out["p80_end_ts"] = high["end_ts"]
    out["p80_end"] = high["end"]
    milestones, portfolio = _milestone_forecast(
        snapshot, {r["id"]: r for r in out["lots"]},
        {r["id"]: r for r in high["lots"]}, _calendars(snapshot.get("members")))
    proposals, notes = _proposals(snapshot, milestones, portfolio)
    out.update(milestones=milestones, portfolio=portfolio,
               reference=_reference_status(snapshot),
               proposals=proposals, proposal_notes=notes)
    out["capacity_target"] = _target_capacity(snapshot, out)
    warnings = list(out.get("warnings", [])) + list(high.get("warnings", []))
    for field, code in (("roadmap_warning", "roadmap-host-fallback"),
                        ("roadmap_error", "roadmap-unreadable")):
        if snapshot.get(field):
            warnings.append(_warn(code, snapshot[field]))
    for entry in milestones:
        if entry.get("p50") is None:
            warnings.append(_warn("milestone-undated",
                                  "milestone %s has no dated lot" % entry["id"]))
    if not out["reference"]["published"]:
        warnings.append(_warn("reference-missing", out["reference"]["message"]))
    seen, unique = set(), []
    for warning in warnings:
        key = (warning.get("code"), warning.get("message"), warning.get("lot"))
        if key not in seen:
            seen.add(key)
            unique.append(warning)
    out["warnings"] = unique
    old = {r["id"]: r for r in (previous or {}).get("lots", [])}
    out["moved"] = [{"id": r["id"], "previous_start_ts": old[r["id"]]["start_ts"],
                     "start_ts": r["start_ts"], "previous_end_ts": old[r["id"]]["end_ts"],
                     "end_ts": r["end_ts"]} for r in out["lots"] if r["id"] in old and
                    (r["start_ts"], r["end_ts"]) != (old[r["id"]]["start_ts"], old[r["id"]]["end_ts"])]
    if snapshot.get("deadline_ts") is not None:
        deadline = number(snapshot["deadline_ts"], "deadline_ts")
        cautious = max(out["end_ts"], high["end_ts"])
        result = {"deadline_ts": deadline, "met": cautious <= deadline,
                  "basis": "p80" if high["end_ts"] > out["end_ts"] else "p50",
                  "required_slots": out["slots"] if cautious <= deadline else None,
                  "additional_slots": 0 if cautious <= deadline else None}
        if not result["met"]:
            # A new host has no per-host cost: it can only be priced by the
            # default rate. Without one, adding slots would silently bypass
            # the budget, so the sizing is refused instead of promising it.
            priced = out.get("budget") or {}
            if priced.get("modelled") and not priced.get("default_slot_cost_usd_hour"):
                result["reason"] = (
                    "additional capacity cannot be priced: set "
                    "budget.slot_cost_usd_hour (per-host costs do not price a "
                    "new host, and unpriced slots would bypass the budget)")
            else:
                # More slots than unfinished tasks cannot add useful parallelism.
                for extra in range(1, len(snapshot.get("lots", [])) + 1):
                    candidate = deepcopy(snapshot)
                    names = {h["name"] for h in candidate["hosts"]}
                    name = "additional-capacity"
                    while name in names:
                        name += "-extra"
                    candidate["hosts"].append({"name": name, "slots": extra})
                    trial = _compute(candidate, "p50")
                    trial_high = _compute(candidate, "p80")
                    if max(trial["end_ts"], trial_high["end_ts"]) <= deadline:
                        result.update(required_slots=trial["slots"],
                                      additional_slots=extra,
                                      achievable_end_ts=trial["end_ts"])
                        break
            if result["required_slots"] is None and "reason" not in result:
                result["reason"] = "deadline not reached by adding slots; inspect dependencies, gates, footprints and host pins"
        out["deadline"] = result
    return out


def run_file(path, *, previous_path=None, db=None, project=None, canons=None, cfg=None):
    """CLI boundary: read snapshots and print only the computed projection."""
    import json
    from pathlib import Path
    snapshot = json.loads(Path(path).read_text())
    if project:
        snapshot = project_snapshot(db, project, snapshot, canons=canons, cfg=cfg)
    previous = json.loads(Path(previous_path).read_text()) if previous_path else None
    return forecast(snapshot, previous=previous)


# -- live project snapshot ---------------------------------------------------

def _canon_members(canons):
    out = {}
    for card in canons or ():
        for member in getattr(card, "members", ()) or ():
            title = getattr(member, "title", None)
            zone = getattr(member, "timezone", None)
            if not title or not zone:
                continue
            hours = getattr(member, "working_hours", None)
            if hours is not None:
                hours = {day: [[int(a), int(b)] for a, b in windows]
                         for day, windows in hours.items()}
            out[title] = {"timezone": zone, "working_hours": hours,
                          "capacity": getattr(member, "capacity", None),
                          "absences": [dict(item) for item in
                                       (getattr(member, "absences", None) or [])]}
            out[HUMAN_PREFIX + title] = out[title]
    return out


def _read_packages(db):
    try:
        rows = storage_packages(db)
    except Exception:  # noqa: BLE001 - a missing table is an empty plan
        return []
    return [dict(row) for row in rows if isinstance(row, dict)]


def storage_packages(db):
    from . import storage
    return storage.of(db).work.packages()


def _relevant_packages(packages, rows):
    by_id = {str(row.get("id")): row for row in packages if row.get("id")}
    wanted = set()
    for row in rows:
        for key in ("package_id", "package_parent"):
            current = row.get(key)
            seen = set()
            while current and current not in seen:
                seen.add(current)
                wanted.add(str(current))
                package = by_id.get(str(current))
                current = package.get("parent") if package else None
    out = []
    for ident in sorted(wanted):
        package = by_id.get(ident)
        if package is None:
            continue
        out.append({key: package.get(key) for key in
                    ("id", "kind", "title", "parent", "responsible", "team",
                     "start_on", "end_on", "delivery_on", "planned_start",
                     "planned_end", "planned_delivery")})
    return out


def _agent_profile(db, assignee):
    if not assignee:
        return {}
    from . import registry
    try:
        agent = registry.get(db, assignee) or {}
    except Exception:  # noqa: BLE001 - an unreadable registry widens the group
        return {}
    return agent if isinstance(agent, dict) else {}


def _roadmap_project(db, cfg, project):
    entry = getattr(cfg, "project_planning", None) if cfg is not None else None
    entry = entry.get(project) if isinstance(entry, dict) else None
    key = entry.get("roadmap_project") if isinstance(entry, dict) else None
    if not isinstance(key, str) or not key.strip():
        return None, None
    from . import roadmap_project_lifecycle, roadmap_projects
    try:
        definition = roadmap_projects.get_definition(db, key)
        if not definition:
            return None, "roadmap project %s is not readable" % key
        status = roadmap_project_lifecycle.read(db, key)
    except Exception as exc:  # noqa: BLE001 - planning proceeds without proposals
        return None, "roadmap project %s: %s" % (key, exc)
    return {"id": key, "revision": definition["revision"],
            "version": status["version"], "milestones": status["milestones"],
            "delivery_milestone": status["delivery_milestone"],
            "card_target": definition.get("target")}, None



def _roadmap_projects(db, cfg, project, canons):
    """Resolve explicit Application selection, then accepted Project declarations."""
    from . import roadmap_project_lifecycle, roadmap_projects
    selections = []
    for canon in canons or []:
        for app in getattr(canon, "applications", []):
            if app.id == project and "roadmap_projects" in app.fiche.data:
                if not app.valid:
                    return [], ["invalid roadmap_projects for %s" % project], False
                selections.append(app.fiche.data["roadmap_projects"])
    if len(selections) > 1:
        return [], ["ambiguous roadmap_projects for %s" % project], False
    try:
        if selections:
            keys = selections[0]
        else:
            keys = [d["id"] for d in roadmap_projects.list_definitions(db)
                    if d.get("execution_project") == project]
        if not selections and not keys:
            legacy, error = _roadmap_project(db, cfg, project)
            if legacy:
                return [legacy], [], True
            return [], [error] if error else [], False
        result, errors = [], []
        for key in keys:
            try:
                definition = roadmap_projects.get_definition(db, key)
                if not definition or not definition.get("active", True):
                    raise ValueError("not readable or inactive")
                status = roadmap_project_lifecycle.read(db, key)
                result.append({"id": key, "revision": definition["revision"],
                               "version": status["version"], "milestones": status["milestones"],
                               "delivery_milestone": status["delivery_milestone"]})
            except Exception as exc:  # noqa: BLE001 - report each unavailable card
                errors.append("roadmap project %s: %s" % (key, exc))
        return result, errors, False
    except Exception as exc:  # noqa: BLE001 - do not silently use stale host configuration
        return [], ["roadmap project selection: %s" % exc], False

def project_snapshot(db, project, settings, *, canons=None, cfg=None):
    """Read the existing backlog and recorded actuals for a capacity forecast.

    Settings supply hosts, now, gate response times and per-lot gate details.
    The live database supplies the graph, the WorkPackage hierarchy, the
    published duration table and the Member cards. Missing cross-project
    blockers or unmodelled human waits are rejected; incomplete inputs must
    not turn into promises of delivery.
    """
    from . import estimates, storage, work_dependencies
    out = deepcopy(settings)
    # #5601: a host without explicit reservations gets those of its Host
    # records, the ones the live dispatcher enforces
    for host in out.get("hosts", []):
        if "reservations" not in host and canons:
            reserved = slot_reservations.of_host(canons, str(host["name"]))
            if reserved:
                host["reservations"] = reserved
    # #11710 : l'ordre de placement (gouvernance d'abord, burst en dernier,
    # charge de l'hôte en départage) est aussi l'ordre des paliers de capacité
    # cible et l'ordre d'attribution des créneaux.
    if len(out.get("hosts") or ()) > 1:
        try:
            from . import host_priority
            placement = host_priority.priority(
                None, db=db, cfg=cfg, canons=canons,
                hosts=[str(host.get("name")) for host in out["hosts"]])
            out["hosts"].sort(key=lambda host: placement["key"](host.get("name")))
        except Exception:  # noqa: BLE001 - un ordre de priorité ne casse pas le plan
            pass
    overrides = {integer(r["id"], "lot override"): r for r in out.pop("lots", [])}
    # #11418 : sous `chained_sublots`, un prérequis gelé d'un sous-lot enchaîné
    # ne le retient plus (même lecture que la prise)
    from . import feature_chain
    rows = storage.of(db).work.project_plan_rows(
        project, **feature_chain.kwargs(cfg))
    ids = {int(row["id"]) for row in rows}
    unknown = overrides.keys() - ids
    if unknown:
        raise PlanningError("settings reference lots outside project: %s" % sorted(unknown))
    links = work_dependencies.links(db, ids)
    members = _canon_members(canons)
    if members:
        out["members"] = members
    elif "members" not in out:
        out["members"] = {}
    packages = _read_packages(db)
    out["packages"] = _relevant_packages(packages, rows)
    try:
        reference = estimates.current_reference(db)
    except Exception:  # noqa: BLE001 - an unreadable table is a missing table
        reference = None
    if reference is not None:
        out["reference"] = reference["body"]
        out["reference_meta"] = {key: reference.get(key) for key in
                                 ("id", "published_ts", "published_by")}
    else:
        out.pop("reference", None)
        out.pop("reference_meta", None)
    roadmaps, roadmap_errors, legacy = _roadmap_projects(db, cfg, project, canons)
    out["roadmaps"] = roadmaps
    if legacy:
        out["roadmap"] = roadmaps[0]
        out["roadmap_warning"] = "host roadmap_project configuration is deprecated; declare roadmap_projects in the canon"
    if roadmap_errors:
        out["roadmap_error"] = "; ".join(roadmap_errors)
    out["lots"] = []
    profiles = {}
    for row in rows:
        ident = int(row["id"])
        item = {key: row.get(key) for key in ("id", "type", "change_size", "estimate_minutes",
                                             "estimate_source", "created_ts", "footprint_paths")}
        item.update(project=project, repository=row.get("app") or project,
                    depends_on=list(row.get("blocking_dependencies") or []),
                    conflicts_with=list(row.get("open_conflicts") or []),
                    epic=row.get("package_id") or row.get("package_parent"),
                    package_id=row.get("package_id"),
                    package_parent=row.get("package_parent"),
                    assignee=row.get("assignee"),
                    external_executor=row.get("external_executor"))
        for link in links.get(ident, []):
            if link["kind"] == "part_of" and link["forward"]:
                item["epic"] = link["lot"]
        started = row.get("started_ts")
        if started is None and row.get("started_at") is not None:
            started = row["started_at"].timestamp()
        if started is not None:
            item["started_ts"] = started
        human = _human_of(item, members)
        if human:
            item["executor"] = HUMAN_PREFIX + human
        else:
            assignee = item.get("assignee")
            if assignee not in profiles:
                profiles[assignee] = _agent_profile(db, assignee)
            profile = profiles[assignee]
            if profile.get("host"):
                item["executor_host"] = profile["host"]
            if profile.get("harness"):
                item["executor_harness"] = profile["harness"]
        overlay = overrides.get(ident, {})
        # The database owns graph, estimate and footprint; settings own only
        # gates and resource constraints, never an imported stale copy of work.
        for key in ("gates", "host", "slot", "priority_class", "not_before_ts"):
            if key in overlay:
                item[key] = deepcopy(overlay[key])
        if (row.get("pending_decision") or row.get("decision_milestone")
                or row.get("state") in ("waiting_human", "blocked")) and not item.get("gates"):
            raise PlanningError("lot #%s needs explicit gate/wait details" % ident)
        out["lots"].append(item)
    out["history"] = estimates.report(db, app=project, now=out.get("now"))["lots"]
    return out

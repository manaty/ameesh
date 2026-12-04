# SPDX-License-Identifier: AGPL-3.0-only
"""Statistical estimate of a lot: `ameesh work estimate <lot> [--assignee X]`.

Read-only command (#9773) on top of the pure engine (#9771):

    ameesh work estimate 9773
    ameesh work estimate 9773 --assignee mty-amh-impl-11
    ameesh work estimate 9773 --assignee human:smichea --explain
    ameesh work estimate 9773 --json

It gathers the delivered lots of the mesh (their declared type/size, the
executor profile, effort, delay and cost), builds the `ameesh-estimate/1`
model and estimates the target: the lot's own project, type and declared
size, and the profile of its actual assignee or of `--assignee`. Nothing is
written and no network is read; the result is the engine's contract, with
`--explain` adding the group, the effectif, the fallback path and (once
#9772 is delivered) the similar lots.

**One observation per delivered lot** (`estimate_history`, #157), built by
:func:`observation`:

* `project` = `app` (or `workstream`), `type`, `size` = the size declared at
  creation (`change_size`, the pre-work signal), never the measured size;
* `profile` = `human:<id>` for a human assignee, otherwise the profile of the
  assignee's first attributed turn (`turn_costs.model` + `.effort`, #9770).
  A lot with no attributable turn of its assignee keeps an unknown profile:
  a historical turn is never reconstructed from the current registry;
* `effort_minutes` = `work_item_measures.agent_minutes` (phase `agent`) for
  an agent; a human's effort is a hole until #9777. `delay_minutes` = first
  delivery (merged, or delivered outside target) − creation;
* stages from the measure (`work`, `human`, `review`, `ci`), the start
  (`assignment`) and an explicit `delivered` milestone after the merge
  (`delivery`, 0 when the merge is the delivery);
* `cost_usd` = sum of the non-void `turn_costs.usd` attributed to the lot,
  a hole when no turn is attributed and for a human profile (a human's cost
  is not an agent's ledger; #9777).

The command is deliberately independent of the reference table (#9774) and
of the automatic estimate on `work add` (#9775): it is the read-only surface
those lots reuse.
"""
from __future__ import annotations

from collections import defaultdict

from . import estimates, registry, storage, work
from . import estimation_engine as engine

#: the engine's output schema
SCHEMA = engine.SCHEMA

#: delivered lots read at most for the corpus (the most recent, like the
#: duration table of L157b)
HISTORY_LIMIT = estimates.HISTORY_LIMIT

#: a missing dimension or measure
UNKNOWN = engine.UNKNOWN


class WorkEstimateError(work.WorkError):
    """The estimate cannot be computed: unknown lot or assignee."""


# --------------------------------------------------------------------------
# target and executor profile
# --------------------------------------------------------------------------

def assignee_profile(db, cfg, name, *, option: str = "assignee"):
    """`(label, profile)` of `name` — an agent name (alias resolved), a
    `human:<id>`, or a bare Member name of the canon — or `(None, None)` when
    `name` is empty.

    A human is one profile per person (`human:<id>`); an agent is the current
    registry couple `model/effort` (#9770), completed by the last priced turn
    when one half is missing and the model agrees. A reviewer role is not
    added here: the target is the assignee who will do the lot, not a
    reviewer's profile.
    """
    text = str(name or "").strip()
    if not text:
        return None, None
    if text.startswith(work.HUMAN_PREFIX):
        profile = estimates.profile_key(text)
        if profile == "human:" + UNKNOWN:
            raise WorkEstimateError("%s: a human needs an identity (human:<id>)"
                                    % option)
        return text, profile
    # A bare Member name is a human even when a registry row carries it as an
    # owner-key holder (mode externe, harness none): that row does not run.
    human = work.known_human(db, text, cfg)
    if human:
        return text, estimates.profile_key(human)
    row = registry.get(db, text)
    if row is not None:
        label = row.get("name") or text
        model = row.get("model")
        effort = row.get("effort")
        if not (model and effort):
            # The registry keeps the declared model and the effort set by
            # `ameesh set`; the last priced turn completes a missing half
            # when it agrees on the model (a borrowed harness keeps its own
            # and must not be mixed into this agent's profile).
            last = storage.of(db).turn_costs.last_profile(label) or {}
            if not model:
                model = last.get("model") or model
                effort = effort or last.get("effort")
            elif model == last.get("model"):
                effort = effort or last.get("effort")
        return label, estimates.profile_key(
            {"agent": label, "model": model, "effort": effort})
    raise WorkEstimateError(
        "%s: unknown agent or human %r (an agent of the registry, human:<id>, "
        "or a Member of the canon)" % (option, text))


# --------------------------------------------------------------------------
# observations (pure mapping, then the database adapter)
# --------------------------------------------------------------------------

def _number(value):
    """A finite, non-negative number, or None (a hole, never a zero)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return None
    return number


def _first_turn(turns, assignee: str):
    """The assignee's first non-void turn, by start then ledger order."""
    ordered = sorted(turns, key=lambda line: (
        line.get("at_ts") is None, line.get("at_ts") or 0.0,
        line.get("id") or 0))
    for line in ordered:
        if line.get("void_reason"):
            continue
        if str(line.get("agent") or "") == assignee:
            return line
    return None


def observation(row, measure=None, turns=()) -> dict:
    """One normalized observation (`ameesh-estimate/1` input) from a delivered
    lot row, its `work_item_measures` row and its attributed `turn_costs`
    lines. Pure: the caller reads the database, this function maps it."""
    turns = tuple(turns or ())
    assignee = str(row.get("assignee") or "").strip()
    human = assignee.startswith(work.HUMAN_PREFIX)
    profile = UNKNOWN
    if human:
        profile = estimates.profile_key(assignee)
    elif assignee:
        first = _first_turn(turns, assignee)
        if first is not None:
            profile = estimates.profile_key(
                {"agent": assignee, "model": first.get("model"),
                 "effort": first.get("effort")})

    created = _number(row.get("created_ts"))
    started = _number(row.get("started_ts"))
    finished = _number(row.get("merged_ts"))
    delivered = _number(row.get("delivered_ts"))

    effort = None
    if measure is not None and not human:
        effort = _number(measure.get("agent_minutes"))

    cost = None
    valid = [line for line in turns if not line.get("void_reason")]
    if valid and not human:
        cost = round(sum(_number(line.get("usd")) or 0.0 for line in valid), 6)

    delay = None
    stages: dict = {}
    if created is not None and finished is not None:
        delay = max(0.0, (finished - created) / 60.0)
    if created is not None and started is not None:
        stages["assignment"] = max(0.0, (started - created) / 60.0)
    if measure is not None:
        for stage, field in (("work", "agent_minutes"),
                             ("human", "human_minutes"),
                             ("review", "review_minutes"),
                             ("ci", "ci_minutes")):
            value = _number(measure.get(field))
            if value is not None:
                stages[stage] = value
    if finished is not None:
        stages["delivery"] = (max(0.0, (delivered - finished) / 60.0)
                              if delivered is not None and delivered > finished else 0.0)

    out = {"lot": int(row["id"]) if row.get("id") is not None else None,
           "project": row.get("app") or row.get("workstream") or UNKNOWN,
           "type": row.get("type") or UNKNOWN,
           "size": row.get("change_size") or UNKNOWN,
           "profile": profile,
           "effort_minutes": effort,
           "delay_minutes": delay,
           "cost_usd": cost,
           "stages": stages}
    if finished is not None:
        out["delivered_ts"] = finished
    return out


def observations(db, *, limit: int = HISTORY_LIMIT) -> list[dict]:
    """The corpus: one observation per delivered lot of the mesh.

    Three read-only queries at most (the delivered lots, their measures, the
    attributed turn lines); no write, no clock.
    """
    rows = storage.of(db).work.estimate_history(app=None, limit=limit)
    ids = [int(row["id"]) for row in rows]
    measures = {int(measure["work_item_id"]): measure
                for measure in storage.of(db).work.measures(ids)}
    lines: dict = defaultdict(list)
    for line in storage.of(db).turn_costs.work_item_lines(ids):
        lines[int(line["work_item_id"])].append(line)
    return [observation(row, measures.get(int(row["id"])),
                        lines.get(int(row["id"]), ()))
            for row in rows]


def target(item: dict, profile: str | None) -> dict:
    """The target dimensions: the lot's project, type and DECLARED size, and
    the profile of its assignee (or `--assignee`)."""
    return {"lot": int(item["id"]),
            "project": item.get("app") or item.get("workstream") or UNKNOWN,
            "type": item.get("type") or UNKNOWN,
            "size": item.get("change_size") or UNKNOWN,
            "profile": profile or UNKNOWN}


def estimate(db, lot, *, assignee: str | None = None, cfg=None,
             limit: int = HISTORY_LIMIT):
    """`(ameesh-estimate/1 body, lot item, assignee label)` for `lot`.

    `assignee` overrides the lot's actual assignee for the target profile. It
    changes the estimate, never the lot (read-only). Unknown lots and explicit
    unknown assignees raise :class:`WorkEstimateError`.
    """
    item = work.get(db, lot)
    if item is None:
        raise WorkEstimateError("lot %s not found" % lot)
    if assignee is not None:
        label, profile = assignee_profile(db, cfg, assignee, option="--assignee")
    else:
        try:
            label, profile = assignee_profile(db, cfg, item.get("assignee"))
        except WorkEstimateError:
            # an assignee no longer in the registry keeps the estimate (the
            # profile dimension is unknown, broader groups still apply).
            label, profile = (item.get("assignee") or "").strip() or None, None
    body = engine.build(observations(db, limit=limit)).estimate(target(item, profile))
    return body, item, label


# --------------------------------------------------------------------------
# text output
# --------------------------------------------------------------------------

def _duration(value) -> str:
    return estimates.label(value) if value is not None else "—"


def _usd(value) -> str:
    if value is None:
        return "—"
    value = float(value)
    if abs(value) < 1.0:
        return "$%.4f" % value
    return "$%.2f" % value


def _summary(metric: dict, name: str) -> str:
    if metric.get("p50") is None:
        return "insufficient data"
    p50, p80 = metric.get("p50"), metric.get("p80")
    if name == "cost":
        return "%s p50 · %s p80" % (_usd(p50), _usd(p80))
    return "%s p50 · %s p80" % (_duration(p50), _duration(p80))


def _group_text(metric: dict) -> str:
    group = metric.get("group")
    if not group:
        return "—"
    order = [dim for dim in engine.DIMENSIONS if dim in group]
    order += [key for key in group if key not in order]
    return ", ".join("%s=%s" % (key, group[key]) for key in order)


def _fallback_text(metric: dict) -> str:
    entries = []
    for entry in metric.get("fallback") or ():
        entries.append("%s (%s, %s)" % (
            entry.get("level") or "?",
            int(entry.get("samples") or 0),
            entry.get("reason") or "?"))
    return " -> ".join(entries) if entries else "none"


def _stages_text(stages: dict, *, explain: bool) -> str:
    parts = []
    for stage in engine.STAGES:
        stat = (stages or {}).get(stage) or {}
        if stat.get("p50") is None:
            continue
        if explain:
            parts.append("%s %s / %s (%d)" % (
                stage, _duration(stat.get("p50")), _duration(stat.get("p80")),
                int(stat.get("samples") or 0)))
        else:
            parts.append("%s %s" % (stage, _duration(stat.get("p50"))))
    return " · ".join(parts)


def format_estimate(body: dict, item: dict, *, assignee: str | None = None,
                    explain: bool = False) -> str:
    """The human-readable form; `--explain` adds the target, the corpus size,
    each group and effectif and the full fallback path."""
    wanted = body.get("target") or {}
    who = assignee or (item.get("assignee") or "").strip() or "unassigned"
    profile = wanted.get("profile") or UNKNOWN
    lines = ["#%s %s — %s · %s" % (
        item.get("id"), (item.get("title") or "").strip(),
        wanted.get("type") or UNKNOWN, wanted.get("size") or UNKNOWN)]
    lines.append("assignee: %s (%s)" % (who, profile))
    if explain:
        lines.append("target: project %s · type %s · size %s · profile %s" % (
            wanted.get("project") or UNKNOWN, wanted.get("type") or UNKNOWN,
            wanted.get("size") or UNKNOWN, profile))
        lines.append("corpus: %d delivered lots · min %d per group" % (
            int(body.get("observations") or 0), int(body.get("min_samples") or 0)))
    for name in ("effort", "delay", "cost"):
        metric = body.get(name) or {}
        lines.append("%-7s %s" % (name, _summary(metric, name)))
        if explain:
            lines.append("        group: %s" % _group_text(metric))
            lines.append("        fallback: %s" % _fallback_text(metric))
        if name == "delay":
            stages = _stages_text(metric.get("stages") or {}, explain=explain)
            if stages:
                lines.append("        stages: %s" % stages)
    if explain:
        lines.append("similar lots: none (not available yet; #9772 not delivered)")
    return "\n".join(lines)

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
`--explain` adding the group, the effectif, the fallback path and the similar
delivered lots (#9772).

**One observation per delivered lot** (`estimate_history`, #157), built by
:func:`observation`:

* `project` = `app` (or `workstream`), `type`, `size` = the size declared at
  creation (`change_size`, the pre-work signal), never the measured size;
* `profile` = `human:<id>` for a human assignee, otherwise the profile of the
  assignee's first attributed turn (`turn_costs.model` + `.effort`, #9770).
  A lot with no attributable turn of its assignee keeps an unknown profile:
  a historical turn is never reconstructed from the current registry;
* `effort_minutes` = `work_item_measures.agent_minutes` (phase `agent`) for
  an agent; a human's effort is a hole until #9777. `delay_minutes` = the
  delivery (the `delivered` milestone when it comes after the merge, else the
  merge) − creation;
* stages from the measure (`work`, `human`, `review`, `ci`), the start
  (`assignment`) and an explicit `delivered` milestone after the merge
  (`delivery`, 0 when the merge is the delivery);
* `cost_usd` = sum of the non-void `turn_costs.usd` attributed to the lot,
  a hole when no turn is attributed and for a human profile (a human's cost
  is not an agent's ledger; #9777).

A human profile follows spec #7034 §8: it is visible to the person and to the
project's responsible only. Any other requester (including every agent
session) gets `?` for that profile, so no per-person group forms and the
estimate falls back to the team-level groups; the full visibility model is
#9777's.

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
# who may see a human's performance (spec #7034 §8)
# --------------------------------------------------------------------------

def requester(cfg, db) -> str:
    """The identity asking for the estimate: a human terminal, or the owner's
    verified chat session. An agent session is never a human.

    `agent_session_reason` includes the runner lease, a session binding and an
    agent ancestor: an agent that merely sets `AGENT_MAIL_NAME=smichea` is
    still an agent, and an unverified binding does not make a human. The only
    human behind an agent-shaped environment is a chat session verified by
    :func:`decisions.chat_session`; an empty string authorizes nothing.
    """
    from . import decisions

    try:
        agent = decisions.agent_session_reason(cfg, db)
    except Exception:  # noqa: BLE001 — an unreadable session is not a human
        return ""
    if agent:
        try:
            chat = decisions.chat_session(cfg)
        except Exception:  # noqa: BLE001 — an unverified chat is not a human
            return ""
        return chat.human if chat is not None else ""
    try:
        return decisions.current_human()
    except Exception:  # noqa: BLE001 — no OS user, no human
        return ""


def project_responsible(db, cfg, project) -> str | None:
    """The human responsible for `project`: the `responsible` of a WorkPackage
    of that team (the project's PO rule), else the configured default human,
    else the only declared human. Read-only; an unreadable source is skipped
    rather than failing the estimate."""
    from .notify import normalize_human, parse_config

    try:
        packages = storage.of(db).packages.all()
    except Exception:  # noqa: BLE001 — a package read is not the pass
        packages = []
    for package in packages:
        if package.get("team") != project and package.get("id") != project:
            continue
        human = normalize_human(package.get("responsible"))
        if human:
            return human
    try:
        human = normalize_human(parse_config(getattr(cfg, "notify", None)).default_human)
        if human:
            return human
    except Exception:  # noqa: BLE001 — no usable notify configuration
        pass
    try:
        names = sorted(cfg.human_names)
        if len(names) == 1:
            return normalize_human(names[0])
    except Exception:  # noqa: BLE001 — no declared human
        pass
    return None


def visible_to(human: str, *, seen_by: str, responsible: str | None) -> bool:
    """§8: a person's performance is visible to that person and to the
    project's responsible, nobody else. An agent's profile is not gated."""
    if not human or not human.startswith(work.HUMAN_PREFIX):
        return True
    return bool(seen_by) and (seen_by == human or seen_by == responsible)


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

    # §1: the delay runs from the request to the DELIVERY. On a mesh where the
    # merge is the delivery (ameesh staging) there is no later milestone; on
    # Nexlink the `delivered` milestone comes after staging/prod, and the delay
    # must include it (the engine's `delivered_ts` − `created_ts`). A lot
    # delivered outside the target carries no merge milestone at all: its
    # delivery is the end.
    if delivered is not None and (finished is None or delivered > finished):
        end = delivered
    else:
        end = finished

    delay = None
    stages: dict = {}
    if created is not None and end is not None:
        delay = max(0.0, (end - created) / 60.0)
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
           "stages": stages,
           # #9772: the text feeds the similar-lots search, never a quantile.
           "title": str(row.get("title") or ""),
           "body": str(row.get("body") or "")}
    if end is not None:
        out["delivered_ts"] = end
    return out


def observations(db, *, limit: int = HISTORY_LIMIT, cfg=None,
                 seen_by: str = "", rows=None) -> list[dict]:
    """The corpus: one observation per delivered lot of the mesh.

    Three read-only queries at most (the delivered lots, their measures, the
    attributed turn lines); no write, no clock. A human profile stays `?` when
    the requester may not see that person's performance (§8); the lot still
    feeds the broader, team-level groups. Its text is blanked too: the engine
    must not surface it as a similar lot, which would expose the person's lot
    id, title and individual delay (review #50822). The responsible of a
    project is read once per project. `rows` reuses an `estimate_history`
    read already made (the bias replay, #9776): one observation per row, in
    the same order."""
    if rows is None:
        rows = storage.of(db).work.estimate_history(app=None, limit=limit)
    ids = [int(row["id"]) for row in rows]
    measures = {int(measure["work_item_id"]): measure
                for measure in storage.of(db).work.measures(ids)}
    lines: dict = defaultdict(list)
    for line in storage.of(db).turn_costs.work_item_lines(ids):
        lines[int(line["work_item_id"])].append(line)
    responsibles: dict = {}

    def allowed(human, project):
        if not seen_by:
            return False
        if seen_by == human:
            return True
        if project not in responsibles:
            responsibles[project] = (project_responsible(db, cfg, project)
                                     if cfg is not None else None)
        return seen_by == responsibles[project]

    corpus = []
    for row in rows:
        obs = observation(row, measures.get(int(row["id"])),
                          lines.get(int(row["id"]), ()))
        profile = obs["profile"]
        if profile.startswith(work.HUMAN_PREFIX) and not allowed(profile, obs["project"]):
            obs["profile"] = UNKNOWN
            # §8: no similar-lot entry either (id, title, individual delay).
            obs["title"] = ""
            obs["body"] = ""
        corpus.append(obs)
    return corpus


def target(item: dict, profile: str | None) -> dict:
    """The target dimensions: the lot's project, type and DECLARED size, and
    the profile of its assignee (or `--assignee`). The lot's title and body
    ride along for the similar-lots search (#9772); the engine does not echo
    them in `target`."""
    return {"lot": int(item["id"]),
            "project": item.get("app") or item.get("workstream") or UNKNOWN,
            "type": item.get("type") or UNKNOWN,
            "size": item.get("change_size") or UNKNOWN,
            "profile": profile or UNKNOWN,
            "title": str(item.get("title") or ""),
            "body": str(item.get("body") or "")}


def automatic(db, *, project="", type="", size="", assignee=None,  # noqa: A002
              title="", body="", cfg=None, seen_by="") -> dict | None:
    """The module's automatic estimate for a lot that may not exist yet
    (#9775): effort p50/p80, or None when the corpus cannot place it.

    `project`, `type` and `size` are the lot's declared dimensions; `assignee`
    is the real executor. Human profiles are excluded even for an authorized
    requester because the result is persisted for all lot readers (§8).
    The result is one compact dict, never the full
    contract: ``{minutes, p80_minutes, metric, delay_minutes,
    delay_p80_minutes, samples, group, level, key}`` — the effort
    (``minutes``) and the delay (``delay_minutes``) are distinct (#10185,
    owner decision #250096): effort for the load, delay for the dates. A
    delay the corpus cannot give stays None; it never blocks the effort.
    `level` is the fallback level the engine selected for the effort
    (``type`` for the widest one) and `key` its group values
    (:func:`group_key`), #10181. The caller writes the result with
    `kind = 'module'`; it never overwrites a human estimate.
    """
    profile = None
    if (assignee or "").strip():
        try:
            _label, profile = assignee_profile(db, cfg, assignee)
        except WorkEstimateError:
            # an assignee no longer in the registry keeps the broader groups
            profile = None
    if profile and profile.startswith(work.HUMAN_PREFIX):
        profile = None
    wanted = {"project": project or UNKNOWN, "type": type or UNKNOWN,
              "size": size or UNKNOWN, "profile": profile or UNKNOWN,
              "title": title or "", "body": body or ""}
    result = engine.build(observations(db, cfg=cfg, seen_by="")).estimate(wanted)
    effort = result.get("effort") or {}
    p50 = effort.get("p50")
    if p50 is None:
        return None
    p80 = effort.get("p80")
    p80 = p50 if p80 is None else max(p50, p80)
    delay = result.get("delay") or {}
    delay_p50 = delay.get("p50")
    delay_p80 = delay.get("p80")
    if delay_p50 is None:
        # Un p80 sans p50 n'a pas de sens et ne doit pas être persisté seul.
        delay_p80 = None
    elif delay_p80 is None:
        delay_p80 = delay_p50
    else:
        delay_p80 = max(delay_p50, delay_p80)
    return {"minutes": max(1, int(round(float(p50)))),
            "p80_minutes": max(1, int(round(float(p80)))),
            "metric": "effort",
            "delay_minutes": (max(1, int(round(float(delay_p50))))
                              if delay_p50 is not None else None),
            "delay_p80_minutes": (max(1, int(round(float(delay_p80))))
                                  if delay_p80 is not None else None),
            "samples": int(effort.get("samples") or 0),
            "group": effort.get("group") or {},
            "level": effort.get("level") or None,
            "key": group_key(effort.get("level"), effort.get("group"))}


def group_key(level, group) -> str | None:
    """#10181: the selected group as ``dim=value`` pairs in the level's
    order (``project=acme,type=bug``), or None without a level."""
    if not level:
        return None
    group = group or {}
    dims = [dim.strip() for dim in str(level).split(",") if dim.strip()]
    return ",".join("%s=%s" % (dim, group.get(dim, UNKNOWN)) for dim in dims)


def estimate(db, lot, *, assignee: str | None = None, cfg=None,
             limit: int = HISTORY_LIMIT, seen_by: str | None = None):
    """`(ameesh-estimate/1 body, lot item, assignee label, restricted)` for
    `lot`; `restricted` says the target's human profile was hidden by §8.

    `assignee` overrides the lot's actual assignee for the target profile. It
    changes the estimate, never the lot (read-only). Unknown lots and explicit
    unknown assignees raise :class:`WorkEstimateError`. `seen_by` defaults to
    the session's requester (:func:`requester`); tests pass it explicitly.
    """
    item = work.get(db, lot)
    if item is None:
        raise WorkEstimateError("lot %s not found" % lot)
    if seen_by is None:
        seen_by = requester(cfg, db)
    if assignee is not None:
        label, profile = assignee_profile(db, cfg, assignee, option="--assignee")
    else:
        try:
            label, profile = assignee_profile(db, cfg, item.get("assignee"))
        except WorkEstimateError:
            # an assignee no longer in the registry keeps the estimate (the
            # profile dimension is unknown, broader groups still apply).
            label, profile = (item.get("assignee") or "").strip() or None, None
    restricted = False
    if profile and profile.startswith(work.HUMAN_PREFIX):
        project = item.get("app") or item.get("workstream") or UNKNOWN
        responsible = (project_responsible(db, cfg, project)
                       if cfg is not None else None)
        if not visible_to(profile, seen_by=seen_by, responsible=responsible):
            profile, restricted = None, True
    body = engine.build(observations(db, limit=limit, cfg=cfg,
                                     seen_by=seen_by)).estimate(target(item, profile))
    return body, item, label, restricted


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


def _similar_text(similar: dict) -> list[str]:
    """The delivered lots close by their text (#9772), with their real
    durations. A signal, never a group change: the percentiles keep the
    engine's fallback group."""
    similar = similar or {}
    matches = int(similar.get("matches") or 0)
    if not matches:
        return ["similar lots: none (no delivered lot shares three title "
                "words or a cited file; text #9772)"]
    lines = ["similar lots: %d delivered (text #9772)" % matches]
    for entry in similar.get("lots") or ():
        ident = entry.get("lot")
        title = (entry.get("title") or "").strip()
        motifs = "; ".join(str(motif) for motif in (entry.get("motifs") or ()))
        facts = []
        for name, field in (("effort", "effort_minutes"),
                            ("delay", "delay_minutes")):
            value = entry.get(field)
            if value is not None:
                facts.append("%s %s" % (name, _duration(value)))
        if entry.get("cost_usd") is not None:
            facts.append("cost %s" % _usd(entry["cost_usd"]))
        line = "  #%s %s" % (ident if ident is not None else "?",
                             "« %s »" % title if title else "(untitled)")
        if motifs:
            line += " — %s" % motifs
        if facts:
            line += " · %s" % ", ".join(facts)
        lines.append(line)
    return lines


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
                    explain: bool = False, restricted: bool = False) -> str:
    """The human-readable form; `--explain` adds the target, the corpus size,
    each group and effectif and the full fallback path. `restricted` says the
    target's human profile was hidden by the privacy rule (§8)."""
    wanted = body.get("target") or {}
    who = assignee or (item.get("assignee") or "").strip() or "unassigned"
    profile = wanted.get("profile") or UNKNOWN
    lines = ["#%s %s — %s · %s" % (
        item.get("id"), (item.get("title") or "").strip(),
        wanted.get("type") or UNKNOWN, wanted.get("size") or UNKNOWN)]
    lines.append("assignee: %s (%s)" % (who, profile))
    if restricted:
        lines.append("human profile hidden: visible to the person and the "
                     "project's responsible only (spec #7034 §8; full "
                     "visibility model #9777)")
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
        lines.extend(_similar_text(body.get("similar") or {}))
    return "\n".join(lines)

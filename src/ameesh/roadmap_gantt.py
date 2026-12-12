# SPDX-License-Identifier: AGPL-3.0-only
"""Read a portfolio Gantt from the caller's repeatable-read snapshot."""
from __future__ import annotations

import json

from . import roadmap_project_lifecycle as lifecycle, roadmap_project_links as links
from . import roadmap_projects as projects
from .storage.postgres import roadmap_project_links as link_store

SCHEMA = "ameesh-portfolio-gantt/1"


def _progress(project):
    """Group each lot under every phase it names and count its advance.

    A lot with one path names one milestone. If it has several paths with
    different milestones it contributes to each of them; `milestone` stays
    null so a client cannot silently pick one. A lot resolved to no milestone
    is left out of the phase counts.
    """
    groups = {}
    for milestone in project["milestones"]:
        milestone["lots"] = []
        milestone["progress"] = {"lots": 0, "started": 0, "closed": 0, "states": {}}
        groups[milestone["id"]] = milestone
    for item in project["lots"]:
        named = item.get("milestones")
        if named is None:
            named = [] if item.get("milestone") is None else [item["milestone"]]
        for ident in named:
            milestone = groups.get(ident)
            if milestone is None:
                continue
            milestone["lots"].append(item["id"])
            progress = milestone["progress"]
            progress["lots"] += 1
            if item.get("started_at") is not None:
                progress["started"] += 1
            if item.get("closed_at") is not None:
                progress["closed"] += 1
            state = item.get("state")
            if state is not None:
                progress["states"][state] = progress["states"].get(state, 0) + 1
    for milestone in project["milestones"]:
        milestone["lots"].sort()
        milestone["progress"]["states"] = dict(sorted(milestone["progress"]["states"].items()))


def _estimate(row):
    """Fold the estimate columns into `estimate`, keeping `estimate_minutes`.

    #10185 (owner decision #250096): the planning estimate carries two
    distinct quantities — `effort_minutes` (the load) and `delay_minutes`
    (the dates), never one read as the other. `minutes` stays the in-force
    p50 for compatibility; the explicit fields are null when the in-force
    estimate is human (a human estimate is a work duration, not an effort).
    `module` carries the latest module row's effort and the delay that row
    carries; a row without a delay leaves the delay null, never an older
    row's delay.

    #10181: `source` is the lot's `estimate_source` (null without an estimate
    in force); `module` also carries the selected fallback group (`level`,
    `key`, `samples`), null on a module row written before #10181.
    """
    kind = row.pop("estimate_kind", None)
    source = row.pop("estimate_source", None)
    module = {"minutes": row.pop("module_minutes", None),
              "p80_minutes": row.pop("module_p80_minutes", None),
              "metric": row.pop("module_metric", None),
              "delay_minutes": row.pop("module_delay_minutes", None),
              "delay_p80_minutes": row.pop("module_delay_p80_minutes", None),
              "level": row.pop("module_level", None),
              "key": row.pop("module_group_key", None),
              "samples": row.pop("module_samples", None)}
    if module["minutes"] is None:
        module = None
    in_force = module if kind == "module" and module is not None else {}
    row["estimate"] = {"minutes": row.get("estimate_minutes"), "kind": kind,
                       "source": source if row.get("estimate_minutes") is not None else None,
                       "p80_minutes": in_force.get("p80_minutes"),
                       "metric": in_force.get("metric"),
                       "effort_minutes": in_force.get("minutes"),
                       "effort_p80_minutes": in_force.get("p80_minutes"),
                       "delay_minutes": in_force.get("delay_minutes"),
                       "delay_p80_minutes": in_force.get("delay_p80_minutes"),
                       "module": module}
    return row


def read(db, project_ids):
    definitions = projects.list_definitions(db, project_ids)
    # Resolve all active project memberships, so edges can identify projects
    # outside the requested selection. The enclosing transaction fixes the view.
    memberships = link_store.work_rows(db, None, active_only=True)
    by_project = {}
    projects_by_lot = {}
    for row in memberships:
        ident = row["lot_id"]
        if ident is not None:
            projects_by_lot.setdefault(ident, set()).add(row["project_id"])
    for definition in definitions:
        ident = definition["id"]
        status = lifecycle.read(db, ident)
        work = links.project_work(db, ident)
        lots = {}
        for item in work["lots"] + work["prerequisites"]:
            lot = lots.setdefault(item["id"], dict(item, paths=[]))
            lot["paths"].extend(item["paths"])
        by_project[ident] = {"id": ident, "title": definition["title"],
                             "responsible": definition["responsible"],
                             "state": status["state"], "revision": definition["revision"],
                             "link_version": work["link_version"],
                             "milestones": status["milestones"],
                             "delivery_milestone": status["delivery_milestone"],
                             "lots": list(lots.values())}
    ids = sorted({item["id"] for project in by_project.values() for item in project["lots"]})
    # #9913: the latest module row of each lot carries its p80 and metric.
    # It is the estimate in force when `work_items` names the module as its
    # source; a human (or agent) estimate in force has no p80.
    # #10185: the module also carries its delay, distinct from its effort.
    # The delay is read from the latest module row, the one that makes the
    # estimate in force: a row written without a delay (previous version, or
    # no corpus delay) leaves the lot undated instead of reusing an older
    # row's delay, which after a reassignment was the previous agent's.
    # #10181: it also carries its fallback group (level, key, samples).
    details = db.query("""SELECT w.id, w.issue_ref, w.planned_start::text AS planned_start,
        w.planned_end::text AS planned_end, w.estimate_minutes,
        CASE WHEN w.estimate_minutes IS NULL THEN NULL
             WHEN w.estimate_source = 'module' OR w.estimate_by = 'module' THEN 'module'
             ELSE 'human' END AS estimate_kind,
        m.minutes AS module_minutes, m.p80_minutes AS module_p80_minutes,
        m.metric AS module_metric,
        m.delay_minutes AS module_delay_minutes,
        m.delay_p80_minutes AS module_delay_p80_minutes,
        m.level AS module_level, m.group_key AS module_group_key,
        m.samples AS module_samples, w.estimate_source,
        w.started_at::text AS started_at, w.closed_at::text AS closed_at
        FROM work_items w
        LEFT JOIN LATERAL (SELECT e.minutes, e.p80_minutes, e.metric,
                                  e.delay_minutes, e.delay_p80_minutes,
                                  e.level, e.group_key, e.samples
                             FROM work_item_estimates e
                            WHERE e.work_item_id = w.id AND e.kind = 'module'
                            ORDER BY e.at DESC, e.id DESC LIMIT 1) m ON true
        WHERE w.id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
        ORDER BY w.id""", (json.dumps(ids),))
    details_by_id = {row["id"]: _estimate(dict(row)) for row in details}
    for project in by_project.values():
        for item in project["lots"]:
            item.update(details_by_id[item["id"]])
        _progress(project)
    edges = db.query("""SELECT work_item_id, blocker_id FROM work_item_dependencies
        WHERE work_item_id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
           OR blocker_id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
        ORDER BY work_item_id, blocker_id""", (json.dumps(ids), json.dumps(ids)))
    edges = [dict(edge, project_ids=sorted(projects_by_lot[edge["work_item_id"]]),
                  blocker_project_ids=sorted(projects_by_lot[edge["blocker_id"]]))
             for edge in edges if edge["work_item_id"] in projects_by_lot
             and edge["blocker_id"] in projects_by_lot]
    return {"schema": SCHEMA, "projects": list(by_project.values()), "dependencies": edges}

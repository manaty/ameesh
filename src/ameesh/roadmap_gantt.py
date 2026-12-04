# SPDX-License-Identifier: AGPL-3.0-only
"""Read a portfolio Gantt from the caller's repeatable-read snapshot."""
from __future__ import annotations

import json

from . import roadmap_project_lifecycle as lifecycle, roadmap_project_links as links
from . import roadmap_projects as projects
from .storage.postgres import roadmap_project_links as link_store

SCHEMA = "ameesh-portfolio-gantt/1"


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
    details = db.query("""SELECT id, issue_ref, planned_start::text AS planned_start,
        planned_end::text AS planned_end, estimate_minutes,
        started_at::text AS started_at, closed_at::text AS closed_at
        FROM work_items WHERE id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
        ORDER BY id""", (json.dumps(ids),))
    details_by_id = {row["id"]: row for row in details}
    for project in by_project.values():
        for item in project["lots"]:
            item.update(details_by_id[item["id"]])
    edges = db.query("""SELECT work_item_id, blocker_id FROM work_item_dependencies
        WHERE work_item_id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
           OR blocker_id IN (SELECT jsonb_array_elements_text(%s::jsonb)::bigint)
        ORDER BY work_item_id, blocker_id""", (json.dumps(ids), json.dumps(ids)))
    edges = [dict(edge, project_ids=sorted(projects_by_lot[edge["work_item_id"]]),
                  blocker_project_ids=sorted(projects_by_lot[edge["blocker_id"]]))
             for edge in edges if edge["work_item_id"] in projects_by_lot
             and edge["blocker_id"] in projects_by_lot]
    return {"schema": SCHEMA, "projects": list(by_project.values()), "dependencies": edges}

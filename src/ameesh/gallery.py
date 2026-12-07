# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only, session-scoped data for the Claude Code gallery."""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone

from . import config, db as database, decisions, identity, projects, registry
from . import planned_waits, roadmap, roadmap_gantt, storage
from . import work_lifecycle as lifecycle

SCHEMA = "ameesh-gallery/1"
NEXT = {
    "intake": "Prise en charge", "build": "Terminer le travail en cours",
    "qa": "Contrôle ou relecture", "validated": "Intégration",
    "blocked": "Lever le blocage", "waiting_human": "Action humaine consignée",
}


def _viewer(cfg, db):
    try:
        human = decisions.answering_human(cfg, db).human
    except decisions.DecisionError:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok or binding.source not in {"session", "runner"}:
            raise ValueError("session Ameesh non vérifiée") from None
        scope = binding.projects
        if scope is None:
            scope = projects.agent_projects(registry.get(db, binding.name) or {})
        return binding.name, False, list(scope)
    if hasattr(os, "getuid"):
        import pwd
        if human != "human:" + pwd.getpwuid(os.getuid()).pw_name:
            raise ValueError("identité humaine incohérente avec le compte local")
    return human, True, None


def _lots(db, scope):
    return db.query(
        """SELECT id, title, app, state, assignee, external_executor,
                  workflow_stage, issue_ref, package_id, package_parent, planned_delivery::text AS due
             FROM work_items
            WHERE closed_at IS NULL AND NOT (state = ANY(%s::text[]))
              AND (%s::text[] IS NULL OR app = ANY(%s::text[]))
            ORDER BY updated_at DESC, id DESC""",
        (list(lifecycle.COMPLETED), scope, scope))


def _ci_by_lot(db, ids):
    if not ids:
        return {}
    rows = db.query(
        """SELECT DISTINCT ON (c.work_item_id, c.repo, c.workflow)
                  c.work_item_id, c.workflow, c.status
             FROM ci_runs c JOIN work_items w ON w.id = c.work_item_id
            WHERE c.work_item_id = ANY(%s::bigint[]) AND c.head_sha = w.branch_head
              AND c.superseded_by IS NULL
            ORDER BY c.work_item_id, c.repo, c.workflow, c.run_id DESC""",
        (ids,))
    by_lot = {}
    for row in rows:
        by_lot.setdefault(row["work_item_id"], []).append(
            {"workflow": row["workflow"], "status": row["status"]})
    return by_lot


def _lot(row, gate, ci):
    return {
        "id": row["id"], "title": row["title"], "project": row["app"],
        "state": row["state"], "stage": row["workflow_stage"],
        "assignee": row["external_executor"] or row["assignee"],
        "issue": row["issue_ref"], "due": row["due"],
        "next": gate["gesture"] if gate else NEXT.get(row["state"]),
        "waiting_on": gate["executor"] if gate else None, "ci": ci,
    }


def _roadmap(db, scope):
    plans = roadmap_gantt.read(db, None)["projects"]
    ids = [lot["id"] for plan in plans for lot in plan["lots"]]
    apps = {row["id"]: row["app"] for row in db.query(
        "SELECT id, app FROM work_items WHERE id = ANY(%s::bigint[])", (ids,))}
    result = []
    for plan in plans:
        app_names = {apps.get(lot["id"]) for lot in plan["lots"]}
        # A shared roadmap can contain lots beyond an agent's declared scope.
        if scope is not None and (not app_names or not app_names.issubset(scope)):
            continue
        lots = {lot["id"]: lot for lot in plan["lots"]}
        milestones = []
        for milestone in plan["milestones"]:
            linked = [lots[ident] for ident in milestone["lots"]]
            milestones.append({
                "id": milestone["id"], "title": milestone.get("title") or milestone["id"],
                "target": milestone.get("forecast") or milestone.get("initial_target"),
                "observed": bool(milestone.get("actual")),
                "lots": [{
                    "id": lot["id"], "title": lot["title"], "state": lot["state"],
                    "issue": lot["issue_ref"],
                } for lot in linked],
            })
        result.append({
            "id": plan["id"], "title": plan["title"], "state": plan["state"],
            "projects": sorted(name for name in app_names if name),
            "milestones": milestones,
        })
    if not result:
        # Meshes using the original plan still have dated commitments.
        commitments = [row for row in storage.of(db).roadmap.commitments(
            statuses=roadmap.LIVE_STATUSES) if row["kind"] == "commitment"
            and (scope is None or row.get("project") in scope)]
        refs = [row["work_item_id"] for row in commitments if row.get("work_item_id")]
        linked = {row["id"]: dict(row) for row in db.query(
            "SELECT id, title, state, issue_ref AS issue, app FROM work_items "
            "WHERE id = ANY(%s::bigint[])", (refs,))}
        for row in commitments:
            lot = linked.get(row.get("work_item_id"))
            if scope is not None and lot and lot["app"] not in scope:
                continue
            app = row.get("project") or (lot and lot["app"])
            result.append({
                "id": f"commitment-{row['id']}", "title": app or "Plan Ameesh",
                "state": row["status"], "projects": [app] if app else [],
                "milestones": [{
                    "id": str(row["id"]), "title": row["what"],
                    "target": {"value": row["due_on"]} if row.get("due_on") else None,
                    "observed": False, "lots": [lot] if lot else [],
                }],
            })
    return result


def snapshot(cfg, db):
    with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
        viewer, human, scope = _viewer(cfg, tx)
        rows = _lots(tx, scope)
        pending = decisions.pending(tx, human=viewer) if human else []
        # Unaddressed requests are neither personal nor assigned to this viewer.
        requests = [{key: row[key] for key in (
            "id", "lot", "project", "question", "due_ts", "urgent", "needs_signature"
        )} for row in pending if row["owner"] == viewer]
        personal = {row["lot"] for row in requests}
        ids = [row["id"] for row in rows]
        events = storage.of(tx).progress.lot_hold_events(ids, planned_waits.HOLD_NOTE_PATTERNS)
        holds = planned_waits.active_holds(tx, events, cfg=cfg)
        ci = _ci_by_lot(tx, ids)
        lots = []
        for row in rows:
            gate = planned_waits.human_gate(row["id"], holds.get(row["id"]), requests)
            if viewer in (row["assignee"], row["external_executor"]):
                personal.add(row["id"])
            if human and gate and gate["what"] == "hold" and gate["executor"] == "owner":
                owner, _source = decisions.resolve_owner(cfg, tx, None, row)
                if owner == viewer:
                    personal.add(row["id"])
            lots.append(_lot(row, gate, ci.get(row["id"], [])))
        plans = _roadmap(tx, scope)
    return {
        "schema": SCHEMA, "viewer": viewer, "human": human,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "counts": dict(Counter(row["state"] for row in rows)),
        "lots": lots, "personal": [row["id"] for row in rows if row["id"] in personal],
        "decisions": requests, "roadmap": plans,
    }


def main(argv=None):
    argparse.ArgumentParser(prog="ameesh gallery", description="Read-only gallery JSON").parse_args(argv)
    try:
        cfg = config.load(register_credentials=False)
        db = database.connect(cfg, writer=False)
        try:
            data = snapshot(cfg, db)
        finally:
            db.close()
    except (ValueError, database.DbError) as exc:
        print(f"gallery: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False))
    return 0

# SPDX-License-Identifier: AGPL-3.0-only
"""PostgreSQL journal for roadmap decisions, ordered per canonical Project."""
import json


def lock_project(db, project_id):
    rows = db.query("SELECT active, revision, definition FROM roadmap_projects "
                    "WHERE id=%s FOR UPDATE", (project_id,))
    return rows[0] if rows else None


_COLUMNS = ("version, decision_id, binding_id, to_char(at AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS at, decision, "
            "before_value AS before, after_value AS after")


def _event(row):
    return {**row["decision"], **{key: value for key, value in row.items() if key != "decision"}}


def history(db, project_id):
    rows = db.query("SELECT " + _COLUMNS + " FROM roadmap_project_events "
                    "WHERE project_id=%s ORDER BY version", (project_id,))
    return [_event(row) for row in rows]


def append(db, project_id, version, decision_id, decision, before, after, binding_id=None):
    rows = db.query(
        "INSERT INTO roadmap_project_events "
        "(project_id, version, decision_id, decision, before_value, after_value, binding_id) "
        "VALUES (%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s) RETURNING "
        + _COLUMNS,
        (project_id, version, decision_id, json.dumps(decision), json.dumps(before), json.dumps(after),
         binding_id))
    return _event(rows[0])

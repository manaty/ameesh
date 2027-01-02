# SPDX-License-Identifier: AGPL-3.0-only
"""Postgres operations for the roadmap project attachment journal."""
from __future__ import annotations

import json

from ... import roadmap_project_lock


# A NULL WorkPackage.canon is the host's current default. Resolve it when
# recording and reading the FK so reordering configured canons keeps the
# original attachment. A client on an unsynchronised host may use the default
# only when all recorded hosts agree. When no host records a default canon id
# (a canon identified from its directory), NULL is the value every reader
# resolves and stays valid; only a NULL that hides known, diverging ids is
# refused by `change_link`.
_DEFAULT_CANON = """
    SELECT coalesce(max(canon_id) FILTER (WHERE host = %s),
                    CASE WHEN min(canon_id) = max(canon_id) THEN min(canon_id) END) AS id
      FROM canon_state WHERE canon = ''
"""

_EVENT_COLUMNS = """
e.project_id, e.version, e.request_id, e.revision, e.action, e.relation, e.actor, e.verification, e.binding_id,
e.signed_decision, e.signed_by, e.milestone, e.reason, e.approval, e.delegated,
CASE WHEN e.lot_id IS NULL THEN 'package' ELSE 'lot' END AS target_kind,
coalesce(to_jsonb(e.lot_id), to_jsonb(e.package_id)) AS target_id,
to_char(e.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS recorded_at
"""


def lock_project(db, project_id):
    # Same key as the insert guard and canon sync (#9768): the version series
    # and the canonical revision are read under one order. The limited login
    # only has SELECT on roadmap_projects, so no FOR UPDATE here. An inactive
    # project is not returned, as with the former 0632 lock helper, so a
    # withdrawn project is refused before its journal is read (replays too).
    roadmap_project_lock.acquire(db, project_id)
    rows = db.query("SELECT true AS active, revision, definition FROM roadmap_projects"
                    " WHERE id = %s AND active", (project_id,))
    return rows[0] if rows else None


def target(db, kind, ident, *, lock=True):
    """`lock=False` for read-only callers (`portfolio scope`, #9747)."""
    if kind == "lot":
        return db.query("SELECT id, NULL::text AS canon, true AS present,"
                        " false AS canon_ambiguous FROM work_items WHERE id = %s", (ident,))
    return db.query(
        "WITH default_canon AS (" + _DEFAULT_CANON + ")"
        " SELECT id, coalesce(canon, (SELECT id FROM default_canon)) AS canon, present,"
        "        coalesce(canon, (SELECT id FROM default_canon)) IS NULL"
        "        AND EXISTS (SELECT 1 FROM canon_state"
        "                     WHERE canon = '' AND canon_id IS NOT NULL) AS canon_ambiguous"
        " FROM work_packages WHERE id = %s" + (" FOR SHARE" if lock else ""), (db.cfg.host, ident))


def history(db, project_id, request_id=None):
    """Read receipts for visible targets, even after a package changes canon."""
    sql = ("SELECT " + _EVENT_COLUMNS + """
           FROM roadmap_project_link_events e JOIN roadmap_projects p ON p.id = e.project_id
           LEFT JOIN work_items w ON w.id = e.lot_id
           LEFT JOIN work_packages k ON k.id = e.package_id
           WHERE e.project_id = %s AND (w.id IS NOT NULL OR k.id IS NOT NULL)
           """)
    params = (project_id,)
    if request_id is not None:
        sql += " AND e.request_id = %s"
        params += (request_id,)
    return db.query(sql + " ORDER BY e.version", params)


def version(db, project_id):
    return db.query("SELECT coalesce(max(version), 0) AS version"
                    " FROM roadmap_project_link_events WHERE project_id = %s", (project_id,))[0]["version"]


def attached_canons(db, project_id, relation, lot_id, package_id):
    """Return the canons with an open attachment for this target and relation."""
    rows = db.query("""
        SELECT package_canon FROM (
            SELECT DISTINCT ON (package_canon) package_canon, action
              FROM roadmap_project_link_events
             WHERE project_id = %s AND relation = %s
               AND lot_id IS NOT DISTINCT FROM %s::bigint
               AND package_id IS NOT DISTINCT FROM %s::text
             ORDER BY package_canon, version DESC
        ) latest WHERE action IN ('attach', 'verify')
    """, (project_id, relation, lot_id, package_id))
    return [row["package_canon"] for row in rows]


def latest_state(db, project_id, relation, lot_id, package_id, canon):
    rows = db.query("""SELECT project_id, version, revision, action, verification, actor, relation,
               lot_id, package_id, package_canon, milestone, reason, approval, delegated
          FROM roadmap_project_link_events
        WHERE project_id=%s AND relation=%s AND lot_id IS NOT DISTINCT FROM %s::bigint
          AND package_id IS NOT DISTINCT FROM %s::text AND package_canon IS NOT DISTINCT FROM %s::text
        ORDER BY version DESC LIMIT 1""", (project_id, relation, lot_id, package_id, canon))
    return rows[0] if rows else None


def append(db, project_id, version, request_id, revision, action, relation,
           lot_id, package_id, canon, actor, verification, binding_id, signed_decision=None,
           milestone=None, approval=None, delegated=False, reason=None):
    return db.query("""
        INSERT INTO roadmap_project_link_events AS e
               (project_id, version, request_id, revision, action, relation,
                lot_id, package_id, package_canon, actor, verification, binding_id, signed_decision,
                milestone, reason, approval, delegated, authority_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 1)
        RETURNING """ + _EVENT_COLUMNS,
        (project_id, version, request_id, revision, action, relation, lot_id, package_id, canon, actor, verification, binding_id,
         signed_decision, milestone, reason, json.dumps(approval) if approval is not None else None,
         delegated))[0]


def work_rows(db, project_ids, *, active_only, lot_id=None):
    """Explicit links and each matching path, including packages with zero lots.

    Resolve in one snapshot. Starting at the explicitly attached packages keeps
    unlinked parts of the mesh out of the recursive walk. Remember the declaring
    canon because canon sync may release and reassign a WorkPackage ID.
    """
    select_projects = "WHERE active" if active_only else "WHERE true"
    params = (db.cfg.host,)
    if project_ids is not None:
        select_projects += " AND id IN (SELECT jsonb_array_elements_text(%s::jsonb))"
        params += (json.dumps(list(project_ids)),)
    select_lot = ""
    if lot_id is not None:
        select_lot = " WHERE result.lot_id = %s"
        params += (lot_id,)
    return db.query("""
        WITH RECURSIVE default_canon AS (""" + _DEFAULT_CANON + """), projects AS (
            SELECT id FROM roadmap_projects """ + select_projects + """
        ), latest AS (
            SELECT DISTINCT ON (e.project_id, e.lot_id, e.package_id, e.package_canon, e.relation)
                   e.project_id, e.lot_id, e.package_id, e.package_canon, e.relation, e.action, e.verification,
                   e.milestone, e.revision
              FROM roadmap_project_link_events e JOIN projects p ON p.id = e.project_id
             ORDER BY e.project_id, e.lot_id, e.package_id, e.package_canon, e.relation, e.version DESC
        ), links AS (
            SELECT e.project_id, e.lot_id, e.package_id, e.package_canon, e.relation, e.verification,
                   e.milestone, e.revision, w.title, w.state, k.kind AS package_kind, k.canon AS anchor_canon
              FROM latest e
              LEFT JOIN work_items w ON w.id = e.lot_id
              LEFT JOIN work_packages k ON k.id = e.package_id
                    AND coalesce(k.canon, (SELECT id FROM default_canon))
                        IS NOT DISTINCT FROM e.package_canon
             WHERE e.action IN ('attach', 'verify') AND (w.id IS NOT NULL OR k.present)
        ), packages(project_id, root_id, relation, canon, id, path, verification, milestone,
                    attached_revision) AS (
            SELECT project_id, package_id, relation, anchor_canon, package_id, ARRAY[package_id], verification,
                   milestone, revision
              FROM links WHERE package_id IS NOT NULL
            UNION ALL
            SELECT a.project_id, a.root_id, a.relation, a.canon, k.id, a.path || k.id, a.verification,
                   a.milestone, a.attached_revision
              FROM packages a JOIN work_packages k ON k.parent = a.id
               AND k.canon IS NOT DISTINCT FROM a.canon AND k.present
             WHERE NOT k.id = ANY(a.path)
        ), result AS (
            SELECT project_id, relation, lot_id AS direct_id, package_id, package_kind,
                   lot_id, title, state, '[]'::jsonb AS path, verification, milestone, revision AS attached_revision
              FROM links
            UNION ALL
            SELECT a.project_id, a.relation, NULL::bigint, a.root_id, NULL::text,
                   w.id, w.title, w.state, to_jsonb(a.path), a.verification, a.milestone, a.attached_revision
              FROM packages a JOIN work_items w ON w.package_id = a.id
        ), versions AS (
            SELECT e.project_id, max(e.version) AS version
              FROM roadmap_project_link_events e JOIN projects p ON p.id = e.project_id
             GROUP BY e.project_id
        )
        SELECT p.id AS project_id, coalesce(v.version, 0) AS version,
               result.relation, result.direct_id, result.package_id, result.package_kind,
               result.lot_id, result.title, result.state, result.path, result.verification,
               result.milestone, result.attached_revision
          FROM projects p LEFT JOIN versions v ON v.project_id = p.id
          LEFT JOIN result ON result.project_id = p.id
        """ + select_lot + """
         ORDER BY p.id, result.lot_id NULLS FIRST, result.package_id NULLS FIRST,
                  result.relation, result.path
    """, params)


def open_attachments(db, project_id):
    """Open explicit attachments of a project with the revision they quote."""
    rows = db.query("""
        SELECT DISTINCT ON (lot_id, package_id, package_canon, relation)
               lot_id, package_id, relation, revision, action, verification, milestone,
               reason
          FROM roadmap_project_link_events
         WHERE project_id = %s
         ORDER BY lot_id, package_id, package_canon, relation, version DESC
    """, (project_id,))
    return [row for row in rows if row["action"] in ("attach", "verify")]

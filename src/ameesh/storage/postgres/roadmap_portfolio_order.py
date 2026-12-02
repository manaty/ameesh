# SPDX-License-Identifier: AGPL-3.0-only
"""Named portfolio storage. All project lookups run with the caller's SQL rights."""
from __future__ import annotations

import json


# Every history read rechecks visibility, including the second project named
# in a move. Retired projects keep their history when they remain readable.
_RECEIPT = """
    m.name, m.version, m.decision_id, m.actor, m.project, m.before_project AS before,
    to_char(m.recorded_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS recorded_at
"""
_VISIBLE_MOVES = """
    FROM roadmap_portfolio_moves m
    JOIN roadmap_projects moved ON moved.id = m.project
    LEFT JOIN roadmap_projects anchor ON anchor.id = m.before_project
    WHERE (m.before_project IS NULL OR anchor.id IS NOT NULL)
"""


# #9655 : the ACL compares identities, not spellings. After `ameesh agent
# rename`, `editors`/`readers` keep the old spelling (agent_rename KEPT), now
# an alias. The caller and every member resolve to their primary through
# `ameesh_resolve_agent_name`; only equal primaries grant access, so an alias
# never opens the portfolio to another agent. Unknown names (`human:` ids)
# resolve to themselves and compare as before.
# A derived table, not a CTE: the psql driver reads `WITH … UPDATE` as DML.
_CALLER = "(SELECT ameesh_resolve_agent_name(%s, %s) AS name) c"


def _members(column, operation):
    return ("ARRAY(SELECT ameesh_resolve_agent_name(member, '%s') FROM unnest(%s) member)"
            % (operation, column))


def read(db, name, actor):
    op = "roadmap.portfolio.read"
    rows = db.query("""
        SELECT p.name, p.version, c.name = ANY(""" + _members("p.editors", op) + """) AS can_edit,
               ARRAY(SELECT project.id FROM unnest(p.project_ids) WITH ORDINALITY item(id, position)
                     JOIN roadmap_projects project ON project.id = item.id AND project.active
                     ORDER BY item.position) AS project_ids,
               (SELECT coalesce(jsonb_agg(to_jsonb(receipt) ORDER BY receipt.version), '[]'::jsonb)
                  FROM (SELECT """ + _RECEIPT + _VISIBLE_MOVES + """
                         AND m.name = p.name) receipt) AS history
          FROM roadmap_portfolios p, """ + _CALLER + """
         WHERE p.name = %s AND (c.name = ANY(""" + _members("p.editors", op) + """)
                                OR c.name = ANY(""" + _members("p.readers", op) + """))
    """, (actor, op, name))
    return rows[0] if rows else None


def create(db, name, project_ids, readers, editors, actor):
    # Filter the entire requested set inside the statement. Naming an unknown
    # or hidden project can never create a partially populated portfolio.
    return db.query("""
        INSERT INTO roadmap_portfolios (name, project_ids, readers, editors, created_by)
        SELECT %s, members.ids, ARRAY(SELECT jsonb_array_elements_text(%s::jsonb)),
               ARRAY(SELECT jsonb_array_elements_text(%s::jsonb)), %s
          FROM (SELECT ARRAY(SELECT jsonb_array_elements_text(%s::jsonb)) AS ids) members
         WHERE NOT EXISTS (
             SELECT FROM unnest(members.ids) wanted(id)
              WHERE NOT EXISTS (SELECT FROM roadmap_projects p WHERE p.id = wanted.id AND p.active)
         )
        ON CONFLICT (name) DO NOTHING RETURNING name
    """, (name, json.dumps(readers), json.dumps(editors), actor, json.dumps(project_ids)))


def lock(db, name, actor):
    op = "roadmap.portfolio.lock"
    rows = db.query("""
        SELECT p.version, c.name = ANY(""" + _members("p.editors", op) + """) AS can_edit
          FROM roadmap_portfolios p, """ + _CALLER + """
         WHERE p.name = %s AND (c.name = ANY(""" + _members("p.editors", op) + """)
                                OR c.name = ANY(""" + _members("p.readers", op) + """))
         FOR UPDATE OF p
    """, (actor, op, name))
    return rows[0] if rows else None


def receipt(db, name, decision_id):
    rows = db.query("SELECT " + _RECEIPT + _VISIBLE_MOVES +
                    " AND m.name = %s AND m.decision_id = %s", (name, decision_id))
    return rows[0] if rows else None


def used_key(db, name, decision_id):
    # A now-invisible project may hide a receipt; its key still has no second use.
    return bool(db.query("SELECT 1 FROM roadmap_portfolio_moves WHERE name = %s AND decision_id = %s",
                         (name, decision_id)))


def apply_move(db, name, project, before, version):
    """Move one visible member. Hidden members retain their relative positions."""
    return db.query("""
        UPDATE roadmap_portfolios AS p
           SET project_ids = ARRAY(
               SELECT item.id FROM unnest(p.project_ids) WITH ORDINALITY item(id, position)
                ORDER BY CASE WHEN item.id = %s
                              THEN coalesce(array_position(p.project_ids, %s::text),
                                            cardinality(p.project_ids) + 1)
                              ELSE item.position END,
                         CASE WHEN item.id = %s THEN 0 ELSE 1 END
           ), version = p.version + 1
         WHERE name = %s AND p.version = %s
           AND EXISTS (SELECT FROM roadmap_projects r WHERE r.active AND r.id = %s
                       AND r.id = ANY(p.project_ids))
           AND (%s::text IS NULL OR EXISTS (SELECT FROM roadmap_projects r
                WHERE r.active AND r.id = %s AND r.id = ANY(p.project_ids)))
        RETURNING p.version
    """, (project, before, project, name, version, project, before, before))


def record(db, name, version, decision_id, actor, project, before):
    return db.query("""
        INSERT INTO roadmap_portfolio_moves AS m (name, version, decision_id, actor, project, before_project)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING """ + _RECEIPT,
        (name, version, decision_id, actor, project, before))[0]

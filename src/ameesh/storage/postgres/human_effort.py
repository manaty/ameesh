# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 / #9801 : effort humain déduit des traces, sur Postgres (0641, 0644).

Les tables `human_effort*` ne se touchent que par les fonctions SECURITY
DEFINER que pose l'administrateur de la base (deploy/sql/role-human-effort.sql) : le rôle
applicatif ne peut plus les lire ni les écrire directement. Seules les traces
sources se lisent ici en SQL.
"""
from __future__ import annotations

import json

from ..human_effort import HumanEffort as Contract


class HumanEffort(Contract):

    def __init__(self, db):
        self.db = db

    def installed(self):
        rows = self.db.query(
            "SELECT to_regprocedure('ameesh_human_effort_replace(date,jsonb)') IS NOT NULL"
            "       AND to_regprocedure('ameesh_human_effort_purge()') IS NOT NULL AS ok")
        return bool(rows and rows[0]["ok"] in (True, "t", "true"))

    def collection_enabled(self):
        rows = self.db.query("SELECT ameesh_human_effort_enabled() AS enabled")
        return bool(rows and rows[0]["enabled"] in (True, "t", "true"))

    def traces(self, *, days, margin_s):
        bounds = self.db.query(
            "SELECT since_day::text AS since_day, cutoff::text AS cutoff"
            "  FROM ameesh_human_effort_resume(%s::integer)",
            (None if days is None else int(days),))[0]
        rows = self.db.query(
            """
            WITH since AS (
                SELECT (%s::date AT TIME ZONE 'UTC') - make_interval(secs => %s) AS ts
            ), traces AS (
                SELECT e.actor AS person, e.work_item_id AS lot, e.created_at AS at,
                       'journal' AS kind
                  FROM work_item_events e, since
                 WHERE e.actor ~ '^human:[^?[:space:]]+$' AND e.created_at >= since.ts
                UNION ALL
                SELECT m.sender, m.work_item_id::bigint, m.created_at, 'mail'
                  FROM agent_mailbox m, since
                 WHERE m.sender ~ '^human:[^?[:space:]]+$'
                   AND m.work_item_id ~ '^[1-9][0-9]{0,17}$'
                   AND m.created_at >= since.ts
                UNION ALL
                -- un message d'humain dans la séance d'un agent : au lot de
                -- la séance de l'agent ouverte à cet instant
                SELECT c.author, coalesce(
                           CASE WHEN c.lot ~ '^[1-9][0-9]{0,17}$' THEN c.lot::bigint END,
                           (SELECT s.work_item::bigint FROM persona_sessions s
                             WHERE s.persona = c.agent
                               AND s.work_item ~ '^[1-9][0-9]{0,17}$'
                               AND s.started_at <= c.created_at
                               AND coalesce(s.ended_at, 'infinity') >= c.created_at
                             ORDER BY s.started_at DESC LIMIT 1)),
                       c.created_at, 'session'
                  FROM conversation_log c, since
                 WHERE c.kind = 'human_message'
                   AND c.author ~ '^human:[^?[:space:]]+$'
                   AND c.created_at >= since.ts
            )
            SELECT t.person, t.lot, extract(epoch FROM t.at)::float8 AS ts, t.kind,
                   coalesce(w.app, '') AS project,
                   coalesce(nullif(w.team, ''), w.app, '') AS team,
                   coalesce(w.type, '') AS lot_type
              FROM traces t JOIN work_items w ON w.id = t.lot
             ORDER BY t.person, t.at, t.lot
            """, (bounds["since_day"], int(margin_s)))
        return {"since_day": bounds["since_day"], "cutoff": bounds["cutoff"],
                "rows": [dict(r, lot=int(r["lot"]), ts=float(r["ts"])) for r in rows]}

    def replace(self, *, since_day, rows):
        payload = json.dumps([
            {"person": r["person"], "lot": int(r["lot"]), "day": str(r["day"]),
             "project": r.get("project") or "", "team": r.get("team") or "",
             "lot_type": r.get("lot_type") or "", "minutes": float(r["minutes"]),
             "traces": int(r["traces"]), "bounded": bool(r.get("bounded"))}
            for r in rows])
        with self.db.transaction() as tx:
            written = tx.query("SELECT ameesh_human_effort_replace(%s::date, %s::jsonb) AS n",
                               (since_day, payload))
        return int(written[0]["n"])

    def purge(self):
        with self.db.transaction() as tx:
            head = tx.query("SELECT deleted, cutoff::text AS cutoff"
                            "  FROM ameesh_human_effort_purge()")[0]
        return {"deleted": int(head["deleted"]), "cutoff": head["cutoff"]}

    def profile(self, *, person=None, project=None):
        rows = self.db.query(
            "SELECT ameesh_human_effort_profile(%s::text, %s::text)::text AS profile",
            (person, project))
        read = json.loads(rows[0]["profile"])
        read["rows"] = [dict(r, lot=int(r["lot"]), traces=int(r["traces"]),
                             minutes=float(r["minutes"]))
                        for r in read.get("rows") or []]
        return read

    def aggregates(self):
        return [dict(r, entries=int(r["entries"])) for r in self.db.query(
            "SELECT team, lot_type, month::text AS month, minutes::float8 AS minutes,"
            "       entries FROM ameesh_human_effort_aggregates()")]

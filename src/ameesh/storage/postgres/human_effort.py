# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 : effort humain déduit des traces, sur Postgres (migration 0641)."""
from __future__ import annotations

import json

from ..human_effort import RETENTION_MONTHS, HumanEffort as Contract

#: premier jour conservé, à l'heure de la base (UTC)
_CUTOFF = ("((now() AT TIME ZONE 'UTC')::date - interval '%d months')::date"
           % RETENTION_MONTHS)
_LOCK = "SELECT pg_advisory_xact_lock(hashtext('ameesh-human-effort'))"


class HumanEffort(Contract):

    def __init__(self, db):
        self.db = db

    def collection_enabled(self):
        rows = self.db.query("SELECT collection_enabled FROM human_effort_settings"
                             " WHERE singleton")
        return bool(rows and rows[0]["collection_enabled"] in (True, "t", "true"))

    def traces(self, *, days, margin_s):
        today = "(now() AT TIME ZONE 'UTC')::date"
        bounds = self.db.query(
            "SELECT greatest(coalesce(" + today + " - %s::int,"
            "                         (SELECT collected_through - 1 FROM human_effort_state),"
            "                         " + _CUTOFF + "), " + _CUTOFF + ")::text AS since_day,"
            "       " + _CUTOFF + "::text AS cutoff",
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
            tx.query(_LOCK)
            tx.execute("DELETE FROM human_effort WHERE day >= %s::date", (since_day,))
            written = tx.query(
                """
                INSERT INTO human_effort (person, work_item_id, day, project, team,
                                          lot_type, minutes, traces, bounded)
                SELECT r.person, r.lot, r.day, r.project, r.team, r.lot_type,
                       round(r.minutes::numeric, 1), r.traces, r.bounded
                  FROM jsonb_to_recordset(%s::jsonb) AS r(
                       person text, lot bigint, day date, project text, team text,
                       lot_type text, minutes float8, traces int, bounded boolean)
                 WHERE r.day >= %s::date AND r.day >= """ + _CUTOFF + """
                RETURNING 1
                """, (payload, since_day))
            # Le curseur n'avance que si la fenêtre recalculée part au plus
            # tard de son point de reprise : une fenêtre explicite plus courte
            # (`collect --days N`) ne saute jamais des jours non collectés.
            tx.execute(
                "INSERT INTO human_effort_state (singleton, collected_through)"
                " SELECT true, (now() AT TIME ZONE 'UTC')::date"
                "  WHERE %s::date <= greatest(coalesce("
                "        (SELECT collected_through - 1 FROM human_effort_state),"
                "        " + _CUTOFF + "), " + _CUTOFF + ")"
                " ON CONFLICT (singleton) DO UPDATE"
                " SET collected_through = excluded.collected_through", (since_day,))
        return len(written)

    def purge(self):
        with self.db.transaction() as tx:
            # Le verrou sérialise avec `replace` ; `now()` est fixe dans la
            # transaction : le compte et l'effacement voient la même borne.
            tx.query(_LOCK)
            head = tx.query("SELECT count(*) AS n, " + _CUTOFF + "::text AS cutoff"
                            "  FROM human_effort WHERE day < " + _CUTOFF)[0]
            if int(head["n"]):
                # Une seule instruction : le détail effacé est exactement
                # celui versé dans l'agrégat (aucune fenêtre entre les deux).
                tx.execute(
                    """
                    WITH gone AS (
                        DELETE FROM human_effort WHERE day < """ + _CUTOFF + """
                        RETURNING team, lot_type,
                                  date_trunc('month', day)::date AS month, minutes
                    )
                    INSERT INTO human_effort_aggregates AS a
                           (team, lot_type, month, minutes, entries)
                    SELECT team, lot_type, month, sum(minutes), count(*)
                      FROM gone GROUP BY team, lot_type, month
                    ON CONFLICT (team, lot_type, month) DO UPDATE
                       SET minutes = a.minutes + excluded.minutes,
                           entries = a.entries + excluded.entries
                    """)
        return {"deleted": int(head["n"]), "cutoff": head["cutoff"]}

    def detail(self, *, person, project=None):
        rows = self.db.query(
            "SELECT work_item_id AS lot, day::text AS day, project, team, lot_type,"
            "       minutes::float8 AS minutes, traces, bounded"
            "  FROM human_effort"
            " WHERE person = %s AND (%s::text IS NULL OR project = %s)"
            "   AND day >= " + _CUTOFF +
            " ORDER BY day, work_item_id", (person, project, project))
        cutoff = self.db.query("SELECT " + _CUTOFF + "::text AS cutoff")[0]["cutoff"]
        return {"cutoff": cutoff,
                "rows": [dict(r, lot=int(r["lot"]), traces=int(r["traces"]))
                         for r in rows]}

    def aggregates(self):
        return [dict(r, entries=int(r["entries"])) for r in self.db.query(
            "SELECT team, lot_type, month::text AS month, minutes::float8 AS minutes,"
            "       entries FROM human_effort_aggregates ORDER BY month, team, lot_type")]

# SPDX-License-Identifier: AGPL-3.0-only
"""Pilote Postgres : lecture de la vue par projet (`ameesh projects`, L62).

Une seule instruction, un seul aller-retour : les agents (état, non-lus, lot
en cours, dépense 24 h), les lots ouverts, le courrier en souffrance et (L124)
les demandes de décision en attente sont agrégés en tableaux JSON dans une
même ligne. Lecture seule, sans migration ; les deux pilotes (psql, psycopg)
rendent les colonnes `json` déjà décodées.

Lot en cours (correctif du 2026-10-11) : trois candidats, tous OUVERTS — un
lot fusionné ou fermé n'est jamais « en cours » : le dernier lot cité par
l'agent dans ses `CITED_SCAN` derniers messages (`mail_lot_*`), le lot de sa
session (`session_lot_*`), le lot ouvert assigné le plus récent
(`assigned_lot_*`). Une référence de lot (`work_item_id` d'un message, lot
de session) est un numéro, ou une étiquette qui désigne UN SEUL lot ouvert
(issue, fiche du plan, branche, premier mot du titre : même règle que
`work.open_by_ref`).
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

from .. import interface
from .decisions import PENDING_BOARD_SQL
from .mailbox import DEAD_LETTERS_SQL
from .registry import NOT_EXTERNAL_SQL

#: états de lot terminés (même liste que `work_items` ailleurs)
_CLOSED = f"('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"
#: messages de l'agent examinés au plus pour trouver le lot qu'il cite
CITED_SCAN = 200


def _lot_ref(expr: str) -> str:
    """Le numéro du lot que désigne la référence `expr` (texte) : un numéro
    (`12`, `#12`), sinon l'étiquette unique d'un lot ouvert (`open_labels`)."""
    ref = "btrim(%s)" % expr
    return ("CASE WHEN %s ~ '^#?[0-9]{1,18}$' THEN ltrim(%s, '#')::bigint"
            " ELSE (SELECT l.id FROM open_labels l WHERE l.ref = lower(%s)) END"
            % (ref, ref, ref))

_BOARD_SQL = """
WITH unread AS (
    SELECT m.recipient, count(*)::bigint AS n
      FROM agent_mailbox m
     WHERE m.delivered_at IS NULL
       AND __NOT_EXTERNAL__
     GROUP BY m.recipient
), spend AS (
    SELECT agent, coalesce(sum(usd), 0)::float8 AS usd_24h, count(*)::bigint AS turns_24h
      FROM turn_costs
     WHERE recorded_at >= now() - interval '24 hours' AND void_reason IS NULL
     GROUP BY agent
), assigned AS (
    SELECT DISTINCT ON (assignee) assignee, id, title, state,
           count(*) OVER (PARTITION BY assignee)::bigint AS n
      FROM work_items
     WHERE assignee IS NOT NULL AND state NOT IN __CLOSED__
       -- #8194 : un suivi n'est ni le lot d'un agent ni un lot ouvert (ici, `lots`)
       AND __NOT_FOLLOW_UP__
     ORDER BY assignee, updated_at DESC, id DESC
), open_labels AS (
    -- une étiquette (issue, fiche du plan, branche, premier mot du titre) qui
    -- désigne UN SEUL lot ouvert (ambiguë, elle ne désigne rien)
    SELECT k.ref, min(w.id) AS id
      FROM work_items w
     CROSS JOIN LATERAL (VALUES (lower(w.issue_ref)), (lower(w.package_id)),
                                (lower(w.branch)),
                                (lower(rtrim(split_part(btrim(w.title), ' ', 1), ':')))) k(ref)
     WHERE w.state NOT IN __CLOSED__ AND coalesce(k.ref, '') <> ''
     GROUP BY k.ref
    HAVING count(DISTINCT w.id) = 1
), agents AS (
    SELECT r.name, r.workstream, r.workstream AS chantier,
           r.team, r.projects, r.harness, r.host, r.provider, r.credential_mode,
           r.status, r.status_text, r.mode, r.stop_reason, r.responsible,
           -- #2200 : la pause opérateur manquait à cette projection, qui
           -- présentait donc l'agent « idle, reason null ».
           r.operator_paused, r.operator_pause_reason, r.operator_pause_by,
           r.operator_pause_for,
           extract(epoch from r.operator_pause_at)::float8 AS operator_pause_ts,
           extract(epoch from r.operator_pause_until)::float8 AS operator_pause_until_ts,
           (r.lease_owner IS NOT NULL
            AND r.lease_expires_at > clock_timestamp()) AS lease_live,
           -- #11744 : preuve de vie de l'exécuteur sur l'hôte de l'agent
           extract(epoch from r.runner_seen_at)::float8 AS runner_seen_ts,
           r.runner_seen_host, r.runner_seen_owner,
           extract(epoch from p.created_at)::float8     AS turn_started_ts,
           extract(epoch from r.status_since)::float8   AS status_since_ts,
           extract(epoch from r.last_turn_at)::float8   AS last_turn_ts,
           extract(epoch from r.updated_at)::float8     AS updated_ts,
           extract(epoch from r.last_seen)::float8      AS last_seen_ts,
           coalesce(u.n, 0)::bigint AS unread,
           sw.id AS session_lot_id, sw.title AS session_lot_title,
           sw.state AS session_lot_state,
           ml.id AS mail_lot_id, ml.title AS mail_lot_title, ml.state AS mail_lot_state,
           a.id AS assigned_lot_id, a.title AS assigned_lot_title,
           a.state AS assigned_lot_state,
           coalesce(a.n, 0)::bigint AS open_lots,
           coalesce(s.usd_24h, 0)::float8 AS usd_24h,
           coalesce(s.turns_24h, 0)::bigint AS turns_24h,
           lu.body AS last_update_body, lu.ts AS last_update_ts,
           lu.work_item_id AS last_update_lot,
           -- L157 : durée estimée et début mesuré du lot en cours
           est.estimate_minutes AS lot_estimate_minutes,
           est.started_ts AS lot_started_ts,
           (SELECT extract(epoch from least(
                       (SELECT min(e.created_at) FROM work_item_events e
                         WHERE e.work_item_id = coalesce(ml.id, sw.id, a.id)
                           AND (e.actor IN (r.name, 'agent:' || r.name)
                                OR position(('assigné à ' || r.name) in e.note) = 1
                                OR position(('assigned to ' || r.name) in e.note) = 1)),
                       (SELECT min(m.created_at) FROM agent_mailbox m
                         WHERE m.sender = r.name
                           AND m.work_item_id = coalesce(ml.id, sw.id, a.id)::text)))::float8
           ) AS on_task_since_ts
      FROM agent_registry r
      LEFT JOIN spend_pending p ON p.agent = r.name
      LEFT JOIN unread u ON u.recipient = r.name
      LEFT JOIN spend s ON s.agent = r.name
      LEFT JOIN assigned a ON a.assignee = r.name
      -- le lot de la session : numéro ou étiquette, s'il est OUVERT
      LEFT JOIN LATERAL (
          SELECT w.id, w.title, w.state FROM work_items w
           WHERE w.id = __SESSION_REF__ AND w.state NOT IN __CLOSED__) sw ON true
      -- le dernier lot OUVERT cité par l'agent dans ses derniers messages
      -- (hors événements, index agent_mailbox_sender_idx de 0044)
      LEFT JOIN LATERAL (
          SELECT w.id, w.title, w.state
            FROM (SELECT m.id, m.work_item_id AS ref
                    FROM agent_mailbox m
                   WHERE m.sender = r.name AND m.kind <> 'event'
                   ORDER BY m.id DESC LIMIT __CITED_SCAN__) c
            JOIN work_items w ON w.id = __MAIL_REF__ AND w.state NOT IN __CLOSED__
           WHERE coalesce(btrim(c.ref), '') <> ''
           ORDER BY c.id DESC LIMIT 1) ml ON true
      -- L157 : estimation et début du lot en cours (même choix que _lot_of)
      LEFT JOIN LATERAL (
          SELECT w.estimate_minutes,
                 extract(epoch from w.started_at)::float8 AS started_ts
            FROM work_items w WHERE w.id = coalesce(ml.id, sw.id, a.id)) est ON true
      -- L96 : la dernière avancée de l'agent, lue dans le fil (son dernier
      -- message, index agent_mailbox_sender_idx de 0044)
      LEFT JOIN LATERAL (
          SELECT left(m.body, 400) AS body, m.work_item_id,
                 extract(epoch from m.created_at)::float8 AS ts
            FROM agent_mailbox m
           WHERE m.sender = r.name AND m.kind <> 'event'
           ORDER BY m.id DESC LIMIT 1) lu ON true
), lots AS (
    SELECT w.id, w.title, w.state, w.app, w.workstream, w.assignee,
           k.team AS package_team,
           extract(epoch from w.updated_at)::float8 AS updated_ts,
           count(*) OVER ()::bigint AS total
      FROM work_items w
      LEFT JOIN work_packages k ON k.id = w.package_id
     WHERE w.state NOT IN __CLOSED__ AND __NOT_FOLLOW_UP_W__
     ORDER BY w.updated_at DESC, w.id DESC
     LIMIT %s
), dead AS (
    -- courrier en souffrance : destinataire inconnu du registre ou arrêté
    __DEAD__
)
SELECT (SELECT coalesce(json_agg(agents ORDER BY agents.name), '[]'::json) FROM agents)
           AS agents,
       (SELECT coalesce(json_agg(lots ORDER BY lots.updated_ts DESC, lots.id DESC),
                        '[]'::json) FROM lots) AS lots,
       (SELECT coalesce(json_agg(dead ORDER BY dead.recipient, dead.sender), '[]'::json)
          FROM dead) AS dead_letters,
       -- L124 : les demandes de décision en attente (ligne d'en-tête de la vue)
       (SELECT coalesce(json_agg(d ORDER BY d.id), '[]'::json) FROM (__DECISIONS__) d)
           AS decisions,
       -- L121 (0362): the watches ameesh manages
       (SELECT coalesce(json_agg(w ORDER BY w.agent), '[]'::json) FROM (
            SELECT agent, every_s, host,
                   extract(epoch from last_sent_at)::float8 AS last_sent_ts
              FROM agent_watches) w) AS watches
""".replace("__SESSION_REF__", _lot_ref("r.session_work_item")) \
  .replace("__MAIL_REF__", _lot_ref("c.ref")) \
  .replace("__CITED_SCAN__", str(CITED_SCAN)) \
  .replace("__CLOSED__", _CLOSED) \
  .replace("__NOT_FOLLOW_UP_W__", lifecycle.not_follow_up_sql("w")) \
  .replace("__NOT_FOLLOW_UP__", lifecycle.not_follow_up_sql()) \
  .replace("__DEAD__", DEAD_LETTERS_SQL.strip()) \
  .replace("__NOT_EXTERNAL__", NOT_EXTERNAL_SQL.format(t="m")) \
  .replace("__DECISIONS__", PENDING_BOARD_SQL)


class Projects(interface.Projects):

    def board(self, *, max_lots) -> dict:
        rows = self.db.query(_BOARD_SQL, (int(max_lots),))
        row = rows[0] if rows else {}
        return {"agents": list(row.get("agents") or []), "lots": list(row.get("lots") or []),
                "dead_letters": list(row.get("dead_letters") or []),
                "decisions": list(row.get("decisions") or []),
                "watches": list(row.get("watches") or [])}

# SPDX-License-Identifier: AGPL-3.0-only
"""L165b (#408) : sessions mises de côté par (agent, lot) et réveils sur lot
actionnable, sur Postgres (`agent_lot_sessions`, migration 0384)."""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

import datetime as _dt
import time

from .. import interface
from ..interface import HOLD_NOTE_WHITESPACE
from .work import has_reviewers, has_wake_at
from .work_dependencies import owed_by_assignee, start_defers, wake_defers

_CLOSED = f"('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"

_COLUMNS = """
    l.agent, l.work_item_id, l.session_id, l.harness, l.account, l.cwd, l.wakes,
    extract(epoch from l.parked_at)::float8        AS parked_ts,
    extract(epoch from l.last_wake_at)::float8     AS last_wake_ts,
    extract(epoch from l.wake_activity_at)::float8 AS wake_activity_ts,
    (l.wake_pending_at IS NOT NULL
     AND l.wake_pending_at >= l.last_wake_at)       AS wake_pending,
    coalesce(l.wake_retries, 0)::integer           AS wake_retries,
    l.wake_retry_reason,
    extract(epoch from l.created_at)::float8       AS created_ts
"""


#: #10453 : délai entre la création d'un porteur par le tic et la prise du bail
#: de composition par `paquet-auto` (le tic rend son bail de création avant de
#: lancer la composition) ; un porteur plus jeune est réputé en composition.
CARRIER_HANDOVER_S = 120


def _carrier(alias: str) -> str:
    """#10453 : SQL « ce lot est un porteur de paquet » — même marque que
    `packet_composition.is_carrier` (branche `integration/paquet*`, ou titre
    horaire pour un porteur sans branche)."""
    a = alias
    return ("(starts_with(coalesce(" + a + ".branch, ''), 'integration/paquet')"
            " OR starts_with(coalesce(" + a + ".title, ''), 'Paquet horaire h-'))")


def _fresh_carrier(alias: str) -> str:
    """#10453 : SQL « porteur que le tic vient de créer » : le tic rend son bail
    de création avant que `paquet-auto` prenne celui du porteur ; pendant ce
    relais le porteur est réputé en composition."""
    return ("(" + _carrier(alias) + " AND " + alias + ".created_at > clock_timestamp()"
            " - make_interval(secs => " + str(int(CARRIER_HANDOVER_S)) + "))")


def _composing(db, row: dict) -> bool:
    """#10453 : le composeur sans agent tient-il ce porteur en ce moment ?

    Le porteur horaire naît assigné au pilote ; tant que `paquet-auto` le
    compose (bail du porteur, ou bail de création du projet), il n'attend
    aucun geste du pilote : la règle 1 ne le réveille pas (43 tours « rien à
    faire » du 13/12, chacun posant un hold que la fusion devait lever). Les
    baux vivent dans le module `dev` : ils sont lus par
    `packet_composition.holder`, jamais nommés ici. Un porteur sans bail
    redevient actionnable (composition morte ou abandonnée : geste dû) ; une
    lecture impossible ne retient rien."""
    from ... import packet_composition   # tardif : pas de cycle
    project = str(row.get("project") or "")
    try:
        return bool(packet_composition.holder(db, project, carrier=int(row["id"]))
                    or packet_composition.holder(db, project))
    except Exception:  # noqa: BLE001 - le doute laisse le réveil au pilote
        return False


def _moment(ts) -> str:
    """Un instant lisible dans le journal, fuseau du poste : ISO avec offset."""
    return _dt.datetime.fromtimestamp(float(ts)).astimezone().isoformat(
        timespec="seconds")


def _holds_sql(agent: str, *, reviewers: bool) -> str:
    """Prédicat SQL : le lot est porté par `agent` (#6012).

    `agent` est une expression SQL (un paramètre `%s`, ou `l.agent` dans une
    jointure). Un lot est porté par un agent qui en est **assigné** ou qui en
    est **relecteur désigné** — la même lecture que `turn_lot` /
    `work_reviewers.designated`, jamais le nom. La session d'une relecture est
    ainsi mise de côté et reprise comme celle d'un lot assigné, au lieu d'être
    perdue à chaque bascule puis rouverte au réveil suivant.

    Schéma d'avant la migration 0456 (`reviewers` absente) : l'ancien champ
    `reviewer` seul fait foi, comme les autres lecteurs.

    Les comparaisons sont `coalesce(…, false)` : un lot rendu à la file
    (`assignee` NULL) ou un ancien `reviewer` NULL ne doit pas rendre le
    prédicat NULL. Sans cela, `NOT (NULL OR false)` vaut NULL et la purge
    garderait la session d'un lot que plus personne ne porte (B de la
    relecture, 06/11).
    """
    if reviewers:
        return ("(coalesce(w.assignee = " + agent + ", false)"
                " OR coalesce(w.reviewers, '{}'::text[]) @> ARRAY["
                + agent + "]::text[])")
    return ("(coalesce(w.assignee = " + agent + ", false)"
            " OR coalesce(w.reviewer = " + agent + ", false))")


class LotSessions(interface.LotSessions):

    def switch(self, name, owner, epoch, *, to_lot, harness, account, cwd, current=None, max_tokens=None):
        """`to_lot=None` : mise de côté de la session active seulement (#2055).

        #6012 : un lot porté par l'agent comme **relecteur désigné** (pas
        seulement comme assigné) garde sa session, qui est reprise au réveil
        sur le même lot. Un siège retiré (relecteur exclu après correction,
        §2) ne la reprend pas : le prédicat se relit à la bascule, et le lot
        n'est plus porté. #6403 : max_tokens applique le seuil existant au
        cumul input+output de la session AVANT de la rendre active.
        """
        reviewers = has_reviewers(self.db)
        with self.db.transaction() as tx:
            reg = tx.query(
                "SELECT session_work_item,"
                "       (session_id = %s AND session_origin = session_id) AS origine,"
                "       session_account, session_harness, session_cwd,"
                "       (lease_owner = %s AND lease_epoch = %s"
                "        AND lease_expires_at > clock_timestamp()) AS ours"
                "  FROM agent_registry WHERE name = %s FOR UPDATE",
                (current, owner, int(epoch), name))
            if not reg or not reg[0]["ours"]:
                return None
            r = reg[0]
            # l'origine notée à l'ouverture de la session (inconnue si le
            # registre ne la décrit pas : elle ne sera pas reprise)
            if r.get("origine"):
                origine = (r.get("session_harness"), r.get("session_account"),
                           r.get("session_cwd"))
            else:
                origine = (None, None, None)
            # `to_lot=None` (ou vide) : aucune session active au sortir, la
            # session courante est seulement mise de côté pour son lot.
            cible = str(to_lot).strip() if to_lot is not None else ""
            parked = None
            courant = str(r.get("session_work_item") or "").strip()
            if current and courant.isdigit() and courant != cible:
                # la session active est gardée pour son lot s'il est encore
                # ouvert et porté par l'agent (sinon la purge l'effacerait) :
                # assigné, ou relecteur désigné (#6012).
                rows = tx.query(
                    "INSERT INTO agent_lot_sessions AS l"
                    "       (agent, work_item_id, session_id, harness, account, cwd, parked_at)"
                    " SELECT %s, w.id, %s, %s, %s, %s, clock_timestamp()"
                    "   FROM work_items w"
                    "  WHERE w.id = %s AND " + _holds_sql("%s", reviewers=reviewers)
                    + "    AND w.state NOT IN " + _CLOSED +
                    " ON CONFLICT (agent, work_item_id) DO UPDATE"
                    "    SET session_id = excluded.session_id, harness = excluded.harness,"
                    "        account = excluded.account, cwd = excluded.cwd,"
                    "        parked_at = excluded.parked_at"
                    " RETURNING l.session_id",
                    (name, current, *origine, int(courant), name, name))
                parked = rows[0]["session_id"] if rows else None
            resumed = discarded = raison = None
            if cible.isdigit():
                rows = tx.query(
                    "SELECT l.session_id, l.harness, l.account, l.cwd,"
                    "       (SELECT coalesce(sum(t.input_tokens + t.output_tokens), 0)"
                    "          FROM turn_costs t WHERE t.agent = l.agent"
                    "           AND t.session = l.session_id) AS tokens,"
                    "       (w.state NOT IN " + _CLOSED + " AND "
                    + _holds_sql("l.agent", reviewers=reviewers) + ") AS ouvert"
                    "  FROM agent_lot_sessions l JOIN work_items w ON w.id = l.work_item_id"
                    " WHERE l.agent = %s AND l.work_item_id = %s FOR UPDATE OF l",
                    (name, int(cible)))
                row = rows[0] if rows else None
                if row and row.get("session_id"):
                    if not row.get("ouvert"):
                        discarded, raison = row["session_id"], "lot"
                    elif max_tokens is not None and row["tokens"] >= max_tokens:
                        discarded, raison = row["session_id"], "size"
                    elif row.get("harness") is not None and row.get("cwd") is not None \
                            and (row.get("harness"), row.get("account"), row.get("cwd")) \
                            == (harness, account, cwd):
                        resumed = row["session_id"]
                    else:
                        discarded, raison = row["session_id"], "origin"
                    tx.execute(
                        "UPDATE agent_lot_sessions SET session_id = NULL, parked_at = NULL"
                        " WHERE agent = %s AND work_item_id = %s", (name, int(cible)))
            tx.execute(
                "UPDATE agent_registry SET session_id = %s, session_account = %s,"
                "       session_harness = %s, session_cwd = %s, session_origin = %s,"
                "       session_work_item = %s, session_reset_at = clock_timestamp(),"
                "       updated_at = now()"
                " WHERE name = %s",
                (resumed, account if resumed else None, harness if resumed else None,
                 cwd if resumed else None, resumed, cible or None, name))
            return {"resumed": resumed, "parked": parked, "discarded": discarded,
                    "discard_reason": raison}

    def park_role(self, name, owner, epoch, *, current):
        with self.db.transaction() as tx:
            reg = tx.query(
                "SELECT session_id, session_work_item, role_session_id,"
                "       (session_id = %s AND session_origin = session_id) AS origine,"
                "       session_account, session_harness, session_cwd,"
                "       (lease_owner = %s AND lease_epoch = %s"
                "        AND lease_expires_at > clock_timestamp()) AS ours"
                "  FROM agent_registry WHERE name = %s FOR UPDATE",
                (current, owner, int(epoch), name))
            if not reg or not reg[0]["ours"]:
                return None
            r = reg[0]
            parked = replaced = None
            # seule une session SANS lot noté est une session de rôle (#794)
            if current and r.get("session_id") == current \
                    and not str(r.get("session_work_item") or "").strip():
                if r.get("origine"):
                    origine = (r.get("session_harness"), r.get("session_account"),
                               r.get("session_cwd"))
                else:
                    origine = (None, None, None)
                if r.get("role_session_id") and r["role_session_id"] != current:
                    replaced = r["role_session_id"]
                tx.execute(
                    "UPDATE agent_registry SET role_session_id = %s,"
                    "       role_session_harness = %s, role_session_account = %s,"
                    "       role_session_cwd = %s, role_session_parked_at = clock_timestamp()"
                    " WHERE name = %s",
                    (current, *origine, name))
                parked = current
            tx.execute(
                "UPDATE agent_registry SET session_id = NULL, session_work_item = NULL,"
                "       election_brief = NULL, session_reset_at = clock_timestamp(),"
                "       updated_at = now()"
                " WHERE name = %s", (name,))
            return {"parked": parked, "replaced": replaced}

    def resume_role(self, name, owner, epoch, *, harness, account, cwd, max_tokens=None):
        with self.db.transaction() as tx:
            reg = tx.query(
                "SELECT session_id, role_session_id, role_session_harness,"
                "       role_session_account, role_session_cwd,"
                "       (SELECT coalesce(sum(t.input_tokens + t.output_tokens), 0)"
                "          FROM turn_costs t WHERE t.agent = r.name"
                "           AND t.session = r.role_session_id) AS tokens,"
                "       (lease_owner = %s AND lease_epoch = %s"
                "        AND lease_expires_at > clock_timestamp()) AS ours"
                "  FROM agent_registry r WHERE name = %s FOR UPDATE",
                (owner, int(epoch), name))
            if not reg or not reg[0]["ours"]:
                return None
            r = reg[0]
            role = r.get("role_session_id")
            out = {"resumed": None, "discarded": None, "discard_reason": None}
            if not role or r.get("session_id"):
                # rien de côté, ou une session est déjà active : elle n'est
                # jamais remplacée ici
                return out
            if max_tokens is not None and r["tokens"] >= max_tokens:
                out.update(discarded=role, discard_reason="size")
            elif r.get("role_session_harness") is not None \
                    and r.get("role_session_cwd") is not None \
                    and (r.get("role_session_harness"), r.get("role_session_account"),
                         r.get("role_session_cwd")) == (harness, account, cwd):
                out["resumed"] = role
            else:
                out.update(discarded=role, discard_reason="origin")
            tx.execute(
                "UPDATE agent_registry SET role_session_id = NULL,"
                "       role_session_harness = NULL, role_session_account = NULL,"
                "       role_session_cwd = NULL, role_session_parked_at = NULL"
                " WHERE name = %s", (name,))
            if out["resumed"]:
                tx.execute(
                    "UPDATE agent_registry SET session_id = %s, session_account = %s,"
                    "       session_harness = %s, session_cwd = %s, session_origin = %s,"
                    "       session_work_item = NULL, session_reset_at = clock_timestamp(),"
                    "       updated_at = now()"
                    " WHERE name = %s",
                    (role, account, harness, cwd, role, name))
            return out

    def listing(self, name=None):
        sql = "SELECT " + _COLUMNS + " FROM agent_lot_sessions l"
        params: tuple = ()
        if name is not None:
            sql += " WHERE l.agent = %s"
            params = (name,)
        return self.db.query(sql + " ORDER BY l.agent, l.work_item_id", params)

    def actionable(self, name, *, today=None):
        from ...planned_waits import HOLD_NOTE_PATTERNS   # tardif : pas de cycle
        today = today or _dt.date.today().isoformat()
        lift = HOLD_NOTE_PATTERNS[1]
        rows = self.db.query(
            f"""
            SELECT w.id, w.title, w.state, w.priority, w.source AS roadmap_source,
                   {_carrier("w")} AS packet_carrier,
                   w.app AS project, extract(epoch from w.created_at)::float8 AS created_ts,
                   extract(epoch from greatest(w.updated_at, w.branch_head_at, ev.at, mb.at)
                           )::float8 AS activity_ts,
                   coalesce(l.wakes, 0)::bigint AS wakes,
                   extract(epoch from l.last_wake_at)::float8     AS last_wake_ts,
                   extract(epoch from l.wake_activity_at)::float8 AS wake_activity_ts,
                   (l.wake_pending_at IS NOT NULL
                    AND l.wake_pending_at >= l.last_wake_at) AS wake_pending,
                   coalesce(l.wake_retries, 0)::integer AS wake_retries,
                   l.wake_retry_reason
              FROM work_items w
              LEFT JOIN agent_lot_sessions l ON l.agent = w.assignee AND l.work_item_id = w.id
              LEFT JOIN LATERAL (
                  SELECT max(e.created_at) AS at FROM work_item_events e
                   WHERE e.work_item_id = w.id) ev ON true
              LEFT JOIN LATERAL (
                  SELECT max(b.created_at) AS at FROM agent_mailbox b
                   WHERE b.work_item_id = w.id::text) mb ON true
             WHERE w.assignee = %s
               AND (w.state IN ('{lifecycle.REQUESTED}', '{lifecycle.IN_PROGRESS}')
                    OR """ + owed_by_assignee("w") + """)
               AND NOT """ + start_defers("w", "%s::date") + """
               AND NOT """ + wake_defers("w") + """
               AND NOT """ + _fresh_carrier("w") + """
               AND NOT EXISTS (SELECT 1 FROM agent_mailbox b
                                WHERE b.delivered_at IS NULL AND b.kind = 'request'
                                  AND (b.payload -> 'decision') IS NOT NULL
                                  AND btrim(b.work_item_id) = w.id::text)
               AND NOT EXISTS (SELECT 1 FROM commitments c
                                WHERE c.work_item_id = w.id AND c.kind = 'decision'
                                  AND c.status IN ('proposed', 'open'))
               AND NOT EXISTS (SELECT 1 FROM work_item_dependencies d
                                 JOIN work_items b ON b.id = d.blocker_id
                                WHERE d.work_item_id = w.id AND b.state NOT IN """ + _CLOSED + """)
               AND NOT EXISTS (
                   SELECT 1 FROM (
                       SELECT e.id, e.created_at, e.state FROM work_item_events e
                        WHERE e.work_item_id = w.id
                          AND starts_with(lower(btrim(e.note)), %s)
                          AND (starts_with(e.actor, 'human:')
                               OR EXISTS (SELECT 1 FROM agent_registry r
                                           WHERE r.name = e.actor
                                              OR 'agent:' || r.name = e.actor))
                        ORDER BY e.created_at DESC, e.id DESC LIMIT 1) h
                    WHERE NOT EXISTS (
                          SELECT 1 FROM work_item_events e
                           WHERE e.work_item_id = w.id
                             AND (e.created_at, e.id) > (h.created_at, h.id)
                             AND (e.state IS DISTINCT FROM h.state
                                  OR (coalesce(btrim(e.note), '') <> ''
                                      AND NOT starts_with(lower(btrim(e.note)), %s)
                                      AND (e.actor IN (w.assignee, 'agent:' || w.assignee)
                                           OR starts_with(e.actor, 'human:')))
                                  OR btrim(e.note, %s) ~* %s)))
             ORDER BY w.priority ASC NULLS LAST, w.created_at ASC, w.id ASC
            """,
            (name, today, self.HOLD_PREFIX, self.WAKE_PREFIX,
             HOLD_NOTE_WHITESPACE, lift))
        # #4901 : la note du pilote peut lever le hold SQL ci-dessus tout en
        # déclarant la feuille de route épuisée. Le lot reste ouvert, mais ne
        # doit plus réveiller le pilote par la règle 1. Même lecture que le
        # sommeil : dernière note du projet, dans l'ordre du journal.
        # #8198 : cette lecture passe par le même helper que le sommeil
        # (`file_decoupage.roadmap_notes`, sentinelle sous `hold:`/`unhold:`
        # comprise), sinon le quatrième lecteur de la sentinelle diverge des
        # trois autres (revue B : casse et blancs du parseur).
        # #10453 : un porteur que `paquet-auto` compose reste au composeur.
        rows = [row for row in rows
                if not (row.pop("packet_carrier", False) and _composing(self.db, row))]
        from ... import file_decoupage
        projects = {}
        for row in rows:
            source = row.pop("roadmap_source", None) or ""
            if source.startswith(file_decoupage.SOURCE_PREFIX):
                projects[row["id"]] = source[len(file_decoupage.SOURCE_PREFIX):]
        if not projects:
            return rows
        notes = {item_id: file_decoupage.roadmap_notes(self.db, item_id)
                 for item_id in projects}
        return [row for row in rows if row["id"] not in projects or
                not file_decoupage.exhausted(notes[row["id"]], projects[row["id"]])]

    def note_wake(self, name, lot, activity_ts):
        # #8458 : la dette porte le même instant que `last_wake_at` ; une
        # écriture d'une version antérieure (déploiement par vagues) avance
        # `last_wake_at` sans connaître ces colonnes et rend la dette caduque
        # (voir `pending_lot_wakes`), au lieu de faire rejouer un réveil que
        # ce tour-là a déjà lancé (B mty-amh-impl-11, N-1 sur ligne existante).
        rows = self.db.query(
            "INSERT INTO agent_lot_sessions AS l"
            "       (agent, work_item_id, wakes, last_wake_at, wake_activity_at,"
            "        wake_pending_at, wake_retries, wake_retry_reason)"
            " SELECT %s, %s, 1, t, to_timestamp(%s::float8), t, 0, NULL"
            "   FROM (SELECT clock_timestamp() AS t) AS s"
            " ON CONFLICT (agent, work_item_id) DO UPDATE"
            "    SET wakes = CASE WHEN l.wake_activity_at IS NULL"
            "                       OR excluded.wake_activity_at"
            "                          > l.wake_activity_at + interval '1 millisecond'"
            "                     THEN 1 ELSE l.wakes + 1 END,"
            "        last_wake_at = excluded.last_wake_at,"
            "        wake_activity_at = greatest(l.wake_activity_at, excluded.wake_activity_at),"
            "        wake_pending_at = excluded.wake_pending_at,"
            "        wake_retries = 0,"
            "        wake_retry_reason = NULL"
            " RETURNING " + _COLUMNS,
            (name, int(lot), None if activity_ts is None else float(activity_ts)))
        return rows[0] if rows else {}

    def pending_lot_wakes(self, name):
        # #8458 : une dette n'est due que si son instant n'a pas été dépassé
        # par `last_wake_at` : un écrivain N-1 qui recompte le réveil sans les
        # colonnes neuves l'a prise en charge, et la dette devient caduque.
        return self.db.query(
            "SELECT l.work_item_id AS id, l.wake_retries, l.wake_retry_reason"
            "  FROM agent_lot_sessions l"
            " WHERE l.agent = %s"
            "   AND l.wake_pending_at IS NOT NULL"
            "   AND l.wake_pending_at >= l.last_wake_at"
            " ORDER BY l.work_item_id ASC", (name,))

    def bump_lot_wake_replay(self, name, lot):
        rows = self.db.query(
            "UPDATE agent_lot_sessions"
            "   SET wake_retries = wake_retries + 1"
            " WHERE agent = %s AND work_item_id = %s"
            "   AND wake_pending_at IS NOT NULL"
            "   AND wake_pending_at >= last_wake_at"
            " RETURNING wake_retries", (name, int(lot)))
        return int(rows[0]["wake_retries"]) if rows else None

    def settle_lot_wake(self, name, lot, *, launched, reason=None, max_retries=5):
        if launched:
            rows = self.db.query(
                "UPDATE agent_lot_sessions"
                "   SET wake_pending_at = NULL, wake_retries = 0,"
                "       wake_retry_reason = NULL"
                " WHERE agent = %s AND work_item_id = %s"
                "   AND wake_pending_at IS NOT NULL"
                " RETURNING (wake_pending_at IS NOT NULL) AS wake_pending,"
                "           wake_retries, wake_retry_reason",
                (name, int(lot)))
        else:
            lim = int(max_retries)
            rows = self.db.query(
                "UPDATE agent_lot_sessions"
                "   SET wake_pending_at = CASE WHEN wake_retries >= %s"
                "                             THEN NULL ELSE wake_pending_at END,"
                "       wake_retries = CASE WHEN wake_retries >= %s"
                "                           THEN 0 ELSE wake_retries END,"
                "       wake_retry_reason = CASE WHEN wake_retries >= %s"
                "                               THEN NULL ELSE %s END"
                " WHERE agent = %s AND work_item_id = %s"
                "   AND wake_pending_at IS NOT NULL"
                "   AND wake_pending_at >= last_wake_at"
                " RETURNING (wake_pending_at IS NOT NULL) AS wake_pending,"
                "           wake_retries, wake_retry_reason",
                (lim, lim, lim, reason, name, int(lot)))
        row = rows[0] if rows else {}
        return {"found": bool(rows),
                "pending": bool(row.get("wake_pending", False)),
                "retries": int(row.get("wake_retries") or 0),
                "reason": row.get("wake_retry_reason")}

    def forget_lot_wake(self, name, lot):
        rows = self.db.query(
            "UPDATE agent_lot_sessions"
            "   SET wake_pending_at = NULL, wake_retries = 0, wake_retry_reason = NULL"
            " WHERE agent = %s AND work_item_id = %s"
            "   AND wake_pending_at IS NOT NULL"
            " RETURNING work_item_id", (name, int(lot)))
        return bool(rows)

    def due_wakes(self, name, now, claim_ttl_s=120.0):
        if not has_wake_at(self.db):
            return []
        return self.db.query(
            """
            SELECT w.id, w.title, w.state, w.priority,
                   extract(epoch from w.wake_at)::float8 AS wake_ts
              FROM work_items w
             WHERE w.assignee = %s
               AND w.state NOT IN """ + _CLOSED + """
               AND w.wake_at IS NOT NULL
               AND w.wake_at <= to_timestamp(%s)
               AND (w.wake_claim_at IS NULL
                    OR w.wake_claim_at < clock_timestamp() - make_interval(secs => %s))
             ORDER BY w.wake_at ASC, w.priority ASC NULLS LAST, w.id ASC
            """,
            (name, float(now), float(claim_ttl_s)))

    def claim_wake(self, name, lot, now, claim_ttl_s=120.0):
        """#2466 : bail de livraison du réveil ; l'échéance reste armée.

        #2614 : le claim n'écrit plus rien au journal — un claim non consommé
        (drainage, report) ne laisse pas de ligne `wake:` ; c'est
        `consume_wake` qui l'écrit. `claim_ttl_s=0` renouvelle le bail du
        détenteur (battement du tour, `Worker._renew_wake_claim`)."""
        if not has_wake_at(self.db):
            return None
        rows = self.db.query(
            "UPDATE work_items SET wake_claim_at = clock_timestamp()"
            " WHERE id = %s AND assignee = %s"
            "   AND state NOT IN " + _CLOSED +
            "   AND wake_at IS NOT NULL AND wake_at <= to_timestamp(%s)"
            "   AND (wake_claim_at IS NULL"
            "        OR wake_claim_at < clock_timestamp() - make_interval(secs => %s))"
            " RETURNING id, state, title,"
            "           extract(epoch from wake_at)::float8 AS wake_ts",
            (int(lot), name, float(now), float(claim_ttl_s)))
        if not rows:
            return None
        row = rows[0]
        return {"id": row["id"], "state": row["state"], "title": row["title"],
                "wake_ts": float(row["wake_ts"])}

    def consume_wake(self, name, lot, wake_ts, served_at=None):
        """#2466 : le harnais du tour est lancé — l'échéance réclamée est
        consommée ; une échéance reposée entre-temps est conservée.

        #2614 : la ligne `wake: scheduled wake delivered` est écrite ici, dans
        la même transaction, une seule fois par réveil réellement délivré.
        #8235 (B #46338) : `served_at` est l'instant mural où la ligne a été
        écrite dans le pty (remis par `Veille.delivered`, après l'écriture) ;
        la ligne de délivrance en est datée. Il n'est jamais déduit du bail
        `wake_claim_at`, antérieur à la remise et renouvelé entre-temps. Sans
        `served_at` (exécuteur, appel direct), la date reste celle de la
        consommation."""
        if not has_wake_at(self.db):
            return False
        with self.db.transaction() as tx:
            rows = tx.query(
                "UPDATE work_items SET wake_at = NULL, wake_claim_at = NULL,"
                "       updated_at = now()"
                " WHERE id = %s AND assignee = %s"
                "   AND abs(extract(epoch from wake_at) - %s::float8) < 0.001"
                "   AND wake_claim_at IS NOT NULL"
                " RETURNING id, CASE WHEN state = 'delivered' THEN"
                " coalesce(to_jsonb(work_items)->>'legacy_state', state)"
                " ELSE state END AS state", (int(lot), name, float(wake_ts)))
            if not rows:
                return False
            note = ("wake: scheduled wake delivered at %s (due %s)"
                    % (_moment(time.time()), _moment(wake_ts)))
            if served_at is None:
                tx.execute(
                    "INSERT INTO work_item_events"
                    " (work_item_id, state, note, actor)"
                    " VALUES (%s, %s, %s, %s)",
                    (int(lot), rows[0]["state"], note, "ameesh"))
            else:
                tx.execute(
                    "INSERT INTO work_item_events"
                    " (work_item_id, state, note, actor, created_at)"
                    " VALUES (%s, %s, %s, %s, to_timestamp(%s))",
                    (int(lot), rows[0]["state"], note, "ameesh",
                     float(served_at)))
            return True

    def purge(self, name=None):
        """Supprime les lignes des lots fusionnés, livrés ou fermés, ou qui ne
        sont plus portés par leur agent (ni assigné ni relecteur désigné,
        #6012) ; rend les lignes supprimées.

        Ne touche JAMAIS à `agent_registry` (#794, revue Claude B1 du
        2026-10-14) : ce balayage n'a pas le bail de l'agent et peut tomber en
        plein tour. La session ACTIVE d'un lot fini est fermée par l'agent qui
        la détient, à son tour suivant, sous son bail
        (`AgentWorker._close_finished_lot_session`) ; un lot seulement
        réassigné (relecture, pilotage, audit) ne ferme jamais la session de
        celui qui travaille dessus. Un siège de relecture retiré (#6012) ne
        porte plus le lot : la session mise de côté est purgée.
        """
        reviewers = has_reviewers(self.db)
        sql = ("DELETE FROM agent_lot_sessions l USING work_items w"
               " WHERE w.id = l.work_item_id"
               "   AND (w.state IN " + _CLOSED + " OR NOT "
               + _holds_sql("l.agent", reviewers=reviewers) + ")")
        params: tuple = ()
        if name is not None:
            sql += " AND l.agent = %s"
            params = (name,)
        with self.db.transaction() as tx:
            return tx.query(sql + " RETURNING " + _COLUMNS, params)

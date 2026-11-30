# SPDX-License-Identifier: AGPL-3.0-only
"""Contrôles après le COMMIT d'une restauration de la base centrale (#9604).

Une restauration remet les données d'un dump dans la base vive : les lignes
reviennent, mais l'état *vivant* autour d'elles ne revient pas tout seul. R3
(#9565) l'a montré en quatre temps, vus seulement au fil des heures :

* des exécuteurs placés au canon sont restés sans runner ni bail ;
* le registre a remis à ``stopped`` des identités qui étaient vivantes avant,
  dont ``veille`` — toutes les veilles L121 ont échoué ;
* les jalons terminaux (et des verdicts) de la fenêtre du dump ont manqué, et
  le débit a compté des lots livrés comme « qa, aucun relecteur » ;
* des séquences pouvaient repartir sous des ids déjà utilisés après le dump.

``ameesh doctor --after-restore`` joue ces contrôles en **lecture seule** sur
la base restaurée (ou sur une copie), avant de rendre le trafic :

(a) chaque agent placé au canon (``placement_ref``) a un runner vivant, un
    bail non échu et le bail sur son hôte ;
(b) aucune identité vivante avant la restauration n'est ``stopped`` à cause
    d'elle — la comparaison se fait avec le registre d'avant, fourni par
    ``--before-schema`` (un schéma de la base restaurée) ou ``--before``
    (export JSON). Sans registre d'avant, toute ligne marquée par la
    restauration est un défaut : on ne peut pas prouver qu'elle était déjà
    arrêtée ;
(c) aucun lot ``delivered``/``merged`` au journal n'est sans jalon terminal
    postérieur à son dernier gel ; les verdicts manquants sans preuve de
    quorum (événement ``validated``) sont nommés ;
(d) chaque veille L121 a émis dans sa période, et l'identité ``veille``
    n'est pas arrêtée ;
(e) chaque séquence possédée est au-dessus du maximum restauré **et** du
    maximum de l'état d'avant (aucun id post-incident réutilisé) ; la borne
    déclarée (#9568) est lue quand elle est installée.

Une vérification non concluante (source d'avant illisible) n'est ni verte ni
rouge : elle sort en code 2 et se dit. Les défauts sortent en code 1.
"""
from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime, timezone
import json
import os
import re
import sys

from . import config as config_mod
from . import db as db_mod

SCHEMA = "ameesh-after-restore/1"

#: fenêtre par défaut des lots examinés en (c) : une restauration récente.
DEFAULT_WINDOW_S = 7 * 86400.0

#: marques qu'une restauration laisse sur une ligne qu'elle a arrêtée. Le
#: texte est libre ; on ne reconnaît que des mots assez explicites pour ne pas
#: confondre un arrêt manuel ordinaire avec un arrêt de restauration.
RESTORE_WORDS = ("restaur", "restore", "dump")

#: noms du système et des identités qui ne tournent pas sous un runner : leur
#: arrêt par une restauration se voit même sans registre d'avant.
SYSTEM_NAMES = frozenset(("veille", "ameesh", "bureau"))

#: tables dont les ids post-incident sont déclarés par la borne #9568.
BOUND_TABLES = {
    "agent_mailbox": "mail_ranges",
    "work_items": "lots",
    "ameesh_events": "event",
    "mesh_approvals": "decisions",
}

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_STAMP = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


class CheckError(ValueError):
    """Une lecture de contrôle qui ne peut pas conclure."""


def _quote(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise CheckError("invalid SQL identifier")
    return '"' + name + '"'


def _stamp(value, *, field: str = "timestamp") -> float | None:
    """ISO date/datetime -> epoch. Naïf = UTC, explicite seulement."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not _STAMP.match(text):
        raise argparse.ArgumentTypeError("%s: ISO date expected" % field)
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("%s: invalid ISO date (%s)" % (field, exc)) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _iso(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return (datetime.fromtimestamp(float(seconds), timezone.utc)
            .isoformat().replace("+00:00", "Z"))


def _age(value: float | None, now: float) -> str:
    if value is None:
        return "never"
    return "%ds" % max(0, int(now - float(value)))


def _masked(dsn: str) -> str:
    try:
        return config_mod.mask_dsn(dsn)
    except Exception:  # noqa: BLE001 - un diagnostic ne casse jamais le diagnostic
        return "?"


def _short(exc: Exception, limit: int = 200) -> str:
    return " ".join(str(exc).split())[:limit]


class Check:
    """Un contrôle : vert, avertissement, défaut ou non concluant."""

    def __init__(self, ident: str, title: str):
        self.id = ident
        self.title = title
        self.state = "ok"
        self.summary = ""
        self.details: list[str] = []

    def fail(self, summary: str, *details: str) -> "Check":
        self.state = "fail"
        self.summary = summary
        self.details.extend(details)
        return self

    def warn(self, summary: str, *details: str) -> "Check":
        if self.state == "ok":
            self.state = "warn"
            self.summary = summary
        self.details.extend(details)
        return self

    def unreadable(self, summary: str, *details: str) -> "Check":
        self.state = "unreadable"
        self.summary = summary
        self.details.extend(details)
        return self

    def ok(self, summary: str, *details: str) -> "Check":
        self.summary = summary
        self.details.extend(details)
        return self

    def to_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "state": self.state,
                "summary": self.summary, "details": list(self.details)}


# --------------------------------------------------------------------------
# lectures
# --------------------------------------------------------------------------

_AGENTS_SQL = """
    SELECT name, host, status, coalesce(mode, 'execute') AS mode,
           placement_ref, placement_ok, retired_at IS NOT NULL AS retired,
           lease_owner,
           extract(epoch FROM lease_expires_at)::float8 AS lease_ts,
           extract(epoch FROM runner_seen_at)::float8 AS seen_ts,
           runner_seen_host, stop_reason, status_text, responsible, created_by
      FROM agent_registry
"""

_BEFORE_AGENTS_SQL = """
    SELECT name, status, coalesce(mode, 'execute') AS mode, host,
           stop_reason, status_text
      FROM {schema}.agent_registry
"""

_OWNERS_SQL = """
    SELECT name
      FROM key_holders
     WHERE key_role = 'owner' AND key_revoked_at IS NULL
"""

_LOTS_SQL = """
    WITH last_event AS (
      SELECT DISTINCT ON (work_item_id) work_item_id, state,
             extract(epoch FROM created_at)::float8 AS event_ts
        FROM work_item_events
       ORDER BY work_item_id, id DESC
    )
    SELECT w.id, w.title, w.state AS column_state, e.state AS journal_state,
           w.branch, w.source,
           extract(epoch FROM w.updated_at)::float8 AS updated_ts,
           e.event_ts
      FROM work_items w
      LEFT JOIN last_event e ON e.work_item_id = w.id
     WHERE w.state IN ('merged', 'delivered')
        OR e.state IN ('merged', 'delivered')
"""

_MILESTONES_SQL = """
    SELECT work_item_id, kind,
           extract(epoch FROM at)::float8 AS at_ts, actor, verdict, note
      FROM work_item_milestones
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
     ORDER BY work_item_id, at, id
"""

_EVENTS_SQL = """
    SELECT work_item_id, state,
           extract(epoch FROM created_at)::float8 AS created_ts, actor, note
      FROM work_item_events
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
     ORDER BY work_item_id, id
"""

_WATCHES_SQL = """
    SELECT agent, every_s, host,
           extract(epoch FROM enabled_at)::float8 AS enabled_ts,
           extract(epoch FROM last_fired_at)::float8 AS fired_ts,
           extract(epoch FROM last_sent_at)::float8 AS sent_ts
      FROM agent_watches
"""

_SEQUENCES_SQL = """
    SELECT s.relname AS sequence_name, t.relname AS table_name,
           a.attname AS column_name, seq.last_value,
           format_type(a.atttypid, a.atttypmod) AS column_type
      FROM pg_class s
      JOIN pg_namespace n ON n.oid = s.relnamespace
      JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i')
      JOIN pg_class t ON t.oid = d.refobjid
      JOIN pg_namespace tn ON tn.oid = t.relnamespace
      JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
      LEFT JOIN pg_sequences seq
             ON seq.schemaname = n.nspname AND seq.sequencename = s.relname
     WHERE s.relkind = 'S' AND tn.nspname = %s
     ORDER BY t.relname, a.attname
"""


def _rows(db, sql: str, params=()) -> list[dict]:
    return [dict(row) for row in db.query(sql, params) or ()]


def _now(db) -> float:
    rows = _rows(db, "SELECT extract(epoch FROM now())::float8 AS now_ts")
    if not rows:
        raise CheckError("database clock unreadable")
    return float(rows[0]["now_ts"])


def _agents(db) -> list[dict]:
    rows = _rows(db, _AGENTS_SQL)
    for row in rows:
        row["mode"] = row.get("mode") or "execute"
        row["retired"] = bool(row.get("retired"))
        for key in ("lease_ts", "seen_ts"):
            row[key] = float(row[key]) if row.get(key) is not None else None
    return rows


def _before_table_exists(db, schema: str) -> bool:
    rows = _rows(db, """
        SELECT 1 AS ok
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = %s AND c.relname = 'agent_registry' AND c.relkind = 'r'
    """, (schema,))
    return bool(rows)


def _read_before_schema(db, schema: str) -> list[dict]:
    schema = str(schema or "")
    if not _IDENT.match(schema):
        raise CheckError("invalid before-schema name")
    if not _before_table_exists(db, schema):
        raise CheckError("schema %s has no agent_registry table" % schema)
    rows = _rows(db, _BEFORE_AGENTS_SQL.format(schema=_quote(schema)))
    for row in rows:
        row["mode"] = row.get("mode") or "execute"
    return rows


def _read_before_file(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as stream:
        text = stream.read()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict):
        data = data.get("rows") or data.get("agent_registry") or []
    if not isinstance(data, list):
        raise CheckError("before export must be a JSON list of registry rows")
    rows = []
    for raw in data:
        if not isinstance(raw, dict) or not raw.get("name"):
            raise CheckError("before export row without a name")
        row = {"name": str(raw["name"]), "status": str(raw.get("status") or ""),
               "mode": str(raw.get("mode") or "execute"),
               "host": raw.get("host"), "stop_reason": raw.get("stop_reason"),
               "status_text": raw.get("status_text")}
        rows.append(row)
    return rows


def _before(db, *, schema: str | None, path: str | None) -> tuple[list[dict] | None, str, str]:
    """Registre d'avant : (lignes, source, erreur). L'erreur n'est jamais levée."""
    if path:
        try:
            return _read_before_file(path), path, ""
        except (OSError, ValueError, CheckError) as exc:
            return None, path, _short(exc)
    if schema:
        try:
            return _read_before_schema(db, schema), "schema " + schema, ""
        except (db_mod.DbError, ValueError, CheckError) as exc:
            return None, "schema " + schema, _short(exc)
    return None, "", ""


def _lots(db) -> list[dict]:
    rows = _rows(db, _LOTS_SQL)
    for row in rows:
        for key in ("updated_ts", "event_ts"):
            row[key] = float(row[key]) if row.get(key) is not None else None
    return rows


def _milestones(db, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    packed = ",".join(str(int(value)) for value in ids)
    rows = _rows(db, _MILESTONES_SQL, (packed,))
    for row in rows:
        row["at_ts"] = float(row["at_ts"]) if row.get("at_ts") is not None else None
    return rows


def _events(db, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    packed = ",".join(str(int(value)) for value in ids)
    rows = _rows(db, _EVENTS_SQL, (packed,))
    for row in rows:
        row["created_ts"] = (float(row["created_ts"])
                             if row.get("created_ts") is not None else None)
    return rows


def _watches(db) -> list[dict]:
    rows = _rows(db, _WATCHES_SQL)
    for row in rows:
        for key in ("enabled_ts", "fired_ts", "sent_ts"):
            row[key] = float(row[key]) if row.get(key) is not None else None
    return rows


def _table_names(db, schema: str) -> set[str]:
    rows = _rows(db, """
        SELECT c.relname AS table_name
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = %s AND c.relkind = 'r'
    """, (schema,))
    return {str(row["table_name"]) for row in rows}


def _sequences(db, schema: str, before_schema: str | None) -> list[dict]:
    rows = _rows(db, _SEQUENCES_SQL, (schema,))
    if not rows:
        return []
    before_tables = set()
    if before_schema and _IDENT.match(before_schema):
        try:
            before_tables = _table_names(db, before_schema)
        except db_mod.DbError:
            before_tables = set()
    # Un seul aller-retour : les maxima publics, et les maxima d'avant pour
    # les seules tables présentes dans le schéma d'avant. Les identifiants
    # viennent du catalogue et sont revalidés ; aucune valeur d'appel.
    parts = []
    for row in rows:
        table, column = str(row["table_name"]), str(row["column_name"])
        key = _sql_literal(table + "#" + column)
        before = "NULL::bigint"
        if before_schema and table in before_tables:
            before = "(SELECT max(%s) FROM %s.%s)::bigint" % (
                _quote(column), _quote(before_schema), _quote(table))
        parts.append("SELECT %s AS binding, "
                     "(SELECT max(%s) FROM %s.%s)::bigint AS public_max, %s AS before_max"
                     % (key, _quote(column), _quote(schema), _quote(table), before))
    maxima = {}
    for chunk in (parts[i:i + 40] for i in range(0, len(parts), 40)):
        for row in _rows(db, " UNION ALL ".join(chunk)):
            maxima[str(row["binding"])] = row
    for row in rows:
        key = "%s#%s" % (row["table_name"], row["column_name"])
        values = maxima.get(key) or {}
        row["public_max"] = int(values.get("public_max") or 0)
        row["before_max"] = int(values.get("before_max") or 0)
        row["last_value"] = int(row["last_value"]) if row.get("last_value") is not None else None
    return rows


def _sql_literal(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _bounds(cfg, now: float) -> tuple[tuple, str, str]:
    """Bornes post-incident déclarées (#9568) : (intervalles, état, raison).

    L'état vaut ``installed``, ``absent`` (module ou bloc absent) ou
    ``unreadable``. Un module absent est un défaut de la porte (e) seulement
    lorsqu'il y a des ids post-incident à isoler.
    """
    try:
        from . import incident_references
    except ImportError:
        return (), "absent", "post-incident reference bound (#9568) is not installed"
    try:
        intervals = tuple(incident_references.load(cfg, now=now) or ())
    except Exception as exc:  # noqa: BLE001 - une borne illisible se dit
        return (), "unreadable", _short(exc)
    if not intervals:
        return (), "absent", "no declared post-incident bound (#9568)"
    return intervals, "installed", ""


# --------------------------------------------------------------------------
# contrôles
# --------------------------------------------------------------------------

def _restore_marked(row: dict) -> bool:
    text = " ".join(str(row.get(key) or "") for key in ("status_text", "stop_reason"))
    return any(word in text.lower() for word in RESTORE_WORDS)


def _system_or_human(row: dict, owners: set[str]) -> bool:
    name = str(row.get("name") or "")
    return (str(row.get("mode") or "") == "externe"
            or name in SYSTEM_NAMES or name in owners
            or str(row.get("responsible") or "").startswith("human:")
            or str(row.get("created_by") or "").startswith("human:"))


def _identity(row: dict) -> str:
    return "%s (host %s, status %s)" % (row.get("name") or "?",
                                        row.get("host") or "?",
                                        row.get("status") or "?")


def check_runners(agents: list[dict], before: dict[str, dict] | None,
                  now: float, liveness_s: float) -> Check:
    """(a) un runner vivant et un bail sur l'hôte pour chaque agent placé."""
    check = Check("a", "placed agents have a live runner and lease")
    examined = []
    for row in agents:
        if row.get("retired") or not row.get("placement_ref"):
            continue
        if row.get("placement_ok") is False:
            continue
        if row.get("mode") == "externe":
            continue
        if before is not None:
            prior = before.get(str(row.get("name")))
            alive_before = bool(prior) and str(prior.get("status")) != "stopped"
            if not alive_before and not _restore_marked(row):
                continue
        elif str(row.get("status")) == "stopped" and not _restore_marked(row):
            continue
        examined.append(row)
    lines = []
    for row in examined:
        reasons = []
        owner = str(row.get("lease_owner") or "")
        if not owner:
            reasons.append("no lease")
        else:
            if "@" in owner and owner.rsplit("@", 1)[1] != str(row.get("host")):
                reasons.append("lease %s is held on another host" % owner)
            lease_ts = row.get("lease_ts")
            if lease_ts is None or lease_ts <= now:
                reasons.append("lease expired")
        seen_ts = row.get("seen_ts")
        if seen_ts is None:
            reasons.append("runner never seen")
        elif now - seen_ts > liveness_s:
            reasons.append("runner not seen for %s (limit %ds)"
                           % (_age(seen_ts, now), int(liveness_s)))
        if row.get("runner_seen_host") and row.get("runner_seen_host") != row.get("host"):
            reasons.append("runner seen on %s, registry host is %s"
                           % (row.get("runner_seen_host"), row.get("host")))
        if reasons:
            lines.append("%s: %s" % (_identity(row), "; ".join(reasons)))
    if lines:
        return check.fail("%d of %d placed agent(s) without a live runner/lease"
                          % (len(lines), len(examined)),
                          *lines[:30],
                          *(["... and %d more" % (len(lines) - 30)] if len(lines) > 30 else []))
    return check.ok("%d placed agent(s) have a live runner and lease" % len(examined))


def check_registry(agents: list[dict], before: list[dict] | None,
                   before_source: str, before_error: str, owners: set[str]) -> Check:
    """(b) une identité vivante avant la restauration n'est pas arrêtée par elle."""
    check = Check("b", "no live identity stopped by the restore")
    current = {str(row.get("name")): row for row in agents}
    marked = [row for row in agents
              if str(row.get("status")) == "stopped" and _restore_marked(row)
              and not row.get("retired")]
    def ordered(pairs):
        """Les identités système/humaines d'abord : ce sont les veilles et les
        humains qu'une restauration casse en silence, pas les agents d'un lot."""
        pairs = sorted(pairs, key=lambda pair: (pair[0], pair[1].lower(), pair[1]))
        return [text for _priority, text in pairs]

    def priority(row):
        return 0 if _system_or_human(row, owners) else 1

    if before is None:
        if before_source and before_error:
            lines = ordered([
                (priority(row), "%s: %s" % (
                    _identity(row),
                    "system/human identity" if _system_or_human(row, owners)
                    else "execute agent"))
                for row in marked])
            return check.unreadable(
                "before registry unreadable (%s); %d restore-stopped row(s) cannot be judged"
                % (before_error, len(marked)),
                *lines[:30])
        # Sans registre d'avant, on ne peut pas prouver qu'une ligne était déjà
        # arrêtée : la posture sûre est de les rendre toutes, la restauration
        # doit fournir son registre d'avant ou rétablir chaque identité.
        if marked:
            lines = ordered([
                (priority(row), "%s: %s, %s" % (
                    _identity(row),
                    "system/human identity" if _system_or_human(row, owners)
                    else "execute agent",
                    "no before registry to prove it was already stopped"))
                for row in marked])
            return check.fail(
                "%d row(s) stopped by the restore and no before registry to compare"
                % len(marked),
                *lines[:30],
                *(["... and %d more" % (len(marked) - 30)] if len(marked) > 30 else []))
        return check.ok("no identity stopped by the restore")

    prior = {str(row.get("name")): row for row in before}
    pairs = []
    for row in marked:
        name = str(row.get("name"))
        was = prior.get(name)
        if was is None:
            pairs.append((priority(row),
                          "%s: stopped by the restore and absent from the before registry"
                          % _identity(row)))
        elif str(was.get("status")) != "stopped":
            pairs.append((priority(row), "%s: was %s before, stopped by the restore"
                          % (_identity(row), was.get("status"))))
    for name, was in prior.items():
        if name in current or str(was.get("status")) == "stopped":
            continue
        pairs.append((priority(was), "%s: alive before, missing from the restored registry"
                      % name))
    lines = ordered(pairs)
    if lines:
        return check.fail("%d identit(ies) alive before are stopped or missing now"
                          % len(lines), *lines[:30],
                          *(["... and %d more" % (len(lines) - 30)] if len(lines) > 30 else []))
    return check.ok("every identity alive in %s is still registered and not stopped by the restore"
                    % (before_source or "the before registry"))


def check_milestones(lots: list[dict], milestones: list[dict],
                     events: list[dict], since: float) -> Check:
    """(c) jalon terminal après le dernier gel ; verdicts et preuve de quorum."""
    check = Check("c", "terminal milestones and review quorum")
    by_lot: dict[int, list[dict]] = {}
    for row in milestones:
        by_lot.setdefault(int(row["work_item_id"]), []).append(row)
    validated: dict[int, list[dict]] = {}
    for row in events:
        if str(row.get("state")) == "validated":
            validated.setdefault(int(row["work_item_id"]), []).append(row)
    missing = []
    lost = []
    for lot in lots:
        ident = int(lot["id"])
        moments = [value for value in (lot.get("updated_ts"), lot.get("event_ts"))
                   if value is not None]
        if not moments or max(moments) < since:
            continue
        rows = by_lot.get(ident) or []
        freezes = [row for row in rows if row.get("kind") == "frozen"
                   and row.get("at_ts") is not None]
        if not freezes:
            continue
        last_freeze = max(float(row["at_ts"]) for row in freezes)
        terminals = [float(row["at_ts"]) for row in rows
                     if row.get("kind") in ("merged", "closed", "delivered")
                     and row.get("at_ts") is not None]
        last_terminal = max(terminals) if terminals else None
        if last_terminal is None or last_terminal <= last_freeze:
            missing.append("#%d « %s »: %s after the freeze of %s"
                           % (ident, str(lot.get("title") or "")[:60],
                              "no terminal milestone" if last_terminal is None
                              else "terminal milestone precedes the freeze",
                              _iso(last_freeze)))
            continue
        verdicts = [row for row in rows if row.get("kind") == "verdict"
                    and row.get("at_ts") is not None
                    and float(row["at_ts"]) > last_freeze]
        proofs = [row for row in validated.get(ident) or ()
                  if row.get("created_ts") is not None
                  and float(row["created_ts"]) > last_freeze]
        if not verdicts and not proofs and last_freeze >= since:
            source = str(lot.get("source") or "")
            branch = str(lot.get("branch") or "")
            if source.startswith("review-after-merge:") or branch.startswith("integration/"):
                continue            # pas de revue due : véhicule de paquet ou relecture
            # On ne parle des verdicts perdus que pour les lots que la
            # restauration a touchés : sa marque est l'acteur `restauration`,
            # une source `restauration-*` ou une note qui cite la restauration.
            def restored(row):
                note = str(row.get("note") or "").lower()
                return (str(row.get("actor") or "") == "restauration"
                        or any(word in note for word in RESTORE_WORDS))
            if not (source.startswith("restauration") or any(restored(row) for row in rows)):
                continue
            lost.append("#%d « %s »: no verdict milestone and no validated event after %s"
                        % (ident, str(lot.get("title") or "")[:60], _iso(last_freeze)))
    if missing:
        check.fail("%d delivered/merged lot(s) without a terminal milestone after "
                   "their last freeze" % len(missing), *missing[:30],
                   *(["... and %d more" % (len(missing) - 30)] if len(missing) > 30 else []))
    if lost:
        check.warn("%d lot(s) with lost review history (no quorum proof)" % len(lost),
                   *lost[:20],
                   *(["... and %d more" % (len(lost) - 20)] if len(lost) > 20 else []))
    if check.state == "ok":
        return check.ok("no delivered/merged lot without a terminal milestone after its last freeze")
    return check


def _watch_limit(every_s: float) -> float:
    every = max(float(every_s or 0.0), 60.0)
    return max(3.0 * every, 15 * 60.0)


def check_watches(watches: list[dict], agents: list[dict], now: float) -> Check:
    """(d) les veilles L121 émettent dans leur période ; ``veille`` est vivante."""
    check = Check("d", "watches emit within their period")
    by_name = {str(row.get("name")): row for row in agents}
    sender = by_name.get("veille")
    problems = []
    if sender is None:
        check.fail("watch sender identity `veille` is absent from the registry")
    elif str(sender.get("status")) == "stopped":
        check.fail("watch sender identity `veille` is stopped: every watch firing "
                   "will fail before sending")
    for row in watches:
        agent = str(row.get("agent") or "?")
        owner = by_name.get(agent)
        if owner is None:
            check.warn("watch of %s: agent absent from the registry" % agent)
            continue
        if str(owner.get("status")) == "stopped" or owner.get("retired"):
            continue
        every = float(row.get("every_s") or 1800.0)
        moments = [value for value in (row.get("fired_ts"), row.get("sent_ts"),
                                       row.get("enabled_ts")) if value is not None]
        if not moments:
            continue
        last = max(float(value) for value in moments)
        silence = now - last
        limit = _watch_limit(every)
        if silence > limit:
            problems.append("watch of %s (every %ds, host %s): nothing for %s "
                            "(limit %ds)"
                            % (agent, int(every), row.get("host") or "?",
                               _age(last, now), int(limit)))
    if problems:
        check.fail("%d watch(es) silent beyond their period" % len(problems),
                   *problems[:20],
                   *(["... and %d more" % (len(problems) - 20)] if len(problems) > 20 else []))
    elif check.state == "ok":
        return check.ok("%d watch(es) emitted within their period" % len(watches))
    return check


def _next_id(row: dict) -> int:
    value = row.get("last_value")
    return (int(value) if value is not None else 0) + 1


def _in_bounds(row: dict, intervals: tuple, next_id: int) -> str:
    """Le prochain id tombe-t-il dans une borne post-incident déclarée ?"""
    table = str(row.get("table_name") or "")
    kind = BOUND_TABLES.get(table)
    if not kind:
        return ""
    for interval in intervals:
        if kind == "mail_ranges":
            for low, high in getattr(interval, "mail_ranges", ()) or ():
                if low <= next_id <= high:
                    return "next id %d falls in post-incident mail range %d-%d" % (
                        next_id, low, high)
        elif kind == "lots":
            if next_id in (getattr(interval, "lots", ()) or ()):
                return "next id %d is a declared post-incident lot" % next_id
        elif kind == "decisions":
            if next_id in (getattr(interval, "decisions", ()) or ()):
                return "next id %d is a declared post-incident decision" % next_id
        elif kind == "event":
            first = getattr(interval, "event_first", None)
            last = getattr(interval, "event_last", None)
            if first is not None and next_id >= first and (last is None or next_id <= last):
                return "next id %d falls in post-incident event interval" % next_id
    return ""


def check_sequences(sequences: list[dict], intervals: tuple, bound_state: str,
                    bound_reason: str) -> Check:
    """(e) séquences au-dessus des maxima restaurés et d'avant, sans ids réutilisés."""
    check = Check("e", "sequences above restored and post-incident ids")
    floor_lines = []
    for row in sequences:
        public_max = int(row.get("public_max") or 0)
        before_max = int(row.get("before_max") or 0)
        value = row.get("last_value")
        value = int(value) if value is not None else 0
        floor = max(public_max, before_max)
        if value < floor:
            floor_lines.append(
                "%s.%s (sequence %s): last_value %d below %s max %d"
                % (row.get("table_name"), row.get("column_name"),
                   row.get("sequence_name"), value,
                   "post-incident" if before_max > public_max else "restored",
                   floor))
    post_incident = [row for row in sequences
                     if int(row.get("before_max") or 0) > int(row.get("public_max") or 0)]
    bound_lines = []
    for row in sequences:
        message = _in_bounds(row, intervals, _next_id(row))
        if message:
            bound_lines.append(message)
    details = floor_lines + bound_lines
    if details:
        check.fail("%d sequence(s) below a floor or inside a declared post-incident interval"
                   % len(details), *details[:30],
                   *(["... and %d more" % (len(details) - 30)] if len(details) > 30 else []))
        return check
    if post_incident and bound_state != "installed":
        example = post_incident[0]
        return check.fail(
            "post-incident ids exist above the restored state (%d table(s), e.g. %s: "
            "before max %d > restored max %d) and no bound can mark them: %s"
            % (len(post_incident), example.get("table_name"),
               int(example.get("before_max") or 0), int(example.get("public_max") or 0),
               bound_reason or "post-incident reference bound absent"))
    if bound_state == "unreadable":
        return check.warn("post-incident reference bound unreadable: %s" % bound_reason)
    if bound_state == "absent":
        if not post_incident:
            return check.ok("%d sequence(s) above restored maxima; no post-incident row "
                            "to isolate" % len(sequences))
        return check.warn("no post-incident reference bound declared (#9568): no "
                          "post-incident id range to isolate")
    return check.ok("%d sequence(s) above restored and post-incident maxima" % len(sequences))


# --------------------------------------------------------------------------
# rapport
# --------------------------------------------------------------------------

def evaluate(*, agents: list[dict], before: list[dict] | None, before_source: str,
             before_error: str, owners: set[str], lots: list[dict],
             milestones: list[dict], events: list[dict], watches: list[dict],
             sequences: list[dict], intervals: tuple, bound_state: str,
             bound_reason: str, now: float, since: float,
             liveness_s: float) -> list[Check]:
    index = ({str(row.get("name")): row for row in before}
             if before is not None else None)
    return [
        check_runners(agents, index, now, liveness_s),
        check_registry(agents, before, before_source, before_error, owners),
        check_milestones(lots, milestones, events, since),
        check_watches(watches, agents, now),
        check_sequences(sequences, intervals, bound_state, bound_reason),
    ]


def read(cfg, db, *, before_schema: str | None = None, before_file: str | None = None,
         since: float | None = None, now: float | None = None) -> dict:
    """Lit la base restaurée et rend le rapport `ameesh-after-restore/1`."""
    moment = _now(db) if now is None else float(now)
    start = (moment - DEFAULT_WINDOW_S) if since is None else float(since)
    agents = _agents(db)
    try:
        owners = {str(row["name"]) for row in _rows(db, _OWNERS_SQL)}
    except db_mod.DbError:
        owners = set()
    before, before_source, before_error = _before(
        db, schema=before_schema, path=before_file)
    lots = _lots(db)
    ids = [int(row["id"]) for row in lots]
    milestones = _milestones(db, ids)
    events = _events(db, ids)
    watches = _watches(db)
    sequences = _sequences(db, cfg.schema or "public", before_schema)
    intervals, bound_state, bound_reason = _bounds(cfg, moment)
    liveness = max(120.0, 2.0 * float(getattr(cfg, "runner_liveness_interval", 60.0) or 60.0))
    checks = evaluate(
        agents=agents, before=before, before_source=before_source,
        before_error=before_error, owners=owners, lots=lots,
        milestones=milestones, events=events, watches=watches,
        sequences=sequences, intervals=intervals, bound_state=bound_state,
        bound_reason=bound_reason, now=moment, since=start, liveness_s=liveness)
    states = [check.state for check in checks]
    verdict = ("fail" if "fail" in states
               else "unreadable" if "unreadable" in states
               else "warn" if "warn" in states else "ok")
    return {
        "schema": SCHEMA,
        "verdict": verdict,
        "database": _masked(cfg.dsn),
        "now": _iso(moment),
        "since": _iso(start),
        "before": {"source": before_source or None,
                   "rows": len(before) if before is not None else None,
                   "error": before_error or None},
        "post_incident_bound": {"state": bound_state, "reason": bound_reason or None},
        "checks": [check.to_dict() for check in checks],
        "defects": sum(1 for check in checks if check.state == "fail"),
        "warnings": sum(1 for check in checks if check.state == "warn"),
        "unreadable": sum(1 for check in checks if check.state == "unreadable"),
    }


def format_report(report: dict) -> list[str]:
    labels = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "unreadable": "????"}
    lines = ["after-restore: %s — %d defect(s), %d warning(s), %d non-conclusive; "
             "%s, window since %s"
             % (report["verdict"].upper(), report["defects"],
                report["warnings"], report["unreadable"],
                report["database"], report["since"])]
    for check in report["checks"]:
        lines.append("  (%s) %-38s %s — %s" % (
            check["id"], check["title"], labels.get(check["state"], "????"),
            check["summary"]))
        for detail in check["details"]:
            lines.append("       - " + detail)
    before = report.get("before") or {}
    if before.get("source"):
        lines.append("  before registry: %s (%s row(s))"
                     % (before["source"], before.get("rows")))
    elif before.get("error"):
        lines.append("  before registry: unreadable (%s)" % before["error"])
    else:
        lines.append("  before registry: none — restore-stopped rows are defects until proven")
    return lines


# --------------------------------------------------------------------------
# commande
# --------------------------------------------------------------------------

def command(cfg, *, dsn: str | None = None, before_schema: str | None = None,
            before_file: str | None = None, since: float | None = None,
            now: float | None = None, as_json: bool = False) -> int:
    if dsn:
        cfg = dataclasses.replace(cfg, dsn=dsn)
    try:
        db = db_mod.connect(cfg, writer=False)
    except db_mod.Unavailable as exc:
        print("after-restore: UNREADABLE — database unreachable (%s)"
              % _short(exc), file=sys.stderr)
        return 2
    try:
        report = read(cfg, db, before_schema=before_schema, before_file=before_file,
                      since=since, now=now)
    except (db_mod.DbError, CheckError, ValueError) as exc:
        print("after-restore: UNREADABLE — %s" % _short(exc), file=sys.stderr)
        return 2
    finally:
        db.close()
    if as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        for line in format_report(report):
            print(line)
    if report["verdict"] == "fail":
        return 1
    if report["verdict"] == "unreadable":
        return 2
    return 0


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--after-restore", action="store_true",
                        help="#9604: read-only post-restore controls (runners, registry, "
                             "milestones/verdicts, watches, sequences); exit 1 on a defect")
    parser.add_argument("--dsn", default=None,
                        help="with --after-restore: database or copy to read "
                             "(default: the configured database)")
    parser.add_argument("--before-schema", default=None, metavar="SCHEMA",
                        help="with --after-restore: schema of the same database holding "
                             "the registry before the restore (e.g. the snapshot the "
                             "restore transaction wrote)")
    parser.add_argument("--before", default=None, metavar="FILE",
                        help="with --after-restore: JSON export of the registry before "
                             "the restore (list of {name, status, ...})")
    parser.add_argument("--since", default=None, metavar="ISO",
                        help="with --after-restore: start of the window whose delivered/"
                             "merged lots are checked (default: 7 days)")
    parser.add_argument("--now", default=None, metavar="ISO",
                        help="with --after-restore: evaluation instant (default: the "
                             "database clock)")
    parser.add_argument("--json", action="store_true",
                        help="with --after-restore: one JSON object (%s)" % SCHEMA)


def from_args(cfg, args: argparse.Namespace) -> int:
    """Le point d'entrée de `ameesh doctor --after-restore`."""
    try:
        since = _stamp(getattr(args, "since", None), field="--since")
        now = _stamp(getattr(args, "now", None), field="--now")
    except argparse.ArgumentTypeError as exc:
        print("after-restore: UNREADABLE — %s" % exc, file=sys.stderr)
        return 2
    return command(cfg, dsn=getattr(args, "dsn", None),
                   before_schema=getattr(args, "before_schema", None),
                   before_file=getattr(args, "before", None),
                   since=since, now=now,
                   as_json=getattr(args, "json", False))

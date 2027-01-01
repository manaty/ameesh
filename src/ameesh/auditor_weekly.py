# SPDX-License-Identifier: AGPL-3.0-only
"""#11707 — le relevé hebdomadaire de l'auditeur à l'owner (canon §4).

Trois chiffres, une fois par semaine ISO (UTC), sur la semaine écoulée
``[lundi - 7 j, lundi)`` :

* **lots ouverts par projet** : les lots ouverts à l'envoi, hors suivis
  (#8194) et véhicules de paquet (#10969), par projet (`projects.lot_project`) ;
* **part de la gouvernance dans la valeur des tours** : la dépense des tours
  (`turn_costs.usd`, hors tours annulés) des agents dont la fiche déclare un
  rôle de gouvernance (orchestrateur, conception, auditeur) ou qui sont
  l'avatar d'un humain (`releve: preference`), sur la dépense de tous les
  tours ;
* **heures d'hôtes allumés sans travail** : par hôte, les tranches de 10 min
  où l'hôte a publié (`host_resource_slots`) sans qu'aucun agent placé sur lui
  n'ait un tour qui la recouvre, comptées seulement par séries d'au moins
  30 min (canon §4 : burst sans travail 30 min). Le placement lu est celui du
  registre à l'envoi.

Le relevé part de `ameesh auditor hebdo`, que la minuterie du lundi de
l'auditeur (`ameesh-auditeur-hebdo`, sous son bail élu) lance ; code et non
jugement (canon §7) : il n'ouvre aucun travail et ne réveille personne
(courrier `info`). La clé d'idempotence porte la semaine : un seul courrier
par semaine, même après un rattrapage (`Persistent=true`) ou une relève.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys

from . import mail, storage
from . import work_lifecycle as lifecycle
from .roles import AUDITOR_ROLES, DESIGN_ROLES, ORCHESTRATOR_ROLES

SCHEMA = "ameesh-auditor-weekly/1"
#: préfixe de la clé d'idempotence du courrier, suivi de la semaine ISO
KEY_PREFIX = "auditor-weekly:"
WEEK_S = 7 * 86400.0
#: largeur des tranches de `host_resource_slots` (storage.postgres.hosts.SLOT_S)
SLOT_S = 600.0
#: une série de tranches sans travail ne compte qu'à partir de 30 min
IDLE_RUN_S = 1800.0
#: rôles de gouvernance d'une fiche ; les avatars (`releve: preference`) en sont
GOVERNANCE_ROLES = ORCHESTRATOR_ROLES + DESIGN_ROLES + AUDITOR_ROLES


def week_of(now: float) -> tuple[str, float]:
    """`("2027-W01", début de la semaine ISO en cours, en epoch UTC)`."""
    day = dt.datetime.fromtimestamp(float(now), dt.timezone.utc).date()
    monday = day - dt.timedelta(days=day.weekday())
    year, week, _ = monday.isocalendar()
    start = dt.datetime(monday.year, monday.month, monday.day,
                        tzinfo=dt.timezone.utc).timestamp()
    return "%04d-W%02d" % (year, week), start


def open_lots_by_project(lots) -> dict:
    """`{projet: nombre}` des lots ouverts, hors suivis et véhicules."""
    from . import file_decoupage, projects
    out: dict = {}
    for lot in lots or ():
        if lifecycle.is_follow_up(lot) or file_decoupage.is_packet_vehicle(lot):
            continue
        project = projects.lot_project(lot) or "?"
        out[project] = out.get(project, 0) + 1
    return dict(sorted(out.items()))


def governance_names(db) -> list:
    """Les agents actifs du registre qui portent un rôle de gouvernance, et
    les avatars des humains."""
    rows = db.query(
        "SELECT name FROM agent_registry"
        " WHERE retired_at IS NULL"
        "   AND (releve = 'preference'"
        "        OR (roles IS NOT NULL AND EXISTS ("
        "            SELECT 1 FROM jsonb_array_elements_text(to_jsonb(roles)) r"
        "             WHERE lower(r) = ANY(%s::text[]))))"
        " ORDER BY name", (list(GOVERNANCE_ROLES),))
    return [row["name"] for row in rows or ()]


def governance_share(db, since: float, until: float, names) -> dict:
    """`{"governance_usd", "total_usd", "share"}` des tours de la fenêtre ;
    `share` vaut None sans dépense."""
    rows = db.query(
        "SELECT coalesce(sum(usd) FILTER (WHERE agent = ANY(%s::text[])), 0)::float8"
        "       AS governance,"
        "       coalesce(sum(usd), 0)::float8 AS total"
        "  FROM turn_costs"
        " WHERE recorded_at >= to_timestamp(%s) AND recorded_at < to_timestamp(%s)"
        "   AND void_reason IS NULL",
        (list(names or ()), float(since), float(until)))
    row = (rows or [{}])[0]
    governance = float(row.get("governance") or 0.0)
    total = float(row.get("total") or 0.0)
    return {"governance_usd": round(governance, 2), "total_usd": round(total, 2),
            "share": round(governance / total, 3) if total > 0 else None}


def idle_runs_hours(slots) -> float:
    """Heures des séries d'au moins `IDLE_RUN_S` dans `slots`, liste triée de
    `(début, occupé)` d'un hôte ; deux tranches se suivent si elles sont
    contiguës (un trou de publication coupe la série)."""
    total = 0.0
    run = 0
    previous = None
    for start, busy in list(slots or ()) + [(None, True)]:
        contiguous = (previous is not None and start is not None
                      and abs(float(start) - previous - SLOT_S) < 1.0)
        if busy or not contiguous:
            if run * SLOT_S >= IDLE_RUN_S:
                total += run * SLOT_S
            run = 0
        if start is not None and not busy:
            run += 1
        previous = float(start) if start is not None else None
    return total / 3600.0


def idle_host_hours(db, since: float, until: float) -> dict:
    """`{hôte: heures}` allumées sans travail sur la fenêtre (voir le module)."""
    rows = db.query(
        "WITH slots AS ("
        "  SELECT host, slot_start FROM host_resource_slots"
        "   WHERE slot_start >= to_timestamp(%s) AND slot_start < to_timestamp(%s)"
        "     AND readings > 0),"
        " busy AS ("
        "  SELECT DISTINCT s.host, s.slot_start FROM slots s"
        "    JOIN agent_registry a ON a.host = s.host"
        "    JOIN turn_costs t ON t.agent = a.name"
        "     AND t.recorded_at >= s.slot_start"
        "     AND coalesce(t.started_at, t.recorded_at)"
        "         < s.slot_start + make_interval(secs => %s))"
        " SELECT s.host, extract(epoch FROM s.slot_start)::float8 AS ts,"
        "        (b.host IS NOT NULL) AS busy"
        "   FROM slots s LEFT JOIN busy b USING (host, slot_start)"
        "  ORDER BY s.host, s.slot_start",
        (float(since), float(until), SLOT_S))
    by_host: dict = {}
    for row in rows or ():
        by_host.setdefault(row["host"], []).append((row["ts"], bool(row["busy"])))
    return {host: round(idle_runs_hours(slots), 1)
            for host, slots in sorted(by_host.items())}


def figures(db, now: float) -> dict:
    """Les trois chiffres de la semaine écoulée (`SCHEMA`)."""
    week, start = week_of(now)
    since = start - WEEK_S
    lots = storage.of(db).operations.open_lots_activity(None) or ()
    hosts = idle_host_hours(db, since, start)
    return {
        "schema": SCHEMA, "week": week, "since": since, "until": start,
        "open_lots": open_lots_by_project(lots),
        "governance": governance_share(db, since, start, governance_names(db)),
        "idle_host_hours": hosts,
        "idle_host_hours_total": round(sum(hosts.values()), 1),
    }


def body_of(fig: dict) -> str:
    def day(ts):
        return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%d/%m")
    lots = fig.get("open_lots") or {}
    gov = fig.get("governance") or {}
    share = gov.get("share")
    hosts = fig.get("idle_host_hours") or {}
    return "\n".join([
        "Relevé hebdomadaire %s (canon §4, #11707), du %s au %s (UTC) :" % (
            fig["week"], day(fig["since"]), day(fig["until"])),
        "1. Lots ouverts par projet : %s (total %d)." % (
            ", ".join("%s %d" % kv for kv in lots.items()) or "aucun",
            sum(lots.values())),
        "2. Part de la gouvernance dans la valeur des tours : %s (%.2f USD sur %.2f)."
        % ("%d %%" % round(100 * share) if share is not None else "sans tour",
           gov.get("governance_usd") or 0.0, gov.get("total_usd") or 0.0),
        "3. Heures d'hôtes allumés sans travail (séries de 30 min ou plus) : "
        "%.1f h%s." % (fig.get("idle_host_hours_total") or 0.0,
                       (" (%s)" % ", ".join("%s %.1f h" % kv for kv in hosts.items()
                                           if kv[1] > 0))
                       if any(v > 0 for v in hosts.values()) else ""),
    ])


def owner_recipient(db, auditor: str) -> str | None:
    """L'avatar de l'humain responsable de l'auditeur (`releve: preference`),
    sinon `human:<id>` ; None sans responsable."""
    rows = db.query("SELECT responsible FROM agent_registry WHERE name = %s",
                    (auditor,))
    human = str(((rows or [{}])[0]).get("responsible") or "").strip()
    if not human:
        return None
    if not human.startswith("human:"):
        human = "human:" + human
    avatars = db.query(
        "SELECT name FROM agent_registry WHERE releve = 'preference'"
        "   AND retired_at IS NULL AND responsible IN (%s, %s) ORDER BY name LIMIT 1",
        (human, human[len("human:"):]))
    return avatars[0]["name"] if avatars else human


def send(db, *, auditor: str, now: float, recipient: str | None = None,
         dry_run: bool = False) -> dict | None:
    """Envoie le relevé de la semaine s'il n'est pas déjà parti. Rend
    `{"week", "recipient", "mail_id", "figures"}`, ou None (déjà envoyé, ou
    pas de destinataire)."""
    recipient = recipient or owner_recipient(db, auditor)
    if not recipient:
        return None
    week, _start = week_of(now)
    key = KEY_PREFIX + week
    if not storage.is_remote(db) and storage.of(db).mailbox.by_idempotency_key(
            auditor, recipient, key) is not None:
        return None
    fig = figures(db, now)
    if dry_run:
        return {"week": week, "recipient": recipient, "mail_id": None,
                "figures": fig, "dry_run": True}
    try:
        message = mail.send(db, auditor, recipient, body_of(fig), kind="event",
                            payload={"info": True, "weekly": SCHEMA},
                            idempotency_key=key)
    except ValueError as exc:
        # le corps a changé depuis un envoi dont la réponse s'est perdue
        if "already used" in str(exc):
            return None
        raise
    return {"week": week, "recipient": recipient, "mail_id": message,
            "figures": fig}


def _auditor(db, explicit: str) -> tuple[str, str]:
    """`(nom, erreur)` : le nom explicite, sinon l'unique fiche auditeur."""
    if explicit:
        return explicit, ""
    from . import alert_briefs, registry
    holders = alert_briefs.auditors(registry.overview(db))
    if len(holders) > 1:
        return "", ("several agents declare the auditor role: %s; pass --agent"
                    % ", ".join(holders))
    return (holders[0] if holders else ""), ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh auditor hebdo",
        description="the auditor's three weekly figures to the owner, once per "
                    "ISO week (#11707, canon §4)")
    parser.add_argument("--agent", default="",
                        help="auditor name (default: AMEESH_ROLE, else the unique "
                             "agent whose card declares the auditor role)")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute and print, without mail")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    from . import config as config_mod
    from . import db as db_mod
    try:
        db = db_mod.connect(config_mod.load())
    except Exception as exc:  # noqa: BLE001 - no configuration, no pass
        print("ameesh auditor hebdo: %s" % exc, file=sys.stderr)
        return 1
    try:
        db_mod.require_schema(db, defer=True)
        agent, error = _auditor(
            db, (args.agent or os.environ.get("AMEESH_ROLE") or "").strip())
        if error:
            print("ameesh auditor hebdo: %s" % error, file=sys.stderr)
            return 2
        if not agent:
            print("ameesh auditor hebdo: no auditor role on this mesh, nothing to do")
            return 0
        now = float(db.query(
            "select extract(epoch from clock_timestamp())::float8 as ts")[0]["ts"])
        result = send(db, auditor=agent, now=now, dry_run=args.dry_run)
        report = {"schema": SCHEMA, "auditor": agent,
                  "sent": bool(result and result.get("mail_id")),
                  "weekly": result}
        if args.json:
            print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
        elif result is None:
            print("auditor weekly figures: already sent this week, or no recipient")
        else:
            print("auditor weekly figures %s for %s to %s" % (
                "would be sent" if args.dry_run else "sent",
                result.get("week"), result.get("recipient")))
        return 0
    except Exception as exc:  # noqa: BLE001 - the timer must notice a failure
        print("ameesh auditor hebdo: %s" % exc, file=sys.stderr)
        return 1
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001 - a close failure never hides the result
            pass

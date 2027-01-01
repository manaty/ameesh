# SPDX-License-Identifier: AGPL-3.0-only
"""#11707 — le relevé hebdomadaire de l'auditeur à l'owner (canon §4).

Les trois chiffres du canon §4, une fois par semaine ISO (UTC), sur la
semaine écoulée ``[lundi - 7 j, lundi)``, et les tours sans lot des pilotes :

1. **éléments de la feuille de route passés en prod** : source à venir
   (#11734), le relevé le dit tant qu'elle manque ;
2. **part des lots livrés qui servent le projet suivi** : les lots en état
   livré dont le premier jalon `merged` non annulé tombe dans la semaine, hors
   suivis (#8194) et véhicules de paquet (#10969), par projet
   (`projects.lot_project`). Aucun projet n'est nommé en dur : sans `--project`,
   la ligne donne la part de chaque projet ; le projet suivi, lu dans le canon
   (`extensions.ameesh.weekly_report.project` de federation.yaml, surchargé
   par `--project` ou `AMEESH_WEEKLY_PROJECT`), vient en tête ;
3. **heures d'hôte allumé sans tour** : par hôte, les tranches de 10 min où
   l'hôte a publié (`host_resource_slots`) sans qu'aucun agent placé sur lui
   n'ait un tour qui la recouvre, comptées seulement par séries d'au moins
   30 min (canon §4 : burst sans travail 30 min). Le placement lu est celui du
   registre à l'envoi. Les hôtes `capacity: services` (le hub, allumé par
   règle au repos, §4) ne sont pas comptés : leurs heures sont affichées à
   part, « services, allumés par règle » ;
4. **tours sans lot des pilotes** (mesh-design, #275868) : la dépense des tours
   (`turn_costs.usd`, hors tours annulés) sans `work_item_id` des agents qui
   portent un rôle de gouvernance (orchestrateur, conception, auditeur) ou qui
   sont l'avatar d'un humain (`releve: preference`), par agent, et leur part de
   la dépense de tous les tours (cible du canon : gouvernance ≤ 25 %).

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
import re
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


#: #11734 : la source du chiffre 1 (éléments de plan en prod) n'existe pas encore
PLAN_SOURCE_LOT = 11734


def delivered_lots(db, since: float, until: float) -> list:
    """Les lots livrés dont le premier `merged` non annulé est dans la fenêtre."""
    return db.query(
        "SELECT w.id, w.type, w.app, w.workstream, w.assignee, w.source,"
        "       w.branch, w.title"
        "  FROM work_items w"
        "  JOIN (SELECT work_item_id, min(at) AS at FROM work_item_milestones"
        "         WHERE kind = 'merged' AND annulled IS NOT TRUE"
        "         GROUP BY work_item_id) m ON m.work_item_id = w.id"
        " WHERE w.state = 'delivered'"
        "   AND m.at >= to_timestamp(%s) AND m.at < to_timestamp(%s)",
        (float(since), float(until))) or []


def delivered_by_project(lots) -> dict:
    """`{projet: nombre}` des lots livrés, hors suivis et véhicules."""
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


def pilot_turns_without_lot(db, since: float, until: float, names) -> dict:
    """`{"by_agent": {agent: usd}, "usd", "total_usd", "share"}` des tours sans
    lot des pilotes sur la fenêtre ; `share` vaut None sans dépense."""
    rows = db.query(
        "SELECT agent, coalesce(sum(usd), 0)::float8 AS usd FROM turn_costs"
        " WHERE recorded_at >= to_timestamp(%s) AND recorded_at < to_timestamp(%s)"
        "   AND void_reason IS NULL AND work_item_id IS NULL"
        "   AND agent = ANY(%s::text[])"
        " GROUP BY agent ORDER BY 2 DESC, agent",
        (float(since), float(until), list(names or ())))
    total = db.query(
        "SELECT coalesce(sum(usd), 0)::float8 AS total FROM turn_costs"
        " WHERE recorded_at >= to_timestamp(%s) AND recorded_at < to_timestamp(%s)"
        "   AND void_reason IS NULL", (float(since), float(until)))
    by_agent = {row["agent"]: round(float(row["usd"] or 0.0), 2)
                for row in rows or () if float(row["usd"] or 0.0) > 0}
    usd = round(sum(by_agent.values()), 2)
    total_usd = round(float(((total or [{}])[0]).get("total") or 0.0), 2)
    return {"by_agent": by_agent, "usd": usd, "total_usd": total_usd,
            "share": round(usd / total_usd, 3) if total_usd > 0 else None}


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


def followed_project(canons) -> str | None:
    """#11707 : `extensions.ameesh.weekly_report.project` du premier canon qui
    le déclare (federation.yaml) ; None sinon ou si la valeur n'est pas un
    nom de projet."""
    from . import canon as canon_mod
    for canon in canons or ():
        extensions = (getattr(canon, "federation", None) or {}).get("extensions")
        ameesh = (extensions or {}).get(canon_mod.SCOPE_KEY) \
            if isinstance(extensions, dict) else None
        block = (ameesh or {}).get(canon_mod.WEEKLY_REPORT_KEY) \
            if isinstance(ameesh, dict) else None
        value = (block or {}).get("project") if isinstance(block, dict) else None
        if isinstance(value, str) and re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
                                               value.strip()):
            return value.strip()
    return None


def figures(db, now: float, *, project: str | None = None,
            services=()) -> dict:
    """Les chiffres de la semaine écoulée (`SCHEMA`) ; `project` : le projet
    suivi, mis en tête de la ligne 2 (aucun nom en dur) ; `services` : les
    hôtes `capacity: services`, comptés à part au chiffre 3."""
    week, start = week_of(now)
    since = start - WEEK_S
    every = idle_host_hours(db, since, start)
    services = set(services or ())
    hosts = {h: v for h, v in every.items() if h not in services}
    service_hours = {h: v for h, v in every.items() if h in services}
    return {
        "schema": SCHEMA, "week": week, "since": since, "until": start,
        "project": project or None,
        "plan_in_prod": {"source": None, "pending_lot": PLAN_SOURCE_LOT},
        "delivered": delivered_by_project(delivered_lots(db, since, start)),
        "idle_host_hours": hosts,
        "idle_host_hours_total": round(sum(hosts.values()), 1),
        "service_host_hours": service_hours,
        "pilot_turns_without_lot": pilot_turns_without_lot(
            db, since, start, governance_names(db)),
    }


def _pct(part, whole) -> str:
    return "%d %%" % round(100.0 * part / whole) if whole else "—"


def body_of(fig: dict) -> str:
    def day(ts):
        return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%d/%m")
    delivered = fig.get("delivered") or {}
    total = sum(delivered.values())
    project = fig.get("project")
    order = sorted(delivered, key=lambda p: (p != project, -delivered[p], p))
    if project and project not in delivered:
        order.insert(0, project)
    shares = ", ".join("%s %s (%d)" % (p, _pct(delivered.get(p, 0), total),
                                       delivered.get(p, 0)) for p in order)
    hosts = fig.get("idle_host_hours") or {}
    services = fig.get("service_host_hours") or {}
    pilots = fig.get("pilot_turns_without_lot") or {}
    share = pilots.get("share")
    return "\n".join([
        "Relevé hebdomadaire %s (canon §4, #11707), du %s au %s (UTC) :" % (
            fig["week"], day(fig["since"]), day(fig["until"])),
        "1. Éléments de la feuille de route passés en prod : source à venir (#%d)."
        % int((fig.get("plan_in_prod") or {}).get("pending_lot") or PLAN_SOURCE_LOT),
        "2. Part des lots livrés par projet : %s (total %d)." % (
            shares or "aucun lot livré", total),
        "3. Heures d'hôte allumé sans tour (séries de 30 min ou plus) : "
        "%.1f h%s." % (fig.get("idle_host_hours_total") or 0.0,
                       (" (%s)" % ", ".join("%s %.1f h" % kv for kv in hosts.items()
                                           if kv[1] > 0))
                       if any(v > 0 for v in hosts.values()) else ""),
    ] + ([
        "   Services, allumés par règle (non comptés) : %s." % ", ".join(
            "%s %.1f h" % kv for kv in services.items())]
         if services else []) + [
        "Tours sans lot des pilotes : %.2f USD, %s du coût des tours (%.2f USD)%s." % (
            pilots.get("usd") or 0.0,
            "%d %%" % round(100 * share) if share is not None else "sans tour",
            pilots.get("total_usd") or 0.0,
            (" : %s" % ", ".join("%s %.2f" % kv
                                 for kv in (pilots.get("by_agent") or {}).items()))
            if pilots.get("by_agent") else ""),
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
         project: str | None = None, services=(),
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
    fig = figures(db, now, project=project, services=services)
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
    parser.add_argument("--project", default="",
                        help="the followed project, first on the delivered-lots line "
                             "(default: AMEESH_WEEKLY_PROJECT, else the canon's "
                             "extensions.ameesh.weekly_report.project)")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute and print, without mail")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    from . import config as config_mod
    from . import db as db_mod
    try:
        cfg = config_mod.load()
        db = db_mod.connect(cfg)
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
        from . import canon as canon_mod, host_idle
        try:
            canons = canon_mod.load_configured(cfg)
        except Exception:  # noqa: BLE001 - sans canon : ni projet ni hôte de services
            canons = []
        project = ((args.project or os.environ.get("AMEESH_WEEKLY_PROJECT")
                    or "").strip() or followed_project(canons))
        result = send(db, auditor=agent, now=now, project=project,
                      services=host_idle.service_hosts(canons),
                      dry_run=args.dry_run)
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

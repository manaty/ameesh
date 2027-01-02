# SPDX-License-Identifier: AGPL-3.0-only
"""#11787 (§11 bis) : un paquet ne part que sur attente nommée.

Demande owner du 02/01/2027, décision #276870 a : la suite complète passe
avant chaque release, jamais par lot, et le moment d'un paquet est décidé par
qui attend quoi et pour quand. Le canon du mesh déclare le bloc
`packets.departure` (`mechanics.PacketDeparture`) ; sans bloc, le composeur
garde son départ dès qu'un lot est prêt.

Raisons, lues dans l'ordre de `mechanics.DEPARTURE_REASONS`, seulement si le
canon les déclare :

* `incident` : cible rouge, lot P1 ouvert du projet (prêt ou non, véhicules de
  paquet et de release exclus), ou incident de prod ouvert
  (`prod_request.open_incident`) ; départ immédiat ;
* `project-delivery` : un lot prêt lié à une fiche `type: Project` dont le
  jalon a une date acceptée (cible ou prévision, non livré) ; départ dès
  `date − project_lead_hours` (décision #276870 a : 4 h avant une livraison),
  et toujours après elle si le lot est en retard ;
* `human-request` : un lot prêt dont la source nomme un humain
  (`human:<nom>`, « demande owner », « demande humaine ») ou qu'une décision
  signée d'un humain a tranché ;
* `prod-request` : la demande de prod quotidienne du projet
  (`projects.<projet>.prod_request`) tombe dans les `project_lead_hours` ; un
  paquet part avant elle ;
* `max-wait` : le plus vieux lot prêt l'est depuis `max_wait_hours`.

Un lot sans Project ne fait partir un paquet que par incident, demande humaine
ou attente maximale : `prod-request` compte les seuls lots liés à un Project.
Un départ emporte tous les lots prêts ; le motif (raison, qui attend, pour
quand) est écrit au corps du porteur, à son journal et au manifeste.

`decide` est pur (faits et horloge en entrée) ; `gather` lit la base.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from . import mechanics

#: préfixe de la note de départ au journal du porteur (relue à la recomposition)
NOTE_PREFIX = "paquet-horaire: départ "
#: une source qui nomme un humain demandeur
HUMAN_SOURCE_RE = re.compile(
    r"human:[A-Za-z0-9._-]+|demande\s+(?:de\s+l['’])?(?:owner|humaine)", re.IGNORECASE)
HUMAN_ACTOR_RE = re.compile(r"human:[A-Za-z0-9._-]+")
#: une décision tranchée par un humain, au journal du lot
ANSWERED_RE = re.compile(r"decision #\d+ answered by (human:[A-Za-z0-9._-]+)")


@dataclass(frozen=True)
class ProjectDate:
    """Une date acceptée d'une fiche Project à laquelle un lot prêt est lié."""

    project: str
    milestone: str
    due_ts: float


@dataclass(frozen=True)
class ReadyLot:
    lot: int
    priority: int = 2
    #: l'humain qui attend ce lot ("" : aucun)
    human: str = ""
    #: l'échéance du lot (`due_ts`), None sans échéance
    due_ts: float | None = None
    #: depuis quand le lot est prêt, None : inconnu (compté comme ancien)
    ready_ts: float | None = None
    projects: tuple[ProjectDate, ...] = ()
    #: lié à une fiche Project, datée ou non (point 4 du lot : prod-request)
    linked: bool = False


@dataclass(frozen=True)
class Facts:
    ready: tuple[ReadyLot, ...]
    #: motif d'une cible rouge ("" : verte ou inconnue)
    target_red: str = ""
    #: incident de prod ouvert du projet ("" : aucun)
    incident: str = ""
    #: la prochaine demande de prod quotidienne du projet, None sans réglage
    prod_request_ts: float | None = None
    project: str = ""
    #: les lots P1 ouverts du projet, véhicules exclus (prêts ou non)
    open_p1: tuple[int, ...] = ()


@dataclass(frozen=True)
class Reason:
    kind: str
    #: qui attend
    who: str
    #: pour quand (instant), None : immédiat
    due_ts: float | None = None


@dataclass
class Decision:
    """Les raisons qui tiennent, la première étant le motif du départ."""

    reasons: list[Reason] = field(default_factory=list)
    #: pourquoi aucun départ (vide quand un paquet part)
    held: str = ""

    @property
    def departs(self) -> bool:
        return bool(self.reasons)


def _hours(seconds: float) -> str:
    return "%.0f h" % (seconds / 3600.0)


def decide(rules: mechanics.PacketDeparture, facts: Facts, *, now: float) -> Decision:
    declared = set(rules.reasons)
    lead = rules.project_lead_hours * 3600.0
    wait = rules.max_wait_hours * 3600.0
    out: list[Reason] = []
    if not facts.ready:
        return Decision(held="aucun lot prêt")
    if "incident" in declared:
        if facts.target_red:
            out.append(Reason("incident", "cible rouge (%s)" % facts.target_red))
        if facts.incident:
            out.append(Reason("incident", "incident de prod ouvert (%s)" % facts.incident))
        p1 = [lot.lot for lot in facts.ready if lot.priority == 1]
        p1 += [lot for lot in facts.open_p1 if lot not in p1]
        for lot in p1:
            out.append(Reason("incident", "lot %d (P1 ouvert)" % lot))
    if "project-delivery" in declared:
        for lot in facts.ready:
            for item in lot.projects:
                if now >= item.due_ts - lead:
                    out.append(Reason("project-delivery", "Project %s, jalon %s (lot %d)"
                                      % (item.project, item.milestone, lot.lot),
                                      item.due_ts - lead))
    if "human-request" in declared:
        for lot in facts.ready:
            if lot.human:
                out.append(Reason("human-request", "%s (lot %d)" % (lot.human, lot.lot),
                                  lot.due_ts))
    if "prod-request" in declared and facts.prod_request_ts is not None:
        linked = [lot.lot for lot in facts.ready if lot.linked or lot.projects]
        if linked and facts.prod_request_ts - now <= lead:
            out.append(Reason("prod-request", "demande de prod %s (lots %s)"
                              % (facts.project or "du projet",
                                 ", ".join(str(lot) for lot in linked)),
                              facts.prod_request_ts))
    if "max-wait" in declared:
        ages = [(now - lot.ready_ts if lot.ready_ts is not None else float("inf"), lot)
                for lot in facts.ready]
        age, oldest = max(ages, key=lambda pair: pair[0])
        if age >= wait:
            out.append(Reason("max-wait", "lot %d, prêt depuis %s" % (
                oldest.lot, "une date inconnue" if age == float("inf") else _hours(age)),
                (oldest.ready_ts + wait) if oldest.ready_ts is not None else None))
    if out:
        return Decision(reasons=out)
    known = [lot.ready_ts for lot in facts.ready if lot.ready_ts is not None]
    return Decision(held="aucune attente nommée pour %d lot(s) prêt(s) (%s) ; "
                    "attente maximale à %s"
                    % (len(facts.ready), ", ".join(str(lot.lot) for lot in facts.ready),
                       _stamp(min(known) + wait) if known else "—"))


def _stamp(ts: float | None, zone: ZoneInfo | None = None) -> str:
    if ts is None:
        return "immédiat"
    moment = datetime.fromtimestamp(ts, zone or ZoneInfo("UTC"))
    return moment.strftime("%Y-%m-%d %H:%M %Z")


def describe(decision: Decision, zone: ZoneInfo | None = None) -> str:
    """Une ligne : raison, qui attend, pour quand ; les autres raisons après.

    Aucun `#N` : le contrôle d'inclusion relirait un numéro cité comme un lot
    attendu du manifeste."""
    return _line(decision, zone).replace("#", "n°")


def _line(decision: Decision, zone: ZoneInfo | None) -> str:
    if not decision.reasons:
        return decision.held
    first, rest = decision.reasons[0], decision.reasons[1:]
    line = "%s : %s, pour %s" % (first.kind, first.who, _stamp(first.due_ts, zone))
    if rest:
        line += " ; aussi %s" % " ; ".join("%s : %s" % (r.kind, r.who) for r in rest[:5])
        if len(rest) > 5:
            line += " ; +%d" % (len(rest) - 5)
    return line


def manifest_section(line: str) -> list[str]:
    """La section du manifeste (§12) ; titre hors des motifs d'écartés."""
    return ["## Motif de départ (§11 bis, packets.departure)", "", "- %s" % line, ""]


# ---------------------------------------------------------------------------
# lecture des faits
# ---------------------------------------------------------------------------


def period_start(period, zone: ZoneInfo) -> float | None:
    """Le premier instant d'une date acceptée (jour, mois, fenêtre), None sinon."""
    if not isinstance(period, dict):
        return None
    precision = period.get("precision")
    try:
        if precision == "day":
            day = date.fromisoformat(period["value"])
        elif precision == "month":
            day = date.fromisoformat(period["value"] + "-01")
        elif precision == "window":
            day = date.fromisoformat(period["start"])
        else:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return datetime.combine(day, dtime(0, 0), zone).timestamp()


def human_of(item: dict) -> str:
    """L'humain qui attend un lot : sa source, sinon une décision tranchée."""
    source = str(item.get("source") or "")
    if HUMAN_SOURCE_RE.search(source):
        actor = HUMAN_ACTOR_RE.search(source)
        return actor.group(0) if actor else "owner"
    for event in item.get("events") or ():
        found = ANSWERED_RE.search(str(event.get("note") or event.get("text") or ""))
        if found:
            return found.group(1)
    return ""


def project_links(db, lots, zone: ZoneInfo) -> tuple[dict[int, tuple[ProjectDate, ...]],
                                                    set[int]]:
    """Les dates acceptées, non livrées, des Projects liés aux lots donnés, et
    l'ensemble des lots liés (datés ou non).

    Un lien porte son jalon ; sans jalon, celui de livraison, sinon le
    prochain. Une prévision sans date (`unknown`) laisse lire la cible."""
    from . import roadmap_project_lifecycle as lifecycle
    from .storage.postgres import roadmap_project_links as links
    wanted = {int(lot) for lot in lots}
    if not wanted:
        return {}, set()
    by_project: dict[str, list[tuple[int, str | None]]] = {}
    for row in links.work_rows(db, None, active_only=True):
        lot = row.get("lot_id")
        if lot is not None and int(lot) in wanted:
            by_project.setdefault(str(row["project_id"]), []).append(
                (int(lot), row.get("milestone")))
    out: dict[int, list[ProjectDate]] = {}
    for project, pairs in by_project.items():
        status = lifecycle.read(db, project)
        milestones = {item["id"]: item for item in status.get("milestones") or ()}
        for lot, ident in pairs:
            ident = ident or status.get("delivery_milestone") or status.get("next_milestone")
            item = milestones.get(ident)
            if not item or item.get("actual") or item.get("initial_target") is None:
                continue
            due = (period_start(item.get("forecast"), zone)
                   or period_start(item.get("initial_target"), zone))
            if due is not None:
                out.setdefault(lot, []).append(ProjectDate(project, str(ident), due))
    linked = {lot for pairs in by_project.values() for lot, _ident in pairs}
    return {lot: tuple(items) for lot, items in out.items()}, linked


def next_prod_request(setting, now: float) -> float | None:
    """La prochaine demande de prod quotidienne, None sans réglage."""
    if setting is None:
        return None
    from . import prod_request
    last, _day = prod_request.slot(setting, now)
    return last + 86400.0 if last <= now else last


def open_p1(db, project: str) -> tuple[int, ...]:
    """Les lots P1 ouverts du projet ; paquets et releases (P1 eux-mêmes) exclus."""
    from . import open_lots_cap
    rows = db.query(
        "SELECT id, branch, title, source FROM work_items"
        " WHERE app = %s AND priority = 1 AND state <> ALL(%s) ORDER BY id",
        (project, list(open_lots_cap.CLOSED_STATES)))
    return tuple(int(row["id"]) for row in rows
                 if not open_lots_cap.is_vehicle(branch=row.get("branch"),
                                                 title=row.get("title"),
                                                 source=row.get("source")))


def gather(db, *, project: str, ready, zone: ZoneInfo, now: float,
           target_red: str = "", prod_setting=None) -> Facts:
    from . import packet_watch, prod_request, work
    ids = [int(lot) for lot in ready]
    since = packet_watch.ready_since(db, ids)
    dates, linked = project_links(db, ids, zone)
    lots = []
    for lot in ids:
        item = work.get(db, lot) or {}
        try:
            events = work.storage.of(db).work.events(lot, limit=100)
        except Exception:  # noqa: BLE001 - sans journal, la source seule
            events = []
        lots.append(ReadyLot(
            lot=lot, priority=int(item.get("priority") or 2),
            human=human_of(dict(item, events=events)),
            due_ts=item.get("due_ts"), ready_ts=since.get(lot),
            projects=dates.get(lot, ()), linked=lot in linked))
    return Facts(ready=tuple(lots), target_red=target_red,
                 incident=prod_request.open_incident(db, project) or "",
                 prod_request_ts=next_prod_request(prod_setting, now), project=project,
                 open_p1=open_p1(db, project))

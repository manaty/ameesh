# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 — effort humain déduit des traces, profil par personne (#7034 §1, §8, §11).

L'effort d'un humain sur un lot n'est jamais saisi : il est déduit de ses
traces rattachées au lot (journal du lot, courrier, messages de séance à
un agent au travail sur le lot). Les traces d'une
personne forment des séances : deux traces séparées de plus de `GAP_S`
ouvrent une nouvelle séance. Le temps entre deux traces d'une même séance
va au lot de la seconde ; la première trace d'une séance compte `LEAD_S`
(le temps de l'écrire). Avec un calendrier (#7029), chaque intervalle est
borné à ses heures de travail ; sans lui, la durée n'est pas bornée et
chaque ligne le dit (`bounded: false`).

Vie privée : le profil d'une personne n'est lu que par elle, ou par le
responsable du projet pour CE projet seulement ; `profile` établit lui-même
qui lit (uid du processus, jamais une session d'agent) et le responsable
(canon) : l'appelant ne fournit ni l'un ni l'autre. Aucune lecture ne rend
plusieurs personnes, ni rang, ni comparaison. Le détail est gardé
`RETENTION_MONTHS` mois glissants, puis agrégé sans le nom (équipe × type ×
mois) et effacé (`purge`). Contrat : docs/design/human-effort.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import pwd
import os
import re
import sys
from typing import Callable, Iterable, Optional

from . import storage
from .storage.human_effort import RETENTION_MONTHS

SCHEMA = "ameesh-human-effort/1"
#: au-delà de cet écart entre deux traces, une nouvelle séance commence
GAP_S = 30 * 60
#: le temps compté pour la première trace d'une séance
LEAD_S = 10 * 60
#: sources lues aujourd'hui, et celles qui ne le sont pas encore (signalées)
SOURCES = ("journal", "mail", "session")
MISSING_SOURCES = ("commits",)
_PERSON_RE = re.compile(r"^human:[^?\s]+$")


class Refused(PermissionError):
    """Lecture refusée : ni la personne, ni le responsable du projet."""


def _person(value) -> Optional[str]:
    text = str(value or "").strip()
    return text if _PERSON_RE.match(text) else None


def _lot(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        lot = int(value)
    except (TypeError, ValueError):
        return None
    return lot if lot > 0 else None


def _ts(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    return ts if math.isfinite(ts) else None


def _day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()


def effort(traces: Iterable[dict], *, calendar=None, gap_s: int = GAP_S,
           lead_s: int = LEAD_S) -> dict:
    """Pur : l'effort par (personne, lot, jour UTC) déduit de `traces`
    (`person`, `lot`, `ts` en epoch s ; `project`, `team`, `lot_type`
    recopiés). `calendar`, s'il est donné, borne chaque intervalle :
    `calendar.working_seconds(person, start_ts, end_ts)`. Rend `rows`
    (triées), `bounded` et `skipped` (traces illisibles, jamais devinées)."""
    if not 0 < lead_s <= gap_s:
        raise ValueError("effort: 0 < lead_s <= gap_s")
    by_person: dict[str, list] = {}
    skipped = 0
    for trace in traces:
        person, lot, ts = (_person(trace.get("person")), _lot(trace.get("lot")),
                           _ts(trace.get("ts")))
        if person is None or lot is None or ts is None:
            skipped += 1
            continue
        by_person.setdefault(person, []).append((ts, lot, trace))
    cells: dict[tuple, dict] = {}
    for person, items in by_person.items():
        items.sort(key=lambda item: (item[0], item[1]))
        previous = None
        for ts, lot, trace in items:
            start = ts - lead_s if previous is None or ts - previous > gap_s else previous
            seconds = ts - start
            if calendar is not None:
                seconds = min(max(float(calendar.working_seconds(person, start, ts)), 0.0),
                              seconds)
            previous = ts
            key = (person, lot, _day(ts))
            cell = cells.get(key)
            if cell is None:
                cell = cells[key] = {
                    "person": person, "lot": lot, "day": key[2],
                    "project": str(trace.get("project") or ""),
                    "team": str(trace.get("team") or ""),
                    "lot_type": str(trace.get("lot_type") or ""),
                    "seconds": 0.0, "traces": 0, "bounded": calendar is not None}
            cell["seconds"] += seconds
            cell["traces"] += 1
    rows = []
    for key in sorted(cells):
        cell = cells[key]
        cell["minutes"] = round(cell.pop("seconds") / 60.0, 1)
        rows.append(cell)
    return {"rows": rows, "bounded": calendar is not None, "skipped": skipped}


def collect(db, *, host_enabled: bool = False, days: Optional[int] = None,
            calendar=None) -> dict:
    """Recalcule le détail depuis les traces et le remplace : les `days`
    derniers jours (et aujourd'hui), ou, sans `days`, depuis la veille du
    dernier jour collecté (tout l'historique conservé au premier passage,
    la reprise après une interruption ensuite). Les traces des `GAP_S`
    précédant le premier jour donnent le contexte d'une séance commencée
    avant minuit.

    Deux interrupteurs, éteints par défaut jusqu'à #9801, tous deux requis :
    celui de l'hôte (`host_enabled`, réglage `human_effort_collection` de la
    configuration déployée, hors de portée des identifiants de la base) et
    celui de la base (`human_effort_settings`). L'un éteint : rien n'est lu
    ni écrit, `enabled` vaut faux."""
    if days is not None and days < 0:
        raise ValueError("collect: days >= 0")
    store = storage.of(db).human_effort
    if not host_enabled or not store.collection_enabled():
        return {"enabled": False, "since_day": None, "written": 0,
                "bounded": calendar is not None, "skipped": 0}
    read = store.traces(days=None if days is None else int(days), margin_s=GAP_S)
    result = effort(read["rows"], calendar=calendar)
    rows = [r for r in result["rows"] if r["day"] >= read["since_day"]]
    written = store.replace(since_day=read["since_day"], rows=rows)
    return {"enabled": True, "since_day": read["since_day"], "written": written,
            "bounded": result["bounded"], "skipped": result["skipped"]}


def purge(db) -> dict:
    """Agrège sans le nom puis efface le détail plus vieux que la conservation."""
    return storage.of(db).human_effort.purge()


def _authorize(person: Optional[str], viewer: Optional[str],
               responsible_of: Callable[[str], Optional[str]],
               project: Optional[str]) -> tuple[str, Optional[str]]:
    """La personne lit tout son profil (ou un projet) ; un autre humain ne le
    lit que pour un `project` dont il est le responsable, restreint à ce
    projet. Tout autre cas lève `Refused`, avant toute lecture : un refus ne
    dit pas si la personne a des données."""
    person, viewer = _person(person), _person(viewer)
    if person is None or viewer is None:
        raise Refused("profile: person and viewer must be human:<id>")
    project = (project or "").strip() or None
    if viewer != person:
        if project is None:
            raise Refused("profile: only the person, or the project's responsible"
                          " for that project (--project)")
        if _person(responsible_of(project)) != viewer:
            raise Refused("profile: %s is not the responsible of project %s"
                          % (viewer, project))
    return person, project


def profile(cfg, db, *, person: Optional[str] = None,
            project: Optional[str] = None) -> dict:
    """Le profil d'effort d'UNE personne (par défaut, celle qui lit).

    Qui lit n'est pas un argument : c'est le compte Unix du processus, et une
    session d'agent est refusée ; le responsable d'un projet vient du canon.
    Voir `_authorize` pour la règle."""
    from . import decisions

    reason = decisions.agent_session_reason(cfg, db)
    if reason:
        raise Refused("profile: refused in an agent session (%s)" % reason)
    viewer = unix_human()
    person, project = _authorize(person or viewer, viewer, canon_responsible(cfg),
                                 project)
    store = storage.of(db).human_effort
    read = store.detail(person=person, project=project)
    lots: dict[int, dict] = {}
    by_type: dict[str, dict] = {}
    total, unbounded = 0.0, 0
    for row in read["rows"]:
        lot = lots.setdefault(row["lot"], {
            "lot": row["lot"], "project": row["project"], "type": row["lot_type"],
            "minutes": 0.0, "traces": 0, "first_day": row["day"], "last_day": row["day"]})
        lot["minutes"] += float(row["minutes"])
        lot["traces"] += int(row["traces"])
        lot["last_day"] = max(lot["last_day"], row["day"])
        kind = by_type.setdefault(row["lot_type"], {"type": row["lot_type"],
                                                    "minutes": 0.0, "lots": set()})
        kind["minutes"] += float(row["minutes"])
        kind["lots"].add(row["lot"])
        total += float(row["minutes"])
        unbounded += 0 if row["bounded"] else 1
    return {
        "schema": SCHEMA,
        "person": person,
        "project": project,
        "total_minutes": round(total, 1),
        # par lot puis par type, dans l'ordre des identifiants : jamais un rang
        "lots": [dict(v, minutes=round(v["minutes"], 1)) for _, v in sorted(lots.items())],
        "types": [{"type": k, "minutes": round(v["minutes"], 1), "lots": len(v["lots"])}
                  for k, v in sorted(by_type.items())],
        "calendar": {"bounded": bool(read["rows"]) and unbounded == 0,
                     "unbounded_days": unbounded,
                     "note": "" if not unbounded else
                     "durations not bounded by a calendar (#7029 absent)"},
        "sources": {"used": list(SOURCES), "missing": list(MISSING_SOURCES)},
        # éteinte jusqu'au déploiement de la frontière SQL (#9801)
        "collection": {"enabled": bool(getattr(cfg, "human_effort_collection", False))
                       and store.collection_enabled()},
        "retention": {"months": RETENTION_MONTHS, "kept_since": read["cutoff"]},
    }


# -- commande -----------------------------------------------------------------
def unix_human() -> str:
    """`human:<compte Unix>` d'après l'uid du processus (pas `$USER`)."""
    return "human:%s" % pwd.getpwuid(os.getuid()).pw_name


def canon_responsible(cfg) -> Callable[[str], Optional[str]]:
    """Le responsable d'un projet : celui de sa fiche Application, dans le
    premier canon qui la déclare ; None (refus) si aucune ou ambiguë."""
    from . import canon as canon_mod

    canons = canon_mod.load_configured(cfg)

    def responsible_of(project: str) -> Optional[str]:
        for loaded in canons:
            app = loaded.application(project)
            if app is not None:
                return loaded.resolve_human(app.responsible)
        return None
    return responsible_of


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh effort",
        description="#9777: human effort deduced from traces (private, 12 months)")
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("profile", help="one person's effort profile (yourself,"
                          " or a person on a project you are responsible of)")
    show.add_argument("--person", help="human:<id> (default: yourself)")
    show.add_argument("--project", help="restrict to one project (required for"
                      " another person)")
    show.add_argument("--json", action="store_true")
    run = sub.add_parser("collect", help="recompute the recent days from the traces")
    run.add_argument("--days", type=int, default=None,
                     help="recompute these last days (default: since the last"
                     " collected day, the whole retention the first time)")
    sub.add_parser("purge", help="aggregate without the name, then erase, the"
                   " detail older than %d months" % RETENTION_MONTHS)
    return parser


def _render(out: dict) -> str:
    lines = ["%s — %s min%s (kept since %s, %d months)" % (
        out["person"], out["total_minutes"],
        " on %s" % out["project"] if out["project"] else "",
        out["retention"]["kept_since"], out["retention"]["months"])]
    for kind in out["types"]:
        lines.append("  %-12s %8.1f min  %d lot(s)" % (kind["type"] or "?",
                                                       kind["minutes"], kind["lots"]))
    for lot in out["lots"]:
        lines.append("  #%-8s %-10s %-12s %8.1f min  %s → %s" % (
            lot["lot"], lot["project"], lot["type"], lot["minutes"],
            lot["first_day"], lot["last_day"]))
    if not out["collection"]["enabled"]:
        lines.append("note: per-person collection is off until #9801 (SQL boundary)")
    if out["calendar"]["note"]:
        lines.append("note: %s" % out["calendar"]["note"])
    lines.append("sources: %s (not yet: %s)" % (", ".join(out["sources"]["used"]),
                                                 ", ".join(out["sources"]["missing"])))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from . import config as config_mod
    from . import db as db_mod
    args = build_parser().parse_args(argv)
    cfg = config_mod.load()
    try:
        db = db_mod.open_db(cfg)
    except db_mod.DbError as exc:
        print("ameesh effort: database unavailable: %s" % exc, file=sys.stderr)
        return 1
    try:
        if args.command == "collect":
            print(json.dumps(collect(db, host_enabled=cfg.human_effort_collection,
                                     days=args.days), sort_keys=True))
            return 0
        if args.command == "purge":
            print(json.dumps(purge(db), sort_keys=True))
            return 0
        try:
            out = profile(cfg, db, person=args.person, project=args.project)
        except Refused as exc:
            print("ameesh effort: %s" % exc, file=sys.stderr)
            return 3
        print(json.dumps(out, sort_keys=True) if args.json else _render(out))
        return 0
    except (db_mod.DbError, ValueError) as exc:
        print("ameesh effort: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10400 (étude #6308, U18) — la passe quotidienne A12 de l'auditeur.

La boucle d'auto-réparation observe des signaux et des alertes, mais aucune
passe ne publiait leur **synthèse** : le rapport U1 (`repair-report`) lit la
fenêtre à la demande, et les alertes sans référence de lot restaient un total
par type, jamais regroupées par cause. Cette passe est l'unité U18 de l'étude
(#6308, révisée par #10381), dans la tranche d'observation seule retenue par
la décision owner #222968 a : elle ne répare rien, n'admet rien, n'ouvre aucun
lot et ne ferme rien.

Ce qu'elle fait, une fois par jour, sous le bail de l'auditeur :

* elle lit le rapport U1 sur une fenêtre UTC fixe (sept jours par défaut) qui
  se termine au dernier minuit UTC complet, puis regroupe les `alert.raised`
  sans référence de lot par clé de cause R2 (#10396) ; une levée sans clé
  (N-1) est groupée par type d'alerte et comptée à part, jamais fondue dans
  un sujet inventé ;
* elle écrit **une synthèse par fenêtre** dans le journal (`repair.sweep`),
  identifiée par la fin de fenêtre : une fenêtre déjà synthétisée n'est jamais
  réécrite, même après une relève du bail. Le curseur est la dernière synthèse
  durable : le nouveau détenteur reprend la fenêtre suivante, sans doublon ;
* la lecture des alertes est **paginée et bornée** (pages ordonnées par `id`,
  nombre de pages plafonné) ; une pagination interrompue est déclarée
  `tronque`, jamais présentée comme un total exact ;
* une source défaillante est **nommée** dans la synthèse (`report`, `alerts`)
  et laisse ses compteurs inconnus : elle ne devient pas un zéro, et la passe
  écrit quand même le constat borné — la panne de la boucle est observable ;
* l'écriture de la synthèse passe par la porte EP4 (`pilot_gesture`, geste
  `sweep`) : une relève, un arrêt ou une expiration du bail entre la lecture
  et l'écriture refuse l'écriture au lieu de laisser l'ancien détenteur
  déposer une synthèse. Le curseur et l'unicité d'effet sont tenus par un
  verrou consultatif et la ligne `ameesh_events` elle-même, sans migration.

`ameesh repair-report` publie la dernière synthèse de sa fenêtre en A12
(`syntheses`, `derniere_synthese_fenetre`, `alertes_sans_lot_par_cle`,
`synthese_sources_defaillantes`) : c'est la livraison utilisée (§5), sans
attendre un tour d'agent. La minuterie `ameesh-repair-sweep` (03:30Z, sous
`role run auditeur`) porte la passe ; un maillage sans auditeur ne l'installe
pas. La commande reste disponible à la main pour un auditeur lié (ou en
`--dry-run`, lecture seule).

Aucune écriture hors journal : pas de `work.add`, pas de `work fingerprint`,
pas de réparation, pas de condition de porte nouvelle.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from typing import Any, Mapping, Sequence

from . import config as config_mod
from . import db as db_mod
from . import repair_report, storage
from . import work as work_mod

SCHEMA = "ameesh-repair-sweep/1"
SYNTHESIS_SCHEMA = "ameesh-repair-synthesis/1"
#: le type d'événement de la synthèse durable (un par fenêtre)
EVENT = "repair.sweep"
#: l'objet stable de la synthèse, pour l'index type/objet/id du journal
OBJECT = "repair-sweep:%s"

#: fenêtre du rapport U1 (sept jours), et borne de rattrapage d'une passe
MAX_DAYS = repair_report.MAX_DAYS
DEFAULT_DAYS = repair_report.DEFAULT_DAYS
DEFAULT_WINDOWS = 3
MAX_WINDOWS = 7

#: pagination bornée des alertes sans lot : au plus 10 000 levées par fenêtre
PAGE = 200
MAX_PAGES = 50

#: le groupe d'une levée qui ne porte ni type ni clé de cause connus
UNKNOWN_KEY = "inconnue"


class SweepError(ValueError):
    """Argument ou fenêtre invalide (rendu en code 2 par la CLI)."""


class SweepRefused(RuntimeError):
    """La passe n'est pas celle de l'auditeur, ou son bail n'est plus vivant."""


def _project(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SweepError("nom de projet attendu")
    project = value.strip()
    if len(project) > 200 or any(ord(c) < 32 for c in project):
        raise SweepError("nom de projet invalide")
    return project


def _instant(value: Any, field_name: str = "instant") -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SweepError("%s illisible : %r" % (field_name, value)) from exc
    if not math.isfinite(number):
        raise SweepError("%s illisible : %r" % (field_name, value))
    return number


def day_end(now: Any) -> float:
    """Le dernier minuit UTC complet (borne de fin exclusive d'une fenêtre)."""
    return math.floor(_instant(now, "instant") / 86400.0) * 86400.0


def window_bounds(end: Any, days: int = DEFAULT_DAYS) -> tuple[float, float]:
    """Bornes `[end - days, end[` d'une synthèse ; `end` est son identité."""
    if isinstance(days, bool) or not isinstance(days, int) or not 0 < days <= MAX_DAYS:
        raise SweepError("--days attend un entier entre 1 et %d" % MAX_DAYS)
    end_ts = _instant(end, "fin de fenêtre")
    return end_ts - days * 86400.0, end_ts


def _number(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _data(row: Mapping[str, Any] | None) -> dict:
    """Le `data` d'un événement (dict en psycopg, texte en psql)."""
    value = (row or {}).get("data")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _counter(report: Mapping[str, Any] | None, ident: str, key: str) -> Any:
    """Un compteur de capacité du rapport U1, ou None s'il n'a pas été lu."""
    for capability in (report or {}).get("capabilities") or ():
        if capability.get("id") == ident:
            return (capability.get("counters") or {}).get(key)
    return None


def signals_without_outcome(report: Mapping[str, Any] | None) -> int | None:
    """Les signaux du journal U5 encore `pending` ou d'issue inconnue.

    Une liste vide de groupes est un zéro mesuré ; un résumé absent reste
    inconnu. Un refus d'enveloppe n'est pas un signal sans issue : il n'est
    pas compté ici.
    """
    groups = _counter(report, "A1", "journal_groupes")
    if groups is None:
        return None
    total = 0
    for group in groups or ():
        if not isinstance(group, Mapping):
            continue
        if group.get("outcome") in ("pending", "unknown"):
            total += _number(group.get("signals")) or 0
    return total


def group_alerts(rows: Sequence[Mapping[str, Any]] | None) -> dict:
    """Groupe les alertes sans lot par clé de cause R2, type en repli.

    Une clé de cause absente (événement N-1) ne s'invente pas : la levée est
    groupée sous le type d'alerte, et `sans_cle_cause` la compte. Un groupe
    dont certaines levées portent une clé et d'autres non est `mixte` ; un
    `total` est toujours le nombre de levées réellement lues, même partiel.
    """
    groups: dict[str, dict] = {}
    sans_cle = 0
    total = 0
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        # la requête filtre déjà `lot IS NULL` ; ce garde-fou évite qu'un
        # appelant distrait compte une alerte rattachée à un lot.
        if row.get("lot") is not None:
            continue
        total += 1
        kind = _text(row.get("alerte"))
        cause = _text(row.get("cle_cause"))
        key = cause or kind or UNKNOWN_KEY
        entry = groups.setdefault(
            key, {"cle": key, "alertes": 0, "avec_cle_cause": 0,
                  "type": kind or None})
        entry["alertes"] += 1
        if cause:
            entry["avec_cle_cause"] += 1
        else:
            sans_cle += 1
    ordered = []
    for entry in groups.values():
        with_cause = entry.pop("avec_cle_cause")
        if with_cause == entry["alertes"]:
            entry["source"] = "cause"
        elif with_cause:
            entry["source"] = "mixte"
        elif entry["type"]:
            entry["source"] = "type"
        else:
            entry["source"] = "inconnue"
        ordered.append(entry)
    ordered.sort(key=lambda item: (-item["alertes"], item["cle"]))
    return {"total": total, "par_cle": ordered,
            "sans_cle_cause": sans_cle}


def _alert_page(db, *, project: str, start: float, end: float, after: int,
                limit: int) -> list[dict]:
    """Une page bornée d'alertes sans lot, ordonnée par `id`.

    L'index partiel `(project, id) WHERE type='alert.raised'` de la
    migration 0557 sert la lecture ; le filtre `lot IS NULL` est appliqué
    dans la requête, jamais après une lecture non bornée.
    """
    return db.query(
        "SELECT id, data->>'alert' AS alerte,"
        " data->>'cause_key' AS cle_cause, data->>'lot' AS lot"
        " FROM ameesh_events"
        " WHERE type='alert.raised' AND project=%s"
        " AND created_at >= to_timestamp(%s)"
        " AND created_at <  to_timestamp(%s)"
        " AND data->>'lot' IS NULL AND id > %s"
        " ORDER BY id LIMIT %s",
        (project, start, end, int(after), int(limit)))


def collect_alerts(db, *, project: str, start: float, end: float,
                   page: int = PAGE, max_pages: int = MAX_PAGES) -> dict:
    """Lit les alertes sans lot par pages bornées et les regroupe.

    S'arrête à la première page incomplète, ou après `max_pages` pages : la
    synthèse dit alors `tronque`, et son total est un plancher explicite.
    """
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 1000:
        raise SweepError("page attend un entier entre 1 et 1000")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
        raise SweepError("max_pages attend un entier positif")
    rows: list[dict] = []
    after = 0
    pages = 0
    last_full = False
    while pages < max_pages:
        batch = _alert_page(db, project=project, start=start, end=end,
                            after=after, limit=page)
        pages += 1
        rows.extend(batch)
        last_full = len(batch) == page
        if not last_full:
            break
        after = int(batch[-1]["id"])
    grouped = group_alerts(rows)
    grouped.update({"pages_lues": pages, "tronque": bool(last_full),
                    "page": page})
    return grouped


def read_report(db, *, project: str, start: float, end: float) -> dict:
    """Le rapport U1 de la fenêtre, à son instant de fin (reproductible).

    `now=end` fige aussi la politique A5, les plans et l'autorité lus à la
    fin de fenêtre : rejouer la même synthèse ne dépend pas de l'heure de la
    passe, et une fenêtre déjà écrite n'est jamais recalculée pour être
    réécrite.
    """
    return repair_report.read(
        db, project=project, now=end,
        start=repair_report.iso_z(start), end=repair_report.iso_z(end))


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _digest_payload(counts: Mapping[str, Any], alerts: Mapping[str, Any] | None,
                    sources: Sequence[str]) -> dict:
    """Le contenu qui décide « changé » : ni l'instant, ni la fenêtre.

    Deux jours consécutifs de mêmes compteurs et de mêmes groupes sont la
    même synthèse ; l'heure de la passe et la borne de fenêtre, qui changent
    toujours, n'entrent donc pas dans le digest.
    """
    if alerts is None:
        alert_part = None
    else:
        alert_part = {"total": alerts.get("total"),
                      "par_cle": alerts.get("par_cle"),
                      "sans_cle_cause": alerts.get("sans_cle_cause"),
                      "tronque": alerts.get("tronque")}
    return {"counts": dict(counts), "alertes_sans_lot": alert_part,
            "sources_defaillantes": list(sources)}


def synthesise(*, project: str, start: float, end: float, at: float,
               report: Mapping[str, Any] | None,
               alerts: Mapping[str, Any] | None,
               report_error: str = "", alerts_error: str = "",
               previous_digest: str | None = None) -> dict:
    """La synthèse bornée d'une fenêtre (pure, sans base).

    Les compteurs sont ceux de U1 ; `alertes_sans_lot` est le regroupement
    par clé. Une source illisible laisse ses compteurs `None` et son nom dans
    `sources_defaillantes` : le constat de panne est lui-même la mesure.
    """
    # #10400 (B de revue) : les deux compteurs d'alertes sont publiés par la
    # capacité A12 du rapport U1 ; la synthèse les lit là, jamais dans A2, pour
    # que le contrat de A12 reste la seule source de ses propres chiffres.
    counts = {
        "alertes_levees": _number(_counter(report, "A12", "alertes_levees")),
        "alertes_sans_reference_lot": _number(
            _counter(report, "A12", "alertes_sans_reference_lot")),
        "signaux_recus": _number(_counter(report, "A1", "signaux_recus")),
        "signaux_occurrences": _number(
            _counter(report, "A1", "signaux_occurrences")),
        "signaux_sans_issue": signals_without_outcome(report),
        "plans_reproduction": _number(
            _counter(report, "A6", "plans_reproduction")),
        "preuves_verification": _number(
            _counter(report, "A8", "preuves_verification")),
        "lots_sans_preuve": _number(_counter(report, "A8", "lots_sans_preuve")),
    }
    sources = []
    reasons = {}
    if report is None:
        sources.append("report")
        reasons["report"] = "lecture en échec" + (
            " (%s)" % report_error if report_error else "")
    if alerts is None:
        sources.append("alerts")
        reasons["alerts"] = "lecture en échec" + (
            " (%s)" % alerts_error if alerts_error else "")
    alert_part = None if alerts is None else {
        "total": alerts.get("total"),
        "par_cle": alerts.get("par_cle"),
        "sans_cle_cause": alerts.get("sans_cle_cause"),
        "pages_lues": alerts.get("pages_lues"),
        "tronque": alerts.get("tronque"),
    }
    body = {
        "schema": SYNTHESIS_SCHEMA,
        "project": project,
        "observation_only": True,
        "effects": "none",
        # l'identité de la fenêtre est sa fin ; elle sert au verrou d'unicité
        "window_end": repair_report.iso_z(end),
        "window": {"start": repair_report.iso_z(start),
                   "end": repair_report.iso_z(end),
                   "days": (end - start) / 86400.0},
        "at": repair_report.iso_z(at),
        "counts": counts,
        "alertes_sans_lot": alert_part,
        "sources_defaillantes": sources,
        "sources_raisons": reasons,
    }
    body["digest"] = _digest(_digest_payload(counts, alerts, sources))
    body["digest_precedent"] = previous_digest
    body["changed"] = previous_digest is None or body["digest"] != previous_digest
    return body


def _object(project: str) -> str:
    return OBJECT % project


def previous_synthesis(db, project: str) -> dict | None:
    """La dernière synthèse durable du projet, ou None (curseur de reprise).

    Lue par l'index type/objet/id du journal, sans borne d'âge : une relève
    du bail repart de la dernière fenêtre écrite, jamais d'un état local. Un
    journal purgé (365 jours) rend None et la passe repart de la fenêtre
    courante, sans réécrire ce qui existe (le verrou d'unicité le vérifie).
    """
    rows = storage.of(db).events.recent_type(EVENT, None, 1,
                                             object=_object(project))
    if not rows:
        return None
    return {"id": rows[0].get("id"), "ts": rows[0].get("ts"),
            "data": _data(rows[0])}


def _window_end(data: Mapping[str, Any] | None) -> float | None:
    """La fin de fenêtre enregistrée dans une synthèse, ou None."""
    value = ((data or {}).get("window") or {}).get("end")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return repair_report.parse_instant(value)
    except repair_report.RepairReportError:
        return None


def _record(db, *, project: str, synthesis: Mapping[str, Any], fence=None) -> dict:
    """Écrit une synthèse, une seule par fenêtre, sous le bail.

    Le verrou consultatif sérialise deux processus du même détenteur (une
    minuterie et une commande manuelle) ; la porte EP4 (`fence.hold`) refuse
    ensuite une relève ou une époque périmée, dans la même transaction que
    l'insertion. La ligne de journal est l'unique effet de la passe.
    """
    window_end = str(synthesis["window_end"])
    key = "repair-sweep:%s:%s" % (project, window_end)
    with db.transaction() as tx:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        found = tx.query(
            "SELECT id, data FROM ameesh_events"
            " WHERE type=%s AND object=%s AND data->>'window_end'=%s"
            " ORDER BY id LIMIT 1",
            (EVENT, _object(project), window_end))
        if found:
            return {"id": int(found[0]["id"]), "created": False,
                    "data": _data(found[0])}
        if fence is not None:
            fence.hold(tx)
        # `events.record` réserve `project` comme argument nommé ; la synthèse
        # le porte aussi comme donnée. L'écriture passe donc par le contrat de
        # stockage, qui accepte le corps complet dans la même transaction.
        event_id = storage.of(tx).events.record(
            EVENT, _object(project), project, dict(synthesis))
    return {"id": int(event_id), "created": True, "data": dict(synthesis)}


def _ends_to_play(cursor: float | None, target: float,
                  max_windows: int) -> list[float]:
    """Les fins de fenêtre à synthétiser, dans l'ordre, bornées.

    Sans curseur (première passe, ou journal purgé), seule la dernière
    fenêtre complète est écrite : on ne reconstitue pas un mois d'historique
    d'un coup. Avec un curseur, on reprend chaque jour manquant, au plus
    `max_windows` : la passe suivante continue, la cible garde son avance.
    """
    if cursor is None:
        return [target]
    if cursor >= target:
        return []
    ends = []
    point = cursor
    while point < target and len(ends) < max_windows:
        point += 86400.0
        if point <= target:
            ends.append(point)
    return ends


def sweep(db, *, project: str = repair_report.DEFAULT_PROJECT,
          now: Any = None, days: int = DEFAULT_DAYS,
          max_windows: int = DEFAULT_WINDOWS, fence=None,
          page: int = PAGE, max_pages: int = MAX_PAGES,
          dry_run: bool = False) -> dict:
    """Joue la passe : lit, regroupe, écrit une synthèse par fenêtre.

    `fence` est la `pilot_gesture.Gate` de l'auditeur (commande de rôle ou
    session liée au runner), tenue seulement au moment de l'écriture, après la
    lecture, dans la transaction de la synthèse ; elle est None en `--dry-run`
    seulement. Une lecture en échec est un constat nommé, pas un arrêt : seule
    une écriture refusée ou impossible fait échouer la passe.
    """
    project = _project(project)
    if isinstance(max_windows, bool) or not isinstance(max_windows, int) \
            or not 1 <= max_windows <= MAX_WINDOWS:
        raise SweepError("max_windows attend un entier entre 1 et %d" % MAX_WINDOWS)
    # #10400 (B de revue) : aucune écriture sans la porte du bail, même par un
    # appelant qui court-circuite la CLI. `--dry-run` est la seule lecture.
    if fence is None and not dry_run:
        raise SweepRefused(
            "repair-sweep refused: writing a synthesis requires the auditor's "
            "lease gate (--dry-run reads without writing)")
    at = _instant(now if now is not None else time.time(), "instant")
    target = day_end(at)
    previous = previous_synthesis(db, project)
    previous_data = (previous or {}).get("data") or {}
    cursor = _window_end(previous_data)
    ends = _ends_to_play(cursor, target, max_windows)
    if not ends:
        return {"schema": SCHEMA, "project": project, "at": repair_report.iso_z(at),
                "decision": "current", "curseur": (repair_report.iso_z(cursor)
                                                   if cursor is not None else None),
                "curseur_avant": (repair_report.iso_z(cursor)
                                  if cursor is not None else None),
                "windows": [], "syntheses_ecrites": 0, "dry_run": dry_run}
    previous_digest = previous_data.get("digest")
    results = []
    cursor_after = cursor
    for end in ends:
        start, end = window_bounds(end, days)
        report = None
        alerts = None
        report_error = alerts_error = ""
        try:
            report = read_report(db, project=project, start=start, end=end)
        except Exception as exc:  # noqa: BLE001 - une source en échec est nommée
            report_error = type(exc).__name__
        try:
            alerts = collect_alerts(db, project=project, start=start, end=end,
                                    page=page, max_pages=max_pages)
        except Exception as exc:  # noqa: BLE001 - une source en échec est nommée
            alerts_error = type(exc).__name__
        body = synthesise(project=project, start=start, end=end, at=at,
                          report=report, alerts=alerts,
                          report_error=report_error, alerts_error=alerts_error,
                          previous_digest=previous_digest)
        item = {"window_end": body["window_end"], "digest": body["digest"],
                "changed": body["changed"], "created": False,
                "sources_defaillantes": list(body["sources_defaillantes"])}
        if dry_run:
            item["dry_run"] = True
            results.append(item)
            previous_digest = body["digest"]
            cursor_after = end
            continue
        recorded = _record(db, project=project, synthesis=body, fence=fence)
        recorded_data = recorded.get("data") or body
        item.update({"created": bool(recorded.get("created")),
                     "event_id": recorded.get("id"),
                     "digest": recorded_data.get("digest"),
                     "changed": recorded_data.get("changed"),
                     "sources_defaillantes": list(
                         recorded_data.get("sources_defaillantes") or [])})
        results.append(item)
        previous_digest = recorded_data.get("digest")
        cursor_after = end
    written = sum(1 for item in results if item.get("created"))
    decision = ("dry-run" if dry_run else
                "written" if written else "current")
    return {"schema": SCHEMA, "project": project, "at": repair_report.iso_z(at),
            "decision": decision,
            "curseur": (repair_report.iso_z(cursor_after)
                         if cursor_after is not None else None),
            "curseur_avant": (repair_report.iso_z(cursor)
                              if cursor is not None else None),
            "windows": results, "syntheses_ecrites": written,
            "dry_run": dry_run}


# -- CLI ---------------------------------------------------------------------

def _fence(cfg, db, *, dry_run: bool):
    """La porte de la passe : le bail vivant de l'auditeur, toujours.

    Toute écriture passe par `pilot_gesture.gate` : une commande de rôle
    (`AMEESH_ROLE` posé par `ameesh role run`) présente son époque, et une
    session d'auditeur liée au runner présente la sienne. Le `Gate.hold` de
    l'écriture renouvelle et vérifie le bail dans la transaction de la
    synthèse : une session liée n'écrit donc pas « hors porte », une relève
    pendant la lecture refuse l'écriture comme pour une minuterie. Sans bail
    lisible (humain, agent non élu, identité seulement annoncée), l'écriture
    est refusée ; `--dry-run` ne lit que, sans autorité.
    """
    from . import pilot_gesture

    if dry_run:
        return None
    try:
        fence = pilot_gesture.gate(cfg, db, "sweep", "repair-sweep")
    except pilot_gesture.GestureRefused as exc:
        raise SweepRefused(str(exc)) from exc
    if fence is None:
        raise SweepRefused(
            "repair-sweep refused: the daily A12 pass writes only under the "
            "elected audit role's live lease (`ameesh role run <role>`, or its "
            "runner-bound session); --dry-run reads without writing")
    if not work_mod.is_auditor(cfg, db, fence.agent):
        raise SweepRefused(
            "repair-sweep refused: %s is not the auditor; the daily A12 "
            "pass is the auditor's" % fence.agent)
    return fence


def format_text(result: Mapping[str, Any]) -> str:
    """La passe lisible : décision, fenêtres, sources en échec."""
    lines = [
        "Passe A12 — %s — %s — %s"
        % (result.get("project"), result.get("decision"),
           result.get("at")),
        "  curseur %s · %s synthèse(s) écrite(s)"
        % (result.get("curseur") or "aucun",
           result.get("syntheses_ecrites")),
    ]
    for item in result.get("windows") or ():
        lines.append(
            "  fenêtre fin %s · %s · changée=%s · sources=%s"
            % (item.get("window_end"),
               "écrite" if item.get("created") else
               "déjà écrite" if not item.get("dry_run") else "dry-run",
               "oui" if item.get("changed") else "non",
               ",".join(item.get("sources_defaillantes") or ()) or "aucune"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh repair-sweep",
        description="Passe quotidienne A12 du rôle d'audit élu : synthèse du "
                    "rapport U1 et alertes sans lot groupées par clé de cause "
                    "R2, une synthèse par fenêtre, sous le bail. Observation "
                    "seule.")
    parser.add_argument("--project", default=repair_report.DEFAULT_PROJECT,
                        help="projet lu (défaut : %s)"
                        % repair_report.DEFAULT_PROJECT)
    parser.add_argument("--at", help="instant ISO 8601 de la passe (UTC)")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help="largeur de la fenêtre du rapport (défaut : %d)"
                        % DEFAULT_DAYS)
    parser.add_argument("--max-windows", type=int, default=DEFAULT_WINDOWS,
                        help="nombre de fenêtres rattrapées par passe "
                        "(défaut : %d, plafond : %d)"
                        % (DEFAULT_WINDOWS, MAX_WINDOWS))
    parser.add_argument("--dry-run", action="store_true",
                        help="lit et construit la synthèse sans écrire")
    parser.add_argument("--json", action="store_true",
                        help="sortie JSON (ameesh-repair-sweep/1)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        project = _project(args.project)
        if args.at:
            now = repair_report.parse_instant(args.at)
        else:
            now = time.time()
        if args.days <= 0 or args.days > MAX_DAYS:
            raise SweepError("--days attend un entier entre 1 et %d" % MAX_DAYS)
        if not 1 <= args.max_windows <= MAX_WINDOWS:
            raise SweepError("--max-windows attend un entier entre 1 et %d"
                             % MAX_WINDOWS)
    except (SweepError, repair_report.RepairReportError) as exc:
        print("ameesh repair-sweep: error: %s" % exc, file=sys.stderr)
        return 2
    try:
        cfg = config_mod.load()
        db = db_mod.connect(cfg)
    except Exception as exc:  # noqa: BLE001 - pas de base, pas de passe
        print("ameesh repair-sweep: %s" % exc, file=sys.stderr)
        return 1
    try:
        db_mod.require_schema(db, defer=True)
        fence = _fence(cfg, db, dry_run=args.dry_run)
        result = sweep(db, project=project, now=now, days=args.days,
                       max_windows=args.max_windows, fence=fence,
                       dry_run=args.dry_run)
        if args.json:
            print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        else:
            print(format_text(result))
        return 0
    except (SweepError, SweepRefused) as exc:
        print("ameesh repair-sweep: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - une passe en échec sort en 1
        print("ameesh repair-sweep: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()

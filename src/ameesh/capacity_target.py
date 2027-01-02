# SPDX-License-Identifier: AGPL-3.0-only
"""#11710 — la plus petite capacité qui tient les dates acceptées des Project.

Cadrage mesh-design du 02/01/2027 (#277122) :

1. la date acceptée est la cible acceptée (`accept-target`, champ
   `initial_target`) du jalon de livraison de chaque Project ; elle est
   comparée à la p80 prévue de ce même jalon par `capacity_plan`, au jour
   local du jalon ; sans jalon de livraison, le `target` de la fiche Project
   sert de repli et le motif le dit ;
2. « suites » = la capacité de CI complète (les hôtes `ameesh-ci` et leurs
   places de runners), tenue à part des hôtes d'agents ;
3. la cible retient d'abord la gouvernance, puis les autres hôtes d'agents,
   puis le burst en dernier (même ordre que le placement, ``host_priority``) ;
   elle ne contient aucun lot inventé ;
4. la sortie est un document `ameesh-capacity-target/1` et un événement
   `capacity.target` est écrit à chaque changement de la cible.

Une capacité maximale qui ne tient pas une date acceptée n'est jamais
abaissée : elle est déclarée `over-capacity` (l'alerte owner est #11705).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import sys
import time
from typing import Mapping

from . import capacity_plan, host_priority

SCHEMA = "ameesh-capacity-target/1"
EVENT = "capacity.target"
OBJECT = "capacity-target"
#: seuil de sous-utilisation d'un compte (même lecture que L94, #277122/4)
DEFAULT_ACCOUNT_USED_PCT = 50.0


class TargetError(ValueError):
    """Refus lisible de la commande de capacité cible."""


# -- lecture des entrées ------------------------------------------------------

def _slots(value, name="host"):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _normal_hosts(hosts) -> list[dict]:
    """Normalise `hosts` (`[{"name", "slots"}]`, `{name: slots}` ou noms)."""
    rows = []
    if isinstance(hosts, Mapping):
        hosts = [{"name": name, "slots": slots}
                 for name, slots in hosts.items()]
    for item in hosts or ():
        if isinstance(item, str):
            row = {"name": item, "slots": 0}
        elif isinstance(item, Mapping):
            row = dict(item)
            row["name"] = str(row.get("name") or "")
            row["slots"] = _slots(row.get("slots"), row["name"] or "host")
        else:
            continue
        if not row["name"]:
            continue
        rows.append(row)
    # un hôte cité deux fois garde la plus grande capacité déclarée
    merged: dict[str, dict] = {}
    for row in rows:
        current = merged.get(row["name"])
        if current is None:
            merged[row["name"]] = row
            continue
        current["slots"] = max(current["slots"], row["slots"])
        for key, value in row.items():
            current.setdefault(key, value)
    return list(merged.values())


def _tier(name: str, governance, burst) -> str:
    if name in governance:
        return "governance"
    if name in burst:
        return "burst"
    return "default"


def _runner_host(row: Mapping) -> str:
    """Host of a measured CI runner: `<host>-<slot>` (convention #8031)."""
    name = str(row.get("name") or "").strip()
    head, sep, tail = name.rpartition("-")
    if sep and head and tail.isdigit():
        return head
    labels = row.get("labels")
    if isinstance(labels, (list, tuple)) and labels:
        for label in labels:
            text = str(label).strip()
            if text.lower().startswith("ameesh-ci") and "-" in text:
                head, _sep, tail = text.rpartition("-")
                if head and tail.isdigit():
                    return head
    return name


def _active_agents(rows) -> dict[str, dict[tuple[str, str], int]]:
    """{host: {(harness, account): nombre d'agents actifs placés}}."""
    out: dict[str, dict[tuple[str, str], int]] = defaultdict(
        lambda: defaultdict(int))
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("retired_ts") is not None or row.get("ephemeral"):
            continue
        if str(row.get("status") or "").strip().lower() == "stopped":
            continue
        host = str(row.get("host") or "").strip()
        if not host:
            continue
        harness = str(row.get("session_harness") or row.get("harness")
                      or "unknown").strip().lower()
        account = str(row.get("session_account") or row.get("account")
                      or "").strip()
        out[host][(harness, account)] += 1
    return out


def _account_rows(gauges, threshold: float) -> list[dict]:
    """Taux d'utilisation par compte depuis les dernières jauges."""
    if not gauges:
        return []
    items = gauges.items() if isinstance(gauges, Mapping) else gauges
    out = []
    for key, values in items:
        if isinstance(key, (tuple, list)) and len(key) == 2:
            harness, account = str(key[0] or ""), str(key[1] or "")
        else:
            harness, account = str(key or ""), ""
        entries = list(values) if isinstance(values, (list, tuple)) else [values]
        used = []
        for entry in entries:
            gauge = entry[0] if isinstance(entry, (tuple, list)) and entry \
                else entry
            value = getattr(gauge, "used", None)
            if value is None and isinstance(gauge, Mapping):
                value = gauge.get("used")
            try:
                used.append(float(value))
            except (TypeError, ValueError):
                continue
        if not used:
            continue
        peak = max(used)
        rate = max(0.0, min(1.0, peak / 100.0))
        row = {"harness": harness, "account": account,
               "windows": len(used), "max_used_pct": round(peak, 1),
               "utilisation": {"rate": round(rate, 4),
                               "used_pct": round(peak, 1)}}
        if peak < threshold:
            row["underused"] = True
            row["reason"] = (
                "compte sous-utilisé : fenêtre la plus chargée à %.0f %% "
                "(seuil %.0f %%)" % (peak, threshold))
        out.append(row)
    out.sort(key=lambda row: (row["harness"], row["account"]))
    return out


def _ci_section(runners, threshold: float) -> tuple[list[dict], dict]:
    """Lignes de runners et synthèse par hôte de CI (capacité à part)."""
    rows, by_host = [], defaultdict(list)
    for runner in runners or ():
        if not isinstance(runner, Mapping):
            continue
        name = str(runner.get("name") or "").strip()
        host = _runner_host(runner)
        labels = runner.get("labels")
        if isinstance(labels, str):
            labels = [part.strip() for part in labels.split(",") if part.strip()]
        elif not isinstance(labels, (list, tuple)):
            labels = []
        row = {"host": host, "name": name,
               "online": bool(runner.get("online")),
               "busy": bool(runner.get("busy")),
               "labels": [str(label) for label in labels]}
        rows.append(row)
        by_host[host].append(row)
    rows.sort(key=lambda row: (row["host"], row["name"]))
    hosts = []
    for host in sorted(by_host):
        group = by_host[host]
        places = len(group)
        online = sum(1 for row in group if row["online"])
        busy = sum(1 for row in group if row["busy"])
        rate = round(busy / places, 4) if places else None
        entry = {"host": host, "places": places, "online": online,
                 "busy": busy,
                 "utilisation": {"rate": rate, "used": busy,
                                 "capacity": places,
                                 "online": online}}
        if busy < places:
            entry["underused"] = True
            entry["reason"] = (
                "%d place(s) de runner sur %d sans job en cours%s"
                % (places - busy, places,
                   "" if online == places else
                   " (%d hors ligne)" % (places - online)))
        hosts.append(entry)
    summary = {"hosts": hosts, "runners": len(rows),
               "online": sum(1 for row in rows if row["online"]),
               "busy": sum(1 for row in rows if row["busy"])}
    return rows, summary


# -- p80 et cible -------------------------------------------------------------

def _roadmap_entries(project: str, snapshot: Mapping, forecast: Mapping):
    roadmap = snapshot.get("roadmap")
    constraint, note = capacity_plan.roadmap_constraint(roadmap)
    delivery = (roadmap or {}).get("delivery_milestone") \
        if isinstance(roadmap, Mapping) else None
    milestones = {str(row.get("id")): row for row in
                  forecast.get("milestones") or () if isinstance(row, Mapping)}
    portfolio = forecast.get("portfolio")
    ident = str(constraint.get("milestone")) if constraint else None
    source = milestones.get(ident) if ident else None
    if source is None and constraint is not None and (
            ident == delivery or delivery is None):
        source = portfolio
    if constraint is None and source is None:
        source = portfolio
    p80 = ((source or {}).get("p80") or {}).get("date")
    target = constraint.get("target") if constraint else None
    holds = None if constraint is None else (
        bool(p80) and capacity_plan.target_holds(p80, target))
    entry = {
        "project": project,
        "milestone": ident if ident is not None else "portfolio",
        "p80": p80,
        "target": target,
        "source": constraint.get("source") if constraint else None,
        "holds": holds,
        "reason": note,
    }
    return constraint, delivery, entry


def _saved_roadmap_entries(project: str, forecast: Mapping):
    """p80 d'un Project depuis une prévision enregistrée (#11710).

    Le dernier événement `capacity.plan` porte déjà le calcul de la cible ;
    la passe `capacity.target` relit ce résultat au lieu de refaire le
    forecast à chaque tour (la boucle résidente d'AG2 ne consomme pas de CPU
    pour recalculer des dates inchangées).
    """
    target_info = forecast.get("capacity_target")
    target_info = target_info if isinstance(target_info, Mapping) else {}
    accepted = [row for row in target_info.get("accepted") or ()
                if isinstance(row, Mapping)]
    constraint = dict(accepted[0]) if accepted else None
    milestones = {str(row.get("id")): row for row in
                  forecast.get("milestones") or ()
                  if isinstance(row, Mapping)}
    portfolio = forecast.get("portfolio")
    ident = str(constraint.get("milestone")) if constraint else None
    source = milestones.get(ident) if ident else None
    if source is None:
        source = portfolio
    p80 = ((source or {}).get("p80") or {}).get("date")
    target = constraint.get("target") if constraint else None
    holds = None if constraint is None else (
        bool(p80) and capacity_plan.target_holds(p80, target))
    note = ""
    if constraint is None:
        note = (str(target_info.get("reason") or "")
                if target_info.get("status") == "no-accepted-date" else
                "no accepted delivery target and no usable card target")
    elif constraint.get("source") == "card":
        value = (target or {}).get("value") or (target or {}).get("end") or "?"
        note = ("delivery milestone missing an accepted target: "
                "card target %s used" % value)
    entry = {
        "project": project,
        "milestone": ident if ident is not None else "portfolio",
        "p80": p80,
        "target": target,
        "source": constraint.get("source") if constraint else None,
        "holds": holds,
        "reason": note,
    }
    return constraint, entry


def _prefix_holds(entries, names: list[str]) -> bool:
    """La capacité restreinte à `names` tient-elle tous les jalons datés ?"""
    wanted = set(names)
    for entry in entries:
        constraint = entry.get("constraint")
        if constraint is None:
            continue
        snapshot = deepcopy(entry["snapshot"])
        hosts = [host for host in snapshot.get("hosts") or ()
                 if isinstance(host, dict) and host.get("name") in wanted]
        order = {name: index for index, name in enumerate(names)}
        hosts.sort(key=lambda host: order.get(str(host.get("name")), len(names)))
        snapshot["hosts"] = hosts
        try:
            p50 = capacity_plan._compute(snapshot, "p50")
            p80 = capacity_plan._compute(snapshot, "p80")
        except capacity_plan.PlanningError:
            return False
        milestones, portfolio = capacity_plan._milestone_forecast(
            snapshot, {row["id"]: row for row in p50["lots"]},
            {row["id"]: row for row in p80["lots"]},
            capacity_plan._calendars(snapshot.get("members")))
        late = capacity_plan._late_milestones(
            [constraint], entry.get("delivery"), milestones, portfolio)
        if late:
            return False
    return True


def _fingerprint(report: Mapping) -> str:
    """Empreinte de la cible : ressources retenues, p80 et motif.

    L'utilisation instantanée (charge des hôtes, jobs CI en cours, agents
    placés) change sans que la cible change : elle n'entre pas dans
    l'empreinte d'un événement `capacity.target`.
    """
    value = {
        "schema": report.get("schema"),
        "status": report.get("status"),
        "found": report.get("found"),
        "hosts": [{"name": row.get("name"), "tier": row.get("tier"),
                   "slots": row.get("slots")}
                  for row in report.get("hosts") or ()],
        "agents": report.get("agents"),
        "ci_runners": [{"host": row.get("host"), "name": row.get("name")}
                       for row in report.get("ci_runners") or ()],
        "p80": report.get("p80"),
        "reason": report.get("reason"),
        "errors": report.get("errors"),
    }
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def evaluate(projects, *, hosts=(), agent_rows=(), ci_runners=(), gauges=None,
             governance=(), burst=(), loads=None, errors=(), now=None) -> dict:
    """Construit le document `ameesh-capacity-target/1` sans mutation.

    `projects` est une liste de `{project, snapshot, forecast?}` (ou un
    mapping `{project: snapshot}`) ; `hosts` donne les hôtes déclarés et
    leurs places d'agents (l'ordre final est gouvernance, autres, burst, à
    charge égale par `host_priority`) ; les runners de CI restent à part.
    """
    if isinstance(projects, Mapping):
        projects = [{"project": project, "snapshot": snapshot}
                    for project, snapshot in projects.items()]
    host_rows = _normal_hosts(hosts)
    governance = {str(name) for name in governance or () if name}
    burst = {str(name) for name in burst or () if name}
    loads = dict(loads or {})
    key = host_priority.ranker(governance=governance, burst=burst, loads=loads)
    host_rows.sort(key=lambda row: key(row["name"]))
    host_names = [row["name"] for row in host_rows]

    entries = []
    for item in projects or ():
        if not isinstance(item, Mapping):
            continue
        project = str(item.get("project") or "")
        if not project:
            continue
        snapshot = item.get("snapshot")
        forecast = item.get("forecast")
        if isinstance(snapshot, Mapping):
            if not isinstance(forecast, Mapping):
                forecast = capacity_plan.forecast(deepcopy(snapshot))
            constraint, delivery, p80_entry = _roadmap_entries(
                project, snapshot, forecast)
            entries.append({
                "project": project, "snapshot": snapshot,
                "forecast": forecast, "constraint": constraint,
                "delivery": delivery, "p80": p80_entry,
                "saved_required": None, "saved_over": False})
        elif isinstance(forecast, Mapping) and isinstance(
                forecast.get("capacity_target"), Mapping):
            constraint, p80_entry = _saved_roadmap_entries(project, forecast)
            target_info = forecast.get("capacity_target") or {}
            required = None
            if target_info.get("status") == "found":
                required = [
                    str(row.get("name"))
                    for row in ((target_info.get("target") or {}).get("hosts")
                                or ()) if isinstance(row, Mapping)
                    and row.get("name")]
            entries.append({
                "project": project, "snapshot": None,
                "forecast": forecast, "constraint": constraint,
                "delivery": None, "p80": p80_entry,
                "saved_required": required,
                "saved_over": target_info.get("status") == "over-capacity"})

    notes = []
    for entry in entries:
        note = entry["p80"].get("reason")
        if note:
            notes.append("%s: %s" % (entry["project"], note))
    constrained = [entry for entry in entries
                   if entry.get("constraint") is not None]
    if not entries:
        status, found, retained = "no-projects", False, host_rows
        reason = "aucun projet de capacité configuré"
    elif not constrained:
        status, found, retained = "no-accepted-date", False, host_rows
        reason = ("aucune date de livraison acceptée: "
                  + ("; ".join(notes) if notes else
                     "ni accept-target ni target de fiche"))
    else:
        chosen = None
        too_big = any(entry.get("saved_over") for entry in constrained)
        for size in range(1, len(host_names) + 1):
            if too_big:
                break
            names = host_names[:size]
            wanted = set(names)
            holds = True
            for entry in constrained:
                if entry.get("snapshot") is not None:
                    if not _prefix_holds([entry], names):
                        holds = False
                        break
                elif not set(entry.get("saved_required") or ()) <= wanted:
                    holds = False
                    break
            if holds:
                chosen = names
                break
        if chosen is not None:
            status, found = "found", True
            by_name = {row["name"]: row for row in host_rows}
            retained = [by_name[name] for name in chosen]
            reason = ("plus petite capacité déclarée qui tient les dates "
                      "acceptées (%d hôte(s), %d place(s) d'agent)"
                      % (len(retained),
                         sum(_slots(row.get("slots")) for row in retained)))
            if notes:
                reason += "; " + "; ".join(notes)
        else:
            status, found, retained = "over-capacity", False, host_rows
            late = []
            for entry in constrained:
                if entry["p80"].get("holds") is False:
                    p80 = entry["p80"]
                    late.append("%s/%s p80 %s > cible %s" % (
                        entry["project"], p80["milestone"],
                        p80.get("p80") or "non datée",
                        (p80.get("target") or {}).get("value")
                        or (p80.get("target") or {}).get("end")
                        or "?"))
            reason = ("la capacité maximale déclarée ne tient pas les dates "
                      "acceptées"
                      + (": " + "; ".join(late) if late else ""))
            if notes:
                reason += "; " + "; ".join(notes)
    if errors:
        extra = "; ".join(str(error) for error in errors)
        reason = (reason + "; " if reason else "") + extra

    agents_by_host = _active_agents(agent_rows)
    hosts_out = []
    under = []
    for row in retained:
        name = row["name"]
        slots = _slots(row.get("slots"))
        placed = agents_by_host.get(name, {})
        used = sum(placed.values())
        places = [{"harness": harness, "account": account, "assigned": count}
                  for (harness, account), count in sorted(placed.items())]
        rate = round(used / slots, 4) if slots else None
        entry = {"name": name, "tier": _tier(name, governance, burst),
                 "slots": slots, "agent_places": places,
                 "utilisation": {"used": used, "capacity": slots,
                                 "rate": rate}}
        if slots and used < slots:
            entry["underused"] = True
            reason_under = ("%d place(s) d'agent libre(s) sur %d sur l'hôte "
                            "retenu %s" % (slots - used, slots, name))
            entry["reason"] = reason_under
            under.append({"resource": "host:" + name, "kind": "host",
                          "used": used, "capacity": slots, "rate": rate,
                          "reason": reason_under})
        hosts_out.append(entry)

    runner_rows, ci_summary = _ci_section(ci_runners,
                                          DEFAULT_ACCOUNT_USED_PCT)
    for ci_host in ci_summary.get("hosts") or ():
        if ci_host.get("underused"):
            under.append({
                "resource": "ci:" + str(ci_host.get("host")),
                "kind": "ci_runners",
                "used": ci_host.get("busy"),
                "capacity": ci_host.get("places"),
                "rate": (ci_host.get("utilisation") or {}).get("rate"),
                "reason": ci_host.get("reason")})

    accounts = _account_rows(gauges, DEFAULT_ACCOUNT_USED_PCT)
    for account in accounts:
        if account.get("underused"):
            under.append({
                "resource": "account:%s/%s" % (account["harness"],
                                               account["account"] or "default"),
                "kind": "account",
                "used": account.get("max_used_pct"),
                "capacity": 100,
                "rate": (account.get("utilisation") or {}).get("rate"),
                "reason": account.get("reason")})

    p80 = {entry["project"]: dict(entry["p80"]) for entry in entries}
    report = {
        "schema": SCHEMA,
        "now": now,
        "status": status,
        "found": found,
        "hosts": hosts_out,
        "agents": sum(row["slots"] for row in hosts_out),
        "ci_runners": runner_rows,
        "ci": ci_summary,
        "projects": [dict(entry["p80"]) for entry in entries],
        "p80": p80,
        "reason": reason,
        "under_utilisation": under,
        "accounts": accounts,
        "errors": list(errors),
    }
    report["fingerprint"] = _fingerprint(report)
    return report


# -- collecte live ------------------------------------------------------------

def _canons(cfg):
    try:
        from . import canon
        return list(canon.load_configured(cfg) or ())
    except Exception:  # noqa: BLE001 - un canon illisible ne casse pas la cible
        return []


def _listing(db):
    try:
        from . import storage
        return list(storage.of(db).operations.listing() or ())
    except Exception:  # noqa: BLE001 - registre illisible: aucune place placée
        return []


def _ci_runners(db):
    try:
        from . import storage
        return list(storage.of(db).ci.all_runners() or ())
    except Exception:  # noqa: BLE001 - relevé CI illisible: aucun runner inventé
        return []


def _gauges(db, now):
    try:
        from . import sous_utilisation
        return sous_utilisation.latest_account_gauges(db, now)
    except Exception:  # noqa: BLE001 - jauges illisibles: aucun compte déclaré
        return {}


def build(cfg, db, *, now, canons=None, listing=None, ci_runners=None,
          gauges=None, use_saved=False) -> dict:
    """Lit les projets configurés et assemble la cible (lecture seule).

    Avec `use_saved`, la passe des alertes relit les prévisions déjà
    checkpointées par `capacity_replan.tick` (qui vient de tourner sur les
    mêmes entrées) au lieu de refaire chaque forecast ; un projet sans
    prévision enregistrée retombe sur la lecture live. La commande
    `ameesh capacity target` lit toujours l'état live.
    """
    planning = getattr(cfg, "project_planning", {}) or {}
    projects, errors = [], []
    if isinstance(planning, Mapping):
        for project, entry in sorted(planning.items()):
            if not isinstance(entry, Mapping) or not entry.get("capacity_plan"):
                continue
            try:
                path = Path(entry["capacity_plan"]).expanduser()
                settings = json.loads(path.read_text())
                from . import capacity_replan
                if use_saved:
                    previous = capacity_replan.latest(db, project)
                    saved = (previous or {}).get("forecast")
                    if isinstance(saved, Mapping) and isinstance(
                            saved.get("capacity_target"), Mapping):
                        projects.append({
                            "project": project, "forecast": saved,
                            "hosts": settings.get("hosts") or ()})
                        continue
                snapshot = capacity_replan.live_snapshot(
                    db, project, settings, now, cfg)
                forecast = capacity_plan.forecast(deepcopy(snapshot))
                projects.append({"project": project, "snapshot": snapshot,
                                 "forecast": forecast})
            except Exception as exc:  # noqa: BLE001 - un projet fautif n'arrête pas les autres
                errors.append("capacité cible %s: %s" % (project, exc))
    else:
        errors.append("capacité cible: project_planning doit être un objet")
    if canons is None:
        canons = _canons(cfg)
    if listing is None:
        listing = _listing(db)
    if ci_runners is None:
        ci_runners = _ci_runners(db)
    if gauges is None:
        gauges = _gauges(db, now)
    host_names: list[str] = []
    slots: dict[str, int] = {}
    for item in projects:
        hosts = (item["snapshot"].get("hosts")
                 if isinstance(item.get("snapshot"), Mapping)
                 else item.get("hosts") or ())
        for host in hosts or ():
            if not isinstance(host, Mapping):
                continue
            name = str(host.get("name") or "").strip()
            if not name:
                continue
            if name not in slots:
                host_names.append(name)
            slots[name] = max(slots.get(name, 0), _slots(host.get("slots")))
    from . import host_priority as priority_mod
    placement = priority_mod.priority(
        None, db=db, cfg=cfg, canons=canons, listing=listing,
        hosts=host_names, now=now)
    hosts = [{"name": name, "slots": slots.get(name, 0)}
             for name in host_names]
    return evaluate(
        projects, hosts=hosts, agent_rows=listing, ci_runners=ci_runners,
        gauges=gauges, governance=placement["governance"],
        burst=placement["burst"], loads=placement["loads"],
        errors=errors, now=now)


def tick(cfg, db, *, now, dry_run=False, log=lambda message: None):
    """Checkpoint `capacity.target` when the target itself changed."""
    if dry_run:
        return
    planning = getattr(cfg, "project_planning", {}) or {}
    if not isinstance(planning, Mapping) or not any(
            isinstance(entry, Mapping) and entry.get("capacity_plan")
            for entry in planning.values()):
        return
    try:
        report = build(cfg, db, now=now, use_saved=True)
    except Exception as exc:  # noqa: BLE001 - la passe des alertes continue
        log("capacity target: %s" % exc)
        return
    if not report.get("projects") and report.get("errors"):
        for error in report["errors"]:
            log(error)
        return
    try:
        from . import storage
        previous = storage.of(db).events.recent_type(
            EVENT, None, 1, object=OBJECT)
    except Exception as exc:  # noqa: BLE001 - doute: pas de nouvel événement
        log("capacity target: journal illisible (%s)" % exc)
        return
    if previous and (previous[0].get("data") or {}).get("fingerprint") == \
            report.get("fingerprint"):
        return
    try:
        from . import storage
        storage.of(db).events.record(EVENT, OBJECT, None, report)
    except Exception as exc:  # noqa: BLE001 - ne casse pas la passe
        log("capacity target: enregistrement impossible (%s)" % exc)


# -- commande -----------------------------------------------------------------

def format_text(report: Mapping) -> str:
    lines = ["capacité cible: %s (%s)" % (report.get("status"),
                                          report.get("reason") or "")]
    hosts = ", ".join(
        "%s[%s,%d]" % (row["name"], row["tier"], row["slots"])
        for row in report.get("hosts") or ())
    lines.append("hôtes retenus: %s ; places d'agents: %s"
                 % (hosts or "aucun", report.get("agents")))
    ci = report.get("ci") or {}
    lines.append("runners CI: %s (en ligne %s, occupés %s)" % (
        ci.get("runners"), ci.get("online"), ci.get("busy")))
    for project, row in sorted((report.get("p80") or {}).items()):
        target = row.get("target") or {}
        value = target.get("value") or target.get("end") or "-"
        lines.append("  %s/%s: p80 %s, cible %s (%s)%s" % (
            project, row.get("milestone"), row.get("p80") or "non datée",
            value, row.get("source") or "-",
            "" if row.get("holds") is None else
            (" — tenue" if row.get("holds") else " — DÉPASSÉE")))
    for row in report.get("under_utilisation") or ():
        lines.append("  sous-utilisation: %s — %s"
                     % (row.get("resource"), row.get("reason")))
    for error in report.get("errors") or ():
        lines.append("  erreur: %s" % error)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh capacity",
        description="capacité cible (#11710) : hôtes, places d'agents et CI")
    sub = parser.add_subparsers(dest="command")
    target = sub.add_parser(
        "target", help="plus petite capacité qui tient les dates acceptées")
    target.add_argument("--json", action="store_true",
                       help="sortie %s" % SCHEMA)
    target.add_argument("--now", type=float, default=None,
                       help="instant de la lecture (epoch, défaut: maintenant)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.command != "target":
        parser.print_help(sys.stderr)
        return 2
    from . import config as config_mod
    from . import db as db_mod
    try:
        cfg = config_mod.load()
        db = db_mod.connect(cfg)
    except Exception as exc:  # noqa: BLE001
        print("ameesh capacity target: %s" % exc, file=sys.stderr)
        return 1
    try:
        db_mod.require_schema(db, defer=True)
        now = time.time() if args.now is None else float(args.now)
        report = build(cfg, db, now=now)
        if args.json:
            print(json.dumps(report, sort_keys=True, ensure_ascii=False))
        else:
            print(format_text(report))
        return 0
    except TargetError as exc:
        print("ameesh capacity target: %s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("ameesh capacity target: %s" % exc, file=sys.stderr)
        return 1
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

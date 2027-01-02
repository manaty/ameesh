# SPDX-License-Identifier: AGPL-3.0-only
"""#11827 : un composant publiable dont la version de la branche n'est jamais publiée.

Règle owner : avancer, c'est être en production. Le canon du projet déclare
ses composants publiables (`projects.<projet>.publishables`, lu par
`mechanics`) : la lecture de la version sur la branche (un fichier du dépôt)
et celle de la version publiée (une commande ou une URL). ameesh ne connaît
ni les stores ni les outils de build : il compare deux textes.

Au-delà de `max_age_days` depuis la plus ancienne modification de la branche
absente de la version publiée, la passe signale l'écart au pilote du projet
par un lot (version de la branche, version publiée, âge, nombre de commits)
qui nomme les projets de la feuille de route qui en dépendent, avec leur
date : ceux que le composant déclare, et ceux dont une version visée
(`versions.targeted`) nomme son produit.

**Une seule fois.** Le lot porte la source stable
``empreinte:<projet>:publication:<composant>`` (un seul lot ouvert, index
0492) et la clé durable de la version de la branche (#6090) : tant qu'il est
ouvert, ou s'il a déjà été ouvert pour cette version, aucun second signal. Il
se ferme quand la version publiée atteint celle de la branche. La
transmission est rejouable : sans pilote lisible, aucun lot n'est créé (le
passage suivant reprend) ; un signal ouvert est rassigné s'il n'a pas
d'assigné et son courrier, idempotent par lot et par pilote, est rejoué à
chaque passage, donc un envoi perdu n'éteint jamais le signal. Une lecture
impossible (commande en échec, URL muette, fichier absent) ne fait aucun
geste : non concluant n'est jamais un retard (§3).

`assess` est pur ; `run_project` lit, puis applique le plan.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass

#: la source d'un écart : projet × composant, sans version (index 0492)
PREFIX = "empreinte:%s:publication:"
#: un signal d'écart : P2, jamais bloquant (canon §2)
PRIORITY = 2
TYPE = "bug"
READ_TIMEOUT_S = 60
#: les commits de la branche qui touchent le fichier de version, remontés au
#: plus pour retrouver la version publiée
HISTORY_LIMIT = 200
DAY_S = 86400
#: le passage d'un projet, un constat par passe appliquée (`object` = projet)
EVENT = "publication.watch.pass"
#: dans le tic, une passe par projet et par heure au plus : les lectures
#: (commande, URL) coûtent, et la borne se compte en jours
TICK_EVERY_S = 3600

UP_TO_DATE, BEHIND, UNMEASURED = "up-to-date", "behind", "unmeasured"
CREATE, CLOSE, NONE = "create", "close", "none"


class Unreadable(Exception):
    """Une version illisible : non concluant, aucun geste."""


def source_for(project: str, component: str) -> str:
    return PREFIX % project + component


def unique_ref(project: str, component: str, version: str) -> str:
    return "publication:%s:%s:%s" % (project, component, version)


def extract(text: str, read) -> str:
    """La version lue dans `text` par la clé JSON ou l'expression de `read`."""
    if read.json:
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise Unreadable("JSON illisible : %s" % exc) from exc
        for part in read.json.split("."):
            if not isinstance(value, dict) or part not in value:
                raise Unreadable("clé %s absente" % read.json)
            value = value[part]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise Unreadable("clé %s : pas une version" % read.json)
        text = str(value)
    elif read.regex:
        found = re.search(read.regex, text, re.MULTILINE)
        if not found or found.group(1) is None:
            raise Unreadable("expression sans correspondance")
        text = found.group(1)
    version = text.strip()
    if not version or "\n" in version or len(version) > 100:
        raise Unreadable("version vide ou mal formée")
    return version


def _git(repo: str, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                              text=True, timeout=READ_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable("git %s : %s" % (args[0], exc)) from exc
    if done.returncode != 0:
        raise Unreadable("git %s : %s" % (args[0], (done.stderr or "").strip()[:200]))
    return done.stdout


def version_at(repo: str, rev: str, component) -> str:
    """La version du composant au commit `rev` de la branche."""
    return extract(_git(repo, "show", "%s:%s" % (rev, component.main.path)),
                   component.main)


def published_version(component, *, cwd: str | None = None) -> str:
    """La version publiée, par la commande (argv, sans shell) ou l'URL du canon."""
    read = component.published
    if read.command:
        try:
            done = subprocess.run(list(read.command), capture_output=True, text=True,
                                  cwd=cwd, timeout=READ_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unreadable("commande : %s" % exc) from exc
        if done.returncode != 0:
            raise Unreadable("commande en échec (%d)" % done.returncode)
        return extract(done.stdout, read)
    try:
        with urllib.request.urlopen(read.url, timeout=READ_TIMEOUT_S) as response:
            body = response.read(1 << 20).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - une URL muette ne prouve rien
        raise Unreadable("URL : %s" % exc) from exc
    return extract(body, read)


def _numeric(version: str):
    parts = version.lstrip("vV").split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else None


def reached(published: str, main: str) -> bool:
    """La version publiée atteint celle de la branche (égale, ou plus récente
    quand les deux sont numériques)."""
    if published == main:
        return True
    a, b = _numeric(published), _numeric(main)
    return a is not None and b is not None and a >= b


@dataclass(frozen=True)
class Measure:
    """L'écart d'un composant. `age_s` court depuis le premier commit de la
    branche absent de la version publiée ; `commits` en compte le nombre."""

    component: str
    state: str
    main: str = ""
    published: str = ""
    age_s: float = 0.0
    commits: int = 0
    since: str = ""
    reason: str = ""


def measure(repo: str, ref: str, component, published: str, *, now: float) -> Measure:
    """Compare la branche à la version publiée, et date l'écart par l'historique
    du fichier de version : le commit le plus récent qui porte encore la version
    publiée en est la base ; sans lui, le commit qui a introduit la version de
    la branche."""
    name = component.name
    main = version_at(repo, ref, component)
    if reached(published, main):
        return Measure(name, UP_TO_DATE, main=main, published=published)
    rows = _git(repo, "log", "--format=%H", "-n", str(HISTORY_LIMIT), ref, "--",
                component.main.path).split()
    base = bump = None
    for sha in rows:
        try:
            value = version_at(repo, sha, component)
        except Unreadable:
            value = None
        if value is not None and reached(published, value):
            base = sha
            break
        if value == main:
            bump = sha
    if base is not None:
        mainline = _git(repo, "rev-list", "--reverse", "--first-parent",
                        "%s..%s" % (base, ref)).split()
        first = mainline[0] if mainline else ""
        commits = int(_git(repo, "rev-list", "--count", "%s..%s" % (base, ref)).strip())
    elif bump is not None:
        # la version publiée sort de l'historique remonté : l'écart court
        # depuis l'introduction de la version de la branche, ce commit compris
        first = bump
        commits = 1 + int(_git(repo, "rev-list", "--count", "%s..%s" % (bump, ref)).strip())
    else:
        raise Unreadable("historique de %s sans la version %s" % (component.main.path, main))
    if not first:
        return Measure(name, UP_TO_DATE, main=main, published=published)
    at = float(_git(repo, "show", "-s", "--format=%ct", first).strip())
    return Measure(name, BEHIND, main=main, published=published,
                   age_s=max(0.0, now - at), commits=commits, since=first)


@dataclass(frozen=True)
class Dependent:
    """Un projet de la feuille de route qui dépend du composant."""

    id: str
    title: str
    date: str = ""

    def line(self) -> str:
        return "%s (%s) : %s" % (self.id, self.title, self.date or "non daté")


def _when(period) -> str:
    if not isinstance(period, dict) or period.get("precision") in (None, "unknown"):
        return ""
    if period.get("precision") == "window":
        return "%s → %s" % (period.get("start"), period.get("end"))
    return str(period.get("value") or "")


def dependents(db, component) -> tuple[Dependent, ...]:
    """Les projets actifs, non livrés, que le composant déclare ou dont une
    version visée nomme son produit ; les datés d'abord."""
    from . import roadmap_project_lifecycle as lifecycle, roadmap_projects
    out = []
    for definition in roadmap_projects.list_definitions(db):
        status = lifecycle.read(db, definition["id"])
        if status.get("state") in ("delivered", "abandoned"):
            continue
        targeted = (status.get("versions") or {}).get("targeted") or ()
        if definition["id"] not in component.projects and not any(
                row.get("product") == component.product for row in targeted):
            continue
        milestones = {m["id"]: m for m in status.get("milestones") or ()}
        delivery = milestones.get(status.get("delivery_milestone")) or {}
        date = _when(delivery.get("forecast")) or _when(delivery.get("initial_target"))
        out.append(Dependent(definition["id"], str(definition.get("title") or ""), date))
    return tuple(sorted(out, key=lambda d: (not d.date, d.date, d.id)))


@dataclass(frozen=True)
class Plan:
    action: str
    component: str
    reason: str = ""
    lot: int | None = None
    title: str = ""
    body: str = ""
    unique_ref: str = ""

    def to_dict(self) -> dict:
        return {key: value for key, value in self.__dict__.items() if value not in ("", None)}


def _days(seconds: float) -> str:
    return "%d j" % int(seconds // DAY_S)


def assess(project: str, component, m: Measure, *, max_age_days: int,
           open_lot: dict | None, signaled: dict | None,
           projects: tuple[Dependent, ...] = ()) -> Plan:
    """Le plan d'un composant : un signal, une clôture, ou rien."""
    name = component.name
    if m.state == UNMEASURED:
        return Plan(NONE, name, "non mesuré : %s" % m.reason)
    if m.state == UP_TO_DATE:
        if open_lot is not None:
            return Plan(CLOSE, name, "version publiée %s : atteint %s de %s (#11827)"
                        % (m.published, m.main, component.branch),
                        lot=int(open_lot["id"]))
        return Plan(NONE, name, "à jour (%s)" % m.main)
    if m.age_s <= max_age_days * DAY_S:
        return Plan(NONE, name, "écart de %s, sous la borne de %d j" % (_days(m.age_s),
                                                                         max_age_days))
    if open_lot is not None:
        return Plan(NONE, name, "déjà signalé (lot #%d)" % int(open_lot["id"]),
                    lot=int(open_lot["id"]))
    if signaled is not None:
        return Plan(NONE, name, "déjà signalé pour %s (lot #%d)" % (m.main, int(signaled["id"])),
                    lot=int(signaled["id"]))
    title = ("%s %s : version %s de %s jamais publiée depuis %s (publiée %s, %d commits)"
             % (project, name, m.main, component.branch, _days(m.age_s), m.published,
                m.commits))
    dated = [d for d in projects if d.date]
    body = "\n".join([
        "Composant publiable %s (%s) du projet %s (#11827) : avancer, c'est être en "
        "production." % (name, component.kind, project),
        "- version de %s : %s ; version publiée : %s ;" % (component.branch, m.main,
                                                           m.published),
        "- âge : %s depuis %s, premier commit non publié (borne du canon : %d j) ;"
        % (_days(m.age_s), m.since[:12], max_age_days),
        "- commits de %s non publiés : %d." % (component.branch, m.commits),
        ("Projets datés qui en dépendent : " + " ; ".join(d.line() for d in dated) + "."
         if dated else "Aucun projet daté de la feuille de route n'en dépend."),
        *(["Autres projets qui en dépendent : "
           + " ; ".join(d.line() for d in projects if not d.date) + "."]
          if any(not d.date for d in projects) else []),
        "À faire : publier %s, ou dire au projet daté pourquoi elle attend. Ce lot se "
        "ferme seul quand la version publiée atteint %s." % (m.main, m.main),
    ])
    return Plan(CREATE, name, "écart de %s au-delà de %d j" % (_days(m.age_s), max_age_days),
                title=title, body=body, unique_ref=unique_ref(project, name, m.main))


def open_lot(db, project: str, component: str) -> dict | None:
    from . import component_drift, work
    for row in work.with_source(db, source_for(project, component), limit=0):
        if row.get("state") in component_drift.OCCUPIED_STATES:
            return row
    return None


#: l'état d'un signal qui attend son pilote : aucun lot sans destinataire
WAIT_PILOT = "wait-pilot"


def notify(db, lot: dict, pilot: str | None) -> bool:
    """Transmet un signal ouvert au pilote ; rejouable à chaque passage.

    Un lot sans assigné lui est assigné ; le courrier porte le titre et le
    corps enregistrés du lot (identiques d'un passage à l'autre) et une clé
    d'idempotence par lot et par pilote : un envoi perdu est rejoué, un envoi
    fait n'est jamais doublé. Sans pilote lisible, rien : le passage suivant
    reprend."""
    from . import mail, work
    if not pilot:
        return False
    lot_id = int(lot["id"])
    if not (lot.get("assignee") or "").strip():
        work.assign(db, lot_id, pilot, actor=work.SYSTEM_SENDER)
    mail.send(db, work.SYSTEM_SENDER, pilot,
              "Lot #%d : %s\n\n%s" % (lot_id, lot.get("title") or "", lot.get("body") or ""),
              work_item_id=str(lot_id),
              idempotency_key="publication-gap:%d:%s" % (lot_id, pilot))
    return True


def apply(db, cfg, project: str, plan: Plan, *, pilot: str | None) -> dict:
    """Le geste du plan ; un signal est un lot assigné au pilote, et un courrier.

    Sans pilote lisible, aucun lot : le signal attend (`WAIT_PILOT`) et le
    passage suivant le rejoue, jamais un lot orphelin qui éteindrait le
    signal."""
    from . import work
    if plan.action == CLOSE:
        work.close(db, int(plan.lot), done=True, note=plan.reason, actor=work.SYSTEM_SENDER)
        return dict(plan.to_dict(), project=project)
    if plan.action != CREATE:
        return dict(plan.to_dict(), project=project)
    if not pilot:
        return dict(plan.to_dict(), project=project, action=WAIT_PILOT,
                    reason="pilote introuvable : signal rejoué au passage suivant")
    lot = work.add(db, title=plan.title, body=plan.body, type=TYPE, priority=PRIORITY,
                   source=source_for(project, plan.component), app=project,
                   assignee=pilot, unique_ref=plan.unique_ref,
                   actor=work.SYSTEM_SENDER, cfg=cfg,
                   note="signal mécanique (#11827) : %s" % plan.reason)
    notify(db, work.get(db, int(lot["id"])) or lot, pilot)
    return dict(plan.to_dict(), project=project, lot=int(lot["id"]), pilot=pilot)


def _passed_within(db, project: str, every_s: float) -> bool:
    """Le constat est daté par la base : comparé à l'horloge murale, jamais à
    l'instant simulé d'une passe."""
    from . import storage
    rows = storage.of(db).events.recent_type(EVENT, 1, 1, object="publication-watch:" + project)
    return bool(rows) and time.time() - float(rows[0]["ts"]) < every_s


def run_project(cfg, db, release, doc, *, now: float, apply_plan: bool = True,
                every_s: float = 0) -> list[dict]:
    """Une passe des composants publiables d'un projet ; un composant en
    erreur n'arrête pas les autres. `every_s` (le tic) saute un projet dont
    la dernière passe appliquée est plus récente."""
    from . import component_drift, release_cutoff as rc, storage, work
    name = release.name
    declared = doc.publishables(name)
    if declared is None:
        return []
    if apply_plan and every_s and _passed_within(db, name, every_s):
        return []
    out, fetched, pilot = [], set(), None
    for component in declared.components:
        try:
            if component.branch not in fetched:
                rc.fetch(release.repo, release.remote, component.branch)
                fetched.add(component.branch)
            ref = "refs/remotes/%s/%s" % (release.remote, component.branch)
            try:
                published = published_version(component, cwd=release.repo)
                m = measure(release.repo, ref, component, published, now=now)
            except Unreadable as exc:
                m = Measure(component.name, UNMEASURED, reason=str(exc))
            current = open_lot(db, name, component.name)
            signaled = (work.existing_by_unique_ref(db, unique_ref(name, component.name, m.main))
                        if m.state == BEHIND else None)
            plan = assess(name, component, m, max_age_days=declared.max_age_days,
                          open_lot=current, signaled=signaled,
                          projects=dependents(db, component) if m.state == BEHIND
                          and current is None and signaled is None else ())
            if not apply_plan:
                out.append(dict(plan.to_dict(), project=name, plan=True))
                continue
            if pilot is None and (plan.action == CREATE
                                  or plan.action == NONE and current is not None):
                pilot = component_drift.pilot_of(cfg, db, name)
            if plan.action == NONE:
                if current is not None and m.state == BEHIND:
                    # un signal ouvert dont la transmission a pu échouer
                    # (pilote absent, courrier perdu) : rejoué, idempotent
                    notify(db, current, pilot)
                out.append(dict(plan.to_dict(), project=name, plan=False))
                continue
            out.append(apply(db, cfg, name, plan, pilot=pilot))
        except Exception as exc:  # noqa: BLE001 - rapporté, rejoué au passage suivant
            out.append({"project": name, "component": component.name, "action": "error",
                        "error": "%s: %s" % (type(exc).__name__, exc)})
    if apply_plan:
        storage.of(db).events.record(
            EVENT, "publication-watch:" + name, name,
            {"results": [{k: r.get(k) for k in ("component", "action", "lot", "reason",
                                                 "error") if r.get(k) is not None}
                         for r in out]})
    return out


def run(cfg, db, *, now: float | None = None, project: str | None = None,
        apply_plan: bool = True, every_s: float = 0) -> list[dict]:
    from . import mechanics, release_cutoff as rc
    now = time.time() if now is None else float(now)
    doc = mechanics.configured(cfg)
    out = []
    for name, release in sorted(rc.projects(cfg).items()):
        if project is None or name == project:
            try:
                out.extend(run_project(cfg, db, release, doc, now=now,
                                       apply_plan=apply_plan, every_s=every_s))
            except Exception as exc:  # noqa: BLE001 - un projet n'arrête pas les autres
                out.append({"project": name, "action": "error",
                            "error": "%s: %s" % (type(exc).__name__, exc)})
    return out


def render(results) -> list[str]:
    lines = []
    for row in results:
        text = "%s %s : %s" % (row.get("project"), row.get("component"), row.get("action"))
        if row.get("lot"):
            text += " lot #%s" % row["lot"]
        if row.get("reason") or row.get("error"):
            text += " (%s)" % (row.get("reason") or row.get("error"))
        lines.append(("plan : " if row.get("plan") else "") + text)
    return lines

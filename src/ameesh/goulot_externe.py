# SPDX-License-Identifier: AGPL-3.0-only
"""#11299 (volet 4 de #11296) : le goulot de l'exécutant externe, mesuré.

Constat du 28/12 : dix lots ameesh réservés au bureau (exécutant externe
unique, un geste à la fois), le plus ancien de plusieurs semaines, sans que
rien ne le signale au pilote.

* **Mesure** (`measure`) : par projet, les lots ouverts réservés à un
  exécutant externe (intake, build, en attente…), leur nombre, l'âge du plus
  ancien (depuis sa création) et la part de chaque exécutant. Le bilan
  l'affiche (`line`).
* **Seuil** (`exceeded`) : plus de `external_lots` lots, ou le plus ancien
  au-delà de `external_age_s` secondes — bloc `file` de la mécanique du
  canon, clés facultatives (valeurs proposées : 5 et 172800). Sans elles, le
  bilan mesure et aucune tâche ne part ; aucun défaut codé en dur (garde
  mécanique #2449).
* **Tâche** (`task`) : au-delà du seuil, le pilote du projet reçoit, une fois
  par jour (UTC) et par projet, la tâche bornée de répartir : déléguer une
  partie à un rôle VM outillé, ou ouvrir un lot d'outillage qui supprime le
  geste manuel. Envoi par `file_decoupage._send_task` (marque
  `external bottleneck task: <projet>@<jour>` au journal, clé d'idempotence du
  courrier), sur le lot de découpage ouvert, sinon sur le plus ancien lot
  réservé. La marque du jour est cherchée au journal de tous les lots : un
  ancrage fermé ou un lot de découpage ouvert dans la journée ne renvoie pas
  la tâche.
"""
from __future__ import annotations

import time

from . import file_decoupage as fd
from . import storage, work
from . import work_lifecycle as lifecycle

#: marque, au journal du lot d'ancrage, de la tâche du jour
NOTE_PREFIX = "external bottleneck task:"
#: lots nommés dans le courrier du pilote (hérité de file_decoupage, #11707)
TASK_LOT_LIMIT = 12


def thresholds(settings=None) -> tuple[int | None, int | None]:
    """`(lots, âge en secondes)` du bloc `file` compilé ; une clé absente vaut
    None (jamais un défaut codé en dur, garde mécanique #2449)."""
    lots = getattr(settings, "external_lots", None)
    age = getattr(settings, "external_age_s", None)
    return (int(lots) if lots else None, int(age) if age else None)


def _reserved_open(lot) -> bool:
    """Un lot ouvert (quel que soit son état : intake, build, en attente…)
    réservé à un exécutant externe ; hors suivis (#8194), véhicules de
    paquet (#10969) et sentinelles de découpage."""
    return bool(str(lot.get("external_executor") or "").strip()
                and lot.get("state") in work.OPEN_STATES
                and not lifecycle.is_follow_up(lot)
                and not fd.is_packet_vehicle(lot)
                and not fd.is_sentinel_source(lot.get("source")))


def reserved(lots: list, project: str, *, exclude=()) -> list:
    """Les lots ouverts de `project` réservés à un exécutant externe, triés
    par id. Un lot réservé passé en build ou en attente attend toujours
    l'exécutant : il reste compté (avis mty-amh-impl-11, gel #59315)."""
    from . import projects as projects_mod
    skip = {int(i) for i in exclude}
    return sorted((lot for lot in lots or ()
                   if _reserved_open(lot) and int(lot["id"]) not in skip
                   and projects_mod.lot_project(lot) == project),
                  key=lambda lot: int(lot["id"]))


def measure(lots: list, project: str, now: float, *, exclude=()) -> dict:
    """Le goulot de `project` : `count`, `oldest` (id), `oldest_age_s`,
    `executors` (exécutant → nombre) et `lots` (ids, du plus ancien au plus
    récent)."""
    rows = reserved(lots, project, exclude=exclude)

    def created(lot) -> float:
        try:
            return float(lot.get("created_ts") or now)
        except (TypeError, ValueError):
            return now

    rows.sort(key=lambda lot: (created(lot), int(lot["id"])))
    executors: dict = {}
    for lot in rows:
        name = str(lot["external_executor"]).strip()
        executors[name] = executors.get(name, 0) + 1
    oldest = rows[0] if rows else None
    return {"project": project, "count": len(rows),
            "oldest": int(oldest["id"]) if oldest else None,
            "oldest_age_s": max(0.0, now - created(oldest)) if oldest else 0.0,
            "executors": dict(sorted(executors.items())),
            "lots": [int(lot["id"]) for lot in rows]}


def exceeded(item: dict, settings=None) -> bool:
    """Le seuil est-il dépassé ? Plus de `lots` lots, ou le plus ancien plus
    vieux que `âge`. Une borne absente du canon ne déclenche rien : le bilan
    mesure quand même."""
    limit, age = thresholds(settings)
    if not item["count"]:
        return False
    return ((limit is not None and item["count"] > limit)
            or (age is not None and item["oldest_age_s"] > age))


def _age(seconds: float) -> str:
    hours = int(seconds // 3600)
    return "%d j %d h" % divmod(hours, 24) if hours >= 24 else "%d h" % hours


def line(item: dict) -> str:
    """La ligne du bilan : « ameesh : 10 lot(s) réservé(s) (bureau 10), plus
    ancien #5764 depuis 21 j 3 h »."""
    if not item["count"]:
        return "%s : aucun lot réservé à un exécutant externe" % item["project"]
    return "%s : %d lot(s) réservé(s) (%s), plus ancien #%d depuis %s" % (
        item["project"], item["count"],
        ", ".join("%s %d" % kv for kv in item["executors"].items()),
        item["oldest"], _age(item["oldest_age_s"]))


def day_key(project: str, now: float) -> str:
    return "%s@%s" % (project, time.strftime("%Y-%m-%d", time.gmtime(now)))


def served(db, key: str, now: float) -> bool:
    """La tâche du jour `key` est-elle déjà au journal, sur n'importe quel lot
    (l'ancrage d'hier a pu se fermer, un lot de découpage s'ouvrir) ? Une
    lecture en échec répond oui : le doute n'envoie pas deux fois."""
    try:
        rows = storage.of(db).work.events_noted(
            "%s %s " % (NOTE_PREFIX, key), now - 2 * 86400.0)
    except Exception:  # noqa: BLE001
        return True
    return bool(rows)


def task(db, project: str, lots: list, now: float, *, settings=None,
         listing=(), cfg=None, canons=None,
         actor: str = fd.DECOUPAGE_ACTOR) -> dict | None:
    """Au-delà du seuil, la tâche bornée « répartir » au pilote de `project`,
    une fois par jour et par projet. Rend le geste ou None."""
    split = fd._open_split(db, project)
    exclude = (int(split["id"]),) if split is not None else ()
    item = measure(lots, project, now, exclude=exclude)
    if not exceeded(item, settings):
        return None
    key = day_key(project, now)
    if served(db, key, now):
        return None
    # Sans lot de découpage, l'ancrage est le plus ancien lot réservé ; son
    # assigné éventuel (l'exécutant lui-même) n'est pas un repli de pilote.
    anchor = dict(split) if split is not None else {"id": item["oldest"]}
    limit, age = thresholds(settings)
    bounds = " ou ".join(part for part in (
        "%d lots" % limit if limit is not None else "",
        _age(age) if age is not None else "") if part)
    others = ", ".join("#%d" % i for i in item["lots"][:TASK_LOT_LIMIT])
    if len(item["lots"]) > TASK_LOT_LIMIT:
        others += ", …"
    body = (
        "Tâche bornée (#11299, canon §4) : le goulot de l'exécutant externe de "
        "%s dépasse le seuil (%s). %s.\n\n"
        "Lots réservés : %s.\n\n"
        "Répartir, sur #%d : déléguer une partie à un rôle VM outillé (ameesh "
        "work delegate / assign), ou ouvrir un lot d'outillage qui supprime le "
        "geste manuel ; sortir en lots démarrables la part code (préparation, "
        "runbook testé à blanc). Cette tâche ne repart pas avant demain (UTC)."
        % (project, bounds, line(item), others, int(anchor["id"])))
    alerted = fd._send_task(db, project, anchor, body, prefix=NOTE_PREFIX,
                            key=key, summary="%d reserved, oldest #%d" % (
                                item["count"], item["oldest"]),
                            listing=listing, cfg=cfg, canons=canons, actor=actor)
    if not alerted:
        return None
    return {"lot": int(anchor["id"]), "pilots": alerted, "day": key,
            "count": item["count"], "oldest": item["oldest"],
            "oldest_age_s": item["oldest_age_s"]}


def projects_of(lots: list) -> list:
    """Les projets qui ont au moins un lot réservé à un exécutant externe."""
    from . import projects as projects_mod
    found = set()
    for lot in lots or ():
        if _reserved_open(lot):
            project = projects_mod.lot_project(lot)
            if project:
                found.add(project)
    return sorted(found)


def _open_lots(db) -> list:
    return [lot for lot in storage.of(db).operations.open_lots_activity(None)
            if not lifecycle.is_follow_up(lot)]


def report(cfg, db, *, now: float | None = None, lots=None,
           settings=None) -> list:
    """La lecture du bilan : une mesure par projet ayant des lots réservés,
    avec `exceeded` (seuil du canon). Les lots de découpage ouverts n'y
    entrent pas (jamais réservés, sentinelles écartées)."""
    now = time.time() if now is None else float(now)
    lots = _open_lots(db) if lots is None else lots
    if settings is None:
        settings = fd.params(cfg) if cfg is not None else None
    out = []
    for project in projects_of(lots):
        item = measure(lots, project, now)
        out.append(dict(item, exceeded=exceeded(item, settings)))
    return out


def run(cfg, db, *, now: float | None = None, dry_run: bool = False,
        lots=None, listing=None, settings=None, canons=None) -> list:
    """La passe : mesure par projet et, au-delà du seuil, tâche du pilote. En
    a-blanc, les mesures au-delà du seuil sont rendues sans courrier."""
    now = time.time() if now is None else float(now)
    if lots is None:
        lots = _open_lots(db)
    if settings is None:
        settings = fd.params(cfg) if cfg is not None else None
    if listing is None:
        listing = storage.of(db).operations.listing()
    out = []
    for project in projects_of(lots):
        if dry_run:
            item = measure(lots, project, now)
            if exceeded(item, settings):
                out.append(dict(item, kind="external_bottleneck"))
            continue
        gesture = task(db, project, lots, now, settings=settings,
                       listing=listing, cfg=cfg, canons=canons)
        if gesture:
            out.append(dict(gesture, kind="external_bottleneck", project=project))
    return out

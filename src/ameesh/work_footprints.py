# SPDX-License-Identifier: AGPL-3.0-only
"""#4173 (manaty/ameesh#3185, volet 3) : l'empreinte d'un lot et
l'ordonnancement sans chevauchement dans un dépôt.

L'empreinte d'un lot est la liste des fichiers ou modules (dossiers) qu'il
touche, relatifs à la racine de son dépôt (`app`). Elle a trois sources,
dont elle est l'union (`work_item_footprints`, 0502) :

* `intake` : estimée à la création (`ameesh work add`) depuis les chemins
  cités par le titre et le corps (`intake_neighbors.cited_paths`), résolus
  dans un clone du dépôt quand il y en a un ;
* `manual` : posée par `ameesh work footprint <lot> --set …`, elle remplace
  l'estimation (une estimation fausse se corrige, avec sa ligne au journal) ;
* `diff` : les fichiers réellement changés par la branche du lot, depuis sa
  base — rafraîchie au gel et par `ameesh work footprint <lot> --refresh`,
  lue dans un clone local, sinon à la forge (API de comparaison, #6092).

Un lot OCCUPE son empreinte dès qu'il est confié ou démarré, jusqu'à sa
fusion ou sa fermeture, ou jusqu'à ce qu'il la libère sans être clos
(`--release`, #6092 : retour en `intake` sans assigné). L'ordonnanceur ne confie jamais un lot `intake` dont
l'empreinte chevauche celle d'un lot occupant du même dépôt : la prise au
repos (L165) ne le voit pas (`unassigned_lots`) et l'attribution le refuse
sous le verrou du graphe des dépendances (`_assign_locked`). Il attend la
fusion de l'autre et part donc de la base à jour. Une empreinte trop large
coûte une attente, jamais un conflit ; un lot sans empreinte connue n'est
pas retenu (rien ne dit qu'il chevauche).

#7940 : une attente humaine explicite et durable ne gèle plus les fichiers
qu'elle touche. Un lot dont le dernier hold de pilote déclare une attente
externe (#3498 : owner, propriétaire, avatar, ou un nom que le runtime
résout comme route humaine, #7634) qui tient depuis plus de 24 h ne
retient plus le démarrage d'un lot qui chevauche son empreinte : le
chevauchement devient un avertissement journalisé sur les deux lots. Le lot
en attente garde son empreinte pour l'information ; à son go, il se rebase
sur la cible et sa relecture porte sur le delta (canon §2). La règle ne
touche ni la réservation des numéros de migration, ni un lot gelé dans un
paquet ouvert (§12, cible réservée).
"""
from __future__ import annotations

import json
import posixpath
import sys
import time
from typing import Iterable, Optional

from . import storage, work, work_lifecycle as lifecycle

SOURCES = ("intake", "manual", "diff")
ESTIMATE_SOURCES = ("intake", "manual")

#: #4818 : le marqueur d'empreinte inconnue — le dépôt entier, qui chevauche
#: tout chemin du même dépôt (`overlaps`, et le SQL de la garde).
WHOLE_REPOSITORY = "."
UNKNOWN_POLICIES = ("repository", "open")
#: sans politique posée, une empreinte inconnue n'occupe rien (règle d'avant
#: #4818) : la politique prudente se pose par dépôt (`footprint-policy`)
DEFAULT_UNKNOWN_POLICY = "open"
#: une analyse inconnue est retentée par l'exécuteur après ce délai
RETRY_AFTER_S = 1800
#: au plus tant de lots par passe de l'exécuteur, par geste (analyse, diff)
PASS_LIMIT = 5
#: au plus tant de candidats au diff inspectés par passe (curseur, B2 de cx1)
PASS_SCAN = 100
#: #6092 : l'API de comparaison de la forge tronque la liste des fichiers à
#: ce nombre ; une liste pleine n'est pas un diff complet
FORGE_FILES_CAP = 300
#: #6092 : les états dont l'occupation se libère sans clore le lot (un lot en
#: revue attend son relecteur, pas son exécutant)
RELEASE_STATES = (lifecycle.REQUESTED, lifecycle.IN_PROGRESS, lifecycle.BLOCKED)
#: #11743 : un lot en build sans commit ni tour depuis ce délai ne retient plus
#: son empreinte (même seuil que #11709, `unstarted.DORMANT_AFTER_S`).
OCCUPANT_DORMANT_AFTER_S = 2 * 3600.0


def _finite_ts(value):
    """Un instant epoch fini, ou None (un booléen, un texte ou NaN n'en est pas un)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def occupant_release_reason(occupant: dict, *, now: float | None = None,
                            holds=(), packet_member: bool = False) -> str | None:
    """#11743 : la décision unique « cette empreinte retient-elle ? ».

    Rend la raison pour laquelle l'occupant ne retient plus un lot
    démarrable, ou None s'il le retient encore :

    * ``hold`` : au moins une retenue active (`active_holds`) encore vivante
      selon `backlog._hold_blocks` (un hold levé ou un réveil échu ne retient
      plus par lui-même) ;
    * ``scheduled`` : un réveil daté non échu (`wake_ts > now`) ;
    * ``dormant_build`` : un lot en ``build`` sans commit (tête de branche
      inchangée, `branch_head_ts`), sans tour (`last_turn_ts`), sans début ni
      reprise effective (`started_ts`, `updated_ts`) depuis 2 h ; une
      activité récente l'emporte sur une ancienne tête de branche (le doute
      retient) ;
    * un membre gelé dans un paquet ouvert garde sa retenue (cible réservée,
      canon §12) : ``packet_member=True`` répond None.

    Un lot terminal, sans porteur en intake ou exempté n'occupe rien : None.
    """
    if not isinstance(occupant, dict):
        return None
    state = str(occupant.get("state") or "")
    if not state or state in lifecycle.COMPLETED:
        return None
    if not (str(occupant.get("assignee") or "").strip()
            or state != lifecycle.REQUESTED):
        return None
    if is_exempt(occupant):
        return None
    if packet_member:
        return None
    stamp = time.time() if now is None else float(now)
    from . import backlog
    for hold in holds or ():
        if isinstance(hold, dict) and backlog._hold_blocks(occupant, hold, stamp):
            return "hold"
    wake = _finite_ts(occupant.get("wake_ts"))
    if wake is not None and wake > stamp:
        return "scheduled"
    if state == lifecycle.IN_PROGRESS:
        stamps = []
        # #11743 (B de mty-amh-impl-11) : le début ou la reprise effective
        # (`started_ts`, `updated_ts`) compte toujours, même quand une ancienne
        # tête de branche ou un ancien tour existe : un lot qui vient de
        # reprendre en build garde son empreinte.
        for key in ("branch_head_ts", "last_turn_ts", "started_ts", "updated_ts"):
            value = _finite_ts(occupant.get(key))
            if value is not None:
                stamps.append(value)
        if stamps and (stamp - max(stamps)) >= OCCUPANT_DORMANT_AFTER_S:
            return "dormant_build"
    return None


def occupant_holds(occupant: dict, *, now: float | None = None,
                   holds=(), packet_member: bool = False) -> bool:
    """Vrai si l'occupant retient encore son empreinte (#11743)."""
    return occupant_release_reason(occupant, now=now, holds=holds,
                                   packet_member=packet_member) is None


def active_holds_for(db, item_ids, *, cfg=None) -> dict[int, list[dict]]:
    """#11743 : les retenues actives de ces lots, tous auteurs confondus.

    Lecture canonique `planned_waits.active_holds` sur le journal ciblé
    (préfiltre par l'index des notes ``hold:`` pour ne pas relire les
    transitions de tous les lots ouverts). Les retenues de pilote reçoivent
    leur marque `human_wait` (#10764) pour qu'une échéance de réveil ne lève
    jamais une attente humaine."""
    from . import canon as canon_mod
    from . import planned_waits, storage
    ids = sorted({int(i) for i in item_ids or ()})
    if not ids:
        return {}
    st = storage.of(db)
    candidates = st.work_footprints.hold_candidates(ids)
    if not candidates:
        return {}
    events = list(st.progress.lot_hold_events(
        candidates, planned_waits.HOLD_NOTE_PATTERNS))
    if not any(planned_waits.is_hold_note(event.get("note")) for event in events):
        return {}
    active_cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    # #11743 (B de l'auditeur) : même lecture groupée que
    # `planned_waits.human_waits` (#8051) — canons et registre lus une fois
    # pour toute la décision, pas par auteur de hold (chemin chaud de la
    # prise, du plan et du SLO).
    out: dict[int, list[dict]] = {}
    with canon_mod.configured_cache():
        agents = planned_waits._human_agent_rows(db)
        active = planned_waits.active_holds(
            db, events, cfg=active_cfg, agents=agents)
        if not active:
            return {}
        routes = None
        for lot, by_actor in active.items():
            holds = []
            for hold in by_actor.values():
                copied = dict(hold)
                if copied.get("pilot"):
                    if routes is None:
                        routes = planned_waits._runtime_human_routes(
                            db, active_cfg, agents=agents)
                    declared = planned_waits.human_wait(copied, executors=routes)
                    if declared is not None:
                        copied["human_wait"] = declared
                holds.append(copied)
            if holds:
                out[int(lot)] = holds
    return out


def _human_hold_view(holds, now: float, packet_member: bool) -> dict | None:
    """#7940/#11743 : l'attente humaine affichable d'un lot, ou None.

    Même règle de lecture que `planned_waits.human_waits` pour l'affichage :
    toutes les retenues actives sont des attentes humaines de plus de 24 h
    (une retenue ordinaire ou récente n'est pas une attente humaine). La
    retenue ne bloque plus le démarrage (#11743) ; ces champs restent pour
    l'information et l'avertissement des deux lots."""
    if packet_member or not holds:
        return None
    from . import planned_waits
    cutoff = float(now) - planned_waits.HUMAN_WAIT_BLOCK_HOURS * 3600.0
    chosen = None
    for hold in holds:
        if not isinstance(hold, dict):
            return None
        since = float(hold.get("since") or 0.0)
        if not hold.get("human_wait") or since > cutoff:
            return None
        if chosen is None or since > float(chosen.get("since") or 0.0):
            chosen = {"note": str(hold.get("note") or ""), "since": since,
                      "by": hold.get("by") or None}
    return chosen


def _release_hold(holds, occupant: dict, now: float) -> dict | None:
    """La retenue active qui libère l'empreinte (la plus récente), ou None."""
    from . import backlog
    chosen = None
    for hold in holds or ():
        if isinstance(hold, dict) and backlog._hold_blocks(occupant, hold, now):
            if chosen is None or float(hold.get("since") or 0.0) > float(
                    chosen.get("since") or 0.0):
                chosen = hold
    return chosen


def annotate_occupants(db, rows, *, now: float | None = None,
                       cfg=None) -> list[dict]:
    """#11743 : attache à chaque ligne de lot le verdict de `occupant_holds`.

    Chaque ligne reçoit ``released``, ``release_reason`` et ``occupant_holds``
    (même décision que la garde SQL et le SLO), les champs d'attente humaine
    (#7940) et la retenue qui libère (``release_note``, ``release_since``,
    ``release_by``). Les retenues, les derniers tours des seuls lots en build
    et l'appartenance à un paquet ouvert sont lus en une passe groupée."""
    from . import storage
    stamp = time.time() if now is None else float(now)
    st = storage.of(db)
    rows = [dict(row) for row in rows or () if isinstance(row, dict)]
    ids = sorted({int(row["id"]) for row in rows if row.get("id") is not None})
    holds = active_holds_for(db, ids, cfg=cfg) if ids else {}
    build_ids = [int(row["id"]) for row in rows
                 if str(row.get("state") or "") == lifecycle.IN_PROGRESS
                 and row.get("last_turn_ts") is None
                 and row.get("id") is not None]
    turns = {}
    if build_ids:
        for line in st.work_footprints.last_turns(build_ids) or ():
            ident = int(line["work_item_id"])
            value = _finite_ts(line.get("last_turn_ts"))
            if value is not None:
                turns[ident] = value
    preliminary = []
    candidates = set()
    for row in rows:
        ident = int(row["id"]) if row.get("id") is not None else None
        info = dict(row)
        if ident is not None and ident in turns and info.get("last_turn_ts") is None:
            info["last_turn_ts"] = turns[ident]
        lot_holds = holds.get(ident, ()) if ident is not None else ()
        reason = occupant_release_reason(info, now=stamp, holds=lot_holds)
        preliminary.append((row, info, lot_holds, reason))
        if reason and ident is not None:
            candidates.add(ident)
    packets = (set(st.work_footprints.packet_members(sorted(candidates)))
               if candidates else set())
    for row, info, lot_holds, reason in preliminary:
        ident = int(row["id"]) if row.get("id") is not None else None
        packet = ident in packets
        if packet and reason:
            reason = occupant_release_reason(info, now=stamp, holds=lot_holds,
                                             packet_member=True)
        row["release_reason"] = reason
        row["released"] = reason is not None
        row["occupant_holds"] = reason is None
        human = _human_hold_view(lot_holds, stamp, packet)
        row["human_wait"] = bool(not packet and reason == "hold"
                                 and any(isinstance(h, dict) and h.get("human_wait")
                                         for h in lot_holds)
                                 and human is not None)
        # #7940 : l'affichage de l'attente humaine garde sa note et sa date
        if row["human_wait"] and human is not None:
            row["human_hold_note"] = human["note"]
            row["human_hold_ts"] = human["since"]
        chosen = _release_hold(lot_holds, info, stamp) if reason == "hold" else None
        if chosen is not None:
            row["release_note"] = str(chosen.get("note") or "")
            row["release_since"] = chosen.get("since")
            row["release_by"] = chosen.get("by")
    return rows


def non_blocking_occupants(db, rows, *, now: float | None = None,
                           cfg=None) -> set[int]:
    """#11743 : les lots de `rows` dont l'empreinte ne retient plus."""
    out = set()
    for row in annotate_occupants(db, rows, now=now, cfg=cfg):
        if row.get("released") and row.get("id") is not None:
            out.add(int(row["id"]))
    return out


def non_blocking_open_lots(db, *, now: float | None = None,
                           cfg=None) -> set[int]:
    """#11743 : les lots ouverts dont l'empreinte ne retient plus (#11743)."""
    from . import storage
    rows = storage.of(db).work_footprints.occupant_rows()
    return non_blocking_occupants(db, rows, now=now, cfg=cfg)


def normalize(path: str) -> Optional[str]:
    """Le chemin relatif à la racine, sans `./`, ni `/` en tête ou en queue ;
    None s'il est vide, absolu (racine, `~`, lettre de lecteur) ou sort du
    dépôt (`..`). Un chemin absolu n'est jamais rabattu en relatif : il
    désignerait un fichier hors du dépôt sous un nom qui existe peut-être."""
    value = str(path or "").strip().replace("\\", "/")
    if (not value or value == "~" or value.startswith("~/")
            or value.startswith("/")
            or (len(value) >= 2 and value[0].isalpha() and value[1] == ":")):
        return None
    while value.startswith("./"):
        value = value[2:]
    value = value.strip("/")
    if not value:
        return None
    value = posixpath.normpath(value)
    if value in (".", "") or value == ".." or value.startswith("../"):
        return None
    return value


def overlaps(left: str, right: str) -> bool:
    """Deux chemins normalisés se chevauchent : égaux, ou l'un est un dossier
    parent de l'autre (`src/a` et `src/a/b.py`, pas `src/a` et `src/ab.py`).
    Même règle que le SQL de la garde (`storage.postgres.work_footprints`)."""
    return (left == right or right.startswith(left + "/")
            or left.startswith(right + "/")
            or WHOLE_REPOSITORY in (left, right))


def is_exempt(row: dict) -> bool:
    """#4818 : un lot qui n'est pas du code — véhicule de paquet
    (`integration/**`), question au pilote (`decision`), sentinelle exacte du
    découpage (`file-decoupage:<projet>`, #10708) — n'entre ni dans le plafond
    de lots en vol ni dans le marqueur d'empreinte inconnue. Un enfant du
    découpage (`… #<parent>`) et un lot de la file d'amélioration sont du
    code : ils suivent la règle commune. Même règle que le SQL de la garde
    (`_EXEMPT`)."""
    from . import packet_guard
    from .file_decoupage import is_sentinel_source
    source = str(row.get("source") or "")
    # #10708 : seule la sentinelle exacte du découpage est exemptée ; un
    # enfant `file-decoupage:<projet> #<parent>` est du code comme un autre.
    return (row.get("type") == "follow-up"
            or packet_guard.is_packet_branch(row.get("branch") or "")
            or source == "decision" or is_sentinel_source(source))


def is_shared(path: str, shared: Iterable[str]) -> bool:
    """#4818 : `path` est un chemin partagé du dépôt (fusion triviale) ou sous
    un dossier partagé — ignoré pour le chevauchement. Le marqueur `.` ne
    l'est jamais. Même règle que le SQL de la garde (`_SHARED`)."""
    return any(path == item or path.startswith(item + "/") for item in shared or ())


def held_pairs(mine: Iterable[str], theirs: Iterable[str],
               shared: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Les paires qui retiennent un lot : chevauchantes, aucun des deux
    chemins partagé."""
    shared = list(shared or ())
    return [(a, b) for a, b in overlapping_pairs(mine, theirs)
            if not is_shared(a, shared) and not is_shared(b, shared)]


def overlapping_pairs(mine: Iterable[str], theirs: Iterable[str]) -> list[tuple[str, str]]:
    """Les paires (chemin de `mine`, chemin de `theirs`) qui se chevauchent."""
    theirs = list(theirs)
    return [(a, b) for a in mine for b in theirs if overlaps(a, b)]


def _clean(paths: Iterable[str]) -> list[str]:
    return sorted({p for p in (normalize(path) for path in paths) if p})


# --------------------------------------------------------------------------
# politique du dépôt (#4818)
# --------------------------------------------------------------------------

def default_policy(app: str) -> dict:
    return {"app": app, "unknown_policy": DEFAULT_UNKNOWN_POLICY,
            "max_in_flight": None, "shared_paths": [], "updated_by": None,
            "default": True}


def policy_of(db, app: str) -> dict:
    """La politique d'empreinte du dépôt `app`, ou le défaut sans ligne :
    empreinte inconnue ouverte (`open`), aucun plafond, aucun chemin partagé. Une base sans la table (avant 0519) rend le défaut."""
    app = str(app or "").strip()
    try:
        found = storage.of(db).work_footprints.policies([app]).get(app)
    except Exception:  # noqa: BLE001 - la politique se lit au mieux
        found = None
    return dict(found, default=False) if found else default_policy(app)


def policies_of(db, apps: Iterable[str]) -> dict:
    apps = sorted({str(a or "").strip() for a in apps if str(a or "").strip()})
    try:
        found = storage.of(db).work_footprints.policies(apps)
    except Exception:  # noqa: BLE001
        found = {}
    return {app: (dict(found[app], default=False) if app in found else default_policy(app))
            for app in apps}


# --------------------------------------------------------------------------
# estimation et diff
# --------------------------------------------------------------------------

def estimate(text: str, repo: Optional[str] = None, target: str = "") -> list[str]:
    """Les chemins cités par `text`, résolus dans `repo` à `target` quand un
    clone est connu (un nom de fichier seul devient son chemin s'il est
    unique). Un chemin cité absent du dépôt est gardé : c'est souvent le
    fichier à créer."""
    from . import intake_neighbors
    trees: dict = {}
    out = []
    for cited in intake_neighbors.cited_paths(text):
        path = cited["git_path"]
        if repo and target:
            path = intake_neighbors._resolve_git_path(repo, target, path, trees) or path
        out.append(path)
    return _clean(out)


def _git(repo: str, *args: str):
    from . import intake_neighbors
    return intake_neighbors._git(repo, *args)


def _ref(repo: str, name: str) -> str:
    """`origin/<name>` s'il existe dans le clone, sinon `name`, sinon ""."""
    for ref in ("origin/" + name, name):
        proc = _git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        if proc.returncode == 0:
            return ref
    return ""


def diff_paths(repo: str, target: str, head: str) -> Optional[list[str]]:
    """Les fichiers changés par `head` depuis sa base sur `target`
    (`git diff --name-only target...head`), ou None si illisible."""
    base = _ref(repo, target) if target else ""
    tip = _ref(repo, head) if head else ""
    if not base or not tip:
        return None
    proc = _git(repo, "diff", "--name-only", "--no-renames", base + "..." + tip)
    if proc.returncode != 0:
        return None
    return _clean(proc.stdout.decode("utf-8", "replace").splitlines())


def _fresh_base(repo: str, target: str) -> tuple[str, bool]:
    """La base du diff et la preuve de sa fraîcheur (#4733).

    La ref `origin/<cible>` d'un clone partagé n'est fraîche que de son
    dernier fetch. La pointe **publiée** de la cible est donc lue à la forge
    par SHA exact (`review_authors.refreshed_target`, lecture seule, aucun ref
    déplacé — la lecture de #4673), puis l'objet exact est rapatrié. Une forge
    muette rend la ref locale, qui n'est alors **pas** prouvée fraîche :
    l'appelant le dit au lieu de la faire passer pour la cible du jour."""
    if not target:
        return "", False
    from . import plan_git
    if plan_git.full_commit_id(target):
        return target, True
    try:
        from . import review_authors
        fresh = review_authors.refreshed_target(repo, target)
    except Exception:  # noqa: BLE001 - fraîcheur au mieux, le doute se dit
        fresh = ""
    if fresh:
        return fresh, True
    return _ref(repo, target), False


def _clone_and_target(cfg, item: dict, repo: Optional[str] = None) -> tuple:
    from . import intake_neighbors
    clone = intake_neighbors.resolve_clone(cfg, item.get("app") or "", repo)
    if not clone:
        return None, ""
    target = (item.get("branch_target") or "").strip() \
        or intake_neighbors.project_target(cfg, item.get("app") or "") \
        or intake_neighbors.default_target(clone)
    if target.startswith("origin/"):
        target = target[len("origin/"):]
    return clone, target


# --------------------------------------------------------------------------
# gestes
# --------------------------------------------------------------------------

def paths_of(db, item_id: int) -> list[str]:
    return sorted({r["path"] for r in storage.of(db).work_footprints.for_items([item_id])})


def set_paths(db, item_id: int, paths: Iterable[str], *, actor: str) -> dict:
    """`--set` : l'empreinte estimée devient `paths` (source `manual`, qui
    remplace l'estimation d'intake) ; les lignes du diff restent. Un chemin
    absolu (ou vide) est refusé nommément, jamais rabattu en relatif."""
    raw = [str(path) for path in paths]
    # #4818 : `.` (le dépôt entier) est un geste de pilote explicite
    whole = any(path.strip() in (WHOLE_REPOSITORY, "./") for path in raw)
    raw = [path for path in raw if path.strip() not in (WHOLE_REPOSITORY, "./")]
    invalid = [path for path in raw if path.strip() and normalize(path) is None]
    if invalid:
        raise work.WorkError(
            "invalid path(s), relative to the repository root: %s"
            % ", ".join(invalid))
    clean = _clean(raw)
    if not clean and raw and not whole:
        raise work.WorkError("no usable path: paths are relative to the repository root")
    if whole:
        clean = [WHOLE_REPOSITORY]
    result = storage.of(db).work_footprints.replace(
        item_id, "manual", clean, actor=actor, replaces=ESTIMATE_SOURCES)
    if result is None:
        raise work.WorkError("lot %s not found" % item_id)
    return result


def estimate_lot(cfg, item: dict, repo: Optional[str] = None) -> list[str]:
    """L'estimation d'intake d'un lot (créé ou à créer : `app`, `title`,
    `body`, `branch_target`), résolue dans un clone du dépôt s'il y en a un."""
    clone, target = _clone_and_target(cfg, item, repo)
    return estimate("%s\n%s" % (item.get("title") or "", item.get("body") or ""),
                    clone, _ref(clone, target) if clone and target else "")


def _clone_ref(cfg, item: dict, repo: Optional[str] = None) -> tuple:
    """Le clone du dépôt du lot et la ref de sa cible, ou `(None, "")`."""
    if cfg is None:
        return None, ""
    clone, target = _clone_and_target(cfg, item, repo)
    return clone, (_ref(clone, target) if clone and target else "")


def analyze_lot(cfg, db, item: dict, repo: Optional[str] = None, **budget) -> dict:
    """#4818 : l'analyse d'impact d'un lot (créé ou à créer : `app`, `title`,
    `body`, `branch_target`), en lecture seule et bornée
    (`impact_analysis.analyze`). Rend l'analyse avec `footprint` (sa surface
    connue, vide si inconnue), `unknown`, `policy` et `note`, la ligne de
    journal. La politique lue ici n'est qu'indicative : le marqueur `.` d'une
    analyse inconnue est décidé là où elle s'écrit, sous le verrou de la
    garde, sur la politique du moment (`settle`, B3 de cx1). Ne lève jamais :
    un échec est une analyse inconnue."""
    from . import impact_analysis
    text = "%s\n%s" % (item.get("title") or "", item.get("body") or "")
    try:
        clone, ref = _clone_ref(cfg, item, repo)
    except Exception:  # noqa: BLE001 - sans clone, l'analyse reste textuelle
        clone, ref = None, ""
    try:
        analysis = impact_analysis.analyze(text, repo=clone, ref=ref,
                                           title=item.get("title") or "", **budget)
    except Exception as exc:  # noqa: BLE001 - jamais d'échec de l'appelant
        analysis = {"status": "unknown", "reason": "analysis failed: %s" % exc,
                    "paths": [], "weak": [], "elapsed_ms": 0, "git_calls": 0}
    policy = (policy_of(db, item.get("app") or "")["unknown_policy"]
              if db is not None else DEFAULT_UNKNOWN_POLICY)
    analysis["policy"] = policy
    analysis["unknown"] = analysis["status"] != "known"
    analysis["footprint"] = sorted({p["path"] for p in analysis["paths"]})
    analysis["note"] = impact_analysis.note(analysis)
    return analysis


def settle(analysis: dict | None, policy: str | None) -> None:
    """L'analyse prend la politique APPLIQUÉE à sa persistance (lue sous le
    verrou de la garde par le stockage) : le marqueur `.` d'une inconnue sous
    `repository`, et sa ligne de journal recalculée."""
    from . import impact_analysis
    if not analysis or not policy:
        return
    analysis["policy"] = policy
    if analysis.get("unknown"):
        analysis["footprint"] = [WHOLE_REPOSITORY] if policy == "repository" else []
    analysis["note"] = impact_analysis.note(analysis)


def analyze_for_creation(cfg, db, *, app: str = "", title: str = "", body: str = "",
                         branch_target: str = "", repo: Optional[str] = None) -> dict | None:
    """L'analyse d'impact d'un lot à créer — le geste commun de tous les
    chemins de création (`work.add`, file d'amélioration, CLI). None sans
    projet (`app`) — un lot hors dépôt n'a pas d'empreinte — ou sans `cfg`
    (#4186 : aucun projet connu, rien n'est deviné ni journalisé)."""
    cfg = cfg if cfg is not None else getattr(db, "cfg", None)
    if not str(app or "").strip() or cfg is None:
        return None
    return analyze_lot(cfg, db,
                       {"app": app or "", "title": title or "", "body": body or "",
                        "branch_target": branch_target or ""}, repo)


def estimate_for_creation(cfg, *, app: str = "", title: str = "", body: str = "",
                          branch_target: str = "", repo: Optional[str] = None,
                          db=None) -> list[str]:
    """L'empreinte d'intake d'un lot à créer (`analyze_for_creation`), sans
    l'analyse ; vide sans projet. Ne défait jamais la création."""
    analysis = analyze_for_creation(cfg, db, app=app, title=title, body=body,
                                    branch_target=branch_target, repo=repo)
    return list(analysis["footprint"]) if analysis else []


def record_analysis(db, item_id: int, analysis: dict | None, *, actor: str) -> None:
    """La dernière analyse du lot et sa ligne de journal ; jamais d'échec de
    l'appelant (une base sans 0519 n'enregistre rien)."""
    if not analysis:
        return
    try:
        storage.of(db).work_footprints.record_analysis(int(item_id), analysis,
                                                       actor=actor or "ameesh")
    except Exception as exc:  # noqa: BLE001
        print("warning: impact analysis of lot #%s not recorded: %s" % (item_id, exc),
              file=sys.stderr)


def _basket_held_unknown(db, item: dict) -> bool:
    """Le lot est un panier dont l'analyse est inconnue."""
    from . import backlog
    if not backlog.is_basket(item):
        return False
    known = storage.of(db).work_footprints.analyses([int(item["id"])])
    return (known.get(int(item["id"])) or {}).get("status") == "unknown"


def record_estimate(db, cfg, item: dict, *, actor: str, repo: Optional[str] = None) -> dict | None:
    """`--estimate` : l'analyse d'impact du lot, réécrite (lignes `intake`)
    et journalisée. Le manuel remplace l'estimation : s'il existe, rien n'est
    écrit (l'union serait plus large que les deux) ; `--clear` puis
    `--estimate` réestime. Un panier dont une ligne est inconnue ne se
    réanalyse pas non plus : son corps unit ses lignes, une ligne connue y
    masquerait l'inconnue d'une autre (B de dev3 sur 055b48b). Rend l'analyse,
    ou None si rien n'est écrit."""
    rows = storage.of(db).work_footprints.for_items([int(item["id"])])
    if any(str(row.get("source")) == "manual" for row in rows):
        return None
    if _basket_held_unknown(db, item):
        return None
    analysis = analyze_lot(cfg, db, item, repo)
    # le calcul (git) se fait hors verrou ; la politique se relit à l'écriture
    written = storage.of(db).work_footprints.replace(
        int(item["id"]), "intake", analysis["footprint"], actor=actor,
        unknown=bool(analysis.get("unknown")), unless_manual=True)
    if (written or {}).get("skipped"):
        # B4 de cx1 : un `--set` est arrivé pendant le calcul ; il prime, la
        # réestimation caduque n'est ni écrite ni journalisée
        return None
    settle(analysis, (written or {}).get("policy"))
    record_analysis(db, int(item["id"]), analysis, actor=actor)
    return analysis


def refresh(db, cfg, item_id: int, *, actor: str, head: str = "",
            repo: Optional[str] = None, forge: bool = False, gh=None) -> dict:
    """Le diff réel de la branche du lot (ou de `head`, la tête gelée)
    remplace les lignes `diff` de l'empreinte.

    La base est la cible du lot (`branch_target`), sinon celle que le projet
    déclare (`develop` pour Nexlink), sinon le défaut du dépôt (#4733) ; sa
    pointe publiée est relue à la forge quand elle répond, et `fresh` dit si
    la base est prouvée fraîche ou seulement la ref du dernier fetch. Un diff
    qui trouve des fichiers fait tomber le marqueur d'empreinte inconnue (`.`)
    de l'analyse (#4818).

    #6092 : sans clone local du dépôt (ou avec `forge`), le diff est lu à la
    forge (`forge_diff`) : la base est alors la cible publiée, fraîche par
    construction, et `source` vaut `forge`."""
    item = work.get(db, item_id)
    if item is None:
        raise work.WorkError("lot %s not found" % item_id)
    tip = (head or "").strip() or (item.get("branch") or "").strip()
    if not tip:
        raise work.WorkError("lot %s has no branch: nothing to diff" % item_id)
    clone, target = (None, "") if forge else _clone_and_target(cfg, item, repo)
    if not clone and (forge or not repo):
        # #6092 : sans clone local (exécutant externe, hôte sans le dépôt),
        # le diff se lit à la forge ; un `--repo` invalide reste un refus
        paths, found = forge_diff(cfg, item, tip, gh=gh)
        result = storage.of(db).work_footprints.replace(
            item_id, "diff", paths, actor=actor, head=tip if head else None)
        result.update(found)
        return result
    if not clone or not target:
        raise work.WorkError("lot %s: no local clone of %s with a known target"
                             % (item_id, item.get("app") or "its repository"))
    base, fresh = _fresh_base(clone, target)
    paths = diff_paths(clone, base, tip)
    if paths is None:
        raise work.WorkError("lot %s: %s...%s unreadable in %s (fetch first)"
                             % (item_id, target, tip, clone))
    result = storage.of(db).work_footprints.replace(
        item_id, "diff", paths, actor=actor, head=tip if head else None)
    result.update({"target": target, "base": base, "fresh": fresh, "source": "clone"})
    return result


def forge_diff(cfg, item: dict, head: str, *, gh=None) -> tuple:
    """#6092 : les fichiers changés par `head` depuis sa base sur la cible,
    lus à la forge par l'API de comparaison (`repos/<dépôt>/compare/
    <cible>...<tête>`, même sémantique que `git diff cible...tête`), sans
    clone local. Un renommage compte ses deux chemins (`--no-renames`).

    Le dépôt est celui du lot (`work.lot_repository`), la cible son
    `branch_target`, sinon celle du projet, sinon la branche par défaut de la
    forge. Rend `(chemins, {target, base, fresh, source, repository})` ; lève
    `WorkError` si la forge ne répond pas ou tronque la liste (un diff
    partiel sous-estimerait l'empreinte : `--repo` sur un clone le lit)."""
    from urllib.parse import quote
    from . import intake_neighbors, land, plan_git
    gh = gh or land._gh
    slug = work.lot_repository(item, cfg)
    target = plan_git.short_branch(item.get("branch_target"))
    if not target and cfg is not None:
        try:
            target = intake_neighbors.project_target(cfg, item.get("app") or "")
        except Exception:  # noqa: BLE001 - configuration illisible : défaut de la forge
            target = ""
    if not target:
        proc = gh(["api", "repos/%s" % slug])
        try:
            data = land._json(proc, "gh api repos/%s" % slug, dict) \
                if proc.returncode == 0 else {}
        except land.LandError:
            data = {}
        target = str(data.get("default_branch") or "").strip()
        if not target:
            raise work.WorkError("lot %s: no target known for %s (branch target, project "
                                 "target or forge default branch): nothing to diff"
                                 % (item["id"], slug))
    tip = plan_git.short_branch(head) or head
    what = "%s...%s" % (target, tip)
    proc = gh(["api", "repos/%s/compare/%s...%s"
               % (slug, quote(target, safe="/"), quote(tip, safe="/"))])
    if proc.returncode != 0:
        raise work.WorkError("lot %s: %s unreadable at the forge (%s): %s"
                             % (item["id"], what, slug,
                                (proc.stderr or proc.stdout or "").strip()[:300]))
    try:
        data = land._json(proc, "gh api compare %s" % what, dict)
    except land.LandError as exc:
        raise work.WorkError("lot %s: %s" % (item["id"], exc)) from exc
    files = data.get("files")
    if not isinstance(files, list):
        raise work.WorkError("lot %s: %s at the forge lists no files" % (item["id"], what))
    if len(files) >= FORGE_FILES_CAP:
        raise work.WorkError("lot %s: %s changes %d+ files, the forge truncates the list: "
                             "refresh it from a clone (--repo)"
                             % (item["id"], what, FORGE_FILES_CAP))
    paths = []
    for row in files:
        if isinstance(row, dict):
            paths.extend(str(row.get(key) or "")
                         for key in ("filename", "previous_filename"))
    base = str(((data.get("base_commit") or {}) or {}).get("sha") or "")
    return _clean(paths), {"target": target, "base": base, "fresh": True,
                           "source": "forge", "repository": slug}


def release(db, cfg, item_id: int, *, actor: str, reason: str = "") -> dict:
    """#6092 (manaty/ameesh#4642, écart 5) : libère l'occupation d'un lot
    sans le clore, après un run échoué. Le lot revient en `intake` sans
    assigné : il n'occupe plus son empreinte (`_OCCUPYING`), les lots qu'il
    retenait redeviennent prenables, et il se reprend plus tard par le geste
    habituel. Branche, jalons, empreinte et réservation d'exécutant externe
    (#3447) restent ; la délégation en cours est annulée.

    Seuls `intake`, `build` et `blocked` se libèrent (`RELEASE_STATES`) : un
    lot en revue attend son relecteur. #10366 : un lot `validated` dont le
    contenu est constaté dans la cible n'occupe déjà rien (`released: False`,
    sans écriture) ; non fusionné, il reste refusé. Autorité : l'assigné, l'exécutant
    externe réservé, un humain ou un pilote. Idempotent : un lot qui
    n'occupe rien rend `released: False` sans rien écrire. L'écriture est un
    CAS sur l'état, l'assigné ET la réservation lus (B2 de cx1) : une
    réservation remplacée entre la lecture et l'écriture n'est pas libérée
    au nom de l'ancien exécutant."""
    item = work.get(db, item_id)
    if item is None:
        raise work.WorkError("lot %s not found" % item_id)
    state = str(item.get("state") or "")
    current = (item.get("assignee") or "").strip() or None
    if state == lifecycle.REQUESTED and current is None:
        return {"id": int(item_id), "released": False, "state": state}
    if (state == lifecycle.VALIDATED
            and not storage.of(db).work_footprints.occupies(item_id)):
        # #10366 : son contenu est constaté dans la cible (fermeture retenue) :
        # le lot n'occupe déjà plus rien, il reste validated et assigné.
        return {"id": int(item_id), "released": False, "state": state,
                "reason": "content merged into the target: the lot occupies nothing"}
    if state not in RELEASE_STATES:
        raise work.WorkError("lot %s is %s: only an intake, build or blocked lot releases "
                             "its occupation (closing it: ameesh work close)"
                             % (item_id, state))
    pinned = work._pinned_ref(item)
    if pinned:
        raise work._pinned_transition_error(item_id, pinned)
    who = (actor or "").strip()
    reserved = (item.get("external_executor") or "").strip()
    if not who or (who != current and who != reserved
                   and not who.startswith(work.HUMAN_PREFIX)
                   and not work.is_pilot(cfg, db, who)):
        raise work.WorkError(
            "release refused: %s is neither the assignee (%s), the reserved external "
            "executor (%s), a human, nor an orchestrator/design agent"
            % (who or "nobody", current or "none", reserved or "none"))
    note = "occupation released by %s (%s → intake, assignee %s → none; #6092)" % (
        who, state, current or "none")
    if reason.strip():
        note += ": %s" % " ".join(str(reason).split())
    row = storage.of(db).work_footprints.release(
        item_id, state=state, assignee=current, executor=reserved, note=note, actor=who)
    if row is None:
        raise work.WorkError("lot %s changed in the meantime: re-read it and retry" % item_id)
    out = {"id": int(item_id), "released": True, "state": lifecycle.REQUESTED, "before": state,
           "previous_assignee": current}
    if current and current != who:
        _notified, warning = work._notify_reassigned(db, item, current, "", who)
        if warning:
            out["warning"] = warning
    return out


def _path_label(path: str) -> str:
    return ("(unknown footprint: whole repository)" if path == WHOLE_REPOSITORY
            else str(path))


def _hold_since(ts) -> str:
    """L'instant lisible d'une note de hold (#7940), ou `?`."""
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(ts)))
    except (TypeError, ValueError, OverflowError):
        return "?"


def refusal(item_id: int, rows: list, *, cap: int | None = None,
            in_flight: int | None = None) -> str:
    """Le message du refus d'attribution (`FootprintOverlap`), ou du plafond
    de lots en vol du dépôt (`RepositoryCapReached`, #4818)."""
    if cap is not None:
        return ("lot #%s not assigned: its repository reached its in-flight cap (%s/%s "
                "lots in progress, #4818). It waits for a merge; the cap is the "
                "repository's policy (`ameesh work footprint-policy`)"
                % (item_id, in_flight if in_flight is not None else "?", cap))
    by_lot: dict = {}
    for row in rows:
        by_lot.setdefault(int(row["id"]), row)
    parts = ["#%d (%s%s: %s ~ %s)" % (
        lot, row.get("state") or "?",
        ", %s" % row["assignee"] if row.get("assignee") else "",
        _path_label(row.get("path")), _path_label(row.get("other_path")))
        for lot, row in sorted(by_lot.items())]
    return ("lot #%s not assigned: its footprint overlaps lot(s) in progress in the same "
            "repository: %s. It waits for their merge and starts on the updated base "
            "(#3185); a wrong footprint is corrected with `ameesh work footprint %s "
            "--set PATH…`" % (item_id, "; ".join(parts), item_id))


# --------------------------------------------------------------------------
# passe de l'exécuteur (#4818) : analyses inconnues retentées, diff au push
# --------------------------------------------------------------------------

def _published_tip(clone: str, branch: str) -> str:
    """Le SHA de `origin/<branche>` dans le clone, ou "" si le clone ne la
    connaît pas : le repli de `_published_tips` quand la forge ne répond pas."""
    from . import plan_git
    name = plan_git.short_branch(branch) or branch
    proc = _git(clone, "rev-parse", "--verify", "--quiet",
                "refs/remotes/origin/%s^{commit}" % name)
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").strip()


def _published_tips(clone: str, branches: Iterable[str]) -> dict:
    """`{branche: SHA}` des têtes publiées, lues à la forge en UN `ls-remote`
    borné : le clone de l'hôte n'est pas celui où l'agent a poussé, sa ref
    `origin/<branche>` n'en sait rien (B de cx2 sur 055b48b). Une branche
    absente de la réponse n'est pas publiée. Forge injoignable : les refs
    locales du clone, au mieux."""
    from . import plan_git, review_authors
    names = {branch: plan_git.short_branch(branch) or branch for branch in branches}
    try:
        listing = plan_git._git(
            clone, "ls-remote", "--refs", "origin",
            *sorted("refs/heads/%s" % name for name in set(names.values())),
            timeout=review_authors.TARGET_REFRESH_TIMEOUT)
        failed = listing.returncode != 0
    except Exception:  # noqa: BLE001 - forge coupée : lecture locale
        failed = True
    if failed:
        return {branch: _published_tip(clone, branch) for branch in names}
    heads = {}
    for line in listing.stdout.decode("utf-8", "replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].startswith("refs/heads/"):
            heads[fields[1][len("refs/heads/"):]] = fields[0]
    return {branch: heads.get(name, "") for branch, name in names.items()}


def _ensure_commit(clone: str, sha: str) -> None:
    """L'objet publié dans le clone, demandé par SHA et sans écrire de ref
    (même geste que `review_authors._published_target`). Lève si la forge ne
    le donne pas : la passe suivante réessaie."""
    from . import plan_git, review_authors
    if plan_git.local_commit(clone, sha):
        return
    proc = plan_git._git(clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                         "--", "origin", sha,
                         timeout=review_authors.TARGET_REFRESH_TIMEOUT)
    if proc.returncode != 0 or not plan_git.local_commit(clone, sha):
        raise work.WorkError("published head %s not fetched in %s" % (sha[:12], clone))


def run_pass(cfg, db, *, actor: str, agents=None, limit: int = PASS_LIMIT,
             retry_after_s: float = RETRY_AFTER_S, cursor: int = 0,
             scan: int = PASS_SCAN) -> dict:
    """Une passe bornée, jamais fatale :

    * **refresh au premier push** : un lot occupant dont la branche est
      publiée (tête lue à la forge, un `ls-remote` par clone, `_published_tips`)
      et dont le diff n'a jamais été lu, ou l'a été sur une autre tête, voit
      ses lignes `diff` réécrites, l'objet étant d'abord demandé par SHA. Avec
      `agents`, seuls les lots de ces assignés (ceux de l'hôte, pour qu'un
      seul exécuteur s'en charge). La lecture avance par curseur
      (`cursor` → `out["cursor"]`) : au plus `scan` candidats par passe, le
      suivant reprend après le dernier inspecté et revient au début en fin de
      liste — un premier push n'attend jamais derrière des lots à jour (B2
      de cx1) ;
    * **analyse inconnue retentée** : au plus `limit` lots `intake` dont la
      dernière analyse est inconnue depuis `retry_after_s` sont réanalysés
      (prise exclusive : deux exécuteurs ne le font pas ensemble) ; une
      empreinte manuelle n'est jamais réécrite.

    Rend `{refreshed: [...], analyzed: [...], errors: [...], cursor}`."""
    out: dict = {"refreshed": [], "analyzed": [], "errors": [], "cursor": 0}
    store = storage.of(db).work_footprints
    try:
        candidates = store.refresh_candidates(
            limit=scan, after_id=cursor,
            assignees=sorted(agents) if agents is not None else None)
    except Exception as exc:  # noqa: BLE001 - base sans 0519 : rien à faire
        out["errors"].append("refresh candidates: %s" % exc)
        candidates = []
    # une page incomplète est la fin de la liste : la passe suivante reprend
    # au début ; sinon après le dernier candidat inspecté
    out["cursor"] = int(candidates[-1]["id"]) if len(candidates) >= scan else 0
    done = 0
    clones: dict = {}
    for row in candidates:
        try:
            clone = _clone_and_target(cfg, row)[0]
            if clone:
                clones.setdefault(clone, set()).add(row["branch"])
        except Exception as exc:  # noqa: BLE001 - un lot illisible n'arrête pas la passe
            out["errors"].append("lot #%s: refresh: %s" % (row.get("id"), exc))
    tips = {clone: _published_tips(clone, branches) for clone, branches in clones.items()}
    for row in candidates:
        if done >= limit:
            out["cursor"] = int(row["id"]) - 1
            break
        try:
            clone, _target = _clone_and_target(cfg, row)
            if not clone:
                continue
            tip = tips.get(clone, {}).get(row["branch"]) or ""
            if not tip or (row.get("has_diff") and (row.get("diff_head") or "") == tip):
                continue
            done += 1
            _ensure_commit(clone, tip)
            result = refresh(db, cfg, int(row["id"]), actor=actor, head=tip)
            out["refreshed"].append({"lot": int(row["id"]), "head": tip,
                                     "paths": result.get("paths"),
                                     "changed": result.get("changed")})
        except Exception as exc:  # noqa: BLE001 - un lot illisible n'arrête pas la passe
            out["errors"].append("lot #%s: refresh: %s" % (row.get("id"), exc))
    try:
        # seuls les dépôts dont cet hôte a un clone : un hôte sans clone
        # repousserait l'essai d'un autre de `retry_after_s` sans rien savoir
        from . import intake_neighbors
        apps = [app for app in store.unknown_apps()
                if intake_neighbors.resolve_clone(cfg, app)]
        claimed = (store.claim_unknown(retry_after_s=retry_after_s, limit=limit, apps=apps)
                   if apps else [])
    except Exception as exc:  # noqa: BLE001
        out["errors"].append("unknown analyses: %s" % exc)
        claimed = []
    for row in claimed:
        lot = int(row["work_item_id"])
        try:
            item = work.get(db, lot)
            if item is None:
                continue
            analysis = record_estimate(db, cfg, item, actor=actor)
            if analysis is not None:
                out["analyzed"].append({"lot": lot, "status": analysis["status"],
                                        "footprint": analysis["footprint"]})
        except Exception as exc:  # noqa: BLE001
            out["errors"].append("lot #%s: analysis: %s" % (lot, exc))
    return out


def describe(db, item_id: int) -> dict:
    store = storage.of(db).work_footprints
    rows = store.for_items([item_id])
    try:
        analysis = store.analyses([item_id]).get(int(item_id))
    except Exception:  # noqa: BLE001 - base sans 0519
        analysis = None
    try:
        cap = store.cap_reached(item_id)
    except Exception:  # noqa: BLE001
        cap = None
    item = work.get(db, item_id) or {}
    return {"id": int(item_id),
            "paths": sorted({r["path"] for r in rows}),
            "rows": rows,
            "analysis": analysis,
            "policy": policy_of(db, item.get("app") or ""),
            "cap": cap,
            "overlapping": store.overlapping(item_id)}


def policy_line(policy: dict) -> str:
    return ("unknown footprint: %s; in-flight cap: %s; shared paths: %s%s" % (
        policy.get("unknown_policy"),
        policy.get("max_in_flight") or "none",
        ", ".join(policy.get("shared_paths") or ()) or "none",
        " (default)" if policy.get("default") else
        " (set by %s)" % policy.get("updated_by") if policy.get("updated_by") else ""))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def add_parser(sub, func):
    p = sub.add_parser(
        "footprint",
        help="show or set a lot's footprint (files/modules it touches, #3185): the "
             "scheduler never gives a lot whose footprint overlaps a lot in progress "
             "in the same repository")
    p.add_argument("id", type=int)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--set", nargs="+", metavar="PATH", dest="paths",
                      help="replace the estimated footprint (files or directories, "
                           "relative to the repository root; `.` is the whole "
                           "repository)")
    mode.add_argument("--clear", action="store_true",
                      help="remove the estimated footprint (the diff rows stay)")
    mode.add_argument("--clear-diff", action="store_true", dest="clear_diff",
                      help="remove the diff rows (e.g. computed on a wrong base); "
                           "pilot gesture, --refresh recomputes them")
    mode.add_argument("--estimate", action="store_true",
                      help="rerun the impact analysis (cited paths, identifiers found "
                           "in the repository; read-only, bounded budget, #4818)")
    mode.add_argument("--refresh", action="store_true",
                      help="replace the diff rows from the branch's actual diff against "
                           "its target (branch target, else the project's declared "
                           "target, else the repository default)")
    mode.add_argument("--release", action="store_true",
                      help="release the lot's occupation without closing it (#6092): "
                           "an intake, build or blocked lot goes back to intake without "
                           "assignee; branch, milestones, footprint and external-executor "
                           "reservation stay (the assignee, the reserved executor, a human "
                           "or a pilot)")
    p.add_argument("--repo", help="local clone of the lot's repository (without one, "
                                  "--refresh reads the diff at the forge)")
    p.add_argument("--forge", action="store_true",
                   help="with --refresh: read the diff at the forge (compare API) even "
                        "when a local clone exists")
    p.add_argument("--reason", default="", help="with --release: why (journaled)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--actor", default="")
    p.set_defaults(func=func)
    return p


def run(cfg, db, args) -> int:
    actor = args.actor or "ameesh"
    if work.get(db, args.id) is None:
        raise work.WorkError("lot %s not found" % args.id)
    if (args.paths or args.clear or args.clear_diff) and not work.is_pilot(cfg, db, actor):
        # une empreinte posée à la main peut lever une attente : geste de
        # pilote, comme l'exception §4 (`--estimate`/`--refresh` sont
        # déterministes et restent ouverts)
        raise work.WorkError("footprint --set/--clear/--clear-diff refused: %s is neither "
                             "a human nor an orchestrator/design agent (pilot gesture)"
                             % (actor or "nobody"))
    if getattr(args, "forge", False) and not args.refresh:
        raise work.WorkError("--forge goes with --refresh")
    if getattr(args, "forge", False) and args.repo:
        raise work.WorkError("--forge and --repo are exclusive: the diff is read at the "
                             "forge or in that clone")
    refreshed = None
    released = None
    if getattr(args, "release", False):
        # B1 de cx1 : l'autorité de la libération est l'identité liée de la
        # session, jamais un `--actor` emprunté (même garde que les jalons) ;
        # le journal nomme cet acteur vérifié
        actor = work.milestone_actor(cfg, db, args.actor, kind="occupation",
                                     what="release")
        released = release(db, cfg, args.id, actor=actor, reason=args.reason or "")
    elif args.paths:
        set_paths(db, args.id, args.paths, actor=actor)
    elif args.clear:
        storage.of(db).work_footprints.replace(args.id, "manual", [], actor=actor,
                                               replaces=ESTIMATE_SOURCES)
    elif args.clear_diff:
        storage.of(db).work_footprints.replace(args.id, "diff", [], actor=actor)
    elif args.estimate:
        item = work.get(db, args.id)
        manual = any(row["source"] == "manual"
                     for row in storage.of(db).work_footprints.for_items([args.id]))
        if manual:
            # le manuel remplace l'estimation : --estimate ne ré-ajoute pas
            # des lignes `intake` sous une correction de pilote.
            print("lot #%d: manual footprint set (--set), estimate not written — "
                  "change it with --set PATH…, or --clear then --estimate" % args.id)
        else:
            analysis = record_estimate(db, cfg, item, actor=actor, repo=args.repo)
            if analysis is not None and not args.json:
                print("lot #%d: %s" % (args.id, analysis["note"]))
            elif analysis is None and not args.json:
                print("lot #%d: estimate not written: a manual footprint or a basket with an "
                      "unknown line — the branch diff or --set PATH… settles it" % args.id)
    elif args.refresh:
        refreshed = refresh(db, cfg, args.id, actor=actor, repo=args.repo,
                            forge=bool(getattr(args, "forge", False)))
    found = describe(db, args.id)
    if released is not None:
        found["release"] = released
        if released.get("warning"):
            print("warning: %s" % released["warning"], file=sys.stderr)
        if not args.json:
            print("lot #%d: %s" % (args.id, (
                "occupation released (%s → intake, no assignee); the lot stays open"
                % released["before"]) if released["released"]
                else "occupies nothing (%s): nothing released"
                % (released.get("reason") or "intake, no assignee")))
    if refreshed is not None:
        found["refresh"] = {key: refreshed.get(key)
                            for key in ("target", "base", "fresh", "source", "repository")}
        if not refreshed.get("fresh"):
            print("warning: lot #%d: base %s of %s was not proven fresh (the clone's "
                  "last fetch only): fetch it, or rerun when the forge answers"
                  % (args.id, refreshed.get("base") or "?",
                     refreshed.get("target") or "?"), file=sys.stderr)
        elif not args.json:
            print("lot #%d: diff base %s @%s (fresh%s)" % (
                args.id, refreshed["target"], (refreshed.get("base") or "?")[:12],
                ", read at the forge %s" % refreshed.get("repository")
                if refreshed.get("source") == "forge" else ""))
    if args.json:
        print(json.dumps(found, ensure_ascii=False, indent=2, default=str))
        return 0
    if not found["paths"]:
        print("lot #%d: no known footprint" % args.id)
        _print_analysis(found)
        return 0
    sources: dict = {}
    for row in found["rows"]:
        sources.setdefault(row["path"], []).append(row["source"])
    confidence = {p["path"]: p.get("confidence")
                  for p in ((found.get("analysis") or {}).get("paths") or ())}
    print("lot #%d footprint:" % args.id)
    for path in found["paths"]:
        print("  %s  (%s%s)" % (_path_label(path), ", ".join(sources.get(path, [])),
                                ", %s" % confidence[path] if path in confidence else ""))
    _print_analysis(found)
    seen = set()
    for row in found["overlapping"]:
        if int(row["id"]) in seen:
            continue
        seen.add(int(row["id"]))
        if row.get("human_wait"):
            # #7940 : le hold d'attente humaine tient depuis plus de 24 h ; le
            # chevauchement reste visible pour l'information, mais ne retient
            # plus un démarrage (avertissement journalisé des deux côtés).
            print("human wait #%d (%s%s, hold since %s): %s ~ %s — not blocking "
                  "(#7940)" % (
                      int(row["id"]), row["state"],
                      ", %s" % row["assignee"] if row.get("assignee") else "",
                      _hold_since(row.get("human_hold_ts")),
                      _path_label(row["path"]), _path_label(row["other_path"])))
            continue
        if row.get("released"):
            # #11743 : hold, réveil daté non échu ou build dormant — le
            # chevauchement reste visible pour l'information, mais ne retient
            # plus le démarrage (avertissement journalisé des deux côtés).
            reason = row.get("release_reason")
            if reason == "scheduled":
                detail = "scheduled wake %s" % _hold_since(row.get("wake_ts"))
            elif reason == "dormant_build":
                detail = "build dormant for over 2 h (no commit or turn)"
            else:
                since = row.get("release_since")
                if since is None:
                    since = row.get("human_hold_ts")
                detail = "hold since %s" % _hold_since(since)
            print("released #%d (%s%s, %s): %s ~ %s — not blocking (#11743)" % (
                int(row["id"]), row["state"],
                ", %s" % row["assignee"] if row.get("assignee") else "",
                detail,
                _path_label(row["path"]), _path_label(row["other_path"])))
            continue
        if row.get("start_on"):
            # #7760 : la dépendance déclarée sur un lot validé permet de
            # démarrer sur sa tête gelée ; ce n'est pas une attente de fusion
            # pour le démarrage.
            print("starts on #%d (%s%s, frozen %s): %s ~ %s" % (
                int(row["id"]), row["state"],
                ", %s" % row["assignee"] if row.get("assignee") else "",
                (row.get("other_frozen_sha") or "?")[:12],
                _path_label(row["path"]), _path_label(row["other_path"])))
            continue
        print("overlaps #%d (%s%s): %s ~ %s" % (
            int(row["id"]), row["state"],
            ", %s" % row["assignee"] if row.get("assignee") else "",
            _path_label(row["path"]), _path_label(row["other_path"])))
    if found.get("cap"):
        print("repository in-flight cap reached: %s/%s" % (
            found["cap"]["in_flight"], found["cap"]["cap"]))
    return 0


def _print_analysis(found: dict) -> None:
    analysis = found.get("analysis")
    if analysis:
        print("impact analysis: %s%s, %s ms, %s git call(s), attempt %s, by %s" % (
            analysis.get("status"),
            " (%s)" % analysis["reason"] if analysis.get("reason") else "",
            analysis.get("elapsed_ms"), analysis.get("git_calls"),
            analysis.get("attempts"), analysis.get("analyzed_by")))
        weak = analysis.get("weak") or ()
        if weak:
            print("  weak (not held): %s" % ", ".join(w["path"] for w in weak))
    print("repository policy: %s" % policy_line(found.get("policy") or {}))


# --------------------------------------------------------------------------
# politique du dépôt : CLI (#4818)
# --------------------------------------------------------------------------

def add_policy_parser(sub, func):
    p = sub.add_parser(
        "footprint-policy",
        help="#4818: show or set a repository's footprint policy — unknown footprint "
             "(open, or repository: held as the whole repository), in-flight cap, "
             "shared paths ignored for overlap (pilot gesture)")
    p.add_argument("app", nargs="?", help="the repository (lot `app`); all policies without")
    p.add_argument("--unknown", choices=UNKNOWN_POLICIES, dest="unknown_policy")
    cap = p.add_mutually_exclusive_group()
    cap.add_argument("--max-in-flight", type=int, dest="max_in_flight", metavar="N",
                     help="at most N lots in progress in the repository (packet "
                          "vehicles not counted)")
    cap.add_argument("--no-cap", action="store_true", dest="no_cap")
    shared = p.add_mutually_exclusive_group()
    shared.add_argument("--shared", nargs="+", metavar="PATH", dest="shared_paths",
                        help="replace the shared paths (trivial merge: changelog, "
                             "locale index…), ignored for overlap")
    shared.add_argument("--no-shared", action="store_true", dest="no_shared")
    p.add_argument("--json", action="store_true")
    p.add_argument("--actor", default="")
    p.set_defaults(func=func)
    return p


def run_policy(cfg, db, args) -> int:
    actor = args.actor or "ameesh"
    changing = (args.unknown_policy or args.max_in_flight is not None or args.no_cap
                or args.shared_paths or args.no_shared)
    if changing:
        if not args.app:
            raise work.WorkError("footprint-policy: name the repository (app) to change")
        if not work.is_pilot(cfg, db, actor):
            raise work.WorkError("footprint-policy refused: %s is neither a human nor an "
                                 "orchestrator/design agent (pilot gesture)"
                                 % (actor or "nobody"))
        if args.max_in_flight is not None and args.max_in_flight < 1:
            raise work.WorkError("--max-in-flight: at least 1 (or --no-cap)")
        shared = None
        if args.no_shared:
            shared = []
        elif args.shared_paths:
            bad = [p for p in args.shared_paths if normalize(p) is None]
            if bad:
                raise work.WorkError("invalid shared path(s), relative to the repository "
                                     "root: %s" % ", ".join(bad))
            shared = _clean(args.shared_paths)
        result = storage.of(db).work_footprints.set_policy(
            args.app.strip(), actor=actor, unknown_policy=args.unknown_policy,
            max_in_flight=args.max_in_flight, clear_cap=args.no_cap, shared_paths=shared)
        if result.get("lots") and not args.json:
            print("%s: unknown footprint %s on %d open lot(s): %s" % (
                args.app.strip(),
                "held as the whole repository" if result["after"]["unknown_policy"]
                == "repository" else "released",
                len(result["lots"]), ", ".join("#%d" % i for i in result["lots"][:20])))
        if result["changed"]:
            from . import events
            try:
                events.record(db, "footprint.policy", args.app.strip()[:300],
                              project=args.app.strip(), actor=actor,
                              before=result["before"], after=result["after"])
            except Exception as exc:  # noqa: BLE001 - la politique est posée
                print("warning: policy change not journaled in events: %s" % exc,
                      file=sys.stderr)
    if args.app:
        found = {args.app.strip(): policy_of(db, args.app)}
    else:
        found = {app: dict(row, default=False) for app, row in
                 storage.of(db).work_footprints.policies().items()}
    if args.json:
        print(json.dumps(found, ensure_ascii=False, indent=2, default=str))
        return 0
    if not found:
        print("no repository footprint policy set (default: %s)"
              % policy_line(default_policy("")))
    for app, policy in sorted(found.items()):
        print("%s: %s" % (app, policy_line(policy)))
    return 0

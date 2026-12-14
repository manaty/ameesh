# SPDX-License-Identifier: AGPL-3.0-only
"""#10439 : holds de déploiement par composant hors staging (étude #10426 V5).

Un lot livré (`delivered`, ou l'orthographe historique `merged`) dont le
diff touche un composant posé **hors staging** (geste root, poste) porte une
retenue `hold_undeployed` par composant, levée automatiquement par la
première de ces quatre issues (étude, axe 6) :

1. la sonde montre, sur **tous** les hôtes requis du composant, une version
   qui contient la release active — donc le commit de fusion du lot ;
2. le composant n'a aucun hôte requis (tous reportables, §14) : le hold
   n'est pas posé ;
3. la sonde reste **non concluante** au-delà de la borne d'âge du chemin de
   pose : le hold est levé avec la trace « pose non vérifiée » ;
4. le décalage atteint la borne du chemin de pose (âge pour un geste root,
   releases actives manquées pour le poste) : le hold est levé et sa note
   cite le lot de pose hôte × composant de V4 (`component_drift`).

**Aucun nouvel état, aucune nouvelle table.** Le hold est une note `hold:`
du journal du lot, comme #7847 ; le débit la lit déjà sous
`hold_undeployed` (jamais humain, une ligne par lot). Chaque composant a son
acteur mécanique `ameesh:undeployed:<composant>` : une levée ne retire que
la retenue de son propre auteur (`planned_waits.active_holds`), donc les
composants se lèvent indépendamment. L'écriture passe par le port de
stockage, sous le verrou du lot : l'acteur synthétique n'a pas d'identité de
session liée, `work.note` refuserait une levée (`check_wait_note`), et une
note mécanique n'est pas un geste de pilote.

**Observation seule tant que le bloc `deployed` est absent** (comme V4) :
aucune pose, aucune levée. Le passage est branché sur
`ameesh staging-components --reconcile`, déjà appelé toutes les dix minutes
par la minuterie des VM d'agents. Aucun nom d'hôte ni de client dans le
moteur (§7) : les hôtes requis viennent du rapport V3.
"""
from __future__ import annotations

from dataclasses import dataclass
import time

from . import component_drift
from . import component_report as cr
from . import deployed_components as dc
from . import deployed_paths as dp
from . import mechanics
from . import planned_waits
from . import storage
from . import work
from . import work_lifecycle as lifecycle

SCHEMA = "ameesh-undeployed-holds/1"
#: L'acteur mécanique d'un composant. Le suffixe est le nom du registre.
ACTOR_PREFIX = "ameesh:undeployed:"
#: Fenêtre des attestations lues : la minuterie passe toutes les dix minutes
#: et une borne de pose vaut au plus quelques jours. Sept jours couvrent un
#: hôte arrêté sans rouvrir un historique ancien.
ATTESTATION_WINDOW_DAYS = 7
ATTESTATION_LIMIT = 200
#: Fenêtre de recherche des notes mécaniques encore actives (nettoyage d'un
#: hold dont le lot a changé d'état hors du passage normal).
HOLD_WINDOW_DAYS = 30


class HoldError(ValueError):
    """La carte ou le registre est inutilisable : rien n'est écrit."""


@dataclass(frozen=True)
class Lot:
    """Un lot livré candidat, avec les composants que son diff touche."""
    id: int
    title: str
    merge_sha: str
    activated_at: float
    touches: tuple[dp.Touch, ...]
    unknown_paths: tuple[str, ...] = ()
    invalid_changes: int = 0
    paths: tuple[str, ...] = ()
    state: str = lifecycle.DELIVERY_RECORDED
    #: #10439 (B de cx2) : l'empreinte `diff` prouve-t-elle le diff complet ?
    #: Absente, sans tête, mêlant plusieurs têtes ou prise sur une autre tête
    #: que celle gelée/fusionnée, elle ne prouve rien : le lot est non
    #: concluant et retient tous les composants hors staging.
    diff_complete: bool = True

    @property
    def conclusive(self) -> bool:
        """Le diff est-il entièrement déclaré dans la carte ?"""
        return (self.diff_complete and not self.unknown_paths
                and not self.invalid_changes)


@dataclass(frozen=True)
class Plan:
    """Un geste de hold : pose, levée, ou rien (none)."""
    lot: int
    component: str
    placement: str
    action: str
    reason: str
    note: str = ""
    version: str = ""
    hosts: tuple[str, ...] = ()
    footprint_lots: tuple[int, ...] = ()
    fingerprints: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"lot": self.lot, "component": self.component,
                "placement": self.placement, "action": self.action,
                "reason": self.reason, "note": self.note,
                "version": self.version, "hosts": list(self.hosts),
                "footprint_lots": list(self.footprint_lots),
                "fingerprints": list(self.fingerprints)}


def actor(component: str) -> str:
    """L'acteur mécanique d'un composant hors staging."""
    return ACTOR_PREFIX + str(component)


def component_of(actor_name: str) -> str | None:
    """Le composant d'un acteur mécanique, sinon None (acteur ordinaire)."""
    text = str(actor_name or "")
    if not text.startswith(ACTOR_PREFIX):
        return None
    name = text[len(ACTOR_PREFIX):].strip()
    return name or None


def _release_label(release) -> str:
    if release is None:
        return "release inconnue"
    version = "v%s " % release.version if release.version else ""
    return "%s%s" % (version, (release.sha or "")[:12])


def _hosts_text(hosts) -> str:
    return ", ".join(hosts) if hosts else "aucun"


def _required_pairs(report: cr.Report, component: str) -> list[cr.Pair]:
    """Les paires qui comptent pour la pose : les hôtes requis de §14, plus
    un poste attesté en ligne (V4, `component_drift._liable`)."""
    return [pair for pair in report.pairs
            if pair.component == component and component_drift._liable(pair)]


def _beyond(report: cr.Report, pairs, bounds) -> tuple[bool, str]:
    """La première paire au-delà de la borne de son chemin de pose."""
    for pair in sorted(pairs, key=lambda p: (p.host, p.component)):
        beyond, why = component_drift._beyond(report, pair, bounds)
        if beyond:
            return True, "%s : %s" % (pair.host, why)
    return False, ""


def _components(lot: Lot, registry: dc.Registry) -> dict[str, dc.Component]:
    """Les composants hors staging à retenir pour ce lot.

    Un diff non concluant (chemin inconnu, changement mal formé) retient
    **tous** les composants hors staging : le doute est conservateur. Un
    diff déclaré ne retient que les composants que ses chemins touchent.
    """
    if not lot.conclusive:
        return {component.name: component for component in registry.components
                if component.placement != "staging"}
    out: dict[str, dc.Component] = {}
    for touch in lot.touches:
        if touch.placement == "staging":
            continue
        try:
            out[touch.component] = registry.get(touch.component)
        except KeyError:
            continue
    return out


def assess(lots, *, report: cr.Report, bounds, registry: dc.Registry,
           current, now: float | None = None,
           footprint_lots=None) -> tuple[Plan, ...]:
    """Les gestes de hold, sans écrire. Fonction pure, témoin-testable.

    ``lots`` : les ``Lot`` candidats ; ``current`` : ``{lot: {composant:
    since}}`` des retenues mécaniques encore actives ; ``footprint_lots`` :
    ``{(hôte, composant): lot}`` des lots de pose V4 ouverts.
    """
    now = time.time() if now is None else float(now)
    if bounds is None or report.release is None or not report.stable:
        return ()
    current = current or {}
    footprint_lots = dict(footprint_lots or ())
    plans: list[Plan] = []
    for lot in lots:
        held = dict(current.get(int(lot.id)) or {})
        if lot.state not in (lifecycle.DELIVERY_RECORDED, "merged"):
            # Lot promu ou fermé : un hold résiduel n'a plus d'objet.
            for name in sorted(held):
                plans.append(Plan(
                    int(lot.id), name, "", "lift",
                    "lot terminé : le hold n'a plus d'objet",
                    note="unhold: lot terminé — %s : le hold n'a plus "
                         "d'objet" % name,
                    version=_release_label(report.release)))
            continue
        components = _components(lot, registry)
        for name in sorted(components):
            component = components[name]
            pairs = _required_pairs(report, name)
            if not pairs:
                if name in held:
                    plans.append(Plan(
                        int(lot.id), name, component.placement, "lift",
                        "issue 2 : aucun hôte requis (tous reportables, §14)",
                        note="unhold: aucun hôte requis — %s : tous les "
                             "hôtes sont reportables (§14) ; le lot de pose "
                             "V4 suit le décalage" % name,
                        version=_release_label(report.release)))
                continue
            if all(pair.state == dc.UP_TO_DATE for pair in pairs):
                if name in held:
                    plans.append(Plan(
                        int(lot.id), name, component.placement, "lift",
                        "issue 1 : sonde à jour sur tous les hôtes requis",
                        note="unhold: déploiement constaté — %s : %s est "
                             "posé sur tous les hôtes requis (%s)" % (
                                 name, _release_label(report.release),
                                 _hosts_text(sorted(pair.host
                                                    for pair in pairs))),
                        version=_release_label(report.release),
                        hosts=tuple(sorted(pair.host for pair in pairs))))
                continue
            age = max(0.0, now - float(lot.activated_at or now))
            conclusive = [pair for pair in pairs
                          if pair.state == dc.INCONCLUSIVE]
            if conclusive and age > float(bounds.root_age_seconds):
                # Au-delà de la borne, on ne pose pas : le lot de pose reprend
                # le suivi. Une levée ne s'écrit que si une retenue existe.
                if name in held:
                    detail = "; ".join("%s : %s" % (pair.host,
                                                    pair.detail or "?")
                                       for pair in conclusive[:3])
                    plans.append(Plan(
                        int(lot.id), name, component.placement, "lift",
                        "issue 3 : sonde non concluante au-delà de la borne "
                        "(%d s > %d s)" % (int(age),
                                           int(bounds.root_age_seconds)),
                        note="unhold: pose non vérifiée au-delà de la borne — "
                             "%s : sonde non concluante (%s) ; le lot de pose "
                             "reprend le suivi" % (name, detail),
                        version=_release_label(report.release),
                        hosts=tuple(sorted(pair.host for pair in pairs))))
                continue
            beyond, why = _beyond(report, pairs, bounds)
            if beyond:
                # Au-delà de la borne, V4 (le lot de pose) reprend le suivi :
                # aucune retenue n'est posée ; la levée ne cite le lot de pose
                # que s'il y avait une retenue à lever.
                if name in held:
                    found = []
                    fingerprints = []
                    for pair in pairs:
                        over, _ = component_drift._beyond(report, pair, bounds)
                        if not over:
                            continue
                        source = component_drift.source_for(
                            pair.host, pair.component)
                        fingerprints.append(source)
                        lot_id = footprint_lots.get(
                            (pair.host, pair.component))
                        if lot_id is not None:
                            found.append(int(lot_id))
                    citation = ("lot de pose %s" % ", ".join(
                        "#%d" % lot_id for lot_id in sorted(set(found)))
                        if found else "empreinte %s" % ", ".join(fingerprints))
                    plans.append(Plan(
                        int(lot.id), name, component.placement, "lift",
                        "issue 4 : décalage au-delà de la borne (%s)" % why,
                        note="unhold: borne de pose atteinte — %s : %s ; "
                             "renvoi au %s" % (name, why, citation),
                        version=_release_label(report.release),
                        hosts=tuple(sorted(pair.host for pair in pairs)),
                        footprint_lots=tuple(sorted(set(found))),
                        fingerprints=tuple(fingerprints)))
                continue
            if name not in held:
                note = ("hold: attente déploiement — %s (%s, exécutant %s), "
                        "%s : non posé sur tous les hôtes requis (%s) ; "
                        "levée par la sonde, la borne de pose ou le lot de "
                        "pose" % (name, component.placement or "?",
                                  component.executor or "?",
                                  _release_label(report.release),
                                  _hosts_text(sorted(pair.host for pair in pairs))))
                plans.append(Plan(
                    int(lot.id), name, component.placement, "pose",
                    "composant hors staging non posé sur tous les hôtes requis",
                    note=note, version=_release_label(report.release),
                    hosts=tuple(sorted(pair.host for pair in pairs))))
        if lot.conclusive:
            for name in sorted(set(held) - set(components)):
                # Le composant n'est plus déclaré par la carte : la
                # dépendance a disparu, la retenue n'a plus d'objet.
                plans.append(Plan(
                    int(lot.id), name, "", "lift",
                    "composant plus touché par le diff",
                    note="unhold: composant plus touché — %s : la carte du "
                         "diff ne le déclare plus" % name,
                    version=_release_label(report.release)))
    return tuple(plans)


# --------------------------------------------------------------------------
# lecture et écriture en base
# --------------------------------------------------------------------------

def _attestations(db) -> list[dict]:
    return list(storage.of(db).events.recent_type(
        "staging.attested", ATTESTATION_WINDOW_DAYS, ATTESTATION_LIMIT) or ())


def _candidates(db, attestations) -> dict[int, dict]:
    """Les lots livrés à examiner, **toutes releases récentes confondues**.

    Une attestation ne nomme que les lots demandés par son run de staging
    (`lots`/`lots_inactifs`, #9623), pas tout le contenu actif. Filtrer sur
    la seule release active perdait donc un lot livré dans une release
    intermédiaire si une autre s'attestait avant le passage suivant : sans
    note encore posée, il disparaissait des candidats (B de cx2, #10439).
    On lit toutes les attestations de la fenêtre et on garde l'activation la
    plus ancienne connue de chaque lot ; les lots qui portent encore une note
    mécanique restent candidats pour que leur levée soit toujours possible.
    """
    out: dict[int, dict] = {}
    for event in reversed(list(attestations or ())):   # du plus ancien au plus récent
        data = event.get("data") or {}
        if not str(data.get("sha") or ""):
            continue
        try:
            at = float(event.get("ts") or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        for key in ("lots", "lots_inactifs"):
            for raw in data.get(key) or ():
                try:
                    ident = int(raw)
                except (TypeError, ValueError):
                    continue
                entry = out.setdefault(ident, {"activated_at": at or None})
                if at and (entry["activated_at"] is None
                           or at < entry["activated_at"]):
                    entry["activated_at"] = at
    for row in _mechanical_lots(db):
        out.setdefault(int(row["work_item_id"]), {"activated_at": None})
    return out


def _mechanical_lots(db) -> list[dict]:
    """Les lots qui portent une note mécanique récente (pose ou levée).

    Lecture bornée et indexée par le préfixe de note, comme le débit : on ne
    relit pas le journal entier. Une note plus ancienne qu'un hold encore
    actif serait un passage arrêté depuis plus de 30 jours ; le lot reste
    alors dans les attestations ou sera repris par la prochaine livraison.
    """
    prefix = ACTOR_PREFIX.replace("_", r"\_") + "%"
    return [dict(row) for row in db.query(
        "SELECT DISTINCT work_item_id FROM work_item_events"
        " WHERE actor LIKE %s"
        "   AND created_at > now() - (%s * interval '1 day')"
        "   AND (btrim(note) ILIKE 'hold:%%' OR btrim(note) ILIKE 'unhold:%%')",
        (prefix, HOLD_WINDOW_DAYS)) or ()]


def _current_holds(db, cfg, lots) -> dict[int, dict[str, float]]:
    """Les retenues mécaniques actives, par lot et par composant."""
    ids = sorted({int(lot) for lot in lots})
    if not ids:
        return {}
    events = storage.of(db).progress.lot_hold_events(
        ids, planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    out: dict[int, dict[str, float]] = {}
    for ident, by_actor in (holds or {}).items():
        for actor_name, hold in (by_actor or {}).items():
            name = component_of(actor_name)
            if name is None:
                continue
            try:
                since = float(hold.get("since") or 0.0)
            except (TypeError, ValueError):
                since = 0.0
            out.setdefault(int(ident), {})[name] = since
    return out


def _footprint_lots(db, components, hosts) -> dict[tuple[str, str], int]:
    """Les lots de pose V4 ouverts, par (hôte, composant)."""
    out: dict[tuple[str, str], int] = {}
    for component in sorted(set(components)):
        for host in sorted(set(hosts)):
            source = component_drift.source_for(host, component)
            for row in work.with_source(db, source, limit=0):
                if row.get("state") in component_drift.OCCUPIED_STATES:
                    out[(host, component)] = int(row["id"])
                    break
    return out


def _diff_changes(rows, *, frozen_sha: str = "",
                  merge_sha: str = "") -> tuple[list[dp.Change], bool]:
    """Le diff du lot, reconstruit de son empreinte `diff`, et sa complétude.

    L'empreinte `diff` est écrite d'un seul tenant pour une tête (`head`) par
    `work_footprints.refresh`, avec ``--no-renames`` : un renommage y figure
    par ses deux chemins et une suppression par son chemin, donc le mapping
    des composants est complet. Une empreinte absente, sans tête, mêlant
    plusieurs têtes, ou dont la tête ne peut être comparée à aucune preuve de
    gel ou de fusion ne prouve rien : ``([], False)``, et l'appelant traite le
    lot comme non concluant (B de cx2, #10439). Sans tête de preuve, un
    snapshot ancien pourrait ne couvrir qu'une partie du diff. Les empreintes
    `manual`/`intake` sont une estimation, jamais un diff.
    """
    diff = [row for row in (rows or ())
            if str(row.get("source") or "") == "diff"
            and str(row.get("path") or "")]
    if not diff:
        return [], False
    heads = {str(row.get("head") or "") for row in diff}
    if len(heads) != 1:
        return [], False
    head = next(iter(heads))
    if not head:
        return [], False
    proof = str(frozen_sha or merge_sha or "")
    if not proof or head != proof:
        return [], False
    paths = sorted({str(row["path"]) for row in diff})
    return [dp.Change("M", path) for path in paths], True


def _lot_inputs(db, ident: int, candidate: dict, registry, path_map) -> Lot | None:
    item = work.get(db, int(ident))
    if item is None:
        return None
    state = str(item.get("state") or "")
    merge_sha = ""
    merged_at = 0.0
    frozen_sha = ""
    for milestone in storage.of(db).work.milestones(int(ident), None):
        if milestone.get("annulled"):
            continue
        if milestone.get("kind") == "merged" and milestone.get("sha"):
            merge_sha = str(milestone["sha"])
            try:
                merged_at = max(merged_at, float(milestone.get("at_ts") or 0.0))
            except (TypeError, ValueError):
                pass
        elif milestone.get("kind") == "frozen" and milestone.get("sha"):
            frozen_sha = str(milestone["sha"])
    rows = list(storage.of(db).work_footprints.for_items([int(ident)]) or ())
    changes, complete = _diff_changes(rows, frozen_sha=frozen_sha,
                                      merge_sha=merge_sha)
    impact = dp.components_touched(registry, path_map, changes)
    activated = candidate.get("activated_at") or merged_at or 0.0
    return Lot(id=int(ident), title=str(item.get("title") or ""),
               merge_sha=merge_sha, activated_at=float(activated),
               touches=impact.touches, unknown_paths=impact.unknown_paths,
               invalid_changes=impact.invalid_changes,
               paths=tuple(change.path for change in changes),
               state=state, diff_complete=complete)


def _write(db, lot: int, text: str, who: str) -> bool:
    """Écrit une note mécanique sous le verrou du lot, sans passer par les
    gardes de `work.note` (acteur synthétique sans identité liée).

    Une transition concurrente est vue sous le verrou : le hold n'est écrit
    que sur un lot encore livré, jamais sur un lot rouvert ou fermé.
    """
    if storage.is_remote(db):
        row = work.get(db, lot)
        if row is None or row.get("state") not in lifecycle.DELIVERED:
            return False
        storage.of(db).work.note(lot, row["state"], text, who, once=True)
        return True
    with db.transaction() as tx:
        row = storage.of(tx).work.lock(lot)
        if row is None or row.get("state") not in lifecycle.DELIVERED:
            return False
        storage.of(tx).work.note(lot, row["state"], text, who, once=True)
    return True


def _registry_and_map():
    from . import component_probes
    path = component_probes.registry_path()
    if path is None:
        raise HoldError("registre deploy/components.json absent")
    registry = dc.load_registry(path)
    map_path = path.parent / "deployed-paths.json"
    if not map_path.is_file():
        raise HoldError("carte deploy/deployed-paths.json absente")
    return registry, dp.load_path_map(map_path, registry)


def reconcile_from_db(db, cfg, report: cr.Report, *, dry_run: bool = False,
                      now: float | None = None) -> dict:
    """Le point d'entrée de la CLI : bornes compilées, puis pose et levées.

    Bloc ``deployed`` absent : observation seule, aucune écriture (le repli
    est l'état actuel, canon §5). Une lecture instable ne fait aucun geste.
    """
    now = time.time() if now is None else float(now)
    try:
        document = mechanics.configured(cfg)
    except mechanics.MechanicsError as exc:
        raise HoldError("canon illisible : %s" % exc) from exc
    bounds = document.deployed
    if bounds is None:
        return {"schema": SCHEMA, "bounds": None, "dry_run": dry_run,
                "reason": "bloc `deployed` absent : observation seule, "
                          "aucun hold de déploiement",
                "actions": []}
    if report.release is None or not report.stable:
        return {"schema": SCHEMA, "bounds": bounds.to_dict(),
                "dry_run": dry_run,
                "reason": "rapport instable ou release inconnue : aucun geste",
                "actions": []}
    registry, path_map = _registry_and_map()
    attestations = _attestations(db)
    candidates = _candidates(db, attestations)
    lots = []
    for ident, candidate in sorted(candidates.items()):
        lot = _lot_inputs(db, ident, candidate, registry, path_map)
        if lot is not None:
            lots.append(lot)
    current = _current_holds(db, cfg, [lot.id for lot in lots])
    components = {touch.component for lot in lots for touch in lot.touches}
    if any(not lot.conclusive for lot in lots):
        components.update(component.name for component in registry.components
                          if component.placement != "staging")
    hosts = {pair.host for pair in report.pairs
             if pair.component in components and component_drift._liable(pair)}
    footprints = _footprint_lots(db, components, hosts)
    plans = assess(lots, report=report, bounds=bounds, registry=registry,
                   current=current, now=now, footprint_lots=footprints)
    actions = []
    for plan in plans:
        if plan.action not in ("pose", "lift") or not plan.note:
            continue
        written = False
        if not dry_run:
            written = _write(db, plan.lot, plan.note, actor(plan.component))
        actions.append(dict(plan.to_dict(), written=written))
    return {"schema": SCHEMA, "bounds": bounds.to_dict(), "dry_run": dry_run,
            "reason": "", "lots": len(lots),
            "holds": {str(ident): sorted(names)
                      for ident, names in sorted(current.items())},
            "actions": actions}

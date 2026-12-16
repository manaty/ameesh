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

**Un diff prouvé, jamais deviné (#10474).** L'empreinte `diff` n'est qu'une
photographie d'une tête : quand le lot a été regelé depuis, sa tête ne couvre
pas le contenu livré et le lot retenait à tort tous les composants hors
staging (51 holds faux le 14/12). Le gel retenu est celui de la fusion, et à
défaut de correspondance le diff est recalculé depuis git à la preuve (delta
entre la tête de l'empreinte et la tête gelée, diff de la cible, ou diff du
commit de fusion qui a posé le lot). Git muet : le repli conservateur reste,
rare et compté (`unproven`).

**Aucun nouvel état, aucune nouvelle table.** Le hold est une note `hold:`
du journal du lot, comme #7847 ; le débit la lit déjà sous
`hold_undeployed` (jamais humain, une ligne par lot). Chaque composant a son
acteur mécanique `ameesh:undeployed:<composant>` : une levée ne retire que
la retenue de son propre auteur (`planned_waits.active_holds`), donc les
composants se lèvent indépendamment. L'écriture passe par le port de
stockage, sous le verrou du lot : l'acteur synthétique n'a pas d'identité de
session liée, `work.note` refuserait une levée (`check_wait_note`), et une
note mécanique n'est pas un geste de pilote.

**Pose root différée par le pilote (#10658).** Un pilote peut différer une
pose root par une décision datée et motivée, écrite sur le lot livré :
`unhold: pose différée — <composant> jusqu'au AAAA-MM-JJ : <motif>`. Tant
qu'elle vaut, la sonde ne repose pas la retenue du lot livré (elle lève celle
qu'elle aurait reposée) et porte, sur le lot de pose hôte × composant de V4
(ouvert s'il manque), un `hold: attente owner : …` que le débit range dans
les attentes externes ; une release postérieure reste couverte. Échue, ou
sur une version posée qui régresse (changement que git ne prouve pas
postérieur), elle ne couvre plus : la retenue revient au lot livré et celle
du lot de pose est levée.

**Observation seule tant que le bloc `deployed` est absent** (comme V4) :
aucune pose, aucune levée. Le passage est branché sur
`ameesh staging-components --reconcile`, déjà appelé toutes les dix minutes
par la minuterie des VM d'agents. Aucun nom d'hôte ni de client dans le
moteur (§7) : les hôtes requis viennent du rapport V3.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as _dt
import re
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


# --------------------------------------------------------------------------
# #10658 : pose root différée par décision du pilote
# --------------------------------------------------------------------------

#: La décision de différé, écrite par un pilote sur le lot livré : une levée
#: (`unhold:`), donc elle lève déjà toute la retenue du lot (#1664), datée
#: (`jusqu'au AAAA-MM-JJ[THH:MMZ]`) et motivée. Graphie anglaise acceptée.
DEFER_GRAMMAR = ("unhold: pose différée — <composant> jusqu'au AAAA-MM-JJ : "
                 "<motif>")
_DEFER = re.compile(
    r"^(?:unhold:\s*pose\s+diff[ée]r[ée]e|unhold:\s*deferred\s+install)"
    r"\s*[—–-]+\s*(?P<component>[A-Za-z0-9][A-Za-z0-9._-]*)\s+"
    r"(?:jusqu['’]?\s*(?:au|à|a)|until)\s+"
    r"(?P<until>\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?\s*Z?)?)"
    r"\s*:\s*(?P<reason>\S.*)$", re.I | re.S)
#: La version posée constatée à la pose de la retenue du lot de pose : la
#: référence d'une régression.
#: B de docs-01 : un composant root à empreinte publie son tag (`v2.32.4`),
#: pas un sha ; les deux sont des références.
_BASELINE = re.compile(
    r"\[posé\s+(?P<sha>[0-9a-f]{7,40}|v?\d+\.\d+\.\d+|\?)\]", re.I)
_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


@dataclass(frozen=True)
class Deferral:
    """Une pose root différée par un pilote, pour un lot × composant."""
    lot: int
    component: str
    by: str
    since: float
    until: float
    reason: str


def _parse_until(text: str) -> float | None:
    raw = str(text or "").strip().upper().rstrip("Z").strip()
    for fmt, extra in (("%Y-%m-%d", 86400.0), ("%Y-%m-%dT%H:%M", 0.0),
                       ("%Y-%m-%d %H:%M", 0.0), ("%Y-%m-%dT%H:%M:%S", 0.0),
                       ("%Y-%m-%d %H:%M:%S", 0.0)):
        try:
            moment = _dt.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        # Une date seule vaut jusqu'à la fin de ce jour (UTC).
        return moment.replace(tzinfo=_dt.timezone.utc).timestamp() + extra
    return None


def parse_deferral(text) -> tuple[str, float, str] | None:
    """``(composant, échéance, motif)`` d'une note de différé, sinon None.

    Sans date lisible ou sans motif, la note n'est pas une décision : elle
    reste une levée ordinaire et la sonde repose la retenue."""
    match = _DEFER.match(str(text or "").strip())
    if not match:
        return None
    until = _parse_until(match.group("until"))
    reason = " ".join(match.group("reason").split())
    if until is None or not reason:
        return None
    return match.group("component"), until, reason


def deferrals_from_events(events, allowed) -> dict[int, dict[str, Deferral]]:
    """Les décisions de différé, la plus récente par lot × composant.

    Seul un pilote décide (``allowed``, la même autorité que la levée d'un
    hold) : la note d'un autre auteur n'est qu'une levée de sa retenue."""
    out: dict[int, dict[str, Deferral]] = {}
    ordered = sorted(events or (), key=lambda e: (
        float(e.get("created_ts") or 0.0), int(e.get("id") or 0)))
    for event in ordered:
        parsed = parse_deferral(event.get("note"))
        who = str(event.get("actor") or "")
        if parsed is None or not who or not allowed(who):
            continue
        name, until, reason = parsed
        ident = int(event["work_item_id"])
        out.setdefault(ident, {})[name] = Deferral(
            ident, name, who, float(event.get("created_ts") or 0.0),
            until, reason)
    return out


def _stamp(seconds: float) -> str:
    return _dt.datetime.fromtimestamp(
        float(seconds), _dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def baseline_of(note) -> str | None:
    """La version posée relevée dans une retenue de lot de pose, ``"?"`` si
    inconnue, None si la note n'en porte pas."""
    match = _BASELINE.search(str(note or ""))
    return match.group("sha").lower() if match else None


def _regressed(pair, baseline, forward) -> bool:
    """La version posée a-t-elle régressé depuis le différé ?

    Une version inchangée, inconnue d'un côté, ou prouvée postérieure
    (``forward(référence, observée)``) reste couverte ; un changement que
    git ne prouve pas postérieur est une régression (le doute repose)."""
    observed = str(pair.observed or "").strip().lower()
    if not baseline or baseline == "?" or not observed:
        return False
    if observed.startswith(baseline) or baseline.startswith(observed):
        return False
    old, new = _VERSION.match(baseline), _VERSION.match(observed)
    if old and new:
        return (tuple(int(part) for part in new.groups())
                < tuple(int(part) for part in old.groups()))
    try:
        return not bool(forward(baseline, observed))
    except Exception:  # noqa: BLE001 - une preuve illisible ne couvre rien
        return True


def _defer_note(deferral: Deferral, pair) -> str:
    observed = str(pair.observed or "").strip().lower()[:12] or "?"
    return ("hold: attente owner : pose root de %s sur %s, différée par %s "
            "le %s (lot livré #%d) : %s (échéance %s) [posé %s]" % (
                deferral.component, pair.host, deferral.by,
                _stamp(deferral.since), deferral.lot,
                _one_line(deferral.reason, 200), _stamp(deferral.until),
                observed))


def _one_line(text, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def assess(lots, *, report: cr.Report, bounds, registry: dc.Registry,
           current, now: float | None = None,
           footprint_lots=None, deferrals=None, pose_holds=None,
           forward=None) -> tuple[Plan, ...]:
    """Les gestes de hold, sans écrire. Fonction pure, témoin-testable.

    ``lots`` : les ``Lot`` candidats ; ``current`` : ``{lot: {composant:
    since}}`` des retenues mécaniques encore actives ; ``footprint_lots`` :
    ``{(hôte, composant): lot}`` des lots de pose V4 ouverts.

    #10488 : le rapport et le registre en vigueur doivent décrire le même
    monde. Si ``report.registry_digest`` diffère du registre donné (registre
    changé entre la lecture du rapport et ce passage), les paires ne sont
    plus une preuve : aucun geste de sonde n'est décidé, seules les retenues
    dont le composant n'est plus hors staging sont levées. Le passage suivant,
    avec un rapport du registre courant, tranche.

    #10658 : ``deferrals`` (``{lot: {composant: Deferral}}``) sont les poses
    root différées par un pilote ; ``pose_holds`` (``{(hôte, composant):
    {"lot", "baseline"}}``) les retenues « attente owner » déjà posées sur
    les lots de pose ; ``forward(référence, observée)`` dit si une version
    posée est postérieure à la référence. Un différé en cours lève la retenue
    du lot livré et la porte sur le lot de pose (plan ``defer``) ; échu ou
    sur une version posée qui régresse, il ne couvre plus : la retenue
    revient au lot livré et celle du lot de pose est levée (``undefer``).
    """
    now = time.time() if now is None else float(now)
    if bounds is None or report.release is None or not report.stable:
        return ()
    current = current or {}
    footprint_lots = dict(footprint_lots or ())
    deferrals = deferrals or {}
    pose_holds = dict(pose_holds or ())
    forward = forward or (lambda _baseline, _observed: False)
    deferred_keys: set[tuple[str, str]] = set()
    lapsed: dict[tuple[str, str], Plan] = {}
    known = set(registry.names())
    registry_changed = bool(getattr(report, "registry_digest", "")
                            and report.registry_digest != registry.digest)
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
        touched = {touch.component: touch for touch in lot.touches}
        components = _components(lot, registry)
        # Rapport d'un autre registre : ses paires ne prouvent plus rien.
        names = () if registry_changed else sorted(components)
        for name in names:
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
            deferral = (deferrals.get(int(lot.id)) or {}).get(name)
            if deferral is not None and component.placement == "root":
                pending = [pair for pair in pairs
                           if pair.state != dc.UP_TO_DATE]
                regressed = [
                    pair for pair in pending if _regressed(
                        pair, (pose_holds.get((pair.host, name)) or {})
                        .get("baseline"), forward)]
                if deferral.until > now and not regressed:
                    if name in held:
                        plans.append(Plan(
                            int(lot.id), name, component.placement, "lift",
                            "pose root différée par le pilote",
                            note="unhold: différé du pilote — %s : pose "
                                 "différée par %s le %s jusqu'au %s ; suivi "
                                 "sur le lot de pose" % (
                                     name, deferral.by,
                                     _stamp(deferral.since),
                                     _stamp(deferral.until)),
                            version=_release_label(report.release)))
                    for pair in pending:
                        key = (pair.host, name)
                        deferred_keys.add(key)
                        if key in pose_holds:
                            continue
                        lot_id = footprint_lots.get(key)
                        plans.append(Plan(
                            int(lot.id), name, component.placement, "defer",
                            "pose root différée : retenue sur le lot de pose",
                            note=_defer_note(deferral, pair),
                            version=_release_label(report.release),
                            hosts=(pair.host,),
                            footprint_lots=((int(lot_id),)
                                            if lot_id is not None else ())))
                        pose_holds[key] = {"lot": lot_id, "baseline": None}
                    continue
                why = ("décision échue le %s" % _stamp(deferral.until)
                       if deferral.until <= now else
                       "version posée régressée sur %s" % ", ".join(
                           sorted(pair.host for pair in regressed)))
                for pair in pending:
                    key = (pair.host, name)
                    hold = pose_holds.get(key)
                    if hold and hold.get("lot") is not None:
                        lapsed[key] = Plan(
                            int(lot.id), name, component.placement, "undefer",
                            "pose différée qui ne couvre plus : " + why,
                            note="unhold: différé échu — %s sur %s : %s ; la "
                                 "retenue revient au lot livré #%d" % (
                                     name, pair.host, why, int(lot.id)),
                            version=_release_label(report.release),
                            hosts=(pair.host,),
                            footprint_lots=(int(hold["lot"]),))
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
                        "levée par la sonde, la borne de pose, le lot de "
                        "pose ou un différé du pilote (%s)" % (name, component.placement or "?",
                                  component.executor or "?",
                                  _release_label(report.release),
                                  _hosts_text(sorted(pair.host for pair in pairs)),
                                  DEFER_GRAMMAR))
                plans.append(Plan(
                    int(lot.id), name, component.placement, "pose",
                    "composant hors staging non posé sur tous les hôtes requis",
                    note=note, version=_release_label(report.release),
                    hosts=tuple(sorted(pair.host for pair in pairs))))
        for name in sorted(set(held) - set(components)):
            # #10488 : une retenue existante est recalculée à chaque passage
            # avec le registre et la carte en vigueur. Un composant retiré du
            # registre ou désormais posé par le staging n'a plus d'objet ; un
            # diff non prouvé reste conservateur pour un composant connu qui
            # n'est pas devenu staging.
            if name not in known:
                reason = "registre changé : composant retiré du registre"
                note = ("unhold: registre changé — %s : le composant n'est "
                        "plus déclaré par le registre des composants" % name)
            elif registry.get(name).placement == "staging":
                reason = "registre changé : composant plus posé hors staging"
                note = ("unhold: registre changé — %s : le registre le "
                        "déclare désormais posé par le staging" % name)
            elif lot.conclusive:
                reason = "registre changé : la carte du diff ne le déclare plus"
                note = ("unhold: registre changé — %s : la carte du diff ne "
                        "le déclare plus" % name)
            else:
                continue
            plans.append(Plan(
                int(lot.id), name, "", "lift", reason, note=note,
                version=_release_label(report.release)))
    # Un lot de pose partagé reste retenu tant qu'un différé le couvre encore.
    plans.extend(plan for key, plan in sorted(lapsed.items())
                 if key not in deferred_keys)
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
    lot comme non concluant (B de cx2, #10439 ; #10474 : une tête égale à la
    fusion est une preuve, même quand le gel courant a une autre tête). Sans
    tête de preuve, un snapshot ancien pourrait ne couvrir qu'une partie du
    diff. Les empreintes `manual`/`intake` sont une estimation, jamais un diff.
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
    proofs = {str(sha) for sha in (frozen_sha, merge_sha) if str(sha or "")}
    if head not in proofs:
        return [], False
    paths = sorted({str(row["path"]) for row in diff})
    return [dp.Change("M", path) for path in paths], True


def _delivered_freeze(freezes, merge_sha: str, merged_at: float) -> str:
    """Le gel qui décrit le contenu livré (#10474), ou "" s'il n'est pas sûr.

    `milestones` rend les jalons du plus récent au plus ancien ; garder le
    dernier lu retenait le **premier** gel du lot, dont l'empreinte n'est pas
    la tête livrée (constat du 14/12 : 17 lots, 51 holds). Une fusion fait
    foi : on prend le gel de la fusion (même tête), sinon le plus récent
    antérieur à la fusion. Un gel postérieur à la fusion (regel après
    livraison), ou dont l'horodatage manque, ne décrit pas le contenu livré :
    on ne devine pas et on rend "" — la preuve git ou le repli conservateur
    tranche (B de cx2). Sans fusion, le gel le plus récent reste la meilleure
    preuve disponible.
    """
    for sha, at in freezes:
        if merge_sha and sha == merge_sha:
            return sha
    if merge_sha:
        if not merged_at:
            return ""
        before = [(sha, at) for sha, at in freezes if at and at <= merged_at]
        return max(before, key=lambda item: item[1])[0] if before else ""
    if freezes:
        return max(freezes, key=lambda item: item[1])[0]
    return ""


def _git(repo: str, *args: str):
    """Une lecture git du clone, ou None si elle échoue (jamais fatale)."""
    from . import intake_neighbors
    try:
        return intake_neighbors._git(repo, *args)
    except Exception:  # noqa: BLE001 - un clone illisible ne prouve rien
        return None


def _git_out(repo: str, *args: str) -> str | None:
    proc = _git(repo, *args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def _git_commit(repo: str, ref: str) -> str:
    """Le commit d'une ref, "" s'il est inconnu du clone."""
    if not ref:
        return ""
    out = _git_out(repo, "rev-parse", "--verify", "--quiet",
                   str(ref) + "^{commit}")
    return (out or "").strip().lower()


def _git_ref(repo: str, name: str) -> str:
    """`origin/<nom>` s'il existe, sinon `<nom>` : la cible la plus fraîche."""
    for ref in ("origin/" + name, name):
        if _git_commit(repo, ref):
            return ref
    return ""


def _git_is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant:
        return False
    proc = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    return proc is not None and proc.returncode == 0


def _git_diff(repo: str, *revs: str) -> list[str] | None:
    """Les chemins d'un diff git (``--no-renames``), None s'il est illisible."""
    out = _git_out(repo, "diff", "--name-only", "--no-renames", *revs)
    if out is None:
        return None
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def _git_parents(repo: str, commit: str) -> list[str]:
    out = _git_out(repo, "show", "-s", "--format=%P", commit)
    return (out or "").split()


def _git_first_parent(repo: str, commit: str, target: str) -> bool:
    """Vrai si `commit` est sur la première parentèle de `target`."""
    out = _git_out(repo, "rev-list", "--first-parent", target)
    return bool(out) and commit in out.split()


def _git_landing_merge(repo: str, head: str, target: str) -> str:
    """Le commit de fusion qui a fait entrer `head` dans `target`, ou "".

    Le premier commit de fusion de l'histoire ``head..target`` dont un parent
    autre que le premier porte ``head`` : c'est celui qui a posé le lot, et
    son diff contre son premier parent est le contenu livré. Un commit de
    fusion plus lointain (paquet, release) ne prouverait pas le lot seul.
    """
    out = _git_out(repo, "rev-list", "--ancestry-path", "--merges",
                   "--reverse", head + ".." + target)
    if not out:
        return ""
    for line in out.splitlines():
        merge = line.strip()
        if not merge:
            continue
        parents = _git_parents(repo, merge)
        if len(parents) < 2:
            continue
        if any(_git_is_ancestor(repo, head, parent)
               for parent in parents[1:]):
            return merge
    return ""


def _git_changes(item, rows, *, frozen_sha: str = "", merge_sha: str = "",
                 cfg=None, repo=None,
                 target: str = "") -> tuple[list[dp.Change], bool, str]:
    """Le diff du lot recalculé de git à la preuve (#10474), et sa source.

    L'empreinte `diff` peut avoir été écrite à un gel antérieur : sa tête ne
    prouve alors que ce gel-là. On ne la jette pas pour autant — on l'étend du
    delta git entre sa tête et la tête de preuve (deux points), ce qui
    recompose le diff ``base..tête`` quand la première tête est un ancêtre de
    la seconde. À défaut, git seul refait le diff : ``cible...tête`` tant que
    la tête n'est pas entrée dans la cible, puis le diff du commit de fusion
    qui l'a fait entrer (premier parent..fusion). Rendu ``([], False, "")``
    quand git ne prouve rien : l'appelant garde le repli conservateur.
    """
    from . import work_footprints
    if repo:
        clone = repo
    elif cfg is not None:
        try:
            clone, declared = work_footprints._clone_and_target(cfg, item)
        except Exception:  # noqa: BLE001 - clone introuvable : rien n'est prouvé
            return [], False, ""
        target = target or declared
    else:
        return [], False, ""
    if not clone:
        return [], False, ""

    stored = [row for row in (rows or ())
              if str(row.get("source") or "") == "diff"
              and str(row.get("path") or "")]
    heads = {str(row.get("head") or "") for row in stored}
    stored_head = next(iter(heads)) if len(heads) == 1 else ""
    stored_paths = {str(row["path"]) for row in stored}
    proofs = [str(sha) for sha in (frozen_sha, merge_sha) if str(sha or "")]

    # 1. L'empreinte d'un gel antérieur, étendue du delta git entre les deux
    # têtes : exacte tant que la première est un ancêtre de la seconde.
    if stored_head:
        for head in proofs:
            if head == stored_head:
                continue
            if _git_is_ancestor(clone, stored_head, head):
                delta = _git_diff(clone, stored_head, head)
                if delta is not None:
                    paths = sorted(stored_paths | set(delta))
                    return ([dp.Change("M", path) for path in paths],
                            True, "git:delta")
    # 2. La cible, lue à sa ref la plus fraîche : tant que la tête n'est pas
    # entrée, ``cible...tête`` est le diff de la branche ; une fois entrée,
    # c'est le commit de fusion qui la porte qui donne le contenu livré.
    if target:
        target_ref = _git_ref(clone, target)
        target_sha = _git_commit(clone, target_ref) if target_ref else ""
        for head in proofs:
            head_sha = _git_commit(clone, head)
            if not head_sha:
                continue
            parents = _git_parents(clone, head_sha)
            if (target_sha and len(parents) >= 2
                    and _git_first_parent(clone, head_sha, target_sha)):
                # La tête EST le commit de fusion posé sur la cible (fusion
                # GitHub enregistrée par la forge) : son premier parent donne
                # le contenu livré. Sinon, c'est un commit de branche qui a
                # fusionné la cible : le chercher comme fusion fausserait.
                paths = _git_diff(clone, parents[0], head_sha)
                if paths is not None:
                    return ([dp.Change("M", path) for path in paths],
                            True, "git:merge")
            if not target_sha or _git_is_ancestor(clone, head_sha, target_sha):
                merge = _git_landing_merge(clone, head_sha, target_sha) \
                    if target_sha else ""
                if not merge:
                    continue
                parents = _git_parents(clone, merge)
                paths = _git_diff(clone, parents[0], merge)
                if paths is not None:
                    return ([dp.Change("M", path) for path in paths],
                            True, "git:landing")
            else:
                paths = _git_diff(clone, target_sha + "..." + head)
                if paths is not None:
                    return ([dp.Change("M", path) for path in paths],
                            True, "git:target")
    # 3. Fusion enregistrée par la forge (commit de fusion à deux parents,
    # différent du gel : la tête gelée est alors la tête de branche).
    if merge_sha and merge_sha != frozen_sha:
        parents = _git_parents(clone, merge_sha)
        if len(parents) >= 2:
            paths = _git_diff(clone, parents[0], merge_sha)
            if paths is not None:
                return ([dp.Change("M", path) for path in paths],
                        True, "git:merge")
    return [], False, ""


def _lot_inputs(db, ident: int, candidate: dict, registry, path_map, *,
                cfg=None, repo=None, target: str = "") -> Lot | None:
    """Les entrées d'un lot livré, diff compris (#10439, #10474).

    ``repo``/``target`` sont les témoins d'un clone donné ; sans eux, le clone
    et la cible du projet sont résolus depuis ``cfg``. Sans clone ni preuve,
    le repli conservateur reste (le lot retient tous les composants).
    """
    item = work.get(db, int(ident))
    if item is None:
        return None
    if str(item.get("source") or "").startswith(component_drift.PREFIX):
        # #10658 : un lot de pose porte l'attente owner d'un différé sous
        # l'acteur mécanique ; ce n'est pas un lot livré à retenir.
        return None
    state = str(item.get("state") or "")
    merge_sha = ""
    merged_at = 0.0
    freezes: list[tuple[str, float]] = []
    for milestone in storage.of(db).work.milestones(int(ident), None):
        if milestone.get("annulled") or not milestone.get("sha"):
            continue
        kind = str(milestone.get("kind") or "")
        try:
            at = float(milestone.get("at_ts") or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        if kind == "merged" and not merge_sha:
            merge_sha = str(milestone["sha"])
            merged_at = at
        elif kind == "frozen":
            freezes.append((str(milestone["sha"]), at))
    frozen_sha = _delivered_freeze(freezes, merge_sha, merged_at)
    rows = list(storage.of(db).work_footprints.for_items([int(ident)]) or ())
    changes, complete = _diff_changes(rows, frozen_sha=frozen_sha,
                                      merge_sha=merge_sha)
    if not complete and state in (lifecycle.DELIVERY_RECORDED, "merged"):
        changes, complete, _how = _git_changes(
            item, rows, frozen_sha=frozen_sha, merge_sha=merge_sha,
            cfg=cfg, repo=repo, target=target)
    impact = dp.components_touched(registry, path_map, changes)
    activated = candidate.get("activated_at") or merged_at or 0.0
    return Lot(id=int(ident), title=str(item.get("title") or ""),
               merge_sha=merge_sha, activated_at=float(activated),
               touches=impact.touches, unknown_paths=impact.unknown_paths,
               invalid_changes=impact.invalid_changes,
               paths=tuple(change.path for change in changes),
               state=state, diff_complete=complete)


def _held_by(db, lot: int, who: str, cfg=None) -> bool:
    """La retenue mécanique de cet acteur est-elle active sur le lot ?"""
    events = storage.of(db).progress.lot_hold_events(
        [int(lot)], planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    return who in (holds.get(int(lot)) or {})


def _needs_write(db, lot: int, text: str, who: str, cfg=None) -> bool:
    """Le geste a-t-il encore un effet, sous le verrou du lot ?

    #10516 : `work.note(once=True)` déduplique le texte exact sur tout
    l'historique du lot. Une retenue reposée après une levée identique (un
    évaluateur ancien pendant un déploiement roulant, 14/12) ne pouvait donc
    plus jamais être relevée : la levée, identique à la précédente, était
    silencieusement écartée. La décision se prend désormais sur l'état actif
    de la retenue : une pose ne s'écrit que sans retenue active, une levée
    que si elle en a encore une. Deux passages concurrents restent idempotents
    et une même levée se réécrit après une nouvelle pose.
    """
    held = _held_by(db, lot, who, cfg=cfg)
    if planned_waits.is_lift_note(text):
        return held
    if planned_waits.is_hold_note(text):
        return not held
    return False


def _write(db, lot: int, text: str, who: str, *, cfg=None,
           states=None) -> bool:
    """Écrit une note mécanique sous le verrou du lot, sans passer par les
    gardes de `work.note` (acteur synthétique sans identité liée).

    Une transition concurrente est vue sous le verrou : le hold n'est écrit
    que sur un lot encore livré, jamais sur un lot rouvert ou fermé.
    ``states`` (#10658) : les états admis, pour un lot de pose ouvert.
    """
    states = lifecycle.DELIVERED if states is None else tuple(states)
    if storage.is_remote(db):
        row = work.get(db, lot)
        if row is None or row.get("state") not in states:
            return False
        if not _needs_write(db, lot, text, who, cfg=cfg):
            return False
        storage.of(db).work.note(lot, row["state"], text, who)
        return True
    with db.transaction() as tx:
        row = storage.of(tx).work.lock(lot)
        if row is None or row.get("state") not in states:
            return False
        if not _needs_write(tx, lot, text, who, cfg=cfg):
            return False
        storage.of(tx).work.note(lot, row["state"], text, who)
    return True


def _deferrals(db, cfg, lots) -> dict[int, dict[str, Deferral]]:
    """#10658 : les décisions de différé des lots livrés candidats."""
    ids = sorted({int(lot) for lot in lots})
    if not ids:
        return {}
    events = [event for event in storage.of(db).progress.lot_hold_events(
        ids, planned_waits.HOLD_NOTE_PATTERNS) or ()
        if parse_deferral(event.get("note")) is not None]
    if not events:
        return {}
    names = sorted({str(event.get("actor") or "") for event in events
                    if event.get("actor")})
    allowed = planned_waits.lift_authority(db, cfg, names=names)
    return deferrals_from_events(events, allowed)


def _pose_holds(db, cfg, footprints) -> dict[tuple[str, str], dict]:
    """#10658 : les retenues « attente owner » actives des lots de pose, avec
    la version posée relevée à la pose (référence d'une régression)."""
    by_lot: dict[int, list[tuple[str, str]]] = {}
    for key, lot_id in (footprints or {}).items():
        by_lot.setdefault(int(lot_id), []).append(key)
    if not by_lot:
        return {}
    events = storage.of(db).progress.lot_hold_events(
        sorted(by_lot), planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    out: dict[tuple[str, str], dict] = {}
    for lot_id, keys in by_lot.items():
        active = holds.get(lot_id) or {}
        for host, name in keys:
            hold = active.get(actor(name))
            if hold is not None:
                out[(host, name)] = {"lot": lot_id,
                                     "baseline": baseline_of(hold.get("note"))}
    return out


def _forward(cfg):
    """``forward(référence, observée)`` prouvé par git, sinon None."""
    from . import intake_neighbors
    try:
        clone = intake_neighbors.resolve_clone(
            cfg, getattr(cfg, "project", "") or "", None)
    except Exception:  # noqa: BLE001 - sans clone, rien n'est prouvé
        return None
    if not clone:
        return None
    return lambda baseline, observed: _git_is_ancestor(
        clone, baseline, observed)


def _pose_lot(db, cfg, report: cr.Report, plan: Plan) -> int | None:
    """#10658 : le lot de pose hôte × composant, ouvert s'il manque (même
    empreinte et même magasin que V4, assigné à l'exécutant déclaré)."""
    if plan.footprint_lots:
        return int(plan.footprint_lots[0])
    host = plan.hosts[0]
    pair = next((p for p in report.pairs
                 if p.host == host and p.component == plan.component), None)
    if pair is None:
        return None
    project = (getattr(cfg, "project", "") or "").strip()
    store = component_drift.WorkLotStore(db, app=project)
    existing = store.open(component_drift.source_for(host, plan.component))
    if existing is not None:
        return int(existing["id"])
    agents = component_drift.agents_of(db)
    target, externe = component_drift._target(
        pair, component_drift.pilot_of(cfg, db, project) if project else None,
        agents)
    created = store.create(component_drift.Plan(
        component_drift.source_for(host, plan.component), host,
        plan.component, pair.placement, "create",
        "pose root différée par le pilote (#10658, lot livré #%d)" % plan.lot,
        component_drift._title(pair, report.release, due=False),
        component_drift._body(pair, report.release, due=False),
        target or None, bool(target) and externe))
    return int(created["id"]) if created else None


def _registry_and_map():
    from . import component_probes
    path = component_probes.registry_path()
    if path is None:
        raise HoldError("registre deploy/components.json absent")
    registry = dc.load_registry(path)
    map_path = path.parent / "deployed-paths.json"
    if not map_path.is_file():
        raise HoldError("carte deploy/deployed-paths.json absente")
    try:
        path_map = dp.load_path_map(map_path, registry)
    except dp.RegistryError as exc:
        # Un composant retiré du registre peut rester nommé par la carte le
        # temps d'un passage : la carte est inutilisable, aucun lot n'est
        # deviné, et le message nomme l'incohérence (pas de traceback).
        raise HoldError("carte et registre incohérents : %s" % exc) from exc
    return registry, path_map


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
        lot = _lot_inputs(db, ident, candidate, registry, path_map, cfg=cfg)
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
    deferrals = _deferrals(db, cfg, [lot.id for lot in lots])
    pose_holds = _pose_holds(db, cfg, footprints) if deferrals else {}
    plans = assess(lots, report=report, bounds=bounds, registry=registry,
                   current=current, now=now, footprint_lots=footprints,
                   deferrals=deferrals, pose_holds=pose_holds,
                   forward=_forward(cfg) if pose_holds else None)
    actions = []
    for plan in plans:
        if plan.action not in ("pose", "lift", "defer", "undefer") \
                or not plan.note:
            continue
        written = False
        if plan.action in ("defer", "undefer"):
            # #10658 : la retenue d'un différé vit sur le lot de pose. Une
            # erreur sur un lot de pose ne retient pas les autres gestes.
            target = plan.footprint_lots[0] if plan.footprint_lots else None
            try:
                if not dry_run:
                    target = _pose_lot(db, cfg, report, plan)
                    if target is not None:
                        written = _write(
                            db, target, plan.note, actor(plan.component),
                            cfg=cfg, states=component_drift.OCCUPIED_STATES)
            except Exception as exc:  # noqa: BLE001
                actions.append(dict(plan.to_dict(), written=False,
                                    error="%s: %s" % (type(exc).__name__,
                                                      _one_line(exc, 200))))
                continue
            actions.append(dict(plan.to_dict(), written=written,
                                target=target))
            continue
        if not dry_run:
            written = _write(db, plan.lot, plan.note, actor(plan.component),
                             cfg=cfg)
        actions.append(dict(plan.to_dict(), written=written))
    return {"schema": SCHEMA, "bounds": bounds.to_dict(), "dry_run": dry_run,
            "reason": "", "lots": len(lots),
            # #10474 : un diff que ni l'empreinte ni git ne prouvent garde le
            # repli conservateur ; il doit rester rare et il est compté ici.
            # Un chemin inconnu de la carte est un autre repli (il n'est pas
            # un défaut de preuve) : il ne se confond pas avec celui-ci.
            "unproven": sorted(lot.id for lot in lots
                               if not lot.diff_complete),
            "holds": {str(ident): sorted(names)
                      for ident, names in sorted(current.items())},
            "actions": actions}

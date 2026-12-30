# SPDX-License-Identifier: AGPL-3.0-only
"""#10439 : holds de déploiement par composant hors staging (étude #10426 V5).

Un lot livré (`delivered`, ou l'orthographe historique `merged`) dont le
diff touche un composant posé **hors staging** (geste root, poste) porte une
retenue `hold_undeployed` par composant, levée automatiquement par la
première de ces quatre issues (étude, axe 6) :

1. la sonde montre, sur **tous** les hôtes requis du composant, une version
   qui contient le commit de fusion du lot : la release active, ou (#11143,
   preuve ``venv-path``) un commit observé qui descend du commit de fusion,
   même s'il précède la release active ;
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

**Observation seule tant que le bloc `deployed` est absent** (comme V4) :
aucune pose, aucune levée. Le passage est branché sur
`ameesh staging-components --reconcile`, déjà appelé toutes les dix minutes
par la minuterie des VM d'agents. Aucun nom d'hôte ni de client dans le
moteur (§7) : les hôtes requis viennent du rapport V3.

**Pose root différée par le pilote (#10658).** Un pilote (humain,
orchestrateur ou conception, `planned_waits.lift_authority`) peut différer la
pose d'un composant par une note datée et motivée sur le lot livré :
`unhold: pose différée — <composant> jusqu'au AAAA-MM-JJ : <motif>`. Comme
toute levée de pilote, elle lève la retenue du lot livré ; le passage ne la
repose plus tant que la décision vaut, quelle que soit la release active, et
reporte l'attente sur le lot de pose V4 hôte × composant (ouvert au besoin,
assigné au pilote) en `hold: attente owner`, que le débit range dans les
attentes externes. La retenue revient sur le lot livré, même au-delà de la
borne, quand la décision échoit (au plus `DEFERRAL_MAX_DAYS` jours) ou quand
la version posée régresse par rapport à celle relevée à la décision.
#11479 : c'est la seule levée que le passage retient ; une levée libre
(`unhold: …`) lève la retenue, que le passage suivant repose aussitôt. Chaque
note de pose rappelle donc la forme datée (`LIFT_HINT`).
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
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
#: #10658 : une pose différée vaut au plus ce nombre de jours après la
#: décision, quelle que soit la date écrite : le différé attend un geste
#: owner groupé, jamais un oubli.
DEFERRAL_MAX_DAYS = 30
#: #10658 : la décision du pilote, sur le lot livré. Le préfixe `unhold:` en
#: fait une levée ordinaire de pilote (le journal et le débit la lisent déjà).
_DEFERRAL = re.compile(
    r"^unhold:\s*pose\s+diff[ée]r[ée]e\s*[—–-]\s*(?P<component>[\w.-]+)"
    r"\s*\(?\s*jusqu'au\s+(?P<until>\d{4}-\d{2}-\d{2})\s*\)?"
    r"\s*:\s*(?P<reason>\S.*)$", re.I | re.S)
#: La version posée relevée à la décision, dans l'attente du lot de pose.
_OBSERVED = re.compile(r"\[observé (?P<observed>[^\]]+)\]")
#: La levée mécanique de l'attente owner d'un différé rompu (régression ou
#: échéance) : elle rend la décision caduque jusqu'à une décision plus
#: récente du pilote (B de docs-01 : la référence levée ne doit pas faire
#: oublier la régression au passage suivant).
#: #11479 : la forme de levée durable, rappelée par chaque pose mécanique ;
#: une levée libre n'est pas retenue, le passage suivant repose la retenue.
LIFT_HINT = (" ; une levée libre est reposée au passage suivant : pour "
             "différer, `unhold: pose différée — %s jusqu'au AAAA-MM-JJ : "
             "<motif>`")
_RELEASED = re.compile(r"^unhold:\s*différé sans effet\b", re.I)
_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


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


@dataclass(frozen=True)
class Deferral:
    """#10658 : la décision d'un pilote de différer la pose d'un composant."""
    lot: int
    component: str
    until: str
    until_ts: float
    by: str
    at: float
    reason: str

    @property
    def day(self) -> str:
        return datetime.datetime.fromtimestamp(
            self.at, datetime.timezone.utc).date().isoformat()


def parse_deferral(text) -> dict | None:
    """``{component, until, reason}`` d'une note de pose différée, ou None."""
    match = _DEFERRAL.match(str(text or "").strip())
    if not match:
        return None
    try:
        datetime.date.fromisoformat(match.group("until"))
    except ValueError:
        return None
    return {"component": match.group("component"),
            "until": match.group("until"),
            "reason": match.group("reason").strip()}


def deferrals_of(events, *, allowed) -> dict[int, dict[str, Deferral]]:
    """Les décisions de pose différée, par lot et par composant.

    Seule la note d'un pilote (`allowed`) décide ; la plus récente d'un
    composant remplace les précédentes ; un changement d'état du lot les
    finit. L'échéance est la fin du jour écrit, bornée à
    ``DEFERRAL_MAX_DAYS`` après la décision.
    """
    ordered: dict[int, list[dict]] = {}
    for event in events or ():
        ordered.setdefault(int(event["work_item_id"]), []).append(event)
    out: dict[int, dict[str, Deferral]] = {}
    for ident, lot_events in ordered.items():
        found: dict[str, Deferral] = {}
        previous = None
        for event in sorted(lot_events, key=lambda e: (
                float(e.get("created_ts") or 0.0), int(e.get("id") or 0))):
            state = event.get("state")
            if previous is not None and state != previous:
                found = {}
            previous = state
            parsed = parse_deferral(event.get("note"))
            who = str(event.get("actor") or "")
            if parsed is None or not who or not allowed(who):
                continue
            at = float(event.get("created_ts") or 0.0)
            end = planned_waits.hold_end(parsed["until"]) or at
            found[parsed["component"]] = Deferral(
                ident, parsed["component"], parsed["until"],
                min(float(end), at + DEFERRAL_MAX_DAYS * 86400.0), who, at,
                parsed["reason"])
        if found:
            out[ident] = found
    return out


def _not_older(baseline: str, observed: str) -> bool:
    """La version observée n'est-elle pas antérieure à celle de la décision ?

    Deux versions `X.Y.Z` se comparent ; deux empreintes égales aussi. Une
    autre version, non comparable, n'est pas prouvée postérieure : elle
    compte comme une régression (le doute repose la retenue).
    """
    if baseline == observed:
        return True
    old, new = _VERSION.match(baseline), _VERSION.match(observed)
    if old and new:
        return (tuple(int(part) for part in new.groups())
                >= tuple(int(part) for part in old.groups()))
    return False


def _deferral_breach(deferral: Deferral, pairs, baselines, now: float) -> str:
    """Pourquoi la décision ne vaut plus, ou "" si elle vaut encore."""
    if now >= deferral.until_ts:
        return "décision échue (jusqu'au %s)" % deferral.until
    for pair in sorted(pairs, key=lambda p: p.host):
        baseline = baselines.get(pair.host)
        if baseline and pair.observed and not _not_older(baseline,
                                                         pair.observed):
            return "version posée régressée sur %s (%s → %s)" % (
                pair.host, baseline, pair.observed)
    return ""


def install_note(deferral: Deferral, host: str, observed: str | None) -> str:
    """L'attente owner portée par le lot de pose d'un différé.

    L'échéance est l'instant exact où la décision cesse, en UTC avec l'heure :
    le débit (`parse_wake_due`) ne lit pas une date seule (B de docs-01)."""
    until = datetime.datetime.fromtimestamp(
        deferral.until_ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return ("hold: attente owner (jusqu'au %s) : pose root de %s sur %s, "
            "différée par %s le %s sur #%d [observé %s]" % (
                until, deferral.component, host, deferral.by,
                deferral.day, deferral.lot, observed or "?"))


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


def _lot_posed(pair: cr.Pair, component: dc.Component, lot: Lot,
               history) -> bool:
    """#11143 : la paire porte-t-elle déjà le commit de fusion du lot ?

    À jour sur la release active, oui. En retard sur elle, la release active
    n'est qu'un proxy : un lot fusionné bien avant reste posé tant que le
    commit observé (et le lien installé, ``also``) descend de son commit de
    fusion. Seule la preuve ``venv-path`` le prouve par ascendance ; le doute
    (histoire absente, commit inconnu, sonde non concluante) ne prouve rien.
    """
    if pair.state == dc.UP_TO_DATE:
        return True
    if (history is None or pair.state != dc.BEHIND
            or component.proof != "venv-path" or not lot.merge_sha):
        return False
    merge = history.resolve(str(lot.merge_sha))
    if not merge:
        return False
    for identity in (pair.observed,) + tuple(pair.also or ()):
        full = history.resolve(str(identity or ""))
        if not full:
            return False
        if full != merge and not history.descends(merge, full):
            return False
    return True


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
           footprint_lots=None, deferrals=None,
           install_holds=None, install_released=None,
           history=None) -> tuple[Plan, ...]:
    """Les gestes de hold, sans écrire. Fonction pure, témoin-testable.

    ``lots`` : les ``Lot`` candidats ; ``current`` : ``{lot: {composant:
    since}}`` des retenues mécaniques encore actives ; ``footprint_lots`` :
    ``{(hôte, composant): lot}`` des lots de pose V4 ouverts.
    ``deferrals`` : ``{lot: {composant: Deferral}}`` des poses différées par
    un pilote ; ``install_holds`` : ``{lot de pose: note}`` des attentes owner
    mécaniques encore actives (#10658) ; ``install_released`` : ``{lot de
    pose: horodatage}`` de la dernière levée « différé sans effet ».
    ``history`` (#11143) : l'histoire git (``cr.History``) qui prouve qu'un
    commit observé contient le commit de fusion du lot ; absente, seule la
    release active fait foi (issue 1 historique).

    #10488 : le rapport et le registre en vigueur doivent décrire le même
    monde. Si ``report.registry_digest`` diffère du registre donné (registre
    changé entre la lecture du rapport et ce passage), les paires ne sont
    plus une preuve : aucun geste de sonde n'est décidé, seules les retenues
    dont le composant n'est plus hors staging sont levées. Le passage suivant,
    avec un rapport du registre courant, tranche.
    """
    now = time.time() if now is None else float(now)
    if bounds is None or report.release is None or not report.stable:
        return ()
    current = current or {}
    footprint_lots = dict(footprint_lots or ())
    deferrals = deferrals or {}
    install_holds = install_holds or {}
    install_released = install_released or {}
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
            if all(_lot_posed(pair, component, lot, history)
                   for pair in pairs):
                if name in held:
                    if all(pair.state == dc.UP_TO_DATE for pair in pairs):
                        posed = _release_label(report.release)
                    else:
                        posed = "le commit du lot %s" % lot.merge_sha[:12]
                    plans.append(Plan(
                        int(lot.id), name, component.placement, "lift",
                        "issue 1 : sonde à jour sur tous les hôtes requis",
                        note="unhold: déploiement constaté — %s : %s est "
                             "posé sur tous les hôtes requis (%s)" % (
                                 name, posed,
                                 _hosts_text(sorted(pair.host
                                                    for pair in pairs))),
                        version=_release_label(report.release),
                        hosts=tuple(sorted(pair.host for pair in pairs))))
                continue
            # #10658 : seul un composant root se diffère (B de docs-01) ;
            # échue ou régressée, la décision rend la main aux issues 3/4 et
            # à la pose ordinaire, bornées par `root_age_seconds`.
            deferral = ((deferrals.get(int(lot.id)) or {}).get(name)
                        if component.placement == "root" else None)
            breach = ""
            if deferral is not None:
                deferred, breach = _deferral_plans(
                    lot, component, deferral, pairs, held=name in held,
                    report=report, footprint_lots=footprint_lots,
                    install_holds=install_holds,
                    install_released=install_released, now=now)
                plans.extend(deferred)
                if not breach:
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
                        "pose%s" % (name, component.placement or "?",
                                    component.executor or "?",
                                    _release_label(report.release),
                                    _hosts_text(sorted(pair.host
                                                       for pair in pairs)),
                                    " ; pose différée par %s sans effet (%s)"
                                    % (deferral.by, breach) if breach else ""))
                # #11479 : une levée libre du pilote (`unhold: …`) est reposée
                # au passage suivant (#11324, 1 min) ; la note dit la seule
                # forme que le passage retient.
                note += LIFT_HINT % name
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
    return tuple(plans)


def _deferral_plans(lot: Lot, component, deferral: Deferral, pairs, *,
                    held: bool, report: cr.Report, footprint_lots,
                    install_holds, now: float,
                    install_released=None) -> tuple[list[Plan], str]:
    """#10658 : les gestes d'un composant dont la pose est différée, et
    pourquoi la décision ne vaut plus ("" si elle vaut encore).

    Tant que la décision vaut, le lot livré ne retient pas ce composant (une
    retenue reposée avant la décision est levée) et chaque hôte en attente a
    son lot de pose en attente owner (`defer`). Échue ou régressée, la
    décision ne protège plus : l'attente owner des lots de pose est levée et
    l'appelant reprend le traitement ordinaire — la retenue revient sur le
    lot livré jusqu'à la borne globale, au-delà le lot de pose reprend le
    suivi (#10439/#10488, B de docs-01).
    """
    name = component.name
    label = _release_label(report.release)
    pending = [pair for pair in pairs if pair.state != dc.UP_TO_DATE]
    installs = {pair.host: footprint_lots.get((pair.host, name))
                for pair in pending}
    for host, ident in sorted(installs.items()):
        # Une décision déjà rompue reste rompue : sans cela, la référence
        # levée était oubliée et le différé reprenait au passage suivant.
        released = (install_released or {}).get(ident) if ident else None
        if released is not None and float(released) >= deferral.at:
            return [], ("décision rompue sur %s, à renouveler par le pilote"
                        % host)
    baselines = {}
    for host, ident in installs.items():
        match = _OBSERVED.search(install_holds.get(ident) or "") if ident else None
        if match and match.group("observed") != "?":
            baselines[host] = match.group("observed")
    breach = _deferral_breach(deferral, pending, baselines, now)
    hosts = tuple(sorted(pair.host for pair in pending))
    plans: list[Plan] = []
    if breach:
        for host in sorted(installs):
            ident = installs[host]
            if ident is None or ident not in install_holds:
                continue
            plans.append(Plan(
                int(ident), name, component.placement, "release",
                "attente owner levée : %s" % breach,
                note="unhold: différé sans effet — %s sur %s : %s ; la "
                     "retenue revient sur #%d" % (name, host, breach,
                                                  int(lot.id)),
                version=label, hosts=(host,), footprint_lots=(int(ident),)))
        return plans, breach
    if held:
        plans.append(Plan(
            int(lot.id), name, component.placement, "lift",
            "pose différée par le pilote jusqu'au %s" % deferral.until,
            note="unhold: différé du pilote — %s : décision de %s du %s "
                 "(jusqu'au %s) ; l'attente owner est portée par le lot de "
                 "pose" % (name, deferral.by, deferral.day, deferral.until),
            version=label, hosts=hosts))
    for pair in sorted(pending, key=lambda p: p.host):
        ident = installs.get(pair.host)
        if ident is not None and ident in install_holds:
            continue
        plans.append(Plan(
            int(lot.id), name, component.placement, "defer",
            "pose différée : attente owner sur le lot de pose",
            note=install_note(deferral, pair.host, pair.observed),
            version=label, hosts=(pair.host,),
            footprint_lots=(int(ident),) if ident is not None else (),
            fingerprints=(component_drift.source_for(pair.host, name),)))
    return plans, ""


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


def _deferrals(db, cfg, lots) -> dict[int, dict[str, Deferral]]:
    """#10658 : les poses différées par un pilote sur les lots candidats."""
    ids = sorted({int(lot) for lot in lots})
    if not ids:
        return {}
    events = list(storage.of(db).progress.lot_hold_events(
        ids, planned_waits.HOLD_NOTE_PATTERNS) or ())
    actors = sorted({str(event.get("actor") or "") for event in events
                     if parse_deferral(event.get("note"))})
    if not actors:
        return {}
    allowed = planned_waits.lift_authority(db, cfg, names=actors)
    return deferrals_of(events, allowed=allowed)


def _install_holds(db, cfg, lots) -> dict[int, str]:
    """#10658 : les attentes owner mécaniques actives des lots de pose."""
    ids = sorted({int(lot) for lot in lots})
    if not ids:
        return {}
    events = storage.of(db).progress.lot_hold_events(
        ids, planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    out: dict[int, str] = {}
    for ident, by_actor in (holds or {}).items():
        for actor_name, hold in (by_actor or {}).items():
            if component_of(actor_name) is not None:
                out[int(ident)] = str(hold.get("note") or "")
    return out


def _install_released(db, lots) -> dict[int, float]:
    """#10658 : la dernière levée « différé sans effet » de chaque lot de
    pose, écrite par l'acteur mécanique de la sonde."""
    ids = sorted({int(lot) for lot in lots})
    if not ids:
        return {}
    out: dict[int, float] = {}
    for event in storage.of(db).progress.lot_hold_events(
            ids, planned_waits.HOLD_NOTE_PATTERNS) or ():
        if component_of(event.get("actor")) is None \
                or not _RELEASED.match(str(event.get("note") or "").strip()):
            continue
        ident = int(event["work_item_id"])
        out[ident] = max(out.get(ident, 0.0),
                         float(event.get("created_ts") or 0.0))
    return out


def _install_lot(db, cfg, plan: Plan, deferral_by: str,
                 release) -> int | None:
    """Le lot de pose V4 hôte × composant, ouvert au besoin (#10658)."""
    if plan.footprint_lots:
        return int(plan.footprint_lots[0])
    host = plan.hosts[0]
    source = component_drift.source_for(host, plan.component)
    store = component_drift.WorkLotStore(
        db, app=str(getattr(cfg, "project", "") or ""))
    existing = store.open(source)
    if existing is not None:
        return int(existing["id"])
    pair = cr.Pair(host=host, component=plan.component, required=True,
                   state=dc.BEHIND, placement=plan.placement)
    row = store.create(component_drift.Plan(
        source, host, plan.component, plan.placement, "create",
        "pose différée par %s" % deferral_by,
        title=component_drift._title(pair, release, due=False),
        body=component_drift._body(pair, release, due=False),
        # Un humain pilote ne reçoit pas le lot : l'attente owner le décrit.
        assignee=(deferral_by if deferral_by and not deferral_by.startswith(
            work.HUMAN_PREFIX) else None)))
    return int(row["id"]) if row else None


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
           states=lifecycle.DELIVERED) -> bool:
    """Écrit une note mécanique sous le verrou du lot, sans passer par les
    gardes de `work.note` (acteur synthétique sans identité liée).

    Une transition concurrente est vue sous le verrou : le hold n'est écrit
    que sur un lot encore livré, jamais sur un lot rouvert ou fermé
    (#10658 : `states` élargit aux états ouverts d'un lot de pose).
    """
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


def _history(cfg):
    """#11143 : l'histoire des clones qui prouve l'ascendance, ou None."""
    from . import staging_watch
    try:
        return cr.GitHistory(staging_watch.ancestry_repos(cfg))
    except Exception:  # noqa: BLE001 - sans histoire, la release fait foi
        return None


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
    installs = (_install_holds(db, cfg, footprints.values())
                if deferrals else {})
    released = (_install_released(db, footprints.values())
                if deferrals else {})
    plans = assess(lots, report=report, bounds=bounds, registry=registry,
                   current=current, now=now, footprint_lots=footprints,
                   deferrals=deferrals, install_holds=installs,
                   install_released=released, history=_history(cfg))
    actions = []
    for plan in plans:
        if plan.action not in ("pose", "lift", "defer", "release") \
                or not plan.note:
            continue
        written = False
        target = plan.lot
        if not dry_run and plan.action == "defer":
            # #10658 : l'attente owner va sur le lot de pose, jamais sur le
            # lot livré ; le lot de pose s'ouvre au besoin.
            deferral = deferrals[plan.lot][plan.component]
            target = _install_lot(db, cfg, plan, deferral.by, report.release)
            if target is not None:
                written = _write(db, target, plan.note, actor(plan.component),
                                 cfg=cfg,
                                 states=component_drift.OCCUPIED_STATES)
        elif not dry_run and plan.action == "release":
            written = _write(db, plan.lot, plan.note, actor(plan.component),
                             cfg=cfg, states=component_drift.OCCUPIED_STATES)
        elif not dry_run:
            written = _write(db, plan.lot, plan.note, actor(plan.component),
                             cfg=cfg)
        actions.append(dict(plan.to_dict(), written=written,
                            target=target))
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
            "deferrals": {str(ident): sorted(by_component)
                          for ident, by_component in sorted(deferrals.items())},
            "actions": actions}

# SPDX-License-Identifier: AGPL-3.0-only
"""#10438 : lots de déploiement par empreinte hôte × composant (étude #10426 V4).

Le rapport de V3 (``component_report``) dit, pour chaque paire hôte ×
composant, si le composant satisfait la release active au staging. Ce module
en tire les lots de pose, sans en ajouter une seconde mesure :

* un décalage **au-delà de la borne de son chemin de pose** ouvre un lot
  repéré par l'empreinte ``empreinte:ameesh:deploiement:<hôte>:<composant>``
  (§6, §16). L'empreinte ne porte **pas** la version attendue : une nouvelle
  release met à jour le lot ouvert au lieu d'en ouvrir un autre ;
* **une seule vue par paire** : chaque VM d'agents ne réconcilie que les
  paires de son propre hôte (sa sonde locale fait foi) et sa part déterministe
  des hôtes sans réconciliateur propre ; jamais la paire d'une autre VM, dont
  la vue partagée peut diverger de la sonde locale et faire alterner création
  et clôture à chaque passage (``owned_hosts``) ;
* les bornes viennent de la politique canon compilée (bloc optionnel
  ``deployed``, ``mechanics.DeployedBounds``) : releases actives consécutives
  manquées pour le staging et pour le poste, âge depuis l'activation pour un
  geste root. Bloc absent : aucun lot, le rapport reste en observation ;
* un hôte reportable de §14 — serveur sans root, poste éteint ou non attesté —
  ne reçoit aucun lot de pose ; un poste attesté en ligne en reçoit un comme
  un autre hôte (étude, axe 5) ;
* le lot est assigné à l'exécutant déclaré du chemin de pose quand c'est un
  agent du registre (``bureau`` pour un geste root, ``externe`` selon son
  mode), sinon au pilote du projet. Une échéance proche va au pilote : sa
  prolongation est une décision owner, jamais un geste de l'exécutant ;
* la sonde clôt le lot sur ``a-jour`` confirmé, jamais sur un résultat non
  concluant (§3). Une lecture instable ne fait aucun geste ;
* #10628 : un hôte burst réveillé dont le rattrapage de réveil
  (``staging_wake``) n'est pas terminé n'ouvre aucun lot de retard : le
  rattrapage pose déjà la release active. Un rattrapage en échec rend le
  retard à la règle commune.

**Mécanique seule.** ``assess`` est pur : il rend un plan par paire observée,
sans écrire. ``reconcile`` applique les plans par un petit magasin de lots
(``WorkLotStore`` en production), et une erreur sur un lot n'empêche pas les
autres. Le module ne touche ni au staging, ni à une release, ni à un hôte.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import time

from . import component_report as cr
from . import deployed_components as dc
from . import work

SCHEMA = "ameesh-component-drift/1"
#: L'identité durable d'un décalage : hôte × composant, sans version. L'espace
#: ``empreinte:`` est déjà gardé par l'index partiel de la migration 0492.
PREFIX = "empreinte:ameesh:deploiement:"
#: Priorité d'un lot de pose : P2, jamais bloquant (canon §2).
PRIORITY = 2
#: Un lot de pose est un défaut d'exploitation, pas une évolution de produit.
TYPE = "bug"
#: Les états qui occupent l'empreinte pour l'index partiel 0492 : il exclut
#: ``merged``, ``promoted`` et ``closed`` seulement, donc un lot ``delivered``
#: compte encore. La lecture s'aligne pour ne jamais demander un doublon que
#: la base refusera.
OCCUPIED_STATES = tuple(state for state in work.STATES
                        if state not in ("merged", "promoted", "closed"))


class DriftError(ValueError):
    """Le plan refuse explicitement (canon absent, projet inconnu)."""


@dataclass(frozen=True)
class Plan:
    """Un geste de pose, ou ``none`` avec sa raison.

    ``refresh`` réécrit le titre et le corps avec la release active ; quand
    ``reassign`` est vrai (échéance proche), le lot repasse au pilote.
    ``close`` n'est posé que sur un ``a-jour`` confirmé.
    """
    source: str
    host: str
    component: str
    placement: str
    action: str
    reason: str
    title: str = ""
    body: str = ""
    assignee: str | None = None
    externe: bool = False
    lot: int | None = None
    reassign: bool = False

    def to_dict(self) -> dict:
        return {"source": self.source, "host": self.host,
                "component": self.component, "placement": self.placement,
                "action": self.action, "reason": self.reason,
                "assignee": self.assignee, "externe": self.externe,
                "lot": self.lot, "reassign": self.reassign}


def source_for(host: str, component: str) -> str:
    """L'empreinte hôte × composant, sans version ni release."""
    return "%s%s:%s" % (PREFIX, str(host).strip().lower(),
                        str(component).strip().lower())


def _shard(host: str, count: int) -> int:
    """Le rang stable d'un hôte parmi les réconciliateurs (jamais ``hash``)."""
    digest = hashlib.sha256(str(host).strip().lower().encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % count


def owned_hosts(report: cr.Report, here) -> set[str] | None:
    """Les hôtes dont ce passage réconcilie les paires (#10438).

    Une seule vue par paire : la sonde locale d'une VM d'agents ne vaut que
    pour ses propres paires, donc elle ne réconcilie que celles-là — jamais
    celles d'une autre VM, dont la vue partagée peut diverger (création et
    clôture alternées à chaque passage). Les hôtes sans réconciliateur propre
    — ``server``, ``workstation``, hôte observé hors de la séquence (le worker
    de l'adaptateur) — n'ont qu'une preuve partagée : ils sont répartis entre
    les VM d'agents par un hachage stable de leur nom, chaque paire ayant
    exactement un propriétaire ; une VM en panne ne prive que ses paires, et
    une arrivée ou un départ ne fait pas basculer les autres.

    La règle se lit sur les fiches du rapport (``kind``), jamais sur un nom en
    dur. Sans hôte courant, aucune sonde locale n'est lue : ``None``, aucun
    filtre — tous les passages voient la même preuve partagée et peuvent agir.
    """
    here = str(here or "").strip()
    if not here:
        return None
    kinds = {entry.name: entry.kind for entry in report.hosts}
    agents = sorted(name for name, kind in kinds.items() if kind == "agents")
    owned = {here}
    if here in agents:
        mine = agents.index(here)
        owned.update(
            name for name, kind in kinds.items()
            if name != here and kind != "agents"
            and _shard(name, len(agents)) == mine)
    return owned


def _one_line(text, limit: int = 400) -> str:
    return " ".join(str(text or "").split())[:limit]


def _release_label(release: cr.Release | None) -> str:
    if release is None:
        return "inconnue"
    return release.version or release.sha[:12]


def _activation(seconds) -> str:
    if seconds is None:
        return "?"
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(float(seconds)))


def missed_releases(report: cr.Report, pair: cr.Pair) -> int | None:
    """Les releases actives consécutives manquées par cette paire.

    L'âge du retard part de l'activation de la plus ancienne release encore
    manquée (``pair.age_s``, calculé par V3). Une release activée à ce
    moment-là ou après fait partie du retard ; les plus anciennes sont
    acquises. ``None`` hors d'un retard daté (jamais un zéro par défaut).
    """
    if report.release is None or pair.state != dc.BEHIND or pair.age_s is None:
        return None
    since = report.now - pair.age_s
    count = 1
    for older in report.previous:
        if older.activated_at >= since:
            count += 1
    return count


def _liable(pair: cr.Pair) -> bool:
    """L'hôte peut-il recevoir un lot de pose ?

    §14 rend reportables le serveur sans root et le poste éteint : leur
    décalage est rapporté, jamais confié. Un poste attesté en ligne redevient
    un hôte comme un autre (étude, axe 5).
    """
    return pair.required or (pair.placement == "poste"
                             and pair.online is True)


def _beyond(report: cr.Report, pair: cr.Pair,
            bounds) -> tuple[bool, str]:
    """La paire dépasse-t-elle la borne de son chemin de pose ?

    Staging et poste comptent les releases actives consécutives manquées :
    la borne est le nombre toléré, un lot s'ouvre **au-delà**. Un geste root
    se juge sur l'âge depuis l'activation : au-delà de ``root_age_seconds``.
    Les deux composants rattrapés automatiquement (#11573) suivent la borne
    du rattrapage quel que soit leur placement (``runtime-controleur`` en
    staging, ``vm-adapter`` en root), et ouvrent immédiatement sur un reçu
    ``sante-ko`` de la release active. Un hôte reportable de §14 ne dépasse
    rien pour un lot.
    """
    if pair.placement == "poste" and pair.online is not True:
        return False, "poste éteint ou non attesté en ligne"
    if not _liable(pair):
        return False, "hôte reportable §14, aucun lot de pose"
    proof = (report.automatic_catchup or {}).get(pair.host) or {}
    if (pair.component in ("runtime-controleur", "vm-adapter")
            and proof.get("active") is True):
        receipt = proof.get("receipt") or {}
        if (report.release and receipt.get("sha") == report.release.sha
                and receipt.get("verdict") == "sante-ko"):
            return True, "reçu de rattrapage en échec : %s" % receipt["verdict"]
        limit = bounds.staging_catchup_age_seconds
        if limit is not None:
            if pair.age_s is None:
                return False, "âge du retard inconnu"
            return pair.age_s > limit, "retard de %d s, borne automatique %d s" % (
                int(pair.age_s), limit)
    if pair.placement in ("staging", "poste"):
        count = missed_releases(report, pair)
        if count is None:
            return False, "retard non daté"
        limit = (bounds.staging_missed_releases if pair.placement == "staging"
                 else bounds.poste_missed_releases)
        return count > limit, "%d release(s) active(s) manquée(s), borne %d" % (
            count, limit)
    if pair.placement == "root":
        if pair.age_s is None:
            return False, "âge du décalage inconnu"
        limit = bounds.root_age_seconds
        return pair.age_s > limit, "retard de %d s, borne %d s" % (
            int(pair.age_s), limit)
    return False, "chemin de pose inconnu : %s" % (pair.placement or "?")


def _title(pair: cr.Pair, release: cr.Release | None, *, due: bool) -> str:
    if due:
        return "#10438 : échéance proche de %s sur %s" % (
            pair.component, pair.host)
    return "#10438 : %s en retard sur %s (release %s)" % (
        pair.component, pair.host, _release_label(release))


def _body(pair: cr.Pair, release: cr.Release | None, *, due: bool) -> str:
    lines = ["Composant `%s` (%s) sur l'hôte `%s` : %s." % (
        pair.component, pair.placement or "?", pair.host, pair.state),
        "Release active : %s (activée %s)." % (
            _release_label(release), _activation(
                release.activated_at if release is not None else None))]
    if pair.detail:
        lines.append("Constat : %s." % _one_line(pair.detail))
    if pair.observed:
        lines.append("Version observée : %s (source : %s)." % (
            _one_line(pair.observed, 80), _one_line(pair.source, 120) or "?"))
    lines.append("Chemin de pose : %s ; exécutant déclaré : %s." % (
        pair.placement or "?", pair.executor or "?"))
    if due:
        lines.append("Échéance proche : la prolongation est une décision owner ; "
                     "le lot va au pilote.")
    lines.append("Source stable d'une release à l'autre : `%s` ; clôture "
                 "automatique par la sonde quand le composant satisfait la "
                 "release active (#10438)." % source_for(pair.host,
                                                         pair.component))
    return "\n".join(lines)


def _target(pair: cr.Pair, pilot: str | None,
            agents: dict) -> tuple[str | None, bool]:
    """L'exécutant déclaré s'il est un agent connu, sinon le pilote."""
    executor = (pair.executor or "").strip()
    if executor and executor in agents:
        return executor, agents[executor] == "externe"
    return (pilot or None), False


def assess(report: cr.Report, bounds, *, open_lots: dict,
           pilot: str | None = None, agents: dict | None = None,
           waking=()) -> list[Plan]:
    """Un plan par paire ; aucun geste sur une lecture instable ou sans bornes.

    ``open_lots`` : ``{source: lot ouvert}``, lu par l'appelant. ``agents`` :
    ``{nom: mode}`` des agents du registre, pour reconnaître l'exécutant
    déclaré et son mode ``externe``. Aucun nom d'agent n'est connu ici.
    ``waking`` (#10628) : hôtes dont le rattrapage de réveil est en cours ;
    leur retard n'ouvre aucun lot (un lot déjà ouvert reste suivi).
    """
    if bounds is None or not report.stable:
        return []
    agents = dict(agents or {})
    waking = frozenset(waking or ())
    plans = []
    for pair in report.pairs:
        source = source_for(pair.host, pair.component)
        lot = open_lots.get(source)
        lot_id = int(lot["id"]) if lot is not None else None
        target, externe = _target(pair, pilot, agents)
        if pair.state == dc.UP_TO_DATE:
            if lot is None:
                plans.append(Plan(source, pair.host, pair.component,
                                  pair.placement, "none",
                                  "à jour, aucun lot ouvert"))
                continue
            if pair.declared:
                # #10469 : une déclaration est une trace, jamais une preuve
                plans.append(Plan(source, pair.host, pair.component,
                                  pair.placement, "none",
                                  "à jour sur déclaration, non prouvé : lot "
                                  "gardé", lot=lot_id))
                continue
            artifact = work._code_artifact(lot)
            if artifact:
                # #11638 : un lot qui porte du code se fusionne, il ne se clôt
                # pas `done` ; sinon chaque passe relance le même refus.
                plans.append(Plan(source, pair.host, pair.component,
                                  pair.placement, "none",
                                  "à jour ; le lot porte %s : laissé à sa "
                                  "fusion" % artifact, lot=lot_id))
                continue
            proof = "sonde : a-jour sur la release %s" % (
                _release_label(report.release))
            if pair.observed:
                proof += " (observé %s)" % _one_line(pair.observed, 80)
            plans.append(Plan(source, pair.host, pair.component,
                              pair.placement, "close", proof, lot=lot_id))
            continue
        if pair.state == dc.DUE_SOON:
            # Une échéance proche va au pilote, jamais à l'exécutant.
            assignee, external = (pilot or None), False
            title = _title(pair, report.release, due=True)
            body = _body(pair, report.release, due=True)
            if lot is None:
                if not _liable(pair):
                    plans.append(Plan(
                        source, pair.host, pair.component, pair.placement,
                        "none",
                        "échéance proche mais hôte reportable §14 : aucun lot"))
                    continue
                plans.append(Plan(source, pair.host, pair.component,
                                  pair.placement, "create",
                                  "échéance proche : au pilote"
                                  + ("" if assignee else " (pilote illisible)"),
                                  title, body, assignee, external))
                continue
            changed = (lot.get("title") != title or lot.get("body") != body)
            reassign = bool(assignee) and (lot.get("assignee") or "") != assignee
            if assignee:
                why = "échéance proche : au pilote"
                why += " (réassigné)" if reassign else " (déjà suivi)"
            else:
                why = ("échéance proche : pilote illisible, lot laissé à "
                       "son porteur")
            plans.append(Plan(
                source, pair.host, pair.component, pair.placement,
                "refresh" if (changed or reassign) else "none", why,
                title, body, assignee, external, lot_id, reassign))
            continue
        if pair.state == dc.BEHIND:
            beyond, why = _beyond(report, pair, bounds)
            title = _title(pair, report.release, due=False)
            body = _body(pair, report.release, due=False)
            if lot is not None:
                changed = (lot.get("title") != title or lot.get("body") != body)
                plans.append(Plan(
                    source, pair.host, pair.component, pair.placement,
                    "refresh" if changed else "none",
                    ("lot ouvert ; release active mise à jour" if changed
                     else "lot ouvert, déjà suivi"),
                    title, body, lot=lot_id))
                continue
            if beyond and pair.host in waking:
                plans.append(Plan(
                    source, pair.host, pair.component, pair.placement,
                    "none", "rattrapage de réveil en cours, aucun lot avant "
                    "sa fin : " + why))
                continue
            if beyond:
                plans.append(Plan(
                    source, pair.host, pair.component, pair.placement,
                    "create", "au-delà de la borne : " + why, title, body,
                    target if target else None, externe and bool(target)))
                continue
            plans.append(Plan(source, pair.host, pair.component,
                              pair.placement, "none",
                              "sous la borne : " + why))
            continue
        plans.append(Plan(source, pair.host, pair.component, pair.placement,
                          "none", "%s : %s" % (pair.state,
                                               _one_line(pair.detail) or "-")))
    return plans


class WorkLotStore:
    """Le magasin de production : les gestes de lot du cœur ``work``.

    La lecture d'un lot ouvert se fait par ``source`` (index 0492) ; une
    course avec un autre écrivain se referme sur le lot gagnant, comme
    ``fingerprints.open_lot``. Aucune table ni migration nouvelle.
    """

    def __init__(self, db, *, app: str = "", actor: str = work.SYSTEM_SENDER):
        self.db = db
        self.app = app
        self.actor = actor

    def open(self, source: str) -> dict | None:
        rows = work.with_source(self.db, source, limit=0)
        for row in rows:
            if row.get("state") in OCCUPIED_STATES:
                return row
        return None

    def create(self, plan: Plan) -> dict:
        from .db import DbError, is_unique_violation
        try:
            return work.add(
                self.db, title=plan.title, body=plan.body, type=TYPE,
                priority=PRIORITY, source=plan.source, app=self.app,
                assignee=plan.assignee,
                externe=bool(plan.assignee) and plan.externe,
                actor=self.actor,
                note="ouverture mécanique (#10438) : %s ; source stable d'une "
                     "release à l'autre" % _one_line(plan.reason, 160))
        except DbError as exc:
            from .fingerprints import FINGERPRINT_INDEX
            if not is_unique_violation(exc, FINGERPRINT_INDEX):
                raise
            existing = self.open(plan.source)
            if existing is None:
                raise
            return existing

    def update(self, plan: Plan) -> dict | None:
        return work.update_generated(
            self.db, int(plan.lot), title=plan.title, body=plan.body,
            priority=PRIORITY, actor=self.actor,
            note="release active mise à jour (#10438)")

    def assign(self, plan: Plan) -> dict:
        return work.assign(self.db, int(plan.lot), plan.assignee,
                           externe=plan.externe, actor=self.actor)

    def close(self, plan: Plan) -> dict:
        return work.close(self.db, int(plan.lot), done=True,
                          note=plan.reason, actor=self.actor)


def reconcile(store: WorkLotStore, report: cr.Report, bounds, *,
              pilot: str | None = None, agents: dict | None = None,
              dry_run: bool = False, owned: set[str] | None = None,
              waking=()) -> list[dict]:
    """Évalue puis applique les plans ; une erreur ne retient pas les autres.

    Une lecture instable ou un bloc ``deployed`` absent rendent ``[]`` sans
    aucune écriture : le rapport reste en observation. Une lecture des lots
    ouverts en échec lève ``DriftError`` : jamais un create à l'aveugle, qui
    pourrait doubler un lot existant. ``owned`` (#10438) limite les gestes aux
    hôtes dont ce passage porte la seule vue (``owned_hosts``) : une paire
    n'est jamais créée par une vue et close par une autre.
    """
    if bounds is None or not report.stable:
        return []
    if owned is not None:
        report = replace(
            report, pairs=tuple(pair for pair in report.pairs
                                if pair.host in owned))
    sources = {source_for(pair.host, pair.component): pair
               for pair in report.pairs
               if pair.state in (dc.UP_TO_DATE, dc.BEHIND, dc.DUE_SOON)}
    open_lots = {}
    for source in sources:
        try:
            lot = store.open(source)
        except Exception as exc:  # noqa: BLE001 - une lecture en échec ne devine rien
            # Sans la lecture des lots ouverts, un create pourrait doubler un
            # lot existant : on s'arrête, le passage suivant relira.
            raise DriftError("lecture des lots ouverts impossible : %s"
                             % _one_line(exc, 200)) from exc
        if lot is not None:
            open_lots[source] = lot
    plans = assess(report, bounds, open_lots=open_lots, pilot=pilot,
                   agents=agents, waking=waking)
    actions = []
    for plan in plans:
        if plan.action == "none":
            continue
        if dry_run:
            actions.append(dict(plan.to_dict(), action="would-" + plan.action))
            continue
        try:
            if plan.action == "create":
                lot = store.create(plan)
                action = "created"
            elif plan.action == "refresh":
                lot = store.update(plan)
                action = "refreshed" if lot is not None else "vanished"
                if lot is not None and plan.reassign and plan.assignee:
                    store.assign(plan)
                    action += "+reassigned"
            elif plan.action == "close":
                lot = store.close(plan)
                action = "closed"
            else:
                continue
        except Exception as exc:  # noqa: BLE001 - les autres lots continuent
            actions.append(dict(plan.to_dict(), action="error",
                                reason="%s: %s" % (type(exc).__name__,
                                                   _one_line(exc, 200))))
            continue
        actions.append(dict(plan.to_dict(), action=action,
                            lot=int(lot["id"]) if lot else plan.lot))
    return actions


def pilot_of(cfg, db, project: str) -> str | None:
    """Le pilote du projet, par la lecture d'alerte (aucun nom en dur).

    Le noyau lit le rôle `orchestrateur` par ``alert_briefs`` (#2935), sans
    importer l'implémentation du module ``dev`` (#7650) : la réconciliation
    est un lecteur du noyau, pas un client du module.
    """
    from . import alert_briefs, canon as canon_mod, storage
    try:
        pilots = alert_briefs.project_pilots(
            project, storage.of(db).operations.listing(), cfg=cfg, db=db,
            canons=canon_mod.load_configured(cfg))
    except Exception:  # noqa: BLE001 - une lecture impossible ne devine rien
        return None
    return pilots[0] if pilots else None


def agents_of(db) -> dict:
    """``{nom: mode}`` des agents non retirés du registre."""
    from . import storage
    out = {}
    for row in storage.of(db).operations.listing():
        name = str(row.get("name") or "").strip()
        if name and not row.get("retired_ts"):
            out[name] = str(row.get("mode") or "execute")
    return out


def waking_hosts(db, cfg, hosts) -> frozenset[str]:
    """#10628 : les hôtes dont le rattrapage n'est pas terminé.

    Un hôte rattrape :

    * tant qu'un passage staging est en cours sur lui (``staging_watch.
      active_run`` le nomme, ou ne nomme aucun hôte) : ce passage est
      lui-même le rattrapage (note mesh-design du 15/12 20:43) ;
    * tant que sa dernière demande ``staging.wake`` est ``pending`` ou
      ``running`` ;
    * tant qu'il reste reporté burst dans l'attestation active
      (``current_target``) sans échec de rattrapage pour cette preuve (même
      commit et même évènement d'attestation, comme ``ensure_request``) :
      demande pas encore créée par l'adaptateur VM, ou nouvelle génération.

    Une lecture impossible ne retient rien : le retard suit la règle commune.
    """
    from . import release_cutoff, staging_watch, staging_wake
    hosts = sorted({str(host) for host in hosts or () if host})
    if not hosts:
        return frozenset()
    out = set()
    try:
        run = staging_watch.active_run(db)
    except Exception:  # noqa: BLE001 - une lecture impossible ne retient rien
        run = {}
    if isinstance(run, dict) and run.get("state") == "active":
        named = run.get("hosts") or {}
        out.update(host for host in hosts if not named or host in named)
    try:
        topology = release_cutoff.staging_topology_of(cfg)
    except Exception:  # noqa: BLE001 - idem
        return frozenset(out)
    for host in hosts:
        if host in out:
            continue
        try:
            wake = staging_wake.latest(db, host) or {}
            state = wake.get("state")
            if state in ("pending", "running"):
                out.add(host)
                continue
            target = staging_wake.current_target(db, host, topology=topology)
        except Exception:  # noqa: BLE001 - idem, hôte par hôte
            continue
        if target is None:
            continue
        proof = staging_wake.target_event_id(target)
        failed = (state == "failed"
                  and str(wake.get("sha") or "").lower()
                  == str(target.get("sha") or "").lower()
                  and (proof is None or wake.get("proof_event") == proof))
        if not failed:
            out.add(host)
    return frozenset(out)


def reconcile_from_db(db, cfg, report: cr.Report, *, dry_run: bool = False,
                      app: str | None = None) -> dict:
    """Le point d'entrée de la CLI : bornes compilées, pilote, magasin."""
    from . import mechanics
    project = (app if app is not None else (cfg.project or "")).strip()
    try:
        document = mechanics.configured(cfg)
    except mechanics.MechanicsError as exc:
        raise DriftError("canon illisible : %s" % exc) from exc
    bounds = document.deployed
    if bounds is None:
        return {"schema": SCHEMA, "bounds": None, "dry_run": dry_run,
                "reason": "bloc `deployed` absent : rapport en observation, "
                          "aucun lot de déploiement",
                "actions": []}
    if not project:
        raise DriftError("projet inconnu (AMEESH_PROJECT vide) : aucun lot "
                         "de déploiement ne peut être rattaché")
    pilot = pilot_of(cfg, db, project)
    store = WorkLotStore(db, app=project)
    # #10438 : une seule vue par paire. L'hôte courant ne réconcilie que ses
    # propres paires (sa sonde locale fait foi) et sa part des hôtes sans
    # réconciliateur ; jamais la paire d'une autre VM, vue d'une preuve
    # partagée qui peut diverger de sa sonde locale.
    here = (getattr(cfg, "host", "") or "").strip()
    owned = owned_hosts(report, here)
    # #10628 : un hôte burst réveillé n'ouvre aucun lot de retard avant la
    # fin de son rattrapage de réveil (seuls les hôtes en retard sont lus).
    waking = waking_hosts(db, cfg, {
        pair.host for pair in report.pairs
        if pair.state == dc.BEHIND and (owned is None or pair.host in owned)})
    actions = reconcile(store, report, bounds, pilot=pilot,
                        agents=agents_of(db), dry_run=dry_run, owned=owned,
                        waking=waking)
    return {"schema": SCHEMA, "bounds": bounds.to_dict(), "dry_run": dry_run,
            "reason": "", "pilot": pilot,
            "owned": sorted(owned) if owned is not None else None,
            "waking": sorted(waking),
            "actions": actions}

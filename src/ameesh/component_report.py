# SPDX-License-Identifier: AGPL-3.0-only
"""Rapport hôte × composant en observation (#10437, étude #10426 V3).

Le registre de V1 (``deployed_components``) dit quels composants une release
installe et par quel chemin ; les sondes de V2 (``component_probes``) lisent
leur identité sur un hôte. Ce module compare, pour chaque paire hôte ×
composant, la version observée à celle de la **release active au staging**,
et rend l'un des cinq états de l'étude (axe 5) :

* ``a-jour`` : la release active est ancêtre de la version observée
  (``git merge-base --is-ancestor``), ou, pour un helper root, l'empreinte du
  fichier posé est celle de sa source dans l'arbre de la release active ;
* ``en-retard`` : la version observée est connue de l'histoire mais ne
  contient pas la release active ; l'âge court depuis l'activation au
  staging de la plus ancienne release encore manquante ;
* ``incompatible`` : une dépendance déclarée est prouvée hors de sa plage ;
* ``echeance-proche`` : l'échéance codée d'un helper tombe dans le délai
  (``DUE_SOON_S``) ou est passée ;
* ``non-concluant`` : aucune observation, sonde en échec, SHA absent de
  l'histoire, empreinte sans source dans la release, dépendance non prouvée
  d'une version sinon à jour, ou release active changée pendant la lecture.
  Jamais ``a-jour`` par défaut.

**Hôtes requis.** Les hôtes de la séquence staging déclarés par les fiches
Host du canon (``staging.kind``), moins les reportables de §14 : un serveur
sans exécutant (``server``) et le poste (``workstation``). Leur décalage est
rapporté, jamais compté. Aucun nom d'hôte n'est connu de ce module.

**Observation seule.** Le rapport ne retient rien (ni staging, ni release, ni
paquet, §3, §12, §14) et n'émet aucune alerte ; son seul événement est la
sonde locale publiée par le passage périodique (#10479, plus bas). Le
décalage de l'adaptateur VM reste porté par la seule alerte
``vm_adapter_drift`` : sa ligne ici est lue par la même fonction de preuve
(``staging_watch.vm_adapter_status``) et la nomme, sans seconde alerte.

Les preuves partagées viennent du journal du mesh, selon le champ
``evidence`` du registre : l'attestation de staging (commit actif par hôte),
le tick de l'exécutant de staging, le tick du worker de l'adaptateur. La
sonde locale (V2) complète la ligne de l'hôte qui lance le rapport : c'est la
seule lecture des helpers root, toujours statique.

**Processus contre lien installé** (relecture cx2 de 75dc24d8a9eb). Pour un
composant prouvé par le tick d'un processus (``PROCESS_EVIDENCE`` : exécutant
de staging, worker de l'adaptateur), la sonde locale ne lit que le lien du
venv **installé** ; le tick porte le venv **lancé** et, pour l'adaptateur,
l'alerte ``vm_adapter_drift``. Les deux preuves sont gardées et comparées
(``merge_process``) : le tick reste l'identité de la ligne, le lien local
s'ajoute aux identités qui doivent aussi contenir la release (``also``), et
l'alerte du tick est conservée. Un lien récent ne masque donc jamais un
processus resté sur l'ancienne release. Un tick périmé, ou absent, reste
non concluant, quel que soit le lien : le processus n'est pas relevé.

**Exécuteur du contrôleur** (#11347). L'hôte du contrôleur est hors de la
séquence staging ; son exécuteur d'agent publie le venv qu'il a lancé
(``runner.venv``, ``Runner.runner_venv_once``) et ses composants
``runner-tick`` le lisent (``runner_observations``). Un rattrapage qui
bascule le lien sans relancer l'unité reste donc en retard, et le lot de
dérive (#10438) s'ouvre au-delà de la borne de son chemin de pose.

**Source la plus récente** (#10469). Un composant prouvé par l'attestation
peut n'avoir qu'une attestation ancienne : hôte reporté ou serveur sans
exécutant, que la dernière attestation ne nomme plus, ou qu'elle nomme avec
un ``actif`` resté ancien (relecture cx2 de 2ea9067a8c65). Pour **chaque**
hôte, la ligne prend la source la plus récente et la plus forte
(``strongest``) : la version
vivante de la présence de l'hôte (``ameesh hosts``, hôte en ligne) ; à défaut,
le dernier rattrapage déclaré réussi (``ameesh release catchup``), marqué
« déclaré, non prouvé » ; à défaut, l'attestation. Une source plus ancienne
ne l'emporte jamais sur une plus récente ; une présence hors ligne ne dit
rien. Une ligne à jour sur la seule déclaration ne clôt aucun lot (#10438).

**Porteurs et sondes partagées** (#10479). L'exécutant de staging est élu :
il n'est porté que par les candidats que ses ticks déclarent, et requis sur
le seul détenteur du bail de son rôle ; un autre candidat est une réserve,
rapportée sans être comptée (sans détenteur lisible, chaque candidat reste
requis). Un hôte vu par ses seules observations (le worker de l'adaptateur)
prend la classe que ces composants partagent, et porte donc aussi ses autres
composants (le helper de réinstallation). Enfin, le passage périodique d'une
VM (``--reconcile`` hors simulation) publie sa sonde locale
(``PROBE_EVENT``) ; le rapport d'un autre hôte relit la plus récente si elle
est fraîche (``PROBE_FRESH_S``), au même titre qu'une sonde locale. C'est la
seule écriture du rapport : une lecture, jamais une alerte ni un geste.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import re
import time

from . import deployed_components as dc

SCHEMA = "ameesh-component-report/1"

#: Rôles reportables de la séquence staging (§14, ``canon.STAGING_KINDS``).
DEFERRABLE_KINDS = ("server", "workstation")
#: Classe du registre ← ``staging.kind`` de la fiche (même table que V2).
CLASS_BY_KIND = {"agents": "agents", "server": "serveur",
                 "workstation": "poste"}

#: les preuves qui relèvent le venv d'un processus en cours, pas son lien
PROCESS_EVIDENCE = ("executor-tick", "adapter-tick", "runner-tick")

#: #11347 : le venv lancé que publie chaque exécuteur d'agent (``runner.venv``)
RUNNER_VENV_EVENT = "runner.venv"
#: republié au plus tard après ce délai, même inchangé (fil des versions, 10 min)
RUNNER_VENV_REPORT_S = 1800
#: au-delà, un relevé ne prouve plus ce qui tourne
RUNNER_VENV_FRESH_S = 3600
#: un relevé par exécuteur et par demi-heure au plus : de quoi couvrir la
#: fenêtre de tout le mesh sans perdre celui d'un hôte
RUNNER_VENV_READ = 5000
#: fenêtre de lecture des relevés ; un exécuteur jamais vu y est muet depuis
#: son début (un exécuteur antérieur à #11347 ne publie rien)
RUNNER_VENV_DAYS = 7

_HEX = re.compile(r"[0-9a-f]{7,40}")
_SHA = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"v?([0-9]+\.[0-9]+\.[0-9]+)")

#: #10479 : la sonde locale publiée par le passage périodique de chaque VM
PROBE_EVENT = "staging.components.probe"
#: republiée au plus tard après ce délai, même inchangée (timer de 10 min)
PROBE_REPORT_S = 1800
#: au-delà, une sonde publiée ne prouve plus rien
PROBE_FRESH_S = 3600
PROBES_READ = 100

#: #10469 : le marquage d'une ligne prouvée par la seule déclaration
DECLARED = "déclaré, non prouvé"
PRESENCE = "présence en ligne"


@dataclass(frozen=True)
class Release:
    """Une release activée au staging : commit, instant, version si taguée."""
    sha: str
    activated_at: float
    event_id: int = 0
    version: str | None = None

    def key(self) -> tuple:
        return (self.sha, self.event_id)


@dataclass(frozen=True)
class Observation:
    """Ce qu'une preuve dit d'un composant sur un hôte.

    ``identity`` est un commit (preuve ``venv-path``), une version
    (``version``) ou None ; ``fingerprint`` l'empreinte d'un helper posé ;
    ``also`` d'autres commits qui doivent aussi contenir la release (le venv
    installé de l'adaptateur à côté de celui qui tourne)."""
    identity: str | None
    source: str
    observed_at: float | None = None
    version: str | None = None
    fingerprint: str | None = None
    expires_at: float | None = None
    also: tuple[str, ...] = ()
    reason: str = ""
    alert: str | None = None
    #: #11347 : un exécuteur attendu qui ne publie plus (ou jamais) son venv
    #: lancé, depuis cet instant : il ne tourne pas les releases activées après
    silent_since: float | None = None
    #: #10469 : un rattrapage déclaré, trace sans valeur de preuve
    declared: bool = False


@dataclass(frozen=True)
class HostEntry:
    name: str
    kind: str | None
    host_class: str | None
    #: #10438 : le poste nommé par la dernière attestation de staging. None =
    #: aucune attestation lue (jamais « en ligne » par défaut).
    online: bool | None = None
    #: #10488 : VM d'agents `burst` dont l'arrêt est soldé par l'adaptateur
    #: (`host staging-off`, préfixe exact). Elle est reportée comme le poste
    #: éteint de §14 : jamais requise, sa mise à jour attend son réveil.
    settled_off: bool = False

    @property
    def required(self) -> bool:
        return self.kind not in DEFERRABLE_KINDS and not self.settled_off


@dataclass(frozen=True)
class Pair:
    host: str
    component: str
    required: bool
    state: str
    detail: str = ""
    age_s: float | None = None
    observed: str | None = None
    source: str = ""
    placement: str = ""
    executor: str = ""
    alert: str | None = None
    #: #10438 : l'hôte est attesté en ligne (utile au poste, reportable §14).
    online: bool | None = None
    #: #10469 : la version vient d'un rattrapage déclaré, non prouvé
    declared: bool = False
    #: #10479 : candidat d'un processus élu sans en détenir le bail
    standby: bool = False
    #: #11143 : les autres commits observés qui doivent aussi contenir ce
    #: qu'on attend (le lien installé de l'adaptateur), hors du schéma JSON.
    also: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"host": self.host, "component": self.component,
                "required": self.required, "state": self.state,
                "detail": self.detail, "age_s": self.age_s,
                "observed": self.observed, "source": self.source,
                "placement": self.placement, "executor": self.executor,
                "alert": self.alert, "online": self.online,
                "declared": self.declared, "standby": self.standby}


@dataclass(frozen=True)
class Report:
    release: Release | None
    pairs: tuple[Pair, ...]
    stable: bool = True
    reason: str = ""
    now: float = 0.0
    registry_digest: str = ""
    #: #10438 : les releases activées avant l'active, la plus récente d'abord,
    #: pour compter les releases actives consécutives qu'un composant manque.
    previous: tuple[Release, ...] = ()
    #: #10438 : les fiches hôtes lues avec le rapport (``kind`` compris), pour
    #: que la réconciliation sache quels hôtes portent leur propre sonde sans
    #: relire le canon. Hors du schéma JSON : c'est la provenance de la lecture.
    hosts: tuple[HostEntry, ...] = ()
    action_warnings: tuple[dict, ...] = ()
    automatic_catchup: dict | None = None

    def counts(self, *, required_only: bool = True) -> dict:
        out = {state: 0 for state in dc.STATES}
        for pair in self.pairs:
            if pair.required or not required_only:
                out[pair.state] += 1
        return out

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "stable": self.stable, "reason": self.reason,
                "now": self.now, "registry": self.registry_digest,
                "release": (None if self.release is None else {
                    "sha": self.release.sha,
                    "activated_at": self.release.activated_at,
                    "event_id": self.release.event_id,
                    "version": self.release.version}),
                "counts": self.counts(),
                "action_warnings": list(self.action_warnings),
                "pairs": [pair.to_dict() for pair in self.pairs]}


class History:
    """L'histoire Git qui prouve l'ascendance ; le doute ne prouve rien.

    ``resolve(prefix)`` rend le commit complet connu de l'histoire, sinon
    None ; ``descends(ancestor, descendant)`` dit si le premier est ancêtre du
    second (commits complets) ; ``blob_fingerprint(sha, path)`` l'empreinte
    SHA-256 d'un fichier dans l'arbre d'un commit, sinon None."""

    def resolve(self, prefix: str) -> str | None:  # pragma: no cover - interface
        return None

    def descends(self, ancestor: str, descendant: str) -> bool:  # pragma: no cover
        return False

    def blob_fingerprint(self, sha: str, path: str) -> str | None:  # pragma: no cover
        return None


def _version_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    match = _TAG.fullmatch(value.strip())
    return match.group(1) if match else None


def _satisfies(history: History, release_sha: str, identity: str) -> bool | None:
    """True si ``identity`` contient la release, False si connue sans la
    contenir, None si elle est absente de l'histoire (non concluant)."""
    if not isinstance(identity, str) or not _HEX.fullmatch(identity):
        return None
    full = history.resolve(identity)
    if full is None:
        return None
    if full == release_sha:
        return True
    return bool(history.descends(release_sha, full))


def _missing_since(history: History, releases, identity: str,
                   active: Release) -> float:
    """Activation de la plus ancienne release encore manquante, d'affilée."""
    since = active.activated_at
    for older in releases:
        if older.activated_at >= since or older.sha == active.sha:
            continue
        if _satisfies(history, older.sha, identity) is False:
            since = older.activated_at
        else:
            break
    return since


def _missing_since_fingerprint(history: History, source: str, releases,
                               fingerprint: str, active: Release) -> float:
    """#10438 : même datation pour une empreinte de helper root.

    L'empreinte posée satisfait toute release dont l'arbre porte le même
    contenu ; le retard court depuis l'activation de la plus ancienne release
    qui ne le porte pas, sans s'arrêter à la seule release active. Une source
    absente de l'arbre (``None``) arrête la lecture : elle ne prouve rien.
    """
    since = active.activated_at
    for older in releases:
        if older.activated_at >= since or older.sha == active.sha:
            continue
        expected = history.blob_fingerprint(older.sha, source)
        if expected is None or expected == fingerprint:
            break
        since = older.activated_at
    return since


def _silent_state(observation: Observation, release: Release | None,
                  releases, *, now: float) -> tuple[str, str, float | None]:
    """#11347 : un exécuteur attendu, muet depuis ``silent_since``.

    Un exécuteur vivant republie son venv au moins toutes les
    ``RUNNER_VENV_REPORT_S`` : muet, il ne tourne pas (ou pas encore) le code
    qui publie, donc aucune release activée depuis. Le retard part de la plus
    ancienne release activée après le dernier relevé. Une release activée
    depuis moins de ``RUNNER_VENV_FRESH_S`` laisse à l'exécuteur relancé le
    temps de publier : la ligne reste non concluante."""
    if release is None or not _SHA.fullmatch(release.sha or ""):
        return dc.INCONCLUSIVE, "release active inconnue", None
    if now - release.activated_at < RUNNER_VENV_FRESH_S:
        return (dc.INCONCLUSIVE, "%s ; release activée il y a moins d'une "
                "heure, relevé attendu" % (observation.reason
                                          or "exécuteur muet"), None)
    missed = [item for item in (release,) + tuple(releases or ())
              if item.activated_at >= observation.silent_since]
    since = min((item.activated_at for item in missed),
                default=release.activated_at)
    return (dc.BEHIND, "%s : aucune release activée depuis n'est prouvée "
            "lancée" % (observation.reason or "exécuteur muet"),
            max(0.0, now - since))


def pair_state(component: dc.Component, observation: Observation | None,
               release: Release | None, history: History, *, now: float,
               dependencies=None, releases=(),
               due_soon_s: float = dc.DUE_SOON_S) -> tuple[str, str, float | None]:
    """(état, détail, âge) d'une paire hôte × composant.

    ``dependencies`` donne la version (``X.Y.Z``) prouvée de chaque composant
    dont celui-ci dépend sur ce même hôte ; une absence ne vaut jamais
    preuve. ``releases`` : activations précédentes, la plus récente d'abord,
    pour dater le début du retard."""
    if observation is None:
        return dc.INCONCLUSIVE, "aucune observation", None
    if observation.identity is None and observation.silent_since is not None:
        return _silent_state(observation, release, releases, now=now)
    if observation.identity is None and observation.fingerprint is None:
        return (dc.INCONCLUSIVE, observation.reason or "observation sans identité",
                None)
    known = dependencies or {}
    unproven = []
    for requirement in component.requires:
        version = known.get(requirement.component)
        if not isinstance(version, str):
            unproven.append(requirement.component)
            continue
        try:
            accepted = requirement.accepts(version)
        except dc.RegistryError:
            unproven.append(requirement.component)
            continue
        if not accepted:
            return (dc.INCOMPATIBLE, "%s %s hors de %s" % (
                requirement.component, version,
                requirement.range.text if requirement.range is not None
                else ">=" + str(requirement.min_version)), None)
    if observation.expires_at is not None \
            and observation.expires_at - now <= due_soon_s:
        remaining = observation.expires_at - now
        return (dc.DUE_SOON, "échéance %s%s" % (
            time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(observation.expires_at)),
            " dépassée" if remaining <= 0 else ""), None)
    if release is None or not _SHA.fullmatch(release.sha or ""):
        return dc.INCONCLUSIVE, "release active inconnue", None
    if component.proof == "fingerprint":
        if not component.source or not observation.fingerprint:
            return dc.INCONCLUSIVE, "empreinte ou source absente", None
        expected = history.blob_fingerprint(release.sha, component.source)
        if expected is None:
            return (dc.INCONCLUSIVE, "source absente de l'arbre de la release",
                    None)
        if observation.fingerprint != expected:
            if observation.identity is None:
                return (dc.INCONCLUSIVE, observation.reason
                        or "empreinte sans tag de release", None)
            since = _missing_since_fingerprint(
                history, component.source, releases,
                observation.fingerprint, release)
            return (dc.BEHIND, "posé %s, release %s" % (
                observation.identity, release.version or release.sha[:12]),
                max(0.0, now - since))
    elif component.proof == "version":
        expected = release.version
        observed = _version_text(observation.identity)
        if expected is None or observed is None:
            return dc.INCONCLUSIVE, "version illisible", None
        if dc.version_key(observed) < dc.version_key(expected):
            return (dc.BEHIND, "version %s, release %s" % (observed, expected),
                    max(0.0, now - release.activated_at))
    else:
        for identity in (observation.identity,) + tuple(observation.also):
            verdict = _satisfies(history, release.sha, identity)
            if verdict is None:
                return (dc.INCONCLUSIVE, "SHA %s hors de l'histoire" % (
                    identity or "inconnu")[:12], None)
            if verdict is False:
                since = _missing_since(history, releases, identity, release)
                return (dc.BEHIND, "observé %s, release %s%s" % (
                    identity[:12], release.version or release.sha[:12],
                    " ; " + observation.reason if observation.reason else ""),
                    max(0.0, now - since))
    if unproven:
        return (dc.INCONCLUSIVE, "dépendance non prouvée : %s"
                % ", ".join(unproven), None)
    return dc.UP_TO_DATE, DECLARED if observation.declared else "", None


def _shared_class(registry: dc.Registry, names) -> str | None:
    """#10479 : la seule classe que partagent les composants observés."""
    shared = None
    for name in names:
        try:
            classes = set(registry.get(name).host_classes)
        except KeyError:
            continue
        shared = classes if shared is None else shared & classes
    return next(iter(shared)) if shared and len(shared) == 1 else None


def _absent(component: dc.Component, entry: HostEntry) -> str:
    """#10479 : pourquoi une paire n'a aucune observation, dit sur la ligne."""
    if entry.online is False:
        return "aucune observation : hôte absent de la dernière attestation"
    if component.evidence is None:
        return "aucune observation : sonde locale seule, non publiée par l'hôte"
    return "aucune observation"


def build(registry: dc.Registry, hosts, observations: dict,
          release: Release | None, history: History, *, now: float,
          releases=(), versions=None, due_soon_s: float = dc.DUE_SOON_S,
          stable: bool = True, reason: str = "", carriers=None) -> Report:
    """Le rapport sur ``hosts`` (``HostEntry``) et leurs composants déclarés.

    ``observations`` : ``{(hôte, composant): Observation}`` ; une paire
    observée sur un hôte hors de la séquence déclarée (le worker de
    l'adaptateur) est rapportée comme requise. ``versions`` :
    ``{(hôte, composant): "X.Y.Z"}`` pour les dépendances ; un composant
    dont dépend un autre et que l'hôte ne porte pas est lu à la version de la
    release active. ``stable=False`` rend toute paire non concluante.
    ``carriers`` (#10479) : ``{composant: (hôtes, détenteur)}`` d'un
    processus élu ; hors de ces hôtes la paire n'existe pas, et elle n'est
    requise que sur le détenteur (``None`` : sur chaque candidat)."""
    versions = dict(versions or {})
    carriers = dict(carriers or {})
    entries = list(hosts)
    names = {entry.name for entry in entries}
    for host in sorted({host for host, _component in observations}):
        if host not in names:
            entries.append(HostEntry(host, None, _shared_class(
                registry, [name for seen, name in observations if seen == host])))
            names.add(host)
    pairs = []
    for entry in entries:
        carried = list(registry.for_host_class(entry.host_class)) \
            if entry.host_class else []
        carried_names = {component.name for component in carried}
        for (host, name) in sorted(observations):
            if host == entry.name and name not in carried_names:
                try:
                    carried.append(registry.get(name))
                except KeyError:
                    continue
                carried_names.add(name)
        for component in sorted(carried, key=lambda c: c.name):
            standby = False
            if component.name in carriers:
                elected, holder = carriers[component.name]
                if entry.name not in elected:
                    continue
                standby = holder is not None and entry.name != holder
            observation = observations.get((entry.name, component.name))
            dependencies = {}
            for requirement in component.requires:
                if requirement.component in carried_names:
                    value = versions.get((entry.name, requirement.component))
                else:
                    value = release.version if release is not None else None
                if value is not None:
                    dependencies[requirement.component] = value
            if not stable:
                state, detail, age = (dc.INCONCLUSIVE,
                                      reason or "lecture instable", None)
            else:
                state, detail, age = pair_state(
                    component, observation, release, history, now=now,
                    dependencies=dependencies, releases=releases,
                    due_soon_s=due_soon_s)
                if observation is None:
                    detail = _absent(component, entry)
            pairs.append(Pair(
                host=entry.name, component=component.name,
                required=entry.required and not standby, state=state,
                detail=detail, age_s=age, standby=standby,
                observed=(observation.identity if observation else None),
                source=(observation.source if observation else ""),
                placement=component.placement, executor=component.executor,
                alert=(observation.alert if observation else None),
                online=entry.online,
                declared=bool(observation and observation.declared),
                also=(tuple(observation.also) if observation else ())))
    return Report(release, tuple(pairs), stable=stable, reason=reason,
                  now=now, registry_digest=registry.digest,
                  previous=tuple(releases), hosts=tuple(entries))


def merge_process(held: Observation | None,
                  local: Observation) -> Observation:
    """Le tick d'un processus (``held``) et la sonde locale de son lien
    installé (``local``), gardés ensemble.

    Le tick reste l'identité ; le lien installé, s'il diffère, doit aussi
    contenir la release ; l'alerte et le motif du tick sont conservés. Sans
    tick, ou sur un tick périmé (identité absente), la ligne reste non
    concluante : le lien seul ne dit pas ce qui tourne."""
    installed = local.identity
    if held is None:
        return Observation(
            None, "sonde locale (lien installé)", local.observed_at,
            reason="processus non relevé (aucun tick)%s" % (
                " ; lien installé %s" % installed[:12] if installed else ""))
    also = list(held.also)
    if installed and installed != held.identity and installed not in also:
        also.append(installed)
    reason = held.reason
    if held.identity is None and installed:
        reason = "%s ; lien installé %s" % (
            held.reason or "processus non relevé", installed[:12])
    return replace(held, also=tuple(also), reason=reason,
                   source=held.source + " + sonde locale")


def _apply_probe(observations: dict, versions: dict, registry: dc.Registry,
                 host: str, readings) -> None:
    """Une sonde de l'hôte ``host`` (locale ou publiée) complète sa ligne."""
    for name, observation in (readings or {}).items():
        held = observations.get((host, name))
        try:
            evidence = registry.get(name).evidence
        except KeyError:
            evidence = None
        if evidence in PROCESS_EVIDENCE:
            # la version reste celle du processus relevé, jamais du lien
            observations[(host, name)] = merge_process(held, observation)
            continue
        if (held is None or held.identity is None
                or observation.identity is not None
                or observation.fingerprint is not None):
            observations[(host, name)] = observation
        if observation.version:
            versions[(host, name)] = observation.version


def collect(registry: dc.Registry, read_release, read_observations,
            history: History, *, hosts, now: float, due_soon_s=dc.DUE_SOON_S,
            local=None, shared=None, carriers=None) -> Report:
    """Lit la release active, les observations, puis relit la release.

    Une release active changée pendant la lecture rend le rapport non
    concluant en entier : les observations ont pu être comparées à une
    release qui n'est plus la bonne. ``read_release()`` rend ``(release,
    releases précédentes)`` ; ``read_observations()`` rend ``(observations,
    versions)`` ; ``local`` (hôte, observations) complète la ligne de l'hôte
    qui lance le rapport, une observation locale concluante l'emportant —
    sauf pour une preuve de processus (``PROCESS_EVIDENCE``), où les deux
    sont gardées et comparées (``merge_process``). ``hosts`` peut être un
    appelable (#10438) : il est lu après la première release et avant les
    observations, pour que la liste des hôtes suive l'attestation qui vient
    d'être lue (poste en ligne). ``shared`` (#10479) : ``{hôte:
    observations}`` des sondes publiées par les autres hôtes, appliquées
    comme une sonde locale ; celle de l'hôte courant l'emporte."""
    release, releases = read_release()
    entries = hosts() if callable(hosts) else hosts
    observations, versions = read_observations()
    observations = dict(observations)
    versions = dict(versions or {})
    here = local[0] if local is not None else None
    for host, readings in sorted((shared or {}).items()):
        if host != here:
            _apply_probe(observations, versions, registry, host, readings)
    if local is not None:
        _apply_probe(observations, versions, registry, here, local[1])
    again, _older = read_release()
    stable = (release is None and again is None) or (
        release is not None and again is not None
        and release.key() == again.key())
    reason = "" if stable else (
        "release active changée pendant la lecture (%s → %s)" % (
            release.sha[:12] if release else "aucune",
            again.sha[:12] if again else "aucune"))
    return build(registry, entries, observations, again if stable else release,
                 history, now=now, releases=releases, versions=versions,
                 due_soon_s=due_soon_s, stable=stable, reason=reason,
                 carriers=carriers)


# ---------------------------------------------------------------------------
# Lecture des preuves du mesh (journal partagé, clones locaux)
# ---------------------------------------------------------------------------

class GitHistory(History):
    """L'histoire des clones locaux qui prouvent déjà l'ascendance (#5558)."""

    def __init__(self, repos):
        self.repos = [repo for repo in repos or () if repo]
        self._resolved: dict = {}
        self._blobs: dict = {}

    def resolve(self, prefix):
        from . import canon
        if not isinstance(prefix, str) or not _HEX.fullmatch(prefix):
            return None
        if prefix not in self._resolved:
            found = None
            for repo in self.repos:
                try:
                    found = canon.git_commit(repo, prefix)
                except canon.GitError:
                    found = None
                if found:
                    break
            self._resolved[prefix] = found
        return self._resolved[prefix]

    def descends(self, ancestor, descendant):
        from . import canon
        for repo in self.repos:
            if canon.git_commit(repo, ancestor) and canon.git_commit(repo, descendant):
                return canon.git_contains(repo, ancestor, descendant)
        return False

    def blob_fingerprint(self, sha, path):
        import hashlib
        from . import component_probes
        key = (sha, path)
        if key not in self._blobs:
            value = None
            for repo in self.repos:
                out = component_probes._git(repo, ["cat-file", "blob",
                                                   "%s:%s" % (sha, path)])
                if out is not None:
                    value = hashlib.sha256(out).hexdigest()
                    break
            self._blobs[key] = value
        return self._blobs[key]


def _venv_commit(value) -> str | None:
    return dc.normalize_identity("venv-path", value) if value else None


def releases_from(attested) -> tuple[Release | None, tuple[Release, ...]]:
    """La release active (attestation la plus récente) et les précédentes."""
    rows = sorted((row for row in attested or ()
                   if _SHA.fullmatch(str((row.get("data") or {}).get("sha") or ""))),
                  key=lambda row: int(row.get("id") or 0), reverse=True)
    out = []
    for row in rows:
        data = row.get("data") or {}
        tag = (data.get("vm_adapter") or {}).get("tag") \
            if isinstance(data.get("vm_adapter"), dict) else None
        release = Release(data["sha"], float(row.get("ts") or 0),
                          int(row.get("id") or 0), _version_text(tag))
        if out and out[-1].sha == release.sha:
            # Même commit réattesté : l'activation est la première.
            out[-1] = replace(release, event_id=out[-1].event_id,
                              version=out[-1].version or release.version)
            continue
        out.append(release)
    if not out:
        return None, ()
    return out[0], tuple(out[1:])


def attestation_observations(attested, registry: dc.Registry, topology) -> dict:
    """Le commit actif de chaque hôte, de l'attestation la plus récente qui
    le nomme ; un hôte reporté ensuite garde ce dernier commit actif."""
    by_class = {}
    for component in registry.components:
        if component.evidence == "attestation":
            for host_class in component.host_classes:
                by_class.setdefault(host_class, component.name)
    out = {}
    deferred = {}
    for row in sorted(attested or (), key=lambda r: int(r.get("id") or 0),
                      reverse=True):
        data = row.get("data") or {}
        for host, reason in (data.get("reportes") or {}).items():
            if isinstance(reason, dict):
                deferred.setdefault(host, str(reason.get("raison") or "reporté"))
        for host, sheet in (data.get("hotes") or {}).items():
            entry = topology.get(host)
            name = by_class.get(entry.host_class) if entry else None
            if not name or (host, name) in out or not isinstance(sheet, dict):
                continue
            actif = sheet.get("actif")
            if isinstance(actif, str) and _HEX.fullmatch(actif):
                out[(host, name)] = Observation(
                    actif, "attestation #%s" % row.get("id"),
                    float(row.get("ts") or 0),
                    reason=("reporté : " + deferred[host][:120])
                    if host in deferred else "")
    for host, reason in deferred.items():
        entry = topology.get(host)
        name = by_class.get(entry.host_class) if entry else None
        if name and (host, name) not in out:
            out[(host, name)] = Observation(None, "attestation",
                                            reason="reporté : " + reason[:120])
    return out


def strongest(attested: Observation | None, presence: Observation | None,
              declared: Observation | None) -> Observation | None:
    """#10469 : la source la plus récente, à égalité la plus forte.

    Force décroissante : présence vivante, rattrapage déclaré, attestation.
    Une source sans identité ou sans date ne concourt pas ; l'attestation
    reste la ligne si rien d'autre ne parle (y compris son motif « reporté »).
    """
    ranked = [(observation.observed_at, -strength, observation)
              for strength, observation in enumerate((presence, declared, attested))
              if observation is not None and observation.identity
              and observation.observed_at is not None]
    if not ranked:
        return attested
    return max(ranked, key=lambda item: item[:2])[2]


def presence_observations(views, *, project: str = "") -> dict:
    """#10469 : la version vivante de chaque hôte en ligne, ``{hôte: obs}``.

    ``views`` : les objets ``ameesh-host/1`` (``host_roster.remote_views``).
    Un hôte hors ligne, sans commit lisible ou sans date ne dit rien."""
    out = {}
    for view in views or ():
        if not isinstance(view, dict) or view.get("online") is not True:
            continue
        commit = str(view.get("ameesh_commit") or "").strip().lower()
        seen = view.get("last_seen_ts")
        if not _HEX.fullmatch(commit) or not isinstance(seen, (int, float)):
            continue
        out[str(view.get("host"))] = Observation(
            commit, PRESENCE, float(seen),
            version=_version_text(view.get("ameesh_version")))
    return out


def catchup_observations(declarations) -> dict:
    """#10469 : le dernier rattrapage déclaré réussi, ``{hôte: obs}``.

    ``declarations`` : ``staging_deferred.declarations`` (le plus récent par
    hôte). Un échec déclaré, un commit illisible ou une date illisible ne
    disent rien ; la ligne reste marquée « déclaré, non prouvé »."""
    import datetime as _dt
    out = {}
    for host, data in (declarations or {}).items():
        if not isinstance(data, dict) or data.get("result") != "ok":
            continue
        sha = str(data.get("sha") or "")
        try:
            when = _dt.datetime.strptime(
                str(data.get("date") or ""), "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=_dt.timezone.utc).timestamp()
        except ValueError:
            continue
        if not _SHA.fullmatch(sha):
            continue
        out[host] = Observation(
            sha, "rattrapage déclaré (%s)" % (data.get("actor") or "?"), when,
            version=_version_text(data.get("tag")), reason=DECLARED,
            declared=True)
    return out


def off_attestation(observations: dict, attested, registry: dc.Registry,
                    topology, *, presence: dict, declared: dict) -> dict:
    """#10469 : pour chaque hôte, la ligne de ses composants ``attestation``
    prend ``strongest`` entre l'attestation qui le nomme, sa présence en
    ligne et son dernier rattrapage déclaré.

    Être nommé par la dernière attestation ne protège pas un ``actif``
    ancien : une présence ou un rattrapage postérieurs l'emportent, et
    l'attestation garde la ligne tant que rien de plus récent ne parle.
    ``attested`` reste accepté (appelants existants). Rend un nouveau
    dictionnaire."""
    del attested
    out = dict(observations)
    for host, entry in (topology or {}).items():
        if entry is None or not entry.host_class:
            continue
        for component in registry.for_host_class(entry.host_class):
            if component.evidence != "attestation":
                continue
            key = (host, component.name)
            chosen = strongest(out.get(key), presence.get(host),
                               declared.get(host))
            if chosen is not None:
                out[key] = chosen
    return out


def executor_observations(ticks, registry: dc.Registry, *, now: float) -> dict:
    """Le venv lancé par l'exécutant de staging, tick le plus récent par hôte."""
    from . import staging_watch
    names = [c.name for c in registry.components if c.evidence == "executor-tick"]
    out = {}
    newest = {}
    for (_key, host), tick in (ticks or {}).items():
        if int(tick.get("id") or 0) > int((newest.get(host) or {}).get("id") or 0):
            newest[host] = tick
    for host, tick in newest.items():
        data = tick.get("data") or {}
        version = data.get("executor_venv")
        live = (str(version.get("running") or version.get("live") or "")
                if isinstance(version, dict) else "")
        fresh = now - float(tick.get("ts") or 0) <= staging_watch.EXECUTOR_TICK_MAX_S
        for name in names:
            out[(host, name)] = Observation(
                _venv_commit(live) if fresh else None,
                "tick exécutant #%s" % tick.get("id"), float(tick.get("ts") or 0),
                reason="" if fresh and live else (
                    "tick périmé" if not fresh else "venv non relevé"))
    return out


def executor_carriers(ticks, registry: dc.Registry, holder_of) -> dict:
    """#10479 : ``{composant: (candidats, détenteur)}`` de l'exécutant élu.

    Les candidats sont ceux que déclarent les ticks (configuration de
    staging de chaque hôte), plus les hôtes qui tiquent ; le détenteur est
    l'hôte du bail vivant du rôle nommé par le tick le plus récent
    (``holder_of(rôle)``), ou None s'il est illisible. Sans tick, rien n'est
    dit : la classe du registre reste la règle."""
    names = [c.name for c in registry.components if c.evidence == "executor-tick"]
    rows = sorted((tick for tick in (ticks or {}).values()
                   if isinstance(tick.get("data"), dict)),
                  key=lambda tick: int(tick.get("id") or 0))
    if not names or not rows:
        return {}
    elected = set()
    for tick in rows:
        data = tick["data"]
        if data.get("host"):
            elected.add(str(data["host"]))
        elected.update(str(host) for host in data.get("candidates") or ()
                       if isinstance(host, str) and host)
    role = str(rows[-1]["data"].get("role") or "")
    try:
        holder = holder_of(role) if role else None
    except Exception:  # noqa: BLE001 - un bail illisible garde chaque candidat requis
        holder = None
    if holder not in elected:
        holder = None
    return {name: (frozenset(elected), holder) for name in names}


def adapter_observations(ticks, registry: dc.Registry, *, sha: str, canon_ref,
                         now: float) -> dict:
    """Le cas « adaptateur » : la preuve du worker, lue par la fonction de
    l'alerte ``vm_adapter_drift`` ; la ligne la nomme, sans seconde alerte."""
    from . import staging_watch
    names = [c.name for c in registry.components if c.evidence == "adapter-tick"]
    newest = {}
    for tick in ticks or ():
        host = (tick.get("data") or {}).get("host")
        if host and int(tick.get("id") or 0) > int((newest.get(host) or {}).get("id") or 0):
            newest[host] = tick
    out = {}
    for host, tick in newest.items():
        status = staging_watch.vm_adapter_status(tick, sha, canon_ref, now=now)
        data = tick.get("data") or {}
        stale = (now - float(tick.get("ts") or 0) > staging_watch.EXECUTOR_TICK_MAX_S
                 or bool(data.get("failure")))
        running = status.get("running") or None
        installed = status.get("installed") or None
        for name in names:
            out[(host, name)] = Observation(
                None if stale else _venv_commit(running),
                "tick worker #%s" % tick.get("id"), float(tick.get("ts") or 0),
                version=_version_text(status.get("version")),
                also=tuple(value for value in (_venv_commit(installed),)
                           if value and value != _venv_commit(running)),
                reason=status.get("detail") if stale else "",
                alert="vm_adapter_drift" if status.get("state") == "reporte"
                else None)
    return out


def runner_observations(rows, registry: dc.Registry, topology, *,
                        now: float, expected=()) -> dict:
    """#11347 : le venv lancé par les exécuteurs d'agent d'un hôte hors de la
    séquence staging (l'hôte du contrôleur), pour les composants
    ``runner-tick``.

    Le relevé le plus récent de chaque instance (``runner``, ``hôte:PID``)
    compte ; toute instance fraîche est gardée, même si une autre sert les
    mêmes agents. Seule une instance périmée qu'un exécuteur frais, démarré
    après son dernier relevé, remplace est écartée (``_without_superseded``).
    Un hôte qui en a plusieurs les garde tous : chaque venv lancé doit contenir la release
    (``also``), le retard d'un seul suffit. Un relevé périmé ou sans venv
    lisible rend la ligne non concluante, jamais à jour. Les hôtes de la
    séquence staging sont prouvés par leur attestation : leurs relevés ne
    créent aucune ligne ici.

    ``expected`` : les hôtes qui portent ces composants (vus par une autre
    preuve, le worker de l'adaptateur). Un hôte attendu sans relevé frais est
    **muet** (``silent_since``) : son exécuteur ne tourne pas le code qui
    publie (antérieur à #11347, arrêté), jamais « à jour »."""
    names = [c.name for c in registry.components if c.evidence == "runner-tick"]
    if not names:
        return {}
    newest, started = {}, {}
    for row in rows or ():
        data = row.get("data") or {}
        host, runner = data.get("host"), data.get("runner")
        if not isinstance(host, str) or not host or host in (topology or {}):
            continue
        key = (host, str(runner or ""))
        if int(row.get("id") or 0) > int((newest.get(key) or {}).get("id") or 0):
            newest[key] = row
        started[key] = min(started.get(key, float("inf")),
                           float(row.get("ts") or 0))
    by_host = {}
    for (host, _runner), row in sorted(newest.items()):
        by_host.setdefault(host, []).append(row)
    for host, ticks in by_host.items():
        by_host[host] = _without_superseded(ticks, started, host, now=now)
    out = {}
    for host, ticks in by_host.items():
        latest = max(ticks, key=lambda tick: int(tick.get("id") or 0))
        commits = [_venv_commit((tick.get("data") or {}).get("running"))
                   for tick in ticks]
        identity, also, reason, silent = None, (), "", None
        if any(now - float(tick.get("ts") or 0) > RUNNER_VENV_FRESH_S
               for tick in ticks):
            reason = "relevé d'exécuteur périmé"
            silent = min(float(tick.get("ts") or 0) for tick in ticks)
        elif any(commit is None for commit in commits):
            reason = "venv lancé non relevé"
        else:
            identity = _venv_commit((latest.get("data") or {}).get("running"))
            also = tuple(sorted(set(commits) - {identity}))
        for name in names:
            out[(host, name)] = Observation(
                identity, "relevé exécuteur #%s (%s)" % (
                    latest.get("id"), (latest.get("data") or {}).get("runner") or "?"),
                float(latest.get("ts") or 0), also=also, reason=reason,
                silent_since=silent)
    for host in sorted(set(expected or ()) - set(by_host)):
        if host in (topology or {}):
            continue
        for name in names:
            out[(host, name)] = Observation(
                None, "relevés d'exécuteur (aucun)", None,
                reason="aucun relevé de l'exécuteur en %d j" % RUNNER_VENV_DAYS,
                silent_since=now - RUNNER_VENV_DAYS * 86400)
    return out


def _runner_slot(data: dict) -> tuple:
    """#11347 : les agents qu'un exécuteur sert (``*`` : tous), stables d'un
    démarrage à l'autre quand ``runner`` (``hôte:PID``) change ; un relevé
    sans liste d'agents n'est remplacé que par un exécuteur ``*``."""
    agents = data.get("agents")
    if isinstance(agents, list):
        return tuple(sorted(str(name) for name in agents)) or ("*",)
    return ("runner", str(data.get("runner") or ""))


def _without_superseded(ticks, started: dict, host: str, *, now: float) -> list:
    """#11347 : écarte l'instance arrêtée (aucun relevé dans la fenêtre de
    fraîcheur, soit au moins deux publications manquées) qu'un exécuteur
    frais, démarré après son dernier relevé, remplace (mêmes agents ou davantage, ``*`` couvre
    tout) : une relance qui change la liste d'agents n'est pas un silence.
    Un exécuteur périmé que rien ne remplace reste attendu, donc muet."""
    def fresh(tick):
        return now - float(tick.get("ts") or 0) <= RUNNER_VENV_FRESH_S

    def covers(slot, other):
        return slot == ("*",) or (other[0] != "runner"
                                  and other != ("*",) and set(other) <= set(slot))

    live = [tick for tick in ticks if fresh(tick)]
    kept = []
    for tick in ticks:
        data = tick.get("data") or {}
        if not fresh(tick) and any(
                covers(_runner_slot(other.get("data") or {}), _runner_slot(data))
                and started.get((host, str((other.get("data") or {})
                                           .get("runner") or "")), 0.0)
                >= float(tick.get("ts") or 0)
                for other in live):
            continue
        kept.append(tick)
    return kept


def runner_hosts(observations: dict, registry: dc.Registry) -> set:
    """#11347 : les hôtes déjà vus qui portent un composant ``runner-tick``
    (la classe du contrôleur, vue par le worker de l'adaptateur)."""
    classes = {cls for c in registry.components if c.evidence == "runner-tick"
               for cls in c.host_classes}
    out = set()
    for host, name in observations:
        try:
            if classes & set(registry.get(name).host_classes):
                out.add(host)
        except KeyError:
            continue
    return out


def local_observations(registry: dc.Registry, host_class: str, *, repo=None,
                       probe_host=None) -> dict:
    """Les sondes de V2 sur cet hôte (helpers lus statiquement)."""
    from . import component_probes
    probe_host = probe_host or component_probes.probe_host
    out = {}
    for reading in probe_host(registry, host_class, repo=repo):
        expires = (reading.expires_at.timestamp()
                   if reading.expires_at is not None else None)
        identity = reading.identity
        if reading.proof == "fingerprint":
            out[reading.component] = Observation(
                identity, "sonde locale", time.time(),
                version=_version_text(identity), fingerprint=reading.fingerprint,
                expires_at=expires, reason=reading.reason)
        else:
            out[reading.component] = Observation(
                identity, "sonde locale", time.time(), expires_at=expires,
                reason=reading.reason)
    return out


def probe_payload(host: str, host_class: str, registry: dc.Registry,
                  readings: dict, *, action_warnings=()) -> dict:
    """#10479 : la sonde locale publiable, sans donnée brute de sortie."""
    return {"host": host, "class": host_class, "registry": registry.digest,
            "action_warnings": list(action_warnings),
            "readings": {name: {"identity": obs.identity,
                                "fingerprint": obs.fingerprint,
                                "expires_at": obs.expires_at,
                                "version": obs.version,
                                "reason": obs.reason[:160]}
                         for name, obs in sorted((readings or {}).items())}}


def publish_probe(events, payload: dict, *, now: float) -> bool:
    """#10479 : publie la sonde locale si elle a changé ou vieilli.

    Un échec d'écriture ne casse pas le passage : la sonde reste locale."""
    obj = "staging-components:%s" % payload["host"]
    try:
        rows = events.recent_type(PROBE_EVENT, 1, 1, object=obj)
        previous = rows[0] if rows else None
        if (previous is not None
                and now - float(previous.get("ts") or 0) < PROBE_REPORT_S
                and (previous.get("data") or {}).get("readings")
                == payload["readings"]
                and (previous.get("data") or {}).get("registry")
                == payload["registry"]
                and (previous.get("data") or {}).get("action_warnings", [])
                == payload.get("action_warnings", [])):
            return False
        events.record(PROBE_EVENT, obj, None, payload)
    except Exception as exc:  # noqa: BLE001 - la publication n'est qu'une lecture partagée
        logging.getLogger(__name__).warning(
            "staging-components: sonde de %s non publiée : %s: %s",
            payload.get("host") or obj, type(exc).__name__, exc)
        return False
    return True


def publish_local(db, cfg, *, now: float | None = None,
                  canons=None, registry=None, probe_host=None) -> bool | None:
    """#11377 : publie la sonde locale d'un hôte hors de la séquence staging.

    Les VM de la séquence la publient par leur passage ``--reconcile`` ;
    l'hôte du contrôleur n'a pas ce passage, et son login limité ne peut
    écrire aucun événement (garde 0567). Son exécuteur d'agent appelle donc
    cette publication seule : aucune réconciliation, aucun lot, aucun hold.
    ``None`` sans geste : hôte de la séquence, classe inconnue ou registre
    absent ; sinon le résultat de ``publish_probe``."""
    from . import canon as canon_mod, component_probes, storage
    host = getattr(cfg, "host", "") or ""
    if not host:
        return None
    if canons is None:
        canons = canon_mod.load_configured(cfg)
    if host in topology_hosts(canons[:1]):
        return None
    if registry is None:
        path = component_probes.registry_path()
        if path is None:
            return None
        registry = dc.load_registry(path)
    host_class = component_probes.host_class_of(
        canons, host, classes=registry.host_classes())
    if host_class is None:
        return None
    readings = local_observations(registry, host_class,
                                  repo=component_probes.repository(),
                                  probe_host=probe_host)
    now = time.time() if now is None else now
    return publish_probe(storage.of(db).events, probe_payload(
        host, host_class, registry, readings,
        action_warnings=component_probes.action_warnings(canons)), now=now)


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else None


def shared_observations(rows, registry: dc.Registry, topology, *,
                        now: float, warnings_by_host=None) -> dict:
    """#10479 : ``{hôte: {composant: Observation}}`` des sondes publiées.

    La plus récente par hôte, si elle a moins de ``PROBE_FRESH_S`` ; seuls
    les composants que **ce** registre donne à la classe de l'hôte sont
    gardés (un hôte resté sur une release antérieure peut en publier
    d'autres). Un hôte hors de la séquence (#11377, l'hôte du contrôleur)
    est lu à la classe qu'il publie, si ce registre la nomme."""
    newest = {}
    for row in rows or ():
        data = row.get("data") if isinstance(row, dict) else None
        if not isinstance(data, dict) or not data.get("host"):
            continue
        host = str(data["host"])
        if int(row.get("id") or 0) > int((newest.get(host) or {}).get("id") or 0):
            newest[host] = row
    out = {}
    for host, row in newest.items():
        ts = float(row.get("ts") or 0)
        entry = (topology or {}).get(host)
        if entry is None:
            published = row["data"].get("class")
            host_class = published if isinstance(published, str) \
                and published in registry.host_classes() else None
        else:
            host_class = entry.host_class
        if now - ts > PROBE_FRESH_S or not host_class:
            continue
        if warnings_by_host is not None:
            warnings = row["data"].get("action_warnings")
            if isinstance(warnings, list):
                keys = ("project", "module", "distribution", "version", "connector", "operation")
                warnings_by_host[host] = [
                    {"code": "project-action-unsupported", **{k: w[k] for k in keys}}
                    for w in warnings if isinstance(w, dict)
                    and w.get("code") == "project-action-unsupported"
                    and all(isinstance(w.get(k), str) or (k == "version" and k in w
                                                         and w[k] is None) for k in keys)]
        carried = {c.name for c in registry.for_host_class(host_class)}
        readings = (row.get("data") or {}).get("readings")
        observations = {}
        for name, item in (readings if isinstance(readings, dict) else {}).items():
            if name not in carried or not isinstance(item, dict):
                continue
            identity = item.get("identity")
            fingerprint = item.get("fingerprint")
            version = item.get("version")
            observations[name] = Observation(
                identity if isinstance(identity, str) and identity else None,
                "sonde publiée #%s" % row.get("id"), ts,
                version=version if isinstance(version, str) else None,
                fingerprint=fingerprint if isinstance(fingerprint, str)
                and fingerprint else None,
                expires_at=_number(item.get("expires_at")),
                reason=str(item.get("reason") or "")[:160])
        if observations:
            out[host] = observations
    return out


def topology_hosts(canons, attested=None, *, settled_off=()) -> dict:
    """Les hôtes de la séquence staging déclarée, par nom (fiches Host).

    ``attested`` (#10438) : les attestations déjà lues, la plus récente
    faisant foi. Un hôte nommé dans ses ``hotes`` est en ligne ; absent (donc
    dans ``reportes``), il est hors ligne. Sans attestation fournie ou sans
    aucune attestation, ``online`` reste ``None`` : jamais « en ligne » par
    défaut. ``settled_off`` (#10488) : les VM d'agents `burst` dont l'arrêt
    est soldé (`host staging-off`) ; elles restent lisibles mais ne sont
    jamais requises (§14).
    """
    from . import canon as canon_mod
    topology = canon_mod.staging_topology(canons)
    rows = list(attested) if attested is not None else None
    online_hosts = None
    if rows:
        latest = max(rows, key=lambda row: int(row.get("id") or 0))
        online_hosts = set((latest.get("data") or {}).get("hotes") or {})
    settled = frozenset(settled_off or ())
    out = {}
    for name in topology.hosts:
        kind = None
        for canon in canons or ():
            host = canon.host(name)
            if host is not None and host.staging is not None:
                kind = host.staging.kind
                break
        online = name in online_hosts if online_hosts is not None else None
        out[name] = HostEntry(name, kind, CLASS_BY_KIND.get(kind), online,
                              settled_off=name in settled)
    return out


def settled_off_hosts(db, canons, topology) -> frozenset[str]:
    """#10488 : les VM d'agents `burst` dont l'arrêt est soldé.

    La preuve est celle de #9984 (`host_release.staging_off_reason`, préfixe
    exact `burst idle-drained`), lue par l'adaptateur VM. Toute lecture
    illisible rend l'ensemble vide : le doute garde l'hôte requis.
    """
    from . import staging_executor
    try:
        return frozenset(staging_executor.staging_off_hosts(
            db, canons, topology))
    except Exception:  # noqa: BLE001 - le doute ne reporte jamais un hôte
        return frozenset()


def report_hosts(db, canons, attested) -> list[HostEntry]:
    """Les hôtes du rapport en vigueur (#10438, #10488).

    L'attestation déjà lue dit si le poste est en ligne ; l'arrêt soldé d'une
    VM burst la rend reportable (§14). Aucune lecture d'hôte en dur.
    """
    from . import canon as canon_mod
    settled = settled_off_hosts(
        db, canons, canon_mod.staging_topology(canons[:1]))
    return list(topology_hosts(canons[:1], attested=attested,
                               settled_off=settled).values())


ATTESTATION_HISTORY = 200
ADAPTER_TICKS = 50


def report_from_db(db, cfg, *, now: float | None = None, registry=None,
                   canons=None, local: bool = True,
                   publish: bool = False) -> Report:
    """Le rapport lu du journal partagé et, pour cet hôte, des sondes V2.

    ``publish`` (#10479, passage périodique) publie la sonde locale de cet
    hôte pour les rapports des autres."""
    from . import (canon as canon_mod, component_probes, release_cutoff,
                   role_run, staging_deferred, staging_executor, staging_watch,
                   storage, vm_adapter)
    now = time.time() if now is None else now
    if registry is None:
        path = component_probes.registry_path()
        if path is None:
            raise dc.RegistryError("registre deploy/components.json absent")
        registry = dc.load_registry(path)
    if canons is None:
        canons = canon_mod.load_configured(cfg)
    events = storage.of(db).events
    topology = topology_hosts(canons[:1])
    history = GitHistory(staging_watch.ancestry_repos(cfg))
    latest = {}

    def live_presence():
        # #10469 : la présence d'``ameesh hosts`` ; illisible, elle se tait
        from . import host_roster
        try:
            return presence_observations(host_roster.remote_views(cfg, db))
        except Exception:  # noqa: BLE001 - une présence illisible ne prouve rien
            return {}

    def declared_catchups():
        # #10469 : les rattrapages déclarés du projet par défaut, s'il existe
        try:
            project = release_cutoff.default_project(cfg)
        except Exception:  # noqa: BLE001 - sans projet, aucune déclaration lue
            return {}
        return catchup_observations(
            staging_deferred.declarations(db, project))

    def read_release():
        attested = events.recent_type(release_cutoff.STAGING_EVENT, 60,
                                      ATTESTATION_HISTORY)
        latest["attested"] = attested
        return releases_from(attested)

    def hosts():
        # #10438/#10488 : hôtes de la séquence lue, arrêt soldé compris.
        return report_hosts(db, canons, latest.get("attested"))

    def read_observations():
        attested = events.recent_type(release_cutoff.STAGING_EVENT, 60,
                                      ATTESTATION_HISTORY)
        release, _older = releases_from(attested)
        out = attestation_observations(attested, registry, topology)
        out = off_attestation(out, attested, registry, topology,
                              presence=live_presence(),
                              declared=declared_catchups())
        out.update(executor_observations(staging_watch.executor_ticks(db),
                                         registry, now=now))
        ticks = events.recent_type(vm_adapter.WORKER_TICK_EVENT, 60,
                                   ADAPTER_TICKS, object="vm-adapter:worker")
        out.update(adapter_observations(
            ticks, registry, sha=release.sha if release else "",
            canon_ref=staging_executor.canon_commit(cfg), now=now))
        out.update(runner_observations(
            events.recent_type(RUNNER_VENV_EVENT, RUNNER_VENV_DAYS,
                               RUNNER_VENV_READ),
            registry, topology, now=now,
            expected=runner_hosts(out, registry)))
        versions = {}
        for key, observation in out.items():
            if observation.version:
                versions[key] = observation.version
            elif observation.identity and _HEX.fullmatch(observation.identity):
                full = history.resolve(observation.identity)
                tag = staging_watch.release_tag_of(history.repos, full) \
                    if full else None
                if tag:
                    versions[key] = _version_text(tag)
        return out, versions

    here = None
    warnings_by_host = {}
    host = getattr(cfg, "host", "") or ""
    if local and host:
        host_class = component_probes.host_class_of(
            canons, host, classes=registry.host_classes())
        if host_class is not None:
            here = (host, local_observations(
                registry, host_class, repo=component_probes.repository()))
            warnings = component_probes.action_warnings(canons)
            if publish:
                publish_probe(events, probe_payload(host, host_class, registry,
                                                    here[1], action_warnings=warnings), now=now)
    shared = shared_observations(
        events.recent_type(PROBE_EVENT, 1, PROBES_READ), registry, topology,
        now=now, warnings_by_host=warnings_by_host)
    if here is not None:
        warnings_by_host[host] = warnings

    def holder_of(role):
        report = role_run.live(db, role)
        return report.get("host") if report.get("held") \
            and not report.get("code") else None

    carriers = executor_carriers(staging_watch.executor_ticks(db), registry,
                                 holder_of)
    report = collect(registry, read_release, read_observations, history,
                     hosts=hosts, now=now, local=here, shared=shared,
                     carriers=carriers)
    ticks = events.recent_type(vm_adapter.WORKER_TICK_EVENT, 60,
                               ADAPTER_TICKS, object="vm-adapter:worker")
    proof = {}
    newest = {}
    for tick in ticks:
        host = (tick.get("data") or {}).get("host")
        if host and int(tick.get("id") or 0) > int((newest.get(host) or {}).get("id") or 0):
            newest[host] = tick
    for host, tick in newest.items():
        if 0 <= now - float(tick.get("ts") or 0) <= staging_watch.EXECUTOR_TICK_MAX_S:
            value = (tick.get("data") or {}).get("automatic_catchup")
            if isinstance(value, dict):
                proof[host] = value
    return replace(report, automatic_catchup=proof, action_warnings=tuple(
        dict(w, host=name) for name, items in sorted(warnings_by_host.items()) for w in items))


def _age(seconds) -> str:
    if seconds is None:
        return ""
    hours = int(seconds // 3600)
    return " (%d j %d h)" % divmod(hours, 24) if hours >= 24 \
        else " (%d h %02d)" % (hours, int(seconds % 3600 // 60))


def format_report(report: Report) -> list[str]:
    """Les lignes du rapport, une par paire ; les reportables marqués."""
    release = report.release
    lines = ["release active : %s" % (
        "inconnue" if release is None else "%s%s, activée %s" % (
            release.sha[:12], " (v%s)" % release.version if release.version else "",
            time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(release.activated_at))))]
    if not report.stable:
        lines.append("non-concluant : " + report.reason)
    for pair in report.pairs:
        line = "%s × %s = %s%s" % (pair.host, pair.component, pair.state,
                                   _age(pair.age_s))
        if pair.detail:
            line += " — " + pair.detail
        if pair.standby:
            line += " [candidat hors bail, non compté]"
        elif not pair.required:
            line += " [reportable §14, non compté]"
        if pair.placement == "poste":
            line += (" [poste en ligne]" if pair.online
                     else " [poste éteint ou non attesté]")
        if pair.alert:
            line += " [alerte %s]" % pair.alert
        if pair.source == PRESENCE:
            line += " [source : %s]" % PRESENCE
        lines.append(line)
    counts = report.counts()
    lines.append("hôtes requis : " + ", ".join(
        "%s %d" % (state, counts[state]) for state in dc.STATES))
    for warning in report.action_warnings:
        lines.append("{host} {code} {project} {module} ({distribution} {version}) "
                     "{connector}/{operation}".format(**warning))
    return lines


def main(argv=None) -> int:
    import argparse
    import json
    import sys
    parser = argparse.ArgumentParser(
        prog="ameesh staging-components",
        description="#10437: host × component report against the release "
                    "active on staging (observation only, no gate).")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-local", action="store_true",
                        help="do not probe this host (shared evidence only)")
    parser.add_argument("--reconcile", action="store_true",
                        help="#10438: open/update/close the deployment lots "
                             "allowed by the compiled `deployed` policy")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --reconcile: show the plans, write nothing")
    args = parser.parse_args(argv)
    if args.dry_run and not args.reconcile:
        parser.error("--dry-run requires --reconcile")
    from . import config, db as db_mod
    cfg = config.load()
    conn = db_mod.connect(cfg)
    outcome = None
    holds_outcome = None
    try:
        report = report_from_db(conn, cfg, local=not args.no_local,
                                publish=args.reconcile and not args.dry_run)
        if args.reconcile:
            from . import component_drift
            try:
                outcome = component_drift.reconcile_from_db(
                    conn, cfg, report, dry_run=args.dry_run)
            except component_drift.DriftError as exc:
                print("staging-components: %s" % exc, file=sys.stderr)
                return 2
            # #10439 : les holds par composant hors staging se posent et se
            # lèvent au même passage, après les lots de pose de V4 (l'issue 4
            # les cite).
            from . import undeployed_holds
            try:
                holds_outcome = undeployed_holds.reconcile_from_db(
                    conn, cfg, report, dry_run=args.dry_run)
            except undeployed_holds.HoldError as exc:
                print("staging-components: %s" % exc, file=sys.stderr)
                return 2
    except dc.RegistryError as exc:
        print("staging-components: %s" % exc, file=sys.stderr)
        return 2
    finally:
        conn.close()
    if args.json:
        payload = report.to_dict()
        if outcome is not None:
            payload["reconcile"] = outcome
        if holds_outcome is not None:
            payload["holds"] = holds_outcome
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        for line in format_report(report):
            print(line)
        if outcome is not None:
            if outcome.get("bounds") is None:
                print("réconciliation : " + outcome["reason"])
            else:
                actions = outcome.get("actions") or []
                for action in actions:
                    print("réconciliation : %s #%s %s × %s — %s" % (
                        action.get("action"), action.get("lot") or "?",
                        action.get("host"), action.get("component"),
                        action.get("reason") or ""))
                print("réconciliation : %d geste(s)%s" % (
                    len(actions),
                    " (simulation, rien écrit)" if args.dry_run else ""))
        if holds_outcome is not None:
            if holds_outcome.get("bounds") is None:
                print("holds : " + holds_outcome["reason"])
            else:
                for action in holds_outcome.get("actions") or []:
                    print("hold : %s #%s %s × %s — %s" % (
                        action.get("action"), action.get("lot") or "?",
                        action.get("component"), action.get("placement") or "?",
                        action.get("reason") or ""))
                print("holds : %d geste(s)%s" % (
                    len(holds_outcome.get("actions") or []),
                    " (simulation, rien écrit)" if args.dry_run else ""))
    return 0

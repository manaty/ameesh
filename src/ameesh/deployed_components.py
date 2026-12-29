# SPDX-License-Identifier: AGPL-3.0-only
"""Registre déclaratif des composants déployés (#10435, étude #10426 V1).

Une release installe plusieurs composants par des chemins différents : le
runtime par le staging, le venv de l'adaptateur et les helpers root par un
geste root, le poste à son retour. Ce module porte le **schéma** et le
**lecteur** d'un registre versionné, déclaratif et propre à chaque projet
(comme le registre des contrats, #6186) ; il ne contient aucun nom d'hôte ni
de client (§7) et ne lit aucun chemin par défaut : l'appelant donne le fichier
du projet.

Schéma ``ameesh-deployed-components/1`` (JSON) ::

    {"schema": "ameesh-deployed-components/1",
     "components": [
       {"name": "runtime",
        "host_classes": ["agents"],
        "placement": "staging",
        "executor": "staging",
        "proof": "venv-path",
        "probe": ["readlink", "/chemin/venv-courant"],
        "requires": [{"component": "autre", "min_version": "2.24.1"},
                     {"component": "runtime", "range": ">=2.22.0 <3.0.0"}]}]}

``source`` (optionnel) est le chemin du fichier dans l'arbre du dépôt, pour
un composant prouvé par empreinte (V2, #10436).

* ``name`` : identité unique du composant ;
* ``host_classes`` : classes d'hôtes qui le portent, jamais des noms d'hôte ;
* ``placement`` : ``staging``, ``root`` (geste root) ou ``poste`` ;
* ``executor`` : l'exécutant responsable de ce chemin (rôle ou système) ;
* ``proof`` : la forme de l'identité rendue par la sonde : ``venv-path``
  (``readlink`` : chemin ou nom ``venv-<sha>[-<build>]``), ``version``
  (dernier jeton ``X.Y[.Z]``) ou ``fingerprint`` (``sha256sum`` : premier
  jeton, 64 hexadécimaux ; le chemin qui suit est ignoré) ou ``process``
  (#11347 : la ligne de commande du processus **lancé**, MainPID d'une unité ;
  le premier argument dont un segment est ``venv-<sha>[-<build>]`` donne le
  commit, un lancement par le lien ``venv`` ne prouve rien). Un helper root se
  prouve par l'empreinte SHA-256 du fichier posé, jamais par un commit : la
  correspondance empreinte → tag de release est faite par l'appelant
  (lecture statique, V2), qui fournit l'empreinte attendue de la release
  active ; sans elle, l'état reste ``non-concluant``. Une sortie que la
  preuve ne sait pas normaliser est ``non-concluant``, jamais ``a-jour`` ni
  ``en-retard`` ;
* ``probe`` : argv **fixes**, exécutés sans shell ; une chaîne unique est
  refusée (elle supposerait un interpréteur de commandes). Un composant sans
  sonde reste lisible mais n'est jamais « à jour » : son état est
  ``non-concluant``. Pour une preuve ``fingerprint``, le dernier argument
  nomme le fichier posé : V2 le lit statiquement, sans exécuter la sonde ;
* ``source`` (optionnel, V2) : chemin du fichier **dans l'arbre du dépôt**,
  relatif et sans ``..``. C'est la source dont l'empreinte est comparée aux
  tags de release pour nommer la version d'un helper root ; absent, la
  correspondance est impossible et l'état reste ``non-concluant`` ;
* ``evidence`` (optionnel, V3) : la preuve partagée du mesh qui observe ce
  composant hôte par hôte (``attestation``, ``executor-tick``,
  ``adapter-tick`` ou ``runner-tick``) ; absente, seul le doctor de l'hôte
  le sonde ;
* ``requires`` : dépendances déclarées, soit la version minimale d'un autre
  composant (``min_version``), soit une plage de versions acceptées
  (``range``), au moins l'une des deux. Une dépendance vers un composant
  inconnu, vers soi-même ou un cycle est refusée.

Une plage est une suite de comparateurs séparés par des espaces ou des
virgules, sans espace entre l'opérateur et sa version : ``>=2.22.0 <3.0.0``.
Une plage vide (``>=3.0.0 <2.0.0``, ``>2.22.0 <=2.22.0``) est invalide.

Les cinq états d'une paire hôte × composant sont ceux de l'étude (axe 5) :
``a-jour``, ``en-retard``, ``incompatible``, ``echeance-proche``,
``non-concluant``. Une sonde absente ou sans réponse, une sortie illisible
(deux chaînes illisibles identiques comprises) et une dépendance non prouvée
donnent ``non-concluant``, jamais ``a-jour``.

Mesure de départ (V1). ``journal_lag_episodes`` lit un journal d'événements
au même format que le journal du mesh (``ameesh_events`` / les attestations
de staging) : des dicts ``{"type", "ts", "data"}``, ``ts`` en secondes epoch.
Une **activation** est un ``staging.attested`` (``data.sha``) et une
**observation** un ``vmadapter.worker`` (``data.running_venv``). Pour chaque
release activée au staging, l'âge est celui qui sépare l'activation de la
première observation qui satisfait son commit avant l'activation suivante ;
``supplante`` dit qu'aucune pose n'a eu lieu avant la release suivante, et
``ouvert`` que la fenêtre se termine sans pose. Cette mesure ne retient rien
(§3, §14) et n'ouvre aucune porte : c'est le chiffre « avant » de V3.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import statistics

SCHEMA = "ameesh-deployed-components/1"
PLACEMENTS = ("staging", "root", "poste")
PROOFS = ("venv-path", "version", "fingerprint", "process")
#: V3 (#10437) : la preuve partagée du mesh qui observe un composant sur chaque
#: hôte, sans passer par l'hôte lui-même : l'attestation de staging (commit
#: actif par hôte), le tick de l'exécutant de staging, le tick du worker de
#: l'adaptateur VM. Absente, seule la sonde locale de l'hôte (doctor) le voit.
#: #11347 : ``runner-tick``, le venv lancé que publie l'exécuteur d'agent
#: d'un hôte hors de la séquence staging (l'hôte du contrôleur).
EVIDENCES = ("attestation", "executor-tick", "adapter-tick", "runner-tick")

#: États d'une paire hôte × composant (étude, axe 5).
UP_TO_DATE = "a-jour"
BEHIND = "en-retard"
INCOMPATIBLE = "incompatible"
DUE_SOON = "echeance-proche"
INCONCLUSIVE = "non-concluant"
STATES = (UP_TO_DATE, BEHIND, INCOMPATIBLE, DUE_SOON, INCONCLUSIVE)
#: Une échéance à moins d'un jour est dite proche : elle est visible avant le
#: refus ; le seuil est un défaut, l'appelant peut le resserrer.
DUE_SOON_S = 24 * 3600

#: États d'un épisode de décalage mesuré sur journal (V1).
POSED = "pose"
SUPERSEDED = "supplante"
OPEN = "ouvert"
CURRENT = "a-jour"

#: Types d'événements du journal lus par défaut : les attestations de staging
#: nomment le commit actif, les ticks du worker nomment le venv qui tourne.
ACTIVATION_EVENT = "staging.attested"
OBSERVATION_EVENT = "vmadapter.worker"

_SLUG = re.compile(r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*")
_HEX = re.compile(r"[0-9a-f]{7,40}")
_VENV_SEGMENT = re.compile(r"venv-([0-9a-f]{7,40})(?:-[^/]*)?")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?")
_RANGE_TOKEN = re.compile(r"(>=|<=|==|>|<)?([0-9]+\.[0-9]+(?:\.[0-9]+)?)")


class RegistryError(ValueError):
    """Registre invalide ou mesure inexploitable."""


def _version(value) -> tuple[int, int, int]:
    """Une version ``X.Y[.Z]`` (une version de release, jamais un tag)."""
    if not isinstance(value, str) or value != value.strip() \
            or not _VERSION.fullmatch(value):
        raise RegistryError("invalid version: %r" % (value,))
    parts = [int(part) for part in value.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


@dataclass(frozen=True)
class VersionRange:
    """Une plage de versions acceptées, bornes inclusives ou non."""
    text: str
    comparators: tuple[tuple[str, tuple[int, int, int]], ...]

    def contains(self, version: str) -> bool:
        key = _version(version)
        for operator, bound in self.comparators:
            if operator == ">=" and not key >= bound:
                return False
            if operator == ">" and not key > bound:
                return False
            if operator == "<=" and not key <= bound:
                return False
            if operator == "<" and not key < bound:
                return False
            if operator == "==" and key != bound:
                return False
        return True


def parse_range(text) -> VersionRange:
    """Lit une plage de versions, ou refuse une plage vide ou mal formée."""
    if (not isinstance(text, str) or not text or text != text.strip()
            or not text.strip()):
        raise RegistryError("invalid version range: %r" % (text,))
    comparators = []
    for token in re.split(r"[\s,]+", text):
        match = _RANGE_TOKEN.fullmatch(token)
        if not match:
            raise RegistryError("invalid version range: %r" % (text,))
        operator = match.group(1) or "=="
        comparators.append((operator, _version(match.group(2))))
    if not comparators:
        raise RegistryError("invalid version range: %r" % (text,))
    lows = [(bound, operator in (">=", "=="))
            for operator, bound in comparators if operator in (">=", ">", "==")]
    ups = [(bound, operator in ("<=", "=="))
           for operator, bound in comparators if operator in ("<=", "<", "==")]
    if lows:
        low = max(bound for bound, _ in lows)
        low_inclusive = all(inclusive for bound, inclusive in lows
                            if bound == low)
    if ups:
        up = min(bound for bound, _ in ups)
        up_inclusive = all(inclusive for bound, inclusive in ups if bound == up)
    if lows and ups:
        if low > up or (low == up and not (low_inclusive and up_inclusive)):
            raise RegistryError("empty version range: %r" % (text,))
    return VersionRange(text, tuple(comparators))


def version_key(version: str) -> tuple[int, int, int]:
    """Clé publique de comparaison d'une version de composant."""
    return _version(version)


def normalize_identity(proof: str, output) -> str | None:
    """Normalise la sortie d'une sonde en identité de preuve, sinon None.

    Le contrat est celui de ``proof`` : ``venv-path`` lit le dernier jeton,
    en prend le nom de base, retire ``venv-`` puis un éventuel suffixe de
    build ``-<interpreter7>`` (#9685) ; un commit nu (l'identité attendue)
    est accepté tel quel ; ``version`` lit le dernier jeton ;
    ``fingerprint`` lit le premier jeton d'une sortie ``sha256sum`` et ignore
    le chemin qui le suit ; ``process`` lit les arguments d'un processus
    (un par jeton) et rend le commit du premier segment ``venv-<sha>``, ou un
    commit nu. Une valeur vide, un chemin sans nom de venv, un
    digest de mauvaise longueur ou un jeton illisible rendent ``None``.
    """
    if not isinstance(output, str) or not output.strip():
        return None
    tokens = output.split()
    if not tokens:
        return None
    if proof == "venv-path":
        name = tokens[-1].rstrip("/").rsplit("/", 1)[-1]
        if name.startswith("venv-"):
            name = name[len("venv-"):].split("-", 1)[0]
        return name if _HEX.fullmatch(name) else None
    if proof == "version":
        token = tokens[-1]
        return token if _VERSION.fullmatch(token) else None
    if proof == "fingerprint":
        token = tokens[0].lower()
        return token if _FINGERPRINT.fullmatch(token) else None
    if proof == "process":
        if len(tokens) == 1 and _HEX.fullmatch(tokens[0]):
            return tokens[0]
        for token in tokens:
            for segment in token.split("/"):
                match = _VENV_SEGMENT.fullmatch(segment)
                if match:
                    return match.group(1)
        return None
    return None


def matches_version(expected, observed, *, proof: str = "venv-path",
                    descends=None) -> bool:
    """La sortie observée satisfait-elle l'identité attendue, pour ``proof`` ?

    ``venv-path`` compare deux commits par préfixe, puis par ascendance si
    l'appelant la prouve (``descends(expected, observed)`` : l'observé
    descend de l'attendu). ``version`` compare deux versions par valeur
    (``2.27`` et ``2.27.0`` sont la même). ``fingerprint`` compare deux
    empreintes à l'identique. Une sortie que la preuve ne sait pas
    normaliser ne satisfait jamais : deux chaînes illisibles identiques ne
    sont pas une preuve.
    """
    left = normalize_identity(proof, expected)
    right = normalize_identity(proof, observed)
    if left is None or right is None:
        return False
    if proof == "version":
        return _version(left) == _version(right)
    if proof == "fingerprint":
        return left == right
    if left == right:
        return True
    if left.startswith(right) or right.startswith(left):
        return True
    return bool(descends is not None and descends(left, right))


@dataclass(frozen=True)
class Requirement:
    """Une dépendance : version minimale et/ou plage acceptée."""
    component: str
    min_version: str | None = None
    range: VersionRange | None = None

    def accepts(self, version: str) -> bool:
        if self.min_version is not None \
                and _version(version) < _version(self.min_version):
            return False
        return self.range is None or self.range.contains(version)


@dataclass(frozen=True)
class Component:
    name: str
    host_classes: tuple[str, ...]
    placement: str
    executor: str
    proof: str
    probe: tuple[str, ...]
    requires: tuple[Requirement, ...]
    #: V2 : chemin du fichier dans l'arbre du dépôt, pour une preuve par
    #: empreinte (helper root). None quand la correspondance n'est pas déclarée.
    source: str | None = None
    #: V3 : la preuve partagée qui l'observe hôte par hôte (``EVIDENCES``).
    evidence: str | None = None

    def requirement_on(self, name: str) -> Requirement | None:
        return next((r for r in self.requires if r.component == name), None)


@dataclass(frozen=True)
class Registry:
    components: tuple[Component, ...]
    digest: str

    def get(self, name: str) -> Component:
        for component in self.components:
            if component.name == name:
                return component
        raise KeyError(name)

    def names(self) -> tuple[str, ...]:
        return tuple(component.name for component in self.components)

    def host_classes(self) -> frozenset[str]:
        """#11377 : les classes d'hôtes que nomme au moins un composant."""
        return frozenset(value for component in self.components
                         for value in component.host_classes)

    def for_host_class(self, host_class: str) -> tuple[Component, ...]:
        return tuple(component for component in self.components
                     if host_class in component.host_classes)

    def missing_probes(self) -> tuple[str, ...]:
        return tuple(component.name for component in self.components
                     if not component.probe)


def _strings(value, *, what: str, empty: bool = False) -> tuple[str, ...]:
    if (not isinstance(value, list) or (not value and not empty)
            or any(not isinstance(item, str) or not item
                   or item != item.strip() for item in value)
            or len(set(value)) != len(value)):
        raise RegistryError("%s: unique nonempty strings required" % what)
    return tuple(value)


def _probe(value, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, list) or not value:
        raise RegistryError("component %s: probe must be a fixed argv list" % name)
    for item in value:
        if (not isinstance(item, str) or not item or item != item.strip()
                or "\x00" in item or "\n" in item or "\r" in item):
            raise RegistryError("component %s: invalid probe argument" % name)
    return tuple(value)


def _source(value, name: str) -> str | None:
    """Chemin relatif, sans remontée ni syntaxe de révision Git (V2)."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value or value != value.strip()
            or value.startswith("/") or "\\" in value or ":" in value
            or any(part in ("", ".", "..") for part in value.split("/"))
            or any(char in value for char in "\x00\n\r")):
        raise RegistryError("component %s: source must be a relative path" % name)
    return value


def _requirement(item, owner: str, names: tuple[str, ...]) -> Requirement:
    if (not isinstance(item, dict)
            or "component" not in item
            or not set(item) <= {"component", "min_version", "range"}):
        raise RegistryError("component %s: invalid requirement" % owner)
    component = item["component"]
    if not isinstance(component, str) or not _SLUG.fullmatch(component):
        raise RegistryError("component %s: invalid requirement target" % owner)
    if component == owner:
        raise RegistryError("component %s: dependency on itself" % owner)
    if component not in names:
        raise RegistryError("component %s: unknown component %s"
                            % (owner, component))
    minimum = item.get("min_version")
    span = item.get("range")
    if minimum is None and span is None:
        raise RegistryError("component %s: requirement needs min_version or range"
                            % owner)
    if minimum is not None:
        _version(minimum)
    parsed = parse_range(span) if span is not None else None
    return Requirement(component, minimum, parsed)


def _check_cycles(components: tuple[Component, ...]) -> None:
    graph = {component.name: [req.component for req in component.requires]
             for component in components}
    state: dict[str, int] = {}
    path: list[str] = []

    def visit(name: str) -> None:
        if state.get(name) == 1:
            cycle = path[path.index(name):] + [name]
            raise RegistryError("dependency cycle: " + " -> ".join(cycle))
        if state.get(name) == 2:
            return
        state[name] = 1
        path.append(name)
        for target in graph[name]:
            visit(target)
        path.pop()
        state[name] = 2

    for name in graph:
        visit(name)


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise RegistryError("duplicate registry key: " + key)
        out[key] = value
    return out


def compile_registry(text: str) -> Registry:
    """Valide un registre et rend ses composants triés, avec empreinte."""
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs)
    except (ValueError, TypeError) as exc:
        raise RegistryError(str(exc)) from exc
    if (not isinstance(data, dict) or set(data) != {"schema", "components"}
            or data.get("schema") != SCHEMA
            or not isinstance(data.get("components"), list)
            or not data["components"]):
        raise RegistryError("expected " + SCHEMA + " and nonempty components")

    names: list[str] = []
    staged: list[dict] = []
    for item in data["components"]:
        if not isinstance(item, dict):
            raise RegistryError("component must be an object")
        if not set(item) <= {"name", "host_classes", "placement", "executor",
                             "proof", "probe", "requires", "source",
                             "evidence"}:
            raise RegistryError("component: invalid keys")
        if not {"name", "host_classes", "placement", "executor",
                "proof"} <= set(item):
            raise RegistryError("component: name, host_classes, placement, "
                                "executor and proof are required")
        name = item["name"]
        if not isinstance(name, str) or not _SLUG.fullmatch(name):
            raise RegistryError("invalid component name: %r" % (name,))
        if name in names:
            raise RegistryError("duplicate component: " + name)
        names.append(name)
        staged.append(item)

    components = []
    for item in staged:
        name = item["name"]
        host_classes = _strings(item["host_classes"],
                                what="component %s host_classes" % name)
        if any(not _SLUG.fullmatch(value) for value in host_classes):
            raise RegistryError("component %s: invalid host class" % name)
        placement = item["placement"]
        if placement not in PLACEMENTS:
            raise RegistryError("component %s: invalid placement %r"
                                % (name, placement))
        executor = item["executor"]
        if not isinstance(executor, str) or not _SLUG.fullmatch(executor):
            raise RegistryError("component %s: invalid executor" % name)
        proof = item["proof"]
        if proof not in PROOFS:
            raise RegistryError("component %s: invalid proof %r"
                                % (name, proof))
        requires = item.get("requires")
        if requires is not None and not isinstance(requires, list):
            raise RegistryError("component %s: requires must be a list" % name)
        parsed = []
        for entry in (requires or ()):
            requirement = _requirement(entry, name, tuple(names))
            if any(old.component == requirement.component for old in parsed):
                raise RegistryError("component %s: duplicate dependency %s"
                                    % (name, requirement.component))
            parsed.append(requirement)
        evidence = item.get("evidence")
        if evidence is not None and evidence not in EVIDENCES:
            raise RegistryError("component %s: invalid evidence %r"
                                % (name, evidence))
        components.append(Component(name, host_classes, placement, executor,
                                    proof,
                                    _probe(item.get("probe"), name),
                                    tuple(parsed),
                                    _source(item.get("source"), name),
                                    evidence))
    _check_cycles(tuple(components))
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    return Registry(tuple(sorted(components, key=lambda c: c.name)),
                    hashlib.sha256(canonical.encode()).hexdigest())


def load_registry(path) -> Registry:
    """Lit le registre déclaré par un projet, au chemin que l'appelant donne."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RegistryError("registry unreadable: %s" % exc) from exc
    return compile_registry(text)


def component_state(component: Component, *, observed=None, expected=None,
                    versions=None, expires_in_s=None,
                    due_soon_s: float = DUE_SOON_S, descends=None) -> str:
    """État d'un composant observé, selon les cinq états de l'étude.

    ``observed`` est la sortie de la sonde, ``expected`` l'identité attendue
    par la release active, ``versions`` les versions connues des composants
    dont dépend celui-ci. Une sonde absente ou vide, une version illisible ou
    une dépendance non prouvée ne valent jamais ``a-jour``.
    """
    if (not component.probe or not isinstance(observed, str)
            or not observed.strip() or component.proof not in PROOFS):
        return INCONCLUSIVE
    known = versions or {}
    for requirement in component.requires:
        version = known.get(requirement.component)
        if not isinstance(version, str):
            return INCONCLUSIVE
        try:
            if not requirement.accepts(version):
                return INCOMPATIBLE
        except RegistryError:
            return INCONCLUSIVE
    if expires_in_s is not None and expires_in_s <= due_soon_s:
        return DUE_SOON
    if expected is None \
            or normalize_identity(component.proof, expected) is None:
        return INCONCLUSIVE
    if matches_version(expected, observed, proof=component.proof,
                       descends=descends):
        return UP_TO_DATE
    if normalize_identity(component.proof, observed) is None:
        return INCONCLUSIVE
    return BEHIND


# ---------------------------------------------------------------------------
# Mesure de départ : âge des décalages sur un journal d'événements
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Lag:
    """Une release activée au staging et la pose (ou non) du composant."""
    release: str
    activated_at: float
    posed_at: float | None
    age_s: float | None
    state: str
    observed: str = ""

    def to_dict(self) -> dict:
        return {"release": self.release, "activated_at": self.activated_at,
                "posed_at": self.posed_at, "age_s": self.age_s,
                "state": self.state, "observed": self.observed}


@dataclass(frozen=True)
class LagSummary:
    activations: int
    current: int
    posed: int
    superseded: int
    open: int
    median_pose_s: float | None
    max_pose_s: float | None
    median_superseded_s: float | None
    open_age_s: float | None

    def to_dict(self) -> dict:
        return {"activations": self.activations, "current": self.current,
                "posed": self.posed, "superseded": self.superseded,
                "open": self.open, "median_pose_s": self.median_pose_s,
                "max_pose_s": self.max_pose_s,
                "median_superseded_s": self.median_superseded_s,
                "open_age_s": self.open_age_s}


def lag_episodes(activations, observations, *, matches=None) -> tuple[Lag, ...]:
    """Âge entre chaque activation et la première pose qui la satisfait.

    ``activations`` et ``observations`` sont des ``(ts, identité)`` triables ;
    ``matches(expected, observed)`` décide si une observation satisfait une
    activation (par défaut : préfixe de commit, ``venv-`` retiré). Une
    activation déjà satisfaite avant elle-même est ``a-jour`` ; sans pose
    avant l'activation suivante elle est ``supplante`` (âge jusqu'à cette
    activation) ; sans activation suivante elle est ``ouvert`` (âge jusqu'à
    la dernière observation postérieure). Une activation dont aucune
    observation ne suit et qui n'est pas satisfaite reste ``ouvert`` sans âge
    (mesure non concluante, jamais zéro).
    """
    match = matches or matches_version
    releases: list[tuple[float, str]] = []
    for moment, identity in sorted(activations, key=lambda row: row[0]):
        if not isinstance(identity, str) or not identity:
            continue
        if releases and releases[-1][1] == identity:
            continue
        releases.append((float(moment), identity))
    seen = sorted((float(moment), str(identity)) for moment, identity in observations
                  if isinstance(identity, str) and identity)

    def before(moment: float):
        previous = None
        for observed_at, identity in seen:
            if observed_at <= moment:
                previous = (observed_at, identity)
            else:
                break
        return previous

    def pose_after(moment: float, release: str, limit: float | None):
        for observed_at, identity in seen:
            if observed_at < moment:
                continue
            if limit is not None and observed_at >= limit:
                return None
            if match(release, identity):
                return (observed_at, identity)
        return None

    lags = []
    for index, (moment, release) in enumerate(releases):
        limit = releases[index + 1][0] if index + 1 < len(releases) else None
        previous = before(moment)
        if previous is not None and match(release, previous[1]):
            lags.append(Lag(release, moment, previous[0], 0.0, CURRENT,
                            previous[1]))
            continue
        pose = pose_after(moment, release, limit)
        if pose is not None:
            lags.append(Lag(release, moment, pose[0], pose[0] - moment, POSED,
                            pose[1]))
        elif limit is not None:
            lags.append(Lag(release, moment, None, limit - moment, SUPERSEDED))
        else:
            last = seen[-1][0] if seen and seen[-1][0] >= moment else None
            lags.append(Lag(release, moment, None,
                            last - moment if last is not None else None, OPEN,
                            seen[-1][1] if last is not None else ""))
    return tuple(lags)


def journal_lag_episodes(rows, *, activation_type: str = ACTIVATION_EVENT,
                         observation_type: str = OBSERVATION_EVENT,
                         descends=None) -> tuple[Lag, ...]:
    """Les épisodes de décalage lus dans un journal d'événements.

    Les lignes sont celles du journal du mesh (``{"type", "ts", "data"}``,
    ``ts`` en secondes epoch). Les attestations de staging donnent le commit
    actif ; les ticks du worker donnent le venv qui tourne réellement. Un
    tick sans venv lisible, ou en échec, ne prouve aucune pose.
    """
    activations = []
    observations = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        moment = row.get("ts")
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        if not isinstance(moment, (int, float)):
            continue
        if kind == activation_type:
            sha = data.get("sha")
            if isinstance(sha, str) and sha:
                activations.append((float(moment), sha))
        elif kind == observation_type:
            if data.get("failure"):
                continue
            venv = data.get("running_venv")
            if isinstance(venv, str) and venv:
                observations.append((float(moment), venv))
    return lag_episodes(activations, observations,
                        matches=lambda expected, observed: matches_version(
                            expected, observed, descends=descends))


def summarize_lags(lags) -> LagSummary:
    """Les nombres de la mesure : poses, dépassements, âges médians."""
    rows = tuple(lags)
    posed = sorted(lag.age_s for lag in rows
                   if lag.state == POSED and lag.age_s is not None)
    superseded = sorted(lag.age_s for lag in rows
                        if lag.state == SUPERSEDED and lag.age_s is not None)
    open_rows = [lag for lag in rows if lag.state == OPEN]
    open_ages = [lag.age_s for lag in open_rows if lag.age_s is not None]

    def median(values):
        return statistics.median(values) if values else None

    return LagSummary(
        activations=len(rows),
        current=sum(1 for lag in rows if lag.state == CURRENT),
        posed=len(posed),
        superseded=len(superseded),
        open=len(open_rows),
        median_pose_s=median(posed),
        max_pose_s=max(posed) if posed else None,
        median_superseded_s=median(superseded),
        open_age_s=open_ages[-1] if open_ages else None,
    )

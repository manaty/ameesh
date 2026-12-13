# SPDX-License-Identifier: AGPL-3.0-only
"""Chemins d'un diff → composants déployés (#10442, étude versionnement V5a).

Le registre des composants (#10435, ``deployed_components``) dit ce qui est
posé et par quel chemin de pose ; il ne dit pas quels fichiers du dépôt
chaque composant emporte. Ce module porte une **carte** déclarative,
propre à chaque projet comme le registre lui-même, et une fonction pure qui
relie les changements d'un diff aux composants qu'ils touchent. Il ne lit ni
Git ni hôte, ne retient aucun lot et n'ouvre aucune porte : le hold de
déploiement et le cycle de vie restent à #10439, qui consomme ce résultat.

Schéma ``ameesh-deployed-paths/1`` (JSON) ::

    {"schema": "ameesh-deployed-paths/1",
     "rules": [
       {"id": "paquet", "paths": ["src/demo/*"], "components": ["runtime"]},
       {"id": "docs", "paths": ["docs/*"], "components": []}]}

* ``paths`` : motifs ``fnmatch`` sensibles à la casse (``*`` traverse les
  ``/``), relatifs à la racine du dépôt, au moins un ;
* ``components`` : noms du registre des composants ; un nom inconnu du
  registre est refusé. Une liste vide **déclare** que ces chemins ne sont
  posés par aucun composant (documentation, tests).

Règles conservatrices, celles du registre des contrats (#6186) :

* un renommage ou une copie compte pour l'ancien et le nouveau chemin ;
* une suppression touche le composant de son chemin ;
* plusieurs règles qui couvrent un même chemin s'additionnent ;
* un chemin qu'aucune règle ne couvre n'est pas « hors composant » : il est
  rendu tel quel dans ``unknown_paths`` et le résultat est non concluant ;
  le moteur ne devine jamais son composant. Un changement mal formé l'est
  aussi.

Le moteur ne contient aucun nom d'hôte ni de client (§7).
"""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import Path
import re

from .contract_selection import Change, relative_path
from .deployed_components import Registry, RegistryError

SCHEMA = "ameesh-deployed-paths/1"
_RULE_ID = re.compile(r"[A-Za-z0-9_.-]+")
#: Un statut Git, avec le score de similarité d'un renommage (``R100``).
_STATUS = re.compile(r"([AMDRCTU])[0-9]{0,3}")

__all__ = ["SCHEMA", "Change", "PathRule", "PathMap", "Touch", "Impact",
           "RegistryError", "compile_path_map", "load_path_map",
           "components_touched"]


@dataclass(frozen=True)
class PathRule:
    id: str
    paths: tuple[str, ...]
    components: tuple[str, ...]


@dataclass(frozen=True)
class PathMap:
    rules: tuple[PathRule, ...]
    digest: str
    registry_digest: str


@dataclass(frozen=True)
class Touch:
    """Un composant touché, son chemin de pose et les chemins qui le touchent."""
    component: str
    placement: str
    executor: str
    paths: tuple[str, ...]

    def to_dict(self) -> dict:
        return {"component": self.component, "placement": self.placement,
                "executor": self.executor, "paths": list(self.paths)}


@dataclass(frozen=True)
class Impact:
    """Composants touchés par un diff ; non concluant s'il reste un inconnu."""
    touches: tuple[Touch, ...]
    unknown_paths: tuple[str, ...]
    invalid_changes: int
    map_digest: str
    registry_digest: str

    @property
    def conclusive(self) -> bool:
        return not self.unknown_paths and not self.invalid_changes

    def components(self) -> tuple[str, ...]:
        return tuple(touch.component for touch in self.touches)

    def off_staging(self) -> tuple[Touch, ...]:
        """Les composants touchés posés hors staging (geste root, poste)."""
        return tuple(touch for touch in self.touches
                     if touch.placement != "staging")

    def to_dict(self) -> dict:
        return {"schema": "ameesh-deployed-impact/1",
                "conclusive": self.conclusive,
                "components": [touch.to_dict() for touch in self.touches],
                "unknown_paths": list(self.unknown_paths),
                "invalid_changes": self.invalid_changes,
                "map_digest": self.map_digest,
                "registry_digest": self.registry_digest}


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise RegistryError("duplicate path map key: " + key)
        out[key] = value
    return out


def _strings(value, *, what: str, empty: bool) -> tuple[str, ...]:
    if (not isinstance(value, list) or (not value and not empty)
            or any(not isinstance(item, str) or not item
                   or item != item.strip() for item in value)
            or len(set(value)) != len(value)):
        raise RegistryError("%s: unique nonempty strings required" % what)
    return tuple(sorted(value))


def compile_path_map(text: str, registry: Registry) -> PathMap:
    """Valide une carte chemins → composants contre le registre donné."""
    if not isinstance(registry, Registry):
        raise RegistryError("a compiled component registry is required")
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs)
    except (ValueError, TypeError) as exc:
        raise RegistryError(str(exc)) from exc
    if (not isinstance(data, dict) or set(data) != {"schema", "rules"}
            or data.get("schema") != SCHEMA
            or not isinstance(data.get("rules"), list) or not data["rules"]):
        raise RegistryError("expected " + SCHEMA + " and nonempty rules")
    known = set(registry.names())
    rules = []
    ids = set()
    for item in data["rules"]:
        if (not isinstance(item, dict)
                or set(item) != {"id", "paths", "components"}):
            raise RegistryError("rule: id, paths and components required")
        name = item["id"]
        if (not isinstance(name, str) or not _RULE_ID.fullmatch(name)
                or name in ids):
            raise RegistryError("invalid or duplicate rule id: %r" % (name,))
        ids.add(name)
        paths = _strings(item["paths"], what="rule %s paths" % name,
                         empty=False)
        if any(not relative_path(path) for path in paths):
            raise RegistryError("rule %s: invalid path pattern" % name)
        components = _strings(item["components"],
                              what="rule %s components" % name, empty=True)
        unknown = sorted(set(components) - known)
        if unknown:
            raise RegistryError("rule %s: unknown component %s"
                                % (name, ", ".join(unknown)))
        rules.append(PathRule(name, paths, components))
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    return PathMap(tuple(sorted(rules, key=lambda rule: rule.id)),
                   hashlib.sha256(canonical.encode()).hexdigest(),
                   registry.digest)


def load_path_map(path, registry: Registry) -> PathMap:
    """Lit la carte déclarée par un projet, au chemin que l'appelant donne."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RegistryError("path map unreadable: %s" % exc) from exc
    return compile_path_map(text, registry)


def components_touched(registry: Registry, path_map: PathMap,
                       changes) -> Impact:
    """Les composants que touchent ``changes`` (des ``Change`` de statut Git
    A/M/D/R/C/T/U, score de renommage admis : ``R100``).

    La carte doit avoir été compilée contre ce même registre. Un renommage
    ou une copie compte pour ses deux chemins, une suppression pour le sien ;
    un chemin qu'aucune règle ne couvre est rendu dans ``unknown_paths``, et
    un changement mal formé est compté dans ``invalid_changes`` : dans les
    deux cas le résultat n'est pas concluant, jamais « aucun composant ».
    """
    if not isinstance(registry, Registry) or not isinstance(path_map, PathMap):
        raise RegistryError("compiled registry and path map required")
    if path_map.registry_digest != registry.digest:
        raise RegistryError("path map compiled against another registry")
    if isinstance(changes, (str, bytes)):
        raise RegistryError("changes must be a collection of Change")
    touched: dict[str, set[str]] = {}
    unknown: set[str] = set()
    invalid = 0
    for change in changes:
        status = (_STATUS.fullmatch(change.operation)
                  if isinstance(change, Change)
                  and isinstance(change.operation, str) else None)
        if (status is None
                or not relative_path(change.path)
                or (status.group(1) in ("R", "C")
                    and not relative_path(change.old_path))
                or (change.old_path is not None
                    and not relative_path(change.old_path))):
            invalid += 1
            continue
        paths = {change.path}
        if change.old_path is not None:
            paths.add(change.old_path)
        for path in paths:
            rules = [rule for rule in path_map.rules
                     if any(fnmatchcase(path, pattern)
                            for pattern in rule.paths)]
            if not rules:
                unknown.add(path)
            for rule in rules:
                for name in rule.components:
                    touched.setdefault(name, set()).add(path)
    touches = []
    for name in sorted(touched):
        component = registry.get(name)
        touches.append(Touch(name, component.placement, component.executor,
                             tuple(sorted(touched[name]))))
    return Impact(tuple(touches), tuple(sorted(unknown)), invalid,
                  path_map.digest, registry.digest)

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
       {"id": "adaptateur", "paths": ["src/demo/*"],
        "modules": ["demo.adapter"], "components": ["adapter"]},
       {"id": "docs", "paths": ["docs/*"], "components": []}]}

* ``paths`` : motifs ``fnmatch`` sensibles à la casse (``*`` traverse les
  ``/``), relatifs à la racine du dépôt, au moins un ;
* ``modules`` (optionnel, #10439) : modules d'entrée dont la **fermeture
  d'imports**, calculée sur l'arbre, remplace ``paths`` quand elle se calcule.
  Le calcul suit les imports transitifs des fichiers ``src/***.py`` ; il est
  refusé (donc ``paths`` conservé) si un fichier est illisible ou si un
  import dynamique (``importlib.import_module``, ``__import__``) apparaît :
  une liste écrite à la main divergerait du code. C'est la couture prévue
  pour l'adaptateur VM (#10439, décision du pilote du 13/12) ;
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

import ast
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
#: #10439 : un nom de module Python importable (``a.b_c``), jamais un chemin.
_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
#: Un statut Git, avec le score de similarité d'un renommage (``R100``).
_STATUS = re.compile(r"([AMDRCTU])[0-9]{0,3}")

__all__ = ["SCHEMA", "Change", "PathRule", "PathMap", "Touch", "Impact",
           "RegistryError", "compile_path_map", "load_path_map",
           "import_closure", "components_touched"]


@dataclass(frozen=True)
class PathRule:
    id: str
    paths: tuple[str, ...]
    components: tuple[str, ...]
    #: #10439 : modules d'entrée déclarés ; ``paths`` porte alors le repli
    #: conservateur quand la fermeture ne se calcule pas.
    modules: tuple[str, ...] = ()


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


def _module_file(root, name: str):
    """Le fichier d'un module importable sous ``<root>/src``, sinon None."""
    base = Path(root) / "src"
    path = base.joinpath(*name.split("."))
    for candidate in (path.with_suffix(".py"), path / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _absolute_from(current: str, is_package: bool, level: int,
                   module: str) -> str:
    """Le module absolu d'un ``from … import`` relatif (PEP 328)."""
    package = current if is_package else current.rpartition(".")[0]
    parts = package.split(".") if package else []
    if level > 1:
        parts = parts[:len(parts) - (level - 1)]
    if module:
        parts.append(module)
    return ".".join(part for part in parts if part)


def _dynamic_import(node) -> bool:
    func = node.func
    name = getattr(func, "id", None) or getattr(func, "attr", None)
    return name in ("import_module", "__import__", "exec", "eval")


class _ModuleImports(ast.NodeVisitor):
    """Les imports exécutés à l'import d'un module, et un doute dynamique.

    Seuls les imports de **niveau module** comptent : ceux qu'un
    ``import module`` exécute. Un import placé dans une fonction est différé
    jusqu'à son appel ; le suivre ferait entrer presque tout ``src/ameesh``
    dans la fermeture de l'adaptateur et noierait le signal (décision du
    pilote du 13/12, #10439). Les blocs de niveau module (``if``, ``try``,
    ``with``, corps de classe) sont parcourus : ils s'exécutent à l'import.
    Un import dynamique de niveau module rend la fermeture incertaine ; un
    appel dynamique dans une fonction ne la rend pas incertaine, pour la même
    raison.
    """

    def __init__(self, current: str, is_package: bool, root):
        self.current = current
        self.is_package = is_package
        self.root = root
        self.names: set[str] = set()
        self.dynamic = False

    # Un import différé ne fait pas partie de la fermeture d'import.
    def visit_FunctionDef(self, node):  # noqa: N802 - API ast.NodeVisitor
        pass

    def visit_AsyncFunctionDef(self, node):  # noqa: N802
        pass

    def visit_Lambda(self, node):  # noqa: N802
        pass

    def visit_Call(self, node):  # noqa: N802
        self.dynamic = self.dynamic or _dynamic_import(node)
        self.generic_visit(node)

    def visit_Import(self, node):  # noqa: N802
        self.names.update(alias.name for alias in node.names)

    def visit_ImportFrom(self, node):  # noqa: N802
        base = _absolute_from(self.current, self.is_package,
                              node.level or 0, node.module or "")
        if not base:
            return
        self.names.add(base)
        for alias in node.names:
            if alias.name == "*":
                continue
            candidate = base + "." + alias.name
            if _module_file(self.root, candidate) is not None:
                self.names.add(candidate)


def _imports(tree, current: str, is_package: bool, root):
    """Les modules importés au chargement, et si un import dynamique y figure."""
    visitor = _ModuleImports(current, is_package, root)
    visitor.visit(tree)
    return visitor.names, visitor.dynamic


def import_closure(root, modules) -> tuple[str, ...] | None:
    """La fermeture d'imports des modules d'entrée, dans ``<root>/src``.

    Rend les chemins relatifs (``src/ameesh/vm_adapter.py`` …) des modules
    atteints, parents de paquets compris ; ``None`` si un module d'entrée
    manque, si un fichier est illisible ou si **un module atteint** contient
    un import dynamique de niveau module : l'appelant garde alors le repli
    déclaré (``paths``), jamais une liste devinée. Une racine absente vaut
    None. La fermeture suit les imports exécutés au chargement (niveau
    module), pas les imports différés dans une fonction : c'est la
    dépendance réelle de l'entrée ``python -m ameesh.…`` (#10439).
    """
    if not isinstance(root, (str, Path)) or not str(root):
        return None
    root = str(Path(root))
    if not (Path(root) / "src").is_dir():
        return None
    if (not isinstance(modules, (tuple, list)) or not modules
            or any(not isinstance(name, str) or not _MODULE.fullmatch(name)
                   for name in modules)):
        return None
    if any(_module_file(root, name) is None for name in modules):
        return None
    seen: set[str] = set()
    files: set[str] = set()
    queue = list(modules)
    while queue:
        name = queue.pop()
        parts = name.split(".")
        for index in range(1, len(parts) + 1):
            prefix = ".".join(parts[:index])
            if prefix in seen:
                continue
            path = _module_file(root, prefix)
            if path is None:
                continue
            seen.add(prefix)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, SyntaxError, ValueError):
                return None
            imported, dynamic = _imports(
                tree, prefix, path.name == "__init__.py", root)
            if dynamic:
                return None
            queue.extend(imported)
    for name in seen:
        path = _module_file(root, name)
        if path is not None:
            files.add(path.relative_to(root).as_posix())
    return tuple(sorted(files))


def _effective_paths(rule: PathRule, root) -> tuple[str, ...]:
    """Les chemins d'une règle : la fermeture calculée, sinon son repli."""
    if not rule.modules or root is None:
        return rule.paths
    closure = import_closure(root, rule.modules)
    return closure if closure else rule.paths


def compile_path_map(text: str, registry: Registry, *,
                     root=None) -> PathMap:
    """Valide une carte chemins → composants contre le registre donné.

    ``root`` (optionnel) est la racine du dépôt où calculer les fermetures
    d'imports des règles qui déclarent ``modules`` ; sans elle, ou si un
    calcul échoue, la règle garde ses ``paths`` déclarés (repli conservateur).
    """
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
                or not {"id", "paths", "components"} <= set(item)
                or set(item) - {"id", "paths", "components", "modules"}):
            raise RegistryError("rule: id, paths, components required "
                                "(modules optional)")
        name = item["id"]
        if (not isinstance(name, str) or not _RULE_ID.fullmatch(name)
                or name in ids):
            raise RegistryError("invalid or duplicate rule id: %r" % (name,))
        ids.add(name)
        paths = _strings(item["paths"], what="rule %s paths" % name,
                         empty=False)
        if any(not relative_path(path) for path in paths):
            raise RegistryError("rule %s: invalid path pattern" % name)
        modules = _strings(item["modules"], what="rule %s modules" % name,
                           empty=True) if "modules" in item else ()
        if any(not _MODULE.fullmatch(module) for module in modules):
            raise RegistryError("rule %s: invalid module name" % name)
        components = _strings(item["components"],
                              what="rule %s components" % name, empty=True)
        unknown = sorted(set(components) - known)
        if unknown:
            raise RegistryError("rule %s: unknown component %s"
                                % (name, ", ".join(unknown)))
        rule = PathRule(name, paths, components, modules)
        rules.append(PathRule(name, _effective_paths(rule, root),
                              components, modules))
    canonical = json.dumps(
        {"schema": SCHEMA,
         "rules": [{"id": rule.id, "paths": list(rule.paths),
                    "components": list(rule.components),
                    **({"modules": list(rule.modules)} if rule.modules else {})}
                   for rule in sorted(rules, key=lambda rule: rule.id)]},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return PathMap(tuple(sorted(rules, key=lambda rule: rule.id)),
                   hashlib.sha256(canonical.encode()).hexdigest(),
                   registry.digest)


def load_path_map(path, registry: Registry, *, root=None) -> PathMap:
    """Lit la carte déclarée par un projet, au chemin que l'appelant donne.

    Sans ``root``, la racine du dépôt est déduite du fichier
    (``<dépôt>/deploy/deployed-paths.json`` → ``<dépôt>``) : la fermeture
    d'imports se calcule donc sur l'arbre qui porte la carte."""
    target = Path(path)
    if root is None:
        root = target.resolve().parents[1] if len(target.parents) >= 2 else None
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RegistryError("path map unreadable: %s" % exc) from exc
    return compile_path_map(text, registry, root=root)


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

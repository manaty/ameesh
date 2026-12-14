#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#10450 — au gel, les fichiers du cœur que le lot change gardent ses contrats.

Deux contrats statiques du cœur ne se voyaient qu'en CI de paquet : le
13/12, trois paquets rouges sur 23 (h-09 #10398 et h-20261214-02 #10438 :
import d'une implémentation de module dans le cœur, `test_generic_core` ;
h-14 #10400 : nom de rôle « auditeur » en dur, `test_7660`), soit ~3 h de
retard et une CI abandonnée. La prévalidation du lot ne les joue pas : ils
lisent le code comme du texte, aucun lien d'import ne les rend témoins ni
importateurs, et la part « contrats » du repli est coupée par le budget.

Les deux tests entiers lisent tout le cœur (650 fichiers, 35 à 140 s selon la
charge de l'hôte) : trop pour un gel qui partage 570 s avec la prévalidation.
Cette garde applique **leurs propres scanners**, importés de la suite (aucune
règle recopiée), dans les deux sens, en ne lisant que ce que le diff gelé
(`AMEESH_FREEZE_PATHS`) peut changer :

* `test_generic_core`, sur **tout** le cœur, préfiltré au texte `modules`
  (exact, ~10 s) : un fichier `.py` du cœur (hors `modules/`) n'importe une
  implémentation de module que s'il est un alias ou un import déclaré, et un
  alias déclaré importe encore son implémentation. Les exceptions et
  `MODULE_PACKAGES` sont globales : un lot qui retire une exception ou ajoute
  un module rougit des fichiers qu'il ne touche pas (B P2 cx2) ;
* `test_7660`, sur les fichiers du cœur du diff : leurs noms Manaty (code,
  SQL, HTML/JS, consignes lues entières) ne dépassent pas leurs exceptions,
  et une exception n'excède pas ce que le fichier porte encore. Quand le lot
  change le test lui-même (ses listes d'exceptions), tout le cœur préfiltré
  est relu : une exception retirée rougit un fichier inchangé. Sans variable (composition d'un
paquet, lancement manuel), la garde s'inactive en le disant : la CI du paquet
joue les tests entiers. Une variable illisible est un doute : tout le cœur est
relu.

Usage : scripts/garde-coeur-generique.py [--root REPO]
Sortie : 0 vert (ou inactive), 1 au moins un constat, 2 lecture impossible.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

#: #5427 : les chemins du diff gelé, posés par `ameesh.freeze_checks`
PATHS_ENV = "AMEESH_FREEZE_PATHS"
CORE = "src/ameesh/"
NAMES_TEST = "tests/test_7660_coeur_sans_noms_manaty.py"


def _load(root: str):
    """Les deux modules de test de l'arbre contrôlé."""
    for path in (os.path.join(root, "src"), root):
        if path not in sys.path:
            sys.path.insert(0, path)
    os.environ.setdefault("AMEESH_REQUIRE_DB", "0")
    import importlib
    generic = importlib.import_module("tests.test_generic_core")
    names = importlib.import_module("tests.test_7660_coeur_sans_noms_manaty")
    return generic, names


def core_files(paths) -> list[str]:
    """Les chemins du cœur (relatifs à `src/ameesh`), hors `modules/`."""
    out = []
    for path in paths:
        if not path.startswith(CORE):
            continue
        relative = path[len(CORE):]
        if not relative or relative.split("/", 1)[0] == "modules":
            continue
        out.append(relative)
    return sorted(set(out))


def generic_findings(generic) -> list[str]:
    """Constats de `test_generic_core` sur **tout** le cœur (B P2 cx2).

    Le compte dépend de données globales : les exceptions
    (`COMPATIBILITY_ALIASES`, `DECLARED_IMPORTS`) et `MODULE_PACKAGES`, dérivé
    de `src/ameesh/modules`. Un lot qui retire une exception ou ajoute un
    module peut rougir un fichier qu'il ne touche pas : on relit tout le cœur.
    Le préfiltre est exact : un import compté nomme `modules` dans le texte
    (`from .modules.dev …`, `from ameesh.modules import dev`) ; un fichier qui
    ne le porte pas compte 0. Environ 90 fichiers sur 650, ~10 s."""
    expected = Counter({path: 1 for path in generic.COMPATIBILITY_ALIASES})
    expected.update({path: 1 for path in generic.DECLARED_IMPORTS})
    actual = Counter()
    for path in sorted(generic.SOURCE.rglob("*.py")):
        relative = path.relative_to(generic.SOURCE).as_posix()
        if relative.split("/", 1)[0] == "modules":
            continue
        text = path.read_text()
        if "modules" not in text:
            continue
        count = generic.scan_python(text, relative)["module-import"]
        if count:
            actual[relative] = count
    found = []
    for relative in sorted(actual - expected):
        found.append("test_generic_core : %s importe une implémentation de "
                     "module (%d) ; passer par le registre (ameesh.modules)"
                     % (relative, actual[relative]))
    for relative in sorted(expected - actual):
        found.append("test_generic_core : exception obsolète pour %s "
                     "(COMPATIBILITY_ALIASES/DECLARED_IMPORTS) : la retirer"
                     % relative)
    return found


def name_candidates(names) -> list[str]:
    """Les fichiers du cœur qui peuvent porter un nom Manaty (préfiltre exact).

    Les motifs de `test_7660` sont insensibles à la casse et commencent par
    leur nom canonique ; les identifiants y sont lus `_` → `-`. Un fichier
    dont le texte, ainsi normalisé, ne contient aucun nom canonique n'a aucune
    occurrence."""
    canon = sorted({name for family in names.FAMILIES.values() for name in family})
    out = []
    for path in sorted(names.SOURCE.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(names.SOURCE).as_posix()
        if relative.split("/", 1)[0] == "modules":
            continue
        instruction = relative.startswith("consignes/") and relative.endswith(".md")
        if path.suffix not in names._FILE_SUFFIXES and not instruction:
            continue
        text = path.read_text().lower().replace("_", "-")
        if any(name in text for name in canon):
            out.append(relative)
    return out


def _name_rows(names, relative: str) -> list:
    path = names.SOURCE / relative
    if not path.is_file():
        return []
    if relative.startswith("consignes/") and relative.endswith(".md"):
        return [(relative, number, canonical, family, actual, "instruction")
                for number, text in enumerate(path.read_text().splitlines(), 1)
                for canonical, family, actual, _ in names._find(text)]
    if path.suffix not in names._FILE_SUFFIXES:
        return []
    if path.suffix == ".py":
        return names._python_occurrences(path)
    if path.suffix == ".sql":
        return names._sql_occurrences(path)
    return names._script_occurrences(path, html=path.suffix == ".html")


def names_findings(names, files) -> list[str]:
    """Constats de `test_7660` sur `files` (relatifs au cœur)."""
    allowed = Counter(names.EXCEPTIONS) + Counter(names.INSTRUCTION_EXCEPTIONS)
    found = []
    for relative in files:
        rows = _name_rows(names, relative)
        actual = Counter((row[0], row[2]) for row in rows)
        mine = Counter({key: count for key, count in allowed.items()
                        if key[0] == relative})
        for key in sorted(actual - mine):
            lines = ", ".join("%d:%r" % (row[1], row[4]) for row in rows
                              if (row[0], row[2]) == key)
            found.append("test_7660 : nom Manaty « %s » en dur dans %s (%s) ; "
                         "le lire au canon ou sur une fiche Agent/Host"
                         % (key[1], relative, lines))
        for key in sorted(mine - actual):
            found.append("test_7660 : exception obsolète (%s, %s) : %d permise(s), "
                         "%d trouvée(s) ; baisser le compte ou retirer l'entrée"
                         % (key[0], key[1], mine[key], actual[key]))
    return found


def selected(raw, names) -> tuple:
    """`(fichiers du cœur relus pour test_7660, raison)` d'après la variable,
    ou `(None, raison)` quand la garde s'inactive.

    Les fichiers du diff, et tout le cœur (préfiltré) quand le lot change le
    test lui-même : une exception retirée peut rougir un fichier inchangé
    (B P2 cx2). Une variable illisible est un doute : tout le cœur."""
    if raw is None:
        return None, "inactive: no %s (composition or manual run)" % PATHS_ENV
    try:
        paths = json.loads(raw)
    except ValueError:
        paths = None
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return name_candidates(names), "whole core (diff paths unreadable)"
    files = set(core_files(paths))
    if NAMES_TEST in paths:
        files |= set(name_candidates(names))
        files |= {path for path, _ in names.EXCEPTIONS}
        files |= {path for path, _ in names.INSTRUCTION_EXCEPTIONS}
        return sorted(files), "whole core (%s changed)" % NAMES_TEST
    return sorted(files), "%d core file(s) of the diff" % len(files)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--root", default=".")
    args = parser.parse_args(argv)
    root = os.path.abspath(args.root)
    raw = os.environ.get(PATHS_ENV)
    if raw is None:
        print("garde-coeur-generique: inactive: no %s (composition or manual "
              "run) ; the packet CI plays the whole tests" % PATHS_ENV)
        return 0
    try:
        generic, names = _load(root)
    except Exception as exc:  # noqa: BLE001 — un test illisible n'est pas un vert
        print("garde-coeur-generique: tests unreadable: %s" % exc, file=sys.stderr)
        return 2
    files, why = selected(raw, names)
    found = generic_findings(generic) + names_findings(names, files)
    print("garde-coeur-generique: test_generic_core: whole core; "
          "test_7660: %s" % why)
    for line in found:
        print("  " + line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

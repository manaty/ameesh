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
règle recopiée), aux seuls fichiers du cœur que le diff gelé touche
(`AMEESH_FREEZE_PATHS`), dans les deux sens, fichier par fichier :

* `test_generic_core` : un fichier `.py` du cœur (hors `modules/`) n'importe
  une implémentation de module que s'il est un alias ou un import déclaré, et
  un alias déclaré importe encore son implémentation ;
* `test_7660` : les noms Manaty d'un fichier du cœur (code, SQL, HTML/JS, et
  consignes lues entières) ne dépassent pas ses exceptions, et une exception
  n'excède pas ce que le fichier porte encore (la liste ne fait que baisser).

Quand le lot change l'un des deux tests (listes d'exceptions), les fichiers
nommés par ces listes sont relus aussi. Sans variable (composition d'un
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
GENERIC_TEST = "tests/test_generic_core.py"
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


def generic_findings(generic, files) -> list[str]:
    """Constats de `test_generic_core` sur `files` (relatifs au cœur)."""
    allowed = set(generic.COMPATIBILITY_ALIASES) | set(generic.DECLARED_IMPORTS)
    found = []
    for relative in files:
        if not relative.endswith(".py"):
            continue
        path = generic.SOURCE / relative
        count = 0
        if path.is_file():
            count = generic.scan_python(path.read_text(), relative)["module-import"]
        expected = 1 if relative in allowed else 0
        if count > expected:
            found.append("test_generic_core : %s importe une implémentation de "
                         "module (%d) ; passer par le registre (ameesh.modules)"
                         % (relative, count))
        elif count < expected:
            found.append("test_generic_core : exception obsolète pour %s "
                         "(COMPATIBILITY_ALIASES/DECLARED_IMPORTS) : la retirer"
                         % relative)
    return found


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


def selected(raw, generic, names) -> tuple:
    """`(fichiers du cœur, raison)` d'après la variable, ou `(None, raison)`
    quand la garde s'inactive."""
    if raw is None:
        return None, "inactive: no %s (composition or manual run)" % PATHS_ENV
    try:
        paths = json.loads(raw)
    except ValueError:
        paths = None
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        every = sorted(path.relative_to(generic.SOURCE).as_posix()
                       for path in generic.SOURCE.rglob("*") if path.is_file())
        return core_files(CORE + p for p in every), "whole core (diff paths unreadable)"
    files = set(core_files(paths))
    if GENERIC_TEST in paths:
        files |= set(generic.COMPATIBILITY_ALIASES) | set(generic.DECLARED_IMPORTS)
    if NAMES_TEST in paths:
        files |= {path for path, _ in names.EXCEPTIONS}
        files |= {path for path, _ in names.INSTRUCTION_EXCEPTIONS}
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
    files, why = selected(raw, generic, names)
    found = generic_findings(generic, files) + names_findings(names, files)
    print("garde-coeur-generique: %s" % why)
    for line in found:
        print("  " + line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#9679 : garde statique du contexte de construction des images ameesh.

`docker build .` ne voit que les fichiers du contexte de construction, donc
ceux que `.dockerignore` n'exclut pas. Un `COPY` qui pointe un chemin exclu
échoue (« not found ») ; un fichier de `[tool.setuptools.data-files]` absent de
l'étage qui construit la roue fait échouer `pip wheel .`. Les deux sont déjà
arrivés sur un checkout propre d'un tag de release (#6877), et le second
menaçait aussi les images exécuteur (#9681) et d'approbation (#9688).

Cette garde lit un fichier de construction, `.dockerignore` et
`pyproject.toml`, puis :

* vérifie que chaque source de `COPY`/`ADD` prise dans le contexte existe et
  n'est pas exclue par `.dockerignore` (une exception `!` la réintègre) ;
* rejoue les `COPY` de chaque étage pour savoir ce que l'étage roue reçoit
  réellement, et exige que chaque fichier de `[tool.setuptools.data-files]`
  soit présent, au même chemin relatif, dans cet étage.

Sans `--dockerfile`, elle vérifie les fichiers de construction publiés :
`Dockerfile` (image du runner), `deploy/executor-image/Containerfile`
(image exécuteur) et `deploy/approve-image/Containerfile` (image
d'approbation). Aucune dépendance hors bibliothèque standard (Python 3.9 comme
la roue).

    python3 scripts/garde-dockerfile.py [--repo RACINE] [--dockerfile FICHIER]

Sortie 0 si tout est cohérent, 1 avec les écarts sur la sortie d'erreur.
"""
from __future__ import annotations

import argparse
import dataclasses
import fnmatch
import json
import os
import posixpath
import re
import shlex
import sys
from functools import lru_cache
from pathlib import Path
from typing import Iterable

#: Le démon ne transmet jamais `.git` : inutile de l'énumérer.
HORS_CONTEXTE = frozenset({".git"})

#: Verbes dont les sources viennent du contexte (hors `--from`).
COPIER = frozenset({"COPY", "ADD"})

#: Fichiers de construction publiés, vérifiés quand `--dockerfile` est absent.
#: Les images du runner, de l'exécuteur et d'approbation construisent toutes la
#: roue : un data-file absent de leur étage build casse la publication
#: (#9679, #9681, #9688).
FICHIERS_CONSTRUCTION = (
    "Dockerfile",
    "deploy/executor-image/Containerfile",
    "deploy/approve-image/Containerfile",
)


@dataclasses.dataclass(frozen=True)
class Motif:
    """Un motif de `.dockerignore` ; `exclut` est faux pour une exception `!`."""

    motif: str
    exclut: bool


@dataclasses.dataclass
class Etape:
    """Un étage du Dockerfile et les fichiers qu'on lui connaît."""

    index: int
    nom: str
    workdir: str = "/"
    fichiers: set = dataclasses.field(default_factory=set)
    runs: list = dataclasses.field(default_factory=list)


def _nettoyer(motif: str) -> str:
    """Nettoie un motif comme `filepath.Clean` : séparateurs, `.` et `..`."""
    motif = motif.replace("\\", "/")
    if not motif:
        return ""
    motif = posixpath.normpath(motif)
    if motif in (".", "/"):
        return ""
    return motif.lstrip("/")


def lire_dockerignore(chemin: Path) -> list:
    """Motifs de `.dockerignore`, commentaires et lignes vides retirés."""
    if not chemin.is_file():
        return []
    motifs = []
    for brut in chemin.read_text(encoding="utf-8").splitlines():
        ligne = brut.strip()
        if not ligne or ligne.startswith("#"):
            continue
        exclut = True
        if ligne.startswith("!"):
            exclut = False
            ligne = ligne[1:].strip()
        motif = _nettoyer(ligne)
        if motif:
            motifs.append(Motif(motif, exclut))
    return motifs


@lru_cache(maxsize=None)
def _segments(motif: str, chemin: str) -> bool:
    """`filepath.Match` segment par segment ; `**` traverse les répertoires."""
    part_motif = motif.split("/")
    part_chemin = chemin.split("/")

    @lru_cache(maxsize=None)
    def rec(i: int, j: int) -> bool:
        if i == len(part_motif):
            return j == len(part_chemin)
        if part_motif[i] == "**":
            return rec(i + 1, j) or (j < len(part_chemin) and rec(i, j + 1))
        if j == len(part_chemin):
            return False
        return (fnmatch.fnmatchcase(part_chemin[j], part_motif[i])
                and rec(i + 1, j + 1))

    return rec(0, 0)


def _correspond(motif: str, chemin: str) -> bool:
    """Vrai si le motif désigne le chemin ou l'un de ses répertoires parents.

    Docker élague un répertoire exclu avec tout son contenu ; une exception sur
    un fichier force la descente et réintègre ce seul chemin.
    """
    if not chemin:
        return False
    parties = chemin.split("/")
    for taille in range(len(parties), 0, -1):
        if _segments(motif, "/".join(parties[:taille])):
            return True
    return False


def est_ignore(chemin: str, motifs: Iterable) -> bool:
    """Dernier motif qui correspond gagne, comme le fait Docker."""
    ignore = False
    for motif in motifs:
        if _correspond(motif.motif, chemin):
            ignore = motif.exclut
    return ignore


def fichiers_du_depot(repo: Path) -> set:
    """Chemins relatifs (séparateur `/`) de tous les fichiers du contexte."""
    trouves = set()
    for base, dossiers, fichiers in os.walk(repo):
        dossiers[:] = sorted(d for d in dossiers if d not in HORS_CONTEXTE)
        racine = os.path.relpath(base, repo)
        for nom in fichiers:
            if nom in HORS_CONTEXTE:
                continue
            chemin = nom if racine == "." else os.path.join(racine, nom)
            trouves.add(chemin.replace(os.sep, "/"))
    return trouves


def _joker(chemin: str) -> bool:
    return any(c in chemin for c in "*?[")


def _source(chemin: str) -> str:
    """Normalise une source de COPY en chemin du contexte."""
    brut = chemin.replace("\\", "/")
    while brut.startswith("./"):
        brut = brut[2:]
    if brut in ("", "."):
        return ""
    return posixpath.normpath(brut).lstrip("/")


def developper(motif: str, fichiers: Iterable) -> set:
    """Fichiers du contexte désignés par une source littérale, un dossier ou un glob."""
    if motif == "":
        return set(fichiers)
    if _joker(motif):
        return {f for f in fichiers if _segments(motif, f)}
    return {f for f in fichiers if f == motif or f.startswith(motif + "/")}


def lire_data_files(texte: str) -> list:
    """Paires (destination, motif de source) de `[tool.setuptools.data-files]`.

    Le sous-ensemble TOML de pyproject.toml est lu sans `tomllib`, absent de
    Python 3.9/3.10 (#6602) : les clés sont des chaînes entre guillemets et les
    valeurs des tableaux de chaînes, sans `]` à l'intérieur d'une chaîne.
    """
    section = re.search(
        r"(?ms)^\[tool\.setuptools\.data-files\]\s*\n(.*?)(?=^\[|\Z)", texte)
    if section is None:
        return []
    entrees = []
    for bloc in re.finditer(r'(?ms)^(?:"([^"]+)"|([A-Za-z0-9_.-]+))\s*=\s*\[(.*?)\]',
                            section.group(1)):
        destination = bloc.group(1) or bloc.group(2)
        for motif in re.findall(r'"([^"]+)"', bloc.group(3)):
            entrees.append((destination, motif))
    return entrees


def _instructions(texte: str) -> list:
    """Instructions du Dockerfile, continuations et commentaires résolus."""
    instructions = []
    tampon = ""
    for brut in texte.splitlines():
        ligne = brut.rstrip()
        if not tampon and (not ligne.strip() or ligne.lstrip().startswith("#")):
            continue
        # Un commentaire peut interrompre une continuation : Docker l'ignore.
        if ligne.lstrip().startswith("#"):
            continue
        if ligne.endswith("\\"):
            tampon += ligne[:-1] + " "
            continue
        tampon += ligne
        if tampon.strip():
            instructions.append(tampon.strip())
        tampon = ""
    if tampon.strip():
        instructions.append(tampon.strip())
    return instructions


def _arguments(reste: str) -> tuple:
    """Options et arguments d'un COPY/ADD (forme shell ou JSON)."""
    reste = reste.lstrip()
    options = {}
    while reste.startswith("--"):
        option, _, reste = reste.partition(" ")
        nom, egal, valeur = option[2:].partition("=")
        options[nom.lower()] = valeur if egal else True
        reste = reste.lstrip()
    if reste.startswith("["):
        try:
            arguments = json.loads(reste)
        except ValueError:
            arguments = []
        return options, [str(a) for a in arguments]
    return options, shlex.split(reste)


def _cible(workdir: str, destination: str, fichier: str, source: str,
           dossier: bool, plusieurs: bool) -> str:
    """Chemin absolu du fichier copié dans l'étage."""
    absolu = destination if destination.startswith("/") else posixpath.normpath(
        posixpath.join(workdir, destination))
    vers_dossier = (dossier or plusieurs or destination.endswith("/")
                    or destination in (".", "./") or absolu == "/")
    if not vers_dossier:
        return absolu
    if dossier:
        relatif = fichier if source == "" else fichier[len(source):].lstrip("/")
        return posixpath.normpath(posixpath.join(absolu, relatif))
    return posixpath.normpath(posixpath.join(absolu, posixpath.basename(fichier)))


def _etape_reference(reference: str, etapes: list):
    """Étage désigné par `--from` (nom ou index), ou None si image externe."""
    for etape in etapes:
        if etape.nom == reference or str(etape.index) == reference:
            return etape
    return None


def analyser(repo: Path, dockerfile: Path) -> tuple:
    """Rejoue le Dockerfile ; rend (étages, copies du contexte, erreurs)."""
    erreurs = []
    motifs = lire_dockerignore(repo / ".dockerignore")
    fichiers = fichiers_du_depot(repo)
    etapes = []
    copies = []

    for instruction in _instructions(dockerfile.read_text(encoding="utf-8")):
        verbe, _, reste = instruction.partition(" ")
        verbe = verbe.upper()
        if verbe == "FROM":
            jetons = [j for j in reste.split() if not j.startswith("--")]
            nom = (jetons[2] if len(jetons) >= 3 and jetons[1].lower() == "as"
                   else str(len(etapes)))
            etapes.append(Etape(index=len(etapes), nom=nom))
            continue
        if not etapes:
            continue
        etape = etapes[-1]
        if verbe == "WORKDIR":
            chemin = reste.strip()
            etape.workdir = (chemin if chemin.startswith("/")
                             else posixpath.normpath(posixpath.join(etape.workdir, chemin)))
        elif verbe == "RUN":
            etape.runs.append(reste)
        elif verbe in COPIER:
            options, arguments = _arguments(reste)
            if len(arguments) < 2:
                erreurs.append("%s sans source ni destination : %s" % (verbe, instruction))
                continue
            sources, destination = arguments[:-1], arguments[-1]
            origine = options.get("from")
            if origine is not False and origine is not None:
                source_etape = _etape_reference(str(origine), etapes[:-1])
                if source_etape is None:
                    # Image externe : ses fichiers sont inconnus, rien à vérifier.
                    continue
                for source in sources:
                    nettoyee = _source(source)
                    trouves = {f for f in source_etape.fichiers
                               if f == nettoyee or f.startswith(nettoyee.rstrip("/") + "/")}
                    dossier = any(f != nettoyee for f in trouves)
                    for fichier in trouves:
                        etape.fichiers.add(_cible(etape.workdir, destination, fichier,
                                                  nettoyee, dossier, len(trouves) > 1))
                continue
            for source in sources:
                if "://" in source:
                    continue
                nettoyee = _source(source)
                dossier = nettoyee == "" or (repo / nettoyee).is_dir()
                copies.append((etape.index, source, nettoyee, dossier))
                if dossier:
                    if est_ignore(nettoyee, motifs):
                        erreurs.append(
                            "COPY %s : le répertoire source est exclu par .dockerignore"
                            % source)
                        continue
                    bruts = developper(nettoyee, fichiers)
                    trouves = sorted(f for f in bruts if not est_ignore(f, motifs))
                    if not trouves:
                        if bruts:
                            erreurs.append(
                                "COPY %s : tous les fichiers du répertoire sont exclus "
                                "par .dockerignore" % source)
                        elif not (repo / nettoyee).is_dir():
                            erreurs.append("COPY %s : source introuvable dans le contexte"
                                           % source)
                        continue
                    for fichier in trouves:
                        etape.fichiers.add(_cible(etape.workdir, destination, fichier,
                                                  nettoyee, True, len(trouves) > 1))
                    continue
                trouves = developper(nettoyee, fichiers)
                if not _joker(nettoyee) and est_ignore(nettoyee, motifs):
                    erreurs.append("COPY %s : source exclue par .dockerignore" % source)
                    continue
                if not trouves:
                    erreurs.append("COPY %s : source introuvable dans le contexte"
                                   % source)
                    continue
                if _joker(nettoyee):
                    trouves = {f for f in trouves if not est_ignore(f, motifs)}
                    if not trouves:
                        erreurs.append("COPY %s : aucune source retenue par .dockerignore"
                                       % source)
                        continue
                for fichier in sorted(trouves):
                    etape.fichiers.add(_cible(etape.workdir, destination, fichier,
                                              nettoyee, False, len(trouves) > 1))
    return etapes, copies, erreurs


def verifier_data_files(repo: Path, etapes: list) -> list:
    """Chaque data-file de pyproject.toml arrive dans l'étage qui construit la roue."""
    erreurs = []
    roue = [e for e in etapes
            if any("pip wheel" in run or "python -m build" in run for run in e.runs)]
    if not roue:
        return ["aucun étage ne construit la roue (pip wheel / python -m build)"]
    if len(roue) > 1:
        return ["plusieurs étages construisent la roue : %s"
                % ", ".join(e.nom for e in roue)]
    etape = roue[0]
    racines = {posixpath.dirname(f) for f in etape.fichiers
               if posixpath.basename(f) == "pyproject.toml"}
    if len(racines) != 1:
        return ["l'étage %s ne reçoit pas un unique pyproject.toml (racines : %s)"
                % (etape.nom, sorted(racines) or "aucune")]
    racine = racines.pop()
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return ["pyproject.toml absent du dépôt"]
    fichiers = fichiers_du_depot(repo)
    for destination, motif in lire_data_files(pyproject.read_text(encoding="utf-8")):
        sources = developper(_source(motif), fichiers)
        if not sources:
            erreurs.append("data-files %s : le motif %s ne résout aucun fichier"
                           % (destination, motif))
            continue
        for source in sorted(sources):
            attendu = posixpath.normpath(posixpath.join(racine, source))
            if attendu not in etape.fichiers:
                erreurs.append(
                    "data-files %s : %s n'est pas copié dans l'étage %s (attendu %s)"
                    % (destination, source, etape.nom, attendu))
    return erreurs


def verifier(repo: Path, dockerfile: Path) -> list:
    """Tous les écarts de la construction, liste vide si le contexte est sain."""
    etapes, _, erreurs = analyser(repo, dockerfile)
    erreurs.extend(verifier_data_files(repo, etapes))
    # Un même fichier peut être listé deux fois par pyproject (`*.py` et sa
    # liste explicite) : un seul écart par fichier suffit à corriger.
    uniques = []
    for erreur in erreurs:
        if erreur not in uniques:
            uniques.append(erreur)
    return uniques


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Garde du contexte de construction des images (#9679, #9681, #9688)")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="racine du dépôt (défaut : le dépôt de ce script)")
    parser.add_argument("--dockerfile", type=Path, default=None,
                        help="fichier de construction à vérifier (défaut : les "
                             "fichiers publiés de FICHIERS_CONSTRUCTION présents)")
    arguments = parser.parse_args(argv)
    depot = arguments.repo.resolve()
    if arguments.dockerfile is not None:
        fichiers = [arguments.dockerfile.resolve()]
    else:
        fichiers = [(depot / nom).resolve() for nom in FICHIERS_CONSTRUCTION
                    if (depot / nom).is_file()]
    if not fichiers:
        print("garde Dockerfile : aucun fichier de construction parmi %s"
              % ", ".join(FICHIERS_CONSTRUCTION), file=sys.stderr)
        return 1
    erreurs = []
    for dockerfile in fichiers:
        try:
            etiquette = dockerfile.relative_to(depot).as_posix()
        except ValueError:
            etiquette = str(dockerfile)
        for erreur in verifier(depot, dockerfile):
            erreurs.append((etiquette, erreur))
    for etiquette, erreur in erreurs:
        print("garde %s : %s" % (etiquette, erreur), file=sys.stderr)
    if erreurs:
        return 1
    print("garde Dockerfile : contexte et data-files cohérents (%s)"
          % ", ".join(str(fichier) for fichier in fichiers))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#9934 — aucun nom de client dans le dépôt public d'ameesh.

Décision owner du 06/12/2026 : le dépôt ``manaty/ameesh`` est public ; un
client (son nom, ses sigles, ses dépôts, ses produits, les identifiants de
ses personnes) n'y est jamais cité : ni code, ni test, ni documentation, ni
site, ni message de commit, ni titre ou corps de PR. Les exemples emploient
un nom fictif (« Contoso »). L'historique git n'est pas réécrit.

La liste des noms refusés n'est pas écrite en clair : la publier citerait le
client. ``tests/client_fingerprints.txt`` porte des **empreintes** (SHA-256
salé, ``SALT + nom`` en minuscules). La garde découpe chaque ligne en mots
(casse chameau, ``_``, ``-``, ``/``, espaces : ``FooBar``, ``foo_bar`` et
``foo-bar`` donnent ``foo`` et ``bar``), puis compare l'empreinte de chaque
mot, de chaque suite de deux ou trois mots jointe par ``-`` et de leur
concaténation (mots d'au moins deux lettres, six lettres au total : ``i'm a``
ne reforme pas un sigle de trois lettres). La longueur du nom suit son
empreinte : seul un candidat de cette longueur est haché (le dépôt entier se
lit en quelques secondes). Un nom court se retrouve par force brute à partir
de son empreinte : l'empreinte évite la citation, elle ne protège pas un
secret.

Ajouter un client : ``--fingerprint NOM`` imprime la ligne à ajouter au
fichier, sans que le nom passe par le dépôt.

Exceptions : une ligne ``exempt <sha256 du fichier> <chemin> [AAAA-MM-JJ]``
tolère un fichier tel quel. Sans date, l'exception vit autant que le fichier
(migration SQL déjà appliquée, figée par son checksum en base : arbitrage
mesh-design du 07/12/2026) ; une date l'éteint après ce jour. Le fichier
modifié, ou la date passée, la garde le relit et refuse.

En CI, ``--ci-event EVENT --ci-base BASE`` choisit les messages de commit à
lire sur tous les parcours : une PR ou une poussée lit ``BASE..HEAD`` (une PR
ne lit en outre que ses fichiers changés) ; un rappel (``workflow_call`` du
portier de paquet), un lancement à la main, la poussée d'une branche neuve
(``before`` nul) ou une PR à base illisible lisent ``origin/main..HEAD`` (la
tête au moins), et l'arbre entier. Une poussée à ``before`` illisible, ou
sans base ni ``origin/main`` : code 2, jamais de vert muet.

Usage : scripts/garde-confidentialite-clients.py [--root REPO]
        [--fingerprints FILE] [--changed-since REV] [--commits RANGE]
        [--ci-event EVENT --ci-base BASE] [--text-env VAR ...]
        [--fingerprint NOM]
Sortie : 0 rien de cité, 1 au moins une citation (chemin:ligne, sans le
mot), 2 lecture impossible (fichier d'empreintes absent ou vide, git).
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import re
from itertools import compress
from operator import add, and_
import subprocess
import sys

SALT = "ameesh-client-literal:"
DEFAULT_FILE = os.path.join("tests", "client_fingerprints.txt")

_CAMEL = (re.compile(r"([a-z0-9])([A-Z])"), re.compile(r"([A-Z]+)([A-Z][a-z])"))
_WORD = re.compile(r"[a-z0-9]+")


def fingerprint(name: str) -> str:
    return hashlib.sha256((SALT + name.strip().lower()).encode("utf-8")).hexdigest()


class Fingerprints:
    def __init__(self, hashes: set[str],
                 exempt: dict[str, tuple[str, datetime.date | None]],
                 lengths: set[int] | None = None):
        self.hashes = hashes
        self.exempt = exempt
        #: longueurs des noms : seul un candidat de même longueur est haché
        #: (``None`` : tous, pour une liste sans longueurs)
        self.lengths = lengths

    @classmethod
    def load(cls, path: str) -> "Fingerprints":
        hashes: set[str] = set()
        lengths: set[int] = set()
        exempt: dict[str, tuple[str, datetime.date | None]] = {}
        with open(path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                text = line.split("#", 1)[0].strip()
                if not text:
                    continue
                parts = text.split()
                if parts[0] == "fingerprint" and len(parts) == 3 \
                        and re.fullmatch(r"[0-9a-f]{64}", parts[1]) \
                        and parts[2].isdigit():
                    hashes.add(parts[1])
                    lengths.add(int(parts[2]))
                elif parts[0] == "exempt" and len(parts) in (3, 4) \
                        and re.fullmatch(r"[0-9a-f]{64}", parts[1]):
                    exempt[parts[2]] = (parts[1], datetime.date.fromisoformat(parts[3])
                                        if len(parts) == 4 else None)
                else:
                    raise ValueError("%s:%d: ligne illisible" % (path, number))
        if not hashes:
            raise ValueError("%s : aucune empreinte" % path)
        return cls(hashes, exempt, lengths)


def words_of(text: str) -> list[str]:
    for pattern in _CAMEL:
        text = pattern.sub(r"\1 \2", text)
    return _WORD.findall(text.lower())


_ESCAPE = re.compile(r"\\[A-Za-z]")


def candidates(text: str, lengths: set[int] | None = None) -> set[str]:
    """Mots et suites de deux ou trois mots ; avec ``lengths``, seulement ceux
    de ces longueurs (#11558 : le filtre est posé avant la jointure)."""
    streams = [words_of(text)]
    if "\\" in text:
        # « \nnom » dans une chaîne : l'échappement colle sa lettre au mot
        streams.append(words_of(_ESCAPE.sub(" ", text)))
    if lengths is not None:
        return _candidates_of_lengths(streams, lengths)
    out: set[str] = set()
    for words in streams:
        out.update(words)
        for size in (2, 3):
            groups = set(zip(*(words[k:] for k in range(size))))
            out.update(map("-".join, groups))
            out.update("".join(g) for g in groups
                       if min(map(len, g)) >= 2 and sum(map(len, g)) >= 6)
    return out


def _candidates_of_lengths(streams: list[list[str]], lengths: set[int]) -> set[str]:
    """``{c for c in candidates(text) if len(c) in lengths}``, sans construire
    les autres : longueurs et masques se calculent mot à mot en C (``map``,
    ``compress``), une seule chaîne est jointe par candidat retenu. #11558 :
    la garde de ``src/ameesh`` passait 75 % de son temps à joindre des suites
    aussitôt écartées, bien plus encore sous la mesure de couverture."""
    keep = lengths.__contains__
    dash2 = {n - 1 for n in lengths}.__contains__
    dash3 = {n - 2 for n in lengths}.__contains__
    glued = {n for n in lengths if n >= 6}.__contains__
    out: set[str] = set()
    for words in streams:
        sizes = list(map(len, words))
        wide = list(map((1).__lt__, sizes))  # mot d'au moins deux lettres
        out.update(compress(words, map(keep, sizes)))
        pairs = list(map(add, sizes, sizes[1:]))
        wide2 = list(map(and_, wide, wide[1:]))
        out.update(map("-".join, compress(zip(words, words[1:]), map(dash2, pairs))))
        out.update(map("".join, compress(zip(words, words[1:]),
                                         map(and_, wide2, map(glued, pairs)))))
        triples = list(map(add, pairs, sizes[2:]))
        wide3 = map(and_, wide2, wide[2:])
        out.update(map("-".join, compress(zip(words, words[1:], words[2:]),
                                          map(dash3, triples))))
        out.update(map("".join, compress(zip(words, words[1:], words[2:]),
                                         map(and_, wide3, map(glued, triples)))))
    return out


class Scanner:
    def __init__(self, prints: Fingerprints):
        self.prints = prints
        self._checked: set[str] = set()
        self._found: set[str] = set()

    def hits(self, text: str) -> bool:
        found = candidates(text, self.prints.lengths)
        new = found - self._checked
        self._found.update(c for c in new if fingerprint(c) in self.prints.hashes)
        self._checked |= new
        return not found.isdisjoint(self._found)

    def scan_text(self, text: str) -> list[int]:
        """Lignes citant un nom ; un texte sans citation n'est lu qu'une fois."""
        if not self.hits(text):
            return []
        lines = text.splitlines()
        found = [n for n, line in enumerate(lines, 1) if self.hits(line)]
        # un nom coupé par une fin de ligne : la paire de lignes le porte
        return found or [n for n in range(1, len(lines))
                         if self.hits(lines[n - 1] + " " + lines[n])]


def tracked_files(root: str) -> list[str]:
    """Fichiers suivis ; hors dépôt git (arbre exporté du gel), tous les fichiers."""
    proc = subprocess.run(["git", "-C", root, "rev-parse", "--show-prefix"],
                          capture_output=True, text=True)
    if proc.returncode == 0 and not proc.stdout.strip():
        out = subprocess.run(["git", "-C", root, "ls-files", "-z"], check=True,
                             capture_output=True).stdout
        return [p for p in out.decode("utf-8").split("\0") if p]
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
        files.extend(os.path.relpath(os.path.join(dirpath, name), root)
                     for name in sorted(filenames))
    return files


def changed_files(root: str, base: str) -> list[str]:
    """Fichiers ajoutés ou modifiés depuis ``base`` (lot : la cible est gardée)."""
    out = subprocess.run(["git", "-C", root, "diff", "--name-only", "-z",
                          "--diff-filter=d", base, "HEAD"], check=True,
                         capture_output=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def scan_tree(root: str, prints: Fingerprints, today: datetime.date | None = None,
              paths: list[str] | None = None) -> list[str]:
    """Citations dans les fichiers suivis (ou ``paths`` : fichiers ou préfixes)."""
    today = today or datetime.date.today()
    scanner = Scanner(prints)
    findings = []
    files = tracked_files(root)
    if paths is not None:
        files = [f for f in files
                 if any(f == p or f.startswith(p.rstrip("/") + "/") for p in paths)]
    for rel in files:
        path = os.path.join(root, rel)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        with open(path, "rb") as handle:
            raw = handle.read()
        if b"\0" in raw[:8192]:
            continue
        if rel in prints.exempt:
            digest, expires = prints.exempt[rel]
            if hashlib.sha256(raw).hexdigest() == digest \
                    and (expires is None or today <= expires):
                continue
        for number in scanner.scan_text(raw.decode("utf-8", "replace")):
            findings.append("%s:%d" % (rel, number))
        if scanner.hits(rel):
            findings.append("%s (chemin)" % rel)
    return findings


def _commit(root: str, rev: str) -> bool:
    if not rev or set(rev) == {"0"}:
        return False
    return subprocess.run(["git", "-C", root, "rev-parse", "-q", "--verify",
                           "%s^{commit}" % rev], capture_output=True).returncode == 0


#: le repli quand la base d'un parcours est absente ou illisible
FALLBACK_BASE = "origin/main"


#: au moins la tête : un intervalle vide ne laisse jamais un vert muet
HEAD_ONLY = "-1 HEAD"


def _not_empty(root: str, base: str) -> str:
    """``base..HEAD``, ou la tête seule quand la base la contient déjà
    (lancement à la main sur main, poussée dont la réf distante est à HEAD :
    revues cx2 et dev3 sur d26e9658)."""
    count = subprocess.run(["git", "-C", root, "rev-list", "--count", "%s..HEAD" % base],
                           check=True, capture_output=True, text=True).stdout.strip()
    return "%s..HEAD" % base if count != "0" else HEAD_ONLY


NULL_SHA = "0" * 40


def ci_range(root: str, event: str, base: str) -> tuple[str, str | None]:
    """(intervalle de commits, base des fichiers changés ou None : arbre entier).

    PR et poussée lisent depuis leur base. Une poussée de branche neuve
    (``before`` nul) lit depuis ``origin/main`` ; une poussée dont ``before``
    est absent ou illisible (force-push, ancienne pointe hors du clone) est
    refusée : ``origin/main`` peut déjà être à HEAD et masquer les commits
    poussés (revues cx2 et dev3 sur 901ca200). Les autres parcours (rappel du
    portier, lancement à la main) et une PR à base illisible lisent depuis
    ``origin/main``, la tête au moins. Rien de lisible : ValueError (code 2)."""
    if event in ("pull_request", "push") and _commit(root, base):
        return _not_empty(root, base), base if event == "pull_request" else None
    if event == "push" and base != NULL_SHA:
        raise ValueError("poussée sans base fiable (before %r illisible) : les "
                         "messages poussés ne peuvent pas être bornés" % base)
    if _commit(root, FALLBACK_BASE):
        return _not_empty(root, FALLBACK_BASE), None
    raise ValueError("aucune base de commits lisible (événement %r, base %r, ni %s)"
                     % (event, base, FALLBACK_BASE))


def scan_commits(root: str, rev_range: str, prints: Fingerprints) -> list[str]:
    out = subprocess.run(["git", "-C", root, "log", "--format=%H%x00%B%x01",
                          *rev_range.split()],
                         check=True, capture_output=True, text=True).stdout
    scanner = Scanner(prints)
    findings = []
    for entry in out.split("\x01"):
        sha, _, body = entry.strip("\n").partition("\x00")
        for number in scanner.scan_text(body):
            findings.append("commit %s:%d" % (sha[:12], number))
    return findings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".")
    parser.add_argument("--fingerprints")
    parser.add_argument("--text-env", action="append", default=[],
                        help="variable d'environnement à lire (titre, corps de PR)")
    parser.add_argument("--commits", help="intervalle git dont lire les messages")
    parser.add_argument("--changed-since", metavar="REV",
                        help="ne lire que les fichiers changés depuis REV (PR de lot)")
    parser.add_argument("--ci-event", help="événement GitHub (CI) : choisit l'intervalle")
    parser.add_argument("--ci-base", default="",
                        help="base du parcours CI (PR : base composée ; poussée : before)")
    parser.add_argument("--fingerprint", metavar="NOM",
                        help="imprime la ligne d'empreinte d'un nom et sort")
    args = parser.parse_args(argv)
    if args.fingerprint:
        name = args.fingerprint.strip().lower()
        print("fingerprint %s %d" % (fingerprint(name), len(name)))
        return 0
    path = args.fingerprints or os.path.join(args.root, DEFAULT_FILE)
    try:
        prints = Fingerprints.load(path)
        if args.ci_event:
            args.commits, args.changed_since = ci_range(args.root, args.ci_event,
                                                        args.ci_base)
            print("garde-confidentialite-clients: messages %s, fichiers %s"
                  % (args.commits, "changés depuis %s" % args.changed_since
                     if args.changed_since else "de tout l'arbre"))
        paths = changed_files(args.root, args.changed_since) \
            if args.changed_since else None
        findings = scan_tree(args.root, prints, paths=paths)
        if args.commits:
            findings += scan_commits(args.root, args.commits, prints)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print("garde-confidentialite-clients: lecture impossible : %s" % exc,
              file=sys.stderr)
        return 2
    scanner = Scanner(prints)
    for var in args.text_env:
        for number in scanner.scan_text(os.environ.get(var, "")):
            findings.append("$%s:%d" % (var, number))
    if findings:
        print("nom de client cité dans le dépôt public (#9934) : remplacer par "
              "un nom fictif (« Contoso »)", file=sys.stderr)
        for finding in findings:
            print("  " + finding, file=sys.stderr)
        return 1
    print("garde-confidentialite-clients: aucun nom de client cité")
    return 0


if __name__ == "__main__":
    sys.exit(main())

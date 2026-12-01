#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#9623: compare the root-installed VM controls with the deployed commit.

The staging sequence deploys a commit to every host.  A few files of
``/opt/ameesh-vm-adapter`` are *not* installed by that sequence: the office
poses them root:root from the same repository (``pose-AG1-vm-operator.sh``).
A fix merged into those files therefore stays inactive until the office
replays that gesture; #9577 was delivered but AG1 kept the old
``checks/health.py`` and its health receipt stayed red.

This helper reads the expected SHA256 from the deployed commit and compares
it with the installed copy.  It never writes anything and never runs a
privileged command: the staging caller only reads the installed files
(``sha256sum`` over SSH, or directly on the workstation).

Usage:
  controles-vm.py --repo DIR --sha SHA --hote NAME [--adapter DIR] --local
  controles-vm.py --repo DIR --sha SHA --hote NAME [--adapter DIR] --lecture FILE
  controles-vm.py --chemins [--adapter DIR]

The JSON report is written on stdout.  Exit status is 0 for ``ok`` or
``absent``, 1 for ``retard``, 3 when the comparison cannot conclude (doubt is
not a stale proof), 2 for a usage or internal error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SCHEMA = "ameesh-controles-vm/1"
#: Files the office installs under /opt/ameesh-vm-adapter, with their source
#: in the repository.  Only regular root copies are listed: the python venv
#: and src-<sha> tree have their own lifecycle (R3 / pose) and are not
#: compared byte for byte here.
FICHIERS = (
    ("checks/health.py", "deploy/vm-adapter/remote/checks/health.py"),
    ("checks/venv-processus.py", "deploy/mise-a-jour/venv-processus.py"),
    ("remote/vm-remote.py", "deploy/vm-adapter/remote/vm-remote.py"),
)
DEFAULT_ADAPTER = "/opt/ameesh-vm-adapter"
#: A digest is 64 lowercase hex characters, as `sha256sum` prints it.
HEX = set("0123456789abcdef")
#: Lot references in a commit subject (`#9577`, `fix(#9577)`); the
#: first one names the lot, the rest is context (reviews, findings).
LOT = re.compile(r"#([1-9][0-9]*)\b")
#: Bound on the walk that dates the installed copy: a newer change is an
#: uninstalled fix, the commit whose content is installed is the baseline.
HISTORIQUE_MAX = 40


class Refus(ValueError):
    """A malformed request, never a doubt about the host."""


def lecture_sha256(contenu: str) -> dict[str, str]:
    """Parse `sha256sum` output: {absolute path: digest}, bounded and strict."""
    out: dict[str, str] = {}
    for ligne in contenu.splitlines():
        ligne = ligne.rstrip("\r")
        if not ligne or ligne.startswith("\\"):
            # `sha256sum` escapes a file name containing a backslash or a
            # newline; our installed names are fixed and never escaped.
            continue
        digest, sep, chemin = ligne.partition("  ")
        if not sep or len(digest) != 64 or any(c not in HEX for c in digest):
            continue
        if not chemin.startswith("/"):
            continue
        out[chemin] = digest
    return out


def attendus(repo: str, sha: str) -> tuple[dict[str, str], str | None]:
    """{source path: sha256} read from the commit, or (partial, reason)."""
    out: dict[str, str] = {}
    try:
        connu = subprocess.run(
            ["git", "-C", repo, "cat-file", "-e", sha + "^{commit}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return out, "git cat-file: %s" % type(exc).__name__
    if connu.returncode != 0:
        # Un commit inconnu n'a pas « retire » les fichiers : conclure
        # `obsolete` pour chacun ferait passer un doute pour un etat sain.
        return out, "commit %s inconnu de %s" % (sha[:12], repo)
    for _, source in FICHIERS:
        try:
            proc = subprocess.run(
                ["git", "-C", repo, "show", sha + ":" + source],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, check=False, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            return out, "git show %s: %s" % (source, type(exc).__name__)
        if proc.returncode != 0:
            # A file removed from the target commit leaves an installed copy
            # behind: the caller reports it as obsolete, not as an error.
            continue
        out[source] = hashlib.sha256(proc.stdout).hexdigest()
    return out, None


def commits_du_fichier(repo: str, sha: str, source: str) -> list[tuple[str, str]] | None:
    """Non-merge commits touching `source` from `sha`, newest first (bounded).

    Only the subject names the lot, by convention (`#9577: ...`): a body
    routinely cites other lots, reviews and incidents.  None means the history
    is unreadable; the file verdict still speaks, and no lot is invented.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "log", "--no-merges",
             "--max-count=%d" % HISTORIQUE_MAX, "--format=%H%x00%s",
             sha, "--", source],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = []
    for ligne in proc.stdout.decode("utf-8", "replace").splitlines():
        commit, sep, sujet = ligne.partition("\x00")
        if not sep or len(commit) != 40:
            continue
        out.append((commit, sujet))
    return out


def contenu_sha256(repo: str, commit: str, source: str) -> str | None:
    """SHA256 of `source` at `commit`, or None when it is absent that commit."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "show", commit + ":" + source],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return hashlib.sha256(proc.stdout).hexdigest()


def depot_partiel(repo: str) -> bool:
    """True when `repo` is shallow or unreadable: its history is not complete."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--is-shallow-repository"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return True
    return proc.returncode != 0 or proc.stdout.strip() != b"false"


def lots_inactifs(repo: str, sha: str, source: str, installe: str | None) -> tuple[
        list[str], str | None, list[str], bool]:
    """Lots whose change to `source` is not installed, with their baseline.

    Walk the file's non-merge history from the deployed commit back to the
    commit whose content is installed.  Each commit before that baseline is
    an uninstalled fix; the first `#N` of its subject names the lot (later
    refs are context: reviews, findings), so a lot touching a root copy is
    never declared active through a stale one.  A copy with no
    baseline (file absent) keeps every scanned commit.  Returns
    `(lots, baseline, commits_sans_lot, complets)`; `complets` is False when
    the bound was hit or when an uninstalled commit names no lot, and the
    caller says the list is incomplete (no lot touching the file may then be
    declared active while the copy is stale).
    """
    commits = commits_du_fichier(repo, sha, source)
    if commits is None:
        return [], None, [], False
    lots: set[str] = set()
    sans_lot: list[str] = []
    baseline = None
    for commit, sujet in commits:
        if installe is not None and contenu_sha256(repo, commit, source) == installe:
            baseline = commit
            break
        # Seul le premier `#N` du sujet nomme le lot : la suite cite des
        # revues et des constats (`#9582: correctif B (#49543)`).
        numeros = LOT.findall(sujet)[:1]
        if not numeros:
            sans_lot.append(commit)
        lots.update("#%s" % numero for numero in numeros)
    complets = ((baseline is not None or len(commits) < HISTORIQUE_MAX)
                and not sans_lot)
    if baseline is None and depot_partiel(repo):
        # Un clone superficiel coupe l'historique : la liste n'est pas close.
        complets = False
    return sorted(lots, key=lambda lot: int(lot[1:])), baseline, sans_lot, complets


def installer(adapter: str, relatif: str) -> str:
    return os.path.join(adapter, relatif)


def lire_local(adapter: str) -> tuple[dict[str, str], str | None]:
    """Read the installed files on this host, never through a symlink."""
    out: dict[str, str] = {}
    drapeau = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for relatif, _ in FICHIERS:
        chemin = installer(adapter, relatif)
        try:
            fd = os.open(chemin, drapeau)
        except FileNotFoundError:
            continue
        except OSError as exc:
            # Un lien symbolique (ELOOP) n'est pas la copie root attendue :
            # douter, plutot que lire une cible hors de /opt.
            return out, "%s illisible (%s)" % (relatif, type(exc).__name__)
        with os.fdopen(fd, "rb") as flux:
            out[chemin] = hashlib.sha256(flux.read()).hexdigest()
    return out, None


def rapport(adapter: str, hote: str, sha: str, repo: str, *,
            actuel: dict[str, str], probleme: str | None = None,
            lecture: str | None = None) -> dict:
    """Build the public report; never invent a digest for an unread file."""
    attendu, doute = attendus(repo, sha)
    probleme = "; ".join(x for x in (probleme, doute) if x) or None
    fichiers: dict[str, dict] = {}
    for relatif, source in FICHIERS:
        chemin = installer(adapter, relatif)
        trouve = actuel.get(chemin)
        voulu = attendu.get(source)
        if voulu is None:
            # La cible ne porte plus la source : une copie restee en place est
            # obsolete (aucun geste root attendu), une absence n'est rien.
            verdict = "obsolete"
        elif trouve is None:
            verdict = "manquant"
        elif trouve == voulu:
            verdict = "ok"
        else:
            verdict = "retard"
        if verdict in ("retard", "manquant"):
            # Only a diverging copy can hide a delivered fix; `ok` and
            # `obsolete` need no history walk (nor a git call).
            lots, baseline, sans_lot, complets = lots_inactifs(
                repo, sha, source, trouve)
        else:
            lots, baseline, sans_lot, complets = [], None, [], True
        fichiers[chemin] = {
            "source": source,
            "attendu": voulu,
            "installe": trouve,
            "verdict": verdict,
            "commit_installe": baseline,
            "lots": lots,
            "commits_sans_lot": sans_lot,
            "lots_complets": complets,
        }
    presents = [f for f in fichiers.values() if f["installe"] is not None]
    # Une copie dont la source a disparu de la cible est obsolete, pas en
    # retard : le staging ne peut pas la retirer sans geste root et rien
    # n'attend d'elle. Elle reste visible dans `fichiers`, sans demande.
    divergents = [f for f in fichiers.values()
                  if f["verdict"] in ("retard", "manquant")]
    if probleme and not presents:
        verdict = "non-concluant"
    elif not presents:
        verdict = "absent"
    elif probleme:
        verdict = "non-concluant"
    elif divergents:
        verdict = "retard"
    else:
        verdict = "ok"
    details = []
    obsoletes = []
    for chemin, fiche in fichiers.items():
        if fiche["verdict"] == "ok":
            continue
        if fiche["verdict"] == "obsolete" and fiche["installe"] is None:
            # Rien a retirer : la cible ne porte plus la source et la copie a
            # deja disparu.
            continue
        ligne = "%s: %s (installé %s, attendu %s)" % (
            chemin, fiche["verdict"],
            (fiche["installe"] or "absent")[:12],
            (fiche["attendu"] or "absent")[:12])
        (obsoletes if fiche["verdict"] == "obsolete" else details).append(ligne)
    detail = "contrôles VM en retard: " + "; ".join(details) if details else ""
    if obsoletes:
        detail = ((detail + "; ") if detail else "") + (
            "copie(s) sans source dans la cible: " + "; ".join(obsoletes))
    if verdict == "absent":
        detail = "adaptateur VM non installé sous %s" % adapter
    elif verdict == "non-concluant":
        detail = "comparaison non concluante: %s" % (probleme or "lecture vide")
        if details or obsoletes:
            detail += " (" + "; ".join(details + obsoletes) + ")"
    lots = sorted({lot for fiche in fichiers.values()
                   if fiche["verdict"] in ("retard", "manquant")
                   for lot in fiche.get("lots") or ()},
                  key=lambda lot: int(lot[1:]))
    complets = all(fiche.get("lots_complets", True) for fiche in fichiers.values()
                   if fiche["verdict"] in ("retard", "manquant"))
    if verdict == "absent":
        lots, complets = [], True
    return {
        "schema": SCHEMA,
        "hote": hote,
        "sha": sha,
        "adapter": adapter,
        "verdict": verdict,
        "detail": detail,
        "fichiers": fichiers,
        "lots": lots,
        "lots_complets": complets,
        "lecture": lecture,
    }


def analyseur() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="compare /opt/ameesh-vm-adapter with the deployed commit (#9623)")
    parser.add_argument("--repo", help="repository holding --sha")
    parser.add_argument("--sha", help="deployed commit (40 hex characters)")
    parser.add_argument("--hote", help="host name carried in the report")
    parser.add_argument("--adapter", default=DEFAULT_ADAPTER,
                        help="installed adapter root (default %(default)s)")
    parser.add_argument("--local", action="store_true",
                        help="read the installed files on this host")
    parser.add_argument("--lecture", metavar="FILE",
                        help="read `sha256sum` output from FILE (- for stdin)")
    parser.add_argument("--chemins", action="store_true",
                        help="print the installed paths to read, one per line")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = analyseur().parse_args(argv)
    adapter = os.path.abspath(args.adapter)
    if args.chemins:
        for relatif, _ in FICHIERS:
            print(installer(adapter, relatif))
        return 0
    for nom in ("repo", "sha", "hote"):
        if not getattr(args, nom):
            print("controles-vm: --%s requis" % nom, file=sys.stderr)
            return 2
    if len(args.sha) != 40 or any(c not in HEX for c in args.sha.lower()):
        print("controles-vm: --sha doit être un commit complet", file=sys.stderr)
        return 2
    if bool(args.local) == bool(args.lecture):
        print("controles-vm: choisir --local ou --lecture", file=sys.stderr)
        return 2
    if args.local:
        actuel, probleme = lire_local(adapter)
    else:
        try:
            if args.lecture == "-":
                contenu = sys.stdin.read(1024 * 1024)
            else:
                contenu = Path(args.lecture).read_text(encoding="utf-8",
                                                       errors="replace")
        except OSError as exc:
            actuel, probleme = {}, "lecture: %s" % type(exc).__name__
        else:
            actuel, probleme = lecture_sha256(contenu), None
    data = rapport(adapter, args.hote, args.sha.lower(), args.repo,
                   actuel=actuel, probleme=probleme,
                   lecture=args.lecture if not args.local else "local")
    print(json.dumps(data, ensure_ascii=False, sort_keys=True))
    return 0 if data["verdict"] in ("ok", "absent") else (
        1 if data["verdict"] == "retard" else 3)


if __name__ == "__main__":
    raise SystemExit(main())

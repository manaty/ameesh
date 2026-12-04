#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#9623/#9794: compare the root-installed VM controls with the deployed commit.

The staging sequence deploys a commit to every host.  A few files of
``/opt/ameesh-vm-adapter`` are *not* installed by that sequence: the office
poses them root:root from the same repository (``pose-AG1-vm-operator.sh``).
A fix merged into those files therefore stays inactive until the office
replays that gesture; #9577 was delivered but AG1 kept the old
``checks/health.py`` and its health receipt stayed red.

The same gesture builds the adapter's target venv (``venv`` points at
``venv-<sha12>``).  Its ``ameesh/db.py`` and ``ameesh/config.py`` are what
the forced ``runners`` and ``mail`` verbs import through
``remote/vm-remote.py``; a venv left at an older commit keeps those verbs
red even when the root scripts are current (#9781).  The venv modules are
therefore compared with the deployed commit too, under the live target and
its Python version.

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
import fnmatch
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

SCHEMA = "ameesh-controles-vm/1"
#: Files the office installs under /opt/ameesh-vm-adapter, with their source
#: in the repository.  Only regular root copies are listed: the src-<sha>
#: tree has its own lifecycle (R3 / pose) and is not compared byte for byte
#: here; the target venv modules are listed separately below.
FICHIERS = (
    ("checks/health.py", "deploy/vm-adapter/remote/checks/health.py"),
    ("checks/venv-processus.py", "deploy/mise-a-jour/venv-processus.py"),
    ("remote/vm-remote.py", "deploy/vm-adapter/remote/vm-remote.py"),
)
#: Modules of the target adapter venv imported by the forced SSH verbs
#: ``runners`` and ``mail`` through ``remote/vm-remote.py``.  The venv is a
#: versioned symlink (``venv -> venv-<sha12>``), so the installed path
#: depends on the live target and its Python version: ``python3.*`` is
#: resolved by the local reader or by the remote shell, and two matches are
#: a doubt, never a pick.
MODULES = (
    ("ameesh/db.py", "src/ameesh/db.py"),
    ("ameesh/config.py", "src/ameesh/config.py"),
)
#: Installed prefix of the target venv modules, relative to ``--adapter``.
VENV_GLOB = "venv/lib/python3.*/site-packages"
DEFAULT_ADAPTER = "/opt/ameesh-vm-adapter"
#: A digest is 64 lowercase hex characters, as `sha256sum` prints it.
HEX = set("0123456789abcdef")
#: A path carrying the venv's ``*`` is handed to the remote shell unquoted;
#: keep it a fixed absolute path plus that one metacharacter.  The allowed
#: characters are the POSIX shell's safe set (a ``~`` inside a path is not
#: expanded, and the ``*`` is the only glob we emit).
MOTIF_SUR = re.compile(r"^/[A-Za-z0-9._/+~:@%,*-]+$")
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


def sources() -> tuple[str, ...]:
    """Source paths the installed copies are compared with."""
    return tuple(source for _, source in FICHIERS) + tuple(
        source for _, source in MODULES)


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
    for source in sources():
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


def controles(adapter: str) -> list[tuple[str, str]]:
    """(installed path or glob, source) for every copy the office installs."""
    out = [(installer(adapter, relatif), source)
           for relatif, source in FICHIERS]
    out += [(installer(adapter, VENV_GLOB + "/" + relatif), source)
            for relatif, source in MODULES]
    return out


def correspondances(motif: str, actuel: dict[str, str]) -> list[str]:
    """Installed paths matching a control path (exact, or the venv's glob)."""
    if "*" not in motif:
        return [motif] if motif in actuel else []
    return sorted(chemin for chemin in actuel
                  if fnmatch.fnmatchcase(chemin, motif))


def _verifier_venv(adapter: str) -> str | None:
    """Doubt when ``adapter/venv`` leaves the enrolled installation.

    The bureau's R3 builds ``venv-<sha12>`` and points the ``venv`` link at
    it; an older real directory is still readable.  A link to anywhere else
    is a doubt, not a reason to hash an arbitrary tree.
    """
    lien = installer(adapter, "venv")
    if not os.path.islink(lien):
        return None
    cible = os.path.realpath(lien)
    if (os.path.dirname(cible) != os.path.realpath(adapter)
            or not re.fullmatch(r"venv-[0-9a-f]{7,40}", os.path.basename(cible))):
        return "venv: lien hors de l'installation (%s)" % cible
    return None


def lire_local(adapter: str) -> tuple[dict[str, str], str | None]:
    """Read the installed files on this host, never through a symlinked file.

    The ``venv`` component is the documented versioned symlink; the module
    file below it is opened with ``O_NOFOLLOW``.  Two ``python3.*`` trees
    are a doubt (which interpreter the service will use is not known here).
    """
    out: dict[str, str] = {}
    probleme = _verifier_venv(adapter)
    if probleme:
        return out, probleme
    drapeau = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for motif, _ in controles(adapter):
        if "*" in motif:
            trouves = sorted(glob.glob(motif))
            if len(trouves) > 1:
                return out, "%s: %d copies (python3.* ambigu)" % (
                    motif, len(trouves))
            if not trouves:
                continue
            chemin = trouves[0]
        else:
            chemin = motif
        try:
            fd = os.open(chemin, drapeau)
        except FileNotFoundError:
            continue
        except OSError as exc:
            # Un lien symbolique (ELOOP) n'est pas la copie root attendue :
            # douter, plutot que lire une cible hors de /opt.
            return out, "%s illisible (%s)" % (chemin, type(exc).__name__)
        try:
            info = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            return out, "%s illisible (%s)" % (chemin, type(exc).__name__)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return out, "%s n'est pas un fichier" % chemin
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
    for motif, source in controles(adapter):
        trouves = correspondances(motif, actuel)
        ambigu = len(trouves) > 1
        if ambigu:
            probleme = "; ".join(x for x in (
                probleme, "%s: %d copies" % (motif, len(trouves))) if x)
        chemin = trouves[0] if len(trouves) == 1 else None
        trouve = actuel.get(chemin) if chemin else None
        voulu = attendu.get(source)
        if ambigu:
            verdict = "non-concluant"
        elif voulu is None:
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
            # Only a diverging copy can hide a delivered fix; `ok`,
            # `obsolete` and a doubt need no history walk (nor a git call).
            lots, baseline, sans_lot, complets = lots_inactifs(
                repo, sha, source, trouve)
        else:
            lots, baseline, sans_lot, complets = [], None, [], True
        # Keep the concrete path when exactly one copy matched (the usual
        # report); the pattern only names a missing or ambiguous venv file,
        # so no bare `*` is ever presented as a hashed path.
        cle = chemin if chemin is not None else motif
        fichiers[cle] = {
            "source": source,
            "attendu": voulu,
            "installe": trouve,
            "resolu": chemin,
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
    for motif, fiche in fichiers.items():
        if fiche["verdict"] in ("ok", "non-concluant"):
            continue
        if fiche["verdict"] == "obsolete" and fiche["installe"] is None:
            # Rien a retirer : la cible ne porte plus la source et la copie a
            # deja disparu.
            continue
        ligne = "%s: %s (installé %s, attendu %s)" % (
            fiche.get("resolu") or motif, fiche["verdict"],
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
        description="compare /opt/ameesh-vm-adapter with the deployed commit "
                    "(#9623, #9794)")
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
        for motif, _ in controles(adapter):
            if "*" in motif and not MOTIF_SUR.fullmatch(motif):
                # staging.sh passes a glob unquoted to the remote shell: a
                # path with another shell character is refused, not escaped.
                print("controles-vm: chemin de motif non sur: %s" % motif,
                      file=sys.stderr)
                return 2
            print(motif)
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

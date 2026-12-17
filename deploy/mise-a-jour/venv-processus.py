#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#2950/#3311 : attester le venv d'un processus vivant, après une bascule #1969.

Le lanceur `ExecStart` est stable (`venv/bin/ameesh`) : il résout
`venv-courant` au démarrage, si bien qu'un processus déjà lancé garde l'ancien
venv versionné après une bascule. Ni `ExecStart` ni `/proc/PID/exe` seuls ne
prouvent le venv vivant (tous les venv peuvent partager le même
`/usr/bin/python`) : le répertoire de l'`argv[0]` concret, fixé par le lanceur
au démarrage, le prouve. Utilisé par `poste.sh controler` (notify, exécuteurs)
et par `vm.sh controler` (appelé alors sur la cible, où `/proc` est lu).

    venv-processus.py MainPID VENV LIBELLE

`VENV` est le venv stable (celui de `ExecStart`) ; le vivant est sa cible
`venv-courant`, ou `VENV` lui-même avant la première adoption #1969. Aucun
contenu de cmdline/environ ni secret n'est affiché.

#5100 : un exécuteur non dumpable (#5029) cache `/proc/PID/exe` à son propre
utilisateur. Il a publié au démarrage l'identité de son exécutable
(`ameesh.platform.publish_venv_attestation`) ; elle remplace la lecture refusée
si elle vise bien ce processus (PID et heure de démarrage). Absente ou périmée :
code 3, preuve privilégiée requise ; contredite : rouge.
Limite acceptée : un processus du même utilisateur peut falsifier ce fichier ;
controler prouve la santé d'un hôte, ce n'est pas une frontière de sécurité.

#10741 : une mise à jour du paquet système python (unattended-upgrade) remplace
le binaire derrière le lien du venv après le démarrage : `/proc/PID/exe` garde
l'ancien inode, marqué « (deleted) », et samefile échouait alors que le
processus exécute bien le venv installé. Le chemin de l'interpréteur (argv[0]
dans le venv courant) reste la preuve ; un exécutable supprimé dont le chemin
est exactement celui de l'interpréteur est signalé « interpréteur remplacé,
redémarrage au repos dû » sans faire échouer le contrôle. Un autre venv ou un
autre exécutable reste refusé.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import sys
import time


def venv_installe(venv: Path) -> Path:
    """Le venv vivant désigné par un venv stable (#1969)."""
    courant = venv.parent / "venv-courant"
    # Avant la première adoption #1969, venv est encore un vrai venv.
    return (courant if courant.is_symlink() else venv).resolve(strict=True)


def attestation(pid: str) -> dict | None:
    """L'attestation publiée pour `pid`, si ce même utilisateur l'a écrite."""
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    if not os.path.isabs(base):
        base = os.path.expanduser("~/.local/state")
    chemin = os.path.join(base, "ameesh-host", "venv-vivant", pid + ".json")
    try:
        fd = os.open(chemin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, encoding="utf-8") as flux:
        info = os.fstat(flux.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            return None
        try:
            lu = json.load(flux)
        except ValueError:
            return None
    return lu if isinstance(lu, dict) else None


def interpreteur_remplace(proc: Path, interpreteur: Path) -> bool:
    """Le binaire de l'interpréteur a été remplacé après le démarrage (#10741).

    Linux garde l'ancien inode dans `/proc/PID/exe`, marqué « (deleted) »,
    quand le fichier a été désinstallé ou remplacé (mise à jour du paquet
    python). Le venv lancé reste le bon : on n'accepte que si le chemin
    supprimé est exactement celui de l'interpréteur de l'`argv[0]`, déjà
    prouvé dans le venv courant. Un processus d'un autre venv ou d'un autre
    binaire garde un chemin différent et reste refusé.
    """
    try:
        lien = os.readlink(proc / "exe")
        actuel = str(interpreteur.resolve(strict=True))
    except OSError:
        return False
    suffixe = " (deleted)"
    if not lien.endswith(suffixe):
        return False
    return os.path.realpath(lien[:-len(suffixe)]) == actuel


def secondes_demarrage(proc: Path, debut: str) -> float | None:
    """Epoch de démarrage du processus (best effort), pour dater un remplacement."""
    try:
        ticks = int(debut)
        hz = os.sysconf("SC_CLK_TCK")
        if ticks < 0 or hz <= 0:
            return None
        boot = getattr(time, "CLOCK_BOOTTIME", None)
        if boot is not None:
            return time.time() - time.clock_gettime(boot) + ticks / float(hz)
        btime = None
        for ligne in Path("/proc/stat").read_text().splitlines():
            if ligne.startswith("btime "):
                btime = int(ligne.split()[1])
                break
        return None if btime is None else btime + ticks / float(hz)
    except (OSError, ValueError):
        return None


def verifier_attestation(pid: str, proc: Path, interpreteur: Path) -> str:
    """Remplace `samefile` quand le noyau refuse `/proc/PID/exe` (#5100)."""
    lu = attestation(pid)
    # Après le dernier « ) » du comm, le 20e champ est le 22e de stat(5).
    debut = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    if not lu or lu.get("pid") != int(pid) or lu.get("start_ticks") != debut:
        raise PermissionError("attestation absente ou périmée")
    reel = interpreteur.stat()
    if (lu.get("exe_dev"), lu.get("exe_ino")) == (reel.st_dev, reel.st_ino):
        return "ok"
    chemin = lu.get("exe_path")
    if not isinstance(chemin, str) or not chemin:
        # Attestation d'un format antérieur : impossible de la relier à un
        # remplacement sans la preuve privilégiée (qui lit /proc/PID/exe).
        raise PermissionError(
            "attestation sans chemin d'exécutable ; preuve privilégiée requise")
    try:
        actuel = str(interpreteur.resolve(strict=True))
    except OSError:
        actuel = ""
    demarrage = secondes_demarrage(proc, debut)
    if (actuel and os.path.realpath(chemin) == actuel
            and demarrage is not None
            and reel.st_ctime > demarrage + 0.05):
        return "interpreteur-remplace"
    raise ValueError("l'exécutable attesté ne correspond pas à son interpréteur")


def verifier(pid: str, venv: Path) -> str:
    if not pid.isascii() or not pid.isdecimal() or int(pid) <= 0:
        raise ValueError("MainPID absent ou invalide")
    cible = venv_installe(venv)
    proc = Path("/proc") / pid
    argv = (proc / "cmdline").read_bytes().split(b"\0")
    if not argv or not argv[0]:
        raise ValueError("cmdline vide")
    interpreteur = Path(os.fsdecode(argv[0]))
    # Ne pas résoudre le binaire entier : tous les venv peuvent avoir le même
    # /proc/PID/exe (/usr/bin/python). Le répertoire de l'argv[0] concret est
    # celui fixé par le lanceur #1969 au démarrage du processus.
    if (not interpreteur.is_absolute()
            or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", interpreteur.name)
            or interpreteur.parent.resolve(strict=True) != cible / "bin"):
        raise ValueError("le processus vivant n'exécute pas le venv courant")
    try:
        meme = (proc / "exe").samefile(interpreteur)
    except PermissionError:
        return verifier_attestation(pid, proc, interpreteur)
    if not meme:
        if interpreteur_remplace(proc, interpreteur):
            return "interpreteur-remplace"
        raise ValueError("l'exécutable vivant ne correspond pas à son interpréteur")
    return "ok"


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: venv-processus.py MainPID VENV LIBELLE", file=sys.stderr)
        return 2
    pid, venv, libelle = argv
    try:
        etat = verifier(pid, Path(venv))
    except PermissionError:
        # #5094 : demander une preuve privilégiée, sans accepter le processus
        # sur sa seule cmdline et sans désactiver son durcissement #5029.
        print("%s : accès /proc refusé ; preuve privilégiée requise" % libelle,
              file=sys.stderr)
        return 3
    except (OSError, ValueError, RuntimeError):
        # Aucun contenu de cmdline/environ ni secret n'est affiché.
        print("%s : venv courant non prouvé pour le MainPID vivant ; "
              "redémarrer son unité puis relancer controler" % libelle,
              file=sys.stderr)
        return 1
    print("%s : MainPID vivant sur le venv courant" % libelle)
    if etat == "interpreteur-remplace":
        print("%s : interpréteur remplacé, redémarrage au repos dû "
              "(le binaire système de l'interpréteur a changé après le "
              "démarrage du processus ; le venv courant reste prouvé)" % libelle)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

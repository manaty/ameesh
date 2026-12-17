# SPDX-License-Identifier: AGPL-3.0-only
"""#10748 : redémarrage au repos d'un exécuteur à l'interpréteur remplacé.

Depuis #10741, le préflight voit un exécutable « (deleted) » avec le bon venv
et le signale seulement (« interpréteur remplacé, redémarrage au repos dû »).
Ici l'exécuteur planifie lui-même ce redémarrage : il constate le remplacement
sur `/proc/self/exe` deux fois de suite, cesse toute nouvelle réclamation et
tout nouveau tour, attend qu'il n'y ait plus aucun worker, aucun travail de
fond, aucun enfant direct — deux relevés au repos —, puis prend un verrou
d'hôte (un seul runner redémarre à la fois sur l'hôte), hérite ce verrou à
travers l'`os.execv` de `runner._restart_with_installed_code`, et la nouvelle
image le rend après avoir constaté que l'interpréteur est sain. Chaque étape
laisse une trace JSONL dans le dossier d'état de l'hôte (`state_dir`, partagé
par tous les runners de la machine) : `demande`, `attente-verrou`,
`redemarrage`, `reprise-saine`, `reprise-encore-remplacee`, `annule`.

Un interpréteur remplacé au démarrage ne touche pas les tours en cours : le
redémarrage attend le repos, comme le drainage et L790.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import stat
import sys
import time

from .platform import NotAvailable, process

#: variable d'environnement qui transporte le descripteur du verrou d'hôte
#: à travers l'`exec` (les descripteurs sont sinon fermés par l'`exec`)
LOCK_ENV = "AMEESH_INTERPRETEUR_REMPLACEMENT_LOCK_FD"
#: nom du verrou d'hôte et du journal de trace, dans `state_dir`
LOCK_NAME = "interpreteur-remplace.lock"
TRACE_NAME = "interpreteur-remplace.jsonl"
#: écart minimal entre les deux relevés qui confirment un état (secondes)
RELEVE_ECART_S = 1.0


def chemin_supprime(lien: str) -> str:
    """Le chemin visé par un lien `/proc/.../exe` marqué « (deleted) », sinon ""."""
    suffixe = " (deleted)"
    if lien.endswith(suffixe) and len(lien) > len(suffixe):
        return lien[:-len(suffixe)]
    return ""


def exe_courant() -> str:
    """Le chemin de l'exécutable courante (sans le suffixe « (deleted) »)."""
    try:
        lien = os.readlink(os.path.join(process.PROC, "self", "exe"))
    except OSError:
        return ""
    return chemin_supprime(lien) or lien


def analyse_lien(lien: str, executable: str | None = None) -> str:
    """Le chemin remplacé si `lien` prouve que l'interpréteur lancé a changé.

    Le lien `/proc/self/exe` porte « (deleted) » et son chemin (suffixe ôté)
    est exactement `realpath(sys.executable)` : c'est le même interpréteur,
    remplacé sous le processus. Un exécutable neuf doit exister, être un
    fichier régulier exécutable ; sinon rien n'est confirmé."""
    supprime = chemin_supprime(lien)
    if not supprime:
        return ""
    exe = sys.executable if executable is None else executable
    if not exe:
        return ""
    actuel = os.path.realpath(supprime)
    if actuel != os.path.realpath(exe):
        return ""
    try:
        info = os.stat(actuel)
    except OSError:
        return ""
    if not stat.S_ISREG(info.st_mode) or not os.access(actuel, os.X_OK):
        return ""
    return actuel


def interpreteur_remplace(proc: str | None = None,
                          executable: str | None = None) -> str:
    """Le chemin remplacé de l'interpréteur de CE processus, ou ""."""
    base = str(process.PROC if proc is None else proc)
    try:
        lien = os.readlink(os.path.join(base, "self", "exe"))
    except OSError:
        return ""
    return analyse_lien(lien, executable)


def enfants_actifs(pid: int | None = None) -> list[int] | None:
    """PIDs des enfants directs vivants (zombies exclus), None si l'OS ne dit pas."""
    cible = os.getpid() if pid is None else int(pid)
    try:
        enfants = process.children(cible)
    except NotAvailable:
        return None
    return sorted(enfant["pid"] for enfant in enfants
                  if not enfant.get("zombie"))


class Releve:
    """Deux relevés positifs espacés confirment un état ; un seul ne suffit pas.

    Un relevé négatif remet le compteur à zéro : deux observations positives
    doivent être séparées par au moins `ecart` secondes (monotone). Une fois
    confirmé, l'état reste vrai tant que les relevés restent positifs."""

    def __init__(self, ecart: float = RELEVE_ECART_S, horloge=None) -> None:
        self.ecart = max(0.0, float(ecart))
        self.horloge = time.monotonic if horloge is None else horloge
        self.depuis: float | None = None
        self.nombre = 0

    def reinitialiser(self) -> None:
        self.depuis = None
        self.nombre = 0

    def observer(self, etat: bool) -> bool:
        if not etat:
            self.reinitialiser()
            return False
        maintenant = self.horloge()
        if self.depuis is None:
            self.depuis = maintenant
            self.nombre = 1
            return False
        if self.nombre < 2:
            if maintenant - self.depuis < self.ecart:
                return False
            self.nombre = 2
        return True


def _chemin(state_dir: str, nom: str) -> str:
    return os.path.join(state_dir, nom)


def tracer(state_dir: str, evenement: str, **champs) -> None:
    """Ajoute une ligne JSONL au journal de trace de l'hôte, sans jamais lever."""
    if not state_dir:
        return
    enregistrement = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "evenement": evenement,
        "pid": os.getpid(),
    }
    enregistrement.update(champs)
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        ligne = json.dumps(enregistrement, ensure_ascii=False,
                           sort_keys=True).encode("utf-8") + b"\n"
        fd = os.open(_chemin(state_dir, TRACE_NAME),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, ligne)
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        pass


def acquerir_verrou(state_dir: str) -> int | None:
    """Prend le verrou d'hôte non bloquant ; None si un autre runner le tient."""
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    chemin = _chemin(state_dir, LOCK_NAME)
    fd = os.open(chemin, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    os.set_inheritable(fd, False)
    return fd


def heriter_verrou(fd: int) -> None:
    """Arme l'héritage du verrou par l'`exec` qui suit."""
    os.set_inheritable(fd, True)
    os.environ[LOCK_ENV] = str(fd)


def desarmer_heritage() -> None:
    """Retire le marqueur d'environnement (avant un `exec` abandonné)."""
    os.environ.pop(LOCK_ENV, None)


def liberer_verrou(fd: int | None) -> None:
    """Rend le verrou d'hôte et ferme son descripteur."""
    if fd is None or fd < 0:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def confirmer_reprise(state_dir: str, host: str = "",
                      runner_id: str = "") -> str:
    """Au démarrage de l'image neuve : valide le verrou hérité et le rend.

    Rend l'état constaté (`reprise-saine` ou `reprise-encore-remplacee`), ou ""
    si aucun verrou hérité n'était armé (démarrage ordinaire). Un descripteur
    hérité dont l'inode n'est pas le verrou de l'hôte n'est ni déverrouillé ni
    fermé : seul le nôtre est rendu."""
    brut = os.environ.pop(LOCK_ENV, None)
    if not brut:
        return ""
    try:
        fd = int(brut)
    except (TypeError, ValueError):
        return ""
    if fd < 0:
        return ""
    try:
        verrou = os.stat(_chemin(state_dir, LOCK_NAME))
        herite = os.fstat(fd)
    except OSError:
        return ""
    if (verrou.st_dev, verrou.st_ino) != (herite.st_dev, herite.st_ino):
        return ""
    try:
        remplace = interpreteur_remplace()
        etat = "reprise-saine" if not remplace else "reprise-encore-remplacee"
        tracer(state_dir, etat, host=host, runner_id=runner_id,
               exe=exe_courant())
        return etat
    finally:
        liberer_verrou(fd)

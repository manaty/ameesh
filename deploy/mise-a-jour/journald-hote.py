#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#11363: cap the systemd journal on an agent host.

Run as root by ``vm.sh agents installer`` (the existing root deployment path)
with no argument, no environment and no stdin. It installs a root:root 0644
drop-in ``/etc/systemd/journald.conf.d/ameesh-journald.conf`` with
``Storage=persistent`` and ``SystemMaxUse=1G``, checks the **effective**
configuration printed by ``systemd-analyze cat-config`` (a later drop-in may
override it, including a stricter cap such as 128M on AG3), restarts
``systemd-journald`` when the drop-in changed, flushes runtime journals and
vacuums archived files to the cap. Another drop-in is never modified. A
non-compliant effective configuration is refused; an unchanged drop-in with a
compliant configuration skips the restart; a validation or restart failure
restores the previous bytes so the host keeps its former configuration.
Output is a single bounded line; no journal content or secret is printed.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

ROOT = Path('/')
DROPIN_DIR = Path('etc/systemd/journald.conf.d')
DROPIN = DROPIN_DIR / 'ameesh-journald.conf'
CAP = '1G'
CAP_OCTETS = 1024 ** 3
UNITES = {'': 1, 'K': 1024, 'M': 1024 ** 2, 'G': 1024 ** 3,
          'T': 1024 ** 4, 'P': 1024 ** 5, 'E': 1024 ** 6}
TAILLE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE]?)', re.IGNORECASE)
CONTENU = (
    b"# #11363 : plafond du journal systemd sur un hote d'agents.\n"
    b"# Pose par vm.sh agents installer ; ne pas modifier a la main.\n"
    b"[Journal]\n"
    b"Storage=persistent\n"
    b"SystemMaxUse=" + CAP.encode('ascii') + b"\n"
)
TAILLE_MAX = 4096
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'LC_ALL': 'C'}


class Refus(ValueError):
    """Bounded refusal; nothing sensitive is printed."""


def trusted(path, *, directory=False):
    """All components must be real root-owned, non-writable-by-agent paths."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise Refus('absolute installed path required')
    for parent in reversed(path.parents):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022):
            raise Refus('unsafe installed parent')
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022
            or (not directory and info.st_nlink != 1)):
        raise Refus('unsafe installed path')
    return path


def run(argv, *, timeout=60):
    """Run one fixed command with a scrubbed environment; hide its output."""
    result = subprocess.run([str(a) for a in argv], cwd='/', env=ENV,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout,
                            check=False)
    if result.returncode:
        raise Refus('commande systeme en echec: '
                    + Path(str(argv[0])).name)
    return result.stdout


def effective_journald(sortie):
    """Effective [Journal] values from `cat-config`, in read order (last wins)."""
    section = None
    valeurs = {}
    for ligne in sortie.decode('utf-8', 'replace').splitlines():
        ligne = ligne.strip()
        if not ligne or ligne[0] in '#;':
            continue
        if ligne.startswith('[') and ligne.endswith(']'):
            section = ligne[1:-1].strip()
            continue
        if section != 'Journal' or '=' not in ligne:
            continue
        cle, valeur = ligne.split('=', 1)
        cle = cle.strip()
        if cle not in ('Storage', 'SystemMaxUse'):
            continue
        valeur = valeur.strip()
        if len(valeur) >= 2 and valeur[0] == valeur[-1] and valeur[0] in '"\'':
            valeur = valeur[1:-1]
        valeurs[cle] = valeur
    return valeurs


def verifier_effectif(sortie):
    """Refuse unless the merged configuration keeps Storage=persistent and
    SystemMaxUse at or below 1G; a later drop-in may override our own."""
    valeurs = effective_journald(sortie)
    if valeurs.get('Storage', '').lower() != 'persistent':
        raise Refus('Storage effectif non persistant')
    taille = valeurs.get('SystemMaxUse', '')
    if len(taille) > 64:
        raise Refus('SystemMaxUse effectif illisible')
    mesure = TAILLE.fullmatch(taille)
    if mesure is None:
        raise Refus('SystemMaxUse effectif absent ou illisible')
    octets = float(mesure.group(1)) * UNITES[mesure.group(2).upper()]
    if not (0 < octets <= CAP_OCTETS):
        raise Refus('SystemMaxUse effectif hors plafond')


def _fsync_dossier(dossier):
    fd = os.open(dossier, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _lire_existant(path):
    """(bytes, mode) of the trusted drop-in, or None when absent."""
    if not os.path.lexists(path):
        return None
    trusted(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > TAILLE_MAX):
        raise Refus('drop-in existant invalide')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as flux:
        info = os.fstat(flux.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size > TAILLE_MAX):
            raise Refus('drop-in existant invalide')
        data = flux.read(TAILLE_MAX + 1)
    if len(data) > TAILLE_MAX:
        raise Refus('drop-in existant trop grand')
    return data, stat.S_IMODE(info.st_mode)


def _ecrire_atomique(path, data, mode=0o644):
    dossier = path.parent
    fd, temporaire = tempfile.mkstemp(prefix='.ameesh-journald-',
                                      dir=str(dossier))
    try:
        with os.fdopen(fd, 'wb') as flux:
            flux.write(data)
            flux.flush()
            os.fsync(flux.fileno())
        os.chmod(temporaire, mode)
        os.replace(temporaire, path)
    except BaseException:
        try:
            os.unlink(temporaire)
        except OSError:
            pass
        raise
    _fsync_dossier(dossier)


def _preparer_dossier(racine):
    racine = Path(racine)
    dossier = racine / DROPIN_DIR
    parent = dossier.parent
    trusted(parent, directory=True)
    if os.path.lexists(dossier):
        trusted(dossier, directory=True)
    else:
        os.mkdir(dossier, 0o755)
        trusted(dossier, directory=True)
        _fsync_dossier(parent)
    return dossier


def _restaurer(cible, existant):
    if existant is None:
        try:
            cible.unlink()
        except FileNotFoundError:
            return
        _fsync_dossier(cible.parent)
    else:
        _ecrire_atomique(cible, existant[0], existant[1])


def installer(racine=ROOT):
    """Install, validate the effective config and apply the journal cap."""
    dossier = _preparer_dossier(racine)
    cible = dossier / DROPIN.name
    existant = _lire_existant(cible)
    inchange = (existant is not None and existant[0] == CONTENU
                and existant[1] == 0o644)
    if not inchange:
        _ecrire_atomique(cible, CONTENU, 0o644)
        try:
            verifier_effectif(run(['/usr/bin/systemd-analyze', 'cat-config',
                                   'systemd/journald.conf'], timeout=30))
            run(['/usr/bin/systemctl', 'restart',
                 'systemd-journald.service'], timeout=60)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            _restaurer(cible, existant)
            if isinstance(exc, Refus):
                raise
            raise Refus('validation ou redemarrage journald en echec') from None
    else:
        verifier_effectif(run(['/usr/bin/systemd-analyze', 'cat-config',
                               'systemd/journald.conf'], timeout=30))
    run(['/usr/bin/journalctl', '--flush'], timeout=30)
    run(['/usr/bin/journalctl', '--vacuum-size=' + CAP], timeout=60)
    return 'deja-conforme' if inchange else 'installe'


def main():
    try:
        if len(sys.argv) != 1:
            raise Refus('aucun argument attendu')
        if os.getuid() != 0 or os.geteuid() != 0:
            raise Refus('root requis')
        os.umask(0o022)
        os.chdir('/')
        etat = installer()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, Refus) else type(exc).__name__
        print('journald refuse: ' + detail, file=sys.stderr)
        return 1
    print('journald ' + etat)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

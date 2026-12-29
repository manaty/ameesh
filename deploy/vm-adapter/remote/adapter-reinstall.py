#!/usr/bin/python3 -I
# SPDX-License-Identifier: AGPL-3.0-only
"""#7570: R3, install only a forge-verified release.

No caller configuration, environment, paths, Git checkout or stdin is used.
Install this file root:root 0755 as /usr/local/sbin/ameesh-vm-adapter-reinstall.
The bureau checks staging separately as described in R3.md.
"""
from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

BASE = Path('/opt/ameesh-vm-adapter')
UNIT = Path('/etc/systemd/system/ameesh-vm-adapter.service')
SELF = Path('/usr/local/sbin/ameesh-vm-adapter-reinstall')
ORIGIN = 'https://github.com/manaty/ameesh.git'
# #10401: R3 renewed by owner decision #254462 a until the end of 2027-01-31 UTC.
EXPIRES = dt.datetime(2027, 2, 1, tzinfo=dt.timezone.utc)
TAG = re.compile(r'v(?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/root',
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
       'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1',
       'PYTHONDONTWRITEBYTECODE': '1'}
# #11156: accepted service accounts; `agent` stays until the controller switches.
OPERATOR_ACCOUNTS = (b'agent', b'ameesh-vmadapter')
TIMER = 'ameesh-vm-adapter.timer'
SERVICE = 'ameesh-vm-adapter.service'
MAX_JSON = 1024 * 1024
MAX_ARCHIVE = 128 * 1024 * 1024
# #11363: prune old versioned trees after a successful switch; never remove a
# version still named by a live process (#11174).
PROC = Path('/proc')
VERSION_DIR = re.compile(r'(?:src|venv)-[0-9a-f]{12}\Z')
LINK_DIR = re.compile(r'venv-[0-9a-f]{12}\Z')


class Refused(ValueError):
    pass


@contextmanager
def phase(name):
    """Report bounded timings without exposing command output or credentials."""
    start = time.monotonic()
    try:
        yield
    finally:
        print('R3 phase %s duration_s=%.3f' % (name, time.monotonic() - start),
              flush=True)


def trusted(path, *, directory=False):
    """All components must be real root-owned, non-writable-by-agent paths."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise Refused('absolute installed path required')
    for parent in reversed(path.parents):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022):
            raise Refused('unsafe installed parent')
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or (not directory and info.st_nlink != 1)):
        raise Refused('unsafe installed path')
    return path


def read_file(path, limit=MAX_JSON):
    trusted(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > limit):
            raise Refused('unsafe installed file')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refused('installed file too large')
        return data


def request(args, now):
    if len(args) != 1 or len(args[0]) > 64 or not TAG.fullmatch(args[0]):
        raise Refused('one release tag vX.Y.Z required')
    if now >= EXPIRES:
        raise Refused('R3 expired after 2027-01-31 UTC')
    return args[0]


def run(argv, *, cwd=BASE, stdout=subprocess.PIPE, timeout=600):
    # Never execute a shell or import from the invoking user's cwd/environment.
    result = subprocess.run([str(a) for a in argv], cwd=cwd, env=ENV,
                            stdin=subprocess.DEVNULL, stdout=stdout,
                            stderr=subprocess.PIPE, timeout=timeout, check=False)
    if result.returncode:
        # Child stderr may include package/network credentials: do not echo it.
        raise Refused('fixed installation command failed: ' + Path(str(argv[0])).name)
    return result.stdout


def idle():
    for unit in (TIMER, SERVICE):
        state = run(['/usr/bin/systemctl', 'show', '--property=ActiveState',
                     '--value', unit], timeout=15)
        allowed = (b'inactive', b'failed') if unit == SERVICE else (b'inactive',)
        if state.strip() not in allowed:
            raise Refused('adapter timer and service must be inactive')


def unpack(archive, destination):
    """Extract Git regular files only: no links, devices, traversal or modes."""
    with tarfile.open(archive, 'r:') as stream:
        members = []
        total = 0
        for item in stream:
            members.append(item)
            path = PurePosixPath(item.name)
            total += item.size
            if (not path.parts or path.is_absolute() or '..' in path.parts
                    or not (item.isdir() or item.isfile()) or total > MAX_ARCHIVE
                    or len(members) > 50000):
                raise Refused('unsafe release archive')
        for item in members:
            target = destination / item.name
            if item.isdir():
                target.mkdir(mode=0o755, parents=True, exist_ok=True)
            else:
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                # Exclusive create also rejects duplicate archive entries.
                with stream.extractfile(item) as source, target.open('xb') as out:
                    shutil.copyfileobj(source, out)
                target.chmod(0o755 if item.mode & 0o111 else 0o644)


def fetch(tag, work):
    repo = work / 'repository.git'
    run(['/usr/bin/git', '-c', 'init.templateDir=', 'init', '--bare', repo], cwd=work)
    git = ['/usr/bin/git', '--git-dir=' + str(repo), '-c', 'core.hooksPath=/dev/null']
    run(git + ['fetch', '--no-tags', ORIGIN,
               'refs/tags/' + tag + ':refs/tags/' + tag,
               'refs/heads/main:refs/remotes/origin/main'], cwd=work)
    sha = run(git + ['rev-parse', '--verify', 'refs/tags/' + tag + '^{commit}'],
              cwd=work).decode().strip()
    if not SHA.fullmatch(sha):
        raise Refused('full release commit required')
    run(git + ['merge-base', '--is-ancestor', sha, 'refs/remotes/origin/main'], cwd=work)
    message = run(git + ['show', '-s', '--format=%B', sha], cwd=work).decode()
    version = tag[1:]
    if ('ameesh-release: ' + version) not in message.splitlines():
        raise Refused('tag is not a release engine commit')
    metadata = run(git + ['show', sha + ':pyproject.toml'], cwd=work).decode()
    project = re.search(r'(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)', metadata)
    if not project or not re.search(r'^version\s*=\s*"' + re.escape(version) + r'"\s*$',
                                    project[1], re.MULTILINE):
        raise Refused('package version differs from release tag')
    run(git + ['cat-file', '-e', sha + ':docs/versions/' + version + '.md'], cwd=work)
    return sha, git


def extract(sha, git, source, work):
    archive = work / 'source.tar'
    with archive.open('xb') as stream:
        run(git + ['archive', '--format=tar', sha], cwd=work, stdout=stream)
    if archive.stat().st_size > MAX_ARCHIVE:
        raise Refused('release archive too large')
    unpack(archive, source)


def check_unit(source):
    template = (source / 'deploy/vm-adapter/ameesh-vm-adapter.service').read_bytes()
    marker = b'User=REPLACE_WITH_EXISTING_OPERATOR_ACCOUNT'
    installed = read_file(UNIT)
    # #11156: the adapter moves from the shared `agent` UID to its own account.
    if template.count(marker) != 1 or not any(
            installed == template.replace(marker, b'User=' + account)
            for account in OPERATOR_ACCOUNTS):
        raise Refused('installed service differs from release (except User=)')
    run(['/usr/bin/systemd-analyze', 'verify', UNIT], timeout=30)


def build(source, venv):
    run(['/usr/bin/python3', '-I', '-m', 'venv', venv])
    run([venv / 'bin/python', '-I', '-m', 'pip', '--isolated',
         '--disable-pip-version-check', '--no-cache-dir', 'install',
         '--only-binary=:all:', '--index-url', 'https://pypi.org/simple', source])
    run([venv / 'bin/python', '-I', '-c', 'import ameesh.vm_adapter'])
    # Make the root-built artifacts readable/executable by the service account.
    for folder, dirs, files in os.walk(venv):
        Path(folder).chmod(0o755)
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink():
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)


def previous_venv():
    link = BASE / 'venv'
    if not link.is_symlink():
        raise Refused('existing venv must be a versioned symlink')
    target = link.resolve(strict=True)
    if target.parent != BASE or not re.fullmatch(r'venv-[0-9a-f]{12}', target.name):
        raise Refused('existing venv outside enrolled installation')
    trusted(target, directory=True)
    return target


def no_downgrade(tag, previous):
    # Read metadata as data: never start Python or load .pth from the old venv.
    candidates = list(previous.glob('lib/python3.*/site-packages/ameesh-*.dist-info/METADATA'))
    if len(candidates) != 1:
        raise Refused('one installed ameesh METADATA required')
    metadata = read_file(candidates[0]).decode('utf-8')
    # Headers end at the first blank line; descriptions are not metadata.
    headers = []
    for line in metadata.splitlines():
        if not line:
            break
        headers.append(line)
    versions = [line[len('Version: '):] for line in headers
                if line.lower().startswith('version:')]
    if len(versions) != 1 or not TAG.fullmatch('v' + versions[0]):
        raise Refused('one installed package version X.Y.Z required')
    version = versions[0]
    installed = tuple(map(int, version.split('.')))
    requested = tuple(map(int, tag[1:].split('.')))
    if requested < installed:
        raise Refused('release downgrade refused')


def point(link, target, work):
    try:
        info = Path(target).lstat()
    except OSError:
        raise Refused('version target absent or not a directory') from None
    if not stat.S_ISDIR(info.st_mode):
        raise Refused('version target absent or not a directory')
    temporary = work / link.name
    temporary.symlink_to(target.name)
    os.replace(temporary, link)
    fd = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ajouter_chemin(chemins, texte):
    if not texte or not os.path.isabs(texte):
        return
    chemin = os.path.normpath(texte)
    chemins.add(chemin)
    try:
        chemins.add(os.path.realpath(chemin))
    except OSError:
        pass


def _processus(proc=PROC):
    """Chemins absolus nommés par les processus vivants, ou None si illisible.

    Root lit /proc directement : aucune preuve fournie par un agent n'est lue.
    Un processus illisible, une cmdline vide de noyau/zombie ou une course de
    sortie sont traités comme dans #11174 : dans le doute, le ménage s'abstient.
    """
    try:
        entrees = os.listdir(proc)
    except OSError:
        return None
    chemins = set()
    for pid in entrees:
        if not pid.isdigit():
            continue
        dossier = Path(proc) / pid
        try:
            brut = (dossier / 'cmdline').read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
        if not brut.strip(b'\0'):
            continue
        for argument in brut.split(b'\0'):
            _ajouter_chemin(chemins, os.fsdecode(argument))
        for nom in ('cwd', 'exe'):
            try:
                cible = os.readlink(dossier / nom)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                return None
            if cible.endswith(' (deleted)'):
                cible = cible[:-len(' (deleted)')]
            _ajouter_chemin(chemins, cible)
        try:
            with open(dossier / 'maps', 'rb') as flux:
                for ligne in flux:
                    champs = ligne.rstrip(b'\n').split(None, 5)
                    if len(champs) < 6:
                        continue
                    chemin = champs[5].decode('utf-8', 'surrogateescape').strip()
                    if chemin.endswith(' (deleted)'):
                        chemin = chemin[:-len(' (deleted)')]
                    _ajouter_chemin(chemins, chemin)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
    return chemins


def _sous(chemin, prefixe):
    return chemin == prefixe or chemin.startswith(prefixe + os.sep)


def _reference_version(chemins, base, suffixe):
    for genre in ('src', 'venv'):
        prefixe = os.path.normpath(str(base / (genre + '-' + suffixe)))
        if any(_sous(chemin, prefixe) for chemin in chemins):
            return True
    return False


def _reference_lien_stable(chemins, base):
    for nom in ('venv', 'venv-previous'):
        prefixe = os.path.normpath(str(base / nom))
        if any(_sous(chemin, prefixe) for chemin in chemins):
            return True
    return False


def _cible_valide(base, lien):
    chemin = base / lien
    if not chemin.is_symlink():
        raise Refused('lien de version absent')
    cible = chemin.resolve(strict=True)
    if cible.parent != base or not LINK_DIR.fullmatch(cible.name):
        raise Refused('lien de version hors installation')
    return cible


def _verrou_autre(base):
    """Prend le verrou de l'autre outil (rattrapage) sans attendre.

    Rend (fd, None) ou (None, probleme) : une installation en cours ou un
    verrou illisible interdit le ménage.
    """
    chemin = base / '.catchup.lock'
    try:
        fd = os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_NONBLOCK, 0o600)
    except OSError:
        return None, 'verrou de rattrapage illisible; aucun menage'
    try:
        trusted(chemin)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None, 'autre installation en cours; aucun menage'
    except (OSError, Refused):
        os.close(fd)
        return None, 'verrou de rattrapage illisible; aucun menage'
    return fd, None


def _nettoyer(base, proc=PROC):
    """Retire les versions autres que la courante et la précédente.

    La courante est la cible du lien ``venv``, la précédente celle de
    ``venv-previous`` ; chacune garde sa paire ``src-<sha12>`` et
    ``venv-<sha12>``. Un processus vivant qui nomme un lien stable ``venv`` ou
    ``venv-previous``, ou un /proc illisible, laisse tout en place : on ne peut
    pas prouver quelle version il sert (#11174). Rend un compte rendu borné ;
    ne lève pas.
    """
    base = Path(base)
    rapport = {'retires': [], 'conserves': [], 'erreurs': [], 'probleme': None}
    verrou, probleme = _verrou_autre(base)
    if probleme:
        rapport['probleme'] = probleme
        return rapport
    try:
        liens = {}
        try:
            for lien in ('venv', 'venv-previous'):
                chemin = base / lien
                if lien == 'venv-previous' and not os.path.lexists(chemin):
                    liens[lien] = None
                    continue
                liens[lien] = _cible_valide(base, lien)
        except (OSError, Refused) as exc:
            rapport['probleme'] = ('lien de version illisible (%s)'
                                   % (str(exc) if isinstance(exc, Refused)
                                      else type(exc).__name__))
            return rapport
        gardees = set()
        for cible in liens.values():
            if cible is None:
                continue
            suffixe = cible.name.split('-', 1)[1]
            gardees.update(('src-' + suffixe, 'venv-' + suffixe))
        chemins = _processus(proc)
        if chemins is None:
            rapport['probleme'] = 'processus vivants illisibles; aucun menage'
            return rapport
        if _reference_lien_stable(chemins, base):
            rapport['probleme'] = ('lien stable utilise par un processus vivant; '
                                   'aucun menage')
            return rapport
        try:
            noms = sorted(os.listdir(base))
        except OSError:
            rapport['probleme'] = 'contenu de %s illisible; aucun menage' % base
            return rapport
        for nom in noms:
            if not VERSION_DIR.fullmatch(nom) or nom in gardees:
                continue
            suffixe = nom.split('-', 1)[1]
            if _reference_version(chemins, base, suffixe):
                rapport['conserves'].append(nom)
                continue
            chemin = base / nom
            if not os.path.lexists(chemin):
                continue
            try:
                for lien, attendu in liens.items():
                    actuel = ((base / lien).resolve(strict=True)
                              if os.path.lexists(base / lien) else None)
                    if actuel != attendu:
                        raise Refused('lien %s change pendant le menage' % lien)
                trusted(chemin, directory=True)
                if not stat.S_ISDIR(chemin.lstat().st_mode):
                    raise Refused('repertoire attendu')
            except (OSError, Refused):
                rapport['erreurs'].append(nom)
                continue
            try:
                shutil.rmtree(chemin)
            except OSError:
                rapport['erreurs'].append(nom)
            else:
                rapport['retires'].append(nom)
        return rapport
    finally:
        os.close(verrou)


def menage(base=None, proc=PROC):
    """Ménage de fin d'installation : ne fait jamais échouer celle-ci."""
    try:
        return _nettoyer(BASE if base is None else base, proc)
    except Exception:
        return {'retires': [], 'conserves': [], 'erreurs': [],
                'probleme': 'menage impossible'}


def install(tag):
    trusted(BASE, directory=True)
    lock = BASE / '.r3.lock'
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        trusted(lock)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        idle()
        previous = previous_venv()
        no_downgrade(tag, previous)
        with tempfile.TemporaryDirectory(prefix='.r3-', dir=BASE) as directory:
            work = Path(directory)
            with phase('fetch'):
                sha, git = fetch(tag, work)
            print('R3 resolved %s %s' % (tag, sha), flush=True)
            source, venv = BASE / ('src-' + sha[:12]), BASE / ('venv-' + sha[:12])
            if os.path.lexists(source) or os.path.lexists(venv):
                raise Refused('versioned destination already exists; root inspection required')
            source.mkdir(mode=0o755)
            switched = False
            try:
                with phase('extract'):
                    extract(sha, git, source, work)
                with phase('check_unit'):
                    check_unit(source)
                with phase('build'):
                    build(source, venv)
                # Expiry/timer can change during a long network/build operation.
                request([tag], dt.datetime.now(dt.timezone.utc))
                idle()
                if previous_venv() != previous:
                    raise Refused('current venv changed during installation')
                no_downgrade(tag, previous)
                with phase('switch'):
                    point(BASE / 'venv-previous', previous, work)
                    point(BASE / 'venv', venv, work)
                switched = True
                with phase('cleanup'):
                    rapport = menage(BASE, PROC)
                print('R3 installed %s %s; previous=%s; timer left inactive; '
                      'cleanup removed=%d kept=%d problems=%d' %
                      (tag, sha, previous.name, len(rapport['retires']),
                       len(rapport['conserves']), len(rapport['erreurs'])
                       + (1 if rapport['probleme'] else 0)))
            finally:
                if not switched:
                    # Do not remove a target if the atomic switch succeeded but
                    # a subsequent fsync/output operation failed.
                    if (BASE / 'venv').resolve() != venv:
                        shutil.rmtree(source)
                        if venv.exists():
                            shutil.rmtree(venv)
    finally:
        os.close(fd)


def main(args=None):
    try:
        tag = request(sys.argv[1:] if args is None else args, dt.datetime.now(dt.timezone.utc))
        if os.getuid() != 0 or os.geteuid() != 0:
            raise Refused('R3 requires root')
        trusted(SELF)
        os.umask(0o022)
        os.chdir('/')
        install(tag)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        # No child stderr, secret/config content, stack trace or caller env.
        print('R3 refused: ' + (str(exc) if isinstance(exc, Refused) else type(exc).__name__), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

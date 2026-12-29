#!/usr/bin/python3 -I
# SPDX-License-Identifier: AGPL-3.0-only
"""#9837: root catch-up of the VM adapter runtime from a staging release.

Every staging deploys a commit to the agent VMs, but the root copy of the VM
adapter (``/opt/ameesh-vm-adapter``) used to follow only through a manual
office gesture.  This helper is that gesture, bounded and idempotent: the
staging sequence calls it over its existing root SSH channel once per host,
only for a stale copy.  The deployed commit is either a release tag or an
untagged green head on the protected ``main`` branch (staging outside a
release slot).  The helper verifies that anchor itself against the protected
forge, refuses any downgrade, installs the runtime, the fixed root files and
the target venv, and publishes a health receipt.

Install this file root:root 0755 as
``/usr/local/sbin/ameesh-vm-adapter-catchup``.  It takes two arguments in
either form::

    ameesh-vm-adapter-catchup vX.Y.Z <full-deployed-commit>
    ameesh-vm-adapter-catchup --staging <full-deployed-commit>

The caller's environment, stdin, current directory, checkout and paths are
never used.  In the release form the tag must resolve to the given full
commit, and that commit must be an ancestor of the forge's ``main``, carry
the release engine marker, match ``[project] version`` and have its release
notes.  In the staging form the commit must be an ancestor of the forge's
``main`` and its ``[project] version`` must be readable.  Both forms refuse a
version lower than the live one and, when the live commit is resolvable, a
commit that is not a descendant of the installed one — including the older
release tag of the same version after an untagged head was followed.  The
release anchors are the same as the office R3 reinstall
(``adapter-reinstall.py``);
unlike R3 this helper is not a sudo rule and has no expiry: its one-time pose
is the bureau's root gesture, and removing the file revokes it.

What it does, in order, under a non-blocking lock:

1. reads the version of the live ``venv`` symlink and refuses a lower release;
2. fetches the tag (release form) and ``main`` into a private root-owned bare
   repository under ``/opt/ameesh-vm-adapter`` and checks the anchor above;
3. extracts ``src-<sha12>`` and builds ``venv-<sha12>`` (isolated pip, binary
   wheels only), or reuses an existing pair only after proving it belongs to
   this commit;
4. replaces each of the three fixed root files atomically (``checks/health.py``,
   ``checks/venv-processus.py``, ``remote/vm-remote.py``), then switches the
   ``venv`` symlink (``venv-previous`` keeps the old target) and prunes older
   ``src-<sha12>``/``venv-<sha12>`` versions, keeping only the current and
   previous pair and never a version used by a live process (#11363, #11174);
5. starts the unprivileged ``ameesh-vm-health.service`` user unit once as
   ``ameesh`` and reads the fresh ``ameesh-vm-health/1`` receipt, requiring
   the deployed version and commit and green verdicts; when the host has no
   root ``health-producer.json`` card (#11112), health is not applicable
   there and the verdict is ``sante-sans-objet`` (exit 0), distinct from a
   missing or stale receipt on a host that declares a producer;
6. writes ``/opt/ameesh-vm-adapter/catchup.json`` and prints one bounded JSON
   line on stdout.

It never starts the adapter worker, never touches enrollment, secrets,
sudoers or system units, never deletes the current or previous versioned tree
and never chooses a release other than the one the staging attests.  Exit status is 0
for an installed release with a healthy receipt or when health is not
applicable (no health producer card); 3 when the copied files are installed
but the health receipt is absent or stale (not a negative); 1 when refused or
when a fresh health receipt is red.  The staging treats every non-zero as a
non-conclusive observation, never as a host failure (canon §3).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import unquote, urlsplit

BASE = Path('/opt/ameesh-vm-adapter')
SELF = Path('/usr/local/sbin/ameesh-vm-adapter-catchup')
RECEIPT = BASE / 'catchup.json'
LOCK = BASE / '.catchup.lock'
ORIGIN = 'https://github.com/manaty/ameesh.git'

#: The fixed root copies the staging compares (same list as controles-vm.py).
FICHIERS = (
    ('checks/health.py', 'deploy/vm-adapter/remote/checks/health.py'),
    ('checks/venv-processus.py', 'deploy/mise-a-jour/venv-processus.py'),
    ('remote/vm-remote.py', 'deploy/vm-adapter/remote/vm-remote.py'),
)
#: The unprivileged receipt producer installed by the bureau with the file.
HEALTH_CARD = Path('/etc/ameesh-vm-adapter/health-producer.json')
HEALTH_UNIT = 'ameesh-vm-health.service'
HEALTH_WAIT_S = 75
BOOT = Path('/proc/sys/kernel/random/boot_id')
#: A release tag is vX.Y.Z, without leading zeroes (same grammar as R3).
TAG = re.compile(r'v(?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')
HEALTH_SCHEMA = 'ameesh-vm-health/1'
SCHEMA = 'ameesh-vm-adapter-catchup/1'
#: The three children of ``/opt/ameesh-vm-adapter`` the helper writes; a
#: versioned directory is named after the first twelve hex digits.
COURT = 12
MAX_JSON = 1024 * 1024
MAX_ARCHIVE = 256 * 1024 * 1024
MAX_RECEIPT = 65536
#: #11363: prune old versioned trees after a successful switch; never remove
#: a version still named by a live process (#11174).
PROC = Path('/proc')
VERSION_DIR = re.compile(r'(?:src|venv)-[0-9a-f]{12}\Z')
LINK_DIR = re.compile(r'venv-[0-9a-f]{12}\Z')
#: A minimal, fixed child environment: no inherited credential or proxy.
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/root',
       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
       'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1',
       'PYTHONDONTWRITEBYTECODE': '1'}


class Refused(ValueError):
    """A bounded refusal; its text is safe to print."""


class NotApplicable(ValueError):
    """#11112: this host declares no health producer card; health is moot."""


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
    """Read one trusted root-owned regular file, never through a symlink."""
    trusted(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or info.st_nlink != 1
                or info.st_size > limit):
            raise Refused('unsafe installed file')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refused('installed file too large')
        return data


def request(args):
    """A release tag (or --staging) and the full commit the staging attested."""
    if len(args) != 2:
        raise Refused('one release tag or --staging and one full commit required')
    tag, commit = args
    if tag == '--staging':
        tag = None
    elif len(tag) > 64 or not TAG.fullmatch(tag):
        raise Refused('release tag vX.Y.Z or --staging required')
    commit = commit.lower()
    if len(commit) != 40 or not SHA.fullmatch(commit):
        raise Refused('full deployed commit required')
    return tag, commit


def run(argv, *, cwd=BASE, stdout=subprocess.PIPE, timeout=600):
    """Run a fixed argv with a scrubbed environment; child stderr stays hidden."""
    result = subprocess.run([str(a) for a in argv], cwd=cwd, env=ENV,
                            stdin=subprocess.DEVNULL, stdout=stdout,
                            stderr=subprocess.PIPE, timeout=timeout,
                            check=False)
    if result.returncode:
        # Child stderr may carry package/network credentials: never echo it.
        raise Refused('fixed command failed: ' + Path(str(argv[0])).name)
    return result.stdout


def fetch(tag, expected, work):
    """Fetch the release tag and protected main; return (commit, git argv)."""
    repo = work / 'repository.git'
    run(['/usr/bin/git', '-c', 'init.templateDir=', 'init', '--bare', repo],
        cwd=work)
    git = ['/usr/bin/git', '--git-dir=' + str(repo),
           '-c', 'core.hooksPath=/dev/null']
    run(git + ['fetch', '--no-tags', ORIGIN,
               'refs/tags/' + tag + ':refs/tags/' + tag,
               'refs/heads/main:refs/remotes/origin/main'], cwd=work)
    sha = run(git + ['rev-parse', '--verify', 'refs/tags/' + tag + '^{commit}'],
              cwd=work).decode().strip().lower()
    if not SHA.fullmatch(sha):
        raise Refused('full release commit required')
    if sha != expected:
        # A moved or ambiguous tag never installs content the staging did not
        # attest; the staging passed the commit it deployed.
        raise Refused('tag resolves to another commit than the staging')
    run(git + ['merge-base', '--is-ancestor', sha, 'refs/remotes/origin/main'],
        cwd=work)
    message = run(git + ['show', '-s', '--format=%B', sha], cwd=work).decode()
    version = tag[1:]
    if ('ameesh-release: ' + version) not in message.splitlines():
        raise Refused('tag is not a release engine commit')
    if pyproject_version(git, sha, work) != version:
        raise Refused('package version differs from release tag')
    run(git + ['cat-file', '-e', sha + ':docs/versions/' + version + '.md'],
        cwd=work)
    return sha, git


def pyproject_version(git, sha, work):
    """The X.Y.Z [project] version committed at ``sha``."""
    metadata = run(git + ['show', sha + ':pyproject.toml'], cwd=work).decode()
    project = re.search(r'(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)', metadata)
    found = (re.search(r'^version\s*=\s*"([^"]+)"\s*$', project[1], re.MULTILINE)
             if project else None)
    if not found or not TAG.fullmatch('v' + found[1]):
        raise Refused('package version X.Y.Z required')
    return found[1]


def fetch_staging(expected, work):
    """Fetch protected main; return (commit, git argv, version) for a head.

    An off-schedule staging deploys a green head without a release tag.  The
    authorization is then the protected ``main`` branch itself: the commit the
    staging attests must be one of its commits, fetched from the forge, never
    from the caller's checkout.
    """
    repo = work / 'repository.git'
    run(['/usr/bin/git', '-c', 'init.templateDir=', 'init', '--bare', repo],
        cwd=work)
    git = ['/usr/bin/git', '--git-dir=' + str(repo),
           '-c', 'core.hooksPath=/dev/null']
    run(git + ['fetch', '--no-tags', ORIGIN,
               'refs/heads/main:refs/remotes/origin/main'], cwd=work)
    try:
        sha = run(git + ['rev-parse', '--verify', expected + '^{commit}'],
                  cwd=work).decode().strip().lower()
    except Refused:
        raise Refused('staging commit absent from the forge main history') from None
    if not SHA.fullmatch(sha):
        raise Refused('full staging commit required')
    if sha != expected:
        # The staging passed the commit it deployed; a forged object must not
        # substitute another one.
        raise Refused('staging commit is not the forge commit')
    try:
        run(git + ['merge-base', '--is-ancestor', sha,
                   'refs/remotes/origin/main'], cwd=work)
    except Refused:
        raise Refused('staging commit is not on the protected main') from None
    return sha, git, pyproject_version(git, sha, work)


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
                    or not (item.isdir() or item.isfile())
                    or total > MAX_ARCHIVE or len(members) > 50000):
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


def extract(sha, git, source, work):
    archive = work / 'source.tar'
    with archive.open('xb') as stream:
        run(git + ['archive', '--format=tar', sha], cwd=work, stdout=stream)
    if archive.stat().st_size > MAX_ARCHIVE:
        raise Refused('release archive too large')
    unpack(archive, source)


def build(source, venv):
    """Build the target venv at a distance, binary wheels only, then prove it."""
    run(['/usr/bin/python3', '-I', '-m', 'venv', venv])
    run([venv / 'bin/python', '-I', '-m', 'pip', '--isolated',
         '--disable-pip-version-check', '--no-cache-dir', 'install',
         '--only-binary=:all:', '--index-url', 'https://pypi.org/simple',
         source])
    run([venv / 'bin/python', '-I', '-c', 'import ameesh.vm_adapter'])
    for folder, dirs, files in os.walk(venv):
        Path(folder).chmod(0o755)
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink():
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)


def metadata(venv):
    """(version, source url) of the one installed ameesh distribution."""
    candidates = list(
        venv.glob('lib/python3.*/site-packages/ameesh-*.dist-info/METADATA'))
    if len(candidates) != 1:
        raise Refused('one installed ameesh METADATA required')
    headers = []
    for line in read_file(candidates[0]).decode('utf-8').splitlines():
        if not line:
            break
        headers.append(line)
    versions = [line[len('Version: '):] for line in headers
                if line.lower().startswith('version:')]
    if len(versions) != 1 or not TAG.fullmatch('v' + versions[0]):
        raise Refused('one installed package version X.Y.Z required')
    urls = list(
        venv.glob('lib/python3.*/site-packages/ameesh-*.dist-info/direct_url.json'))
    if len(urls) != 1:
        raise Refused('one installed source identity required')
    try:
        url = json.loads(read_file(urls[0]).decode('utf-8')).get('url')
    except (ValueError, AttributeError):
        raise Refused('installed source identity unreadable') from None
    if not isinstance(url, str):
        raise Refused('installed source identity unreadable')
    return versions[0], url


def previous_venv():
    """The live versioned symlink; never a real directory or an outside path."""
    link = BASE / 'venv'
    if not link.is_symlink():
        raise Refused('existing venv must be a versioned symlink')
    target = link.resolve(strict=True)
    if (target.parent != BASE
            or not re.fullmatch(r'venv-[0-9a-f]{%d}' % COURT, target.name)):
        raise Refused('existing venv outside enrolled installation')
    trusted(target, directory=True)
    return target


def no_downgrade(tag, previous):
    """Compare numerically with the version of the live target; fail closed."""
    version, _ = metadata(previous)
    installed = tuple(map(int, version.split('.')))
    requested = tuple(map(int, tag[1:].split('.')))
    if requested < installed:
        raise Refused('release downgrade refused')
    return version


def installed_commit(previous, git):
    """Full commit named by ``venv-<sha12>``, resolved in the fetched history.

    The live commit is only a twelve-hex prefix.  It is resolved inside the
    already fetched protected main; an unknown or ambiguous prefix returns
    None and the caller falls back to the version comparison only.
    """
    prefix = previous.name[len('venv-'):]
    if not re.fullmatch(r'[0-9a-f]{%d}' % COURT, prefix):
        return None
    try:
        names = run(git + ['rev-parse', '--disambiguate=' + prefix],
                    cwd='/').decode().split()
    except Refused:
        return None
    commits = []
    for name in names:
        try:
            kind = run(git + ['cat-file', '-t', name], cwd='/').decode().strip()
        except Refused:
            continue
        if kind == 'commit':
            commits.append(name.lower())
    return commits[0] if len(commits) == 1 else None


def no_regression(sha, previous, git, version, installed_version):
    """Refuse a lower version, or a commit behind the installed one.

    Applies to both anchors: a release tag at the same version must not
    reinstall an older commit after an untagged staging head was followed.
    """
    requested = tuple(map(int, version.split('.')))
    current = tuple(map(int, installed_version.split('.')))
    if requested < current:
        raise Refused('release downgrade refused')
    installed = installed_commit(previous, git)
    if installed is None:
        if requested == current:
            raise Refused('cannot prove non-regression: installed commit '
                          'unknown and version unchanged')
        return installed_version
    if installed == sha:
        return installed_version
    try:
        run(git + ['merge-base', '--is-ancestor', installed, sha], cwd='/')
    except Refused:
        raise Refused('staging head is not a descendant of the installed commit') from None
    return installed_version


def point(link, target, work):
    """Atomically point a versioned symlink; fsync the parent directory."""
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
    """Absolute paths named by live processes; None when the proof is unreadable.

    Root reads /proc directly: no agent-provided proof is trusted. A kernel or
    zombie process (empty cmdline) and a process vanishing mid-read are
    harmless; any unreadable process or /proc entry leaves the proof None so
    the cleanup removes nothing (#11174).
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
    """Take the other tool's lock without waiting.

    Returns (fd, None) or (None, problem): an install in progress or an
    unreadable lock forbids cleanup.
    """
    chemin = base / '.r3.lock'
    try:
        fd = os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_NONBLOCK, 0o600)
    except OSError:
        return None, 'verrou R3 illisible; aucun menage'
    try:
        trusted(chemin)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None, 'autre installation en cours; aucun menage'
    except (OSError, Refused):
        os.close(fd)
        return None, 'verrou R3 illisible; aucun menage'
    return fd, None


def _nettoyer(base, proc=PROC):
    """Keep current and previous versions, remove the other versioned pairs.

    The current version is the target of ``venv`` and the previous one the
    target of ``venv-previous``; each keeps its ``src-<sha12>`` and
    ``venv-<sha12>`` tree. A live process naming a stable ``venv`` or
    ``venv-previous`` path, or an unreadable /proc, leaves everything in place:
    which version it serves cannot be proven (#11174). Bounded report, never
    raises.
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


def menage_versions(base=None, proc=PROC):
    """Cleanup at the end of an install; never makes that install fail."""
    try:
        return _nettoyer(BASE if base is None else base, proc)
    except Exception:
        return {'retires': [], 'conserves': [], 'erreurs': [],
                'probleme': 'menage impossible'}


def _parent(directory):
    path = BASE if directory == BASE else BASE / directory.name
    if not path.exists():
        path.mkdir(mode=0o755)
    trusted(path, directory=True)
    return path


def _atomic_file(destination, data, *, mode=0o644):
    """Replace one fixed root copy atomically; never follow a symlink target."""
    parent = _parent(destination.parent)
    if destination.exists():
        trusted(destination)
    fd, temporary = tempfile.mkstemp(prefix='.catchup-', dir=str(parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install_files(source):
    """Install the three fixed root copies from the verified source tree."""
    out = {}
    for relative, source_path in FICHIERS:
        origin = source / source_path
        trusted(origin)
        data = read_file(origin)
        _atomic_file(BASE / relative, data)
        out[relative] = hashlib.sha256(data).hexdigest()
    return out


def health_policy():
    """Receipt path and live venv expected by the unprivileged producer."""
    try:
        card = json.loads(read_file(HEALTH_CARD, MAX_RECEIPT).decode('utf-8'))
    except FileNotFoundError:
        raise NotApplicable('health producer card absent') from None
    except (ValueError, UnicodeDecodeError):
        raise Refused('health producer card unreadable') from None
    if not isinstance(card, dict):
        raise Refused('health producer card unreadable')
    receipt, venv = card.get('receipt'), card.get('venv')
    for value in (receipt, venv):
        if (not isinstance(value, str) or not Path(value).is_absolute()
                or '..' in Path(value).parts):
            raise Refused('health producer card unreadable')
    current = Path(venv).parent / 'venv-courant'
    live = (current if current.is_symlink() else Path(venv)).resolve(strict=True)
    return Path(receipt), live


def start_health():
    """Start the unprivileged health producer once; its unit is a one-shot."""
    try:
        uid = pwd.getpwnam('ameesh').pw_uid
    except KeyError:
        raise Refused('health producer account absent') from None
    env = dict(ENV)
    env.update(HOME='/home/ameesh', XDG_RUNTIME_DIR='/run/user/%d' % uid,
               DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/%d/bus' % uid)
    try:
        result = subprocess.run(
            ['/usr/sbin/runuser', '-u', 'ameesh', '--', '/usr/bin/env',
             'HOME=/home/ameesh', 'XDG_RUNTIME_DIR=/run/user/%d' % uid,
             'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus' % uid,
             '/usr/bin/systemctl', '--user', 'start', HEALTH_UNIT],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=70, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def read_health(path, uid):
    """Read the fresh receipt without following a link or reading a stranger."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                or stat.S_IMODE(info.st_mode) != 0o640 or info.st_nlink != 1
                or info.st_size > MAX_RECEIPT):
            return None
        try:
            return json.loads(stream.read(MAX_RECEIPT + 1))
        except (ValueError, UnicodeDecodeError):
            return None


def health_verdict(receipt, *, started, sha, version, live):
    """Classify a receipt: ok, red, or stale/foreign (never a guess)."""
    if not isinstance(receipt, dict):
        return {'verdict': 'absent'}
    stamp = receipt.get('timestamp')
    if type(stamp) not in (float, int) or stamp < started:
        return {'verdict': 'stale'}
    try:
        boot = BOOT.read_text().strip()
    except OSError:
        return {'verdict': 'absent'}
    common = {'timestamp': stamp, 'sha': receipt.get('sha'),
              'version': receipt.get('version'), 'verdict': 'red'}
    if (receipt.get('schema') != HEALTH_SCHEMA
            or receipt.get('boot_id') != boot
            or receipt.get('mode') != 'execute'
            or not isinstance(receipt.get('pids'), list)
            or not receipt.get('pids')
            or any(type(pid) is not int or pid <= 0
                   for pid in receipt.get('pids'))):
        return common
    recorded = receipt.get('sha')
    if (not isinstance(recorded, str)
            or not re.fullmatch(r'[0-9a-f]{7,40}', recorded)
            or not sha.startswith(recorded)
            or receipt.get('version') != version
            or receipt.get('venv') != str(live)):
        return common
    if receipt.get('version_mode') is not True or receipt.get('doctor') is not True:
        reason = receipt.get('reason')
        common['reason'] = (reason if isinstance(reason, str)
                            and re.fullmatch(r'[a-z-]+:[A-Za-z]+', reason)
                            else 'red')
        return common
    common['verdict'] = 'ok'
    return common


def wait_health(path, *, uid, started, sha, version, live):
    """Wait at most HEALTH_WAIT_S for the expected fresh receipt."""
    deadline = time.monotonic() + HEALTH_WAIT_S
    while True:
        receipt = read_health(path, uid)
        state = health_verdict(receipt, started=started, sha=sha,
                               version=version, live=live)
        if state['verdict'] in ('ok', 'red'):
            return state
        if time.monotonic() >= deadline:
            return state
        time.sleep(2)


def health_stage(*, started, sha, version):
    """Start the producer once and read its fresh receipt; never raise out."""
    try:
        path, live = health_policy()
        uid = pwd.getpwnam('ameesh').pw_uid
        started_ok = start_health()
        return wait_health(path, uid=uid, started=started, sha=sha,
                           version=version, live=live), started_ok
    except NotApplicable:
        # #11112: no root health-producer card means this host has no health
        # producer at all; that is not a missing receipt.
        return {'verdict': 'sans-objet', 'reason': 'health producer card absent'}, False
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        return {'verdict': 'absent', 'reason': 'health producer unavailable'}, False


def write_receipt(value):
    """Publish the root-owned catch-up receipt atomically (no secret)."""
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n').encode()
    _atomic_file(RECEIPT, data)


def same_source(url, source):
    """A direct_url identity is this exact local source tree, nothing else."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == 'file' and parts.netloc in ('', 'localhost')
            and parts.query == '' and parts.fragment == ''
            and Path(unquote(parts.path)) == source)


def existing(source, venv, *, version, sha):
    """True when an existing src/venv pair proves this tag and commit."""
    if (source.name != 'src-' + sha[:COURT]
            or venv.name != 'venv-' + sha[:COURT]
            or not (source.is_dir() and venv.is_dir())):
        raise Refused('versioned destination incomplete; root inspection required')
    trusted(source, directory=True)
    trusted(venv, directory=True)
    found, url = metadata(venv)
    if found != version or not same_source(url, source):
        raise Refused('versioned destination differs from the release')
    if not (venv / 'bin/python').is_file():
        raise Refused('versioned destination without interpreter')
    return True


def catchup(tag, sha):
    """Install one verified release or staging head and publish the result."""
    trusted(BASE, directory=True)
    fd = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600)
    try:
        trusted(LOCK)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = previous_venv()
        if tag is None:
            installed_version = metadata(previous)[0]
        else:
            installed_version = no_downgrade(tag, previous)
        version = ''
        with tempfile.TemporaryDirectory(prefix='.catchup-', dir=BASE) as directory:
            work = Path(directory)
            if tag is None:
                resolved, git, version = fetch_staging(sha, work)
            else:
                resolved, git = fetch(tag, sha, work)
                version = tag[1:]
            # The ancestry check needs the fetched history, so it runs after
            # the anchor: a same-version tag must not reinstall an older
            # commit than the untagged head already followed.
            no_regression(resolved, previous, git, version, installed_version)
            source = BASE / ('src-' + resolved[:COURT])
            venv = BASE / ('venv-' + resolved[:COURT])
            created = False
            switched = False
            try:
                if venv.exists() and not source.exists():
                    # The interpreter tree embeds its source path; a missing
                    # source is not reusable, and may still be the rollback
                    # target.  Root inspection, never an automatic deletion.
                    raise Refused('versioned venv without source; root inspection required')
                if source.exists() and not venv.exists():
                    # A source tree alone is a build interrupted before the
                    # venv existed: it cannot be any live or previous target.
                    trusted(source, directory=True)
                    shutil.rmtree(source)
                if source.exists() and venv.exists():
                    existing(source, venv, version=version, sha=resolved)
                else:
                    source.mkdir(mode=0o755)
                    created = True
                    extract(resolved, git, source, work)
                    build(source, venv)
                    found, url = metadata(venv)
                    if found != version or not same_source(url, source):
                        raise Refused('built venv differs from the release')
                files = install_files(source)
                if previous_venv() != previous:
                    raise Refused('current venv changed during installation')
                if venv.resolve() != previous:
                    point(BASE / 'venv-previous', previous, work)
                    point(BASE / 'venv', venv, work)
                    switched = True
                nettoyage = menage_versions(BASE, PROC)
                started = time.time()
                state, started_ok = health_stage(started=started, sha=resolved,
                                                 version=version)
                verdict = {'ok': 'ok',
                           'red': 'sante-ko',
                           'sans-objet': 'sante-sans-objet'}.get(
                               state['verdict'], 'sante-non-concluante')
                receipt = {'schema': SCHEMA, 'verdict': verdict,
                           'anchor': 'release' if tag else 'staging',
                           'tag': tag or '', 'sha': resolved,
                           'version': version, 'previous': installed_version,
                           'venv': venv.name, 'files': files,
                           'menage': nettoyage,
                           'health': state, 'health_started': started_ok,
                           'already': not created and not switched}
                try:
                    write_receipt(receipt)
                except (OSError, Refused):
                    receipt['receipt'] = 'illisible'
                print(json.dumps(receipt, ensure_ascii=False, sort_keys=True),
                      flush=True)
                return {'ok': 0, 'sante-sans-objet': 0,
                        'sante-non-concluante': 3}.get(verdict, 1)
            except BaseException:
                if created and not switched and (BASE / 'venv').resolve() != venv:
                    shutil.rmtree(source, ignore_errors=True)
                    shutil.rmtree(venv, ignore_errors=True)
                raise
    finally:
        os.close(fd)


def main(args=None):
    try:
        tag, sha = request(sys.argv[1:] if args is None else args)
        if os.getuid() != 0 or os.geteuid() != 0:
            raise Refused('root required')
        trusted(SELF)
        os.umask(0o022)
        os.chdir('/')
        return catchup(tag, sha)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        # No child stderr, secret, path or stack trace is echoed.
        detail = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        print(json.dumps({'schema': SCHEMA, 'verdict': 'refus',
                          'detail': detail[:300]}, ensure_ascii=False,
                         sort_keys=True), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

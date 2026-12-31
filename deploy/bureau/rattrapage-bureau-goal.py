#!/usr/bin/python3 -I
# SPDX-License-Identifier: AGPL-3.0-only
"""#11573: automatic staging runtime catch-up for bureau-goal.

Each release used to leave the controller host's own runtime behind: the
bureau opened a manual root catch-up unit for ``runtime-controleur`` and the
VM adapter worker on bureau-goal, which cost one bureau turn per release
(45 min to 3 h, #10438).  This helper is the bounded local timer that follows
the active staging attestation without any agent gesture.

Installed once by root on bureau-goal (the root gesture is the bureau's, and
removing the installed file revokes the timer):

* ``/usr/local/sbin/ameesh-bureau-goal-catchup`` (this file, root:root 0755)
* ``deploy/systemd/ameesh-bureau-goal-catchup.{service,timer}``
* state directory ``/opt/ameesh-bureau-goal-catchup`` (root:root 0755)

Every timer pass, under a non-blocking lock:

1. reads the newest ``staging.attested`` row (the active release) from the
   shared journal through the operator configuration named by
   ``/etc/ameesh-vm-adapter/database.env``;
2. when a previous receipt already proved this active release and the
   installed runtime links and runner process still match it, stops there
   without any network call;
3. verifies the target anchor itself against the protected forge: a release
   tag must resolve to the attested commit, which must be on ``main``, carry
   the release engine marker, match ``[project] version`` and have release
   notes; an untagged green staging head must be an ancestor of ``main`` and
   expose its ``[project] version``;
4. refuses any downgrade below the installed version or commit, and never
   switches a component to a commit that does not descend from it; a
   component already ahead is left untouched;
5. updates the bureau runtime by running the ``installer-bureau-goal.sh``
   extracted from the verified target commit as the bureau account (never as
   root), and updates the VM adapter with the existing root helper
   ``/usr/local/sbin/ameesh-vm-adapter-catchup``;
6. checks health: the bureau runner unit must be active with its MainPID
   launched from the target ``venv-<sha12>``, and the adapter catch-up
   receipt must not be red.  On red health the component is rolled back to
   its previous version (runtime ``retour``; adapter ``venv-previous`` link
   and the previous fixed root files); a non-conclusive adapter receipt is
   recorded without blocking (canon §3);
7. writes ``/opt/ameesh-bureau-goal-catchup/catchup.json`` and prints one
   bounded JSON line on stdout.

Exit status is 0 for success or already up to date, 3 for a non-conclusive
observation (journal unreadable, no attestation, stale health receipt), 1 for
a refusal or red health after rollback.  The helper never touches the root
configuration, secrets, sudoers, system units or the department of another
host; manaty-mesh-1 and the poste stay out of scope.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

SELF = Path('/usr/local/sbin/ameesh-bureau-goal-catchup')
BASE = Path('/opt/ameesh-bureau-goal-catchup')
RECEIPT = BASE / 'catchup.json'
LOCK = BASE / '.catchup.lock'
ORIGIN = 'https://github.com/manaty/ameesh.git'

BUREAU_USER = 'bureau'
UNIT = 'ameesh-runner-agent@bureau.service'
ADAPTER_BASE = Path('/opt/ameesh-vm-adapter')
ADAPTER_HELPER = Path('/usr/local/sbin/ameesh-vm-adapter-catchup')
ENV_FILE = Path('/etc/ameesh-vm-adapter/database.env')

#: The three fixed root copies replaced by the adapter catch-up helper.
ADAPTER_FILES = (
    ADAPTER_BASE / 'checks/health.py',
    ADAPTER_BASE / 'checks/venv-processus.py',
    ADAPTER_BASE / 'remote/vm-remote.py',
)
#: The root helper used when the venv is updated by the adapter.
VENV_DIR = re.compile(r'venv-[0-9a-f]{7,40}\Z')
TAG = re.compile(r'v(?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')
HEX = re.compile(r'[0-9a-f]{7,40}\Z')
SCHEMA = 'ameesh-bureau-goal-catchup/1'
ADAPTER_SCHEMA = 'ameesh-vm-adapter-catchup/1'
MAX_JSON = 1024 * 1024
MAX_DB_OUTPUT = 4 * 1024 * 1024
MAX_SCRIPT = 1024 * 1024
RETRY_S = 900
#: Minutes-like bounded timeouts for the fixed children.
GIT_TIMEOUT = 600
INSTALL_TIMEOUT = 1800
RESTART_TIMEOUT = 300
ADAPTER_TIMEOUT = 1200
#: A minimal, fixed child environment: no inherited credential or proxy.
ENV = {
    'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/root',
    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1',
    'PYTHONDONTWRITEBYTECODE': '1',
}


class Refused(ValueError):
    """A bounded refusal; its text is safe to print."""


@dataclasses.dataclass(frozen=True)
class ActiveRelease:
    """The newest active staging attestation."""
    event_id: int
    sha: str
    tag: str = ''
    ts: float = 0.0


class Fetched:
    """A verified target commit and the root-owned bare repository holding it."""
    def __init__(self, sha, version, tag, git, work):
        self.sha = sha
        self.version = version
        self.tag = tag
        self.git = tuple(git)
        self.work = Path(work)

    def resolve(self, prefix):
        if not isinstance(prefix, str) or not HEX.fullmatch(prefix):
            return None
        try:
            out = run(self.git + ['rev-parse', '--disambiguate=' + prefix],
                      cwd='/', timeout=60).decode().split()
        except Refused:
            return None
        commits = []
        for name in out:
            try:
                kind = run(self.git + ['cat-file', '-t', name],
                           cwd='/', timeout=60).decode().strip()
            except Refused:
                continue
            if kind == 'commit':
                commits.append(name.lower())
        return commits[0] if len(commits) == 1 else None

    def descends(self, ancestor, descendant):
        try:
            run(self.git + ['merge-base', '--is-ancestor',
                            ancestor, descendant], cwd='/', timeout=60)
        except Refused:
            return False
        return True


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


def run(argv, *, cwd='/', timeout=600, stdout=subprocess.PIPE):
    """Run a fixed argv with a scrubbed environment; child stderr stays hidden."""
    try:
        result = subprocess.run([str(a) for a in argv], cwd=str(cwd), env=ENV,
                                stdin=subprocess.DEVNULL, stdout=stdout,
                                stderr=subprocess.PIPE, timeout=timeout,
                                check=False)
    except (OSError, subprocess.SubprocessError):
        raise Refused('fixed command failed: ' + Path(str(argv[0])).name) from None
    if result.returncode:
        raise Refused('fixed command failed: ' + Path(str(argv[0])).name)
    return result.stdout


def run_child(argv, *, cwd='/', env=None, timeout=600, input_data=None):
    """Run a bounded child and return (returncode, stdout, stderr)."""
    try:
        result = subprocess.run([str(a) for a in argv], cwd=str(cwd),
                                env=dict(ENV if env is None else env),
                                input=input_data, stdin=subprocess.DEVNULL
                                if input_data is None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return 124, b'', b''
    return result.returncode, result.stdout, result.stderr


# ---------------------------------------------------------------------------
# Active release read (shared journal, read-only)
# ---------------------------------------------------------------------------

def parse_database_env(text):
    """The AMEESH_CONFIG path carried by a database.env text."""
    found = None
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].strip()
        if line.startswith('AMEESH_CONFIG='):
            value = line.split('=', 1)[1].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if found is not None:
                raise Refused('database.env has several AMEESH_CONFIG entries')
            found = value
    if not found:
        raise Refused('AMEESH_CONFIG absent from database.env')
    if not found.startswith('/') or '\x00' in found or '\n' in found:
        raise Refused('AMEESH_CONFIG path invalid')
    return Path(found)


def env_config_path(path=ENV_FILE):
    """The AMEESH_CONFIG path from the root-owned database.env (0600)."""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise Refused('database.env absent') from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_size > 65536):
        raise Refused('database.env unsafe')
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise Refused('database.env unreadable') from None
    return parse_database_env(text)


def parse_attestations(rows):
    """Normalize rows from the shared view; a bad row proves nothing."""
    out = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        data = row.get('data')
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                continue
        if not isinstance(data, dict):
            continue
        try:
            event_id = int(row.get('id') or 0)
        except (TypeError, ValueError):
            continue
        try:
            ts = float(row.get('ts') or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        out.append({'id': event_id, 'ts': ts, 'data': data})
    return out


def tag_of(data):
    """The single valid release tag carried by an attestation, if any."""
    worker = data.get('vm_adapter') if isinstance(data, dict) else None
    if not isinstance(worker, dict):
        return ''
    tag = worker.get('tag')
    if not isinstance(tag, str):
        return ''
    tag = tag.strip()
    return tag if TAG.fullmatch(tag) else ''


def select_release(rows):
    """The active release: newest row whose data.sha is a full commit."""
    best = None
    for row in parse_attestations(rows):
        data = row['data']
        sha = data.get('sha')
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            continue
        candidate = ActiveRelease(row['id'], sha, tag_of(data), row['ts'])
        if best is None or (candidate.event_id, candidate.ts) > (
                best.event_id, best.ts):
            best = candidate
    return best


def query_attestations(config_path):
    """Read recent staging attestations through the adapter venv (read-only)."""
    script = (
        "import json\n"
        "from ameesh import config, db\n"
        "cfg = config.load()\n"
        "conn = db.open_db(cfg)\n"
        "try:\n"
        "    rows = conn.query(\n"
        "        \"select id, data, extract(epoch from created_at)::float8 as ts \"\n"
        "        \"from ameesh_staging_attestations \"\n"
        "        \"where type = 'staging.attested' order by id desc limit 60\")\n"
        "finally:\n"
        "    conn.close()\n"
        "out = []\n"
        "for row in rows:\n"
        "    data = row.get('data')\n"
        "    if isinstance(data, str):\n"
        "        try:\n"
        "            data = json.loads(data)\n"
        "        except ValueError:\n"
        "            data = {}\n"
        "    out.append({'id': row.get('id'), 'ts': row.get('ts'),\n"
        "                'data': data})\n"
        "print(json.dumps(out, sort_keys=True, default=str))\n"
    )
    env = dict(ENV)
    env['AMEESH_CONFIG'] = str(config_path)
    python = ADAPTER_BASE / 'venv/bin/python'
    code, out, _err = run_child([str(python), '-I', '-c', script], cwd='/',
                                env=env, timeout=120)
    if code != 0 or len(out) > MAX_DB_OUTPUT:
        raise Refused('active release unreadable')
    try:
        rows = json.loads(out.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise Refused('active release unreadable') from None
    if not isinstance(rows, list):
        raise Refused('active release unreadable')
    return parse_attestations(rows)


def read_active_release(*, env_file=ENV_FILE):
    """The active staging release read from the shared journal."""
    rows = query_attestations(env_config_path(env_file))
    return select_release(rows)


# ---------------------------------------------------------------------------
# Forge anchor verification (same rules as adapter-catchup.py)
# ---------------------------------------------------------------------------

def pyproject_version(git, sha, work):
    """The X.Y.Z [project] version committed at ``sha``."""
    metadata = run(git + ['show', sha + ':pyproject.toml'], cwd=work,
                   timeout=60).decode()
    project = re.search(r'(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)', metadata)
    found = (re.search(r'^version\s*=\s*"([^"]+)"\s*$', project[1],
                       re.MULTILINE) if project else None)
    if not found or not TAG.fullmatch('v' + found[1]):
        raise Refused('package version X.Y.Z required')
    return found[1]


def verify_target(sha, tag, work, *, origin=None):
    """Fetch the protected forge and verify the attested target anchor."""
    origin = ORIGIN if origin is None else origin
    sha = str(sha or '').lower()
    if not SHA.fullmatch(sha):
        raise Refused('full deployed commit required')
    if tag:
        if not isinstance(tag, str) or len(tag) > 64 or not TAG.fullmatch(tag):
            raise Refused('release tag vX.Y.Z or staging anchor required')
    else:
        tag = None
    repo = Path(work) / 'repository.git'
    run(['/usr/bin/git', '-c', 'init.templateDir=', 'init', '--bare', repo],
        cwd=work, timeout=60)
    git = ['/usr/bin/git', '--git-dir=' + str(repo),
           '-c', 'core.hooksPath=/dev/null']
    refspecs = ['refs/heads/main:refs/remotes/origin/main']
    if tag:
        refspecs.insert(0, 'refs/tags/' + tag + ':refs/tags/' + tag)
    run(git + ['fetch', '--no-tags', origin] + refspecs, cwd=work,
        timeout=GIT_TIMEOUT)
    if tag:
        resolved = run(git + ['rev-parse', '--verify',
                              'refs/tags/' + tag + '^{commit}'],
                       cwd=work, timeout=60).decode().strip().lower()
        if not SHA.fullmatch(resolved):
            raise Refused('full release commit required')
        if resolved != sha:
            raise Refused('tag resolves to another commit than the staging')
        run(git + ['merge-base', '--is-ancestor', sha,
                   'refs/remotes/origin/main'], cwd=work, timeout=60)
        message = run(git + ['show', '-s', '--format=%B', sha],
                      cwd=work, timeout=60).decode()
        version = tag[1:]
        if ('ameesh-release: ' + version) not in message.splitlines():
            raise Refused('tag is not a release engine commit')
        if pyproject_version(git, sha, work) != version:
            raise Refused('package version differs from release tag')
        run(git + ['cat-file', '-e', sha + ':docs/versions/' + version + '.md'],
            cwd=work, timeout=60)
    else:
        try:
            resolved = run(git + ['rev-parse', '--verify',
                                  sha + '^{commit}'],
                           cwd=work, timeout=60).decode().strip().lower()
        except Refused:
            raise Refused('staging commit absent from the forge main history') from None
        if resolved != sha:
            raise Refused('staging commit is not the forge commit')
        try:
            run(git + ['merge-base', '--is-ancestor', sha,
                       'refs/remotes/origin/main'], cwd=work, timeout=60)
        except Refused:
            raise Refused('staging commit is not on the protected main') from None
        version = pyproject_version(git, sha, work)
    return Fetched(sha, version, tag, git, work)


# ---------------------------------------------------------------------------
# Installed versions and non-regression rules
# ---------------------------------------------------------------------------

def version_tuple(text):
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text.startswith('v'):
        text = text[1:]
    if not TAG.fullmatch('v' + text):
        return None
    return tuple(int(part) for part in text.split('.'))


def venv_version(target):
    """The installed ameesh X.Y.Z version from one versioned venv tree."""
    try:
        candidates = list(Path(target).glob(
            'lib/python3.*/site-packages/ameesh-*.dist-info/METADATA'))
    except OSError:
        return None
    if len(candidates) != 1:
        return None
    try:
        with candidates[0].open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                line = line.rstrip('\n')
                if not line:
                    break
                if line.lower().startswith('version:'):
                    version = line.split(':', 1)[1].strip()
                    return version if version_tuple(version) else None
    except OSError:
        return None
    return None


def installed_venv(base):
    """Describe the live ``venv`` target under ``base``; None when absent."""
    base = Path(base)
    link = base / 'venv'
    if not os.path.lexists(link):
        return None
    if not link.is_symlink():
        raise Refused('existing venv must be a versioned symlink')
    try:
        target = link.resolve(strict=True)
    except OSError:
        raise Refused('existing venv target absent') from None
    if target.parent != base or not VENV_DIR.fullmatch(target.name):
        raise Refused('existing venv outside enrolled installation')
    return {
        'venv': target.name,
        'prefix': target.name[len('venv-'):],
        'target': target,
        'version': venv_version(target),
    }


def current_venv_name(base):
    try:
        found = installed_venv(base)
    except Refused:
        return ''
    return found['venv'] if found else ''


def update_decision(target_sha, target_version, installed, *,
                    resolve, descends):
    """Decide install / already / conserve / refuse, never downgrading.

    ``conserve`` keeps an installed component that is already ahead (an
    ancestor target or a newer version).  ``refuse`` keeps it untouched when
    the target is not proven to be a non-regressing descendant (same version
    with an unknown installed commit, divergent history, numerical
    downgrade).
    """
    if installed is None:
        return 'install', 'aucune version en place'
    target_sha = str(target_sha or '').lower()
    if not SHA.fullmatch(target_sha):
        return 'refuse', 'cible sans commit complet'
    tv = version_tuple(target_version)
    iv = version_tuple(installed.get('version'))
    prefix = installed.get('prefix') or ''
    full = resolve(prefix) if prefix else None
    if full is not None:
        if full == target_sha:
            return 'already', 'commit déjà installé'
        if tv is not None and iv is not None and tv < iv:
            return 'refuse', 'descente de version refusée'
        if descends(full, target_sha):
            return 'install', 'cible descendante de la version en place'
        if descends(target_sha, full):
            return 'conserve', 'version en place déjà en avance'
        return 'refuse', 'cible pas descendante de la version en place'
    if tv is not None and iv is not None and tv < iv:
        return 'refuse', 'descente de version refusée'
    if len(prefix) >= 12 and target_sha.startswith(prefix):
        return 'already', 'préfixe du commit déjà installé'
    if tv is None or iv is None:
        return 'refuse', 'version installée ou cible illisible'
    if tv > iv:
        return 'install', 'version supérieure'
    if tv == iv:
        return 'refuse', 'commit installé inconnu et version inchangée'
    return 'refuse', 'descente de version refusée'


# ---------------------------------------------------------------------------
# Bureau runtime helper (extracted from the verified commit, run as bureau)
# ---------------------------------------------------------------------------

def bureau_account():
    try:
        entry = pwd.getpwnam(BUREAU_USER)
    except KeyError:
        raise Refused('bureau account absent') from None
    return entry.pw_uid, Path(entry.pw_dir)


def bureau_base(home=None):
    if home is not None:
        return Path(home) / '.local/share/ameesh'
    return bureau_account()[1] / '.local/share/ameesh'


def extract_installer(fetched, work):
    """Write the verified target's bureau installer as a root-owned script."""
    data = run(fetched.git + ['show', fetched.sha
                              + ':deploy/bureau/installer-bureau-goal.sh'],
               cwd=work, timeout=60)
    if len(data) > MAX_SCRIPT:
        raise Refused('installer script too large')
    os.chmod(work, 0o755)
    path = Path(work) / 'installer-bureau-goal.sh'
    with open(path, 'wb') as stream:
        stream.write(data)
    os.chmod(path, 0o644)
    return path


def run_installer(script, step, arg=None, *, home=None):
    """Run the bureau installer step as the bureau account, never as root."""
    uid, account_home = bureau_account()
    if home is not None:
        account_home = Path(home)
    env = [
        'HOME=' + str(account_home),
        'XDG_RUNTIME_DIR=/run/user/%d' % uid,
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus' % uid,
        'LANG=C.UTF-8',
        'PATH=/usr/local/bin:/usr/bin:/bin',
        'GIT_TERMINAL_PROMPT=0',
        'PYTHONDONTWRITEBYTECODE=1',
    ]
    argv = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--', '/usr/bin/env']
    argv.extend(env)
    argv.extend(['/bin/bash', str(script), step])
    if arg is not None:
        argv.append(str(arg))
    timeout = INSTALL_TIMEOUT if step == 'installer' else RESTART_TIMEOUT
    code, _out, _err = run_child(argv, cwd='/', timeout=timeout)
    return code


def _venv_from_argv(argv):
    for argument in argv:
        for part in str(argument).split('/'):
            match = re.fullmatch(r'venv-([0-9a-f]{7,40})(-[^/]*)?', part)
            if match:
                return match.group(1)
    return None


def proc_venv_commit(pid, *, proc='/proc'):
    if type(pid) is not int or pid <= 0:
        return None
    try:
        raw = (Path(proc) / str(pid) / 'cmdline').read_bytes()
    except (OSError, ValueError):
        return None
    if not raw.strip(b'\0'):
        return None
    args = [item.decode('utf-8', 'replace') for item in raw.split(b'\0') if item]
    return _venv_from_argv(args)


def runtime_health(bureau_base_path, expect_prefix, *, unit=UNIT,
                   home=None):
    """Prove the runner unit is active on the expected versioned venv."""
    try:
        info = installed_venv(bureau_base_path)
    except Refused as exc:
        return {'verdict': 'rouge', 'reason': str(exc)}
    if info is None:
        return {'verdict': 'rouge', 'reason': 'aucun venv installé'}
    if expect_prefix and not (info['prefix'].startswith(expect_prefix)
                              or expect_prefix.startswith(info['prefix'])):
        return {'verdict': 'rouge',
                'reason': 'lien venv %s différent de %s'
                % (info['venv'], expect_prefix)}
    uid, account_home = bureau_account()
    if home is not None:
        account_home = Path(home)
    base_env = [
        'HOME=' + str(account_home),
        'XDG_RUNTIME_DIR=/run/user/%d' % uid,
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus' % uid,
        'LANG=C.UTF-8', 'PATH=/usr/local/bin:/usr/bin:/bin',
        'PYTHONDONTWRITEBYTECODE=1',
    ]
    probe = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--', '/usr/bin/env']
    probe.extend(base_env)
    probe.extend(['/usr/bin/systemctl', '--user', 'show', '-p', 'MainPID',
                  '--value', unit])
    code, out, _err = run_child(probe, cwd='/', timeout=30)
    if code != 0:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'reason': 'systemctl --user illisible'}
    try:
        pid = int(out.decode('utf-8', 'replace').strip())
    except ValueError:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'reason': 'MainPID illisible'}
    if pid <= 0:
        return {'verdict': 'rouge', 'venv': info['venv'], 'pid': pid,
                'reason': 'unité inactive'}
    state_probe = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--',
                   '/usr/bin/env']
    state_probe.extend(base_env)
    state_probe.extend(['/usr/bin/systemctl', '--user', 'show', '-p',
                        'ActiveState', '--value', unit])
    code, state_out, _err = run_child(state_probe, cwd='/', timeout=30)
    if code != 0:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'pid': pid, 'reason': 'ActiveState illisible'}
    state = state_out.decode('utf-8', 'replace').strip()
    if state != 'active':
        return {'verdict': 'rouge', 'venv': info['venv'], 'pid': pid,
                'reason': 'unité %s' % (state or 'inconnue')}
    launched = proc_venv_commit(pid)
    if launched is None or not (
            launched.startswith(info['prefix'])
            or info['prefix'].startswith(launched)):
        return {'verdict': 'rouge', 'venv': info['venv'], 'pid': pid,
                'reason': 'processus %d hors de %s' % (pid, info['venv'])}
    return {'verdict': 'sain', 'venv': info['venv'], 'pid': pid}


def rollback_runtime(script, previous_name, *, bureau_base_path):
    """Restore the runtime's previous venv and restart it, then re-check."""
    if not previous_name:
        return {'ok': False, 'reason': 'aucun venv précédent'}
    current = current_venv_name(bureau_base_path)
    if current != previous_name:
        code = run_installer(script, 'retour')
        if code != 0:
            return {'ok': False, 'reason': 'retour en échec (code %s)' % code,
                    'venv': current_venv_name(bureau_base_path)}
    restored = current_venv_name(bureau_base_path)
    if restored != previous_name:
        return {'ok': False, 'reason': 'lien non rétabli',
                'venv': restored}
    health = runtime_health(bureau_base_path,
                            previous_name[len('venv-'):])
    return {'ok': health.get('verdict') == 'sain',
            'venv': restored, 'health': health}


# ---------------------------------------------------------------------------
# VM adapter catch-up and rollback
# ---------------------------------------------------------------------------

def adapter_catchup(tag, sha):
    """Run the existing root adapter catch-up helper and parse its receipt."""
    argv = [str(ADAPTER_HELPER)]
    if tag:
        argv.extend([tag, sha])
    else:
        argv.extend(['--staging', sha])
    code, out, _err = run_child(argv, cwd='/', timeout=ADAPTER_TIMEOUT)
    data = {}
    try:
        lines = [line for line in out.decode('utf-8', 'replace').splitlines()
                 if line.strip()]
        if lines:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict):
                data = parsed
    except (ValueError, UnicodeDecodeError):
        data = {}
    verdict = data.get('verdict')
    if verdict not in ('ok', 'sante-sans-objet', 'sante-non-concluante',
                       'sante-ko', 'refus'):
        return {'verdict': 'refus',
                'detail': 'rapport du helper adapter illisible (code %s)' % code}
    data['schema'] = ADAPTER_SCHEMA
    return data


def snapshot_adapter(base=None):
    """Capture the live adapter link and fixed root files for rollback."""
    base = Path(ADAPTER_BASE if base is None else base)
    info = installed_venv(base)
    files = {}
    for path in ADAPTER_FILES:
        path = Path(path)
        # Default files live under ADAPTER_BASE; allow a test/fake base.
        if base != ADAPTER_BASE and ADAPTER_BASE in path.parents:
            path = base / path.relative_to(ADAPTER_BASE)
        try:
            st = path.lstat()
        except FileNotFoundError:
            files[str(path)] = None
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON:
            raise Refused('fichier racine adaptateur inattendu')
        files[str(path)] = path.read_bytes()
    return {'venv': info['venv'] if info else '',
            'prefix': info['prefix'] if info else '',
            'files': files}


def _point_venv(base, name, work_dir):
    link = Path(base) / 'venv'
    temporary = Path(work_dir) / ('.link-' + os.urandom(6).hex())
    temporary.symlink_to(name)
    os.replace(temporary, link)
    try:
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _restore_file(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    fd, temporary = tempfile.mkstemp(prefix='.rollback-',
                                     dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def rollback_adapter(previous_name, snapshot, *, base=None, work_dir=None):
    """Restore the adapter's previous link and fixed files after red health."""
    base = Path(ADAPTER_BASE if base is None else base)
    if not previous_name:
        return {'ok': False, 'reason': 'aucun venv précédent'}
    try:
        with tempfile.TemporaryDirectory(prefix='.rollback-',
                                         dir=str(work_dir or base)) as temp:
            _point_venv(base, previous_name, temp)
        for path, data in (snapshot.get('files') or {}).items():
            _restore_file(path, data)
    except OSError as exc:
        return {'ok': False, 'reason': type(exc).__name__}
    restored = current_venv_name(base)
    return {'ok': restored == previous_name, 'venv': restored}


# ---------------------------------------------------------------------------
# Receipts, lock, orchestration
# ---------------------------------------------------------------------------

def read_receipt(path=None):
    path = Path(RECEIPT if path is None else path)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON):
            return None
        with path.open('rb') as stream:
            data = json.loads(stream.read(MAX_JSON + 1).decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_receipt(value, path=None):
    path = Path(RECEIPT if path is None else path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n').encode()
    fd, temporary = tempfile.mkstemp(prefix='.receipt-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def fast_path(receipt, active, *, bureau_base_path, adapter_base_path):
    """Same active release, unchanged installed links and healthy runner."""
    if not isinstance(receipt, dict) or receipt.get('schema') != SCHEMA:
        return False
    if receipt.get('sha') != active.sha:
        return False
    if receipt.get('verdict') not in ('ok', 'a-jour'):
        return False
    runtime = receipt.get('runtime') or {}
    adapter = receipt.get('adapter') or {}
    if not isinstance(runtime, dict) or not isinstance(adapter, dict):
        return False
    rt_venv = runtime.get('venv')
    ad_venv = adapter.get('venv')
    if not isinstance(rt_venv, str) or not rt_venv:
        return False
    if not isinstance(ad_venv, str) or not ad_venv:
        return False
    if current_venv_name(bureau_base_path) != rt_venv:
        return False
    if current_venv_name(adapter_base_path) != ad_venv:
        return False
    prefix = rt_venv[len('venv-'):] if rt_venv.startswith('venv-') else ''
    health = runtime_health(bureau_base_path, prefix)
    return health.get('verdict') == 'sain'


def execute(active, *, now=None, bureau_base_path=None,
            adapter_base_path=None):
    """Apply one active release; return (receipt, exit_code)."""
    now = time.time() if now is None else float(now)
    base = Path(BASE)
    bureau_base_path = (bureau_base() if bureau_base_path is None
                        else Path(bureau_base_path))
    adapter_base_path = (Path(ADAPTER_BASE) if adapter_base_path is None
                         else Path(adapter_base_path))
    work = Path(tempfile.mkdtemp(prefix='.work-', dir=str(base)))
    os.chmod(work, 0o755)
    try:
        fetched = verify_target(active.sha, active.tag, work)
        rt_installed = installed_venv(bureau_base_path)
        ad_installed = installed_venv(adapter_base_path)
        rt_state, rt_reason = update_decision(
            active.sha, fetched.version, rt_installed,
            resolve=fetched.resolve, descends=fetched.descends)
        ad_state, ad_reason = update_decision(
            active.sha, fetched.version, ad_installed,
            resolve=fetched.resolve, descends=fetched.descends)

        runtime = {'state': 'non-tente',
                   'venv': current_venv_name(bureau_base_path)}
        rt_red = rt_refused = rt_nonconcluant = False
        script = None
        if rt_state != 'refuse':
            script = extract_installer(fetched, work)
        if rt_state == 'install':
            previous = rt_installed['venv'] if rt_installed else ''
            code = run_installer(script, 'installer', active.sha)
            if code != 0:
                rolled = rollback_runtime(script, previous,
                                          bureau_base_path=bureau_base_path)
                runtime = {'state': 'retour' if rolled.get('ok') else 'echec',
                           'venv': current_venv_name(bureau_base_path),
                           'previous': previous, 'detail': 'installateur code %s' % code,
                           'rollback': rolled}
                rt_red = True
            else:
                health = runtime_health(bureau_base_path, active.sha[:12])
                if health.get('verdict') == 'sain':
                    runtime = {'state': 'installe',
                               'venv': current_venv_name(bureau_base_path),
                               'previous': previous, 'health': health}
                elif health.get('verdict') == 'rouge':
                    rolled = rollback_runtime(script, previous,
                                              bureau_base_path=bureau_base_path)
                    runtime = {
                        'state': 'retour' if rolled.get('ok') else 'echec',
                        'venv': current_venv_name(bureau_base_path),
                        'previous': previous, 'health': health,
                        'rollback': rolled}
                    rt_red = True
                else:
                    runtime = {'state': 'installe',
                               'venv': current_venv_name(bureau_base_path),
                               'previous': previous, 'health': health}
                    rt_nonconcluant = True
        elif rt_state in ('already', 'conserve'):
            expected = rt_installed['prefix'] if rt_installed else ''
            health = runtime_health(bureau_base_path, expected)
            if health.get('verdict') == 'sain':
                runtime = {'state': 'deja' if rt_state == 'already'
                           else 'conserve',
                           'venv': current_venv_name(bureau_base_path),
                           'health': health, 'detail': rt_reason}
            elif health.get('verdict') == 'rouge':
                code = run_installer(script, 'relancer')
                health2 = runtime_health(bureau_base_path, expected)
                if code == 0 and health2.get('verdict') == 'sain':
                    runtime = {
                        'state': 'relance',
                        'venv': current_venv_name(bureau_base_path),
                        'health': health2, 'detail': rt_reason}
                else:
                    runtime = {
                        'state': 'sante-ko',
                        'venv': current_venv_name(bureau_base_path),
                        'health': health2, 'detail': 'relance code %s' % code}
                    rt_red = health2.get('verdict') == 'rouge'
                    rt_nonconcluant = not rt_red
            else:
                runtime = {'state': 'deja' if rt_state == 'already'
                           else 'conserve',
                           'venv': current_venv_name(bureau_base_path),
                           'health': health, 'detail': rt_reason}
                rt_nonconcluant = True
        else:
            runtime = {'state': 'refuse', 'venv': current_venv_name(
                bureau_base_path), 'detail': rt_reason}
            rt_refused = True

        adapter = {'state': 'non-tente',
                   'venv': current_venv_name(adapter_base_path)}
        ad_red = ad_refused = ad_nonconcluant = False
        if rt_red or rt_refused:
            adapter = {'state': 'non-tente',
                       'venv': current_venv_name(adapter_base_path),
                       'detail': 'runtime en échec : adaptateur non tenté'}
        elif ad_state == 'refuse':
            adapter = {'state': 'refuse',
                       'venv': current_venv_name(adapter_base_path),
                       'detail': ad_reason}
            ad_refused = True
        elif ad_state in ('already', 'conserve'):
            adapter = {'state': 'deja' if ad_state == 'already'
                       else 'conserve',
                       'venv': current_venv_name(adapter_base_path),
                       'detail': ad_reason}
        else:
            snapshot = snapshot_adapter(adapter_base_path)
            previous = ad_installed['venv'] if ad_installed else ''
            parsed = adapter_catchup(active.tag, active.sha)
            verdict = parsed.get('verdict')
            if verdict in ('ok', 'sante-sans-objet'):
                adapter = {'state': 'installe', 'verdict': verdict,
                           'venv': current_venv_name(adapter_base_path),
                           'previous': previous,
                           'health': parsed.get('health')}
            elif verdict == 'sante-ko':
                rolled = rollback_adapter(
                    previous, snapshot, base=adapter_base_path)
                adapter = {
                    'state': 'retour' if rolled.get('ok') else 'echec',
                    'verdict': verdict,
                    'venv': current_venv_name(adapter_base_path),
                    'previous': previous, 'health': parsed.get('health'),
                    'rollback': rolled}
                ad_red = True
            elif verdict == 'sante-non-concluante':
                adapter = {'state': 'installe', 'verdict': verdict,
                           'venv': current_venv_name(adapter_base_path),
                           'previous': previous,
                           'health': parsed.get('health')}
                ad_nonconcluant = True
            elif verdict == 'refus':
                adapter = {'state': 'refuse', 'verdict': 'refus',
                           'venv': current_venv_name(adapter_base_path),
                           'detail': parsed.get('detail') or 'refus'}
                ad_refused = True
            else:
                adapter = {'state': 'non-concluant',
                           'verdict': verdict or 'non-concluant',
                           'venv': current_venv_name(adapter_base_path),
                           'detail': parsed.get('detail') or 'rapport illisible'}
                ad_nonconcluant = True

        if rt_red or ad_red:
            verdict = 'sante-ko'
            code = 1
        elif rt_refused or ad_refused:
            verdict = 'refus'
            code = 1
        elif rt_nonconcluant or ad_nonconcluant:
            verdict = 'sante-non-concluante'
            code = 3
        else:
            verdict = 'ok'
            code = 0
        receipt = {
            'schema': SCHEMA, 'verdict': verdict, 'at': now,
            'sha': active.sha, 'version': fetched.version,
            'tag': active.tag or '', 'anchor': 'release' if active.tag else 'staging',
            'runtime': runtime, 'adapter': adapter,
            'rollback': (runtime.get('state') == 'retour'
                         or adapter.get('state') == 'retour'),
        }
        return receipt, code
    finally:
        shutil.rmtree(work, ignore_errors=True)


def ensure_base():
    try:
        info = BASE.lstat()
    except FileNotFoundError:
        BASE.mkdir(mode=0o755, parents=True)
        info = BASE.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022):
        raise Refused('unsafe state directory')


def acquire_lock():
    fd = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022):
            os.close(fd)
            raise Refused('unsafe lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _emit(value, *, receipt=True):
    if receipt:
        try:
            write_receipt(value)
        except OSError:
            pass
    print(json.dumps(value, ensure_ascii=False, sort_keys=True), flush=True)


def run_locked(*, force=False):
    try:
        active = read_active_release()
    except (Refused, OSError, ValueError):
        value = {'schema': SCHEMA, 'verdict': 'sante-non-concluante',
                 'at': time.time(), 'detail': 'release active illisible'}
        _emit(value)
        return 3
    if active is None:
        value = {'schema': SCHEMA, 'verdict': 'sante-non-concluante',
                 'at': time.time(), 'detail': 'aucune release active attestée'}
        _emit(value)
        return 3
    previous = read_receipt()
    bureau_path = bureau_base()
    if fast_path(previous, active, bureau_base_path=bureau_path,
                 adapter_base_path=ADAPTER_BASE):
        print(json.dumps({'schema': SCHEMA, 'verdict': 'a-jour',
                          'sha': active.sha, 'already': True},
                         ensure_ascii=False, sort_keys=True), flush=True)
        return 0
    if (not force and isinstance(previous, dict)
            and previous.get('schema') == SCHEMA
            and previous.get('sha') == active.sha
            and previous.get('verdict') in ('sante-ko', 'refus')):
        at = previous.get('at')
        if isinstance(at, (int, float)) and time.time() - float(at) < RETRY_S:
            print(json.dumps({'schema': SCHEMA, 'verdict': 'reporte',
                              'sha': active.sha,
                              'detail': 'nouvel essai après échec'},
                             ensure_ascii=False, sort_keys=True), flush=True)
            return 0
    try:
        receipt, code = execute(active, bureau_base_path=bureau_path,
                                adapter_base_path=ADAPTER_BASE)
    except Refused as exc:
        receipt = {
            'schema': SCHEMA, 'verdict': 'refus', 'at': time.time(),
            'sha': active.sha, 'tag': active.tag or '',
            'anchor': 'release' if active.tag else 'staging',
            'detail': str(exc)[:300],
        }
        code = 1
    _emit(receipt)
    return code


def main(args=None):
    args = sys.argv[1:] if args is None else list(args)
    try:
        if args:
            raise Refused('no argument accepted')
        if os.getuid() != 0 or os.geteuid() != 0:
            raise Refused('root required')
        trusted(SELF)
        os.umask(0o022)
        os.chdir('/')
        ensure_base()
        lock = acquire_lock()
        if lock is None:
            print(json.dumps({'schema': SCHEMA, 'verdict': 'occupe'},
                             ensure_ascii=False, sort_keys=True), flush=True)
            return 0
        try:
            return run_locked()
        finally:
            os.close(lock)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        print(json.dumps({'schema': SCHEMA, 'verdict': 'refus',
                          'detail': detail[:300]},
                         ensure_ascii=False, sort_keys=True), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

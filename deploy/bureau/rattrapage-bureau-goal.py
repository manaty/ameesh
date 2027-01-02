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
   root) with ``RELANCE=0``, then performs the stop/start itself with a
   bound above the runner's ``TimeoutStopSec`` (35 min) and inside the pass
   budget (the restart intent and ``was_active`` state are persisted
   atomically in ``restart.json`` before the stop; if a stop cut or a
   process interruption leaves the unit inactive, the current or next pass
   starts the unit explicitly from that proof, before reading the staging
   attestation and independently of its commit SHA), and updates the VM adapter
   with the existing root helper ``/usr/local/sbin/ameesh-vm-adapter-catchup``;
6. checks health: the bureau runner unit must be active with its MainPID
   launched from the target ``venv-<sha12>``, and the adapter catch-up
   receipt must not be red.  On red health the component is rolled back to
   its previous version (runtime ``retour`` then explicit relaunch; adapter
   ``venv-previous`` link and the previous fixed root files).  An
   interrupted adapter helper (timeout or incoherent report) is distinct
   from a proven refusal: the previous snapshot is restored before
   concluding, and a link already on the target is only accepted as
   ``already`` when the adapter receipt proves this commit, venv and the
   SHA-256 of the three fixed files; otherwise the adapter helper is rerun
   to reconcile (and red is rolled back from the previous source tree).  A
   non-conclusive adapter receipt is recorded without blocking (canon §3);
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
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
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
ADAPTER_USER = 'ameesh-vmadapter'
UNIT = 'ameesh-runner-agent@bureau.service'
ADAPTER_BASE = Path('/opt/ameesh-vm-adapter')
ADAPTER_HELPER = Path('/usr/local/sbin/ameesh-vm-adapter-catchup')
ENV_FILE = Path('/etc/ameesh-vm-adapter/database.env')
#: #11863: the adapter service's own HOME (drop-in compte-propre.conf); the
#: journal read runs with it so libpq finds the same passfile or service file
#: as the worker, never root's home.
ADAPTER_HOME = Path('/var/lib/ameesh-vm-adapter')
#: #11863: the journal read reports only its exception class, never a message
#: that could carry connection details.
ERROR_CLASS = re.compile(r'[A-Za-z_][A-Za-z0-9_.]{0,79}\Z')

#: The three fixed root copies replaced by the adapter catch-up helper,
#: their path relative to the adapter base and their source path in the
#: verified commit's tree (same mapping as ameesh-vm-adapter-catchup).
ADAPTER_RELATIVE = ('checks/health.py', 'checks/venv-processus.py',
                    'remote/vm-remote.py')
ADAPTER_SOURCE = {
    'checks/health.py': 'deploy/vm-adapter/remote/checks/health.py',
    'checks/venv-processus.py': 'deploy/mise-a-jour/venv-processus.py',
    'remote/vm-remote.py': 'deploy/vm-adapter/remote/vm-remote.py',
}
ADAPTER_FILES = tuple(ADAPTER_BASE / rel for rel in ADAPTER_RELATIVE)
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
#: A pending restart proof allows bounded recovery starts: a transient
#: failure is retried on the next pass, but after this many proven failed
#: starts the marker stops authorizing a start (no endless minute loop).
RECOVERY_MAX_FAILURES = 3
#: A rolled-back or red-health commit is retried only after this long delay
#: (or immediately when a new commit is attested): never reinstall/restart
#: the same commit every 15 minutes.
LONG_RETRY_S = 6 * 3600
#: Bounded timeouts for the fixed children.
GIT_TIMEOUT = 600
INSTALL_TIMEOUT = 1800
#: The runner unit drain on stop can last up to its TimeoutStopSec (35 min)
#: before systemd kills the tour; the explicit restart step must be bounded
#: above that, plus the start and proof time, so a normal release never
#: cuts the stop/start sequence in half.
RUNNER_STOP_TIMEOUT_S = 35 * 60
RESTART_TIMEOUT = RUNNER_STOP_TIMEOUT_S + 300
RETOUR_TIMEOUT = 120
START_TIMEOUT = 90
ADAPTER_TIMEOUT = 1200
HEALTH_TIMEOUT = 30
#: Global pass bound: the main phase may spend PASS_BUDGET_S, keeping
#: ROLLBACK_RESERVE_S for the rollbacks; the oneshot unit timeout
#: (TimeoutStartSec=160min) stays above their sum so systemd never interrupts
#: a rollback.  A rollback may include one explicit restart step.
PASS_BUDGET_S = 6600
ROLLBACK_RESERVE_S = 2700
SERVICE_TIMEOUT_S = 9600
#: A minimal, fixed child environment: no inherited credential or proxy.
ENV = {
    'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/root',
    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_TERMINAL_PROMPT': '0', 'GIT_ATTR_NOSYSTEM': '1',
    'PYTHONDONTWRITEBYTECODE': '1',
}


class Refused(ValueError):
    """A bounded refusal; its text is safe to print."""


class Budget:
    """One pass budget: main work never eats the rollback reserve."""

    def __init__(self, seconds=None):
        if seconds is None:
            seconds = PASS_BUDGET_S + ROLLBACK_RESERVE_S
        self.deadline = time.monotonic() + float(seconds)

    def left(self):
        return max(0.0, self.deadline - time.monotonic())

    def timeout(self, cap, *, rollback=False):
        available = self.left() if rollback else (
            self.left() - ROLLBACK_RESERVE_S)
        if available <= 0:
            return 0.0
        return min(float(cap), available)


@dataclasses.dataclass(frozen=True)
class ActiveRelease:
    """The newest active staging attestation."""
    event_id: int
    sha: str
    tag: str = ''
    ts: float = 0.0


class Fetched:
    """A verified target commit and the root-owned bare repository holding it."""
    def __init__(self, sha, version, tag, git, work, budget=None):
        self.sha = sha
        self.version = version
        self.tag = tag
        self.git = tuple(git)
        self.work = Path(work)
        self.budget = budget

    def _timeout(self, cap):
        return cap if self.budget is None else self.budget.timeout(cap)

    def resolve(self, prefix):
        if not isinstance(prefix, str) or not HEX.fullmatch(prefix):
            return None
        try:
            out = run(self.git + ['rev-parse', '--disambiguate=' + prefix],
                      cwd='/', timeout=self._timeout(60)).decode().split()
        except Refused:
            return None
        commits = []
        for name in out:
            try:
                kind = run(self.git + ['cat-file', '-t', name],
                           cwd='/', timeout=self._timeout(60)).decode().strip()
            except Refused:
                continue
            if kind == 'commit':
                commits.append(name.lower())
        return commits[0] if len(commits) == 1 else None

    def descends(self, ancestor, descendant):
        try:
            run(self.git + ['merge-base', '--is-ancestor',
                            ancestor, descendant], cwd='/',
                timeout=self._timeout(60))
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
    code, out, _err = run_child(argv, cwd=cwd, timeout=timeout)
    if code != 0:
        raise Refused('fixed command failed: ' + Path(str(argv[0])).name)
    return out


def run_child(argv, *, cwd='/', env=None, timeout=600, input_data=None):
    """Run a bounded child in its own group; on timeout kill the group."""
    if timeout <= 0:
        return 124, b'', b''
    try:
        process = subprocess.Popen(
            [str(a) for a in argv], cwd=str(cwd),
            env=dict(ENV if env is None else env),
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
    except OSError:
        return 124, b'', b''
    try:
        out, err = process.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return 124, b'', b''
    return process.returncode, out, err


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
        if not line.startswith('AMEESH_CONFIG='):
            raise Refused('database.env unexpected entry')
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
    """Read only the expected key from a safely opened adapter file."""
    try:
        adapter_uid = pwd.getpwnam(ADAPTER_USER).pw_uid
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            # #11863: the file carries only a path, no secret; a group or
            # other reader (0640, usual under /etc) is harmless, a writer is not.
            if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, adapter_uid)
                    or info.st_mode & 0o022 or info.st_size > 65536):
                raise Refused('database.env unsafe')
            data = stream.read(65537)
        if len(data) > 65536:
            raise Refused('database.env unsafe')
        text = data.decode('utf-8')
    except KeyError:
        raise Refused('adapter account absent') from None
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


def read_failure(code, out):
    """#11863: a bounded, secret-free reason for a failed journal read."""
    if code == 124:
        return 'timeout'
    try:
        error = json.loads(out.decode('utf-8')).get('error')
    except (ValueError, UnicodeDecodeError, AttributeError):
        error = None
    if isinstance(error, str) and ERROR_CLASS.fullmatch(error):
        return error
    return 'exit %d' % code


def query_attestations(config_path):
    """Read recent staging attestations through the adapter venv (read-only)."""
    script = (
        "import json, sys\n"
        "try:\n"
        "    from ameesh import config, db\n"
        "    cfg = config.load()\n"
        "    conn = db.open_db(cfg)\n"
        "    try:\n"
        "        rows = conn.query(\n"
        "            \"select id, data, extract(epoch from created_at)::float8 as ts \"\n"
        "            \"from ameesh_staging_attestations \"\n"
        "            \"where type = 'staging.attested' order by id desc limit 60\")\n"
        "    finally:\n"
        "        conn.close()\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'error': type(exc).__name__}))\n"
        "    sys.exit(2)\n"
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
    # runuser resets HOME to the target's passwd home, so HOME and the
    # config path are set by /usr/bin/env after the switch (#11863).
    python = ADAPTER_BASE / 'venv/bin/python'
    argv = ['/usr/sbin/runuser', '-u', ADAPTER_USER, '--', '/usr/bin/env',
            'HOME=' + str(ADAPTER_HOME),
            'AMEESH_CONFIG=' + str(config_path),
            str(python), '-I', '-c', script]
    code, out, _err = run_child(argv, cwd='/', env=dict(ENV), timeout=120)
    if code != 0:
        raise Refused('active release unreadable: ' + read_failure(code, out))
    if len(out) > MAX_DB_OUTPUT:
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


def verify_target(sha, tag, work, *, origin=None, budget=None):
    """Fetch the protected forge and verify the attested target anchor."""
    origin = ORIGIN if origin is None else origin
    budget = budget or Budget()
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
        cwd=work, timeout=budget.timeout(60))
    git = ['/usr/bin/git', '--git-dir=' + str(repo),
           '-c', 'core.hooksPath=/dev/null']
    refspecs = ['refs/heads/main:refs/remotes/origin/main']
    if tag:
        refspecs.insert(0, 'refs/tags/' + tag + ':refs/tags/' + tag)
    run(git + ['fetch', '--no-tags', origin] + refspecs, cwd=work,
        timeout=budget.timeout(GIT_TIMEOUT))
    if tag:
        resolved = run(git + ['rev-parse', '--verify',
                              'refs/tags/' + tag + '^{commit}'],
                       cwd=work, timeout=budget.timeout(60)).decode().strip().lower()
        if not SHA.fullmatch(resolved):
            raise Refused('full release commit required')
        if resolved != sha:
            raise Refused('tag resolves to another commit than the staging')
        run(git + ['merge-base', '--is-ancestor', sha,
                   'refs/remotes/origin/main'], cwd=work, timeout=budget.timeout(60))
        message = run(git + ['show', '-s', '--format=%B', sha],
                      cwd=work, timeout=budget.timeout(60)).decode()
        version = tag[1:]
        if ('ameesh-release: ' + version) not in message.splitlines():
            raise Refused('tag is not a release engine commit')
        if pyproject_version(git, sha, work) != version:
            raise Refused('package version differs from release tag')
        run(git + ['cat-file', '-e', sha + ':docs/versions/' + version + '.md'],
            cwd=work, timeout=budget.timeout(60))
    else:
        try:
            resolved = run(git + ['rev-parse', '--verify',
                                  sha + '^{commit}'],
                           cwd=work, timeout=budget.timeout(60)).decode().strip().lower()
        except Refused:
            raise Refused('staging commit absent from the forge main history') from None
        if resolved != sha:
            raise Refused('staging commit is not the forge commit')
        try:
            run(git + ['merge-base', '--is-ancestor', sha,
                       'refs/remotes/origin/main'], cwd=work, timeout=budget.timeout(60))
        except Refused:
            raise Refused('staging commit is not on the protected main') from None
        version = pyproject_version(git, sha, work)
    return Fetched(sha, version, tag, git, work, budget=budget)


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
    # Unknown installed commit: no numeric shortcut without a proven
    # filiation, fail closed (a newer number alone does not prove descent).
    return 'refuse', 'commit installé introuvable : filiation non prouvée'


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


def extract_installer(fetched, work, *, budget=None):
    """Write the verified target's bureau installer as a root-owned script."""
    budget = budget or Budget()
    data = run(fetched.git + ['show', fetched.sha
                              + ':deploy/bureau/installer-bureau-goal.sh'],
               cwd=work, timeout=budget.timeout(60))
    if len(data) > MAX_SCRIPT:
        raise Refused('installer script too large')
    os.chmod(work, 0o755)
    path = Path(work) / 'installer-bureau-goal.sh'
    with open(path, 'wb') as stream:
        stream.write(data)
    os.chmod(path, 0o644)
    return path


def run_installer(script, step, arg=None, *, home=None, budget=None,
                  rollback=False):
    """Run the bureau installer step as the bureau account, never as root."""
    budget = budget or Budget()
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
        # The installer never restarts the runner itself: the stop can drain
        # a long tour (TimeoutStopSec=35min) and the helper must keep the
        # bound and the recovery of an interrupted stop in its own hands.
        'RELANCE=0',
    ]
    argv = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--', '/usr/bin/env']
    argv.extend(env)
    argv.extend(['/bin/bash', str(script), step])
    if arg is not None:
        argv.append(str(arg))
    timeout = {'installer': INSTALL_TIMEOUT,
               'retour': RETOUR_TIMEOUT}.get(step, RESTART_TIMEOUT)
    timeout = budget.timeout(timeout, rollback=rollback)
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


def _runner_probe(argv, *, home=None, budget=None, init=None):
    uid, account_home = bureau_account()
    if home is not None:
        account_home = Path(home)
    env = [
        'HOME=' + str(account_home),
        'XDG_RUNTIME_DIR=/run/user/%d' % uid,
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus' % uid,
        'LANG=C.UTF-8', 'PATH=/usr/local/bin:/usr/bin:/bin',
        'PYTHONDONTWRITEBYTECODE=1',
    ]
    command = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--',
               '/usr/bin/env']
    command.extend(env)
    command.extend(argv)
    timeout = budget.timeout(init, rollback=False)
    return run_child(command, cwd='/', timeout=timeout)


def unit_state(*, unit=UNIT, home=None, budget=None):
    """Raw ActiveState of the runner unit, or None when unreadable."""
    budget = budget or Budget()
    code, out, _err = _runner_probe(
        ['/usr/bin/systemctl', '--user', 'show', '-p', 'ActiveState',
         '--value', unit], home=home, budget=budget, init=HEALTH_TIMEOUT)
    if code != 0:
        return None
    state = out.decode('utf-8', 'replace').strip()
    return state or None


def unit_active(*, unit=UNIT, home=None, budget=None):
    """Whether the runner unit is active (True/False), or None if unreadable."""
    state = unit_state(unit=unit, home=home, budget=budget)
    if state == 'active':
        return True
    if state in ('inactive', 'failed', 'deactivating', 'maintenance'):
        return False
    return None


def start_runtime(*, unit=UNIT, home=None, budget=None, rollback=False):
    """Start the runner unit under the bureau user manager (recovery)."""
    budget = budget or Budget()
    uid, account_home = bureau_account()
    if home is not None:
        account_home = Path(home)
    env = [
        'HOME=' + str(account_home),
        'XDG_RUNTIME_DIR=/run/user/%d' % uid,
        'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus' % uid,
        'LANG=C.UTF-8', 'PATH=/usr/local/bin:/usr/bin:/bin',
        'PYTHONDONTWRITEBYTECODE=1',
    ]
    command = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--',
               '/usr/bin/env']
    command.extend(env)
    command.extend(['/usr/bin/systemctl', '--user', 'start', unit])
    timeout = budget.timeout(START_TIMEOUT, rollback=rollback)
    code, _out, _err = run_child(command, cwd='/', timeout=timeout)
    return code == 0


def runtime_health(bureau_base_path, expect_prefix, *, unit=UNIT,
                   home=None, budget=None, rollback=False):
    """Prove the runner unit is active on the expected versioned venv.

    A stopped unit (inactive, MainPID 0) is non-conclusive, never red: the
    installer leaves it stopped until its next start ("elle chargera
    venv-X à son démarrage"), so the new link stays in place without
    rollback.  Only a failed unit or an active unit running another venv is
    red.
    """
    budget = budget or Budget()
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
    timeout = budget.timeout(HEALTH_TIMEOUT, rollback=rollback)
    probe = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--', '/usr/bin/env']
    probe.extend(base_env)
    probe.extend(['/usr/bin/systemctl', '--user', 'show', '-p', 'MainPID',
                  '--value', unit])
    code, out, _err = run_child(probe, cwd='/', timeout=timeout)
    if code != 0:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'reason': 'systemctl --user illisible'}
    try:
        pid = int(out.decode('utf-8', 'replace').strip())
    except ValueError:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'reason': 'MainPID illisible'}
    state_probe = ['/usr/sbin/runuser', '-u', BUREAU_USER, '--',
                   '/usr/bin/env']
    state_probe.extend(base_env)
    state_probe.extend(['/usr/bin/systemctl', '--user', 'show', '-p',
                        'ActiveState', '--value', unit])
    code, state_out, _err = run_child(state_probe, cwd='/', timeout=timeout)
    if code != 0:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'pid': pid, 'reason': 'ActiveState illisible'}
    state = state_out.decode('utf-8', 'replace').strip()
    if state == 'inactive':
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'pid': pid, 'state': state,
                'reason': 'unité inactive (non démarrée)'}
    if state != 'active':
        if state == 'failed':
            return {'verdict': 'rouge', 'venv': info['venv'], 'pid': pid,
                    'state': state, 'reason': 'unité failed'}
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'pid': pid, 'state': state,
                'reason': 'unité %s' % (state or 'inconnue')}
    if pid <= 0:
        return {'verdict': 'non-concluant', 'venv': info['venv'],
                'pid': pid, 'state': state,
                'reason': 'MainPID 0 sur unité active'}
    launched = proc_venv_commit(pid)
    if launched is None or not (
            launched.startswith(info['prefix'])
            or info['prefix'].startswith(launched)):
        return {'verdict': 'rouge', 'venv': info['venv'], 'pid': pid,
                'reason': 'processus %d hors de %s' % (pid, info['venv'])}
    return {'verdict': 'sain', 'venv': info['venv'], 'pid': pid}


def rollback_runtime(script, previous_name, *, bureau_base_path, budget=None,
                     sha='', now=None):
    """Restore the runtime's previous venv and restart it, then re-check."""
    budget = budget or Budget()
    if not previous_name:
        return {'ok': False, 'reason': 'aucun venv précédent'}
    current = current_venv_name(bureau_base_path)
    if current != previous_name:
        code = run_installer(script, 'retour', budget=budget, rollback=True)
        if code != 0:
            return {'ok': False, 'reason': 'retour en échec (code %s)' % code,
                    'venv': current_venv_name(bureau_base_path)}
    restored = current_venv_name(bureau_base_path)
    if restored != previous_name:
        return {'ok': False, 'reason': 'lien non rétabli',
                'venv': restored}
    # The installer runs with RELANCE=0: the explicit restart moves the
    # unit (and its loaded code) back onto the restored link.  If the stop
    # is cut while the unit was active, start it again rather than leaving
    # the bureau switched off.  Persist the intent (preserving any earlier
    # pending was_active proof, whatever the commit) before the stop.
    was_active = unit_active(budget=budget)
    if sha:
        if restart_marker_proof(read_restart_marker()):
            was_active = True
        persist_restart_marker(
            sha, time.time() if now is None else now, 'relancer', was_active)
    code = run_installer(script, 'relancer', budget=budget, rollback=True)
    health = runtime_health(bureau_base_path,
                            previous_name[len('venv-'):],
                            budget=budget, rollback=True)
    relance = {'step': 'relancer', 'code': code}
    if was_active is True and health.get('state') == 'inactive':
        _marker, started = start_recovery(
            budget=budget, rollback=True, now=now)
        if started is not None:
            relance['start'] = started
        if started:
            health = runtime_health(bureau_base_path,
                                    previous_name[len('venv-'):],
                                    budget=budget, rollback=True)
    if health.get('verdict') == 'sain':
        consume_restart_proof(now=now)
    ok = health.get('verdict') == 'sain'
    return {'ok': ok, 'venv': restored, 'health': health,
            'relance': relance}


# ---------------------------------------------------------------------------
# VM adapter catch-up and rollback
# ---------------------------------------------------------------------------

ADAPTER_VERDICT_CODES = {
    'ok': 0, 'sante-sans-objet': 0, 'sante-non-concluante': 3,
    'sante-ko': 1, 'refus': 1,
}


def adapter_catchup(tag, sha, *, budget=None):
    """Run the existing root adapter catch-up helper and parse its receipt.

    A timeout (code 124) or a missing/incoherent report is an
    ``interrompu`` observation, distinct from a refusal the helper proved
    and reported itself: the helper may have been cut after replacing some
    fixed files or after switching the link, so the caller must restore or
    reconcile before concluding anything.
    """
    budget = budget or Budget()
    argv = [str(ADAPTER_HELPER)]
    if tag:
        argv.extend([tag, sha])
    else:
        argv.extend(['--staging', sha])
    code, out, _err = run_child(
        argv, cwd='/', timeout=budget.timeout(ADAPTER_TIMEOUT))
    if code == 124:
        return {'verdict': 'interrompu',
                'detail': 'helper adapter interrompu (délai)'}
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
    if (verdict not in ADAPTER_VERDICT_CODES
            or ADAPTER_VERDICT_CODES[verdict] != code):
        return {'verdict': 'interrompu',
                'detail': 'rapport du helper adapter illisible ou incohérent '
                          '(code %s)' % code}
    data['schema'] = ADAPTER_SCHEMA
    return data


def _adapter_base(base=None):
    return Path(ADAPTER_BASE if base is None else base)


def snapshot_adapter(base=None):
    """Capture the live adapter link and fixed root files for rollback."""
    base = _adapter_base(base)
    info = installed_venv(base)
    files = {}
    for relative in ADAPTER_RELATIVE:
        path = base / relative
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


def snapshot_adapter_from_source(previous_name, base=None):
    """Rebuild a previous adapter snapshot from its kept source tree.

    The adapter helper keeps only the current and previous src/venv pair;
    when a pass finds the link already on the target without a matching
    receipt, the previous source tree is the coherent state to restore to
    if reconciliation fails red.
    """
    base = _adapter_base(base)
    if not isinstance(previous_name, str) or not VENV_DIR.fullmatch(
            previous_name):
        return None
    suffix = previous_name[len('venv-'):]
    source = base / ('src-' + suffix)
    try:
        if source.is_symlink() or not source.is_dir():
            return None
    except OSError:
        return None
    files = {}
    for relative, origin in ADAPTER_SOURCE.items():
        path = source / origin
        try:
            st = path.lstat()
            if (not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON):
                return None
            files[str(base / relative)] = path.read_bytes()
        except OSError:
            return None
    return {'venv': previous_name, 'prefix': suffix, 'files': files}


def adapter_previous_name(base=None):
    """The previous versioned link target of the adapter, if any."""
    base = _adapter_base(base)
    link = base / 'venv-previous'
    try:
        if not link.is_symlink():
            return ''
        target = link.resolve(strict=True)
    except OSError:
        return ''
    if target.parent != base or not VENV_DIR.fullmatch(target.name):
        return ''
    return target.name


def _file_sha256(path):
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def adapter_receipt_proof(base=None, sha='', venv_name=''):
    """Prove the adapter receipt covers this commit, link and fixed files.

    Returns (proof, why).  A link already pointed at the target is not
    enough: an interrupted helper can leave it switched before writing a
    fresh healthy receipt.  The proof requires the receipt's schema, commit
    and venv name, one SHA-256 per fixed file matching the live bytes, and
    a known verdict.
    """
    base = _adapter_base(base)
    path = base / 'catchup.json'
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON:
            return None, 'reçu adaptateur absent ou illisible'
        with path.open('rb') as stream:
            data = json.loads(stream.read(MAX_JSON + 1).decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None, 'reçu adaptateur absent ou illisible'
    if not isinstance(data, dict) or data.get('schema') != ADAPTER_SCHEMA:
        return None, 'reçu adaptateur absent ou illisible'
    if data.get('sha') != sha:
        return None, "reçu adaptateur d'un autre commit"
    if data.get('venv') != venv_name:
        return None, "reçu adaptateur d'un autre venv"
    files = data.get('files')
    if not isinstance(files, dict):
        return None, 'reçu adaptateur sans empreintes'
    for relative in ADAPTER_RELATIVE:
        expected = files.get(relative)
        current = _file_sha256(base / relative)
        if (not isinstance(expected, str) or len(expected) != 64
                or current != expected):
            return None, 'copies racine adaptateur non conformes au reçu'
    verdict = data.get('verdict')
    if verdict not in ('ok', 'sante-sans-objet', 'sante-non-concluante'):
        return None, 'verdict adaptateur inconnu au reçu'
    return {'verdict': verdict, 'health': data.get('health'),
            'receipt': data}, ''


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
    """Restore the adapter's previous link and fixed files after red health
    or an interrupted helper pass."""
    base = _adapter_base(base)
    try:
        with tempfile.TemporaryDirectory(prefix='.rollback-',
                                         dir=str(work_dir or base)) as temp:
            if previous_name:
                _point_venv(base, previous_name, temp)
            else:
                link = base / 'venv'
                if os.path.lexists(link):
                    link.unlink()
        for path, data in (snapshot.get('files') or {}).items():
            _restore_file(path, data)
    except OSError as exc:
        return {'ok': False, 'reason': type(exc).__name__}
    restored = current_venv_name(base)
    return {'ok': restored == previous_name, 'venv': restored}


# ---------------------------------------------------------------------------
# Receipts, lock, orchestration
# ---------------------------------------------------------------------------

RESTART_SCHEMA = 'ameesh-bureau-goal-catchup-restart/1'
RESTART_FILE = 'restart.json'


def _read_json(path):
    path = Path(path)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON):
            return None
        with path.open('rb') as stream:
            data = json.loads(stream.read(MAX_JSON + 1).decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_receipt(path=None):
    return _read_json(RECEIPT if path is None else path)


def write_atomic(value, path, *, prefix='.json-'):
    """Write one JSON value atomically and durably (temp + fsync + rename)."""
    path = Path(path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n').encode()
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=str(path.parent))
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
    # Best effort: make the rename itself durable after a crash.
    try:
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)


def write_receipt(value, path=None):
    write_atomic(value, RECEIPT if path is None else path, prefix='.receipt-')


def restart_marker_path(base=None):
    return Path(BASE if base is None else base) / RESTART_FILE


def read_restart_marker(path=None):
    """Read the persisted restart intent, or None when absent/incoherent."""
    marker = _read_json(restart_marker_path() if path is None else path)
    if not isinstance(marker, dict):
        return None
    if marker.get('schema') != RESTART_SCHEMA:
        return None
    if not isinstance(marker.get('sha'), str) or not SHA.fullmatch(marker['sha']):
        return None
    was_active = marker.get('was_active')
    if not (was_active is True or was_active is False or was_active is None):
        return None
    return marker


def restart_marker_proof(marker):
    """Whether a marker still holds a pending restart-stop proof.

    ``was_active: true`` records that the unit was running before the
    helper's stop.  The proof authorizes bounded recovery starts: ``recovered_at``
    is only written once a start succeeded, and ``consumed_at`` once the unit
    was seen active again (healthy health check); either one makes the proof
    inactive so a later voluntary stop is never undone.  A proven failed start
    increments ``recovery_failures`` and stays retryable until the bounded
    count is reached; an intention interrupted before start does not consume
    the proof.
    """
    if not isinstance(marker, dict) or marker.get('was_active') is not True:
        return False
    if marker.get('schema') not in (None, RESTART_SCHEMA):
        return False
    if (marker.get('recovered_at') is not None
            or marker.get('consumed_at') is not None):
        return False
    failures = marker.get('recovery_failures')
    if isinstance(failures, int) and failures >= RECOVERY_MAX_FAILURES:
        return False
    return True


def persist_restart_marker(sha, now, step, was_active, *, base=None):
    """Persist the relaunch intent and active state BEFORE stopping the unit.

    A crash or timeout after ``systemctl --user stop`` and before the final
    receipt must still leave proof that the unit was active before the
    relaunch, so the next pass starts it again instead of leaving the bureau
    stopped.  A previous pending ``was_active: true`` proof survives a new
    pass and a new commit SHA: it must never be overwritten by a pass that
    finds the unit stopped because of the interrupted relaunch.  A proof
    already attempted or consumed is not carried over: the next stop is a
    new observation, not a revival of the old one.
    """
    previous = read_restart_marker(restart_marker_path(base))
    if restart_marker_proof(previous):
        was_active = True
    marker = {'schema': RESTART_SCHEMA, 'sha': sha, 'at': now,
              'step': step, 'was_active': was_active}
    write_atomic(marker, restart_marker_path(base), prefix='.restart-')
    return marker


def consume_restart_proof(*, base=None, now=None):
    """Consume a pending proof once the unit is seen active after relaunch.

    Honoured whatever the adapter verdict: once the runner is healthy again
    (or a recovery start succeeded), any later stop of the unit no longer
    belongs to the helper's relaunch and must not be undone.
    """
    path = restart_marker_path(base)
    marker = read_restart_marker(path)
    if not isinstance(marker, dict):
        return None
    if marker.get('consumed_at') is not None:
        return marker
    if marker.get('was_active') is not True:
        return marker
    updated = dict(marker)
    updated['consumed_at'] = time.time() if now is None else now
    write_atomic(updated, path, prefix='.restart-')
    return updated


def consume_restart_proof_for(marker, *, base=None, now=None):
    """Consume the on-disk proof and keep it in the receipt when it matches."""
    consumed = consume_restart_proof(base=base, now=now)
    if isinstance(consumed, dict) and (
            not isinstance(marker, dict)
            or consumed.get('sha') == marker.get('sha')):
        return consumed
    return marker


def start_recovery(*, base=None, budget=None, rollback=False, now=None):
    """Attempt a bounded recovery start authorized by a pending proof.

    The intent (``recovery_intent_at``) is persisted before the ``start``
    call, but only a successful start writes the proof of start
    (``recovered_at``) and consumes the marker (``consumed_at``).  An
    interruption before or during the start call therefore leaves the proof
    pending for the next pass (if the start did happen, the next pass sees
    the unit active and consumes it without starting again).  A proven failed
    start increments ``recovery_failures`` and stays retryable until the
    bounded count, then the marker stops authorizing starts.  Returns
    ``(marker, started)`` with ``started`` None when no attempt was allowed.
    """
    path = restart_marker_path(base)
    marker = read_restart_marker(path)
    if not restart_marker_proof(marker):
        return marker, None
    stamp = time.time() if now is None else now
    intent = dict(marker)
    intent['recovery_intent_at'] = stamp
    write_atomic(intent, path, prefix='.restart-')
    started = bool(start_runtime(budget=budget, rollback=rollback))
    updated = dict(intent)
    if started:
        updated['recovered_at'] = stamp
        updated['consumed_at'] = stamp
    else:
        failures = marker.get('recovery_failures')
        if not isinstance(failures, int) or failures < 0:
            failures = 0
        updated['recovery_failures'] = failures + 1
        updated['recovery_failed_at'] = stamp
    write_atomic(updated, path, prefix='.restart-')
    return updated, started


def recover_restart_intent(*, base=None, budget=None, now=None):
    """Start the bureau unit once from a durable proof, whatever the release.

    The proof is independent of the staging attestation: it is honoured
    before the release read, the retry filters and any new relaunch, even
    when the database read fails or another commit is attested.  Only an
    ``inactive`` unit is restarted, never ``failed``, ``deactivating`` or
    ``maintenance`` (a voluntary stop in progress or a broken unit is not
    the helper's stop); one attempt is allowed per marker.  If the unit is
    already ``active``, the proof is consumed without any start.  Returns
    ``(marker, recovery)``; ``recovery`` is the relaunch record when a start
    was attempted, else None.
    """
    path = restart_marker_path(base)
    marker = read_restart_marker(path)
    if not restart_marker_proof(marker):
        return marker, None
    state = unit_state(budget=budget)
    if state == 'active':
        consumed = consume_restart_proof(base=base, now=now)
        return consumed or marker, None
    if state != 'inactive':
        return marker, None
    marker, started = start_recovery(base=base, budget=budget, now=now)
    if started is None:
        return marker, None
    return marker, {'step': 'relancer', 'start': started, 'recovery': True}


def clear_restart_marker(*, base=None):
    try:
        restart_marker_path(base).unlink()
    except FileNotFoundError:
        pass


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
            adapter_base_path=None, previous=None, budget=None,
            recovery=None, recovery_checked=False):
    """Apply one active release; return (receipt, exit_code)."""
    now = time.time() if now is None else float(now)
    base = Path(BASE)
    budget = budget or Budget()
    bureau_base_path = (bureau_base() if bureau_base_path is None
                        else Path(bureau_base_path))
    adapter_base_path = (Path(ADAPTER_BASE) if adapter_base_path is None
                         else Path(adapter_base_path))
    # Recover a durable restart intent before fetching, deciding or
    # relaunching anything, independently of the active release and its
    # commit SHA.  ``run_locked`` may already have done it with the same
    # pass budget: never start the unit twice in one pass.
    if recovery_checked:
        marker = read_restart_marker(restart_marker_path(base))
    else:
        marker, recovery = recover_restart_intent(
            base=base, budget=budget, now=now)
    work = Path(tempfile.mkdtemp(prefix='.work-', dir=str(base)))
    os.chmod(work, 0o755)
    try:
        fetched = verify_target(active.sha, active.tag, work, budget=budget)
        rt_installed = installed_venv(bureau_base_path)
        ad_installed = installed_venv(adapter_base_path)
        rt_state, rt_reason = update_decision(
            active.sha, fetched.version, rt_installed,
            resolve=fetched.resolve, descends=fetched.descends)
        ad_state, ad_reason = update_decision(
            active.sha, fetched.version, ad_installed,
            resolve=fetched.resolve, descends=fetched.descends)

        marker_current = (isinstance(marker, dict)
                          and marker.get('sha') == active.sha)
        carried = None
        if isinstance(previous, dict) and previous.get('schema') == SCHEMA:
            previous_restart = previous.get('restart')
            if (isinstance(previous_restart, dict)
                    and previous_restart.get('sha') == active.sha):
                carried = previous_restart
        restart = marker if isinstance(marker, dict) else carried
        restart_used = marker_current or carried is not None

        runtime = {'state': 'non-tente',
                   'venv': current_venv_name(bureau_base_path)}
        rt_red = rt_refused = rt_nonconcluant = False
        script = None
        if rt_state != 'refuse':
            script = extract_installer(fetched, work, budget=budget)
        if rt_state == 'install':
            previous_venv = rt_installed['venv'] if rt_installed else ''
            # The installer runs with RELANCE=0; the helper performs the
            # restart itself with a bound above TimeoutStopSec and keeps a
            # recovery start if the stop cut leaves the unit inactive.
            active_before = unit_active(budget=budget)
            code = run_installer(script, 'installer', active.sha,
                                 budget=budget)
            if code != 0:
                rolled = rollback_runtime(script, previous_venv,
                                          bureau_base_path=bureau_base_path,
                                          budget=budget, sha=active.sha,
                                          now=now)
                runtime = {'state': 'retour' if rolled.get('ok') else 'echec',
                           'venv': current_venv_name(bureau_base_path),
                           'previous': previous_venv,
                           'detail': 'installateur code %s' % code,
                           'rollback': rolled}
                rt_red = True
            else:
                relance = None
                if active_before is not False:
                    # Persist the intent atomically before the stop: an
                    # interruption after stop leaves this proof on disk.
                    restart = persist_restart_marker(
                        active.sha, now, 'relancer', active_before, base=base)
                    relance_code = run_installer(script, 'relancer',
                                                 budget=budget)
                    relance = {'step': 'relancer', 'code': relance_code}
                health = runtime_health(bureau_base_path, active.sha[:12],
                                        budget=budget)
                if active_before is True and health.get('state') == 'inactive':
                    recovered_marker, started = start_recovery(
                        base=base, budget=budget, now=now)
                    if isinstance(recovered_marker, dict):
                        restart = recovered_marker
                    if started is not None:
                        relance = dict(relance or {}, step='relancer',
                                       start=started)
                    if started:
                        health = runtime_health(bureau_base_path,
                                                active.sha[:12],
                                                budget=budget)
                if health.get('verdict') == 'sain':
                    restart = consume_restart_proof_for(
                        restart, base=base, now=now)
                    runtime = {'state': 'installe',
                               'venv': current_venv_name(bureau_base_path),
                               'previous': previous_venv, 'health': health}
                    if relance is not None:
                        runtime['relance'] = relance
                elif health.get('verdict') == 'rouge':
                    rolled = rollback_runtime(
                        script, previous_venv,
                        bureau_base_path=bureau_base_path, budget=budget,
                        sha=active.sha, now=now)
                    runtime = {
                        'state': 'retour' if rolled.get('ok') else 'echec',
                        'venv': current_venv_name(bureau_base_path),
                        'previous': previous_venv, 'health': health,
                        'rollback': rolled}
                    if relance is not None:
                        runtime['relance'] = relance
                    rt_red = True
                else:
                    runtime = {'state': 'installe',
                               'venv': current_venv_name(bureau_base_path),
                               'previous': previous_venv, 'health': health}
                    if relance is not None:
                        runtime['relance'] = relance
                    rt_nonconcluant = True
        elif rt_state in ('already', 'conserve'):
            expected = rt_installed['prefix'] if rt_installed else ''
            health = runtime_health(bureau_base_path, expected, budget=budget)
            relance = recovery
            if (health.get('state') == 'inactive'
                    and restart_marker_proof(restart)
                    and recovery is None):
                # A relaunch was attempted while the unit was active before:
                # an interrupted stop must not leave the bureau off across
                # passes.  The proof is honoured regardless of the active
                # commit SHA, but never start twice in the same pass.
                recovered_marker, started = start_recovery(
                    base=base, budget=budget, now=now)
                if isinstance(recovered_marker, dict):
                    restart = recovered_marker
                if started is not None:
                    relance = {'step': 'relancer', 'start': started,
                               'recovery': True}
                if started:
                    health = runtime_health(bureau_base_path, expected,
                                            budget=budget)
            if health.get('verdict') == 'sain':
                restart = consume_restart_proof_for(
                    restart, base=base, now=now)
                runtime = {'state': 'deja' if rt_state == 'already'
                           else 'conserve',
                           'venv': current_venv_name(bureau_base_path),
                           'health': health, 'detail': rt_reason}
                if relance is not None:
                    runtime['relance'] = relance
            elif health.get('verdict') == 'rouge':
                if restart_used:
                    runtime = {
                        'state': 'sante-ko',
                        'venv': current_venv_name(bureau_base_path),
                        'health': health,
                        'detail': 'unité déjà relancée pour ce commit : '
                                  'pas de nouveau redémarrage'}
                    rt_red = True
                else:
                    active_before = unit_active(budget=budget)
                    restart = persist_restart_marker(
                        active.sha, now, 'relancer', active_before, base=base)
                    code = run_installer(script, 'relancer', budget=budget)
                    relance = {'step': 'relancer', 'code': code}
                    health2 = runtime_health(bureau_base_path, expected,
                                             budget=budget)
                    if (active_before is True
                            and health2.get('state') == 'inactive'):
                        recovered_marker, started = start_recovery(
                            base=base, budget=budget, now=now)
                        if isinstance(recovered_marker, dict):
                            restart = recovered_marker
                        if started is not None:
                            relance['start'] = started
                        if started:
                            health2 = runtime_health(
                                bureau_base_path, expected, budget=budget)
                    if health2.get('verdict') == 'sain':
                        restart = consume_restart_proof_for(
                            restart, base=base, now=now)
                        runtime = {
                            'state': 'relance',
                            'venv': current_venv_name(bureau_base_path),
                            'health': health2, 'detail': rt_reason,
                            'relance': relance}
                    elif health2.get('verdict') == 'rouge':
                        runtime = {
                            'state': 'sante-ko',
                            'venv': current_venv_name(bureau_base_path),
                            'health': health2,
                            'detail': 'relance code %s' % code,
                            'relance': relance}
                        rt_red = True
                    else:
                        runtime = {
                            'state': 'deja' if rt_state == 'already'
                            else 'conserve',
                            'venv': current_venv_name(bureau_base_path),
                            'health': health2,
                            'detail': 'relance code %s' % code,
                            'relance': relance}
                        rt_nonconcluant = True
            else:
                runtime = {'state': 'deja' if rt_state == 'already'
                           else 'conserve',
                           'venv': current_venv_name(bureau_base_path),
                           'health': health, 'detail': rt_reason}
                if relance is not None:
                    runtime['relance'] = relance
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
            if ad_state == 'conserve':
                adapter = {'state': 'conserve',
                           'venv': current_venv_name(adapter_base_path),
                           'detail': ad_reason}
            else:
                proof, why = adapter_receipt_proof(
                    adapter_base_path, active.sha, ad_installed['venv'])
                if proof is not None:
                    adapter = {'state': 'deja',
                               'venv': current_venv_name(adapter_base_path),
                               'verdict': proof['verdict'],
                               'health': proof.get('health'),
                               'detail': ad_reason}
                    if proof['verdict'] == 'sante-non-concluante':
                        ad_nonconcluant = True
                else:
                    # The link already points at the target, but no matching
                    # receipt proves the fixed files and health: reconcile
                    # with the adapter helper before concluding anything.
                    snapshot = snapshot_adapter(adapter_base_path)
                    previous_name = adapter_previous_name(adapter_base_path)
                    parsed = adapter_catchup(active.tag, active.sha,
                                             budget=budget)
                    verdict = parsed.get('verdict')
                    if verdict in ('ok', 'sante-sans-objet'):
                        adapter = {
                            'state': 'reconcilie',
                            'verdict': verdict,
                            'venv': current_venv_name(adapter_base_path),
                            'health': parsed.get('health'),
                            'detail': why}
                    elif verdict == 'sante-non-concluante':
                        adapter = {
                            'state': 'reconcilie',
                            'verdict': verdict,
                            'venv': current_venv_name(adapter_base_path),
                            'health': parsed.get('health'),
                            'detail': why}
                        ad_nonconcluant = True
                    elif verdict == 'sante-ko':
                        prev_snapshot = snapshot_adapter_from_source(
                            previous_name, adapter_base_path)
                        if prev_snapshot is not None:
                            rolled = rollback_adapter(
                                previous_name, prev_snapshot,
                                base=adapter_base_path)
                        else:
                            rolled = {'ok': False,
                                      'reason': 'instantané précédent '
                                                'indisponible'}
                        adapter = {
                            'state': 'retour' if rolled.get('ok')
                            else 'echec',
                            'verdict': verdict,
                            'venv': current_venv_name(adapter_base_path),
                            'previous': previous_name,
                            'health': parsed.get('health'),
                            'rollback': rolled, 'detail': why}
                        ad_red = True
                    else:
                        prev_snapshot = snapshot_adapter_from_source(
                            previous_name, adapter_base_path)
                        if prev_snapshot is not None:
                            restored = rollback_adapter(
                                previous_name, prev_snapshot,
                                base=adapter_base_path)
                        else:
                            restored = rollback_adapter(
                                '', snapshot, base=adapter_base_path)
                        state = ('refuse' if verdict == 'refus'
                                 else 'interrompu')
                        adapter = {
                            'state': state,
                            'verdict': verdict or 'interrompu',
                            'venv': current_venv_name(adapter_base_path),
                            'previous': previous_name,
                            'detail': parsed.get('detail') or why,
                            'restauration': restored}
                        if not restored.get('ok'):
                            adapter['echec_restauration'] = (
                                restored.get('reason') or 'état partiel')
                        if verdict == 'refus':
                            ad_refused = True
                        else:
                            ad_nonconcluant = True
        else:
            snapshot = snapshot_adapter(adapter_base_path)
            previous_adapter = ad_installed['venv'] if ad_installed else ''
            parsed = adapter_catchup(active.tag, active.sha, budget=budget)
            verdict = parsed.get('verdict')
            if verdict in ('ok', 'sante-sans-objet'):
                adapter = {'state': 'installe', 'verdict': verdict,
                           'venv': current_venv_name(adapter_base_path),
                           'previous': previous_adapter,
                           'health': parsed.get('health')}
            elif verdict == 'sante-ko':
                rolled = rollback_adapter(
                    previous_adapter, snapshot, base=adapter_base_path)
                adapter = {
                    'state': 'retour' if rolled.get('ok') else 'echec',
                    'verdict': verdict,
                    'venv': current_venv_name(adapter_base_path),
                    'previous': previous_adapter,
                    'health': parsed.get('health'),
                    'rollback': rolled}
                ad_red = True
            elif verdict == 'sante-non-concluante':
                adapter = {'state': 'installe', 'verdict': verdict,
                           'venv': current_venv_name(adapter_base_path),
                           'previous': previous_adapter,
                           'health': parsed.get('health')}
                ad_nonconcluant = True
            else:
                # A refusal the helper reported, or an interrupted /
                # incoherent report: restore the previous snapshot before
                # concluding, so a partial switch never survives.
                restored = rollback_adapter(
                    previous_adapter, snapshot, base=adapter_base_path)
                state = ('refuse' if verdict == 'refus' else 'interrompu')
                adapter = {
                    'state': state,
                    'verdict': verdict or 'interrompu',
                    'venv': current_venv_name(adapter_base_path),
                    'previous': previous_adapter,
                    'detail': parsed.get('detail') or 'rapport illisible',
                    'restauration': restored}
                if not restored.get('ok'):
                    adapter['echec_restauration'] = (
                        restored.get('reason') or 'état partiel')
                if verdict == 'refus':
                    ad_refused = True
                else:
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
            'tag': active.tag or '',
            'anchor': 'release' if active.tag else 'staging',
            'runtime': runtime, 'adapter': adapter,
        }
        restored_previous = (
            runtime.get('state') == 'retour'
            or adapter.get('state') == 'retour'
            or (adapter.get('state') == 'interrompu'
                and isinstance(adapter.get('restauration'), dict)
                and adapter['restauration'].get('ok') is True))
        receipt['rollback'] = restored_previous
        if restart is not None:
            receipt['restart'] = restart
        if verdict == 'sante-ko':
            receipt['red'] = True
        if verdict == 'ok':
            try:
                clear_restart_marker(base=base)
            except OSError:
                pass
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


def retry_wait(previous, sha, *, now, force=False):
    """Whether an identical failed commit must wait before a new attempt.

    Returns the report reason, or None when a pass may proceed.  A red
    health attempt (rollback or relancer) waits LONG_RETRY_S so the same
    commit is never reinstalled/restarted every 15 minutes; a refusal or a
    non-conclusive observation waits RETRY_S (no full clone every minute).
    """
    if force or not isinstance(previous, dict):
        return None
    if previous.get('schema') != SCHEMA or previous.get('sha') != sha:
        return None
    verdict = previous.get('verdict')
    if verdict == 'sante-ko' or previous.get('red') is True:
        wait = LONG_RETRY_S
    elif verdict in ('refus', 'sante-non-concluante'):
        wait = RETRY_S
    else:
        return None
    at = previous.get('at')
    if not isinstance(at, (int, float)):
        return None
    if float(now) - float(at) < wait:
        return ('nouvel essai différé après santé rouge'
                if wait == LONG_RETRY_S else 'nouvel essai après échec')
    return None


def run_locked(*, force=False):
    budget = Budget()
    _marker, recovery = recover_restart_intent(base=BASE, budget=budget)
    try:
        active = read_active_release()
    except (Refused, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        value = {'schema': SCHEMA, 'verdict': 'sante-non-concluante',
                 'at': time.time(), 'detail': 'release active illisible: ' + reason[:150]}
        if recovery is not None:
            value['relance'] = recovery
        # A transient read failure never overwrites the last receipt: the
        # retry delay of a previous red health must survive it.
        _emit(value, receipt=False)
        return 3
    if active is None:
        value = {'schema': SCHEMA, 'verdict': 'sante-non-concluante',
                 'at': time.time(), 'detail': 'aucune release active attestée'}
        if recovery is not None:
            value['relance'] = recovery
        _emit(value, receipt=False)
        return 3
    previous = read_receipt()
    bureau_path = bureau_base()
    if fast_path(previous, active, bureau_base_path=bureau_path,
                 adapter_base_path=ADAPTER_BASE):
        try:
            clear_restart_marker(base=BASE)
        except OSError:
            pass
        value = {'schema': SCHEMA, 'verdict': 'a-jour',
                 'sha': active.sha, 'already': True}
        if recovery is not None:
            value['relance'] = recovery
        print(json.dumps(value, ensure_ascii=False, sort_keys=True),
              flush=True)
        return 0
    wait = retry_wait(previous, active.sha, now=time.time(), force=force)
    if wait is not None:
        value = {'schema': SCHEMA, 'verdict': 'reporte',
                 'sha': active.sha, 'detail': wait}
        if recovery is not None:
            value['relance'] = recovery
        print(json.dumps(value, ensure_ascii=False, sort_keys=True),
              flush=True)
        return 0
    try:
        receipt, code = execute(active, bureau_base_path=bureau_path,
                                adapter_base_path=ADAPTER_BASE,
                                previous=previous, budget=budget,
                                recovery=recovery, recovery_checked=True)
    except Refused as exc:
        receipt = {
            'schema': SCHEMA, 'verdict': 'refus', 'at': time.time(),
            'sha': active.sha, 'tag': active.tag or '',
            'anchor': 'release' if active.tag else 'staging',
            'detail': str(exc)[:300],
        }
        if (isinstance(previous, dict) and previous.get('schema') == SCHEMA
                and previous.get('sha') == active.sha):
            if isinstance(previous.get('restart'), dict):
                receipt['restart'] = previous['restart']
            if previous.get('verdict') == 'sante-ko' or previous.get(
                    'red') is True:
                receipt['red'] = True
        if 'restart' not in receipt:
            marker = read_restart_marker()
            if isinstance(marker, dict):
                receipt['restart'] = marker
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

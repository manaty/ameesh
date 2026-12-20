#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""#6252: the five operator commands of one enrolled VM (README step 5).

    vm-commande.py <quiesce|halt|halted|health|reconcile> <cible.json>

Run by the adapter worker (`run_probe`): fixed absolute argv, no shell,
outputs discarded (except health's one bounded line, #8072), a scrubbed
environment (`PATH`, `LANG`), at most `io_timeout_s`. This program adds
nothing to that environment and passes nothing of it on: every child gets
the same two variables, so no cloud secret is ever inherited. Host, user,
key and known_hosts come from the operator's private target file
`cible.json` (one per VM, 0600, no link), never from code: no client or host name is written here.

Exit codes follow the worker (#6073): 0 proven, 75 (EX_TEMPFAIL) health
turn still in flight, anything else not proven. The worker reads every
non-zero code of quiesce, halted and reconcile as "pending", and halt's code
as nothing at all; failure is a wait, never an effect.

- quiesce: read-only. No turn of the host running in the native base, the
  native control closed (`draining`), then the operator's remote checks.
- halt: the halt marker is written first (intent), then the remote in-guest
  poweroff of this VM alone, bounded; a dropped connection is expected.
- halted: 0 only when the operator SSH of this VM no longer answers within
  its bound. Authentication or host-key refusals are not silence. A witness,
  never a proof alone: the worker also requires `stopped in place`.
- health: bound to the native control (`returning`, claims closed,
  `return_probe` = `probe_agent`, generation, epoch, admission time). The
  probe turn is launched ONCE per admission, asynchronously, with a fresh
  nonce recorded before the launch; until the remote receipt of that very
  nonce is complete (delivered, acknowledged, turn ended, verdict ok) the
  answer is 75. A receipt of another nonce, generation, epoch or probe is
  old and never accepted; delivery alone is not completion. Then the remote
  health checks (version/mode, runners, doctor, mail) and, after an adapter
  halt, the end of the previous boot's journal (`journalctl -b -1`,
  read-only) must pass. #8072: health prints ONE bounded line on stdout,
  built from fixed words and validated fields only (see `Commande.said`):
  the stage reached and the receipt's verdict and booleans. The worker
  journals it, so a return that does not complete reads without a remote
  inspection. Never a remote byte, a path, a full nonce or a secret.
  #10934: a remote 75 (EX_TEMPFAIL) during the health checks is a bounded
  wait (`checks=wait`, exit 75), not a failure; a remote refusal's fixed
  `vm-remote motif=<word>` on stderr becomes the validated `motif` field.
- reconcile: closed return only (never opens claims, never forces `lost`),
  then the operator's remote reconciliation commands.

The native VM endpoint (#6276), remote/vm-remote.py, implements probe_start,
probe_receipt and closed reconciliation under a forced SSH command. The
operator enrolls the VM account and its fixed version/mode and doctor checks
(see README, "Commandes natives dans la VM").
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import sys
import time

VERBS = ('quiesce', 'halt', 'halted', 'health', 'reconcile')
WAIT = 75  # ameesh.host_release.ADAPTER_WAIT_CODE, EX_TEMPFAIL
#: #9645: the previous-boot proof used to run after the slow doctor, inside
#: the same 9 s, and was never launched (`left() <= 0` -> 'unstarted' ->
#: transport -> WAIT). It owns this slice of the same total and runs before
#: the checks; measured at 1.5 s by hand (bureau #241110).
PREVIOUS_BOOT_BUDGET_S = 2.5
#: #9645: a stage that keeps missing its slice is a named ko after this many
#: returns, so a wait cannot repeat without end. Progress between attempts is
#: durable (`Commande.progress`); a 255 or a pending receipt never counts.
MAX_STAGE_TRIES = 3
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
OUTPUT = 65536
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
USER = re.compile(r'[a-z_][a-z0-9_-]{0,31}\Z')
DESTINATION = re.compile(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}\Z')
NONCE = re.compile(r'[0-9a-f]{32}\Z')
#: The only substitutions, in `probe_start` and `probe_receipt` alone.
FIELDS = ('host', 'probe_agent', 'generation', 'release_epoch', 'nonce')
REMOTE = {'quiesce': 'many', 'halt': 'one', 'alive': 'one', 'probe_start': 'one',
          'probe_receipt': 'one', 'health': 'many', 'previous_boot': 'one',
          'reconcile': 'many'}
KEYS = {'host', 'probe_agent', 'ssh', 'state_dir', 'ameesh_config', 'budget_s',
        'previous_boot_end', 'remote'}
SSH_KEYS = {'executable', 'destination', 'user', 'port', 'identity_file',
            'known_hosts', 'connect_timeout_s'}
#: ssh's own refusals: the VM answered, so it is not silent (halted).
ANSWERED = ('Permission denied', 'Host key verification failed',
            'REMOTE HOST IDENTIFICATION HAS CHANGED', 'No ED25519 host key',
            'Too many authentication failures')


#: #8072: the only words and values of the health line (`Commande.said`).
REPORT = {'stage': ('control', 'admission', 'launched', 'receipt', 'checks',
                    'previous-boot', 'done'),
          'answer': ('ok', 'transport', 'failed', 'unstarted', 'timeout'),
          'verdict': ('ok', 'ko', 'pending'),
          'delivered': ('true', 'false', 'absent'),
          'acknowledged': ('true', 'false', 'absent'),
          'turn_ended': ('true', 'false', 'absent'),
          # #10934: `wait` is a remote 75 (EX_TEMPFAIL) on a health check
          # (native `runners`, `mail`): a bounded wait, never a failure.
          'checks': ('ok', 'transport', 'wait', 'failed', 'unstarted', 'timeout'),
          'previous_boot': ('ok', 'transport', 'failed', 'unstarted', 'timeout'),
          # #10934: fixed words of `vm-remote.py` MOTIFS (plus its generic
          # `error` and the two local refusals `busy`/`output`); same table as
          # `HEALTH_REPORT` in src/ameesh/vm_adapter.py.
          'motif': ('argv', 'busy', 'checks', 'command', 'deadline', 'deposit',
                    'document', 'enrollment', 'error', 'freshness', 'gate',
                    'identity', 'lock', 'login', 'nonce', 'output', 'path',
                    'probe', 'root', 'state', 'verb')}
MOTIF_LINE = re.compile(r'vm-remote motif=([a-z]+)\Z')


class Refus(ValueError):
    pass


def _private(path, *, directory=False, readable_by_others=False):
    """Operator-owned, not a link, not writable (nor readable) by others."""
    info = os.lstat(path)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    mask = 0o022 if readable_by_others else 0o077
    if (not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & mask
            or (not directory and info.st_nlink != 1)):
        raise Refus('private operator-owned path required')


def read_json(path, *, limit=OUTPUT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > limit):
            raise Refus('private operator-owned file required')
        try:
            return json.loads(stream.read(limit + 1))
        except ValueError:
            raise Refus('invalid private JSON') from None


def _absolute(value):
    if (not isinstance(value, str) or not value.startswith('/') or '\x00' in value
            or '..' in Path(value).parts):
        raise Refus('absolute operator path required')
    return value


def _argv(value, *, templated=False):
    if (not isinstance(value, list) or not value
            or not all(isinstance(a, str) and a and '\x00' not in a and '\n' not in a
                       for a in value)):
        raise Refus('fixed remote argv required')
    if not value[0].startswith('/'):
        raise Refus('absolute remote executable required')
    if not templated and any('{' + f + '}' in a for a in value for f in FIELDS):
        raise Refus('substitution outside the probe commands')
    return list(value)


def target(value):
    """Validate one operator target document (`cible.json`); returns it."""
    if not isinstance(value, dict) or set(value) - KEYS or set(KEYS) - set(value) - {'budget_s'}:
        raise Refus('invalid target document')
    for key in ('host', 'probe_agent'):
        if not isinstance(value[key], str) or not NAME.fullmatch(value[key]):
            raise Refus('invalid host or probe agent')
    ssh = value['ssh']
    if not isinstance(ssh, dict) or set(ssh) != SSH_KEYS:
        raise Refus('invalid ssh access')
    for key in ('executable', 'identity_file', 'known_hosts'):
        _absolute(ssh[key])
    if not isinstance(ssh['destination'], str) or not DESTINATION.fullmatch(ssh['destination']):
        raise Refus('invalid ssh destination')
    if not isinstance(ssh['user'], str) or not USER.fullmatch(ssh['user']):
        raise Refus('invalid ssh user')
    port = ssh['port']
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise Refus('invalid ssh port')
    budget = value.setdefault('budget_s', 9)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 1 <= budget <= 9.5:
        raise Refus('command budget must stay under the 10 s worker bound')
    connect = ssh['connect_timeout_s']
    if isinstance(connect, bool) or not isinstance(connect, int) or not 1 <= connect < budget:
        raise Refus('invalid ssh connect timeout')
    _absolute(value['state_dir'])
    _absolute(value['ameesh_config'])
    try:
        re.compile(value['previous_boot_end'])
    except (TypeError, re.error):
        raise Refus('invalid previous boot pattern') from None
    remote = value['remote']
    if not isinstance(remote, dict) or set(remote) != set(REMOTE):
        raise Refus('the remote commands are exactly ' + ', '.join(sorted(REMOTE)))
    for key, shape in REMOTE.items():
        templated = key in ('probe_start', 'probe_receipt')
        if shape == 'one':
            _argv(remote[key], templated=templated)
        elif not isinstance(remote[key], list) or not remote[key]:
            raise Refus('fixed remote argv list required')
        else:
            for argv in remote[key]:
                _argv(argv)
    return value


def run(argv, timeout, *, capture=False):
    """(code, stdout, stderr); code None when the command did not end in time
    or could not start (`started` False). Outputs bounded, never printed."""
    sink = subprocess.PIPE if capture else subprocess.DEVNULL
    try:
        done = subprocess.run(argv, env=dict(ENV), stdin=subprocess.DEVNULL, stdout=sink,
                              stderr=sink, timeout=max(timeout, 0.1), check=False)
    except subprocess.TimeoutExpired:
        return None, b'', b''
    except (OSError, subprocess.SubprocessError):
        return 'unstarted', b'', b''
    return done.returncode, (done.stdout or b'')[:OUTPUT + 1], (done.stderr or b'')[:OUTPUT + 1]


class Natif:
    """Read-only view of the native base, the one the worker reads."""

    def __init__(self, path):
        from ameesh import config, db as db_mod
        from ameesh.storage.postgres.vm_adapter import Queue
        self.db = db_mod.connect(config.load_file(path), writer=False)
        self.queue = Queue(self.db)

    @classmethod
    def of(cls, db):
        from ameesh.storage.postgres.vm_adapter import Queue
        natif = cls.__new__(cls)
        natif.db, natif.queue = db, Queue(db)
        return natif

    def control(self, host):
        control = self.queue.control(host)
        if control:
            control = dict(control, return_probe=self.queue.return_probe(host))
        return control

    def admitted(self, host, generation, epoch):
        return self.queue.result_since(dict(host=host, generation=generation,
                                            release_epoch=epoch, state='busy'),
                                       'probe admitted')

    def now(self):
        return self.queue.now()

    def running_turns(self, host):
        return int(self.db.query("SELECT count(*) AS n FROM turn_resources "
                                 "WHERE host=%s AND status='running'", (host,))[0]['n'])

    def close(self):
        close = getattr(self.db, 'close', None)
        if close:
            close()


class Commande:
    def __init__(self, cible, *, natif, runner=run, clock=time.monotonic):
        self.t, self.natif, self.runner, self.clock = cible, natif, runner, clock
        self.deadline = clock() + cible['budget_s']
        self.stage_deadline = None
        self.state = Path(cible['state_dir'])

    # -- transport -----------------------------------------------------------
    def left(self):
        left = self.deadline - self.clock()
        if self.stage_deadline is not None:
            left = min(left, self.stage_deadline - self.clock())
        return left

    def stage_budget(self, seconds=None):
        """Bound one stage inside the command's budget (None: no stage bound).

        #9645: every stage of a return owns a slice of the same total, so a
        slow stage cannot leave the next one unstarted. A stage that cannot
        start or answer inside its slice is a named ko (see `ssh`), never an
        endless transport wait.
        """
        self.stage_deadline = None if seconds is None else self.clock() + seconds

    def ssh(self, remote, *, capture=False, alive=False):
        s = self.t['ssh']
        connect = min(s['connect_timeout_s'], max(1, int(self.left())))
        argv = [s['executable'], '-F', 'none', '-T', '-x', '-a', '-n',
                '-p', str(s['port']), '-l', s['user'], '-i', s['identity_file'],
                '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
                '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + s['known_hosts'],
                '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'UpdateHostKeys=no',
                '-o', 'PasswordAuthentication=no', '-o', 'KbdInteractiveAuthentication=no',
                '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
                '-o', 'ClearAllForwardings=yes', '-o', 'LogLevel=ERROR',
                '-o', 'ConnectTimeout=%d' % connect,
                '-o', 'ServerAliveInterval=1', '-o', 'ServerAliveCountMax=2',
                '--', s['destination'], shlex.join(remote)]
        if self.left() <= 0:
            return 'unstarted', b'', b''  # never read as a silent VM
        code, out, err = self.runner(argv, self.left(), capture=capture or alive)
        if code is None and self.stage_deadline is not None:
            # #9645: the stage had its own slice and did not answer inside it.
            # Retrying the same slice would wait forever, so name the ko.
            return 'timeout', out, err
        return code, out, err

    def checks(self, key):
        """Every remote argv of `key` answers 0, in order, within the budget."""
        return self.outcome(key) == 'ok'

    def outcome(self, key):
        """'ok', 'transport' (ssh's own 255), 'unstarted'/'timeout' (the
        stage could not start or did not answer inside its slice) or 'failed'
        (a remote command answered non-zero). Stops at the first argv that is
        not 'ok'; `self.step` is its 1-based rank."""
        for rank, argv in enumerate(self.t['remote'][key], 1):
            self.step = rank
            # #9645: each remote check owns the remaining budget, so a slow
            # one is a named ko instead of starving the next behind a wait.
            self.stage_budget(max(0.0, self.left()))
            verdict = transport(self.ssh(argv)[0])
            self.stage_budget(None)
            if verdict != 'ok':
                return verdict
        return 'ok'

    def health_checks(self, progress):
        """Replay the whole health suite on each attempt, in order.

        #9645: a check that passed on an earlier tick is not a proof for this
        one — the guest may have changed while a later check was running (a
        runner stopping during a slow doctor). The suite is replayed from
        zero every tick, so the ready is backed by a single fresh pass; only
        the receipt is durable. Each check owns the remaining budget.
        #10934: a remote 75 (EX_TEMPFAIL) is a wait, not a failure: the
        native `runners`/`mail` endpoints answer it while the host gate is
        not yet quiet. It returns 75 to the worker, bounded by
        `health_deadline_s`, and never re-admits the probe on every tick.
        A remote refusal's fixed motif is read from stderr only when it is
        one of the closed words of `REPORT['motif']`; any other byte is
        dropped.
        """
        checks = self.t['remote']['health']
        for index, command in enumerate(checks, 1):
            self.step = index
            self.stage_budget(max(0.0, self.left()))
            code, _out, err = self.ssh(command, capture=True)
            self.stage_budget(None)
            verdict = health_transport(code)
            if verdict != 'ok':
                if verdict == 'failed':
                    word = remote_motif(err)
                    if word is not None:
                        self.note(motif=word)
                if verdict in ('unstarted', 'timeout'):
                    if progress['stage'] == 'check':
                        progress['tries'] += 1
                    else:
                        progress.update(stage='check', tries=1)
                    self.save('checks', progress)
                return verdict
        return 'ok'

    # -- #8072: the bounded health line -----------------------------------------
    def note(self, **fields):
        for key, value in fields.items():
            if key == 'step':
                if type(value) is int and 0 < value < 100:
                    self.report[key] = str(value)
            elif value in REPORT.get(key, ()):
                self.report[key] = value

    def said(self):
        """The health line: host (enrolled name), the first 8 hex digits of
        the nonce (enough to match the probe turn's log, useless as an ack)
        and fixed words. Anything unexpected is left out, never echoed."""
        fields = ['host=' + self.t['host']]
        nonce = str((getattr(self, 'launch', None) or {}).get('nonce') or '')
        if NONCE.fullmatch(nonce):
            fields.append('nonce=' + nonce[:8])
        fields += ['%s=%s' % (k, self.report[k]) for k in (*REPORT, 'step')
                   if k in self.report]
        return 'health ' + ' '.join(fields)

    def preflight(self):
        s = self.t['ssh']
        _private(s['identity_file'])
        _private(s['known_hosts'], readable_by_others=True)
        _private(self.t['state_dir'], directory=True)
        _private(self.t['ameesh_config'])

    # -- private state ---------------------------------------------------------
    def path(self, name):
        # One shared StateDirectory: `<name>.<host>.json` per VM.
        return self.state / ('%s.%s.json' % (name, self.t['host']))

    def load(self, name):
        try:
            return read_json(self.path(name))
        except FileNotFoundError:
            return None

    def save(self, name, value):
        path = self.path(name)
        tmp = self.state / ('.%s.%s' % (path.name, secrets.token_hex(4)))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        # The intent survives a crash only once the directory entry is durable.
        directory = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def progress(self, launch):
        """#9645: the durable progress of this very launch's return.

        The return is retried tick after tick with the same probe. The receipt
        is kept once proven (an immutable fact of the launch), and the misses
        are counted so a wait is bounded; the health suite itself is replayed
        every tick and never trusted from a previous one. A new launch (nonce,
        generation, epoch) starts from zero; anything unreadable is also zero,
        never trusted.
        """
        key = {k: launch[k] for k in FIELDS}
        value = self.load('checks')
        if (not isinstance(value, dict) or {k: value.get(k) for k in key} != key
                or type(value.get('tries')) is not int or value['tries'] < 0
                or type(value.get('receipt')) is not bool):
            value = dict(key, stage=None, tries=0, receipt=False)
        return value

    def exclusive(self):
        """The operator lock of this VM, held by the caller until it closes
        the returned descriptor. Two worker invocations may run the same verb
        at once (health and reconcile run before the worker's own lock): the
        read, decision, persistence and launch of a probe are one critical
        section. Never waits: a busy VM answers like a wait."""
        fd = os.open(self.path('lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600)
        try:
            _private(self.path('lock'))
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def drop(self, name):
        try:
            os.unlink(self.path(name))
        except FileNotFoundError:
            pass

    # -- verbs ---------------------------------------------------------------
    def control(self, mode):
        control = self.natif.control(self.t['host'])
        if not control or control['claims_open'] or control['mode'] != mode:
            raise Refus('native control not closed ' + mode)
        return control

    def quiesce(self):
        self.control('draining')
        if self.natif.running_turns(self.t['host']):
            return 1
        return 0 if self.checks('quiesce') else 1

    def halt(self):
        self.control('draining')
        if self.natif.running_turns(self.t['host']):
            return 1
        # Intent first: health checks the previous boot's end after our halt.
        self.save('halt', {'host': self.t['host'], 'at': self.natif.now()})
        code = self.ssh(self.t['remote']['halt'])[0]
        # The guest drops the connection while powering off (255) or keeps
        # it until our bound (None): both are expected; the code proves nothing.
        return 0 if code in (0, 255, None) else 1

    def halted(self):
        code, _out, err = self.ssh(self.t['remote']['alive'], alive=True)
        if code == 'unstarted' or code == 0:
            return 1
        if code is None:
            return 0
        if code == 255 and not any(m.encode() in err for m in ANSWERED):
            return 0
        return 1

    def key(self, control):
        return {'host': self.t['host'], 'probe_agent': self.t['probe_agent'],
                'generation': control['generation'], 'release_epoch': control['release_epoch']}

    def substituted(self, argv, fields):
        out = []
        for arg in argv:
            for name in FIELDS:
                arg = arg.replace('{' + name + '}', str(fields[name]))
            out.append(arg)
        return out

    def health(self):
        self.report, self.launch, self.step = {'stage': 'control'}, None, 0
        try:
            return self._health()
        finally:
            # One line, whatever the exit (refusal, wait, base unavailable).
            print(self.said(), flush=True)

    def _health(self):
        control = self.control('returning')
        if control.get('return_probe') != self.t['probe_agent']:
            return 1
        self.note(stage='admission')
        key = self.key(control)
        admitted = self.natif.admitted(self.t['host'], key['generation'], key['release_epoch'])
        if admitted is None:
            return 1
        launch = self.load('probe')
        if (not isinstance(launch, dict) or {k: launch.get(k) for k in key} != key
                or not isinstance(launch.get('launched_at'), (int, float))
                or launch['launched_at'] < admitted
                or not NONCE.fullmatch(str(launch.get('nonce')))):
            # Once per admission: the nonce is durable before the launch, so a
            # lost answer or a crash never launches a second probe turn.
            launch = dict(key, nonce=secrets.token_hex(16), launched_at=self.natif.now())
            self.save('probe', launch)
            self.drop('checks')  # a new launch starts its health checks from zero
            self.launch = launch
            self.note(stage='launched')
            code, _out, err = self.ssh(
                self.substituted(self.t['remote']['probe_start'], launch), capture=True)
            if transport(code) == 'failed':
                word = remote_motif(err)
                if word is not None:
                    self.note(motif=word)
            return WAIT
        self.launch = launch
        progress = self.progress(launch)
        self.note(stage='receipt')
        if not progress['receipt']:
            # #9645: the receipt reserves the previous-boot slice, so a slow
            # receipt cannot leave the one-time proof unstarted. Once this
            # very launch's receipt is proven, the next tick skips the read:
            # a receipt is durable for its nonce, and the budget goes to the
            # stages that are not done yet.
            self.stage_budget(max(1.0, self.t['budget_s'] - PREVIOUS_BOOT_BUDGET_S))
            code, out, err = self.ssh(self.substituted(self.t['remote']['probe_receipt'], launch),
                                      capture=True)
            self.stage_budget(None)
            answer = transport(code)
            self.note(answer=answer)
            if answer == 'failed':
                word = remote_motif(err)
                if word is not None:
                    self.note(motif=word)
            if answer in ('unstarted', 'timeout'):
                if progress['stage'] == 'receipt':
                    progress['tries'] += 1
                else:
                    progress.update(stage='receipt', tries=1)
                self.save('checks', progress)
                return 1 if progress['tries'] >= MAX_STAGE_TRIES else WAIT
            if progress['stage'] == 'receipt':
                progress.update(stage=None, tries=0)
                self.save('checks', progress)
            verdict = receipt(out, launch) if code == 0 else 'pending'
            self.note(verdict=verdict, **(receipt_flags(out, launch) if code == 0 else {}))
            if verdict != 'ok':
                return WAIT if verdict == 'pending' else 1
            progress.update(receipt=True, stage=None, tries=0)
            self.save('checks', progress)
        if self.load('halt') is not None:
            # #9645: the halt's previous-boot proof is a one-time, independent
            # stage. It owns a slice of the budget, taken before the slow
            # health checks; a slice that keeps expiring is a named ko after
            # MAX_STAGE_TRIES, never an endless transport wait. Once it
            # passes, the marker is dropped: a retry of the checks then gets
            # the whole remaining budget and resumes where it stopped.
            self.stage_budget(min(PREVIOUS_BOOT_BUDGET_S, self.t['budget_s']))
            self.note(stage='previous-boot')
            code, out, _err = self.ssh(self.t['remote']['previous_boot'], capture=True)
            self.stage_budget(None)
            verdict = transport(code)
            if verdict in ('unstarted', 'timeout'):
                if progress['stage'] == 'previous-boot':
                    progress['tries'] += 1
                else:
                    progress.update(stage='previous-boot', tries=1)
                self.save('checks', progress)
                self.note(previous_boot=verdict)
                return 1 if progress['tries'] >= MAX_STAGE_TRIES else WAIT
            if verdict == 'transport':
                self.note(previous_boot='transport')
                return WAIT
            if verdict == 'failed':
                self.note(previous_boot='failed')
                return 1
            lines = [l for l in out.decode('utf-8', 'replace').splitlines() if l.strip()]
            if len(out) > OUTPUT or not lines \
                    or not re.fullmatch(self.t['previous_boot_end'], lines[-1].strip()):
                self.note(previous_boot='failed')
                return 1
            self.note(previous_boot='ok')
            self.drop('halt')
            progress.update(stage=None, tries=0)
            self.save('checks', progress)
        # #9645: ssh's own 255 is a wait (bounded by health_deadline_s), but a
        # check that could not start or answer inside its slice is counted;
        # after MAX_STAGE_TRIES it is a named ko. Progress already recorded
        # for this launch is kept, so the next tick resumes there.
        self.note(stage='checks')
        verdict = self.health_checks(progress)
        self.note(checks=verdict, **({'step': self.step} if verdict != 'ok' else {}))
        if verdict in ('transport', 'wait'):
            return WAIT
        if verdict in ('unstarted', 'timeout'):
            return 1 if progress['tries'] >= MAX_STAGE_TRIES else WAIT
        if verdict != 'ok':
            return 1
        self.drop('checks')
        self.note(stage='done')
        return 0

    def reconcile(self):
        control = self.control('returning')
        if control.get('return_probe') != self.t['probe_agent']:
            return 1
        return 0 if self.checks('reconcile') else 1


def transport(code):
    """The stage verdict: 'ok'; ssh's own 255 says nothing about the guest and
    stays a wait ('transport'); 'unstarted' (no time to launch) and 'timeout'
    (its slice expired) are local budget answers, named as such; a remote
    non-zero is 'failed'."""
    if code == 0:
        return 'ok'
    if code in ('unstarted', 'timeout'):
        return code
    return 'transport' if code in (None, 255) else 'failed'


def health_transport(code):
    """#10934: a health check's verdict. The remote 75 (EX_TEMPFAIL) that the
    native endpoints answer while the gate is not quiet is a wait ('wait'),
    bounded by health_deadline_s like a transport cut; any other non-zero is
    still a failure."""
    if code == WAIT:
        return 'wait'
    return transport(code)


def remote_motif(raw):
    """#10934: the fixed motif of a remote refusal, or None.

    Only one of the closed words of `REPORT['motif']` is accepted, from a
    line `vm-remote motif=<word>` on the remote command's stderr; no other
    remote byte is ever copied to the health line."""
    if not isinstance(raw, bytes) or len(raw) > OUTPUT:
        return None
    found = None
    for line in raw.decode('ascii', 'replace').splitlines():
        match = MOTIF_LINE.fullmatch(line.strip())
        if match and match.group(1) in REPORT['motif']:
            found = match.group(1)
    return found


def _receipt_of(raw, launch):
    """The receipt JSON of this very launch, or None (absent, unreadable,
    oversized, old or foreign)."""
    if len(raw) > OUTPUT:
        return None
    lines = [l for l in raw.decode('utf-8', 'replace').splitlines() if l.strip()]
    try:
        value = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    if any(value.get(k) != launch[k] or isinstance(value.get(k), bool) for k in (
            'nonce', 'host', 'probe_agent', 'generation', 'release_epoch')):
        return None  # an old or foreign receipt is never this probe's proof
    return value


def receipt_flags(raw, launch):
    """#8072: the three booleans of this launch's receipt, as fixed words
    ('true', 'false', 'absent'); nothing from another launch."""
    value = _receipt_of(raw, launch) or {}
    return {k: ('absent' if k not in value else 'true' if value[k] is True else 'false')
            for k in ('delivered', 'acknowledged', 'turn_ended')}


def receipt(raw, launch):
    """'ok' only for the complete receipt of this launch; 'ko' for its failure;
    'pending' otherwise (absent, unreadable, in flight or another launch's)."""
    value = _receipt_of(raw, launch)
    if value is None:
        return 'pending'
    if value.get('verdict') == 'ko':
        return 'ko'
    if (value.get('verdict') == 'ok' and value.get('delivered') is True
            and value.get('acknowledged') is True and value.get('turn_ended') is True):
        return 'ok'
    return 'pending'


def main(argv=None, *, natif=None, runner=run, clock=time.monotonic):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] not in VERBS:
        return 2
    verb = args[0]
    own = lock = None
    try:
        # A missing or unreadable operator file is a refusal, never a wait.
        cible = target(read_json(args[1]))
        command = Commande(cible, natif=natif, runner=runner, clock=clock)
        command.preflight()
    except (Refus, OSError):
        return 1
    try:
        lock = command.exclusive()
    except BlockingIOError:
        # Another invocation holds this VM: it owns the decision.
        return WAIT if verb == 'health' else 1
    except (Refus, OSError):
        return 1
    try:
        if natif is None and verb != 'halted':
            own = command.natif = Natif(cible['ameesh_config'])
        return getattr(command, verb)()
    except Refus:
        return 1
    except Exception:
        # Base or transport unavailable: health waits (bounded by the
        # worker's health_deadline_s), every other verb is "not proven".
        return WAIT if verb == 'health' else 1
    finally:
        if own is not None:
            try:
                own.close()
            except Exception:
                pass
        os.close(lock)


if __name__ == '__main__':
    raise SystemExit(main())

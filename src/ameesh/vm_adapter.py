# SPDX-License-Identifier: AGPL-3.0-only
"""#5925: unprivileged queue hook and separately enrolled operator worker.

Importing this module makes no provider call. Only `worker` reads credentials.
The operator's private enrollment fixes one controller host, exact VM/project
identities and health/reconciliation commands. Runners only call `request`.

#5932: `request` answers 0 only when the worker already completed the state,
`ameesh.host_release.ADAPTER_WAIT_CODE` (75) when the request is queued and
pending, and 1 when the request is refused. A queued request is a wait: the
scanner keeps the previous acknowledged state and closed claims, and the
worker journals the completion under the same generation/epoch.

#6073: the health command answers the same three ways. 0 is healthy, 75 is
a probe turn still in flight (the host stays `returning`, same probe), any
other code is a failure. The wait is bounded by `health_deadline_s` counted
from the probe admission; past it the return goes back to `draining`.

#6074: the native stop has two phases under one generation/epoch, each effect
preceded by a durable intent (the request `result`). The OS is halted first
(`halt_argv`, Scaleway power-off-instance.mdx: "Before powering off your
Instance, shut down the OS [...] halt"); an in-guest poweroff leaves the VM
`stopped in place` (use-standby-mode.mdx, still billed). Only that provider
state observed after our halt intent, plus a muted SSH witness
(`halted_argv`, except fenced CI), proves the halt; the provider `poweroff` (archive) then runs
only if the server GET lists it in `allowed_actions`. A running VM is never
powered off, whatever SSH says; past `halt_deadline_s` the worker alerts.

#8420: a target enrolled `replica: true` carries a synchronous standby of the
hub's database. Its `standby_enter_argv` (deploy/serveur/replication/
mode-veille.sh entrer) runs after each quiesce of its halt phase, before the
halt intent and again before the halt: no halt while it fails. Its
`standby_exit_argv` (mode-veille.sh sortir) runs once its return is healthy
and every replica target is back; a failure is journalled and alerted
(`vm.standby_exit_failed`), the return itself stands.

#8459: the standby debt is durable on the replica's control (`standby_*`
columns, 0615). The enter intent is written before the external call, the
first failed exit is journalled once and raises
`host_release_standby_exit_failed` through `host_release.alerts`, and every
idle tick replays `sortir` while the debt is recorded: a transient failure no
longer waits for the next replica return or an operator. The exit debt is per
host (B de revue #8557): `sortir --pour <nom>` confirms only that replica, and
a successful exit clears only its debt — the other replica's mark and debt
stay until its own confirmed exit. `standby_timeout_s` stays strictly under
the tick transaction's 120 s idle timeout.

#9921: a halt effect is serialized with the exclusive staging start. Before
committing a stop intent or running `halt_argv`, the tick takes the shared
`staging.sequence` advisory lock and re-reads the log under it; a sequence
that started after the evidence read is seen, and no start can slip between
that read and the effect. The stop waits for the next tick once the sequence
ends. Symmetrically, a staging start refuses while the halt command may run:
`halt intent` is committed before the command, so a crash after the effect
still leaves a durable blocker. #9984: a power-on effect takes the same lock
and refuses while a sequence runs, and `poweron_at` is committed before the
provider command, so a staging start that follows sees an unconfirmed wake as
doubt instead of an off host.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
import re
import selectors
import socket
import stat
import struct
import subprocess
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import ci_transition_cycle, config, db as db_mod, election, host_idle, host_lifecycle, host_release, planned_waits, storage
from .storage.postgres.vm_adapter import GateBusy, IDLE_IN_TRANSACTION_S, Queue


class Refused(ValueError):
    pass


WORKER_TICK_EVENT = 'vmadapter.worker'
# Snapshot before an installation link can move while this tick is running.
RUNNING_VENV = os.path.basename(os.path.realpath(sys.prefix))

#: #10000 : R3 (décision owner #221906 b, renouvelée par #254462 a, #10401)
#: est bornée à la fin du 31/01/2027 UTC ; le helper root refuse dès le
#: 01/02/2027 00:00 UTC
#: (deploy/vm-adapter/remote/adapter-reinstall.py). L'alerte et le courrier
#: de staging partagent cette échéance pour ne jamais prescrire un geste
#: root expiré.
R3_EXPIRES = datetime(2027, 2, 1, tzinfo=timezone.utc)

#: #11110 : l'outil de rattrapage root (deploy/vm-adapter/remote/
#: adapter-catchup.py), posé une fois par le bureau (décision owner #264975 a).
CATCHUP_HELPER = Path('/usr/local/sbin/ameesh-vm-adapter-catchup')


def r3_reinstall_guidance(tag, *, now=None):
    """#9987/#10000 : nommer le geste de rattrapage réellement praticable.

    Avant l'échéance, le helper R3 préparé par le bureau est le geste. Après,
    le helper refuse et la règle root n'existe plus : prescrire encore R3
    enverrait le bureau sur un geste expiré. Le repli est la réinstallation
    root par l'owner en séance (la part root de l'hôte reste à l'owner,
    décision #221906), sur commandes préparées et vérifiées.

    `now` est un temps epoch, comme dans `staging_watch` ; None = maintenant.
    """
    moment = (datetime.fromtimestamp(float(now), timezone.utc)
              if now is not None else datetime.now(timezone.utc))
    if moment < R3_EXPIRES:
        return ('R3 : sudo -n /usr/local/sbin/ameesh-vm-adapter-reinstall %s '
                '(deploy/vm-adapter/remote/R3.md)' % tag)
    return ("R3 a expiré à la fin du 31/01/2027 : ne plus jouer le helper ; "
            "repli : réinstallation root par l'owner en séance (décision "
            "#221906), sur commandes préparées et vérifiées avant la séance")


def catchup_posed(path=CATCHUP_HELPER):
    """#11110 : sonde de la pose de l'outil de rattrapage sur l'hôte du worker.

    Seules les métadonnées publiques du fichier sont lues (aucun contenu) :
    fichier régulier root:root 0755, comme le pose le README. Absent : False ;
    illisible : None (inconnu), jamais une pose supposée.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
            and stat.S_IMODE(info.st_mode) == 0o755)


def automatic_catchup_probe(path=None):
    """Publish only timer state and the receipt's non-sensitive metadata."""
    try:
        settings = json.loads(Path(__file__).with_name('automatic_catchup.json').read_text(encoding='utf-8'))
        path = path if path is not None else Path(settings['receipt'])
        result = subprocess.run(
            ['systemctl', 'is-active', settings['timer']],
            capture_output=True, text=True, timeout=5, check=False)
        state = result.stdout.strip()
        active = True if result.returncode == 0 and state == 'active' else (
            False if state in ('inactive', 'failed', 'activating', 'deactivating') else None)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return {'active': None, 'receipt': None}
    receipt = None
    try:
        with open(path, encoding='utf-8') as stream:
            data = json.load(stream)
        if (isinstance(data, dict) and
                data.get('schema') == settings['schema']):
            verdict, sha, at = data.get('verdict'), data.get('sha'), data.get('at')
            if (verdict in ('ok', 'a-jour', 'sante-ko', 'refus',
                            'sante-non-concluante', 'reporte')
                    and isinstance(sha, str)
                    and re.fullmatch(r'[0-9a-f]{40}', sha)
                    and isinstance(at, (int, float)) and not isinstance(at, bool)
                    and math.isfinite(at)):
                receipt = {'verdict': verdict, 'sha': sha, 'at': at}
    except (OSError, ValueError, UnicodeError):
        pass
    return {'active': active, 'receipt': receipt}


def catchup_guidance(tag, sha, *, posed, now=None, automatic=False):
    """#11110 : le geste de rattrapage de l'adaptateur pour une release taguée.

    Outil de rattrapage posé (sonde du worker) : le prescrire, avec l'étiquette
    et le commit complet qu'exige sa règle sudoers ; R3 (ou son repli après
    échéance) reste nommé en repli. Pose non prouvée : R3 seul, comme avant.
    """
    fallback = r3_reinstall_guidance(tag, now=now)
    if automatic is True:
        return ('rattrapage automatique attendu (#11573) ; en repli seulement, ' +
                catchup_guidance(tag, sha, posed=posed, now=now))
    if posed is not True or not (isinstance(sha, str)
                                 and re.fullmatch(r'[0-9a-f]{40}', sha)):
        return fallback
    return ('catchup : sudo -n %s %s %s (deploy/vm-adapter/README.md) ; '
            'en repli seulement, %s' % (CATCHUP_HELPER, tag, sha, fallback))


def publish_worker_tick(cfg, db, results, *, failure=None):
    """Record what this worker actually runs and the outcome of each tick."""
    from . import version, staging_executor
    try:
        venv = os.path.realpath('/opt/ameesh-vm-adapter/venv')
        data = {'host': cfg.host, 'version': version(),
                'venv': os.path.basename(venv),
                'running_venv': RUNNING_VENV,
                'canon_ref': staging_executor.canon_commit(cfg), 'results': results,
                'failure': failure, 'catchup_helper': catchup_posed(),
                'automatic_catchup': automatic_catchup_probe()}
        storage.of(db).events.record(WORKER_TICK_EVENT, 'vm-adapter:worker', None, data)
    except Exception as exc:
        print('VM adapter tick publication unavailable: ' + type(exc).__name__)


# #6074: `vm_adapter_requests.result` markers of the idle-drained request, in
# order. Each one is committed before the effect that follows it.
STOP_PREPARED = 'poweroff intent'   # hysteresis passed, native attempt durable
HALT_INTENT = 'halt intent'         # quiesce ok; halt_argv may run next tick
HALT_SENT = 'halt sent'             # halt_argv ran once; its return is no proof
HALT_LATE = 'halt deadline passed'  # OS still up at the deadline: alert only
ARCHIVE_INTENT = 'archive intent'   # halt proven; provider poweroff next tick
ARCHIVE_REFUSED = 'archive refused'  # halt proven, poweroff not allowed: alert
POWEROFF_SENT = 'poweroff sent'     # provider accepted; `stopped` still required
HALTING = (HALT_INTENT, HALT_SENT, HALT_LATE, ARCHIVE_INTENT, ARCHIVE_REFUSED)
PHASES = (STOP_PREPARED, POWEROFF_SENT) + HALTING
# #6080: marker of the busy request. A return found the VM in standby and the
# server GET did not allow `poweron`; committed once, so the row ages from the
# first refusal and host_release names the host past the stall bound.
POWERON_REFUSED = 'poweron refused'
# #9984 B (ameesh-cx2, #51971): durable wake intent. It is committed in the
# tick's transaction, which ends before the provider call: a worker killed
# after the provider accepted cannot roll the intent (nor `poweron_at`, nor
# the return request) back. `poweron sent` journals the accepted call.
POWERON_INTENT = 'poweron intent'
POWERON_SENT = 'poweron sent'
#: #10041: life of a fenced CI stop intent before the cycle takes it. The cycle
#: wants runner and queue scans made after the intent (`proof_after`), and the
#: guard scans each repository at most every `ci.GUARD_SCAN_S` (600 s; 625 s
#: measured on 08/12). A `halt_deadline_s` of a few minutes expired before the
#: first such scan, and ci-3 stayed drained at « CI fenced halt ready » for
#: good. The 180 s margin covers the worker tick and the scan's own passage,
#: and stays under the 900 s `host_release_adapter_stall` bound: past the
#: window the tick revokes the intent and asks for the return.
CI_INTENT_WINDOW_S = 600 + 180


def ci_intent_window_s(policy):
    return max(policy['halt_deadline_s'], CI_INTENT_WINDOW_S)


# Leave time for a candidate to start before also requesting its successor.
# Election itself remains the authority that chooses the holder.
ROLE_WAKE_FAILOVER_S = 150
#: #8459: the standby commands run within the tick's transaction, which
#: `Queue.lock` puts under `IDLE_IN_TRANSACTION_S`. The enrolled bound keeps a
#: 30 s margin so a slow `entrer` is never cut mid-call by the database.
STANDBY_TIMEOUT_MAX_S = IDLE_IN_TRANSACTION_S - 30


def private_json(path):
    """Do not follow links, block on FIFOs or print enrollment/secret bodies."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused('private file must be regular')
        if info.st_uid != os.geteuid():
            raise Refused('private file uid must match effective uid')
        if info.st_mode & 0o077:
            raise Refused('private file group or other permission bits forbidden')
        if info.st_nlink != 1:
            raise Refused('private file link count must be one')
        if info.st_size > 65536:
            raise Refused('private file size exceeds limit')
        try:
            return json.loads(stream.read(65537))
        except ValueError:
            raise Refused('invalid private JSON') from None


def credential_json(path):
    """Read only the systemd Scaleway credential."""
    return _credential_json(path, 'scaleway.json')


def github_credential_json(path):
    """Read only the dedicated, read-only GitHub systemd credential."""
    data = _credential_json(path, 'github-read.json')
    if not isinstance(data, dict) or set(data) != {'token'}:
        raise Refused('invalid GitHub credential')
    token = data['token']
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_]+', token):
        raise Refused('invalid GitHub credential')
    return data


def github_credential_env(path):
    """Read the dedicated service token without evaluating shell syntax."""
    value = _credential_text(path, 'github-ci.env')
    match = re.fullmatch(r'GH_TOKEN=([A-Za-z0-9_]+)\n?', value)
    if match is None:
        raise Refused('invalid GitHub credential')
    return {'token': match.group(1)}


def run_ci_inspection_tick(db, credentials_directory):
    """Resume due loss inspections with the dedicated read-only credential."""
    from datetime import datetime, timezone
    from . import ci_github_reader, ci_loss_inspection
    token = github_credential_env(Path(credentials_directory) / 'github-ci.env')['token']
    read = ci_github_reader.GitHubReader(token)
    return ci_loss_inspection.inspect_due(
        Queue(db), datetime.now(timezone.utc),
        lambda obligation, candidate: ci_loss_inspection.github_candidate(read, obligation, candidate))


def ci_observation_repo(target):
    """Use only the repository enrolled for this CI target."""
    if target.get('kind') != 'ci' or not target.get('ci_transition'):
        return None
    try:
        return ci_transition_settings(target)['repo']
    except Refused:
        # An incomplete enrollment cannot prove continuity, but must not
        # prevent recording the provider's observation.
        return None


def ci_transition_settings(target):
    """Validate the operator-enrolled identities for a fenced CI target."""
    import ipaddress
    data = target.get('ci_transition')
    if not isinstance(data, dict) or set(data) != {
            'repo', 'address', 'identity', 'known_hosts', 'runner_names', 'lease_ttl_s',
            'reservation_ttl_s'}:
        raise Refused('explicit CI transition enrollment required')
    if (not isinstance(data['repo'], str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', data['repo'])):
        raise Refused('invalid CI repository')
    try:
        if not isinstance(data['address'], str):
            raise ValueError
        ipaddress.ip_address(data['address'])
    except ValueError:
        raise Refused('invalid CI transition address') from None
    for key in ('identity', 'known_hosts'):
        value = data[key]
        if (not isinstance(value, str) or not os.path.isabs(value)
                or '\x00' in value or '..' in Path(value).parts):
            raise Refused('invalid CI transition path')
    names = data['runner_names']
    if (not isinstance(names, list) or not names or len(names) > 256
            or any(not isinstance(n, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', n)
                   for n in names) or len(set(names)) != len(names)):
        raise Refused('invalid CI runner enrollment')
    if type(data['lease_ttl_s']) is not int or not 300 <= data['lease_ttl_s'] <= 3600:
        raise Refused('invalid CI transition lease duration')
    if type(data['reservation_ttl_s']) is not int or not 1 <= data['reservation_ttl_s'] <= 86400:
        raise Refused('invalid CI reservation duration')
    return data


def reconcile_ci_return(db, policy, host, provider, read):
    """Reserve or resume a committed CI return without an open transaction."""
    from . import ci_transition_guard, ci_transition_lease, ci_transition_reconcile, ci_transition_ssh
    target = policy['targets'][host]
    settings = ci_transition_settings(target)
    lease = ci_transition_lease.Lease(db)
    slot = lease.current()
    debts = Queue(db).ci_resume_debts(host)
    if slot['host'] is None:
        if not debts:
            return 'no CI recovery debt'
        epoch = debts[0]['epoch']
        try:
            ci_transition_reconcile.reserve_return(
                lease, host, epoch, lambda _: provider.state(target),
                ttl_s=settings['lease_ttl_s'])
        except ci_transition_reconcile.Pending:
            return 'CI recovery waiting'
    elif slot['host'] != host or slot['phase'] != 'recovering':
        return 'CI transition slot busy'

    def remote(_host, verb, epoch):
        return ci_transition_ssh.invoke(settings['address'], settings['identity'],
                                        settings['known_hosts'], verb, epoch)

    return ci_transition_reconcile.reconcile(
        lease, remote, lambda _: provider.state(target),
        lambda _: ci_transition_guard.runners_online(read, settings['repo'],
                                                      set(settings['runner_names'])))


def ci_halt_intent_current(cfg, db, policy, host, provider, initial, *, proof_after=None,
                           window_s=None):
    """Revalidate the committed drain without keeping a transaction open.

    `window_s` bounds the intent's age (default `halt_deadline_s`); the
    start of the cycle passes `ci_intent_window_s` (#10041)."""
    queue = Queue(db)
    control = queue.control(host)
    if (not control or control.get('mode') != 'draining' or control.get('claims_open')
            or control.get('return_requested_ts') is not None
            or any(control.get(k) != initial.get(k) for k in ('generation', 'release_epoch'))):
        return False
    pending = queue.pending(host)
    if (not pending or pending[0]['state'] != 'idle-drained' or not current(control, pending[0])
            or pending[0].get('result') not in (STOP_PREPARED, HALT_INTENT, HALT_SENT, HALT_LATE)):
        return False
    now = queue.now()
    if proof_after is None:
        proof_after = queue.result_since(pending[0], STOP_PREPARED)
    if (not isinstance(proof_after, (float, int)) or isinstance(proof_after, bool)
            or not math.isfinite(proof_after) or proof_after <= 0
            or now - proof_after >= (policy['halt_deadline_s'] if window_s is None else window_s)):
        return False
    deadline = control.get('return_ts')
    if deadline is not None and deadline <= now + policy['wake_delay_s']:
        return False
    if any(row['host'] == host for row in storage.of(db).hosts.holds()):
        return False
    if provider.state(policy['targets'][host]) != 'running':
        return False
    try:
        ci_stop_evidence(cfg, db, host, control, now=now, after=proof_after)
    except Refused:
        return False
    return True


def start_fenced_ci_halt(cfg, db, policy, host, provider, read):
    """Run the CI halt outside the native gate after a committed stop intent."""
    from . import ci_transition_cycle, ci_transition_lease, ci_transition_ssh
    target = policy['targets'][host]
    settings = ci_transition_settings(target)
    queue = Queue(db)
    control, pending = queue.control(host), queue.pending(host)
    if (not control or not pending or pending[0]['state'] != 'idle-drained'
            or pending[0].get('result') != STOP_PREPARED or not current(control, pending[0])):
        raise Refused('CI stop intent unavailable')
    proof_after = queue.result_since(pending[0], STOP_PREPARED)
    if proof_after is None:
        raise Refused('CI stop intent timestamp unavailable')
    lease = ci_transition_lease.Lease(db)

    def remote(verb, epoch):
        return ci_transition_ssh.invoke(settings['address'], settings['identity'],
                                        settings['known_hosts'], verb, epoch)

    def observe_reservations():
        return host_release.ci_reservation_observe(
            db, cfg, host, read, now=queue.now(), ttl_s=settings['reservation_ttl_s'])

    def validate_reservations(tx, observation):
        try:
            return host_release.ci_reservation_validate(
                tx, cfg, host, observation, now=Queue(tx).now(),
                ttl_s=settings['reservation_ttl_s']) is None
        except ValueError:
            return False

    return ci_transition_cycle.start(
        host, settings['repo'], frozenset(settings['runner_names']), read, lease, remote,
        lambda: ci_halt_intent_current(cfg, db, policy, host, provider, control,
                                       proof_after=proof_after,
                                       window_s=ci_intent_window_s(policy)),
        ttl_s=settings['lease_ttl_s'], proof_after=proof_after,
        prepared=lambda epoch: queue.ci_halt_marker(pending[0], epoch, STOP_PREPARED, HALT_INTENT),
        sent=lambda epoch: queue.ci_halt_marker(pending[0], epoch, HALT_INTENT, HALT_SENT),
        reservation_observe=observe_reservations, reservation_validate=validate_reservations)


def reconcile_fenced_ci_halt(cfg, db, policy, host, provider, read):
    """Reconcile a committed slot after the native tick has checked wakes."""
    from . import ci_transition_guard, ci_transition_lease, ci_transition_reconcile, ci_transition_ssh
    target = policy['targets'][host]
    settings = ci_transition_settings(target)
    queue, lease = Queue(db), ci_transition_lease.Lease(db)
    slot = lease.current()
    if slot['host'] != host:
        return 'CI transition already reconciled'
    if slot['phase'] == 'halt_authorized' and not slot['return_requested']:
        if provider.state(target) == 'running':
            control = queue.control(host)
            try:
                allowed = (control and ci_halt_intent_current(cfg, db, policy, host, provider, control,
                                                               proof_after=slot.get('proof_after'),
                                                               window_s=ci_intent_window_s(policy))
                           and ci_transition_guard.after_drain(
                               read, settings['repo'], set(settings['runner_names'])))
            except Exception:
                allowed = False
            if not allowed:
                queue.return_intent(host, reason='CI halt proof no longer available',
                                    adapter_cause=True)

    def remote(_host, verb, epoch):
        return ci_transition_ssh.invoke(settings['address'], settings['identity'],
                                        settings['known_hosts'], verb, epoch)

    def halt_sent(epoch):
        pending = queue.pending(host)
        control = queue.control(host)
        if not pending or not control or not current(control, pending[0]):
            return False
        if pending[0].get('result') == HALT_SENT:
            return True
        return queue.ci_halt_marker(pending[0], epoch, HALT_INTENT, HALT_SENT)

    return ci_transition_reconcile.reconcile(
        lease, remote, lambda _: provider.state(target),
        lambda _: ci_transition_guard.runners_online(read, settings['repo'],
                                                      set(settings['runner_names'])),
        halt_sent=halt_sent)


def _credential_json(path, name):
    value = _credential_text(path, name)
    try:
        return json.loads(value)
    except ValueError:
        raise Refused('invalid private JSON') from None


def _credential_text(path, name):
    """Read one fixed systemd credential, including tmpfs ACL copies."""
    directory = Path(os.environ['CREDENTIALS_DIRECTORY'])
    path = Path(path)
    if (not directory.is_absolute() or path != directory / name
            or '..' in directory.parts):
        raise Refused('credential must be directly under CREDENTIALS_DIRECTORY')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        uid = os.geteuid()
        if not stat.S_ISREG(info.st_mode):
            raise Refused('credential file must be regular')
        if info.st_uid not in (uid, 0):
            raise Refused('credential file owner must be root or effective uid')
        if info.st_mode & 0o037:
            raise Refused('credential file unsafe group or other permission bits')
        if info.st_nlink != 1:
            raise Refused('credential file link count must be one')
        if info.st_size > 65536:
            raise Refused('credential file size exceeds limit')
        if info.st_uid == uid:
            if info.st_mode & 0o077:
                raise Refused('private file group or other permission bits forbidden')
        else:
            # Linux POSIX ACL v2: only root and this service uid may read.
            # st_mode group bits are the ACL mask, not the owning group's rights.
            try:
                acl = os.getxattr(stream.fileno(), 'system.posix_acl_access')
            except OSError:
                raise Refused('credential ACL required') from None
            expected = {(1, 0xffffffff): 4, (2, uid): 4,
                        (4, 0xffffffff): 0, (16, 0xffffffff): 4,
                        (32, 0xffffffff): 0}
            if len(acl) != 44 or struct.unpack_from('<I', acl)[0] != 2:
                raise Refused('credential ACL must grant read only to effective uid')
            entries = [struct.unpack_from('<HHI', acl, offset)
                       for offset in range(4, len(acl), 8)]
            if {(tag, ident): perm for tag, perm, ident in entries} != expected:
                raise Refused('credential ACL must grant read only to effective uid')
        return stream.read(65537)


def enrollment(value, *, local_host=None):
    if not isinstance(value, dict) or value.get('controller_host') != (local_host or socket.gethostname()):
        raise Refused('adapter controller host mismatch')
    if value.get('enabled') is not True:
        raise Refused('adapter not enabled by operator')
    for key in ('min_on_s', 'min_off_s', 'io_timeout_s', 'observation_gap_s'):
        n = value.get(key)
        if isinstance(n, bool) or not isinstance(n, (float, int)) or not math.isfinite(n) or n <= 0:
            raise Refused('positive adapter timing required')
    if value['io_timeout_s'] > 10:
        raise Refused('external call timeout exceeds 10 seconds')
    # #8420: the standby commands wait for turns or for a replica to catch up,
    # longer than an I/O call; their own bound is explicit once a replica is
    # enrolled. The operator's argv bounds its waits below it (README).
    # #8459: strictly under the tick transaction's idle timeout, with a margin
    # for the queries that already ran in it (STANDBY_TIMEOUT_MAX_S).
    targets = value.get('targets')
    if isinstance(targets, dict) and any(
            isinstance(t, dict) and t.get('replica') is True for t in targets.values()):
        bound = value.get('standby_timeout_s')
        if (isinstance(bound, bool) or not isinstance(bound, (float, int)) or not math.isfinite(bound)
                or not value['io_timeout_s'] <= bound <= STANDBY_TIMEOUT_MAX_S):
            raise Refused('explicit standby timeout required (at most %d seconds, '
                          'strictly under the %d s idle-in-transaction timeout)'
                          % (STANDBY_TIMEOUT_MAX_S, IDLE_IN_TRANSACTION_S))
    # #6074: explicit bound on the halt phase, counted from the halt intent.
    bound = value.get('halt_deadline_s')
    if (isinstance(bound, bool) or not isinstance(bound, (float, int)) or not math.isfinite(bound)
            or not value['io_timeout_s'] < bound <= 3600):
        raise Refused('explicit halt deadline required (at most 3600 seconds)')
    # #6073: explicit bound on a health turn still in flight (75), counted
    # from the probe admission; a probe turn waits up to 300 s for its mail.
    bound = value.get('health_deadline_s')
    if (isinstance(bound, bool) or not isinstance(bound, (float, int)) or not math.isfinite(bound)
            or not value['io_timeout_s'] < bound <= 3600):
        raise Refused('explicit health deadline required (at most 3600 seconds)')
    delay = value.setdefault('wake_delay_s', 900)  # study #5900 §7, 05/11/2026
    if isinstance(delay, bool) or not isinstance(delay, (float, int)) or not math.isfinite(delay) or delay <= 0:
        raise Refused('invalid wake delay')
    targets = value.get('targets')
    if not isinstance(targets, dict) or not targets:
        raise Refused('explicit VM allowlist required')
    seen = set()
    for host, target in targets.items():
        if not config.NAME_RE.fullmatch(host) or host == value['controller_host']:
            raise Refused('invalid target or adapter cannot stop itself')
        if not isinstance(target, dict):
            raise Refused('invalid target')
        for key in ('server_id', 'project_id'):
            try:
                if str(uuid.UUID(target[key])) != target[key]:
                    raise ValueError
            except (KeyError, ValueError, TypeError, AttributeError):
                raise Refused('exact VM and project UUIDs required') from None
        if not re.fullmatch(r'[a-z]{2}-[a-z]{3}-[1-9]', target.get('zone', '')):
            raise Refused('invalid target zone')
        # #8422: an agent target keeps its probe and health contract; a CI
        # target is proved by its measured runners instead (README).
        kind = target.get('kind', 'agent')
        if kind not in ('agent', 'ci'):
            raise Refused('invalid target kind')
        if 'ci_transition' in target:
            if kind != 'ci':
                raise Refused('CI transition enrollment requires a CI target')
            ci_transition_settings(target)
        replica = target.get('replica', False)
        if not isinstance(replica, bool):
            raise Refused('replica must be true or false')
        if kind == 'ci' and replica:
            raise Refused('a CI target cannot be a replica')
        # #6017: the one identity the health command runs on a closed return.
        probe = target.get('probe_agent')
        if kind == 'agent':
            if not isinstance(probe, str) or not config.NAME_RE.fullmatch(probe):
                raise Refused('explicit probe agent required')
        elif probe is not None and (not isinstance(probe, str)
                                    or not config.NAME_RE.fullmatch(probe)):
            raise Refused('invalid probe agent')
        identity = (target['zone'], target['server_id'])
        if identity in seen:
            raise Refused('duplicate VM mapping')
        seen.add(identity)
        standby = ('standby_enter_argv', 'standby_exit_argv')
        if not replica and any(key in target for key in standby):
            raise Refused('standby commands require replica: true')
        commands = (() if kind == 'ci' and target.get('ci_transition')
                    else ('quiesce_argv', 'halt_argv', 'halted_argv'))
        if kind == 'agent':
            commands = ('health_argv', 'reconcile_argv') + commands
        for key in commands + (standby if replica else ()):
            argv = target.get(key)
            if (not isinstance(argv, list) or not argv or not all(
                    isinstance(a, str) and a and '\x00' not in a for a in argv)
                    or not Path(argv[0]).is_absolute()):
                raise Refused('fixed absolute operator commands required')
        ZoneInfo(target.get('timezone', 'UTC'))
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused('provider redirect refused')


class Scaleway:
    def __init__(self, token, *, timeout, opener=None):
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', token):
            raise Refused('invalid cloud credential')
        self.token, self.timeout = token, timeout
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def _call(self, target, action=None):
        url = ('https://api.scaleway.com/instance/v1/zones/' + target['zone']
               + '/servers/' + target['server_id'])
        body = None if action is None else json.dumps({'action': action}).encode()
        request = urllib.request.Request(url + ('/action' if action else ''), data=body,
                                        headers={'X-Auth-Token': self.token,
                                                 'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError
            return json.loads(raw)
        except Exception:
            # No URL, provider body, header, token or exception text is logged.
            raise Refused('provider unavailable; reconcile on next tick') from None

    def _server(self, target):
        server = self._call(target).get('server', {})
        if (server.get('id') != target['server_id'] or server.get('project') != target['project_id']):
            raise Refused('provider identity mismatch')
        return server

    def state(self, target):
        # The SDK enum spells it `stopped_in_place`; one name in the journal.
        state = str(self._server(target).get('state')).replace('_', ' ')
        if state not in ('running', 'stopped', 'starting', 'stopping', 'stopped in place', 'locked'):
            raise Refused('unknown provider state')
        return state

    def allowed(self, target):
        """#6074: `allowed_actions` of the server GET (ServerAction enum), or an
        empty set when absent: no action is then deduced as allowed."""
        actions = self._server(target).get('allowed_actions')
        return set(actions) if isinstance(actions, list) else set()

    def action(self, target, action):
        if action not in ('poweron', 'poweroff'):
            raise Refused('provider action forbidden')
        self._call(target, action)


#: #8083: the only fields and values of the health line, the same table as
#: `REPORT` in deploy/vm-adapter/commandes/vm-commande.py (`Commande.said`);
#: a test keeps both equal. `step` is the only number: the rank (1-99) of the
#: first remote health command that did not answer 0.
HEALTH_REPORT = {
    'stage': ('control', 'admission', 'launched', 'receipt', 'checks',
              'previous-boot', 'done'),
    'answer': ('ok', 'transport', 'failed', 'unstarted', 'timeout'),
    'verdict': ('ok', 'ko', 'pending'),
    'delivered': ('true', 'false', 'absent'),
    'acknowledged': ('true', 'false', 'absent'),
    'turn_ended': ('true', 'false', 'absent'),
    # #10934: `wait` is a remote 75 (EX_TEMPFAIL) on a health check, bounded
    # by health_deadline_s; `motif` carries a fixed word of `vm-remote.py`
    # MOTIFS so a remote refusal is not mute.
    'checks': ('ok', 'transport', 'wait', 'failed', 'unstarted', 'timeout'),
    'previous_boot': ('ok', 'transport', 'failed', 'unstarted', 'timeout'),
    'motif': ('argv', 'busy', 'checks', 'command', 'deadline', 'deposit',
              'document', 'enrollment', 'error', 'freshness', 'gate',
              'identity', 'lock', 'login', 'nonce', 'output', 'path',
              'probe', 'root', 'state', 'verb'),
}
HEALTH_HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
HEALTH_NONCE = re.compile(r'[0-9a-f]{8}\Z')
HEALTH_STEP = re.compile(r'[1-9][0-9]?\Z')
#: #8083: `run_probe` reads at most this many bytes of the health command's
#: stdout; one byte past the accepted line proves it is over the bound.
HEALTH_OUTPUT_MAX = 4096
#: #11217: a failed `standby_exit_argv` probe journals its exit code and only
#: the bounded, redacted last line of its combined output.
STANDBY_DETAIL_MAX = 300
_ANSI_SEQUENCE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_DSN_TEXT = re.compile(r'\bpostgres(?:ql)?://\S+', re.I)


def health_line(out):
    """#8072/#8083: the validated health line of a probe's stdout, or None.

    Only the fixed fields of `HEALTH_REPORT` are accepted, each at most once,
    with `stage` required: never a free `key=value` (#8083). Every other
    output, including one over 4096 bytes, is dropped."""
    if not isinstance(out, bytes) or len(out) > HEALTH_OUTPUT_MAX:
        return None
    lines = out.decode('ascii', 'replace').splitlines()
    line = lines[-1].strip() if lines else ''
    parts = line.split()
    if len(parts) < 3 or parts[0] != 'health':
        return None
    fields = {}
    for part in parts[1:]:
        key, sep, value = part.partition('=')
        if not sep or not key or key in fields:
            return None
        fields[key] = value
    if not HEALTH_HOST.fullmatch(fields.pop('host', '')):
        return None
    nonce = fields.pop('nonce', None)
    if nonce is not None and not HEALTH_NONCE.fullmatch(nonce):
        return None
    if 'stage' not in fields:
        return None
    for key, value in fields.items():
        if key == 'step':
            if not HEALTH_STEP.fullmatch(value):
                return None
        elif value not in HEALTH_REPORT.get(key, ()):
            return None
    return line


def _read_bounded(stream, limit, deadline):
    """At most `limit` bytes of `stream`, before `deadline` (monotonic).

    #8083: the bound is on the read itself, not on the accepted line: a
    failing local command must not inflate the worker's memory. Reaching the
    bound stops the read; the caller closes the pipe and reaps the child."""
    chunks, total = [], 0
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while total < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError('probe stdout read timed out')
            chunk = os.read(stream.fileno(), limit - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    return b''.join(chunks)


def _probe_bounded(argv, timeout):
    """(code, stdout) of one health probe; stdout is read at most 4097 bytes.

    #8083: past that bound the pipe is closed (the writer gets EPIPE) and the
    child is reaped within the same deadline, killed if it outlives it."""
    proc = subprocess.Popen(argv, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    raw = b''
    try:
        raw = _read_bounded(proc.stdout, HEALTH_OUTPUT_MAX + 1, deadline)
        proc.stdout.close()
        proc.stdout = None
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
            proc.stdout = None
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return proc.returncode, raw


def run_probe(argv, timeout, *, pending=False):
    """True on 0; with `pending`, 'pending' on 75 (#6073); False otherwise.

    #8072: for health (`pending`), the command's bounded line (stage reached,
    receipt verdict and booleans, failing check) is journalled, so a return
    that does not complete reads from the worker log alone.
    #8083: that stdout is read at most 4097 bytes; the other verbs keep it on
    /dev/null."""
    env = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
    try:
        if pending:
            code, raw = _probe_bounded(argv, timeout)
        else:
            done = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=timeout)
            code, raw = done.returncode, None
    except (OSError, subprocess.SubprocessError):
        if pending:
            print('health probe: not run or not ended within its bound', flush=True)
        return False
    if pending:
        line = health_line(raw)
        print('%s (exit %s)' % (line or 'health probe: no valid line', code), flush=True)
    if pending and code == host_release.ADAPTER_WAIT_CODE:
        return 'pending'
    return code == 0


def _probe_outputs_bounded(argv, timeout):
    """#11217: (code, stdout tail, stderr tail) of a probe, bounded memory.

    Both pipes are read together so a child filling one never blocks the
    other; each keeps at most the last 4097 bytes (a rolling bound, so the
    true last line survives a long output without unbounded memory). The
    child is reaped within the same deadline, killed if it outlives it."""
    proc = subprocess.Popen(argv, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    limit = HEALTH_OUTPUT_MAX + 1
    stdout, stderr = bytearray(), bytearray()
    buffers = {proc.stdout: stdout, proc.stderr: stderr}
    try:
        with selectors.DefaultSelector() as selector:
            for stream in buffers:
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('probe output read timed out')
                for key, _ in selector.select(remaining):
                    stream = key.fileobj
                    buf = buffers[stream]
                    chunk = os.read(stream.fileno(), 4096)
                    if not chunk:
                        selector.unregister(stream)
                        stream.close()
                        continue
                    buf.extend(chunk)
                    if len(buf) > limit:
                        del buf[:len(buf) - limit]
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
    finally:
        for stream in buffers:
            if not stream.closed:
                stream.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return proc.returncode, bytes(stdout), bytes(stderr)


def standby_failure_line(raw):
    """#11217: bounded, redacted last line of a failed standby exit output.

    Only the last non-empty line is kept; terminal controls are removed, DSNs
    masked and secret assignments/tokens redacted (same rule as
    `staging_executor.public_reason`). Empty output gives an empty string."""
    if not isinstance(raw, (bytes, bytearray)):
        return ''
    text = bytes(raw).decode('utf-8', 'replace')
    text = _ANSI_SEQUENCE.sub('', text)
    text = _CONTROL_CHARS.sub(' ', text)
    lines = [' '.join(line.split()) for line in text.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return ''
    line = _DSN_TEXT.sub('<dsn>', lines[-1])
    from .activity import redact
    return redact(line)[:STANDBY_DETAIL_MAX]


def standby_exit_probe(argv, timeout, *, host=None):
    """#11217: `standby_exit_argv` probe; journal code and last line on failure.

    Same boolean contract as `run_probe`, but a failed probe is no longer mute:
    the worker journal gets the exit code and the bounded, redacted last line
    of stderr when present, else of stdout (or a fixed message when it did not
    run or did not end within its bound). A success stays silent."""
    target = ('standby exit probe %s' % host) if host else 'standby exit probe'
    try:
        code, out, err = _probe_outputs_bounded(argv, timeout)
    except (OSError, subprocess.SubprocessError):
        print('%s: not run or not ended within its bound' % target, flush=True)
        return False
    if code == 0:
        return True
    line = standby_failure_line(err) or standby_failure_line(out)
    print('%s: exit %s: %s' % (target, code, line or 'no output'), flush=True)
    return False


def hold_freezes(control, holds, host):
    """#9831: a hold freezes automatic effects and new work, not an operator's
    already-requested drain or return.

    A manual drain (`automatic` false) is an operator window: the hold mutes
    alerts and closes claims, it must not strand the stop mid-cycle. Once a
    return is requested the same rule finishes it. An automatic drain and
    every work-induced wake keep their own hold checks: the hold still stops
    what nobody asked for."""
    if not any(row['host'] == host for row in holds):
        return False
    # A return already requested is finished, whoever asked: the hold does not
    # strand a host between the stop and its return.
    if control.get('return_requested_ts') is not None:
        return False
    return control.get('mode') == 'draining' and bool(control.get('automatic'))


def _frozen_wake_gate(frozen, lot):
    """#10759: the gate of a due wake currently deferred, or None."""
    if frozen is None:
        return None
    ident = lot.get("id")
    if ident is None or isinstance(ident, bool):
        return None
    try:
        key = int(ident)
    except (TypeError, ValueError):
        return None
    if hasattr(frozen, "get"):
        return frozen.get(key) or None
    return True if key in frozen else None


def _scheduled_wake_holds(lot, *, now, horizon, frozen, past_without_frozen=False):
    """#10759: does this lot's wake still ask the host to be up?

    A future wake inside the horizon always does. A past wake does too unless
    it was positively found frozen on an open human gate (#8285): then only
    the 24 h backstop (`FROZEN_WAKE_MAX_DEFER_S`) entering the horizon wakes
    the host. An un-frozen past wake (gate lifted/answered, or backstop
    reached, or unreadable gate) wakes a resting host: the deferred wake must
    be delivered, exactly as #9961 keeps it holding a running host.
    `past_without_frozen` keeps the historical reading of callers that do not
    know the gates: the elected-role wake already counted every past wake,
    `wake_due` only counted future ones."""
    wake = lot.get("wake_ts")
    if isinstance(wake, bool) or not isinstance(wake, (float, int)):
        return False
    if now <= wake <= now + horizon:
        return True
    if wake > now:
        return False
    if frozen is None:
        return past_without_frozen
    gate = _frozen_wake_gate(frozen, lot)
    if gate is not None:
        return not planned_waits.frozen_beyond(lot, now + horizon)
    return True


def _parked_id(lot, parked):
    """#10763: is this lot id in the effectively parked set?"""
    try:
        return lot.get("id") is not None and int(lot["id"]) in parked
    except (TypeError, ValueError):
        return False


def wake_due(host, control, listing, lots, controls, holds, *, now, horizon, target,
             ci=None, prevalidation=None, startable=(), due=None, frozen=None,
             held_lots=(), governance=None, burst=None, loads=None):
    """Only necessary capacity: immediate work, scheduled wake, CI queue,
    a due prevalidation (#8537), or a startable unassigned lot (#8419).

    `due` is the per-agent due-lot map of `host_release.author_due_lots`
    (#9718): the same reading that let the drain through decides the return,
    so a lot waiting on someone else cannot cancel the drain.
    `held_lots` (#10763): lots parked under an active hold; their scheduled
    wake is a poll, not a reason to wake the host. `frozen` (#10759): due
    wakes deferred by an open human gate; both share the 24 h/claim rule
    (`host_idle.parked_lots`)."""
    if host in holds:
        return False
    raw_parked = {int(ident) for ident in (held_lots or ())
                  if str(ident).lstrip('-').isdigit()}
    parked = host_idle.parked_lots(lots, raw_parked, now=now,
                                   horizon=now + horizon)
    due = host_release.due_without_parked(due, parked)
    # #10053: a dated manual drain waits for its announced return; the CI
    # queue and a prevalidation demand created by a packet do not cancel the
    # operator's window (#8129 already defers ordinary mail). The scheduled
    # return (`return_ts` within the horizon, below) and due work still wake.
    manual_window = host_release._dated_manual_drain(control)
    # #8031: a job the measured CI queue holds on labels this host's runners
    # serve is work for a stopped CI VM. `ci` is the evidence read by
    # `host_release.ci_wake_evidence`; `unknown` never wakes (it only forbids a
    # stop, see `stop_evidence`).
    if not manual_window and ci and ci.get('state') == 'waiting':
        return True
    # #8537: a live `waiting-host` demand waits for the host the canon names
    # as its prevalidation host. `prevalidation` is the evidence read by
    # `host_release.prevalidation_wake_evidence`; `unknown` never wakes (it
    # only forbids a stop, like #8031).
    if not manual_window and prevalidation and prevalidation.get('state') == 'waiting':
        return True
    # #7769: `admitted_hosts` is declarative and nullable (0029). A row outside
    # `canon sync` carries NULL, which `get` returns as-is: NULL means no
    # declared admission, as every other reader already treats it.
    known = {h for a in listing for h in (a.get('admitted_hosts') or ())}
    if host_release.return_targets(control, listing, controls, known_hosts=known,
                                   holds=holds, startable=startable, due=due,
                                   governance=governance, burst=burst,
                                   loads=loads):
        return True
    return adapter_wake_due(host, control, listing, lots, controls, holds,
                            now=now, horizon=horizon, frozen=frozen,
                            held_lots=held_lots)


def adapter_wake_due(host, control, listing, lots, controls, holds, *,
                     now, horizon, frozen=None, held_lots=()):
    """#10765: causes propres à l'adaptateur, invisibles au scanner.

    Un lot planifié dont l'échéance `wake_ts` entre dans l'horizon, ou une
    échéance de retour annoncée (`return_ts`) : le scanner ne les lit pas dans
    `host_release._advance`, l'adaptateur doit donc porter leur provenance
    pour que le retrait d'une intention automatique sans cause du scanner ne
    les emporte pas.

    #10763: un lot parqué sous hold actif (`held_lots`, via
    `host_idle.parked_lots`) ne réveille pas non plus l'hôte par sa seule
    échéance.
    """
    if host in holds:
        return False
    raw_parked = {int(ident) for ident in (held_lots or ())
                  if str(ident).lstrip('-').isdigit()}
    parked = host_idle.parked_lots(lots, raw_parked, now=now,
                                   horizon=now + horizon)
    known = {h for a in listing for h in (a.get('admitted_hosts') or ())}
    available = host_release._open_hosts(controls, known, holds)
    eligible = {a['name'] for a in listing
                if host in (a.get('admitted_hosts') or ()) and a.get('releve') not in ('election', 'preference')
                and a.get('mode') in (None, 'execute') and a.get('status') != 'stopped'
                and not (set(a.get('admitted_hosts') or ()) - {host}) & available}
    if any(lot.get('assignee') in eligible and lot.get('state') not in host_idle.DONE
           and not _parked_id(lot, parked)
           and _scheduled_wake_holds(lot, now=now, horizon=horizon,
                                     frozen=frozen) for lot in lots):
        return True
    if not eligible:
        return False
    deadline = control.get('return_ts')
    return isinstance(deadline, (float, int)) and deadline <= now + horizon


def elected_wake_due(role, lots, *, now, horizon, release_due=False, frozen=None,
                     held_lots=()):
    """A role needs its executor for active mail or a scheduled lot.

    #10759: the same frozen-wake rule as `wake_due` (`_scheduled_wake_holds`):
    a due wake deferred by an open human gate does not wake the elected role's
    host before the 24 h backstop, while a gate response/lift or the backstop
    puts it back in the wake causes. #10763: an active-held lot parked by
    `host_idle.parked_lots` does not wake the role either."""
    if (role.get('retired_ts') is not None
            or role.get('releve') not in ('election', 'preference')
            or role.get('lease_live') or role.get('status') == 'stopped'
            or role.get('mode') not in (None, 'execute')):
        return False
    raw_parked = {int(ident) for ident in (held_lots or ())
                  if str(ident).lstrip('-').isdigit()}
    parked = host_idle.parked_lots(lots, raw_parked, now=now,
                                   horizon=now + horizon)
    scheduled = any(lot.get('assignee') == role.get('name')
                    and lot.get('state') not in host_idle.DONE
                    and not _parked_id(lot, parked)
                    and _scheduled_wake_holds(lot, now=now, horizon=horizon,
                                              frozen=frozen,
                                              past_without_frozen=True)
                    for lot in lots)
    return bool(role.get('vm_wake_mail_id') or role.get('has_pending_prompt') or scheduled or release_due)


def elected_wake_target(role, candidates, lots, targets, holds, *, now, horizon,
                        stalled=(), open_hosts=(), release_due=False, frozen=None,
                        held_lots=()):
    """Choose one enrolled candidate for pending work on a lease-free role.

    A sleeping candidate has no fresh standing; its declared placement, not
    election readiness, is the evidence available before the machine starts.
    #8121: a declared, admitted and ready candidate already standing on an
    open host (the hub is never an adapter target) will take the role by
    election; waking a drained VM for it would pay for capacity the mesh
    already has.
    """
    if not elected_wake_due(role, lots, now=now, horizon=horizon,
                            release_due=release_due, frozen=frozen,
                            held_lots=held_lots):
        return None
    if any(c.get('declared') and c.get('admitted') and c.get('ready')
           and c.get('host') in open_hosts for c in candidates):
        return None
    admitted = set(role.get('admitted_hosts') or ())
    eligible = [c for c in candidates if c.get('declared') and c.get('admitted')
                and c.get('host') in admitted and c.get('host') in targets
                and c.get('host') not in holds and c.get('host') not in stalled]
    eligible.sort(key=lambda c: (c.get('preference_rank') is None,
                                 c.get('preference_rank') or 0, c['host']))
    return eligible[0]['host'] if eligible else None


def stalled_role_wakes(queue, targets, controls, *, now):
    """A bounded, still-pending return cannot indefinitely bar the reserve."""
    stalled = set()
    for candidate in targets:
        for request in queue.pending_all(candidate):
            created = request.get('created_ts')
            if (request.get('state') == 'busy' and current(controls.get(candidate), request)
                    and isinstance(created, (int, float))
                    and now - created >= ROLE_WAKE_FAILOVER_S):
                stalled.add(candidate)
    return stalled


def staging_refusal(tx, host=None):
    """#9921: a read-only staging verdict, to pause a prepared stop's aging.

    Deliberately no lock: this only decides whether to keep the durable stop
    intent fresh while a sequence holds the mesh. The authoritative check
    remains `staging_hold`, taken under the start's lock just before the
    effect. #10661: a host the active sequence reports absent and deferred
    does not hold its stop.
    """
    from . import staging_watch
    return staging_watch.refusal_text(staging_watch.active_run(tx), host=host)


def staging_hold(tx, host=None):
    """#9921: serialize a halt effect with the exclusive staging start.

    The start takes the same transaction-scoped advisory lock for its
    check-and-write. Taking it here and re-reading the shared log under it
    closes the window between `stop_evidence` and the effect: the lock is
    held until this transaction commits, so either the start commits a
    `running` snapshot first (seen here) or it waits until the intent or the
    halt command is committed. Returns the refusal text, or None. #10661: a
    host the sequence reports absent and deferred is not refused.
    """
    from . import staging_watch
    return staging_watch.hold_guard(tx, host=host)


#: #11822: prefix of the busy request's marker while a staging holds its wake.
POWERON_HELD = 'poweron held: '


def wake_hold(cfg, tx, q, request, host, target):
    """#11822: the staging guard of a power-on, with its reason on the request.

    Same lock and re-read as `staging_hold`. A CI host (`kind: ci`) that
    neither the canon's staging topology nor the active sequence names takes
    no part in it: its wake is not held (h-20270102-02, ameesh-ci-1 kept off
    20 min by a sequence blocked on an agent VM). Agent hosts, hosts of the
    topology, an empty or unreadable topology and an unreadable staging state
    still hold. A held wake writes its reason on the busy request, dated by
    the first tick that saw it (`ameesh hosts`); a committed wake intent is
    never overwritten.
    """
    from . import release_cutoff, staging_watch
    staging_watch.hold_lock(tx)
    state = staging_watch.active_run(tx)
    refusal = staging_watch.refusal_text(state)
    if refusal and target.get('kind') == 'ci' and state.get('state') == 'active':
        topology = release_cutoff.staging_topology_of(cfg)
        if (topology.hosts and host not in topology.hosts
                and host not in (state.get('hosts') or {})):
            return None
    if refusal:
        marker = POWERON_HELD + refusal
        if request.get('result') not in (marker, POWERON_INTENT, POWERON_SENT):
            q.finish(request, 'pending', marker)
    return refusal


def stop_evidence(cfg, db, host, control, *, now, quiet_s=None, on_ts=None):
    """Revalidate native release proof and elected leader/reserve at effect time.

    #8421 (owner decision of 21/11, « hub seul au repos »): a declared
    `capacity: services` hub takes the elected guard's place, so the leader
    and its reserve may stop and be woken by the adapter (#8028).

    `on_ts` is accepted for the shared call site (#8422): an agent host proves
    its rest from the host reading, a CI host from its measured runners.
    """
    canons, unknown = host_release._canon_read(cfg)
    if unknown:
        raise Refused('canon unavailable')
    if not canons:
        # #8126: an absent `canons` key is a configuration to write, not a
        # canon to synchronize; the operator must see which one is missing.
        raise Refused('no canon configured')
    store = storage.of(db)
    reading = store.hosts.latest(host)
    listing = store.operations.listing()
    # Match the return decision for a dated manual drain (#8129).  Only the
    # idle projection ignores ordinary active and passive mail; keep the original listing
    # for the remaining safety checks. Missing urgent evidence stays unknown.
    idle_listing = listing
    if listing is not None and host_release._dated_manual_drain(control):
        idle_listing = [dict(row, unread=(None if row.get('unread') is None
                                          or row.get('urgent_unread') is None
                                          else bool(row['urgent_unread']
                                                    or row.get('restart_requested_ts'))),
                             passive_unread=0)
                        if row.get('host') == host else row for row in listing]
    fp = host_idle.snapshot(cfg, db, canons, {host: reading}, now=now,
                            listing=idle_listing, history_s=quiet_s).get(host)
    if not fp:
        raise Refused('idle burst evidence unavailable: host projection missing')
    if fp.get('capacity') != 'burst':
        raise Refused('idle burst evidence unavailable: host is not burst')
    if fp.get('unknown'):
        raise Refused('idle burst evidence unavailable: ' + '; '.join(fp['unknown']))
    # Always read elections even when baseline declarations are complete.
    # #8421 (owner decision of 21/11): a `capacity: services` hub takes the
    # elected guard's place, so the roles may sleep there and be woken by the
    # adapter (#8028); without one the leader and its ready reserve stay up.
    services = host_idle.service_hosts(canons)
    for name in host_lifecycle.critical_names(cfg, db, canons=canons):
        if host in host_idle.elected_guard(election.status(db, name), services):
            raise Refused('elected leader or reserve protected')
    # #8031: a CI host is stopped only on a readable, fresh queue. An
    # unreadable reading is doubt: it never wakes, but it forbids the halt
    # (`release_blocker` names it), because a job could be waiting on labels
    # this VM's runners serve. A named lease or turn is reported first.
    ci = host_release.ci_wake_evidence(db, host, now=now,
                                       released_ts=control.get('released_ts'))
    # #8537: a live `waiting-host` demand keeps this host up; an unreadable
    # canon/read is doubt and refuses the halt, never a wake.
    prevalidation = host_release.prevalidation_wake_evidence(
        cfg, db, host, now=now, canons=canons)
    # #9921: a running staging sequence holds the mesh (the same shared log
    # that carries its exclusivity lock); no halt and no halt intent until it
    # ends, then the next tick applies the stop if the rest still holds.
    from . import staging_watch
    staging = staging_watch.active_run(db)
    from . import release_progress
    try:
        release_roles, _ = release_progress.due_roles(
            cfg, db, now=now, horizon=max(float(cfg.idle_after_s), 600.0))
    except Exception:
        release_roles = ()
    reason = host_release.release_blocker(control, listing, reading,
                                          footprint=fp, cfg=cfg, now=now,
                                          adapter_wait=True, ci=ci,
                                          prevalidation=prevalidation,
                                          release_roles=release_roles,
                                          staging=staging)
    if reason:
        # #7799: the R1 entry guard. `release_blocker` names the placed agents
        # whose lease is still live ("a lease is still held: <agents>"), so the
        # adapter refuses the halt at effect time and the journal says who
        # keeps the host up instead of an anonymous "no longer idle".
        raise Refused('host no longer idle: ' + reason)
    if fp.get('state') != 'idle':
        raise Refused('host no longer idle: state=%s, active turns=%s, leases=%s, '
                      'idle since=%s, idle threshold=%s s'
                      % (fp.get('state'), fp.get('active_turns'), fp.get('leases'),
                         fp.get('idle_since'), fp.get('idle_after_s')))
    return fp


def ci_stop_evidence(cfg, db, host, control, *, now, quiet_s=None, on_ts=None, after=None):
    """#8422: rest proof of a `kind: ci` target, without a host reading.

    A CI VM publishes no host reading, has no ameesh runner and no probe
    agent. Its rest is measured on the same CI domain as its wake (#8031):
    the wake queue must be readable and idle (a waiting job or an unreadable
    measurement is doubt and forbids the stop), no registered runner may be
    busy, and the last busy scan, bounded by the VM's own `on_since`, must be
    older than `quiet_s` (the enrollment hysteresis, at least
    `idle_after_s`). The returned footprint has the shape the tick's
    hysteresis reads (`state`, `capacity`, `idle_since`).
    """
    canons, unknown = host_release._canon_read(cfg)
    if unknown:
        raise Refused('canon unavailable')
    if not canons:
        raise Refused('no canon configured')
    activity = host_release.ci_runner_activity(db, host, now=now, after=after)
    if activity.get('state') == 'inert':
        raise Refused('CI runners not measured')
    if activity.get('state') != 'ok':
        raise Refused(activity.get('reason') or 'CI runners unreadable')
    if activity.get('busy'):
        raise Refused('CI runner busy: ' + ', '.join(activity['busy']))
    ci = host_release.ci_wake_evidence(
        db, host, now=now, released_ts=(control or {}).get('released_ts'), after=after)
    if ci.get('state') == 'waiting':
        raise Refused('CI job waiting for %s (%s)' % (
            ', '.join(ci.get('labels') or ()), ci.get('repo') or '?'))
    if ci.get('state') != 'idle':
        raise Refused('CI queue unreadable: '
                      + (ci.get('reason') or 'no measurement'))
    # #8537: a CI target listed as a prevalidation host obeys the same rule;
    # otherwise this is inert. Doubt never opens the halt.
    prevalidation = host_release.prevalidation_wake_evidence(
        cfg, db, host, now=now, canons=canons)
    if prevalidation.get('state') == 'waiting':
        raise Refused('prevalidation due for #%s (%s)' % (
            prevalidation.get('lot') or '?',
            str(prevalidation.get('sha') or '?')[:12]))
    if prevalidation.get('state') == 'unknown':
        raise Refused('prevalidation due unreadable: '
                      + (prevalidation.get('reason') or 'no measurement'))
    idle_since = max((value for value in (activity.get('last_busy_ts'), on_ts)
                      if isinstance(value, (int, float))), default=None)
    if quiet_s is not None and idle_since is None:
        # Neither a busy scan nor the VM's own start instant: the quiet
        # bound cannot be proved. Doubt never opens a drain.
        raise Refused('CI rest not measured')
    if (quiet_s is not None and idle_since is not None
            and now - idle_since < quiet_s):
        raise Refused('CI runners not at rest for %d s'
                      % math.ceil(quiet_s - (now - idle_since)))
    return {'capacity': 'burst', 'unknown': [], 'state': 'idle',
            'idle_since': idle_since}


def current(control, request):
    return bool(control and not control['claims_open']
                and control['mode'] in ('draining', 'returning')
                and control['generation'] == request['generation']
                and control['release_epoch'] == request['release_epoch'])


def halt_superseded(request):
    """#9921: the result to keep when a return supersedes a stop request.

    `halt intent` is committed before `halt_argv` and `halt sent` after it, so
    either marker means the OS halt may still be in flight (or may have run
    from a worker that died before its commit). The return closes the request:
    no later tick will run another effect. But a plain obsoletion would erase
    the only durable evidence and let a staging start while the VM goes down;
    `HALT_SUPERSEDED` keeps the reservation in `staging_watch` until the live
    control leaves `draining`/`returning` (a completed return) or a new
    generation/epoch replaces the wave. None when no halt may run.
    """
    from . import staging_watch
    if request.get('result') in staging_watch.HALT_MAY_RUN:
        return staging_watch.HALT_SUPERSEDED
    return None


def settle_obsolete(db, host):
    """Settle the queued requests the live control no longer owns (#5932).

    A return can reopen the gate before the worker reads the request it
    superseded. Left pending, that row would keep the stall alert alive
    forever while the VM serves again (auditeur B1). The single UPDATE is
    fenced on the request's own generation/epoch and on the live control:
    a request of the current closed wave is never touched, and a concurrent
    new drain cannot be caught (its request carries the newer epoch).

    #9921: an obsolete stop request is not proof the halt ended. When its
    durable marker says the command may run, keep the reservation marker
    instead of the generic reason: the staging guard reads it until the
    control leaves `draining`/`returning` or the wave changes."""
    from . import staging_watch
    db.execute(
        "UPDATE vm_adapter_requests v SET status='obsolete',"
        "result=CASE WHEN v.result = any(%s) THEN %s"
        " ELSE 'superseded before the worker read it' END,"
        "updated_at=clock_timestamp() "
        "WHERE v.host=%s AND v.status='pending' AND NOT EXISTS ("
        " SELECT 1 FROM host_lifecycle c WHERE c.host=v.host"
        " AND c.generation=v.generation AND c.release_epoch=v.release_epoch"
        " AND c.mode IN ('draining','returning') AND NOT c.claims_open)",
        (sorted(staging_watch.HALT_MAY_RUN),
         staging_watch.HALT_SUPERSEDED, host))


def prepare_elected_wake(db, policy, host, listing, lots, controls, holds, *,
                         release_roles=(), frozen=None, held_lots=()):
    """Persist a role return before contacting the provider, even if it fails.

    Rend True quand une relève élue a demandé le retour de `host` dans cette
    transaction (#10765 : cause propre à l'adaptateur)."""
    if host in holds:
        return False
    raw_parked = {int(ident) for ident in (held_lots or ())
                  if str(ident).lstrip('-').isdigit()}
    with db.transaction() as tx:
        q = Queue(tx)
        if not q.worker_lock(host):
            return False
        control = q.lock(host)
        if not control or control['claims_open'] or control['mode'] not in ('draining', 'returning'):
            return False
        now = q.now()
        parked = host_idle.parked_lots(
            lots, raw_parked, now=now, horizon=now + policy['wake_delay_s'])
        # #8121: same open-host evidence as wake_due. A candidate ready on a
        # host whose claims are open (the hub, never an adapter target) takes
        # the role by election; no drained VM is woken for it.
        known = {h for row in listing for h in (row.get('admitted_hosts') or ())}
        open_hosts = host_release._open_hosts(controls, known, holds)
        stalled = None
        for role in listing:
            release_due = role.get('name') in release_roles
            if not elected_wake_due(role, lots, now=now, horizon=policy['wake_delay_s'],
                                    release_due=release_due, frozen=frozen,
                                    held_lots=parked):
                continue
            status = election.status(tx, role['name'])
            if status.get('holder'):
                continue
            if stalled is None:
                stalled = stalled_role_wakes(q, policy['targets'], controls, now=now)
            if elected_wake_target(role, status['candidates'], lots, policy['targets'], holds,
                                   now=now, horizon=policy['wake_delay_s'], stalled=stalled,
                                   open_hosts=open_hosts, release_due=release_due,
                                   frozen=frozen, held_lots=parked) == host:
                q.return_intent(host, reason='elected role wake: %s' % role['name'],
                                adapter_cause=True)
                q.request(host, control['generation'], control['release_epoch'], 'busy')
                scheduled = next((lot for lot in lots if lot.get('assignee') == role['name']
                                  and lot.get('state') not in host_idle.DONE
                                  and not _parked_id(lot, parked)
                                  and _scheduled_wake_holds(
                                      lot, now=now, horizon=policy['wake_delay_s'],
                                      frozen=frozen,
                                      past_without_frozen=True)), None)
                cause = ({'mail_id': role['vm_wake_mail_id']} if role.get('vm_wake_mail_id')
                         else {'prompt': True} if role.get('has_pending_prompt')
                         else {'lot_id': scheduled.get('id')} if scheduled
                         else {'release_cutoff': True} if release_due else {})
                tx.execute("INSERT INTO ameesh_events(type,object,project,data) "
                           "VALUES ('vm.elected_wake',%s,%s,%s::jsonb)",
                           (host, role.get('project'), json.dumps(
                               dict(role=role['name'], generation=control['generation'],
                                    release_epoch=control['release_epoch'], **cause))))
                return True
    return False


def run_poweron_effects(db, policy, effects, provider):
    """#9984 B (ameesh-cx2, #51971): run committed wake intents after their commit.

    `_tick_host` commits the intent in its transaction (`poweron_at`, the
    return request and the `poweron intent` marker) and hands the provider call
    here: the effect never shares that transaction, so a worker killed after
    the provider accepted cannot roll the proof back. The second transaction
    only journals the accepted call; losing it leaves the durable intent,
    which still forbids reading the host as off for staging.
    """
    for host, request in effects:
        provider.action(policy['targets'][host], 'poweron')
        with db.transaction() as tx:
            q = Queue(tx)
            control = q.control(host)
            pending = q.pending(host)
            if (control and pending and current(control, pending[0])
                    and pending[0]['state'] == 'busy'
                    and pending[0]['result'] == POWERON_INTENT):
                q.finish(pending[0], 'pending', POWERON_SENT)


def tick_host(cfg, db, policy, host, provider, *, probe=run_probe, evidence=None,
              adapter_cause=False):
    """One bounded operator tick; never opens native claims itself.

    #8382: the successful provider read of a tick stays durable even when the
    tick aborts (an idle guard refusal is the normal case). Its transaction
    rolls back, so `_tick_host` hands the state back through `tick_state` and
    it is replayed in its own transaction before the failure leaves. Only a
    real observation gap (unreadable provider, stopped worker) then breaks the
    90 s continuity and resets `on_since`.

    #8422: `evidence` defaults to the proof of the target's kind; a CI target
    reads its runners instead of the host reading.
    """
    if evidence is None:
        evidence = (ci_stop_evidence
                    if policy['targets'][host].get('kind') == 'ci'
                    else stop_evidence)
    tick_state = []
    effects = []
    try:
        result = _tick_host(cfg, db, policy, host, provider, probe=probe,
                            evidence=evidence, tick_state=tick_state,
                            effects=effects, adapter_cause=adapter_cause)
        if result == POWERON_INTENT:
            # The tick's transaction is committed: the wake intent is durable
            # before the provider call. The call is replayed every tick until
            # the provider reports the VM out of `stopped`.
            run_poweron_effects(db, policy, effects, provider)
            result = 'starting'
    except Exception:
        if tick_state:
            try:
                # Same adapter lock as the tick: a duplicate worker in flight
                # keeps its own observation rather than being overwritten by
                # this older read.
                with db.transaction() as tx:
                    q = Queue(tx)
                    if q.worker_lock(host):
                        q.observe(host, tick_state[0], policy['observation_gap_s'],
                                  policy['min_on_s'], ci_observation_repo(policy['targets'][host]))
            except Exception:
                # Never replace the tick's own failure: the next tick (or the
                # worker stall alert) carries the database side.
                pass
        raise
    if policy['targets'][host].get('replica'):
        if result == 'ready':
            # After the commit: the return stands whatever the exit answers.
            return standby_exit(db, policy, host, probe)
        # #8459: an exit owed by an earlier return is replayed at every tick,
        # even once the control left the release (`inactive`): the hub's
        # synchronous list stays empty until `sortir` succeeds. Never during a
        # release: `entrer` owns the standby state then.
        control = Queue(db).control(host) or {}
        if (result == 'inactive'
                and control.get('mode') not in ('draining', 'returning')
                and (control.get('standby_entered_ts') is not None
                     or control.get('standby_exit_failed_ts') is not None)):
            replayed = standby_exit(db, policy, host, probe, prefix='inactive')
            if not replayed.endswith(WAITS_OTHER):
                return replayed
            result = replayed
        # #11262: a healthy replica restores an empty list while another
        # replica stays in its release (stopped, or stuck there): no other
        # gesture would, the stopped one's exit waits for its own return.
        if (result == 'inactive' or result.endswith(WAITS_OTHER)) \
                and control.get('mode') not in ('draining', 'returning') \
                and control.get('claims_open') \
                and other_replica_in_release(db, policy, host) \
                and synchronous_list_empty(db):
            return restore_list_with(db, policy, host, probe)
    return result


def wake_delay(observed, policy, target):
    """#10522: the measured wake delay, or the enrolled one without a valid measure.

    A wake runs from the power-on to the host's return (CI runners online,
    #10475; agent hosts running with a fresh reading after the power-on,
    #10661), marked by `wake_measured_for`. A value without that marker was
    measured up to `healthy` (after probes, reconciliation or staging waits):
    it would require a rest of `2 x delay` that may exceed any calm window
    (AG1 measured 10 876 s, 3 h, and kept its idle-drained pending 5 h 30),
    and a new measure needs a stop first. It is ignored, not bounded: a real
    wake is not bounded by `health_deadline_s` (no probe for CI)."""
    measured = observed['wake_delay_s']
    if not observed.get('wake_measured'):
        measured = None
    return measured or policy['wake_delay_s']


def idle_drain_bound(cfg, policy, delay):
    """#10661: how long an idle-drained request may stay pending before intent.

    The worker legitimately waits for the rest hysteresis (`quiet_s`) and a
    full stall bound to commit the stop intent; past that, the request is
    obsolete with a named reason and the host returns instead of staying
    drained and silent. A later busy already supersedes it directly.
    """
    quiet_s = max(float(cfg.idle_after_s), float(policy['min_on_s']), 2 * delay)
    return max(float(cfg.host_release_drain_bound),
               quiet_s + float(cfg.host_release_adapter_stall))


def ci_draining_without_evidence(queue, host, control, slot):
    """#9989: a closed CI host outside an active transition must return when
    the reservation read is unavailable.

    The GitHub reservation evidence gates a new stop. It must not keep a host
    drained: with no transition slot held, no halt can be in flight, so the
    durable stop intent is settled as a return. An open host stays open (a stop
    never starts on doubt), a manual drain keeps its operator intent, and a
    held slot keeps the strict gate (a halt may still be in flight and is
    reconciled, not overridden). A halted VM keeps its drained control with
    no pending stop: it is not a stop intent and waits for a real reservation.
    """
    if not (bool(control) and control.get('automatic')
            and not control['claims_open']
            and control['mode'] in ('draining', 'returning')
            and slot.get('host') != host):
        return False
    pending = queue.pending(host)
    return bool(pending and pending[0]['state'] == 'idle-drained'
                and pending[0].get('result') in (None, STOP_PREPARED)
                and current(control, pending[0]))


def tick_target(cfg, db, policy, host, provider, *, probe=run_probe,
                evidence=None, ci_read=None):
    """#8422: dispatch one enrolled target to its own controller.

    An agent target keeps the historical tick. A CI target has no ameesh
    runner and no Host-card lifecycle hook, so nobody on the VM asks for the
    withdrawal: the operator worker is its controller. While the target is
    free (`available` or known), `ci_start` decides whether the measured rest
    opens the drain; once the control is draining/returning, the normal tick
    carries the two phases and the wake.
    """
    target = policy['targets'][host]
    if target.get('kind') != 'ci':
        return tick_host(cfg, db, policy, host, provider, probe=probe,
                         evidence=evidence)
    control = Queue(db).control(host)
    if not control or control['mode'] not in ('draining', 'returning') or control['claims_open']:
        # #10592: an open CI host never reaches `_tick_host`, which settles
        # the rows a return superseded; without this a stop request stays
        # pending while the VM serves (ci-3, generation 20, 01:26Z → 08:00Z).
        settle_obsolete(db, host)
    ci_adapter_cause = False
    if target.get('ci_transition'):
        queue = Queue(db)
        slot = queue.ci_transition_current()
        if (slot.get('host') == host and slot.get('return_requested')
                and control and control['mode'] in ('draining', 'returning')):
            queue.return_intent(host, reason='CI reservation or return during transition',
                                adapter_cause=True)
            ci_adapter_cause = True
            control = queue.control(host)
        try:
            if ci_read is None:
                raise Refused('CI reservation reader unavailable')
            settings = ci_transition_settings(target)
            observation = host_release.ci_reservation_observe(
                db, cfg, host, ci_read, now=queue.now(), ttl_s=settings['reservation_ttl_s'])
        except Exception as error:  # noqa: BLE001 - fixed redacted motif only
            reason = host_release.ci_reservation_reason(error)
            if not control or control.get('return_requested_ts') is None:
                if not ci_draining_without_evidence(queue, host, control, slot):
                    return ci_observe(policy, host, provider, queue, reason)
                queue.return_intent(host, reason=reason, adapter_cause=True)
                ci_adapter_cause = True
                control = queue.control(host)
            observation = {'waiting': None}
        if observation['waiting']:
            if control and control['mode'] in ('draining', 'returning'):
                queue.return_intent(host, reason='CI reservation waiting',
                                    adapter_cause=True)
                ci_adapter_cause = True
                control = queue.control(host)
            else:
                return ci_observe(policy, host, provider, queue,
                                  'CI reservation waiting')
    if control and control['mode'] in ('draining', 'returning'):
        if control['claims_open']:
            return 'returning'
        result = tick_host(cfg, db, policy, host, provider, probe=probe,
                           evidence=evidence, adapter_cause=ci_adapter_cause)
        if result == 'CI fenced halt ready':
            if ci_read is None:
                return 'CI GitHub evidence unavailable'
            start_fenced_ci_halt(cfg, db, policy, host, provider, ci_read)
            return 'CI halt requested'
        if result == 'CI slot active':
            if ci_read is None:
                return 'CI GitHub evidence unavailable'
            return reconcile_fenced_ci_halt(cfg, db, policy, host, provider, ci_read)
        if (target.get('ci_transition') and result in ('no request', 'held')
                and Queue(db).ci_transition_current()['host'] == host):
            if ci_read is None:
                return 'CI GitHub evidence unavailable'
            return reconcile_fenced_ci_halt(cfg, db, policy, host, provider, ci_read)
        return result
    return ci_start(cfg, db, policy, host, provider)


def ci_observe(policy, host, provider, queue, result):
    """#10592: keep the provider reading continuous on an early CI return.

    `observe` resets `on_since` after a gap longer than `observation_gap_s`.
    A tick that stops on the reservation read used to skip the reading, so
    hours of unavailable evidence made a running VM look powered on only at
    the next `ci_start` (ci-1/2/3: `on_since` 07:06Z after a wake at 23:54Z).
    A provider failure keeps the tick's own result."""
    try:
        queue.observe(host, provider.state(policy['targets'][host]),
                      policy['observation_gap_s'], policy['min_on_s'],
                      ci_observation_repo(policy['targets'][host]))
    except Exception:  # noqa: BLE001 - the reading is evidence, not the tick
        pass
    return result


def ci_return_pending(db, host):
    """Allow an already requested return to progress despite inspection failure."""
    queue = Queue(db)
    control = queue.control(host)
    if not control or control.get('mode') not in ('draining', 'returning'):
        return False
    if control.get('return_requested_ts') is not None:
        return True
    slot = queue.ci_transition_current()
    return slot.get('host') == host and slot.get('return_requested') is True


def reconcile_ci_return_if_running(db, policy, host, provider, read):
    """Leave a stopped VM to the normal wake path before resuming runners."""
    if (read is None or not Queue(db).ci_resume_debts(host)
            or provider.state(policy['targets'][host]) != 'running'):
        return False
    reconcile_ci_return(db, policy, host, provider, read)
    return True


def ci_start(cfg, db, policy, host, provider):
    """#8422: the controller opens a CI drain on a measured rest.

    The stop proof is the same as the halt's (`ci_stop_evidence`): readable
    idle wake queue, no busy runner, last busy older than the enrollment
    hysteresis. The drain is written `automatic` and claims are closed, like
    the scanner does for an agent host; the two adapter requests are queued
    right after, so the existing two-phase stop carries it. A failure between
    the two writes is repaired by the next tick (the control is draining and
    its `draining` request is missing).

    A returned CI host is `available` with claims **open**: `ci_ready`
    reopens them (`undrain`) before `complete_return`, and no agent ever
    claims on a CI VM. That state is the normal start of a new cycle, not a
    concurrent wave. The generation/epoch read before the stop proof must
    still be the live one when the proof is done; `drain` is then the atomic
    decision (it closes claims in its own transaction), and a concurrent wave
    that won it keeps its generation and requests.
    """
    try:
        holds = {row['host']: row for row in storage.of(db).hosts.holds()}
    except Exception:  # noqa: BLE001 - a hold is safety, not a tick crash
        return 'holds unreadable'
    if host in holds:
        return 'held'
    control = Queue(db).control(host)
    now = Queue(db).now()
    state = provider.state(policy['targets'][host])
    observed = Queue(db).observe(host, state, policy['observation_gap_s'],
                                 policy['min_on_s'], ci_observation_repo(policy['targets'][host]))
    if state != 'running':
        return 'provider ' + state
    delay = wake_delay(observed, policy, policy['targets'][host])
    quiet_s = max(cfg.idle_after_s, policy['min_on_s'], 2 * delay)
    try:
        ci_stop_evidence(cfg, db, host, control or {}, now=now,
                         quiet_s=quiet_s, on_ts=observed['on_ts'])
    except Refused as exc:
        return 'CI rest: ' + str(exc)
    fresh = Queue(db).control(host)
    if fresh and fresh['mode'] not in (None, 'available'):
        return 'CI control changed'
    if ((fresh or {}).get('generation') != (control or {}).get('generation')
            or (fresh or {}).get('release_epoch')
            != (control or {}).get('release_epoch')):
        return 'CI control changed'
    try:
        # #8553 (B de cx2): a CI target publishes no host reading and is not
        # returned through an agent reconciliation: its rest proof is the CI
        # queue, and a guest job killed by the stop is a lost job, not a
        # return raced by its work. The gate still applies its lender proof
        # when a reading of this host carries `guest_jobs`; the declared
        # lending flag is left to the paths that do have that reading.
        row = storage.of(db).host_lifecycle.drain(
            host, actor='vm-adapter', automatic=True, close_claims=True)
    except host_lifecycle.GuestDrainDeferred:
        # #8553: a guest job holds the host; no new one is admitted until the
        # next tick retries the drain.
        return 'guest job running'
    if row is None:
        return 'drain refused'
    if row['mode'] != 'draining' or row['claims_open']:
        return 'CI control changed'
    q = Queue(db)
    q.request(host, row['generation'], row['release_epoch'], 'draining')
    q.request(host, row['generation'], row['release_epoch'], 'idle-drained')
    return 'draining requested'


def replicas_back(db, policy):
    """#8420: every replica target is back: no release, or its return done.

    Its `busy` request done for the live generation/epoch is the healthy
    return (`healthy and reconciled`), claims still closed or already
    reopened by the native hook (the mode stays `returning` until
    `complete_return`)."""
    controls = {c['host']: c for c in storage.of(db).host_lifecycle.listing()}
    q = Queue(db)
    for name, target in policy['targets'].items():
        if not target.get('replica'):
            continue
        control = controls.get(name)
        if not control or (control['claims_open']
                           and control['mode'] not in ('draining', 'returning')):
            continue
        if (control['mode'] == 'returning'
                and q.status(name, control['generation'], control['release_epoch'],
                             'busy') == 'done'):
            continue
        return False
    return True


WAITS_OTHER = '; standby exit waits for the other replica'


def other_replica_in_release(db, policy, host):
    """#11262: another replica target is in its release (gates closed, or a
    release or return not completed) and its standby entry is recorded: the
    hub may hold the standby mode for it."""
    controls = {c['host']: c for c in storage.of(db).host_lifecycle.listing()}
    for name, target in policy['targets'].items():
        if name == host or not target.get('replica'):
            continue
        control = controls.get(name)
        if control and control.get('standby_entered_ts') is not None \
                and (not control['claims_open']
                     or control['mode'] in ('draining', 'returning')):
            return True
    return False


def synchronous_list_empty(db):
    """#11262: the hub's `synchronous_standby_names` reads empty. The worker's
    connection is to the primary; an unreadable value is never read as empty
    (no gesture: the safe side)."""
    try:
        rows = db.query('SHOW synchronous_standby_names')
    except Exception:
        return False
    if not rows:
        return False
    value = next(iter(rows[0].values()), None)
    return value is not None and not str(value).strip()


def restore_list_with(db, policy, host, probe):
    """#11262: `sortir --pour <host>` from a healthy replica while another one
    is in its release and the list is empty.

    In standby mode the script confirms `host` (in flux and caught up), clears
    only its own mark and restores ANY 1 with it; the stopped replica keeps
    its mark and its exit debt (#8557). A healthy replica has no exit debt of
    its own here, so a failure records none and raises no alert (the stopped
    replica's alert already stands); the next idle tick tries again.

    B de revue cx2 (#11262): the gesture runs under `host`'s worker lock and
    host gate, with its lifecycle row locked, and every condition is read
    again there. A release of `host` (gates closed, drain or stop request,
    `entrer`) is fenced by the same gate and row: it cannot start between the
    check and `sortir`, so a late `sortir` never clears a fresh mark nor
    restores the list on a replica about to stop. A busy gate defers to the
    next tick."""
    argv = policy['targets'][host]['standby_exit_argv']
    timeout = policy['standby_timeout_s']
    with db.transaction() as tx:
        q = Queue(tx)
        if not q.worker_lock(host):
            return 'inactive; synchronous list restore deferred (worker lock busy)'
        try:
            control = q.lock(host, try_gate=True)
        except GateBusy:
            return 'inactive; synchronous list restore deferred (host gate busy)'
        if (not control or not control.get('claims_open')
                or control.get('mode') in ('draining', 'returning')
                or q.pending(host)):
            return 'inactive; synchronous list restore skipped (host leaving)'
        if not (other_replica_in_release(tx, policy, host)
                and synchronous_list_empty(tx)):
            return 'inactive'
        if probe is run_probe:
            ok = standby_exit_probe(argv, timeout, host=host)
        else:
            ok = probe(argv, timeout)
        if not ok:
            return 'inactive; synchronous list restore failed (another replica in release)'
        q.note_standby_exit_ok(host)
        still_empty = synchronous_list_empty(tx)
    if still_empty:
        # Outside standby mode the script confirms `host` without touching
        # the list: say so rather than claim a restore.
        return 'inactive; standby exit ran, synchronous list still empty'
    return 'inactive; synchronous list restored (another replica in release)'


def standby_exit(db, policy, host, probe, *, prefix='ready'):
    """#8420/#8459: `mode-veille.sh sortir --pour <host>` once every replica is back.

    Idempotent on the hub (no standby mode: nothing to restore), so each
    completed replica return calls it, and #8459 replays it at every idle tick
    while the debt is recorded. A failure never undoes the return: it is
    journalled once per host and episode and alerted
    (`host_release_standby_exit_failed`), and the list stays empty (safe,
    degraded durability) until a later tick or an operator restores it.
    #11217: the default probe journals the exit code and bounded last line of
    a failed `standby_exit_argv`, so the cause reads from the worker log alone.

    The debt and the mark (mode-veille.partants) are **per host** (B de revue
    #8557): the script confirms only `host` (in flux and caught up) and clears
    only its mark; success clears only `host`'s debt. Another replica may still
    owe its own return confirmation, and clearing its debt here would leave its
    mark with no replay. The script also fails when it cannot remove `host`'s
    mark: the debt is then kept and replayed, so a mark never outlives the debt
    that carries its retry."""
    if not replicas_back(db, policy):
        return prefix + WAITS_OTHER
    argv = policy['targets'][host]['standby_exit_argv']
    timeout = policy['standby_timeout_s']
    if probe is run_probe:
        ok = standby_exit_probe(argv, timeout, host=host)
    else:
        ok = probe(argv, timeout)
    if ok:
        with db.transaction() as tx:
            Queue(tx).note_standby_exit_ok(host)
        return prefix + '; standby exited'
    with db.transaction() as tx:
        q = Queue(tx)
        control = q.control(host) or {}
        # One event per host and episode: a replay every 30 s must not fill the
        # journal, and another replica's failure is its own episode.
        first = control.get('standby_exit_failed_ts') is None
        if first:
            tx.execute("INSERT INTO ameesh_events(type,object,project,data) "
                       "VALUES ('vm.standby_exit_failed',%s,NULL,%s::jsonb)",
                       (host, json.dumps(dict(generation=control.get('generation'),
                                              release_epoch=control.get('release_epoch')))))
        q.note_standby_exit_failed(host)
    return prefix + '; standby exit failed (synchronous list left empty)'


def ci_ready(q, db, host, control, request, *, after, now):
    """#8422: a CI VM is back once its measured runners are online.

    No host reading and no probe agent exist on these VMs; the return proof is
    the CI measurement itself, made **after** the power-on: every registered
    runner of the host online, none busy (README). The `busy` request is
    completed with that proof, then the control returns: `undrain` opens the
    gate (there is no agent claim to reopen) and `complete_return` makes the
    host `available`, so the controller can open a later drain.
    """
    if q.ci_resume_debts(host) or q.ci_transition_current()['host'] == host:
        return 'CI recovery pending'
    activity = host_release.ci_runner_activity(db, host, now=now, after=after)
    if activity.get('state') == 'inert':
        return 'CI runners not measured'
    if activity.get('state') != 'ok':
        return activity.get('reason') or 'CI runners unreadable'
    if not activity.get('online'):
        return 'CI runners offline'
    # #10475: runners all online in a reading after the power-on end the wake,
    # busy or not; waiting for their rest would charge their jobs to it.
    q.wake_measured(host)
    if activity.get('busy'):
        return 'CI runner busy after return'
    q.healthy(host)
    q.complete(request, 'runners online')
    api = storage.of(q.db).host_lifecycle
    if control['mode'] != 'returning':
        if api.undrain(host, actor='vm-adapter', claims_open=True,
                       generation=control['generation'],
                       release_epoch=control['release_epoch']) is None:
            return 'return pending'
    if not api.complete_return(host, control['generation']):
        return 'return pending'
    return 'ready'


def _tick_host(cfg, db, policy, host, provider, *, probe, evidence, tick_state,
               effects, adapter_cause=False):
    target = policy['targets'][host]
    store = storage.of(db)
    controls = {c['host']: c for c in store.host_lifecycle.listing()}
    control = controls.get(host)
    if not control or control['mode'] not in ('draining', 'returning') or control['claims_open']:
        settle_obsolete(db, host)
        return 'inactive'
    from . import release_progress
    try:
        release_roles, _unknown = release_progress.due_roles(
            cfg, db, now=time.time(), horizon=policy['wake_delay_s'])
    except Exception:
        release_roles = ()
    wake_listing = store.operations.listing()
    open_lots = store.operations.open_lots_activity(None)
    try:
        frozen = planned_waits.frozen_wakes(
            db, open_lots, host=host, cfg=cfg, now=time.time(),
            agents=wake_listing)
    except Exception:  # noqa: BLE001 - doubt keeps #9961 (no frozen exemption)
        frozen = {}
    # #10763: a lot under an active hold polls its holder; its scheduled wake
    # must neither show as due work nor wake a drained host. Only lots the
    # decisions below can name matter: scheduled wakes and the open lots of
    # agents whose aggregate `actionable_lots` is non-zero.
    awake = {row.get('name') for row in wake_listing or ()
             if row.get('actionable_lots')}
    held_lots = host_idle.held_lots(
        db, [lot for lot in open_lots
             if lot.get('wake_ts') is not None or lot.get('assignee') in awake],
        cfg=cfg)
    elected_wake = prepare_elected_wake(
        db, policy, host, wake_listing, open_lots, controls,
        {h['host']: h for h in store.hosts.holds()},
        release_roles=release_roles, frozen=frozen, held_lots=held_lots)
    # #8419: the unassigned startable lots are a wake cause; read them before
    # the lock (the native gate holds no work view open) and once for both
    # `wake_due` calls. Unreadable evidence is no wake (the next tick decides).
    try:
        startable = host_release.startable_unassigned_lots(
            db, open_lots, now=time.time())
    except Exception:  # noqa: BLE001 - a wake is never worth a failed tick
        startable = ()
    # Operator reconciliation may itself need the native gate. Run probes
    # outside our transaction, then revalidate generation, provider and fresh
    # reading under the gate before acknowledging. No probe opens claims.
    prepared = Queue(db).pending(host)
    health = None
    reconciliation_ok = probed = False
    # #6017: the probe runs only once the closed return admits its identity.
    if (prepared and prepared[0]['state'] == 'busy' and current(control, prepared[0])
            and control['mode'] == 'returning'
            # #8422: a CI target has neither a probe nor health commands; it
            # never enters this agent-only pre-probe.
            and target.get('probe_agent') is not None
            and target.get('health_argv') is not None
            and Queue(db).return_probe(host) == target.get('probe_agent')
            and provider.state(target) == 'running'
            and host_release._fresh_reading(cfg, db, host, now=Queue(db).now(),
                                            after=control['requested_ts'])):
        probed = True
        health = probe(target['health_argv'], policy['io_timeout_s'], pending=True)
        if health is True:
            reconciliation_ok = probe(target['reconcile_argv'], policy['io_timeout_s'])
    # A transaction-scoped adapter lock makes duplicate worker invocations
    # harmless; the native gate serializes effects with claims and drains.
    with db.transaction() as tx:
        q = Queue(tx)
        if not q.worker_lock(host):
            return 'worker busy'
        control = q.lock(host)
        if not control or control['claims_open'] or control['mode'] not in ('draining', 'returning'):
            # The gate opened while we were waiting for the lock: settle the
            # request this return superseded instead of leaving it pending.
            settle_obsolete(tx, host)
            return 'inactive'
        now = q.now()
        if hold_freezes(control, store.hosts.holds(), host):
            return 'held'
        state = provider.state(target)
        tick_state.append(state)
        observed = q.observe(host, state, policy['observation_gap_s'],
                             policy['min_on_s'], ci_observation_repo(target))
        delay = wake_delay(observed, policy, target)
        # Assess the first worker tick of each drain, not the dwindling time
        # on every subsequent tick. The draining request is the durable marker.
        drain_status = q.status(host, control['generation'], control['release_epoch'], 'draining')
        if (control['mode'] == 'draining' and control.get('return_ts') is not None
                and drain_status is None):
            q.request(host, control['generation'], control['release_epoch'], 'draining')
            required = max(cfg.idle_after_s, policy['min_on_s'], 2 * delay) + delay
            deadline = control.get('return_ts')
            result = ('drain too short for halt: needs %d s' % math.ceil(required)
                      if deadline is not None and deadline - now < required
                      else 'drain timing checked')
            # This state has no cloud effect. The native hook acknowledges it
            # when it next observes the completed request.
            row = next(row for row in q.pending_all(host)
                       if row['state'] == 'draining' and current(control, row))
            q.finish(row, 'done', result)
        elif (control['mode'] == 'draining' and control.get('return_ts') is not None
              and drain_status == 'pending'):
            row = next((row for row in q.pending_all(host)
                        if row['state'] == 'draining' and current(control, row)), None)
            if row is not None and not row.get('result'):
                required = max(cfg.idle_after_s, policy['min_on_s'], 2 * delay) + delay
                deadline = control.get('return_ts')
                if deadline is not None and deadline - now < required:
                    q.finish(row, 'pending', 'drain too short for halt: needs %d s' % math.ceil(required))
        if (target.get('kind') == 'ci' and control['mode'] == 'draining'
                and control['release_state'] == 'draining'
                and control.get('hook_state') is None
                and not control['claims_open']):
            # #8422: the controller wrote the drain and died before queueing
            # the two requests; the next tick repairs it (idempotent).
            q.request(host, control['generation'], control['release_epoch'],
                      'draining')
            q.request(host, control['generation'], control['release_epoch'],
                      'idle-drained')
        listing = store.operations.listing()
        lots = store.operations.open_lots_activity(None)
        holds = {h['host']: h for h in store.hosts.holds()}
        # #8031: the same measured queue the scanner reads decides the wake of
        # a stopped CI VM; `unknown` is no wake (the halt refuses it later).
        ci = host_release.ci_wake_evidence(tx, host, now=now,
                                           released_ts=control.get('released_ts'))
        # #8537: a live freeze without a report on its head wakes the host the
        # canon gives its project, at the same rank as the CI queue.
        prevalidation = host_release.prevalidation_wake_evidence(
            cfg, tx, host, now=now)
        # #9718: the same per-lot due map as the drain guard, so a lot waiting
        # on someone else does not cancel the drain at the first tick.
        author_due = host_release.due_map(store, listing, host)
        from . import host_priority
        placement = host_priority.priority(
            None, db=tx, cfg=cfg, listing=listing, now=now)
        due = wake_due(host, control, listing, lots, controls, holds, now=now,
                       horizon=delay, target=target, ci=ci,
                       prevalidation=prevalidation, startable=startable,
                       due=author_due, frozen=frozen, held_lots=held_lots,
                       governance=placement["governance"],
                       burst=placement["burst"], loads=placement["loads"])
        if due or control.get('return_requested_ts') is not None or control['mode'] == 'returning':
            deadline = control.get('return_ts')
            deadline_only = (due and isinstance(deadline, (float, int))
                             and deadline <= now + delay
                             and not wake_due(host, dict(control, return_ts=None), listing,
                                              lots, controls, holds, now=now,
                                              horizon=delay, target=target, ci=ci,
                                              prevalidation=prevalidation,
                                              startable=startable,
                                              due=author_due, frozen=frozen,
                                              held_lots=held_lots,
                                              governance=placement["governance"],
                                              burst=placement["burst"],
                                              loads=placement["loads"]))
            if deadline_only:
                for row in q.pending_all(host):
                    if row['state'] == 'idle-drained' and current(control, row):
                        q.finish(row, 'obsolete',
                                 halt_superseded(row)
                                 or 'return deadline within wake horizon')
            if due:
                reason = 'work due on the drained host'
            elif control.get('return_requested_ts') is not None:
                reason = 'return already requested'
            else:
                reason = 'return in progress'
            adapter_now = bool(
                adapter_cause or elected_wake
                or adapter_wake_due(host, control, listing, lots, controls,
                                    holds, now=now, horizon=delay,
                                    frozen=frozen, held_lots=held_lots))
            q.return_intent(host, reason=reason, adapter_cause=adapter_now)
            q.request(host, control['generation'], control['release_epoch'], 'busy')
        pending = q.pending(host)
        if not pending:
            return 'no request'
        request = pending[0]
        if not current(control, request):
            q.finish(request, 'obsolete', 'generation changed')
            return 'obsolete'
        verb = request['state']
        if target.get('kind') == 'ci' and target.get('ci_transition'):
            slot = q.ci_transition_current()
            if slot['host'] == host and not (verb == 'busy' and state in ('stopped', 'stopped in place')):
                return 'CI slot active'
        if (control.get('hook_attempt_state') == verb
                and (verb != 'idle-drained' or request.get('result') not in PHASES)
                and now - (control.get('hook_attempt_ts') or 0) < host_release._attempt_bound(cfg)):
            return 'native hook in flight'
        if state == 'stopping':
            q.refresh_stop_intent(host)
        if state in ('stopping', 'starting'):
            # #6074: archiving a local volume takes long; progress is not
            # a stall (host_release_adapter_stalled ages these rows). #6079:
            # a return queues a busy request ahead of the archiving row, which
            # is refreshed too while the provider transits.
            for row in q.pending_all(host):
                if current(control, row) and row.get('result') in (ARCHIVE_INTENT, POWEROFF_SENT):
                    q.touch(row)
        if verb == 'draining':
            result = request.get('result') or 'claims closed; no cloud effect'
            q.complete(request, result)
            return 'draining'
        if verb == 'idle-drained':
            if (due or control.get('return_requested_ts') is not None
                    or control['mode'] != 'draining' or control['hook_state'] != 'draining'):
                q.finish(request, 'obsolete',
                         halt_superseded(request) or 'return supersedes stop')
                return 'return requested'
            if state == 'stopped':
                q.complete(request, 'compute stopped')
                return 'stopped'
            result = request.get('result')
            if (target.get('kind') == 'ci' and target.get('ci_transition') and state == 'running'
                    and result in (HALT_INTENT, HALT_SENT, HALT_LATE)):
                # #9931: these markers are only written while this host holds
                # the transition slot (checked above: it no longer does). The
                # cycle failed and its recovery resumed the runners and freed
                # the slot, so no halt is in flight: return to active instead
                # of keeping a drained, billed VM until a human steps in.
                q.finish(request, 'obsolete', 'CI transition recovered without halt')
                q.return_intent(host, reason='CI transition recovered without halt',
                                adapter_cause=True)
                return 'CI transition recovered; return requested'
            if result in (STOP_PREPARED, HALT_INTENT):
                # #9921: a staging sequence is a deliberate wait, not a halt
                # deadline overrun. Keep the intent fresh and defer the
                # effect; the guarded check below re-reads under the lock.
                paused = staging_refusal(tx, host=host)
                if paused:
                    q.touch(request)
                    return paused
            if result in HALTING:
                q.refresh_stop_intent(host)
            if result in (HALT_INTENT, HALT_SENT):
                since = q.result_since(request, result)
                if since is not None and now - since > policy['halt_deadline_s']:
                    # The full proof (provider state and, for agents, muted witness) is
                    # still missing: no poweroff, never lost; host_release
                    # names the host. A later complete proof stays valid.
                    q.finish(request, 'pending', HALT_LATE)
                    result = HALT_LATE
                    request = dict(request, result=HALT_LATE)
                    if state != 'stopped in place':
                        return 'halt deadline passed'
            if result in HALTING and not (result == HALT_INTENT and state == 'running'):
                return halted(q, request, target, policy, provider, state, probe)
            if result == POWEROFF_SENT and state != 'running':
                return 'provider transition'
            if state == 'stopped in place':
                # Not after our halt intent: anomaly alerted by host_release
                # (still billed), never archived automatically.
                return 'stopped in place without halt'
            if state != 'running':
                return 'provider transition'
            quiet_s = max(cfg.idle_after_s, policy['min_on_s'], 2 * delay)
            # #10643: a committed CI intent already proved the rest and the
            # power-on hysteresis. `on_since` restarts after any worker gap
            # (#10606: a version change, 92 s on ci-2), not only after a
            # reboot: the intent is revalidated on runner activity since it,
            # like the cycle's own check, never on that reset bound.
            prepared_ci = (result == STOP_PREPARED and target.get('kind') == 'ci'
                           and target.get('ci_transition'))
            from . import staging_watch
            if (result not in staging_watch.HALT_MAY_RUN
                    and isinstance(request.get('created_ts'), (int, float))
                    and now - request['created_ts'] > idle_drain_bound(cfg, policy, delay)):
                # #10661: either processed or obsolete with a named reason
                # within a bound; never left pending for hours under repeated
                # hysteresis/staging refusals. `STOP_PREPARED` has no cloud
                # effect yet (halt intent/sent, archive and poweroff sent are
                # in HALT_MAY_RUN and keep their own deadlines); a prepared
                # intent stuck by staging refusals expires here and returns.
                q.finish(request, 'obsolete',
                         halt_superseded(request) or 'idle drain bound exceeded')
                q.return_intent(host, reason='idle drain bound exceeded',
                                adapter_cause=True)
                q.request(host, control['generation'], control['release_epoch'], 'busy')
                return 'idle drain bound exceeded; return requested'
            try:
                if prepared_ci:
                    fp = ci_stop_evidence(cfg, tx, host, control, now=now)
                    since = q.result_since(request, STOP_PREPARED)
                    if since is None:
                        raise Refused('CI stop intent timestamp unavailable')
                    if fp.get('idle_since') is not None and fp['idle_since'] > since:
                        raise Refused('CI runner busy after stop intent')
                elif target.get('kind') == 'ci':
                    fp = ci_stop_evidence(cfg, tx, host, control, now=now,
                                          quiet_s=quiet_s,
                                          on_ts=observed['on_ts'])
                else:
                    fp = evidence(cfg, tx, host, control, now=now,
                                  quiet_s=quiet_s, on_ts=observed['on_ts'])
            except Refused as exc:
                if (result == STOP_PREPARED and target.get('kind') == 'ci'
                        and target.get('ci_transition')):
                    # #9989: no halt was authorized. A rest proof lost before
                    # the halt revokes the intent instead of keeping the VM
                    # drained; the next idle window opens a fresh drain.
                    q.finish(request, 'obsolete', 'CI rest lost before halt')
                    q.return_intent(host, reason='CI rest lost before halt',
                                    adapter_cause=True)
                    return 'CI rest lost; return requested'
                # #8126: each canon refusal keeps its own durable marker, so
                # the alert names the right cause; any other refusal still
                # escapes this tick.
                refusal = str(exc)
                if refusal not in host_release.ADAPTER_CANON:
                    # #10661: a staging refusal is a deliberate pause, not a
                    # silent rollback; keep its cause on the pending row (the
                    # durable phase markers are never overwritten).
                    if refusal.startswith('host no longer idle: staging '):
                        if request.get('result') not in PHASES:
                            q.finish(request, 'pending', refusal)
                        return refusal
                    raise
                if request.get('result') != refusal:
                    q.finish(request, 'pending', refusal)
                return refusal
            if request.get('result') in host_release.ADAPTER_CANON:
                q.finish(request, 'pending', 'canon available')
            if (isinstance(request.get('result'), str)
                    and request['result'].startswith('host no longer idle: staging ')):
                q.finish(request, 'pending', 'staging available')
            quiet = fp.get('idle_since')
            if (target.get('kind') != 'ci'
                    and isinstance(quiet, (int, float))
                    and not isinstance(quiet, bool)
                    and isinstance(request.get('created_ts'), (int, float))
                    and not isinstance(request.get('created_ts'), bool)):
                # #10661: the end of a staging sequence (not agent work) or a
                # status/probe resets the host's rest without new work; it
                # must not re-arm the hysteresis of a host already requested
                # idle-drained. A real busy supersedes the request first.
                quiet = min(quiet, request['created_ts'])
            rest = fp.get('idle_after_s')
            if target.get('kind') != 'ci' and isinstance(rest, (int, float)):
                # #8029: an exhausted roadmap shortens the host's rest; the
                # enrollment's own minimum and wake-delay margin still hold.
                quiet_s = max(min(cfg.idle_after_s, rest), policy['min_on_s'], 2 * delay)
            if not prepared_ci and (
                    quiet is None or now - quiet < quiet_s
                    or observed['on_ts'] is None or now - observed['on_ts'] < policy['min_on_s']):
                if result == STOP_PREPARED and target.get('kind') != 'ci':
                    # #10390: a rest reset after the intent (`idle_since`
                    # moved, quiet_s not yet elapsed) is a deliberate wait,
                    # like #9921: keep the intent fresh so host_release does
                    # not report it stalled; a stopped worker still ages it.
                    # Not for CI: its intent window (#10041) counts from here.
                    q.touch(request)
                return 'on hysteresis'
            if result not in (STOP_PREPARED, HALT_INTENT):
                refusal = staging_hold(tx, host=host)
                if refusal:
                    return refusal
                q.stop_intent(request)
                # #8459 B1 (cx2): the standby debt is committed with the stop
                # intent, a tick before `entrer`; a worker killed while the
                # probe runs can no longer roll it back. Conservative: if the
                # host never enters standby, the replay of `sortir` is a no-op.
                if target.get('replica'):
                    q.note_standby_enter(host)
                return 'stop prepared'
            if target.get('kind') == 'ci' and target.get('ci_transition'):
                since = q.result_since(request, STOP_PREPARED)
                if (result == STOP_PREPARED and since is not None
                        and now - since >= ci_intent_window_s(policy)):
                    # #10041: the cycle refuses an intent past its window; kept,
                    # it would hold the VM drained, billed and idle for good.
                    # Same exit as #9989: no halt was authorized, the next
                    # idle window opens a fresh drain.
                    q.finish(request, 'obsolete', 'CI stop intent expired before halt')
                    q.return_intent(host, reason='CI stop intent expired before halt',
                                    adapter_cause=True)
                    return 'CI stop intent expired; return requested'
                q.refresh_stop_intent(host)
                # The committed intent is consumed after this transaction by
                # the fenced controller; never run the legacy CI commands.
                return 'CI fenced halt ready'
            q.refresh_stop_intent(host)
            if not probe(target['quiesce_argv'], policy['io_timeout_s']):
                return 'quiesce pending'
            # #8420: fail closed. No halt intent, and no halt, while the hub
            # cannot enter standby mode (idempotent: a replay verifies it).
            # #8459 B1 (cx2): the debt was committed with the stop intent (or
            # by this branch for a request prepared before this version); a
            # failed or killed `entrer` cannot erase it.
            if target.get('replica'):
                if control.get('standby_entered_ts') is None:
                    q.note_standby_enter(host)
                    return 'standby enter prepared'
                if not probe(target['standby_enter_argv'], policy['standby_timeout_s']):
                    return 'standby enter refused'
            if result == STOP_PREPARED:
                refusal = staging_hold(tx, host=host)
                if refusal:
                    return refusal
                q.finish(request, 'pending', HALT_INTENT)
                return 'halt prepared'
            # The halt intent was committed by an earlier tick and the idle,
            # election and quiesce proofs hold again now. The command cannot
            # attest its own end: only the provider state proves the halt.
            refusal = staging_hold(tx, host=host)
            if refusal:
                return refusal
            probe(target['halt_argv'], policy['io_timeout_s'])
            q.finish(request, 'pending', HALT_SENT)
            return 'halt sent'
        if state == 'stopped in place':
            # #6074: a return between halt and archive. Standby keeps the
            # local volume (use-standby-mode.mdx): power on when the server
            # GET allows it; claims still wait for running, health, reconcile.
            if 'poweron' not in provider.allowed(target):
                if request.get('result') != POWERON_REFUSED:
                    q.finish(request, 'pending', POWERON_REFUSED)
                return 'poweron not allowed'
            # #9984 B (ameesh-cx2, #51971): the wake intent is committed by
            # this tick's transaction; the provider call runs after that
            # commit (`run_poweron_effects`). `poweron_at` stays durable until
            # `healthy`, so the staging proof never reads this host as off
            # once the wake is committed, even if the worker dies between the
            # provider call and the next commit.
            refusal = wake_hold(cfg, tx, q, request, host, target)
            if refusal:
                return refusal
            q.started(host)
            q.finish(request, 'pending', POWERON_INTENT)
            effects.append((host, dict(request)))
            return POWERON_INTENT
        if state == 'stopped':
            if observed['off_ts'] is None or now - observed['off_ts'] < policy['min_off_s']:
                return 'off hysteresis'
            refusal = wake_hold(cfg, tx, q, request, host, target)
            if refusal:
                return refusal
            # Same split as `stopped in place`: durable intent first, effect
            # after the commit (#9984 B, #51971).
            q.started(host)
            q.finish(request, 'pending', POWERON_INTENT)
            effects.append((host, dict(request)))
            return POWERON_INTENT
        if state != 'running':
            return 'provider transition'
        after = max(observed['on_ts'] or now, observed['poweron_ts'] or 0, control['requested_ts'])
        if target.get('kind') == 'ci':
            # #8422: runners online replace the host reading and the probe.
            # The measurement must postdate the power-on, not the later tick
            # that observed the VM running.
            ci_after = (observed['poweron_ts'] or observed['on_ts']
                        or control['requested_ts'])
            return ci_ready(q, tx, host, control, request, after=ci_after,
                            now=now)
        if not host_release._fresh_reading(cfg, tx, host, now=now, after=after):
            return 'fresh reading pending'
        # #10661: like CI runners online (#10475), the agent wake ends when the
        # host answers running with a fresh reading; health, reconciliation
        # and staging waits that follow are not part of the wake delay.
        q.wake_measured(host)
        if control['mode'] != 'returning' or control['return_probe'] != target['probe_agent']:
            # Running and reporting: admit the probe identity alone, claims
            # stay closed; the health turn runs on the next tick (#6017).
            q.admit_probe(request, target['probe_agent'])
            return 'probe admitted'
        if (not prepared or prepared[0]['generation'] != request['generation']
                or prepared[0]['release_epoch'] != request['release_epoch'] or not probed):
            return 'health pending'
        if health == 'pending':
            # #6073: the probe turn is still running. Same closed return,
            # same probe, no refusal, until the enrolled deadline passes.
            admitted = q.result_since(request, 'probe admitted')
            if admitted is not None and now - admitted <= policy['health_deadline_s']:
                return 'health pending'
        if health is not True:
            # Back to draining, probe cleared, never lost: the next tick
            # admits it again while the return is still due.
            q.refuse_probe(request)
            return 'health deadline passed' if health == 'pending' else 'health failed'
        if not reconciliation_ok:
            return 'reconciliation pending'
        # Probes cannot substitute for a database reading or reopen claims.
        reading = host_release._fresh_reading(cfg, tx, host, now=q.now(),
                                              after=after)
        if not reading:
            return 'fresh reading pending'
        from . import release_cutoff, staging_wake
        topology = release_cutoff.staging_topology_of(cfg)
        # #10564 : un retour ne rouvre pas les prises pendant une séquence
        # staging qui tient le verrou partagé ; sinon il lirait l'attestation
        # PRÉCÉDENTE (current_target) et repartirait sur l'ancien runtime
        # avant que celle de la séquence ne le reporte. Le tick suivant relit
        # current_target après l'attestation (et demande le réveil).
        # #10573 : seule une VM burst déclarée par la topologie peut être
        # reportée par la séquence (staging_off_reason) ; un retour baseline
        # n'est pas retenu. Topologie vide ou hôte hors séquence = doute,
        # retenu comme avant.
        refusal = staging_hold(tx)
        if refusal and not (host in topology.hosts and host not in topology.burst):
            return 'staging in progress; wake wait'
        # #10501: a burst VM reported in the active staging attestation because
        # the idle drain stopped it during the sequence comes back on its old
        # runtime. It stays drained until the staging wake at the attested
        # commit has run and completed the shared attestation; no claim opens
        # on a lagging runtime.
        wake_target = staging_wake.current_target(
            tx, host, topology=topology)
        if wake_target is not None:
            wake = staging_wake.ensure_request(
                tx, cfg, host, wake_target,
                runtime_commit=(reading.get('ameesh_commit')
                                if isinstance(reading, dict) else None),
                now=q.now())
            wake_state = wake.get('state')
            if wake_state == 'failed':
                q.refuse_probe(request)
                return 'wake staging failed'
            if wake_state == 'pending':
                return 'wake staging pending'
            if wake_state == 'requested':
                return 'wake requested'
            if wake_state == 'busy':
                return 'release in progress; wake wait'
        q.healthy(host)
        q.complete(request, 'healthy and reconciled')
        return 'ready'


def halted(q, request, target, policy, provider, state, probe):
    """#6074: second phase, after the committed halt intent of this request.

    `request` is current (same generation/epoch as the control), so a
    `stopped in place` seen here comes after our own halt intent. Proof =
    that state AND a muted operator SSH witness (except fenced CI, which uses
    the provider state alone); then the archive intent is
    committed, and the provider poweroff runs on the next tick only if the
    server GET still allows it. Running is never powered off."""
    result = request['result']
    if state != 'stopped in place':
        return 'halt deadline passed' if result == HALT_LATE else 'halt pending'
    if result == ARCHIVE_INTENT:
        if 'poweroff' not in provider.allowed(target):
            q.finish(request, 'pending', ARCHIVE_REFUSED)
            return 'archive not allowed'
        provider.action(target, 'poweroff')
        # Provider acceptance is not completion. Next tick must see stopped.
        q.finish(request, 'pending', POWEROFF_SENT)
        return 'archiving'
    fenced_ci = target.get('kind') == 'ci' and target.get('ci_transition')
    if not fenced_ci and not probe(target['halted_argv'], policy['io_timeout_s']):
        return 'halt deadline passed' if result == HALT_LATE else 'halt witness pending'
    if 'poweroff' not in provider.allowed(target):
        if result != ARCHIVE_REFUSED:
            q.finish(request, 'pending', ARCHIVE_REFUSED)
        return 'archive not allowed'
    q.finish(request, 'pending', ARCHIVE_INTENT)
    return 'halt proven'


def failure_cause(error, role=None):
    """Keep exception values, filenames, URLs and credentials out of logs."""
    if isinstance(error, Refused):
        # Fixed literals, except #7799's bounded list of placed agent names
        # added by `release_blocker` (registry names, no secret).
        return str(error)
    if isinstance(error, ci_transition_cycle.Refused):
        # #10023: the cycle raises fixed literals only (guarded by test).
        return str(error)
    cause = type(error).__name__
    if isinstance(error, db_mod.DbError):
        state = error.sqlstate
        # SQLSTATE is a five-character server code, not an error message.
        # Validate it before including it in the bounded hook output.
        if isinstance(state, str) and re.fullmatch(r'[0-9A-Z]{5}', state):
            cause += ' (SQLSTATE ' + state + ')'
        if state == '42501':
            # Accept the whole primary message, not an arbitrary suffix.
            ident = r'(?:[A-Za-z_][A-Za-z_0-9$]*|"(?:[^"\\\r\n]|"")+")'
            pattern = (r'(?:psql: (?:[^\n]*: )?ERROR:  42501: )?'
                       r'permission denied for (table|sequence|function|schema|view) '
                       r'(' + ident + r')')
            match = re.fullmatch(pattern, str(error))
            detail = ('denied ' + match.group(1) + ' ' + match.group(2)
                      if match and len(match.group(2)) <= 128 else 'message non reconnu')
            cause += ' (' + detail + ')'
            if isinstance(role, str) and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9$]{0,62}', role):
                cause += ' (role ' + role + ')'
    if isinstance(error, KeyError) and len(error.args) == 1:
        key = error.args[0]
        # KeyError accepts arbitrary payloads; only known schema keys are safe.
        if isinstance(key, str) and key in {
                'CREDENTIALS_DIRECTORY', 'secret_key', 'io_timeout_s', 'targets',
                'zone', 'server_id', 'project_id', 'generation', 'release_epoch',
                'state', 'result', 'host', 'timezone', 'probe_agent'}:
            cause += ' (missing key: ' + key + ')'
    return cause


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    hook = sub.add_parser('request')
    hook.add_argument('state', choices=host_release.STATES)
    hook.add_argument('host')
    worker = sub.add_parser('worker')
    worker.add_argument('--enrollment', required=True)
    args = parser.parse_args(argv)
    db = None
    stage = 'config'
    cfg = None
    results = {}
    failure = None
    role = None
    try:
        cfg = config.load()
        stage = 'base'
        db = db_mod.connect(cfg)
        if args.command == 'request':
            stage = 'request'
            q = Queue(db)
            with db.transaction() as tx:
                role = tx.query('SELECT current_user AS role')[0]['role']
                q = Queue(tx)
                try:
                    row = q.lock(args.host, try_gate=True)
                except GateBusy:
                    print("VM adapter: verrou occupé; attente")
                    return host_release.ADAPTER_WAIT_CODE
                generation = int(os.environ.get('AMEESH_HOST_GENERATION', '0'))
                if not row or row['generation'] != generation:
                    return 1
                if q.status(args.host, generation, row['release_epoch'], args.state) == 'done':
                    print('VM adapter: done')
                    return 0
                if (row.get('hook_attempt_generation') != generation
                        or row.get('hook_attempt_epoch') != row['release_epoch']
                        or row.get('hook_attempt_state') != args.state):
                    return 1
                status = q.request(args.host, generation, row['release_epoch'], args.state)
            print('VM adapter: ' + status)
            # #5932: a queued request is a normal asynchronous wait, not an
            # acknowledgement (0) and not a failure (1). The scanner records
            # `hook_wait_*` and the operator worker owns the completion.
            if status == 'done':
                return 0
            if status == 'pending':
                return host_release.ADAPTER_WAIT_CODE
            return 1
        stage = 'enrollment'
        policy = enrollment(private_json(args.enrollment))
        stage = 'credentials'
        credentials = credential_json(Path(os.environ['CREDENTIALS_DIRECTORY']) / 'scaleway.json')
        stage = 'provider'
        provider = Scaleway(credentials['secret_key'], timeout=policy['io_timeout_s'])
        results = {}
        ci_inspection_ok = True
        ci_read = None
        if any(target.get('kind') == 'ci' for target in policy['targets'].values()):
            try:
                run_ci_inspection_tick(db, os.environ['CREDENTIALS_DIRECTORY'])
                from .ci_github_reader import GitHubReader
                ci_read = GitHubReader(github_credential_env(
                    Path(os.environ['CREDENTIALS_DIRECTORY']) / 'github-ci.env')['token'])
            except Exception:
                # Never print an exception that could contain credential data.
                # Other target kinds remain independent of CI inspection.
                ci_inspection_ok = False
        for host in policy['targets']:
            try:
                target = policy['targets'][host]
                if (target.get('kind') == 'ci' and not ci_inspection_ok
                        and not (target.get('ci_transition') and ci_return_pending(db, host))):
                    results[host] = 'CI inspection unavailable; transition deferred'
                    print(host + ': ' + results[host])
                    continue
                if target.get('kind') == 'ci' and target.get('ci_transition'):
                    reconcile_ci_return_if_running(db, policy, host, provider, ci_read)
                result = tick_target(cfg, db, policy, host, provider, ci_read=ci_read)
                results[host] = result
                print(host + ': ' + result)
            except Exception as error:
                results[host] = 'adapter unavailable at tick: ' + failure_cause(error)
                print(host + ': ' + results[host]
                      + '; claims remain closed')
        return 0
    except Exception as error:
        failure = stage + ': ' + failure_cause(error, role)
        print('VM adapter unavailable at ' + stage + ': ' + failure_cause(error, role)
              + '; no acknowledgement')
        return 1
    finally:
        if args.command == 'worker':
            if db is not None:
                publish_worker_tick(cfg, db, results, failure=failure)
            else:
                print('VM adapter tick publication unavailable: ' + (failure or stage))
        if db is not None:
            db.close()


if __name__ == '__main__':
    raise SystemExit(main())

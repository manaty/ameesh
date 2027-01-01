# SPDX-License-Identifier: AGPL-3.0-only
"""L232e: withdrawal writes serialize with claims and enable publication."""
import hashlib
import json

from .. import interface
from .hosts import Hosts


# #5887: an origin agent `r` of lifecycle row `c` left the host by a journaled
# manual move (`agent.moved`, #3299) from this host since the generation began.
_MANUAL_MOVE = (
    "EXISTS (SELECT 1 FROM ameesh_events e WHERE e.type='agent.moved' "
    "AND e.object='agent:'||r.name AND e.data->>'from'=c.host "
    "AND e.created_at>=c.requested_at)")

# #5869: an origin agent `r` of lifecycle row `c` left the host by the drain
# itself: a verified `host_drain` handoff from this host since the generation
# began. Like a manual move, the handoff proved the source runner stopped.
_DRAIN_MOVE = (
    "EXISTS (SELECT 1 FROM host_handoffs h WHERE h.agent=r.name "
    "AND h.source=c.host AND h.state='verified' "
    "AND h.plan->>'reason'='host_drain' AND h.created_at>=c.requested_at)")

_ROW = ("host, mode, generation, actor, "
        "extract(epoch from requested_at)::float8 AS requested_ts, "
        "extract(epoch from return_at)::float8 AS return_ts, "
        "release_state, hook_state, claims_open, release_epoch, "
        "release_generation, automatic, "
        "extract(epoch from released_at)::float8 AS released_ts, "
        "extract(epoch from return_requested_at)::float8 AS return_requested_ts, "
        "return_requested_by, return_requested_automatic, "
        "release_error, release_error_state, "
        "extract(epoch from release_error_at)::float8 AS release_error_ts, "
        "extract(epoch from release_error_since)::float8 AS release_error_since_ts, "
        "extract(epoch from hook_attempt_at)::float8 AS hook_attempt_ts, "
        "hook_attempt_state, hook_attempt_generation, hook_attempt_epoch, "
        "extract(epoch from hook_wait_at)::float8 AS hook_wait_ts, "
        "hook_wait_state, hook_wait_generation, hook_wait_epoch, "
        # #8459: the hub's standby debt (see 0615): entered but not exited,
        # and the first failed `sortir` of the episode.
        "extract(epoch from standby_entered_at)::float8 AS standby_entered_ts, "
        "extract(epoch from standby_exit_failed_at)::float8 AS standby_exit_failed_ts, "
        "extract(epoch from updated_at)::float8 AS updated_ts")

def _claims_reopened(tx, host, generation, release_epoch, via):
    """#11700: the exact moment a closed gate reopens its claims, in the same
    transaction. `updated_at` moves on later lifecycle writes and cannot date
    the reopening; the host-return wake reads this event instead. The
    default `created_at` is `now()`, the start of the transaction: a return
    that waited for the host lock would predate a hold posed meanwhile, or
    the drain itself. `clock_timestamp()` dates the reopening that just
    happened (review B of #11700)."""
    tx.execute(
        "INSERT INTO ameesh_events(type,object,project,data,created_at) "
        "VALUES ('host.claims_reopened',%s,NULL,%s::jsonb,clock_timestamp())",
        ("host:" + host, json.dumps({
            "generation": generation, "release_epoch": release_epoch,
            "via": via}, sort_keys=True)))


# #7913: a `busy` finishing on row `c` resyncs a `draining` acknowledged by an
# earlier generation: the withdrawal goes on, no return was requested.
_RESYNC = (
    "(c.mode='draining' AND c.release_state='draining' "
    "AND c.hook_state='draining' AND c.return_requested_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM host_lifecycle_transitions t "
    "WHERE t.host=c.host AND t.generation=c.generation AND t.state='draining'))")

#: #4148: states an adapter can acknowledge, in the strict order of the spec.
RELEASE_STATES = ("busy", "draining", "idle-drained")


def _check_state(state):
    if state not in RELEASE_STATES:
        raise ValueError("release state: %s expected" % " | ".join(RELEASE_STATES))
    return state


def _positive_seconds(value, name, *, minimum=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not value >= minimum:
        raise ValueError("%s: a number of seconds >= %g expected" % (name, minimum))
    return float(value)


def _release_elected(tx, host):
    """#3029 : un drain planifié rend le bail d'un rôle élu tout de suite.

    Le drain verrouille toutes les lignes d'agents de l'hôte (rôles élus
    compris), donc cette écriture sérialise avec un `renew` ou une
    réclamation concurrente. L'epoch avance : l'ancien détenteur est fencé
    (`renew`, `begin_turn`, `end_turn` refusés) et le bail libre est
    réclamable par un autre candidat sans attendre le TTL. La ligne garde son
    hôte jusqu'à cette réclamation ; l'hôte drainé, lui, ne peut plus
    réclamer. Mêmes colonnes que `release` : rien d'autre n'est effacé.
    """
    return tx.query(
        "UPDATE agent_registry SET lease_owner = NULL, lease_expires_at = NULL, "
        "lease_epoch = lease_epoch + 1, "
        "status = CASE WHEN status = 'running' THEN 'idle' ELSE status END, "
        "updated_at = now() "
        "WHERE host = %s AND mode = 'execute' AND releve IN ('election', 'preference') "
        "AND lease_owner IS NOT NULL "
        "RETURNING name", (host,))


def _convert_automatic_drain(tx, old, *, actor, duration,
                             force_short_reason=None):
    """#10174 : une vidange manuelle reprend une vidange automatique en cours.

    Le retrait automatique d'un hôte burst appartient à ameesh : il revient
    dès qu'un courrier ordinaire demande l'hôte (#8029), et son échéance est
    nulle. L'opérateur qui pose `drain --for` pendant ce retrait en prend la
    responsabilité : `automatic` tombe, `return_at` devient SON échéance et
    `actor` dit qui l'a décidé. La génération, les obligations de retour et
    l'état acquitté (`hook_state`/`release_state`) ne bougent pas : l'hôte
    déjà libéré reste libéré, aucun appel d'adaptateur n'est décidé ici.

    Sur un hôte déjà libéré, `release_epoch` avance pour invalider un `busy`
    qu'un scanner aurait décidé sur la ligne automatique (la file de
    l'adaptateur rend alors sa requête obsolète) : c'est la nouvelle décision
    qui fait foi. Un hôte encore allumé garde son époque, pour qu'un
    `idle-drained` déjà en vol puisse s'acquitter normalement et l'éteindre.
    L'événement `host.drain_converted` garde l'ancien acteur et l'ancienne
    échéance.

    #10174 (B de l'auditeur) : le scanner a pu persister une intention de
    retour automatique (courrier, file CI, prévalidation) avant la conversion,
    avec le drapeau du bail CI. La conversion l'efface ici, dans la même
    transaction et sous le verrou de l'hôte : le passage suivant recalcule la
    cause sous les règles de la fenêtre manuelle. Une intention posée par un
    opérateur (`undrain`, `return_requested_automatic=false`) n'est pas
    recalculable : elle reste. Le drapeau du bail peut aussi porter une cause
    CI indépendante, y compris écrite par un écrivain N-1 qui ne nomme pas
    `return_requested_ci` : le trigger de 0655 la range dans cette colonne, et
    seule la cause de l'hôte (`return_requested_host_at`) est effacée ici.
    """
    dropped = bool(old.get("return_requested_automatic"))
    rows = tx.query(
        "UPDATE host_lifecycle SET actor=%s,automatic=false,"
        "return_at=CASE WHEN %s::int IS NULL THEN NULL "
        "ELSE clock_timestamp()+make_interval(secs=>%s) END,"
        # #10174: an automatic return intent is a scanner decision the next
        # pass can take again; it must not survive the operator's window.
        "return_requested_at=CASE WHEN return_requested_automatic THEN NULL "
        "ELSE return_requested_at END,"
        "return_requested_by=CASE WHEN return_requested_automatic THEN NULL "
        "ELSE return_requested_by END,"
        "return_requested_automatic=CASE WHEN return_requested_automatic "
        "THEN false ELSE return_requested_automatic END,"
        "release_epoch=CASE WHEN release_state='idle-drained' "
        "THEN release_epoch+1 ELSE release_epoch END,"
        # #11243: the epoch bump starts a new wave; a hook failure of the old
        # epoch is cleared so the next failure begins a fresh episode.
        "release_error=CASE WHEN release_state='idle-drained' "
        "THEN NULL ELSE release_error END,"
        "release_error_state=CASE WHEN release_state='idle-drained' "
        "THEN NULL ELSE release_error_state END,"
        "release_error_at=CASE WHEN release_state='idle-drained' "
        "THEN NULL ELSE release_error_at END,"
        "release_error_since=CASE WHEN release_state='idle-drained' "
        "THEN NULL ELSE release_error_since END,"
        "updated_at=clock_timestamp() "
        "WHERE host=%s AND mode='draining' AND automatic "
        "RETURNING " + _ROW,
        (actor, duration, duration, old["host"]))
    if not rows:
        # Another writer converted it first: the manual drain is idempotent.
        return old
    row = rows[0]
    if dropped:
        # The CI lease carried the same automatic return: left set, the VM
        # adapter would resume the host during the operator's window. But the
        # flag also carries an independent CI reservation (0655): preserve
        # that cause, only the host intent's mirror is dropped. A writer from
        # the previous version names no cause; the schema trigger keeps its
        # demand in return_requested_ci, so the AND below cannot lose it.
        tx.execute(
            "UPDATE ci_vm_transition_lease SET return_requested_host_at=NULL,"
            "return_requested=return_requested_ci,"
            "updated_at=clock_timestamp() "
            "WHERE singleton AND host=%s AND return_requested", (old["host"],))
        tx.execute(
            "INSERT INTO ameesh_events(type,object,project,data) "
            "VALUES ('host.return_request_dropped',%s,NULL,%s::jsonb)",
            ("host:" + old["host"], json.dumps({
                "actor": actor,
                "previous_by": old.get("return_requested_by"),
                "generation": row["generation"],
                "release_epoch": row["release_epoch"],
                "reason": "automatic return intent dropped by manual conversion",
            }, sort_keys=True)))
    tx.execute(
        "INSERT INTO ameesh_events(type,object,project,data) "
        "VALUES ('host.drain_converted',%s,NULL,%s::jsonb)",
        ("host:" + old["host"], json.dumps({
            "actor": actor,
            "previous_actor": old.get("actor"),
            "generation": row["generation"],
            "duration_s": duration,
            "previous_return_ts": old.get("return_ts"),
            "return_ts": row.get("return_ts"),
            "hook_state": row.get("hook_state"),
            "release_state": row.get("release_state"),
        }, sort_keys=True)))
    if force_short_reason is not None:
        # The operator overrode the short-drain bound on the converted window:
        # keep the same trace as a fresh forced drain.
        tx.execute(
            "INSERT INTO ameesh_events(type,object,project,data) "
            "VALUES ('host.drain_short_forced',%s,NULL,%s::jsonb)",
            ("host:" + old["host"], json.dumps({
                "actor": actor,
                "reason": force_short_reason,
                "generation": row["generation"],
                "duration_s": duration,
            }, sort_keys=True)))
    return row


#: #10765 : résultat du `busy` soldé par le retrait d'un retour automatique
#: sans cause ; seul ce marqueur est réarmé quand du travail revient.
WITHDRAWN_RETURN_RESULT = "automatic return withdrawn: no cause remains"

_LIVE_LEASE = ("host=%s AND released_at IS NULL "
               "AND expires_at > clock_timestamp()")


class _GuestLockBusy(Exception):
    """#8553 N: the exclusive guest lock was not obtained in time.

    Only a drain raises it: a shared admission keeps the historical DbError
    (the client reads it as unproven and falls back locally). It names the
    mixed-rollout case — an older client holds the shared lock for its whole
    job — so the drain can be deferred with a readable cause instead of
    surfacing a raw `lock_timeout` SQL error."""


def _guest_lock(tx, host, *, shared):
    """#8553: the `host-guest:<host>` advisory lock, for this transaction.

    Admissions take it shared, a drain exclusive; both hold it for one short
    transaction only, so the wait is bounded by `GUEST_LOCK_TIMEOUT` and a
    lock timeout surfaces as an error (never a pass). A drain that cannot
    take it because an older client holds it for its whole job (mixed
    rollout) raises [`_GuestLockBusy`] instead (#8553 N)."""
    from ...host_lifecycle import GUEST_LOCK_TIMEOUT, guest_lock_key

    previous = tx.query("SELECT current_setting('lock_timeout') AS value")[0]["value"]
    tx.query("SELECT set_config('lock_timeout', %s, true)", (GUEST_LOCK_TIMEOUT,))
    try:
        tx.query("SELECT 1 AS ok FROM (SELECT %s(hashtextextended(%%s,0))) AS l"
                 % ("pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"),
                 (guest_lock_key(host),))
    except Exception as exc:
        if not shared and getattr(exc, "sqlstate", None) == "55P03":
            raise _GuestLockBusy(host) from exc
        raise
    tx.query("SELECT set_config('lock_timeout', %s, true)", (previous,))


def _guest_gate(tx, host, *, actor, force, lending=False, evidence_age_s=None):
    """#8553: may this drain withdraw `host` now? None when it may, else the
    reason it is deferred (the drain is then retried; the pending marker
    already closes new admissions).

    A drain never runs under a guest job: while a lease is live, the drain
    records (or refreshes) its pending marker in this transaction and is
    deferred; every new admission reads the marker and refuses the host, so
    overlapping guest jobs cannot starve the drain. A forced drain
    (`force_reason`) does not wait: it revokes the live leases, and each
    client cancels its job on the VM at its next renewal. A host already
    draining or lost stays idempotent (no admission since).

    An expired lease no longer holds the host because the lender stops the
    job itself before the expiry (#8553 B of cx2): the guest shell enforces a
    shorter watchdog renewed on the run's session (the client's
    `GUEST_WATCHDOG_S`), so a suspended client — which cannot renew nor
    cancel — leaves no running job. An old shell refuses the run instead of
    starting an unsupervised one.

    During the N-1 deployment (B of cx2 on f9829ad5), an old client and an
    old shell still launch jobs with no admission and no lease: the database
    sees nothing. The lender's own reading is therefore required as well —
    the *same* fresh reading must count no live guest shell or job
    (`guest_jobs`) and prove that the installed shell enforces the lease: its
    exact digest (`guest_shell`) or, since #9585, a protocol at least
    [`LEASE_PROTOCOL`] (`guest_shell_protocol`), so a neighbouring release's
    shell does not block every drain during a staggered deployment. An old
    shell's job keeps the count non-zero; a shell from before the lease keeps
    no such protocol; a reading too old or too old a runner proves neither and
    defers. `lending=True` (the host is declared as receiving guest jobs)
    requires the proof even when the reading predates the measure; otherwise
    it is required only when the latest reading carries `guest_jobs` (a
    runner new enough to report it).

    A deferral stores its reason in the pending marker and journals
    `host.drain_deferred` when that reason changes (#9585), so a repeated
    retry with the same cause does not flood the event log."""
    from ...host_lifecycle import GUEST_DRAIN_PENDING_S

    old = tx.query("SELECT mode FROM host_lifecycle WHERE host=%s", (host,))
    if old and old[0]["mode"] in ("draining", "lost"):
        return None
    _guest_lock(tx, host, shared=False)
    if force:
        tx.execute("UPDATE guest_admissions SET expires_at=greatest("
                   "clock_timestamp(), admitted_at + interval '1 microsecond') "
                   "WHERE " + _LIVE_LEASE, (host,))
        tx.execute("DELETE FROM guest_drain_requests WHERE host=%s", (host,))
        return None
    live = int(tx.query("SELECT count(*) AS n FROM guest_admissions WHERE "
                        + _LIVE_LEASE, (host,))[0]["n"])
    reason = ""
    if live:
        reason = ("%d guest job(s) hold %s; no new guest job is admitted"
                  " until the drain proceeds (--force revokes them)"
                  % (live, host))
    else:
        reason = _guest_evidence(tx, host, lending=lending,
                                age_s=evidence_age_s)
    if reason:
        # #9585: the marker carries the cause for `ameesh host status`; the
        # event is written only when the cause appears or changes, so a retry
        # every minute does not flood the journal.
        previous = tx.query(
            "SELECT reason, expires_at > clock_timestamp() AS live"
            " FROM guest_drain_requests WHERE host=%s", (host,))
        stored = reason[:500]
        tx.execute("INSERT INTO guest_drain_requests(host, actor, expires_at,"
                   " reason) VALUES (%s, %s,"
                   " clock_timestamp()+make_interval(secs=>%s), %s) "
                   "ON CONFLICT (host) DO UPDATE SET actor=excluded.actor, "
                   "expires_at=excluded.expires_at, reason=excluded.reason",
                   (host, actor, float(GUEST_DRAIN_PENDING_S), stored))
        if not previous or not previous[0].get("live") \
                or (previous[0].get("reason") or "") != stored:
            tx.execute(
                "INSERT INTO ameesh_events(type,object,project,data) "
                "VALUES ('host.drain_deferred',%s,NULL,%s::jsonb)",
                ('host:' + host, json.dumps({'actor': actor,
                                             'reason': stored})))
        return reason
    tx.execute("DELETE FROM guest_drain_requests WHERE host=%s", (host,))
    return None


def _release_guest_shell_digest():
    """#8553 (B de cx2): the guest shell this code ships, by content.

    `deploy/guest/install.sh` and `deploy/mise-a-jour/guest-runtime.py` copy
    `platform/offload_shell.py` byte for byte: a lender whose reading carries
    this digest runs the shell of this release. None when the file cannot be
    read; #9585 then only the lender's published protocol can prove that its
    shell enforces the lease."""
    from ...platform import offload_shell

    try:
        with open(offload_shell.__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except (OSError, TypeError):
        return None


def _guest_evidence(tx, host, *, lending, age_s):
    """#8553 (B de cx2), #9585: why the lender does not prove its guest state.

    `guest_jobs`, `guest_shell` and `guest_shell_protocol` come from the same
    reading, written by the host's own runner (not by the offload client).
    Only a fresh reading of a runner new enough to report them can prove that
    no old shell or job is alive; anything else defers. The runner reads the
    shell (digest and protocol together) *before* counting the jobs, so a
    mixed reading across an install can only pair the old shell with a later
    zero (a deferral), never a new shell with a zero that missed an old shell
    started in between (B de cx2 sur 9dec45c6).

    #9585: the exact digest is not required. A shell from a neighbouring
    release that speaks at least [`LEASE_PROTOCOL`] still stops an
    unsupervised job, so a layered deployment no longer blocks the return of
    a lender with no guest job; a shell from before the lease (protocol
    absent or lower) still defers."""
    from ...host_lifecycle import staleness_s
    from ...platform.offload_shell import LEASE_PROTOCOL

    limit = float(age_s) if age_s is not None else staleness_s(0)
    rows = tx.query(
        "SELECT extract(epoch from clock_timestamp() - sampled_at)::float8 "
        "AS age_s, guest_jobs, guest_shell, guest_shell_protocol"
        " FROM host_resources "
        "WHERE host=%s ORDER BY sampled_at DESC, id DESC LIMIT 1", (host,))
    if not rows:
        if not lending:
            return ""
        return ("no host reading on %s: the lender cannot prove its guest"
                " shell and jobs (wait for a reading, or --force)" % host)
    row = rows[0]
    jobs = row.get("guest_jobs")
    age = row.get("age_s")
    stale = not isinstance(age, (int, float)) or age < -5 or age > limit
    if jobs is None and not lending:
        # A reading from a runner that cannot count guest jobs proves nothing
        # when this host is not declared as lending: leave the historical
        # path alone rather than refuse every drain during the rollout.
        return ""
    if jobs is None:
        if stale:
            return ("the last reading of %s is too old to prove its guest shell"
                    " and jobs (limit %.0f s, or --force)" % (host, limit))
        return ("the last reading of %s does not count guest jobs (runner too"
                " old): update it, or --force" % host)
    if stale:
        return ("the host reading of %s is too old to prove its guest shell and"
                " jobs (limit %.0f s, or --force)" % (host, limit))
    if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 0:
        return ("the last reading of %s has an unreadable guest job count:"
                " update the host's runner, or --force" % host)
    if jobs:
        return ("the lender counts %d live guest job(s) on %s: an old client or"
                " shell may still run there (wait for it to end, or --force)"
                % (jobs, host))
    shell = row.get("guest_shell")
    if shell is None:
        return ("the last reading of %s does not say which guest shell is"
                " installed (runner too old): update it, or --force" % host)
    if shell == "":
        return ""                      # no guest shell installed: no guest job
    expected = _release_guest_shell_digest()
    if shell == expected:
        return ""                      # exactly this release's shell
    protocol = row.get("guest_shell_protocol")
    if protocol is not None and not isinstance(protocol, bool) \
            and isinstance(protocol, int):
        if protocol >= LEASE_PROTOCOL:
            # #9585: a neighbouring release's shell that enforces the lease;
            # a staggered deployment must not hold the drain until every
            # lender has been reinstalled with this release's byte.
            return ""
        return ("the guest shell installed on %s speaks protocol %d, older"
                " than the lease protocol %d: run deploy/guest/install.sh"
                " there, or --force" % (host, protocol, LEASE_PROTOCOL))
    if protocol is not None:
        return ("the last reading of %s has an unreadable guest shell"
                " protocol: update the host's runner, or --force" % host)
    if expected is None:
        return ("cannot read this release's guest shell: the lender's update"
                " cannot be proven (--force to withdraw anyway)")
    return ("the guest shell installed on %s is not this release's and its"
            " protocol is unknown (reading from a runner too old): update"
            " the host's runner, or --force" % host)



class HostLifecycle(interface.HostLifecycle):
    def detect_losses(self, *, actor, older_than, critical=(), released_grace=900.0):
        if isinstance(older_than, bool) or not isinstance(older_than, int) or older_than < 60:
            raise ValueError("loss threshold must be at least 60 seconds")
        if isinstance(released_grace, bool) or not isinstance(released_grace, (int, float)) \
                or not released_grace >= 60:
            raise ValueError("released grace must be at least 60 seconds")
        # Only hosts with an observed heartbeat qualify. Missing inventory
        # and a fresh runner lease are not evidence of a lost machine.
        # #3631 : the candidate hosts are the registry's (the pass skips a
        # host without an executor agent anyway) and the last reading is one
        # index lookup per host — the old GROUP BY over host_resources read
        # the whole history on every pass of every executor.
        candidates = self.db.query(
            "SELECT h.host FROM (SELECT DISTINCT host FROM agent_registry"
            "                    WHERE mode = 'execute' AND host IS NOT NULL) h"
            " WHERE (SELECT max(sampled_at) FROM host_resources r"
            "         WHERE r.host = h.host)"
            "       < clock_timestamp()-make_interval(secs=>%s)"
            # #4148: a host released by the lifecycle (VM off, pod evicted)
            # stops publishing on purpose. It is idle-drained, not lost; a
            # hook still in flight for that state says the same. #5932: an
            # asynchronous idle-drained wait (queued VM stop) is the same
            # intentional unavailability while the worker archives the VM,
            # but only for the wave that queued it: an N-1 writer moves the
            # generation/epoch without knowing hook_wait_*, so a wait whose
            # fence no longer matches must not mask a real loss (#5690).
            "   AND NOT EXISTS (SELECT 1 FROM host_lifecycle c"
            "                    WHERE c.host = h.host"
            "                      AND (c.release_state = 'idle-drained'"
            "                           OR c.hook_attempt_state = 'idle-drained'"
            "                           OR (c.hook_wait_state = 'idle-drained'"
            "                               AND c.hook_wait_generation = c.generation"
            "                               AND c.hook_wait_epoch = c.release_epoch)))"
            # #4148 B1: a released host woken by `busy` is booting; stale
            # readings are expected until the first post-ack reading.
            "   AND NOT EXISTS (SELECT 1 FROM host_lifecycle c"
            "                    WHERE c.host = h.host"
            "                      AND c.released_at IS NOT NULL"
            "                      AND c.hook_state = 'busy'"
            "                      AND NOT c.claims_open"
            "                      AND c.updated_at > clock_timestamp()"
            "                          - make_interval(secs => %s))"
            # A scheduled return whose `busy` hook is still pending also has
            # closed claims and stale readings: it is booting, not lost.
            "   AND NOT EXISTS (SELECT 1 FROM host_lifecycle c"
            "                    WHERE c.host = h.host AND c.mode = 'returning'"
            "                      AND NOT c.claims_open"
            "                      AND c.updated_at > clock_timestamp()"
            "                          - make_interval(secs => %s))"
            " ORDER BY h.host", (older_than, released_grace, released_grace))
        changed = []
        for candidate in candidates:
            host = candidate["host"]
            with self.db.transaction() as tx:
                Hosts._lock_gate(tx, host)
                # L165 (EP1) : un rôle élu n'est pas déplacé par L232e ; son
                # bail expiré est repris par un autre candidat, sans preuve de
                # source. Il n'entre donc pas dans le journal de l'hôte perdu.
                agents = tx.query("SELECT name FROM agent_registry WHERE host=%s "
                                  "AND mode='execute' AND releve NOT IN ('election', 'preference') "
                                  "ORDER BY name FOR UPDATE", (host,))
                old = HostLifecycle(tx).get(host)
                if not agents or (old and old["mode"] == "lost"):
                    continue
                # #5932 B (cx2): the candidate selection ran before this gate.
                # In between, a scanner may have committed `begin_transition`
                # then `wait_transition` (idle-drained), which clears the
                # attempt and leaves only the wait: re-check that wait under
                # the lock with the same wave fence as the preselection, or a
                # legitimate stop would be declared lost and its wait erased.
                waited = old and old.get("hook_wait_state") == "idle-drained" \
                    and old.get("hook_wait_generation") == old.get("generation") \
                    and old.get("hook_wait_epoch") == old.get("release_epoch")
                if waited or (old and (old.get("release_state") == "idle-drained"
                                       or old.get("hook_attempt_state") == "idle-drained")):
                    # #4148: off by decision, between two readings.
                    continue
                if old and ((old.get("released_ts") is not None
                             and old.get("hook_state") == "busy")
                            or old.get("mode") == "returning") \
                        and not old.get("claims_open"):
                    # #4148 B1: the boot is bounded by the grace; after it a
                    # host that still publishes nothing is lost.
                    now = tx.query(
                        "SELECT extract(epoch from clock_timestamp())::float8 "
                        "AS now_ts")[0]["now_ts"]
                    ack = old.get("updated_ts")
                    if ack is None or now - float(ack) <= float(released_grace):
                        continue
                # Re-read after the gate/agent locks: a heartbeat or renewal
                # may have committed while this detector was waiting.
                stale = tx.query(
                    "SELECT host FROM (VALUES (%s::text)) v(host)"
                    " WHERE (SELECT max(sampled_at) FROM host_resources r"
                    "         WHERE r.host = v.host)"
                    "       < clock_timestamp()-make_interval(secs=>%s)"
                    "   AND NOT EXISTS (SELECT 1 FROM agent_registry r WHERE r.host=%s "
                    "   AND r.mode='execute' AND r.lease_expires_at>clock_timestamp())",
                    (host, older_than, host))
                if not stale:
                    continue
                if old and old["mode"] == "draining":
                    # #5869: the loss is a finding, not an end of the drain;
                    # `return_at` is kept so a reconciliation restores the
                    # same withdrawal window (same generation).
                    row = tx.query("UPDATE host_lifecycle SET mode='lost',actor=%s,"
                                   "release_epoch=release_epoch+1,"
                                   # #11243: a new generation/epoch ends the
                                   # previous hook failure episode.
                                   "release_error=NULL,release_error_state=NULL,"
                                   "release_error_at=NULL,release_error_since=NULL,"
                                   # #5932: a loss ends any adapter wait.
                                   "hook_wait_at=NULL,hook_wait_state=NULL,"
                                   "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                                   "updated_at=clock_timestamp() WHERE host=%s RETURNING " + _ROW,
                                   (actor, host))[0]
                else:
                    row = tx.query(
                        "INSERT INTO host_lifecycle(host,mode,actor) VALUES (%s,'lost',%s) "
                        "ON CONFLICT(host) DO UPDATE SET mode='lost',actor=excluded.actor, "
                        "generation=host_lifecycle.generation+1,requested_at=clock_timestamp(), "
                        "return_at=NULL,release_epoch=host_lifecycle.release_epoch+1,"
                        # #11243: a new generation/epoch ends the previous hook
                        # failure episode.
                        "release_error=NULL,release_error_state=NULL,"
                        "release_error_at=NULL,release_error_since=NULL,"
                        "hook_wait_at=NULL,hook_wait_state=NULL,"
                        "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                        "updated_at=clock_timestamp() RETURNING " + _ROW,
                        (host, actor))[0]
                for agent in agents:
                    tx.execute("INSERT INTO host_lifecycle_agents(host,generation,agent,critical) "
                               "VALUES (%s,%s,%s,%s) ON CONFLICT(host,generation,agent) "
                               "DO UPDATE SET critical=host_lifecycle_agents.critical OR excluded.critical",
                               (host, row["generation"], agent["name"], agent["name"] in critical))
                changed.append(row)
        return changed

    def get(self, host):
        rows = self.db.query("SELECT " + _ROW + " FROM host_lifecycle WHERE host=%s", (host,))
        return rows[0] if rows else None

    def listing(self):
        return self.db.query("SELECT " + _ROW + " FROM host_lifecycle ORDER BY host", ())

    def claims_open(self, host, agent):
        rows = self.db.query(
            "SELECT ameesh_agent_claims_open(%s, %s) AS claims_open",
            (host, agent))
        return bool(rows and rows[0]["claims_open"])

    def guest_admit(self, host, token, *, ttl_s):
        from ...host_lifecycle import guest_refusal

        ttl_s = _positive_seconds(ttl_s, "ttl_s", minimum=1.0)
        with self.db.transaction() as tx:
            _guest_lock(tx, host, shared=True)
            if tx.query("SELECT 1 AS pending FROM guest_drain_requests "
                        "WHERE host=%s AND expires_at > clock_timestamp()", (host,)):
                return "drain pending"
            refusal = guest_refusal(HostLifecycle(tx).get(host))
            if refusal:
                return refusal
            tx.execute("INSERT INTO guest_admissions(host, token, expires_at) "
                       "VALUES (%s, %s, clock_timestamp()+make_interval(secs=>%s))",
                       (host, token, ttl_s))
        return ""

    def guest_renew(self, host, token, *, ttl_s):
        from ...host_lifecycle import guest_refusal

        ttl_s = _positive_seconds(ttl_s, "ttl_s", minimum=1.0)
        with self.db.transaction() as tx:
            rows = tx.query(
                "UPDATE guest_admissions SET renewed_at=clock_timestamp(), "
                "expires_at=clock_timestamp()+make_interval(secs=>%s) "
                "WHERE token=%s AND " + _LIVE_LEASE + " RETURNING token",
                (ttl_s, token, host))
            if not rows:
                return "lease lost"
            # A forced drain revokes the lease; a loss or a closed claim gate
            # reached by another path is caught by the row itself.
            return guest_refusal(HostLifecycle(tx).get(host))

    def guest_release(self, host, token):
        rows = self.db.query(
            "UPDATE guest_admissions SET released_at=clock_timestamp() "
            "WHERE host=%s AND token=%s AND released_at IS NULL RETURNING token",
            (host, token))
        return bool(rows)

    def return_probe(self, host):
        """#8552 : la sonde admise seule par un retour prises fermées.

        La colonne n'est servie que tant que la fenêtre est vivante : le
        trigger 0552 la vide dès que le mode quitte `returning` ou que les
        prises rouvrent, et la condition ici ne rend jamais un nom périmé."""
        rows = self.db.query(
            "SELECT return_probe FROM host_lifecycle WHERE host=%s "
            "AND mode='returning' AND NOT claims_open", (host,))
        return rows[0]["return_probe"] if rows else None

    def guest_drain(self, host):
        """#9585: the live pending-drain marker of `host`, or None.

        The marker is written by a deferred drain and expires on its own; only
        a live one is returned, so `ameesh host status` never shows a stale
        cause as the reason a return is still waiting."""
        rows = self.db.query(
            "SELECT host, actor, reason,"
            " extract(epoch from requested_at)::float8 AS requested_ts,"
            " extract(epoch from expires_at)::float8 AS expires_ts"
            " FROM guest_drain_requests"
            " WHERE host=%s AND expires_at > clock_timestamp()", (host,))
        return rows[0] if rows else None

    def drain(self, host, *, actor, duration=None, critical=(), automatic=False,
              close_claims=False, force_short_reason=None, force_reason=None,
              guest_lending=False, guest_evidence_age_s=None):
        if not isinstance(automatic, bool):
            raise ValueError("automatic: a boolean expected")
        if not isinstance(close_claims, bool):
            raise ValueError("close_claims: a boolean expected")
        if not isinstance(guest_lending, bool):
            raise ValueError("guest_lending: a boolean expected")
        if guest_evidence_age_s is not None and (
                isinstance(guest_evidence_age_s, bool)
                or not isinstance(guest_evidence_age_s, (int, float))
                or not guest_evidence_age_s >= 1):
            raise ValueError("guest_evidence_age_s: a number of seconds >= 1"
                             " expected")
        if force_reason is not None and (
                not isinstance(force_reason, str) or not force_reason.strip()
                or len(force_reason.strip()) > 500):
            raise ValueError("force_reason: a non-empty reason of at most 500"
                             " characters expected")
        deferred = None
        try:
            with self.db.transaction() as tx:
                deferred = _guest_gate(tx, host, actor=actor,
                                       force=force_reason is not None,
                                       lending=guest_lending,
                                       evidence_age_s=guest_evidence_age_s)
                if deferred is None:
                    row = self._drain_locked(
                        tx, host, actor=actor, duration=duration, critical=critical,
                        automatic=automatic, close_claims=close_claims,
                        force_short_reason=force_short_reason,
                        force_reason=force_reason)
        except _GuestLockBusy:
            # #8553 N: mixed rollout — an older client holds the shared guest
            # lock for its whole job, so the exclusive request times out. The
            # drain is deferred with a readable cause, never a raw lock error;
            # the next pass retries as soon as that job ends.
            reason = ("guest lock busy on %s: an old client holds it for its"
                      " whole job (mixed rollout); the drain is retried when"
                      " that job ends" % host)
            self._mark_guest_drain_pending(host, actor=actor)
            raise interface.GuestDrainDeferred(
                "drain deferred: %s (#8553)" % reason) from None
        if deferred is not None:
            # The marker is committed with this transaction: from now on no
            # new guest job is admitted, and the running ones finish.
            raise interface.GuestDrainDeferred(
                "drain deferred: %s (#8553)" % deferred)
        return row

    def _mark_guest_drain_pending(self, host, *, actor):
        """#8553 N: keep new guest jobs out while a busy lock defers the drain.

        A separate short transaction, because the gate's own transaction was
        rolled back by the lock timeout; best effort, the readable refusal is
        raised even if the marker cannot be written and the next pass retries
        both."""
        from ...host_lifecycle import GUEST_DRAIN_PENDING_S

        try:
            with self.db.transaction() as tx:
                tx.execute(
                    "INSERT INTO guest_drain_requests(host, actor, expires_at) "
                    "VALUES (%s, %s, clock_timestamp()+make_interval(secs=>%s)) "
                    "ON CONFLICT (host) DO UPDATE SET actor=excluded.actor, "
                    "expires_at=excluded.expires_at",
                    (host, actor, float(GUEST_DRAIN_PENDING_S)))
        except Exception:  # noqa: BLE001 - the refusal is the contract
            pass

    def _drain_locked(self, tx, host, *, actor, duration, critical, automatic,
                      close_claims, force_short_reason, force_reason):
        Hosts._lock_gate(tx, host)
        # A claim or turn that wins this lock finishes before withdrawal;
        # a waiter reevaluates the volatile claim predicate afterwards.
        # L165 (EP1) : un rôle élu n'entre pas dans le journal de L232e
        # (rien à déplacer), mais sa ligne est verrouillée ici pour que le
        # drain rende son bail sans course avec un renew ou une
        # réclamation (#3029).
        agents = tx.query("SELECT name, releve FROM agent_registry WHERE host=%s "
                          "AND mode='execute' ORDER BY name FOR UPDATE", (host,))
        old = HostLifecycle(tx).get(host)
        if old and old["mode"] in ("draining", "lost"):
            # Un drain déjà posé reste idempotent ; s'il est toujours
            # planifié, un bail élu réapparu entre-temps est rendu lui
            # aussi. Un hôte perdu garde la règle du TTL.
            if old["mode"] == "draining":
                _release_elected(tx, host)
                # #10174: an operator drain (with or without `--for`) takes
                # over a withdrawal ameesh started by itself. The automatic
                # drain has no deadline and wakes on ordinary mail; the
                # operator's window is dated and its actor is the command's.
                # The host keeps its generation and acknowledged release
                # state: in particular an idle-drained host stays released
                # and is not woken by a `busy` resync.
                if old.get("automatic") and not automatic:
                    old = _convert_automatic_drain(
                        tx, old, actor=actor, duration=duration,
                        force_short_reason=force_short_reason)
            return old
        rows = tx.query(
            "INSERT INTO host_lifecycle(host,mode,actor,return_at,release_state,"
            "release_generation,claims_open,automatic,release_epoch) "
            "VALUES (%s,'draining',%s,CASE WHEN %s::int IS NULL THEN NULL "
            "ELSE clock_timestamp()+make_interval(secs=>%s) END,"
            "'draining',1,%s,%s,1) "
            "ON CONFLICT(host) DO UPDATE SET mode='draining',actor=excluded.actor, "
            "generation=host_lifecycle.generation+1,requested_at=clock_timestamp(), "
            "return_at=excluded.return_at, "
            "release_epoch=host_lifecycle.release_epoch+1, "
            # #4148: a new withdrawal closes claims before any adapter
            # transition; the acknowledged hook state is kept (busy after a
            # return, idle-drained if the host was released without a busy
            # acknowledgement, which the release scanner restores first).
            "release_state='draining',claims_open=excluded.claims_open, "
            "release_generation=host_lifecycle.generation+1, "
            "automatic=excluded.automatic,released_at=NULL, "
            "return_requested_at=NULL,return_requested_by=NULL, "
            "release_error=NULL,release_error_state=NULL,release_error_at=NULL, "
            "release_error_since=NULL, "
            # #5932: a wait belongs to the wave that queued it. A new
            # generation/epoch supersedes it; unlike an in-flight attempt,
            # a wait has no external call left to protect.
            "hook_wait_at=NULL,hook_wait_state=NULL,"
            "hook_wait_generation=NULL,hook_wait_epoch=NULL, "
            # #4148: NEVER clear an in-flight adapter attempt here. A new
            # drain from `returning` can start while an idle-drained hook
            # of the previous wave is still running; erasing its marker
            # would let a fresh `busy` reopen claims before that external
            # release finishes. The stale attempt is cleared by its own
            # finish (stale branch) or by the stale_after bound.
            "updated_at=clock_timestamp() RETURNING " + _ROW,
            (host, actor, duration, duration, not close_claims, automatic))
        row = rows[0]
        for agent in agents:
            if agent["releve"] in ("election", "preference"):
                continue
            tx.execute("INSERT INTO host_lifecycle_agents(host,generation,agent,critical) "
                       "VALUES (%s,%s,%s,%s)",
                       (host, row["generation"], agent["name"], agent["name"] in critical))
        _release_elected(tx, host)
        if force_short_reason is not None:
            tx.execute("INSERT INTO ameesh_events(type,object,project,data) "
                       "VALUES ('host.drain_short_forced',%s,NULL,%s::jsonb)",
                       ('host:' + host, json.dumps({'actor': actor, 'reason': force_short_reason,
                                                   'generation': row['generation'],
                                                   'duration_s': duration})))
        if force_reason is not None:
            # #8384: the release-check guard was overridden on purpose;
            # the reason stays with the drain that opened the window.
            tx.execute("INSERT INTO ameesh_events(type,object,project,data) "
                       "VALUES ('host.drain_forced',%s,NULL,%s::jsonb)",
                       ('host:' + host, json.dumps({'actor': actor,
                                                   'reason': force_reason.strip(),
                                                   'generation': row['generation'],
                                                   'duration_s': duration})))
        return row

    def undrain(self, host, *, actor, claims_open=True, generation=None,
                release_epoch=None, attempt_stale_after=None):
        if not isinstance(claims_open, bool):
            raise ValueError("claims_open: a boolean expected")
        for value, name in ((generation, "generation"),
                            (release_epoch, "release_epoch")):
            if value is not None and (isinstance(value, bool)
                                      or not isinstance(value, int) or value < 1):
                raise ValueError("%s: a positive integer expected" % name)
        if attempt_stale_after is not None:
            attempt_stale_after = _positive_seconds(attempt_stale_after,
                                                    "attempt_stale_after")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            tx.query("SELECT name FROM agent_registry WHERE host=%s ORDER BY name FOR UPDATE", (host,))
            old = HostLifecycle(tx).get(host)
            if old and old["mode"] == "lost":
                raise ValueError("lost host requires verified recovery before return "
                                 "(`ameesh host reconcile`); a heartbeat does not reopen it")
            rows = tx.query(
                "UPDATE host_lifecycle SET mode='returning',actor=%s,return_at=NULL, "
                "release_epoch=release_epoch+1, claims_open=(%s AND ci_resume_epoch IS NULL AND NOT EXISTS "
                "(SELECT 1 FROM ci_vm_transition_lease l WHERE l.singleton AND l.host=%s)), "
                "return_requested_at=NULL,return_requested_by=NULL, "
                # #11243: a new wave ends the previous failure episode; the
                # next failure starts its own `since`.
                "release_error=NULL,release_error_state=NULL,"
                "release_error_at=NULL,release_error_since=NULL, "
                # #5932: the return supersedes any adapter wait of the old wave.
                "hook_wait_at=NULL,hook_wait_state=NULL,"
                "hook_wait_generation=NULL,hook_wait_epoch=NULL, "
                # the release state follows the opened gate; a closed return
                # keeps saying `draining` until the busy hook answers.
                "release_state=CASE WHEN %s AND ci_resume_epoch IS NULL AND NOT EXISTS "
                "(SELECT 1 FROM ci_vm_transition_lease l WHERE l.singleton AND l.host=%s) "
                "THEN 'busy' ELSE release_state END, "
                "updated_at=clock_timestamp() WHERE host=%s "
                "AND mode='draining' "
                "AND (%s::bigint IS NULL OR generation=%s) "
                "AND (%s::bigint IS NULL OR release_epoch=%s) "
                # No reopen while an external adapter call is still in flight.
                "AND (%s::float8 IS NULL OR hook_attempt_at IS NULL "
                "     OR hook_attempt_at <= clock_timestamp()-make_interval(secs=>%s)) "
                "RETURNING " + _ROW,
                (actor, claims_open, host, claims_open, host, host, generation, generation,
                 release_epoch, release_epoch, attempt_stale_after,
                 attempt_stale_after))
            if rows:
                # The host's own return, not an independent CI demand: the
                # moving host timestamp keeps the 0655 trigger from filing it
                # as a CI cause.
                tx.execute("UPDATE ci_vm_transition_lease SET return_requested=true,"
                           "return_requested_host_at=greatest(clock_timestamp(),"
                           "return_requested_host_at+interval '1 microsecond'),"
                           "updated_at=clock_timestamp() WHERE singleton AND host=%s", (host,))
                if rows[0]["claims_open"]:
                    _claims_reopened(tx, host, rows[0]["generation"],
                                     rows[0]["release_epoch"], "undrain")
            return rows[0] if rows else HostLifecycle(tx).get(host)

    def agents(self, host, generation):
        return self.db.query("SELECT agent, critical, operation, missing "
                             "FROM host_lifecycle_agents WHERE host=%s AND generation=%s "
                             "ORDER BY critical DESC,agent", (host, generation))

    def demand(self, agent, current_host):
        source = self.get(current_host)
        if source and source["mode"] == "draining":
            return dict(source, reason="host_drain", target=None)
        if source and source["mode"] == "lost":
            origins = self.agents(current_host, source["generation"])
            origin = next((row for row in origins if row["agent"] == agent), None)
            if origin:
                return dict(source, reason="host_loss", target=None,
                            loss_after=180 if origin["critical"] else 900)
        rows = self.db.query(
            "SELECT c.host,c.generation FROM host_lifecycle c "
            "JOIN host_lifecycle_agents a ON a.host=c.host AND a.generation=c.generation "
            "WHERE a.agent=%s AND c.mode='returning' AND c.host<>%s "
            "ORDER BY c.requested_at DESC,c.host LIMIT 1", (agent, current_host))
        return dict(rows[0], reason="host_return", target=rows[0]["host"]) if rows else None

    def progress(self, host, generation, agent, *, operation, missing):
        rows = self.db.query(
            "UPDATE host_lifecycle_agents a SET operation=%s,missing=%s::jsonb "
            "FROM host_lifecycle c WHERE a.host=c.host AND a.generation=c.generation "
            "AND c.host=%s AND c.generation=%s AND a.agent=%s RETURNING a.agent",
            (operation, json.dumps(list(missing)), host, generation, agent))
        return bool(rows)

    def expire_returns(self, *, open_claims=True, hosts=None):
        if not isinstance(open_claims, bool):
            raise ValueError("open_claims: a boolean expected")
        wanted = None if hosts is None else set(hosts)
        rows = self.db.query("SELECT host,generation FROM host_lifecycle "
                             "WHERE mode='draining' AND return_at<=clock_timestamp()", ())
        changed = []
        for row in rows:
            if wanted is not None and row["host"] not in wanted:
                continue
            with self.db.transaction() as tx:
                Hosts._lock_gate(tx, row["host"])
                updated = tx.query(
                    "UPDATE host_lifecycle SET mode='returning',return_at=NULL, "
                    # #4148: the busy hook must answer before claims reopen;
                    # the epoch invalidates any transition decided before.
                    "release_epoch=release_epoch+1, "
                    # #11243: a new wave ends the previous failure episode.
                    "release_error=NULL,release_error_state=NULL,"
                    "release_error_at=NULL,release_error_since=NULL, "
                    # #5932: the scheduled return supersedes any adapter wait.
                    "hook_wait_at=NULL,hook_wait_state=NULL,"
                    "hook_wait_generation=NULL,hook_wait_epoch=NULL, "
                    "claims_open=CASE WHEN %s AND ci_resume_epoch IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM ci_vm_transition_lease l WHERE l.singleton AND l.host=%s) "
                    "THEN true ELSE claims_open END, "
                    "release_state=CASE WHEN %s AND ci_resume_epoch IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM ci_vm_transition_lease l WHERE l.singleton AND l.host=%s) "
                    "THEN 'busy' ELSE release_state END, "
                    "updated_at=clock_timestamp() WHERE host=%s AND generation=%s "
                    "AND mode='draining' AND return_at<=clock_timestamp() RETURNING " + _ROW,
                    (open_claims, row["host"], open_claims, row["host"],
                     row["host"], row["generation"]))
                if updated:
                    # The scheduled `--for` return belongs to the host, not to
                    # an independent CI demand: name that cause explicitly.
                    tx.execute("UPDATE ci_vm_transition_lease SET return_requested=true,"
                               "return_requested_host_at=greatest(clock_timestamp(),"
                               "return_requested_host_at+interval '1 microsecond'),"
                               "updated_at=clock_timestamp() WHERE singleton AND host=%s", (row["host"],))
                # #9718: the scheduled return is a cancellation of the drain
                # too; name it like an explicit one, once per wave (the update
                # moves the row out of `draining`).
                for changed_row in updated:
                    if changed_row["claims_open"]:
                        _claims_reopened(tx, changed_row["host"],
                                         changed_row["generation"],
                                         changed_row["release_epoch"],
                                         "scheduled return")
                    tx.execute(
                        "INSERT INTO ameesh_events(type,object,project,data) "
                        "VALUES ('host.return_requested',%s,NULL,%s::jsonb)",
                        ("host:" + changed_row["host"], json.dumps({
                            "actor": "scheduler",
                            "reason": "return_at reached",
                            "generation": changed_row["generation"],
                            "release_epoch": changed_row["release_epoch"],
                            "mode": changed_row["mode"],
                            "automatic": bool(changed_row["automatic"]),
                        }, sort_keys=True)))
                changed.extend(updated)
        return changed

    def complete_return(self, host, generation):
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            tx.query("SELECT r.name FROM agent_registry r JOIN host_lifecycle_agents a "
                     "ON a.agent=r.name WHERE a.host=%s AND a.generation=%s ORDER BY r.name "
                     "FOR UPDATE OF r", (host, generation))
            rows = tx.query(
                "UPDATE host_lifecycle c SET mode='available',"
                "return_requested_at=NULL,return_requested_by=NULL,"
                "updated_at=clock_timestamp() "
                "WHERE c.host=%s AND c.generation=%s AND c.mode='returning' "
                # #4148: a return is complete only once the busy hook has
                # reopened claims; otherwise the host would be `available`
                # with no lease possible, and the next drain would look idle.
                "AND c.claims_open "
                "AND NOT EXISTS (SELECT 1 FROM host_lifecycle_agents a "
                "JOIN agent_registry r ON r.name=a.agent WHERE a.host=c.host AND a.generation=c.generation "
                "AND (r.host<>c.host OR r.handoff_fenced OR EXISTS "
                "(SELECT 1 FROM host_handoffs h WHERE h.agent=r.name AND h.state NOT IN ('verified','cancelled')))) "
                "RETURNING c.host", (host, generation))
            return bool(rows)

    # -- #4148: adapter transitions, journal and scanner lock ---------------
    def begin_transition(self, host, generation, state, *, release_epoch, actor,
                         stale_after, retry_after):
        """Atomically claim one adapter call; see the interface contract.

        The conditions are re-evaluated by the UPDATE on the current row, so a
        return that slipped between the scanner's decision and this call (it
        bumps `release_epoch` and may reopen claims) is refused: no release
        decision survives a return, and no return decision survives a new
        withdrawal."""
        _check_state(state)
        if isinstance(release_epoch, bool) or not isinstance(release_epoch, int) \
                or release_epoch < 1:
            raise ValueError("release_epoch: a positive integer expected")
        stale_after = _positive_seconds(stale_after, "stale_after", minimum=1.0)
        retry_after = _positive_seconds(retry_after, "retry_after")
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("transition actor required")
        rows = self.db.query(
            "UPDATE host_lifecycle c SET hook_attempt_at=clock_timestamp(), "
            "hook_attempt_state=%s,hook_attempt_generation=c.generation,"
            "hook_attempt_epoch=c.release_epoch, "
            # #5932: a retry of the same state keeps the first instant of the
            # wait (the stall alert must not restart every retry); a different
            # state ends the previous wait.
            "hook_wait_at=CASE WHEN c.hook_wait_state IS NOT DISTINCT FROM %s "
            "                  THEN c.hook_wait_at END, "
            "hook_wait_state=CASE WHEN c.hook_wait_state IS NOT DISTINCT FROM %s "
            "                     THEN c.hook_wait_state END, "
            "hook_wait_generation=CASE WHEN c.hook_wait_state IS NOT DISTINCT FROM %s "
            "                          THEN c.hook_wait_generation END, "
            "hook_wait_epoch=CASE WHEN c.hook_wait_state IS NOT DISTINCT FROM %s "
            "                     THEN c.hook_wait_epoch END, "
            "updated_at=clock_timestamp() "
            "WHERE c.host=%s AND c.generation=%s AND c.release_epoch=%s "
            # #5925: the operator owns a durable asynchronous stop intent.
            # Retrying its hook after the normal timeout could clear that
            # intent while the VM is archiving. Only the worker reconciles it.
            "AND NOT (%s='idle-drained' AND EXISTS (SELECT 1 FROM vm_adapter_requests v "
            "WHERE v.host=c.host AND v.generation=c.generation "
            "AND v.release_epoch=c.release_epoch AND v.state='idle-drained' "
            "AND v.status='pending' AND v.result='poweroff intent')) "
            "AND c.hook_state IS DISTINCT FROM %s "
            "AND NOT EXISTS (SELECT 1 FROM host_lifecycle_transitions t "
            "                WHERE t.host=c.host AND t.generation=c.generation "
            "                  AND t.release_epoch=c.release_epoch AND t.state=%s) "
            "AND (c.hook_attempt_at IS NULL OR c.hook_attempt_at <= "
            "     clock_timestamp()-make_interval(secs=>%s)) "
            # A failed transition is retried after its own delay; a failure of
            # another state (an idle-drained timeout then an operator's
            # undrain) must not block the safe `busy` answer.
            "AND (c.release_error_at IS NULL OR c.release_error_state IS DISTINCT FROM %s "
            "     OR c.release_error_at <= clock_timestamp()-make_interval(secs=>%s)) "
            # #5932: a wait paces its own retry; the worker owns the
            # completion and the scanner must not hammer the queue in between.
            "AND (c.hook_wait_at IS NULL OR c.hook_wait_state IS DISTINCT FROM %s "
            "     OR c.hook_wait_at <= clock_timestamp()-make_interval(secs=>%s)) "
            # The state must be legal for the row read under the same lock.
            "AND ((%s='busy' AND c.mode IN ('draining','returning')) "
            "     OR (%s='draining' AND c.mode='draining' AND NOT c.claims_open "
            "         AND c.release_state <> 'idle-drained') "
            "     OR (%s='idle-drained' AND c.mode='draining' AND NOT c.claims_open "
            "         AND c.release_state='draining' AND c.hook_state='draining')) "
            "RETURNING " + _ROW,
            (state, state, state, state, state, host, generation, release_epoch,
             state, state, state,
             stale_after, state, retry_after, state, retry_after,
             state, state, state))
        return rows[0] if rows else None

    def finish_transition(self, host, generation, state, *, release_epoch, actor,
                          detail, error=None):
        """Journal a successful transition, or keep the previous state on failure.

        A transition whose epoch moved (a return or a new withdrawal) is
        discarded: its external effect may have happened, but the durable state
        is the one of the newer decision, and the next pass will call `busy`."""
        _check_state(state)
        if isinstance(release_epoch, bool) or not isinstance(release_epoch, int) \
                or release_epoch < 1:
            raise ValueError("release_epoch: a positive integer expected")
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("transition actor required")
        if not isinstance(detail, dict):
            raise ValueError("transition detail: an object expected")
        if error is not None and not isinstance(error, str):
            raise ValueError("transition error: text expected")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            control = HostLifecycle(tx).get(host)
            if (not control or control["generation"] != generation
                    or control["release_epoch"] != release_epoch):
                # #4148 cx3: the external call happened, but a newer decision
                # owns the row. Keep the evidence (a stale idle-drained journal
                # makes a later `busy` mandatory before any reopen), then clear
                # only OUR attempt so the next transition can proceed.
                if error is None:
                    tx.execute(
                        "INSERT INTO host_lifecycle_transitions(host,generation,"
                        "release_epoch,state,actor,detail) "
                        "VALUES (%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
                        (host, generation, release_epoch, state, actor,
                         json.dumps(dict(detail, stale=True), sort_keys=True)))
                    # cx3: the external effect happened after a newer decision.
                    # The last completed acknowledgement wins: stamp it so the
                    # scanner calls `busy` again after a stale release and does
                    # not trust a `busy` from before it.
                    tx.execute(
                        "UPDATE host_lifecycle SET hook_state=%s,"
                        # A new epoch lets the scanner ask for a fresh `busy`
                        # even when a `busy` journal already exists for the
                        # current wave: the stale release is newer.
                        "release_epoch=release_epoch+1,"
                        # #11243: the new epoch ends the previous failure
                        # episode; a later failure starts from a new instant.
                        "release_error=NULL,release_error_state=NULL,"
                        "release_error_at=NULL,release_error_since=NULL,"
                        "updated_at=clock_timestamp() WHERE host=%s",
                        (state, host))
                tx.execute(
                    "UPDATE host_lifecycle SET hook_attempt_at=NULL,"
                    "hook_attempt_state=NULL,hook_attempt_generation=NULL,"
                    "hook_attempt_epoch=NULL,"
                    # #5932: a new decision ends the wait it superseded.
                    "hook_wait_at=NULL,hook_wait_state=NULL,"
                    "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                    "updated_at=clock_timestamp() "
                    "WHERE host=%s AND hook_attempt_generation=%s "
                    "AND hook_attempt_epoch=%s AND hook_attempt_state=%s",
                    (host, generation, release_epoch, state))
                return None
            if error is not None:
                text = " ".join(str(error).split())[:500]
                tx.execute(
                    "UPDATE host_lifecycle SET hook_attempt_at=NULL,"
                    "hook_attempt_state=NULL,hook_attempt_generation=NULL,"
                    "hook_attempt_epoch=NULL,"
                    # #5932: a real failure replaces any earlier wait; the
                    # dedicated stalled-worker alert must not double up.
                    "hook_wait_at=NULL,hook_wait_state=NULL,"
                    "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                    "release_error=%s,release_error_state=%s,"
                    "release_error_at=clock_timestamp(),"
                    # #11233: the failure episode goes on only for the same
                    # state, named by the previous error or by the wait that
                    # kept its start (B qa-01 #58896); another state starts
                    # its own episode. The right-hand side reads the old row.
                    "release_error_since=CASE WHEN release_error_state=%s "
                    "                           OR (release_error_state IS NULL "
                    "                               AND hook_wait_state=%s) "
                    "                         THEN coalesce(release_error_since,"
                    "                                       clock_timestamp()) "
                    "                         ELSE clock_timestamp() END,"
                    "updated_at=clock_timestamp() WHERE host=%s AND generation=%s",
                    (text, state, state, state, host, generation))
                tx.execute(
                    "INSERT INTO ameesh_events(type,object,project,data) "
                    "VALUES ('host.release_failed',%s,NULL,%s::jsonb)",
                    ("host:" + host, json.dumps({"generation": generation,
                                                 "release_epoch": release_epoch,
                                                 "state": state, "actor": actor,
                                                 "error": text}, sort_keys=True)))
            else:
                tx.execute(
                    "INSERT INTO host_lifecycle_transitions(host,generation,"
                    "release_epoch,state,actor,detail) "
                    "VALUES (%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
                    (host, generation, release_epoch, state, actor,
                     json.dumps(detail, sort_keys=True)))
                tx.execute(
                    "UPDATE host_lifecycle c SET hook_state=%s,hook_attempt_at=NULL,"
                    "hook_attempt_state=NULL,hook_attempt_generation=NULL,"
                    "hook_attempt_epoch=NULL,"
                    "hook_wait_at=NULL,hook_wait_state=NULL,"
                    "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                    "release_error=NULL,release_error_state=NULL,release_error_at=NULL,"
                    "release_error_since=NULL,"
                    # #7913: a `busy` that resyncs a `draining` acknowledged by
                    # an earlier generation is not a return: the withdrawal
                    # goes on (`draining` next), so the release state stays.
                    "release_state=CASE WHEN %s='busy' AND NOT " + _RESYNC + " THEN 'busy' "
                    "                  WHEN %s='idle-drained' THEN 'idle-drained' "
                    "                  ELSE c.release_state END,"
                    # The resync opens a new wave: its `busy` journal must not
                    # refuse the `busy` of a later return (draining or
                    # released) within the same withdrawal.
                    "release_epoch=CASE WHEN %s='busy' AND " + _RESYNC + " "
                    "                   THEN c.release_epoch+1 ELSE c.release_epoch END,"
                    "released_at=CASE WHEN %s='idle-drained' THEN clock_timestamp() "
                    "                  ELSE released_at END,"
                    "updated_at=clock_timestamp() WHERE host=%s AND generation=%s",
                    (state, state, state, state, state, host, generation))
            return HostLifecycle(tx).get(host)

    def wait_transition(self, host, generation, state, *, release_epoch, actor,
                        detail=None):
        """Record an accepted asynchronous request without acknowledging it.

        #5932: the external adapter queued the state and answered "wait". The
        acknowledged `hook_state`/`release_state` must not move and claims stay
        closed; only `hook_wait_*` names the waited state and the first
        instant of this wait episode. Re-waiting the same state keeps that
        instant, so a scanner retry cannot reset the stalled-worker age. The
        attempt is cleared: the adapter call is over, and the worker owns the
        completion through its own `finish_transition`.
        """
        _check_state(state)
        if isinstance(release_epoch, bool) or not isinstance(release_epoch, int) \
                or release_epoch < 1:
            raise ValueError("release_epoch: a positive integer expected")
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("transition actor required")
        if detail is not None and not isinstance(detail, dict):
            raise ValueError("transition detail: an object expected")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            control = HostLifecycle(tx).get(host)
            if (not control or control["generation"] != generation
                    or control["release_epoch"] != release_epoch
                    or control.get("hook_attempt_generation") != generation
                    or control.get("hook_attempt_epoch") != release_epoch
                    or control.get("hook_attempt_state") != state):
                return None
            first = (control.get("hook_wait_state") != state
                     or control.get("hook_wait_ts") is None)
            tx.execute(
                "UPDATE host_lifecycle SET hook_attempt_at=NULL,"
                "hook_attempt_state=NULL,hook_attempt_generation=NULL,"
                "hook_attempt_epoch=NULL,"
                # A retry of the same waited state keeps the episode start; a
                # different state starts a new wait.
                "hook_wait_at=CASE WHEN hook_wait_state IS NOT DISTINCT FROM %s "
                "                  THEN coalesce(hook_wait_at,clock_timestamp()) "
                "                  ELSE clock_timestamp() END,"
                "hook_wait_state=%s,"
                # The wait is fenced to the wave that queued it: a reader must
                # not trust it once an N-1 writer (or a newer decision) has
                # moved the generation or the release epoch.
                "hook_wait_generation=%s,hook_wait_epoch=%s,"
                "release_error=NULL,release_error_state=NULL,"
                "release_error_at=NULL,"
                # #11233: a wait between two failures of the same state is
                # the same failure episode; only a success, another state or
                # a new wave ends it. Its start identifies the alert episode.
                # A second consecutive wait finds the error columns already
                # cleared by the first: the same waited state keeps the start
                # (B impl-11 #58891).
                "release_error_since=CASE WHEN release_error_state=%s "
                "                           OR (release_error_state IS NULL "
                "                               AND hook_wait_state=%s) "
                "                         THEN release_error_since END,"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND generation=%s AND release_epoch=%s",
                (state, state, generation, release_epoch, state, state, host,
                 generation, release_epoch))
            if first:
                tx.execute(
                    "INSERT INTO ameesh_events(type,object,project,data) "
                    "VALUES ('host.release_waiting',%s,NULL,%s::jsonb)",
                    ("host:" + host, json.dumps({
                        "generation": generation,
                        "release_epoch": release_epoch,
                        "state": state,
                        "actor": actor,
                        "detail": detail or {},
                    }, sort_keys=True)))
            return HostLifecycle(tx).get(host)

    def open_claims(self, host, generation, *, require_busy=True,
                    release_epoch=None, attempt_stale_after=None):
        if release_epoch is not None and (isinstance(release_epoch, bool)
                                         or not isinstance(release_epoch, int)
                                         or release_epoch < 1):
            raise ValueError("release_epoch: a positive integer expected")
        if attempt_stale_after is not None:
            attempt_stale_after = _positive_seconds(attempt_stale_after,
                                                    "attempt_stale_after")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            rows = tx.query(
                "UPDATE host_lifecycle SET claims_open=true,"
                # #7913: the release state follows the opened gate (as `undrain`
                # and `reopen_return`); a return without any adapter answer used
                # to leave an `available` host saying `draining`.
                "release_state='busy',"
                "return_requested_at=NULL,return_requested_by=NULL,"
                # #5932: reopening ends any adapter wait of the closed gate.
                "hook_wait_at=NULL,hook_wait_state=NULL,"
                "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND generation=%s AND (NOT %s OR hook_state='busy') "
                "AND (%s::bigint IS NULL OR release_epoch=%s) "
                "AND (%s::float8 IS NULL OR hook_attempt_at IS NULL "
                "     OR hook_attempt_at <= clock_timestamp()-make_interval(secs=>%s)) "
                "AND NOT claims_open AND ci_resume_epoch IS NULL AND NOT EXISTS (SELECT 1 FROM ci_vm_transition_lease l "
                "WHERE l.singleton AND l.host=host_lifecycle.host) "
                "RETURNING host, release_epoch",
                (host, generation, bool(require_busy), release_epoch, release_epoch,
                 attempt_stale_after, attempt_stale_after))
            if rows:
                _claims_reopened(tx, host, generation, rows[0]["release_epoch"],
                                 "open_claims")
            return bool(rows)

    def close_claims(self, host, generation, release_epoch):
        for value, name in ((generation, "generation"),
                            (release_epoch, "release_epoch")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("%s: a positive integer expected" % name)
        rows = self.db.query(
            "UPDATE host_lifecycle SET claims_open=false,updated_at=clock_timestamp() "
            "WHERE host=%s AND generation=%s AND release_epoch=%s "
            "AND mode='draining' AND claims_open RETURNING host",
            (host, generation, release_epoch))
        return bool(rows)

    def note_return_request(self, host, *, actor, reason=None, automatic=False,
                            expect_generation=None, expect_release_epoch=None,
                            expect_automatic=None, adapter_cause=False):
        """Persist an explicit return intent without opening any claim.

        #9718: the first persisted intent journals `host.return_requested`
        with who asked (`actor`), why (`reason`), the wave it cancels
        (generation, release epoch, mode) and whether it was automatic. Later
        notes keep the first instant and write no second event: a scanner or
        worker retrying every tick must not flood the journal.

        #10174: `expect_generation`, `expect_release_epoch` and
        `expect_automatic` compare the intent with the row the caller read,
        under the host gate. A scanner decision computed on an automatic
        drain is refused once an operator has converted that drain to a
        manual window (or once a newer wave started).

        The provenance is kept on the row: `return_requested_automatic` is
        true when the last written intent came from the scanner, false for an
        operator's. A later explicit note upgrades an automatic intent (it is
        not recalculable); a later automatic note never masks an explicit one.
        The conversion of an automatic drain can therefore drop only the
        automatic intent, atomically."""
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("return actor required")
        if reason is not None:
            if not isinstance(reason, str):
                raise ValueError("return reason: text expected")
            reason = " ".join(reason.split())[:500] or None
        for value, name in ((expect_generation, "expect_generation"),
                            (expect_release_epoch, "expect_release_epoch")):
            if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ValueError("%s: a positive integer expected" % name)
        if expect_automatic is not None and not isinstance(expect_automatic, bool):
            raise ValueError("expect_automatic: a boolean expected")
        if not isinstance(adapter_cause, bool):
            raise ValueError("adapter_cause: a boolean expected")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            control = HostLifecycle(tx).get(host)
            if control is None or control.get("mode") not in ("draining", "returning"):
                return None
            # #10174: revalidate the caller's cause against the current row,
            # atomically with the write. Returning None before touching the CI
            # lease keeps a stale scanner pass from reviving the host.
            if ((expect_generation is not None
                 and control.get("generation") != expect_generation)
                    or (expect_release_epoch is not None
                        and control.get("release_epoch") != expect_release_epoch)
                    or (expect_automatic is not None
                        and bool(control.get("automatic")) != expect_automatic)):
                return None
            # The native return and CI halt authorization must share the
            # durable slot row, in the same transaction as the native intent.
            # The host gate also orders return with slot acquisition. The
            # moving host timestamp names this cause for the migration 0655
            # trigger: an N-1 writer that only sets the boolean is kept as an
            # independent CI demand instead of being cleared with this mirror.
            tx.execute(
                "UPDATE ci_vm_transition_lease SET return_requested=true,"
                "return_requested_host_at=greatest(clock_timestamp(),"
                "return_requested_host_at+interval '1 microsecond'),"
                "updated_at=clock_timestamp() WHERE singleton AND host=%s", (host,))
            first = control.get("return_requested_ts") is None
            # #10765 : la provenance vm-adapter ne vaut que pour une cause
            # propre de l'adaptateur (rôle élu, échéance planifiée, transition
            # CI). Une simple reprise d'une intention existante ne la pose pas ;
            # quand la cause adaptateur disparaît, la provenance d'origine (ou
            # vide) est restaurée pour que le scanner puisse retirer une
            # intention automatique sans cause. Un passage ultérieur du scanner
            # n'efface jamais la provenance d'une cause adaptateur active.
            old_by = control.get("return_requested_by")
            if first:
                target_by = actor
            elif automatic and control.get("return_requested_automatic"):
                if actor == "vm-adapter":
                    if adapter_cause:
                        target_by = "vm-adapter"
                    elif old_by == "vm-adapter":
                        previous = tx.query(
                            "SELECT data->>'actor' AS actor FROM ameesh_events "
                            "WHERE type='host.return_requested' AND object=%s "
                            "ORDER BY id ASC LIMIT 1", ("host:" + host,))
                        original = previous[0]["actor"] if previous else None
                        target_by = (original if original
                                     and original != "vm-adapter" else None)
                    else:
                        target_by = old_by
                else:
                    target_by = old_by
            else:
                target_by = old_by
            rows = tx.query(
                "UPDATE host_lifecycle SET "
                "return_requested_at=coalesce(return_requested_at,clock_timestamp()),"
                "return_requested_by=%s,"
                # #10174: the first intent keeps its provenance; a later
                # explicit note upgrades an automatic one, and a later
                # automatic note never downgrades an explicit one.
                "return_requested_automatic=CASE "
                "  WHEN return_requested_at IS NULL THEN %s "
                "  WHEN %s THEN return_requested_automatic "
                "  ELSE false END,"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND mode IN ('draining','returning') RETURNING " + _ROW,
                (target_by, bool(automatic), bool(automatic), host))
            if first and rows:
                tx.execute(
                    "INSERT INTO ameesh_events(type,object,project,data) "
                    "VALUES ('host.return_requested',%s,NULL,%s::jsonb)",
                    ("host:" + host, json.dumps({
                        "actor": actor,
                        "reason": reason,
                        "generation": control["generation"],
                        "release_epoch": control["release_epoch"],
                        "mode": control["mode"],
                        "automatic": bool(automatic),
                    }, sort_keys=True)))
            return rows[0] if rows else None

    def withdraw_automatic_return(self, host, *, generation, release_epoch,
                                  actor, reason=None):
        """#10765: retire une intention de retour automatique sans cause.

        Un retour automatique du scanner est une décision recalculable (tik
        dû, file CI, prévalidation). Si sa cause disparaît avant que la VM ne
        soit effectivement relancée, l'intention ne doit pas rester collée :
        elle réveillerait un hôte burst éteint pour rien et empêcherait le
        staging de lire sa preuve d'arrêt soldée. Une intention posée par
        l'adaptateur VM (`return_requested_by = 'vm-adapter'`) porte des
        causes hors du scanner (rôle élu sans détenteur, échéance de réveil
        planifiée) et n'est jamais retirée ici.
        Sous le verrou de l'hôte, l'intention n'est effacée que sur un hôte
        toujours en `idle-drained`, sans tentative d'adaptateur en vol et
        sans power-on engagé. La requête `busy` en attente est soldée
        `obsolete` dans la même transaction pour que l'adaptateur ne rallume
        pas la VM ; le miroir du bail CI ne perd que la cause de l'hôte
        (`return_requested_ci` est conservée).
        """
        for value, name in ((generation, "generation"),
                            (release_epoch, "release_epoch")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("%s: a positive integer expected" % name)
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("return actor required")
        if reason is not None:
            if not isinstance(reason, str):
                raise ValueError("return reason: text expected")
            reason = " ".join(reason.split())[:500] or None
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            old = HostLifecycle(tx).get(host)
            if not old:
                return None
            rows = tx.query(
                "UPDATE host_lifecycle SET return_requested_at=NULL,"
                "return_requested_by=NULL,return_requested_automatic=false,"
                "hook_wait_at=NULL,hook_wait_state=NULL,"
                "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND generation=%s AND release_epoch=%s "
                "AND mode='draining' AND release_state='idle-drained' "
                "AND hook_state='idle-drained' AND NOT claims_open "
                "AND return_requested_automatic "
                "AND return_requested_at IS NOT NULL "
                "AND coalesce(return_requested_by,'') <> 'vm-adapter' "
                "AND hook_attempt_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM vm_adapter_observations o "
                "  WHERE o.host=host_lifecycle.host AND o.poweron_at IS NOT NULL) "
                "RETURNING " + _ROW,
                (host, generation, release_epoch))
            if not rows:
                return None
            row = rows[0]
            tx.execute(
                "UPDATE ci_vm_transition_lease SET return_requested_host_at=NULL,"
                "return_requested=return_requested_ci,"
                "updated_at=clock_timestamp() "
                "WHERE singleton AND host=%s AND return_requested", (host,))
            tx.execute(
                "UPDATE vm_adapter_requests SET status='obsolete',"
                "result=%s,"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND generation=%s AND release_epoch=%s "
                "AND state='busy' AND status='pending'",
                (WITHDRAWN_RETURN_RESULT, host, generation, release_epoch))
            tx.execute(
                "INSERT INTO ameesh_events(type,object,project,data) "
                "VALUES ('host.return_request_dropped',%s,NULL,%s::jsonb)",
                ("host:" + host, json.dumps({
                    "actor": actor,
                    "previous_by": old.get("return_requested_by"),
                    "generation": row["generation"],
                    "release_epoch": row["release_epoch"],
                    "reason": reason or "automatic return intent dropped: no cause remains",
                }, sort_keys=True)))
            return row

    def reopen_return(self, host, *, generation, release_epoch, actor,
                      attempt_stale_after=None):
        """Atomic CAS of a return after a valid `busy` proof (see interface)."""
        for value, name in ((generation, "generation"),
                            (release_epoch, "release_epoch")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("%s: a positive integer expected" % name)
        if not isinstance(actor, str) or not actor.strip() \
                or any(ord(c) < 32 for c in actor):
            raise ValueError("return actor required")
        if attempt_stale_after is not None:
            attempt_stale_after = _positive_seconds(attempt_stale_after,
                                                    "attempt_stale_after")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            rows = tx.query(
                "UPDATE host_lifecycle c SET mode='returning',actor=%s,"
                "return_at=NULL,claims_open=true,release_state='busy',"
                "return_requested_at=NULL,return_requested_by=NULL,"
                # #5932: the return ends the wait of the closed gate.
                "hook_wait_at=NULL,hook_wait_state=NULL,"
                "hook_wait_generation=NULL,hook_wait_epoch=NULL,"
                # #11243: a new wave ends the previous failure episode.
                "release_error=NULL,release_error_state=NULL,"
                "release_error_at=NULL,release_error_since=NULL,"
                "release_epoch=c.release_epoch+1,updated_at=clock_timestamp() "
                "WHERE c.host=%s AND c.generation=%s AND c.release_epoch=%s "
                "AND c.mode IN ('draining','returning') "
                "AND c.hook_state='busy' AND NOT c.claims_open AND c.ci_resume_epoch IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM ci_vm_transition_lease l "
                "WHERE l.singleton AND l.host=c.host) "
                # No reopen while an external adapter call is in flight, even
                # from an older wave: it may still release the host.
                "AND (%s::float8 IS NULL OR c.hook_attempt_at IS NULL "
                "     OR c.hook_attempt_at <= clock_timestamp()-make_interval(secs=>%s)) "
                # A host with ANY release evidence (including a stale
                # idle-drained hook of an older wave) needs a `busy`
                # acknowledgement after its LAST release, across generations
                # and epochs. A never-released legacy row is its own proof.
                "AND (NOT EXISTS ("
                "       SELECT 1 FROM host_lifecycle_transitions r "
                "        WHERE r.host=c.host AND r.state='idle-drained') "
                "     OR EXISTS ("
                "       SELECT 1 FROM host_lifecycle_transitions t "
                "        WHERE t.host=c.host AND t.state='busy' "
                "          AND t.created_at > ("
                "              SELECT max(r.created_at) "
                "                FROM host_lifecycle_transitions r "
                "               WHERE r.host=c.host AND r.state='idle-drained'))) "
                "RETURNING " + _ROW,
                (actor, host, generation, release_epoch, attempt_stale_after,
                 attempt_stale_after))
            if rows:
                _claims_reopened(tx, host, rows[0]["generation"],
                                 rows[0]["release_epoch"], "reopen_return")
            return rows[0] if rows else None

    def transactions_open_since(self, ts):
        rows = self.db.query(
            # Marge d'une seconde : l'arrondi du float ne fait jamais manquer
            # une transaction commencée à l'instant de la réouverture.
            # Revue B : sans pg_read_all_stats, la session d'un autre rôle
            # est masquée (backend_type, state, xact_start à NULL ; datname
            # reste lisible). Filtrer sur backend_type l'écarterait avant le
            # comptage : elle compte comme inconnue.
            "SELECT count(*) FILTER (WHERE xact_start <= to_timestamp(%s)"
            "                          + interval '1 second')::int"
            "         AS open_before,"
            "       count(*) FILTER (WHERE backend_type IS NULL"
            "                           OR state IS NULL)::int AS hidden"
            "  FROM pg_stat_activity"
            " WHERE (backend_type IS NULL OR backend_type = 'client backend')"
            "   AND pid <> pg_backend_pid()"
            "   AND datname = current_database()", (float(ts),))
        row = rows[0] if rows else {"open_before": 0, "hidden": 1}
        if row["open_before"]:
            return True
        return None if row["hidden"] else False

    def transition_journal(self, host):
        rows = self.db.query(
            "SELECT host,generation,release_epoch,state,actor,detail,"
            "extract(epoch from created_at)::float8 AS created_ts "
            "FROM host_lifecycle_transitions WHERE host=%s "
            "ORDER BY created_at,state", (host,))
        for row in rows:
            if isinstance(row.get("detail"), str):
                try:
                    row["detail"] = json.loads(row["detail"])
                except ValueError:
                    row["detail"] = {}
            elif row.get("detail") is None:
                row["detail"] = {}
        return rows

    def claim_release_scan(self, host, *, owner, lock_seconds, scan_interval):
        if not isinstance(owner, str) or not owner.strip() \
                or any(ord(c) < 32 for c in owner):
            raise ValueError("release scan owner required")
        lock_seconds = _positive_seconds(lock_seconds, "lock_seconds", minimum=1.0)
        scan_interval = _positive_seconds(scan_interval, "scan_interval")
        rows = self.db.query(
            "INSERT INTO host_release_locks(host,owner,expires_at,next_scan_at) "
            "VALUES (%s,%s,clock_timestamp()+make_interval(secs=>%s),clock_timestamp()) "
            "ON CONFLICT(host) DO UPDATE SET owner=excluded.owner,"
            "expires_at=excluded.expires_at,"
            "next_scan_at=coalesce(host_release_locks.next_scan_at,excluded.next_scan_at),"
            "updated_at=clock_timestamp() "
            "WHERE host_release_locks.expires_at <= clock_timestamp() "
            "   OR host_release_locks.owner = excluded.owner "
            "RETURNING host,owner,"
            "extract(epoch from expires_at)::float8 AS expires_ts,"
            "extract(epoch from next_scan_at)::float8 AS next_scan_ts,"
            "(next_scan_at IS NULL OR next_scan_at <= clock_timestamp()) AS scan_due",
            (host, owner, lock_seconds))
        if not rows:
            return None
        row = rows[0]
        if row["scan_due"]:
            self.db.execute(
                "UPDATE host_release_locks SET next_scan_at="
                "clock_timestamp()+make_interval(secs=>%s),updated_at=clock_timestamp() "
                "WHERE host=%s AND owner=%s", (scan_interval, host, owner))
            row["next_scan_ts"] = None
        return row

    def finish_release_scan(self, host, *, owner, next_scan_at=None):
        if next_scan_at is not None:
            next_scan_at = float(next_scan_at)
        rows = self.db.query(
            "UPDATE host_release_locks SET expires_at=clock_timestamp()-interval '1 second',"
            "next_scan_at=coalesce(%s,next_scan_at),updated_at=clock_timestamp() "
            "WHERE host=%s AND owner=%s RETURNING host",
            (next_scan_at, host, owner))
        return bool(rows)

    def note_release_blocked(self, host, *, owner, reason=None, source=None):
        if reason is None:
            rows = self.db.query(
                "UPDATE host_release_locks SET blocked_reason=NULL,"
                "blocked_source=NULL,blocked_since=NULL,updated_at=clock_timestamp() "
                "WHERE host=%s AND owner=%s RETURNING host", (host, owner))
        else:
            text = " ".join(str(reason).split())[:300]
            src = None if source is None else " ".join(str(source).split())[:300]
            rows = self.db.query(
                "UPDATE host_release_locks SET blocked_reason=%s,blocked_source=%s,"
                "blocked_since=coalesce(blocked_since,clock_timestamp()),"
                "updated_at=clock_timestamp() "
                "WHERE host=%s AND owner=%s RETURNING host", (text, src, host, owner))
        return bool(rows)

    def release_locks(self):
        return self.db.query(
            "SELECT host,owner,blocked_reason,blocked_source,"
            "extract(epoch from blocked_since)::float8 AS blocked_since_ts,"
            "extract(epoch from expires_at)::float8 AS expires_ts,"
            "extract(epoch from next_scan_at)::float8 AS next_scan_ts,"
            "extract(epoch from updated_at)::float8 AS updated_ts "
            "FROM host_release_locks ORDER BY host")

    def reattach(self, host, agent, target, *, actor):
        """Retire a lost generation's return obligation, preserving its audit event.

        Does not move a process, change the registry host, clear a fence or
        cancel a handoff. Only an already completed relocation is accepted.
        """
        if not isinstance(actor, str) or not actor.strip() or any(ord(c) < 32 for c in actor):
            raise ValueError("reattachment actor required")
        if host == target:
            raise ValueError("new home must differ from the lost host")
        with self.db.transaction() as tx:
            for name in sorted({host, target}):
                Hosts._lock_gate(tx, name)
            control = HostLifecycle(tx).get(host)
            if not control or control["mode"] != "lost":
                raise ValueError("source host must be lost")
            rows = tx.query("SELECT host,handoff_fenced FROM agent_registry "
                            "WHERE name=%s FOR UPDATE", (agent,))
            if not rows or rows[0]["host"] != target:
                raise ValueError("agent must already be on the requested new home")
            if rows[0]["handoff_fenced"]:
                raise ValueError("agent is fenced; finish its recovery first")
            if tx.query("SELECT id FROM host_handoffs WHERE agent=%s "
                        "AND state NOT IN ('verified','cancelled')", (agent,)):
                raise ValueError("agent has an active handoff; finish it first")
            origins = tx.query(
                "DELETE FROM host_lifecycle_agents WHERE host=%s AND generation=%s "
                "AND agent=%s RETURNING critical,operation,missing",
                (host, control["generation"], agent))
            if not origins:
                raise ValueError("agent has no return obligation in this lost generation")
            evidence = {"actor": actor, "agent": agent, "from": host, "to": target,
                        "generation": control["generation"], "origin": origins[0]}
            tx.execute("INSERT INTO ameesh_events(type,object,project,data) "
                       "VALUES ('host.agent_reattached',%s,NULL,%s::jsonb)",
                       ("host:" + host, json.dumps(evidence, sort_keys=True)))
            return evidence

    def reconcile_loss(self, host, *, actor, fresh_within):
        """#3035: reopen a lost host only after a proof that no second executor exists.

        The gate lock is the same one loss publication, reads and
        `promote_loss`/`recover_source` take: a reading or a recovery effect
        cannot interleave between the checks and the `lost -> returning ->
        available` transition. Recovery evidence is database state (readings in
        database time, origins home, no fence, no active handoff, no
        `recover_source` since the loss), never the returning machine's own
        claim. A live lease of a home agent does not block the return (#3180):
        it is the returning host's own runner, and a move away is refused by
        the origin check. One fresh reading is not enough: the host must have
        published continuously for at least one detection window, without a
        hole that large, and a reading dated in the future is refused.
        """
        if not isinstance(host, str) or not host:
            raise ValueError("host required")
        if (isinstance(fresh_within, bool) or not isinstance(fresh_within, int)
                or fresh_within < 60):
            raise ValueError("freshness threshold must be at least 60 seconds")
        if (not isinstance(actor, str) or not actor.strip()
                or any(ord(c) < 32 for c in actor)):
            raise ValueError("reconciliation actor required")
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            control = HostLifecycle(tx).get(host)
            if not control or control["mode"] != "lost":
                return {"host": host, "mode": control["mode"] if control else None,
                        "reconciled": False, "missing": ["not_lost"]}
            lost_ts = tx.query(
                "SELECT extract(epoch from updated_at)::float8 AS lost_ts "
                "FROM host_lifecycle WHERE host=%s", (host,))[0]["lost_ts"]
            # Read again under the lock: `hosts.record` takes it too, so a
            # heartbeat observed here stays fresh through the transition. All
            # comparisons use database time; a host clock never proves return,
            # and a reading dated in the future is refused outright.
            now = tx.query(
                "SELECT extract(epoch from clock_timestamp())::float8 AS now_ts, "
                "extract(epoch from max(sampled_at))::float8 AS latest_ts, "
                "coalesce(max(sampled_at) <= clock_timestamp(), true) AS not_future "
                "FROM host_resources WHERE host=%s", (host,))[0]
            if now["not_future"] is not True:
                return {"host": host, "mode": "lost", "reconciled": False,
                        "missing": ["future_reading"], "lost_ts": lost_ts}
            if (now["latest_ts"] is None
                    or now["now_ts"] - float(now["latest_ts"]) > fresh_within):
                return {"host": host, "mode": "lost", "reconciled": False,
                        "missing": ["fresh_reading"], "lost_ts": lost_ts}
            # Hysteresis: a single isolated reading must not reopen a host that
            # oscillates. The readings after the loss must cover a full
            # detection window, with no hole as large as that window.
            readings = tx.query(
                "SELECT extract(epoch from sampled_at)::float8 AS at_ts "
                "FROM host_resources WHERE host=%s AND sampled_at > to_timestamp(%s) "
                "AND sampled_at <= clock_timestamp() ORDER BY sampled_at", (host, lost_ts))
            times = [float(row["at_ts"]) for row in readings]
            # Measure the recent continuous suffix, not every reading since the
            # loss: an old hole before a host stabilised must not block a
            # return that has since been continuous (review B1). Coverage is
            # the span between the suffix's readings, never the silence after
            # the last one (review B2).
            start = len(times) - 1
            while start > 0 and times[start] - times[start - 1] <= fresh_within:
                start -= 1
            covered = (times[-1] - times[start]) if times else 0.0
            if len(times) - start < 2 or covered < fresh_within:
                return {"host": host, "mode": "lost", "reconciled": False,
                        "missing": ["sustained_readings"], "lost_ts": lost_ts}

            missing = []
            # #3180: a returning host's own runners reclaim their leases as
            # soon as they boot, before the sustained-reading window closes.
            # That lease is the host's own executor, not a second one; a move
            # away from the host is refused below (`agent_moved`), as are a
            # fence and an active handoff. Detection already required no live
            # lease at the instant of the loss.
            # An active handoff of any age still owns a destination reservation
            # and may be about to switch; reopening would leave it held. This
            # read is under the same gate lock as `promote_loss` and
            # `recover_source`, so a recovery commits before or after us, never
            # in the middle of the proof.
            active = tx.query(
                "SELECT id, agent FROM host_handoffs WHERE source=%s "
                "AND state NOT IN ('verified','cancelled') ORDER BY id", (host,))
            missing.extend("active_handoff:" + row["agent"] for row in active)
            # A recovery attempt since this loss is the explicit refusal: the
            # source was (or may have been) quiesced and fenced for a move.
            # Explicit reattachment retires that origin, so its completed
            # recovery no longer belongs to this generation's return proof.
            # Do not rely on retained audit events for this durable decision.
            recovered = tx.query(
                "SELECT id, agent FROM host_handoffs WHERE source=%s "
                "AND evidence ? 'source_recovered' AND updated_at >= to_timestamp(%s) "
                "AND EXISTS (SELECT 1 FROM host_lifecycle_agents a "
                "WHERE a.host=host_handoffs.source AND a.agent=host_handoffs.agent "
                "AND a.generation=%s) "
                "ORDER BY id", (host, lost_ts, control["generation"]))
            missing.extend("recovery_attempted:" + row["agent"] for row in recovered)
            # #5887: an origin agent moved away by a journaled `agent move`
            # (#3299) during this generation is not a second executor: the
            # move itself proved the source runner stopped, revoked its lease
            # and refused an open handoff. A move by recovery stays refused
            # (`recovery_attempted`, fence, active handoff above and below).
            origins = tx.query(
                "SELECT r.name, r.host, r.handoff_fenced, "
                "(r.lease_expires_at > clock_timestamp()) AS live, "
                "EXISTS (SELECT 1 FROM host_handoffs h WHERE h.agent=r.name "
                "        AND h.state NOT IN ('verified','cancelled')) AS active_handoff, "
                + _MANUAL_MOVE + " AS moved_by_hand, "
                + _DRAIN_MOVE + " AS drain_moved "
                "FROM host_lifecycle_agents a JOIN agent_registry r ON r.name=a.agent "
                "JOIN host_lifecycle c ON c.host=a.host "
                "WHERE a.host=%s AND a.generation=%s ORDER BY r.name FOR UPDATE OF r",
                (host, control["generation"]))
            # #5869: a manual drain of this generation that has not expired
            # keeps its intent through the loss: the proof returns the host to
            # `draining` (same generation, same `return_at`), never `available`.
            # Detection keeps the generation of a draining host, so only a
            # loss observed while draining has `release_generation` equal to
            # it; an expired window returns as before. A detector of the
            # previous version clears `return_at` but keeps both generations:
            # the drain is restored open-ended, never reopened. The 0507
            # backfill gave a row already lost `release_generation=generation`
            # with `release_state='busy'`; only a drain writes `draining`.
            restore = (control.get("release_generation") == control["generation"]
                       and control.get("release_state") == "draining"
                       and not control.get("automatic")
                       and (control.get("return_ts") is None
                            or float(control["return_ts"]) > now["now_ts"]))
            for row in origins:
                # #5869: an agent the drain itself moved away is not a second
                # executor, whether the drain is restored or the host returns;
                # only `agent_moved` is waived, fence and handoffs still refuse.
                if (row["host"] != host and not row["moved_by_hand"]
                        and not row["drain_moved"]):
                    missing.append("agent_moved:" + row["name"])
                if row["handoff_fenced"]:
                    missing.append("handoff_fenced:" + row["name"])
                if row["active_handoff"]:
                    missing.append("active_handoff:" + row["name"])
            if missing:
                return {"host": host, "mode": "lost", "reconciled": False,
                        "missing": sorted(set(missing)), "lost_ts": lost_ts}

            if restore:
                restored = tx.query(
                    "UPDATE host_lifecycle SET mode='draining',actor=%s, "
                    # #11243: a new epoch ends the previous failure episode.
                    "release_error=NULL,release_error_state=NULL,"
                    "release_error_at=NULL,release_error_since=NULL,"
                    "release_epoch=release_epoch+1,updated_at=clock_timestamp() "
                    "WHERE host=%s AND mode='lost' AND generation=%s "
                    "RETURNING " + _ROW, (actor, host, control["generation"]))
                if not restored:
                    return {"host": host, "mode": "lost", "reconciled": False,
                            "missing": ["not_lost"], "lost_ts": lost_ts}
                # Same effect as an idempotent drain: an elected lease taken
                # back by the returning host is handed over again.
                _release_elected(tx, host)
                evidence = {
                    "generation": control["generation"],
                    "actor": actor,
                    "from": "lost",
                    "to": "draining",
                    "return_ts": control.get("return_ts"),
                    "lost_ts": lost_ts,
                    "first_fresh_ts": times[0],
                    "suffix_start_ts": times[start],
                    "fresh_ts": now["latest_ts"],
                    "readings": len(times) - start,
                    "readings_since_loss": len(times),
                    "coverage_s": covered,
                    "agents": [row["name"] for row in origins],
                    "moved_by_drain": [row["name"] for row in origins
                                       if row["host"] != host and row["drain_moved"]],
                    "live_lease_agents": [row["name"] for row in origins if row["live"]],
                    "checks": ["fresh_reading", "sustained_readings", "no_reading_gap",
                               "agents_home_or_drained", "no_active_handoff",
                               "no_recovery_attempt", "drain_not_expired"],
                }
                tx.execute(
                    "INSERT INTO ameesh_events(type,object,project,data) "
                    "VALUES ('host.reconciled',%s,NULL,%s::jsonb)",
                    ("host:" + host, json.dumps(evidence, sort_keys=True)))
                return {"host": host, "mode": "draining", "reconciled": True,
                        "missing": [], "generation": control["generation"],
                        "evidence": evidence}

            # The origin rows are home and unfenced; `complete_return`'s own
            # predicate is therefore satisfied. Keep the two recorded steps in
            # one transaction so no reader observes `returning` and starts a
            # move back before the host is open.
            returned = tx.query(
                "UPDATE host_lifecycle SET mode='returning',actor=%s,return_at=NULL, "
                # #11243: a new epoch ends the previous failure episode.
                "release_error=NULL,release_error_state=NULL,"
                "release_error_at=NULL,release_error_since=NULL, "
                "release_epoch=release_epoch+1, "
                "updated_at=clock_timestamp() WHERE host=%s AND mode='lost' "
                "RETURNING host", (actor, host))
            if not returned:
                return {"host": host, "mode": "lost", "reconciled": False,
                        "missing": ["not_lost"], "lost_ts": lost_ts}
            completed = tx.query(
                "UPDATE host_lifecycle c SET mode='available',"
                "claims_open=true,release_state='busy',hook_state='busy',"
                "updated_at=clock_timestamp() "
                "WHERE c.host=%s AND c.mode='returning' AND c.ci_resume_epoch IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM ci_vm_transition_lease l WHERE l.singleton AND l.host=c.host) "
                "AND NOT EXISTS ("
                " SELECT 1 FROM host_lifecycle_agents a JOIN agent_registry r ON r.name=a.agent "
                " WHERE a.host=c.host AND a.generation=c.generation AND ((r.host<>c.host "
                " AND NOT " + _MANUAL_MOVE + " AND NOT " + _DRAIN_MOVE + ") OR r.handoff_fenced OR EXISTS (SELECT 1 FROM host_handoffs h WHERE h.agent=r.name "
                " AND h.state NOT IN ('verified','cancelled')))) RETURNING c.host", (host,))
            if not completed:
                raise ValueError("lost host return proof changed during reconciliation")
            _claims_reopened(tx, host, control["generation"], None, "reconcile")
            # #3035: the first reading of the stable suffix is the start of
            # the measured recovery (fresh reading -> first lease taken).
            evidence = {
                "generation": control["generation"],
                "actor": actor,
                "from": "lost",
                "via": "returning",
                "to": "available",
                "lost_ts": lost_ts,
                # The issue measures the outage from the first reading after
                # the loss; the stable suffix is the proof, not that start.
                "first_fresh_ts": times[0],
                "suffix_start_ts": times[start],
                "fresh_ts": now["latest_ts"],
                "readings": len(times) - start,
                "readings_since_loss": len(times),
                "coverage_s": covered,
                "agents": [row["name"] for row in origins],
                # #5887: origin agents that left by a journaled manual move.
                "moved_by_hand": [row["name"] for row in origins
                                  if row["host"] != host and row["moved_by_hand"]],
                "moved_by_drain": [row["name"] for row in origins
                                   if row["host"] != host and row["drain_moved"]],
                # Informational: the returning machine's own runners had
                # already taken their leases back; they are not a refusal.
                "live_lease_agents": [row["name"] for row in origins if row["live"]],
                "checks": ["fresh_reading", "sustained_readings", "no_reading_gap",
                           "agents_home", "no_active_handoff", "no_recovery_attempt"],
            }
            tx.execute(
                "INSERT INTO ameesh_events(type,object,project,data) "
                "VALUES ('host.reconciled',%s,NULL,%s::jsonb)",
                ("host:" + host, json.dumps(evidence, sort_keys=True)))
            return {"host": host, "mode": "available", "reconciled": True,
                    "missing": [], "generation": control["generation"],
                    "evidence": evidence}

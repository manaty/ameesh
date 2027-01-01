# SPDX-License-Identifier: AGPL-3.0-only
"""#5925: operator adapter journal, fenced by native lifecycle generations."""
import math
from .hosts import Hosts
from .host_lifecycle import HostLifecycle, WITHDRAWN_RETURN_RESULT


#: #8459: the bounded external call of a tick runs under this idle-in-
#: transaction bound. The enrollment of `standby_timeout_s` derives its own
#: maximum from it, with a margin for the queries that already ran.
IDLE_IN_TRANSACTION_S = 120


class GateBusy(Exception):
    """The host gate is held by another transaction."""


# #11676: a measured wake whose interval spans a later stop was measured from an
# abandoned power-on (ci-1: power-on 14:01Z, stop 17:21Z, "wake" 14 039 s). It is
# not a wake: readers fall back to the enrolled delay until the next measure.
VALID_WAKE_DELAY = ("CASE WHEN wake_measured_for IS NOT NULL AND off_since IS NOT NULL "
                    "AND off_since > wake_measured_for AND off_since < wake_measured_for"
                    "+make_interval(secs=>wake_delay_s::float8) THEN NULL ELSE wake_delay_s END")


class Queue:
    def ci_boot_evidence(self, host, repo):
        from ... import storage
        return storage.of(self.db).ci.ci_boot_evidence(host, repo)

    def observations(self):
        """Last provider observation and its uninterrupted observed interval.

        `poweron_ts`/`wake_measured_ts` gardent l'heure de réveil décorrélée
        de la continuité d'observation (`on_ts`, réinitialisée après une
        coupure du worker, #10578).
        """
        return self.db.query("SELECT host,provider_state,"
                             "extract(epoch from on_since)::float8 AS on_ts,"
                             "extract(epoch from off_since)::float8 AS off_ts,"
                             "extract(epoch from poweron_at)::float8 AS poweron_ts,"
                             "extract(epoch from wake_measured_for)::float8 AS wake_measured_ts,"
                             "extract(epoch from updated_at)::float8 AS seen_ts "
                             "FROM vm_adapter_observations")

    def __init__(self, db):
        self.db = db

    def control(self, host):
        return HostLifecycle(self.db).get(host)

    def now(self):
        return float(self.db.query(
            'SELECT extract(epoch FROM clock_timestamp())::float8 AS now_ts')[0]['now_ts'])

    def worker_lock(self, host):
        return self.db.query(
            'SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok',
            ('vm-adapter:' + host,))[0]['ok']

    def ci_transition_acquire(self, host, ttl_s, proof_after=None):
        """Claim the shared CI transition slot, returning its fencing epoch.

        An expired slot is deliberately not stolen. Its previous VM must be
        reconciled first: expiry does not cancel an in-flight remote command.
        The caller commits this claim before any remote side effect.
        """
        if (not isinstance(host, str) or not host or type(ttl_s) is not int or ttl_s < 1
                or (proof_after is not None and (isinstance(proof_after, bool)
                    or not isinstance(proof_after, (int, float)) or not math.isfinite(proof_after)
                    or proof_after <= 0))):
            raise ValueError('invalid CI transition lease')
        # Return intent takes the same host gate before touching the slot.
        # This also orders a return that arrives just before acquisition,
        # when the slot does not yet name this host.
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            control = tx.query(
                "SELECT mode,claims_open,return_requested_at,ci_resume_epoch FROM host_lifecycle WHERE host=%s", (host,))
            if control and (control[0]['claims_open'] or control[0]['mode'] != 'draining'
                            or control[0]['return_requested_at'] is not None
                            or control[0]['ci_resume_epoch'] is not None):
                return None
            rows = tx.query(
                "UPDATE ci_vm_transition_lease SET host=%s,epoch=epoch+1,"
                "expires_at=clock_timestamp()+make_interval(secs=>%s),"
                "phase='draining',proof_after=to_timestamp(%s),return_requested=false,"
                "return_requested_ci=false,updated_at=clock_timestamp() "
                "WHERE singleton AND host IS NULL AND phase='idle' RETURNING epoch", (host, ttl_s, proof_after))
            return rows[0]['epoch'] if rows else None

    def ci_transition_renew(self, host, epoch, ttl_s):
        """Renew only the still-current, unexpired epoch."""
        if (not isinstance(host, str) or not host or type(epoch) is not int
                or epoch < 1 or type(ttl_s) is not int or ttl_s < 1):
            raise ValueError('invalid CI transition lease')
        return bool(self.db.query(
            "UPDATE ci_vm_transition_lease SET "
            "expires_at=clock_timestamp()+make_interval(secs=>%s) "
            "WHERE singleton AND host=%s AND epoch=%s "
            "AND expires_at>clock_timestamp() RETURNING epoch",
            (ttl_s, host, epoch)))

    def ci_transition_release(self, host, epoch):
        """Release after the caller has proved halt or completed resume.

        Release of an expired epoch is allowed only after that same proof;
        callers must not equate expiration with remote completion.
        """
        if not isinstance(host, str) or not host or type(epoch) is not int or epoch < 1:
            raise ValueError('invalid CI transition lease')
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            slot = tx.query("SELECT phase,return_requested FROM ci_vm_transition_lease "
                            "WHERE singleton AND host=%s AND epoch=%s FOR UPDATE", (host, epoch))
            if not slot or slot[0]['phase'] not in ('idle', 'halted') or (
                    slot[0]['phase'] == 'halted' and slot[0]['return_requested']):
                return False
            if slot[0]['phase'] == 'halted':
                rows = tx.query(
                    "INSERT INTO host_lifecycle(host,mode,actor,claims_open,ci_resume_epoch) "
                    "VALUES (%s,'lost','vm-adapter',false,%s) ON CONFLICT(host) DO UPDATE "
                    "SET ci_resume_epoch=excluded.ci_resume_epoch "
                    "WHERE host_lifecycle.ci_resume_epoch IS NULL RETURNING host", (host, epoch))
                if not rows:
                    return False
            tx.execute("UPDATE ci_vm_transition_lease SET host=NULL,expires_at=NULL,phase='idle',proof_after=NULL,"
                       "return_requested=false,return_requested_ci=false,"
                       "updated_at=clock_timestamp() WHERE singleton")
            return True

    def ci_transition_current(self):
        """Read the slot, including expired holders needing reconciliation."""
        return self.db.query(
            "SELECT host,epoch,phase,resume_epoch,return_requested,updated_at,expires_at,"
            "extract(epoch from proof_after)::float8 AS proof_after,"
            "expires_at>clock_timestamp() AS valid "
            "FROM ci_vm_transition_lease WHERE singleton")[0]

    def ci_transition_phase(self, host, epoch, expected, target):
        """CAS a legal phase; the caller commits before any remote effect."""
        allowed = {('draining', 'resuming'),
                   ('halt_authorized', 'halted'), ('halt_authorized', 'resuming'),
                   ('halted', 'resuming'),
                   ('resuming', 'idle')}
        if (not isinstance(host, str) or not host or type(epoch) is not int
                or epoch < 1 or (expected, target) not in allowed):
            raise ValueError('invalid CI transition phase change')
        if (expected, target) == ('resuming', 'idle'):
            with self.db.transaction() as tx:
                rows = tx.query(
                    "UPDATE ci_vm_transition_lease SET phase='idle',updated_at=clock_timestamp() "
                    "WHERE singleton AND host=%s AND epoch=%s AND phase='resuming' RETURNING epoch",
                    (host, epoch))
                if rows:
                    # The remote resume fenced this epoch. If halt was never
                    # sent, no post-halt inspection can remain outstanding.
                    tx.execute("UPDATE ci_vm_loss_inspection SET state='closed' "
                               "WHERE epoch=%s AND host=%s AND state='open' "
                               "AND halt_started_at IS NULL", (epoch, host))
                return bool(rows)
        return bool(self.db.query(
            "UPDATE ci_vm_transition_lease SET phase=%s,updated_at=clock_timestamp() "
            "WHERE singleton AND host=%s AND epoch=%s AND phase=%s RETURNING epoch",
            (target, host, epoch, expected)))

    def ci_transition_authorize(self, host, epoch, repo, candidates, timeout_s, *, validate=None):
        """Commit the halt CAS and its durable inspection obligation together."""
        import json
        import re
        if (not isinstance(host, str) or not host or type(epoch) is not int or epoch < 1
                or not isinstance(repo, str)
                or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
                or not isinstance(candidates, list)
                or type(timeout_s) is not int or timeout_s < 1):
            raise ValueError('invalid CI inspection obligation')
        # Candidate evidence is frozen as JSON; the inspection reader validates
        # its individual records again before accepting a terminal result.
        try:
            evidence = json.dumps(candidates, allow_nan=False, separators=(',', ':'))
        except (TypeError, ValueError):
            raise ValueError('invalid CI inspection evidence') from None
        with self.db.transaction() as tx:
            # Reservation inserts take this row lock in their trigger. Check
            # the pre-read journal only after acquiring the same lock.
            tx.query('SELECT singleton FROM ci_vm_transition_lease WHERE singleton FOR UPDATE')
            if validate is not None and not validate(tx):
                return False
            rows = tx.query(
                "UPDATE ci_vm_transition_lease SET phase='halt_authorized',updated_at=clock_timestamp() "
                "WHERE singleton AND host=%s AND epoch=%s AND phase='draining' "
                "AND NOT return_requested AND expires_at>clock_timestamp() RETURNING epoch",
                (host, epoch))
            if not rows:
                return False
            tx.execute(
                "INSERT INTO ci_vm_loss_inspection(epoch,host,repo,candidates,state,timeout_s) "
                "VALUES (%s,%s,%s,%s::jsonb,%s,%s)",
                (epoch, host, repo, evidence, 'open' if candidates else 'closed', timeout_s))
        return True

    def ci_inspection_halt_started(self, host, epoch):
        """Record halt intent and set the deadline once before sending it."""
        return bool(self.db.query(
            "UPDATE ci_vm_loss_inspection SET halt_started_at=coalesce(halt_started_at,clock_timestamp()), "
            "deadline_at=coalesce(deadline_at,clock_timestamp()+make_interval(secs=>timeout_s)) "
            "WHERE host=%s AND epoch=%s RETURNING epoch",
            (host, epoch)))

    def ci_inspection_due(self):
        return self.db.query(
            "SELECT epoch,host,repo,candidates,state,scans,authorized_at,deadline_at "
            "FROM ci_vm_loss_inspection WHERE state='open' AND halt_started_at IS NOT NULL "
            "AND next_scan_at<=clock_timestamp() ORDER BY next_scan_at,epoch")

    def ci_resume_debts(self, host):
        """List fences that still need remote recovery after a VM return."""
        return self.db.query(
            "SELECT ci_resume_epoch AS epoch FROM host_lifecycle "
            "WHERE host=%s AND ci_resume_epoch IS NOT NULL", (host,))

    def ci_resume_acquire(self, host, resume_epoch, ttl_s):
        """Reserve guard epoch G for debt E after provider running is proved."""
        if (not isinstance(host, str) or not host or type(resume_epoch) is not int
                or resume_epoch < 1 or type(ttl_s) is not int or ttl_s < 1):
            raise ValueError('invalid CI recovery reservation')
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            debt = tx.query("SELECT ci_resume_epoch FROM host_lifecycle WHERE host=%s FOR UPDATE", (host,))
            if not debt or debt[0]['ci_resume_epoch'] != resume_epoch:
                return None
            rows = tx.query(
                "UPDATE ci_vm_transition_lease SET host=%s,epoch=epoch+1,phase='recovering',proof_after=NULL,"
                "resume_epoch=%s,return_requested=false,return_requested_ci=false,"
                "expires_at=clock_timestamp()+make_interval(secs=>%s),"
                "updated_at=clock_timestamp() WHERE singleton AND host IS NULL AND phase='idle' RETURNING epoch",
                (host, resume_epoch, ttl_s))
            return rows[0]['epoch'] if rows else None

    def ci_resume_complete(self, host, guard_epoch, resume_epoch):
        """Clear E and release G atomically after remote and runner proofs."""
        if (not isinstance(host, str) or not host or type(guard_epoch) is not int
                or guard_epoch < 1 or type(resume_epoch) is not int or resume_epoch < 1):
            raise ValueError('invalid CI recovery completion')
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, host)
            debt = tx.query("SELECT ci_resume_epoch FROM host_lifecycle WHERE host=%s FOR UPDATE", (host,))
            if not debt or debt[0]['ci_resume_epoch'] != resume_epoch:
                return False
            rows = tx.query("UPDATE ci_vm_transition_lease SET host=NULL,phase='idle',resume_epoch=NULL,"
                            "expires_at=NULL,return_requested=false,return_requested_ci=false,"
                            "updated_at=clock_timestamp() "
                            "WHERE singleton AND host=%s AND epoch=%s AND resume_epoch=%s "
                            "AND phase='recovering' RETURNING epoch", (host, guard_epoch, resume_epoch))
            if not rows:
                return False
            tx.execute("UPDATE host_lifecycle SET ci_resume_epoch=NULL WHERE host=%s AND ci_resume_epoch=%s",
                       (host, resume_epoch))
            return True

    def ci_inspection_complete_scan(self, epoch, scans, state):
        """CAS one observation so concurrent workers cannot skip the backoff."""
        if (type(epoch) is not int or epoch < 1 or type(scans) is not int or scans < 0
                or state not in ('open', 'closed', 'indeterminate')):
            raise ValueError('invalid CI inspection result')
        rows = self.db.query(
            "UPDATE ci_vm_loss_inspection SET state=CASE WHEN clock_timestamp()>=deadline_at "
            "THEN 'indeterminate' ELSE %s END,scans=scans+1, "
            "next_scan_at=clock_timestamp()+make_interval(secs=> "
            "CASE scans WHEN 0 THEN 60 WHEN 1 THEN 120 WHEN 2 THEN 300 ELSE 600 END) "
            "WHERE epoch=%s AND scans=%s AND state='open' RETURNING state",
            (state, epoch, scans))
        return rows[0]['state'] if rows else None

    def ci_inspection_record_loss(self, epoch, host, event):
        """Never enqueue a late result after its obligation's deadline."""
        if not isinstance(event, dict) or not isinstance(event.get('repo'), str):
            raise ValueError('invalid CI runner loss')
        with self.db.transaction() as tx:
            rows = tx.query(
                "SELECT epoch FROM ci_vm_loss_inspection WHERE epoch=%s AND host=%s "
                "AND repo=%s AND state='open' AND deadline_at>clock_timestamp() FOR UPDATE",
                (epoch, host, event['repo']))
            if not rows:
                return False
            Queue(tx).ci_runner_loss_emit(host, event)
            return True

    def ci_transition_request_return(self, host):
        """Serialize return intent with halt authorization on the slot row."""
        if not isinstance(host, str) or not host:
            raise ValueError('invalid CI host')
        return bool(self.db.query(
            "UPDATE ci_vm_transition_lease SET return_requested=true,"
            "return_requested_ci=true,updated_at=clock_timestamp() "
            "WHERE singleton AND host=%s RETURNING epoch", (host,)))

    def ci_runner_loss_emit(self, host, event):
        """Record one named loss idempotently; never invoke GitHub here."""
        import re
        if (not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', host)
                or not isinstance(event, dict)
                or set(event) != {'repo', 'run_id', 'run_attempt', 'head_sha', 'job_id', 'runner_name', 'criterion'}
                or not isinstance(event['repo'], str)
                or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', event['repo'])
                or type(event['run_id']) is not int or event['run_id'] < 1
                or type(event['run_attempt']) is not int or event['run_attempt'] < 1
                or not isinstance(event['head_sha'], str)
                or not re.fullmatch(r'[0-9a-f]{40}', event['head_sha'])
                or type(event['job_id']) is not int or event['job_id'] < 1
                or not isinstance(event['runner_name'], str)
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', event['runner_name'])
                or event['criterion'] not in ('lost communication with the server',
                                               'received a shutdown signal',
                                               'annotations unreadable', 'no completed step')):
            raise ValueError('invalid CI runner loss')
        return bool(self.db.query(
            'INSERT INTO ci_vm_runner_loss(repo,run_id,run_attempt,head_sha,job_id,host,runner_name,criterion) '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING job_id',
            (event['repo'], event['run_id'], event['run_attempt'], event['head_sha'], event['job_id'], host,
             event['runner_name'], event['criterion'])))

    def lock(self, host, *, try_gate=False):
        # Bounded external I/O is performed under this gate: a new generation
        # cannot reopen claims between the final check and a provider action.
        # #8459: the enrollment's standby bound is derived from this value.
        self.db.execute("SET LOCAL idle_in_transaction_session_timeout='%ds'"
                        % IDLE_IN_TRANSACTION_S)
        if try_gate:
            acquired = self.db.query(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                ("host-gate:" + host,))[0]["ok"]
            if not acquired:
                raise GateBusy()
        else:
            Hosts._lock_gate(self.db, host)
        # Native transition attempts and return intents also update this row
        # directly. Fence them through the bounded provider action as well.
        rows = self.db.query('SELECT return_probe FROM host_lifecycle WHERE host=%s FOR UPDATE',
                             (host,))
        control = self.control(host)
        if control and rows:
            control['return_probe'] = rows[0]['return_probe']
        return control

    def return_probe(self, host):
        rows = self.db.query('SELECT return_probe FROM host_lifecycle WHERE host=%s', (host,))
        return rows[0]['return_probe'] if rows else None

    def admit_probe(self, request, probe):
        """#6017: closed return naming the one identity the health turn runs.

        draining -> returning without opening claims: the claim predicate then
        admits `probe` alone (0552). Same generation/epoch, so the queued busy
        request stays current. #6073: the request journals the admission, the
        start of the health deadline."""
        admitted = bool(self.db.query(
            "UPDATE host_lifecycle SET mode='returning',return_probe=%s,"
            "updated_at=clock_timestamp() WHERE host=%s AND generation=%s "
            "AND release_epoch=%s AND mode IN ('draining','returning') "
            "AND NOT claims_open RETURNING host",
            (probe, request['host'], request['generation'], request['release_epoch'])))
        if admitted:
            self.finish(request, 'pending', 'probe admitted')
        return admitted

    def result_since(self, request, result):
        """#6073: epoch at which this pending request entered `result`, or None.

        A phase deadline (`<phase>_deadline_s` in the enrollment) counts from
        the `finish(request, 'pending', <phase marker>)` that opened it; any
        later marker, a completion or a new generation/epoch (a new row)
        ends it. Health uses 'probe admitted'."""
        rows = self.db.query(
            "SELECT extract(epoch FROM updated_at)::float8 AS ts FROM vm_adapter_requests "
            "WHERE host=%s AND generation=%s AND release_epoch=%s AND state=%s "
            "AND status='pending' AND result=%s",
            (request['host'], request['generation'], request['release_epoch'],
             request['state'], result))
        return rows[0]['ts'] if rows else None

    def refuse_probe(self, request):
        """#6017: failed health: back to draining, probe cleared, never lost."""
        refused = bool(self.db.query(
            "UPDATE host_lifecycle SET mode='draining',return_probe=NULL,"
            "updated_at=clock_timestamp() WHERE host=%s AND generation=%s "
            "AND release_epoch=%s AND mode='returning' AND NOT claims_open "
            "AND return_probe IS NOT NULL RETURNING host",
            (request['host'], request['generation'], request['release_epoch'])))
        if refused:
            self.finish(request, 'pending', 'health refused')
        return refused

    def request(self, host, generation, epoch, state):
        rows = self.db.query("""
            INSERT INTO vm_adapter_requests(host,generation,release_epoch,state)
            SELECT host,generation,release_epoch,%s FROM host_lifecycle
             WHERE host=%s AND generation=%s AND release_epoch=%s
               AND mode IN ('draining','returning') AND NOT claims_open
            ON CONFLICT(host,generation,release_epoch,state) DO UPDATE
               SET host=excluded.host,
                   -- #10765 : seul le `busy` soldé par le retrait d'un retour
                   -- automatique sans cause est réarmable dans la même vague
                   -- quand du travail revient ; `done` reste terminal et les
                   -- autres obsolètes ne repoussent pas leur date.
                   status=CASE WHEN vm_adapter_requests.state='busy'
                               AND vm_adapter_requests.status='obsolete'
                               AND vm_adapter_requests.result=%s
                               THEN 'pending'
                               ELSE vm_adapter_requests.status END,
                   result=CASE WHEN vm_adapter_requests.state='busy'
                               AND vm_adapter_requests.status='obsolete'
                               AND vm_adapter_requests.result=%s
                               THEN NULL ELSE vm_adapter_requests.result END,
                   created_at=CASE WHEN vm_adapter_requests.state='busy'
                               AND vm_adapter_requests.status='obsolete'
                               AND vm_adapter_requests.result=%s
                               THEN clock_timestamp()
                               ELSE vm_adapter_requests.created_at END,
                   updated_at=CASE WHEN vm_adapter_requests.state='busy'
                               AND vm_adapter_requests.status='obsolete'
                               AND vm_adapter_requests.result=%s
                               THEN clock_timestamp()
                               ELSE vm_adapter_requests.updated_at END
            RETURNING status,extract(epoch FROM created_at)::float8 AS created_ts
        """, (state, host, generation, epoch, WITHDRAWN_RETURN_RESULT,
              WITHDRAWN_RETURN_RESULT, WITHDRAWN_RETURN_RESULT,
              WITHDRAWN_RETURN_RESULT))
        if not rows:
            return 'obsolete'
        if state == 'busy':
            # #10661: a newer busy of the same generation/epoch supersedes the
            # stop request the worker has not reached yet. Left pending, the
            # stop row would outlive the return (AG1: idle-drained stayed
            # pending 5 h 30 under a later busy of the same generation/epoch).
            self.supersede_stops(host, generation, epoch,
                                 before_ts=rows[0]['created_ts'])
        return rows[0]['status']

    def supersede_stops(self, host, generation, epoch, *, before_ts=None):
        """Settle pending stop requests a newer busy of this wave owns.

        #10661: a stop that has not reached a halt phase becomes `obsolete`
        with the named reason `newer busy supersedes stop`. A halt that may
        already be running (#6079/#9921) keeps its pending marker while the
        provider transitions; the return path converts it to
        `HALT_SUPERSEDED` once the gate reopens."""
        from ... import staging_watch
        halt_markers = sorted(staging_watch.HALT_MAY_RUN)
        clause = ''
        params = [host, generation, epoch, halt_markers]
        if before_ts is not None:
            clause = ' AND v.created_at <= to_timestamp(%s)'
            params.append(float(before_ts))
        self.db.execute(
            "UPDATE vm_adapter_requests v SET status='obsolete',"
            "result='newer busy supersedes stop',"
            "updated_at=clock_timestamp() "
            "WHERE v.host=%s AND v.generation=%s AND v.release_epoch=%s"
            " AND v.status='pending' AND v.state='idle-drained'"
            " AND NOT (coalesce(v.result,'') = any(%s))" + clause,
            tuple(params))

    def status(self, host, generation, epoch, state):
        rows = self.db.query('SELECT status FROM vm_adapter_requests WHERE host=%s '
                             'AND generation=%s AND release_epoch=%s AND state=%s',
                             (host, generation, epoch, state))
        return rows[0]['status'] if rows else None

    def powering(self, host):
        """#9984: a power-on is committed, in flight or unconfirmed for `host`.

        `started` commits `poweron_at` with the wake intent, in the tick's
        transaction that ends before the provider command (#51971); `healthy`
        clears it once the host answers. The durable marker is doubt, never the
        proof of an off host."""
        rows = self.db.query(
            "SELECT 1 AS ok FROM vm_adapter_observations "
            "WHERE host=%s AND poweron_at IS NOT NULL", (host,))
        return bool(rows)

    def poweron(self, host):
        """#10423: the committed power-on of `host` and its last measured
        wake delay, `{'poweron_ts', 'wake_delay_s'}`, or None without one."""
        rows = self.db.query(
            "SELECT extract(epoch FROM poweron_at)::float8 AS poweron_ts,"
            "wake_delay_s FROM vm_adapter_observations "
            "WHERE host=%s AND poweron_at IS NOT NULL", (host,))
        return rows[0] if rows else None

    def stopped_since_done(self, host, generation, epoch, *, max_age_s):
        """#10374: release epoch of the settled stop that still holds, or None.

        A draining request of a new release epoch on a host already stopped
        must not erase the stop proof of the previous epoch. The proof holds
        only for the latest `idle-drained` `done` request of the same
        generation and of an epoch not after `epoch`, while the provider
        observation is fresh (`max_age_s`), reads `stopped`, has stayed
        stopped since that stop and carries no power-on intent. The worker
        writes the stop `done` in the tick that has just observed `stopped`
        (`observe` then `complete`, one transaction), so a continuous stop has
        `off_since` no later than the stop's `updated_at`, without margin; a
        wake then a new stop moves `off_since` after it (B ameesh-cx2).
        Anything else is doubt."""
        rows = self.db.query(
            "SELECT r.release_epoch FROM vm_adapter_requests r "
            "JOIN vm_adapter_observations o ON o.host=r.host "
            "WHERE r.host=%s AND r.generation=%s AND r.release_epoch<=%s "
            "AND r.state='idle-drained' AND r.status='done' "
            "AND o.provider_state='stopped' AND o.poweron_at IS NULL "
            "AND o.off_since IS NOT NULL "
            "AND o.updated_at >= clock_timestamp()-make_interval(secs=>%s) "
            "AND o.off_since <= r.updated_at "
            "AND NOT EXISTS (SELECT 1 FROM vm_adapter_requests n "
            "  WHERE n.host=r.host AND n.generation=r.generation "
            "  AND n.state='idle-drained' AND n.status='done' "
            "  AND n.release_epoch>r.release_epoch AND n.release_epoch<=%s) "
            "ORDER BY r.release_epoch DESC LIMIT 1",
            (host, generation, epoch, float(max_age_s), epoch))
        return rows[0]['release_epoch'] if rows else None

    def stop_intent(self, request):
        # Durable BEFORE the external shutdown: native loss detection already
        # recognizes an idle-drained attempt as intentionally unavailable.
        self.db.execute("UPDATE host_lifecycle SET hook_attempt_at=clock_timestamp(),"
                        "hook_attempt_state='idle-drained',hook_attempt_generation=generation,"
                        "hook_attempt_epoch=release_epoch WHERE host=%s AND generation=%s "
                        "AND release_epoch=%s AND NOT claims_open",
                        (request['host'], request['generation'], request['release_epoch']))
        self.finish(request, 'pending', 'poweroff intent')

    def refresh_stop_intent(self, host):
        self.db.execute("UPDATE host_lifecycle SET hook_attempt_at=clock_timestamp() "
                        "WHERE host=%s AND hook_attempt_state='idle-drained'", (host,))

    def touch(self, request):
        """#6074: a provider transition still progressing (archive of a local
        volume): refresh the row without changing its marker."""
        self.db.execute("UPDATE vm_adapter_requests SET updated_at=clock_timestamp() "
                        "WHERE host=%s AND generation=%s AND release_epoch=%s AND state=%s "
                        "AND status='pending'",
                        (request['host'], request['generation'], request['release_epoch'],
                         request['state']))

    def complete(self, request, result):
        self.finish(request, 'done', result)
        if request.get('state') == 'busy':
            # #10661: the completed newer busy still supersedes the older stop
            # row of this wave (rows written before this worker).
            self.supersede_stops(request['host'], request['generation'],
                                 request['release_epoch'],
                                 before_ts=request.get('created_ts'))
        # Async completion must not depend on a scanner retry inside the
        # drain timeout (billing hysteresis can be longer than that timeout).
        HostLifecycle(self.db).finish_transition(
            request['host'], request['generation'], request['state'],
            release_epoch=request['release_epoch'], actor='vm-adapter',
            detail={'adapter': 'scaleway', 'result': result})

    def pending(self, host):
        return self.db.query("SELECT *,extract(epoch FROM created_at)::float8 "
                             "AS created_ts FROM vm_adapter_requests WHERE host=%s "
                             "AND status='pending' ORDER BY "
                             "CASE state WHEN 'busy' THEN 0 WHEN 'draining' THEN 1 ELSE 2 END, "
                             "created_at LIMIT 1", (host,))

    def pending_all(self, host):
        """#5932: every queued request of a host, for the wait/stall alerts.

        Epochs are extracted so the alert pass can age a durable poweroff
        intent and spot an intent whose generation/epoch no longer matches
        the live control (the worker has not reconciled it)."""
        return self.db.query(
            "SELECT host,generation,release_epoch,state,status,result,"
            "extract(epoch from created_at)::float8 AS created_ts,"
            "extract(epoch from updated_at)::float8 AS updated_ts "
            "FROM vm_adapter_requests WHERE host=%s AND status='pending' "
            "ORDER BY created_at,state", (host,))

    def worker_seen(self, host):
        """#5932: epoch of the last worker tick for a host, or None.

        `observe` updates this row on every operator tick, so a stale value is
        the evidence that the worker stopped progressing."""
        rows = self.db.query(
            "SELECT extract(epoch from updated_at)::float8 AS seen_ts "
            "FROM vm_adapter_observations WHERE host=%s", (host,))
        return rows[0]["seen_ts"] if rows else None

    def observation(self, host, *, max_age_s=None):
        """#10382: last provider observation of a host, or None.

        `on_ts` is the start of the uninterrupted observed run and `min_on_s`
        the enrolled power-on hysteresis the worker publishes with it.
        `max_age_s` bounds the reading's freshness: past it the stored values
        no longer prove the worker is alive (stopped worker, failed provider
        read), as `provider_state` already says (#9640)."""
        if max_age_s is None:
            rows = self.db.query(
                "SELECT provider_state,extract(epoch from on_since)::float8 AS on_ts,"
                "extract(epoch from off_since)::float8 AS off_ts,min_on_s,"
                "extract(epoch from updated_at)::float8 AS seen_ts "
                "FROM vm_adapter_observations WHERE host=%s", (host,))
        else:
            rows = self.db.query(
                "SELECT provider_state,extract(epoch from on_since)::float8 AS on_ts,"
                "extract(epoch from off_since)::float8 AS off_ts,min_on_s,"
                "extract(epoch from updated_at)::float8 AS seen_ts "
                "FROM vm_adapter_observations WHERE host=%s "
                "AND updated_at >= clock_timestamp()-make_interval(secs=>%s)",
                (host, float(max_age_s)))
        return rows[0] if rows else None

    def provider_state(self, host, *, max_age_s=None):
        """#6074: provider state of the last worker tick, or None.

        #9640: `max_age_s` borne la fraîcheur de cette lecture. Le worker VM
        observe l'hôte à chaque tick du timer (30 s) tant qu'il est sous
        release ; au-delà de la borne, la valeur conservée n'est plus une
        lecture (worker arrêté, lecture fournisseur en échec) et None le dit,
        comme une observation absente. Sans borne (défaut), le dernier état
        reste rendu tel quel : les alertes de l'adaptateur le lisent ainsi."""
        observation = self.observation(host, max_age_s=max_age_s)
        return observation['provider_state'] if observation else None

    def finish(self, request, status, result):
        self.db.execute("UPDATE vm_adapter_requests SET status=%s,result=%s,"
                        "updated_at=clock_timestamp() WHERE host=%s AND generation=%s "
                        "AND release_epoch=%s AND state=%s",
                        (status, result, request['host'], request['generation'],
                         request['release_epoch'], request['state']))

    def ci_halt_marker(self, request, epoch, expected, target):
        """Advance the stop journal only while the same fenced drain is current."""
        if (expected, target) not in (('poweroff intent', 'halt intent'),
                                      ('halt intent', 'halt sent')):
            raise ValueError('invalid CI halt marker')
        with self.db.transaction() as tx:
            Hosts._lock_gate(tx, request['host'])
            return bool(tx.query(
                "UPDATE vm_adapter_requests r SET result=%s,updated_at=clock_timestamp() "
                "FROM host_lifecycle h, ci_vm_transition_lease l "
                "WHERE r.host=%s AND r.generation=%s AND r.release_epoch=%s "
                "AND r.state='idle-drained' AND r.status='pending' AND r.result=%s "
                "AND h.host=r.host AND h.generation=r.generation AND h.release_epoch=r.release_epoch "
                "AND h.mode='draining' AND h.hook_state='draining' AND NOT h.claims_open "
                "AND h.return_requested_at IS NULL "
                "AND l.singleton AND l.host=r.host AND l.epoch=%s AND NOT l.return_requested "
                "AND (%s OR l.expires_at>clock_timestamp()) AND l.phase=%s RETURNING r.host",
                (target, request['host'], request['generation'], request['release_epoch'], expected,
                 epoch, target == 'halt sent',
                 'draining' if target == 'halt intent' else 'halt_authorized')))

    def observed_wake_delay(self, host):
        rows = self.db.query("SELECT " + VALID_WAKE_DELAY + " AS wake_delay_s "
                             "FROM vm_adapter_observations WHERE host=%s", (host,))
        return rows[0]['wake_delay_s'] if rows else None

    def short_drain(self, host, generation, epoch):
        rows = self.db.query("SELECT result,extract(epoch from updated_at)::float8 AS updated_ts "
                             "FROM vm_adapter_requests WHERE host=%s AND generation=%s "
                             "AND release_epoch=%s AND state='draining' "
                             "AND result LIKE 'drain too short for halt: needs %% s'",
                             (host, generation, epoch))
        return rows[0] if rows else None

    def observe(self, host, state, max_gap_s, min_on_s=None, repo=None):
        """Record a reading and reconcile only proven CI continuity."""
        with self.db.transaction() as tx:
            q = Queue(tx)
            # Also serialize first observations, for which there is no row to lock.
            tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0)) AS locked",
                     ('vm-observation:' + host,))
            rows = tx.query("""
                SELECT provider_state, extract(epoch FROM on_since)::float8 AS on_ts,
                  extract(epoch FROM updated_at)::float8 AS seen_ts,
                  boot_evidence_repo, boot_evidence_id,
                  extract(epoch FROM boot_evidence_sampled_at)::float8 AS boot_ts,
                  extract(epoch FROM boot_evidence_on_since)::float8 AS boot_on_ts,
                  gap_repo, gap_boot_id,
                  extract(epoch FROM gap_previous_on_since)::float8 AS gap_on_ts,
                  extract(epoch FROM gap_ended_at)::float8 AS gap_end_ts,
                  extract(epoch FROM gap_reset_on_since)::float8 AS gap_reset_ts
                FROM vm_adapter_observations WHERE host=%s FOR UPDATE
            """, (host,))
            old = rows[0] if rows else None
            now = q.now()
            evidence = q.ci_boot_evidence(host, repo) if repo and state == 'running' else None
            result = q._observe_raw(host, state, max_gap_s, min_on_s)
            same_repo = lambda a, b: bool(a and b and a.lower() == b.lower())
            gap = (old and old['provider_state'] == 'running' and state == 'running'
                   and old['on_ts'] != result['on_ts'])
            if gap:
                valid = (old['gap_end_ts'] is None and old['on_ts'] is not None
                         and old['boot_on_ts'] == old['on_ts'] and old['boot_ts'] is not None
                         and old['boot_ts'] <= old['seen_ts'] - 300
                         and old['boot_evidence_id']
                         and evidence and evidence['boot_id'] == old['boot_evidence_id']
                         and same_repo(old['boot_evidence_repo'], repo))
                tx.execute("""UPDATE vm_adapter_observations SET
                    gap_previous_on_since=to_timestamp(%s), gap_ended_at=on_since,
                    gap_boot_id=%s, gap_repo=%s, gap_reset_on_since=on_since,
                    boot_evidence_repo=NULL, boot_evidence_id=NULL,
                    boot_evidence_sampled_at=NULL, boot_evidence_on_since=NULL
                    WHERE host=%s""", (old['on_ts'] if valid else None,
                    old['boot_evidence_id'] if valid else None, repo if valid else None, host))
                if not valid:
                    tx.execute("UPDATE vm_adapter_observations SET gap_ended_at=NULL, "
                               "gap_reset_on_since=NULL WHERE host=%s", (host,))
            elif (state == 'running' and old and old['gap_end_ts'] is not None
                  and old['provider_state'] == 'running'
                  and old['on_ts'] == old['gap_reset_ts']
                  and same_repo(old['gap_repo'], repo)):
                if evidence and evidence['sampled_ts'] >= old['gap_end_ts'] + 300:
                    if evidence['boot_id'] == old['gap_boot_id']:
                        tx.execute("UPDATE vm_adapter_observations SET on_since=gap_previous_on_since "
                                   "WHERE host=%s", (host,))
                        result['on_ts'] = old['gap_on_ts']
                    self._clear_gap(tx, host)
            else:
                self._clear_gap(tx, host)
            if (state == 'running' and evidence and result['on_ts'] is not None
                    and evidence['sampled_ts'] >= result['on_ts'] + 300
                    and evidence['sampled_ts'] <= now - 300):
                tx.execute("""UPDATE vm_adapter_observations SET boot_evidence_repo=%s,
                    boot_evidence_id=%s, boot_evidence_sampled_at=to_timestamp(%s),
                    boot_evidence_on_since=on_since WHERE host=%s AND gap_ended_at IS NULL""",
                    (repo, evidence['boot_id'], evidence['sampled_ts'], host))
            if state != 'running':
                tx.execute("""UPDATE vm_adapter_observations SET boot_evidence_repo=NULL,
                    boot_evidence_id=NULL, boot_evidence_sampled_at=NULL,
                    boot_evidence_on_since=NULL WHERE host=%s""", (host,))
            return result

    @staticmethod
    def _clear_gap(tx, host):
        tx.execute("""UPDATE vm_adapter_observations SET gap_previous_on_since=NULL,
            gap_ended_at=NULL, gap_boot_id=NULL, gap_repo=NULL, gap_reset_on_since=NULL
            WHERE host=%s""", (host,))

    def _observe_raw(self, host, state, max_gap_s, min_on_s=None):
        """Record one provider reading; publish the enrolled `min_on_s`.

        #10382: the power-on hysteresis is written with `on_since`, in the
        same statement, so a reader never sees a fresh observation without
        the bound that goes with it. A caller that does not pass it (an N-1
        writer, a test) leaves the stored value alone and the alert keeps its
        previous bound. #10522: `wake_measured` says whether `wake_delay_s`
        was measured to the runners' return (#10475)."""
        return self.db.query("""
            INSERT INTO vm_adapter_observations(host,provider_state,on_since,off_since,min_on_s)
            VALUES (%s,%s,CASE WHEN %s='running' THEN clock_timestamp() END,
                          CASE WHEN %s='stopped' THEN clock_timestamp() END,%s)
            ON CONFLICT(host) DO UPDATE SET
              on_since=CASE WHEN excluded.provider_state='running' AND
                  (vm_adapter_observations.provider_state <> 'running' OR
                  vm_adapter_observations.updated_at < clock_timestamp()-make_interval(secs=>%s))
                  THEN clock_timestamp() ELSE vm_adapter_observations.on_since END,
              off_since=CASE WHEN excluded.provider_state='stopped' AND
                  (vm_adapter_observations.provider_state <> 'stopped' OR
                  vm_adapter_observations.updated_at < clock_timestamp()-make_interval(secs=>%s))
                  THEN clock_timestamp() ELSE vm_adapter_observations.off_since END,
              min_on_s=coalesce(excluded.min_on_s,vm_adapter_observations.min_on_s),
              provider_state=excluded.provider_state,updated_at=clock_timestamp()
            RETURNING extract(epoch FROM on_since)::float8 AS on_ts,
                      extract(epoch FROM off_since)::float8 AS off_ts,
                      extract(epoch FROM poweron_at)::float8 AS poweron_ts,
                      """ + VALID_WAKE_DELAY + """ AS wake_delay_s,
                      min_on_s,wake_measured_for IS NOT NULL AS wake_measured
        """, (host, state, state, state, min_on_s,
              float(max_gap_s), float(max_gap_s)))[0]

    def started(self, host):
        """Open (or keep) the wake episode of a power-on intent.

        #11676: a `poweron_at` older than the last observed stop belongs to an
        abandoned episode (busy superseded, then the VM stopped without
        `healthy`): this intent opens a new episode, or the wake would be
        measured from the abandoned power-on (ci-1: 14 039 s for ~24 min)."""
        self.db.execute("UPDATE vm_adapter_observations SET poweron_at=CASE "
                        "WHEN poweron_at IS NULL OR (off_since IS NOT NULL "
                        "AND off_since > poweron_at) THEN clock_timestamp() "
                        "ELSE poweron_at END WHERE host=%s", (host,))

    def wake_measured(self, host):
        """#10475: the wake of this power-on ends now; `poweron_at` stays.

        A CI VM is back when every runner is online in a fresh reading, even if
        jobs already occupy them; the return itself completes later, once they
        rest. The delay is written once per episode (`wake_measured_for` is
        the `poweron_at` it measured) and `poweron_at` is kept: it still bounds
        the readings and guards the start intent (#9984) until `healthy`."""
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=greatest(1,"
                        "extract(epoch FROM clock_timestamp()-poweron_at)),"
                        "wake_measured_for=poweron_at WHERE host=%s "
                        "AND poweron_at IS NOT NULL "
                        "AND wake_measured_for IS DISTINCT FROM poweron_at", (host,))

    def healthy(self, host):
        # #10475: a delay already measured for this power-on is the wake; the
        # time spent until the return completes is not.
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=CASE "
                        "WHEN poweron_at IS NOT NULL "
                        "AND wake_measured_for IS DISTINCT FROM poweron_at "
                        "THEN greatest(1,extract(epoch FROM "
                        "clock_timestamp()-poweron_at)) ELSE wake_delay_s END,"
                        "poweron_at=NULL WHERE host=%s", (host,))

    def return_intent(self, host, *, reason=None, adapter_cause=False):
        return HostLifecycle(self.db).note_return_request(
            host, actor='vm-adapter', reason=reason, automatic=True,
            adapter_cause=bool(adapter_cause))

    # -- #8459: the hub's standby debt, carried by each replica control -------
    def note_standby_enter(self, host):
        """Standby may be active: `sortir` is owed. Committed with the stop
        intent, a tick before `entrer` runs (durable like the halt intent): a
        failed or killed probe still records that the synchronous list may be
        empty. Idempotent: the first instant of the debt is kept across
        replays and waves."""
        self.db.execute("UPDATE host_lifecycle SET standby_entered_at="
                        "coalesce(standby_entered_at,clock_timestamp()) "
                        "WHERE host=%s", (host,))

    def note_standby_exit_failed(self, host):
        """`host`'s own `sortir` failed: it keeps the debt and is replayed.

        Per host (B de revue #8557) : a failed confirmation of one replica says
        nothing about another replica's mark or debt. Only `host` moves from
        the entered marker to the failed marker; the `coalesce` keeps the first
        failure instant of that host as the alert's stable instant, so a replay
        every 30 s does not move it."""
        self.db.execute("UPDATE host_lifecycle SET standby_entered_at=NULL,"
                        "standby_exit_failed_at=coalesce(standby_exit_failed_at,"
                        "clock_timestamp()) WHERE host=%s", (host,))

    def note_standby_exit_ok(self, host):
        """`host`'s own `sortir` succeeded: only its debt is cleared.

        The mark (mode-veille.partants) is per host: another replica may still
        owe its own return confirmation, and clearing its debt here would
        leave its mark with no replay (B de revue #8557)."""
        self.db.execute("UPDATE host_lifecycle SET standby_entered_at=NULL,"
                        "standby_exit_failed_at=NULL WHERE host=%s", (host,))

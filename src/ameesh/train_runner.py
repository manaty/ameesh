# SPDX-License-Identifier: AGPL-3.0-only
"""Explicit assembly and inactive-by-default runner service (#1467).

The pilot must supply the qualified policy commit, complete CI contract and
exact provenance provider. No live profile or provider selection is installed.
A passage receives a fresh scoped SQL connection;
only its fencing epoch survives between calls, never a closed connection.
"""
from __future__ import annotations

from . import review_authors

import contextlib
import hashlib
import os
import re
import math
import threading
import time
import uuid

from . import (land, merge_queue, radar, resolutions, storage, train, train_admissions,
               train_candidates, train_ci, train_events, train_fire, train_git,
               train_history, train_migrations, train_policy, train_runtime,
               train_settlement, train_store)

#: #2446: one host executes the train service. The lease is independent of the
#: per-target packet reservation; it is renewed while the service runs and
#: released on a clean stop. A host that loses it stops scheduling passages
#: until it can acquire it again. #3134: the runner's shutdown closes it even
#: when a passage outlives the stop (the process then exits immediately); the
#: TTL only covers a crash. 900 s is kept: the lease is renewed between
#: passages and, #10217, by a heartbeat during a passage (a composition that
#: scans every member's history exceeded 900 s; another runner then took the
#: lease, adopted the target and refused every save of the running passage).
#: #3142: its holder adopts the target reservations a previous holder's
#: runner left behind (`train_store.Ledger.adopt`), fenced by a new epoch.
SERVICE_LEASE_KEY = "train-service"
SERVICE_LEASE_TTL_S = 900.0
SERVICE_LEASE_RETRY_S = 60.0
#: L165 (EP5): how often a host without the elected role looks again.
ROLE_RETRY_S = 60.0
#: #3366: how long the service waits after a canon-pin reload refusal (an
#: unreadable or invalid configuration): it retries instead of composing.
RELOAD_RETRY_S = 60.0
#: #7803: a failed passage (an exception of `scheduled_step`, typically a
#: connection closed mid-pass) is replayed after this delay. Without it the
#: passage's deadline was dropped for good: the lease stayed renewed while
#: durable requalification requests waited for an external event that no
#: producer owed them. The retry re-enters `pass_once`, so it also applies the
#: pending requests within this bound; it never polls CI or widens authority.
PASSAGE_RETRY_S = 60.0
#: #8096: a paused plan is never restarted by an event (its phase never
#: composes again on its own). The passage revisits it within this bound so the
#: "member left the validated set" rule is applied without a pilot gesture and
#: without an external event; it neither polls CI nor merges.
PAUSED_RECHECK_S = 600.0
#: #9866: no compiled packet cutoff wakes the active train any more. An idle
#: passage is revisited within this bound so a lot readied without a wake-up
#: hint (manual queue admission, lost notification) is composed without
#: waiting for a calendar that no longer exists. The wake-up events remain the
#: normal path; the active CI's terminal event still wakes a pending packet.
IDLE_RECHECK_S = 3600.0
#: #9866: a target held by another live train is looked at again within this
#: bound. The other runner's CI/landing hints usually wake this service first;
#: without them, this bound keeps a successor from waiting an hour on a stale
#: lease.
BUSY_RECHECK_S = 600.0
#: #3134: how long the runner's shutdown waits for a train effect still in
#: flight (push, promotion, SQL write) before releasing the lease. Far below
#: the runner units' `TimeoutStopSec`; past it the lease expires with its TTL.
SERVICE_STOP_EFFECT_S = 120.0
#: #10217: how long the end of a passage waits for its lease heartbeat to stop
#: (a renewal in flight); the thread is a daemon and only ever renews.
HEARTBEAT_JOIN_S = 5.0


def repository_path(cfg, project, owner):
    """#8480/#10978: the private train clone of one project and owner.

    `project` names `name`, `repo` and `target` (`radar.Project` or the
    assembly's `ProjectConfig`); the digest gives each reservation owner its
    own clone (#8480). The housekeeping pass (#10978) reads the same path to
    recognise the train clones a live engine still designates."""
    target = merge_queue._remote_branch(project.target)
    source = merge_queue.source_of(project.repo)
    return os.path.join(cfg.state_dir, "trains", train.digest(
        [project.name, source, target, owner]) + ".clone")


class HostLease:
    """The exclusive service lease of one host, under the existing lock table."""

    def __init__(self, cfg, *, key=SERVICE_LEASE_KEY, ttl=SERVICE_LEASE_TTL_S,
                 retry=SERVICE_LEASE_RETRY_S, clock=time.time):
        if not isinstance(key, str) or not key.strip():
            raise train.TrainError("explicit train service lease key required")
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0 \
                or isinstance(retry, bool) or not isinstance(retry, (int, float)) \
                or retry <= 0:
            raise train.TrainError("positive train service lease duration required")
        self.base_key = key
        self.key = key
        #: L165 (EP5): tenure binding. With an elected role, the service key
        #: carries the role epoch (`train-service:<role>:<epoch>`): a new
        #: holder of the role does not wait for the dead holder's service
        #: lease TTL (900 s) before composing, which would break the 5-minute
        #: election target. The old key expires on its own; the role lease is
        #: the cross-host exclusion, this key is the second line within one
        #: tenure. Without a role the key is unchanged (host pin).
        self.role = None
        self.role_epoch = None
        # #2446/Codex B2: `land_lock` lets the SAME owner take a new epoch
        # immediately. One owner per service incarnation is therefore
        # mandatory: two processes configured with the same runner id must
        # contend instead of both considering themselves the holder.
        self.owner = "train-service:%s:%s" % (
            cfg.runner or cfg.host or "unknown", uuid.uuid4().hex)
        self.ttl, self.retry, self.clock = float(ttl), float(retry), clock
        self.epoch = None
        self.next_at = 0.0
        # #3134: the runner's main thread closes the lease while the service
        # thread may still be inside a passage. Every train effect of a
        # passage runs under this lock (`effect`): the close waits for the
        # effect in flight, and every later effect is refused. A closed lease
        # is never acquired again by this incarnation. `depth` counts the
        # effects open on the thread holding the lock: an effect nested in
        # the one in flight (promote -> ledger.acquire, publish -> reserve)
        # finishes it; only a new top-level effect is refused.
        self.lock = threading.RLock()
        self.closed = False
        self.depth = 0
        # #10217: the epoch is guarded by its own lock, never by `lock`. An
        # effect holds `lock` for its whole duration (an enrolment scanning
        # every member's history took 7 min 45): the passage heartbeat's
        # `renew` must not wait behind it, or the lease expires under a live
        # passage. `close` still waits for the effect in flight on `lock`,
        # then takes `state` in `release` (order lock -> state, never the
        # reverse).
        self.state = threading.Lock()

    def bind_role(self, name: str, epoch: int | None) -> bool:
        """Bind the service key to the role tenure; True when the key changed.

        The epoch is an integer from the role's live lease. A new epoch means
        a new holder (EP1 increments it on every claim): it gets a fresh
        key, so a service lease left by a host that stopped abruptly cannot
        hold the new holder for its TTL. The old key is left to expire; the
        caller may release it first when it still holds it.
        """
        if not name or epoch is None:
            return False
        epoch = int(epoch)
        if self.role == name and self.role_epoch == epoch:
            return False
        self.role, self.role_epoch = name, epoch
        self.key = "%s:%s:%d" % (self.base_key, name, epoch)
        return True

    def acquire(self, db, now=None):
        """Take the service lease; False when another host holds it."""
        now = self.clock() if now is None else float(now)
        with self.state:
            if self.closed:
                self.epoch, self.next_at = None, now + self.retry
                return False
            epoch = storage.of(db).work.land_lock(self.key, self.owner, self.ttl)
            if epoch is None:
                self.epoch, self.next_at = None, now + self.retry
                return False
            self.epoch, self.next_at = int(epoch), now + self.ttl / 3.0
            return True

    def renew(self, db, now=None):
        """Keep the same epoch; False when the lease is gone."""
        now = self.clock() if now is None else float(now)
        with self.state:
            # #10217: a close kept the lease under an effect in flight so that
            # it expires with its TTL; the heartbeat must not extend it.
            if self.epoch is None or self.closed:
                return False
            epoch = storage.of(db).work.land_lock(self.key, self.owner, self.ttl,
                                                  epoch=self.epoch)
            if epoch != self.epoch:
                self.epoch, self.next_at = None, now + self.retry
                return False
            self.next_at = now + self.ttl / 3.0
            return True

    def release(self, db):
        """Release this service's lease; never touch another holder's."""
        with self.state:
            if self.epoch is None:
                return False
            epoch, self.epoch = self.epoch, None
            return bool(storage.of(db).work.land_unlock(self.key, self.owner, epoch))

    @contextlib.contextmanager
    def effect(self):
        """#3134: one train effect, under the held lease; refused once closed or lost."""
        with self.lock:
            if self.depth == 0 and (self.closed or self.epoch is None):
                raise train.TrainError("train service lease released; stale train effect refused")
            self.depth += 1
            try:
                yield
            finally:
                self.depth -= 1

    def close(self, db, *, timeout=None):
        """#3134: fence every later effect, then release the lease.

        Returns None when an effect is still running after ``timeout``: the
        lease is then kept (it expires with its TTL) rather than released
        under a write in flight; otherwise what ``release`` returns.
        """
        self.closed = True
        if not self.lock.acquire(timeout=-1 if timeout is None else max(0.0, float(timeout))):
            return None
        try:
            return self.release(db)
        finally:
            self.lock.release()


#: #3134: the runtime calls that write. The target reservation check
#: (`ledger.acquire`) precedes every effect; publication is fenced at its
#: push and composition at its migration reservations, so a long
#: prevalidation or replay never holds the service lease's lock.
_FENCED = (("save", "abandon", "release", "enroll", "quarantine", "start_ci", "cancel_ci", "reconcile", "promote"),
           ("acquire", "before_publish"),
           ("publish",),
           ("reserve", "landed"))


def _fenced(runtime, guard):
    """#3134: run each write of ``runtime`` under the service lease's ``guard``."""
    if guard is None:
        return runtime

    def fence(call):
        def run(*args, **kwargs):
            with guard():
                return call(*args, **kwargs)
        return run

    ports = (runtime, runtime.ledger, runtime.repository, runtime.migrations)
    for port, names in zip(ports, _FENCED):
        if port is None:
            continue
        for name in names:
            call = getattr(port, name, None)
            if callable(call):
                setattr(port, name, fence(call))
    return runtime


class Passage:
    #: #2914: the canon watch; None (also for a passage built without
    #: ``__init__`` on a bench) keeps the historical behaviour.
    canon = None

    def __init__(self, cfg, project, *, owner, policy, policy_path,
                 policy_commit, workflows, provider, mechanics, notify, impact=None,
                 reservation=None, transports=None, candidate=None, initial=None,
                 canon=None):
        if not isinstance(owner, str) or not owner.strip():
            raise train.TrainError("explicit runner reservation owner required")
        if not isinstance(policy, train.Policy) or not callable(notify):
            raise train.TrainError("explicit train policy and diagnostic callback required")
        if candidate is not None and not callable(candidate):
            raise train.TrainError("explicit freeze_candidate reader required")
        if initial is not None and (candidate is None or not callable(initial)):
            raise train.TrainError("initial queue history requires an explicit candidate reader")
        self.cfg, self.project, self.owner = cfg, project, owner
        self.policy, self.policy_path, self.policy_commit = policy, policy_path, policy_commit
        self.workflows, self.provider, self.notify = workflows, provider, notify
        self.mechanics = mechanics
        self.impact = impact
        self.reservation = reservation
        self.transports = transports
        self.candidate, self.initial = candidate, initial
        #: #2914: the pinned commit against the gate's (``train_canon.Watch``);
        #: None on a bench that builds the passage by hand.
        self.canon = canon
        self.maintenance_at = None
        self.epoch = None
        #: #3134: the service lease's `effect`, set by `Service`; None outside it.
        self.guard = None
        #: #3142: the service lease itself, set by `Service`: its holder adopts
        #: the target reservation another runner's train left behind.
        self.lease = None

    def held_lease(self):
        """#3142: (key, owner, epoch) of the service lease this process holds, or None."""
        lease = self.lease
        epoch = getattr(lease, "epoch", None)
        if lease is None or epoch is None or getattr(lease, "closed", False):
            return None
        return lease.key, lease.owner, epoch

    def reservation_ledger(self, db):
        if self.reservation is None:
            raise train.TrainError("explicit qualified packet reservation required")
        return self.reservation.bind(db, self.project,
            merge_queue._remote_branch(self.project.target), self.owner,
            train_ci.contract_digest(self.workflows), service=self.held_lease)

    def maintain(self, db, now):
        with (self.guard() if self.guard is not None else contextlib.nullcontext()):
            # #7967 : l'époque ordinaire tenue par ce moteur, pour renouveler
            # l'exclusion d'une cible dont la réservation a expiré.
            self.maintenance_at = self.reservation_ledger(db).maintain(
                now, epoch=self.epoch)
        return self.maintenance_at

    def repository_path(self):
        return repository_path(self.cfg, self.project, self.owner)

    def incident_facts(self, db, *, fallback=None):
        """Read past packet facts without loading current policy or runtime."""
        from .train_incidents import PacketFacts
        return PacketFacts(db, self.project, self.repository_path(),
                           impact=self.impact, fallback=fallback)

    def runtime(self, db):
        """Bind all ports to this passage's storage and private worktree.

        Construction reads the pinned canon object, but creates no clone or
        reservation and starts no CI. Disabled callers use ``step`` instead.
        """
        if self.provider is None:
            raise train.TrainError("qualified exact provenance provider required")
        if self.policy.ci_mode != "packet":
            raise train.TrainError("runner passage requires packet CI; no lot CI adapter installed")
        if not self.policy.build_beta:
            raise train.TrainError("runner passage requires build/beta packet mode")
        target = merge_queue._remote_branch(self.project.target)
        if not target:
            raise train.TrainError("explicit project target required for runner passage")
        if self.mechanics is None:
            raise train.TrainError("explicit compiled canon mechanics provider required")
        try:
            rules = self.mechanics.load(self.policy_path, self.policy_commit, self.project.name)
        except self.mechanics.MechanicsError as exc:
            raise train.TrainError("cannot load compiled canon mechanics: %s" % exc) from exc
        if (rules.commit, rules.project) != (self.policy_commit, self.project.name):
            raise train.TrainError("compiled mechanics belongs to another commit or project")
        if rules.ci_packet != "full":
            raise train.TrainError("train requires full packet CI in the compiled canon")
        # #9866 : le train n'a plus de cadence compilée à exiger. La cible
        # reste réservée pendant toute la CI du paquet, donc une seule CI de
        # paquet à la fois, et le prochain paquet part dès qu'un lot est
        # admissible à la passe.
        # Missing fields never resurrect the old named-fire requirement.
        # Unsupported process changes require an explicit adapter first.
        try:
            if type(rules.merge_named_fire) is not bool \
                    or rules.merge_repeat_freeze is not False \
                    or rules.merge_on_green_packet is not True \
                    or rules.merge_post_merge_red not in ("forward_or_revert", "freeze"):
                raise train.TrainError("unsupported compiled packet merge policy")
            fires = (train_fire.Fires if rules.merge_named_fire else train_fire.Automatic)
        except AttributeError as exc:
            raise train.TrainError("explicit compiled packet merge policy required") from exc
        requirement = train_policy.Compiled(rules)
        # #2503: a dynamic contract resolves the due parts in the private
        # clone, against the plan's base and head; a static contract ignores
        # the path and the proof cache.
        directory = self.repository_path()
        ci = train_ci.GitHub(radar.github_slug(self.project), self.workflows,
                             repo=directory, cache=train_ci.parts_cache(self.cfg))
        # The radar, another target, and another runner may all replay merges
        # concurrently. They must never reset this passage's worktree.
        clone = resolutions.Replayer(self.project.repo, directory, script=None,
                                     target=self.project.target)
        transports = (None if self.transports is None else
                      lambda **context: self.transports(db, **context))
        # #2400: composition moves the L122 reservation before publication and
        # records the landed number after a confirmed promotion. The allocator
        # is bound to this passage's scoped connection and dies with it.
        from . import train_canon
        migrations = train_migrations.Allocator(
            db, cfg=self.cfg, actor="ameesh train",
            pilot=train_canon.pilot_of(self.cfg, self.project.name))
        repository = train_git.Repository(self.project, clone, transports=transports,
                                          migrations=migrations)
        ledger = (self.reservation_ledger(db) if self.reservation is not None else
                  train_store.Ledger(db, self.project, target, self.owner,
                                     service=self.held_lease))
        authority = fires(self.cfg, ledger) if rules.merge_named_fire else fires(ledger, rules)
        # #9669: the main commits the packet syncs are not the member's.
        history = train_history.Recorded(db, clone.path, provider=self.provider, review_rules=rules,
                                         sync=lambda base: repository.main_sync(target, base))
        admissions = train_admissions.Admissions(db, self.project, history, policy=requirement)
        inventory = enrollment = None
        if self.candidate is not None:
            inventory = train_candidates.Inventory(db, self.project, candidate=self.candidate)
            preparation = train_candidates.Preparation(db, self.project,
                repository=repository, history=history, policy=requirement)
            enrollment = train_candidates.Enrollment(preparation, admissions, initial=self.initial)
        def prevalidate(head, base):
            """#2644 : la prévalidation de la composition, avant publication."""
            from . import prevalidation, prevalidation_calls
            try:
                result = prevalidation_calls.gate_train(
                    self.cfg, repo=clone.path, head=head, base=base,
                    canon_repo=self.policy_path, canon_commit=self.policy_commit,
                    project=self.project.name,
                    repo_slug=radar.github_slug(self.project), say=self.notify)
            except prevalidation.PrevalidationError as exc:
                if exc.cause == "run-red":
                    # Un rouge exécuté n'est pas une publication incertaine :
                    # l'Engine l'arrête (paused, réservation rendue).
                    raise train.PrevalidationRed(exc.why or "prevalidation red") from exc
                raise train.TrainError(
                    "prevalidation refused (%s): %s"
                    % (exc.cause, exc.why or "")) from exc
            if result.get("state") == "unavailable":
                self.notify("prévalidation indisponible, publication maintenue: %s"
                            % (result.get("why") or result.get("cause") or "?"), result)
            return result

        return _fenced(train_runtime.Runtime(ledger=ledger, repository=repository, ci=ci,
            fires=authority, admissions=admissions,
            target=target, policy=self.policy, notify=self.notify, inventory=inventory,
            enrollment=enrollment, migrations=migrations,
            settlement=train_settlement.Members(db, target=target),
            prevalidation=prevalidate),
            self.guard)

    def step(self, db, now):
        """One bounded event/pass; never wait for CI and never retain ``db``."""
        if not self.policy.enabled:
            return {"result": "off"}
        runtime = self.runtime(db)
        refused = self.canon_refusal(db, runtime)
        result = refused if refused is not None else self._step(runtime, now)
        self._notify_paused(db, runtime, result)
        self._notify_incident(db, result)
        self._notify_unfindable(db, result)
        self._notify_migration_blocked(db, runtime)
        return result

    def scheduled_step(self, db, now):
        """Run one passage and return (result, next deadline).

        #9866: there is no compiled packet calendar to read. The next wake is a
        bounded service recheck chosen from the passage's outcome; the normal
        wake-up remains the committed train events (a ready lot, a terminal CI,
        a fire, a requalification), never a CI poll.
        """
        if not self.policy.enabled:
            return {"result": "off"}, None
        runtime = self.runtime(db)
        refused = self.canon_refusal(db, runtime)
        result = refused if refused is not None else self._step(runtime, now)
        self._notify_paused(db, runtime, result)
        self._notify_incident(db, result)
        self._notify_unfindable(db, result)
        self._notify_migration_blocked(db, runtime)
        deadline = now + IDLE_RECHECK_S
        try:
            state = runtime.load()
            # Un runtime factice (Mock) rend un objet non-dict : seule une
            # file réelle (liste non vide d'entrées) rapproche l'échéance.
            pending = state.get("settlement_pending") if isinstance(state, dict) else None
        except Exception:  # noqa: BLE001 - a pending retry bound is best effort
            pending = None
        if isinstance(pending, (list, tuple)) and pending:
            # #11542 : une livraison de membre non soldée (échec temporaire,
            # retenue, refus) se reprend sans attendre un événement qui peut
            # ne jamais venir.
            deadline = min(deadline, now + PASSAGE_RETRY_S)
        if isinstance(result, dict) and result.get("result") in ("landed", "invalidated",
                                                                 "abandoned"):
            # The service re-passes this passage at once after a terminal
            # plan; this bound only keeps a missed immediate pass from
            # waiting for a calendar event that no longer exists.
            deadline = now + PASSAGE_RETRY_S
        elif isinstance(result, dict) and result.get("result") == "busy":
            # Another live train holds the target reservation. Its CI/landing
            # hints normally wake this service first; this bound only covers a
            # lost hint.
            deadline = now + BUSY_RECHECK_S
        if isinstance(result, dict) and result.get("result") == "paused":
            # #8096 : un plan en pause ne repart jamais seul et aucun créneau
            # ne le réveille. On le revoit dans l'heure pour appliquer la
            # règle du membre parti (invalidation sans promotion), sans
            # attendre un geste du pilote.
            deadline = min(deadline, now + PAUSED_RECHECK_S)
        if isinstance(result, dict) and result.get("recheck") is True:
            # #8541 : un plan sans run dû n'a aucun événement `ci-terminal`
            # pour le réveiller ; une erreur passagère se relit vite.
            deadline = min(deadline, now + PASSAGE_RETRY_S)
        incident = result.get("incident") if isinstance(result, dict) else None
        if isinstance(incident, dict) and incident.get("kind") == "train-object-missing" \
                and result.get("result") != "invalidated":
            # #11051 : aucun événement ne réveille un objet manquant ; relu
            # assez souvent pour que la borne du moteur soit atteinte à temps.
            deadline = min(deadline, now + train.OBJECT_MISSING_S / train.OBJECT_MISSING_PASSES)
        return result, deadline

    def _notify_paused(self, db, runtime, result):
        """Wake the target project's pilot; retry safely on later passages."""
        if not isinstance(result, dict) or result.get("result") != "paused":
            return
        state = runtime.load() or {}
        if state.get("phase") != "paused":
            return
        plan = state.get("plan") or {}
        plan_id = plan.get("id")
        if not plan_id:
            raise train.TrainError("paused train has no plan identifier")
        from . import mail, train_canon
        recipient = train_canon.pilot_of(self.cfg, self.project.name)(db)
        if not recipient:
            raise train.TrainError("paused train has no project pilot recipient")
        lots = [str(row.get("work_item_id")) for row in plan.get("members", [])]
        attempts = state.get("attempts") or []
        ci = (attempts[-1].get("ci") or {}) if attempts else {}
        slug = radar.github_slug(self.project)
        runs = ["https://github.com/%s/actions/runs/%s" % (slug, workflow["run"])
                for workflow in ci.get("workflows", []) if workflow.get("run")]
        body = ("Train %s (%s) en pause : plan %s, lots %s.\n"
                "Runs : %s\n"
                "Diagnostiquer le rouge puis ajouter sur un lot du plan une note commençant par la liste complète des fautifs : "
                "train-faults: %s lots=[<lot>,<lot>]; <motif> (ou lots=[] si aucun lot n'est fautif : la pause se lève et le paquet recompose). "
                "Retirer ou remettre en file tous les fautifs pour permettre la recomposition."
                % (self.project.name, self.project.target, plan_id,
                   ", ".join("#" + lot for lot in lots) or "aucun",
                   ", ".join(runs) or "aucun run disponible", plan_id))
        mail.send(db, "ameesh", recipient, body,
                  idempotency_key="train-paused:%s:%s" % (plan_id, recipient))

    def _notify_unfindable(self, db, result):
        """#10823 : un plan terminé « run introuvable », ou un run apparu plus
        tard pour une tête neutralisée, est signalé au pilote, une fois (clé
        d'idempotence par plan, par run). La passe est déjà jouée : un échec
        d'alerte est signalé, jamais remonté."""
        if not isinstance(result, dict):
            return
        late = result.get("late_runs") or []
        if result.get("unfindable") is not True and not late:
            return
        plan = result.get("plan") or {}
        try:
            from . import mail, train_canon
            recipient = train_canon.pilot_of(self.cfg, self.project.name)(db)
            if not recipient:
                raise train.TrainError("no project pilot recipient")
            if result.get("unfindable") is True:
                lots = ", ".join("#%s" % row.get("work_item_id")
                                 for row in plan.get("members", [])) or "aucun"
                body = ("Train %s (%s) : run introuvable, plan %s (lots %s) terminé en "
                        "échec sans promotion ; tête abandonnée, référence "
                        "d'intégration retirée, la cible est rendue et le train "
                        "recompose.\n%s\nUn run de la tête %s apparu plus tard est "
                        "annulé et ne compte jamais." % (
                            self.project.name, self.project.target, plan.get("id") or "?",
                            lots, result.get("error"), plan.get("head") or "?"))
                mail.send(db, "ameesh", recipient, body,
                          idempotency_key="train-run-introuvable:%s:%s"
                          % (plan.get("id") or plan.get("head"), recipient))
            for run in late:
                body = ("Train %s (%s) : run %s apparu pour la tête abandonnée %s "
                        "(plan %s, run introuvable) : résultat ignoré, %s." % (
                            self.project.name, self.project.target, run.get("id"),
                            run.get("head"), run.get("plan") or "?",
                            "annulé" if run.get("cancelled") else "déjà terminé"))
                mail.send(db, "ameesh", recipient, body,
                          idempotency_key="train-run-tardif:%s:%s"
                          % (run.get("id"), recipient))
        except Exception as exc:  # noqa: BLE001 - une alerte ne casse pas la passe
            self._say_once("run-unfindable-alert-failed",
                           "run introuvable alert failed: %s" % exc, None)

    def _notify_migration_blocked(self, db, runtime):
        """Alert the project pilot when ready members hit an L122 reservation.

        #10728 : la passe du train est déjà jouée ; une alerte qui échoue
        (courrier, état illisible) est signalée, jamais remontée de la passe.
        """
        try:
            self._send_migration_blocked(db, runtime)
        except Exception as exc:  # noqa: BLE001 - une alerte ne casse pas la passe
            self._say_once("migration-alert-failed",
                           "migration reservation alert failed: %s" % exc, None)

    def _send_migration_blocked(self, db, runtime):
        """#10728 : un courrier par (numéro, détenteur), listant ses lots
        reportés ; sa clé dérive du corps (même vague rejouée : dédoublonnée ;
        vague, refus ou cible changés : nouveau courrier, jamais une clé
        réutilisée). Sans pilote, le signal ne se répète que si la vague change."""
        from . import train_migrations

        state = runtime.load() or {}
        if not isinstance(state, dict):
            return
        groups = {}
        for row in state.get("enrollment_deferred") or ():
            if not isinstance(row, dict) or row.get("stage") != "composition":
                continue
            held = train_migrations.reservation_holder(row.get("reason"))
            if held and row.get("lot") and row.get("frozen_sha"):
                groups.setdefault(held, []).append(row)
        if not groups:
            self._said.pop("migration-blocked", None)
            return
        from . import mail, train_canon
        recipient = train_canon.pilot_of(self.cfg, self.project.name)(db)
        if not recipient:
            self._say_once("migration-blocked",
                           "migration reservation blocking train: no project pilot recipient",
                           state, signature=sorted(
                               (held, sorted((str(row["lot"]), str(row["frozen_sha"]))
                                             for row in rows))
                               for held, rows in groups.items()))
            return
        for (number, holder), rows in sorted(groups.items()):
            rows = sorted(rows, key=lambda row: (str(row["lot"]), str(row["frozen_sha"])))
            body = ("Train %s (%s) : réservation de migration bloquante. "
                    "Migration %s réservée par le lot #%s%s ; lots prêts reportés : %s. "
                    % (self.project.name, self.project.target, number, holder,
                       " (détenteur illisible : réservation concurrente)" if holder == "?"
                       else "",
                       ", ".join("#%s (gel %s)" % (row["lot"], row["frozen_sha"])
                                 for row in rows)))
            reasons = [row.get("reason") or "" for row in rows]
            named = next(filter(None, (
                re.search(r"named slot (\S+) of lot #%s targets branch (\S+) at ([0-9a-f]{40})"
                          % re.escape(holder), reason) for reason in reasons)), None)
            if named:
                # #10724 : a named slot (#10582) is never taken over; its owner
                # releases it, the train lands the number, then it reserves again.
                slot, branch, sha = named.groups()
                body += ("Créneau nommé %s, jamais repris par le train. Dans un clone du "
                         "dépôt : `ameesh work migration %s --slot %s --release "
                         "--target-branch %s --target-sha %s`, puis, après l'atterrissage de %s : "
                         "`git fetch origin %s && ameesh work migration %s --slot %s "
                         "--target-branch %s --target-sha \"$(git rev-parse origin/%s)\"`."
                         % (slot, holder, slot, branch, sha, number, branch, holder, slot,
                            branch, branch))
            else:
                body += "Examiner la réservation et débloquer la composition."
                whys = list(dict.fromkeys(
                    why.group(1) for why in (re.search(r"; not preempted: (.*)$", reason)
                                             for reason in reasons) if why))
                if whys:
                    body += " Pas de transfert : %s." % " ; ".join(whys)
            # the refusal may change between passages: a key names one body
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
            mail.send(db, "ameesh", recipient, body,
                      idempotency_key="train-migration-blocked:%s:%s:%s" % (
                          self.project.name, number, digest))

    @property
    def _said(self) -> dict:
        said = self.__dict__.get("_said_signals")
        if said is None:
            said = self.__dict__["_said_signals"] = {}
        return said

    def _say_once(self, topic, reason, state, *, signature=None):
        """#10728 : `notify` une fois par sujet tant que sa signature ne change pas."""
        signature = reason if signature is None else signature
        if self._said.get(topic) == signature:
            return
        self._said[topic] = signature
        self.notify(reason, state)

    def _notify_incident(self, db, result):
        """#8480 : un commit du plan absent du clone après fetch est un
        incident nommé ; le pilote du projet est prévenu une fois par plan et
        par commit (clé d'idempotence), jamais à chaque passe."""
        incident = result.get("incident") if isinstance(result, dict) else None
        if not isinstance(incident, dict) or incident.get("kind") != "train-object-missing":
            return
        from . import mail, train_canon
        recipient = train_canon.pilot_of(self.cfg, self.project.name)(db)
        if not recipient:
            self.notify("train object missing, no project pilot recipient: %s"
                        % result.get("error"), incident)
            return
        body = ("Train %s (%s) : incident train-object-missing, plan %s.\n%s\n"
                "Le plan tient la cible ; consulter sa phase avec la commande ci-dessous. "
                "Vérifier la référence "
                "integration/train-* du plan à la forge et le clone du train de ce "
                "runner (%s), puis débloquer ou abandonner le plan "
                "(python -m ameesh.train_cli --project %s show)."
                % (self.project.name, self.project.target, incident.get("plan") or "?",
                   result.get("error"), self.owner, self.project.name))
        key = "train-object-missing:%s:%s:%s" % (
            incident.get("plan"), incident.get("sha"), recipient)
        if incident.get("bounded"):
            # #11051 : la borne est atteinte, le plan est terminé ; un second
            # courrier distinct, le premier annonçait une cible tenue.
            body = ("Train %s (%s) : plan %s invalidé, réservation rendue (#11051).\n%s\n"
                    "La tête %s n'a jamais été poussée ; la passe suivante recompose "
                    "sans lui (python -m ameesh.train_cli --project %s show)."
                    % (self.project.name, self.project.target, incident.get("plan") or "?",
                       result.get("error"), (incident.get("sha") or "?")[:12],
                       self.project.name))
            key += ":bounded"
        mail.send(db, "ameesh", recipient, body, idempotency_key=key)

    def canon_refusal(self, db, runtime):
        """#2914: refuse by name to compose while the pin differs from the gate.

        A pinned commit that is not the gate's (or a gate commit that cannot be
        read) would count reviews differently from the merge gate. No new
        packet is composed; a packet already in flight keeps its terminal
        path (CI, promotion or drain), and a paused train stays paused. The
        host refresh may first qualify the pin automatically when the audited
        diff leaves the train rules unchanged (#3483); this guard refuses any
        mismatch that remains after refresh.
        """
        if self.canon is None:
            return None
        reading = self.canon.read(db)
        if reading.aligned:
            return None
        state = runtime.load()
        phase = (state or {}).get("phase")
        in_flight = phase is not None and phase not in train.TERMINAL \
            and phase != "composing"
        if in_flight or phase == "paused":
            self.notify("canon drift, %s train kept: %s" % (phase, reading.describe()),
                        state)
            self.canon.alert(db, reading, "active")
            return None
        reason = "composition refused: %s" % reading.describe()
        self.notify(reason, state)
        self.canon.alert(db, reading, "active")
        return {"result": "canon-drift", "reason": reason, "canon": reading.to_json()}

    def _step(self, runtime, now):
        engine = train.Engine(runtime, source=runtime.repository.source,
                              target=runtime.target_branch, policy=runtime.policy)
        engine.epoch = self.epoch
        done = threading.Event()
        beat = threading.Thread(target=self._target_beat, args=(engine, done),
                                daemon=True, name="integration-trains-target-lease")
        beat.start()
        try:
            result = engine.step(now)
            expired = getattr(runtime.ledger, "expired_promoting", None)
            if isinstance(result, dict) and result.get("result") == "refused" \
                    and engine.epoch is not None and callable(expired) and expired():
                # #10236: a dead ticket's plan the target does not settle
                # (neither base nor head) goes to the pilot, lock released.
                runtime.release(engine.epoch)
                engine.epoch = None
                result["released"] = True
            if isinstance(result, dict) and result.get("result") == "busy":
                result["holder"] = self._busy_holder(runtime)
            adopted = getattr(runtime.ledger, "adopted", None)
            if adopted:
                self.notify("train reservation adopted from %s (epoch %s -> %s)" % (
                    adopted["previous_owner"], adopted["previous_epoch"], adopted["epoch"]),
                    adopted)
            if runtime.enrollment_result is not None:
                result["enrollment"] = runtime.enrollment_result
            if engine.late_runs and isinstance(result, dict):
                result["late_runs"] = engine.late_runs
            return result
        finally:
            done.set()
            beat.join(timeout=HEARTBEAT_JOIN_S)
            self.epoch = engine.epoch
            self.maintenance_at = (runtime.ledger.next_maintenance()
                if self.reservation is not None and self.epoch is not None else None)


    def _target_beat(self, engine, done):
        """Renew only the epoch in this passage, without changing its revision."""
        from .scoped_db import ScopedDb
        while engine.epoch is None:
            if done.wait(min(1.0, land.LOCK_TTL_S / 4.0)):
                return
        delay = land.LOCK_TTL_S / 2.0
        while not done.wait(delay):
            epoch = engine.epoch
            if epoch is None:
                return
            db = ScopedDb(self.cfg, family="runner.scoped.train.target-heartbeat")
            try:
                ledger = self.reservation_ledger(db)
                state = ledger.load()
                from .train_reservation import HELD_WHEN_EXPIRED
                ordinary = (state and state.get("phase") in HELD_WHEN_EXPIRED
                            and ledger._expired(state))
                if state and state.get("reservation") and state.get("phase") not in train.TERMINAL and not ordinary:
                    ticket = ledger._ticket(state, epoch)
                    ledger._renew(ticket, ledger.reservation.clock())
                    delay = min(land.LOCK_TTL_S, ticket.ttl_s) / 2.0
                elif storage.of(db).work.land_lock(ledger.key, ledger.owner,
                                                   land.LOCK_TTL_S, epoch=epoch) != epoch:
                    raise train.TrainError("target reservation lost during passage")
                else:
                    delay = land.LOCK_TTL_S / 2.0
            except Exception as exc:
                self.notify("train target heartbeat failed: %s" % exc, None)
                # A transient SQL failure must not consume another half-TTL.
                delay = min(5.0, land.LOCK_TTL_S / 10.0)
            finally:
                db.close()

    @staticmethod
    def _busy_holder(runtime):
        """#10236: the ticket and target lock behind a "busy", for the journal."""
        try:
            ticket = (runtime.ledger.load() or {}).get("reservation") or {}
            lock = runtime.ledger.ops.land_holder(runtime.ledger.key) or {}
        except Exception as exc:  # noqa: BLE001 - a diagnostic, never a guard
            return "unreadable (%s)" % type(exc).__name__
        when = ticket.get("deadline")
        when = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
                if isinstance(when, (int, float)) else "?")
        return "ticket %s epoch %s until %s; lock %s" % (
            ticket.get("owner") or "none", ticket.get("epoch", "?"), when,
            lock.get("owner") or "free")


class Service:
    """One independent runner task: explicit events and bounded rechecks.

    No timer polls CI or reviews. A producer supplies explicit ``event`` hints;
    a failed passage is replayed once after ``PASSAGE_RETRY_S`` (#7803), so a
    transient failure never leaves the durable work without a future passage.
    #9866 removed the compiled packet cutoffs: an idle passage wakes at the
    next event (a ready lot, a terminal CI, a fire, a requalification) and is
    otherwise revisited within ``IDLE_RECHECK_S``.
    Connections and runtime ports never survive a passage.
    """
    def __init__(self, cfg, passages, *, stop, report, clock=time.time, lease=None,
                 role=None, refresh=None, draining=None):
        self.draining = draining or threading.Event()
        self._active_passage = False
        self.cfg, self.passages = cfg, tuple(passages)
        self.stop, self.report, self.clock = stop, report, clock
        self.lease = lease
        #: #3366: reload the effective canonical pin before each passage;
        #: None keeps the historical startup pin (bench, direct callers).
        self.refresh = refresh
        #: L165 (EP5): elected role (agent name) whose lease gates the passages;
        #: None keeps the historical `train.host` pin only.
        self.role = role
        self._role_held = None
        #: #10236: owner of the lease last reported as refusing this service.
        self._refused_by = None
        #: #10236: last "busy" holder reported per passage, None when not busy.
        self._busy = {}
        for passage in self.passages:
            passage.guard = lease.effect if lease is not None else None
            passage.lease = lease
        self.condition = threading.Condition()
        self.pending = set(range(len(self.passages)))
        self.deadlines = {}
        self.maintenance = {}
        self.thread = None

    def active_passage(self):
        with self.condition:
            return self._active_passage

    def wake(self):
        with self.condition:
            self.pending.update(range(len(self.passages)))
            self.condition.notify_all()

    def event(self, *, kind, project, target):
        """Untrusted hint only: Passage rereads all exact proofs before effects.

        Transport/producer registration is intentionally separate. A terminal
        CI event, historical verdict or fire change never supplies authority.
        #7806: a requalification request names only its project, so its hint is
        selected by project; the optional target still narrows it when known.
        """
        if kind not in train_events.KINDS or self.stop.is_set():
            return False
        if kind in train_events.PROJECT_ONLY:
            selected = {i for i, p in enumerate(self.passages)
                        if p.project.name == project
                        and (not target
                             or merge_queue._remote_branch(p.project.target) == target)}
        else:
            selected = {i for i, p in enumerate(self.passages)
                        if (p.project.name, merge_queue._remote_branch(p.project.target))
                        == (project, target)}
        if not selected:
            return False
        with self.condition:
            self.pending.update(selected)
            self.condition.notify_all()
        return True

    def _reload_pin(self):
        """#3366: reload the pin before this passage, or give a retry delay.

        A configuration that cannot be re-read or validated is a named refusal,
        never a silent fallback to the startup pin: the service reports it and
        retries shortly. A changed pin is logged once per change."""
        if self.refresh is None:
            return None
        try:
            changes = self.refresh()
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - a bad config never stops the runner
            self.report("train canon pin not reloaded (%s: %s)"
                        % (type(exc).__name__, exc))
            return self.clock() + RELOAD_RETRY_S
        for change in changes or ():
            self.report("train canon pin reloaded for %s: %s -> %s"
                        % (change.get("project") or "?",
                           str(change.get("previous") or "")[:12] or "?",
                           str(change.get("pin") or "")[:12] or "?"))
        return None

    def _apply_requalification_requests(self):
        """#7751: the live service lease holder applies pending reviewed
        requalification requests on its own host before reloading the pin.

        A standby host never calls this method: `run` only reaches `pass_once`
        while it holds the role and the service lease. The application is an
        effect of this lease (`effect`), fenced like every train effect.
        """
        if self.lease is None or self.lease.epoch is None:
            return []
        from . import train_requalify_request
        try:
            with self.lease.effect():
                return train_requalify_request.apply_holder(
                    self.cfg, report=self.report)
        except Exception as exc:  # noqa: BLE001 - the passage keeps its own work
            self.report("requalification requests not applied (%s: %s)"
                        % (type(exc).__name__, exc))
            return []

    @review_authors.target_read_context()
    def pass_once(self, index, now):
        from .scoped_db import ScopedDb
        with self.condition:
            if self.stop.is_set() or self.draining.is_set():
                return None
            self._active_passage = True
        try:
            return self._pass_once(index, now)
        finally:
            with self.condition:
                self._active_passage = False
                self.condition.notify_all()

    def _pass_once(self, index, now):
        from .scoped_db import ScopedDb
        self._apply_requalification_requests()
        retry = self._reload_pin()
        if retry is not None:
            return retry
        db = ScopedDb(self.cfg, family="runner.scoped.train.pass")
        try:
            with self._heartbeat():
                result, deadline = self.passages[index].scheduled_step(db, now)
            self._report_busy(index, result)
            if isinstance(result, dict) and result.get("result") in (
                    "landed", "invalidated", "abandoned"):
                # #9866: the target just freed (landed, invalidated or
                # abandoned). The next pass runs at once and composes on the
                # current queue, with no calendar to wait for; the marker
                # #8096 (a paused plan whose member left, or a pilot abandon)
                # is consumed in that same immediate pass.
                with self.condition:
                    self.pending.add(index)
            return deadline
        except Exception as exc:
            self.report("train passage failed (%s: %s)" % (type(exc).__name__, exc))
            # #7803: keep a future passage. `None` dropped this index's
            # deadline for good, while the service lease kept renewing: the
            # durable requalification queue then waited for an external event.
            return self.clock() + PASSAGE_RETRY_S
        finally:
            db.close()

    @contextlib.contextmanager
    def _heartbeat(self):
        """#10217: keep the service lease renewed while one passage runs.

        Renewal used to happen between passages only. A passage longer than
        the TTL (composition scanning each member's history) let another
        runner acquire the lease and adopt the target at a new epoch; every
        save of the running passage was then refused, and the train never
        left `composing`. The heartbeat renews the same epoch on its own
        connection; a lost lease is not re-acquired here: the passage's later
        effects are refused by `effect` and `run` waits as before.
        """
        if self.lease is None or self.lease.epoch is None:
            yield
            return
        done = threading.Event()
        beat = threading.Thread(target=self._beat, args=(done,), daemon=True,
                                name="integration-trains-lease")
        beat.start()
        try:
            yield
        finally:
            done.set()
            beat.join(timeout=HEARTBEAT_JOIN_S)

    def _beat(self, done):
        from .scoped_db import ScopedDb
        # #10218 : un bail factice ou partiel sans `next_at` tuait le thread
        # (traceback non capturé, battement perdu en silence). Le battement ne
        # peut pas renouveler un bail dont il ignore l'échéance : il le dit et
        # s'arrête, sans tuer le thread.
        if getattr(self.lease, "next_at", None) is None:
            self.report("train service heartbeat: lease without next_at;"
                        " not renewed during this passage")
            return
        retry = getattr(self.lease, "retry", 1.0)
        if isinstance(retry, bool) or not isinstance(retry, (int, float)) or retry <= 0:
            retry = 1.0
        while not done.is_set() and not self.stop.is_set():
            if self.lease.epoch is None:
                return
            delay = self.lease.next_at - self.clock()
            if delay > 0:
                done.wait(timeout=delay)
                continue
            db = None
            try:
                db = ScopedDb(self.cfg, family="runner.scoped.train.heartbeat")
                if not self.lease.renew(db, self.clock()):
                    self.report("train service lease lost during a passage;"
                                " its later effects are refused")
                    return
            except Exception as exc:  # noqa: BLE001 - retried within the TTL
                self.report("train service lease not renewed during a passage (%s: %s)"
                            % (type(exc).__name__, exc))
                done.wait(timeout=retry)
            finally:
                if db is not None:
                    db.close()

    def _report_busy(self, index, result):
        """#10236: say once, per holder, why a passage could not take its target.

        "busy" was silent and rechecked every BUSY_RECHECK_S: a dead ticket
        kept a train stuck for hours with nothing in the journal."""
        holder = None
        if isinstance(result, dict) and result.get("result") == "busy":
            holder = result.get("holder") or "?"
        if self._busy.get(index) == holder:
            return
        self._busy[index] = holder
        if holder is not None:
            self.report("train passage %s busy: target reservation not acquired (%s)"
                        % (self.passages[index].project.name, holder))

    def maintain_once(self, index, now):
        from .scoped_db import ScopedDb
        if self.stop.is_set():
            return None
        db = ScopedDb(self.cfg, family="runner.scoped.train.maintain")
        try:
            return self.passages[index].maintain(db, now)
        except Exception as exc:
            self.report("train reservation maintenance failed (%s: %s)" % (type(exc).__name__, exc))
            return None
        finally:
            db.close()

    def _role_ready(self) -> bool:
        """Is this host the live holder of the train's elected role?

        A role that cannot be read is not held: the service waits instead of
        running on a guess. A passage is only scheduled while the role is
        held, and losing it releases the service lease so the new holder can
        take over without waiting for its TTL.
        """
        if not self.role:
            return True
        from . import role_run
        from .scoped_db import ScopedDb
        db = None
        error = ""
        try:
            db = ScopedDb(self.cfg, family="runner.scoped.train.role_ready")
            report = role_run.live(db, self.role)
            held = bool(report["held"] and report["host"] == self.cfg.host)
            if held and self.lease is not None:
                epoch = report.get("epoch")
                if (self.lease.role_epoch is not None
                        and (self.lease.role != self.role
                             or self.lease.role_epoch != epoch)):
                    # Release the previous tenure's key BEFORE binding the new
                    # one; a dead holder cannot do it and the key expires on
                    # its own, which is why the new epoch never waits for it.
                    self._release_tenure()
                self.lease.bind_role(self.role, epoch)
        except Exception as exc:  # noqa: BLE001 - a broken read is not a lease
            held = False
            error = "%s: %s" % (type(exc).__name__, exc)
        finally:
            if db is not None:
                db.close()
        with self.condition:
            if held and self._role_held is not True:
                self.pending.update(range(len(self.passages)))
                self.condition.notify_all()
                self.report("train role %s acquired on %s" % (self.role, self.cfg.host))
            elif not held and self._role_held is not False:
                self.report("train role %s not held by %s: passages wait"
                            % (self.role, self.cfg.host))
            self._role_held = held
        if error:
            self.report("train role %s unreadable (%s)" % (self.role, error))
        return held

    def _lease_ready(self, now=None):
        """Acquire or renew the exclusive service lease; False means wait."""
        if self.lease is None:
            return True
        from .scoped_db import ScopedDb
        now = self.clock() if now is None else float(now)
        db = ScopedDb(self.cfg, family="runner.scoped.train.lease_ready")
        try:
            if self.lease.epoch is None:
                if not self.lease.acquire(db, now):
                    self._report_holder(db)
                    return False
                self._refused_by = None
                with self.condition:
                    self.pending.update(range(len(self.passages)))
                self.report("train service lease acquired (%s)" % self.lease.owner)
                return True
            if now >= self.lease.next_at:
                if self.lease.renew(db, now):
                    return True
                self.report("train service lease lost; waiting to acquire it again")
                return False
            return True
        except Exception as exc:
            self.report("train service lease unreadable (%s: %s)"
                        % (type(exc).__name__, exc))
            return False
        finally:
            db.close()

    def _report_holder(self, db):
        """#10236: name the live holder of a refused service lease, once per holder.

        Several runners of the pinned host assemble the service and contend for
        one lease; without this line the loser's journal shows only its startup
        and its wake-ups seem lost. A diagnostic read, never a guard."""
        try:
            holder = storage.of(db).work.land_holder(self.lease.key) or {}
        except Exception as exc:  # noqa: BLE001 - the refusal stands either way
            holder = {"owner": "unreadable (%s)" % type(exc).__name__}
        owner = holder.get("owner") or "?"
        if owner == self._refused_by:
            return
        self._refused_by = owner
        self.report("train service lease held by %s (epoch %s, until %s): passages wait"
                    % (owner, holder.get("epoch", "?"), holder.get("expires_at", "?")))

    def _release_tenure(self):
        """Release the current tenure but keep the lease re-acquirable.

        A role loss or an epoch change is not a shutdown: #3134's `close` is
        final for the incarnation, so it belongs to `finish`/`finally` only.
        Here the key is simply freed (or left to expire if the database is
        gone); the service may acquire the next tenure's key later.
        """
        if self.lease is None or self.lease.epoch is None:
            return
        from .scoped_db import ScopedDb
        db = ScopedDb(self.cfg, family="runner.scoped.train.release_tenure")
        try:
            self.lease.release(db)
        except Exception as exc:
            self.report("train service lease release failed (%s: %s)"
                        % (type(exc).__name__, exc))
        finally:
            db.close()

    def _release_lease(self, timeout=None):
        """Close the lease, from the service thread or the runner's shutdown."""
        if self.lease is None:
            return
        from .scoped_db import ScopedDb
        db = ScopedDb(self.cfg, family="runner.scoped.train.release_lease")
        try:
            if self.lease.close(db, timeout=timeout) is None and timeout:
                self.report("train service lease kept: a train effect is still running;"
                            " it expires with its TTL")
        except Exception as exc:
            self.report("train service lease release failed (%s: %s)"
                        % (type(exc).__name__, exc))
        finally:
            db.close()

    def run(self):
        try:
            while not self.stop.is_set():
                if not self._role_ready():
                    if self.lease is not None and self.lease.epoch is not None:
                        self._release_tenure()
                        self.report("train role lost: service lease released")
                    # #3483: standby hosts also maintain their local canon pin.
                    self._reload_pin()
                    with self.condition:
                        if self.stop.is_set():
                            return
                        self.condition.wait(timeout=ROLE_RETRY_S)
                    continue
                if not self._lease_ready():
                    self._reload_pin()
                    with self.condition:
                        if self.stop.is_set():
                            return
                        self.condition.wait(timeout=self.lease.retry)
                    continue
                with self.condition:
                    if self.stop.is_set():
                        return
                    now = self.clock()
                    ready = self.pending | {i for i, at in self.deadlines.items() if at <= now}
                    renew = {i for i, at in self.maintenance.items() if at <= now} - ready
                    if not ready and not renew:
                        times = list(self.deadlines.values()) + list(self.maintenance.values())
                        if self.lease is not None:
                            times.append(self.lease.next_at)
                        delay = min(times) - now if times else None
                        self.condition.wait(timeout=delay)
                        continue
                    self.pending.difference_update(ready)
                for index in sorted(renew):
                    if self.stop.is_set():
                        return
                    deadline = self.maintain_once(index, self.clock())
                    with self.condition:
                        self.maintenance.pop(index, None)
                        if deadline is not None:
                            self.maintenance[index] = deadline
                for index in sorted(ready):
                    if self.stop.is_set():
                        return
                    deadline = self.pass_once(index, self.clock())
                    with self.condition:
                        self.deadlines.pop(index, None)
                        if deadline is not None:
                            self.deadlines[index] = deadline
                        self.maintenance.pop(index, None)
                        at = getattr(self.passages[index], "maintenance_at", None)
                        if isinstance(at, (int, float)) and math.isfinite(at):
                            self.maintenance[index] = at
        finally:
            self._release_lease()

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name="integration-trains")
        self.thread.start()

    def shutdown(self, *, join=2.0):
        # The runner sets its stop event before calling this method.
        with self.condition:
            self.condition.notify_all()
        if self.thread is not None:
            self.thread.join(timeout=join)
            if self.thread.is_alive():
                # #3134: a passage outlives the stop. The runner will exit
                # immediately (`_sortie_sure`) and this thread's `finally`
                # never runs: fence every later effect now, and release the
                # lease at once unless an effect is in flight (`finish`).
                self._release_lease(timeout=0)

    def finish(self, timeout=SERVICE_STOP_EFFECT_S):
        """#3134: at the end of the runner's shutdown, wait for the effect
        still in flight, then release the lease before the process exits."""
        if self.lease is not None and self.lease.epoch is not None:
            self._release_lease(timeout=timeout)

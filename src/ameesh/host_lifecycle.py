# SPDX-License-Identifier: AGPL-3.0-only
"""L232e: persistent drain/return requests; host effects use the handoff helper."""
import argparse
import json
import time

from . import config, db as db_mod, estimates, handoffs, host_preflight, registry, storage, work
from .config import NAME_RE
from .storage.interface import GuestDrainDeferred  # noqa: F401 - #8553, raised by drain


#: L232e/L165 : a host is stale after three readings, and never under 180 s
#: (a resource poll faster than a minute would otherwise declare a lost host
#: after a hiccup). The election uses the same threshold for a candidate's
#: reading and its standing, so one rule decides freshness everywhere.
MIN_STALENESS_S = 180.0


def staleness_s(interval_s) -> float:
    """The staleness threshold of a host whose readings come every `interval_s`."""
    try:
        interval = max(0.0, float(interval_s or 0.0))
    except (TypeError, ValueError):
        interval = 0.0
    return max(MIN_STALENESS_S, 3.0 * interval)


def closed_hosts(db, *, readings=None, holds=None) -> dict:
    """{host: reason} des hôtes qui ne peuvent pas ouvrir de tour maintenant.

    Même lecture que l'élection (`election.host_gate_reason`, celle qu'affiche
    `ameesh role status` : « host gate closed (draining) ») :

    * le mode durable de L232e (`draining`, `lost`) ;
    * la pause voulue de l'owner (#254, `host_holds`) ;
    * l'état de porte publié par le dernier relevé de l'hôte (`draining`,
      `stopped`).

    `returning` n'est pas fermé : ses claims se rouvrent au fil de la reprise.
    `readings` / `holds` évitent une relecture quand l'appelant les a déjà
    (la passe d'alertes partage ses relevés) ; sinon le dernier relevé de
    chaque hôte et les pauses en cours sont lus ici.

    #5867 : la prise automatique (L165) s'en sert pour ne pas confier un lot à
    un agent dont l'hôte est en drainage — aucun tour ne s'y ouvrirait, le lot
    dormirait jusqu'à l'undrain. `idle_capacity` et le découpage (#5122) s'en
    servent aussi : ces agents ne sont pas de la capacité disponible.
    """
    store = storage.of(db)
    out: dict = {}
    for row in store.host_lifecycle.listing():
        mode = str(row.get("mode") or "")
        if mode in ("draining", "lost"):
            out[str(row["host"])] = "host gate closed (%s)" % mode
    if holds is None:
        holds = store.hosts.holds()
    for row in holds:
        out.setdefault(str(row["host"]), "host held by %s: %s" % (
            row.get("author") or "?", row.get("reason") or "hold"))
    if readings is None:
        readings = store.hosts.current(None)
    for reading in readings:
        state = str(reading.get("gate_state") or "")
        if state in ("draining", "stopped"):
            out.setdefault(str(reading["host"]), "host gate %s" % state)
    return out


#: #8553 : clé d'admission invitée, par hôte. L'admission d'un job d'offload
#: la prend en **partagé**, `drain` en **exclusif**, chacun le temps d'une
#: transaction courte (`GUEST_LOCK_TIMEOUT`) : elle ordonne l'écriture d'un
#: bail invité (`guest_admissions`) et la lecture des baux vivants par le
#: drain. C'est le bail, renouvelé par le client et borné par son expiration,
#: qui protège le job ; jamais une session tenue tout le job. Clé distincte de
#: `host-gate:<hôte>` pour que les relevés de ressources continuent.
GUEST_LOCK_PREFIX = "host-guest:"


#: #8553 : attente maximale du verrou invité (admission ou drain) ; les deux
#: côtés ne le tiennent que quelques millisecondes.
GUEST_LOCK_TIMEOUT = "5s"
#: #8553 : durée d'un marqueur « drain en attente », renouvelé à chaque essai
#: du drain (passe de libération, adaptateur, opérateur) : un drain abandonné
#: ne ferme pas l'hôte aux invités plus longtemps.
GUEST_DRAIN_PENDING_S = 600

def guest_lock_key(host: str) -> str:
    return GUEST_LOCK_PREFIX + host


def guest_refusal(control) -> str:
    """#8553 : pourquoi cet hôte ne peut pas recevoir un job invité, "" sinon.

    Un job d'offload est un run de l'hôte prêteur : il ne part que si la ligne
    `host_lifecycle` est `available` **et** que les prises sont ouvertes
    (absente : l'hôte n'a jamais été retiré). `draining`, `returning`, `lost`
    et `idle-drained` sont refusés, comme un mode `available` dont les prises
    seraient restées fermées : le retour et la réconciliation ne doivent
    jamais courir contre un job invité (#8553).

    Rend le mot qui refuse (`returning`, `idle-drained`, `claims closed`…),
    pour que l'appelant le nomme tel quel ; aucune lecture de base ici.
    """
    if not control:
        return ""
    mode = str(control.get("mode") or "")
    if mode and mode != "available":
        return mode
    for key in ("release_state", "hook_state"):
        state = str(control.get(key) or "")
        if state in ("draining", "idle-drained"):
            return state
    if control.get("claims_open") is False:
        return "claims closed"
    return ""


def drain(cfg, db, host, *, duration=None, critical=(), actor=None,
          automatic=False, force_short_reason=None, force_reason=None):
    """`actor`: the human the API authenticated (L87); otherwise the session's
    corrector (a human, an orchestrator, a design agent, or the avatar of a
    human with #9831).

    #8384: before opening a window, the R1 entry guard is replayed here: an
    open lot of an agent placed on the host refuses the drain, naming the lots
    exactly as `ameesh host release-check` does. #10935: a governance role
    (`releve: election`) held on the host without a ready candidate elsewhere
    refuses the drain too, in the automatic path as well
    (`host_release.governance_drain_blocker`, canon §11). `force_reason` (the
    CLI's `--force REASON`) records an explicit override in the journal.

    #8553: a live guest (offload) lease defers the drain
    ([`GuestDrainDeferred`]) and leaves a pending marker that refuses every
    new guest job; `force_reason` revokes the leases instead, and each client
    cancels its job at its next renewal. A declared lending host (Host card or
    `runs_interface`) must also prove from its own fresh reading that its
    installed guest shell enforces the lease and that no guest job runs (old
    clients and old shells included); without that proof the drain is deferred
    the same way. #9585: the shell proof is its exact release digest or a
    `SHELL_PROTOCOL` at least `LEASE_PROTOCOL`, so a neighbouring release's
    shell does not hold the return during a staggered deployment; the
    deferral's reason stays in the pending marker (`ameesh host status`) and
    is journaled as `host.drain_deferred` when it changes. `force_reason` is
    the explicit override."""
    if not isinstance(host, str) or not NAME_RE.fullmatch(host):
        raise ValueError("invalid host name")
    if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int)
                                 or not 30 <= duration <= 7 * 86400):
        raise ValueError("drain duration outside 30 seconds..7 days")
    if actor is None:
        # #9831: the avatar of a human executes an authorized host operation.
        actor = work.corrector(cfg, db, avatar=True)
    elif not actor.startswith(work.HUMAN_PREFIX):
        raise ValueError("drain: an explicit actor is a human (human:<id>)")
    if force_reason is not None:
        if not isinstance(force_reason, str) or not force_reason.strip():
            raise ValueError('--force requires a non-empty reason')
        force_reason = force_reason.strip()
        if len(force_reason) > 500:
            raise ValueError('--force reason must be at most 500 characters')
    critical = set(critical) | critical_names(cfg, db)
    # #4148: only an external adapter requires the durable claim gate; without
    # one, `draining` alone closes claims and `returning` must reopen at once
    # for an old binary's agents to come home.
    from . import canon as canon_mod
    from . import host_release
    try:
        configured = bool(canon_mod.configured(cfg))
    except Exception:  # unreadable configuration: fail closed
        configured = True
    try:
        canons = work.configured_canons(cfg)
    except Exception:  # an unreadable canon must not reopen the gate
        canons = []
        configured = True
    from . import host_idle
    # #8033: an unreadable canon has two shapes here. `configured_canons`
    # renders [] when the load raises, and `Canon(readable=False)` with no
    # Host cards when `canon._load` itself caught the git/OS error. Either
    # way the cards are unknown and the services guard below cannot recognise
    # a protected host: refuse the drain instead of failing open (doubt →
    # sensitive, canon §8). Canon objects without the flag count as readable
    # (test doubles).
    unreadable = any(not getattr(canon, 'readable', True) for canon in canons)
    if configured and (not canons or unreadable):
        raise ValueError('drain refused: configured canon unreadable')
    if any(h.title == host and h.fiche.data.get('capacity') == host_idle.CAPACITY_SERVICES
           for canon in canons for h in canon.hosts):
        raise ValueError('drain refused: host carries protected services')
    # #8384: the guard that the R1 v3 of AG3 had to run by hand. It is read
    # before the hook and before the short-drain bound: a lot that would wake
    # the host at the adapter's first pass is the operator's problem to move,
    # not a race lost later. A host already draining/lost is idempotent: the
    # window is open, and repeating the command changes nothing.
    store = storage.of(db)
    controls = {str(row["host"]): row for row in store.host_lifecycle.listing()}
    current = controls.get(host)
    if force_reason is None and not (
            current and current.get("mode") in ("draining", "lost")):
        from . import planned_waits
        listing = store.operations.listing()
        lots = store.operations.open_lots_activity(None)
        holds = {str(row["host"]): row for row in store.hosts.holds()}
        now = time.time()
        frozen = planned_waits.frozen_wakes(
            db, lots, host=host, cfg=cfg, now=now, agents=listing)
        check = host_release.release_check(
            host, listing, lots,
            controls=controls,
            holds=holds,
            due=host_release.author_due_lots(store, listing, host),
            wake_until=host_release.drain_wake_until(
                now, duration, getattr(cfg, "idle_after_s", 1800.0)),
            frozen=frozen, held_lots=host_idle.held_lots(db, lots, cfg=cfg))
        if not check["ok"]:
            raise ValueError(host_release.release_check_text(check))
        # #10935/#11098: a drain releases the elected leases held on this
        # host, so it must not leave a governance role without a successor on
        # another host (canon §11). At mesh rest a stopped or idle-drained
        # burst candidate with a lifecycle hook is a valid successor.
        # `force_reason` overrides and is journaled.
        governance = host_release.governance_drain_blocker(
            db, host, cfg=cfg, canons=canons, listing=listing,
            controls=controls, holds=holds, now=now)
        if governance is not None:
            raise ValueError("drain refused: " + governance)
        unique = host_release.unique_capacity_drain_blocker(
            db, host, listing=listing, canons=canons,
            controls=controls, holds=holds, now=now)
        if unique is not None:
            raise ValueError("drain refused: " + unique)
    try:
        hook = host_release.hook_for(cfg, canons, host)
    except ValueError:
        hook = True  # ambiguous adapter config: fail closed
    if force_short_reason is not None:
        if not isinstance(force_short_reason, str) or not force_short_reason.strip():
            raise ValueError('--force-court requires a non-empty reason')
        force_short_reason = force_short_reason.strip()
        if len(force_short_reason) > 500:
            raise ValueError('--force-court reason must be at most 500 characters')
        if duration is None:
            raise ValueError('--force-court requires --for')
    if hook and duration is not None:
        from .storage.postgres.vm_adapter import Queue
        from . import resources
        wake = resources.finite_float(Queue(db).observed_wake_delay(host))
        if wake is None or wake <= 0:
            wake = 900.0
        quiet = max(cfg.idle_after_s, 2 * wake)
        minimum = quiet + wake
        if duration < minimum and force_short_reason is None:
            raise ValueError('drain refused: minimum %.0f seconds = max(idle_after %.0f, '
                             '2 * wake_delay %.0f) + wake_delay %.0f; '
                             'use --force-court REASON to override' %
                             (minimum, cfg.idle_after_s, wake, wake))
    # A configured canon that did not load may hold the only Host card with
    # the hook: fail closed rather than reopen the gate.
    close_claims = bool(hook) or (configured and not canons)
    # #8553 (B de cx2): a declared lending host must prove its guest shell is
    # updated and that no old guest job runs, even from a reading that
    # predates the measure; the storage gate reads the lender's own reading.
    interface, _origin = host_idle.runs_interface(cfg, canons, host)
    guest_lending = interface in (host_idle.RUNS_GUEST, host_idle.RUNS_LENDING)
    kwargs = {'guest_lending': guest_lending,
              'guest_evidence_age_s': staleness_s(
                  getattr(cfg, 'resource_interval', None))}
    if force_short_reason is not None:
        kwargs['force_short_reason'] = force_short_reason
    if force_reason is not None:
        kwargs['force_reason'] = force_reason
    return storage.of(db).host_lifecycle.drain(
        host, actor=actor, duration=duration, critical=critical,
        automatic=bool(automatic), close_claims=close_claims, **kwargs)


def undrain(cfg, db, host, *, actor=None, runner=None, clock=None):
    """#4148: return a withdrawn host in the strict order (`busy` first).

    #9832: the same authority as `drain` — the bound session's corrector (a
    human, an orchestrator, a design agent, or the avatar of a human, #9831)
    when no actor is given, or an authenticated human named explicitly (L87);
    an explicit agent name is refused. The automatic return (`--for`, the
    adapter, `reconcile`) does not go through this entry and is unchanged.
    """
    from . import host_release
    if not isinstance(host, str) or not NAME_RE.fullmatch(host):
        raise ValueError("invalid host name")
    if actor is None:
        # #9831: the same avatar authority as `drain`.
        actor = work.corrector(cfg, db, avatar=True)
    elif not actor.startswith(work.HUMAN_PREFIX):
        raise ValueError("undrain: an explicit actor is a human (human:<id>)")
    kwargs = {} if clock is None else {"clock": clock}
    return host_release.request_return(cfg, db, host, actor=actor,
                                       runner=runner, reason="operator undrain",
                                       **kwargs)


def wake_automatic(cfg, db, *, actor=None):
    """#8419: request the return of every automatically withdrawn host.

    The owner's `ameesh host wake --all`: a manual drain is an operator
    window and is left alone (`ameesh host undrain HOST` ends it); a lost
    host needs a verified `reconcile`, never a wake. Returns one row per
    selected host, a refusal named in `error` instead of stopping the others.
    """
    from . import host_release
    if actor is None:
        # #9831: an avatar may wake the hosts of an authorized cycle.
        actor = work.corrector(cfg, db, avatar=True)
    api = storage.of(db).host_lifecycle
    out = []
    for control in sorted(api.listing(), key=lambda row: str(row.get("host"))):
        if not control.get("automatic"):
            continue
        if control.get("mode") != "draining":
            # `returning` already asks for its return; `available` is back;
            # `lost` needs a verified reconcile, never a wake.
            continue
        try:
            row = host_release.request_return(cfg, db, control["host"], actor=actor,
                                              reason="automatic wake (--all)")
        except ValueError as exc:
            out.append({"host": control["host"], "error": str(exc)})
            continue
        if row is not None:
            out.append(row)
    return out


def enter_draining(cfg, db, host, *, actor, runner=None):
    """Emit the `draining` acknowledgement of a withdrawal (best effort).

    Used by the command after a manual drain; the runner scanner retries
    whatever this pass could not do, and a failure keeps claims closed."""
    from . import host_release
    return host_release.enter_draining(cfg, db, host, actor=actor,
                                       runner=runner)


def critical_names(cfg, db, *, canons=None):
    """Declared critical agents and every agent L242c treats as critical.

    #3643: the roles are each canon's `critical_roles` (`federation.yaml`; the
    code default applies when it declares none), never a list kept here. An
    organisation that leaves `relecture` out (manaty/home#179) therefore no
    longer counts its reviewers as critical when the host is drained.

    #3641: the verdict comes from `sous_utilisation.critical_verdict`, the
    same safe reading as the runner and the auditor (#424): a canon whose
    owner cannot be read (or is only partly read) falls back to the last
    recorded verdict, and to critical when none is known; the auditor persona
    is critical without a card. A role list kept here could only lose those
    cases silently.
    """
    from . import canon as canon_mod, sous_utilisation
    names = set(getattr(cfg, "critical_agents", ()) or ())
    # #4377: a caller that already holds every configured canon passes them
    # (`host_idle._complete_canons`); otherwise the all-or-nothing read.
    canons = list(canons) if canons is not None else work.configured_canons(cfg)
    try:
        # A canon configured but unreadable yields no loaded canon; it is
        # still a configured canon, and its agents must fall back to the last
        # verdict (or critical), never to "no canon on this host".
        configured = bool(canons) or bool(canon_mod.configured(cfg))
    except Exception:  # noqa: BLE001 - an unreadable configuration is not "no canon"
        configured = True
    known = sous_utilisation.critical_memory(cfg)
    # #5982 : la vue complète du registre (jusqu'à 3,3 s) n'apportait que le
    # nom et le canon ; le verdict se lit sur les fiches, hors SQL. Appelé
    # toutes les 60 s par chaque exécuteur.
    for agent in registry.critical_rows(db):
        verdict, _unknown = sous_utilisation.critical_verdict(
            agent, canons, configured=configured,
            known=sous_utilisation.remembered(known, agent["name"]))
        if verdict:
            names.add(agent["name"])
    return names


def reconcile(cfg, db, host, *, actor=None):
    """#3035: verified reopening of a lost host, for a lifecycle pass or the command.

    The proof is database state read under the host gate lock (readings in
    database time covering one detection window without a hole, origins home
    and unfenced, no active handoff, no recovery attempt since the loss),
    never the returning machine's own declaration. A live lease of an agent
    that is home is the returning host's own runner and does not block the
    proof (#3180); a recovery that moved the agent elsewhere still closes it.
    A refusal names the missing proof instead of forcing the host open.
    """
    if not isinstance(host, str) or not NAME_RE.fullmatch(host):
        raise ValueError("invalid host name")
    if actor is None:
        # #9831: an avatar may reconcile an authorized host cycle.
        actor = work.corrector(cfg, db, avatar=True)
    fresh_within = max(180, int(getattr(cfg, "resource_interval", 60) * 3))
    return storage.of(db).host_lifecycle.reconcile_loss(
        host, actor=actor, fresh_within=fresh_within)


def _prerequisite_gaps(adapter, requirements_for):
    """The same named prerequisites for ``readiness`` and ``advance_host``."""
    missing = []
    if adapter is None:
        missing.append("helper:L232b")
    if requirements_for is None:
        missing.append("requirements:L232c")
    return missing


def readiness(db, agent, target, *, adapter=None, requirements_for=None, account=None):
    """Evaluate helper inventory and host-scoped logins, exposing only named gaps.

    ``account`` is the frozen plan account for a post-switch step: the switch
    clears the registry's ``session_account``, so re-reading it would refuse
    the exact account the operation was admitted with (H4 freezes it in the
    plan). Without an override the registry value is used, as for a new plan.
    """
    if account is None:
        account = agent.get("session_account") or ""
    required = host_preflight.Requirements(target, agent["harness"], account)
    missing = _prerequisite_gaps(adapter, requirements_for)
    if requirements_for is not None:
        try:
            required = requirements_for(dict(agent, session_account=account), target)
        except Exception:
            # A refused agent/host identity is the same prerequisite as an
            # absent factory: named, never a raw factory diagnostic.
            return {"host": target, "ready": False,
                    "missing": sorted(set(missing + ["requirements:L232c"]))}
        if (not isinstance(required, host_preflight.Requirements) or required.host != target
                or required.harness != agent["harness"]):
            raise ValueError("requirements must name the agent's harness and receiving host")
    inventory = None
    if adapter is not None:
        try:
            inventory = adapter.inventory(target)
        except Exception:
            missing.append("host_inventory:" + target)
    result = host_preflight.check(required, inventory, storage.of(db).credentials.listing(target))
    result["missing"] = sorted(set(result["missing"] + missing))
    result["ready"] = not result["missing"]
    return result


class _ReadyAdapter:
    def __init__(self, db, adapter, requirements_for):
        self.db, self.adapter, self.requirements_for = db, adapter, requirements_for

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def revalidate(self, op):
        agent = registry.get(self.db, op["agent"])
        # H4 freezes the exact account in the plan; after the switch the
        # registry's session_account is cleared, so readiness must use the
        # frozen value for every post-switch step.
        if agent is None or not readiness(
                self.db, agent, op["target"], adapter=self.adapter,
                requirements_for=self.requirements_for,
                account=op["plan"].get("account"))["ready"]:
            return False
        # A return request supersedes a move still on the source. Once the
        # target may have work, complete reconciliation there before return.
        checkpoint = op["evidence"].get("held_at", op["state"]) if op["state"] == "held" else op["state"]
        if checkpoint not in ("switched", "activated", "verified"):
            plan = op["plan"]
            if "lifecycle_host" not in plan:
                return False
            control = storage.of(self.db).host_lifecycle.get(plan["lifecycle_host"])
            expected = {"host_drain": "draining", "host_return": "returning", "host_loss": "lost"}[plan["reason"]]
            if not control or control["mode"] != expected or control["generation"] != plan["lifecycle_generation"]:
                return False
        return self.adapter.revalidate(op)


def complete_returns(db, *, hosts=None):
    """#4435: close the returns whose claims the release scanner reopened.

    A host without a long-running executor of its own (a one-shot `--once`
    run, a mediated host whose scanner is the server) would otherwise stay
    `returning` after its claims are open: the resource pass that calls
    `advance_host` never comes. The storage guard still requires every origin
    home and unfenced, so this only finishes a return that is truly done.
    """
    api = storage.of(db).host_lifecycle
    wanted = None if hosts is None else set(hosts)
    done = []
    for control in api.listing():
        if wanted is not None and control["host"] not in wanted:
            continue
        if control.get("mode") != "returning" or not control.get("claims_open"):
            continue
        if api.complete_return(control["host"], control["generation"]):
            done.append(control["host"])
    return done


def advance_host(db, host, *, limits_for, adapter=None, requirements_for=None):
    """One critical-first controller pass; no host effect without the enrolled helper."""
    api = storage.of(db)
    # #4148: never open claims here; the runner already expired with
    # closed claims, and a due planned return must wait for `busy`.
    api.host_lifecycle.expire_returns(open_claims=False)
    control = api.host_lifecycle.get(host)
    if not control or control["mode"] not in ("draining", "returning", "lost"):
        return []
    outcomes = []
    for origin in api.host_lifecycle.agents(host, control["generation"]):
        agent = registry.get(db, origin["agent"])
        if not agent or agent.get("mode") != "execute" or agent.get("status") == "stopped":
            continue
        # L165 (EP1) : un rôle élu se reprend par élection (bail expiré), sans
        # preuve de source L232e ; il n'a rien à faire dans un handoff.
        if agent.get("releve") in ("election", "preference"):    # #7048
            continue
        demand = api.host_lifecycle.demand(agent["name"], agent["host"])
        op = api.handoffs.active(agent["name"])
        missing = _prerequisite_gaps(adapter, requirements_for)
        if adapter is not None and op:
            if (control["mode"] == "lost" and op["source"] == host
                    and op["plan"].get("reason") != "host_loss"):
                try:
                    op = handoffs.promote_loss(db, op["id"], adapter) or op
                except handoffs.HandoffError:
                    missing.append("handoff_requires_reconciliation")
                    api.host_lifecycle.progress(host, control["generation"], agent["name"],
                                                operation=op["id"], missing=missing)
                    outcomes.append({"agent": agent["name"], "operation": op, "missing": missing})
                    continue
            wrapped = _ReadyAdapter(db, adapter, requirements_for)
            if control["mode"] == "returning" and op["plan"].get("reason") == "host_drain":
                checkpoint = op["evidence"].get("held_at", op["state"])
                if checkpoint not in ("switched", "activated", "verified"):
                    op = handoffs.cancel(db, op["id"], wrapped)
                else:
                    op = handoffs.advance(db, op["id"], wrapped)
            else:
                op = handoffs.advance(db, op["id"], wrapped)
        elif adapter is not None and demand:
            def ready(row, target):
                result = readiness(db, row, target, adapter=adapter, requirements_for=requirements_for)
                missing.extend(result["missing"])
                return result
            candidate = handoffs.plan(db, agent, limits_for=limits_for, demand=demand, readiness_for=ready)
            if candidate:
                try:
                    repository = adapter.repository(agent)
                    op = handoffs.request(db, candidate, repository=repository)
                    missing = []
                except (handoffs.HandoffError, AttributeError):
                    missing.append("source_lease_or_repository:" + agent["name"])
            elif not missing:
                reading = api.hosts.latest(host)
                if (demand["reason"] == "host_loss" and reading
                        and time.time()-reading["sampled_ts"] < demand["loss_after"]):
                    missing = ["source_loss_grace"]
                else:
                    missing = ["fresh_admitted_capacity"]
        if op and op["state"] == "held":
            missing.append("handoff_requires_reconciliation")
            if op["plan"].get("reason") == "host_loss" and not op["evidence"].get("source_recovered"):
                missing.append("source_quiescence_and_published_checkpoint")
        if not op and origin.get("operation"):
            op = api.handoffs.get(origin["operation"])
        api.host_lifecycle.progress(host, control["generation"], agent["name"],
                                    operation=op["id"] if op else None, missing=sorted(set(missing)))
        outcomes.append({"agent": agent["name"], "operation": op, "missing": sorted(set(missing))})
    if control["mode"] == "returning":
        api.host_lifecycle.complete_return(host, control["generation"])
    return outcomes


def recovery_hint(host, interval=60):
    return ("Publish every minute for at least %ss; for permanent moves use "
            "ameesh host reattach %s AGENT --to NEW_HOST; then ameesh host reconcile %s"
            % (int(staleness_s(interval)), host, host))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ameesh host")
    commands = parser.add_subparsers(dest="command", required=True)
    withdraw = commands.add_parser("drain", help="close new turns and prepare agents' evacuation")
    withdraw.add_argument("host")
    withdraw.add_argument("--for", dest="duration", help="request return after this duration, e.g. 8h")
    withdraw.add_argument("--force-court", metavar="REASON", help="override the short-drain bound with a reason")
    withdraw.add_argument("--force", metavar="REASON",
                          help="override the release-check and governance guards with a traced reason")
    withdraw.add_argument("--actor", help="who drains (human:<id>) from an unbound terminal")
    restore = commands.add_parser("undrain", help="reopen the host and request agents' return")
    restore.add_argument("host")
    restore.add_argument("--actor", help="who reopens (human:<id>) from an unbound terminal")
    wake = commands.add_parser(
        "wake", help="request the return of automatically drained hosts")
    wake.add_argument("host", nargs="?")
    wake.add_argument("--all", action="store_true", dest="all_hosts",
                      help="every automatically drained host (manual drains are left alone)")
    wake.add_argument("--actor", help="who wakes (human:<id>) from an unbound terminal")
    recovered = commands.add_parser(
        "reconcile", help="verified reopening of a lost host whose readings returned")
    recovered.add_argument("host")
    recovered.add_argument("--actor", help="who reconciles (human:<id>) from an unbound terminal")
    attach = commands.add_parser("reattach", help="accept an already moved agent's permanent new home")
    attach.add_argument("host", help="lost origin host")
    attach.add_argument("agent")
    attach.add_argument("--to", required=True, dest="target")
    attach.add_argument("--actor", help="authenticated human or governance actor")
    status = commands.add_parser("status", help="show durable drain and return progress")
    status.add_argument("host", nargs="?")
    args = parser.parse_args(argv)
    cfg = config.load()
    db = db_mod.connect(cfg)
    try:
        api = storage.of(db).host_lifecycle
        if args.command == "drain":
            duration = estimates.parse(args.duration) * 60 if args.duration else None
            # An explicit --actor is authenticated like every other correction:
            # a bound agent session must not claim a human's name.
            actor = work.corrector(cfg, db, args.actor) if args.actor else None
            result = drain(cfg, db, args.host, duration=duration, actor=actor,
                           force_short_reason=args.force_court,
                           force_reason=args.force)
            # #4148: best-effort adapter acknowledgement; the runner scanner
            # retries, and a failure keeps the claims closed.
            result = enter_draining(cfg, db, args.host,
                                    actor=(actor or result.get("actor") or "ameesh")) or result
        elif args.command == "undrain":
            # #4148: the `busy` hook answers before any claim reopens.
            # #9832: an explicit --actor is a human at an unbound terminal;
            # without it, `undrain` resolves the session's own authority (a
            # human, an orchestrator or a design agent), as `drain` does.
            actor = work.corrector(cfg, db, args.actor) if args.actor else None
            result = undrain(cfg, db, args.host, actor=actor)
            if result is None:
                raise ValueError("host has no drain request")
        elif args.command == "wake":
            if args.all_hosts and args.host:
                raise ValueError("host wake: name a host or --all, not both")
            if not args.all_hosts and not args.host:
                raise ValueError("host wake: name a host or --all")
            if args.all_hosts:
                # #9831: the avatar of a human may wake an authorized cycle.
                actor = work.corrector(cfg, db, args.actor, avatar=True)
                result = wake_automatic(cfg, db, actor=actor)
            else:
                # #9832: same explicit-actor rule as `undrain`.
                actor = work.corrector(cfg, db, args.actor) if args.actor else None
                result = undrain(cfg, db, args.host, actor=actor)
                if result is None:
                    raise ValueError("host has no drain request")
        elif args.command == "reattach":
            for name in (args.host, args.agent, args.target):
                if not NAME_RE.fullmatch(name):
                    raise ValueError("invalid host or agent name")
            result = api.reattach(args.host, args.agent, args.target,
                                  actor=work.corrector(cfg, db, args.actor))
        elif args.command == "reconcile":
            result = reconcile(cfg, db, args.host,
                               actor=work.corrector(cfg, db, args.actor,
                                                    avatar=True))
        elif args.host:
            row = api.get(args.host)
            if row is not None:
                # #4148: the acknowledged adapter transitions are the evidence
                # an operator reads; one line per generation and state.
                row["transitions"] = api.transition_journal(args.host)
                # #8069: the VM health producer reads the probe of a closed
                # return here, the only runner then able to hold a lease.
                from .storage.postgres.vm_adapter import Queue
                row["return_probe"] = Queue(db).return_probe(args.host)
                # #9585: the cause of a deferred drain stays visible after
                # the command returned; only a live marker is shown.
                row["guest_drain"] = api.guest_drain(args.host)
            result = [row]
        else:
            result = api.listing()
        if args.command == "status":
            for row in result:
                if row and row.get("mode") == "lost":
                    row["next_action"] = recovery_hint(row["host"], cfg.resource_interval)
        elif args.command == "reconcile" and result.get("mode") == "lost" and not result.get("reconciled"):
            result["next_action"] = recovery_hint(args.host, cfg.resource_interval)
        print(json.dumps(result, ensure_ascii=False))
        if args.command == "wake" and args.all_hosts \
                and any("error" in row for row in result):
            return 1
        if args.command == "reconcile" and not (
                result.get("reconciled") or result.get("mode") == "available"):
            return 1
        return 0
    except (ValueError, work.WorkError, db_mod.DbError) as exc:
        print("host request refused: " + str(exc))
        return 1
    except GuestDrainDeferred as exc:
        # #8553: retried by the operator (or `--force REASON`, which revokes
        # the guest leases); the pending marker already closes admissions.
        print("host request deferred: " + str(exc))
        return 75
    finally:
        db.close()

# SPDX-License-Identifier: AGPL-3.0-only
"""Event-driven integration trains (#1467).

This module is deliberately not installed in the executor yet. Ports must
qualify historical authors/reviewers and use the pinned canon's promotion
authority before an enabled train can run. No lot note grants authority.

One call does bounded work, never waits for CI. The persisted state precedes
each external effect; a restart reconciles the same immutable plan. Every
recomposition (including a diagnostic half) gets its own complete CI.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from dataclasses import dataclass
from typing import Protocol

from . import merge_queue

SCHEMA = "ameesh-train/1"
TERMINAL = ("landed", "empty", "paused", "invalidated")
#: #7967: phases a dead packet reservation may terminalize without promotion.
#: `publishing` and `promoting` are excluded: a push or a merge may have left
#: the process, so only the pilot may conclude those (fail closed).
EXPIRABLE = ("ci-intent", "ci", "ready", "draining")
#: #10691: a dispatch recorded `unsent` (no `workflow run` call left) proves
#: that no dispatched run will come; this grace covers the runs a push
#: contract started at publication, which the API may list late.
DISPATCH_UNSENT_GRACE_S = 15 * 60.0
#: #10823 (règle mesh-design #261655) : une tête neutralisée « run
#: introuvable » est surveillée ce temps, un relevé par intervalle : tout run
#: apparu est annulé (au mieux) et signalé, jamais compté.
LATE_RUN_WATCH_S = 24 * 3600.0
LATE_RUN_RECHECK_S = 5 * 60.0
#: #11051 : un plan en `publishing` sous TrainObjectMissing garde #8480 (tête
#: d'un autre runner, récupérable) tant que la borne n'est pas atteinte : ces
#: passes ET cette durée depuis le premier constat. Au-delà, un plan sans feu
#: dont la référence distante est lue absente n'est jamais poussé : invalidé,
#: réservation rendue. Le service relit l'incident à cet intervalle.
OBJECT_MISSING_S = 30 * 60.0
OBJECT_MISSING_PASSES = 3


class TrainError(RuntimeError):
    """A missing proof or an uncertain effect: do not merge."""


class AbandonPending(TrainError):
    """The persisted plan was asked to stop before the remote push."""


class SuiteRefused(TrainError):
    """#7967 : la CI d'une tête a rendu un refus terminal.

    Le run est `completed` (le lecteur ne lève jamais ceci sur un run encore
    en cours ni sur une lecture impossible) mais sa suite requise manque, a
    été annulée, ne nomme pas le workflow appelé au head exact (#7971) ou ne
    prouve pas son résultat. Attendre un autre résultat retiendrait la cible
    pour rien : le plan est terminé sans promotion, et la coupure due
    recompose."""


class PrevalidationRed(TrainError):
    """La prévalidation de la composition a exécuté la sélection et un test a
    échoué : un résultat, pas une réponse perdue.

    L'Engine ne doit pas la confondre avec une publication incertaine (qui
    garde `publishing`, la réservation et rejoue la même composition à chaque
    événement) : le paquet est arrêté (`paused`, terminal) et la réservation
    est rendue par le `finally` de `step`."""


class PublicationRefused(TrainError):
    """#6978 : un refus local et déterministe avant tout effet distant (contrat
    CI audité absent ou différent à la tête du plan) : la même composition
    immuable serait refusée à l'identique à chaque passe.

    Ce n'est pas une réponse perdue : l'Engine invalide le plan (terminal,
    réservation rendue) au lieu de garder `publishing` jusqu'à la date limite.
    Une indisponibilité de prévalidation n'en est pas une (non bloquante)."""


class TrainObjectMissing(TrainError):
    """#8480 : un commit du plan (tête gelée, base) reste absent du clone de
    ce moteur après le fetch borné de la branche d'intégration et de la cible.

    Le clone est propre au propriétaire de la réservation : un plan composé
    et publié par un autre runner n'y existe pas tant qu'il n'est pas
    récupéré. Absent après ce fetch, c'est un incident nommé : le plan reste
    dans sa phase de reprise (`draining` ou `publishing`), sa réservation reste
    tenue et le pilote est prévenu une fois par commit manquant.

    #11051 : en `publishing`, cette attente est bornée (`OBJECT_MISSING_S`,
    `OBJECT_MISSING_PASSES`) ; au-delà, une tête jamais poussée (ni feu, ni
    référence distante) termine le plan et rend la réservation."""
    def __init__(self, plan_id, sha, why):
        super().__init__(why)
        self.incident = dict(kind="train-object-missing", plan=plan_id, sha=sha)


class DispatchNotSent(TrainError):
    """#10691 : le dispatch de la CI du paquet a échoué avant tout appel
    `workflow run` (lecture du contrat audité, de la liste due, clone) : aucun
    run n'est parti. Contrairement à un dispatch incertain (réponse perdue,
    jamais rejoué), il se rejoue sans risque à la passe suivante.

    Le paquet 1633 de nexlink (16/12) : la lecture `gh api` a échoué au
    dispatch, le plan a glissé en `draining` sans run, et y restait sans
    issue ni alerte avant deux heures."""


class MemberDeferred(TrainError):
    """A named composition exclusion, never an accusation or queue ejection."""
    def __init__(self, row, reason):
        super().__init__(reason)
        self.admission = identity(row)


class HolderFirst(MemberDeferred):
    """#10854 : `row` attend un numéro de migration tenu par le lot `holder`,
    membre plus loin dans la même composition. La composition l'essaie avant
    `row` ; ailleurs qu'à la composition, c'est un report ordinaire de `row`."""
    def __init__(self, row, reason, holder: int):
        super().__init__(row, reason)
        self.holder = int(holder)


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    # Build/beta: a ready lot starts a packet as soon as no packet is in
    # progress. There is no compiled packet calendar (#9866, owner decision
    # #244975 a): the target reservation still guarantees one packet CI at a
    # time. The count/interval limits remain for the historical non-beta mode.
    build_beta: bool = True
    interval_s: int = 3600
    threshold: int = 5
    # No implicit extra CI for the packet-replaces-lot-CI rule (canon §12).
    ci_mode: str = "packet"
    max_failures: int = 8
    #: #10823 : `train.run_unfindable_seconds` du canon compilé, la borne
    #: après la poussée confirmée au-delà de laquelle un run attendu et
    #: introuvable est neutralisé (défaut du lecteur : 30 min).
    run_unfindable: int = 1800

    def __post_init__(self):
        if self.ci_mode not in ("packet", "targeted"):
            raise ValueError("ci_mode: packet | targeted expected")
        if self.build_beta and self.ci_mode != "packet":
            raise ValueError("build/beta requires packet CI without per-lot CI")
        if self.interval_s <= 0 or self.threshold <= 0 or self.max_failures <= 0 \
                or self.run_unfindable <= 0:
            raise ValueError("positive train limits expected")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


def evidence(proof) -> dict:
    """The admission evidence, without the canon commit it was read at.

    The evidence is the review requirement of each member: class, count,
    classified paths, named rules and the historical verdicts. The policy
    commit is provenance, not evidence: a canon pin may move while a packet
    is in flight, and a move that leaves every requirement identical — for
    instance a `packets.cutoffs`-only change — must not throw that packet
    away (#8067). Any change that touches a member's requirement still
    changes its proof and refuses the plan.
    """
    trimmed = copy.deepcopy(proof)
    members = trimmed.get("members") if isinstance(trimmed, dict) else None
    for member in members or ():
        policy = member.get("policy") if isinstance(member, dict) else None
        if isinstance(policy, dict):
            policy.pop("policy_commit", None)
    return trimmed


def evidence_drift(before, after, *, limit: int = 3) -> str:
    """#11104 : les chemins où deux preuves d'admission diffèrent, bornés.

    Lu sur `evidence()` (sans le commit de politique), par lot membre :
    `#11094 history.reviews.gate.accepted`. Sert au diagnostic seulement ;
    la décision reste la comparaison exacte des empreintes."""
    paths: list[str] = []

    def walk(a, b, path):
        if len(paths) > limit:
            return
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b), key=str):
                walk(a.get(key), b.get(key), path + [str(key)])
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for index, (x, y) in enumerate(zip(a, b)):
                walk(x, y, path + [str(index)])
        elif a != b:
            paths.append(".".join(path) or "proof")

    # La preuve persistée est relue du JSON (listes), la fraîche porte des
    # tuples (`identity`) : comparer les deux sous la même forme JSON.
    old, new = (json.loads(json.dumps(evidence(proof), default=str))
                for proof in (before, after))
    olds = {(m.get("admission") or [None])[0]: m for m in (old.get("members") or ())
            if isinstance(m, dict)} if isinstance(old, dict) else {}
    news = {(m.get("admission") or [None])[0]: m for m in (new.get("members") or ())
            if isinstance(m, dict)} if isinstance(new, dict) else {}
    for lot in sorted(set(olds) | set(news), key=str):
        before_paths = len(paths)
        walk(olds.get(lot), news.get(lot), [])
        paths[before_paths:] = ["#%s %s" % (lot, p) for p in paths[before_paths:]]
    if isinstance(old, dict) and isinstance(new, dict):
        walk({k: v for k, v in old.items() if k != "members"},
             {k: v for k, v in new.items() if k != "members"}, [])
    if not paths:
        return "difference unreadable"
    shown = paths[:limit]
    return ", ".join(shown) + (" …" if len(paths) > limit else "")


def identity(row: dict) -> tuple:
    """Requeueing the same SHA must still invalidate an old admission."""
    return tuple(row[k] for k in ("work_item_id", "generation", "target", "frozen_id",
                                  "frozen_sha", "source"))


def ordered(rows: list[dict], dependencies: list[dict]) -> list[dict]:
    """Stable queue order, with prerequisites first; blocked/cyclic lots wait.

    `dependencies` is the unbounded storage read, including finished edges.
    An absent open prerequisite is never assumed to be merged.
    """
    remaining = sorted(rows, key=lambda r: (r.get("priority") or 2,
                                            r.get("rank") or math.inf,
                                            r.get("queued_ts") or 0,
                                            r["work_item_id"]))
    needs: dict = {}
    for edge in dependencies:
        if edge["blocking"]:
            needs.setdefault(int(edge["work_item_id"]), set()).add(int(edge["blocker_id"]))
    done, result = set(), []
    while remaining:
        ready = next((r for r in remaining if needs.get(int(r["work_item_id"]), set()) <= done),
                     None)
        if ready is None:
            break
        result.append(ready)
        done.add(int(ready["work_item_id"]))
        remaining.remove(ready)
    return result


def kept_in_order(rows: list[dict], dependencies: list[dict]) -> list[dict]:
    """#10854 : the rows `ordered` keeps, in their own order. A composition
    that tried a holder first keeps that order when another member leaves."""
    kept = {identity(r) for r in ordered(rows, dependencies)}
    return [r for r in rows if identity(r) in kept]


def consistent(rows: list[dict], dependencies: list[dict]) -> bool:
    """#10854 : every row is admissible and follows its prerequisites among
    `rows`; the queue rank is not imposed (a holder may have been tried first)."""
    if kept_in_order(rows, dependencies) != rows:
        return False
    at = {int(r["work_item_id"]): index for index, r in enumerate(rows)}
    return all(at[int(edge["blocker_id"])] < at[int(edge["work_item_id"])]
               for edge in dependencies
               if edge["blocking"] and int(edge["work_item_id"]) in at
               and int(edge["blocker_id"]) in at)


def _admitted(ports, rows: list[dict], at: float) -> list[dict]:
    """Rows admissible at the pass instant, through the port or its queue fallback."""
    admitted = getattr(ports, "admitted", None)
    if callable(admitted):
        return admitted(rows, at)
    return [r for r in rows if float(r["queued_ts"]) <= at]


def due(rows: list[dict], now: float, policy: Policy, *, last_started: float = 0,
        recompose: bool = False, chain: bool = False) -> bool:
    if not rows:
        return False
    if policy.build_beta:
        # #9866 (owner decision #244975 a): the packet starts as soon as a lot
        # is ready, with no compiled cutoff. Callers already excluded the rows
        # that are not admissible at this pass and the members of a landed
        # packet; the target reservation still serializes one packet CI.
        return True
    if recompose or chain:
        return True
    # First train: at most an hour from the oldest admitted lot. Subsequent
    # trains: at most an hour since the preceding train, never an idle burst.
    since = max(last_started, min(float(r["queued_ts"]) for r in rows))
    return len(rows) >= policy.threshold or now - since >= policy.interval_s


class Ports(Protocol):
    """Trusted adapters; implementations must fail closed on unreadable facts.

    `qualify` checks exact freeze, all historical author/reviewer families,
    unresolved B/P2-sensitive, delta reviews, protected/release targets, fire
    (including withdrawal) and targeted CI only in that policy mode. It
    returns JSON evidence, not a boolean inferred from the latest verdict.
    `admitted` (#2965, optional) filters the queue rows to those admissible at
    the pass instant: the rows the train enrolled itself are dated by the
    admissibility instant of their admission proof, every other admission by
    its own queue instant. `authorize` binds
    (source,target,base,head,tree,members,proof) to the compiled merge policy,
    or to a named pilot fire when that policy requires one. Named-fire
    withdrawal is serialized with `promote`. `delivered` (#7885) is a
    read-only lifecycle fact: every plan member already reached a terminal
    delivery state outside this train, so the plan can no longer produce an
    effect and must not keep the reservation waiting for a CI that can never
    be promoted.
    """
    def acquire(self, epoch: int | None) -> int | None: ...
    def release(self, epoch: int) -> None: ...
    def load(self) -> dict | None: ...
    def save(self, state: dict, expected: int, epoch: int) -> dict: ...
    def target(self) -> str: ...
    def entries(self) -> list[dict]: ...
    def admitted(self, rows: list[dict], at: float) -> list[dict]: ...
    def dependencies(self, rows: list[dict]) -> list[dict]: ...
    def qualify(self, rows: list[dict], base: str, mode: str) -> dict: ...
    def sync(self, base: str) -> dict | None: ...
    def compose(self, base: str, rows: list[dict], nonce: str,
                sync: dict | None = None) -> dict: ...
    def validate_transports(self, plan: dict) -> list[dict]: ...
    def publish(self, plan: dict, epoch: int) -> None: ...
    def published(self, plan: dict) -> str: ...
    def remote_head(self, plan: dict) -> str: ...
    def delivered(self, plan: dict) -> bool: ...
    def start_ci(self, plan: dict) -> None: ...
    def ci(self, plan: dict) -> dict: ...
    def authorize(self, plan: dict) -> dict: ...
    def promote(self, plan: dict, fire: dict, epoch: int) -> None: ...
    def reconcile(self, plan: dict, fire: dict, epoch: int) -> dict: ...
    def quarantine(self, rows: list[dict], reason: str, epoch: int) -> None: ...
    def notify(self, reason: str, state: dict) -> None: ...


class Engine:
    def __init__(self, ports: Ports, *, source: str, target: str, policy: Policy,
                 clock=time.time):
        self._clock = clock
        self.ports, self.source, self.target, self.policy = ports, source, target, policy
        self.epoch: int | None = None
        #: #10823 : runs apparus pour une tête neutralisée, vus à cette passe
        self.late_runs: list[dict] = []

    def _save(self, state: dict) -> dict:
        phase = state.get("phase")
        if phase != self._saved_phase:
            state["phase_started_ts"] = self._clock()
        result = self.ports.save(state, int(state.get("revision", 0)), self.epoch)
        self._saved_phase = phase
        return result

    def _held(self):
        if self.ports.acquire(self.epoch) != self.epoch:
            raise TrainError("target reservation lost")

    def _reconcile_member_settlement(self, state, now):
        """#11542 : file durable de livraison des membres d'un train atterri.

        Enrôle les membres du plan en phase `landed` (y compris un plan déjà
        atterri avant le déploiement du correctif), puis retente chaque entrée
        non soldée. Rend `(état, modifié)` ; l'appelant sauvegarde l'état.
        """
        settle = getattr(self.ports, "settle_pending", None)
        # Un port factice (Mock) expose n'importe quel attribut : seule la
        # valeur booléenne True du port réel déclare le règlement des membres.
        if not callable(settle) \
                or getattr(self.ports, "settles_members", False) is not True \
                or not isinstance(state, dict):
            return state, False
        pending = [copy.deepcopy(e) for e in state.get("settlement_pending") or ()
                   if isinstance(e, dict)]
        plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
        plan_id = plan.get("id")
        enroll = bool(state.get("phase") == "landed" and plan_id
                      and state.get("settlement_plan") != plan_id)
        # Sans enrôlement ni file en attente, rien ne change : on rend l'état
        # d'origine sans copie (les étapes suivantes poursuivent sur place).
        if not pending and not enroll:
            return state, False
        dirty = False
        state = dict(state)
        if enroll:
            known = {(e.get("plan"), e.get("lot"), e.get("frozen_id"), e.get("head"))
                     for e in pending}
            for member in plan.get("members") or ():
                if not isinstance(member, dict) or member.get("work_item_id") is None:
                    continue
                lot = int(member["work_item_id"])
                target = (merge_queue._remote_branch(member.get("target") or "")
                          or merge_queue._remote_branch(plan.get("target") or "")
                          or self.target)
                entry = dict(lot=lot, generation=member.get("generation"),
                             target=target, queue_target=member.get("target"),
                             frozen_id=member.get("frozen_id"),
                             frozen_sha=member.get("frozen_sha") or "",
                             head=plan.get("head") or "", plan=plan_id,
                             added_ts=now)
                key = (entry["plan"], entry["lot"], entry["frozen_id"], entry["head"])
                if key not in known:
                    pending.append(entry)
                    known.add(key)
            state["settlement_plan"] = plan_id
            state["settlement_pending"] = pending
            dirty = True
        if not pending:
            return state, dirty
        try:
            remaining, errors = settle(pending, now=now)
        except Exception as exc:  # noqa: BLE001 - the merge fact stays written
            errors = ["lot settlement pass failed: %s: %s"
                      % (type(exc).__name__, str(exc)[:200])]
            remaining = pending
        state["settlement_pending"] = [dict(e) for e in remaining or ()
                                       if isinstance(e, dict)]
        if errors:
            self.ports.notify("train member landing record incomplete: "
                              + "; ".join(str(e) for e in errors), state)
        return state, True

    def _plan(self, state, members, now, *, diagnostic=False, suspects=None,
              preflight=True):
        if preflight and not diagnostic:
            # #10879 : lire la réservation de migration avant le balayage
            # d'auteurs de `qualify` ; un membre bloqué est reporté au même
            # motif que le compose, sans coût de qualification.
            precheck = getattr(self.ports, "precheck", None)
            if callable(precheck):
                precheck(members, state["base"])
        proof = self.ports.qualify(members, state["base"], self.policy.ci_mode)
        if not isinstance(proof, dict) or not proof:
            raise TrainError("missing structured admission evidence")
        number = len(state["attempts"]) + 1
        nonce = digest([self.source, self.target, state["base"], state["started_ts"],
                        [identity(r) for r in members], proof, number])
        sync = self.ports.sync(state["base"])
        merged = (self.ports.compose(state["base"], members, nonce, sync=sync)
                  if sync is not None
                  else self.ports.compose(state["base"], members, nonce))
        # The adapter refuses conflicts unless their exact merged delta is
        # reviewed. No implicit rerere approval and no inferred CI transfer.
        for field in ("head", "tree"):
            value = merged.get(field, "")
            if not merge_queue._HEX.fullmatch(value) or len(value) not in (40, 64):
                raise TrainError("compose returned no full %s" % field)
        token = digest([self.source, self.target, state["base"],
                        [identity(r) for r in members], merged, proof, number])
        plan = dict(schema=SCHEMA, source=self.source, target=self.target, base=state["base"],
                    members=copy.deepcopy(members), proof=proof, head=merged["head"],
                    tree=merged["tree"], diagnostic=diagnostic,
                    suspects=copy.deepcopy(suspects if suspects is not None else members),
                    nonce=nonce,
                    branch="integration/train-%s-%s" % (state["stamp"], token[:16]),
                    id=token, created_ts=now)
        if sync is not None:
            receipt = merged.get("sync")
            if not isinstance(receipt, dict) or receipt.get("ref") != sync.get("ref") \
                    or receipt.get("sha") != sync.get("sha") \
                    or receipt.get("base") != state["base"]:
                raise TrainError("compose returned no exact main sync receipt")
            for field in ("head", "tree"):
                value = receipt.get(field, "")
                if not merge_queue._HEX.fullmatch(value) or len(value) not in (40, 64):
                    raise TrainError("compose returned no full main sync %s" % field)
            plan["sync"] = copy.deepcopy(receipt)
        if "transports" in merged:
            if not isinstance(merged["transports"], list) or not merged["transports"]:
                raise TrainError("nonempty structured composition transports required")
            plan["transports"] = copy.deepcopy(merged["transports"])
        if "migrations" in merged:
            # #2400: the persisted mapping is what makes a reconstruction use
            # the same numbers instead of allocating again.
            entries = merged["migrations"]
            if not isinstance(entries, list) or not entries:
                raise TrainError("nonempty structured composition migrations required")
            known = {r["work_item_id"] for r in members}
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("work_item_id") not in known:
                    raise TrainError("composition migration mapping names an unknown member")
                if not all(isinstance(entry.get(field), int)
                           for field in ("reserved", "landed")):
                    raise TrainError("composition migration mapping needs reserved and "
                                     "landed numbers")
            plan["migrations"] = copy.deepcopy(entries)
        if preflight and not diagnostic:
            # #8305 : une source CI auditée n'est pas un conflit de fusion.
            # Le port nomme le SEUL lot dont le delta propre a introduit la
            # différence à la tête composée ; l'Engine le retire comme un
            # MemberDeferred et recompose les autres. Un arbre final conforme
            # est accepté avant cette attribution ; un héritage de base ou une
            # lecture Git impossible ne nomme personne (la porte de
            # publication, inchangée, tranche).
            hook = getattr(self.ports, "preflight", None)
            if callable(hook):
                hook(plan)
        state["plan"] = plan
        state["phase"] = "publishing"
        state["attempts"].append(dict(id=token, head=plan["head"], tree=plan["tree"],
                                      members=[r["work_item_id"] for r in members],
                                      diagnostic=diagnostic))
        return self._save(state)

    def _current(self, state):
        plan = state["plan"]
        if self.ports.target() != plan["base"]:
            raise TrainError("target changed during reserved CI: recompose and qualify again")
        current = {r["work_item_id"]: r for r in self.ports.entries()}
        for row in plan["members"]:
            other = current.get(row["work_item_id"])
            if other is None or identity(other) != identity(row):
                raise TrainError("member withdrawn, refrozen or requeued")
        proof = self.ports.qualify(plan["members"], plan["base"], self.policy.ci_mode)
        if digest(evidence(proof)) != digest(evidence(plan["proof"])):
            # #11104 : nommer ce qui a bougé ; le message nu ne disait ni le
            # membre ni le champ (nexlink 24/12, paquet vert jamais promu).
            raise TrainError("admission evidence changed: recompose and qualify again (%s)"
                             % evidence_drift(plan["proof"], proof))
        if plan.get("transports"):
            validate = getattr(self.ports, "validate_transports", None)
            if not callable(validate) or digest(validate(plan)) != digest(plan["transports"]):
                raise TrainError("qualified transport evidence changed before train effect")

    def _owes_runs(self, state):
        """#8541 : True (un run est dû), False (aucun, doc seule prouvé) ou
        None (lecture impossible : on ne sait pas si un événement viendra).

        Un port sans cette lecture garde l'attente des événements de run."""
        owes = getattr(self.ports, "ci_owes_runs", None)
        if not callable(owes):
            return True
        try:
            owed = owes(state["plan"])
        except TrainError:
            return None
        return owed if isinstance(owed, bool) else None

    def _dispatch(self, state, now):
        """Dispatch the CI of a durable `ci-intent` plan: (state, result).

        An uncertain dispatch is never repeated: a restart in ci-intent
        reconciles runs on the same exact head. #10691 : un refus d'avant tout
        appel (`DispatchNotSent`) est noté `ci_dispatch` (`unsent`) et rejoué à
        la passe suivante ; un échec incertain est noté `uncertain`, pour que
        l'alerte `train_stuck` le nomme sans attendre la cadence. `result` est
        None quand la preuve se lit dans cette même passe (#8541)."""
        self._held()
        previous = state.get("ci_dispatch")
        # Persist before every dispatch, including the first: an interruption
        # after the external call must never look like a proven unsent call.
        state["ci_dispatch"] = dict(previous or {}, state="sending", at=self._clock())
        state = self._save(state)
        try:
            self.ports.start_ci(state["plan"])
        except DispatchNotSent as exc:
            state = self._dispatch_failed(state, "unsent", exc, now)
            return state, {"result": "ci-unsent", "error": str(exc), "recheck": True}
        except TrainError as exc:
            state = self._dispatch_failed(state, "uncertain", exc, now)
            return state, self._waiting({"result": "ci-uncertain", "error": str(exc)}, state)
        state.pop("ci_dispatch", None)
        state["phase"] = "ci"
        # #10823 : publication et dispatch confirmés ; l'heure persiste pour
        # qu'un nouveau détenteur relise la même borne.
        state["ci_pushed_ts"] = self._clock()
        state = self._save(state)
        owed = self._owes_runs(state)
        if owed is not False:
            result = {"result": "ci", "plan": state["plan"]}
            if owed is None:
                result["recheck"] = True
            return state, result
        # #8541 : aucun run dispatché (doc seule prouvé, #8175), donc
        # aucun événement `ci-terminal` ne viendra : la preuve se lit
        # dans cette passe, sans tenir la cible plus longtemps.
        return state, None

    def _dispatch_failed(self, state, kind, exc, now):
        previous = state.get("ci_dispatch")
        previous = previous if isinstance(previous, dict) else {}
        at = self._clock()
        state["ci_dispatch"] = dict(state=kind, since=previous.get("since", at), at=at,
                                    attempts=int(previous.get("attempts", 0)) + 1,
                                    error=str(exc)[:500])
        state = self._save(state)
        self.ports.notify("train CI dispatch %s: %s" % (kind, exc), state)
        return state

    @staticmethod
    def _unsent(state):
        dispatch = state.get("ci_dispatch")
        return isinstance(dispatch, dict) and dispatch.get("state") == "unsent"

    def _never_dispatched(self, state, ci, now):
        """#10691 : la preuve qu'aucun run de ce plan ne viendra plus.

        Seul le dispatch noté `unsent` (aucun appel parti), sans feu, aucun
        run pour aucun workflow dû (`no_run`, pas seulement `absent`), et
        après un délai de grâce : un contrat `push` a pu lancer ses runs à la
        publication, que l'API liste avec retard."""
        if not self._unsent(state) or state.get("fire") \
                or ci.get("status") != "absent" or ci.get("no_run") is not True:
            return False
        since = state["ci_dispatch"].get("since")
        if isinstance(since, bool) or not isinstance(since, (int, float)):
            return False
        return now - since >= DISPATCH_UNSENT_GRACE_S

    def _run_unfindable(self, state, ci, now):
        """#10823 : la raison d'un run attendu introuvable, ou None.

        Règle mesh-design #261655 : la borne est courte, lue au canon
        (`Policy.run_unfindable`, poussée confirmée + 30 min par défaut) ; la
        sûreté vient de la neutralisation, pas du temps écoulé. `ci` est la
        lecture de cette passe, donc réussie : une API en erreur lève avant
        d'arriver ici et ne libère rien. Un run dû encore en cours
        (`pending`) retient la cible."""
        if ci.get("status") != "absent" or ci.get("pending") is not False \
                or state.get("fire") or state.get("ci_dispatch"):
            return None
        pushed = state.get("ci_pushed_ts")
        if isinstance(pushed, bool) or not isinstance(pushed, (int, float)) \
                or not math.isfinite(pushed):
            return None
        deadline = pushed + self.policy.run_unfindable
        if now < deadline:
            return None
        from datetime import datetime, timezone
        at = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return ("run introuvable: no CI run for head %s, push confirmed at %s, bound "
                "%s passed (%d min), last API read succeeded; frozen SHA abandoned, "
                "integration ref retracted, plan failed without promotion (#10823)"
                % (state["plan"]["head"][:12], at(pushed), at(deadline),
                   self.policy.run_unfindable // 60))

    def _unfindable_terminal(self, state, why, now):
        """#10823 : neutraliser, puis libérer (règle mesh-design #261655).

        La référence d'intégration est retirée sous le verrou du dépôt et le
        bail : sans elle, aucun run de cette tête ne peut plus porter une
        fusion (promotion liée à la référence et `--match-head-commit`). Un
        retrait en erreur ne libère rien. La tête reste surveillée
        (`unfindable_heads`) : un run apparu plus tard est annulé, jamais
        compté. Le runner alerte le pilote par courrier.

        B ameesh-cx2 sur 9c3341947596 : l'intention (`unfindable_intent`) est
        persistée sous bail avant l'effet distant ; une passe interrompue après
        la suppression est reprise en tête de `step`, sans lecture de CI ni
        matérialisation de la tête supprimée."""
        plan = state["plan"]
        if not state.get("unfindable_intent"):
            state["unfindable_intent"] = dict(head=plan["head"], why=why, at_ts=now)
            # En place : `step` libère d'après son propre dictionnaire d'état.
            state.update(self._save(state))
        retract = getattr(self.ports, "retract", None)
        try:
            if not callable(retract):
                raise TrainError("no train ref retraction port")
            retract(plan, self.epoch)
        except TrainError as exc:
            self.ports.notify("run introuvable: neutralisation failed, target kept: %s"
                              % exc, state)
            return self._waiting({"result": "ci-uncertain", "error": str(exc),
                                  "plan": plan}, state)
        state.pop("unfindable_intent", None)
        state.setdefault("unfindable_heads", []).append(
            dict(plan=plan.get("id"), head=plan["head"], branch=plan.get("branch"),
                 at_ts=now, checked_ts=None, runs=[]))
        state = self._sweep_late_runs(state, now, force=True)
        result = self._drained_terminal(state, why, stage="run-introuvable")
        result["unfindable"] = True
        return result

    def _sweep_late_runs(self, state, now, *, force=False):
        """#10823 : annule (au mieux) les runs apparus pour une tête neutralisée.

        Un relevé par `LATE_RUN_RECHECK_S`, pendant `LATE_RUN_WATCH_S`. Un run
        vu est journalisé et signalé (`self.late_runs`) ; son résultat n'est
        jamais lu : le plan est abandonné et sa référence retirée. Une API en
        erreur est journalisée, la passe continue."""
        cancel = getattr(self.ports, "cancel_late_runs", None)
        watched = (state or {}).get("unfindable_heads") or []
        if not callable(cancel) or not watched:
            return state
        changed = False
        for entry in watched:
            if now - float(entry.get("at_ts") or 0) >= LATE_RUN_WATCH_S:
                continue
            checked = entry.get("checked_ts")
            if not force and checked is not None and now - checked < LATE_RUN_RECHECK_S:
                continue
            entry["checked_ts"], changed = now, True
            try:
                runs = cancel(entry["head"])
            except TrainError as exc:
                self.ports.notify("run introuvable: late run check failed for %s: %s"
                                  % (entry["head"][:12], exc), state)
                continue
            known = set(entry.get("runs") or [])
            for run in runs:
                if run["id"] in known:
                    continue
                entry.setdefault("runs", []).append(run["id"])
                late = dict(run, head=entry["head"], plan=entry.get("plan"))
                self.late_runs.append(late)
                self.ports.notify("run introuvable: late run %s for abandoned head %s "
                                  "ignored%s" % (run["id"], entry["head"][:12],
                                                 ", cancelled" if run.get("cancelled")
                                                 else ""), state)
        return self._save(state) if changed and not force else state

    def _waiting(self, result, state):
        """#8541 (B cx2 #237798) : une attente sans run dû prouvé n'a aucun
        `ci-terminal` garanti pour la réveiller ; le service repasse vite."""
        if self._owes_runs(state) is not True:
            result["recheck"] = True
        return result

    def _ci(self, state):
        ci = self.ports.ci(state["plan"])
        if ci.get("head") != state["plan"]["head"] \
                or ci.get("tree") != state["plan"]["tree"]:
            raise TrainError("CI evidence is for another commit or tree")
        if ci.get("status") not in ("pending", "absent", "green", "red"):
            raise TrainError("unknown CI outcome")
        if ci["status"] in ("green", "red") and not ci.get("complete"):
            raise TrainError("CI is not the complete required suite")
        return ci

    def step(self, now: float) -> dict:
        """One executor/event pass. No loops waiting for CI or a verdict."""
        if not self.policy.enabled:
            return {"result": "off"}
        epoch = self.ports.acquire(self.epoch)
        if epoch is None:
            self.epoch = None
            return {"result": "busy"}
        self.epoch = epoch
        state = self.ports.load()
        self._saved_phase = (state or {}).get("phase")
        try:
            if state is not None and (state["source"], state["target"]) != (self.source, self.target):
                raise TrainError("persisted train belongs to another repository or target")
            state, settled = self._reconcile_member_settlement(state, now)
            if settled and state is not None:
                state = self._save(state)
            state = self._sweep_late_runs(state, now)
            intent = (state or {}).get("unfindable_intent")
            if intent and state["phase"] not in TERMINAL:
                # #10823 : neutralisation interrompue, reprise avant tout.
                return self._unfindable_terminal(state, intent["why"], now)
            if state is not None and state.get("abandon_request"):
                abandoned = self._requested_abandon(state, now)
                if abandoned is not None:
                    state = abandoned.pop("state")
                    return abandoned
            if state is not None and state["phase"] == "paused":
                # #8096 : un plan en pause dont un membre nommé a quitté
                # `validated` (revenu en build, retiré ou regelé) ne peut plus
                # être promu et n'a plus de raison d'attendre un abandon
                # manuel du pilote. Le service l'invalide sous son bail, avec
                # la trace du membre, et la passe suivante recompose sans lui.
                # #11541 : une déclaration complète à liste vide `lots=[]`
                # (aucun lot fautif) lève la pause, journalise son motif et
                # recompose aussitôt les membres courants.
                # Sans lecture complète des membres, on reste en pause.
                try:
                    declaration = self._paused_fault_declaration(state.get("plan"))
                except (TrainError, KeyError, TypeError, ValueError):
                    return {"result": "paused"}
                if declaration is not None and not declaration["lots"]:
                    return self._paused_no_fault(state, declaration, now)
                left = self._paused_members_left(state, declaration=declaration)
                if left is not None:
                    return self._paused_invalidated(state, left, now)
                return {"result": "paused"}
            if state is not None and state.get("phase") in EXPIRABLE:
                # #7967 : l'échéance absolue du ticket de réservation est
                # passée : le plan ne peut plus être promu sous ce bail et le
                # ticket mort n'est plus renouvelé. La cible, elle, reste
                # tenue par le verrou ordinaire que la maintenance renouvelle
                # jusqu'à l'issue terminale des runs. L'échéance seule ne
                # prouve pas cette fin : libérer la cible pendant qu'une CI
                # de paquet tourne lancerait la suivante par-dessus (§11 bis).
                # Seule une issue terminale établie termine le plan ; sinon il
                # reste en `draining`, cible tenue, et l'alerte `train_stuck`
                # (cadence du projet) nomme l'attente.
                # `publishing`/`promoting` restent au pilote (effet incertain).
                deadline = self._expired_reservation(state, now)
                if deadline is not None:
                    return self._expired_step(state, deadline, now)
            if state is not None and state["phase"] in (
                    "publishing", "ci-intent", "ci", "ready", "draining") \
                    and self._members_delivered(state):
                # #7885 (2) : chaque membre est déjà livré, fusionné ou clos
                # par une autre voie. Le plan ne peut plus rien produire : sa
                # CI (si elle existe) n'est pas une promotion possible et
                # l'attendre retiendrait la réservation pour toujours.
                return self._drained_terminal(
                    state, "all plan members are already delivered, merged or "
                    "closed outside the train: obsolete plan invalidated without "
                    "promotion")
            if state is not None and state["phase"] == "draining":
                # Withdrawal or stale evidence invalidates admission, not a
                # running CI. Keep the shared reservation until that exact
                # packet has a complete terminal outcome. Never promote it.
                ci = self._ci(state)
                if ci["status"] == "pending":
                    return {"result": "draining", "plan": state["plan"]}
                if ci["status"] == "absent" and not state.get("fire") \
                        and self._unpublished(state):
                    # #7885 (1) : ni feu ni publication, donc aucune CI n'a
                    # été ni ne sera lancée pour cette composition exacte.
                    # Attendre « absent » à jamais bloquait le train entier.
                    return self._drained_terminal(
                        state, "draining plan has no fire, no published train "
                        "reference and no CI run: no terminal outcome will ever "
                        "exist; plan invalidated without promotion")
                if self._never_dispatched(state, ci, now):
                    return self._drained_terminal(state, self._unsent_reason(state),
                                                  stage="dispatch")
                unfindable = self._run_unfindable(state, ci, now)
                if unfindable:
                    return self._unfindable_terminal(state, unfindable, now)
                if ci["status"] == "absent":
                    # Une publication existe : la CI a pu partir et peut
                    # encore apparaître. L'alerte de durée (option du
                    # signalement) n'est pas retenue ici : elle relève du
                    # suivi du train, avec son propre seuil et destinataire.
                    return {"result": "draining", "plan": state["plan"]}
                state["attempts"][-1]["ci"] = ci
                state["phase"] = "invalidated"
                if ci["status"] == "green":
                    # #11104 : un paquet vert retiré de la promotion par une
                    # preuve d'admission qui a bougé pendant sa CI. Ses lots
                    # restent prêts : la recomposition est due tout de suite
                    # (marqueur #8096), pas au rythme `interval_s` (nexlink
                    # 24/12 : vert à 20:56Z, rien jusqu'au geste de 21:22Z).
                    state["recompose"] = dict(
                        at_ts=now, previous_phase="draining",
                        plan=state["plan"].get("id"),
                        reason="green packet drained without promotion: %s"
                               % (state.get("error") or "admission withdrawn"))
                state = self._save(state)
                # End this passage before composing again: the caller must
                # recheck its canon fence for the next packet (#2914).
                return {"result": "invalidated", "plan": state["plan"]}
            if state is None or state["phase"] in TERMINAL:
                enroll = getattr(self.ports, "enroll", None)
                if callable(enroll):
                    enroll(epoch)
                    self._held()
                    # #3139: enrollment persists its per-lot refusals in the
                    # same document. Reload its exact revision before this
                    # pass writes anything (a stale revision would refuse).
                    state = self.ports.load()
                rows = self.ports.entries()
                recompose = self._recompose_pending(state)
                phase = (state or {}).get("phase")
                # #9866 : plus de créneau compilé. Un paquet atterri libère la
                # cible : le suivant part dès qu'un lot admissible existe. Un
                # plan terminal sans promotion (invalidé, ou vide) ne
                # recompose que si sa composition a changé, sinon la même
                # composition serait refusée à l'identique à chaque passe.
                # Le marqueur #8096 (recompose) reste prioritaire : il prend
                # les candidats courants sans filtre de composition.
                pending = (self.policy.build_beta and not recompose
                           and self._chain_pending(state, now, rows))
                if self.policy.build_beta and not recompose:
                    if phase == "landed":
                        rows = self._chain_candidates(state, rows)
                    elif state is not None and not pending:
                        return {"result": "idle"}
                    # #2965 : l'instant d'admissibilité est celui de la preuve
                    # du candidat (ou de son entrée en file), lu à l'instant de
                    # la passe ; le train n'a plus de créneau à appliquer.
                    rows = _admitted(self.ports, rows, now)
                rows = ordered(rows, self.ports.dependencies(rows))
                if not due(rows, now, self.policy,
                           last_started=float((state or {}).get("started_ts", 0)),
                           recompose=recompose, chain=pending):
                    return {"result": "idle"}
                from datetime import datetime, timezone
                state = dict(schema=SCHEMA, source=self.source, target=self.target,
                             revision=int((state or {}).get("revision", 0)), phase="composing",
                             base=self.ports.target(), members=rows, started_ts=now,
                             stamp=datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d-%H%M"),
                             attempts=[], failures=0, pending=[], excluded=[], good=[], deferred=[],
                             # #10333 : les reports de la composition
                             # précédente sont relus par celle-ci.
                             enrollment_deferred=[
                                 copy.deepcopy(r) for r in
                                 (state or {}).get("enrollment_deferred") or []
                                 if not r.get("stage")],
                             enrollment_checked_ts=(state or {}).get("enrollment_checked_ts"),
                             abandon_events=copy.deepcopy((state or {}).get("abandon_events") or []),
                             # #10823 : les têtes neutralisées restent surveillées.
                             unfindable_heads=[
                                 copy.deepcopy(e) for e in
                                 (state or {}).get("unfindable_heads") or []
                                 if now - float(e.get("at_ts") or 0) < LATE_RUN_WATCH_S],
                             # #6978 : une demande nommait un plan précédent.
                             abandon_request=None,
                             # #11542 : la file de livraison des membres survit
                             # à la composition du paquet suivant.
                             settlement_pending=[
                                 copy.deepcopy(e) for e in
                                 (state or {}).get("settlement_pending") or ()],
                             settlement_plan=(state or {}).get("settlement_plan"))
                state = self._save(state)
            if self.policy.build_beta and (state.get("plan") or {}).get("diagnostic"):
                raise TrainError("diagnostic CI is disabled during build/beta")
            if state["phase"] == "composing":
                state = self._compose(state, now)
                if state["phase"] == "empty":
                    return {"result": "empty", "selection": state.get("selection", [])}
            if state["phase"] == "publishing":
                try:
                    self._current(state)
                except MemberDeferred as exc:
                    # #10143 : la requalification d'avant publication refuse
                    # un seul membre (lecture d'auteurs hors budget, nexlink
                    # #6625). Rien n'est publié : le plan se recompose sans
                    # lui, comme à la composition, au lieu de tenir la cible
                    # en `draining` jusqu'à un abandon manuel.
                    shrunk = self._defer_unpublished(state, exc, now)
                    if shrunk is None:
                        raise
                    state, result = shrunk
                    return result
                self._held()
                current = self.ports.load()
                if current is None or digest(current.get("plan")) != digest(state.get("plan")):
                    raise TrainError("persisted plan changed before publication")
                if current.get("abandon_request"):
                    abandoned = self._requested_abandon(current, now)
                    if abandoned is not None:
                        state = abandoned.pop("state")
                        return abandoned
                # Idempotent compare-and-swap publication of an immutable ref.
                try:
                    self.ports.publish(state["plan"], self.epoch)
                except AbandonPending:
                    current = self.ports.load()
                    if current and current.get("abandon_request"):
                        abandoned = self._requested_abandon(current, now)
                        if abandoned is not None:
                            state = abandoned.pop("state")
                            return abandoned
                    return {"result": "abandon-pending", "recheck": True}
                except PrevalidationRed as exc:
                    # Un rouge de prévalidation est un résultat, pas une
                    # réponse perdue : on arrête le paquet (terminal, donc
                    # réservation rendue) au lieu de rejouer la composition.
                    return self._prevalidation_red(state, exc)
                except PublicationRefused as exc:
                    # #6978 : refusé avant le bail distant, donc rien n'a été
                    # poussé dans cette passe. Une passe antérieure a pu
                    # pousser — réponse perdue (marqueur), ou mort du
                    # processus entre le push et la sauvegarde suivante, sans
                    # marqueur (B cx2 #213473) : la réservation n'est rendue
                    # que si la référence distante du plan est lue absente.
                    # Le marqueur reste un diagnostic, pas la décision : une
                    # erreur pré-effet (prévalidation, bail) le pose aussi
                    # (B qa-01 #39438).
                    if self._unpublished(state):
                        return self._publication_refused(state, exc)
                    self.ports.notify(str(exc), state)
                    return {"result": "publication-uncertain", "error": str(exc)}
                except TrainObjectMissing:
                    raise
                except MemberDeferred as exc:
                    # #10143 : la même requalification, relue par le port
                    # avant son push. Publication prouvée absente seulement.
                    shrunk = self._defer_unpublished(state, exc, now)
                    if shrunk is not None:
                        state, result = shrunk
                        return result
                    if not state.get("publication_uncertain"):
                        state["publication_uncertain"] = True
                        state = self._save(state)
                    self.ports.notify(str(exc), state)
                    return {"result": "publication-uncertain", "error": str(exc)}
                except TrainError as exc:
                    # A push may have succeeded despite a lost response.
                    # Keep the immutable publication intent for reconciliation.
                    if not state.get("publication_uncertain"):
                        state["publication_uncertain"] = True
                        state = self._save(state)
                    self.ports.notify(str(exc), state)
                    return {"result": "publication-uncertain", "error": str(exc)}
                current = self.ports.load()
                if current and current.get("abandon_request"):
                    abandoned = self._requested_abandon(current, now)
                    if abandoned is not None:
                        state = abandoned.pop("state")
                        return abandoned
                state["phase"] = "ci-intent"
                state["ci_dispatch"] = {"state": "unsent", "since": self._clock()}
                state = self._save(state)
                if state.get("abandon_request"):
                    abandoned = self._requested_abandon(state, now)
                    if abandoned is not None:
                        state = abandoned.pop("state")
                        return abandoned
                state, result = self._dispatch(state, now)
                if result is not None:
                    return result
            elif state["phase"] == "ci-intent" and self._unsent(state):
                # #10691 : rien n'est parti à la passe précédente ; la lecture
                # des runs n'aurait rien à attendre (et, si elle échoue, le
                # plan passerait en `draining`, jamais promu). On redispatche,
                # sous la même garde que tout autre effet du train.
                self._current(state)
                state, result = self._dispatch(state, now)
                if result is not None:
                    return result
            if state["phase"] in ("ci", "ci-intent"):
                self._current(state)
                ci = self._ci(state)
                unfindable = self._run_unfindable(state, ci, now)
                if unfindable:
                    return self._unfindable_terminal(state, unfindable, now)
                if ci.get("status") in ("pending", "absent"):
                    return {"result": "ci", "plan": state["plan"]}
                state["attempts"][-1]["ci"] = ci
                if ci["status"] == "red":
                    return self._red(state, now)
                if state["plan"]["diagnostic"]:
                    state["good"].extend(state["plan"]["members"])
                    return self._next_probe(state, now)
                state["phase"] = "ready"
                state = self._save(state)
            elif state["phase"] == "ready":
                # A fire may arrive long after the initial green. A rerun or
                # a newer workflow attempt must supersede that old evidence.
                self._current(state)
                ci = self._ci(state)
                if ci["status"] in ("pending", "absent"):
                    state["phase"] = "ci"
                    self._save(state)
                    return {"result": "ci", "plan": state["plan"]}
                state["attempts"][-1]["ci"] = ci
                if ci["status"] == "red":
                    return self._red(state, now)
                state = self._save(state)
            if state["phase"] == "ready":
                fire = self.ports.authorize(state["plan"])
                if not fire:
                    return {"result": "awaiting-fire", "plan": state["plan"]}
                self._held()
                # Persist intent before the external effect. A lost response
                # is reconciled; it must never restart the pre-merge path.
                state["phase"] = "promoting"
                state["fire"] = copy.deepcopy(fire)
                state = self._save(state)
                self.ports.promote(state["plan"], fire, self.epoch)
                state["phase"] = "landed"
                state, _ = self._reconcile_member_settlement(state, now)
                # #9866 : la passe suivante recompose immédiatement, sans
                # créneau à attendre ; les membres encore en file sont exclus
                # par `_chain_candidates`.
                state = self._save(state)
                return {"result": "landed", "plan": state["plan"]}
            if state["phase"] == "promoting":
                observed = self.ports.target()
                if observed == state["plan"]["base"]:
                    # #10222 : la cible est restée à la base. La réconciliation
                    # la relit sous le bail de la cible, à cette époque, et rend
                    # None quand rien n'a été poussé : le plan se termine sans
                    # promotion et la passe suivante recompose sur une CI
                    # fraîche, au lieu de repromouvoir une preuve vieillie.
                    if self.ports.reconcile(state["plan"], state["fire"], self.epoch) is None:
                        return self._drained_terminal(
                            state, "uncertain promotion reconciled: target still at "
                            "the plan base, nothing promoted; invalidated without "
                            "promotion", stage="promotion")
                    raise TrainError("uncertain promotion: target moved during reconciliation")
                if observed == state["plan"]["head"]:
                    receipt = self.ports.reconcile(state["plan"], state["fire"], self.epoch)
                    if not isinstance(receipt, dict) or receipt.get("state") != "landed" \
                            or receipt.get("id") != state["fire"].get("id") \
                            or digest(receipt.get("plan")) != digest(state["plan"]):
                        raise TrainError("missing exact landed receipt after reconciliation")
                    state["phase"] = "landed"
                    state, _ = self._reconcile_member_settlement(state, now)
                    state = self._save(state)
                    return {"result": "landed", "plan": state["plan"]}
                # An uncertain push/merge is inspected by the pilot. Do not
                # construct another train or resend an external merge.
                raise TrainError("uncertain promotion: inspect the target and train proof")
            raise TrainError("unknown persisted phase %s" % state["phase"])
        except TrainError as exc:
            if state is not None:
                if isinstance(exc, SuiteRefused) and state.get("phase") in EXPIRABLE:
                    # #7967 : un run terminé qui ne prouve pas sa suite requise
                    # est un refus du contrat CI, pas une CI encore en cours.
                    # Aucun résultat différent ne peut plus arriver pour cette
                    # tête : terminer sans promotion (la coupure due repart)
                    # au lieu d'attendre l'échéance de la réservation.
                    return self._drained_terminal(state, str(exc), stage="ci")
                # Keeping a failed promotion's intent makes uncertainty
                # durable even if notifying the pilot fails.
                if state.get("phase") != "promoting":
                    previous_phase = state.get("phase")
                    state["phase"] = ("draining" if state.get("phase") in
                        ("publishing", "ci-intent", "ci", "ready", "draining")
                        else "invalidated")
                    if state["phase"] == "draining" and previous_phase != "draining":
                        state["draining_from"] = previous_phase
                    if isinstance(exc, TrainObjectMissing) and previous_phase == "publishing":
                        state["phase"] = "publishing"
                        self._count_missing(state, exc, now)
                    state["error"] = str(exc)
                    state = self._save(state)
                    if isinstance(exc, TrainObjectMissing) and state["phase"] == "publishing" \
                            and self._missing_beyond_bound(state, now) \
                            and self._never_pushed(state):
                        # #11051 : la tête n'existe que dans le clone d'un
                        # runner qui ne tient plus la réservation ; aucune
                        # passe ne la poussera. Le nouveau composera.
                        seen = state["object_missing"]
                        result = self._drained_terminal(
                            state, "%s; head never pushed after %d pass(es) over "
                            "%d s (no fire, no remote train reference): plan "
                            "invalidated without promotion (#11051)"
                            % (exc, seen["passes"], now - seen["since_ts"]),
                            stage="publication")
                        result["incident"] = dict(exc.incident, bounded=True)
                        return result
                    if previous_phase == "publishing" and state["phase"] == "draining" \
                            and self._never_published(state):
                        # #10143 : un refus avant tout effet distant. Ni feu,
                        # ni référence publiée, donc aucune CI ne viendra :
                        # attendre la passe suivante (une heure sans
                        # événement) tenait la cible pour rien (#7885 (1)).
                        return self._drained_terminal(
                            state, "%s; plan never published, no fire and no CI "
                            "run: invalidated without promotion" % exc,
                            stage="publication")
                self.ports.notify(str(exc), state)
            refused = {"result": "refused", "error": str(exc)}
            if state is not None and state.get("phase") == "draining":
                # #8541 : une erreur passagère sur un plan sans run dû prouvé ;
                # aucun événement garanti ne le réveillera.
                self._waiting(refused, state)
            if isinstance(exc, TrainObjectMissing):
                refused["incident"] = dict(exc.incident)
            return refused
        finally:
            if state is None or state.get("phase") in TERMINAL:
                self.ports.release(epoch)
                self.epoch = None

    def _compose(self, state, now):
        """Compose `state["members"]`, deferring refused admissions.

        Bounded by the number of admissions: no CI is dispatched while
        incompatible contexts and their dependents are removed. Returns the
        saved state, in `publishing` or (nothing left) `empty`."""
        moved, ceded = set(), set()
        while state["members"]:
            try:
                return self._plan(state, state["members"], now)
            except HolderFirst as exc:
                # #10854 : the holder is tried before the lot it blocks; when
                # it cannot be (it depends on that lot, or was already moved),
                # it cedes the number: it is renumbered at its own
                # composition. One move and one cession per holder at most,
                # then an ordinary deferral.
                first = None if exc.holder in moved else self._holder_first(
                    state["members"], exc)
                cede = getattr(self.ports, "cede", None)
                if first is not None:
                    state["members"] = first
                    moved.add(exc.holder)
                    step = "first"
                elif exc.holder not in ceded and callable(cede):
                    cede(exc.holder)
                    ceded.add(exc.holder)
                    step = "cede"
                else:
                    state = self._without(state, state["members"], exc)
                    state = self._save(state)
                    self.ports.notify("train member deferred at composition: %s" % exc, state)
                    continue
                state.setdefault("selection", []).append(
                    {"admission": exc.admission, "reason": str(exc), step: exc.holder})
                state = self._save(state)
            except MemberDeferred as exc:
                state = self._without(state, state["members"], exc)
                state = self._save(state)
                self.ports.notify("train member deferred at composition: %s" % exc, state)
        state["phase"] = "empty"
        return self._save(state)

    def _holder_first(self, members, exc):
        """#10854 : `members` où le détenteur `exc.holder` (et ceux de ses
        prérequis placés après le lot bloqué) passe juste avant ce lot, ou
        None quand il n'est pas après lui ou qu'il en dépend.

        Borné : le détenteur ne repasse jamais derrière le lot ; s'il le
        bloque encore, il est composé avant lui et le numéro lui est repris."""
        ids = [identity(r) for r in members]
        if exc.admission not in ids:
            raise TrainError("composition deferred an unknown admission") from exc
        at = ids.index(exc.admission)
        later = members[at + 1:]
        if not any(int(r["work_item_id"]) == exc.holder for r in later):
            return None
        needs: dict = {}
        for edge in self.ports.dependencies(members):
            if edge["blocking"]:
                needs.setdefault(int(edge["work_item_id"]), set()).add(int(edge["blocker_id"]))
        blocked = int(members[at]["work_item_id"])
        moved, todo = set(), [exc.holder]
        while todo:
            lot = todo.pop()
            if lot == blocked:
                return None
            if lot not in moved and any(int(r["work_item_id"]) == lot for r in later):
                moved.add(lot)
                todo.extend(needs.get(lot, ()))
        first = [r for r in later if int(r["work_item_id"]) in moved]
        rest = [r for r in members[at:] if int(r["work_item_id"]) not in moved]
        return members[:at] + first + rest

    def _without(self, state, members, exc, stage="composition"):
        """Retire l'admission refusée et ses dépendants, avec la trace."""
        if exc.admission not in [identity(r) for r in members]:
            raise TrainError("composition deferred an unknown admission") from exc
        candidates = [r for r in members if identity(r) != exc.admission]
        available = kept_in_order(candidates, self.ports.dependencies(candidates))
        kept = {identity(r) for r in available}
        deferred = [r for r in members if identity(r) not in kept]
        state.setdefault("deferred", []).extend(deferred)
        state.setdefault("selection", []).append(dict(
            admission=exc.admission, reason=str(exc),
            deferred=[identity(r) for r in deferred]))
        state["members"] = available
        self._trace_deferred(state, deferred, exc, stage)
        return state

    def _trace_deferred(self, state, deferred, exc, stage):
        """#10333 : un lot en file que la passe ne compose pas est nommé.

        `selection` reste la trace du moteur ; le pilote lit
        `enrollment_deferred` (`train_cli show`) et le journal du lot. Sans
        cette ligne, un plan vide après reports de composition (nexlink
        #10313) n'y montrait que les refus d'inscription : passe muette.
        Les lignes `stage` valent jusqu'à la composition suivante.
        """
        refused = str(exc)
        rows = []
        for r in deferred:
            reason = (refused if identity(r) == exc.admission
                      else "depends on deferred #%s: %s" % (exc.admission[0], refused))
            rows.append(dict(lot=r.get("work_item_id"), branch=r.get("branch") or "",
                             frozen_sha=r.get("frozen_sha") or "",
                             frozen_id=r.get("frozen_id"),
                             candidate_sha=r.get("frozen_sha") or "",
                             candidate_origin="queue", reason=reason,
                             stage=stage, checked_ts=time.time()))
            noted = identity(r) == exc.admission and getattr(exc, "noted", False)
            note = getattr(self.ports, "note_deferred", None)
            if callable(note) and not noted:
                where = ("before publication" if stage == "publication"
                         else "at " + stage)
                attempt = state.get("started_ts")
                suffix = " [composition %s]" % attempt if attempt is not None else ""
                problem = note(r, "deferred %s: %s%s" % (where, reason, suffix))
                if problem:
                    self.ports.notify("deferral note not written: %s" % problem, state)
        lots = {row["lot"] for row in rows}
        state["enrollment_deferred"] = [
            row for row in state.get("enrollment_deferred") or ()
            if not (row.get("stage") and row.get("lot") in lots)] + rows

    def _never_published(self, state):
        """#10143 : ni feu ni référence distante du plan, lue sous le bail.

        Une lecture impossible (y compris un objet manquant) ne prouve rien."""
        if state.get("fire"):
            return False
        try:
            return self._unpublished(state)
        except TrainError:
            return False

    @staticmethod
    def _count_missing(state, exc, now):
        """#11051 : le premier constat et le nombre de passes sous
        TrainObjectMissing, pour ce plan (un autre plan repart de zéro)."""
        plan_id = (state.get("plan") or {}).get("id")
        seen = state.get("object_missing")
        if not isinstance(seen, dict) or seen.get("plan") != plan_id:
            seen = dict(plan=plan_id, since_ts=now, passes=0)
        seen["passes"] = int(seen.get("passes") or 0) + 1
        seen["sha"] = exc.incident.get("sha")
        state["object_missing"] = seen

    @staticmethod
    def _missing_beyond_bound(state, now):
        seen = state.get("object_missing") or {}
        return (int(seen.get("passes") or 0) >= OBJECT_MISSING_PASSES
                and now - float(seen.get("since_ts", now)) >= OBJECT_MISSING_S)

    def _never_pushed(self, state):
        """#11051 : ni feu ni référence distante du plan, lue sans matérialiser.

        `published` ne peut rien prouver ici : il valide la tête absente et
        relève TrainObjectMissing. La référence immuable du train est poussée
        avec la tête (#6978) : lue absente, aucune passe ne l'a publiée. Port
        absent, lecture impossible ou référence présente : rien n'est prouvé."""
        if state.get("fire"):
            return False
        remote_head = getattr(self.ports, "remote_head", None)
        if not callable(remote_head):
            return False
        try:
            return remote_head(state["plan"]) == ""
        except Exception:  # noqa: BLE001 — sous le `except` de `step` : ne rien prouver
            return False

    def _defer_unpublished(self, state, exc, now):
        """#10143 : un membre refusé avant publication sort du plan.

        La composition n'a encore produit aucun effet distant (référence du
        plan lue absente, aucun feu) : la réduire est la même opération que
        le report de composition, jamais une éjection de file. Le paquet
        recomposé est publié à la passe suivante, relancée tout de suite
        (`recheck`). Rend `(état, résultat)`. Une publication possible
        (référence présente ou illisible) garde le plan immuable : None,
        l'appelant garde son refus.
        """
        plan = state.get("plan") or {}
        if plan.get("diagnostic") or not self._never_published(state):
            # Un plan de diagnostic teste un ensemble exact : le réduire
            # changerait la question posée.
            return None
        members = list(plan.get("members") or ())
        state = self._without(state, members, exc, "publication")
        state["phase"] = "composing"
        state.pop("publication_uncertain", None)
        state = self._save(state)
        self.ports.notify("train member deferred before publication: %s" % exc, state)
        state = self._compose(state, now)
        result = {"result": "deferred", "selection": state.get("selection", []),
                  "recheck": True}
        if state["phase"] == "empty":
            result["result"] = "empty"
            result.pop("recheck")
        else:
            result["plan"] = state["plan"]
        # L'état rendu remplace celui de l'appelant : son `finally` rend la
        # réservation d'un plan devenu vide.
        return state, result

    def _prevalidation_red(self, state, exc):
        """Arrête un paquet dont la prévalidation a exécuté et échoué.

        La composition est immuable : rester en `publishing` rejouerait le
        même rouge à chaque événement et tiendrait la réservation. `paused`
        est terminal — le `finally` rend l'époque — et le diagnostic porte les
        tests en échec. Comme après un CI rouge en build/beta, le train reste
        arrêté et attend le pilote : `step()` court-circuite `paused`, aucun
        paquet ne repart tout seul (même comportement que `_red`). Aucun
        diagnostic automatique n'est lancé : un échec multi-lots ne prouve pas
        un coupable.
        """
        state["failures"] += 1
        state["diagnosis"] = {"stage": "prevalidation", "why": str(exc)}
        state["phase"] = "paused"
        state = self._save(state)
        self.ports.notify("prevalidation red before publication: %s" % exc, state)
        return {"result": "paused", "error": str(exc)}

    def _requested_abandon(self, state, now):
        """#6978 : applique, sous le bail de ce détenteur, l'abandon qu'un
        pilote a demandé sans pouvoir prendre ce bail (`train_cli abandon`).

        Mêmes gardes que l'abandon direct, revérifiées par le stockage dans la
        même transaction : plan exact, ni phase terminale (sauf `paused`) ni
        `promoting`, aucun feu actif. Une demande périmée (autre plan, phase
        devenue terminale ou promotion) ne fait rien ; une demande refusée
        (feu donné depuis) est marquée `refused` et signalée, le train continue.
        Retourne None quand le pas suit son cours."""
        request, phase = state["abandon_request"], state.get("phase")
        plan = state.get("plan") or {}
        abandon = getattr(self.ports, "abandon", None)
        if not isinstance(request, dict) or request.get("refused") \
                or request.get("plan") != plan.get("id") \
                or phase == "promoting" or (phase in TERMINAL and phase != "paused") \
                or not callable(abandon):
            return None
        self._held()
        # Claim under the same target-row transaction that checks for a fire.
        # A later fire is refused while the claim is present; interruption
        # leaves the original phase and the request available to a successor.
        if not state.get("abandon_claimed"):
            claimed = copy.deepcopy(state)
            claimed["abandon_claimed"] = plan["id"]
            claimed.setdefault("abandon_events", []).append(dict(
                kind="claimed", plan=plan["id"], branch=plan.get("branch"),
                actor=request.get("actor"), at_ts=now))
            try:
                state = abandon(claimed, int(state.get("revision", 0)), self.epoch)
            except TrainError as exc:
                state["abandon_request"] = dict(request, refused=str(exc))
                state = self._save(state)
                self.ports.notify("abandon request refused under the lease: %s" % exc, state)
                return {"result": "abandon-refused", "error": str(exc), "state": state}
        cancel = getattr(self.ports, "cancel_ci", None)
        if callable(cancel) and phase in ("publishing", "ci-intent", "ci", "ready", "draining"):
            try:
                remote = self.ports.published(plan)
                if remote and remote != plan.get("head"):
                    raise TrainError("published train ref names another head")
                if not remote and phase != "publishing" and not (
                        phase == "draining" and state.get("draining_from") == "publishing"):
                    raise TrainError("published train ref unexpectedly absent")
                origin = state.get("draining_from") if phase == "draining" else phase
                unsent = (origin == "publishing" or
                          (origin == "ci-intent" and
                           (state.get("ci_dispatch") is None or self._unsent(state))))
                if remote and not cancel(plan, dispatch_unsent=unsent):
                    return {"result": "abandon-pending", "recheck": True, "state": state}
            except TrainError as exc:
                self.ports.notify("abandon waiting for publication reconciliation: %s" % exc, state)
                return {"result": "abandon-pending", "error": str(exc),
                        "recheck": True, "state": state}
        terminal = copy.deepcopy(state)
        terminal.pop("abandon_claimed", None)
        terminal.setdefault("abandon_events", []).append(dict(
            kind="settled", plan=plan["id"], branch=plan.get("branch"),
            actor=request.get("actor"), at_ts=now))
        terminal["phase"] = "invalidated"
        terminal["abandoned"] = dict(actor=request.get("actor"), at_ts=request.get("at_ts"),
                                     reason=request.get("reason", ""), previous_phase=phase,
                                     plan=plan["id"], fire=request.get("fire"),
                                     applied_ts=now)
        if phase == "paused":
            # #8096 : un abandon de plan en pause est un plan terminé sans
            # promotion ; la recomposition est due tout de suite (#9866).
            terminal["recompose"] = dict(at_ts=now, previous_phase="paused",
                                         plan=plan["id"],
                                         reason=request.get("reason", ""))
        terminal["abandon_request"] = None
        try:
            saved = abandon(terminal, int(state.get("revision", 0)), self.epoch)
        except TrainError as exc:
            # The durable claim already excludes new fires. Keep it and retry
            # if the final write loses its lease or encounters a transient error.
            self.ports.notify("abandon finalization will be retried: %s" % exc, state)
            return {"result": "abandon-pending", "error": str(exc),
                    "recheck": True, "state": state}
        self.ports.notify("plan abandoned at the pilot's request", saved)
        return {"result": "abandoned", "plan": saved["plan"], "abandoned": saved["abandoned"],
                "state": saved}

    def _members_delivered(self, state):
        """#7885 : chaque membre du plan est-il déjà livré hors du train ?

        Fait de cycle de vie, en lecture seule : un plan dont tous les membres
        ont atteint un état terminal de livraison (`delivered`, `merged`,
        `promoted`, `closed`) ne peut plus être promu. Un banc sans ce port ne
        prouve rien et garde le comportement historique (attente)."""
        check = getattr(self.ports, "delivered", None)
        plan = (state or {}).get("plan")
        if not callable(check) or not isinstance(plan, dict):
            return False
        return bool(check(plan))

    @staticmethod
    def _paused_named_culprits(state, plan):
        """#8096 : fautifs NOMMÉS par le diagnostic du plan paused.

        Un rouge multi-lots sans attribution ne prouve aucun coupable : retirer
        un innocent ne dit rien du lot resté en cause (B cx2 #45452). Seules
        deux preuves nomment un lot : `diagnosis.attribution.proven_lots` du
        rapport CI, et un plan de diagnostic dont l'unique suspect est le lot
        testé. Rend l'ensemble des identifiants nommés (vide sans preuve)."""
        named = set()
        diagnosis = (state or {}).get("diagnosis")
        attribution = diagnosis.get("attribution") if isinstance(diagnosis, dict) else None
        proven = attribution.get("proven_lots") if isinstance(attribution, dict) else None
        if isinstance(proven, list):
            for entry in proven:
                lot = entry.get("work_item_id") if isinstance(entry, dict) else None
                if isinstance(lot, int) and not isinstance(lot, bool):
                    named.add(lot)
        suspects = plan.get("suspects")
        if plan.get("diagnostic") and isinstance(suspects, list) and len(suspects) == 1 \
                and isinstance(suspects[0], dict):
            lot = suspects[0].get("work_item_id")
            if isinstance(lot, int) and not isinstance(lot, bool):
                named.add(lot)
        return named

    def _paused_fault_declaration(self, plan):
        """#11541 : dernière déclaration complète de fautifs du plan paused.

        Rend `{lots, reason, ...}` (liste vide comprise : aucun lot fautif),
        ou None sans déclaration valide. Les erreurs de lecture remontent :
        l'appelant garde la pause (fail-closed). Un port sans la lecture
        détaillée garde l'ancien `plan_faults` (ensemble non vide seulement).
        """
        reader = getattr(self.ports, "plan_fault_declaration", None)
        if callable(reader):
            declaration = reader(plan)
            if declaration is None:
                return None
            if not isinstance(declaration, dict):
                raise TrainError("invalid fault declaration document")
            lots = declaration.get("lots")
            if not isinstance(lots, (list, tuple, set, frozenset)):
                raise TrainError("invalid fault declaration lots")
            return dict(declaration, lots={int(lot) for lot in lots},
                        reason=str(declaration.get("reason") or ""))
        faults = getattr(self.ports, "plan_faults", None)
        if not callable(faults):
            return None
        lots = {int(lot) for lot in faults(plan)}
        return {"lots": lots, "reason": ""} if lots else None

    def _paused_members_left(self, state, declaration=None):
        """#8096 : lots dont le départ prouve que le plan paused est mort.

        Un plan en pause après un rouge ne sera jamais promu tel quel. Le
        service ne l'invalide que sur une preuve (B cx2 #45452, #45460) :
        - tous ses membres ont quitté `validated` (plus rien à composer) ;
        - sinon, tous les fautifs NOMMÉS par le diagnostic ou par la
          déclaration complète `train-faults: <plan> lots=[<id>,...];` du journal
          (`plan_faults`) ont quitté : un retrait partiel, un marqueur posé lot
          par lot, ou le retrait d'un innocent alors qu'un fautif reste, ne
          prouve rien et garde la pause.
        #11541 : la déclaration à liste vide est traitée avant (`_paused_no_fault`)
        et ne passe pas ici.
        Le retour est la liste des lots partis, ou None sans preuve suffisante
        (ou lecture incomplète : port sans `entries`, document ou erreur),
        fail-closed.
        """
        plan = (state or {}).get("plan")
        members = plan.get("members") if isinstance(plan, dict) else None
        if not isinstance(members, list) or not members:
            return None
        entries = getattr(self.ports, "entries", None)
        if not callable(entries):
            return None
        try:
            current = {row["work_item_id"]: row for row in entries()
                       if isinstance(row, dict)}
        except (TrainError, KeyError, TypeError):
            return None
        if not all(isinstance(row, dict) for row in members):
            return None
        left, remaining = [], []
        for row in members:
            try:
                fresh = current.get(row["work_item_id"])
                same = fresh is not None and identity(fresh) == identity(row)
                lot_id = row["work_item_id"]
            except (KeyError, TypeError):
                return None
            (remaining if same else left).append(lot_id)
        if not left:
            return None
        if not remaining:
            # Le plan entier a quitté : aucune recomposition ne peut le
            # qualifier, et il n'y a plus de coupable à attendre.
            return left
        try:
            named = self._paused_named_culprits(state, plan)
            if declaration is not None:
                named |= set(declaration["lots"])
            member_ids = {int(row["work_item_id"]) for row in members}
        except (TrainError, KeyError, TypeError, ValueError):
            return None
        if named and named <= member_ids and named <= set(left):
            return left
        return None

    def _paused_invalidated(self, state, left, now):
        """#8096 : invalide un plan paused dont un membre n'est plus admissible.

        Écrit sous le bail de la passe, avec la trace des lots partis, puis
        rend l'époque : la passe suivante recompose sur la tête courante, sans
        eux. Aucune promotion n'est possible depuis une pause. Le marqueur
        `recompose` rend cette recomposition due tout de suite (§11 bis,
        #9866) ; un plan en cours de CI n'entre jamais ici.
        """
        plan = state.get("plan") or {}
        why = ("paused plan can no longer be promoted: member(s) %s left validated, "
               "were removed or requeued; invalidated without promotion (#8096)"
               % ", ".join("#%s" % lot for lot in left))
        state["error"] = why
        state["invalidated"] = dict(at_ts=now, previous_phase="paused", reason=why,
                                    members=list(left), plan=plan.get("id"))
        state["recompose"] = dict(at_ts=now, previous_phase="paused", plan=plan.get("id"),
                                  reason=why)
        state["phase"] = "invalidated"
        state = self._save(state)
        self.ports.notify(why, state)
        return {"result": "invalidated", "error": why, "plan": state["plan"],
                "invalidated": state["invalidated"]}

    def _paused_no_fault(self, state, declaration, now):
        """#11541 : lève une pause déclarée sans fautif (`lots=[]; <motif>`).

        La déclaration complète dit qu'aucun lot du plan n'est en cause
        (rouge instable, infra, §3) : le plan ne sera pas promu, il est
        invalidé sans promotion avec le motif journalisé dans l'état et le
        journal, puis la passe suivante recompose aussitôt les membres
        courants (`recompose`, #8096/#9866)."""
        plan = state.get("plan") or {}
        reason = declaration.get("reason") or "motif non fourni"
        why = ("paused plan can no longer be promoted: complete train-faults "
               "declaration lots=[] for plan %s: no lot is at fault (%s); "
               "invalidated without promotion, recomposition due (#11541)"
               % (plan.get("id") or "?", reason))
        details = {"lots": [], "reason": reason}
        for key in ("event", "lot"):
            if declaration.get(key) is not None:
                details[key] = declaration[key]
        state["error"] = why
        state["invalidated"] = dict(at_ts=now, previous_phase="paused", reason=why,
                                    members=[], plan=plan.get("id"),
                                    fault_declaration=details)
        state["recompose"] = dict(at_ts=now, previous_phase="paused", plan=plan.get("id"),
                                  reason=why)
        state["phase"] = "invalidated"
        state = self._save(state)
        self.ports.notify(why, state)
        return {"result": "invalidated", "error": why, "plan": state["plan"],
                "invalidated": state["invalidated"]}

    @staticmethod
    def _recompose_pending(state):
        """#8096 : ce plan terminal a-t-il été arrêté sans promotion ?

        Un plan paused invalidé par le service porte `recompose`; un abandon
        de pilote le porte aussi (et les documents antérieurs au déploiement
        le disent par `abandoned.previous_phase == "paused"`). Dans les deux
        cas la recomposition est due immédiatement, une seule CI de paquet à
        la fois restant garantie par la réservation de la cible.
        """
        if not isinstance(state, dict):
            return False
        if isinstance(state.get("recompose"), dict):
            return True
        abandoned = state.get("abandoned")
        return isinstance(abandoned, dict) and abandoned.get("previous_phase") == "paused"

    def _chain_pending(self, state, now, rows):
        """#9866 : ce plan terminal permet-il de composer le paquet suivant ?

        Un paquet livré libère la cible : le suivant part dès qu'un lot est
        prêt, sans créneau compilé. Un plan terminé sans promotion (invalidé
        par un refus de publication, une expiration, tous ses membres livrés ;
        ou vide après reports de composition) ne recompose pas la même
        composition à chaque passe : le plan identique serait refusé ou vide à
        l'identique. Il la retente quand elle a changé, et pour un plan
        invalidé ou vide au plus tard au bout du rythme `Policy.interval_s`
        (une heure), afin qu'une cause transitoire (expiration, CI illisible,
        contrat réparé sur la cible, transport ou numéro de migration
        momentanément indisponible) ne laisse pas le train en sommeil pour
        toujours. La comparaison porte sur l'ensemble composable (admission à
        `now`, puis ordre et dépendances), pas sur la file brute : un lot
        bloqué ou non admissible ne fait pas à lui seul une composition
        nouvelle (B impl-12 #234582). Les lots reportés par la composition
        font partie des entrées du plan : le même report ne rend pas la
        composition « nouvelle » à chaque passe.
        """
        if not isinstance(state, dict) or not rows:
            return False
        phase = state.get("phase")
        if phase == "landed":
            return True
        if phase not in ("invalidated", "empty"):
            return False
        plan = state.get("plan")
        members = plan.get("members") if isinstance(plan, dict) else None
        try:
            planned = ({identity(row) for row in members}
                       if isinstance(members, list) else set())
            planned |= {identity(row) for row in state.get("deferred") or []
                        if isinstance(row, dict)}
            current = {identity(row) for row in ordered(
                _admitted(self.ports, rows, now),
                self.ports.dependencies(rows))}
        except (KeyError, TypeError, ValueError):
            return False
        if current != planned:
            return True
        # Un plan terminé sans promotion (invalidation, composition vide) n'est
        # pas toujours définitif : une réservation expirée, une CI devenue
        # lisible, un contrat réparé sur la cible, un transport ou un numéro de
        # migration momentanément indisponible peuvent rendre la même
        # composition publiable. Sans créneau, la borne est le rythme du train,
        # pas une boucle à chaque passe (B impl-11/impl-12 #9866).
        started = state.get("started_ts")
        if isinstance(started, bool) or not isinstance(started, (int, float)) \
                or not math.isfinite(started):
            return False
        return now - started >= self.policy.interval_s

    @staticmethod
    def _chain_candidates(state, rows):
        """#8304 : les membres du paquet livré ne sont plus candidats.

        Le premier passage après la fusion peut précéder le retrait de ses
        lignes de file. Les exclure par `identity` (jamais par numéro de lot)
        évite de recomposer un lot déjà livré tout en laissant un nouveau gel
        du même lot entrer comme une admission neuve.
        """
        if not isinstance(state, dict) or state.get("phase") != "landed":
            return rows
        plan = state.get("plan")
        members = plan.get("members") if isinstance(plan, dict) else None
        if not isinstance(members, list):
            return []
        try:
            delivered = {identity(row) for row in members}
            return [row for row in rows if identity(row) not in delivered]
        except (KeyError, TypeError):
            return []

    def _expired_step(self, state, deadline, now=None):
        """#7967 : termine un plan expiré seulement sur une issue établie.

        La réservation morte interdit toute promotion, et son échéance ne
        prouve pas que les runs dûs sont finis. Trois cas :
        - refus terminal d'une suite (runs terminés) : plan invalidé, sans
          promotion ;
        - CI `pending` (ou `absent` mais publiée, donc peut-être dispatchée),
          ou lecture impossible : le plan reste en `draining`, la cible
          reste tenue, et la passe suivante relira — jamais deux CI de
          paquet en parallèle (§11 bis) ;
        - CI terminale (`green`/`red`) ou `absent` sans publication ni feu :
          plan invalidé sans promotion, la coupure due recompose.
        """
        try:
            ci = self._ci(state)
        except SuiteRefused as exc:
            return self._drained_terminal(state, str(exc), stage="ci")
        except TrainError as exc:
            # Lecture impossible : rien ne prouve la fin des runs.
            result = {"result": "draining", "plan": state["plan"],
                      "error": "reservation expired, CI unreadable: %s" % exc}
            if isinstance(exc, TrainObjectMissing):
                result["incident"] = dict(exc.incident)    # #8480
            return result
        if ci["status"] == "absent" and not state.get("fire") \
                and self._unpublished(state):
            return self._drained_terminal(
                state, self._expired_reason(state, deadline)
                + "; no publication and no CI run: no run can still be owed")
        if self._never_dispatched(state, ci, deadline if now is None else now):
            # #10691 : publié, mais aucun dispatch n'est parti.
            return self._drained_terminal(
                state, self._expired_reason(state, deadline) + "; "
                + self._unsent_reason(state), stage="dispatch")
        unfindable = self._run_unfindable(state, ci, deadline if now is None else now)
        if unfindable:
            return self._unfindable_terminal(state, unfindable, deadline if now is None else now)
        if ci["status"] in ("pending", "absent"):
            return {"result": "draining", "plan": state["plan"]}
        return self._drained_terminal(
            state, self._expired_reason(state, deadline)
            + "; terminal CI %s proven before invalidation" % ci["status"])

    def _expired_reservation(self, state, now):
        """#7967 : échéance absolue du ticket de réservation, ou None.

        Fail-closed : un document sans `reservation` lisible, une échéance
        absente, non finie, booléenne ou encore future ne prouvent pas une
        expiration. Lecture seule : aucun effet, aucune promotion."""
        saved = state.get("reservation")
        if not isinstance(saved, dict):
            return None
        deadline = saved.get("deadline")
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) \
                or not math.isfinite(deadline) or deadline > now:
            return None
        return deadline

    @staticmethod
    def _unsent_reason(state):
        dispatch = state["ci_dispatch"]
        return ("CI dispatch never sent (%s attempt(s), last error: %s) and no run for "
                "this head: no run can still be owed; plan invalidated without "
                "promotion (#10691)" % (dispatch.get("attempts"), dispatch.get("error")))

    def _expired_reason(self, state, deadline):
        """#7967 : la raison nommée de l'invalidation, pour le diagnostic."""
        from datetime import datetime, timezone
        at = datetime.fromtimestamp(deadline, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        error = state.get("error") or "none"
        return ("packet reservation expired at %s: phase %s, last error: %s; "
                "plan invalidated without promotion (#7967)"
                % (at, state.get("phase"), error))

    def _drained_terminal(self, state, why, *, stage="draining"):
        """#7885 : termine un plan en attente qui n'aura jamais de résultat.

        `invalidated` est terminal : le `finally` de `step` rend l'époque et
        la réservation. Le diagnostic persiste la raison et la notification
        suit, comme pour un refus de publication. Aucune promotion.
        `stage` nomme l'origine (#7967 : `ci` pour un refus de suite terminé)."""
        state["error"] = why
        state["diagnosis"] = {"stage": stage, "why": why}
        state["phase"] = "invalidated"
        state = self._save(state)
        self.ports.notify(why, state)
        return {"result": "invalidated", "error": why, "plan": state["plan"]}

    def _unpublished(self, state):
        """#6978 (B cx2 #213473) : la preuve qu'aucune passe n'a publié le plan.

        Le push de publication est atomique (référence immuable du train et
        bail ensemble) et c'est lui qui déclenche la CI : une référence lue
        absente, sous notre bail, prouve qu'aucun effet distant n'a eu lieu,
        quel que soit l'historique du document (marqueur absent, document
        antérieur à ce déploiement). Lecture impossible ou référence présente :
        rien n'est prouvé, le plan garde `publishing` et sa réservation."""
        published = getattr(self.ports, "published", None)
        if not callable(published):
            return False
        try:
            return published(state["plan"]) == ""
        except TrainObjectMissing:
            raise
        except TrainError:
            return False

    def _publication_refused(self, state, exc):
        """#6978 : termine un plan dont la publication est refusée à l'identique.

        `invalidated` est terminal : le `finally` de `step` rend l'époque et
        la réservation ; la passe suivante recompose sur la tête courante dès
        que la composition a changé (#9866). Le diagnostic nomme le refus
        (contrat CI, suite due absente)."""
        state["diagnosis"] = {"stage": "publication", "why": str(exc)}
        state["error"] = str(exc)
        state["phase"] = "invalidated"
        state = self._save(state)
        self.ports.notify("publication refused before any remote effect: %s" % exc, state)
        return {"result": "invalidated", "error": str(exc), "plan": state["plan"]}

    def _red(self, state, now):
        state["failures"] += 1
        state["diagnosis"] = copy.deepcopy(state["attempts"][-1]["ci"].get("diagnosis"))
        members = state["plan"]["suspects"]
        if self.policy.build_beta:
            # One complete CI per packet. A multi-lot failure alone proves
            # no culprit; require factual diagnosis without dispatching
            # diagnostic halves or silently transferring a green result.
            state["phase"] = "paused"
            state = self._save(state)
            self.ports.notify("build/beta packet CI red (plan %s): factual diagnosis "
                              "unknown; no automatic diagnostic CI. To declare the "
                              "complete set of culprits, write a note beginning "
                              "train-faults: %s lots=[<lot>,<lot>]; <reason> (or "
                              "lots=[] when no lot is at fault: the pause then "
                              "lifts and the packet recomposes); the pause lifts "
                              "only when every declared culprit has left."
                              % (state["plan"]["id"][:8], state["plan"]["id"][:8]), state)
            return {"result": "paused"}
        if state["failures"] >= self.policy.max_failures:
            state["phase"] = "paused"
            state = self._save(state)
            self.ports.notify("repeated train CI failures", state)
            return {"result": "paused"}
        if len(members) == 1:
            # CI on the singleton is proof, never a guess from a failed job
            # name or an overlapping impact-map entry.
            self._held()
            self.ports.quarantine(members, "complete CI red on isolated member and its "
                                   "proven prerequisite context", self.epoch)
            state["excluded"].extend(members)
        else:
            middle = len(members) // 2
            state["pending"] = [members[:middle], members[middle:]] + state["pending"]
        return self._next_probe(state, now)

    def _next_probe(self, state, now):
        while state["pending"]:
            suspects = state["pending"].pop(0)
            # Test a half with its prerequisites. A removed prerequisite
            # defers dependents, without falsely blaming or ejecting them.
            excluded = {r["work_item_id"] for r in state["excluded"]}
            candidates = [r for r in state["members"] if r["work_item_id"] not in excluded]
            deps = self.ports.dependencies(candidates)
            available = ordered(candidates, deps)
            available_ids = {r["work_item_id"] for r in available}
            state["deferred"].extend(r for r in suspects if r["work_item_id"] not in available_ids)
            suspects = [r for r in suspects if r["work_item_id"] in available_ids]
            if not suspects:
                continue
            wanted = {r["work_item_id"] for r in suspects}
            changed = True
            while changed:
                more = {int(e["blocker_id"]) for e in deps
                        if e["blocking"] and int(e["work_item_id"]) in wanted}
                changed = bool(more - wanted)
                wanted.update(more)
            members = [r for r in available if r["work_item_id"] in wanted]
            state = self._plan(state, members, now, diagnostic=True, suspects=suspects)
            return {"result": "recomposed", "plan": state["plan"]}
        # Two green halves can fail together. If no singleton was excluded,
        # preserve the interaction evidence and ask the pilot; never cycle.
        if not state["excluded"]:
            state["phase"] = "paused"
            state = self._save(state)
            self.ports.notify("train interaction: green halves, red union", state)
            return {"result": "paused"}
        # Prerequisites removed by isolation remove their dependents as well.
        unique = list({r["work_item_id"]: r for r in state["good"]}.values())
        members = ordered(unique, self.ports.dependencies(unique))
        if not members:
            state["phase"] = "empty"
            state = self._save(state)
            return {"result": "empty"}
        state["good"], state["excluded"], state["pending"] = [], [], []
        # Subsequent diagnostics concern this new union only. Previously
        # quarantined members must never reappear as prerequisite context.
        state["members"] = members
        # Even if this set equals a green diagnostic half, compose a new plan
        # and run complete CI on its own head before the actual promotion.
        # #8305: this plan comes from members of an already preflighted
        # composition; a MemberDeferred here has no composing loop to catch it,
        # so the unchanged publication gate keeps the last word.
        state = self._plan(state, members, now, preflight=False)
        return {"result": "recomposed", "plan": state["plan"]}

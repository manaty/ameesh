# SPDX-License-Identifier: AGPL-3.0-only
"""Bind #1680 to a train ledger; the qualified deadline is always injected.

No duration or supplier is selected here. The standalone engine can still be
used without this adapter; runner service assembly requires it explicitly.
"""
from __future__ import annotations

import copy
import math
import time

from . import land
from .train import EXPIRABLE, TERMINAL, TrainError, digest
from .train_store import Ledger

#: #10236: phases whose expired ticket still lets the engine take the ordinary
#: target lock (the ticket is never revived). `promoting` joins EXPIRABLE here
#: only: the engine never terminalizes it on expiry, it reaches the #10222
#: reconciliation (target at base: no promotion; at head: landed; elsewhere:
#: the pilot, target kept). Without it a dead ticket left the plan "busy" for
#: every later holder, the target lock free, and #10222 unreachable.
HELD_WHEN_EXPIRED = EXPIRABLE + ("promoting",)


class Reservation:
    def __init__(self, provider, *, deadline, clock=time.time):
        if provider is None or not callable(deadline) or not callable(clock):
            raise TrainError("qualified reservation provider and absolute deadline required")
        self.provider, self.deadline, self.clock = provider, deadline, clock

    def bind(self, db, project, target, owner, contract, *, service=None):
        return ReservedLedger(db, project, target, owner,
                              reservation=self, contract=contract, service=service)


class ReservedLedger(Ledger):
    def __init__(self, db, project, target, owner, *, reservation, contract, service=None):
        super().__init__(db, project, target, owner, service=service)
        self.project, self.target = project, target
        self.reservation, self.provider = reservation, reservation.provider
        self.contract = contract
        self.latest = None

    def _ticket(self, state, epoch=None):
        try:
            ticket = self.provider.Ticket.from_json(state.get("reservation"))
        except self.provider.ReservationError as exc:
            raise TrainError(str(exc)) from exc
        plan = state.get("plan") or {}
        expected = dict(key=self.key, owner=self.owner, ci_contract=self.contract,
                        branch=plan.get("branch"), base=plan.get("base"), head=plan.get("head"))
        if any(getattr(ticket, name) != value for name, value in expected.items()) \
                or (epoch is not None and ticket.epoch != epoch):
            raise TrainError("reservation does not bind this ledger, epoch, plan and CI contract")
        return ticket

    def _renew(self, ticket, now):
        try:
            self.latest = self.provider.renew(self.db, ticket, now=now)
        except self.provider.ReservationError as exc:
            raise TrainError(str(exc)) from exc
        return self.latest

    def acquire(self, epoch):
        state = super().load()
        if state and state.get("phase") not in TERMINAL and state.get("plan"):
            if self._expired(state) and state.get("phase") in HELD_WHEN_EXPIRED:
                # #7967 : le ticket est mort. Le moteur doit encore lire
                # l'état et établir l'issue des runs avant de terminer ; on
                # garde donc l'exclusion de la cible sous le verrou ordinaire,
                # sans ressusciter la réservation (l'échéance reste absolue).
                # `publishing` reste fermée : un push a pu partir, le pilote
                # tranche. #10236 : `promoting` n'est pas terminé ici ; le
                # moteur le réconcilie sous ce verrou (#10222).
                held = super().acquire(epoch)
                return held if held is not None else super().acquire(None)
            # A restart adopts the persisted epoch. It must never recreate an
            # expired lease by passing epoch=None to ordinary land_lock.
            try:
                ticket = self._ticket(state, epoch)
                return self._renew(ticket, self.reservation.clock()).epoch
            except TrainError:
                return self._adopt(state) if epoch is None else None
        return super().acquire(epoch)

    def _expired(self, state):
        """#7967 : l'échéance absolue du ticket est-elle passée ? Fail-closed.

        Un ticket illisible n'est pas une expiration : rien ne serait prouvé
        et l'époque ordinaire ne doit pas être reprise sur un doute."""
        try:
            saved = self.provider.Ticket.from_json(state.get("reservation"))
        except self.provider.ReservationError:
            return False
        return self.reservation.clock() >= saved.deadline

    def expired_promoting(self):
        """#10236: is the persisted plan `promoting` under an expired ticket?

        Then the ordinary lock was taken only to read the target and conclude
        (#10222); a target neither at base nor at head is the pilot's, and the
        caller releases that lock instead of holding the target for nobody."""
        state = super().load()
        return bool(state and state.get("phase") == "promoting" and state.get("plan")
                    and self._expired(state))

    def _adopt(self, state):
        """#3142: the plan of another runner's train, left in flight when its
        service lease passed here, resumes under this owner at a new epoch
        instead of waiting for its reservation's TTL."""
        try:
            saved = self.provider.Ticket.from_json(state.get("reservation"))
        except self.provider.ReservationError:
            return None
        now = self.reservation.clock()
        if saved.owner == self.owner or not saved.owner.startswith("train:") \
                or (saved.key, saved.ci_contract) != (self.key, self.contract) \
                or now >= saved.deadline:
            return None
        if self.adopt(state, (saved.owner, saved.epoch),
                      min(saved.ttl_s, saved.deadline - now)) is None:
            return None
        try:
            return self._renew(self._ticket(super().load(), self.adopted["epoch"]), now).epoch
        except TrainError:
            return None

    def load(self):
        state = super().load()
        if self.latest is not None and state and state.get("reservation"):
            saved = self._ticket(state)
            if (saved.key, saved.owner, saved.epoch, saved.deadline) == (
                    self.latest.key, self.latest.owner, self.latest.epoch, self.latest.deadline):
                state["reservation"] = self.latest.to_json()
        return state

    def save(self, state, expected, epoch):
        state = copy.deepcopy(state)
        if state.get("plan") and state.get("phase") not in TERMINAL:
            now = self.reservation.clock()
            if not state.get("reservation"):
                if state.get("phase") != "publishing":
                    raise TrainError("packet reservation must precede publication")
                plan = state["plan"]
                deadline = self.reservation.deadline(copy.deepcopy(plan), now)
                if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) \
                        or not math.isfinite(deadline) or deadline <= now:
                    raise TrainError("qualified future absolute reservation deadline required")
                try:
                    self.latest = self.provider.begin(self.db, self.project, self.target,
                        owner=self.owner, epoch=epoch, branch=plan["branch"],
                        base=plan["base"], head=plan["head"], ci_contract=self.contract,
                        deadline=deadline, now=now)
                except self.provider.ReservationError as exc:
                    raise TrainError(str(exc)) from exc
            else:
                self._renew(self._ticket(state, epoch), now)
            state["reservation"] = self.latest.to_json()
        return super().save(state, expected, epoch)

    def before_publish(self, plan, epoch):
        state = self.load()
        if not state or digest(state.get("plan")) != digest(plan):
            raise TrainError("publication requires the persisted reserved plan")
        self._renew(self._ticket(state, epoch), self.reservation.clock())

    def next_maintenance(self):
        state = self.load()
        if not state or state.get("phase") in TERMINAL or not state.get("reservation"):
            return None
        if state.get("phase") in HELD_WHEN_EXPIRED and self._expired(state):
            # #7967 (B #44835) : le ticket est mort, mais la cible doit rester
            # tenue pendant l'attente de l'issue des runs. Le verrou ordinaire
            # a un TTL plus court que la cadence des passages (1 h, 12 h) :
            # on programme son renouvellement au tiers de ce TTL.
            return self.reservation.clock() + land.LOCK_TTL_S / 3.0
        return self.provider.next_renew(self._ticket(state))

    def maintain(self, now, epoch=None):
        """SQL only: no runtime construction, Git, mechanics or CI access.

        #7967 (B #44835) : sur ticket expiré et phase EXPIRABLE, renouvelle le
        verrou ordinaire à l'époque du moteur (ou en prend une neuve), sans
        toucher au ticket mort ni à l'échéance absolue."""
        state = self.load()
        if not state or state.get("phase") in TERMINAL or not state.get("reservation"):
            return None
        if state.get("phase") in HELD_WHEN_EXPIRED and self._expired(state):
            held = super().acquire(epoch) if epoch is not None else None
            if held is None:
                held = super().acquire(None)
            return now + land.LOCK_TTL_S / 3.0
        ticket = self._renew(self._ticket(state), now)
        state["reservation"] = ticket.to_json()
        super().save(state, state["revision"], ticket.epoch)
        return self.provider.next_renew(ticket)

# SPDX-License-Identifier: AGPL-3.0-only
"""Public pricing of one turn from a harness event stream (#10251).

``price(events, harness=..., model=...)`` gives what
``CostBook.turn_usage`` would bill for the same stream, without reading an
agent's state directory nor the database: the stream, the model, the session
and the previous cumulative reading are the caller's. Both go through the
same core (``ameesh.cost._price_turn``), so the amounts and tokens are equal
by construction for the same inputs.

Only pricing is public. Writing a ``turn_costs`` row stays the runner's
(``CostBook.record``): the row's account, lot, turn id and idempotency key
come from the turn marker the runner wrote before the launch, and its
cumulative baseline is read from the ledger in the same write. A module that
wrote its own rows would bypass the budget and spend guards that read that
ledger.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable, Mapping

from .. import cost as _cost

__all__ = ["PricedTurn", "price"]


@dataclass(frozen=True)
class PricedTurn:
    """What one turn costs: a closed, JSON-ready record."""

    usd: float
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    #: Claude cache writes; ``None`` for a harness without them
    cache_write_tokens: int | None
    #: the priced model, or the announced name when the schedule lacks it
    #: (``"inconnu"`` when none was announced)
    model: str
    harness: str
    session: str | None
    turn: str | None
    service_tier: str | None
    #: not ``None``: the schedule had no price at all, the turn is not summed
    void_reason: str | None
    #: not ``None``: billed at the cautious fallback (family or schedule max)
    price_fallback: str | None

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


def _schedule(prices) -> dict:
    """The schedule as the core reads it: ``None`` is the local schedule
    (``ameesh prices``); an ``ameesh-prices/1`` document or a
    ``{model: [input, cached_input, output]}`` mapping is laid over the
    defaults, as the price file is."""
    if prices is None:
        return _cost.load_prices(_cost.prices_path()[0])
    if not isinstance(prices, Mapping):
        raise TypeError("prices: a mapping or an ameesh-prices/1 document")
    if prices.get("schema") == _cost.PRICES_SCHEMA:
        entries = {entry.get("model"): [entry.get(name) for name in _cost.PRICE_COMPONENTS]
                   for entry in prices.get("models") or ()
                   if isinstance(entry, Mapping)}
    else:
        entries = dict(prices)
    schedule = dict(_cost.DEFAULT_PRICES)
    for name, value in entries.items():
        triplet = _cost._valid_triplet(value)
        if not isinstance(name, str) or not name or triplet is None:
            raise ValueError("prices: invalid entry %r" % (name,))
        schedule[name] = triplet
    return schedule


def _baseline(baseline) -> dict:
    """The previous cumulative reading: ``session``, ``cum_usd`` (Claude, ACP)
    and ``cum_usage`` (Codex ``[input, cached_input, output]``)."""
    if baseline is None:
        return {}
    if not isinstance(baseline, Mapping):
        raise TypeError("baseline: a mapping")
    cum_usd = baseline.get("cum_usd")
    usage = baseline.get("cum_usage")
    if usage is not None and (not isinstance(usage, (list, tuple)) or len(usage) != 3):
        raise ValueError("baseline.cum_usage: [input, cached_input, output]")
    return {"session": baseline.get("session") or None,
            "cum_usd": None if cum_usd is None else float(cum_usd),
            "cum_usage": None if usage is None else [int(v) for v in usage]}


def _no_ledger(identity: str) -> dict:
    raise _cost.CostError("provider usage requires its durable ledger")


def price(events: Iterable[Mapping], *, harness: str, model: str | None,
          session: str | None = None, started: float | None = None,
          ended: float | None = None, prices=None,
          service_tier: str | None = None, baseline: Mapping | None = None,
          resumed: bool = False, turn: str | None = None) -> PricedTurn:
    """Price one turn from its events, as the core accounting would.

    ``events``: the turn's decoded events, oldest first (a list or a
    replayable stream, read once). Claude ``stream-json`` (only main-thread
    ``result`` events count; a turn without one is priced call by call on the
    ``assistant`` messages), Codex ``exec --json`` (``turn.completed``; a turn
    interrupted before it is measured on the session-journal events of the
    same stream: ``task_started``, ``token_count``), resident
    ``resident.turn`` events, DeepSeek ``step_end`` statuses.

    ``model``: the launch model; ``""`` or ``None`` = none announced (Codex
    reads it from the stream first). A model absent from the schedule is
    billed at its family's highest known price, never zero; a harness whose
    family has no price at the schedule's maximum, marked ``price_fallback``. ``session`` defaults to the stream's
    last session id. ``started``/``ended`` (epoch) date the turn: off-peak
    hours, the Codex journal window, date-bound tiers; ``ended`` defaults to
    now. ``service_tier``: the Codex launch tier when the stream does not
    name it. ``baseline``: the previous reading of the same session
    (``session``, ``cum_usd``, ``cum_usage``); without it the session's
    cumulative counters are this turn's. ``resumed``: the turn resumes a
    session whose previous total is unknown (priced on its own tokens).

    A DeepSeek turn priced by the provider ledger raises
    ``ameesh.cost.CostError``: its tokens live in the database only.
    """
    if not isinstance(harness, str) or not harness:
        raise ValueError("harness: a non-empty name")
    flux = []
    for event in events:
        if not isinstance(event, Mapping):
            raise TypeError("events: decoded JSON objects")
        flux.append(dict(event))
    session = session or _cost._last_session(flux) or None
    model = "" if model is None else str(model)
    if harness == "codex":
        if not model:
            for event in flux:
                model = _cost._codex_event_model(event) or model
        tier = ""
        for event in reversed(flux):
            tier = _cost._codex_event_service_tier(event)
            if tier:
                break
        service_tier = _cost.service_tier_name(tier or service_tier) or None
    else:
        service_tier = None
    cum = _baseline(baseline)
    usage = _cost._price_turn(
        flux, agent="", harness=harness, model=model, prices=_schedule(prices),
        session=session, marker_started=lambda: started,
        moment=time.time() if ended is None else float(ended),
        service_tier=service_tier, cum=cum,
        unknown_resume=bool(resumed and session and cum.get("session") != session),
        codex_journal=lambda: _cost._codex_journal_scan(reversed(flux), started, ended),
        codex_before=lambda: None, provider_usage=_no_ledger, turn_id=turn)
    return PricedTurn(
        usd=round(float(usage.usd), 6),
        input_tokens=int(usage.input_tokens),
        cached_input_tokens=int(usage.cached_input_tokens),
        output_tokens=int(usage.output_tokens),
        cache_write_tokens=usage.cache_write_tokens,
        model=usage.model, harness=usage.harness, session=session, turn=turn,
        service_tier=usage.service_tier, void_reason=usage.void_reason,
        price_fallback=usage.price_fallback)

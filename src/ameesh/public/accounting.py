# SPDX-License-Identifier: AGPL-3.0-only
"""Public bench accounting surface: reserve and settle outside a runner turn (#10250).

An installed module's qualification (manaty/ameesh#7346) reserves a bounded
amount on a billing account for an agent, then settles or releases **the
same** reservation by its ``spend_key``, without running a turn.  The surface
is confined to the bench: it takes a :class:`ameesh.public.fixture.Fixture`
(a database the fixture created, or one the consumer restored and attached),
never the production connection of :func:`ameesh.public.connect`.  A
reservation is a spending authority; a module has no grant to spend in an
agent's name on a real mesh, so none is opened here.

Authority on the bench:

* the fixture holder writes, on the fixture's database only;
* ``module`` names the caller; the stored ledger key is namespaced by it, so
  a module only settles its own reservations, never a runner turn's or
  another module's, and the journal records ``module:<name>`` as closer;
* the agent must be registered under that exact name and the account must
  have an envelope: no envelope is refused, never an unbounded spend;
* the amount is finite, > 0 and at most :data:`MAX_USD`, admitted by the
  runner's own admission (account lock, settled + open + kept + this one
  within the cap, in one transaction);
* the agent must hold no other open reservation: the core admission would
  mark it ``kept`` and change a turn's accounting.

Each call returns an ``ameesh-account-reservation/1`` document (:data:`SCHEMA`)
with ``ok`` and, when refused, a closed ``reason`` among :data:`REASONS`.
``spend_key`` is the consumer's opaque identifier, returned as given.  The
document carries no password, key, path nor DSN.
"""
from __future__ import annotations

from .. import account_budget
from .fixture import Fixture, FixtureError, FixtureRefused

#: schema of every document this module returns
SCHEMA = account_budget.RESERVATION_SCHEMA
#: closed refusal reasons
REASONS = account_budget.RESERVATION_REASONS
#: the ceiling of one reservation, whatever the envelope (USD)
MAX_USD = account_budget.MODULE_MAX_USD
#: settlement states a module may write
SETTLE_STATES = account_budget.MODULE_SETTLE_STATES

__all__ = ["MAX_USD", "REASONS", "SCHEMA", "SETTLE_STATES", "reserve", "settle"]


def reserve(fixture: Fixture, *, module: str, agent: str, account: str, usd: float,
            spend_key: str) -> dict:
    """Reserve ``usd`` on ``account`` for ``agent``, on behalf of ``module``.

    The same ``spend_key`` replayed with the same agent, account and amount
    while the reservation is open returns it with ``replayed: true``; a closed
    key is never reopened (``already_closed``).
    """
    return _call(fixture, lambda db: account_budget.module_reserve(
        db, module=module, agent=agent, account=account, usd=usd,
        spend_key=spend_key))


def settle(fixture: Fixture, *, module: str, agent: str, account: str, spend_key: str,
           state: str = "settled") -> dict:
    """Close ``module``'s reservation ``spend_key`` as ``settled`` or ``released``.

    No cost row is written: the envelope counts settled spend from the cost
    ledger, so on its own a settlement frees the reserved amount.
    """
    return _call(fixture, lambda db: account_budget.module_settle(
        db, module=module, agent=agent, account=account, spend_key=spend_key,
        state=state))


def _call(fixture, call):
    if not isinstance(fixture, Fixture):
        raise FixtureRefused("the accounting surface takes a Fixture (bench only),"
                             " never a production connection")
    db = fixture.connect()  # refuses an uncreated or closed fixture
    try:
        return call(db)
    except FixtureError:
        raise
    except Exception as exc:  # noqa: BLE001 — one stable public error
        raise FixtureError(fixture._redact("%s: %s" % (type(exc).__name__, exc))) \
            from None
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

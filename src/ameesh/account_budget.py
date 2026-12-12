# SPDX-License-Identifier: AGPL-3.0-only
"""Shared daily USD envelope per provider billing account (#1469, issue #1101).

A host profile names the billing account it spends from
(`accounts.<harness>[].billing_account`, e.g. `openai-manaty`). Every key,
profile name, agent and host that names it shares one envelope, set by a human
(`ameesh budget set --account <id> --per-day <usd> [--tz Europe/Paris]`), per
**calendar day** in its zone (reset at 00:00 local; a DST day lasts 23 h or
25 h and keeps the same cap). It is distinct from the sliding 24 h cap of the
mesh.

**Admission.** Before a turn, the runner reserves the profile's `reserve_usd`
(the bound of one turn, 2 $ by default) under an advisory lock on the account,
in one transaction: settled spend of the day + open reservations + kept
reservations of the day + this one must fit the cap, whatever the number of
runners and hosts. The billing mode comes from the account, not the harness:
an API-key Codex profile with a billing account is reserved and counted.

**Settlement.** At the end of the turn the ledger row (`turn_costs`) is tagged
with the account and the reservation closed, in one transaction. An uncertain
outcome (error, lost lease, preemption, crash then repair) keeps the
reservation in full for its day (`kept`); only a human releases it
(`ameesh budget release <id>`). A silent failed turn (no stream line, no
usage) stays uncertain: a configurable harness may have called the provider
before exiting (#5503, B cx1). An unknown paid request is never replayed:
the next turn needs a new admission.

**Exhaustion.** The agent is paused (`budget : account … until 00:00`); no
critical exception and no failover to another provider bypass it — the
critical fallback only takes a profile whose own account still has room.
Spend made with the same keys outside ameesh is not seen (coverage boundary,
`site/docs/concepts/budgets.md`).
"""
from __future__ import annotations

import math
import re
import time

from . import db as db_mod
from . import storage

SCOPE_PREFIX = "account:"
DEFAULT_TZ = "Europe/Paris"


def _api(db):
    """The storage domain; a backend without it (mediated device) fails closed."""
    api = getattr(storage.of(db), "budgets", None)
    if api is None or not hasattr(api, "account_reserve"):
        raise db_mod.DbError("account budgets not available on this storage backend")
    return api


def billing_of(profile) -> str:
    return (getattr(profile, "billing_account", "") or "") if profile is not None else ""


def moment(ts, tz, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """An instant read in the ACCOUNT's zone (a UTC host must still say the
    reset is at 00:00 Paris); the host's zone only if `tz` is unknown here."""
    if not ts:
        return "—"
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(float(ts), ZoneInfo(tz or DEFAULT_TZ)).strftime(fmt)
    except Exception:  # noqa: BLE001 - zone unknown to this host
        return time.strftime(fmt, time.localtime(float(ts)))


def _until(reset_ts, tz=None) -> str:
    return moment(reset_ts, tz, "%H:%M") if reset_ts else "?"


def used(row: dict) -> float:
    return float(row["settled"]) + float(row["reserved"]) + float(row["kept"])


def exhausted_reason(account: str, row: dict) -> str:
    return "account %s %.2f/%.2f $ (calendar day %s) until %s" % (
        account, used(row), float(row["usd"]), row["tz"],
        _until(row.get("reset_ts"), row.get("tz")))


def reason(db, profile) -> str:
    """Pause reason when the profile's account cannot admit one more turn ('' = ok).

    A read error pauses too: without the envelope the spend would be blind."""
    account = billing_of(profile)
    if not account:
        return ""
    try:
        rows = _api(db).account_usage(account)
    except db_mod.Unavailable:
        raise
    except db_mod.DbError as exc:
        return "account %s envelope unreadable (%s)" % (account, db_mod.explain(exc))
    if not rows:
        return ""
    row = rows[0]
    if used(row) + float(profile.reserve_usd) > float(row["usd"]) + 1e-9:
        return exhausted_reason(account, row)
    return ""


def reserve(db, agent: str, profile, spend_key: str | None) -> str:
    """Reserves the turn bound on the profile's account, under the turn's
    ledger key (`spend_key`); '' = admitted."""
    account = billing_of(profile)
    if not account:
        return ""
    if not spend_key:
        return "account %s: turn without a ledger key, not reserved" % account
    try:
        got = _api(db).account_reserve(account, agent, float(profile.reserve_usd),
                                       spend_key)
    except db_mod.Unavailable:
        raise
    except db_mod.DbError as exc:
        return "account %s reservation failed (%s)" % (account, db_mod.explain(exc))
    if got["ok"]:
        return ""
    return exhausted_reason(account, got["usage"])


def settle(db, spend_key: str | None, *, state: str = "settled", actor: str = "runner"):
    """Settles the reservation of the turn `spend_key`; None when it has none.

    Raises `db.DbError`: the caller keeps its accounting marker for the repair."""
    if not spend_key:
        return None
    return _api(db).account_settle(spend_key, state=state, actor=actor)


def reservation(db, spend_key: str | None) -> dict | None:
    """The reservation of this ledger key, for the turn-context snapshot.

    The document records the accounting state OPENED at launch, so this is a
    read of the fact the runner just wrote, never a re-derivation. None when
    the turn has no reservation (no billing account) or the backend does not
    track accounts. A database error propagates: the caller refuses the turn
    rather than write an accounting block it cannot vouch for."""
    if not spend_key:
        return None
    try:
        api = _api(db)
    except db_mod.DbError:
        return None
    getter = getattr(api, "account_get", None)
    if getter is None:
        return None
    return getter(spend_key)


def usage(db) -> list:
    """The envelopes, for `ameesh budget`; [] when the table is missing."""
    try:
        rows = _api(db).account_usage()
    except db_mod.DbError:
        return []
    for row in rows:
        row["remaining"] = round(max(0.0, float(row["usd"]) - used(row)), 6)
    return rows


#: #10249 : the public read of ONE billing account's envelope
ACCOUNT_SCHEMA = "ameesh-account-budget/1"
#: closed reasons for an unavailable document; amounts stay null, never zero
ACCOUNT_REASONS = ("no_envelope", "invalid_envelope")


def _finite(value):
    """A finite float, or None — never NaN/Infinity in a JSON document."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _unavailable(account: str, observed_ts: float, reason: str) -> dict:
    """The closed document of an account whose envelope cannot be read.

    A missing or unreadable envelope is an absence of fact, never a zero
    amount: every amount, the zone, the period and the reset stay `null`, and
    the consumer sees `available: false` with a closed `reason`."""
    return {
        "schema": ACCOUNT_SCHEMA,
        "billing_account": account,
        "observed_ts": round(float(observed_ts), 6),
        "available": False,
        "reason": reason,
        "usd": None,
        "tz": None,
        "period": None,
        "reset_ts": None,
        "settled_usd": None,
        "reserved_usd": None,
        "kept_usd": None,
        "remaining_usd": None,
    }


def _envelope(account: str, raw: dict, observed_ts: float) -> dict | None:
    """The readable document, or None when the row cannot be rendered
    faithfully (non-finite or negative amount, missing zone/period/reset)."""
    usd = _finite(raw.get("usd"))
    settled = _finite(raw.get("settled"))
    reserved = _finite(raw.get("reserved"))
    kept = _finite(raw.get("kept"))
    reset = _finite(raw.get("reset_ts"))
    tz = raw.get("tz")
    period = raw.get("period")
    if (usd is None or usd <= 0 or settled is None or settled < 0
            or reserved is None or reserved < 0 or kept is None or kept < 0
            or reset is None or reset <= 0
            or not isinstance(tz, str) or not tz
            or not isinstance(period, str) or not period):
        return None
    spent = settled + reserved + kept
    return {
        "schema": ACCOUNT_SCHEMA,
        "billing_account": account,
        "observed_ts": round(float(observed_ts), 6),
        "available": True,
        "reason": None,
        "usd": round(usd, 6),
        "tz": tz,
        "period": period,
        "reset_ts": round(reset, 6),
        "settled_usd": round(settled, 6),
        "reserved_usd": round(reserved, 6),
        "kept_usd": round(kept, 6),
        "remaining_usd": round(max(0.0, usd - spent), 6),
    }


def read(db, account: str, *, at=None) -> dict:
    """The `ameesh-account-budget/1` document of ONE billing account.

    Read-only: one `REPEATABLE READ, READ ONLY` transaction carries the single
    instant `observed_ts` and the day read at that same instant, so the cap,
    the zone, the period and every amount describe the same snapshot. The
    document never opens, settles or releases a reservation and selects no
    `spend_key`, key, path or DSN. The zone is the envelope's, never the
    host's; a DST day keeps the envelope's own bounds.

    An account without an envelope (unknown account included) is
    `available: false` + `no_envelope`, amounts `null` — never zero. A row that
    cannot be rendered faithfully is `invalid_envelope`, same closed shape. A
    database failure propagates: the absence of a read is not an absence of
    envelope. `at` (an ISO instant with its offset) is the deterministic
    oracle used by the tests; the public CLI and HTTP read the database clock.
    """
    if not isinstance(account, str) or not account:
        raise ValueError("account must be a non-empty billing account name")
    with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
        # ONE clock read: the instant `observed_ts` reports is the instant the
        # calendar day is read at (no skew across midnight).
        clock = tx.query(
            "with c as (select coalesce(%s::timestamptz, clock_timestamp()) as at)"
            " select c.at, extract(epoch from c.at)::float8 as ts from c",
            (at,))[0]
        observed = _finite(clock.get("ts"))
        if observed is None:
            raise db_mod.DbError(
                "account envelope unreadable: no clock from the database")
        api = getattr(storage.of(tx), "budgets", None)
        getter = getattr(api, "account_usage", None)
        if getter is None:
            raise db_mod.DbError(
                "account budgets not available on this storage backend")
        rows = getter(account, at=clock["at"])
    if not rows:
        return _unavailable(account, observed, "no_envelope")
    return (_envelope(account, rows[0], observed)
            or _unavailable(account, observed, "invalid_envelope"))


#: #10250 : a module's reservation outside a runner turn, on a bench database
RESERVATION_SCHEMA = "ameesh-account-reservation/1"
#: closed refusal reasons of `module_reserve`/`module_settle`
RESERVATION_REASONS = (
    "invalid_request", "unknown_agent", "unknown_account", "envelope_exceeded",
    "agent_busy", "foreign_owner", "spend_key_conflict", "already_closed",
    "unknown_reservation", "not_open")
#: the ceiling of ONE module reservation, whatever the envelope (USD)
MODULE_MAX_USD = 20.0
#: settlement states a module may write (the runner's `kept` is not one)
MODULE_SETTLE_STATES = ("settled", "released")
_MODULE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
_SPEND_KEY = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


class _Refused(Exception):
    def __init__(self, reason, message, row=None):
        super().__init__(message)
        self.reason, self.message, self.row = reason, message, row


def _module_key(module: str, spend_key: str) -> str:
    """The stored ledger key: namespaced by the module, so a module key never
    names a runner turn nor another module's reservation."""
    return "module:%s:%s" % (module, spend_key)


def _reservation_doc(module, agent, account, spend_key, *, ok, reason=None,
                     message=None, replayed=False, row=None, usage=None):
    usage_doc = None
    if usage:
        usage_doc = {"usd": round(float(usage["usd"]), 6),
                     "settled_usd": round(float(usage["settled"]), 6),
                     "reserved_usd": round(float(usage["reserved"]), 6),
                     "kept_usd": round(float(usage["kept"]), 6),
                     "remaining_usd": round(max(0.0, float(usage["usd"]) - used(usage)), 6),
                     "tz": usage.get("tz"), "period": usage.get("period")}
    return {
        "schema": RESERVATION_SCHEMA,
        "ok": bool(ok),
        "reason": reason,
        "message": message,
        "replayed": bool(replayed),
        "module": module,
        "agent": agent,
        "billing_account": account,
        "spend_key": spend_key,
        "usd": round(float(row["usd"]), 6) if row else None,
        "state": row["state"] if row else None,
        "period": str(row["period"]) if row and row.get("period") is not None else None,
        "budget": usage_doc,
    }


def _check_request(module, agent, account, spend_key):
    if not isinstance(module, str) or not _MODULE.match(module):
        raise _Refused("invalid_request", "module must be a plain module name")
    if not isinstance(agent, str) or not agent or len(agent) > 64:
        raise _Refused("invalid_request", "agent must be a registered agent name")
    if not isinstance(account, str) or not account or len(account) > 128:
        raise _Refused("invalid_request", "account must be a billing account name")
    if not isinstance(spend_key, str) or not _SPEND_KEY.match(spend_key):
        raise _Refused("invalid_request",
                       "spend_key must be 1-128 characters of [A-Za-z0-9._:-]")


_ROW = ("select id, billing_account, agent, state, usd::float8 as usd,"
        " period::text as period, closed_by from account_reservations"
        " where spend_key = %s order by id desc limit 1")


def module_reserve(db, *, module: str, agent: str, account: str, usd,
                   spend_key: str) -> dict:
    """Reserves `usd` on `account` for `agent`, on behalf of `module` (#10250).

    The runner's admission (`account_reserve_tx`: account advisory lock, one
    transaction, settled + open + kept + this one within the cap), plus what
    a module call needs on top: the agent is registered under this exact
    name, the account HAS an envelope (no envelope = refused, never an
    unbounded spend), the amount is finite, > 0 and <= MODULE_MAX_USD, and
    the agent holds no other open reservation — the core admission would
    otherwise mark it `kept`, changing a runner turn's accounting. The same
    `spend_key` replayed with the same agent, account and amount while open
    returns the reservation (`replayed`); once closed it is never reopened.
    Returns an `ameesh-account-reservation/1` document; a database failure
    propagates."""
    try:
        _check_request(module, agent, account, spend_key)
        try:
            amount = float(usd)
        except (TypeError, ValueError):
            amount = math.nan
        if isinstance(usd, bool) or not math.isfinite(amount) or amount <= 0 \
                or amount > MODULE_MAX_USD:
            raise _Refused("invalid_request", "usd must be a finite amount in"
                           " (0, %.2f]" % MODULE_MAX_USD)
        key = _module_key(module, spend_key)
        with db.transaction() as tx:
            # Lock order: the key, then the agent, then (inside the core
            # admission) the account; settle takes the key first too.
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("ameesh-module-reservation:%s" % key,))
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("ameesh-module-reservation-agent:%s" % agent,))
            existing = tx.query(_ROW, (key,))
            if existing:
                row = existing[0]
                if row["agent"] != agent or row["billing_account"] != account:
                    raise _Refused("foreign_owner", "spend_key belongs to another"
                                   " agent or account")
                if abs(float(row["usd"]) - amount) > 1e-9:
                    raise _Refused("spend_key_conflict", "spend_key already reserved"
                                   " another amount", row)
                if row["state"] != "open":
                    raise _Refused("already_closed", "spend_key already %s; a new"
                                   " spend needs a new key" % row["state"], row)
                return _reservation_doc(module, agent, account, spend_key, ok=True,
                                        replayed=True, row=row,
                                        usage=_usage_row(tx, account))
            if storage.of(tx).agents.get_exact(agent) is None:
                raise _Refused("unknown_agent", "agent is not registered")
            if not _usage_row(tx, account):
                raise _Refused("unknown_account", "account has no envelope")
            if tx.query("select 1 from account_reservations where agent = %s"
                        " and state = 'open' limit 1", (agent,)):
                raise _Refused("agent_busy", "agent already holds an open reservation")
            got = storage.of(tx).budgets.account_reserve_tx(tx, account, agent,
                                                            amount, key)
            if not got["ok"]:
                raise _Refused("envelope_exceeded", exhausted_reason(account, got["usage"]))
            if got["usage"] is None:
                # The envelope vanished between the read and the lock: an
                # uncapped row must not survive, the transaction rolls back.
                raise _Refused("unknown_account", "account has no envelope")
            row = tx.query(_ROW, (key,))[0]
            usage = _usage_row(tx, account)
        return _reservation_doc(module, agent, account, spend_key, ok=True,
                                row=row, usage=usage)
    except _Refused as refused:
        return _reservation_doc(module, agent, account, spend_key, ok=False,
                                reason=refused.reason, message=refused.message,
                                row=refused.row)


def module_settle(db, *, module: str, agent: str, account: str, spend_key: str,
                  state: str = "settled") -> dict:
    """Closes `module`'s reservation `spend_key` as `settled` or `released`.

    Only the same module (key namespace), agent and account close it; the
    journal names `module:<name>` as `closed_by`. A reservation already in
    the requested state, closed by this module, is a replay (`replayed`);
    `kept` (the agent reserved again elsewhere) or the other state is
    `not_open`. No cost row is written: the envelope counts settled spend
    from the cost ledger only, so on its own a settlement frees the amount."""
    try:
        _check_request(module, agent, account, spend_key)
        if state not in MODULE_SETTLE_STATES:
            raise _Refused("invalid_request", "state must be settled or released")
        key = _module_key(module, spend_key)
        actor = "module:%s" % module
        with db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("ameesh-module-reservation:%s" % key,))
            rows = tx.query(_ROW.replace(" limit 1", " limit 1 for update"), (key,))
            if not rows:
                raise _Refused("unknown_reservation", "no reservation of this module"
                               " carries spend_key")
            row = rows[0]
            if row["agent"] != agent or row["billing_account"] != account:
                raise _Refused("foreign_owner", "spend_key belongs to another agent"
                               " or account")
            if row["state"] == state and row["closed_by"] == actor:
                return _reservation_doc(module, agent, account, spend_key, ok=True,
                                        replayed=True, row=row,
                                        usage=_usage_row(tx, account))
            if row["state"] != "open":
                raise _Refused("not_open", "reservation is %s" % row["state"], row)
            tx.execute("update account_reservations set state = %s,"
                       " closed_at = clock_timestamp(), closed_by = %s where id = %s",
                       (state, actor, row["id"]))
            row = tx.query(_ROW, (key,))[0]
            usage = _usage_row(tx, account)
        return _reservation_doc(module, agent, account, spend_key, ok=True,
                                row=row, usage=usage)
    except _Refused as refused:
        return _reservation_doc(module, agent, account, spend_key, ok=False,
                                reason=refused.reason, message=refused.message,
                                row=refused.row)


def _usage_row(tx, account):
    rows = storage.of(tx).budgets.account_usage(account)
    return rows[0] if rows else None

# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only observation of an agent's admitted profile (contract E1b, #7636).

`observe()` returns the ``ameesh-agent-observation/1`` document: the admitted
profile (responsible human, canon and placement references, harness, model,
provider, credential mode, capabilities), the lease (owner, epoch, expiry,
turn in progress), the effective execution bounds (context, turn duration,
mail bound, grace, session policy) and the redacted billing envelope of the
agent's account. It also exposes the native turn/sandbox references that are
available at observation time.

The document is a **closed projection**: every field is listed by the builder,
and no `pending_prompt`, `current_prompt`, `election_brief`, working directory,
session path, credential value, key name, account path or raw registry row is
ever selected. Budget figures are amounts, never a credential. A missing fact
is null plus a stable code in `missing`; it is never permission, admission or
zero cost.

Host-local facts are used only when the observed agent runs on the observer's
host. Another host's account profiles and responsible policy are not readable
here: off-host, the budget is refused (`foreign_host`) and the admission is
`null` with `responsible_policy` in `missing`, rather than substituting the
observer's configuration.

Atomicity: the builder opens its own ``REPEATABLE READ, READ ONLY``
transaction (`db.transaction(isolation=…, read_only=True)`) and reads every
fact inside it. One snapshot serves the whole document, and the transaction
cannot write: even alias resolution (`ameesh_resolve_agent_name`) skips its
journal insert in a read-only transaction. The builder performs no claim,
renewal, reservation, settlement, dispatch or canon synchronization.

The public surface is `ameesh agent observe` (CLI) and
``GET /api/v1/agents/{agent}/observation``; both use this builder, so their
`--json` document and HTTP body cannot drift.

#10247 (manaty/ameesh#7347): the profile names the agent's `team`, and the
`policy` block carries the canon card's declared session policy
(`fresh_session`, `failure_wait_min`, …) with the effective values the
executor applies. `observe_many()` reads several agents in ONE repeatable-read
read-only transaction (``ameesh-agent-observations/1``): one `observed_ts`,
one document per known agent in the requested order, one error per unknown
name, never a silent omission and never a partial batch after a read failure.
"""
from __future__ import annotations

from . import (accounts, host_capabilities, modules, placement, registry,
               sandbox_observation, storage)

SCHEMA = "ameesh-agent-observation/1"

#: #10247: the batch document of `observe_many()`
BATCH_SCHEMA = "ameesh-agent-observations/1"

#: #10247: explicit bound of one batch; more names are refused, never cut
MAX_AGENTS = 50

#: #10247: per-agent error codes of a batch (closed in `/1`)
BATCH_ERRORS = ("unknown_agent",)

#: freshness window of a canon state for a NEW turn. The same 300 s window as
#: `placement.SANDBOX_CANON_MAX_AGE`; exported in the document as `max_age_s`
#: so a consumer can apply its own bound instead of guessing ours.
CANON_MAX_AGE_S = placement.SANDBOX_CANON_MAX_AGE

#: stable reason codes of the admission block. The list is closed in `/1`:
#: a new code is an additive value a consumer must read as "not proven
#: admitted", never as permission.
REASONS = (
    "mode_externe",
    "retired",
    "ephemeral_expired",
    "host_claims_closed",
    "handoff_fenced",
    "responsible_missing",
    "responsible_policy_unavailable",
    "canon_state_missing",
    "canon_state_not_ok",
    "canon_stale",
    "canon_ref_mismatch",
    "placement_missing",
    "placement_refused",
    "placement_profile_diverged",
    "module_missing",
    "claim_predicate",
)

#: budget unavailability/rejection codes (closed in `/1`)
BUDGET_REASONS = (
    "no_account_profile",
    "unknown_account_profile",
    "ambiguous_account_profile",
    "account_config_unreadable",
    "no_billing_account",
    "no_account_envelope",
    "foreign_host",
    "exhausted",
)


#: facts this observation cannot supply at observation time. Closed in `/1`;
#: an unknown value is read as "unavailable", never as permission or zero.
MISSING = (
    "account_envelope",
    "budget_headroom",
    "limits",
    "responsible_policy",
    "canon_state",
    "team",
)


class Unknown(LookupError):
    """The observed agent does not exist (CLI exit 3, HTTP 404)."""


class TooMany(ValueError):
    """#10247: a batch names no agent or more than `MAX_AGENTS` (usage)."""


#: One SELECT for the agent, its canon state, its placement and its lease.
#: `at` is read once: every derived age and liveness flag uses the database
#: clock of the snapshot, never the observer's clock. The claim predicate is
#: the core's own `registry.canon_claim_predicate_sql`, not a reimplementation.
#: `__AT__` is `clock_timestamp()` for one agent; a batch uses `now()`, the
#: transaction's own instant, so every document shares one `observed_ts`.
_READ_SQL = """
WITH at AS (SELECT __AT__ AS ts),
r AS (
    SELECT agent_registry.*
      FROM agent_registry
     WHERE name = (SELECT ameesh_resolve_agent_name(%s, %s))
)
SELECT r.name, r.status, r.status_text,
       extract(epoch FROM r.status_since)::float8 AS status_since_ts,
       r.mode, r.stop_reason,
       (r.retired_at IS NOT NULL) AS retired,
       coalesce(r.ephemeral, false) AS ephemeral,
       extract(epoch FROM r.ephemeral_expires_at)::float8 AS ephemeral_expires_ts,
       (coalesce(r.ephemeral, false)
        AND r.ephemeral_expires_at IS NOT NULL
        AND r.ephemeral_expires_at <= at.ts) AS ephemeral_expired,
       r.responsible, r.team, r.declared_policy, r.host, r.harness, r.model, r.provider, r.credential_mode,
       r.capabilities, r.canon, r.canon_ref, r.session_id, r.session_harness,
       r.session_account,
       r.context_max_tokens, r.turn_max_seconds, r.turn_mail_max,
       r.turn_grace_seconds, r.session_policy, r.session_max_tokens,
       r.turn_reread_budget, r.session_reread_budget, r.compact_tokens,
       r.placement_ok, r.placement_ref, r.placement_profile,
       r.placement_diagnostic, r.releve,
       ameesh_placement_profile(r.host, r.harness, r.provider, r.model,
                                r.credential_mode) AS placement_profile_current,
       coalesce(ameesh_host_claims_open(r.host), false) AS host_claims_open,
       coalesce(ameesh_handoff_fenced(r.name), false) AS handoff_fenced,
       __GOVERNED__ AS governed,
       __CLAIM__ AS claim_predicate,
       s.status AS canon_status, s.last_good_commit,
       s.diagnostic AS canon_diagnostic,
       extract(epoch FROM s.checked_at)::float8 AS canon_checked_ts,
       CASE WHEN s.checked_at IS NULL THEN NULL
            ELSE extract(epoch FROM (at.ts - s.checked_at))::float8 END AS canon_age_s,
       r.lease_owner, r.lease_epoch,
       extract(epoch FROM r.lease_expires_at)::float8 AS lease_expires_ts,
       extract(epoch FROM r.lease_since)::float8 AS lease_since_ts,
       (r.lease_owner IS NOT NULL AND r.lease_expires_at IS NOT NULL
        AND r.lease_expires_at > at.ts) AS lease_live,
       (r.status = 'running' AND r.lease_owner IS NOT NULL
        AND r.lease_expires_at IS NOT NULL
        AND r.lease_expires_at > at.ts) AS turn_in_progress,
       extract(epoch FROM at.ts)::float8 AS observed_ts
  FROM r CROSS JOIN at
  LEFT JOIN canon_state s
    ON s.host = r.host AND s.canon = coalesce(r.canon, '')
""".replace("__GOVERNED__", registry.canon_governed_sql("r")).replace(
    "__CLAIM__", registry.canon_claim_predicate_sql("r"))
_ONE_SQL = _READ_SQL.replace("__AT__", "clock_timestamp()")
_BATCH_SQL = _READ_SQL.replace("__AT__", "now()")


def _float(value):
    return None if value is None else float(value)


def _int(value):
    return None if value is None else int(value)


def _bool(value):
    return bool(value)


def _capabilities(value):
    if value is None:
        return []
    if isinstance(value, str):
        # psql renders a text[] as a Postgres array literal; the JSON driver
        # renders a list. Normalise the literal without inventing a value.
        text = value.strip()
        if text.startswith("{") and text.endswith("}"):
            inner = text[1:-1].strip()
            return [] if not inner else [part.strip().strip('"')
                                         for part in inner.split(",")]
        return [text] if text else []
    return [str(item) for item in value]


def _ref_commit(canon_ref):
    """The commit pinned at the end of a canon ref (`...@<commit>`), or None."""
    text = str(canon_ref or "")
    if "@" not in text:
        return None
    commit = text.rsplit("@", 1)[1].strip()
    return commit or None


def _same_host(cfg, row: dict) -> bool:
    """Whether the observer's host is the agent's host.

    Host-local configuration (declared account profiles, the responsible
    policy) describes the observer's host, not another host's. It is used only
    on a same-host read; elsewhere those facts are reported unavailable.
    """
    host = getattr(cfg, "host", "") or ""
    return bool(host) and row.get("host") == host


def _admission(row: dict, *, responsible_required: bool | None, fresh: bool,
               ref_matches: bool) -> dict:
    """The closed admission verdict and its stable reasons.

    `claim_predicate` is the core's own condition (retired, host claims,
    handoff fence, canon state and placement). `admitted` adds the profile
    level: an executable agent, a non-expired ephemeral, the responsible when
    the host requires one, and a *fresh* canon whose pinned commit is the last
    good one.

    `responsible_required` is None when the observer host is not the agent's
    host: that policy is host-local and cannot be read from another host.
    Every other fact is row- or database-global, so a failed profile condition
    still answers `False`; when all of them pass the answer is `None`
    (unknown, never permission) with `responsible_policy_unavailable`.
    Scheduler-only conditions (host holds, tenant claimer) belong to the claim
    path and are not encoded here.
    """
    reasons = []
    if row["mode"] != "execute":
        reasons.append("mode_externe")
    if row["retired"]:
        reasons.append("retired")
    if row["ephemeral_expired"]:
        reasons.append("ephemeral_expired")
    if not row["host_claims_open"]:
        reasons.append("host_claims_closed")
    if row["handoff_fenced"] and row["releve"] not in ("election", "preference"):
        reasons.append("handoff_fenced")
    with_responsible = bool((row.get("responsible") or "").strip())
    if responsible_required is True and not with_responsible:
        reasons.append("responsible_missing")
    if row["governed"]:
        if row["canon_status"] is None:
            reasons.append("canon_state_missing")
        elif row["canon_status"] != "ok":
            reasons.append("canon_state_not_ok")
        if row["placement_ok"] is None:
            reasons.append("placement_missing")
        elif not row["placement_ok"]:
            # #7860: a module its project selects is not installed on this
            # host; the canon stays ok, only this agent is refused. Other
            # placement causes follow it in the diagnostic.
            diagnostic = row.get("placement_diagnostic") or ""
            if diagnostic.startswith(modules.MISSING_PREFIX):
                reasons.append("module_missing")
            if not diagnostic.startswith(modules.MISSING_PREFIX) or "; " in diagnostic:
                reasons.append("placement_refused")
        elif row["placement_profile"] != row["placement_profile_current"]:
            reasons.append("placement_profile_diverged")
        if row["canon_status"] == "ok" and not fresh:
            reasons.append("canon_stale")
        if row["canon_status"] == "ok" and not ref_matches:
            reasons.append("canon_ref_mismatch")
    profile_ok = (bool(row["claim_predicate"]) and row["mode"] == "execute"
                  and not row["ephemeral_expired"]
                  and (not row["governed"] or (fresh and ref_matches)))
    if responsible_required is True and not with_responsible:
        profile_ok = False
    if responsible_required is None:
        admitted = None if profile_ok else False
        if profile_ok:
            reasons.append("responsible_policy_unavailable")
    else:
        admitted = profile_ok
    if admitted is False and not reasons:
        reasons.append("claim_predicate")
    return {"admitted": admitted,
            "claim_predicate": bool(row["claim_predicate"]),
            "governed": bool(row["governed"]),
            "responsible_required": responsible_required,
            "reasons": reasons}


def _canon_block(row: dict, *, observed_ts: float) -> dict | None:
    if not row["governed"]:
        return None
    state = row["canon_status"]
    checked = _float(row["canon_checked_ts"])
    last_good = row["last_good_commit"]
    fresh = False
    if state is not None:
        fresh, _ = placement.canon_fresh(
            {"status": state, "checked_ts": checked, "last_good_commit": last_good},
            now=observed_ts, max_age=CANON_MAX_AGE_S)
    ref_commit = _ref_commit(row["canon_ref"])
    return {
        "name": row.get("canon") or "",
        "state": state,
        "last_good_commit": last_good,
        "checked_ts": checked,
        "age_s": _float(row["canon_age_s"]),
        "max_age_s": float(CANON_MAX_AGE_S),
        "fresh": bool(fresh),
        "ref_commit": ref_commit,
        "ref_matches": bool(ref_commit and last_good
                            and ref_commit == last_good),
        "diagnostic": row.get("canon_diagnostic") or None,
    }


def _placement_block(row: dict) -> dict:
    return {
        "ok": (None if row["placement_ok"] is None
               else bool(row["placement_ok"])),
        "ref": row.get("placement_ref") or None,
        "profile": row.get("placement_profile") or None,
        "current": row.get("placement_profile_current") or None,
        "profile_ok": (None if (row["placement_ok"] is None
                               and row["placement_profile"] is None)
                       else row.get("placement_profile")
                       == row.get("placement_profile_current")),
        "diagnostic": row.get("placement_diagnostic") or None,
    }


#: why the declared capabilities of the agent's host are not readable here
HOST_REASONS = ("canon_unreadable", "host_not_in_canon")


def _host_block(cfg, row: dict) -> dict | None:
    """#7926: capacités déclarées de l'hôte de l'agent (lecture de la fiche).

    Une lecture de fichier, pas une décision : la fiche du canon dit ce que
    l'hôte promet, et l'absence de fiche est un fait nommé, jamais un zéro.
    """
    name = row.get("host") or None
    if not name:
        return None
    try:
        data, _path = host_capabilities.card_for(cfg, name)
    except Exception:  # a canon read never turns the observation into an outage
        return {"name": name, "capabilities": [], "available": False,
                "reason": "canon_unreadable"}
    if data is None:
        return {"name": name, "capabilities": [], "available": False,
                "reason": "host_not_in_canon"}
    declared, _problems, _unknown = host_capabilities.from_card(data)
    return {"name": name, "capabilities": declared, "available": True,
            "reason": None}


def _session_block(row: dict) -> dict | None:
    if not (row.get("session_id") or row.get("session_harness")
            or row.get("session_account")):
        return None
    return {"id": row.get("session_id") or None,
            "harness": row.get("session_harness") or None,
            "account": row.get("session_account") or None}


def _declared_limits(row: dict) -> dict:
    return {
        "context_max_tokens": _int(row.get("context_max_tokens")),
        "turn_max_seconds": _int(row.get("turn_max_seconds")),
        "turn_mail_max": _int(row.get("turn_mail_max")),
        "turn_grace_seconds": _int(row.get("turn_grace_seconds")),
        "session_policy": row.get("session_policy") or None,
        "session_max_tokens": _int(row.get("session_max_tokens")),
        "turn_reread_budget": _int(row.get("turn_reread_budget")),
        "session_reread_budget": _int(row.get("session_reread_budget")),
        "compact_tokens": _int(row.get("compact_tokens")),
    }


def _effective_limits(cfg, row: dict) -> dict:
    from . import exploitation, mechanics
    session = mechanics.session_block(cfg)
    return {
        "context_max_tokens": exploitation.effective_context_max(
            cfg, row, row.get("harness")),
        "turn_max_seconds": exploitation.effective_turn_max_seconds(cfg, row),
        "turn_mail_max": exploitation.effective_turn_mail_max(cfg, row),
        "turn_grace_seconds": exploitation.effective_turn_grace_seconds(
            cfg, row),
        "session_policy": exploitation.effective_policy(cfg, row),
        # `session_max_tokens` has no host-wide effective value: only the
        # per-agent setting exists, so the declared value is the effective
        # one (None = the harness default).
        "session_max_tokens": _int(row.get("session_max_tokens")),
        "turn_reread_budget": exploitation.effective_turn_reread_budget(
            cfg, row, session),
        "session_reread_budget": exploitation.effective_session_reread_budget(
            cfg, row),
        "compact_tokens": exploitation.effective_compact_tokens(row, session),
    }


def _limits_block(cfg, row: dict) -> dict:
    declared = _declared_limits(row)
    effective = _effective_limits(cfg, row) if _same_host(cfg, row) else None
    return {"host": row.get("host") or None,
            "available": effective is not None,
            "declared": declared,
            "effective": effective}


#: the keys of the canon card's declared policy (`canon.CanonAgent
#: .declared_policy`, migration 0590). Closed: another stored key is not shown.
POLICY_KEYS = ("session_policy", "fresh_session", "context_max_tokens",
               "failure_wait_min")


def _stored_policy(row: dict) -> dict:
    """The stored `declared_policy` object, `{}` when none (or not an object).

    The JSON driver returns a dict; psql renders jsonb as text."""
    value = row.get("declared_policy")
    if isinstance(value, str):
        try:
            import json
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _whole(value):
    """#10428: a declared whole number >= 0, or None.

    The canon writes these keys as integers >= 0 (`canon._card_seconds`,
    `_card_tokens`); `0` is a declaration (no floor), distinct from None. A
    boolean, a non-number, a negative or a fractional value declares nothing
    and is never rounded into one; `0.0` is the JSON number `0`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value) if value >= 0 else None


def _session_policy(value):
    """#10428: a declared `session_policy` of the canon grammar, or None.

    The canon keeps only `config.SESSION_POLICIES` (stripped, lower case);
    an empty or other stored string declares nothing."""
    from .config import SESSION_POLICIES
    return value if isinstance(value, str) and value in SESSION_POLICIES else None


def _policy_block(cfg, row: dict) -> dict:
    """#10247: the canon card's declared session policy and its effect.

    `declared` is what the card wrote, each key null when the card does not
    declare it (the executor then keeps the imperative setting). The effective
    `fresh_session` is the executor's own reading of the row, readable from any
    host. The effective `failure_wait_min` (seconds) is the declared floor
    capped by the executor's `failure_backoff_max`, a host setting: it is null
    off the agent's host (`limits` in `missing`), never a guessed zero.
    """
    from . import exploitation
    stored = _stored_policy(row)
    fresh = stored.get("fresh_session")
    session_policy = stored.get("session_policy")
    declared = {
        "session_policy": _session_policy(session_policy),
        "fresh_session": fresh if isinstance(fresh, bool) else None,
        "context_max_tokens": _whole(stored.get("context_max_tokens")),
        "failure_wait_min": _whole(stored.get("failure_wait_min")),
    }
    normalized = dict(row, declared_policy=stored)
    wait = None
    if _same_host(cfg, row):
        # runner.AgentRunner: failure_backoff_max = max(5 s, configured), and
        # failure_wait() never lets the declared floor pierce that ceiling.
        ceiling = max(5.0, float(getattr(cfg, "failure_backoff_max", 300.0)))
        wait = min(ceiling, exploitation.declared_failure_wait_min(normalized))
    return {"declared": declared,
            "fresh_session": exploitation.declared_fresh_session(normalized),
            "failure_wait_min": wait}


def _account_profile(cfg, row: dict, requested: str | None):
    """(profile, reason) of the account to observe, fail-closed.

    The caller may name a declared profile (its prepared binding). Otherwise
    the session's recorded account is used, then the single declared profile.
    No profile is selected by guessing: an unknown or ambiguous selection
    yields a stable reason and no envelope.
    """
    try:
        items = accounts.profiles(cfg, row.get("harness") or "")
    except (accounts.AccountError, OSError):
        return None, "account_config_unreadable"
    if requested is not None:
        profile = accounts.by_name(items, requested)
        return (profile, None) if profile is not None else (
            None, "unknown_account_profile")
    recorded = row.get("session_account") or ""
    if recorded:
        profile = accounts.by_name(items, recorded)
        if profile is not None:
            return profile, None
        return None, "unknown_account_profile"
    if not items:
        return None, "no_account_profile"
    defaults = [profile for profile in items if profile.default]
    if len(defaults) == 1:
        return defaults[0], None
    if len(items) == 1:
        return items[0], None
    return None, "ambiguous_account_profile"


def _empty_budget(account_profile, reason) -> dict:
    """The unavailable budget block: amounts stay null, never zero."""
    return {
        "account_profile": account_profile,
        "billing_account": None,
        "available": False,
        "reason": reason,
        "reserve_usd": None,
        "limit_usd": None,
        "settled_usd": None,
        "reserved_usd": None,
        "kept_usd": None,
        "used_usd": None,
        "remaining_usd": None,
        "admitted": None,
        "period": None,
        "timezone": None,
        "reset_ts": None,
    }


def _budget_block(db, cfg, row: dict, requested: str | None) -> tuple[dict, list]:
    """The redacted envelope of the agent's account, or an unavailable block.

    The declared account profiles are host-local: another host's `p1` may bill
    a different account. Off the agent's host the selection is refused with
    `foreign_host` rather than substituting the observer's account.
    """
    recorded = requested or row.get("session_account") or None
    if not _same_host(cfg, row):
        return _empty_budget(recorded, "foreign_host"), ["account_envelope"]
    profile, reason = _account_profile(cfg, row, requested)
    if profile is None:
        return _empty_budget(recorded, reason), ["account_envelope"]
    block = _empty_budget(profile.name, None)
    block["reserve_usd"] = float(profile.reserve_usd)
    account = getattr(profile, "billing_account", "") or ""
    if not account:
        block["reason"] = "no_billing_account"
        return block, ["account_envelope"]
    # A database failure is not a fact about the envelope: it propagates and
    # the whole observation fails closed (the transaction is already aborted,
    # so returning a partial document would be a lie).
    rows = storage.of(db).budgets.account_usage(account)
    if not rows:
        block["reason"] = "no_account_envelope"
        return block, ["account_envelope"]
    envelope = rows[0]
    settled = float(envelope.get("settled") or 0.0)
    reserved = float(envelope.get("reserved") or 0.0)
    kept = float(envelope.get("kept") or 0.0)
    used = settled + reserved + kept
    limit = float(envelope["usd"])
    remaining = max(0.0, limit - used)
    admitted = used + float(profile.reserve_usd) <= limit + 1e-9
    block.update({
        "available": True,
        "reason": None if admitted else "exhausted",
        "billing_account": account,
        "limit_usd": limit,
        "settled_usd": settled,
        "reserved_usd": reserved,
        "kept_usd": kept,
        "used_usd": used,
        "remaining_usd": remaining,
        "admitted": admitted,
        "period": envelope.get("period"),
        "timezone": envelope.get("tz"),
        "reset_ts": _float(envelope.get("reset_ts")),
    })
    if not admitted:
        return block, ["budget_headroom"]
    return block, []


def _pending_turn(db, row: dict) -> dict | None:
    marker = registry.pending_spend_get(db, row["name"])
    if marker is None:
        return None
    return {"turn_id": marker.get("turn_id") or None,
            "spend_key": marker.get("ledger_key") or None,
            "model": marker.get("model") or None,
            "work_item_id": (str(marker["work_item_id"])
                             if marker.get("work_item_id") is not None else None),
            "created_ts": _float(marker.get("created_ts")),
            "ledger_ambiguous": bool(marker.get("ledger_ambiguous"))}


def _sandbox(db, name: str, *, sees=None) -> dict | None:
    """The current sandbox turn, or None. A read failure propagates: inside
    the observation transaction it is not an absence, it is an outage."""
    return sandbox_observation.current_agents(db, [name], sees=sees).get(name)


def _build(tx, name: str, *, cfg, account_profile: str | None,
           sees=None, sql: str = _ONE_SQL) -> dict:
    rows = tx.query(sql, (name, "agent_observation"))
    if not rows:
        raise Unknown("unknown agent: %s" % name)
    row = rows[0]
    observed_ts = float(row["observed_ts"])
    # The responsible policy is host-local: another host's value is unknown,
    # and a local `False` must not turn a remote admission into `True`.
    responsible_required = (bool(getattr(cfg, "responsible_required", False))
                            if _same_host(cfg, row) else None)
    canon = _canon_block(row, observed_ts=observed_ts)
    fresh = bool(canon["fresh"]) if canon is not None else False
    ref_matches = bool(canon["ref_matches"]) if canon is not None else False
    admission = _admission(row, responsible_required=responsible_required,
                           fresh=fresh, ref_matches=ref_matches)
    limits = _limits_block(cfg, row)
    budget, budget_missing = _budget_block(tx, cfg, row, account_profile)
    missing = list(budget_missing)
    if responsible_required is None:
        missing.append("responsible_policy")
    if not limits["available"]:
        missing.append("limits")
    if canon is not None and canon["state"] is None:
        missing.append("canon_state")
    team = (row.get("team") or "").strip() or None
    if team is None:
        missing.append("team")
    native = {"turn": _pending_turn(tx, row),
              "sandbox": _sandbox(tx, row["name"], sees=sees)}
    return {
        "schema": SCHEMA,
        "observed_ts": observed_ts,
        "agent": {
            "name": row["name"],
            "status": row["status"],
            "status_text": row.get("status_text") or None,
            "status_since_ts": _float(row.get("status_since_ts")),
            "mode": row.get("mode") or "execute",
            "retired": bool(row["retired"]),
            "stop_reason": row.get("stop_reason") or None,
            "ephemeral": bool(row["ephemeral"]),
            "ephemeral_expires_ts": _float(row.get("ephemeral_expires_ts")),
        },
        "profile": {
            "responsible": row.get("responsible") or None,
            "team": team,
            "host": row.get("host") or None,
            "harness": row.get("harness") or None,
            "model": row.get("model") or None,
            "provider": row.get("provider") or None,
            "credential_mode": row.get("credential_mode") or None,
            "capabilities": _capabilities(row.get("capabilities")),
            "canon": row.get("canon") or None,
            "canon_ref": row.get("canon_ref") or None,
            "session": _session_block(row),
        },
        "admission": admission,
        "canon": canon,
        "host": _host_block(cfg, row),
        "placement": _placement_block(row),
        "lease": {
            "owner": row.get("lease_owner") or None,
            "epoch": _int(row.get("lease_epoch")),
            "live": bool(row["lease_live"]),
            "expires_ts": _float(row.get("lease_expires_ts")),
            "since_ts": _float(row.get("lease_since_ts")),
            "turn_in_progress": bool(row["turn_in_progress"]),
        },
        "limits": limits,
        "policy": _policy_block(cfg, row),
        "budget": budget,
        "native": native,
        "missing": missing,
    }


def observe(db, name: str, *, cfg, account_profile: str | None = None,
            sees=None) -> dict:
    """The `ameesh-agent-observation/1` document of one agent.

    Opens a repeatable-read, read-only transaction for the whole document.
    Raises `Unknown` when the agent does not exist. `cfg` supplies the
    observer's host defaults and declared account profiles; it is never
    written, and it is used only when the agent runs on `cfg.host`.
    `account_profile` selects a declared profile to report; without it the
    session's recorded account, then the single declared profile, is used.
    """
    with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
        return _build(tx, name, cfg=cfg, account_profile=account_profile,
                      sees=sees)


#: admission reasons that never explain an `attach_claim` refusal: L46 lets a
#: human interactive session attach an `externe` agent too, so that reason is
#: only the scheduler's own rule and is ignored when another reason is present.
_ATTACH_IGNORED_REASONS = ("mode_externe",)


def _host_claim_facts(tx, host: str | None) -> tuple[dict | None, dict | None]:
    """(host_lifecycle row, live release fence) for the attach classification.

    Read in the same snapshot as the admission row. The lifecycle mode and the
    release fence are the only facts needed to tell a transient closure from a
    deliberate one: `lost` (readings resume, then reconciliation after
    `MIN_STALENESS_S`) and `returning` with closed claims are recoveries;
    `draining`, an active drain window restored through a loss, and a live
    release fence are deliberate closures.
    """
    if not host:
        return None, None
    lifecycle = tx.query(
        "SELECT host, mode, claims_open, generation, release_generation,"
        " release_state, automatic,"
        " extract(epoch FROM return_at)::float8 AS return_ts,"
        " extract(epoch FROM updated_at)::float8 AS updated_ts,"
        " extract(epoch FROM requested_at)::float8 AS requested_ts"
        " FROM host_lifecycle WHERE host = %s", (host,))
    fence = tx.query(
        "SELECT operation,"
        " extract(epoch FROM created_at)::float8 AS created_ts"
        " FROM host_release_fences WHERE host = %s", (host,))
    return (lifecycle[0] if lifecycle else None), (fence[0] if fence else None)


def claim_admission(db, name: str, *, cfg) -> dict:
    """#10747: admission snapshot used by `ameesh attach` refusal and waiting.

    Reuses the exact read and closed reason list of `observe()` (`_ONE_SQL`,
    `_canon_block`, `_admission`) so attach cites the reasons `ameesh agent
    observe` shows instead of a generic message. It also carries the host
    lifecycle and release fence facts needed to classify `host_claims_closed`
    (transient recovery vs deliberate closure). One repeatable-read, read-only
    transaction; no claim, lease or write.
    """
    with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
        rows = tx.query(_ONE_SQL, (name, "agent_observation"))
        if not rows:
            raise Unknown("unknown agent: %s" % name)
        row = rows[0]
        observed_ts = float(row["observed_ts"])
        responsible_required = (bool(getattr(cfg, "responsible_required", False))
                                if _same_host(cfg, row) else None)
        canon = _canon_block(row, observed_ts=observed_ts)
        fresh = bool(canon["fresh"]) if canon is not None else False
        ref_matches = bool(canon["ref_matches"]) if canon is not None else False
        admission = _admission(row, responsible_required=responsible_required,
                               fresh=fresh, ref_matches=ref_matches)
        lifecycle, fence = _host_claim_facts(tx, row.get("host"))
    return {
        "agent": row["name"],
        "host": row.get("host") or None,
        "observed_ts": observed_ts,
        "admitted": admission["admitted"],
        "claim_predicate": admission["claim_predicate"],
        "reasons": list(admission["reasons"]),
        "responsible_required": responsible_required,
        "retired": bool(row["retired"]),
        "ephemeral_expired": bool(row["ephemeral_expired"]),
        "ephemeral_expires_ts": _float(row.get("ephemeral_expires_ts")),
        "canon": canon,
        "placement": _placement_block(row),
        "host_lifecycle": lifecycle,
        "release_fence": fence,
    }


def _host_claims_closed_part(snapshot: dict) -> tuple[bool, str] | None:
    """(transient, text) of `host_claims_closed`, or None when unknown."""
    host = snapshot.get("host") or "?"
    fence = snapshot.get("release_fence")
    if fence:
        return False, "host %s under a release fence (%s)" % (
            host, fence.get("operation") or "?")
    life = snapshot.get("host_lifecycle")
    if not life:
        return None
    mode = str(life.get("mode") or "")
    if mode == "draining":
        return False, "host %s draining (claims closed)" % host
    if mode == "lost":
        observed_ts = snapshot.get("observed_ts")
        restore = (life.get("release_generation") == life.get("generation")
                   and life.get("release_state") == "draining"
                   and not life.get("automatic")
                   and (life.get("return_ts") is None
                        or (observed_ts is not None
                            and float(life["return_ts"]) > float(observed_ts))))
        if restore:
            return False, ("host %s draining (drain window restored through "
                           "loss; claims closed)" % host)
        from .host_lifecycle import MIN_STALENESS_S
        age = ""
        updated = life.get("updated_ts")
        if updated is not None and observed_ts is not None:
            seconds = max(0.0, float(observed_ts) - float(updated))
            age = ", lost %d s ago" % int(round(seconds))
        return True, ("host %s recovering (lost → available after %d s of "
                      "readings%s)" % (host, int(MIN_STALENESS_S), age))
    if mode == "returning" and not life.get("claims_open"):
        return True, ("host %s returning (claims reopen after the busy hook "
                      "and a fresh reading)" % host)
    return None


def _claim_reason_part(code: str, snapshot: dict) -> tuple[bool, str] | None:
    """(transient, human text) of one admission reason, or None if unknown."""
    host = snapshot.get("host") or "?"
    canon = snapshot.get("canon") or {}
    placement = snapshot.get("placement") or {}
    if code == "retired":
        return False, "agent is retired"
    if code == "ephemeral_expired":
        return False, "ephemeral agent expired"
    if code == "host_claims_closed":
        return _host_claims_closed_part(snapshot)
    if code == "handoff_fenced":
        return False, "agent is fenced by an active host handoff"
    if code == "responsible_missing":
        return False, "no responsible human is resolved"
    if code == "responsible_policy_unavailable":
        return False, "responsible policy is not readable from this host"
    if code == "canon_state_missing":
        return False, "no canon state recorded for host %s" % host
    if code == "canon_state_not_ok":
        state = canon.get("state") or "unknown"
        diagnostic = canon.get("diagnostic")
        detail = " (%s)" % diagnostic if diagnostic else ""
        return False, "canon state for host %s is %s%s" % (host, state, detail)
    if code == "canon_stale":
        max_age = canon.get("max_age_s") or float(CANON_MAX_AGE_S)
        age = canon.get("age_s")
        if not str(canon.get("last_good_commit") or "").strip():
            text = "canon state has no last good commit (waiting for canon sync)"
        elif age is None:
            text = "canon sync freshness unknown (freshness window %d s)" % int(max_age)
        elif float(age) > float(max_age):
            text = ("canon sync stale (last sync %d s ago > %d s)"
                    % (int(age), int(max_age)))
        else:
            text = "canon sync not fresh (freshness window %d s)" % int(max_age)
        return True, text
    if code == "canon_ref_mismatch":
        return False, ("canon ref commit %s does not match last good commit %s"
                       % (canon.get("ref_commit") or "?",
                          canon.get("last_good_commit") or "?"))
    if code == "placement_missing":
        return False, "placement not evaluated on host %s" % host
    if code == "placement_refused":
        diagnostic = placement.get("diagnostic")
        return False, ("placement refused%s"
                       % (": %s" % diagnostic if diagnostic else ""))
    if code == "placement_profile_diverged":
        return False, "placement profile diverged from the evaluated profile"
    if code == "module_missing":
        diagnostic = placement.get("diagnostic")
        return False, ("required module missing on host %s%s"
                       % (host, ": %s" % diagnostic if diagnostic else ""))
    return None


def describe_claim_admission(snapshot: dict) -> dict:
    """Attach classification of a `claim_admission()` snapshot (#10747).

    `known` is False when a reason is unmapped or cannot be explained from the
    snapshot: the caller must keep the historical generic refusal and never
    wait. `transient` is True only when every known reason resolves by itself
    (lost/returning host recovery, stale canon sync); any definitive reason
    makes the refusal immediate. `waiting` is the stderr clause; `refusal`
    cites the stable reason codes and their explanation.
    """
    reasons = [code for code in (snapshot.get("reasons") or ())
               if code not in _ATTACH_IGNORED_REASONS]
    if not reasons:
        return {"known": False, "transient": False, "reasons": [],
                "waiting": "", "refusal": ""}
    parts = []
    for code in reasons:
        part = _claim_reason_part(code, snapshot)
        if part is None:
            return {"known": False, "transient": False, "reasons": reasons,
                    "waiting": "", "refusal": ""}
        parts.append((code, bool(part[0]), part[1]))
    transient = all(item[1] for item in parts)
    return {
        "known": True,
        "transient": transient,
        "reasons": [item[0] for item in parts],
        "waiting": ("; ".join(item[2] for item in parts) if transient else ""),
        "refusal": "; ".join("%s: %s" % (item[0], item[2]) for item in parts),
    }


def batch_names(values) -> list[str]:
    """#10247: the requested names, in order, duplicates dropped.

    Each value may be one name or a comma-separated list (`--agents A,B`,
    `?agents=A,B`). An empty batch or more than `MAX_AGENTS` names raises
    `TooMany`: a batch is refused, never silently cut.
    """
    names: list[str] = []
    for value in values:
        for part in str(value or "").split(","):
            part = part.strip()
            if part and part not in names:
                names.append(part)
    if not names:
        raise TooMany("no agent to observe")
    if len(names) > MAX_AGENTS:
        raise TooMany("at most %d agents per observation (%d given)"
                      % (MAX_AGENTS, len(names)))
    return names


def observe_many(db, names, *, cfg, sees=None) -> dict:
    """The `ameesh-agent-observations/1` document of several agents.

    One `REPEATABLE READ, READ ONLY` transaction for the whole batch and one
    `observed_ts` (the transaction's instant). `agents` holds one
    `ameesh-agent-observation/1` document per known agent, in request order;
    `errors` names each unknown agent. A read failure propagates: no partial
    batch. The account profile is not selectable here (the session's recorded
    account, then the single declared profile, as for one agent).
    """
    names = batch_names(names)
    with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
        observed_ts = float(tx.query(
            "SELECT extract(epoch FROM now())::float8 AS ts")[0]["ts"])
        documents, errors = [], []
        for name in names:
            try:
                documents.append(_build(tx, name, cfg=cfg, account_profile=None,
                                        sees=sees, sql=_BATCH_SQL))
            except Unknown:
                errors.append({"agent": name, "code": "unknown_agent"})
    return {"schema": BATCH_SCHEMA, "observed_ts": observed_ts,
            "requested": names, "agents": documents, "errors": errors}

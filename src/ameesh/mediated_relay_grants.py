# SPDX-License-Identifier: AGPL-3.0-only
"""Narrow model-relay bearers for authenticated mediated executor sessions.

This storage boundary is not an HTTP endpoint. Callers must supply a
server-selected tier and policy, never values supplied by the job.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import secrets

from . import relay
from .mediated_executor import identity, scope
from .mediated_executor.interfaces import AuthError
from .mediated_relay_policy import TIERS, Policy, select

PREFIX = 'amrg1.'
_TOKEN = re.compile(r'amrg1\.[A-Za-z0-9_-]{43}\Z')
MAX_LIFETIME_SECONDS = 3600
SEAT_TTL_SECONDS = 600


@dataclasses.dataclass(frozen=True)
class Grant:
    tier: str
    base_url: str
    turn_token: str = dataclasses.field(repr=False)
    expires_at: float
    policy_ref: str


@dataclasses.dataclass(frozen=True)
class Admission:
    """Registry identity and server policy for an authenticated live lease."""
    responsible: str
    policy: Policy
    expires_at: float


def admit(db, *, session_token, policies):
    """Read the registry owner and policy only for a currently held lease.

    This is not permission to start a turn: final issuance must recheck the
    lease, responsible and policy after the executor has selected locally.
    """
    if not isinstance(policies, dict):
        raise ValueError('invalid policies')
    with db.transaction() as tx:
        principal = identity.DbIdentityProvider(tx, cache_s=0).verify_kind(session_token, 'session')
        if (not principal.agent or principal.agent not in
                scope.HostScopeRules(tx).admitted_agents(principal)):
            raise AuthError('token_invalid', 'role outside executor scope')
        policy = policies.get(principal.mesh)
        if not isinstance(policy, Policy):
            raise AuthError('token_invalid', 'mesh has no relay policy')
        rows = tx.query("""
            SELECT a.responsible,
                   extract(epoch from least(t.expires_at, a.lease_expires_at))::float8 AS expires_ts
              FROM executor_tokens t
              JOIN executors e ON e.id = t.executor_id
              JOIN agent_registry a ON a.name = t.agent AND a.lease_epoch = t.epoch
             WHERE t.token_sha256 = %s AND t.kind = 'session'
               AND t.expires_at > clock_timestamp() AND e.revoked_at IS NULL
               AND a.host = e.host AND a.lease_expires_at > clock_timestamp()
               AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
               AND e.id = %s AND a.name = %s AND a.lease_epoch = %s
        """, (identity.sha256_hex(session_token), principal.executor_id,
              principal.agent, principal.epoch))
        if not rows:
            raise AuthError('token_expired', 'session or lease expired')
        responsible = rows[0]['responsible']
        if not isinstance(responsible, str) or not re.fullmatch(
                r'human:[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}', responsible):
            raise AuthError('token_invalid', 'agent has no resolved human responsible')
        return Admission(responsible, policy, float(rows[0]['expires_ts']))


def issue(db, *, session_token, role, run_ref, policies, base_urls,
          has_deepseek_harness, available):
    """Select server-configured policy by authenticated mesh and issue a grant.

    Policies, URLs, harness capability and availability are trusted server
    inputs, not fields accepted from the executor or the sandbox.
    """
    if (not isinstance(role, str) or not role
            or not isinstance(run_ref, str) or not 1 <= len(run_ref) <= 256
            or not isinstance(policies, dict) or not isinstance(base_urls, dict)):
        raise ValueError('invalid grant request')
    token = PREFIX + secrets.token_urlsafe(32)
    with db.transaction() as tx:
        # A fresh provider avoids a cached session admission; the insert below
        # independently rechecks the credential, executor and current lease.
        principal = identity.DbIdentityProvider(tx, cache_s=0).verify_kind(session_token, 'session')
        if (role != principal.agent or role not in scope.HostScopeRules(tx).admitted_agents(principal)):
            raise AuthError('token_invalid', 'role outside executor scope')
        policy = policies.get(principal.mesh)
        if not isinstance(policy, Policy):
            raise AuthError('token_invalid', 'mesh has no relay policy')
        # Until the owner decision there is no plan issuer, regardless of
        # configuration or a buggy availability callback.
        tier = select(policy, has_deepseek_harness=has_deepseek_harness,
                      available=lambda candidate: candidate != 'plan' and available(candidate))
        if tier is None:
            raise AuthError('token_invalid', 'no relay tier available')
        base_url = base_urls.get(tier)
        if not isinstance(base_url, str):
            raise ValueError('missing server relay URL')
        relay.check_upstream(base_url)
        policy_ref = policy.fingerprint()
        rows = tx.query('''
            INSERT INTO mediated_relay_grants
                (token_sha256, executor_id, agent, lease_epoch, run_ref, tier, policy_ref, expires_at)
            SELECT %s, e.id, a.name, a.lease_epoch, %s, %s, %s,
                   least(t.expires_at, a.lease_expires_at,
                         clock_timestamp() + make_interval(secs => %s))
              FROM executor_tokens t
              JOIN executors e ON e.id = t.executor_id
              JOIN agent_registry a ON a.name = t.agent AND a.lease_epoch = t.epoch
             WHERE t.token_sha256 = %s AND t.kind = 'session'
               AND t.expires_at > clock_timestamp() AND e.revoked_at IS NULL
               AND a.host = e.host AND a.lease_expires_at > clock_timestamp()
               AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
               AND e.id = %s AND a.name = %s AND a.lease_epoch = %s
            RETURNING extract(epoch from expires_at)::float8 AS expires_ts
        ''', (identity.sha256_hex(token), run_ref, tier, policy_ref,
              MAX_LIFETIME_SECONDS, identity.sha256_hex(session_token),
              principal.executor_id, role, principal.epoch))
        if not rows:
            raise AuthError('token_expired', 'session or lease expired')
    return Grant(tier, base_url, token, float(rows[0]['expires_ts']), policy_ref)


def finalize(db, *, session_token, run_ref, policies, base_urls, tier,
             account_name, responsible, policy_ref, has_deepseek_harness,
             plan_selector=None):
    """Record the locally selected tier after revalidating the lease and policy.

    The executor must select in server order and filter local plan profiles by
    the responsible returned by ``admit``.  No native credential is sent here.
    """
    if (not isinstance(run_ref, str) or not 1 <= len(run_ref) <= 256
            or not isinstance(policies, dict) or not isinstance(base_urls, dict)
            or not isinstance(responsible, str) or not re.fullmatch(
                r'human:[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}', responsible)
            or not isinstance(policy_ref, str)
            or not isinstance(has_deepseek_harness, bool)):
        raise ValueError('invalid relay selection')
    if account_name is not None:
        raise ValueError('account is selected by the relay')
    token = PREFIX + secrets.token_urlsafe(32)
    with db.transaction() as tx:
        principal = identity.DbIdentityProvider(tx, cache_s=0).verify_kind(session_token, 'session')
        if (not principal.agent or principal.agent not in
                scope.HostScopeRules(tx).admitted_agents(principal)):
            raise AuthError('token_invalid', 'role outside executor scope')
        policy = policies.get(principal.mesh)
        if (not isinstance(policy, Policy) or policy.fingerprint() != policy_ref
                or tier not in policy.order
                or (tier == 'api_key' and not policy.allow_paid_fallback)
                or (tier == 'deepseek' and not has_deepseek_harness)):
            raise AuthError('token_invalid', 'tier or policy no longer admitted')
        base_url = base_urls.get(tier)
        if not isinstance(base_url, str):
            raise ValueError('missing server relay URL')
        relay.check_upstream(base_url)
        if tier == 'plan':
            tx.query("select pg_advisory_xact_lock(hashtextextended(%s, 9579))", (responsible,))
        rows = tx.query("""
            INSERT INTO mediated_relay_grants
                (token_sha256, executor_id, agent, lease_epoch, run_ref, tier,
                 policy_ref, responsible, account_name, expires_at, seat_expires_at, allow_api_fallback,
                 seat_ttl_seconds)
            SELECT %s, e.id, a.name, a.lease_epoch, %s, %s, %s, a.responsible, %s,
                   least(t.expires_at, a.lease_expires_at,
                         clock_timestamp() + make_interval(secs => %s)),
                   CASE WHEN %s = 'plan' THEN least(t.expires_at, a.lease_expires_at,
                       clock_timestamp() + make_interval(secs => %s)) ELSE NULL END, %s, %s
              FROM executor_tokens t
              JOIN executors e ON e.id = t.executor_id
              JOIN agent_registry a ON a.name = t.agent AND a.lease_epoch = t.epoch
             WHERE t.token_sha256 = %s AND t.kind = 'session'
               AND t.expires_at > clock_timestamp() AND e.revoked_at IS NULL
               AND a.host = e.host AND a.lease_expires_at > clock_timestamp()
               AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
               AND e.id = %s AND a.name = %s AND a.lease_epoch = %s
               AND a.responsible = %s
            RETURNING extract(epoch from expires_at)::float8 AS expires_ts
        """, (identity.sha256_hex(token), run_ref, tier, policy_ref, account_name,
              MAX_LIFETIME_SECONDS, tier, policy.seat_ttl_seconds,
              (policy.allow_paid_fallback and 'api_key' in policy.order and 'plan' in policy.order
               and policy.order.index('api_key') > policy.order.index('plan')),
              policy.seat_ttl_seconds, identity.sha256_hex(session_token), principal.executor_id,
              principal.agent, principal.epoch, responsible))
        if not rows:
            raise AuthError('token_expired', 'lease or responsible changed')
        # Check the login only after the insert has verified the live lease and
        # responsible. Failure rolls back the insert and cannot probe another
        # human's account or trigger a refresh for it.
        if tier == 'plan':
            from .accounts import NAME_RE
            selected = plan_selector(tx, responsible, principal.agent) if plan_selector else None
            if selected is None:
                raise AuthError('plan_unavailable', 'plan account unavailable')
            if not isinstance(selected, str) or not NAME_RE.fullmatch(selected):
                raise ValueError('invalid relay account selection')
            tx.execute("UPDATE mediated_relay_grants SET account_name = %s WHERE token_sha256 = %s",
                       (selected, identity.sha256_hex(token)))
    return Grant(tier, base_url, token, float(rows[0]['expires_ts']), policy_ref)


def finalizer_for_pool(pool, *, policies, base_urls, has_deepseek_harness,
                       plan_selector=None, plan_probe=None):
    policies, base_urls = dict(policies), dict(base_urls)

    def finalize_session(session_token, data):
        with pool.connection() as conn:
            selector = plan_selector
            if data.get('tier') == 'plan' and plan_probe is not None:
                admission = admit(conn, session_token=session_token, policies=policies)
                if admission.responsible != data.get('responsible'):
                    raise AuthError('token_invalid', 'responsible changed')
                probed = plan_probe(admission.responsible)
                selector = lambda tx, responsible, agent: plan_selector(tx, responsible, agent, probed=probed)
            return finalize(conn, session_token=session_token, policies=policies,
                            base_urls=base_urls, has_deepseek_harness=has_deepseek_harness,
                            plan_selector=selector,
                            **data)
    return finalize_session


def admission_for_pool(pool, *, policies):
    policies = dict(policies)

    def admit_session(session_token):
        with pool.connection() as conn:
            return admit(conn, session_token=session_token, policies=policies)
    return admit_session


def issuer_for_pool(pool, *, policies, base_urls, has_deepseek_harness, available):
    """Bind trusted server configuration to the HTTP admission callback."""
    policies = dict(policies)
    base_urls = dict(base_urls)

    def issue_for_session(session_token, role, run_ref):
        with pool.connection() as conn:
            return issue(conn, session_token=session_token, role=role, run_ref=run_ref,
                         policies=policies, base_urls=base_urls,
                         has_deepseek_harness=has_deepseek_harness, available=available)
    return issue_for_session


@dataclasses.dataclass(frozen=True)
class VerifiedGrant:
    identity: relay.Identity
    tier: str
    policy_ref: str
    responsible: str | None = None
    account_name: str | None = None
    seat_ttl_seconds: int = SEAT_TTL_SECONDS


def verify(db, token, *, tier):
    """Recheck revocation and the exact lease on every request, without cache."""
    if not isinstance(token, str) or not _TOKEN.fullmatch(token) or tier not in TIERS:
        raise relay.TokenError('invalid mediated relay token')
    rows = db.query('''
        SELECT g.executor_id, g.agent, g.lease_epoch, g.run_ref, g.tier, g.policy_ref,
               g.responsible, g.account_name, g.seat_ttl_seconds,
               e.host, a.lease_owner, extract(epoch from g.expires_at)::float8 AS expires_ts
          FROM mediated_relay_grants g
          JOIN executors e ON e.id = g.executor_id
          JOIN agent_registry a ON a.name = g.agent AND a.lease_epoch = g.lease_epoch
         WHERE g.token_sha256 = %s AND g.tier = %s AND g.revoked_at IS NULL
           AND g.expires_at > clock_timestamp() AND e.revoked_at IS NULL
           AND a.host = e.host AND a.lease_expires_at > clock_timestamp()
           AND (g.responsible IS NULL OR g.responsible = a.responsible)
           AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
    ''', (hashlib.sha256(token.encode()).hexdigest(), tier))
    if not rows:
        raise relay.TokenError('mediated relay grant invalid or expired')
    row = rows[0]
    return VerifiedGrant(relay.Identity(row['executor_id'], row['host'], row['agent'],
                                        row['lease_owner'], row['lease_epoch'],
                                        turn=row['run_ref'], expires_ts=row['expires_ts']),
                         row['tier'], row['policy_ref'], row['responsible'], row['account_name'], row['seat_ttl_seconds'])


def is_token(value) -> bool:
    """True for a syntactically valid mediated relay bearer."""
    return isinstance(value, str) and bool(_TOKEN.fullmatch(value))


def revoke(db, token):
    """Revoke a bearer without retaining it in the database.

    Idempotent: a replayed signal keeps the first ``revoked_at`` and returns
    the same grant.  ``None`` means this bearer was never issued; no
    ``run_ref`` or other free-form value is ever accepted as proof of the end
    of a run.  The grant row itself is the registry proof of the release.
    """
    if not is_token(token):
        raise relay.TokenError('invalid mediated relay token')
    rows = db.query(
        'UPDATE mediated_relay_grants '
        'SET revoked_at = coalesce(revoked_at, clock_timestamp()) '
        'WHERE token_sha256 = %s RETURNING agent, tier, revoked_at',
        (hashlib.sha256(token.encode()).hexdigest(),))
    return rows[0] if rows else None


def begin_plan_request(db, token, *, cfg, probed=None):
    """Reserve a plan seat under the same lock as initial admission.

    Return the verified grant and generation, or the authorized API fallback.
    A stale in-flight counter is reset when its heartbeat has expired.
    """
    from . import mediated_plan_auth
    grant = verify(db, token, tier='plan')
    digest = hashlib.sha256(token.encode()).hexdigest()
    ttl = grant.seat_ttl_seconds
    profiles = (mediated_plan_auth.usable_accounts(cfg, grant.responsible)
                if probed is None else probed)
    with db.transaction() as tx:
        tx.query('select pg_advisory_xact_lock(hashtextextended(%s, 9579))',
                 (grant.responsible,))
        rows = tx.query('''
            SELECT g.account_name, g.seat_generation, g.allow_api_fallback,
                   g.seat_expires_at > clock_timestamp() AS seat_live
              FROM mediated_relay_grants g
              JOIN executors e ON e.id = g.executor_id
              JOIN agent_registry a ON a.name = g.agent AND a.lease_epoch = g.lease_epoch
             WHERE g.token_sha256 = %s AND g.tier = 'plan' AND g.revoked_at IS NULL
               AND g.expires_at > clock_timestamp() AND e.revoked_at IS NULL
               AND a.host = e.host AND a.responsible = g.responsible
               AND a.lease_expires_at > clock_timestamp()
               AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
             FOR UPDATE OF g
        ''', (digest,))
        if not rows:
            raise relay.TokenError('mediated relay grant invalid or expired')
        row = rows[0]
        if not row['seat_live']:
            account = mediated_plan_auth.select_account(tx, cfg, grant.responsible,
                                                         grant.identity.agent, probed=profiles,
                                                         preferred=row['account_name'])
            if account is None:
                if row['allow_api_fallback']:
                    tx.execute("UPDATE mediated_relay_grants SET last_served_tier = 'api_key' WHERE token_sha256 = %s", (digest,))
                    return grant, None, None
                raise relay.Refused(503, 'seat_unavailable', 'plan seat unavailable', 1)
            generation = row['seat_generation'] + 1
            tx.execute('''UPDATE mediated_relay_grants SET account_name = %s,
                       seat_generation = %s, seat_inflight = 0
                       WHERE token_sha256 = %s''', (account, generation, digest))
            grant = dataclasses.replace(grant, account_name=account)
        else:
            generation = row['seat_generation']
        tx.execute('''UPDATE mediated_relay_grants SET seat_inflight = seat_inflight + 1,
                   seat_expires_at = least(expires_at, clock_timestamp() + make_interval(secs => %s)),
                   last_served_tier = 'plan'
                   WHERE token_sha256 = %s''', (ttl, digest))
        return grant, generation, digest


def heartbeat_plan_request(db, digest, generation, *, ttl=SEAT_TTL_SECONDS):
    rows = db.query('''UPDATE mediated_relay_grants g SET seat_expires_at =
        least(g.expires_at, a.lease_expires_at, clock_timestamp() + make_interval(secs => %s))
        FROM agent_registry a, executors e
        WHERE g.token_sha256 = %s AND g.seat_generation = %s AND g.seat_inflight > 0
          AND g.revoked_at IS NULL AND g.expires_at > clock_timestamp()
          AND g.seat_expires_at > clock_timestamp() AND e.id = g.executor_id
          AND e.revoked_at IS NULL AND a.name = g.agent AND a.lease_epoch = g.lease_epoch
          AND a.host = e.host AND a.responsible = g.responsible
          AND a.lease_expires_at > clock_timestamp()
          AND starts_with(a.lease_owner, 'exec:' || e.id || ':')
        RETURNING g.token_sha256''', (ttl, digest, generation))
    return bool(rows)


def end_plan_request(db, digest, generation, *, ttl=SEAT_TTL_SECONDS):
    db.execute('''UPDATE mediated_relay_grants SET seat_inflight = seat_inflight - 1,
        seat_expires_at = least(expires_at, clock_timestamp() + make_interval(secs => %s))
        WHERE token_sha256 = %s AND seat_generation = %s AND seat_inflight > 0
          AND revoked_at IS NULL AND seat_expires_at > clock_timestamp()''',
        (ttl, digest, generation))

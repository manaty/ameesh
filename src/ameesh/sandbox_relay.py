# SPDX-License-Identifier: AGPL-3.0-only
"""Turn-scoped relay credentials, issued only after durable admission (#5140).

Only the digest of a random bearer is stored. The verified identity (agent,
owner, lease epoch, host) and the deadline always come from the admission,
never from a caller's claims. The spend key is reached through the turn id
(`sandbox_turns.spend_key`), never carried by the token (#5217/N1).
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass

from . import relay
from .storage.postgres import sandbox as s1

PREFIX = 'amsb1.'
_TOKEN = re.compile(r'amsb1\.[A-Za-z0-9_-]{43}\Z')

#: states in which a sandbox turn admits no bearer and no longer fences the
#: agent's ordinary lease bearer; the sandbox storage boundary owns this set.
#: `expired`/`lost` may have no `completed_at`: retention is then bounded on
#: `deadline_ts` (the bearer was already useless after it).
_TERMINAL_STATES = tuple(sorted(s1.TERMINAL))
_TERMINAL_SQL = "('" + "','".join(_TERMINAL_STATES) + "')"


def _identity(tx, turn_id, agent, owner, epoch, host):
    # Same lock order as cancellation/completion: sandbox, then registry.
    row = s1._locked(tx, turn_id)
    if row['agent'] != agent:
        raise s1.Refusal('stale')
    s1._revoked(row)
    s1._live(tx, row, owner, epoch)
    s1._late(tx, row)
    registry = tx.query('select host from agent_registry where name = %s', (agent,))
    if not registry or registry[0]['host'] != host:
        raise s1.Refusal('stale')
    expiry = tx.query('select extract(epoch from deadline_ts)::float8 as expiry'
                      ' from sandbox_turns where turn_id = %s', (turn_id,))[0]['expiry']
    return relay.Identity('sandbox:' + turn_id, host, agent, owner, int(epoch),
                          turn=turn_id, expires_ts=float(expiry))


def live_identity(tx, turn_id, agent, owner, epoch, host):
    """Re-read a live admission for another capability (workspace, #9725).

    The caller already holds the transaction; this is the same fencing the
    relay bearer uses (revocation, late deadline, registry host), never a
    caller-supplied claim.
    """
    return _identity(tx, turn_id, agent, owner, epoch, host)


def issue(db, *, agent, owner, epoch, turn_id, host):
    """Return a bearer and verified identity; the DB clock bounds its life."""
    token = PREFIX + secrets.token_urlsafe(32)
    with db.transaction() as tx:
        identity = _identity(tx, turn_id, agent, owner, epoch, host)
        tx.execute('insert into sandbox_relay_tokens (token_sha256,turn_id,host)'
                   ' values (%s,%s,%s)', (hashlib.sha256(token.encode()).hexdigest(), turn_id, host))
    return token, identity


class Tokens:
    """Separate verifier: an ordinary lease bearer is never a sandbox bearer."""

    def __init__(self, db):
        self.db = db

    def verify_token(self, token):
        return self._verify(token, admission=False)

    def verify_plan_admission(self, token):
        """Resolve plan inputs from the live sandbox admission, never the Job."""
        return self._verify(token, admission=True)

    def _verify(self, token, *, admission):
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise relay.TokenError('sandbox turn token required')
        try:
            with self.db.transaction() as tx:
                rows = tx.query('select s.turn_id,s.agent,s.owner,s.lease_epoch,t.host'
                                ' from sandbox_relay_tokens t'
                                ' join sandbox_turns s on s.turn_id = t.turn_id'
                                ' join agent_registry r on r.name = s.agent'
                                ' where t.token_sha256 = %s',
                                (hashlib.sha256(token.encode()).hexdigest(),))
                if not rows:
                    raise relay.TokenError('unknown sandbox turn token')
                row = rows[0]
                identity = _identity(tx, row['turn_id'], row['agent'], row['owner'],
                                     row['lease_epoch'], row['host'])
                if not admission:
                    return identity
                facts = tx.query('select s.profile_ref,s.profile_digest,s.placement_ref,'
                                 ' s.placement_digest,s.canon_ref,r.billing_account,'
                                 ' a.responsible,a.canon as registry_canon,s.limits from sandbox_turns s'
                                 ' join tranche_reservations r on r.spend_key = s.spend_key'
                                 ' and r.turn_id = s.turn_id and r.agent = s.agent'
                                 ' join account_reservations ar on ar.spend_key = s.spend_key'
                                 ' and ar.billing_account = r.billing_account and ar.agent = s.agent'
                                 ' join agent_registry a on a.name = s.agent'
                                 ' where s.turn_id = %s', (identity.turn,))
                if len(facts) != 1 or not all(facts[0].get(k) for k in
                        ('profile_ref', 'profile_digest', 'placement_ref', 'placement_digest',
                         'canon_ref', 'billing_account', 'responsible')):
                    raise relay.TokenError('sandbox admission unavailable')
                values = dict(facts[0])
                limits = values.pop('limits')
                if (not isinstance(limits, dict) or not isinstance(limits.get('model'), str)
                        or not limits['model'].strip()
                        or limits.get('model_source') != {
                            'profile_ref': values['profile_ref'], 'canon_ref': values['canon_ref']}):
                    raise relay.TokenError('sandbox model unavailable')
                return PlanAdmission(identity=identity, model=limits['model'], **values)
        except s1.Refusal as exc:
            raise relay.TokenError(exc.code) from None


@dataclass(frozen=True)
class PlanAdmission:
    identity: relay.Identity
    profile_ref: str
    profile_digest: str
    placement_ref: str
    placement_digest: str
    canon_ref: str
    billing_account: str
    responsible: str
    model: str
    registry_canon: str | None = None


def admitted_policy(cfg, admission):
    """Read tier permissions from the exact cards used to admit this turn."""
    from . import canon, mediated_relay_policy
    try:
        matches = [c for c in canon.load_configured(cfg) if c.owns(admission.registry_canon)]
        if len(matches) != 1:
            raise ValueError('ambiguous canon')
        source = matches[0]
        loaded = canon.load(source.root, ref=admission.canon_ref, default=source.is_default)
        if (not loaded.readable or loaded.untrusted or not loaded.sources
                or loaded.sources[0].commit != admission.canon_ref):
            raise ValueError('untrusted admission revision')
        agent = loaded.agent(admission.identity.agent)
        host = loaded.host(admission.identity.host)
        if (agent is None or host is None or agent.sandbox is None or host.policy.sandbox is None
                or agent.fiche.ref != admission.profile_ref
                or host.fiche.ref != admission.placement_ref
                or canon.card_digest(agent.fiche) != admission.profile_digest
                or canon.card_digest(host.fiche) != admission.placement_digest
                or agent.model != admission.model):
            raise ValueError('admitted cards differ')
        return mediated_relay_policy.sandbox_policy(
            agent.sandbox, host.policy.sandbox, ref=admission.canon_ref)
    except Exception:
        raise relay.TokenError('sandbox admission policy unavailable') from None


def api_key_for_admission(cfg, admission):
    """Use only the server-side API profile bound to the turn's billing account."""
    from . import accounts
    try:
        profiles = [profile for profile in accounts.profiles(cfg, 'codex')
                    if profile.kind == 'api_key_env'
                    and profile.billing_account == admission.billing_account]
        if len(profiles) != 1:
            raise ValueError('missing or ambiguous API profile')
        env = {}
        accounts.apply_env(env, profiles[0])
        key = env.get(profiles[0].env)
        if not isinstance(key, str) or not key:
            raise ValueError('API credential unavailable')
        return key
    except (accounts.AccountError, OSError, ValueError):
        raise relay.TokenError('sandbox API credential unavailable') from None


def select_once(db, admission, policy, *, select_plan, api_available,
                deepseek_available=lambda: False):
    """Bind one eligible tier to a live turn, serializing concurrent callers.

    Callers must verify the bearer and load its admitted policy first. The
    sandbox and lease are rechecked under lock before credentials are probed.
    The stored choice is reused on every subsequent call, including retries.

    The DeepSeek tier speaks Messages in the existing server relay; it is a
    server availability fact, never a Job input. Its protocol differs from
    plan/API, so it is fixed for the whole turn and never falls back in-turn.
    The default callback refuses the tier: an older caller keeps exactly the
    pre-#9659 behavior (no DeepSeek tier) instead of selecting one it cannot
    serve.
    """
    from .mediated_relay_policy import Policy
    if not isinstance(policy, Policy) or policy.ref != admission.canon_ref:
        raise relay.TokenError('sandbox policy unavailable')
    identity = admission.identity
    try:
        with db.transaction() as tx:
            _identity(tx, identity.turn, identity.agent, identity.lease_owner,
                      identity.lease_epoch, identity.host)
            current = tx.query('select responsible,canon from agent_registry where name = %s',
                               (identity.agent,))
            if (len(current) != 1 or current[0]['responsible'] != admission.responsible
                    or current[0]['canon'] != admission.registry_canon):
                raise relay.TokenError('sandbox admission changed')
            rows = tx.query('select tier,account_name,policy_ref from sandbox_relay_selections'
                            ' where turn_id = %s', (identity.turn,))
            fingerprint = policy.fingerprint()
            if rows:
                row = rows[0]
                if row['policy_ref'] != fingerprint or row['tier'] not in policy.order:
                    raise relay.TokenError('sandbox selection mismatch')
                return row['tier'], row['account_name']
            # Serialize admissions for the same human until the selection insert commits.
            tx.query("select pg_advisory_xact_lock(hashtextextended(%s, 9579))",
                     (admission.responsible,))
            _identity(tx, identity.turn, identity.agent, identity.lease_owner,
                      identity.lease_epoch, identity.host)
            current = tx.query('select responsible,canon from agent_registry where name = %s',
                               (identity.agent,))
            if (len(current) != 1 or current[0]['responsible'] != admission.responsible
                    or current[0]['canon'] != admission.registry_canon):
                raise relay.TokenError('sandbox admission changed')
            rows = tx.query('select tier,account_name,policy_ref from sandbox_relay_selections'
                            ' where turn_id = %s', (identity.turn,))
            if rows:
                row = rows[0]
                if row['policy_ref'] != fingerprint or row['tier'] not in policy.order:
                    raise relay.TokenError('sandbox selection mismatch')
                return row['tier'], row['account_name']
            for tier in policy.order:
                account = None
                if tier == 'plan':
                    account = select_plan(tx, admission.responsible, identity.agent)
                    if not account:
                        continue
                    from .accounts import NAME_RE
                    if not isinstance(account, str) or not NAME_RE.fullmatch(account):
                        raise relay.TokenError('invalid sandbox account selection')
                elif tier == 'deepseek':
                    # Messages harness, existing server relay: the selection
                    # only records the tier; no seat and no account name.
                    if deepseek_available() is not True:
                        continue
                elif tier == 'api_key':
                    # Check the model bound to this admission, never an
                    # arbitrary request model or a substituted default.
                    if api_available(admission.model) is not True:
                        continue
                else:
                    continue
                tx.execute('insert into sandbox_relay_selections'
                           ' (turn_id,tier,account_name,policy_ref) values (%s,%s,%s,%s)',
                           (identity.turn, tier, account, fingerprint))
                return tier, account
            raise relay.TokenError('sandbox relay unavailable')
    except s1.Refusal:
        raise relay.TokenError('sandbox turn unavailable') from None


def selected(db, admission, policy):
    """Read an existing choice; a model request cannot select its own tier."""
    from .mediated_relay_policy import Policy
    if not isinstance(policy, Policy) or policy.ref != admission.canon_ref:
        raise relay.TokenError('sandbox policy unavailable')
    identity = admission.identity
    try:
        with db.transaction() as tx:
            _identity(tx, identity.turn, identity.agent, identity.lease_owner,
                      identity.lease_epoch, identity.host)
            current = tx.query('select responsible,canon from agent_registry where name = %s',
                               (identity.agent,))
            if (len(current) != 1 or current[0]['responsible'] != admission.responsible
                    or current[0]['canon'] != admission.registry_canon):
                raise relay.TokenError('sandbox admission changed')
            rows = tx.query('select tier,account_name,policy_ref from sandbox_relay_selections'
                            ' where turn_id = %s', (identity.turn,))
            if (len(rows) != 1 or rows[0]['policy_ref'] != policy.fingerprint()
                    or rows[0]['tier'] not in policy.order):
                raise relay.TokenError('sandbox selection unavailable')
            return rows[0]['tier'], rows[0]['account_name']
    except s1.Refusal:
        raise relay.TokenError('sandbox turn unavailable') from None


def _selection_transition(db, admission, expected_tier, request_id, *, fallback_reason=None,
                          policy_ref=None):
    """Fence delivery or an eligible fallback against every other request.

    The request marker must already exist for this turn. Marking delivery
    immediately before writing is conservative: a failed client write still
    closes the fallback window. No network operation runs under this lock.
    """
    identity = admission.identity
    if expected_tier not in ('plan', 'deepseek', 'api_key') or not isinstance(request_id, str) or not request_id:
        raise relay.TokenError('invalid sandbox request')
    if fallback_reason is not None and (expected_tier != 'plan' or fallback_reason not in
                                       ('plan_unavailable', 'rate_limit', 'connection')):
        raise relay.TokenError('invalid sandbox fallback')
    try:
        with db.transaction() as tx:
            _identity(tx, identity.turn, identity.agent, identity.lease_owner,
                      identity.lease_epoch, identity.host)
            marker = tx.query("select id from tranche_relay_requests where id = %s"
                              " and turn_id = %s and state = 'open' for update", (request_id, identity.turn))
            if not marker:
                raise relay.TokenError('sandbox request marker unavailable')
            rows = tx.query('select tier,first_byte_at,policy_ref from sandbox_relay_selections'
                            ' where turn_id = %s for update', (identity.turn,))
            if len(rows) != 1 or rows[0]['tier'] != expected_tier:
                raise relay.TokenError('sandbox tier changed')
            if fallback_reason is not None:
                if rows[0]['policy_ref'] != policy_ref:
                    raise relay.TokenError('sandbox selection mismatch')
                if rows[0]['first_byte_at'] is not None:
                    raise relay.TokenError('sandbox response already started')
                tx.execute('update sandbox_relay_selections set tier = %s, account_name = null,'
                           ' fallback_at = clock_timestamp(), fallback_reason = %s,'
                           ' fallback_request = %s where turn_id = %s',
                           ('api_key', fallback_reason, request_id, identity.turn))
            else:
                tx.execute('update sandbox_relay_selections set first_byte_at ='
                           ' coalesce(first_byte_at, clock_timestamp()) where turn_id = %s',
                           (identity.turn,))
    except s1.Refusal:
        raise relay.TokenError('sandbox turn unavailable') from None


def mark_response_started(db, admission, tier, request_id):
    _selection_transition(db, admission, tier, request_id)


def fallback_to_api(db, admission, policy, request_id, reason, *, api_available):
    if (getattr(policy, 'ref', None) != admission.canon_ref
            or not getattr(policy, 'allow_paid_fallback', False)
            or 'plan' not in policy.order or 'api_key' not in policy.order
            or policy.order.index('api_key') <= policy.order.index('plan')):
        raise relay.TokenError('sandbox fallback not authorized')
    if api_available(admission.model) is not True:
        raise relay.TokenError('sandbox API model unavailable')
    _selection_transition(db, admission, 'plan', request_id, fallback_reason=reason,
                          policy_ref=policy.fingerprint())


class RelayTokens:
    """Preserve legacy relay use, fencing the lease bearer of a sandbox agent.

    Fencing is per (agent, owner, lease epoch) and only while the sandbox turn
    is live: a terminal turn no longer accepts its own bearer, so the ordinary
    lease bearer becomes usable again. A lease shared by several agents is
    supported (only the agent holding the live sandbox turn is fenced); two
    concurrent sandbox turns on one agent are not (unique live index,
    #5217/N5)."""

    def __init__(self, db, legacy):
        self.db, self.legacy = db, legacy
        self.sandbox = Tokens(db)

    def verify_token(self, token):
        if isinstance(token, str) and token.startswith(PREFIX):
            return self.sandbox.verify_token(token)
        identity = self.legacy.verify_token(token)
        if self.db.query('select 1 from sandbox_turns where agent = %s'
                         ' and owner = %s and lease_epoch = %s'
                         ' and state not in ' + _TERMINAL_SQL + ' limit 1',
                         (identity.agent, identity.lease_owner, identity.lease_epoch)):
            raise relay.TokenError('sandbox turn token required')
        return identity


def compose(db, legacy):
    """The relay verifier: the configured lease verifier, fenced for sandbox
    agents.

    Both relay entry points (the mediated server's `build_relay` and the
    autonomous `relay serve`) compose here: a sandbox bearer is verified by
    `Tokens`, and a legacy bearer for an agent holding a live sandbox turn is
    refused. Without it the autonomous relay would refuse every `amsb1.`
    bearer (it never reaches the legacy verifier) or accept a lease bearer
    for a sandbox agent (#5217)."""
    return RelayTokens(db, legacy)


def purge(db, *, days, limit: int = 1000) -> int:
    """Delete the token digests of turns closed for longer than `days` (#5217).

    A digest is useless once its turn is closed (`Tokens` re-checks the turn
    and its deadline), so only the digest goes: the turn, its result and its
    recorded costs stay. Bounded batch per pass; `days` is the retention in
    days and must be positive (0 = keep forever is handled by the caller).
    The age is measured on the DATABASE clock."""
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError('retention days must be a positive integer')
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError('purge limit must be a positive integer')
    with db.transaction() as tx:
        rows = tx.query(
            'delete from sandbox_relay_tokens t'
            ' where t.token_sha256 in ('
            '   select t2.token_sha256 from sandbox_relay_tokens t2'
            '   join sandbox_turns s on s.turn_id = t2.turn_id'
            '   where s.state in ' + _TERMINAL_SQL +
            '   and coalesce(s.completed_at, s.deadline_ts)'
            '       < clock_timestamp() - make_interval(days => %s)'
            '   order by t2.token_sha256 limit %s)'
            ' returning t.token_sha256', (int(days), int(limit)))
        return len(rows)

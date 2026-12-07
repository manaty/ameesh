# SPDX-License-Identifier: AGPL-3.0-only
from unittest import TestCase, mock
from types import SimpleNamespace
import threading
from contextlib import contextmanager

from ameesh import mediated_relay_grants as grants, relay
from ameesh.mediated_executor import identity
from ameesh.mediated_executor.interfaces import AuthError
from ameesh.mediated_relay_policy import Policy
from .support import PgTestCase


class RouteTierTest(TestCase):
    def test_unmatched_responsible_never_consults_plan_login(self):
        principal = SimpleNamespace(agent='builder', mesh='contoso', executor_id='exec', epoch=1)
        tx = mock.Mock()
        tx.query.return_value = []
        @contextmanager
        def transaction():
            yield tx
        db = SimpleNamespace(transaction=transaction)
        policy = Policy('server', ('plan',))
        available = mock.Mock(return_value=True)
        with mock.patch.object(grants.identity.DbIdentityProvider, 'verify_kind', return_value=principal), \
             mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            with self.assertRaises(AuthError):
                grants.finalize(db, session_token='session', run_ref='turn',
                    policies={'contoso': policy}, base_urls={'plan': 'https://relay.example/plan/v1'},
                    tier='plan', account_name=None, responsible='human:bob',
                    policy_ref=policy.fingerprint(), has_deepseek_harness=False,
                    plan_selector=available)
        available.assert_not_called()

    def test_finalizer_probes_after_admission_before_transaction(self):
        conn = object()
        @contextmanager
        def connection():
            yield conn
        pool = SimpleNamespace(connection=connection)
        events = []
        probe = lambda holder: events.append(('probe', holder)) or ['seat']
        selector = mock.Mock()
        finalizer = grants.finalizer_for_pool(pool, policies={}, base_urls={},
                                             has_deepseek_harness=False,
                                             plan_selector=selector, plan_probe=probe)
        def finish(db, **kwargs):
            events.append(('finalize', db))
            kwargs['plan_selector']('tx', 'human:alice', 'agent')
            return 'grant'
        with mock.patch.object(grants, 'admit', return_value=SimpleNamespace(responsible='human:alice')), \
             mock.patch.object(grants, 'finalize', side_effect=finish):
            self.assertEqual(finalizer('session', {'tier': 'plan', 'responsible': 'human:alice'}), 'grant')
        self.assertEqual(events, [('probe', 'human:alice'), ('finalize', conn)])
        selector.assert_called_once_with('tx', 'human:alice', 'agent', probed=['seat'])

    def test_scoped_bearer_is_verified_for_the_route_tier(self):
        scoped = SimpleNamespace(headers={'authorization': 'Bearer amrg1.' + 'x' * 43})
        server = SimpleNamespace(db=object(), _db_lock=threading.Lock(), verifier=mock.Mock())
        result = SimpleNamespace(identity=object())
        with mock.patch.object(grants, 'verify', return_value=result) as verify:
            self.assertIs(relay.Relay._authenticate(server, scoped, tier='plan'), result.identity)
            verify.assert_called_once_with(server.db, 'amrg1.' + 'x' * 43, tier='plan')
            with self.assertRaises(relay.Refused):
                relay.Relay._authenticate(server, scoped)
        server.verifier.verify_token.assert_not_called()


class GrantsTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE executors CASCADE")
        self.db.execute("INSERT INTO executors (id,mesh,host,public_key,thumbprint,enrolled_by) "
                        "VALUES ('0123456789abcdef','contoso','host','{}','thumb','human:test')")
        self.db.execute("INSERT INTO agent_registry (name,host,status,lease_owner,lease_epoch,lease_expires_at) "
                        "VALUES ('builder','host','running','exec:0123456789abcdef:host:1',7, "
                        "clock_timestamp() + interval '10 minutes')")
        self.session = identity.new_token('ams1.')
        self.db.execute("INSERT INTO executor_tokens (token_sha256,kind,executor_id,agent,epoch,expires_at) "
                        "VALUES (%s,'session','0123456789abcdef','builder',7, "
                        "clock_timestamp() + interval '5 minutes')", (identity.sha256_hex(self.session),))

    def grant(self, **kw):
        args = dict(session_token=self.session, role='builder', run_ref='run-1',
                    policies={'contoso': Policy('sha256:example', ('plan', 'deepseek', 'api_key'), True)},
                    base_urls={'api_key': 'https://relay.example'},
                    has_deepseek_harness=False, available=lambda tier: True)
        args.update(kw)
        return grants.issue(self.db, **args)

    def test_admission_returns_registry_responsible_and_server_policy(self):
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan', 'deepseek'))
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            admission = grants.admit(self.db, session_token=self.session, policies={'contoso': policy})
            self.assertEqual(admission.responsible, 'human:alice')
            self.assertEqual(admission.policy, policy)
            self.db.execute("UPDATE agent_registry SET responsible = NULL WHERE name = 'builder'")
            with self.assertRaises(AuthError):
                grants.admit(self.db, session_token=self.session, policies={'contoso': policy})
            self.db.execute("UPDATE agent_registry SET responsible = 'human:alice', lease_epoch = 8 WHERE name = 'builder'")
            with self.assertRaises(AuthError):
                grants.admit(self.db, session_token=self.session, policies={'contoso': policy})

    def test_finalize_records_plan_and_rechecks_responsible_and_policy(self):
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan', 'deepseek'))
        args = dict(session_token=self.session, run_ref='turn', policies={'contoso': policy},
                    base_urls={'plan': 'https://relay.example/codex/v1'}, tier='plan', account_name=None,
                    responsible='human:alice', policy_ref=policy.fingerprint(),
                    has_deepseek_harness=False,
                    plan_selector=lambda db, holder, agent: 'alice-codex' if holder == 'human:alice' else None)
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, plan_selector=None))
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, plan_selector=lambda db, holder, agent: None))
            grant = grants.finalize(self.db, **args)
            row = self.db.query('SELECT tier, responsible, account_name FROM mediated_relay_grants')[0]
            self.assertEqual((row['tier'], row['responsible'], row['account_name']),
                             ('plan', 'human:alice', 'alice-codex'))
            self.assertEqual(grant.base_url, 'https://relay.example/codex/v1')
            verified = grants.verify(self.db, grant.turn_token, tier='plan')
            self.assertEqual((verified.responsible, verified.account_name),
                             ('human:alice', 'alice-codex'))
            self.db.execute("UPDATE agent_registry SET responsible = 'human:bob' WHERE name = 'builder'")
            with self.assertRaises(relay.TokenError):
                grants.verify(self.db, grant.turn_token, tier='plan')
            self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
            availability = mock.Mock(return_value=True)
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, responsible='human:bob', plan_selector=availability))
            availability.assert_not_called()
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, policy_ref='sha256:stale'))
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, tier='api_key', account_name=None))

    def test_live_grant_occupies_plan_seat(self):
        from ameesh import mediated_plan_auth
        from ameesh.accounts import Profile
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan',))
        profile = Profile('codex', 'seat', holder='human:alice', max_concurrent=1)
        cfg = SimpleNamespace(host='host', state_dir='unused')
        def select(tx, holder, agent):
            return mediated_plan_auth.select_account(tx, cfg, holder, agent, probed=[profile])
        args = dict(session_token=self.session, run_ref='turn', policies={'contoso': policy},
                    base_urls={'plan': 'https://relay.example/v1'}, tier='plan', account_name=None,
                    responsible='human:alice', policy_ref=policy.fingerprint(),
                    has_deepseek_harness=False, plan_selector=select)
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}), \
             mock.patch('ameesh.cost.CostBook'), \
             mock.patch('ameesh.accounts.choose', return_value=SimpleNamespace(profile=profile, auth_blocked=False)):
            grants.finalize(self.db, **args)
            with self.assertRaises(AuthError):
                grants.finalize(self.db, **dict(args, run_ref='other'))
            self.assertEqual(len(self.db.query('select * from mediated_relay_grants')), 1)

    def test_scoped_bearer_and_immediate_lease_and_executor_revocation(self):
        # Scope has its own integration tests; keep the real L110 token and SQL here.
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            grant = self.grant()
        self.assertNotIn(grant.turn_token, repr(grant))
        self.assertEqual(grants.verify(self.db, grant.turn_token, tier='api_key').identity.turn, 'run-1')
        with self.assertRaises(relay.TokenError):
            grants.verify(self.db, grant.turn_token, tier='deepseek')
        stored = self.db.query('SELECT token_sha256 FROM mediated_relay_grants')[0]['token_sha256']
        self.assertEqual(stored, identity.sha256_hex(grant.turn_token))
        self.db.execute("UPDATE agent_registry SET lease_epoch = 8 WHERE name = 'builder'")
        with self.assertRaises(relay.TokenError):
            grants.verify(self.db, grant.turn_token, tier='api_key')
        self.db.execute("UPDATE agent_registry SET lease_epoch = 7 WHERE name = 'builder'")
        self.db.execute("UPDATE executors SET revoked_at = clock_timestamp()")
        with self.assertRaises(relay.TokenError):
            grants.verify(self.db, grant.turn_token, tier='api_key')

    def test_admission_role_and_revocation(self):
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value=set()):
            with self.assertRaises(AuthError):
                self.grant()
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            with self.assertRaises(AuthError):
                self.grant(role='other')
            grant = self.grant()
        grants.revoke(self.db, grant.turn_token)
        with self.assertRaises(relay.TokenError):
            grants.verify(self.db, grant.turn_token, tier='api_key')
        self.assertEqual(self.db.query('SELECT count(*) AS n FROM mediated_relay_grants')[0]['n'], 1)

    def test_plan_is_disabled(self):
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            with self.assertRaises(AuthError):
                self.grant(policies={'contoso': Policy('plan-only', ('plan',))})
            with self.assertRaises(AuthError):
                self.grant(policies={'other': Policy('other')})

    def test_expired_plan_seat_reacquired_and_stale_generation_cannot_renew(self):
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan',))
        args = dict(session_token=self.session, run_ref='turn', policies={'contoso': policy},
                    base_urls={'plan': 'https://relay.example/v1'}, tier='plan', account_name=None,
                    responsible='human:alice', policy_ref=policy.fingerprint(),
                    has_deepseek_harness=False, plan_selector=lambda *args: 'seat')
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            grant = grants.finalize(self.db, **args)
        with mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.select_account', return_value='seat'):
            first, generation, digest = grants.begin_plan_request(self.db, grant.turn_token, cfg=object())
            self.assertTrue(grants.heartbeat_plan_request(self.db, digest, generation))
            self.db.execute("UPDATE mediated_relay_grants SET seat_expires_at = clock_timestamp() - interval '1 second'")
            second, new_generation, _ = grants.begin_plan_request(self.db, grant.turn_token, cfg=object())
            self.assertGreater(new_generation, generation)
            self.assertFalse(grants.heartbeat_plan_request(self.db, digest, generation))
            grants.end_plan_request(self.db, digest, generation)
            row = self.db.query('SELECT seat_inflight FROM mediated_relay_grants')[0]
            self.assertEqual(row['seat_inflight'], 1)
            grants.end_plan_request(self.db, digest, new_generation)
            self.assertEqual(self.db.query('SELECT seat_inflight FROM mediated_relay_grants')[0]['seat_inflight'], 0)

    def test_expired_plan_seat_without_capacity_refuses_without_paid_permission(self):
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan',))
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            grant = grants.finalize(self.db, session_token=self.session, run_ref='turn',
                policies={'contoso': policy}, base_urls={'plan': 'https://relay.example/v1'},
                tier='plan', account_name=None, responsible='human:alice',
                policy_ref=policy.fingerprint(), has_deepseek_harness=False,
                plan_selector=lambda *args: 'seat')
        self.db.execute("UPDATE mediated_relay_grants SET seat_expires_at = clock_timestamp() - interval '1 second'")
        with mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.select_account', return_value=None):
            with self.assertRaises(relay.Refused) as refused:
                grants.begin_plan_request(self.db, grant.turn_token, cfg=object())
            self.assertEqual(refused.exception.status, 503)

    def test_expired_seat_falls_back_only_when_explicitly_authorized(self):
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan', 'api_key'), True)
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            grant = grants.finalize(self.db, session_token=self.session, run_ref='turn',
                policies={'contoso': policy}, base_urls={'plan': 'https://relay.example/v1'},
                tier='plan', account_name=None, responsible='human:alice',
                policy_ref=policy.fingerprint(), has_deepseek_harness=False,
                plan_selector=lambda *args: 'seat')
        self.db.execute("UPDATE mediated_relay_grants SET seat_expires_at = clock_timestamp() - interval '1 second'")
        with mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.select_account', return_value=None):
            _, generation, digest = grants.begin_plan_request(self.db, grant.turn_token, cfg=object())
        self.assertIsNone(generation)
        self.assertIsNone(digest)
        self.assertEqual(self.db.query('SELECT last_served_tier FROM mediated_relay_grants')[0]['last_served_tier'], 'api_key')

    def test_expired_seat_concurrent_reselection_is_serialized(self):
        from concurrent.futures import ThreadPoolExecutor
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        policy = Policy('server', ('plan', 'api_key'), True)
        with mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents', return_value={'builder'}):
            issued = [grants.finalize(self.db, session_token=self.session, run_ref=str(i),
                policies={'contoso': policy}, base_urls={'plan': 'https://relay.example/v1'},
                tier='plan', account_name=None, responsible='human:alice',
                policy_ref=policy.fingerprint(), has_deepseek_harness=False,
                plan_selector=lambda *args: 'seat') for i in range(2)]
        self.db.execute("UPDATE mediated_relay_grants SET seat_expires_at = clock_timestamp() - interval '1 second'")
        connections = [self.connect(), self.connect()]
        barrier = threading.Barrier(2)
        def select(tx, *_args, **_kwargs):
            rows = tx.query("SELECT count(*) AS n FROM mediated_relay_grants WHERE account_name = 'seat' AND seat_expires_at > clock_timestamp()")
            return None if rows[0]['n'] else 'seat'
        def run(i):
            barrier.wait(timeout=10)
            return grants.begin_plan_request(connections[i], issued[i].turn_token, cfg=object())
        try:
            with mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
                 mock.patch('ameesh.mediated_plan_auth.select_account', side_effect=select), \
                 ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, range(2)))
            self.assertEqual(sum(digest is not None for _, _, digest in results), 1)
        finally:
            for connection in connections:
                connection.close()

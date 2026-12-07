# SPDX-License-Identifier: AGPL-3.0-only
"""#9674: an authenticated end-of-run signal releases the plan seat at once."""
from types import SimpleNamespace
import io
import json
import threading
from unittest import TestCase, mock

from ameesh import db as db_mod
from ameesh import mediated_relay_grants as grants, relay
from ameesh.accounts import Profile
from ameesh.mediated_executor import identity
from ameesh.mediated_relay_grants import Grant
from ameesh.mediated_relay_policy import Policy
from ameesh.mediated_relay_turn import PreparedTurn, end
from ameesh.storage.remote.http import HttpTransport, StaticTokenSource
from .support import PgTestCase


TURN = 'amrg1.' + 'A' * 43
OTHER = 'amrg1.' + 'B' * 43


def handler(*, token=None, path=None, body=None, headers=None, method='POST'):
    value = mock.Mock()
    value.command = method
    value.path = path or relay.END_PATH
    value.headers = dict(headers or {})
    if token is not None:
        value.headers['authorization'] = 'Bearer ' + token
    if body is not None:
        value.headers['content-length'] = str(len(body))
    value.wfile = io.BytesIO()
    return value


def server(db=None):
    value = relay.Relay.__new__(relay.Relay)
    value.db = object() if db is None else db
    value._db_lock = threading.Lock()
    return value


class RelayEndRouteTest(TestCase):
    def test_known_turn_bearer_revokes_once_and_returns_204(self):
        instance = server()
        request = handler(token=TURN, body=b'')
        row = {'agent': 'builder', 'tier': 'plan', 'revoked_at': 123}
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch.object(grants, 'revoke', return_value=row) as revoke:
            instance.handle(request)
        revoke.assert_called_once_with(instance.db, TURN)
        request.send_response.assert_called_once_with(204)

    def test_replay_is_idempotent_but_does_not_run_twice_in_the_registry(self):
        instance = server()
        first, second = handler(token=TURN, body=b''), handler(token=TURN, body=b'')
        row = {'agent': 'builder', 'tier': 'plan', 'revoked_at': 123}
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch.object(grants, 'revoke', return_value=row) as revoke:
            instance.handle(first)
            instance.handle(second)
        self.assertEqual(revoke.call_count, 2)
        first.send_response.assert_called_once_with(204)
        second.send_response.assert_called_once_with(204)

    def test_missing_or_non_turn_bearer_frees_nothing(self):
        instance = server()
        cases = (
            {},
            {'authorization': 'Bearer ams1.' + 'x' * 43},
            {'authorization': 'Bearer amrg1.short'},
            {'x-api-key': TURN},
        )
        for headers in cases:
            with self.subTest(headers=headers):
                request = handler(headers=headers, body=b'')
                with mock.patch.object(grants, 'revoke') as revoke:
                    instance.handle(request)
                revoke.assert_not_called()
                request.send_response.assert_called_once_with(401)

    def test_unknown_mediated_token_is_not_a_release(self):
        instance = server()
        request = handler(token=TURN, body=b'')
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch.object(grants, 'revoke', return_value=None):
            instance.handle(request)
        request.send_response.assert_called_once_with(401)

    def test_run_ref_body_is_refused_without_revoking(self):
        instance = server()
        request = handler(token=TURN, body=json.dumps({'run_ref': 'run-1'}).encode())
        with mock.patch.object(grants, 'revoke') as revoke:
            instance.handle(request)
        revoke.assert_not_called()
        request.send_response.assert_called_once_with(400)

    def test_writer_compatibility_refusal_is_503(self):
        instance = server()
        request = handler(token=TURN, body=b'')
        with mock.patch('ameesh.migrations.require_compatible_writer',
                        side_effect=db_mod.DbError('schema')), \
             mock.patch.object(grants, 'revoke') as revoke:
            instance.handle(request)
        revoke.assert_not_called()
        request.send_response.assert_called_once_with(503)

    def test_route_is_not_served_with_another_method_or_path(self):
        instance = server()
        request = handler(token=TURN, body=None, method='GET')
        request.rfile = io.BytesIO()
        with mock.patch.object(grants, 'revoke') as revoke:
            instance.handle(request)
        revoke.assert_not_called()
        request.send_response.assert_called_once_with(404)


class RelayEndClientTest(TestCase):
    def test_client_uses_only_the_turn_bearer_and_an_empty_body(self):
        transport = HttpTransport('https://relay.example',
                                  session_tokens=StaticTokenSource('session'))
        grant = Grant('plan', 'https://relay.example/plan/v1', TURN,
                      123.0, 'sha256:' + 'a' * 64)
        with mock.patch.object(transport, 'request',
                               return_value=mock.Mock(status=204, body=None)) as request:
            transport.relay_end(grant)
        self.assertEqual(request.call_args.args,
                         ('POST', '/api/exec/v1/llm/turn/end', None))
        source = request.call_args.kwargs['source']
        self.assertIsInstance(source, StaticTokenSource)
        self.assertEqual(source.access_token(), TURN)
        self.assertIsNot(source, transport.session_tokens)

    def test_client_refuses_non_turn_bearers(self):
        transport = HttpTransport('https://relay.example')
        for token in (None, '', 'amsb1.' + 'x' * 43, 'amrg1.short'):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    transport.relay_end(SimpleNamespace(turn_token=token))

    def test_prepared_turn_end_calls_the_client(self):
        grant = Grant('plan', 'https://relay.example/plan/v1', TURN,
                      123.0, 'sha256:' + 'a' * 64)
        transport = mock.Mock()
        end(transport, PreparedTurn('plan', None, grant))
        transport.relay_end.assert_called_once_with(grant)
        with self.assertRaises(ValueError):
            end(transport, object())


class RelayEndRegistryTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute('TRUNCATE executors CASCADE')
        self.db.execute(
            "INSERT INTO executors (id,mesh,host,public_key,thumbprint,enrolled_by) "
            "VALUES ('0123456789abcdef','contoso','host','{}','thumb','human:test')")
        self.db.execute(
            "INSERT INTO agent_registry (name,host,status,lease_owner,lease_epoch,lease_expires_at) "
            "VALUES ('builder','host','running','exec:0123456789abcdef:host:1',7, "
            "clock_timestamp() + interval '10 minutes')")
        self.session = identity.new_token('ams1.')
        self.db.execute(
            "INSERT INTO executor_tokens (token_sha256,kind,executor_id,agent,epoch,expires_at) "
            "VALUES (%s,'session','0123456789abcdef','builder',7, "
            "clock_timestamp() + interval '5 minutes')",
            (identity.sha256_hex(self.session),))
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'builder'")
        self.policy = Policy('server', ('plan', 'api_key'), True)
        self.base_urls = {'plan': 'https://relay.example/plan/v1',
                          'api_key': 'https://relay.example/api/v1'}
        patcher = mock.patch.object(grants.scope.HostScopeRules, 'admitted_agents',
                                    return_value={'builder'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan_grant(self, run_ref='run-1'):
        return grants.finalize(
            self.db, session_token=self.session, run_ref=run_ref,
            policies={'contoso': self.policy}, base_urls=self.base_urls, tier='plan',
            account_name=None, responsible='human:alice',
            policy_ref=self.policy.fingerprint(), has_deepseek_harness=False,
            plan_selector=lambda db, holder, agent: 'alice-codex')

    def api_grant(self, run_ref='api-run'):
        return grants.issue(
            self.db, session_token=self.session, role='builder', run_ref=run_ref,
            policies={'contoso': self.policy}, base_urls=self.base_urls,
            has_deepseek_harness=False, available=lambda tier: True)

    def revoked_at(self, token):
        return self.db.query(
            'select revoked_at from mediated_relay_grants where token_sha256 = %s',
            (identity.sha256_hex(token),))[0]['revoked_at']

    def seat(self):
        from ameesh import mediated_plan_auth
        profile = Profile('codex', 'alice-codex', holder='human:alice', max_concurrent=1)
        cfg = SimpleNamespace(host='host', state_dir='unused')
        choice = SimpleNamespace(profile=profile, auth_blocked=False)
        with mock.patch('ameesh.cost.CostBook'), \
             mock.patch('ameesh.accounts.choose', return_value=choice):
            return mediated_plan_auth.select_account(self.db, cfg, 'human:alice',
                                                      'builder', probed=[profile])

    def test_end_endpoint_revokes_and_frees_the_plan_seat_without_ttl(self):
        grant = self.plan_grant()
        self.assertEqual(self.seat(), None)          # the live grant holds the seat
        request = handler(token=grant.turn_token, body=b'')
        server(self.db).handle(request)
        request.send_response.assert_called_once_with(204)
        self.assertIsNotNone(self.revoked_at(grant.turn_token))
        # No deadline was moved: revoke alone made the seat available again.
        self.assertEqual(self.seat(), 'alice-codex')
        with self.assertRaises(relay.TokenError):
            grants.verify(self.db, grant.turn_token, tier='plan')
        with self.assertRaises(relay.Refused) as refused:
            server(self.db)._plan_grant(handler(token=grant.turn_token, body=None))
        self.assertEqual(refused.exception.status, 401)

    def test_replay_keeps_the_first_proof_and_never_releases_another_token(self):
        first = self.plan_grant('run-1')
        proof = grants.revoke(self.db, first.turn_token)
        self.assertIsNotNone(proof['revoked_at'])
        second = self.plan_grant('run-1')            # same run_ref, a new bearer
        self.assertIsNone(self.revoked_at(second.turn_token))
        replay = grants.revoke(self.db, first.turn_token)
        self.assertEqual(replay['revoked_at'], proof['revoked_at'])
        self.assertIsNone(self.revoked_at(second.turn_token))
        self.assertEqual(grants.verify(self.db, second.turn_token, tier='plan').identity.turn,
                         'run-1')

    def test_ending_another_turn_does_not_revoke_this_grant(self):
        plan = self.plan_grant()
        other = self.api_grant()
        grants.revoke(self.db, plan.turn_token)
        self.assertIsNone(self.revoked_at(other.turn_token))
        self.assertEqual(grants.verify(self.db, other.turn_token, tier='api_key').identity.turn,
                         'api-run')

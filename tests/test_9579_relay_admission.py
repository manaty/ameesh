import json
import unittest
from unittest import mock

from ameesh.mediated_executor.interfaces import Principal
from ameesh.mediated_executor.server import ExecApp
from ameesh.mediated_relay_grants import Grant


class RelayAdmissionTest(unittest.TestCase):
    def setUp(self):
        dispatcher = mock.Mock()
        auth = mock.Mock()
        auth.verify.return_value = Principal('session', 'exec1', 'mesh', 'host', agent='agent', epoch=1)
        self.issuer = mock.Mock(return_value=Grant('deepseek', 'https://relay.example', 'secret', 123, 'hash'))
        self.app = ExecApp(dispatcher, auth, mock.Mock(), mesh='mesh', relay_grant_issuer=self.issuer)
        self.app._audit = mock.Mock()
        self.headers = {'Authorization': 'Bearer session-token'}

    def request(self, data):
        return self.app.handle('POST', '/api/exec/v1/relay-grant', self.headers,
                               json.dumps(data).encode())

    def test_role_comes_from_session_and_response_is_not_cached(self):
        result = self.request({'run_ref': 'turn'})
        self.assertEqual(result.status, 201)
        self.issuer.assert_called_once_with('session-token', 'agent', 'turn')
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        self.assertEqual(result.body['turn_token'], 'secret')
        self.app._audit.assert_called_once_with(self.app.auth.verify.return_value, '/relay-grant', 201, None)

    def test_role_and_policy_cannot_be_submitted(self):
        self.assertEqual(self.request({'run_ref': 'turn', 'role': 'other'}).status, 400)
        self.assertEqual(self.request({'run_ref': 'turn', 'tier': 'plan'}).status, 400)
        self.issuer.assert_not_called()

    def test_access_token_and_disabled_route_rejected(self):
        self.app.auth.verify.return_value = Principal('executor', 'exec1', 'mesh', 'host')
        self.assertEqual(self.request({'run_ref': 'turn'}).status, 401)
        self.app.relay_grant_issuer = None
        self.assertEqual(self.request({'run_ref': 'turn'}).status, 404)
        self.issuer.assert_not_called()

class RelayAdmissionClientTest(unittest.TestCase):
    def test_request_uses_session_and_rejects_bad_response(self):
        from ameesh import db
        from ameesh.storage.remote.http import HttpTransport, StaticTokenSource
        session = StaticTokenSource('session')
        client = HttpTransport('https://relay.example', session_tokens=session)
        response = mock.Mock()
        response.body = {'schema': 'ameesh-relay-grant/1', 'tier': 'deepseek',
                         'base_url': 'https://relay.example', 'turn_token': 'amrg1.' + 'A' * 43,
                         'expires_at': 123, 'policy_ref': 'sha256:' + 'a' * 64}
        with mock.patch.object(client, 'request', return_value=response) as request:
            self.assertEqual(client.relay_grant('turn').tier, 'deepseek')
            self.assertIs(request.call_args.kwargs['source'], session)
            response.body['tier'] = 'plan'
            with self.assertRaises(db.DbError):
                client.relay_grant('turn')
            response.body['tier'] = 'deepseek'
            response.body['base_url'] = 'https://user:secret@relay.example'
            with self.assertRaises(db.DbError):
                client.relay_grant('turn')

class RegistryAdmissionTest(unittest.TestCase):
    def test_server_returns_registry_and_policy_only_to_session(self):
        from ameesh.mediated_relay_grants import Admission
        from ameesh.mediated_relay_policy import Policy
        auth, dispatcher = mock.Mock(), mock.Mock()
        auth.verify.return_value = Principal('session', 'exec1', 'mesh', 'host', agent='agent', epoch=1)
        callback = mock.Mock(return_value=Admission('human:alice', Policy('p', ('plan', 'deepseek')), 123))
        app = ExecApp(dispatcher, auth, mock.Mock(), mesh='mesh', relay_admission=callback)
        app._audit = mock.Mock()
        headers = {'Authorization': 'Bearer session-token'}
        result = app.handle('POST', '/api/exec/v1/relay-admission', headers, b'{}')
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body['responsible'], 'human:alice')
        self.assertEqual(result.body['order'], ['plan', 'deepseek'])
        callback.assert_called_once_with('session-token')
        self.assertEqual(app.handle('POST', '/api/exec/v1/relay-admission', headers,
                                    b'{"responsible":"human:bob"}').status, 400)
        auth.verify.return_value = Principal('executor', 'exec1', 'mesh', 'host')
        self.assertEqual(app.handle('POST', '/api/exec/v1/relay-admission', headers, b'{}').status, 401)

    def test_client_rejects_unapproved_paid_fallback(self):
        from ameesh import db
        from ameesh.storage.remote.http import HttpTransport, StaticTokenSource
        from ameesh.mediated_relay_policy import Policy
        client = HttpTransport('https://relay.example', session_tokens=StaticTokenSource('session'))
        response = mock.Mock()
        response.body = {'schema': 'ameesh-relay-admission/1', 'responsible': 'human:alice',
                         'order': ['plan', 'api_key'], 'allow_paid_fallback': False,
                         'policy_label': 'p', 'policy_ref': Policy('p', ('plan', 'api_key'), True).fingerprint(),
                         'expires_at': 123}
        with mock.patch.object(client, 'request', return_value=response):
            with self.assertRaises(db.DbError):
                client.relay_admission()
            response.body['allow_paid_fallback'] = True
            self.assertEqual(client.relay_admission()['responsible'], 'human:alice')

class SelectionAdmissionTest(unittest.TestCase):
    def test_plan_selection_requires_a_safe_relay_url(self):
        from ameesh import db
        from ameesh.storage.remote.http import HttpTransport, StaticTokenSource
        client = HttpTransport('https://relay.example', session_tokens=StaticTokenSource('session'))
        response = mock.Mock()
        response.body = {'schema': 'ameesh-relay-grant/1', 'tier': 'plan',
                         'base_url': 'https://relay.example/codex/v1',
                         'turn_token': 'amrg1.' + 'A' * 43,
                         'expires_at': 123, 'policy_ref': 'hash'}
        args = dict(run_ref='turn', tier='plan', account_name='alice',
                    responsible='human:alice', policy_ref='hash')
        with mock.patch.object(client, 'request', return_value=response):
            self.assertEqual(client.relay_selection(**args).base_url, response.body['base_url'])
            for url in ('', 'https://user:secret@relay.example'):
                response.body['base_url'] = url
                with self.assertRaises(db.DbError):
                    client.relay_selection(**args)

    def test_selection_is_scoped_to_session_and_contains_no_credentials(self):
        auth, dispatcher = mock.Mock(), mock.Mock()
        auth.verify.return_value = Principal('session', 'exec1', 'mesh', 'host', agent='agent', epoch=1)
        finalize = mock.Mock(return_value=Grant('plan', '', 'token', 123, 'hash'))
        app = ExecApp(dispatcher, auth, mock.Mock(), mesh='mesh', relay_finalize=finalize)
        app._audit = mock.Mock()
        headers = {'Authorization': 'Bearer session-token'}
        data = dict(run_ref='turn', tier='plan', account_name='alice',
                    responsible='human:alice', policy_ref='hash')
        result = app.handle('POST', '/api/exec/v1/relay-selection', headers, json.dumps(data).encode())
        self.assertEqual(result.status, 201)
        finalize.assert_called_once_with('session-token', data)
        data['auth_json'] = 'secret'
        self.assertEqual(app.handle('POST', '/api/exec/v1/relay-selection', headers,
                                    json.dumps(data).encode()).status, 400)

class SelectionConfigurationTest(unittest.TestCase):
    def test_plan_selector_uses_relay_profiles_and_account_limits(self):
        from ameesh.mediated_executor.server import configure_relay_selection
        from ameesh.accounts import Profile
        app, cfg = mock.Mock(), mock.Mock()
        config = {'policies': {'mesh': {'ref': 'p', 'order': ['plan'],
                                        'allow_paid_fallback': False}},
                  'base_urls': {'plan': 'https://relay.example/plan/v1'},
                  'has_deepseek_harness': False}
        with mock.patch('builtins.open', mock.mock_open(read_data=json.dumps(config))), \
             mock.patch('ameesh.mediated_relay_grants.finalizer_for_pool') as finalizer:
            configure_relay_selection(app, 'config', cfg=cfg)
        select = finalizer.call_args.kwargs['plan_selector']
        alice = Profile('codex', 'alice', holder='human:alice')
        bob = Profile('codex', 'bob', holder='human:bob')
        choice = mock.Mock(profile=alice, auth_blocked=False)
        with mock.patch('ameesh.accounts.profiles', return_value=[alice, bob]), \
             mock.patch('ameesh.mediated_plan_auth.credentials') as credentials, \
             mock.patch('ameesh.cost.CostBook'), \
             mock.patch('ameesh.accounts.choose', return_value=choice) as choose:
            db = mock.Mock()
            db.query.return_value = []
            self.assertEqual(select(db, 'human:alice', 'agent'), 'alice')
            credentials.assert_called_once_with([alice], 'human:alice', 'alice')
            self.assertEqual(choose.call_args.args[3], [alice])
            choice.profile = None
            self.assertIsNone(select(db, 'human:alice', 'agent'))

    def test_explicit_config_installs_callbacks_and_rejects_unsafe_urls(self):
        from ameesh.mediated_executor.server import configure_relay_selection
        app = mock.Mock()
        config = {'policies': {'mesh': {'ref': 'p', 'order': ['plan', 'deepseek'],
                                        'allow_paid_fallback': False}},
                  'base_urls': {'plan': 'https://relay.example/codex/v1',
                                'deepseek': 'https://relay.example'},
                  'has_deepseek_harness': True}
        with mock.patch('builtins.open', mock.mock_open(read_data=json.dumps(config))):
            configure_relay_selection(app, 'config')
        self.assertTrue(callable(app.relay_admission))
        self.assertTrue(callable(app.relay_finalize))
        config['base_urls']['deepseek'] = 'https://user:secret@relay.example'
        with mock.patch('builtins.open', mock.mock_open(read_data=json.dumps(config))):
            with self.assertRaises(ValueError):
                configure_relay_selection(app, 'config')

class PlanFallbackErrorTest(unittest.TestCase):
    def test_only_plan_unavailable_is_a_fallback_signal(self):
        from ameesh import db
        from ameesh.mediated_executor import contract
        for code, status, expected in (
            ('plan_unavailable', 503, contract.PlanUnavailable),
            ('token_invalid', 401, db.DbError),
            ('forbidden_scope', 403, contract.Forbidden),
        ):
            with self.subTest(code=code):
                exc = contract.client_exception(status, contract.error_body(code, ''))
                self.assertIsInstance(exc, expected)
                self.assertEqual(isinstance(exc, contract.PlanUnavailable), code == 'plan_unavailable')

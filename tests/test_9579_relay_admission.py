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

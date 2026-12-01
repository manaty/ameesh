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

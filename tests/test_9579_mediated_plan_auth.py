import base64
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ameesh.accounts import Profile
from ameesh import mediated_plan_auth as auth


def access(exp):
    payload = base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode()).decode().rstrip('=')
    return 'header.' + payload + '.signature'


class PlanAuthTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.profile = Profile('codex', 'seat', path=self.directory.name, holder='human:alice')
        self.path = os.path.join(self.directory.name, 'auth.json')
        self.write(access(1100))

    def write(self, token):
        with open(self.path, 'w', encoding='utf-8') as stream:
            json.dump({'tokens': {'access_token': token, 'refresh_token': 'refresh-secret',
                                  'account_id': 'account-id'}}, stream)

    def test_owner_and_login_are_required(self):
        self.assertEqual(auth.credentials([self.profile], 'human:alice', 'seat', now=1000),
                         (access(1100), 'account-id'))
        with self.assertRaises(auth.PlanAuthError):
            auth.credentials([self.profile], 'human:bob', 'seat', now=1000)
        self.write('invalid')
        with self.assertRaises(auth.PlanAuthError):
            auth.credentials([self.profile], 'human:alice', 'seat', now=1000)

    def test_refresh_rotates_login_without_exposing_secrets(self):
        self.write(access(900))
        with mock.patch.object(auth, '_refresh', return_value={
                'access_token': access(2000), 'refresh_token': 'new-secret'}) as refresh:
            self.assertEqual(auth.credentials([self.profile], 'human:alice', 'seat', now=1000),
                             (access(2000), 'account-id'))
        refresh.assert_called_once_with('refresh-secret', auth.TOKEN_URL)
        with open(self.path, encoding='utf-8') as stream:
            saved = json.load(stream)
        self.assertEqual(saved['tokens']['refresh_token'], 'new-secret')
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_concurrent_login_change_is_not_overwritten(self):
        self.write(access(900))
        def refresh(*args):
            self.write(access(3000))
            return {'access_token': access(2000)}
        with mock.patch.object(auth, '_refresh', side_effect=refresh):
            with self.assertRaises(auth.PlanAuthError):
                auth.credentials([self.profile], 'human:alice', 'seat', now=1000)
        with open(self.path, encoding='utf-8') as stream:
            self.assertEqual(json.load(stream)['tokens']['access_token'], access(3000))

    def test_refresh_exchange_uses_native_json_protocol(self):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                body = json.dumps({'access_token': access(2000), 'refresh_token': 'rotated'}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.write(access(900))
            url = 'http://127.0.0.1:%s/oauth/token' % server.server_port
            auth.credentials([self.profile], 'human:alice', 'seat', now=1000, endpoint=url)
            self.assertEqual(received, [{'client_id': auth.CLIENT_ID, 'grant_type': 'refresh_token',
                                         'refresh_token': 'refresh-secret'}])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

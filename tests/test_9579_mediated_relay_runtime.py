# SPDX-License-Identifier: AGPL-3.0-only
import io
import json
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import relay


class MediatedRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.app = relay.Relay.__new__(relay.Relay)
        self.app.config = relay.RelayConfig()
        self.app.db, self.app.cfg = mock.Mock(), mock.Mock()
        self.app._db_lock = threading.Lock()
        self.app.limiter = mock.Mock()
        self.app.limiter.take.return_value = 0
        self.app.limiter.enter.return_value = True
        self.app.plan_policy = mock.Mock()
        self.app.plan_policy.refusal.return_value = None
        self.app._check_budget = mock.Mock()
        self.app._check_credentials = mock.Mock()
        self.app.secrets = mock.Mock()
        self.app.secrets.key.return_value = 'api-key'
        self.app._forward = mock.Mock()
        self.app._plan_grant = mock.Mock(return_value=SimpleNamespace(
            identity=relay.Identity('exec', 'host', 'agent', 'owner', 1),
            responsible='human:alice', account_name='seat'))
        self.handler = mock.Mock()
        self.handler.command = 'POST'
        self.handler.path = relay.PREFIX + 'plan/v1/responses'
        body = b'{"model":"model"}'
        self.handler.headers = {'authorization': 'Bearer amrg1.' + 'x'*43,
                                'content-length': str(len(body))}
        self.handler.rfile, self.handler.wfile = io.BytesIO(body), io.BytesIO()

    def test_allowed_fallback_uses_api_responses_and_checks_budget(self):
        grant = self.app._plan_grant.return_value
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_relay_grants.begin_plan_request', return_value=(grant, None, None)):
            self.app.handle(self.handler)
        args = self.app._forward.call_args.args
        self.assertEqual(args[2], 'api_key')
        self.assertEqual(args[3], 'v1/responses')
        self.assertEqual(args[5], 'api-key')
        self.app._check_budget.assert_any_call(grant.identity, 'api_key')

    def test_no_seat_gives_retryable_error(self):
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_relay_grants.begin_plan_request',
                        side_effect=relay.Refused(503, 'seat_unavailable', 'seat unavailable', 1)):
            self.app.handle(self.handler)
        self.handler.send_response.assert_called_once_with(503)
        self.handler.send_header.assert_any_call('Retry-After', '1')
        self.assertEqual(json.loads(self.handler.wfile.getvalue())['error']['code'], 'seat_unavailable')
        self.app._forward.assert_not_called()

    def test_loss_of_heartbeat_interrupts_a_live_upstream_stream(self):
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from ameesh.mediated_relay_heartbeat import SeatHeartbeat
        began, release = threading.Event(), threading.Event()
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['content-length']))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(b'data: {}\n\n')
                self.wfile.flush()
                began.set()
                release.wait(2)
            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.app.config.upstreams['plan'] = 'http://127.0.0.1:%s/v1' % server.server_port
        self.app._record = mock.Mock()
        self.app._forward = relay.Relay._forward.__get__(self.app)
        ident = relay.Identity('exec', 'host', 'agent', 'owner', 1)
        try:
            with SeatHeartbeat(renew=lambda: False, ttl=0.3) as guard:
                self.app._forward(self.handler, ident, 'plan', 'v1/responses',
                    {'model': 'model', 'stream': True}, 'key', 10,
                    account_id='id', seat_watch=guard)
                self.assertTrue(began.is_set())
                self.assertTrue(guard.lost.is_set())
                self.assertIn(b'stream_interrupted', self.handler.wfile.getvalue())
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_policy_ttl_changes_fingerprint_and_rejects_invalid_values(self):
        from ameesh.mediated_relay_policy import Policy
        default = Policy('mesh', ('plan',))
        short = Policy('mesh', ('plan',), False, 30)
        self.assertNotEqual(default.fingerprint(), short.fingerprint())
        for value in (0, 3601, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Policy('mesh', ('plan',), False, value)

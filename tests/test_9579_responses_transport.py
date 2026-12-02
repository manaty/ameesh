import io
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ameesh import relay, runner_sandbox
from ameesh.storage.postgres import sandbox as sandbox_storage


class ResponsesTransportTest(unittest.TestCase):
    def test_plan_usage_is_attributed_to_seat_without_api_dollars(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance._write = mock.Mock(return_value=True)
        instance._unrecorded = []
        instance.prices = {}
        identity = relay.Identity('exec', 'host', 'agent', 'owner', 1)
        usage = relay.Usage(model='model', input_tokens=8, output_tokens=2)
        instance._record(identity, 'plan', usage, 'turn', None, account_name='seat')
        row = instance._write.call_args.args[0]
        self.assertEqual((row['account'], row['usd'], row['input_tokens'], row['output_tokens']),
                         ('seat', 0.0, 8, 2))

    def test_runner_admission_does_not_follow_redirect_or_accept_foreign_route(self):
        material = runner_sandbox.SandboxCredentials('https://relay.example/api/exec/v1/llm',
                                                    'amsb1.token', mock.Mock())
        connection, response = mock.Mock(), mock.Mock()
        connection.getresponse.return_value = response
        response.status = 200
        response.read.return_value = b'{"route":"sandbox","protocol":"responses"}'
        with mock.patch('http.client.HTTPSConnection', return_value=connection):
            self.assertEqual(runner_sandbox.admit_relay(material),
                             'https://relay.example/api/exec/v1/llm/sandbox')
            self.assertEqual(connection.request.call_args.args[1], '/api/exec/v1/llm/sandbox/admit')
            response.status = 302
            with self.assertRaises(sandbox_storage.Refusal):
                runner_sandbox.admit_relay(material)
            response.status = 200
            response.read.return_value = b'{"route":"https://evil.test","protocol":"responses"}'
            with self.assertRaises(sandbox_storage.Refusal):
                runner_sandbox.admit_relay(material)

    def test_sandbox_admission_discloses_only_route_and_protocol(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = mock.Mock(), mock.Mock()
        instance._db_lock = threading.Lock()
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/admit'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x' * 43,
                           'content-length': '2'}
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
        admission = mock.Mock()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=object()), \
             mock.patch('ameesh.sandbox_relay.select_once', return_value=('plan', 'private-seat')):
            tokens.return_value.verify_plan_admission.return_value = admission
            instance.handle(handler)
        self.assertEqual(json.loads(handler.wfile.getvalue()),
                         {'route': 'sandbox', 'protocol': 'responses'})
        handler.send_response.assert_called_once_with(200)
        tokens.return_value.verify_plan_admission.assert_called_once_with('amsb1.' + 'x' * 43)

    def test_sandbox_admission_refuses_non_sandbox_bearer(self):
        instance = relay.Relay.__new__(relay.Relay)
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/admit'
        handler.headers = {'authorization': 'Bearer ordinary-session'}
        handler.wfile = io.BytesIO()
        instance.handle(handler)
        handler.send_response.assert_called_once_with(401)

    def test_interrupted_responses_stream_reports_error_without_replay(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        handler = mock.Mock(wfile=io.BytesIO())
        upstream = io.BytesIO(b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n')
        instance._pipe_stream(handler, upstream, relay.ResponsesUsageMeter('model'))
        result = handler.wfile.getvalue()
        self.assertIn(b'hello', result)
        self.assertIn(b'"code":"stream_interrupted"', result)

        handler.wfile = io.BytesIO()
        upstream = io.BytesIO(b'data: {"type":"response.completed","response":{}}\n\n')
        instance._pipe_stream(handler, upstream, relay.ResponsesUsageMeter('model'))
        self.assertNotIn(b'stream_interrupted', handler.wfile.getvalue())

    def test_api_model_probe_requires_exact_model_and_success(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig(upstreams={'api_key': 'https://api.example/v1'})
        response = mock.Mock(status=200)
        response.read.return_value = b'{"id":"model-a"}'
        connection = mock.Mock()
        connection.getresponse.return_value = response
        instance._connection = mock.Mock(return_value=connection)
        self.assertTrue(instance._openai_model_available('model-a', 'secret'))
        connection.request.assert_called_once_with('GET', '/v1/models/model-a',
                                                   headers={'Authorization': 'Bearer secret',
                                                            'Accept': 'application/json'})
        self.assertFalse(instance._openai_model_available('model-b', 'secret'))
        response.status = 404
        self.assertFalse(instance._openai_model_available('model-a', 'secret'))
        connection.close.assert_called()

    def test_codex_and_deepseek_use_their_own_canon_policy(self):
        cfg = mock.Mock()
        canonical = relay.CanonPolicy(lambda: object())
        instance = relay.Relay(verifier=mock.Mock(), policy=canonical, db=mock.Mock(),
                               cfg=cfg, config=relay.RelayConfig(), prices={})
        self.assertEqual(instance.policy.harness, 'deepseek')
        self.assertEqual(instance.plan_policy.harness, 'codex')

    def test_native_credentials_and_allowlisted_headers_reach_only_upstream(self):
        seen = []
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, dict(self.headers), json.loads(
                    self.rfile.read(int(self.headers['Content-Length'])))))
                data = json.dumps({'model': 'served', 'usage': {'input_tokens': 10,
                    'input_tokens_details': {'cached_tokens': 3}, 'output_tokens': 2}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            instance = relay.Relay.__new__(relay.Relay)
            instance.config = relay.RelayConfig(upstreams={
                'plan': 'http://127.0.0.1:%d/backend-api/codex' % server.server_port})
            instance._record = mock.Mock()
            handler = mock.Mock()
            handler.headers = {'authorization': 'Bearer opaque-turn', 'cookie': 'private',
                               'anthropic-beta': 'unwanted'}
            handler.wfile = io.BytesIO()
            identity = relay.Identity('exec', 'host', 'agent', 'owner', 1)
            instance._forward(handler, identity, 'plan', 'v1/responses',
                              {'model': 'model', 'stream': False}, 'native-secret', 60,
                              account_id='account-id')
            path, headers, body = seen[0]
            self.assertEqual(path, '/backend-api/codex/responses')
            self.assertEqual(headers['Authorization'], 'Bearer native-secret')
            self.assertEqual(headers['ChatGPT-Account-Id'], 'account-id')
            self.assertNotIn('Cookie', headers)
            self.assertNotIn('anthropic-beta', headers)
            self.assertNotIn('max_output_tokens', body)
            self.assertNotIn(b'native-secret', handler.wfile.getvalue())
            usage = instance._record.call_args.args[2]
            self.assertEqual((usage.input_tokens, usage.cache_read_tokens, usage.output_tokens), (7, 3, 2))
            instance.config.upstreams['api_key'] = 'http://127.0.0.1:%d/v1' % server.server_port
            with mock.patch.object(relay, 'settle', wraps=relay.settle) as settle:
                instance._forward(handler, identity, 'api_key', 'v1/responses',
                                  {'model': 'model', 'stream': False, 'max_output_tokens': 123},
                                  'api-secret', 60)
            self.assertEqual(settle.call_args.args[2], 123)
            path, headers, body = seen[1]
            self.assertEqual(path, '/v1/responses')
            self.assertEqual(headers['Authorization'], 'Bearer api-secret')
            self.assertNotIn('ChatGPT-Account-Id', headers)
            self.assertNotIn('x-api-key', headers)
            self.assertNotIn(b'api-secret', handler.wfile.getvalue())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_plan_rejects_regular_session_token(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance._db_lock = threading.Lock()
        instance.db = mock.Mock()
        instance.verifier = mock.Mock()
        handler = mock.Mock(headers={'authorization': 'Bearer session-token'})
        with self.assertRaises(relay.Refused):
            instance._plan_grant(handler)
        instance.verifier.verify_token.assert_not_called()

    def test_api_tier_is_not_a_caller_selected_route(self):
        instance = relay.Relay.__new__(relay.Relay)
        handler = mock.Mock(path=relay.PREFIX + 'api_key/v1/messages', command='POST')
        with self.assertRaises(relay.Refused):
            instance._route(handler)

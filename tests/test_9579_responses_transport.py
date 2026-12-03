import io
import json
import threading
import unittest
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from ameesh import relay, runner_sandbox
from ameesh.storage.postgres import sandbox as sandbox_storage


class ResponsesTransportTest(unittest.TestCase):
    def test_admission_probes_api_only_after_plan_unavailable(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = mock.Mock(), mock.Mock()
        instance._db_lock = threading.Lock()
        instance._openai_model_available = mock.Mock(return_value=True)
        admission = SimpleNamespace(model='model', responsible='human:owner')
        handler = mock.Mock()
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x'*43, 'content-length': '2'}
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
        policy = SimpleNamespace(order=('plan', 'api_key'))
        def selection(_db, _admission, _policy, *, select_plan, api_available,
                      deepseek_available):
            self.assertFalse(instance._db_lock.acquire(blocking=False))
            self.assertFalse(deepseek_available())
            api_available('model')
            return ('api_key', None)
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=policy), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.sandbox_relay.select_once', side_effect=selection) as select, \
             mock.patch('ameesh.sandbox_relay.api_key_for_admission', return_value='key'):
            tokens.return_value.verify_plan_admission.return_value = admission
            instance._sandbox_admit(handler)
            self.assertEqual(select.call_count, 2)
            instance._openai_model_available.assert_called_once_with('model', 'key')
            handler.send_response.assert_called_once_with(200)

    def test_sandbox_responses_falls_back_before_any_response(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = mock.Mock(), mock.Mock()
        instance._db_lock = threading.Lock()
        instance.limiter = mock.Mock()
        instance.limiter.take.return_value = 0
        instance.limiter.enter.return_value = True
        instance._check_budget = mock.Mock()
        instance._openai_model_available = mock.Mock(return_value=True)
        identity = relay.Identity('sandbox:t', 'host', 'agent', 'owner', 1, turn='t')
        admission = SimpleNamespace(identity=identity, model='model', responsible='human:owner')
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/v1/responses'
        body = b'{"model":"model","stream":true}'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x'*43, 'content-length': str(len(body))}
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        tiers = []
        def forward(_handler, _identity, tier, _rest, _body, _key, _length, **options):
            tiers.append(tier)
            options['before_response']('request-id', 429 if tier == 'plan' else 200, b'{}')
        instance._forward = mock.Mock(side_effect=forward)
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=SimpleNamespace(order=('plan', 'api_key'), allow_paid_fallback=True)) as policy, \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('plan', 'seat')), \
             mock.patch('ameesh.accounts.profiles', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.credentials', return_value=('plan-secret', 'id')), \
             mock.patch('ameesh.sandbox_relay.api_key_for_admission', return_value='api-secret') as api_key, \
             mock.patch('ameesh.storage.postgres.turn_admission.relay_begin', return_value='request-id'), \
             mock.patch('ameesh.sandbox_relay.fallback_to_api') as fallback, \
             mock.patch('ameesh.sandbox_relay.mark_response_started') as mark:
            tokens.return_value.verify_plan_admission.return_value = admission
            instance.handle(handler)
            self.assertEqual(tiers, ['plan', 'api_key'])
            self.assertEqual(fallback.call_args.args[-1], 'rate_limit')
            self.assertEqual(mark.call_args.args[2:], ('api_key', 'request-id'))
            instance.limiter.leave.assert_called_once_with('agent')
            policy.return_value = SimpleNamespace(order=('plan',), allow_paid_fallback=False)
            handler.rfile = io.BytesIO(body)
            api_key.reset_mock()
            instance.handle(handler)
            api_key.assert_not_called()
            handler.send_response.assert_called_once_with(503)

    def test_sandbox_does_not_fall_back_after_response_started(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg, instance._db_lock = mock.Mock(), mock.Mock(), threading.Lock()
        instance.limiter = mock.Mock()
        instance.limiter.take.return_value = 0
        instance.limiter.enter.return_value = True
        instance._openai_model_available = mock.Mock(return_value=True)
        identity = relay.Identity('sandbox:t', 'host', 'agent', 'owner', 1, turn='t')
        admission = SimpleNamespace(identity=identity, model='model', responsible='human:owner')
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/v1/responses'
        body = b'{"model":"model"}'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x'*43, 'content-length': str(len(body))}
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        def forward(_handler, _identity, tier, _rest, _body, _key, _length, **options):
            self.assertEqual(tier, 'plan')
            options['before_response']('request-id', 429, b'{}')
        instance._forward = mock.Mock(side_effect=forward)
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=SimpleNamespace(order=('plan', 'api_key'), allow_paid_fallback=True)), \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('plan', 'seat')), \
             mock.patch('ameesh.accounts.profiles', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.credentials', return_value=('plan-secret', 'id')), \
             mock.patch('ameesh.sandbox_relay.api_key_for_admission', return_value='api-secret'), \
             mock.patch('ameesh.storage.postgres.turn_admission.relay_begin', return_value='request-id'), \
             mock.patch('ameesh.sandbox_relay.fallback_to_api', side_effect=relay.TokenError('already started')), \
             mock.patch('ameesh.sandbox_relay.mark_response_started'):
            tokens.return_value.verify_plan_admission.return_value = admission
            instance.handle(handler)
        self.assertEqual(instance._forward.call_count, 1)
        handler.send_response.assert_called_once_with(503)

    def test_sandbox_rejects_another_model_before_provider_call(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg, instance._db_lock = mock.Mock(), mock.Mock(), threading.Lock()
        instance.limiter, instance._record, instance._forward = mock.Mock(), mock.Mock(), mock.Mock()
        identity = relay.Identity('sandbox:t', 'host', 'agent', 'owner', 1, turn='t')
        admission = SimpleNamespace(identity=identity, model='admitted', responsible='human:owner')
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/v1/responses'
        body = b'{"model":"different"}'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x'*43, 'content-length': str(len(body))}
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=SimpleNamespace(order=('plan', 'api_key'), allow_paid_fallback=True)), \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('plan', 'seat')), \
             mock.patch('ameesh.storage.postgres.turn_admission.relay_begin', return_value='request-id'), \
             mock.patch('ameesh.sandbox_relay.mark_response_started') as mark:
            tokens.return_value.verify_plan_admission.return_value = admission
            instance.handle(handler)
        instance._forward.assert_not_called()
        handler.send_response.assert_called_once_with(403)
        mark.assert_called_once()
        instance._record.assert_called_once()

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
        response.read.return_value = b'{"route":"sandbox/v1","protocol":"responses"}'
        with mock.patch('http.client.HTTPSConnection', return_value=connection):
            self.assertEqual(runner_sandbox.admit_relay(material),
                             runner_sandbox.RelayAdmission(
                                 'https://relay.example/api/exec/v1/llm/sandbox/v1',
                                 'responses', 'codex'))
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
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=SimpleNamespace(order=('plan', 'api_key'), allow_paid_fallback=True)), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.sandbox_relay.api_key_for_admission', return_value='key'), \
             mock.patch.object(instance, '_openai_model_available', return_value=True), \
             mock.patch('ameesh.sandbox_relay.select_once', return_value=('plan', 'private-seat')):
            tokens.return_value.verify_plan_admission.return_value = admission
            instance.handle(handler)
        self.assertEqual(json.loads(handler.wfile.getvalue()),
                         {'route': 'sandbox/v1', 'protocol': 'responses'})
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

    def test_delivery_is_fenced_before_response_headers(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig(upstreams={'api_key': 'http://127.0.0.1:1234/v1'})
        instance._record = mock.Mock()
        response = mock.Mock(status=200)
        response.getheader.side_effect = lambda name: 'application/json' if name == 'content-type' else None
        response.read.return_value = b'{"usage":{"input_tokens":1,"output_tokens":1}}'
        connection = mock.Mock()
        connection.getresponse.return_value = response
        instance._connection = mock.Mock(return_value=connection)
        handler = mock.Mock()
        handler.headers, handler.wfile = {}, io.BytesIO()
        events = []
        handler.send_response.side_effect = lambda _: events.append('headers')
        instance._forward(handler, relay.Identity('sandbox:t', 'h', 'a', 'o', 1, turn='t'),
                          'api_key', 'v1/responses', {'model': 'm'}, 'key', 10,
                          relay_request_id='marker',
                          before_response=lambda marker, status, raw: events.append((marker, status)))
        self.assertEqual(events, [('marker', 200), 'headers'])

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

# SPDX-License-Identifier: AGPL-3.0-only
"""No real credentials, provider calls or paid fallback."""
import dataclasses
import email.message
import http.client
import io
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ameesh import relay
from ameesh.responses_relay import PATH, PlanGrant, ResponsesRelay


class Handler:
    command = "POST"
    path = PATH
    close_connection = False

    def __init__(self, body, token="turn-token"):
        raw = json.dumps(body).encode()
        self.headers = email.message.Message()
        self.headers["Authorization"] = "Bearer " + token
        self.headers["Content-Length"] = str(len(raw))
        self.headers["ChatGPT-Account-Id"] = "attacker-account"
        self.headers["Cookie"] = "attacker-cookie"
        self.rfile, self.wfile = io.BytesIO(raw), io.BytesIO()
        self.response_headers = {}
        self.status = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass


class ResponsesRelayTests(unittest.TestCase):
    def setUp(self):
        self.grant = PlanGrant("workspace-seat", "https://api.openai.com/v1", "server-secret")
        self.grants = Mock()
        self.grants.resolve.return_value = self.grant
        self.grants.begin.return_value = "durable-marker"
        self.identity = relay.Identity("executor", "host", "builder", "owner", 1,
                                       turn="turn-1")
        self.responses = ResponsesRelay(self.grants, relay.StaticPolicy({"builder": ["gpt-6.1-sol"]}))
        self.parent = relay.Relay(
            verifier=relay.StaticTokens({"turn-token": self.identity}),
            policy=relay.StaticPolicy({}), db=object(), cfg=SimpleNamespace(),
            prices={}, responses=self.responses)
        self.response = Mock(status=200)
        self.response.getheader.return_value = "text/event-stream"
        self.response.readline.side_effect = [b"data: " + json.dumps({
            "type": "response.completed", "response": {"usage": {
                "input_tokens": 20, "input_tokens_details": {"cached_tokens": 5},
                "output_tokens": 3}}}).encode() + b"\n", b"\n", b""]
        self.conn = Mock()
        self.conn.getresponse.return_value = self.response
        self.parent._connection = Mock(return_value=self.conn)
        self.writer = patch("ameesh.migrations.require_compatible_writer")
        self.writer.start()
        self.addCleanup(self.writer.stop)

    def request(self, **overrides):
        handler = Handler({"model": "gpt-6.1-sol", "input": "hello", "stream": True, **overrides})
        self.parent.handle(handler)
        return handler

    def test_server_credentials_and_turn_accounting(self):
        handler = self.request(max_output_tokens=200)
        self.assertEqual(handler.status, 200)
        method, path, raw, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/responses"))
        self.assertEqual(headers["Authorization"], "Bearer server-secret")
        self.assertNotIn("ChatGPT-Account-Id", headers)
        self.assertNotIn("Cookie", headers)
        self.assertNotIn(b"server-secret", handler.wfile.getvalue())
        body = json.loads(raw)
        self.assertIs(body["store"], False)
        self.assertIs(body["background"], False)
        marker, identity, grant, usage = self.grants.record.call_args.args
        self.assertEqual((marker, identity, grant), ("durable-marker", self.identity, self.grant))
        self.assertEqual((usage.input_tokens, usage.cache_read_tokens, usage.output_tokens), (15, 5, 3))

    def test_request_marker_precedes_provider_io(self):
        events = []
        self.grants.begin.side_effect = lambda *args: events.append("begin") or "marker"
        self.conn.request.side_effect = lambda *args: events.append("request")
        self.request()
        self.assertEqual(events, ["begin", "request"])

    def test_persistent_or_cross_turn_references_are_refused(self):
        for body in ({"store": True}, {"background": True},
                     {"previous_response_id": "another-turn"}, {"conversation": "shared"},
                     {"input": [{"type": "item_reference", "id": "shared-item"}]},
                     {"input": [{"role": "user", "content": [
                         {"type": "input_file", "file_id": "shared-file"}]}]},
                     {"tools": [{"type": "file_search", "vector_store_ids": ["shared"]}]},
                     {"tools": [{"type": "code_interpreter", "container": "shared"}]}):
            with self.subTest(body=body):
                handler = self.request(**body)
                self.assertEqual(handler.status, 400)
        self.grants.begin.assert_not_called()
        self.conn.request.assert_not_called()

    def test_non_streaming_plan_request_is_refused(self):
        self.assertEqual(self.request(stream=False).status, 400)
        self.conn.request.assert_not_called()

    def test_expired_or_ordinary_lease_token_cannot_start_request(self):
        handler = Handler({"model": "gpt-6.1-sol"}, token="unknown")
        self.parent.handle(handler)
        self.assertEqual(handler.status, 401)
        self.parent.verifier.tokens["turn-token"] = dataclasses.replace(self.identity, turn=None)
        self.assertEqual(self.request().status, 403)
        self.grants.resolve.assert_not_called()

    def test_marker_failure_stops_provider_request(self):
        self.grants.begin.side_effect = RuntimeError("private-db-details")
        handler = self.request()
        self.assertEqual(handler.status, 503)
        self.assertNotIn(b"private-db-details", handler.wfile.getvalue())
        self.conn.request.assert_not_called()

    def test_model_denial_and_grant_failure_do_not_reach_provider(self):
        handler = Handler({"model": "forbidden-model"})
        self.parent.handle(handler)
        self.assertEqual(handler.status, 403)
        self.grants.resolve.assert_not_called()
        self.grants.resolve.side_effect = RuntimeError("private grant diagnostics")
        handler = self.request()
        self.assertEqual(handler.status, 503)
        self.assertNotIn(b"private grant diagnostics", handler.wfile.getvalue())
        self.conn.request.assert_not_called()

    def test_failed_provider_connection_is_settled_conservatively(self):
        self.conn.getresponse.side_effect = OSError("private transport diagnostics")
        handler = self.request(max_output_tokens=100)
        self.assertEqual(handler.status, 503)
        self.assertNotIn(b"private transport diagnostics", handler.wfile.getvalue())
        self.conn.close.assert_called_once()
        usage = self.grants.record.call_args.args[-1]
        self.assertFalse(usage.complete)
        self.assertEqual(usage.output_tokens, 100)
        # The per-agent concurrency slot is always returned after failure.
        for _ in range(self.parent.config.concurrency):
            self.assertTrue(self.parent.limiter.enter(self.identity.agent))
        self.assertFalse(self.parent.limiter.enter(self.identity.agent))
        for _ in range(self.parent.config.concurrency):
            self.parent.limiter.leave(self.identity.agent)

    def test_provider_errors_do_not_return_server_diagnostics(self):
        self.response.status = 401
        self.response.read.return_value = b"server-secret private diagnostics"
        handler = self.request(max_output_tokens=100)
        self.assertEqual(handler.status, 503)
        self.assertNotIn(b"server-secret", handler.wfile.getvalue())
        usage = self.grants.record.call_args.args[-1]
        self.assertFalse(usage.complete)
        self.assertEqual(usage.output_tokens, 100)

    def test_stream_usage_and_output_cap(self):
        self.response.getheader.return_value = "text/event-stream"
        self.response.readline.side_effect = [
            b'data: {"type":"response.completed","response":{"usage":{"input_tokens":10,"output_tokens":2}}}\n',
            b"\n", b""]
        handler = self.request(stream=True, max_output_tokens=True)
        self.assertEqual(handler.status, 200)
        sent = json.loads(self.conn.request.call_args.args[2])
        self.assertEqual(sent["max_output_tokens"], self.parent.config.max_tokens)
        self.assertTrue(self.grants.record.call_args.args[-1].complete)

    def test_unwired_route_stays_unavailable(self):
        self.parent.responses = None
        self.assertEqual(self.request().status, 404)
        self.grants.resolve.assert_not_called()

    def test_secret_is_redacted_and_bad_upstream_is_refused(self):
        self.assertNotIn("server-secret", repr(self.grant))
        for url in ("http://public.example/v1", "https://user:password@example/v1"):
            with self.assertRaises(ValueError):
                PlanGrant("seat", url, "secret")

    def test_http_client_streams_through_mounted_route(self):
        observed = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                observed.append((self.path, dict(self.headers), body))
                raw = (b'data: {"type":"response.output_text.delta","delta":"relay-ok"}\n\n'
                       b'data: {"type":"response.completed","response":{"usage":'
                       b'{"input_tokens":10,"output_tokens":2}}}\n\n')
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.grants.resolve.return_value = PlanGrant(
            "workspace-seat", "http://127.0.0.1:%d/v1" % provider.server_port, "server-secret")
        self.parent._connection = relay.Relay._connection.__get__(self.parent)
        frontend = relay.make_server(self.parent, "127.0.0.1:0")
        threads = [threading.Thread(target=server.serve_forever,
                                    kwargs={"poll_interval": 0.01}, daemon=True)
                   for server in (provider, frontend)]
        for thread in threads:
            thread.start()
        client = http.client.HTTPConnection("127.0.0.1", frontend.server_address[1], timeout=3)
        try:
            client.request("POST", PATH, json.dumps({"model": "gpt-6.1-sol", "stream": True}),
                           {"Authorization": "Bearer turn-token", "Cookie": "private-client-cookie"})
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            raw = response.read()
            self.assertIn(b"relay-ok", raw)
            self.assertNotIn(b"server-secret", raw)
            path, headers, body = observed[0]
            self.assertEqual(path, "/v1/responses")
            self.assertEqual(headers["Authorization"], "Bearer server-secret")
            self.assertNotIn("Cookie", headers)
            self.assertIs(body["store"], False)
            self.assertEqual(self.grants.record.call_args.args[-1].output_tokens, 2)
        finally:
            client.close()
            for server in (frontend, provider):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(timeout=3)

# SPDX-License-Identifier: AGPL-3.0-only
"""#9659: the DeepSeek tier speaks Messages, fixed at admission.

The tier is chosen once, server-side; the Job only receives the route and the
protocol. No Responses <-> Messages translation happens in the relay and no
in-turn fallback exists (the next admission moves tier).
"""
import dataclasses
import hashlib
import io
import json
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

from ameesh import (jcs, mediated_relay_policy, relay, runner_sandbox,
                    sandbox_observation, sandbox_relay, storage)
from ameesh.mediated_relay_policy import Policy
from ameesh.storage.postgres import sandbox as sandbox_storage
from ameesh.storage.postgres import turn_admission
from . import test_4872_turn_admission as fixture
from .support import PgTestCase


class TierMappingTest(unittest.TestCase):
    def test_each_tier_has_one_closed_protocol_harness_and_route(self):
        self.assertEqual(mediated_relay_policy.tier_protocol('plan'), 'responses')
        self.assertEqual(mediated_relay_policy.tier_protocol('api_key'), 'responses')
        self.assertEqual(mediated_relay_policy.tier_protocol('deepseek'), 'messages')
        self.assertEqual(mediated_relay_policy.tier_harness('plan'), 'codex')
        self.assertEqual(mediated_relay_policy.tier_harness('api_key'), 'codex')
        self.assertEqual(mediated_relay_policy.tier_harness('deepseek'), 'deepseek')
        self.assertEqual(mediated_relay_policy.tier_route('plan'), 'sandbox/v1')
        self.assertEqual(mediated_relay_policy.tier_route('deepseek'), 'deepseek')
        for name in ('tier_protocol', 'tier_harness', 'tier_route'):
            function = getattr(mediated_relay_policy, name)
            for bad in ('', 'api', 'DeepSeek', None, 1):
                with self.subTest(function=name, value=bad):
                    with self.assertRaises(ValueError):
                        function(bad)

    def test_deepseek_tier_is_compiled_without_a_paid_fallback(self):
        policy = mediated_relay_policy.sandbox_policy(
            SimpleNamespace(relay_tiers=['deepseek']),
            SimpleNamespace(relay_tiers=None), ref='pinned')
        self.assertEqual(policy.order, ('deepseek',))
        self.assertFalse(policy.allow_paid_fallback)

    def test_runner_accepts_the_messages_admission_and_rejects_a_mixed_one(self):
        material = runner_sandbox.SandboxCredentials(
            'https://relay.example/api/exec/v1/llm', 'amsb1.token', mock.Mock())
        connection, response = mock.Mock(), mock.Mock()
        connection.getresponse.return_value = response
        response.status = 200
        response.read.return_value = b'{"route":"deepseek","protocol":"messages"}'
        with mock.patch('http.client.HTTPSConnection', return_value=connection):
            self.assertEqual(
                runner_sandbox.admit_relay(material),
                runner_sandbox.RelayAdmission(
                    'https://relay.example/api/exec/v1/llm/deepseek',
                    'messages', 'deepseek'))
            response.read.return_value = b'{"route":"deepseek","protocol":"responses"}'
            with self.assertRaises(sandbox_storage.Refusal):
                runner_sandbox.admit_relay(material)
            response.read.return_value = b'{"route":"sandbox/v1","protocol":"messages"}'
            with self.assertRaises(sandbox_storage.Refusal):
                runner_sandbox.admit_relay(material)

    def test_admission_discloses_the_deepseek_route_only(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = mock.Mock(), mock.Mock()
        instance._db_lock = threading.Lock()
        instance._sandbox_deepseek_available = mock.Mock(return_value=True)
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/admit'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x' * 43,
                           'content-length': '2'}
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
        policy = SimpleNamespace(order=('plan', 'deepseek'))
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=policy), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.sandbox_relay.select_once',
                        return_value=('deepseek', None)) as select:
            tokens.return_value.verify_plan_admission.return_value = mock.Mock()
            instance.handle(handler)
        self.assertEqual(json.loads(handler.wfile.getvalue()),
                         {'route': 'deepseek', 'protocol': 'messages'})
        self.assertIs(select.call_args.kwargs['deepseek_available'](), True)
        handler.send_response.assert_called_once_with(200)

    def test_job_spec_carries_the_admitted_harness_and_rejects_free_text(self):
        from ameesh.sandbox_provider import InvalidJob, JobIdentity, JobSpec
        identity = JobIdentity('turn', 'agent', 1, 'host', 'profile', 'ns')
        image = 'registry/name@sha256:' + 'a' * 64
        self.assertEqual(JobSpec(identity, image, 10, 10).harness, 'codex')
        self.assertEqual(JobSpec(identity, image, 10, 10, harness='deepseek').harness,
                         'deepseek')
        for harness in ('DeepSeek', 'two words', '', None, '../escape'):
            with self.subTest(harness=harness), self.assertRaises(InvalidJob):
                JobSpec(identity, image, 10, 10, harness=harness)

    def test_public_projection_keeps_only_the_closed_relay_block(self):
        row = dict(turn_id='turn', agent='agent', owner='owner', lease_epoch=1,
                   state='succeeded', scope={}, scope_digest=None,
                   profile_ref='p', placement_ref='h', canon_ref='c',
                   source={}, namespace='ns', job_name='job', job_uid='uid',
                   job_phase='done', deadline_ts=None, started_ts=None,
                   completed_ts=None, counters=None, result_sha256=None,
                   verdict=None, refusal=None, tranche_id=None,
                   receipt=dict(schema='ameesh-sandbox-receipt/1', relay=dict(
                       tier='deepseek', protocol='messages', harness='deepseek',
                       account='must-not-leak')))
        projected = sandbox_observation.project(row)
        self.assertEqual(projected['receipt']['relay'],
                         {'tier': 'deepseek', 'protocol': 'messages',
                          'harness': 'deepseek'})


class SandboxMessagesTransportTest(unittest.TestCase):
    def instance(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = mock.Mock(), mock.Mock()
        instance._db_lock = threading.Lock()
        instance.policy = relay.StaticPolicy({'agent': ['deepseek-*']})
        instance.limiter = mock.Mock()
        instance.limiter.take.return_value = 0
        instance.limiter.enter.return_value = True
        instance._check_budget = mock.Mock()
        instance._check_credentials = mock.Mock()
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        instance._forward = mock.Mock()
        instance._record = mock.Mock()
        return instance

    @staticmethod
    def handler(body, *, header='x-api-key'):
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'deepseek/v1/messages'
        handler.headers = {header: 'amsb1.' + 'x' * 43,
                           'content-length': str(len(body))}
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        return handler

    def admission(self):
        return SimpleNamespace(
            identity=relay.Identity('sandbox:t', 'h', 'agent', 'owner', 1, turn='t'),
            model='deepseek-chat', responsible='human:owner')

    def test_messages_forward_with_the_server_key_and_fence_delivery(self):
        instance, body = self.instance(), b'{"model":"deepseek-chat","max_tokens":8}'
        handler, admission = self.handler(body), self.admission()

        def forward(_handler, _identity, tier, rest, sent, key, length, **options):
            self.assertEqual((tier, rest, key, length), ('deepseek', 'v1/messages',
                                                         'server-key', len(body)))
            options['before_response']('request-id', 200, b'{}')
        instance._forward.side_effect = forward
        policy = SimpleNamespace(order=('deepseek',))
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=policy), \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('deepseek', None)), \
             mock.patch('ameesh.storage.postgres.turn_admission.relay_begin',
                        return_value='request-id'), \
             mock.patch('ameesh.sandbox_relay.mark_response_started') as mark:
            tokens.return_value.verify_plan_admission.return_value = admission
            instance._sandbox_messages(handler)
        instance._forward.assert_called_once()
        mark.assert_called_once_with(instance.db, admission, 'deepseek', 'request-id')
        instance._record.assert_not_called()
        instance.limiter.leave.assert_called_once_with('agent')

    def test_trailing_slash_cannot_bypass_the_tier_fence(self):
        instance = relay.Relay.__new__(relay.Relay)
        instance._sandbox_messages = mock.Mock()
        handler = mock.Mock()
        handler.command = 'POST'
        handler.path = relay.PREFIX + 'deepseek/v1/messages/'
        handler.headers = {'x-api-key': 'amsb1.' + 'x' * 43}
        instance.handle(handler)
        instance._sandbox_messages.assert_called_once_with(handler)

    def test_messages_route_refuses_another_tier_before_any_upstream_call(self):
        instance, body = self.instance(), b'{"model":"deepseek-chat"}'
        handler, admission = self.handler(body), self.admission()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy',
                        return_value=SimpleNamespace(order=('plan', 'deepseek'))), \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('plan', 'seat')):
            tokens.return_value.verify_plan_admission.return_value = admission
            with self.assertRaises(relay.Refused) as caught:
                instance._sandbox_messages(handler)
        self.assertEqual(caught.exception.status, 403)
        instance._forward.assert_not_called()

    def test_messages_route_refuses_a_model_outside_the_admission(self):
        instance, body = self.instance(), b'{"model":"other-model"}'
        handler, admission = self.handler(body), self.admission()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy',
                        return_value=SimpleNamespace(order=('deepseek',))), \
             mock.patch('ameesh.sandbox_relay.selected', return_value=('deepseek', None)), \
             mock.patch('ameesh.storage.postgres.turn_admission.relay_begin',
                        return_value='request-id'), \
             mock.patch('ameesh.sandbox_relay.mark_response_started'):
            tokens.return_value.verify_plan_admission.return_value = admission
            with self.assertRaises(relay.Refused) as caught:
                instance._sandbox_messages(handler)
        self.assertEqual(caught.exception.status, 403)
        instance._forward.assert_not_called()

    def test_deepseek_availability_fails_closed_on_model_key_health_or_quota(self):
        instance, admission = self.instance(), self.admission()
        instance.secrets = SimpleNamespace(key=mock.Mock(side_effect=relay.SecretError('absent')))
        self.assertFalse(instance._sandbox_deepseek_available(admission))
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        instance._check_credentials = mock.Mock(
            side_effect=relay.Refused(503, 'authentication_error', 'failing'))
        self.assertFalse(instance._sandbox_deepseek_available(admission))
        instance._check_credentials = mock.Mock()
        with mock.patch('ameesh.account_window.server_cooldown_until',
                        return_value=0.0):
            self.assertTrue(instance._sandbox_deepseek_available(admission))
        instance.policy = relay.StaticPolicy({'agent': ['*']})
        self.assertFalse(instance._sandbox_deepseek_available(
            SimpleNamespace(identity=admission.identity, model='gpt-5-codex')))
        self.assertFalse(instance._sandbox_deepseek_available(
            SimpleNamespace(identity=admission.identity, model='')))
        instance.policy = relay.StaticPolicy({'agent': ['deepseek-*']})
        self.assertFalse(instance._sandbox_deepseek_available(
            SimpleNamespace(identity=admission.identity, model='gpt-5-codex')))
        with mock.patch('ameesh.account_window.server_cooldown_until',
                        return_value=time.time() + 60):
            self.assertFalse(instance._sandbox_deepseek_available(admission))


    def test_availability_reads_the_cooldown_under_the_shared_connection_lock(self):
        instance, admission = self.instance(), self.admission()
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        instance._check_credentials = mock.Mock()

        def read(*_args, **_kwargs):
            self.assertFalse(instance._db_lock.acquire(blocking=False))
            return 0.0
        with mock.patch('ameesh.account_window.server_cooldown_until',
                        side_effect=read):
            self.assertTrue(instance._sandbox_deepseek_available(admission))


class DeepSeekTierPgTest(PgTestCase):
    """A live turn selects and serves the Messages tier on real PostgreSQL."""

    def setUp(self):
        super().setUp()
        for table in ('tranche_relay_requests', 'sandbox_results', 'sandbox_turns',
                      'tranche_events', 'tranche_reservations', 'tranche_limits',
                      'account_reservations', 'account_budgets', 'turn_costs',
                      'account_rate_events'):
            self.db.execute('delete from ' + table)
        storage.of(self.db).budgets.account_put('provider', 100, actor='human:t')
        turn_admission.tranche_create(self.db, 'migration', 'project', 50,
                                      starts_at='2026-01-01', actor='human:t',
                                      admitted_ref='decision:1')
        snapshot = fixture.TurnAdmissionTest.snapshot(self)
        snapshot['limits'].update(model='deepseek-chat', model_source={
            'profile_ref': snapshot['profile_ref'],
            'canon_ref': snapshot['canon_ref']})
        fixture.TurnAdmissionTest.admit(self, sandbox=snapshot)
        self.db.execute("update agent_registry set responsible = 'human:alice'"
                        " where name = 'agent'")
        row = self.db.query("select host,canon from agent_registry where name = 'agent'")[0]
        identity = relay.Identity('sandbox:turn-key', row['host'], 'agent', 'owner', 7,
                                  turn='turn-key')
        self.identity = identity
        self.admission = sandbox_relay.PlanAdmission(
            identity=identity, profile_ref='profile', profile_digest='pd',
            placement_ref='host', placement_digest='pld', canon_ref='c' * 40,
            billing_account='provider', responsible='human:alice',
            registry_canon=row['canon'], model='deepseek-chat')
        self.policy = Policy('c' * 40, ('plan', 'deepseek'), False)

    def admit(self, admission, policy, *, admitted_models=('deepseek-*',)):
        """Call the admission handler against the live turn and its database."""
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = self.db, mock.Mock()
        instance._db_lock = threading.Lock()
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        instance._check_credentials = mock.Mock()
        instance.policy = relay.StaticPolicy({'agent': list(admitted_models)})
        instance._openai_model_available = mock.Mock(return_value=True)
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/admit'
        handler.headers = {'authorization': 'Bearer amsb1.' + 'x' * 43,
                           'content-length': '2'}
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.Tokens') as tokens, \
             mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=policy), \
             mock.patch('ameesh.mediated_plan_auth.usable_accounts', return_value=[]), \
             mock.patch('ameesh.mediated_plan_auth.select_account', return_value=None), \
             mock.patch('ameesh.sandbox_relay.api_key_for_admission',
                        return_value='api-secret'):
            tokens.return_value.verify_plan_admission.return_value = admission
            instance._sandbox_admit(handler)
        return json.loads(handler.wfile.getvalue()), instance

    def test_admitted_codex_model_falls_back_to_the_api_tier(self):
        policy = Policy('c' * 40, ('deepseek', 'api_key'), True)
        body, instance = self.admit(
            dataclasses.replace(self.admission, model='gpt-5-codex'), policy,
            admitted_models=('*',))
        self.assertEqual(body, {'route': 'sandbox/v1', 'protocol': 'responses'})
        self.assertEqual(self.db.query('select tier from sandbox_relay_selections')[0]['tier'],
                         'api_key')

    def test_a_shared_quota_cooldown_falls_back_to_the_api_tier(self):
        from ameesh import account_window
        account_window.record_server_refusal(
            self.db, 'deepseek', relay.CREDENTIAL_ACCOUNT, 'host', 'agent', 'quota')
        policy = Policy('c' * 40, ('deepseek', 'api_key'), True)
        body, _instance = self.admit(self.admission, policy)
        self.assertEqual(body, {'route': 'sandbox/v1', 'protocol': 'responses'})
        self.assertEqual(self.db.query('select tier from sandbox_relay_selections')[0]['tier'],
                         'api_key')

    def test_a_deepseek_quota_refusal_cools_the_tier(self):
        from ameesh import account_window
        sandbox_relay.select_once(
            self.db, self.admission, self.policy, select_plan=lambda *_: None,
            api_available=lambda _: False, deepseek_available=lambda: True)
        token, _ = sandbox_relay.issue(
            self.db, agent='agent', owner='owner', epoch=7, turn_id='turn-key',
            host=self.identity.host)
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = self.db, mock.Mock()
        instance._db_lock = threading.Lock()
        instance.policy = relay.StaticPolicy({'agent': ['deepseek-*']})
        instance.limiter = mock.Mock()
        instance.limiter.take.return_value = 0
        instance.limiter.enter.return_value = True
        instance._check_budget = mock.Mock()
        instance._check_credentials = mock.Mock()
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        instance._forward = mock.Mock()
        body = json.dumps({'model': 'deepseek-chat', 'max_tokens': 8}).encode()
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'deepseek/v1/messages'
        handler.headers = {'x-api-key': token, 'content-length': str(len(body))}
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()

        def forward(_handler, _identity, _tier, _rest, _body, _key, _length, **options):
            options['before_response'](options['relay_request_id'], 429,
                                       b'{"error":{"message":"rate limit"}}')
        instance._forward.side_effect = forward
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.admitted_policy',
                        return_value=self.policy):
            instance._sandbox_messages(handler)
        row = self.db.query('select * from account_rate_events')[0]
        self.assertEqual((row['harness'], row['account'], row['agent']),
                         ('deepseek', relay.CREDENTIAL_ACCOUNT, 'agent'))
        self.assertIn('rate limit', row['detail'])
        self.assertGreater(account_window.server_cooldown_until(
            self.db, 'deepseek', relay.CREDENTIAL_ACCOUNT), time.time())
        self.assertFalse(instance._sandbox_deepseek_available(self.admission))

    def test_selection_persists_deepseek_without_a_seat_and_is_reused(self):
        self.assertEqual(
            sandbox_relay.select_once(
                self.db, self.admission, self.policy, select_plan=lambda *_: None,
                api_available=lambda _: False, deepseek_available=lambda: True),
            ('deepseek', None))
        row = self.db.query('select * from sandbox_relay_selections')[0]
        self.assertEqual((row['tier'], row['account_name'], row['first_byte_at']),
                         ('deepseek', None, None))
        self.assertEqual(sandbox_relay.selected(self.db, self.admission, self.policy),
                         ('deepseek', None))
        self.assertEqual(
            sandbox_relay.select_once(
                self.db, self.admission, self.policy,
                select_plan=lambda *_: self.fail('plan was selected again'),
                api_available=lambda _: self.fail('API was probed again'),
                deepseek_available=lambda: self.fail('DeepSeek was probed again')),
            ('deepseek', None))

    def test_unavailable_deepseek_is_skipped_and_not_persisted(self):
        with self.assertRaises(relay.TokenError):
            sandbox_relay.select_once(
                self.db, self.admission, self.policy, select_plan=lambda *_: None,
                api_available=lambda _: False, deepseek_available=lambda: False)
        self.assertEqual(self.db.query('select * from sandbox_relay_selections'), [])

    def test_delivery_can_be_fenced_for_deepseek_only(self):
        sandbox_relay.select_once(
            self.db, self.admission, self.policy, select_plan=lambda *_: None,
            api_available=lambda _: False, deepseek_available=lambda: True)
        request = turn_admission.relay_begin(self.db, self.identity)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.mark_response_started(self.db, self.admission, 'plan', request)
        sandbox_relay.mark_response_started(self.db, self.admission, 'deepseek', request)
        row = self.db.query('select * from sandbox_relay_selections')[0]
        self.assertIsNotNone(row['first_byte_at'])

    def test_messages_route_serves_the_selected_tier_end_to_end(self):
        calls = []

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers['Content-Length'])
                body = json.loads(self.rfile.read(length))
                calls.append((self.path, self.headers.get('x-api-key'),
                              self.headers.get('anthropic-version'), body['model']))
                data = json.dumps({'id': 'msg-1', 'model': 'deepseek-chat',
                                   'usage': {'input_tokens': 3, 'output_tokens': 2}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        instance = relay.Relay(
            verifier=mock.Mock(), policy=relay.StaticPolicy({'agent': ['deepseek-*']}),
            db=self.db, cfg=mock.Mock(), prices={'deepseek-chat': [1, 1, 1]},
            config=relay.RelayConfig(upstreams={
                'deepseek': 'http://127.0.0.1:%s/anthropic' % upstream.server_port}))
        instance._check_budget = mock.Mock()
        instance._check_credentials = mock.Mock()
        instance.secrets = SimpleNamespace(key=lambda _: 'server-key')
        server = relay.make_server(instance)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        token, _ = sandbox_relay.issue(
            self.db, agent='agent', owner='owner', epoch=7, turn_id='turn-key',
            host=self.identity.host)
        base = 'http://127.0.0.1:%s%s' % (server.server_port, relay.PREFIX)
        admission_request = urllib.request.Request(
            base + 'sandbox/admit', data=b'{}',
            headers={'Authorization': 'Bearer ' + token}, method='POST')
        messages_request = urllib.request.Request(
            base + 'deepseek/v1/messages',
            data=json.dumps({'model': 'deepseek-chat', 'max_tokens': 16}).encode(),
            headers={'x-api-key': token}, method='POST')
        try:
            with mock.patch('ameesh.migrations.require_compatible_writer'), \
                 mock.patch('ameesh.sandbox_relay.admitted_policy',
                            return_value=self.policy), \
                 mock.patch('ameesh.mediated_plan_auth.select_account',
                            return_value=None), \
                 mock.patch('ameesh.mediated_plan_auth.usable_accounts',
                            return_value=[]):
                with urllib.request.urlopen(admission_request, timeout=10) as response:
                    self.assertEqual(json.load(response),
                                     {'route': 'deepseek', 'protocol': 'messages'})
                with urllib.request.urlopen(messages_request, timeout=10) as response:
                    self.assertEqual(json.load(response)['id'], 'msg-1')
            self.assertEqual(calls, [('/anthropic/v1/messages', 'server-key',
                                      '2023-06-01', 'deepseek-chat')])
            row = self.db.query('select * from sandbox_relay_selections')[0]
            self.assertEqual((row['tier'], row['account_name']),
                             ('deepseek', None))
            self.assertIsNotNone(row['first_byte_at'])
            # #10049: the relay sends the response body before writing
            # turn_costs in its `finally`; on a loaded runner the client comes
            # back first. Wait (bounded) for the row instead of assuming it
            # landed when urlopen returned.
            cost = self.wait_for(
                lambda: self.db.query('select * from turn_costs'),
                timeout=5.0)[0]
            self.assertEqual((cost['harness'], cost['turn_id'], cost['source']),
                             ('deepseek', 'turn-key', 'relay'))
            self.assertEqual(
                self.db.query('select state from tranche_relay_requests')[0]['state'],
                'recorded')
        finally:
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()

    def test_responses_route_refuses_a_deepseek_selection(self):
        sandbox_relay.select_once(
            self.db, self.admission, self.policy, select_plan=lambda *_: None,
            api_available=lambda _: False, deepseek_available=lambda: True)
        token, _ = sandbox_relay.issue(
            self.db, agent='agent', owner='owner', epoch=7, turn_id='turn-key',
            host=self.identity.host)
        instance = relay.Relay.__new__(relay.Relay)
        instance.config = relay.RelayConfig()
        instance.db, instance.cfg = self.db, mock.Mock()
        instance._db_lock = threading.Lock()
        instance._forward = mock.Mock()
        handler = mock.Mock()
        handler.command, handler.path = 'POST', relay.PREFIX + 'sandbox/v1/responses'
        handler.headers = {'authorization': 'Bearer ' + token, 'content-length': '2'}
        handler.rfile, handler.wfile = io.BytesIO(b'{}'), io.BytesIO()
        with mock.patch('ameesh.migrations.require_compatible_writer'), \
             mock.patch('ameesh.sandbox_relay.admitted_policy',
                        return_value=self.policy):
            with self.assertRaises(relay.Refused) as caught:
                instance._sandbox_responses(handler)
        self.assertEqual(caught.exception.status, 403)
        instance._forward.assert_not_called()


class DeepSeekReceiptTest(PgTestCase):
    """The receipt names the served tier, never an account (accounting fact)."""

    def setUp(self):
        super().setUp()
        self.db.execute('delete from sandbox_results')
        self.db.execute('delete from sandbox_turns')
        self.db.execute('delete from spend_pending')
        self.db.execute('delete from turn_resources')
        self.db.execute('delete from account_reservations')
        self.register('sand', 'deepseek')
        self.db.execute("update agent_registry set lease_owner = 'runner', lease_epoch = 7,"
                        " lease_expires_at = now() + interval '1 hour', turns = 0,"
                        " session_id = 'native-session', status = 'running' where name = 'sand'")
        self.scope = dict(repository='example/repo', pr=12, head='a' * 40,
                          base='main', generation=1, attempt=1)
        self.digest = 'sha256:' + hashlib.sha256(jcs.canonicalize(self.scope)).hexdigest()
        self.source = dict(release='test', commit='b' * 40,
                           contract='ameesh-sandbox/1')
        self.db.execute('insert into sandbox_turns (turn_id, spend_key, agent, owner,'
                        ' lease_epoch, scope, scope_digest, retry_family, scope_generation,'
                        ' attempt, max_attempts, profile_ref, profile_digest, placement_ref,'
                        ' placement_digest, canon_ref, limits, image_digest, provider,'
                        ' namespace, job_name, deadline_ts, source) values'
                        " ('turn-1','spend-1','sand','runner',7,%s::jsonb,%s,'family',1,1,2,"
                        " 'profile','pd','place','pld','canon',%s::jsonb,'sha256:image',"
                        " 'kubernetes','default','job-1',now() + interval '10 minutes',%s::jsonb)",
                        (json.dumps(self.scope), self.digest,
                         json.dumps(dict(turns=1, tool_calls=10, turn_seconds=60,
                                         tools=['repository.read'], session='none',
                                         capabilities={'deploy': False})),
                         json.dumps(self.source)))
        self.db.execute("insert into spend_pending (agent,start_index,turn_id)"
                        " values ('sand',0,'turn-1')")
        self.db.execute("insert into turn_resources (turn_id,agent,host)"
                        " values ('turn-1','sand','host')")
        self.db.execute("insert into account_reservations (billing_account,agent,usd,"
                        "period,spend_key) values ('test','sand',2,current_date,'spend-1')")

    def result(self):
        return dict(schema='ameesh-sandbox-result/1', turn_id='turn-1', epoch=7,
                    scope=self.scope, scope_digest=self.digest, result_id='result-1',
                    outcome='accepted', verdict='green', findings=[], evidence=[],
                    usage=dict(turns=1, tool_calls=3, seconds=12, model_calls=2),
                    cost=dict(usd=0.84), sandbox_session=None, source=self.source,
                    finished_at='2026-10-30T08:00:00Z')

    def complete(self):
        return sandbox_storage.ameesh_sandbox_complete(
            self.db, 'turn-1', 'runner', 7, self.result(),
            settle=lambda _tx, _row, _outcome: None)

    def select(self, *, served):
        self.db.execute('insert into sandbox_relay_selections'
                        ' (turn_id,tier,account_name,policy_ref,first_byte_at)'
                        " values ('turn-1','deepseek',null,'policy',%s)"
                        % ('clock_timestamp()' if served else 'null'))

    def test_receipt_records_the_served_tier_without_an_account(self):
        sandbox_storage.ameesh_sandbox_bind(self.db, 'turn-1', 'runner', 7, 'uid-1')
        self.select(served=True)
        receipt = self.complete()
        self.assertEqual(receipt['relay'], {'tier': 'deepseek',
                                            'protocol': 'messages',
                                            'harness': 'deepseek'})
        self.assertNotIn('account', receipt['relay'])
        stored = self.db.query('select receipt from sandbox_results')[0]['receipt']
        self.assertEqual(stored['relay'], receipt['relay'])

    def test_receipt_has_no_tier_before_the_first_byte(self):
        sandbox_storage.ameesh_sandbox_bind(self.db, 'turn-1', 'runner', 7, 'uid-1')
        self.select(served=False)
        receipt = self.complete()
        self.assertIsNone(receipt['relay'])
        self.assertIsNone(
            self.db.query('select receipt from sandbox_results')[0]['receipt']['relay'])

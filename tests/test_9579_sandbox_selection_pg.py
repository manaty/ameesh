# SPDX-License-Identifier: AGPL-3.0-only
"""Concurrent sandbox relay admissions serialize on the live turn."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import urllib.request
from dataclasses import replace
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Lock
from unittest import mock

from ameesh import relay, sandbox_relay, storage
from ameesh.mediated_relay_policy import Policy
from ameesh.storage.postgres import turn_admission
from . import test_4872_turn_admission as fixture
from .support import PgTestCase


class SandboxSelectionConcurrencyTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for table in ('tranche_relay_requests', 'sandbox_results', 'sandbox_turns',
                      'tranche_events', 'tranche_reservations', 'tranche_limits',
                      'account_reservations', 'account_budgets', 'turn_costs'):
            self.db.execute('delete from ' + table)
        storage.of(self.db).budgets.account_put('provider', 100, actor='human:t')
        turn_admission.tranche_create(self.db, 'migration', 'project', 50,
                                      starts_at='2026-01-01', actor='human:t',
                                      admitted_ref='decision:1')
        snapshot = fixture.TurnAdmissionTest.snapshot(self)
        snapshot['limits'].update(model='model', model_source={
            'profile_ref': snapshot['profile_ref'], 'canon_ref': snapshot['canon_ref']})
        fixture.TurnAdmissionTest.admit(self, sandbox=snapshot)
        self.db.execute("update agent_registry set responsible = 'human:alice' where name = 'agent'")
        row = self.db.query("select host,canon from agent_registry where name = 'agent'")[0]
        identity = relay.Identity('sandbox:turn-key', row['host'], 'agent', 'owner', 7, turn='turn-key')
        self.admission = sandbox_relay.PlanAdmission(
            identity=identity, profile_ref='profile', profile_digest='pd', placement_ref='host',
            placement_digest='pld', canon_ref='c'*40, billing_account='provider',
            responsible='human:alice', registry_canon=row['canon'], model='model')

    def test_competing_selectors_persist_only_one_choice(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        connections = [self.connect(), self.connect()]
        barrier, lock, calls = Barrier(2), Lock(), []

        def run(index):
            def choose(*_):
                with lock:
                    calls.append(index)
                return 'seat-' + str(index)
            barrier.wait(timeout=15)
            return sandbox_relay.select_once(connections[index], self.admission, policy,
                                             select_plan=choose, api_available=lambda _: True)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, range(2)))
        finally:
            for connection in connections:
                connection.close()
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [('plan', 'seat-' + str(calls[0]))] * 2)
        self.assertEqual(len(self.db.query('select * from sandbox_relay_selections')), 1)

    def test_two_agents_share_one_seat_and_release_on_expiry(self):
        from ameesh import mediated_plan_auth
        snapshot = fixture.TurnAdmissionTest.snapshot(self, 'other')
        snapshot['scope']['pr'] = 2
        snapshot['limits'].update(model='model', model_source={
            'profile_ref': snapshot['profile_ref'], 'canon_ref': snapshot['canon_ref']})
        fixture.TurnAdmissionTest.admit(self, key='other', agent='other', sandbox=snapshot)
        self.db.execute("update agent_registry set responsible = 'human:alice' where name = 'other'")
        row = self.db.query("select host,canon from agent_registry where name = 'other'")[0]
        identity = relay.Identity('sandbox:turn-other', row['host'], 'other', 'owner', 7, turn='turn-other')
        other = replace(self.admission, identity=identity, registry_canon=row['canon'])
        profile = SimpleNamespace(name='seat', harness='codex', kind='config_dir',
                                  scope='personal', holder='human:alice', max_concurrent=None)
        cfg = SimpleNamespace(host='host', state_dir='unused')
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        connections = [self.connect(), self.connect()]
        barrier = Barrier(2)
        def run(index):
            barrier.wait(timeout=15)
            return sandbox_relay.select_once(connections[index], [self.admission, other][index], policy,
                select_plan=lambda tx, responsible, agent: mediated_plan_auth.select_account(tx, cfg, responsible, agent),
                api_available=lambda _: True)
        try:
            with mock.patch('ameesh.accounts.profiles', return_value=[profile]), \
                 mock.patch.object(mediated_plan_auth, 'credentials'), \
                 mock.patch('ameesh.cost.CostBook'), \
                 mock.patch('ameesh.accounts.choose', return_value=SimpleNamespace(profile=profile, auth_blocked=False)):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(run, range(2)))
                self.assertEqual(sorted(tier for tier, _ in results), ['api_key', 'plan'])
                winner = [self.admission, other][results.index(('plan', 'seat'))]
                self.db.execute("update agent_registry set lease_expires_at = now() - interval '1 second' where name = %s", (winner.identity.agent,))
                with self.db.transaction() as tx:
                    self.assertEqual(mediated_plan_auth.select_account(tx, cfg, 'human:alice', 'other'), 'seat')
        finally:
            for connection in connections:
                connection.close()

    def test_http_plan_fallback_persists_and_uses_only_turn_bearer(self):
        self._http_plan_fallback(429)

    def test_http_200_plan_unavailable_falls_back(self):
        self._http_plan_fallback(200)

    def _http_plan_fallback(self, plan_status):
        calls = []
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append((self.path, self.headers.get('Authorization')))
                self.rfile.read(int(self.headers['Content-Length']))
                is_plan = self.path.startswith('/plan')
                code = plan_status if is_plan else 200
                data = ((b'{"error":"quota"}' if code == 429 else b'{"error":{"code":"plan_unavailable"}}') if is_plan else
                        b'{"model":"model","usage":{"input_tokens":1,"output_tokens":1}}')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, *_):
                pass
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        root = 'http://127.0.0.1:%s' % upstream.server_port
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        identity = self.admission.identity
        token, _ = sandbox_relay.issue(self.db, agent=identity.agent, owner=identity.lease_owner,
                                       epoch=identity.lease_epoch, turn_id=identity.turn, host=identity.host)
        instance = relay.Relay(verifier=mock.Mock(), policy=relay.StaticPolicy({}), db=self.db,
                               cfg=mock.Mock(), prices={'model': [1, 1, 1]}, config=relay.RelayConfig(
                                   upstreams={'plan': root + '/plan', 'api_key': root + '/v1'}))
        instance._check_budget = mock.Mock()
        instance._openai_model_available = mock.Mock(return_value=True)
        recorded = threading.Event()
        real_record = instance._record
        def record(*args, **kwargs):
            try:
                return real_record(*args, **kwargs)
            finally:
                recorded.set()
        instance._record = record
        server = relay.make_server(instance)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = 'http://127.0.0.1:%s%s' % (server.server_port, relay.PREFIX + 'sandbox/v1/responses')
        request = urllib.request.Request(url, data=json.dumps({'model': 'model'}).encode(),
                                         headers={'Authorization': 'Bearer ' + token}, method='POST')
        admission_url = 'http://127.0.0.1:%s%s' % (server.server_port, relay.PREFIX + 'sandbox/admit')
        admission_request = urllib.request.Request(admission_url, data=b'{}',
                                                   headers={'Authorization': 'Bearer ' + token}, method='POST')
        try:
            with mock.patch('ameesh.migrations.require_compatible_writer'), \
                 mock.patch('ameesh.sandbox_relay.admitted_policy', return_value=policy), \
                 mock.patch('ameesh.accounts.profiles', return_value=[]), \
                 mock.patch('ameesh.mediated_plan_auth.select_account', return_value='seat'), \
                 mock.patch('ameesh.mediated_plan_auth.credentials', return_value=('plan-secret', 'id')), \
                 mock.patch('ameesh.sandbox_relay.api_key_for_admission', return_value='api-secret'):
                with urllib.request.urlopen(admission_request, timeout=10) as response:
                    self.assertEqual(json.load(response), {'route': 'sandbox/v1', 'protocol': 'responses'})
                # A healthy plan seat must not wait for an API availability probe.
                instance._openai_model_available.assert_not_called()
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(json.load(response)['model'], 'model')
                self.assertTrue(recorded.wait(10))
            self.assertEqual(calls, [('/plan/responses', 'Bearer plan-secret'),
                                     ('/v1/responses', 'Bearer api-secret')])
            row = self.db.query('select * from sandbox_relay_selections')[0]
            self.assertEqual((row['tier'], row['fallback_reason']),
                             ('api_key', 'rate_limit' if plan_status == 429 else 'plan_unavailable'))
            self.assertIsNotNone(row['first_byte_at'])
            self.assertEqual(self.db.query('select state from tranche_relay_requests')[0]['state'], 'recorded')
            if plan_status == 429:
                self.assertTrue(self.db.query("select 1 from account_rate_events where account = %s"
                                              " and harness = %s and agent = %s", ('seat', 'codex', 'agent')))
        finally:
            server.shutdown()
            server.server_close()
            upstream.shutdown()
            upstream.server_close()

    def test_sandbox_token_resolves_persisted_model(self):
        identity = self.admission.identity
        token, _ = sandbox_relay.issue(self.db, agent=identity.agent, owner=identity.lease_owner,
                                       epoch=identity.lease_epoch, turn_id=identity.turn, host=identity.host)
        admission = sandbox_relay.Tokens(self.db).verify_plan_admission(token)
        self.assertEqual(admission.model, 'model')
        self.assertEqual(admission.responsible, 'human:alice')
        self.assertEqual(admission.billing_account, 'provider')

    def test_api_selection_is_reused_and_cannot_change_policy(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        models = []
        result = sandbox_relay.select_once(
            self.db, self.admission, policy, select_plan=lambda *_: None,
            api_available=lambda model: models.append(model) or True)
        self.assertEqual(result, ('api_key', None))
        self.assertEqual(models, ['model'])
        self.assertEqual(sandbox_relay.select_once(
            self.db, self.admission, policy,
            select_plan=lambda *_: self.fail('selection was repeated'),
            api_available=lambda _: self.fail('API was probed again')), result)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.select_once(
                self.db, self.admission, Policy('c'*40, ('plan',), False),
                select_plan=lambda *_: 'seat', api_available=lambda _: True)

    def test_api_model_probe_failure_does_not_persist_selection(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.select_once(
                self.db, self.admission, policy, select_plan=lambda *_: None,
                api_available=lambda _: False)
        self.assertEqual(self.db.query('select * from sandbox_relay_selections'), [])

    def test_request_can_only_read_an_existing_selection(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.selected(self.db, self.admission, policy)
        sandbox_relay.select_once(self.db, self.admission, policy,
                                  select_plan=lambda *_: 'seat', api_available=lambda _: True)
        self.assertEqual(sandbox_relay.selected(self.db, self.admission, policy), ('plan', 'seat'))

    def test_fallback_is_recorded_and_fences_old_requests(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        sandbox_relay.select_once(self.db, self.admission, policy,
                                  select_plan=lambda *_: 'seat', api_available=lambda _: True)
        request = turn_admission.relay_begin(self.db, self.admission.identity)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.fallback_to_api(self.db, self.admission, policy, request,
                                          'connection', api_available=lambda _: False)
        self.assertEqual(self.db.query('select tier from sandbox_relay_selections')[0]['tier'], 'plan')
        sandbox_relay.fallback_to_api(self.db, self.admission, policy, request, 'connection', api_available=lambda _: True)
        row = self.db.query('select * from sandbox_relay_selections')[0]
        self.assertEqual((row['tier'], row['account_name'], row['fallback_reason'],
                          row['fallback_request']), ('api_key', None, 'connection', request))
        self.assertIsNotNone(row['fallback_at'])
        with self.assertRaises(relay.TokenError):
            sandbox_relay.mark_response_started(self.db, self.admission, 'plan', request)
        sandbox_relay.mark_response_started(self.db, self.admission, 'api_key', request)

    def test_response_started_prevents_fallback(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        sandbox_relay.select_once(self.db, self.admission, policy,
                                  select_plan=lambda *_: 'seat', api_available=lambda _: True)
        request = turn_admission.relay_begin(self.db, self.admission.identity)
        sandbox_relay.mark_response_started(self.db, self.admission, 'plan', request)
        with self.assertRaises(relay.TokenError):
            sandbox_relay.fallback_to_api(self.db, self.admission, policy, request, 'rate_limit', api_available=lambda _: True)
        row = self.db.query('select * from sandbox_relay_selections')[0]
        self.assertEqual(row['tier'], 'plan')
        self.assertIsNotNone(row['first_byte_at'])
        self.assertIsNone(row['fallback_at'])

    def test_fallback_requires_the_same_policy_and_a_live_request_marker(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        sandbox_relay.select_once(self.db, self.admission, policy,
                                  select_plan=lambda *_: 'seat', api_available=lambda _: True)
        request = turn_admission.relay_begin(self.db, self.admission.identity)
        different = Policy('c'*40, ('plan', 'deepseek', 'api_key'), True)
        for selected_policy, marker in ((different, request), (policy, 'missing')):
            with self.assertRaises(relay.TokenError):
                sandbox_relay.fallback_to_api(self.db, self.admission, selected_policy, marker,
                                              'connection', api_available=lambda _: True)
        self.assertEqual(self.db.query('select tier from sandbox_relay_selections')[0]['tier'], 'plan')

    def test_delivery_and_fallback_cannot_both_win(self):
        policy = Policy('c'*40, ('plan', 'api_key'), True)
        sandbox_relay.select_once(self.db, self.admission, policy,
                                  select_plan=lambda *_: 'seat', api_available=lambda _: True)
        request = turn_admission.relay_begin(self.db, self.admission.identity)
        connections = [self.connect(), self.connect()]
        barrier = Barrier(2)

        def race(index):
            barrier.wait(timeout=15)
            try:
                if index == 0:
                    sandbox_relay.mark_response_started(connections[index], self.admission,
                                                        'plan', request)
                else:
                    sandbox_relay.fallback_to_api(connections[index], self.admission,
                                                  policy, request, 'connection', api_available=lambda _: True)
                return True
            except relay.TokenError:
                return False

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(race, range(2)))
        finally:
            for connection in connections:
                connection.close()
        self.assertEqual(sum(results), 1)
        row = self.db.query('select * from sandbox_relay_selections')[0]
        self.assertEqual(row['tier'], 'plan' if results[0] else 'api_key')

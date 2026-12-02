# SPDX-License-Identifier: AGPL-3.0-only
"""Concurrent sandbox relay admissions serialize on the live turn."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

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

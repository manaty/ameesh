# SPDX-License-Identifier: AGPL-3.0-only
import contextlib
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ameesh import relay, sandbox_relay


class Transaction:
    def __init__(self, facts):
        self.facts = facts

    def query(self, sql, args):
        if 'sandbox_relay_tokens' in sql:
            return [dict(turn_id='turn', agent='agent', owner='owner',
                         lease_epoch=2, host='host')]
        if 'tranche_reservations' in sql:
            return self.facts
        raise AssertionError(sql)


class Database:
    def __init__(self, facts):
        self.tx = Transaction(facts)

    @contextlib.contextmanager
    def transaction(self):
        yield self.tx


class SandboxPlanAdmissionTest(unittest.TestCase):
    def test_api_credential_must_match_the_admitted_billing_account(self):
        admission = SimpleNamespace(billing_account='billing')
        selected = SimpleNamespace(kind='api_key_env', billing_account='billing', env='KEY')
        other = SimpleNamespace(kind='api_key_env', billing_account='other', env='KEY')
        def fill(env, profile):
            self.assertIs(profile, selected)
            env['KEY'] = 'server-secret'
        with patch('ameesh.accounts.profiles', return_value=[selected, other]), \
             patch('ameesh.accounts.apply_env', side_effect=fill):
            self.assertEqual(sandbox_relay.api_key_for_admission(None, admission), 'server-secret')
        with patch('ameesh.accounts.profiles', return_value=[selected, selected]):
            with self.assertRaises(relay.TokenError):
                sandbox_relay.api_key_for_admission(None, admission)
        with patch('ameesh.accounts.profiles', return_value=[other]):
            with self.assertRaises(relay.TokenError):
                sandbox_relay.api_key_for_admission(None, admission)

    def setUp(self):
        self.token = 'amsb1.' + 'a' * 43
        self.identity = relay.Identity('sandbox:turn', 'host', 'agent', 'owner', 2, turn='turn')
        self.facts = dict(profile_ref='profile', profile_digest='digest',
                          placement_ref='placement', placement_digest='placement-digest',
                          canon_ref='commit',
                          billing_account='billing', responsible='human:owner')
        self.facts['limits'] = dict(model='codex-model', model_source=dict(
            profile_ref='profile', canon_ref='commit'))

    def test_reads_facts_only_after_live_identity_verification(self):
        with patch.object(sandbox_relay, '_identity', return_value=self.identity) as verify:
            admission = sandbox_relay.Tokens(Database([self.facts])).verify_plan_admission(self.token)
        self.assertEqual(admission.identity, self.identity)
        self.assertEqual(admission.billing_account, 'billing')
        self.assertEqual(admission.responsible, 'human:owner')
        self.assertEqual(admission.canon_ref, 'commit')
        verify.assert_called_once()

    def test_missing_or_ambiguous_admission_is_refused(self):
        with patch.object(sandbox_relay, '_identity', return_value=self.identity):
            for facts in ([], [self.facts, self.facts], [dict(self.facts, responsible=None)]):
                with self.subTest(facts=facts), self.assertRaises(relay.TokenError):
                    sandbox_relay.Tokens(Database(facts)).verify_plan_admission(self.token)

    def test_bad_token_never_queries_admission(self):
        with self.assertRaises(relay.TokenError):
            sandbox_relay.Tokens(Database([self.facts])).verify_plan_admission('invalid')

    def test_missing_or_unbound_model_is_refused(self):
        for limits in ({}, {'model': 'codex-model', 'model_source': {'canon_ref': 'other'}}):
            facts = dict(self.facts, limits=limits)
            with self.subTest(limits=limits), patch.object(sandbox_relay, '_identity', return_value=self.identity):
                with self.assertRaises(relay.TokenError):
                    sandbox_relay.Tokens(Database([facts])).verify_plan_admission(self.token)

    def test_policy_is_loaded_at_admitted_commit_and_checks_both_cards(self):
        facts = dict(self.facts)
        facts.pop('limits')
        admission = sandbox_relay.PlanAdmission(identity=self.identity, model='codex-model', **facts)
        agent = SimpleNamespace(fiche=SimpleNamespace(ref='profile', digest='digest'), model='codex-model',
                                sandbox=SimpleNamespace(relay_tiers=['plan', 'api']))
        host = SimpleNamespace(fiche=SimpleNamespace(ref='placement', digest='placement-digest'),
                               policy=SimpleNamespace(sandbox=SimpleNamespace(relay_tiers=['api'])))
        configured = SimpleNamespace(owns=lambda _: True, root='root', is_default=True)
        loaded = SimpleNamespace(readable=True, untrusted=False,
                                 sources=[SimpleNamespace(commit='commit')],
                                 agent=lambda _: agent, host=lambda _: host)
        with patch('ameesh.canon.load_configured', return_value=[configured]), \
             patch('ameesh.canon.load', return_value=loaded) as load, \
             patch('ameesh.canon.card_digest', side_effect=lambda fiche: fiche.digest):
            policy = sandbox_relay.admitted_policy(None, admission)
            self.assertEqual(policy.order, ('api_key',))
            load.assert_called_once_with('root', ref='commit', default=True)
            agent.model = 'other-model'
            with self.assertRaises(relay.TokenError):
                sandbox_relay.admitted_policy(None, admission)
            agent.model = 'codex-model'
            host.fiche.digest = 'changed'
            with self.assertRaises(relay.TokenError):
                sandbox_relay.admitted_policy(None, admission)

    def test_selection_reuses_first_choice_and_refuses_changed_owner(self):
        from ameesh.mediated_relay_policy import Policy
        facts = dict(self.facts)
        facts.pop('limits')
        admission = sandbox_relay.PlanAdmission(identity=self.identity, model='codex-model', **facts)
        policy = Policy('commit', ('plan', 'api_key'), True)

        class SelectionTx:
            selection = []
            responsible = 'human:owner'

            def query(self, sql, args):
                if 'pg_advisory_xact_lock' in sql:
                    return []
                if 'agent_registry' in sql:
                    return [dict(responsible=self.responsible, canon=None)]
                if 'sandbox_relay_selections' in sql:
                    return self.selection
                raise AssertionError(sql)

            def execute(self, sql, args):
                _, tier, account, ref = args
                self.selection = [dict(tier=tier, account_name=account, policy_ref=ref)]

        tx = SelectionTx()
        database = SimpleNamespace(transaction=lambda: contextlib.nullcontext(tx))
        plan = Mock(return_value='owner-seat')
        api = Mock(return_value=True)
        with patch.object(sandbox_relay, '_identity'):
            self.assertEqual(sandbox_relay.select_once(database, admission, policy,
                             select_plan=plan, api_available=api), ('plan', 'owner-seat'))
            self.assertEqual(sandbox_relay.select_once(database, admission, policy,
                             select_plan=plan, api_available=api), ('plan', 'owner-seat'))
            plan.assert_called_once()
            api.assert_not_called()
            tx.responsible = 'human:other'
            with self.assertRaises(relay.TokenError):
                sandbox_relay.select_once(database, admission, policy,
                                          select_plan=plan, api_available=api)
            tx.responsible = 'human:owner'
            tx.selection = []
            self.assertEqual(sandbox_relay.select_once(database, admission, policy,
                             select_plan=lambda *_: None, api_available=api),
                             ('api_key', None))
            api.assert_called_once_with('codex-model')
            tx.selection = []
            with self.assertRaises(relay.TokenError):
                sandbox_relay.select_once(database, admission, policy,
                                          select_plan=lambda *_: None,
                                          api_available=lambda _: False)

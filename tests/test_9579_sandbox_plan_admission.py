# SPDX-License-Identifier: AGPL-3.0-only
import contextlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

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
    def setUp(self):
        self.token = 'amsb1.' + 'a' * 43
        self.identity = relay.Identity('sandbox:turn', 'host', 'agent', 'owner', 2, turn='turn')
        self.facts = dict(profile_ref='profile', profile_digest='digest',
                          placement_ref='placement', placement_digest='placement-digest',
                          canon_ref='commit',
                          billing_account='billing', responsible='human:owner')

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

    def test_policy_is_loaded_at_admitted_commit_and_checks_both_cards(self):
        admission = sandbox_relay.PlanAdmission(identity=self.identity, **self.facts)
        agent = SimpleNamespace(fiche=SimpleNamespace(ref='profile', digest='digest'),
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
            host.fiche.digest = 'changed'
            with self.assertRaises(relay.TokenError):
                sandbox_relay.admitted_policy(None, admission)

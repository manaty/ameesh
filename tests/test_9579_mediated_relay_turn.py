import unittest
from unittest import mock

from ameesh.accounts import Profile
from ameesh.mediated_relay_grants import Grant
from ameesh.mediated_relay_policy import Policy
from ameesh.mediated_relay_turn import codex_provider, prepare


class PrepareTurnTest(unittest.TestCase):
    def test_codex_provider_keeps_turn_bearer_out_of_arguments(self):
        grant = Grant('plan', 'https://relay.example/codex/v1', 'opaque-secret', 123, 'p')
        args, env = codex_provider(grant)
        self.assertNotIn('opaque-secret', repr(args))
        self.assertEqual(env, {'AMEESH_PLAN_RELAY_TOKEN': 'opaque-secret'})
        self.assertIn('model_providers.ameesh_relay.wire_api="responses"', args)
        self.assertIn('model_providers.ameesh_relay.supports_websockets=false', args)
        with self.assertRaises(ValueError):
            codex_provider(Grant('plan', 'http://remote.example/v1', 'opaque', 123, 'p'))
        with self.assertRaises(ValueError):
            codex_provider(Grant('deepseek', 'https://relay.example', 'opaque', 123, 'p'))

    def test_selects_only_responsible_and_reports_name_without_path(self):
        policy = Policy('server', ('plan', 'deepseek'))
        transport = mock.Mock()
        transport.relay_admission.return_value = {'policy': policy, 'responsible': 'human:alice',
                                                   'policy_ref': policy.fingerprint()}
        transport.relay_selection.return_value = Grant('plan', '', 'opaque', 123, policy.fingerprint())
        alice = Profile('codex', 'alice', path='/private/alice', holder='human:alice')
        bob = Profile('codex', 'bob', path='/private/bob', holder='human:bob')
        seen = []
        def pick(profiles):
            seen.extend(profiles)
            return profiles[0]
        result = prepare(transport, run_ref='turn', profiles=[bob, alice], choose_plan=pick,
                         has_deepseek_harness=True, available=lambda tier: True)
        self.assertEqual(seen, [alice])
        self.assertEqual(result.tier, 'plan')
        self.assertEqual(transport.relay_selection.call_args.kwargs,
            {'run_ref': 'turn', 'tier': 'plan', 'account_name': 'alice',
             'responsible': 'human:alice', 'policy_ref': policy.fingerprint()})
        self.assertNotIn('/private/alice', repr(transport.relay_selection.call_args))
        self.assertNotIn('opaque', repr(result))

    def test_no_candidate_or_unavailable_fallback_never_registers(self):
        transport = mock.Mock()
        transport.relay_admission.return_value = {'policy': Policy('p', ('plan', 'deepseek')),
            'responsible': 'human:alice', 'policy_ref': 'p'}
        result = prepare(transport, run_ref='turn', profiles=[Profile('codex', 'bob', holder='human:bob')],
                         choose_plan=lambda items: items[0], has_deepseek_harness=True,
                         available=lambda tier: False)
        self.assertIsNone(result)
        transport.relay_selection.assert_not_called()

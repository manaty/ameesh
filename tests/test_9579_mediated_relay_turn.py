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

    def test_plan_unavailable_falls_back_but_auth_errors_stop(self):
        from ameesh import db
        from ameesh.mediated_executor.contract import PlanUnavailable
        policy = Policy('server', ('plan', 'deepseek'))
        transport = mock.Mock()
        transport.relay_admission.return_value = {'policy': policy, 'responsible': 'human:alice',
                                                   'policy_ref': policy.fingerprint()}
        transport.relay_selection.side_effect = [PlanUnavailable('empty'),
            Grant('deepseek', 'https://relay.example', 'opaque', 123, policy.fingerprint())]
        result = prepare(transport, run_ref='turn', has_deepseek_harness=True,
                         available=lambda tier: True)
        self.assertEqual(result.tier, 'deepseek')
        self.assertEqual([call.kwargs['tier'] for call in transport.relay_selection.call_args_list],
                         ['plan', 'deepseek'])
        self.assertIsNone(transport.relay_selection.call_args_list[0].kwargs['account_name'])
        transport.relay_selection.reset_mock()
        transport.relay_selection.side_effect = db.DbError('invalid token')
        with self.assertRaises(db.DbError):
            prepare(transport, run_ref='turn', has_deepseek_harness=True,
                    available=lambda tier: True)
        self.assertEqual(transport.relay_selection.call_count, 1)

    def test_unavailable_fallback_never_registers(self):
        from ameesh.mediated_executor.contract import PlanUnavailable
        policy = Policy('p', ('plan', 'deepseek'))
        transport = mock.Mock()
        transport.relay_admission.return_value = {'policy': policy,
            'responsible': 'human:alice', 'policy_ref': policy.fingerprint()}
        transport.relay_selection.side_effect = PlanUnavailable('empty')
        self.assertIsNone(prepare(transport, run_ref='turn', has_deepseek_harness=True,
                                  available=lambda tier: False))
        self.assertEqual(transport.relay_selection.call_count, 1)

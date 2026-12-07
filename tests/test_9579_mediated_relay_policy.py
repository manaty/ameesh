# SPDX-License-Identifier: AGPL-3.0-only
import unittest

from ameesh.mediated_relay_policy import Policy, select


class MediatedRelayPolicyTests(unittest.TestCase):
    def test_default_never_selects_paid_fallback(self):
        seen = []
        result = select(Policy("default"), has_deepseek_harness=True,
                        available=lambda tier: seen.append(tier) or tier == "api_key")
        self.assertIsNone(result)
        self.assertEqual(seen, ["plan", "deepseek"])

    def test_explicit_paid_fallback_respects_order_and_harness(self):
        policy = Policy("contoso", ("plan", "deepseek", "api_key"), True)
        for harness, expected in ((True, "deepseek"), (False, "api_key")):
            self.assertEqual(select(policy, has_deepseek_harness=harness,
                                    available=lambda tier: tier != "plan"), expected)
        self.assertEqual(select(policy, has_deepseek_harness=True,
                                available=lambda tier: True), "plan")

    def test_paid_tier_requires_explicit_boolean_authorization(self):
        for value in (False, "yes", 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Policy("contoso", ("api_key",), value)

    def test_unavailable_or_non_boolean_result_fails_closed(self):
        self.assertIsNone(select(Policy("default"), has_deepseek_harness=True,
                                 available=lambda tier: "available"))
        with self.assertRaises(RuntimeError):
            select(Policy("default"), has_deepseek_harness=True,
                   available=lambda tier: (_ for _ in ()).throw(RuntimeError()))

    def test_invalid_configuration_rejected(self):
        for order in ((), ("plan", "plan"), ("other",)):
            with self.subTest(order=order), self.assertRaises(ValueError):
                Policy("contoso", order)

    def test_policy_reference_tracks_configuration(self):
        first = Policy('contoso', ('plan', 'deepseek', 'api_key'), True)
        self.assertEqual(first.fingerprint(), Policy('contoso', first.order, True).fingerprint())
        self.assertNotEqual(first.fingerprint(), Policy('contoso', ('plan', 'deepseek')).fingerprint())


if __name__ == "__main__":
    unittest.main()

class LocalSelectionTest(unittest.TestCase):
    def test_owner_filter_and_ordered_fallback(self):
        from ameesh.accounts import Profile
        from ameesh.mediated_relay_policy import Policy, choose_local
        alice = Profile('codex', 'alice', holder='human:alice')
        bob = Profile('codex', 'bob', holder='human:bob')
        policy = Policy('server', ('plan', 'deepseek', 'api_key'), True)
        seen = []
        def at_cap(profiles):
            seen.extend(profiles)
            return None
        self.assertEqual(choose_local(policy, responsible='human:alice', profiles=[bob, alice],
                          choose_plan=at_cap, has_deepseek_harness=True,
                          available=lambda tier: True), ('deepseek', None))
        self.assertEqual(seen, [alice])
        with self.assertRaises(ValueError):
            choose_local(policy, responsible='human:alice', profiles=[bob, alice],
                         choose_plan=lambda profiles: bob, has_deepseek_harness=True,
                         available=lambda tier: True)
        self.assertEqual(choose_local(Policy('only-plan', ('plan',)), responsible='human:alice',
                          profiles=[bob], choose_plan=lambda profiles: bob,
                          has_deepseek_harness=True, available=lambda tier: True), (None, None))

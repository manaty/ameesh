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
        policy = Policy("ima", ("plan", "deepseek", "api_key"), True)
        for harness, expected in ((True, "deepseek"), (False, "api_key")):
            self.assertEqual(select(policy, has_deepseek_harness=harness,
                                    available=lambda tier: tier != "plan"), expected)
        self.assertEqual(select(policy, has_deepseek_harness=True,
                                available=lambda tier: True), "plan")

    def test_paid_tier_requires_explicit_boolean_authorization(self):
        for value in (False, "yes", 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Policy("ima", ("api_key",), value)

    def test_unavailable_or_non_boolean_result_fails_closed(self):
        self.assertIsNone(select(Policy("default"), has_deepseek_harness=True,
                                 available=lambda tier: "available"))
        with self.assertRaises(RuntimeError):
            select(Policy("default"), has_deepseek_harness=True,
                   available=lambda tier: (_ for _ in ()).throw(RuntimeError()))

    def test_invalid_configuration_rejected(self):
        for order in ((), ("plan", "plan"), ("other",)):
            with self.subTest(order=order), self.assertRaises(ValueError):
                Policy("ima", order)

    def test_policy_reference_tracks_configuration(self):
        first = Policy('ima', ('plan', 'deepseek', 'api_key'), True)
        self.assertEqual(first.fingerprint(), Policy('ima', first.order, True).fingerprint())
        self.assertNotEqual(first.fingerprint(), Policy('ima', ('plan', 'deepseek')).fingerprint())


if __name__ == "__main__":
    unittest.main()

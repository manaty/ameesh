import unittest

from ameesh import accounts


class AccountHolderTest(unittest.TestCase):
    def test_explicit_holder_and_legacy_profile(self):
        profiles = accounts.parse({'codex': [{'name': 'one', 'holder': 'human:alice'},
                                             {'name': 'two'}]})['codex']
        self.assertEqual(profiles[0].holder, 'human:alice')
        self.assertEqual(profiles[1].holder, '')

    def test_invalid_holder_rejected(self):
        for holder in ('alice', 'human:', 'human:alice bob', None, 12):
            with self.subTest(holder=holder), self.assertRaises(accounts.AccountError):
                accounts.parse({'codex': [{'name': 'one', 'holder': holder}]})

class PlanProfileEligibilityTest(unittest.TestCase):
    def test_only_personal_codex_config_for_registry_responsible(self):
        from ameesh.mediated_relay_policy import eligible_plan_profiles
        profiles = [accounts.Profile('codex', 'matching', holder='human:alice'),
                    accounts.Profile('codex', 'missing'),
                    accounts.Profile('codex', 'other', holder='human:bob'),
                    accounts.Profile('codex', 'org', scope='organization', holder='human:alice'),
                    accounts.Profile('codex', 'key', kind='api_key_env', holder='human:alice'),
                    accounts.Profile('claude', 'wrong-harness', holder='human:alice')]
        self.assertEqual([p.name for p in eligible_plan_profiles(profiles, 'human:alice')], ['matching'])
        for invalid in ('', None, 'alice', 'human:'):
            self.assertEqual(eligible_plan_profiles(profiles, invalid), [])


if __name__ == '__main__':
    unittest.main()

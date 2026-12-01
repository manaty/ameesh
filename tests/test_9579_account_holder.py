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


if __name__ == '__main__':
    unittest.main()

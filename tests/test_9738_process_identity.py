# SPDX-License-Identifier: AGPL-3.0-only
import unittest

from ameesh.process_identity import _commit


class ProcessIdentityTest(unittest.TestCase):
    def test_immutable_staging_venv(self):
        self.assertEqual(_commit('/some/venv-abcdef1-1234567', None), 'abcdef1')

    def test_installed_vcs_metadata(self):
        self.assertEqual(_commit('/ordinary/venv',
                                 '{"vcs_info":{"commit_id":"abcdef123456"}}'),
                         'abcdef123456')

    def test_unknown_provenance_is_not_guessed(self):
        for value in (None, 'bad json', '{"vcs_info":{"commit_id":"main"}}'):
            self.assertIsNone(_commit('/ordinary/venv', value))


if __name__ == '__main__':
    unittest.main()

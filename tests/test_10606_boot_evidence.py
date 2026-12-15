# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from unittest import mock

from .test_5325_ci_disque import disque
from ameesh import ci_disk, vm_adapter


class BootEvidenceTest(unittest.TestCase):
    def test_incomplete_ci_enrollment_cannot_supply_a_repository(self):
        target = {'kind': 'ci', 'ci_transition': {'repo': 'manaty/ameesh'}}
        self.assertIsNone(vm_adapter.ci_observation_repo(target))

    def test_collector_requires_the_physical_timestamp_and_valid_identity(self):
        sample = {'boot_id': '01234567-89ab-cdef-0123-456789abcdef',
                  'btime': 100, 'sampled_ts': 200}
        self.assertEqual(ci_disk.boot_evidence(sample, 250), sample)
        for change in ({'sampled_ts': None}, {'sampled_ts': 1000},
                       {'boot_id': 'invalid'}, {'btime': 201}, {'btime': True}):
            with self.subTest(change=change):
                self.assertIsNone(ci_disk.boot_evidence(dict(sample, **change), 250))

    def test_kernel_boot_identity_is_included_in_sample(self):
        boot = '01234567-89ab-cdef-0123-456789abcdef'
        with mock.patch.object(disque.Path, 'read_text', side_effect=[boot, 'cpu 1 2\nbtime 12345\n']):
            self.assertEqual(disque.identite_demarrage(), {'boot_id': boot, 'btime': 12345})

    def test_unreadable_or_invalid_evidence_is_omitted(self):
        for responses in ([OSError('unavailable')], ['invalid'],
                          ['01234567-89ab-cdef-0123-456789abcdef', 'cpu 1\n']):
            with self.subTest(responses=responses), mock.patch.object(
                    disque.Path, 'read_text', side_effect=responses):
                self.assertEqual(disque.identite_demarrage(), {})

# SPDX-License-Identifier: AGPL-3.0-only
"""The adapter admits evidence only from its enrolled CI repository."""
from .support import PgTestCase
from ameesh import storage
from ameesh.storage.postgres.vm_adapter import Queue


class BootStorageTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute('TRUNCATE ci_disk_state')
        self.ci = storage.of(self.db).ci
        self.queue = Queue(self.db)

    def sample(self, repo, host='ci-a', volume='/', sampled=200,
               boot='01234567-89ab-cdef-0123-456789abcdef', boot_time=100):
        self.ci.observe_disk(repo, host=host, volume=volume, run_id=1,
                             sampled_ts=sampled, free_bytes=1, total_bytes=2,
                             boot_id=boot, boot_time=boot_time)

    def test_only_enrolled_repo_and_host_count(self):
        self.sample('other/nexlink')
        self.sample('manaty/ameesh', host='ci-b')
        self.assertIsNone(self.queue.ci_boot_evidence('ci-a', None))
        self.assertIsNone(self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh'))
        self.sample('Manaty/Ameesh')
        row = self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh')
        self.assertEqual(row['sampled_ts'], 200)
        self.assertEqual(row['boot_time'], 100)

    def test_disagreeing_or_missing_volume_identity_is_not_evidence(self):
        self.sample('manaty/ameesh')
        self.sample('manaty/ameesh', volume='/other', boot='different')
        self.assertIsNone(self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh'))
        self.sample('manaty/ameesh', volume='/other', sampled=300, boot=None,
                    boot_time=None)
        self.assertIsNone(self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh'))

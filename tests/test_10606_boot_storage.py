# SPDX-License-Identifier: AGPL-3.0-only
"""The adapter admits evidence only from its enrolled CI repository."""
from .support import PgTestCase
from ameesh import storage
from ameesh.storage.postgres.vm_adapter import Queue
import time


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

    #: Earlier observe_disk writers: before #10606 (boot identity untouched)
    #: and #10606 itself (boot identity without boot_sampled_at, #10613).
    OLDER_WRITERS = (
        "INSERT INTO ci_disk_state AS d (repo, host, volume, run_id, sampled_at, "
        "free_bytes, total_bytes) VALUES (%s, %s, %s, 1, to_timestamp(%s), 1, 2) "
        "ON CONFLICT (repo, host, volume) DO UPDATE SET sampled_at=excluded.sampled_at, "
        "seen_at=now() WHERE d.sampled_at IS NULL OR excluded.sampled_at > d.sampled_at",
        "INSERT INTO ci_disk_state AS d (repo, host, volume, run_id, sampled_at, "
        "free_bytes, total_bytes, boot_id, boot_time) VALUES (%s, %s, %s, 1, "
        "to_timestamp(%s), 1, 2, '01234567-89ab-cdef-0123-456789abcdef', 100) "
        "ON CONFLICT (repo, host, volume) DO UPDATE SET sampled_at=excluded.sampled_at, "
        "boot_id=excluded.boot_id, boot_time=excluded.boot_time, seen_at=now() "
        "WHERE d.sampled_at IS NULL OR excluded.sampled_at > d.sampled_at",
    )

    def older_writer(self, sql, repo, sampled, host='ci-a', volume='/'):
        self.previous_write(sql, (repo, host, volume, sampled), added=('boot_sampled_at',))

    def test_older_writer_sample_carries_no_boot_identity(self):
        for n, sql in enumerate(self.OLDER_WRITERS):
            with self.subTest(writer=n):
                self.db.execute('TRUNCATE ci_disk_state')
                self.sample('manaty/ameesh')
                self.assertEqual(
                    self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh')['sampled_ts'], 200)
                self.older_writer(sql, 'manaty/ameesh', 300)
                self.assertIsNone(self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh'))
                self.sample('manaty/ameesh', sampled=400)
                self.assertEqual(
                    self.queue.ci_boot_evidence('ci-a', 'manaty/ameesh')['sampled_ts'], 400)

    def prepare_gap(self, conflict=False):
        repo = 'manaty/ameesh'
        now = time.time()
        self.queue.observe('ci-a', 'running', 90, repo=repo)
        self.db.execute("UPDATE vm_adapter_observations SET on_since=to_timestamp(%s) "
                        "WHERE host='ci-a'", (now - 3600,))
        self.sample(repo, sampled=now - 1200)
        self.queue.observe('ci-a', 'running', 90, repo=repo)
        if conflict:
            self.sample(repo, volume='/other', sampled=now - 1200, boot='different')
        self.db.execute("UPDATE vm_adapter_observations SET updated_at=clock_timestamp()-interval '200 seconds' "
                        "WHERE host='ci-a'")
        reset = self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts']
        self.assertGreater(reset, now - 10)
        return repo, now, reset

    def test_conflict_at_gap_invalidates_anchor(self):
        repo, _, reset = self.prepare_gap(conflict=True)
        self.sample(repo, sampled=reset + 301)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)

    def test_gap_requires_late_matching_proof(self):
        repo, now, reset = self.prepare_gap()
        # A pre-gap sample on a VM clock four minutes fast cannot restore.
        self.sample(repo, sampled=reset + 240)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)
        self.sample('other/repo', sampled=reset + 301)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)
        self.sample(repo, sampled=reset + 301)
        self.assertAlmostEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'],
                               now - 3600, delta=0.01)

    def test_older_writer_after_gap_cannot_restore(self):
        # #10613: a reboot inside the gap, seen only by an N-1 collector.
        repo, _, reset = self.prepare_gap()
        self.older_writer(self.OLDER_WRITERS[0], repo, reset + 301)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)

    def test_changed_boot_and_conflicting_volumes_keep_reset(self):
        repo, _, reset = self.prepare_gap()
        self.sample(repo, sampled=reset + 301)
        self.sample(repo, volume='/other', sampled=reset + 301, boot='different')
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)
        self.sample(repo, sampled=reset + 302, boot='different')
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)
        self.sample(repo, sampled=reset + 303)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], reset)

    def test_intervening_provider_state_discards_provisional_proof(self):
        repo, _, reset = self.prepare_gap()
        self.queue.observe('ci-a', 'unknown', 90, repo=repo)
        restarted = self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts']
        self.sample(repo, sampled=reset + 301)
        self.assertEqual(self.queue.observe('ci-a', 'running', 90, repo=repo)['on_ts'], restarted)

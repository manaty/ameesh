# SPDX-License-Identifier: AGPL-3.0-only
import unittest

from ameesh import release_progress


class FakeDb:
    def __init__(self, rows=()):
        self.rows = rows
        self.writes = []

    def query(self, sql, args):
        return self.rows

    def execute(self, sql, args):
        self.writes.append((sql, args))


class ReleaseProgressTests(unittest.TestCase):
    def test_unknown_is_not_published_or_unpublished(self):
        self.assertIsNone(release_progress.unpublished(FakeDb(), 'p'))
        self.assertIsNone(release_progress.unpublished(
            FakeDb([{'target_head': 'a' * 40, 'published_head': None}]), 'p'))

    def test_unpublished_compares_target_commits(self):
        db = FakeDb([{'target_head': 'a' * 40, 'published_head': 'a' * 40}])
        self.assertFalse(release_progress.unpublished(db, 'p'))
        db.rows[0]['target_head'] = 'b' * 40
        self.assertTrue(release_progress.unpublished(db, 'p'))

    def test_writers_reject_incomplete_heads(self):
        db = FakeDb()
        for writer in (release_progress.record_target, release_progress.record_published):
            with self.assertRaises(ValueError):
                writer(db, 'p', 'abc')
            writer(db, 'p', 'a' * 40)
        self.assertEqual(len(db.writes), 2)


if __name__ == '__main__':
    unittest.main()

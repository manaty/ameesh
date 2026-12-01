# SPDX-License-Identifier: AGPL-3.0-only
"""Notes on delivered lots and effective merge corrections."""
from ameesh import work
from .support import PgTestCase


class JournalStateTest(PgTestCase):
    def test_delivered_notes_preserve_correction_and_new_merge(self):
        lot = work.add(self.db, title='journal state')['id']
        work.close_merged(self.db, lot, sha='a' * 40, actor='test')
        self.assertEqual(work.get(self.db, lot)['legacy_state'], 'merged')
        for once in (False, True):
            work.note(self.db, lot, 'note ' + str(once), actor='test', once=once)
            self.assertEqual(work.events(self.db, lot)[0]['state'], 'delivered')
        self.assertIsNotNone(work.timeline(self.db, lot)['merged_ts'])
        work.move(self.db, lot, 'build', correct='wrong merge', actor='test')
        self.assertIsNone(work.timeline(self.db, lot)['merged_ts'])
        work.move(self.db, lot, 'qa', actor='test')
        work.move(self.db, lot, 'merged', actor='test')
        self.assertIsNotNone(work.timeline(self.db, lot)['merged_ts'])

    def test_delivered_note_alone_does_not_cancel_merge(self):
        lot = work.add(self.db, title='journal false correction')['id']
        work.close_merged(self.db, lot, sha='b' * 40, actor='test')
        work.note(self.db, lot, 'ordinary note', actor='test')
        self.assertIsNotNone(work.timeline(self.db, lot)['merged_ts'])

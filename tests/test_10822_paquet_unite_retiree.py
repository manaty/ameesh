# SPDX-License-Identifier: AGPL-3.0-only
"""#10822 : une unité retirée d'un paquet rouge n'est plus prête avant sa nouvelle tête."""
import pathlib
import unittest
from unittest import mock

from ameesh import packet_withdrawn as memory
from tests.support import PgTestCase
from tests.test_3807_paquet_auto import paquet_auto

X, Y = 'a' * 40, 'b' * 40


def candidate(source=X, target='main', head=X):
    return dict(work_item=1, source=source, target=target, ready=True, causes=[],
                frozen_sha=head, published_head=head)


def event(source=X, head=X, package='h-20261213-20'):
    return dict(work_item_id=1, created_ts=100,
                note=memory.note(source, head, 'main', package=package))


class WithdrawalSelectionTest(unittest.TestCase):
    def test_same_head_is_withheld_whatever_the_time_or_the_target_base(self):
        rows = [candidate()]
        memory.apply(rows, [event()])
        self.assertFalse(rows[0]['ready'])
        self.assertEqual(rows[0]['causes'][0]['code'], 'withdrawn-red')
        self.assertIn('h-20261213-20', rows[0]['causes'][0]['detail'])
        self.assertIn(X[:12], rows[0]['causes'][0]['detail'])

    def test_new_frozen_head_readmits_the_lot(self):
        rows = [candidate(source=Y, head=Y)]
        memory.apply(rows, [event()])
        self.assertTrue(rows[0]['ready'])

    def test_same_head_with_a_new_remise_source_stays_withheld(self):
        rows = [candidate(source=Y, head=X)]
        memory.apply(rows, [event()])
        self.assertFalse(rows[0]['ready'])

    def test_other_target_and_other_lot_are_not_withheld(self):
        rows = [candidate(target='develop'),
                dict(candidate(), work_item=2)]
        memory.apply(rows, [event()])
        self.assertTrue(all(row['ready'] for row in rows))

    def test_note_names_source_head_target_and_package(self):
        note = memory.note(X, Y, 'origin/main', package='h-x')
        self.assertTrue(note.startswith(memory.PREFIX))
        value = memory.read_note(note)
        self.assertEqual((value['source'], value['head'], value['target'],
                          value['package']), (X, Y, 'main', 'h-x'))

    def test_invalid_or_unrelated_notes_do_not_create_a_hold(self):
        for note in ('not a withdrawal', memory.PREFIX + '[]',
                     memory.PREFIX + 'broken',
                     memory.PREFIX + '{"source":"main","head":"%s","target":"main"}' % X,
                     memory.PREFIX + '{"source":"%s","head":"%s","target":""}' % (X, Y)):
            rows = [candidate()]
            memory.apply(rows, [dict(event(), note=note)])
            self.assertTrue(rows[0]['ready'], note)

    def test_watch_body_lists_the_withdrawal_reason(self):
        from ameesh import packet_watch
        rows = [candidate()]
        memory.apply(rows, [event()])
        watch = packet_watch.ProjectWatch('ameesh', ('composer',))
        text = packet_watch.body(watch, {'label': 'test', 'at': 160},
                                 {'candidates': rows, 'ready': []}, now=160)
        self.assertIn('paquet rouge sur la tête', text)
        self.assertIn(X[:12], text)


class WithdrawalPersistenceTest(unittest.TestCase):
    def test_record_writes_the_retired_head_from_the_candidate_list(self):
        class Connection:
            closed = False

            def close(self):
                self.closed = True

        connection = Connection()
        # Le helper : tête gelée de la liste calculée, source composée.
        with mock.patch('ameesh.db.connect', return_value=connection) as connect, \
                mock.patch('ameesh.config.load', return_value=object()), \
                mock.patch('ameesh.packet_withdrawn.remember') as remember:
            paquet_auto.remember_withdrawals(
                pathlib.Path('.'), [1], payload={
                    'candidates': [{'work_item': 1, 'frozen_sha': Y,
                                    'source': X, 'published_head': Y}]},
                sources={1: X}, target='main', package='h-x', sender='pilote')
        connect.assert_called_once()
        remember.assert_called_once_with(
            connection, 1, X, Y, 'main', package='h-x', actor='pilote')
        self.assertTrue(connection.closed)

    def test_refrozen_unit_records_the_old_source_not_the_new_head(self):
        # #7271 : le lot a été regelé (Y) depuis la composition rouge (X) ;
        # seule l'ancienne source retirée est bloquée, la nouvelle tête passe.
        class Connection:
            def close(self):
                pass

        connection = Connection()
        with mock.patch('ameesh.db.connect', return_value=connection), \
                mock.patch('ameesh.config.load', return_value=object()), \
                mock.patch('ameesh.packet_withdrawn.remember') as remember:
            paquet_auto.remember_withdrawals(
                pathlib.Path('.'), [1], payload={
                    'candidates': [{'work_item': 1, 'frozen_sha': Y,
                                    'source': Y, 'published_head': Y}]},
                sources={1: Y}, target='main', package='h-x', sender='pilote',
                kept_sources={1: X})
        remember.assert_called_once_with(
            connection, 1, X, X, 'main', package='h-x', actor='pilote')
        rows = [candidate(source=Y, head=Y)]
        memory.apply(rows, [dict(work_item_id=1, created_ts=1,
                                 note=memory.note(X, X, 'main'))])
        self.assertTrue(rows[0]['ready'])

    def test_record_failure_stops_the_composition(self):
        class Connection:
            def close(self):
                pass

        connection = Connection()
        with mock.patch('ameesh.db.connect', return_value=connection), \
                mock.patch('ameesh.config.load', return_value=object()), \
                mock.patch('ameesh.packet_withdrawn.remember',
                           side_effect=RuntimeError('offline')):
            with self.assertRaisesRegex(paquet_auto.PaquetAutoError,
                                        'mémoire de retrait #1 non enregistrée'):
                paquet_auto.remember_withdrawals(
                    pathlib.Path('.'), [1], payload={
                        'candidates': [{'work_item': 1, 'frozen_sha': Y,
                                        'source': X}]},
                    sources={1: X}, target='main', package='h-x',
                    sender='pilote')


class WithdrawalDurableTest(PgTestCase):
    def test_durable_remember_then_candidates_apply_refuses_the_head(self):
        from ameesh import storage
        lot = self.db.query(
            "INSERT INTO work_items (title, state) VALUES (%s, 'qa') RETURNING id",
            ('withdrawn unit',))[0]['id']
        memory.remember(self.db, lot, X, X, 'main', package='h-x',
                        actor='composer')
        notes = storage.of(self.db).progress.lot_hold_events([lot], [memory.PATTERN])
        self.assertTrue(any(memory.read_note(row.get('note')) for row in notes),
                        notes)
        entry = dict(candidate(), work_item=lot)
        memory.apply([entry], notes)
        self.assertFalse(entry['ready'])


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#5971 : les tics distincts lisent la mémoire du même lot, pas du porteur."""
import pathlib
import unittest
from unittest import mock

from ameesh import packet_unit_red as memory
from tests.test_3807_paquet_auto import paquet_auto

X, Y = 'a' * 40, 'b' * 40


def candidate(source=X, target='main'):
    return dict(work_item=1, source=source, target=target, ready=True, causes=[])


def event(source=X, stamp=100, tests=('tests.test_bug',)):
    return dict(work_item_id=1, created_ts=stamp, note=memory.note(source, 'main', tests))


class SelectionTest(unittest.TestCase):
    def test_same_head_is_excluded_on_successive_ticks_but_new_head_is_ready(self):
        for now in (101, 160, 100 + memory.EXCLUSION_S - 1):
            rows = [candidate()]
            memory.apply(rows, [event()], now=now)
            self.assertFalse(rows[0]['ready'])
            self.assertEqual(rows[0]['causes'][0]['code'], 'unit-tests-red')
            self.assertIn('tests.test_bug', rows[0]['causes'][0]['detail'])
        rows = [candidate(Y)]
        memory.apply(rows, [event()], now=160)
        self.assertTrue(rows[0]['ready'])

    def test_changed_target_head_readmits_the_same_source_early(self):
        mark = dict(event(), note=memory.note(X, 'main', ['tests.test_bug'], base=X))
        for base, ready in ((X, False), (Y, True)):
            rows = [candidate()]
            memory.apply(rows, [mark], now=160, base=base)
            self.assertEqual(rows[0]['ready'], ready)
        rows = [candidate()]
        memory.apply(rows, [event()], now=160, base=Y)
        self.assertFalse(rows[0]['ready'])  # legacy note: bounded fallback

    def test_new_red_on_new_base_is_excluded_without_rearming_that_base(self):
        b1 = dict(event(stamp=100), note=memory.note(X, 'main', ['tests.b1'], base=X))
        b2 = dict(event(stamp=200), note=memory.note(X, 'main', ['tests.b2'], base=Y))
        repeated = dict(b2, created_ts=300)
        for notes, base, now, ready in (
                ([b1], X, 160, False),
                ([b1], Y, 160, True),
                ([b1, b2], Y, 260, False),
                ([repeated, b1, b2], Y, 200 + memory.EXCLUSION_S, True)):
            rows = [candidate()]
            memory.apply(rows, notes, now=now, base=base)
            self.assertEqual(rows[0]['ready'], ready)
        rows = [candidate()]
        memory.apply(rows, [b1, b2], now=260, base=Y)
        self.assertIn('tests.b2', rows[0]['causes'][0]['detail'])

    def test_exclusion_outlives_a_packet_cycle_longer_than_one_hour(self):
        # Revue #5971 : un porteur ouvert retient la composition suivante ;
        # sa ci-full dure ~1 h, donc la borne d'une heure expirait avant elle.
        rows = [candidate()]
        memory.apply(rows, [event()], now=100 + 3600 + 600)
        self.assertFalse(rows[0]['ready'])
        self.assertGreater(memory.EXCLUSION_S, 3600)

    def test_target_prefixes_name_the_same_branch(self):
        for target in ('origin/main', 'refs/heads/main',
                       'refs/remotes/origin/main'):
            self.assertEqual(memory.normalize_target(target), 'main')
            self.assertEqual(memory.read_note(memory.note(X, target, ['t']))['target'],
                             'main')
        # Note écrite avant la normalisation, comparée à la cible canonique.
        legacy = (memory.PREFIX + '{"source":"%s","target":"origin/main",'
                  '"tests":["tests.test_bug"]}' % X)
        self.assertEqual(memory.read_note(legacy)['target'], 'main')
        for target in ('main', 'origin/main', 'refs/heads/main'):
            rows = [candidate(target=target)]
            memory.apply(rows, [dict(event(), note=legacy)], now=160)
            self.assertFalse(rows[0]['ready'], target)
        self.assertRaises(ValueError, memory.note, X, 'origin/', ['t'])

    def test_exclusion_names_its_expiry_for_the_ready_list_and_watch(self):
        import datetime
        from ameesh import packet_watch
        rows = [candidate()]
        memory.apply(rows, [event()], now=160)
        detail = rows[0]['causes'][0]['detail']
        expiry = datetime.datetime.fromtimestamp(
            100 + memory.EXCLUSION_S, datetime.timezone.utc).strftime('%H:%M UTC')
        self.assertIn(expiry, detail)
        watch = packet_watch.ProjectWatch('ameesh', ('composer',))
        text = packet_watch.body(watch, {'label': 'test', 'at': 160},
                                 {'candidates': rows, 'ready': []}, now=160)
        self.assertIn(detail, text)
        self.assertIn('0 lot(s) prêt(s)', text)

    def test_expiry_is_bounded_and_repeated_reds_cannot_extend_it(self):
        rows = [candidate()]
        memory.apply(rows, [event(stamp=200), event(stamp=100)],
                     now=100 + memory.EXCLUSION_S)
        self.assertTrue(rows[0]['ready'])

    def test_other_target_and_other_lot_are_not_excluded(self):
        rows = [candidate(target='develop'), dict(candidate(), work_item=2)]
        memory.apply(rows, [event()], now=160)
        self.assertTrue(all(row['ready'] for row in rows))

    def test_invalid_or_unrelated_notes_do_not_create_a_hold(self):
        for note in ('not a red', memory.PREFIX + '[]', memory.PREFIX + 'broken',
                     memory.PREFIX + '{"source":"main"}'):
            rows = [candidate()]
            memory.apply(rows, [dict(event(), note=note)], now=160)
            self.assertTrue(rows[0]['ready'])


class PersistenceTest(unittest.TestCase):
    def test_failed_persistence_stops_before_sending_a_removal_notice(self):
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'])
        with mock.patch.object(paquet_auto, 'remember_unit_red',
                               side_effect=paquet_auto.PaquetAutoError('offline')), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            with self.assertRaisesRegex(paquet_auto.PaquetAutoError, 'non mémorisé'):
                paquet_auto.notify_removals(pathlib.Path('.'), 'h-28', [removal],
                    sender='pilot', sources={1:X}, target='main')
        mail.assert_not_called()

    def test_notification_is_sent_only_for_a_new_record(self):
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'], attributed=True)
        with mock.patch.object(paquet_auto, 'remember_unit_red', side_effect=[True, False]) as remember, \
                mock.patch.object(paquet_auto, 'return_unit_red_to_build',
                                  return_value=(True, '')) as move, \
                mock.patch.object(paquet_auto, 'lot_author', return_value='author'), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            for packet in ('h-28', 'h-29'):
                self.assertEqual(paquet_auto.notify_removals(pathlib.Path('.'), packet, [removal],
                    sender='pilot', sources={1:X}, target='main', base=X, log=lambda _: None), [])
        self.assertEqual(remember.call_count, 2)
        self.assertEqual(remember.call_args.kwargs["base"], X)
        # #9944 : le retour en build est tenté même quand la note existait
        # déjà (le lot a pu être revalidé depuis).
        self.assertEqual(move.call_count, 2)
        self.assertEqual(move.call_args.kwargs['tests'], ['tests.test_bug'])
        self.assertEqual(move.call_args.kwargs['source'], X)
        mail.assert_called_once()
        self.assertIn('tests.test_bug', mail.call_args.args[2])
        # #5989 : le courrier lit la borne à sa source, jamais « une heure ».
        self.assertIn(paquet_auto.unit_red_bound_label(), mail.call_args.args[2])
        self.assertNotIn('une heure', mail.call_args.args[2])
        # #9944 : le courrier dit que le lot est repassé en build.
        self.assertIn("Ton lot est en build", mail.call_args.args[2])
        # #10752 : hors cas périmé, la consigne de correction et de regel reste.
        self.assertIn('corrige puis regèle', mail.call_args.args[2])
        self.assertIn('il reviendra à une coupure suivante', mail.call_args.args[2])

    def test_removal_notice_says_when_the_automatic_return_failed(self):
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'], attributed=True)
        with mock.patch.object(paquet_auto, 'remember_unit_red', return_value=True), \
                mock.patch.object(paquet_auto, 'return_unit_red_to_build',
                                  return_value=(False, 'lot en blocked, pas en revue')), \
                mock.patch.object(paquet_auto, 'lot_author', return_value='author'), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            paquet_auto.notify_removals(pathlib.Path('.'), 'h-28', [removal],
                sender='pilot', sources={1:X}, target='main', base=X, log=lambda _: None)
        body = mail.call_args.args[2]
        self.assertIn("Le retour automatique en build n'a pas eu lieu", body)
        self.assertIn('lot en blocked', body)

    def test_removal_notice_on_a_replaced_freeze_keeps_the_lot_in_review(self):
        # #10751 : le retrait de l'ancienne source et sa mémoire restent ; le
        # courrier ne demande aucun geste au pilote, la nouvelle tête est en revue.
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'], attributed=True)
        why = '%s : rouge sur %s, lot regelé sur %s' % (memory.STALE_WHY, X[:12], Y[:12])
        logs = []
        with mock.patch.object(paquet_auto, 'remember_unit_red', return_value=True) as remember, \
                mock.patch.object(paquet_auto, 'return_unit_red_to_build',
                                  return_value=(False, why)), \
                mock.patch.object(paquet_auto, 'lot_author', return_value='author'), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            paquet_auto.notify_removals(pathlib.Path('.'), 'h-28', [removal],
                sender='pilot', sources={1:X}, target='main', base=X, log=logs.append)
        remember.assert_called_once()
        body = mail.call_args.args[2]
        self.assertIn('il reste en revue sur son nouveau gel', body)
        self.assertIn(Y[:12], body)
        self.assertNotIn('le pilote doit déplacer ton lot', body)
        self.assertNotIn("Ton lot est en build", body)
        # #10752 : le préambule ne demande ni correction ni regel superflu.
        self.assertNotIn('corrige puis regèle', body)
        self.assertNotIn('il reviendra à une coupure suivante', body)
        self.assertTrue(any('laissé en revue (#10751)' in line for line in logs), logs)

    def test_uncertain_fallback_never_returns_the_lot_to_build(self):
        # #9944 (verdict bloqué sur faee8d36c) : le repli du rouge propre,
        # construit sans attribution #3801 sûre, retire l'unité pour
        # recomposer mais ne déplace pas le lot : le rouge peut venir d'une
        # autre unité du préfixe.
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'],
                                      attributed=False, proof='')
        with mock.patch.object(paquet_auto, 'remember_unit_red', return_value=True), \
                mock.patch.object(paquet_auto, 'return_unit_red_to_build') as move, \
                mock.patch.object(paquet_auto, 'lot_author', return_value='author'), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            paquet_auto.notify_removals(pathlib.Path('.'), 'h-28', [removal],
                sender='pilot', sources={1:X}, target='main', base=X, log=lambda _: None)
        move.assert_not_called()
        body = mail.call_args.args[2]
        self.assertNotIn("Ton lot est en build", body)
        self.assertIn("Le retour automatique en build n'a pas eu lieu", body)
        self.assertIn('le pilote doit déplacer ton lot', body)
        self.assertIn('attribution #3801 sûre', body)

    def test_prefix_attribution_does_return_the_lot_to_build(self):
        # #9944 : le rouge situé sur les préfixes est bien attribué à l'unité ;
        # son retrait déplace le lot, comme la preuve #3801.
        removal = paquet_auto.Removal(1, tests=['tests.test_bug'],
                                      attributed=True, proof='prefixes',
                                      evidence=['préfixe base+u1 (premier rouge à #1)'])
        with mock.patch.object(paquet_auto, 'remember_unit_red', return_value=True), \
                mock.patch.object(paquet_auto, 'return_unit_red_to_build',
                                  return_value=(True, '')) as move, \
                mock.patch.object(paquet_auto, 'lot_author', return_value='author'), \
                mock.patch.object(paquet_auto, 'send_mail') as mail:
            paquet_auto.notify_removals(pathlib.Path('.'), 'h-28', [removal],
                sender='pilot', sources={1:X}, target='main', base=X, log=lambda _: None)
        move.assert_called_once()
        self.assertIn("Ton lot est en build", mail.call_args.args[2])


from .support import PgTestCase


class DurableMemoryTest(PgTestCase):
    def test_new_base_records_a_new_red_but_does_not_notify_again(self):
        from ameesh import storage
        lot = self.db.query("INSERT INTO work_items (title, state) VALUES (%s, 'qa') RETURNING id",
                            ('new base red',))[0]['id']
        def records():
            return storage.of(self.db).progress.lot_hold_events([lot], [memory.PATTERN])
        def ready(base, now):
            row = dict(candidate(), work_item=lot)
            memory.apply([row], records(), base=base, now=now)
            return row['ready']
        self.assertTrue(memory.remember(self.db, lot, X, 'main', ['tests.b1'], base=X))
        now = records()[0]['created_ts'] + 1
        self.assertFalse(ready(X, now))
        self.assertTrue(ready(Y, now))
        self.assertFalse(memory.remember(self.db, lot, X, 'main', ['tests.b2'], base=Y))
        self.assertFalse(ready(Y, now))
        self.assertFalse(memory.remember(self.db, lot, X, 'main', ['tests.repeated'], base=Y))
        notes = [memory.read_note(row['note']) for row in records()]
        self.assertEqual(len(notes), 2)
        self.assertEqual({row['base'] for row in notes}, {X, Y})
        expiry = max(row['created_ts'] for row in records()) + memory.EXCLUSION_S
        self.assertTrue(ready(Y, expiry))

    def test_prefixed_target_does_not_create_a_second_note(self):
        from ameesh import storage
        lot = self.db.query("INSERT INTO work_items (title, state) VALUES (%s, 'qa') RETURNING id",
                            ('prefixed target',))[0]['id']
        self.assertTrue(memory.remember(self.db, lot, X, 'origin/main', ['tests.b1']))
        self.assertFalse(memory.remember(self.db, lot, X, 'main', ['tests.b2']))
        marks = storage.of(self.db).progress.lot_hold_events([lot], [memory.PATTERN])
        self.assertEqual(len(marks), 1)
        self.assertEqual(memory.read_note(marks[0]['note'])['target'], 'main')
        entry = dict(candidate(), work_item=lot)
        memory.apply([entry], marks, now=marks[0]['created_ts'] + 60)
        self.assertFalse(entry['ready'])

    def test_record_survives_another_reader_and_more_than_a_hundred_events(self):
        from ameesh import storage
        lot = self.db.query("INSERT INTO work_items (title, state) VALUES (%s, 'qa') RETURNING id",
                            ('unit red memory',))[0]['id']
        self.assertTrue(memory.remember(self.db, lot, X, 'main', ['tests.test_bug'], actor='composer'))
        # Le journal affiché par work show est tronqué à cent événements.
        self.db.execute("INSERT INTO work_item_events (work_item_id, state, note, actor) "
                        "SELECT %s, 'qa', 'later note', 'composer' FROM generate_series(1,101)", (lot,))
        self.assertFalse(memory.remember(self.db, lot, X, 'main', ['tests.test_other'], actor='composer'))
        rows = storage.of(self.db).progress.lot_hold_events([lot], [memory.PATTERN])
        marks = [row for row in rows if memory.read_note(row.get('note'))]
        self.assertEqual(len(marks), 1)
        self.assertEqual(memory.read_note(marks[0]['note'])['tests'], ['tests.test_bug'])
        entry = dict(candidate(), work_item=lot)
        memory.apply([entry], rows, now=marks[0]['created_ts'] + 60)
        self.assertFalse(entry['ready'])
        self.assertTrue(memory.remember(self.db, lot, Y, 'main', ['tests.test_other'], actor='composer'))


class ReturnToBuildTest(PgTestCase):
    """#9944 : le rouge d'unité attribué au lot seul le renvoie en build."""

    def _lot(self, state: str) -> int:
        return self.db.query(
            "INSERT INTO work_items (title, state) VALUES (%s, %s) RETURNING id",
            ('unité rouge', state))[0]['id']

    def _return(self, lot: int, **kwargs):
        return memory.return_to_build(
            self.db, lot, tests=['tests.test_bug'], source=X, target='origin/main',
            base=Y, package='h-20261207-01',
            reason="la lecture #3801 désigne l'unité", **kwargs)

    def test_validated_lot_returns_to_build_with_its_cause(self):
        from ameesh import work
        lot = self._lot('validated')
        ok, why = self._return(lot)
        self.assertTrue(ok, why)
        item = work.get(self.db, lot)
        self.assertEqual(item['state'], 'build')
        self.assertEqual(int(item['loops']), 0)
        event = work.events(self.db, lot)[0]
        self.assertTrue(event['note'].startswith(memory.RETURN_PREFIX))
        for fragment in ('tests.test_bug', 'source ' + X,
                         'cible main@' + Y[:12], 'paquet h-20261207-01',
                         "la lecture #3801 désigne l'unité",
                         'retour en build automatique', 'corrige puis regèle'):
            self.assertIn(fragment, event['note'])
        self.assertEqual(event['actor'], 'ameesh')

    def test_qa_lot_returns_to_build_without_consuming_a_loop(self):
        from ameesh import work
        lot = self._lot('qa')
        self.assertTrue(self._return(lot)[0])
        item = work.get(self.db, lot)
        self.assertEqual((item['state'], int(item['loops'])), ('build', 0))

    def test_repeated_return_is_a_noop(self):
        from ameesh import work
        lot = self._lot('validated')
        self.assertTrue(self._return(lot)[0])
        count = len(work.events(self.db, lot))
        self.assertEqual(self._return(lot), (True, ''))
        self.assertEqual(len(work.events(self.db, lot)), count)

    def test_lot_outside_review_is_left_intact(self):
        from ameesh import work
        lot = self._lot('blocked')
        self.assertEqual(self._return(lot), (False, 'lot en blocked, pas en revue'))
        self.assertEqual(work.get(self.db, lot)['state'], 'blocked')

    def test_unknown_lot_is_reported(self):
        self.assertEqual(memory.return_to_build(self.db, 999999),
                         (False, 'lot introuvable'))

    def test_refused_move_is_reported_and_never_raised(self):
        from ameesh import work
        lot = self._lot('validated')
        with mock.patch.object(work, 'move',
                               side_effect=work.WorkError('transition refusée')):
            self.assertEqual(self._return(lot), (False, 'transition refusée'))
        self.assertEqual(work.get(self.db, lot)['state'], 'validated')

    def _freeze(self, lot: int, sha: str, db=None) -> None:
        (db or self.db).execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor)"
            " VALUES (%s, 'frozen', %s, 'auteur')", (lot, sha))

    def test_red_on_the_current_freeze_returns_to_build(self):
        # #10751 : source = gel courant, le retour de #9944 est inchangé.
        from ameesh import work
        lot = self._lot('validated')
        self._freeze(lot, X)
        self.assertEqual(self._return(lot), (True, ''))
        item = work.get(self.db, lot)
        self.assertEqual((item['state'], int(item['loops'])), ('build', 0))

    def test_late_red_on_a_replaced_freeze_leaves_the_new_head_in_review(self):
        # #10748 : auto-regel X → Y, puis le rouge de X arrive. Y reste validé,
        # le cas est consigné sans boucle, et le motif le dit au composeur.
        from ameesh import work
        lot = self._lot('validated')
        self._freeze(lot, X)
        self._freeze(lot, Y)
        before = len(work.events(self.db, lot))
        ok, why = self._return(lot)
        self.assertFalse(ok)
        self.assertTrue(why.startswith(memory.STALE_WHY), why)
        self.assertIn(X[:12], why)
        self.assertIn(Y[:12], why)
        item = work.get(self.db, lot)
        self.assertEqual((item['state'], int(item['loops'])), ('validated', 0))
        events = work.events(self.db, lot)
        self.assertEqual(len(events), before + 1)
        self.assertTrue(events[0]['note'].startswith(memory.STALE_PREFIX))
        self.assertIn(X, events[0]['note'])
        self.assertIn(Y, events[0]['note'])
        self.assertEqual(events[0]['state'], 'validated')
        # Un second rouge tardif de la même source n'écrit pas deux fois.
        self.assertFalse(self._return(lot)[0])
        self.assertEqual(len(work.events(self.db, lot)), before + 1)

    def test_regel_committed_while_waiting_for_the_lock_wins(self):
        # #10751 : un gel Y qui tient la ligne pendant le retour (même verrou
        # que `add_milestone`) est lu après son commit : pas de retour en build.
        import threading
        import time as clock
        from ameesh import db as D, work
        lot = self._lot('validated')
        self._freeze(lot, X)
        holder = D.connect(self.cfg)
        result, errors = [], []

        def run():
            db = D.connect(self.cfg)
            try:
                result.append(memory.return_to_build(
                    db, lot, tests=['tests.test_bug'], source=X, target='main'))
            except Exception as exc:  # noqa: BLE001 - le témoin juge l'échec
                errors.append(exc)
            finally:
                db.close()

        try:
            with holder.transaction() as tx:
                tx.query("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE", (lot,))
                self._freeze(lot, Y, db=tx)
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                deadline = clock.monotonic() + 10
                while clock.monotonic() < deadline:
                    waiting = self.db.query(
                        "SELECT count(*) AS n FROM pg_stat_activity"
                        " WHERE wait_event_type = 'Lock' AND datname = current_database()")
                    if waiting[0]['n']:
                        break
                    clock.sleep(0.02)
                else:
                    self.fail('le retour n’a pas attendu le verrou du gel')
                self.assertEqual(result, [])
        finally:
            holder.close()
        thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0][0])
        self.assertTrue(result[0][1].startswith(memory.STALE_WHY))
        self.assertEqual(work.get(self.db, lot)['state'], 'validated')

    def test_composer_wrapper_passes_the_cause_to_the_library(self):
        # Le wrapper du composeur ouvre sa connexion et transmet la cause, les
        # tests et la cible au geste de la bibliothèque.
        with mock.patch('ameesh.db.connect', return_value=mock.MagicMock()), \
                mock.patch('ameesh.packet_unit_red.return_to_build',
                           return_value=(True, '')) as moved:
            self.assertEqual(
                paquet_auto.return_unit_red_to_build(
                    pathlib.Path('.'), 123, tests=['tests.test_bug'], source=X,
                    target='main', base=Y, name='h-20261207-01',
                    reason='cause'),
                (True, ''))
        self.assertEqual(moved.call_args.args[1], 123)
        self.assertEqual(moved.call_args.kwargs['tests'], ['tests.test_bug'])
        self.assertEqual(moved.call_args.kwargs['source'], X)
        self.assertEqual(moved.call_args.kwargs['target'], 'main')
        self.assertEqual(moved.call_args.kwargs['base'], Y)
        self.assertEqual(moved.call_args.kwargs['package'], 'h-20261207-01')
        self.assertEqual(moved.call_args.kwargs['reason'], 'cause')

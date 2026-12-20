# SPDX-License-Identifier: AGPL-3.0-only
"""#711: target-only floors, atomic slots, legacy coexistence and lifecycle."""
from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from unittest import mock

from ameesh import fire, packet_guard, migration_reservations as reservations, migrations, storage, work
from ameesh.db import DbError
from ameesh.storage.postgres import work as pg_work

from .support import PgTestCase, scaled
from .test_l122_numeros_de_migration import _commit, _depot, _git, NEXLINK


class ScopedReservationsTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.repo = _depot(os.path.join(self.tmp, 'repo'), 'manaty/nexlink', NEXLINK.directory,
                           ['375_base.sql', '376_base.sql'], {'unrelated': ['9000_future.sql']})
        # #2620 : le numéro exact lit la cible du lot ; ce dépôt n'a que
        # `develop` (pas d'`origin/HEAD`), la cible est déclarée comme sur un
        # clone réel de nexlink.
        _git(self.repo, 'config', 'ameesh.target', 'develop')
        # #7795 : la disposition du dépôt se lit à la configuration de l'hôte.
        self.cfg = dataclasses.replace(self.cfg, radar={"projects": {"nexlink": {
            "repo": self.repo, "github": "manaty/nexlink",
            "migrations": NEXLINK.directory}}})
        self.db.cfg = self.cfg
        self.sha = reservations._git(self.repo, 'rev-parse', 'HEAD')
        self.a = self.lot('a')
        self.b = self.lot('b')

    def lot(self, name, app='nexlink'):
        if app is None:
            # Historical nullable app, before the current registry contract.
            self.db.execute('ALTER TABLE work_items ALTER COLUMN app DROP NOT NULL')
            def restore():
                self.db.execute("UPDATE work_items SET app = '' WHERE app IS NULL")
                self.db.execute('ALTER TABLE work_items ALTER COLUMN app SET NOT NULL')
            self.addCleanup(restore)
        return work.add(self.db, title=name, issue_ref='manaty/nexlink#1', app=app, actor='mesh-design')

    def reserve(self, lot=None, slots=('schema',), **kw):
        return reservations.update(self.db, (lot or self.a)['id'], list(slots), repo=self.repo,
                                   target_branch=kw.pop('target_branch', 'develop'),
                                   target_sha=kw.pop('target_sha', self.sha), actor='dev', **kw)

    def advance(self, *names):
        _commit(self.repo, NEXLINK.directory, *names)
        self.sha = reservations._git(self.repo, 'rev-parse', 'HEAD')
        return self.sha

    def move(self, item_id, state):
        return storage.of(self.db).work.move(
            item_id, state, current=work.get(self.db, item_id)['state'], loops=0,
            note='move to %s' % state, actor='dev')

    def test_target_only_floor_multi_slot_json_and_idempotence(self):
        first = self.reserve(slots=('schema', 'backfill'))
        self.assertEqual([row['number'] for row in first], [377, 378])
        self.assertEqual(first, self.reserve(slots=('schema', 'backfill')))
        self.assertEqual(set(first[0]), {'lot', 'slot', 'id', 'number', 'project', 'target', 'targetSha', 'status'})
        self.assertEqual(first[0]['target'], {'repo': 'github.com/manaty/nexlink', 'branch': 'develop'})
        self.assertEqual(first[0]['targetSha'], self.sha)
        self.assertEqual(self.reserve(self.b)[0]['number'], 379)
        self.assertEqual(self.reserve(self.lot('other', 'other'))[0]['number'], 380)
        self.assertEqual(work.get(self.db, self.a['id'])['migration'], None)
        self.assertIsInstance(first[0]['id'], int)

    def test_normalized_source_and_branch_share_allocator(self):
        _git(self.repo, 'remote', 'set-url', 'origin', 'https://github.com/MANATY/NEXLINK.git')
        self.assertEqual(self.reserve(target_branch='origin/develop')[0]['number'], 377)
        self.assertEqual(self.reserve(self.b, target_branch='refs/heads/develop')[0]['number'], 378)
        _git(self.repo, 'checkout', '-qb', 'release')
        self.assertEqual(self.reserve(self.b, slots=('release',), target_branch='release')[0]['number'], 377)
        # #879 : un clone par un autre port du même dépôt reste le même espace
        # d'allocation que la projection legacy (`github.com/<slug>`) : sans
        # cela, le même numéro se réserve deux fois.
        _git(self.repo, 'remote', 'set-url', 'origin', 'ssh://git@github.com:2222/MANATY/NEXLINK.git')
        port = self.reserve(self.lot('port'))[0]
        self.assertEqual(port['target']['repo'], 'github.com/manaty/nexlink')
        self.assertEqual(port['number'], 379)

    def test_legacy_reservations_and_new_slots_use_one_allocator(self):
        work.set_branch(self.db, self.b['id'], 'agent/b', target='origin/develop', actor='dev')
        legacy = work.reserve_migration(self.db, self.b['id'], 400, repo=self.repo, actor='dev')
        self.assertEqual(legacy['migration'], 400)
        self.assertEqual(self.reserve()[0]['number'], 401)
        default = reservations.listing(self.db, self.b['id'])[0]
        self.assertEqual((default['slot'], default['number'], default['target']['branch']), ('default', 400, 'develop'))
        work.reserve_migration(self.db, self.b['id'], release=True)
        self.assertEqual(reservations.listing(self.db, self.b['id'])[0]['status'], 'released')
        # #10900 : le prochain libre legacy lit la cible du lot et ses
        # réservations actives, comme la porte migration-gap ; la branche
        # `unrelated` et son créneau 9001 ne comptent plus.
        high = self.reserve(self.lot('high'), slots=('high',), target_branch='unrelated',
                            target_sha=reservations._git(self.repo, 'rev-parse', 'unrelated'))[0]
        self.assertEqual(high['number'], 9001)
        self.assertEqual(work.reserve_migration(self.db, self.lot('legacy')['id'], repo=self.repo)['migration'], 377)

    def test_upgrade_backfills_legacy_records_and_replays_additively(self):
        work.set_branch(self.db, self.a['id'], 'agent/a', target='refs/heads/develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        work.reserve_migration(self.db, self.b['id'], 401, repo=self.repo)
        work.close(self.db, self.b['id'], abandoned=True, actor='dev')
        # Depuis #956, la clôture libère la réservation legacy : on rétablit
        # l'état d'avant #956 (un lot terminal garde son numéro, le
        # déclencheur lui rend son dépôt) — c'est cet héritage que la
        # migration projette en « released ».
        self.db.execute('UPDATE work_items SET migration = 401 WHERE id = %d' % self.b['id'])
        self.db.execute('TRUNCATE work_migration_reservations RESTART IDENTITY')
        migration = next(m for m in migrations.discover() if m.name == 'migration_reservation_slots')
        self.assertEqual(migrations.non_additive(migration), [])
        self.db.script(migration.sql)
        first = reservations.listing(self.db, self.a['id'])
        self.assertEqual(first[0]['status'], 'reserved')
        self.assertEqual(first[0]['target'], {'repo': 'github.com/manaty/nexlink', 'branch': 'develop'})
        self.assertIsNone(first[0]['targetSha'])
        self.assertEqual(reservations.listing(self.db, self.b['id'])[0]['status'], 'released')
        self.db.script(migration.sql)
        self.assertEqual(reservations.listing(self.db, self.a['id']), first)

    def test_unique_index_blocks_legacy_explicit_collision(self):
        work.set_branch(self.db, self.b['id'], 'agent/b', target='develop', actor='dev')
        self.reserve()
        # #2481 : la collision est rendue lisible, avec le lot tenant.
        with self.assertRaises(work.WorkError) as refused:
            work.reserve_migration(self.db, self.b['id'], 377, repo=self.repo)
        self.assertIn("lot #%d" % self.a['id'], str(refused.exception))
        self.assertIsNone(work.get(self.db, self.b['id'])['migration'])

    def test_target_advance_preserves_other_lots_and_requalifies_slots(self):
        old = self.reserve(slots=('schema', 'backfill'))
        self.reserve(self.b)
        self.advance('380_other.sql')
        with self.assertRaisesRegex(work.WorkError, 'advanced'):
            self.reserve(target_sha=old[0]['targetSha'])
        refreshed = self.reserve(slots=('schema', 'backfill'))
        self.assertEqual([r['number'] for r in refreshed], [381, 382])
        self.assertEqual([r['id'] for r in refreshed], [r['id'] for r in old])
        self.assertEqual(reservations.listing(self.db, self.b['id'])[0]['status'], 'reserved')
        self.assertEqual(self.reserve(self.b)[0]['number'], 383)

    def test_unmerged_ancestors_keep_their_numbers_after_target_advance(self):
        a = self.reserve()[0]
        b = self.reserve(self.b)[0]
        self.advance('100_unrelated.sql')
        c = self.reserve(self.lot('c'))[0]
        self.assertEqual(c['number'], 379)
        self.assertEqual(reservations.listing(self.db, self.a['id']), [a])
        self.assertEqual(reservations.listing(self.db, self.b['id']), [b])
        work.close(self.db, self.a['id'], abandoned=True, actor='dev')
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'released')

    def test_legacy_release_preserves_named_slot_identity(self):
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 509, repo=self.repo)
        named = self.reserve(slots=('pending-decisions',))[0]
        self.assertEqual(named['number'], 510)
        work.reserve_migration(self.db, self.a['id'], 509, release=True, repo=self.repo)
        rows = {r['slot']: r for r in reservations.listing(self.db, self.a['id'])}
        self.assertEqual(rows['default']['status'], 'released')
        self.assertEqual(rows['default']['number'], 509)
        self.assertEqual(rows['pending-decisions'], named)
        self.assertIsNone(work.get(self.db, self.a['id'])['migration'])
        with self.assertRaisesRegex(work.WorkError, 'require --slot'):
            work.reserve_migration(self.db, self.a['id'], 511, repo=self.repo)
        self.assertEqual(reservations.listing(self.db, self.a['id']),
                         sorted(rows.values(), key=lambda r: (r['number'], r['slot'])))

    def test_named_slot_with_legacy_shaped_name_is_not_promoted(self):
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 509, repo=self.repo)
        named = self.reserve(slots=('legacy-510',))[0]
        work.reserve_migration(self.db, self.a['id'], 509, release=True, repo=self.repo)
        rows = {r['slot']: r for r in reservations.listing(self.db, self.a['id'])}
        self.assertEqual(rows['legacy-510'], named)
        self.assertIsNone(work.get(self.db, self.a['id'])['migration'])

    def test_coverage_requires_active_reservation_of_this_lot_and_target(self):
        self.reserve()
        self.reserve(self.b)
        def missing(lot, numbers, branch='develop'):
            return reservations.uncovered(self.db, lot['id'], numbers,
                                          repository='manaty/nexlink', target_branch=branch)
        self.assertEqual(missing(self.a, [377, 378, 400]), [378, 400])
        self.assertEqual(missing(self.a, [377], 'other'), [377])
        self.reserve(action='release')
        self.assertEqual(missing(self.a, [377]), [377])
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        self.assertEqual(missing(self.a, [400]), [])

    def test_named_reservation_retries_a_deadlock(self):
        from ameesh.storage.postgres.migration_reservations import MigrationReservations
        real = MigrationReservations.lock_target
        calls = []
        def lock(api, repo, branch):
            calls.append(1)
            if len(calls) == 1:
                raise DbError('deadlock detected', sqlstate='40P01')
            return real(api, repo, branch)
        with mock.patch.object(MigrationReservations, 'lock_target', lock):
            row = self.reserve()[0]
        self.assertEqual(row['number'], 377)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(len(reservations.listing(self.db, self.a['id'])), 1)

    def test_landed_requires_numbers_in_descendant_target_and_keeps_history(self):
        first = self.reserve(slots=('schema', 'backfill'))
        with self.assertRaisesRegex(work.WorkError, 'absent'):
            self.reserve(slots=('schema', 'backfill'), action='landed')
        self.advance('377_schema.sql', '378_backfill.sql')
        landed = self.reserve(slots=('schema', 'backfill'), action='landed',
                              reservation_ids=[r['id'] for r in first])
        self.assertEqual([r['status'] for r in landed], ['landed', 'landed'])
        self.assertEqual(landed, self.reserve(slots=('schema', 'backfill'), action='landed'))
        self.assertEqual(self.reserve(self.b)[0]['number'], 379)
        with self.assertRaisesRegex(work.WorkError, 'landed'):
            self.reserve(slots=('schema', 'backfill'), action='release', target_sha=first[0]['targetSha'])
        with self.assertRaisesRegex(work.WorkError, 'landed'):
            self.reserve(slots=('schema', 'backfill'))

    def test_release_and_rereserve_then_finished_lot(self):
        first = self.reserve()[0]
        with self.assertRaisesRegex(work.WorkError, 'id does not match'):
            self.reserve(action='release', reservation_ids=[first['id'] + 1])
        self.assertEqual(self.reserve(action='release')[0]['status'], 'released')
        self.assertEqual(self.reserve(action='release')[0]['status'], 'released')
        self.assertEqual(self.reserve()[0]['number'], first['number'])
        work.close(self.db, self.a['id'], abandoned=True, note='done', actor='dev')
        with self.assertRaisesRegex(work.WorkError, 'finished'):
            self.reserve(slots=('new',))
        # Explicit cleanup remains possible after closing the lot.
        self.assertEqual(self.reserve(action='release')[0]['status'], 'released')

    def test_batch_rejections_and_exhaustion_are_atomic(self):
        self.reserve(slots=('one',))
        before = reservations.listing(self.db, self.a['id'])
        for slots in [('one', 'two'), ('x', 'x'), ('default',), ('invalid space',)]:
            with self.assertRaises(work.WorkError):
                self.reserve(slots=slots)
            self.assertEqual(reservations.listing(self.db, self.a['id']), before)
        self.advance('9998_end.sql')
        with self.assertRaisesRegex(work.WorkError, 'exhausted'):
            self.reserve(self.b, slots=('one', 'two'))
        self.assertEqual(reservations.listing(self.db, self.a['id']), before)
        self.assertEqual(reservations.listing(self.db, self.b['id']), [])

    def test_batch_database_failure_rolls_back_records_and_journal(self):
        events = len(work.events(self.db, self.a['id']))
        self.db.script("""CREATE FUNCTION reject_second_slot() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.slot = 'fail' THEN RAISE EXCEPTION 'injected failure'; END IF; RETURN NEW; END $$;
            CREATE TRIGGER reject_second BEFORE INSERT ON work_migration_reservations
            FOR EACH ROW EXECUTE FUNCTION reject_second_slot();""")
        with self.assertRaises(DbError):
            self.reserve(slots=('ok', 'fail'))
        self.assertEqual(reservations.listing(self.db, self.a['id']), [])
        self.assertEqual(len(work.events(self.db, self.a['id'])), events)

    def test_target_moves_during_transaction_rolls_back(self):
        actual = reservations._tip
        calls = []
        def moving(repo, branch):
            calls.append(1)
            return actual(repo, branch) if len(calls) == 1 else 'f' * 40
        with mock.patch.object(reservations, '_tip', side_effect=moving):
            with self.assertRaisesRegex(work.WorkError, 'during reservation'):
                self.reserve(slots=('one', 'two'))
        self.assertEqual(reservations.listing(self.db, self.a['id']), [])

    def test_concurrent_batches_are_disjoint_and_contiguous(self):
        self.db.execute('UPDATE work_items SET app = %s WHERE id = %s', ('other', self.b['id']))
        barrier = threading.Barrier(2)
        results, errors = [], []
        def allocate(lot):
            conn = self.connect()
            try:
                barrier.wait(timeout=10)
                results.append(reservations.update(conn, lot['id'], ['one', 'two'], repo=self.repo,
                                                   target_branch='develop', target_sha=self.sha, actor='dev'))
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()
        threads = [threading.Thread(target=allocate, args=(lot,)) for lot in (self.a, self.b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sorted([r['number'] for r in batch] for batch in results), [[377, 378], [379, 380]])

    def test_legacy_null_target_and_project_protect_named_allocator(self):
        legacy = self.lot('legacy unknown project', None)
        work.reserve_migration(self.db, legacy['id'], 377, repo=self.repo)
        self.assertEqual(self.reserve()[0]['number'], 378)
        work.set_branch(self.db, legacy['id'], 'agent/legacy', target='develop', actor='dev')
        self.db.execute('UPDATE work_items SET app = %s WHERE id = %s', ('nexlink', legacy['id']))
        self.assertEqual(reservations.listing(self.db, legacy['id'])[0]['number'], 377)

    def test_upgrade_null_target_and_project_reservations_protect_named_allocator(self):
        legacy = self.lot('legacy without project', None)
        work.reserve_migration(self.db, legacy['id'], 377, repo=self.repo)
        self.db.execute('TRUNCATE work_migration_reservations RESTART IDENTITY')
        migration = next(m for m in migrations.discover() if m.name == 'migration_reservation_slots')
        self.db.script(migration.sql)
        self.assertEqual(self.reserve()[0]['number'], 378)

    def test_unknown_legacy_target_cannot_take_named_number(self):
        self.reserve()
        legacy = self.lot('legacy without project', None)
        # #2481 : la collision de créneau est maintenant rendue lisible par
        # `work.reserve_migration` (lot tenant nommé), comme l'index scalaire.
        with self.assertRaises(work.WorkError) as refused_by_name:
            work.reserve_migration(self.db, legacy['id'], 377, repo=self.repo)
        self.assertIn("lot #%d" % self.a['id'], str(refused_by_name.exception))
        self.assertIsNone(work.get(self.db, legacy['id'])['migration'])
        # A pre-0419 client writes the old projection without a repo lock.
        # The compatibility guard still refuses the duplicate atomically.
        with self.assertRaises(DbError) as refused:
            self.db.execute('UPDATE work_items SET migration = 377 WHERE id = %s', (legacy['id'],))
        self.assertEqual(refused.exception.sqlstate, '23505')
        self.assertEqual(refused.exception.constraint, 'work_migration_reservations_active_idx')
        self.assertIsNone(work.get(self.db, legacy['id'])['migration'])

    def test_reservation_after_landing_recognizes_arrival_before_explicit_landed(self):
        self.reserve()
        self.advance('377_schema.sql')
        self.assertEqual(self.reserve(self.b)[0]['number'], 378)
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')
        self.assertEqual(self.reserve(action='landed')[0]['status'], 'landed')

    def test_stale_clone_never_releases_newer_reservation(self):
        old = self.sha
        newer = self.advance('376_more.sql')
        first = self.reserve()[0]
        _git(self.repo, 'update-ref', 'refs/heads/develop', old)
        self.sha = old
        self.assertEqual(self.reserve(self.b)[0]['number'], 378)
        self.assertEqual(reservations.listing(self.db, self.a['id']), [first])
        with self.assertRaisesRegex(work.WorkError, 'descend'):
            self.reserve()
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['targetSha'], newer)

    def test_reservation_and_landed_race_share_one_lifecycle(self):
        self.reserve()
        self.advance('377_schema.sql')
        barrier = threading.Barrier(2)
        results, errors = [], []
        def run(lot, action):
            conn = self.connect()
            try:
                barrier.wait(timeout=10)
                results.append(reservations.update(conn, lot['id'], ['schema'], repo=self.repo,
                                                   target_branch='develop', target_sha=self.sha,
                                                   action=action, actor='dev'))
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()
        threads = [threading.Thread(target=run, args=(self.a, 'landed')),
                   threading.Thread(target=run, args=(self.b, 'reserve'))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')
        self.assertEqual(reservations.listing(self.db, self.b['id'])[0]['number'], 378)

    def test_named_and_unknown_legacy_reservations_serialize_before_lot_rows(self):
        _git(self.repo, 'branch', '-D', 'unrelated')
        barrier = threading.Barrier(2)
        results, errors = [], []
        def run(named):
            conn = self.connect()
            try:
                barrier.wait(timeout=10)
                if named:
                    number = reservations.update(conn, self.a['id'], ['schema'], repo=self.repo,
                                                 target_branch='develop', target_sha=self.sha, actor='dev')[0]['number']
                else:
                    number = work.reserve_migration(conn, self.b['id'], repo=self.repo)['migration']
                results.append(number)
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()
        threads = [threading.Thread(target=run, args=(named,)) for named in (True, False)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [377, 378])

    def _legacy_writer_concurrent_with_named(self, operation):
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        errors, results, pid = [], [], []
        ready = threading.Event()

        def write():
            conn = self.connect()
            try:
                with conn.transaction() as tx:
                    tx.execute("SET LOCAL lock_timeout = '5s'")
                    pid.append(tx.query('SELECT pg_backend_pid() AS pid')[0]['pid'])
                    ready.set()
                    results.append(operation(storage.of(tx).work))
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        # Connection 1 holds the named allocator's repository lock. Connection
        # 2 must wait there BEFORE locking the lot, so connection 1 can reserve
        # a named slot on that lot without a cycle (or either caller retrying).
        thread = threading.Thread(target=write)
        try:
            with self.db.transaction() as tx:
                tx.execute("SET LOCAL lock_timeout = '5s'")
                storage.of(tx).migration_reservations.lock_target('github.com/manaty/nexlink', 'develop')
                thread.start()
                self.assertTrue(ready.wait(timeout=5))
                deadline = time.monotonic() + 5
                while not tx.query("SELECT 1 FROM pg_locks WHERE pid = %s"
                                   " AND locktype = 'advisory' AND NOT granted", (pid[0],)):
                    self.assertFalse(errors, errors)
                    self.assertLess(time.monotonic(), deadline, 'writer never waited for repository lock')
                    time.sleep(0.01)
                rows = reservations.update(tx, self.a['id'], ['schema'], repo=self.repo,
                                           target_branch='develop', target_sha=self.sha, actor='dev')
                self.assertEqual(rows[0]['number'], 401)
        finally:
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNotNone(results[0])

    def test_freeze_and_move_lock_repository_before_lot(self):
        # #3490: move owns the repo lock; freeze must wait before locking
        # the lot. The old order produces a real PostgreSQL deadlock here.
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        errors, pid = [], []
        ready = threading.Event()

        def freeze():
            conn = self.connect()
            try:
                with conn.transaction() as tx:
                    tx.execute("SET LOCAL lock_timeout = '10s'")
                    pid.append(tx.query('SELECT pg_backend_pid() AS pid')[0]['pid'])
                    ready.set()
                    storage.of(tx).work.add_milestone(
                        self.a['id'], 'frozen', sha='a' * 40, actor='dev',
                        verdict=None, note='concurrent freeze')
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=freeze, daemon=True)
        try:
            with self.db.transaction() as tx:
                tx.execute("SET LOCAL lock_timeout = '10s'")
                tx.execute("SELECT pg_advisory_xact_lock(hashtextextended("
                           "current_schema() || ':migration-repo:' || %s, 0))",
                           ('github.com/manaty/nexlink',))
                thread.start()
                self.assertTrue(ready.wait(timeout=5))
                deadline = time.monotonic() + 5
                while not tx.query("SELECT 1 FROM pg_locks WHERE pid = %s"
                                   " AND locktype = 'advisory' AND NOT granted", (pid[0],)):
                    self.assertFalse(errors, errors)
                    self.assertLess(time.monotonic(), deadline, 'freeze never waited')
                    time.sleep(0.01)
                storage.of(tx).work.move(
                    self.a['id'], 'build', current='intake', loops=0,
                    note='concurrent move', actor='dev')
        finally:
            thread.join(timeout=15)
        self.assertFalse(thread.is_alive(), 'freeze did not finish')
        self.assertEqual(errors, [])
        self.assertEqual(work.get(self.db, self.a['id'])['state'], 'qa')

    def test_fire_exception_does_not_lock_repository_after_lot(self):
        # #3490: the fenced exception journals a note (lot row lock) before
        # writing its fire milestone. A move already owns the repo lock.
        lot = self.a['id']
        # #8491: the fire milestone resolves the provenance of its head
        # (freeze_gate._proof_repo) inside its transaction. Run from the lot's
        # repository, as a fire from the lot's checkout would: from the
        # agent's partial clone, probing the current directory for that head
        # wakes a lazy fetch of the promisor (tens of seconds) and the move
        # below legitimately waits for it.
        previous = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)
        work.set_branch(self.db, lot, 'lot/fire-witness', target='develop', actor='dev')
        work.reserve_migration(self.db, lot, 400, repo=self.repo)
        storage.of(self.db).work.add_milestone(
            lot, 'frozen', sha=self.sha, actor='dev', verdict=None, note='freeze')
        errors, results = [], []
        declared, proceed = threading.Event(), threading.Event()
        # #8491: the waits below are shared with the transaction's lock bound
        # (10 s), and scale with a loaded bench (#5629): under psql each
        # request is a process, so a 5 s wall-clock bound turned a slow thread
        # into a red (CI 46188316935, psql part). The real deadlock is named
        # by the server's detector within ~1 s; these bounds only catch a
        # genuinely stuck thread.
        lock_timeout = '%dms' % int(scaled(10) * 1000)
        original = packet_guard.declare

        def declare(*args, **kwargs):
            result = original(*args, **kwargs)
            declared.set()
            if not proceed.wait(timeout=scaled(10)):
                raise AssertionError('move never started')
            return result

        def give():
            conn = self.connect()
            try:
                conn.execute("SET lock_timeout = '%s'" % lock_timeout)
                results.append(fire.give(
                    conn, lot, sha=self.sha, actor='dev', repo=self.repo,
                    exception='unblock', reason='concurrent fire witness'))
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=give, daemon=True)
        # Only the external lease/election is stubbed; the fenced transaction,
        # exception declaration, note, milestone and concurrent move are real.
        with mock.patch.object(fire, '_lock', return_value=object()), \
                mock.patch.object(fire, '_unlock'), \
                mock.patch('ameesh.pilot_gesture.gate', return_value=mock.Mock()), \
                mock.patch.object(packet_guard, 'declare', side_effect=declare):
            try:
                with self.db.transaction() as tx:
                    tx.execute("SET LOCAL lock_timeout = '%s'" % lock_timeout)
                    tx.execute("SELECT pg_advisory_xact_lock(hashtextextended("
                               "current_schema() || ':migration-repo:' || %s, 0))",
                               ('github.com/manaty/nexlink',))
                    thread.start()
                    self.assertTrue(declared.wait(timeout=scaled(10)), errors)
                    proceed.set()
                    storage.of(tx).work.move(
                        lot, 'build', current='qa', loops=0,
                        note='concurrent move', actor='dev')
            except Exception as exc:
                errors.append(exc)
            finally:
                proceed.set()
                thread.join(timeout=scaled(15))
        self.assertFalse(thread.is_alive(), 'fire did not finish')
        self.assertEqual(errors, [])
        self.assertEqual([result['kind'] for result in results], ['fire'])
        self.assertEqual(work.get(self.db, lot)['state'], 'build')

    def test_set_app_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.set_app(self.a['id'], 'other', actor='dev'))

    def test_set_branch_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.set_branch(self.a['id'], 'agent/new', 'release', note='branch', actor='dev'))

    def test_close_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.close(self.a['id'], current=self.a['state'], reason='abandoned',
                                  superseded_by=None, note='close', actor='dev'))

    def test_merge_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.close_merged(self.a['id'], current=self.a['state'], sha=self.sha,
                                         pr_ref=None, note='merge', actor='dev'))

    def test_move_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.move(self.a['id'], 'build', current=self.a['state'], loops=0,
                                 note='move', actor='dev'))

    def test_release_and_named_allocation_lock_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.reserve_migration(self.a['id'], None, None, 1, release=True,
                                              note='release %(number)s', actor='dev',
                                              issue_ref=self.a['issue_ref']))

    def test_repository_move_and_named_allocation_lock_old_repository_before_lot(self):
        self._legacy_writer_concurrent_with_named(
            lambda api: api.reserve_migration(self.a['id'], 'manaty/other', 400, 1,
                                              note='move %(number)s', actor='dev',
                                              issue_ref=self.a['issue_ref']))
        self.assertEqual(work.get(self.db, self.a['id'])['migration_repo'], 'manaty/other')

    def test_repository_changed_after_observation_aborts_writer_without_new_lock(self):
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        observed, moved = threading.Event(), threading.Event()
        errors = []

        def write():
            conn = self.connect()
            try:
                with conn.transaction() as tx:
                    query = tx.query
                    def pause(sql, params=()):
                        rows = query(sql, params)
                        if sql == 'SELECT migration_repo FROM work_items WHERE id = %s':
                            observed.set()
                            if not moved.wait(timeout=5):
                                raise RuntimeError('repository change did not finish')
                        return rows
                    with mock.patch.object(tx, 'query', side_effect=pause):
                        storage.of(tx).work.set_app(self.a['id'], 'other', actor='dev')
            except Exception as exc:
                errors.append(exc)
            finally:
                conn.close()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            self.assertTrue(observed.wait(timeout=5))
            storage.of(self.db).work.reserve_migration(
                self.a['id'], 'manaty/other', 400, 1,
                note='move %(number)s', actor='dev',
                issue_ref=self.a['issue_ref'])
        finally:
            moved.set()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], DbError)
        self.assertIn('repository changed; retry', str(errors[0]))
        item = work.get(self.db, self.a['id'])
        self.assertEqual((item['app'], item['migration_repo']), ('nexlink', 'manaty/other'))

    def test_refrozen_merge_rolls_back_projection_lifecycle(self):
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo)
        self.reserve()
        before = reservations.listing(self.db, self.a['id'])
        events = work.events(self.db, self.a['id'])
        result = storage.of(self.db).work.close_merged(
            self.a['id'], current=self.a['state'], sha=self.sha, actor='dev',
            note='stale freeze', pr_ref=None, frozen_id=-1)
        self.assertIsNone(result)
        self.assertEqual(work.get(self.db, self.a['id'])['state'], self.a['state'])
        self.assertEqual(reservations.listing(self.db, self.a['id']), before)
        self.assertEqual(work.events(self.db, self.a['id']), events)

    def test_writer_deadlock_victim_replays_in_repository_order(self):
        """#879 : la victime 40P01 rejoue, dans l'ordre dépôt -> ligne du lot."""
        real = pg_work._lock_migration_writer
        attempts = []

        def flaky(tx, item_id, proposed=None):
            attempts.append(int(item_id))
            if len(attempts) == 1:
                raise DbError('deadlock detected', sqlstate='40P01')
            return real(tx, item_id, proposed)

        with mock.patch.object(pg_work, '_lock_migration_writer', side_effect=flaky):
            moved = storage.of(self.db).work.move(
                self.a['id'], 'build', current=self.a['state'], loops=0, note='move', actor='dev')
        self.assertEqual(attempts, [self.a['id'], self.a['id']])
        self.assertEqual(moved['state'], 'build')
        self.assertEqual(work.get(self.db, self.a['id'])['state'], 'build')

    def test_writer_deadlock_replays_are_bounded(self):
        """#879 : au-delà des essais bornés, la DbError remonte telle quelle."""
        attempts = []

        def always(tx, item_id, proposed=None):
            attempts.append(int(item_id))
            raise DbError('deadlock detected', sqlstate='40P01')

        with mock.patch.object(pg_work, '_lock_migration_writer', side_effect=always):
            with self.assertRaises(DbError) as raised:
                storage.of(self.db).work.close(
                    self.a['id'], current=self.a['state'], reason='abandoned',
                    superseded_by=None, note='close', actor='dev')
        self.assertEqual(raised.exception.sqlstate, '40P01')
        self.assertEqual(len(attempts), pg_work._DEADLOCK_ATTEMPTS)
        self.assertEqual(work.get(self.db, self.a['id'])['state'], self.a['state'])

    def test_writer_error_that_is_not_a_deadlock_is_not_replayed(self):
        """#879 : seul 40P01 rejoue ; une autre DbError ne consomme aucun essai."""
        attempts = []

        def other(tx, item_id, proposed=None):
            attempts.append(int(item_id))
            raise DbError('lot migration repository changed; retry')

        with mock.patch.object(pg_work, '_lock_migration_writer', side_effect=other):
            with self.assertRaises(DbError):
                storage.of(self.db).work.move(
                    self.a['id'], 'build', current=self.a['state'], loops=0, note='move', actor='dev')
        self.assertEqual(len(attempts), 1)

    def test_import_does_not_replay_a_deadlock_in_the_caller_transaction(self):
        """#879 B2 : une transaction appelante ne rejoue pas la victime 40P01.

        `import_reservations` tient sa transaction sur plusieurs lignes ; sous
        psql l'erreur a fermé la session et la reprise rouvrirait une
        transaction neuve — l'import ne serait plus atomique (des numéros
        réservés, d'autres non). Témoin multi-lignes, joué psql et psycopg.
        """
        rows = [{'number': number, 'label': 'legacy', 'who': 'dev', 'status': 'reserved'}
                for number in (400, 401)]
        mapping = {'400': self.a['id'], '401': self.b['id']}
        real = pg_work._lock_migration_writer
        attempts = []

        def flaky(tx, item_id, proposed=None):
            attempts.append(int(item_id))
            if len(attempts) == 1:
                raise DbError('deadlock detected', sqlstate='40P01')
            return real(tx, item_id, proposed)

        with mock.patch.object(pg_work, '_lock_migration_writer', side_effect=flaky):
            with self.assertRaises(DbError) as raised:
                reservations.import_reservations(
                    self.db, rows, mapping, repo='manaty/nexlink', apply=True, actor='dev')
        self.assertEqual(raised.exception.sqlstate, '40P01')
        self.assertEqual(attempts, [self.a['id']])          # la victime ne rejoue pas
        # rien n'est écrit : la transaction appelante est annulée en entier
        self.assertEqual(reservations.listing(self.db, self.a['id']), [])
        self.assertEqual(reservations.listing(self.db, self.b['id']), [])
        self.assertEqual(work.get(self.db, self.a['id'])['migration'], None)
        self.assertEqual(work.get(self.db, self.b['id'])['migration'], None)

    def test_merged_to_blocked_does_not_resurrect_a_landed_slot(self):
        """#879 : `merged -> blocked` ne rouvre pas un numéro déjà atterri.

        Le trigger de projection repasserait le slot `default` de `landed` à
        `reserved` ; quand un autre lot a réservé ce numéro entre-temps, la
        transition échouait sur l'index partiel (ou la garde) avec un 23505
        brut."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        # Ligne atterrie avant #956, ou écrite par un client pré-0419 : l'état
        # passe à `merged` sans libérer `work_items.migration` dans la même
        # écriture. C'est cette projection-là que `merged -> blocked` rejoue.
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (self.a['id'],))
        self.assertEqual(work.get(self.db, self.a['id'])['migration'], 400)
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')
        # 400 n'est pas encore dans l'arbre : un autre lot peut le réserver.
        self.advance(*['%d_x.sql' % number for number in range(377, 400)])
        taken = self.reserve(self.b)[0]
        self.assertEqual(taken['number'], 400)
        self.move(self.a['id'], 'blocked')
        default = reservations.listing(self.db, self.a['id'])[0]
        self.assertEqual(work.get(self.db, self.a['id'])['state'], 'blocked')
        self.assertEqual((default['slot'], default['number'], default['status']),
                         ('default', 400, 'landed'))
        # Le numéro suivant reste projeté en `reserved` : la garde ne fige pas
        # la projection, elle empêche seulement de rouvrir un numéro consommé.
        # #2481 : le lot garde sa réservation principale `default` (400,
        # landed) et le nouveau numéro est AJOUTÉ comme créneau `legacy-401`.
        work.reserve_migration(self.db, self.a['id'], 401, repo=self.repo, actor='dev')
        renewed = [row for row in reservations.listing(self.db, self.a['id'])
                   if row['number'] == 401]
        self.assertEqual([(row['slot'], row['status']) for row in renewed],
                         [('legacy-401', 'reserved')])

    def test_merged_to_closed_does_not_release_a_landed_slot(self):
        """#879 N (#2658) : `merged -> closed` ne libère pas un numéro atterri.

        Le trigger de projection rejoué avec `work_items.migration` encore
        posé donnait `released` au créneau `default` (état `closed`) et
        effaçait la trace d'atterrissage ; la garde de 0432 ne couvrait que
        `reserved`. Le numéro consommé doit le rester, sans 23505 même quand
        un autre lot a réservé ce numéro entre-temps (comme après un retour
        `merged -> blocked`)."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        # Ligne atterrie avant #956, ou écrite par un client pré-0419 : l'état
        # passe à `merged` sans libérer `work_items.migration`.
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (self.a['id'],))
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')
        # 400 n'est pas encore dans l'arbre : un autre lot peut le réserver.
        self.advance(*['%d_x.sql' % number for number in range(377, 400)])
        taken = self.reserve(self.b)[0]
        self.assertEqual(taken['number'], 400)
        self.db.execute("UPDATE work_items SET state = 'closed', close_reason = 'delivered'"
                        " WHERE id = %s", (self.a['id'],))
        default = reservations.listing(self.db, self.a['id'])[0]
        self.assertEqual((default['slot'], default['number'], default['status']),
                         ('default', 400, 'landed'))

    def test_landing_projection_and_null_in_one_statement_lands(self):
        """#1022, copie #879 : la fusion qui remet la projection à NULL lande.

        C'est la règle que 0432 et 0467 portent chacune en entier : un client
        peut écrire l'état et la projection en une seule instruction."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        self.db.execute("UPDATE work_items SET state = 'merged', migration = NULL,"
                        " migration_repo = NULL WHERE id = %s", (self.a['id'],))
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')

    def test_landing_then_null_in_one_transaction_lands(self):
        """#1022 : deux instructions dans une transaction — la dernière
        écriture voit l'état `merged` et lande le créneau."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        with self.db.transaction() as tx:
            tx.execute("UPDATE work_items SET state = 'merged' WHERE id = %s", (self.a['id'],))
            tx.execute("UPDATE work_items SET migration = NULL, migration_repo = NULL"
                       " WHERE id = %s", (self.a['id'],))
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'landed')

    def test_release_without_landing_stays_released(self):
        """#1022 : une libération sans atterrissage reste `released`."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        self.db.execute("UPDATE work_items SET migration = NULL, migration_repo = NULL"
                        " WHERE id = %s", (self.a['id'],))
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'released')

    def test_closed_without_landing_stays_released(self):
        """#1022 : un lot clos sans atterrissage libère sans lander."""
        work.set_branch(self.db, self.a['id'], 'agent/a', target='develop', actor='dev')
        work.reserve_migration(self.db, self.a['id'], 400, repo=self.repo, actor='dev')
        self.db.execute("UPDATE work_items SET state = 'closed', close_reason = 'abandoned',"
                        " migration = NULL, migration_repo = NULL WHERE id = %s", (self.a['id'],))
        self.assertEqual(reservations.listing(self.db, self.a['id'])[0]['status'], 'released')

    def test_cli_json_list_and_legacy_output_compatible(self):
        args = ('work', 'migration', str(self.a['id']))
        proc = self.mesh(*args, '--slot', 'schema', '--slot', 'backfill', '--target-branch', 'develop',
                         '--target-sha', self.sha, '--repo', self.repo, '--json')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        records = json.loads(proc.stdout)
        proc = self.mesh(*args, '--list', '--json')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), records)
        proc = self.mesh(*args, '--list', '--release')
        self.assertNotEqual(proc.returncode, 0)
        proc = self.mesh('work', 'migration', str(self.b['id']), '--repo', self.repo, '--json')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['migration'], 379)

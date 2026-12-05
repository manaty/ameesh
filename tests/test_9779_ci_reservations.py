# SPDX-License-Identifier: AGPL-3.0-only
"""Request journal projection for CI VM wake and halt evidence."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ameesh import ci, host_release


def event(event_id, lot, state, token, ts, *, seen=None):
    sha, base = 'a' * 40, 'b' * 40
    return {'id': event_id, 'work_item_id': lot, 'created_ts': ts,
            'note': ci._request_note(state, 42, 'ci-full-' + sha, sha, base,
                                     'full', token, seen=seen)}


class ReservationProjectionTest(unittest.TestCase):
    def test_snapshot_reads_window_and_resolves_issue_repository(self):
        class Work:
            def events_noted(self, prefix, since):
                self.args = (prefix, since)
                return [event(1, 1, 'reserve', 'a' * 16, 90)]

            def get(self, item_id):
                return {'id': item_id, 'issue_ref': 'Owner/Repo#12'}

        work = Work()
        with patch.object(host_release.storage, 'of', return_value=SimpleNamespace(work=work)):
            markers, repos = host_release.ci_reservation_snapshot(None, None, now=100, ttl_s=30)
        self.assertEqual(work.args, ('ci-label ', 70))
        self.assertEqual(len(markers), 1)
        self.assertEqual(repos, {1: 'owner/repo'})

    def test_latest_state_per_lot_and_token_in_event_order(self):
        token, other = 'a' * 16, 'b' * 16
        events = [event(3, 1, 'released', token, 90),
                  event(1, 1, 'reserve', token, 80),
                  event(2, 1, 'applied', token, 85, seen=123),
                  event(4, 1, 'reserve', other, 91),
                  event(5, 2, 'applied', token, 92, seen=124)]
        held = host_release.active_ci_label_reservations(events, now=100, ttl_s=30)
        self.assertEqual({(m['work_item_id'], m['token'], m['state'], m['seen']) for m in held},
                         {(1, other, 'reserve', None), (2, token, 'applied', 124)})

    def test_expiry_and_invalid_clock_fail_closed(self):
        events = [event(1, 1, 'reserve', 'a' * 16, 70)]
        self.assertEqual(host_release.active_ci_label_reservations(events, now=100, ttl_s=30), [])
        with self.assertRaises(ValueError):
            host_release.active_ci_label_reservations(events, now=69, ttl_s=30)
        with self.assertRaises(ValueError):
            host_release.active_ci_label_reservations(events, now=100, ttl_s=0)

    def test_only_new_covering_run_materializes_applied_request(self):
        marker = host_release.active_ci_label_reservations(
            [event(1, 1, 'applied', 'a' * 16, 90, seen=123)], now=100, ttl_s=30)[0]
        self.assertTrue(host_release.ci_reservation_unmaterialized(marker, [(123, 'full')]))
        self.assertTrue(host_release.ci_reservation_unmaterialized(marker, [(124, 'lot')]))
        self.assertFalse(host_release.ci_reservation_unmaterialized(marker, [(124, 'full')]))
        marker['seen'] = None
        self.assertTrue(host_release.ci_reservation_unmaterialized(marker, [(124, 'full')]))

    def test_waiting_is_scoped_to_resolved_repository_and_visible_runs(self):
        marker = host_release.active_ci_label_reservations(
            [event(1, 1, 'applied', 'a' * 16, 90, seen=123)], now=100, ttl_s=30)[0]
        repos = {1: 'owner/repo'}
        pending = host_release.ci_reservation_waiting(
            [marker], repos, {'owner/repo'}, lambda repo, mark: [])
        self.assertEqual(pending['state'], 'waiting')
        self.assertEqual(pending['repo'], 'owner/repo')
        self.assertIsNone(host_release.ci_reservation_waiting(
            [marker], repos, {'other/repo'}, lambda repo, mark: []))
        self.assertIsNone(host_release.ci_reservation_waiting(
            [marker], repos, {'owner/repo'}, lambda repo, mark: [(124, 'full')]))
        with self.assertRaises(KeyError):
            host_release.ci_reservation_waiting([marker], {}, {'owner/repo'}, lambda *_: [])
        marker.update(state='reserve', seen=123)
        self.assertTrue(host_release.ci_reservation_unmaterialized(marker, [(124, 'full')]))
        def unreadable(*_):
            raise AssertionError('a reservation cannot be correlated yet')
        self.assertEqual(host_release.ci_reservation_waiting(
            [marker], repos, {'owner/repo'}, unreadable)['state'], 'waiting')
        marker.update(state='applied', seen=None)
        self.assertEqual(host_release.ci_reservation_waiting(
            [marker], repos, {'owner/repo'}, unreadable)['state'], 'waiting')

    def test_run_lookup_requires_a_readable_matching_base(self):
        marker = host_release.active_ci_label_reservations(
            [event(1, 1, 'applied', 'a' * 16, 90, seen=123)], now=100, ttl_s=30)[0]
        rows = ([{'row': {'id': 124}, 'mode': 'full', 'base': 'b' * 40},
                 {'row': {'id': 125}, 'mode': 'full', 'base': 'c' * 40}],
                [{'id': 126, 'mode': 'lot'}])
        with patch.object(ci, '_pr_request_runs', return_value=rows) as lookup:
            self.assertEqual(host_release.ci_reservation_pr_runs(None, 'owner/repo', marker, 'lot/x'),
                             [(124, 'full')])
        self.assertEqual(lookup.call_args.args[1:], ('owner/repo', 42, 'a' * 40, 'lot/x'))
        with self.assertRaises(ValueError):
            host_release.ci_reservation_pr_runs(None, 'owner/repo', marker, '')

    def test_unreadable_run_cannot_materialize_reservation(self):
        marker = host_release.active_ci_label_reservations(
            [event(1, 1, 'applied', 'a' * 16, 90, seen=123)], now=100, ttl_s=30)[0]
        with patch.object(ci, '_pr_request_runs', return_value=([], [{'id': 124, 'mode': 'full'}])):
            runs = host_release.ci_reservation_pr_runs(None, 'owner/repo', marker, 'lot/x')
        self.assertTrue(host_release.ci_reservation_unmaterialized(marker, runs))

    def test_dispatch_cannot_be_materialized_by_a_pr_run(self):
        row = event(1, 1, 'applied', 'a' * 16, 90, seen=123)
        row['note'] += ': workflow dispatch intent: tests.yml'
        marker = host_release.active_ci_label_reservations([row], now=100, ttl_s=30)[0]
        self.assertTrue(marker['dispatch'])
        self.assertEqual(host_release.ci_reservation_waiting(
            [marker], {1: 'owner/repo'}, {'owner/repo'}, lambda *_: False)['state'], 'waiting')

    def test_dispatch_requires_every_workflow_after_watermark(self):
        row = event(1, 1, 'applied', 'a' * 16, 90, seen=123)
        row['note'] += ': workflow dispatch intent: a.yml, b.yml'
        marker = host_release.active_ci_label_reservations([row], now=100, ttl_s=30)[0]
        runs = [{'id': 124, 'path': '.github/workflows/a.yml'},
                {'id': 123, 'path': '.github/workflows/b.yml'}]
        with patch.object(ci, '_runs_of', return_value=runs):
            self.assertFalse(host_release.ci_reservation_dispatch_runs(
                None, 'owner/repo', marker, 'lot/x'))
            runs[1]['id'] = 125
            self.assertTrue(host_release.ci_reservation_dispatch_runs(
                None, 'owner/repo', marker, 'lot/x'))

    def test_observation_rejects_journal_and_runner_changes(self):
        class Work:
            rows = [event(1, 1, 'applied', 'a' * 16, 90, seen=123)]
            branch = 'lot/x'

            def events_noted(self, prefix, since):
                return self.rows

            def get(self, item_id):
                return {'id': item_id, 'issue_ref': 'owner/repo#12', 'branch': self.branch}

        class CI:
            runners = [{'name': 'ci-1-1', 'repo': 'owner/repo'}]

            def all_runners(self):
                return self.runners

        work, ci_store = Work(), CI()
        store = SimpleNamespace(work=work, ci=ci_store)
        with patch.object(host_release.storage, 'of', return_value=store), \
             patch.object(host_release, 'ci_reservation_pr_runs', return_value=[(124, 'full')]):
            observation = host_release.ci_reservation_observe(
                None, None, 'ci-1', None, now=100, ttl_s=30)
            self.assertIsNone(host_release.ci_reservation_validate(
                None, None, 'ci-1', observation, now=100, ttl_s=30))
            work.rows = work.rows + [event(2, 1, 'reserve', 'b' * 16, 99)]
            with self.assertRaises(ValueError):
                host_release.ci_reservation_validate(
                    None, None, 'ci-1', observation, now=100, ttl_s=30)
            work.rows = work.rows[:1]
            work.branch = 'lot/changed'
            with self.assertRaises(ValueError):
                host_release.ci_reservation_validate(
                    None, None, 'ci-1', observation, now=100, ttl_s=30)
            work.branch = 'lot/x'
            ci_store.runners = []
            with self.assertRaises(ValueError):
                host_release.ci_reservation_validate(
                    None, None, 'ci-1', observation, now=100, ttl_s=30)


if __name__ == '__main__':
    unittest.main()

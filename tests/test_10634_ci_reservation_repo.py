# SPDX-License-Identifier: AGPL-3.0-only
"""#10634: a package reservation carries its repository before its mirror issue.

The VM adapter worker runs with a configuration that may not declare
`github.projects`; the package lot has no `issue_ref` until its mirror ticket
exists. The request mark now names `repo=`, so the reservation is readable;
an unresolved or ambiguous repository still refuses with a fixed motif.
"""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ameesh import ci, config, host_release, vm_adapter


def event(event_id, lot, state, token, ts, *, seen=None, repo="", text=""):
    sha, base = 'a' * 40, 'b' * 40
    return {'id': event_id, 'work_item_id': lot, 'created_ts': ts,
            'note': ci._request_note(state, 42, 'ci-full-' + sha, sha, base,
                                     'full', token, text=text, seen=seen,
                                     repo=repo)}


class RequestMarkRepoTest(unittest.TestCase):
    def test_marker_carries_optional_repository_and_legacy_marks_still_match(self):
        note = ci._request_note('reserve', 42, 'ci-full-' + 'a' * 40, 'a' * 40,
                                'b' * 40, 'full', 'c' * 16, text='freeze CI requested',
                                repo='manaty/ameesh')
        match = ci.REQUEST_RE.match(note)
        self.assertIsNotNone(match)
        self.assertEqual(match.group('repo'), 'manaty/ameesh')
        legacy = ('ci-label reserve pr=42 label=ci-full-%s sha=%s base=%s '
                  'mode=full token=%s'
                  % ('a' * 40, 'a' * 40, 'b' * 40, 'c' * 16))
        match = ci.REQUEST_RE.match(legacy)
        self.assertIsNotNone(match)
        self.assertIsNone(match.group('repo'))

    def test_observation_projects_the_normalized_repository(self):
        note = ci._request_note('reserve', 42, 'ci-full-' + 'a' * 40, 'a' * 40,
                                'b' * 40, 'full', 'c' * 16, repo='Owner/Repo')
        event_row = {'id': 1, 'work_item_id': 1, 'created_ts': 90, 'note': note}
        markers = host_release.active_ci_label_reservations(
            [event_row], now=100, ttl_s=30)
        self.assertEqual(markers[0]['repo'], 'owner/repo')


class ReservationRepositoryTest(unittest.TestCase):
    def snapshot(self, rows, item, cfg):
        class Work:
            def events_noted(self, prefix, since):
                return rows

            def get(self, item_id):
                return item

        with patch.object(host_release.storage, 'of',
                          return_value=SimpleNamespace(work=Work())):
            return host_release.ci_reservation_snapshot(
                None, cfg, now=100, ttl_s=30)

    def test_package_before_mirror_resolves_from_marker_without_projects(self):
        row = event(1, 1, 'reserve', 'a' * 16, 90, repo='Owner/Repo')
        markers, repos = self.snapshot(
            [row], {'id': 1, 'app': 'ameesh', 'branch': 'integration/paquet-h-1'},
            config.Config())
        self.assertEqual(repos, {1: 'owner/repo'})
        self.assertEqual(markers[0]['state'], 'reserve')

    def test_legacy_marker_without_repository_still_refuses(self):
        row = event(1, 1, 'reserve', 'a' * 16, 90)
        with self.assertRaises(host_release.CiReservationError) as caught:
            self.snapshot([row], {'id': 1, 'app': 'ameesh'}, config.Config())
        self.assertEqual(str(caught.exception),
                         'CI reservation repository unresolved')
        self.assertEqual(host_release.ci_reservation_reason(caught.exception),
                         'CI reservation repository unresolved')

    def test_marker_conflicting_with_lot_repository_is_refused(self):
        row = event(1, 1, 'reserve', 'a' * 16, 90, repo='owner/other')
        item = {'id': 1, 'issue_ref': 'owner/repo#12'}
        with self.assertRaises(host_release.CiReservationError) as caught:
            self.snapshot([row], item, None)
        self.assertEqual(str(caught.exception),
                         'CI reservation repository ambiguous')

    def test_two_marker_repositories_for_one_lot_are_refused(self):
        rows = [event(1, 1, 'reserve', 'a' * 16, 90, repo='owner/one'),
                event(2, 1, 'reserve', 'b' * 16, 91, repo='owner/two')]
        with self.assertRaises(host_release.CiReservationError) as caught:
            self.snapshot(rows, {'id': 1}, config.Config())
        self.assertEqual(str(caught.exception),
                         'CI reservation repository ambiguous')

    def test_package_reservation_is_observed_before_its_mirror_issue(self):
        row = event(1, 1, 'reserve', 'a' * 16, 90, repo='manaty/ameesh')

        class Work:
            def events_noted(self, prefix, since):
                return [row]

            def get(self, item_id):
                return {'id': 1, 'app': 'ameesh',
                        'branch': 'integration/paquet-h-20261215-16'}

        class CI:
            def all_runners(self):
                return [{'name': 'ameesh-ci-1-1', 'repo': 'manaty/ameesh'}]

        store = SimpleNamespace(work=Work(), ci=CI())

        def unreadable(*_):
            raise AssertionError('a reserve must not read GitHub runs')

        with patch.object(host_release.storage, 'of', return_value=store), \
             patch.object(host_release, 'ci_reservation_pr_runs', side_effect=unreadable):
            observation = host_release.ci_reservation_observe(
                None, config.Config(), 'ameesh-ci-1', None, now=100, ttl_s=30)
        self.assertEqual(observation['waiting'], {
            'state': 'waiting', 'repo': 'manaty/ameesh', 'labels': [],
            'oldest_ts': 90})

    def test_github_read_failure_is_a_fixed_redacted_motif(self):
        row = event(1, 1, 'applied', 'a' * 16, 90, seen=123, repo='manaty/ameesh')

        class Work:
            def events_noted(self, prefix, since):
                return [row]

            def get(self, item_id):
                return {'id': 1, 'branch': 'integration/paquet-h-1'}

        class CI:
            def all_runners(self):
                return [{'name': 'ameesh-ci-1-1', 'repo': 'manaty/ameesh'}]

        store = SimpleNamespace(work=Work(), ci=CI())
        with patch.object(host_release.storage, 'of', return_value=store), \
             patch.object(host_release, 'ci_reservation_pr_runs',
                          side_effect=RuntimeError('https://token-secret@example')):
            with self.assertRaises(host_release.CiReservationError) as caught:
                host_release.ci_reservation_observe(
                    None, config.Config(), 'ameesh-ci-1', None, now=100, ttl_s=30)
        text = str(caught.exception)
        self.assertEqual(text, 'CI reservation GitHub evidence unavailable')
        self.assertNotIn('secret', text)
        self.assertEqual(host_release.ci_reservation_reason(caught.exception), text)


class TickRefusalMotifTest(unittest.TestCase):
    def test_ambiguous_repository_refuses_without_waking_the_host(self):
        from unittest import mock
        queue = mock.Mock()
        queue.control.return_value = {'mode': 'available', 'claims_open': True,
                                      'return_requested_ts': None}
        queue.ci_transition_current.return_value = {'host': None,
                                                    'return_requested': False}
        provider = mock.Mock()
        provider.state.return_value = 'stopped'
        target = {'kind': 'ci', 'ci_transition': {'repo': 'manaty/ameesh'}}
        policy = {'observation_gap_s': 90, 'min_on_s': 3600,
                  'targets': {'ameesh-ci-1': target}}
        with patch.object(vm_adapter, 'Queue', return_value=queue), \
             patch.object(vm_adapter, 'settle_obsolete'), \
             patch.object(vm_adapter, 'ci_transition_settings',
                          return_value={'reservation_ttl_s': 900,
                                        'repo': 'manaty/ameesh'}), \
             patch.object(host_release, 'ci_reservation_observe',
                          side_effect=host_release.CiReservationError(
                              'CI reservation repository ambiguous')):
            result = vm_adapter.tick_target(
                None, None, policy, 'ameesh-ci-1', provider, ci_read=object())
        self.assertEqual(result, 'CI reservation repository ambiguous')
        queue.return_intent.assert_not_called()
        queue.observe.assert_called_once()

    def test_package_reservation_wakes_a_halted_host_without_cloud_effect(self):
        from unittest import mock
        row = event(1, 1, 'reserve', 'a' * 16, 90, repo='manaty/ameesh')

        class Work:
            def events_noted(self, prefix, since):
                return [row]

            def get(self, item_id):
                return {'id': 1, 'app': 'ameesh',
                        'branch': 'integration/paquet-h-20261215-16'}

        class CI:
            def all_runners(self):
                return [{'name': 'ameesh-ci-1-1', 'repo': 'manaty/ameesh'}]

        store = SimpleNamespace(work=Work(), ci=CI())
        queue = mock.Mock()
        control = {'mode': 'draining', 'claims_open': False, 'automatic': True,
                   'return_requested_ts': None}
        queue.control.return_value = control
        queue.ci_transition_current.return_value = {'host': None,
                                                    'return_requested': False}
        queue.now.return_value = 100
        provider = mock.Mock()
        provider.state.return_value = 'stopped'
        target = {'kind': 'ci', 'ci_transition': {'repo': 'manaty/ameesh'}}
        policy = {'observation_gap_s': 90, 'min_on_s': 3600,
                  'targets': {'ameesh-ci-1': target}}
        with patch.object(vm_adapter, 'Queue', return_value=queue), \
             patch.object(vm_adapter, 'settle_obsolete'), \
             patch.object(vm_adapter, 'ci_transition_settings',
                          return_value={'reservation_ttl_s': 900,
                                        'repo': 'manaty/ameesh'}), \
             patch.object(vm_adapter, 'tick_host', return_value='returning') as tick, \
             patch.object(host_release.storage, 'of', return_value=store):
            result = vm_adapter.tick_target(
                None, config.Config(), policy, 'ameesh-ci-1', provider,
                ci_read=object())
        self.assertEqual(result, 'returning')
        queue.return_intent.assert_called_once_with(
            'ameesh-ci-1', reason='CI reservation waiting', adapter_cause=True)
        tick.assert_called_once()
        provider.action.assert_not_called()
    def test_unknown_failure_keeps_the_historical_generic_motif(self):
        self.assertEqual(host_release.ci_reservation_reason(
            RuntimeError('secret-token')), 'CI reservation evidence unavailable')


if __name__ == '__main__':
    unittest.main()

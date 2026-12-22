# SPDX-License-Identifier: AGPL-3.0-only
"""Human-held candidates are visible but cannot be enrolled."""
import types
import unittest
from unittest import mock

from ameesh import storage, train_candidates


class WaitingHumanInventoryTest(unittest.TestCase):
    def test_signed_request_wait_is_reported_and_clears_after_return_to_qa(self):
        item = dict(id=45, app='example', state='waiting_human', branch='lot/45',
                    branch_target='main', type='evolution', title='change')
        ops = mock.Mock()
        ops.items.side_effect = lambda **kw: [item] if kw['state'] == item['state'] else []
        ops.milestones.return_value = []
        ops.packet_members.return_value = []
        decisions = mock.Mock()
        decisions.pending_for_lot.return_value = [dict(id=123)]
        stores = types.SimpleNamespace(work=ops, decisions=decisions,
            progress=types.SimpleNamespace(lot_hold_events=lambda ids, patterns: []))
        candidate = mock.Mock(return_value=dict(sha='a' * 40, origin='frozen',
                                                declared={'sha': 'a' * 40}, causes=[]))
        project = types.SimpleNamespace(name='example', repo='/unused', target='main')
        with mock.patch.object(storage, 'of', return_value=stores), \
             mock.patch.object(train_candidates.decisions, 'view_of', return_value={
                 'id': 123, 'needs_signature': True, 'previous_state': 'qa'}), \
             mock.patch.object(train_candidates.merge_queue, 'source_of', return_value='example'):
            inventory = train_candidates.Inventory(None, project, candidate=candidate)
            row = inventory.read()['candidates'][0]
            self.assertIn('retenu : décision #123 non signée', row['causes'])
            item['state'] = 'qa'
            self.assertEqual(inventory.read()['candidates'][0]['causes'], [])

    def test_unrelated_wait_is_not_candidate(self):
        item = dict(id=45, app='example', state='waiting_human')
        ops = mock.Mock()
        ops.items.side_effect = lambda **kw: [item] if kw['state'] == item['state'] else []
        ops.packet_members.return_value = []
        decisions = mock.Mock()
        decisions.pending_for_lot.return_value = []
        stores = types.SimpleNamespace(work=ops, decisions=decisions,
            progress=types.SimpleNamespace(lot_hold_events=lambda ids, patterns: []))
        project = types.SimpleNamespace(name='example', repo='/unused', target='main')
        with mock.patch.object(storage, 'of', return_value=stores), \
             mock.patch.object(train_candidates.merge_queue, 'source_of', return_value='example'):
            self.assertEqual(train_candidates.Inventory(None, project, candidate=lambda *a, **k: None)
                             .read()['candidates'], [])


class ReleaseReportTest(unittest.TestCase):
    def test_release_snapshots_refused_decisions_and_names_them_in_handoff(self):
        from ameesh.modules.nexlink import release
        project = types.SimpleNamespace(repo='/unused', target='develop')
        rows = [dict(work_item_id=45, branch='lot/45',
                     candidate=dict(sha='a' * 40),
                     causes=['retenu : décision #123 non signée',
                             'retenu : décision #124 non signée']),
                dict(work_item_id=46, branch='lot/46', candidate=dict(sha='b' * 40),
                     causes=[])]
        inventory = mock.Mock()
        inventory.read.return_value = {'candidates': rows}
        with mock.patch.object(train_candidates, 'Inventory', return_value=inventory):
            held = release._signature_held_candidates(object(), project)
        self.assertEqual(len(held), 1)
        pending = {'signature_held': held, 'handoff': {'instructions': 'staging'}}
        message = release._handoff_body(pending)
        self.assertIn('#45', message)
        self.assertIn('décision #123 non signée', message)
        self.assertIn('décision #124 non signée', message)
        self.assertNotIn('#46', message)


class ReleaseContentTest(unittest.TestCase):
    def test_equal_trees_ignore_merge_commit_identity(self):
        from ameesh.modules.nexlink import release
        with mock.patch.object(release.rc, 'same_tree', return_value=True), \
             mock.patch.object(release, 'landing_delta') as landing:
            self.assertTrue(release.same_release_content('/repo', 'old', 'new'))
            landing.assert_not_called()

    def test_only_proven_landing_changes_are_ignored(self):
        from ameesh.modules.nexlink import release
        with mock.patch.object(release.rc, 'same_tree', return_value=False), \
             mock.patch.object(release, 'landing_delta', return_value=['docs/releases/a.md']):
            self.assertTrue(release.same_release_content('/repo', 'old', 'new'))
        with mock.patch.object(release.rc, 'same_tree', return_value=False), \
             mock.patch.object(release, 'landing_delta', return_value=None):
            self.assertFalse(release.same_release_content('/repo', 'old', 'new'))

    def test_invalid_version_is_content_git_failure_is_visible(self):
        from ameesh.modules.nexlink import release
        with mock.patch.object(release.rc, 'same_tree', return_value=False), \
             mock.patch.object(release, 'landing_delta', side_effect=release.rc.ReleaseError(
                 'retag landing: version mismatch')):
            self.assertFalse(release.same_release_content('/repo', 'old', 'new'))
        with mock.patch.object(release.rc, 'same_tree', return_value=False), \
             mock.patch.object(release, 'landing_delta', side_effect=release.rc.ReleaseError(
                 'git failed')):
            with self.assertRaisesRegex(release.rc.ReleaseError, 'git failed'):
                release.same_release_content('/repo', 'old', 'new')

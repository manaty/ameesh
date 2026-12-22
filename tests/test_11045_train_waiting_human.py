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
                 'id': 123, 'needs_signature': True, 'previous_state': 'intake'}), \
             mock.patch.object(train_candidates.merge_queue, 'source_of', return_value='example'):
            inventory = train_candidates.Inventory(None, project, candidate=candidate)
            row = inventory.read()['candidates'][0]
            self.assertIn('retenu : décision #123 non signée', row['causes'])
            item['state'] = 'qa'
            self.assertEqual(inventory.read()['candidates'][0]['causes'], [])
            item['state'] = 'waiting_human'
            candidate.return_value['causes'] = ['blocked-verdict']
            self.assertEqual(inventory.read()['candidates'], [])

    def test_answered_active_wait_returns_to_qa_only_with_review_gate(self):
        from ameesh import decisions, merge_queue, work
        view = {'lot': '45', 'id': 123, 'state': 'answered',
                'previous_state': 'intake', 'needs_signature': True,
                'answer': {'proof': {'signature': 'signed'}}}
        item = {'id': 45, 'state': 'waiting_human'}
        stores = types.SimpleNamespace(decisions=types.SimpleNamespace(
            pending_for_lot=lambda lot: []))
        for previous, gate, expected in (
                ('intake', {'ok': True}, 'qa'), ('build', {'ok': True}, 'qa'),
                ('intake', {'ok': False}, 'intake'), ('build', None, 'build')):
            view['previous_state'] = previous
            with self.subTest(previous=previous, gate=gate), \
                 mock.patch.object(storage, 'of', return_value=stores), \
                 mock.patch.object(work, 'get', return_value=item), \
                 mock.patch.object(work, 'milestones', return_value=[]), \
                 mock.patch.object(work, 'development_transitions', return_value={
                     'waiting_human': ('qa', 'intake', 'build')}), \
                 mock.patch.object(work, 'move') as move, \
                 mock.patch.object(merge_queue, 'review_gate_for_item', return_value=gate):
                result = decisions._release_lot(object(), view, actor='human:owner', note='answered')
                self.assertEqual(result['state'], expected)
                self.assertEqual(move.call_args.args[2], expected)
                if expected == 'qa':
                    ops = mock.Mock()
                    ready = dict(id=45, app='example', state=result['state'],
                                 branch='lot/45', branch_target='main',
                                 type='evolution', title='change')
                    ops.items.side_effect = lambda **kw: [ready] if kw['state'] == 'qa' else []
                    ops.milestones.return_value = []
                    ops.packet_members.return_value = []
                    stores.work = ops
                    stores.progress = types.SimpleNamespace(lot_hold_events=lambda ids, patterns: [])
                    project = types.SimpleNamespace(name='example', repo='/unused', target='main')
                    candidate = lambda *a, **k: dict(sha='a' * 40, origin='frozen', causes=[])
                    with mock.patch.object(train_candidates.merge_queue, 'source_of', return_value='example'):
                        rows = train_candidates.Inventory(None, project, candidate=candidate).read()['candidates']
                    self.assertEqual(rows[0]['causes'], [])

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


class RepeatCutTest(unittest.TestCase):
    def run_cut(self, last, *, equal=True, resolved=False, force=False, reason=None, authorize=None,
                inventory_error=False):
        import contextlib
        from ameesh.modules.nexlink import release as nx
        project = types.SimpleNamespace(name='nexlink', repo='/unused', target='develop')
        slot = {} if last is None else {'last_candidate': last}
        source = types.SimpleNamespace(commit='canon')
        held = [{'lot': 45, 'decisions': ['retenu : décision #123 non signée']}]
        stack = contextlib.ExitStack()
        with stack:
            for name, value in [('snapshot', ('head', 'base', 'main', {}, None)),
                                ('previous_release', 'previous'), ('already_cut', None),
                                ('_signature_held_candidates', held), ('choose_version', '11xy'),
                                ('merge_candidate', 'candidate'), ('same_release_content', equal),
                                ('_signed_wait_resolved', resolved)]:
                stack.enter_context(mock.patch.object(nx, name, return_value=value))
            if inventory_error:
                nx._signature_held_candidates.side_effect = RuntimeError('unreadable')
            stack.enter_context(mock.patch.object(nx.rc, 'packet_trigger', return_value=False))
            stack.enter_context(mock.patch.object(nx.rc, 'same_tree', return_value=False))
            report = stack.enter_context(mock.patch.object(nx.rc, 'write_report'))
            stack.enter_context(mock.patch.object(nx, '_announce'))
            result = nx._cut(types.SimpleNamespace(), None, project, slot, {}, object(), source,
                             now=1000, at=1000, label='slot', force=force, version=None,
                             save=lambda: None, force_reason=reason, force_authorize=authorize)
        return result, slot, report

    def test_same_content_refuses_before_pending_and_reports_previous_and_held(self):
        previous = {'sha': 'old', 'version': '11xx', 'result': 'released',
                    'reason': 'décision #123 non signée', 'signature_held': []}
        result, slot, report = self.run_cut(previous)
        self.assertEqual(result['result'], 'skipped')
        self.assertEqual(result['previous_cut'], previous)
        self.assertEqual(result['signature_held'][0]['lot'], 45)
        self.assertNotIn('pending_nexlink', slot)
        report.assert_called_once()

    def test_signature_or_new_content_or_nonconclusive_allows_cut(self):
        previous = {'sha': 'old', 'version': '11xx', 'result': 'released'}
        for options in ({'equal': False}, {'resolved': True}):
            with self.subTest(options=options):
                result, slot, _ = self.run_cut(previous, **options)
                self.assertEqual(result['pending']['version'], '11xy')
                self.assertEqual(slot['last_candidate']['sha'], 'candidate')
        result, _, _ = self.run_cut(dict(previous, result='inconclusive'))
        self.assertIn('pending', result)
        result, _, _ = self.run_cut(None)
        self.assertIn('pending', result)

    def test_force_requires_reason_and_verified_actor(self):
        previous = {'sha': 'old', 'version': '11xx', 'result': 'released'}
        auth = mock.Mock(return_value='pilot')
        result, _, _ = self.run_cut(previous, force=True, authorize=auth)
        self.assertEqual(result['result'], 'skipped')
        auth.assert_not_called()
        result, slot, _ = self.run_cut(previous, force=True, reason='réparer', authorize=auth)
        self.assertEqual(result['pending']['repeat_override'],
                         {'actor': 'pilot', 'reason': 'réparer'})
        self.assertEqual(slot['last_candidate']['override'], result['pending']['repeat_override'])

    def test_refused_preflight_can_retry_same_tree_with_force(self):
        previous = {'sha': 'old', 'version': '11xx', 'result': 'refused-preflight'}
        result, _, _ = self.run_cut(previous, force=True)
        self.assertIn('pending', result)
        self.assertIsNone(result['pending']['repeat_override'])

    def test_unreadable_inventory_is_reported_without_blocking_cut(self):
        from ameesh.modules.nexlink import release
        result, _, _ = self.run_cut(None, inventory_error=True)
        self.assertTrue(result['pending']['signature_inventory_error'])
        self.assertIn('illisible', release._signature_held_text(result['pending']))

    def test_only_a_proven_answer_counts_as_resolved(self):
        from ameesh import decisions
        from ameesh.modules.nexlink import release
        previous = {'signature_held': [{'decisions': ['retenu : décision #123 non signée']}]}
        with mock.patch.object(decisions, 'get', return_value={'id': 123, 'state': 'answered'}), \
             mock.patch.object(decisions, 'verify_proof', return_value=(False, 'unsigned')):
            self.assertFalse(release._signed_wait_resolved(object(), previous))
        with mock.patch.object(decisions, 'get', return_value={'id': 123, 'state': 'answered'}), \
             mock.patch.object(decisions, 'verify_proof', return_value=(True, 'valid')):
            self.assertTrue(release._signed_wait_resolved(object(), previous))
        with mock.patch.object(decisions, 'get', return_value={'id': 123, 'state': 'withdrawn'}), \
             mock.patch.object(decisions, 'verify_proof') as verify:
            self.assertFalse(release._signed_wait_resolved(object(), previous))
            verify.assert_not_called()

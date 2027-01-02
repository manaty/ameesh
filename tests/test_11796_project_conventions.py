# SPDX-License-Identifier: AGPL-3.0-only
"""Project delivery conventions compile independently and retain old defaults."""
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import feature_chain, mechanics
from ameesh.modules.dev import plan_git, plan_github
from tests.test_l1616_mechanics import MECHANICS


class ProjectConventionsTests(unittest.TestCase):
    def document(self, projects):
        return mechanics.compile_document(MECHANICS.replace('projects: {}', projects))

    def test_project_overrides_and_legacy_defaults(self):
        doc = self.document('''projects:
  alpha:
    chained_sublots: true
    conventions:
      lot_branch_prefix: work/
      work_trailer: task-ref
  beta: {}
''')
        convention = doc.conventions_for('alpha')
        self.assertEqual(convention.work_trailer, 'task-ref')
        self.assertEqual(doc.conventions_for('beta'), mechanics.Conventions())
        self.assertEqual(doc.conventions_for('unknown'), mechanics.Conventions())
        chain = feature_chain.of_document(doc)
        self.assertEqual(chain.prefix_for('alpha'), 'work/')
        self.assertEqual(feature_chain.stacked_branch({'id': 42}, 9,
                         prefix=chain.prefix_for('alpha')), 'work/42-sur-9')
        self.assertIn('work/42-sur-9', feature_chain.wake_body(
            9, 'a' * 40, {'id': 42}, prefix=chain.prefix_for('alpha')))

    def test_rejects_unsafe_and_unknown_values(self):
        for entry in ('lot_branch_prefix: "x/../"', 'work_trailer: "bad: token"', 'unknown: x'):
            with self.subTest(entry=entry), self.assertRaises(mechanics.MechanicsError):
                self.document('projects:\n  alpha:\n    conventions:\n      ' + entry + '\n')

    def test_sweep_helpers_use_project_markers_and_partial_guard(self):
        merges = [{"message": "Merge branch 'work/42-change'\n\ntask-ref-partial: 42",
                   "ts": 2},
                  {"message": "task-ref: 42", "ts": 1}]
        cited = plan_git.merges_citing(merges, 42, trailer="task-ref", branch_prefix="work/")
        self.assertEqual(len(cited), 1)
        self.assertEqual(cited[0]["ts"], 1)
        self.assertEqual(len(plan_git.merges_partial(merges, 42, trailer="task-ref")), 1)
        self.assertEqual(plan_git.merges_citing(merges, 42), [])

    def test_delivery_markers_use_project_conventions(self):
        options = {'trailer': 'task-ref', 'branch_prefix': 'work/'}
        message = "Merge branch 'work/42-change'\n\ntask-ref: 43\ntask-ref-partial: 42"
        self.assertEqual(plan_git.cited_lots(message, **options), {43: 'ameesh-work'})
        self.assertEqual(plan_git.partial_lots(message, trailer='task-ref'), {42})
        self.assertEqual(plan_git.final_lots('task-ref: 43 final', trailer='task-ref'), {43})
        self.assertEqual(plan_git.merge_branch(message, branch_prefix='work/'), 'work/42-change')
        self.assertEqual(plan_git.cited_lots(message), {})

    def test_partial_marker_overrides_branch_and_explicit_trailer(self):
        message = ("Merge pull request #8 from owner/work/42-change\n\n"
                   "task-ref: 42\ntask-ref-partial: 42")
        self.assertEqual(plan_git.cited_lots(
            message, trailer='task-ref', branch_prefix='work/'), {})
        self.assertEqual(plan_git.merge_pr_number(message, branch_prefix='work/'), 8)
        self.assertEqual(plan_git.partial_lots(message, trailer='task-ref'), {42})

    def test_branch_prefix_is_interpreted_literally(self):
        message = "Merge branch 'workX42-change'"
        self.assertEqual(plan_git.cited_lots(message, branch_prefix='work.'), {})
        self.assertEqual(plan_git.cited_lots(
            "Merge branch 'work.42-change'", branch_prefix='work.'), {42: 'lot-branch'})

    def test_github_reads_project_markers_and_final(self):
        pr = {'headRefName': 'work/feature-x', 'body': 'task-ref: 42 final'}
        self.assertEqual(plan_github.packages_of_pr(pr, ['feature'], branch_prefix='work/'), ['feature'])
        self.assertEqual(plan_github.work_items_of_pr(pr, trailer='task-ref'), [42])
        self.assertEqual(plan_github.work_items_of_pr(pr), [])
        self.assertIsNone(plan_github._stage_reason(
            {'id': 42, 'branch': 'another'}, pr, ['owner/repo#1'], trailer='task-ref'))
        self.assertIsNotNone(plan_github._stage_reason(
            {'id': 42, 'branch': 'another'}, pr, ['owner/repo#1']))

    def test_github_refuses_conflicting_project_markers_before_reading_prs(self):
        doc = self.document('''projects:
  alpha:
    conventions:
      work_trailer: task-ref
  beta: {}
''')
        settings = SimpleNamespace(projects={'alpha': 'owner/repo', 'beta': 'owner/repo'})
        with mock.patch.object(plan_github, 'settings_of', return_value=settings), \
             mock.patch.object(mechanics, 'configured', return_value=doc), \
             mock.patch.object(plan_github, '_json') as read:
            with self.assertRaises(plan_github.GithubError):
                plan_github.sync_github(SimpleNamespace(cfg=object()), object(), 'owner/repo')
            read.assert_not_called()

    def test_sweeps_continue_when_canon_is_unreadable(self):
        settings = SimpleNamespace(projects={'alpha': 'owner/repo'})
        with mock.patch.object(plan_github, 'settings_of', return_value=settings), \
             mock.patch.object(mechanics, 'configured', side_effect=mechanics.MechanicsError('missing')), \
             mock.patch.object(plan_github, '_json', side_effect=RuntimeError('PR read')):
            with self.assertRaisesRegex(RuntimeError, 'PR read'):
                plan_github.sync_github(SimpleNamespace(cfg=object()), object(), 'owner/repo')

        store = mock.Mock()
        store.work.open_for_sweep.return_value = []
        store.progress.lot_milestones.return_value = []
        with mock.patch.object(plan_git.storage, 'of', return_value=store), \
             mock.patch.object(mechanics, 'configured', side_effect=mechanics.MechanicsError('missing')):
            self.assertEqual(plan_git.sync_branches(SimpleNamespace(cfg=object()))['results'], [])


if __name__ == '__main__':
    unittest.main()

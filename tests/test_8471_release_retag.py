import contextlib
import tempfile
import types
import unittest
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx

OLD, NEW = 'a' * 40, 'b' * 40
OLD_CHECKSUM, NEW_CHECKSUM = 'd' * 64, 'e' * 64
PROOF_VERSION = '11ck'


def proof_metadata(sha):
    return {
        'schema': nx.INVENTORY_SCHEMA, 'project': 'nexlink',
        'version': PROOF_VERSION, 'sha': sha, 'cutoff_at': 100.0,
        'request_event': 1, 'snapshot_event': 2,
        'requested_at': 900.0, 'taken_at': 950.0,
        'targets': {target: nx.STAGING_DATABASES[target]
                    for target in sorted(nx.STAGING_DATABASES)},
        'digest': 'f' * 64,
    }


def stored_preflight(sha, migrations):
    return {
        'migration_safety': [],
        'migrations': migrations,
        'staging_migration_guard': True,
        'migration_inventory': nx.INVENTORY_PROOF,
        'migration_sha': sha,
        'inventory_proof': proof_metadata(sha),
    }


class RetagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=self.tmp.name)
        self.project = rc.ProjectRelease('nexlink', '/unused', model='nexlink',
                                         staging_handoff='bureau')
        migrations = [{'target': 'hub', 'version': 541, 'name': '541_new',
                       'checksum': NEW_CHECKSUM}]
        self.handoff = dict(
            to='bureau', at=1, deadline=3600, reported=True,
            rejected={'5': 'attested commit aaaa is not the frozen candidate aaaa'},
            migrations=migrations,
            instructions='old handoff on %s --migration hub:541:%s'
                         % (OLD, NEW_CHECKSUM))
        self.pending = dict(version='11ck', sha=OLD, main='c' * 40, tag='release-11ck',
                            integration='integration/release-11ck', handoff=self.handoff,
                            cutoff_at=100, inventory_proof_sha=OLD,
                            handoff_preflight=stored_preflight(OLD, migrations))
        rc.save_state(self.cfg, {'schema': rc.SCHEMA, 'projects': {'nexlink': {'pending_nexlink': self.pending}}})
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tag = self.stack.enter_context(mock.patch.object(nx, 'release_tags', return_value={'11ck': NEW}))
        self.stack.enter_context(mock.patch.object(rc, 'commit_of', return_value=NEW))
        self.git = self.stack.enter_context(mock.patch.object(rc, '_git', side_effect=self.git_result))
        self.stack.enter_context(mock.patch.object(nx, 'ci_plan', return_value={'parts': [{'workflow': 'sql.yml'}]}))
        self.run = {'headSha': NEW, 'headBranch': self.pending['integration'], 'event': 'workflow_dispatch',
                    'status': 'completed', 'conclusion': 'success', 'createdAt': '2026-01-01', 'databaseId': 1}
        self.runs = self.stack.enter_context(mock.patch.object(nx, 'runs', return_value=[self.run]))
        self.stack.enter_context(mock.patch.object(nx, 'staging_jobs', return_value=['deploy']))
        self.stack.enter_context(mock.patch.object(nx, 'staging_migration_preflight',
                                                   return_value=[]))
        self.announce = self.stack.enter_context(
            mock.patch.object(nx, '_announce', return_value={'bureau': True}))
        self.paths = '.ameesh/staging-migrations.json\0'

    def git_result(self, repo, *args, **kwargs):
        return types.SimpleNamespace(returncode=0, stdout=self.paths if args[0] == 'diff' else '')

    def retag(self):
        return nx.retag(self.cfg, None, self.project, version='11ck', sha=NEW,
                        reason='migration declaration', actor='pilot', now=1)

    def saved(self):
        return rc.load_state(self.cfg)['projects']['nexlink']['pending_nexlink']

    def test_accept_and_reject_old_attestation(self):
        self.retag()
        pending = self.saved()
        self.assertEqual(pending['sha'], NEW)
        self.assertEqual(pending['retags'][0]['old_sha'], OLD)
        self.assertEqual(pending['inventory_proof_sha'], OLD)
        self.assertEqual(pending['handoff_preflight']['migration_sha'], NEW)
        self.assertEqual(nx.verify_attestation(self.project, pending, {'sha': OLD})[0], 'reject')

    def test_retag_refuses_without_complete_inventory_proof(self):
        pending = dict(self.pending, handoff_preflight={
            'migrations': [], 'migration_safety': [],
            'staging_migration_guard': True, 'migration_base': 'c' * 40})
        rc.save_state(self.cfg, {'schema': rc.SCHEMA, 'projects': {
            'nexlink': {'pending_nexlink': pending}}})
        with self.assertRaisesRegex(rc.ReleaseError, 'complete staging inventory proof'):
            self.retag()
        self.assertEqual(self.saved()['sha'], OLD)

    def test_retag_refreshes_the_handoff_and_reannounces_it(self):
        """#8477: the bureau gets the new head's migrations and command, and
        the refusals are re-examined instead of ignored forever."""
        self.retag()
        handoff = self.saved()['handoff']
        self.assertEqual(handoff['rejected'], {})
        self.assertEqual(handoff['migrations'], self.handoff['migrations'])
        self.assertNotIn('waiting', handoff)
        self.assertIn(NEW, handoff['instructions'])
        self.assertIn('--migration hub:541:' + NEW_CHECKSUM, handoff['instructions'])
        self.assertNotIn(OLD_CHECKSUM, handoff['instructions'])
        self.assertTrue(handoff['reported'])
        body = self.announce.call_args.args[3]
        self.assertIn('re-tag déclaré', body)
        self.assertIn(NEW, body)
        self.assertIn('--migration hub:541:' + NEW_CHECKSUM, body)
        self.assertNotIn(OLD_CHECKSUM, body)
        self.assertEqual(self.announce.call_args.kwargs['also'], ('bureau',))

    def test_retag_leaves_the_handoff_due_when_the_bureau_was_not_reached(self):
        """#8477: a failed delivery keeps `reported` false, so the next tick
        re-sends the refreshed instructions (`_handoff_reannounce`)."""
        self.announce.return_value = {}
        self.retag()
        handoff = self.saved()['handoff']
        self.assertFalse(handoff['reported'])
        self.assertIn('--migration hub:541:' + NEW_CHECKSUM, handoff['instructions'])

    def test_forbidden_delta(self):
        self.paths = 'src/app.py\0'
        with self.assertRaises(rc.ReleaseError): self.retag()
        self.assertEqual(self.saved()['sha'], OLD)

    def test_red_ci(self):
        self.run['conclusion'] = 'failure'
        with self.assertRaises(rc.ReleaseError): self.retag()
        self.assertEqual(self.saved()['sha'], OLD)

    def test_missing_tag(self):
        self.tag.return_value = {}
        with self.assertRaises(rc.ReleaseError): self.retag()
        self.assertEqual(self.saved()['sha'], OLD)

class StaleIntegrationTests(unittest.TestCase):
    def test_fetch_refreshes_integration_before_planning(self):
        import subprocess
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def git(where, *args):
                return subprocess.run(['git', '-C', str(where), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            remote = root / 'remote.git'
            subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
            author = root / 'author'
            subprocess.run(['git', 'clone', str(remote), str(author)], check=True, capture_output=True)
            git(author, 'config', 'user.name', 'Test')
            git(author, 'config', 'user.email', 'test@example.com')
            (author / '.ameesh').mkdir()
            path = author / '.ameesh' / 'staging-migrations.json'
            path.write_text('old')
            git(author, 'add', '.')
            git(author, 'commit', '-m', 'old')
            old = git(author, 'rev-parse', 'HEAD')
            ref = 'integration/release-11ck'
            git(author, 'push', 'origin', 'HEAD:refs/heads/' + ref)
            clone = root / 'clone'
            subprocess.run(['git', 'clone', str(remote), str(clone)], check=True, capture_output=True)
            git(clone, 'fetch', 'origin', '+refs/heads/' + ref + ':refs/remotes/origin/' + ref)
            path.write_text('new')
            git(author, 'commit', '-am', 'new')
            new = git(author, 'rev-parse', 'HEAD')
            git(author, 'tag', 'release-11ck')
            git(author, 'push', 'origin', 'HEAD:refs/heads/' + ref, 'refs/tags/release-11ck')
            self.assertEqual(git(clone, 'rev-parse', 'refs/remotes/origin/' + ref), old)
            project = rc.ProjectRelease('nexlink', str(clone), model='nexlink',
                                        staging_handoff='agent')
            cfg = types.SimpleNamespace(state_dir=str(root / 'state'))
            pending = dict(version='11ck', sha=old, main=old, integration=ref,
                           tag='release-11ck', cutoff_at=100,
                           inventory_proof_sha=old,
                           handoff_preflight=stored_preflight(old, []),
                           handoff={'to': 'agent', 'at': 1, 'deadline': 3600,
                                    'reported': True, 'rejected': {},
                                    'migrations': [], 'instructions': 'old'})
            rc.save_state(cfg, {'schema': rc.SCHEMA, 'projects': {'nexlink': {'pending_nexlink': pending}}})
            run = dict(headSha=new, headBranch=ref, event='workflow_dispatch', status='completed',
                       conclusion='success', createdAt='2026-01-01')
            def plan(project, candidate):
                self.assertEqual(git(clone, 'rev-parse', 'refs/remotes/origin/' + ref), new)
                return {'parts': [{'workflow': 'sql.yml'}]}
            with mock.patch.object(nx, 'ci_plan', side_effect=plan), \
                 mock.patch.object(nx, 'runs', return_value=[run]), \
                 mock.patch.object(nx, 'staging_jobs', return_value=['deploy']), \
                 mock.patch.object(nx, 'staging_migration_preflight', return_value=[]), \
                 mock.patch.object(nx, '_announce'):
                nx.retag(cfg, None, project, version='11ck', sha=new,
                         reason='fix declaration', actor='pilot', now=1)
            self.assertEqual(rc.load_state(cfg)['projects']['nexlink']['pending_nexlink']['sha'], new)

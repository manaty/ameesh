# SPDX-License-Identifier: AGPL-3.0-only
"""#9725 : bundle du head admis, spool privé, jeton à usage unique, E/S bornées.

Les scripts producteur/consommateur sont exécutés réellement sous /bin/sh et
python3 contre un petit serveur HTTP et un vrai dépôt git : la preuve ne dépend
pas de Kubernetes (le témoin kind est un test séparé, plus lourd).
"""
import base64
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import db
from ameesh import relay as relay_mod
from ameesh import sandbox_workspace as sw
from ameesh.relay import Refused, Relay, RelayConfig
from ameesh.sandbox_turn import SandboxTurn
from ameesh.storage.postgres import sandbox as s1
from ameesh.storage.postgres import turn_admission as s3
from ameesh import storage

from . import test_4872_turn_admission as admission_fixture
from . import test_sandbox_turn as turn_tests
from .support import PgTestCase

HEAD = 'a' * 40
IMAGE = 'registry/reviewer@sha256:' + 'a' * 64


def git(repo, *args):
    proc = subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True,
                          check=True)
    return proc.stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='ameesh-workspace-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.repo = str(self.root / 'repo')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.email', 'banc@example.invalid')
        git(self.repo, 'config', 'user.name', 'banc')
        (Path(self.repo) / 'file.txt').write_text('one\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'one')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'remote', 'add', 'origin', 'https://github.com/manaty/ameesh.git')

    def scope(self, **overrides):
        value = {'schema': 'ameesh-sandbox-scope/1', 'repository': 'manaty/ameesh',
                 'head': self.head}
        value.update(overrides)
        return value

    def bundle(self):
        destination = str(self.root / 'workspace.bundle')
        return sw.build_bundle(self.repo, self.head, destination), destination


class BundleTest(RepoCase):
    def test_bundle_is_a_shallow_checkout_of_the_admitted_head(self):
        built, destination = self.bundle()
        self.assertGreater(built['size'], 0)
        clone = str(self.root / 'clone')
        subprocess.run(['git', 'clone', '-q', destination, clone], check=True)
        self.assertEqual(git(clone, 'rev-parse', 'HEAD'), self.head)
        self.assertEqual(git(clone, 'show', '-s', '--format=%s', 'HEAD'), 'one')

    def test_unknown_head_is_refused(self):
        with self.assertRaises(sw.WorkspaceError) as caught:
            sw.build_bundle(self.repo, 'b' * 40, str(self.root / 'x.bundle'))
        self.assertEqual(caught.exception.code, 'workspace-head-missing')

    def test_size_is_bounded(self):
        with self.assertRaises(sw.WorkspaceError) as caught:
            sw.build_bundle(self.repo, self.head, str(self.root / 'x.bundle'),
                            max_bytes=10)
        self.assertEqual(caught.exception.code, 'workspace-bundle-too-large')
        self.assertFalse((self.root / 'x.bundle').exists())

    def test_repository_normalization(self):
        self.assertEqual(sw.repository_of('https://github.com/Manaty/Ameesh.git'),
                         'manaty/ameesh')
        self.assertEqual(sw.repository_of('git@github.com:manaty/ameesh.git'), 'manaty/ameesh')
        self.assertEqual(sw.repository_of('ssh://git@github.com/manaty/ameesh'), 'manaty/ameesh')
        # `removeprefix`-style suffix only: a repository name may contain `.git`.
        self.assertEqual(sw.repository_of('https://github.com/manaty/x.github.io.git'),
                         'manaty/x.github.io')
        self.assertEqual(sw.repository_of('https://example.invalid/a'), '')

    def test_scope_problems_are_closed(self):
        self.assertEqual(sw.scope_problems(self.scope()), [])
        self.assertIn('scope.head', ' '.join(sw.scope_problems(self.scope(head='nope'))))
        self.assertIn('scope.repository',
                      ' '.join(sw.scope_problems(self.scope(repository='../x'))))


class HostCheckTest(unittest.TestCase):
    def test_loopback_and_this_host_are_local(self):
        self.assertTrue(sw.is_local_url('http://127.0.0.1:8080/api/exec/v1/llm'))
        self.assertTrue(sw.is_local_url('http://[::1]:8080/'))
        self.assertFalse(sw.is_local_url('http://192.0.2.1:8080/'))
        self.assertFalse(sw.is_local_url('http://example.invalid/'))
        for bad in ('ftp://127.0.0.1/', 'http://user:pw@127.0.0.1/', 'http://127.0.0.1/?q=1'):
            self.assertFalse(sw.is_local_url(bad), bad)


class PrepareTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.spool = str(self.root / 'spool')
        self.relay_url = 'http://127.0.0.1:1/api/exec/v1/llm'

    def prepare(self, **overrides):
        values = dict(repo=self.repo, turn_id='turn-1', scope=self.scope(),
                      relay_url=self.relay_url, root=self.spool)
        values.update(overrides)
        return sw.prepare(**values)

    def test_spool_is_private_and_reused_turn_starts_clean(self):
        prepared = self.prepare()
        directory = Path(prepared['spool'])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        bundle = Path(prepared['bundle'])
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        manifest = json.loads((directory / sw.MANIFEST_NAME).read_text())
        self.assertEqual(manifest['head'], self.head)
        self.assertEqual(manifest['turn_id'], 'turn-1')
        (directory / 'stale.txt').write_text('dirty')
        again = self.prepare()
        self.assertFalse((Path(again['spool']) / 'stale.txt').exists())

    def test_remote_relay_is_refused_before_any_bundle(self):
        with self.assertRaises(sw.WorkspaceError) as caught:
            self.prepare(relay_url='http://192.0.2.1:1/api')
        self.assertEqual(caught.exception.code, 'workspace-host-mismatch')
        self.assertFalse(os.path.exists(self.spool))

    def test_repository_mismatch_is_refused(self):
        with self.assertRaises(sw.WorkspaceError) as caught:
            self.prepare(scope=self.scope(repository='autre/depot'))
        self.assertEqual(caught.exception.code, 'workspace-repository-mismatch')

    def test_traversing_turn_id_is_refused(self):
        with self.assertRaises(sw.WorkspaceError) as caught:
            self.prepare(turn_id='../escape')
        self.assertEqual(caught.exception.code, 'workspace-turn-invalid')
        self.assertFalse((self.root / 'escape').exists())

    def test_discard_and_prune(self):
        prepared = self.prepare()
        self.assertTrue(sw.discard(self.spool, 'turn-1'))
        self.assertFalse(os.path.exists(prepared['spool']))
        again = self.prepare()
        os.utime(again['spool'], (time.time() - sw.SPOOL_TTL_S - 10,) * 2)
        self.assertEqual(sw.prune(self.spool), 1)
        self.assertFalse(os.path.exists(again['spool']))

    def test_prune_reclaims_crashed_staging_and_prepare_sweeps(self):
        self.prepare()
        old = time.time() - sw.SPOOL_TTL_S - 10
        crashed = Path(self.spool) / '.prepare-crashed'
        crashed.mkdir()
        os.utime(crashed, (old, old))
        recent = Path(self.spool) / '.prepare-recent'
        recent.mkdir()
        self.assertEqual(sw.prune(self.spool), 1)
        self.assertFalse(crashed.exists())
        self.assertTrue(recent.exists())
        # A builder start also sweeps a leftover staging directory.
        crashed_again = Path(self.spool) / '.prepare-crashed-2'
        crashed_again.mkdir()
        os.utime(crashed_again, (old, old))
        self.prepare()
        self.assertFalse(crashed_again.exists())


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.state
        state['paths'].append(self.path)
        if state['status'] != 200:
            self.send_response(state['status'])
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        payload = state['payload']
        self.send_response(200)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ScriptCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.server.state = {'payload': b'', 'status': 200, 'paths': []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.secret = self.root / 'secret'
        self.secret.mkdir(mode=0o700)

    @property
    def url(self):
        return 'http://127.0.0.1:%d/workspace/turn-1/bundle' % self.server.server_port


class ProducerScriptTest(ScriptCase):
    def run_producer(self, **overrides):
        built, bundle = self.bundle()
        self.server.state['payload'] = Path(bundle).read_bytes()
        (self.secret / 'workspace_token').write_text('amsw1.' + 'A' * 43)
        target = self.root / 'workspaces' / 'turns' / 'turn-1' / 'workspace'
        result = self.root / 'results' / 'turns' / 'turn-1' / 'result'
        env = dict(os.environ,
                   AMEESH_WORKSPACE_HEAD=self.head,
                   AMEESH_WORKSPACE_REPOSITORY='manaty/ameesh',
                   AMEESH_WORKSPACE_BUNDLE_URL=self.url,
                   AMEESH_WORKSPACE_MAX_BYTES=str(sw.MAX_BUNDLE_BYTES),
                   AMEESH_WORKSPACE_TARGET=str(target),
                   AMEESH_RESULT_TARGET=str(result),
                   AMEESH_SECRET_DIR=str(self.secret))
        env.update(overrides)
        proc = subprocess.run(['/bin/sh', '-c', sw.PRODUCER_SCRIPT], env=env,
                              capture_output=True, text=True, timeout=120)
        return proc, target, result

    def test_script_checks_out_the_head_and_recreates_the_result_dir(self):
        (self.root / 'results' / 'turns' / 'turn-1' / 'result').mkdir(parents=True)
        stale = self.root / 'results' / 'turns' / 'turn-1' / 'result' / 'stale'
        stale.write_text('old')
        proc, target, result = self.run_producer()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(git(str(target), 'rev-parse', 'HEAD'), self.head)
        self.assertEqual(git(str(target), 'remote', 'get-url', 'origin'),
                         'https://github.com/manaty/ameesh.git')
        self.assertFalse(stale.exists())
        self.assertEqual(result.stat().st_mode & 0o777, 0o770)
        self.assertEqual(len(self.server.state['paths']), 1)

    def test_wrong_head_fails_the_init(self):
        proc, target, _ = self.run_producer(AMEESH_WORKSPACE_HEAD='b' * 40)
        self.assertNotEqual(proc.returncode, 0)

    def test_too_large_bundle_fails_the_init(self):
        proc, target, _ = self.run_producer(AMEESH_WORKSPACE_MAX_BYTES='10')
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('bundle too large', proc.stderr)
        self.assertFalse(target.exists())

    def test_missing_token_fails_before_any_fetch(self):
        proc, _, _ = self.run_producer(AMEESH_SECRET_DIR=str(self.root / 'absent'))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('token missing', proc.stderr)
        self.assertEqual(self.server.state['paths'], [])

    def test_replay_is_refused_after_the_first_serve(self):
        # The relay consumes the token and removes the spool on the first
        # transfer: a second GET with the same path is a 404.
        prepared = sw.prepare(repo=self.repo, turn_id='turn-1', scope=self.scope(),
                              relay_url=self.url, root=str(self.root / 'spool'))
        expected = Path(prepared['bundle']).read_bytes()
        handler = _ServeHandler()
        sw.serve(handler, str(self.root / 'spool'), 'turn-1')
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.wfile.getvalue(), expected)
        with self.assertRaises(sw.WorkspaceError) as caught:
            sw.serve(_ServeHandler(), str(self.root / 'spool'), 'turn-1')
        self.assertEqual(caught.exception.code, 'workspace-bundle-missing')


class _ServeHandler:
    def __init__(self):
        self.headers = {}
        self.wfile = io.BytesIO()
        self.status = None
        self.close_connection = False

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.headers[name] = value

    def end_headers(self):
        pass


class ConsumerScriptTest(unittest.TestCase):
    def run_consumer(self, root, sub, limit=sw.MAX_DIFF_BYTES):
        env = dict(os.environ, AMEESH_RESULT_ROOT=str(root), AMEESH_RESULT_SUB=sub,
                   AMEESH_RESULT_MAX=str(limit))
        return subprocess.run([sys.executable, '-c', sw.CONSUMER_SCRIPT], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_consumer_prints_the_three_bounded_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'turn-1'
            target.mkdir()
            meta = {'schema': 'ameesh-workspace-diff/1', 'head': HEAD}
            (target / 'meta.json').write_text(json.dumps(meta))
            (target / 'status.txt').write_bytes(b' M f\n')
            (target / 'diff.patch').write_bytes(b'diff\n')
            proc = self.run_consumer(folder, 'turn-1')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            value = json.loads(proc.stdout)
            self.assertEqual(value['meta'], meta)
            self.assertEqual(base64.b64decode(value['status']), b' M f\n')
            self.assertEqual(base64.b64decode(value['diff']), b'diff\n')

    def test_consumer_refuses_an_oversize_file(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'turn-1'
            target.mkdir()
            (target / 'meta.json').write_text('{}')
            (target / 'status.txt').write_bytes(b'x' * 20)
            (target / 'diff.patch').write_bytes(b'')
            proc = self.run_consumer(folder, 'turn-1', limit=10)
            self.assertNotEqual(proc.returncode, 0)

    def test_consumer_refuses_a_missing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = self.run_consumer(folder, 'absent')
            self.assertNotEqual(proc.returncode, 0)


class SandboxFixture(PgTestCase):
    """A live S1/S3 turn with a real PostgreSQL database (as #5217 tests)."""

    def setUp(self):
        super().setUp()
        for table in ('tranche_relay_requests', 'sandbox_results', 'sandbox_turns',
                      'tranche_events', 'tranche_reservations', 'tranche_limits',
                      'account_reservations', 'account_budgets', 'turn_costs',
                      'spend_pending'):
            self.db.execute('delete from ' + table)
        storage.of(self.db).budgets.account_put('provider', 100, actor='human:t')
        s3.tranche_create(self.db, 'migration', 'project', 50, starts_at='2026-01-01',
                          actor='human:t', admitted_ref='decision:1')
        self.envelope = admission_fixture.TurnAdmissionTest.snapshot(self)
        self.envelope.update(image_digest=IMAGE.split('@')[1], profile_ref='profile',
                             placement_ref='place')
        self.envelope['limits'].update(turns=1, tool_calls=10, capabilities={})
        self.adapter = SandboxTurn(self.db, turn_tests.context())
        self.db.execute("update agent_registry set turns=0, status='running'"
                        " where name='agent'")
        self.db.execute("insert into spend_pending (agent,start_index,turn_id)"
                        " values ('agent',0,'turn-key')")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.adapter.close)

    def admit(self):
        return self.adapter.admit(21, snapshot=self.envelope,
                                  billing_account='provider', tranche_id='migration')

    def host(self):
        return self.db.query("select host from agent_registry where name = 'agent'")[0]['host']

    def set_deadline(self, sql):
        # `deadline_ts` is part of the immutable admission: bypass the guard in
        # the same psql session, exactly as a maintenance script would.
        self.db.script("set session_replication_role = replica;\n"
                       + sql + "\nset session_replication_role = origin;")


class WorkspaceTokenTest(SandboxFixture):

    def issue(self, **overrides):
        values = dict(agent='agent', owner='owner', epoch=7,
                      turn_id=self.adapter.turn_id, host=self.host())
        values.update(overrides)
        return sw.issue(self.db, **values)

    def test_token_is_single_use_and_bound_to_the_live_turn(self):
        self.admit()
        token, identity = self.issue()
        self.assertTrue(token.startswith(sw.PREFIX))
        self.assertEqual(identity.turn, self.adapter.turn_id)
        seen = sw.Tokens(self.db).verify(token)
        self.assertEqual(seen.turn, self.adapter.turn_id)
        self.assertEqual(seen.agent, 'agent')
        with self.assertRaises(relay_mod.TokenError):
            sw.Tokens(self.db).verify(token)

    def test_token_is_refused_after_the_deadline(self):
        # A one-second admission: the token is issued live, then the DB clock
        # closes the turn and the same bearer is refused.
        self.envelope['limits']['turn_seconds'] = 1
        self.admit()
        token, _ = self.issue()
        time.sleep(1.2)
        with self.assertRaises(relay_mod.TokenError):
            sw.Tokens(self.db).verify(token)

    def test_token_is_refused_on_another_host(self):
        self.admit()
        with self.assertRaises(s1.Refusal):
            self.issue(host='another-host')

    def test_purge_only_removes_long_dead_tokens(self):
        self.admit()
        token, _ = self.issue()
        self.assertEqual(sw.purge(self.db, days=1), 0)
        self.set_deadline("update sandbox_turns set deadline_ts = now() - interval '2 days'"
                          " where turn_id = '%s';" % self.adapter.turn_id)
        self.assertEqual(sw.purge(self.db, days=1), 1)
        self.assertEqual(self.db.query("select * from sandbox_workspace_tokens"), [])


class RelayRouteTest(SandboxFixture):
    def relay(self, spool):
        cfg = SimpleNamespace(state_dir=str(Path(spool).parent))
        relay = Relay(verifier=mock.Mock(), policy=mock.Mock(), db=self.db, cfg=cfg,
                      config=RelayConfig(workspace_spool=spool), prices={})
        return relay

    def test_route_serves_once_and_refuses_a_replay(self):
        self.admit()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = os.path.join(temp.name, 'repo')
        os.makedirs(repo)
        git(repo, 'init', '-q')
        git(repo, 'config', 'user.email', 'banc@example.invalid')
        git(repo, 'config', 'user.name', 'banc')
        Path(repo, 'f').write_text('one')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'one')
        head = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'remote', 'add', 'origin', 'https://github.com/manaty/ameesh.git')
        scope = {'schema': 'ameesh-sandbox-scope/1', 'repository': 'manaty/ameesh',
                 'head': head}
        spool = os.path.join(temp.name, 'spool')
        relay = self.relay(spool)
        sw.prepare(repo=repo, turn_id=self.adapter.turn_id, scope=scope,
                   relay_url='http://127.0.0.1:1/api/exec/v1/llm', root=spool)
        token, _ = sw.issue(self.db, agent='agent', owner='owner', epoch=7,
                            turn_id=self.adapter.turn_id, host=self.host())
        handler = _RelayHandler('/api/exec/v1/llm/workspace/%s/bundle' % self.adapter.turn_id,
                                token)
        relay._workspace_bundle(handler)
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.wfile.getvalue())
        self.assertFalse(os.path.exists(os.path.join(spool, self.adapter.turn_id)))
        replay = _RelayHandler(handler.path, token)
        with self.assertRaises(Refused) as caught:
            relay._workspace_bundle(replay)
        self.assertEqual(caught.exception.status, 403)

    def test_route_refuses_a_token_for_another_turn(self):
        self.admit()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        relay = self.relay(os.path.join(temp.name, 'spool'))
        token, _ = sw.issue(self.db, agent='agent', owner='owner', epoch=7,
                            turn_id=self.adapter.turn_id, host=self.host())
        handler = _RelayHandler('/api/exec/v1/llm/workspace/other/bundle', token)
        with self.assertRaises(Refused) as caught:
            relay._workspace_bundle(handler)
        self.assertEqual(caught.exception.status, 403)

    def test_route_returns_503_when_token_verification_hits_the_database(self):
        # B du paquet #9730 (#8511) : une DbError pendant la vérification du
        # jeton doit donner le 503 prévu, jamais un NameError sur l'import
        # local `db_mod` manquant.
        self.admit()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        relay = self.relay(os.path.join(temp.name, 'spool'))
        token, _ = sw.issue(self.db, agent='agent', owner='owner', epoch=7,
                            turn_id=self.adapter.turn_id, host=self.host())
        handler = _RelayHandler('/api/exec/v1/llm/workspace/%s/bundle' % self.adapter.turn_id,
                                token)
        with mock.patch.object(sw.Tokens, 'verify',
                               side_effect=db.DbError('base indisponible')):
            with self.assertRaises(Refused) as caught:
                relay._workspace_bundle(handler)
        self.assertEqual(caught.exception.status, 503)


class _RelayHandler(_ServeHandler):
    def __init__(self, path, token):
        super().__init__()
        self.path = path
        self.command = 'GET'
        self.headers = {'authorization': 'Bearer ' + token}


if __name__ == '__main__':
    unittest.main()

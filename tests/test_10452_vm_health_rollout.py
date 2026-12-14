# SPDX-License-Identifier: AGPL-3.0-only
"""#10452: VM health must not turn red while a staging rollout restarts runners.

`vm.sh installer` flips `venv-courant` in one rename, then `redemarrer`
restarts the runners one by one, each draining its turn. Until its turn, a
runner still runs the previous versioned venv and the verifier refused it:
`runners-before:ValueError` 189 times on one VM on 13/12, grouped at the
staging hours. Such a runner (execute mode, started before the flip, on a
sibling `venv-*`, at most ROLLOUT_S after the flip) is now a bounded rollout
transition; a runner started after the flip on the old venv, a stale one
past the bound, or a dry-run one still refuses. With no runner proven at
all, the read is inconclusive and the previous receipt is left to expire.
"""
from __future__ import annotations

import contextlib
import functools
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import support  # isolate the session environment

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'vm_health_10452', ROOT / 'deploy/vm-adapter/remote/checks/health.py')
health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(health)

NEW, OLD = 'ameesh-runner-agent@new.service', 'ameesh-runner-agent@old.service'
PIDS = {NEW: 4101, OLD: 4202}
BTIME = 1_000_000
TICK = os.sysconf('SC_CLK_TCK')
STALE = "le processus vivant n'exécute pas le venv courant"


class Rollout:
    """A fake share (stable venv, two versioned venvs, `venv-courant`) and /proc."""

    def __init__(self, root, *, flipped_ago=600):
        self.share = root / 'share'
        self.venv = self.share / 'venv'
        for name in ('venv', 'venv-old/bin', 'venv-new/bin'):
            (self.share / name).mkdir(parents=True)
        self.live = (self.share / 'venv-new').resolve()
        current = self.share / 'venv-courant'
        current.symlink_to('venv-new')
        self.flipped = time.time() - flipped_ago
        os.utime(current, (self.flipped, self.flipped), follow_symlinks=False)
        self.proc = root / 'proc'
        self.proc.mkdir()
        (self.proc / 'stat').write_text('cpu  1 2 3\nbtime %d\nprocesses 9\n' % BTIME)
        self.verifier = SimpleNamespace(venv_installe=self.venv_installe,
                                        verifier=mock.Mock(side_effect=self.verify))

    def venv_installe(self, venv):
        return self.live

    def verify(self, pid, venv):
        # The real venv-processus rule: the concrete interpreter must live in
        # the live venv, whatever happens to the process afterwards.
        argv0 = (self.proc / pid / 'cmdline').read_bytes().split(b'\0')[0]
        if Path(os.fsdecode(argv0)).parent.resolve() != self.live / 'bin':
            raise ValueError(STALE)

    def runner(self, unit, venv_name, *, started, mode=('execute',)):
        pid = str(PIDS[unit])
        directory = self.proc / pid
        directory.mkdir(exist_ok=True)
        python = self.share / venv_name / 'bin/python3'
        argv = [str(python), str(self.share / venv_name / 'bin/ameesh'), 'run',
                '--runner-id', 'runner-%s@vm' % unit.split('@')[1].split('.')[0]]
        if mode == ('dry-run',):
            argv.append('--dry-run')
        directory.joinpath('cmdline').write_bytes(
            b'\0'.join(os.fsencode(arg) for arg in argv) + b'\0')
        ticks = int((started - BTIME) * TICK)
        fields = ['S'] + ['0'] * 18 + [str(ticks)] + ['0'] * 10
        directory.joinpath('stat').write_text('%s (ameesh) %s\n' % (pid, ' '.join(fields)))

    def show(self, argv, end, **kw):
        unit = argv[3]
        return ('MainPID=%d\nActiveState=active\nSubState=running\n'
                'NeedDaemonReload=no\nResult=success\n'
                'InactiveEnterTimestampMonotonic=0\n' % PIDS[unit])

    def state(self, unit):
        return health.runner_state(unit, self.venv, self.verifier, time.monotonic() + 5,
                                   proc=self.proc, run=self.show)


class RolloutStateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_a_runner_waiting_its_restart_on_the_old_venv_is_a_transition(self):
        fake = Rollout(self.root)
        fake.runner(OLD, 'venv-old', started=fake.flipped - 3600)
        self.assertIsNone(fake.state(OLD))
        fake.verifier.verifier.assert_not_called()

    def test_a_restarted_runner_on_the_live_venv_is_proven(self):
        fake = Rollout(self.root)
        fake.runner(NEW, 'venv-new', started=fake.flipped + 30)
        self.assertEqual(fake.state(NEW), (PIDS[NEW], 'execute', 'runner-new@vm'))
        fake.verifier.verifier.assert_called_once_with(str(PIDS[NEW]), fake.venv)

    def test_old_venv_outside_a_bounded_rollout_is_still_refused(self):
        cases = (
            # Started after the flip: the launcher should have taken the new venv.
            dict(flipped_ago=600, started=lambda f: f + 60, venv='venv-old', mode=('execute',)),
            # Flip older than the rollout bound: a stale process.
            dict(flipped_ago=health.ROLLOUT_S + 60, started=lambda f: f - 60,
                 venv='venv-old', mode=('execute',)),
            # A dry-run runner is never a transition.
            dict(flipped_ago=600, started=lambda f: f - 60, venv='venv-old', mode=('dry-run',)),
        )
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                root = self.root / str(index)
                root.mkdir()
                fake = Rollout(root, flipped_ago=case['flipped_ago'])
                fake.runner(OLD, case['venv'], started=case['started'](fake.flipped),
                            mode=case['mode'])
                with self.assertRaisesRegex(ValueError, STALE):
                    fake.state(OLD)

    def test_an_interpreter_outside_the_sibling_venvs_is_refused(self):
        fake = Rollout(self.root)
        fake.runner(OLD, 'venv-old', started=fake.flipped - 60)
        argv = b'/usr/bin/python3\0/usr/bin/ameesh\0run\0--runner-id\0runner-old@vm\0'
        (fake.proc / str(PIDS[OLD]) / 'cmdline').write_bytes(argv)
        with self.assertRaisesRegex(ValueError, STALE):
            fake.state(OLD)

    def test_no_flip_link_means_no_rollout(self):
        fake = Rollout(self.root)
        (fake.share / 'venv-courant').unlink()
        fake.runner(OLD, 'venv-old', started=fake.flipped - 60)
        with self.assertRaisesRegex(ValueError, STALE):
            fake.state(OLD)


class RolloutProducerTest(unittest.TestCase):
    """The staging race end to end: produce() during a rolling restart."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fake = Rollout(self.root)
        self.boot = self.root / 'boot'
        self.boot.write_text('boot\n')
        self.receipt = self.root / 'health.json'
        self.card = dict(venv=str(self.fake.venv), verifier='/verifier.py',
                         environment_file='/env', receipt=str(self.receipt))
        self.units = [NEW, OLD]
        self.rows = [dict(name='new', lease_owner='runner-new@vm', status='idle',
                          runner_seen_owner='runner-new@vm', runner_seen_host='vm',
                          lease_expires_ts=time.time() + 60)]

    def command(self, argv, end, **kw):
        if 'list-units' in argv:
            return json.dumps([dict(unit=unit, active='active') for unit in self.units])
        if 'default.target' in argv:
            return ' '.join(self.units) + '\n'
        if 'show' in argv and '--property=Id,ActiveState,UnitFileState' in argv:
            return '\n\n'.join('Id=%s\nActiveState=active\nUnitFileState=enabled' % unit
                               for unit in self.units) + '\n'
        if 'show' in argv:
            return self.fake.show(argv, end)
        if '-c' in argv:
            return json.dumps(dict(version='1.2.3',
                                   source={'url': 'file:///src-' + 'a' * 40}))
        if 'list' in argv:
            return json.dumps(self.rows)
        return ''

    def produce(self):
        spec = SimpleNamespace(loader=SimpleNamespace(exec_module=mock.Mock()))
        state = functools.partial(health.runner_state, proc=self.fake.proc,
                                  run=self.fake.show)
        stderr = io.StringIO()
        with mock.patch.object(health.os, 'geteuid', return_value=1000), \
                mock.patch.object(health.importlib.util, 'spec_from_file_location',
                                  return_value=spec), \
                mock.patch.object(health.importlib.util, 'module_from_spec',
                                  return_value=self.fake.verifier), \
                mock.patch.object(health, 'runner_state', side_effect=state), \
                mock.patch.object(health, 'command', side_effect=self.command), \
                contextlib.redirect_stderr(stderr):
            code = health.produce(boot=self.boot, reader=lambda *args: self.card)
        return code, stderr.getvalue()

    def test_mid_wave_publishes_the_restarted_runner_green(self):
        self.fake.runner(NEW, 'venv-new', started=self.fake.flipped + 30)
        self.fake.runner(OLD, 'venv-old', started=self.fake.flipped - 3600)
        code, output = self.produce()
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual((code, output), (0, ''), receipt)
        self.assertTrue(receipt['version_mode'] and receipt['doctor'])
        self.assertEqual(receipt['venv'], str(self.fake.live))
        self.assertEqual(receipt['pids'], [PIDS[NEW]])

    def test_right_after_the_flip_nothing_is_proven_and_nothing_is_red(self):
        previous = dict(schema=health.SCHEMA, version_mode=True, doctor=True)
        self.receipt.write_text(json.dumps(previous))
        self.fake.runner(NEW, 'venv-old', started=self.fake.flipped - 3600)
        self.fake.runner(OLD, 'venv-old', started=self.fake.flipped - 3600)
        code, output = self.produce()
        self.assertEqual((code, output), (0, 'vm-health inconclusive runners-before:transition\n'))
        self.assertEqual(json.loads(self.receipt.read_text()), previous)

    def test_a_runner_left_on_the_old_venv_after_the_wave_is_red_with_its_motif(self):
        self.fake.runner(NEW, 'venv-new', started=self.fake.flipped + 30)
        self.fake.runner(OLD, 'venv-old', started=self.fake.flipped + 60)
        code, output = self.produce()
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual((code, receipt['reason']), (1, 'runners-before:ValueError'))
        self.assertFalse(receipt['version_mode'])
        self.assertEqual(output, 'vm-health runners-before:ValueError motif=old-venv\n')


class MotifTest(unittest.TestCase):
    def test_unknown_or_foreign_text_never_reaches_stderr(self):
        for error in (ValueError('secret dsn=postgres://x'), KeyError('mode'),
                      ValueError('runner mode is not execute', 'extra')):
            stderr = io.StringIO()
            with self.subTest(error=error), contextlib.redirect_stderr(stderr):
                self.assertEqual(health.failure('setup', error),
                                 'setup:' + type(error).__name__)
                self.assertEqual(stderr.getvalue(),
                                 'vm-health setup:%s\n' % type(error).__name__)

    def test_daemon_reload_and_stopped_runner_have_distinct_motifs(self):
        for message, motif in (('runner configuration stale', 'daemon-reload'),
                               ('runner inactive or stopped', 'inactive')):
            stderr = io.StringIO()
            with self.subTest(motif=motif), contextlib.redirect_stderr(stderr):
                health.failure('runners-before', ValueError(message))
                self.assertEqual(stderr.getvalue(),
                                 'vm-health runners-before:ValueError motif=%s\n' % motif)


if __name__ == '__main__':
    unittest.main()

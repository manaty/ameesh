# SPDX-License-Identifier: AGPL-3.0-only
"""#11166 (partie A de #11156) — l'adaptateur VM sous son propre compte.

Sous `User=ameesh-vmadapter` et `ProtectHome=yes`, l'adaptateur ne lit plus
rien dans le home d'agent : son canon est un miroir **nu** hors de `/home`,
que le chargeur lit par SHA comme un clone ; le jeton CI et la configuration
sont sous `/etc/ameesh-vm-adapter`.
"""
from __future__ import annotations

import os
import re
import subprocess
import types
import unittest
from pathlib import Path

from ameesh import canon, staging_executor

from .support import REPO
from .test_canon import EXAMPLE, _TmpMixin, _git_env, git, publish

ADAPTER = Path(REPO) / 'deploy/vm-adapter'
DROPINS = ADAPTER / 'ameesh-vm-adapter.service.d'
MIRROR = '/var/lib/ameesh-vm-adapter-canon/home.git'


def snapshot(loaded):
    """Ce qu'un lecteur voit d'un canon, sans son chemin local."""
    return (loaded.readable, loaded.id, [s.commit for s in loaded.sources],
            sorted(a.title for a in loaded.agents), sorted(h.title for h in loaded.hosts),
            sorted((f.code, f.severity) for f in loaded.load_findings))


class BareMirrorCanonTest(_TmpMixin, unittest.TestCase):
    def test_bare_mirror_reads_like_the_clone(self):
        workspace = self.make_tmp()
        _, clone = publish(workspace, 'acme', content_from=EXAMPLE)
        # Même nom de dossier : l'exemple n'a pas d'`id` de fédération, son
        # identité vient du dossier (le canon home déclare le sien).
        mirror = os.path.join(workspace, 'miroir', 'acme')
        os.makedirs(mirror)
        git(mirror, 'init', '-q', '--bare')
        # Ce que pousse l'unité canon-miroir : la seule référence canonique.
        git(clone, 'push', '-q', mirror,
            '+refs/remotes/origin/main:refs/remotes/origin/main')
        expected = canon.load(clone, ref='origin/main')
        got = canon.load(mirror, ref='origin/main')
        self.assertTrue(got.readable)
        self.assertNotIn('canon-untrusted-refused', {f.code for f in got.load_findings})
        self.assertEqual(snapshot(got), snapshot(expected))
        self.assertTrue(got.agents)

    def test_worker_canon_ref_reads_the_bare_mirror(self):
        # The worker tick records `canon_commit` as `canon_ref`: '' would keep
        # the staging watch on a permanent "unknown worker canon".
        workspace = self.make_tmp()
        _, clone = publish(workspace, 'acme', content_from=EXAMPLE)
        mirror = os.path.join(workspace, 'home.git')
        os.makedirs(mirror)
        git(mirror, 'init', '-q', '--bare')
        git(clone, 'push', '-q', mirror,
            '+refs/remotes/origin/main:refs/remotes/origin/main')
        head = git(clone, 'rev-parse', 'origin/main')
        cfg = types.SimpleNamespace(canon=mirror, canon_ref='origin/main')
        self.assertEqual(staging_executor.canon_commit(cfg), head)
        cfg = types.SimpleNamespace(canon=mirror, canon_ref='')
        self.assertEqual(staging_executor.canon_commit(cfg), head)

    def test_bare_mirror_without_the_ref_stays_unreadable(self):
        mirror = os.path.join(self.make_tmp(), 'home.git')
        os.makedirs(mirror)
        git(mirror, 'init', '-q', '--bare')
        got = canon.load(mirror, ref='origin/main')
        self.assertFalse(got.readable)
        self.assertIn('canon-ref-missing', {f.code for f in got.load_findings})


class NothingUnderHomeTest(unittest.TestCase):
    def test_dropins_read_nothing_under_a_home(self):
        for path in sorted(DROPINS.iterdir()):
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(), r'(?m)^[^#]*(/home/|/root/|%h)')

    def test_ci_token_is_loaded_from_etc(self):
        text = (DROPINS / 'ci-github.conf.example').read_text()
        self.assertIn('LoadCredential=github-ci.env:/etc/ameesh-vm-adapter/github-ci.env', text)

    def test_own_account_dropin_protects_home(self):
        text = (DROPINS / 'compte-propre.conf.example').read_text()
        self.assertRegex(text, r'(?m)^ProtectHome=yes$')
        self.assertRegex(text, r'(?m)^Environment=HOME=/var/lib/ameesh-vm-adapter$')
        unit = (ADAPTER / 'ameesh-vm-adapter.service').read_text()
        self.assertRegex(unit, r'(?m)^StateDirectory=ameesh-vm-adapter$')
        self.assertNotRegex(unit, r'(?m)^[^#]*/home/')

    def test_mirror_unit_pushes_the_documented_mirror(self):
        unit = (ADAPTER / 'canon-miroir/ameesh-vm-adapter-canon.service').read_text()
        start = re.search(r'(?m)^ExecStart=(.*)$', unit).group(1).split()
        self.assertEqual(start[:3], ['/usr/bin/git', '-C', '%h/canon'])
        self.assertEqual(start[-2:], [MIRROR, '+refs/remotes/origin/main:refs/remotes/origin/main'])
        self.assertRegex(unit, r'(?m)^Environment=GIT_CONFIG_GLOBAL='
                               r'%h/\.config/ameesh-vm-adapter-canon/gitconfig$')
        config = (ADAPTER / 'canon-miroir/gitconfig').read_text()
        self.assertEqual(re.findall(r'(?m)^\s*directory = (.*)$', config), [MIRROR])
        readme = (ADAPTER / 'README.md').read_text()
        self.assertIn('"canons": [{"path": "%s", "ref": "origin/main"}]' % MIRROR, readme)


class MirrorPushTest(_TmpMixin, unittest.TestCase):
    """The unit's push, mirror owned by another account (simulated)."""

    def setUp(self):
        workspace = self.make_tmp()
        _, self.clone = publish(workspace, 'acme', content_from=EXAMPLE)
        self.mirror = os.path.join(workspace, 'home.git')
        os.makedirs(self.mirror)
        git(self.mirror, 'init', '-q', '--bare')
        self.config = os.path.join(workspace, 'gitconfig')
        shipped = (ADAPTER / 'canon-miroir/gitconfig').read_text()
        with open(self.config, 'w') as fh:
            # The clone is the agent's own in production: only the test needs it.
            fh.write(shipped.replace(MIRROR, self.mirror)
                     + '\tdirectory = %s\n' % self.clone)
        unit = (ADAPTER / 'canon-miroir/ameesh-vm-adapter-canon.service').read_text()
        start = re.search(r'(?m)^ExecStart=(.*)$', unit).group(1).split()
        self.argv = ['git'] + [self.clone if a == '%h/canon' else
                               self.mirror if a == MIRROR else a for a in start[1:]]

    def push(self, argv, **extra):
        env = dict(_git_env(), GIT_TEST_ASSUME_DIFFERENT_OWNER='1', **extra)
        return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)

    def test_dedicated_config_reaches_receive_pack(self):
        proc = self.push(self.argv, GIT_CONFIG_GLOBAL=self.config)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(git(self.mirror, 'rev-parse', 'refs/remotes/origin/main'),
                         git(self.clone, 'rev-parse', 'origin/main'))

    def test_command_line_option_does_not(self):
        # Why the unit does not use `-c safe.directory=`: git strips it
        # before running receive-pack on the local transport.
        argv = self.argv[:1] + ['-c', 'safe.directory=' + self.mirror,
                                '-c', 'safe.directory=' + self.clone] + self.argv[1:]
        proc = self.push(argv)
        if 'dubious ownership' not in proc.stderr and proc.returncode == 0:
            self.skipTest('git without GIT_TEST_ASSUME_DIFFERENT_OWNER')
        self.assertNotEqual(proc.returncode, 0)

if __name__ == '__main__':
    unittest.main()

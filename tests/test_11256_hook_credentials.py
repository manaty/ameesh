# SPDX-License-Identifier: AGPL-3.0-only
"""The built-in lifecycle adapter needs the caller's mesh connection."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import host_release
from ameesh.platform import child_environment


class HookCredentialsTest(unittest.TestCase):
    def test_only_builtin_adapter_receives_mesh_credentials(self):
        seen = []

        def spawn(argv, **kwargs):
            seen.append(child_environment.for_child(argv, kwargs['env']))
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        env = {'AMEESH_DSN': 'synthetic', 'PGPASSWORD': 'synthetic',
               'OPENAI_API_KEY': 'unrelated'}
        cfg = SimpleNamespace(lifecycle_hooks={}, lifecycle_hook='')
        card = SimpleNamespace(title='host', policy=SimpleNamespace(
            lifecycle_hook='@ameesh-python -m ameesh.vm_adapter request'))
        command = host_release.hook_for(cfg, [SimpleNamespace(hosts=[card])], 'host')
        with mock.patch.dict(os.environ, env, clear=True):
            for hook in (command, '@ameesh-python -m other_module request'):
                host_release.run_hook(cfg, hook, 'busy', 'host',
                                      generation=1, runner=spawn)
        self.assertEqual(seen[0]['AMEESH_DSN'], 'synthetic')
        self.assertEqual(seen[0]['PGPASSWORD'], 'synthetic')
        self.assertNotIn('OPENAI_API_KEY', seen[0])
        self.assertNotIn('AMEESH_DSN', seen[1])
        self.assertNotIn('PGPASSWORD', seen[1])

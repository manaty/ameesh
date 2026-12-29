# SPDX-License-Identifier: AGPL-3.0-only
"""User residue measurements must not remove harness-owned databases."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping


class ResidueMeasurements(unittest.TestCase):
    def test_codex_thread_history_is_reported_without_deleting_it(self):
        with tempfile.TemporaryDirectory() as home:
            path = os.path.join(home, '.codex', 'thread_history_1.sqlite')
            os.makedirs(os.path.dirname(path))
            with open(path, 'wb') as stream:
                stream.write(b'history')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                measurement = housekeeping.measure(cfg, policy)
            self.assertEqual(measurement['codex_thread_history_bytes'], 7)
            self.assertTrue(os.path.isfile(path))

    def test_thread_history_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as home:
            directory = os.path.join(home, '.codex')
            os.makedirs(directory)
            os.symlink('/etc/passwd', os.path.join(directory, 'thread_history_1.sqlite'))
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                measurement = housekeeping.measure(cfg, policy)
            self.assertIsNone(measurement['codex_thread_history_bytes'])

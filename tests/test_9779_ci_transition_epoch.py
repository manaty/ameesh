# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
import pathlib
import tempfile
import unittest

path = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-epoch.py'
spec = importlib.util.spec_from_file_location('ci_epoch', path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class EpochFenceTest(unittest.TestCase):
    def test_closed_epoch_rejects_delayed_halt_and_survives_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = module.Fence(directory)
            fence.apply(1, 'open')
            fence.apply(1, 'require')
            fence.apply(1, 'close')
            module.Fence(directory).apply(1, 'close')
            with self.assertRaises(module.Refused):
                fence.apply(1, 'require')
            with self.assertRaises(module.Refused):
                fence.apply(1, 'open')
            fence.apply(2, 'open')
            with self.assertRaises(module.Refused):
                fence.apply(1, 'close')
            with self.assertRaises(module.Refused):
                fence.apply(3, 'open')
            fence.apply(2, 'require')

    def test_corrupt_record_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / 'epoch.json'
            path.write_text('broken')
            path.chmod(0o600)
            with self.assertRaises(module.Refused):
                module.Fence(directory).apply(1, 'open')

    def test_recovery_can_close_an_epoch_before_its_first_command(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = module.Fence(directory)
            fence.apply(1, 'close')
            with self.assertRaises(module.Refused):
                fence.apply(1, 'open')
            fence.apply(2, 'close')
            with self.assertRaises(module.Refused):
                fence.apply(2, 'open')
            fence.apply(3, 'open')
            with self.assertRaises(module.Refused):
                fence.apply(4, 'close')
            fence.apply(3, 'require')

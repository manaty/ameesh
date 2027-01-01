# SPDX-License-Identifier: AGPL-3.0-only
"""The runner reports the distribution it observed loading, through its local socket."""
import importlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import support  # isolate inherited ameesh settings
from ameesh import device_state, modules


class LoadedModulesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.name = "fixture_device_provider"
        path = mock.patch.object(sys, "path", [temp.name, *sys.path])
        path.start()
        self.addCleanup(path.stop)
        self.addCleanup(sys.modules.pop, self.name, None)
        records = mock.patch.object(modules, "_loaded_providers", {})
        records.start()
        self.addCleanup(records.stop)
        self.provider = self.root / (self.name + ".py")
        self.provider.write_text("NAME = 'fixture-device'\n"
                                 "def descriptor(options):\n"
                                 "    return {'types': ['unit'], 'schemas': {}, 'rules': []}\n")
        self.metadata = self.root / "fixture_device-1.0.dist-info"
        self.metadata.mkdir()
        (self.metadata / "RECORD").write_text(self.name + ".py,,\n")
        (self.metadata / "entry_points.txt").write_text(
            "[ameesh.modules]\nfixture-device = fixture_device_provider\n")

    def install(self, version):
        (self.metadata / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: fixture-device\nVersion: " + version + "\n")
        importlib.invalidate_caches()
        dist = next(importlib.metadata.distributions(path=[self.root]))
        return next(iter(dist.entry_points))

    def test_state_socket_preserves_first_import_after_an_in_place_upgrade(self):
        cfg = SimpleNamespace(host="local", canon="", extra_canons=())
        sock = str(self.root / "state.sock")
        with mock.patch.object(device_state.storage, "of") as storage:
            storage.return_value.operations.listing.return_value = []
            storage.return_value.hosts.current.return_value = []
            channel = device_state.StateChannel(
                sock, lambda: device_state.snapshot(cfg, None, runner_id="local"), cache_s=0)
            channel.start()
            self.addCleanup(channel.stop)

            def view():
                row = device_state.query(sock)["runners"][0]
                self.assertEqual(row["pid"], os.getpid())
                return row["loaded_modules"]

            self.assertEqual(view(), [])
            self.assertNotIn(self.name, sys.modules)
            modules._external(self.install("1.0"))
            self.assertEqual(view(), [{"name": "fixture-device", "version": "1.0"}])
            new_entry = self.install("2.0")
            self.assertEqual(new_entry.dist.version, "2.0")
            modules._external(new_entry)
            self.assertEqual(view(), [{"name": "fixture-device", "version": "1.0"}])

    def test_preimported_provider_keeps_version_unknown(self):
        importlib.import_module(self.name)
        modules._external(self.install("2.0"))
        self.assertEqual(modules.loaded_external_modules(),
                         [{"name": "fixture-device", "version": None}])

    def test_shadowed_distribution_keeps_version_unknown(self):
        shadow = self.root / "shadow"
        shadow.mkdir()
        (shadow / self.provider.name).write_text(self.provider.read_text())
        sys.path.insert(0, str(shadow))
        modules._external(self.install("2.0"))
        self.assertEqual(modules.loaded_external_modules(),
                         [{"name": "fixture-device", "version": None}])

    def test_entry_point_reexporting_a_cached_provider_keeps_version_unknown(self):
        importlib.import_module(self.name)
        shim = "fixture_device_reexport"
        self.addCleanup(sys.modules.pop, shim, None)
        (self.root / (shim + ".py")).write_text(f"import {self.name} as provider\n")
        (self.metadata / "RECORD").write_text(shim + ".py,,\n")
        (self.metadata / "entry_points.txt").write_text(
            "[ameesh.modules]\nfixture-device = fixture_device_reexport:provider\n")
        modules._external(self.install("2.0"))
        self.assertEqual(modules.loaded_external_modules(),
                         [{"name": "fixture-device", "version": None}])

    def test_refused_provider_has_no_receipt(self):
        self.provider.write_text("NAME = 'other'\n")
        with self.assertRaisesRegex(ValueError, "declares NAME"):
            modules._external(self.install("2.0"))
        self.assertEqual(modules.loaded_external_modules(), [])

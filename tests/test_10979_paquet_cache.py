# SPDX-License-Identifier: AGPL-3.0-only
"""Temporary series and conservative paquet cache cleanup (#10979)."""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from ameesh import housekeeping as hk, platform
from .test_3807_paquet_auto import paquet_auto


class CacheSweepTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = pathlib.Path(self.temp.name)
        self.root = self.base / "cache"
        self.root.mkdir()
        self.repo = self.base / "repository"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "init", "--allow-empty"], check=True)
        self.now = time.time() + 90000
        self.procs = mock.Mock()
        self.procs.get.return_value = platform.UserPaths(available=True)

    def sweep(self, dry_run=False):
        with mock.patch.object(hk, "tmp_holder", return_value=""):
            return hk.paquet_cache_sweep(hk.Policy(), dry_run=dry_run,
                now=self.now, root=str(self.root), procs=self.procs,
                repos=[str(self.repo)])

    def test_dry_run_and_removal_keep_worktree_and_held_directory(self):
        repo = self.repo
        tree = self.root / "paquet-auto-live"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(tree)], check=True)
        intact = self.root / "paquet-auto-intact"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(intact)], check=True)
        # Git can still list an entry even when its .git marker is missing.
        (tree / ".git").unlink()
        held = self.root / "held"
        held.mkdir()
        (held / "file").write_text("held")
        self.procs.get.return_value.paths[str(held / "file")] = "123 test"
        old = self.root / "orphan"
        old.mkdir()
        (old / "file").write_text("old")
        link = self.root / "link"
        link.symlink_to(old, target_is_directory=True)
        planned = self.sweep(dry_run=True)
        self.assertIn(str(old), [x["path"] for x in planned["plan"] if x["action"] == "suppression"])
        self.assertTrue(old.exists())
        self.sweep()
        self.assertFalse(old.exists())
        self.assertTrue(tree.exists())
        self.assertTrue(intact.exists())
        self.assertTrue(repo.exists())
        self.assertTrue(held.exists())
        self.assertTrue(link.is_symlink())

    def test_incomplete_process_snapshot_retains_everything(self):
        orphan = self.root / "orphan"
        orphan.mkdir()
        self.procs.get.return_value = platform.UserPaths(available=False)
        self.sweep()
        self.assertTrue(orphan.exists())

    def test_recent_entry_is_kept(self):
        recent = self.root / "recent"
        recent.mkdir()
        self.now = time.time()
        self.sweep()
        self.assertTrue(recent.exists())


class SeriesTempTest(unittest.TestCase):
    def test_real_timeout_stops_series_and_removes_its_files(self):
        with tempfile.TemporaryDirectory() as root:
            module = pathlib.Path(root) / "test_timeout_10979.py"
            module.write_text("import os, pathlib, time, unittest\n"
                              "class T(unittest.TestCase):\n"
                              " def test_slow(self):\n"
                              "  pathlib.Path(os.environ['TMPDIR'], 'leftover').write_text('x')\n"
                              "  time.sleep(20)\n")
            with mock.patch.object(paquet_auto, "temporary_parent", return_value=pathlib.Path(root)), \
                 mock.patch.object(paquet_auto, "project_python", return_value=sys.executable), \
                 mock.patch.object(paquet_auto, "WALL_GRACE_S", 0.1), \
                 mock.patch.object(paquet_auto, "save_test_log", side_effect=lambda r: r):
                result = paquet_auto.run_tests(pathlib.Path(root), "test", ["test_timeout_10979"], timeout=1)
            self.assertTrue(result.timed_out)
            self.assertEqual(list(pathlib.Path(root).glob("serie-*")), [])

    def test_timeout_removes_series_directory(self):
        with tempfile.TemporaryDirectory() as root:
            seen = []
            def run(cmd, *, cwd, env, wall):
                path = pathlib.Path(env["TMPDIR"])
                seen.append(path)
                self.assertEqual(env["TEMP"], str(path))
                (path / "orphan").write_text("test")
                return None
            with mock.patch.object(paquet_auto, "temporary_parent", return_value=pathlib.Path(root)), \
                 mock.patch.object(paquet_auto, "project_python", return_value=sys.executable), \
                 mock.patch.object(paquet_auto, "run_walled", side_effect=run), \
                 mock.patch.object(paquet_auto, "save_test_log", side_effect=lambda r: r):
                result = paquet_auto.run_tests(pathlib.Path(root), "test", ["tests.test_x"], timeout=1)
            self.assertTrue(result.timed_out)
            self.assertFalse(seen[0].exists())

# SPDX-License-Identifier: AGPL-3.0-only
"""Loose files in an agent work root must not disappear from discovery."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping_discovery as discovery


class LooseFilesTest(unittest.TestCase):
    def test_named_scratch_has_inferred_agent_but_no_lot(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "agent1-scratch-42"))
            os.mkdir(os.path.join(root, "anonymous"))
            store = SimpleNamespace(worktrees=lambda *args: [])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {"agent1": "/elsewhere"},
                                            [root], dry_run=True, inventory_only=True)
            named, anonymous = report["plan"]
            self.assertEqual(named["agent"], "agent1")
            self.assertEqual(named["data"]["agent_source"], "name")
            self.assertIsNone(named["lot"])
            self.assertIsNone(anonymous["agent"])

    def test_loose_files_are_reported_in_name_order_without_following_links(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("z.patch", "a.log"):
                with open(os.path.join(root, name), "w") as stream:
                    stream.write("abc")
            os.symlink("a.log", os.path.join(root, "link"))
            store = SimpleNamespace(worktrees=lambda *args: [])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {}, [root], dry_run=True)
            rows = report["plan"]
            self.assertEqual([os.path.basename(row["path"]) for row in rows],
                             ["a.log", "link", "z.patch"])
            self.assertEqual(rows[0]["bytes"], 3)
            self.assertIn("modified_ts", rows[0])
            self.assertIn("non-regular", rows[1]["detail"])
            self.assertTrue(all(row["action"] == "garde" for row in rows))
            self.assertEqual(report["entries"], [])

    def test_directory_size_marks_a_bounded_reading_incomplete(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "file"), "w") as stream:
                stream.write("saved work")
            size, complete = discovery._directory_size(root)
            self.assertTrue(complete)
            self.assertGreater(size, 0)
            _size, complete = discovery._directory_size(root, limit=0)
            self.assertFalse(complete)

    def test_quick_inventory_reports_scratch_without_repeating_recent_warning(self):
        with tempfile.TemporaryDirectory() as root:
            scratch = os.path.join(root, "scratch")
            os.mkdir(scratch)
            detail = "directory without a Git marker; never removed automatically"
            store = SimpleNamespace(worktrees=lambda *args: [],
                latest_by_path=lambda *args, **kwargs: [{"path": scratch, "detail": detail}])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {}, [root], dry_run=False,
                                            inventory_only=True)
            self.assertEqual(report["plan"][0]["path"], scratch)
            self.assertEqual(report["entries"], [])

class CommitPreservationTest(unittest.TestCase):
    def test_remote_archive_refuses_non_private_origin_before_push(self):
        from ameesh import housekeeping_archive as archive
        def git(_path, *args, **kwargs):
            return SimpleNamespace(stdout=b"https://github.com/acme/repo.git\n")
        with mock.patch.object(archive, "_git", side_effect=git) as calls, \
             mock.patch.object(archive.subprocess, "run", return_value=SimpleNamespace(
                 returncode=0, stdout=b'{"private":false}')):
            with self.assertRaises(archive.ArchiveRefused):
                archive.archive_private_origin("/tree", "a" * 40, "host", "agent")
        self.assertFalse(any(call.args[1] == "push" for call in calls.call_args_list))

    def test_remote_archive_refuses_ambiguous_push_destination(self):
        from ameesh import housekeeping_archive as archive
        with mock.patch.object(archive, "_git", side_effect=[
                SimpleNamespace(stdout=b"https://github.com/acme/repo.git\n"),
                SimpleNamespace(stdout=b"https://github.com/acme/repo.git\nhttps://elsewhere/repo\n")]):
            with self.assertRaises(archive.ArchiveRefused):
                archive.archive_private_origin("/tree", "a" * 40, "host", "agent")

    def test_squash_integration_is_not_proof_the_original_commit_was_pushed(self):
        from ameesh import housekeeping as hk
        state = {"exists": True, "locked": False, "gitdir": "/repo/.git",
                 "submodules": "", "clean": True, "pushed": False,
                 "integrated": True, "head": "1234567890", "reason": ""}
        with mock.patch.object(hk, "worktree_state", return_value=state):
            reason = hk._git_copy_work("/work/copy", "/work", ())
        self.assertIn("on no remote branch", reason)

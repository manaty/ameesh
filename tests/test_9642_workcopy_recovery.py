# SPDX-License-Identifier: AGPL-3.0-only
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping_workcopies as recovery


class RecoveryTest(unittest.TestCase):
    def test_summary_includes_archive_proof_and_freed_bytes(self):
        summary = recovery.summary([
            {"kind": "workcopy", "action": "deleted", "bytes": 10},
            {"kind": "workcopy", "action": "partial", "bytes": 4},
            {"kind": "worktree", "action": "archived", "path": "/wt", "bytes": 7,
             "data": {"offsite": {"ref": "refs/archive/h/a/sha"}, "archive": "/archive"}},
            {"kind": "worktree", "action": "archive_verified", "bytes": 0},
        ])
        self.assertEqual(summary["freed_bytes"], 21)
        self.assertEqual((summary["deleted"], summary["partial"]), (1, 1))
        self.assertEqual(summary["archives"][0]["offsite"]["ref"], "refs/archive/h/a/sha")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "agent-scratch")
        os.mkdir(self.path)
        st = os.lstat(self.path)
        self.row = {"kind": "workcopy", "path": self.path, "agent": "agent",
                    "action": "garde", "data": {"agent_source": "name",
                    "identity": [st.st_dev, st.st_ino], "notice_agent": "agent",
                    "notice_id": 42, "notice_at": 1}}
        self.report = {"plan": [self.row], "entries": [], "skipped": []}
        self.store = SimpleNamespace(operations=SimpleNamespace(listing=lambda: []))
        self.patches = [mock.patch.object(recovery.storage, "of", return_value=self.store),
                        mock.patch.object(recovery.hk, "tmp_holder", return_value=""),
                        mock.patch.object(recovery.hk, "scan_activity", return_value={
                            "complete": True, "latest": 1, "bytes": 0})]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_recovery(self, *, dry_run=False, running=(), now=100000):
        recovery.recover(None, self.report, host="host", roots=[self.tmp.name], protected=set(),
                         running=running, policy=SimpleNamespace(orphan_cleanup=True, unreadable_ok=()),
                         now=now, dry_run=dry_run)

    def test_waits_until_notice_delay_and_checks_dry_run(self):
        self.run_recovery(now=100)
        self.assertEqual(self.row["action"], "garde")
        self.run_recovery(dry_run=True)
        self.assertEqual(self.row["action"], "suppression")
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(self.report["entries"], [])
        self.run_recovery()
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.report["entries"][-1]["action"], "deleted")

    def test_live_turn_or_nested_git_keeps_entry(self):
        self.run_recovery(running={"another-agent"})
        self.assertTrue(os.path.exists(self.path))
        os.mkdir(os.path.join(self.path, ".git"))
        self.run_recovery()
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(self.row["action"], "garde")

    def test_standalone_git_bundle_and_compressed_archive_are_kept(self):
        backup = os.path.join(self.path, "backup")
        for header in (b"# v2 git bundle\n", b"PACK", b"\x1f\x8b", b"\x78\x9c"):
            with self.subTest(header=header):
                with open(backup, "wb") as stream:
                    stream.write(header)
                self.run_recovery()
                self.assertTrue(os.path.exists(backup))
                self.assertEqual(self.row["action"], "garde")

    def test_recreated_path_and_unnotified_entry_are_kept(self):
        identity = self.row["data"]["identity"]
        self.row["data"]["identity"] = [-1, -1]
        self.run_recovery()
        self.assertTrue(os.path.exists(self.path))
        self.row["data"]["identity"] = identity
        self.row["data"].pop("notice_id")
        self.run_recovery()
        self.assertTrue(os.path.exists(self.path))

    def test_open_lot_and_newly_live_turn_are_kept(self):
        with mock.patch.object(recovery.housekeeping_clones, "named_lots", return_value=[123]), \
             mock.patch.object(recovery.hk, "_lot_state", return_value="build"):
            self.run_recovery()
        self.assertTrue(os.path.exists(self.path))
        self.store.operations.listing = lambda: [{"status": "running", "lease_live": True}]
        self.run_recovery()
        self.assertTrue(os.path.exists(self.path))

    def test_recent_or_changed_content_is_kept(self):
        with mock.patch.object(recovery.hk, "scan_activity", return_value={
                "complete": True, "latest": 99999, "bytes": 0}):
            self.run_recovery()
        with mock.patch.object(recovery.hk, "scan_activity", side_effect=[
                {"complete": True, "latest": 1, "bytes": 0},
                {"complete": True, "latest": 2, "bytes": 0}]):
            self.run_recovery()
        self.assertTrue(os.path.exists(self.path))

    def test_partial_removal_is_not_reported_as_deleted(self):
        with mock.patch.object(recovery.hk, "_remove_tmp_entry", return_value=8):
            self.run_recovery()
        self.assertEqual(self.report["entries"][-1]["action"], "partial")
        self.assertEqual(self.report["entries"][-1]["bytes"], 8)


if __name__ == "__main__":
    unittest.main()

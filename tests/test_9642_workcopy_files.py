# SPDX-License-Identifier: AGPL-3.0-only
"""Loose files in an agent work root must not disappear from discovery."""
import os
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping_discovery as discovery


class LooseFilesTest(unittest.TestCase):
    def test_git_inventory_reports_failed_read_as_unknown(self):
        with mock.patch.object(discovery.hk, "_git", return_value=None):
            data = discovery._git_inventory("/unreadable")
        self.assertFalse(data["git_complete"])
        self.assertIsNone(data["unpushed_commits"])

    def test_unknown_linked_worktree_inventories_head_and_unpushed_commits(self):
        with tempfile.TemporaryDirectory() as base:
            repo = os.path.join(base, "repo")
            root = os.path.join(base, "work")
            os.mkdir(repo)
            os.mkdir(root)
            def git(*args):
                return subprocess.run(["git", "-C", repo, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-qm", "initial")
            wt = os.path.join(root, "agent1-scratch")
            git("worktree", "add", "-qb", "scratch", wt)
            head = git("rev-parse", "HEAD")
            store = SimpleNamespace(worktrees=lambda *args: [])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {"agent1": "/elsewhere"},
                                            [root], dry_run=True, inventory_only=True)
            row, = report["plan"]
            self.assertEqual(row["agent"], "agent1")
            self.assertEqual(row["data"]["head"], head)
            self.assertEqual(row["data"]["branch"], "scratch")
            self.assertEqual(row["data"]["unpushed_commits"], [head])
            self.assertTrue(row["data"]["git_complete"])
            self.assertEqual(row["action"], "garde")
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                full = discovery.discover(None, "host", {"agent1": "/elsewhere"},
                                          [root], dry_run=True, inventory_only=False)
            self.assertEqual(full["plan"][0]["action"], "register")
            self.assertEqual(full["plan"][0]["data"]["head"], head)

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

    def test_quick_inventory_includes_clone_without_deep_pass(self):
        with tempfile.TemporaryDirectory() as root:
            clone = os.path.join(root, "agent1-scratch")
            os.mkdir(clone)
            subprocess.run(["git", "-C", clone, "init", "-q"], check=True)
            subprocess.run(["git", "-C", clone, "-c", "user.name=Test", "-c",
                            "user.email=test@example.com", "commit", "--allow-empty",
                            "-qm", "initial"], check=True)
            store = SimpleNamespace(worktrees=lambda *args: [])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {"agent1": "/elsewhere"},
                                            [root], dry_run=True, inventory_only=True)
            row, = report["plan"]
            self.assertEqual(row["path"], clone)
            self.assertEqual(row["agent"], "agent1")
            self.assertTrue(row["data"]["git_complete"])
            self.assertEqual(len(row["data"]["unpushed_commits"]), 1)
            self.assertEqual(row["action"], "garde")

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
            detail = "directory without a Git marker; kept pending recovery checks"
            st = os.lstat(scratch)
            store = SimpleNamespace(worktrees=lambda *args: [],
                latest_by_path=lambda *args, **kwargs: [{"path": scratch, "detail": detail,
                    "action": "signaled", "at_ts": time.time(),
                    "data": {"identity": [st.st_dev, st.st_ino], "first_seen": 123}}])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {}, [root], dry_run=False,
                                            inventory_only=True)
            self.assertEqual(report["plan"][0]["path"], scratch)
            self.assertEqual(report["plan"][0]["data"]["first_seen"], 123)
            self.assertEqual(report["entries"], [])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                preview = discovery.discover(None, "host", {}, [root], dry_run=True,
                                             inventory_only=True)
            self.assertEqual(preview["plan"][0]["data"]["first_seen"], 123)
            self.assertEqual(preview["entries"], [])

    def test_reused_path_gets_a_new_observation(self):
        with tempfile.TemporaryDirectory() as root:
            scratch = os.path.join(root, "scratch")
            os.mkdir(scratch)
            detail = "directory without a Git marker; kept pending recovery checks"
            store = SimpleNamespace(worktrees=lambda *args: [],
                latest_by_path=lambda *args, **kwargs: [{"path": scratch, "detail": detail,
                    "action": "signaled", "at_ts": time.time(),
                    "data": {"identity": [-1, -1], "first_seen": 123}}])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {}, [root], dry_run=False,
                                            inventory_only=True)
            self.assertEqual(len(report["entries"]), 1)
            self.assertGreater(report["entries"][0]["data"]["first_seen"], 123)

    def test_notice_is_journaled_only_after_delivery_and_not_repeated(self):
        row = {"kind": "workcopy", "path": "/work/a-scratch", "agent": "a",
               "data": {"identity": [1, 2], "first_seen": 123, "agent_source": "name"}}
        report = {"plan": [row], "entries": [], "skipped": []}
        with mock.patch("ameesh.mail.send", return_value=42) as send:
            discovery.notify_workcopies(None, "host", report, now=456, dry_run=True)
            send.assert_not_called()
            discovery.notify_workcopies(None, "host", report, now=456, dry_run=False)
        event, = report["entries"]
        self.assertEqual(event["data"]["notice_id"], 42)
        self.assertEqual(event["data"]["notice_at"], 456)
        report = {"plan": [event], "entries": [], "skipped": []}
        with mock.patch("ameesh.mail.send") as send:
            discovery.notify_workcopies(None, "host", report, now=500, dry_run=False)
            send.assert_not_called()

    def test_failed_notice_never_starts_delay(self):
        row = {"kind": "workcopy", "path": "/work/a-scratch", "agent": "a",
               "data": {"identity": [1, 2], "first_seen": 123, "agent_source": "name"}}
        report = {"plan": [row], "entries": [], "skipped": []}
        with mock.patch("ameesh.mail.send", side_effect=RuntimeError("mail unavailable")):
            discovery.notify_workcopies(None, "host", report, now=456, dry_run=False)
        self.assertEqual(report["entries"], [])
        self.assertTrue(report["skipped"])

    def test_notice_respects_pass_budget(self):
        row = {"kind": "workcopy", "path": "/work/a-scratch", "agent": "a",
               "data": {"identity": [1, 2], "first_seen": 123, "agent_source": "name"}}
        report = {"plan": [row], "entries": [], "skipped": []}
        with mock.patch("ameesh.mail.send") as send:
            discovery.notify_workcopies(None, "host", report, now=456, dry_run=False,
                                        budget=SimpleNamespace(expired=lambda: True))
            send.assert_not_called()
        self.assertTrue(report["skipped"])

    def test_notice_follows_same_entry_across_inventory_passes(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "agent1-scratch")
            os.mkdir(path)
            st = os.lstat(path)
            previous = {"path": path, "action": "signaled", "at_ts": time.time(),
                        "detail": "directory without a Git marker; kept pending recovery checks",
                        "data": {"identity": [st.st_dev, st.st_ino], "first_seen": 123,
                                 "notice_agent": "agent1", "notice_at": 456, "notice_id": 42}}
            store = SimpleNamespace(worktrees=lambda *args: [],
                                    latest_by_path=lambda *args, **kwargs: [previous])
            with mock.patch.object(discovery.storage, "of", return_value=SimpleNamespace(housekeeping=store)):
                report = discovery.discover(None, "host", {"agent1": "/elsewhere"},
                                            [root], dry_run=True, inventory_only=True)
            self.assertEqual(report["plan"][0]["data"]["notice_id"], 42)
            self.assertEqual(report["plan"][0]["data"]["notice_at"], 456)

class CommitPreservationTest(unittest.TestCase):
    def test_remote_proof_does_not_trust_deleted_tracking_ref(self):
        from ameesh import housekeeping_archive as archive
        with tempfile.TemporaryDirectory() as root:
            remote = os.path.join(root, "remote.git")
            tree = os.path.join(root, "tree")
            subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, tree], check=True,
                           capture_output=True)
            def git(*args):
                return subprocess.run(["git", "-C", tree, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit",
                "--allow-empty", "-qm", "initial")
            git("push", "-q", "origin", "HEAD:refs/heads/saved")
            head = git("rev-parse", "HEAD")
            git("fetch", "-q", "origin", "+refs/heads/saved:refs/remotes/origin/saved")
            self.assertFalse(archive.head_on_origin(tree, head))  # local is not off-host
            real_git = archive._git
            def simulated_github(path, *args, **kwargs):
                if args == ("remote", "get-url", "origin"):
                    return SimpleNamespace(stdout=b"https://github.com/org/repo.git\n")
                return real_git(path, *args, **kwargs)
            with mock.patch.object(archive, "_git", side_effect=simulated_github):
                self.assertTrue(archive.head_on_origin(tree, head))
                subprocess.run(["git", "--git-dir", remote, "update-ref", "-d",
                                "refs/heads/saved"], check=True)
                self.assertEqual(git("rev-parse", "refs/remotes/origin/saved"), head)
                self.assertFalse(archive.head_on_origin(tree, head))

    def test_remote_proof_accepts_origin_with_more_than_5000_heads(self):
        from ameesh import housekeeping_archive as archive
        with tempfile.TemporaryDirectory() as root:
            remote = os.path.join(root, "remote.git")
            tree = os.path.join(root, "tree")
            subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, tree], check=True,
                           capture_output=True)
            def git(*args):
                return subprocess.run(["git", "-C", tree, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit",
                "--allow-empty", "-qm", "base")
            head = git("rev-parse", "HEAD")
            git("push", "-q", "origin", "HEAD:refs/heads/main")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit",
                "--allow-empty", "-qm", "next")
            next_head = git("rev-parse", "HEAD")
            git("push", "-q", "origin", "HEAD:refs/heads/main")
            git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
            lines = "".join("create refs/heads/extra/%04d %s\n" % (i, next_head)
                            for i in range(5000))
            subprocess.run(["git", "--git-dir", remote, "update-ref", "--stdin"],
                           input=lines, check=True, text=True, capture_output=True)
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit",
                "--allow-empty", "-qm", "unpushed")
            unpushed = git("rev-parse", "HEAD")
            real_git = archive._git
            def simulated_github(path, *args, **kwargs):
                if args == ("remote", "get-url", "origin"):
                    return SimpleNamespace(stdout=b"https://github.com/org/repo.git\n")
                return real_git(path, *args, **kwargs)
            with mock.patch.object(archive, "_git", side_effect=simulated_github):
                self.assertTrue(archive.head_on_origin(tree, head))
                self.assertFalse(archive.head_on_origin(tree, unpushed))

    def test_remote_proof_lets_ancestry_scan_use_remaining_budget(self):
        """#11028: without a commit-graph, `for-each-ref --contains` on ~5000
        tracking refs takes more than 3 s (4.2 s measured on AG3); the
        ancestry proof must give it the rest of its budget, not kill it at
        the 3 s per-call cap, while still respecting a shorter budget."""
        from ameesh import housekeeping_archive as archive
        with tempfile.TemporaryDirectory() as root:
            remote = os.path.join(root, "remote.git")
            tree = os.path.join(root, "tree")
            subprocess.run(["git", "init", "--bare", "-q", remote], check=True)
            subprocess.run(["git", "clone", "-q", remote, tree], check=True,
                           capture_output=True)
            def git(*args):
                return subprocess.run(["git", "-C", tree, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("push", "-q", "origin", "HEAD:refs/heads/main")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-qm", "next")
            git("push", "-q", "origin", "HEAD:refs/heads/main")
            git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
            real_git = archive._git
            seen = {}
            def simulated_github(path, *args, **kwargs):
                if args == ("remote", "get-url", "origin"):
                    return SimpleNamespace(stdout=b"https://github.com/org/repo.git\n")
                if args[0] == "for-each-ref":
                    seen["timeout"] = kwargs.get("timeout")
                    if (kwargs.get("timeout") or 0.0) <= 3.0:
                        raise archive.ArchiveRefused(
                            "git for-each-ref failed (timed out)")
                return real_git(path, *args, **kwargs)
            with mock.patch.object(archive, "_git", side_effect=simulated_github):
                self.assertTrue(archive.head_on_origin(tree, base, timeout=10.0))
                self.assertGreater(seen["timeout"], 3.0)
                self.assertLessEqual(seen["timeout"], 10.0)
                self.assertFalse(archive.head_on_origin(tree, base, timeout=2.0))
                self.assertLessEqual(seen["timeout"], 2.0)

    def test_linked_worktree_archives_head_without_blocking_on_sibling(self):
        from ameesh import housekeeping_archive as archive
        with tempfile.TemporaryDirectory() as root:
            repo = os.path.join(root, "repo")
            os.mkdir(repo)
            def git(where, *args):
                return subprocess.run(["git", "-C", where, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git(repo, "init", "-q")
            git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com",
                "commit", "--allow-empty", "-qm", "base")
            a, b = os.path.join(root, "a"), os.path.join(root, "b")
            git(repo, "worktree", "add", "-qb", "a", a)
            git(repo, "worktree", "add", "-qb", "b", b)
            for tree in (a, b):
                git(tree, "-c", "user.name=T", "-c", "user.email=t@example.com",
                    "commit", "--allow-empty", "-qm", os.path.basename(tree))
            head, sibling = git(a, "rev-parse", "HEAD"), git(b, "rev-parse", "HEAD")
            real_git, real_run = archive._git, subprocess.run
            refs = {}
            def fake_git(path, *args, **kwargs):
                if args[:2] == ("remote", "get-url"):
                    return SimpleNamespace(stdout=b"https://github.com/acme/repo.git\n")
                if args[0] == "push":
                    sha, ref = args[-1].split(":", 1)
                    refs[ref] = sha
                    return SimpleNamespace(stdout=b"")
                if args[0] == "ls-remote":
                    ref = args[-1]
                    return SimpleNamespace(stdout=(refs[ref] + "\t" + ref + "\n").encode()
                                           if ref in refs else b"")
                return real_git(path, *args, **kwargs)
            def fake_run(args, **kwargs):
                if args[0] == "gh":
                    return SimpleNamespace(returncode=0, stdout=b'{"private":true}')
                return real_run(args, **kwargs)
            with mock.patch.object(archive, "_git", side_effect=fake_git), \
                 mock.patch.object(archive.subprocess, "run", side_effect=fake_run):
                result = archive.archive_private_origin(a, head, "host", "agent")
                self.assertEqual(refs[result["ref"]], head)
                git(a, "update-ref", "refs/worktree/private", sibling)
                with self.assertRaises(archive.ArchiveRefused):
                    archive.archive_private_origin(a, head, "host", "agent")
            git(repo, "worktree", "remove", a)
            self.assertEqual(git(repo, "rev-parse", "refs/heads/b"), sibling)

    def test_remote_archive_verifies_ref_and_reports_evidence(self):
        from ameesh import housekeeping_archive as archive
        head = "a" * 40
        refs = []
        def git(_path, *args, **kwargs):
            if args[:2] == ("remote", "get-url"):
                out = "https://github.com/acme/repo.git"
            elif args[0] == "rev-parse":
                out = head
            elif args[0] == "rev-list":
                out = head
            elif args[0] == "push":
                refs.append(args[-1].split(":", 1)[1])
                out = ""
            elif args[0] == "ls-remote":
                out = head + "\t" + args[-1] if refs else ""
            else:
                out = ""
            return SimpleNamespace(stdout=out.encode())
        with mock.patch.object(archive, "_git", side_effect=git), \
             mock.patch.object(archive.subprocess, "run", return_value=SimpleNamespace(
                 returncode=0, stdout=b'{"private":true}')):
            result = archive.archive_private_origin("/tree", head, "host", "agent")
        self.assertEqual(result["repository"], "acme/repo")
        self.assertEqual(result["ref"], refs[0])
        self.assertEqual(result["sha"], head)
        self.assertTrue(result["verified"])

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

    def test_existing_different_archive_ref_is_never_overwritten(self):
        from ameesh import housekeeping_archive as archive
        head = "a" * 40
        def git(_path, *args, **kwargs):
            if args[0] == "remote":
                out = "git@github.com:acme/repo.git"
            elif args[0] == "rev-parse":
                out = head
            elif args[0] == "ls-remote":
                out = "b" * 40 + "\t" + args[-1]
            else:
                out = ""
            return SimpleNamespace(stdout=out.encode())
        with mock.patch.object(archive, "_git", side_effect=git) as calls, \
             mock.patch.object(archive.subprocess, "run", return_value=SimpleNamespace(
                 returncode=0, stdout=b'{"private":true}')):
            with self.assertRaises(archive.ArchiveRefused):
                archive.archive_private_origin("/tree", head, "host", "agent")
        self.assertFalse(any(call.args[1] == "push" for call in calls.call_args_list))

    def test_squash_integration_is_not_proof_the_original_commit_was_pushed(self):
        from ameesh import housekeeping as hk
        state = {"exists": True, "locked": False, "gitdir": "/repo/.git",
                 "submodules": "", "clean": True, "pushed": False,
                 "integrated": True, "head": "1234567890", "reason": ""}
        with mock.patch.object(hk, "worktree_state", return_value=state):
            reason = hk._git_copy_work("/work/copy", "/work", ())
        self.assertIn("on no remote branch", reason)

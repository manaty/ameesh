# SPDX-License-Identifier: AGPL-3.0-only
"""Paquet cache guards only keep registered live worktrees (#11124).

Suite de #10979 : les vestiges de tests (.git de fixture, copies imbriquées,
dossiers paquet-auto-* sans marqueur) ne sont plus retenus par des gardes
trop larges ; un worktree inscrit dans `git worktree list` reste conservé,
même sans marqueur `.git`, et une entrée illisible est signalée.
"""
import os
import pathlib
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

from ameesh import housekeeping as hk, platform


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True)


class PaquetCacheGuardsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = pathlib.Path(self.temp.name)
        self.root = self.base / "cache"
        self.root.mkdir()
        self.repo = self.base / "repository"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "init", "--allow-empty")
        self.now = time.time() + 90000
        self.procs = mock.Mock()
        self.procs.get.return_value = platform.UserPaths(available=True)

    def sweep(self, dry_run=False, repos="default", policy=None):
        repos = [str(self.repo)] if repos == "default" else repos
        with mock.patch.object(hk, "tmp_holder", return_value=""):
            return hk.paquet_cache_sweep(policy or hk.Policy(),
                                         dry_run=dry_run,
                                         now=self.now, root=str(self.root),
                                         procs=self.procs, repos=repos)

    def _fixture_repo(self, path):
        path.mkdir(parents=True)
        git(path, "init", "-q")
        (path / "fixture.txt").write_text("fixture")
        git(path, "-c", "user.name=test",
            "-c", "user.email=test@example.invalid", "add", "fixture.txt")
        git(path, "-c", "user.name=test",
            "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        return path

    def test_stale_fixtures_removed_and_registered_worktrees_kept(self):
        live = self.root / "paquet-auto-live"
        git(self.repo, "worktree", "add", "-q", "--detach", str(live))
        missing = self.root / "paquet-auto-missing"
        git(self.repo, "worktree", "add", "-q", "--detach", str(missing))
        (missing / ".git").unlink()     # Git le liste encore
        primary = self._fixture_repo(self.root / "ameesh-test-fixture")
        nested = self.root / "nested-fixture"
        (nested / "repo").mkdir(parents=True)
        git(nested / "repo", "init", "-q")
        (nested / "repo" / "file").write_text("nested")
        nameonly = self.root / "paquet-auto-nameonly"
        nameonly.mkdir()
        (nameonly / "attendus.txt").write_text("x")
        broken = self.root / "paquet-auto-broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: /nonexistent/repo/.git/worktrees/x\n")
        stale_repo = self._fixture_repo(self.root / "paquet-4217-check-fixture")
        stale_wt = self.root / "paquet-auto-unite-stale"
        git(stale_repo, "worktree", "add", "-q", "--detach", str(stale_wt))

        planned = self.sweep(dry_run=True)
        suppressed = {x["path"] for x in planned["plan"]
                      if x["action"] == "suppression"}
        for path in (primary, nested, nameonly, broken, stale_wt):
            self.assertIn(str(path), suppressed)
        kept = {x["path"]: x["detail"] for x in planned["plan"]
                if x["action"] == "garde"}
        self.assertIn(str(live), kept)
        self.assertIn(str(missing), kept)
        self.assertIn("git worktree list", kept[str(live)])
        self.assertIn("git worktree list", kept[str(missing)])
        self.assertTrue(primary.exists())

        result = self.sweep()
        for path in (primary, nested, nameonly, broken, stale_repo, stale_wt):
            self.assertFalse(path.exists(), path)
        self.assertTrue(live.exists())
        self.assertTrue(missing.exists())
        self.assertTrue(self.repo.exists())
        deleted = {x["path"] for x in result["entries"]
                   if x["action"] == "deleted"}
        self.assertIn(str(primary), deleted)
        self.assertIn(str(broken), deleted)

    def test_unknown_repos_keep_entries_conservatively(self):
        ambiguous = self.root / "paquet-auto-nameonly"
        ambiguous.mkdir()
        (ambiguous / "prets.txt").write_text("x")
        orphan = self.root / "orphan"
        orphan.mkdir()
        result = self.sweep(repos=None)
        self.assertTrue(ambiguous.exists())
        self.assertTrue(orphan.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(ambiguous), garde)
        self.assertIn("non vérifiable", garde[str(ambiguous)])
        self.assertIn(str(orphan), garde)
        self.assertIn("non vérifiable", garde[str(orphan)])

    def test_nested_registered_worktree_without_marker_is_kept(self):
        entry = self._fixture_repo(self.root / "fixture-entry")
        nested = entry / "nested-worktree"
        git(self.repo, "worktree", "add", "-q", "--detach", str(nested))
        (nested / ".git").unlink()      # Git le liste encore
        planned = self.sweep(dry_run=True)
        suppressed = {x["path"] for x in planned["plan"]
                      if x["action"] == "suppression"}
        self.assertNotIn(str(entry), suppressed)
        kept = {x["path"]: x["detail"] for x in planned["plan"]
                if x["action"] == "garde"}
        self.assertIn(str(entry), kept)
        self.assertIn("git worktree list", kept[str(entry)])
        result = self.sweep()
        self.assertTrue(entry.exists())
        self.assertTrue(nested.exists())
        deleted = {x["path"] for x in result["entries"]
                   if x["action"] == "deleted"}
        self.assertNotIn(str(entry), deleted)

    def test_incomplete_registered_inspection_keeps_entries(self):
        entry = self._fixture_repo(self.root / "fixture-entry")
        plain = self.root / "plain-directory"
        plain.mkdir()
        (plain / "file.txt").write_text("x")
        with mock.patch.object(hk, "_paquet_registered_worktrees",
                               return_value=(set(), "dépôt illisible : /x")):
            result = self.sweep()
        self.assertTrue(entry.exists())
        self.assertTrue(plain.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        for path in (entry, plain):
            self.assertIn(str(path), garde)
            self.assertIn("non vérifiable", garde[str(path)])

    def test_scandir_error_on_worktree_root_is_conservative(self):
        roots = self.base / "roots"
        roots.mkdir()
        self._fixture_repo(roots / "clone")
        entry = self._fixture_repo(self.root / "fixture-entry")
        real_scandir = os.scandir

        def scandir(path="."):
            if os.path.abspath(str(path)) == str(roots):
                raise PermissionError(13, "Permission denied", str(roots))
            return real_scandir(path)

        with mock.patch.object(hk.os, "scandir", side_effect=scandir):
            result = self.sweep(policy=hk.Policy(worktree_roots=(str(roots),)))
        self.assertTrue(entry.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(entry), garde)
        self.assertIn("non vérifiable", garde[str(entry)])
        self.assertTrue(any("racine worktree illisible" in line
                            for line in result["skipped"]))

    def test_is_dir_error_on_worktree_root_entry_is_conservative(self):
        roots = self.base / "roots"
        roots.mkdir()
        broken = roots / "clone"
        broken.mkdir()
        entry = self._fixture_repo(self.root / "fixture-entry")
        real_scandir = os.scandir

        class BrokenEntry:
            path = str(broken)

            def is_dir(self, follow_symlinks=False):
                raise OSError(5, "Input/output error")

        class BrokenScan:
            def __enter__(self):
                return iter([BrokenEntry()])

            def __exit__(self, *exc):
                return False

        def scandir(path="."):
            if os.path.abspath(str(path)) == str(roots):
                return BrokenScan()
            return real_scandir(path)

        with mock.patch.object(hk.os, "scandir", side_effect=scandir):
            result = self.sweep(policy=hk.Policy(worktree_roots=(str(roots),)))
        self.assertTrue(entry.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(entry), garde)
        self.assertIn("non vérifiable", garde[str(entry)])
        self.assertTrue(any("entrée illisible sous la racine worktree" in line
                            for line in result["skipped"]))

    def test_broken_worktree_pointer_is_dead_not_unreadable_repo(self):
        entry = self._fixture_repo(self.root / "fixture-entry")
        dead = self.base / "dead-worktree"
        dead.mkdir()
        (dead / ".git").write_text(
            "gitdir: %s/.git/worktrees/gone\n" % (self.base / "deleted-repo"))
        roots = self.base / "roots"
        roots.mkdir()
        dead_child = roots / "impl06-old"
        dead_child.mkdir()
        (dead_child / ".git").write_text(
            "gitdir: %s/.git/worktrees/gone\n" % (self.base / "deleted-repo"))
        policy = hk.Policy(worktree_roots=(str(roots),))
        planned = self.sweep(dry_run=True, repos=[str(self.repo), str(dead)],
                             policy=policy)
        suppressed = {x["path"] for x in planned["plan"]
                      if x["action"] == "suppression"}
        self.assertIn(str(entry), suppressed)
        self.assertFalse(any("non vérifiable" in x["detail"]
                             for x in planned["plan"]
                             if x["action"] == "garde"))
        self.assertFalse(any("dépôt illisible" in line
                             for line in planned["skipped"]))
        result = self.sweep(repos=[str(self.repo), str(dead)], policy=policy)
        self.assertFalse(entry.exists())
        deleted = {x["path"] for x in result["entries"]
                   if x["action"] == "deleted"}
        self.assertIn(str(entry), deleted)

    def test_unreadable_entry_is_reported_then_repaired_for_owner(self):
        unreadable = self.root / "unreadable-fixture"
        work = unreadable / "home" / "runner" / "_work"
        work.mkdir(parents=True)
        (work / "hidden.txt").write_text("hidden")

        def restore():
            for dirpath, dirnames, filenames in os.walk(unreadable):
                os.chmod(dirpath, 0o700)
                for name in dirnames + filenames:
                    try:
                        os.chmod(os.path.join(dirpath, name), 0o700)
                    except OSError:
                        pass
            try:
                os.chmod(unreadable, 0o700)
            except OSError:
                pass
        os.chmod(work, 0o311)
        self.addCleanup(restore)

        planned = self.sweep(dry_run=True)
        garde = {x["path"]: x["detail"] for x in planned["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(unreadable), garde)
        self.assertIn("illisible", garde[str(unreadable)])
        self.assertTrue(any(str(unreadable) in line
                            for line in planned["skipped"]))
        self.assertTrue(unreadable.exists())

        result = self.sweep()
        self.assertFalse(unreadable.exists())
        deleted = [x for x in result["entries"]
                   if x["path"] == str(unreadable) and x["action"] == "deleted"]
        self.assertEqual(len(deleted), 1)
        self.assertIn("réparés", deleted[0]["detail"])

    def test_foreign_owner_entry_is_reported_not_deleted(self):
        foreign = self.root / "foreign-owned"
        foreign.mkdir()
        (foreign / "file").write_text("x")
        other = foreign.stat().st_uid + 1
        real_lstat = os.lstat

        def lstat(path):
            st = real_lstat(path)
            if os.path.abspath(path) == str(foreign):
                return types.SimpleNamespace(
                    st_uid=other, st_mode=st.st_mode, st_mtime=st.st_mtime,
                    st_ctime=st.st_ctime)
            return st
        with mock.patch.object(hk.os, "lstat", side_effect=lstat):
            result = self.sweep()
        self.assertTrue(foreign.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(foreign), garde)
        self.assertIn("uid %d" % other, garde[str(foreign)])
        self.assertTrue(any(str(foreign) in line for line in result["skipped"]))

    def test_incomplete_git_inspection_is_reported_and_kept(self):
        directory = self.root / "nested-incomplete"
        directory.mkdir()
        (directory / "file").write_text("x")
        with mock.patch.object(hk, "_git_copies_report",
                               return_value=([], "more than 10000 directories")):
            result = self.sweep()
        self.assertTrue(directory.exists())
        garde = {x["path"]: x["detail"] for x in result["plan"]
                 if x["action"] == "garde"}
        self.assertIn(str(directory), garde)
        self.assertIn("incomplète", garde[str(directory)])


if __name__ == "__main__":
    unittest.main()

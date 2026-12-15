# SPDX-License-Identifier: AGPL-3.0-only
"""#10579 : un rebase qui réécrit les commits relus en gardant l'arbre exact de
la tête relue, sur la même base de cible, garde les verdicts (constat nexlink
#10493, 15/12) ; un contenu passé par l'historique, lui, les redemande. Et un
hôte sans réglage radar retrouve le dépôt par la marque du gel."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import lot_class, verdict_carry

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def _git(root, *args) -> str:
    return subprocess.run(["git", "-C", root, *args], check=True, env=ENV,
                          capture_output=True, text=True).stdout.strip()


def _commit(root, path, text, message) -> str:
    with open(os.path.join(root, path), "w", encoding="utf-8") as fh:
        fh.write(text)
    _git(root, "add", path)
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


class SameTreeRebaseTest(unittest.TestCase):
    """R = B0 + a + b relue ; F réécrit l'historique sur B0, même arbre."""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ameesh-10579-")
        self.addCleanup(shutil.rmtree, self.root, True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.root], check=True, env=ENV)
        self.b0 = _commit(self.root, "shared.txt", "one\n", "b0")
        _git(self.root, "switch", "-q", "-c", "lot/1-x")
        _commit(self.root, "lot.txt", "lot one\n", "a")
        self.reviewed = _commit(self.root, "lot.txt", "lot one\nlot two\n", "b")
        _git(self.root, "switch", "-q", "main")
        self.tip = _commit(self.root, "other.txt", "other\n", "t1")

    def _rewrite(self, *steps) -> str:
        _git(self.root, "switch", "-q", "--detach", self.b0)
        for text in steps:
            head = _commit(self.root, "lot.txt", text, "rewritten")
        _git(self.root, "switch", "-q", "main")
        return head

    def test_squashed_rebase_with_same_tree_carries(self) -> None:
        frozen = self._rewrite("lot one\nlot two\n")
        self.assertNotEqual(frozen, self.reviewed)
        ok, why = verdict_carry.realigned(self.root, self.reviewed, frozen, self.tip)
        self.assertTrue(ok, why)
        self.assertIn("same tree", why)

    def test_rewritten_history_with_known_contents_carries(self) -> None:
        # même suite de contenus, commits réécrits (message, date) : aucun blob neuf
        frozen = self._rewrite("lot one\n", "lot one\nlot two\n")
        ok, why = verdict_carry.realigned(self.root, self.reviewed, frozen, self.tip)
        self.assertTrue(ok, why)

    def test_transient_content_in_history_is_refused(self) -> None:
        frozen = self._rewrite("lot one\nSECRET\n", "lot one\nlot two\n")
        self.assertEqual(_git(self.root, "rev-parse", frozen + "^{tree}"),
                         _git(self.root, "rev-parse", self.reviewed + "^{tree}"))
        ok, why = verdict_carry.same_tree_rebase(self.root, self.reviewed, frozen, self.tip)
        self.assertFalse(ok)
        self.assertIn("file content", why)
        ok, _why = verdict_carry.realigned(self.root, self.reviewed, frozen, self.tip)
        self.assertFalse(ok)

    def test_different_tree_is_not_this_proof(self) -> None:
        frozen = self._rewrite("lot one\nlot two\nmore\n")
        ok, why = verdict_carry.same_tree_rebase(self.root, self.reviewed, frozen, self.tip)
        self.assertFalse(ok)
        self.assertIn("tree differs", why)

    def test_different_merge_base_is_refused(self) -> None:
        # même arbre, mais base de cible différente (rebasé sur t1)
        _git(self.root, "switch", "-q", "--detach", self.tip)
        _git(self.root, "rm", "-q", "other.txt")
        _commit(self.root, "lot.txt", "lot one\nlot two\n", "same tree on t1")
        frozen = _git(self.root, "rev-parse", "HEAD")
        _git(self.root, "switch", "-q", "main")
        ok, why = verdict_carry.same_tree_rebase(self.root, self.reviewed, frozen, self.tip)
        self.assertFalse(ok)
        self.assertIn("merge base", why)


class LotRepositoryTest(unittest.TestCase):
    """`_lot_repository` : sans radar, la marque `ameesh-freeze-repo` du gel."""

    MARKS = [{"kind": "frozen", "id": 1, "at_ts": 1.0, "sha": "c" * 40,
              "note": "ameesh-freeze-absent: develop\nameesh-freeze-repo: manaty/nexlink"}]

    def test_freeze_mark_names_the_clone(self) -> None:
        clone = tempfile.mkdtemp(prefix="ameesh-10579-clone-")
        self.addCleanup(shutil.rmtree, clone, True)
        with mock.patch.object(lot_class, "repository", return_value=None), \
                mock.patch.object(lot_class, "named_repo_paths",
                                  return_value=["/nonexistent-10579", clone]) as named:
            got = verdict_carry._lot_repository(object(), {"app": "nexlink"}, self.MARKS)
        self.assertEqual(got, clone)
        self.assertEqual(named.call_args.args[2], "manaty/nexlink")

    def test_radar_repository_wins(self) -> None:
        with mock.patch.object(lot_class, "repository", return_value="/radar/clone"):
            got = verdict_carry._lot_repository(object(), {"app": "nexlink"}, self.MARKS)
        self.assertEqual(got, "/radar/clone")

    def test_nothing_known_stays_empty(self) -> None:
        with mock.patch.object(lot_class, "repository", return_value=None), \
                mock.patch.object(lot_class, "declared_repo_paths", return_value=[]):
            self.assertEqual(verdict_carry._lot_repository(object(), {"app": "x"}, []), "")


if __name__ == "__main__":
    unittest.main()

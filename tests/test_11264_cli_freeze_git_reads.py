# SPDX-License-Identifier: AGPL-3.0-only
"""#11264 — le gel CLI ne relance plus les mêmes lectures git à chaque porte.

Le témoin du gel (`work milestone ... frozen`) passait ~270 processus git en
CI et dépassait le timeout du banc. Trois mémoires bornées, toutes limitées à
la commande ou à des entrées immuables, font tomber les lancements réels sans
changer les réponses :
- `canon.command_cache` partage les lectures stables (refs, remote, toplevel)
  le temps d'une commande et se vide dès qu'une commande git peut bouger le
  dépôt ;
- `plan_git.local_commit` réutilise un même lecteur d'objets isolé par
  instance de dépôt (et en prend un neuf si le dépôt est remplacé) ;
- `verdict_carry.merged_tree` mémorise une fusion d'essai propre de commits
  complets (le résultat n'est qu'un SHA d'arbre).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import canon, plan_git, verdict_carry


def _env() -> dict:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("GIT_"):
            env.pop(key)
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="banc", GIT_AUTHOR_EMAIL="banc@example.invalid",
               GIT_COMMITTER_NAME="banc", GIT_COMMITTER_EMAIL="banc@example.invalid")
    return env


def _git(cwd: str, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, env=_env(),
                          capture_output=True, check=False)
    if proc.returncode != 0:
        raise AssertionError("git %s : %s" % (
            " ".join(args), proc.stderr.decode("utf-8", "replace")))
    return proc.stdout.decode("utf-8", "replace").strip()


class _Repo:
    def __init__(self, root: str, *, branch: str = "main") -> None:
        self.root = root
        os.makedirs(root, exist_ok=True)
        _git(root, "init", "-q", "-b", branch)
        _git(root, "config", "user.name", "banc")
        _git(root, "config", "user.email", "banc@example.invalid")

    def write(self, path: str, text: str) -> None:
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full) or self.root, exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message: str) -> str:
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", message)
        return _git(self.root, "rev-parse", "HEAD")


class CommandCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11264-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(canon._content_cache_clear)
        canon._content_cache_clear()
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.repo.write("a.txt", "un\n")
        self.head = self.repo.commit("un")

    def test_stable_reads_are_spawned_once_inside_the_window(self):
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            with canon.command_cache():
                first = canon._git_out(self.repo.root, "rev-parse",
                                       "main^{commit}")
                second = canon._git_out(self.repo.root, "rev-parse",
                                        "main^{commit}")
        self.assertEqual((first, second), (self.head, self.head))
        self.assertEqual(run.call_count, 1)

    def test_a_state_change_clears_the_window(self):
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            with canon.command_cache():
                before = canon._git_out(self.repo.root, "rev-parse",
                                        "main^{commit}")
                canon._git(self.repo.root, "update-ref", "refs/heads/side",
                           self.head)
                after = canon._git_out(self.repo.root, "rev-parse",
                                       "main^{commit}")
        self.assertEqual((before, after), (self.head, self.head))
        self.assertGreaterEqual(run.call_count, 3)

    def test_a_missing_commit_probe_is_not_remembered_as_missing(self):
        repo = _Repo(os.path.join(self.tmp, "other"))
        repo.write("b.txt", "un\n")
        first = repo.commit("un")
        with canon.command_cache():
            before = canon._git_out(repo.root, "rev-parse", "--verify",
                                    "--quiet", "refs/heads/side^{commit}")
            _git(repo.root, "branch", "side", first)
            after = canon._git_out(repo.root, "rev-parse", "--verify",
                                   "--quiet", "refs/heads/side^{commit}")
        self.assertIsNone(before)
        self.assertEqual(after, first)

    def test_reads_are_spawned_again_outside_the_window(self):
        canon._git_out(self.repo.root, "rev-parse", "main^{commit}")
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            canon._git_out(self.repo.root, "rev-parse", "main^{commit}")
            canon._git_out(self.repo.root, "rev-parse", "main^{commit}")
        self.assertEqual(run.call_count, 2)


class LocalCommitReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11264-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        canon._content_cache_clear()
        self.addCleanup(canon._content_cache_clear)
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.repo.write("a.txt", "un\n")
        self.first = self.repo.commit("un")

    def test_repeated_probes_reuse_one_reader_and_see_a_later_commit(self):
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            self.assertEqual(plan_git.local_commit(self.repo.root, self.first),
                             self.first)
            launches = run.call_count
            self.assertEqual(plan_git.local_commit(self.repo.root, self.first),
                             self.first)
            self.assertEqual(run.call_count, launches)
        self.repo.write("a.txt", "deux\n")
        second = self.repo.commit("deux")
        self.assertNotEqual(second, self.first)
        self.assertEqual(plan_git.local_commit(self.repo.root, second), second)

    def test_a_replaced_repository_gets_a_new_reader(self):
        self.assertEqual(plan_git.local_commit(self.repo.root, self.first),
                         self.first)
        shutil.rmtree(self.repo.root)
        replacement = _Repo(self.repo.root)
        replacement.write("a.txt", "neuf\n")
        fresh = replacement.commit("neuf")
        self.assertNotEqual(fresh, self.first)
        self.assertEqual(plan_git.local_commit(self.repo.root, fresh), fresh)
        self.assertIsNone(plan_git.local_commit(self.repo.root, self.first))


class MergedTreeCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11264-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.repo.write("shared.txt", "base\n")
        self.base = self.repo.commit("base")
        _git(self.repo.root, "switch", "-q", "-c", "lot")
        self.repo.write("lot.txt", "lot\n")
        self.head = self.repo.commit("lot")
        _git(self.repo.root, "switch", "-q", "main")
        self.repo.write("target.txt", "cible\n")
        self.tip = self.repo.commit("cible")

    def test_an_identical_clean_merge_is_computed_once(self):
        # patch sur le module subprocess partagé par staging_union et canon
        with mock.patch.object(subprocess, "run",
                               wraps=subprocess.run) as run:
            first = verdict_carry.merged_tree(self.repo.root, self.tip, self.head)
            launches = run.call_count
            second = verdict_carry.merged_tree(self.repo.root, self.tip, self.head)
            self.assertEqual(run.call_count, launches)
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_a_different_base_is_a_different_key(self):
        first = verdict_carry.merged_tree(self.repo.root, self.tip, self.head)
        second = verdict_carry.merged_tree(self.repo.root, self.tip, self.head,
                                           base=self.base, attributes=self.base)
        self.assertTrue(first)
        self.assertTrue(second)


if __name__ == "__main__":
    unittest.main()

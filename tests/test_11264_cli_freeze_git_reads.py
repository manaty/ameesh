# SPDX-License-Identifier: AGPL-3.0-only
"""#11264 — le gel CLI ne relance plus les mêmes lectures git à chaque porte.

Le témoin du gel (`work milestone ... frozen`) passait ~270 processus git en
CI et dépassait le timeout du banc. Trois mémoires bornées, toutes limitées à
la commande ou à des entrées immuables, font tomber les lancements réels sans
changer les réponses :
- `canon.command_cache` partage les **métadonnées de chemin** d'un dépôt
  (`--show-toplevel`, `--git-common-dir`, `--git-path …`) le temps d'une
  commande et les lectures de refs/config/remote avec une **empreinte de
  fraîcheur** recalculée à chaque usage (refs, objets, fichiers de config) ;
  `status`, `diff` et l'arbre de travail ne sont jamais mémorisés, et toute
  commande non prouvée lecture vide la fenêtre entière ;
- `plan_git.local_commit` réutilise un même lecteur d'objets isolé par
  instance de dépôt (nouveau lecteur si le dépôt est remplacé ou si un
  gc/prune a vidé le cache de contenu) ;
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

    def test_path_metadata_is_spawned_once_inside_the_window(self):
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            with canon.command_cache():
                top = canon._git_out(self.repo.root, "rev-parse",
                                     "--show-toplevel")
                top_again = canon._git_out(self.repo.root, "rev-parse",
                                           "--show-toplevel")
                objects = canon._git_out(self.repo.root, "rev-parse",
                                         "--git-path", "objects")
                objects_again = canon._git_out(self.repo.root, "rev-parse",
                                               "--git-path", "objects")
        self.assertEqual((top, top_again), (self.repo.root, self.repo.root))
        self.assertEqual((objects, objects_again), (objects, objects))
        self.assertEqual(run.call_count, 2)

    def test_a_write_command_clears_the_whole_window(self):
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            with canon.command_cache():
                before = canon._git_out(self.repo.root, "rev-parse",
                                        "--show-toplevel")
                canon._git(self.repo.root, "update-ref", "refs/heads/side",
                           self.head)
                after = canon._git_out(self.repo.root, "rev-parse",
                                       "--show-toplevel")
        self.assertEqual((before, after), (self.repo.root, self.repo.root))
        self.assertEqual(run.call_count, 3)

    def test_write_forms_are_never_taken_for_reads(self):
        # mty-amh-impl-13 (#59000) : ces sous-commandes écrivent et doivent
        # vider la fenêtre, jamais passer pour des lectures.
        for args in (("push",), ("branch", "x"), ("tag", "v1"),
                     ("worktree", "add", "/tmp/x"),
                     ("pull",), ("am",), ("restore", "a"),
                     ("update-index", "--refresh"),
                     ("config", "x.y", "2"), ("config", "--unset", "x.y"),
                     ("remote", "add", "o", "u"), ("remote", "set-url", "o", "u"),
                     ("symbolic-ref", "HEAD", "refs/heads/main"),
                     ("fetch",), ("commit", "-m", "x"),
                     ("update-ref", "refs/heads/x", self.head),
                     ("init",), ("clone", "a", "b")):
            self.assertFalse(canon._command_is_read_only(args), args)
        for args in (("rev-parse", "--show-toplevel"), ("status",),
                     ("config", "--get", "x.y"), ("remote", "get-url", "origin"),
                     ("symbolic-ref", "--short", "HEAD"), ("worktree", "list")):
            self.assertTrue(canon._command_is_read_only(args), args)

    def test_a_failed_path_read_is_not_remembered(self):
        empty = os.path.join(self.tmp, "vide")
        os.makedirs(empty)
        with canon.command_cache():
            before = canon._git_out(empty, "rev-parse", "--show-toplevel")
            _git(empty, "init", "-q")
            after = canon._git_out(empty, "rev-parse", "--show-toplevel")
        self.assertIsNone(before)
        self.assertEqual(after, os.path.realpath(empty))

    def test_reads_are_spawned_again_outside_the_window(self):
        canon._git_out(self.repo.root, "rev-parse", "--show-toplevel")
        with mock.patch.object(canon.subprocess, "run",
                               wraps=subprocess.run) as run:
            canon._git_out(self.repo.root, "rev-parse", "--show-toplevel")
            canon._git_out(self.repo.root, "rev-parse", "--show-toplevel")
        self.assertEqual(run.call_count, 2)

    def test_an_external_git_process_moving_a_ref_is_seen_immediately(self):
        # ameesh-cx2 (#59001) : mutation par un processus git externe, sans
        # passer par canon._git ni par une écriture de la fenêtre.
        self.repo.write("a.txt", "deux\n")
        second = self.repo.commit("deux")
        self.assertNotEqual(second, self.head)
        with canon.command_cache():
            before = canon._git_out(self.repo.root, "rev-parse", "--verify",
                                    "--quiet", "main^{commit}")
            _git(self.repo.root, "update-ref", "refs/heads/main", self.head)
            after = canon._git_out(self.repo.root, "rev-parse", "--verify",
                                   "--quiet", "main^{commit}")
        self.assertEqual((before, after), (second, self.head))

    def test_cached_ref_reads_hit_and_go_stale_only_on_state_change(self):
        self.repo.write("b.txt", "deux\n")
        second = self.repo.commit("deux")
        real_run = subprocess.run
        with mock.patch.object(canon.subprocess, "run", wraps=real_run) as run:
            with canon.command_cache():
                first = canon._git_out(self.repo.root, "rev-parse",
                                       "--verify", "--quiet",
                                       "main^{commit}")
                again = canon._git_out(self.repo.root, "rev-parse",
                                       "--verify", "--quiet",
                                       "main^{commit}")
                self.assertEqual((first, again), (second, second))
                self.assertEqual(run.call_count, 1)
                real_run(["git", "-C", self.repo.root, "update-ref",
                          "refs/heads/main", self.head],
                         env=_env(), capture_output=True, check=False)
                fresh = canon._git_out(self.repo.root, "rev-parse",
                                       "--verify", "--quiet",
                                       "main^{commit}")
                self.assertEqual(fresh, self.head)
                self.assertEqual(run.call_count, 2)

    def test_a_missing_ref_is_cached_until_an_external_process_creates_it(self):
        real_run = subprocess.run
        with mock.patch.object(canon.subprocess, "run", wraps=real_run) as run:
            with canon.command_cache():
                before = canon._git_out(self.repo.root, "rev-parse",
                                        "--verify", "--quiet",
                                        "refs/heads/side^{commit}")
                before_again = canon._git_out(
                    self.repo.root, "rev-parse", "--verify", "--quiet",
                    "refs/heads/side^{commit}")
                self.assertIsNone(before)
                self.assertIsNone(before_again)
                self.assertEqual(run.call_count, 1)
                real_run(["git", "-C", self.repo.root, "branch", "side",
                          self.head], env=_env(), capture_output=True,
                         check=False)
                after = canon._git_out(self.repo.root, "rev-parse",
                                       "--verify", "--quiet",
                                       "refs/heads/side^{commit}")
                self.assertEqual(after, self.head)
                self.assertEqual(run.call_count, 2)

    def test_negative_config_and_remote_reads_expire_with_the_config_stamp(self):
        real_run = subprocess.run
        with mock.patch.object(canon.subprocess, "run", wraps=real_run) as run:
            with canon.command_cache():
                config_before = canon._git_out(
                    self.repo.root, "config", "--get", "absent.key")
                config_again = canon._git_out(
                    self.repo.root, "config", "--get", "absent.key")
                remote_before = canon._git_out(
                    self.repo.root, "remote", "get-url", "origin")
                remote_again = canon._git_out(
                    self.repo.root, "remote", "get-url", "origin")
                self.assertIsNone(config_before)
                self.assertIsNone(config_again)
                self.assertIsNone(remote_before)
                self.assertIsNone(remote_again)
                self.assertEqual(run.call_count, 2)
                real_run(["git", "-C", self.repo.root, "config",
                          "absent.key", "valeur"], env=_env(),
                         capture_output=True, check=False)
                real_run(["git", "-C", self.repo.root, "remote", "add",
                          "origin", "https://example.invalid/un.git"],
                         env=_env(), capture_output=True, check=False)
                config_after = canon._git_out(
                    self.repo.root, "config", "--get", "absent.key")
                remote_after = canon._git_out(
                    self.repo.root, "remote", "get-url", "origin")
                self.assertEqual(config_after, "valeur")
                self.assertEqual(remote_after,
                                 "https://example.invalid/un.git")
                self.assertEqual(run.call_count, 4)

    def test_an_external_worktree_change_is_seen_by_status(self):
        with canon.command_cache():
            before = canon._git_out(self.repo.root, "status", "--porcelain")
            self.repo.write("neuf.txt", "nouveau\n")
            after = canon._git_out(self.repo.root, "status", "--porcelain")
        self.assertEqual(before, "")
        self.assertIn("neuf.txt", after or "")

    def test_external_config_and_remote_changes_are_seen_immediately(self):
        _git(self.repo.root, "config", "x.y", "1")
        _git(self.repo.root, "remote", "add", "origin",
             "https://example.invalid/un.git")
        with canon.command_cache():
            config_before = canon._git_out(self.repo.root, "config", "--get",
                                           "x.y")
            remote_before = canon._git_out(self.repo.root, "remote",
                                           "get-url", "origin")
            _git(self.repo.root, "config", "x.y", "2")
            _git(self.repo.root, "remote", "set-url", "origin",
                 "https://example.invalid/deux.git")
            config_after = canon._git_out(self.repo.root, "config", "--get",
                                          "x.y")
            remote_after = canon._git_out(self.repo.root, "remote",
                                          "get-url", "origin")
        self.assertEqual((config_before, config_after), ("1", "2"))
        self.assertEqual((remote_before, remote_after), (
            "https://example.invalid/un.git",
            "https://example.invalid/deux.git"))

    def test_a_linked_worktree_and_the_main_clone_see_each_other_changes(self):
        # #59000 cas 1 et 2 : fetch dans le clone principal vu du worktree lié,
        # commit dans le worktree lié vu du clone principal.
        origin = os.path.join(self.tmp, "origin.git")
        _git(self.tmp, "init", "--bare", "-q", origin)
        seed = _Repo(os.path.join(self.tmp, "seed"))
        seed.write("shared.txt", "un\n")
        first = seed.commit("un")
        _git(seed.root, "remote", "add", "origin", origin)
        _git(seed.root, "push", "-q", "origin", "main")
        clone = os.path.join(self.tmp, "clone")
        _git(self.tmp, "clone", "-q", origin, clone)
        _git(clone, "config", "user.name", "banc")
        _git(clone, "config", "user.email", "banc@example.invalid")
        worktree = os.path.join(self.tmp, "worktree")
        _git(clone, "worktree", "add", "-q", "-b", "wt", worktree)
        with canon.command_cache():
            fetched_before = canon._git_out(
                worktree, "rev-parse", "--verify", "--quiet",
                "origin/main^{commit}")
            self.assertEqual(fetched_before, first)
            seed.write("shared.txt", "deux\n")
            second = seed.commit("deux")
            _git(seed.root, "push", "-q", "origin", "main")
            _git(clone, "fetch", "-q", "origin")
            fetched_after = canon._git_out(
                worktree, "rev-parse", "--verify", "--quiet",
                "origin/main^{commit}")
            self.assertEqual(fetched_after, second)
            wt_before = canon._git_out(
                clone, "rev-parse", "--verify", "--quiet",
                "refs/heads/wt^{commit}")
            self.assertNotEqual(wt_before, "")
            with open(os.path.join(worktree, "wt.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("worktree\n")
            _git(worktree, "add", "-A")
            _git(worktree, "commit", "-qm", "wt")
            wt_head = _git(worktree, "rev-parse", "HEAD")
            wt_after = canon._git_out(
                clone, "rev-parse", "--verify", "--quiet",
                "refs/heads/wt^{commit}")
            self.assertEqual(wt_after, wt_head)
            self.assertNotEqual(wt_after, wt_before)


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

    def test_a_gc_after_a_positive_probe_does_not_keep_a_stale_hit(self):
        # N de mty-amh-impl-13 (#59000) : le lecteur persistant gardait un hit
        # positif du cache de contenu après gc/prune du dépôt réel, car le
        # vidage est indexé par le dépôt et non par le lecteur.
        self.assertEqual(plan_git.local_commit(self.repo.root, self.first),
                         self.first)
        _git(self.repo.root, "checkout", "-q", "--orphan", "vierge")
        _git(self.repo.root, "rm", "-rf", "-q", ".")
        self.repo.write("b.txt", "autre\n")
        _git(self.repo.root, "add", "-A")
        _git(self.repo.root, "commit", "-qm", "autre")
        _git(self.repo.root, "branch", "-D", "main")
        _git(self.repo.root, "reflog", "expire", "--expire=now", "--all")
        canon._git(self.repo.root, "gc", "--prune=now", "--quiet")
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

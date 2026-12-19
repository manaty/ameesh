# SPDX-License-Identifier: AGPL-3.0-only
"""#10835 — un `git grep` plus long que le budget du passage finit au cache.

Témoin du lot : sous charge, le seul balayage `git grep -h -I -G` de l'arbre
dépassait l'échéance de 300 s ; tué sans résultat, il n'entrait jamais au
cache de l'hôte et le même refus revenait à chaque passage (#10137 bloquait
toute la file). Désormais l'étape refusée laisse une chauffe détachée remplir
l'entrée : le premier passage refuse, le suivant est servi par le cache.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from ameesh import canon, grep_cache, review_authors


def _git(cwd: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="banc", GIT_AUTHOR_EMAIL="banc@example.invalid",
               GIT_COMMITTER_NAME="banc", GIT_COMMITTER_EMAIL="banc@example.invalid")
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                          check=True).stdout.decode("utf-8").strip()


class WarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t10835-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")
        with open(os.path.join(self.repo, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("un = 1\ndeux = 2\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "c")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        self.cache = os.path.join(self.tmp, "cache")
        env = mock.patch.dict(os.environ, {"AMEESH_GREP_CACHE": "on",
                                           "AMEESH_GREP_CACHE_DIR": self.cache})
        env.start()
        self.addCleanup(env.stop)
        switch = mock.patch.object(grep_cache, "ENABLED", True)
        switch.start()
        self.addCleanup(switch.stop)
        procs = mock.patch.object(review_authors, "_WARM_PROCS", [], create=True)
        procs.start()
        self.addCleanup(procs.stop)
        canon._content_cache_clear()
        self.addCleanup(canon._content_cache_clear)
        # Plus de lignes que TREE_LINES_WHOLE_MAX : lecture complète (-G).
        self.lines = ["un = 1"] + ["absente %d" % n for n in
                                   range(review_authors.TREE_LINES_WHOLE_MAX + 1)]

    def over_budget(self):
        """Le `git grep` sous charge : il dépasse toujours l'échéance."""
        real = review_authors._sweep_grep

        def slow(repo, rev, args, patterns, step):
            sweep = review_authors.active_sweep()
            if sweep is not None and not getattr(review_authors, "_WARMING", False):
                sweep.trip(step)
            return real(repo, rev, args, patterns, step)
        return mock.patch.object(review_authors, "_sweep_grep", side_effect=slow)

    def warm_inline(self):
        """La chauffe détachée, exécutée sur place à la fin du passage."""
        launched = []
        real = subprocess.Popen

        def spawn(argv, *args, **kwargs):
            if review_authors.WARM_ENTRY not in argv:
                return real(argv, *args, **kwargs)
            launched.append(argv)
            return mock.Mock(**{"poll.return_value": None})
        return launched, mock.patch.object(review_authors.subprocess, "Popen",
                                           side_effect=spawn)

    def run_warm(self, argv):
        saved = review_authors._WARMING
        try:
            return review_authors._warm_main(argv[-1])
        finally:
            review_authors._WARMING = saved

    def passage(self):
        canon._content_cache_clear()
        grep_cache._reset_process_state()
        with review_authors.sweep_deadline(300, "lot #10137") as sweep:
            return review_authors._tree_lines(self.repo, self.head, self.lines), sweep

    def test_a_grep_over_budget_is_warmed_and_the_next_passage_is_served(self):
        launched, popen = self.warm_inline()
        with self.over_budget(), popen:
            with self.assertRaises(review_authors.SweepDeadline) as caught:
                self.passage()
            self.assertIn("git grep -h -I -G -f - %s" % self.head, str(caught.exception))
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0][:2], [sys.executable, "-c"])
            self.assertEqual(self.run_warm(launched[0]), 0)
            found, sweep = self.passage()      # toujours « sous charge »
        self.assertEqual(found, {"un = 1"})
        self.assertEqual(sweep.tripped, "")
        self.assertEqual(len(launched), 1)

    def test_targeted_and_source_steps_are_warmed_too(self):
        launched, popen = self.warm_inline()
        with self.over_budget(), popen:
            with review_authors.sweep_deadline(300, "lot #1"):
                with self.assertRaises(review_authors.SweepDeadline):
                    review_authors._tree_lines(self.repo, self.head, ["un = 1"])
                with self.assertRaises(review_authors.SweepDeadline):
                    review_authors._source_paths(self.repo, self.head, ["deux = 2"], {})
            self.assertEqual([self.run_warm(argv) for argv in launched], [0, 0])
            with review_authors.sweep_deadline(300, "lot #1") as sweep:
                self.assertEqual(review_authors._tree_lines(
                    self.repo, self.head, ["un = 1"]), {"un = 1"})
                self.assertEqual(review_authors._source_paths(
                    self.repo, self.head, ["deux = 2"], {}), {"a.py"})
        self.assertEqual(sweep.tripped, "")

    def test_an_exhausted_budget_before_the_step_also_warms_it(self):
        launched, popen = self.warm_inline()
        with popen, review_authors.sweep_deadline(0, "lot #2"):
            with self.assertRaises(review_authors.SweepDeadline):
                review_authors._tree_lines(self.repo, self.head, self.lines)
        self.assertEqual(len(launched), 1)
        with open(launched[0][-1], encoding="utf-8") as handle:
            spec = json.load(handle)
        self.assertEqual((spec["rev"], spec["mode"], spec["patterns"]),
                         (self.head, "tree-lines-I", []))

    def test_no_warm_without_the_host_cache_nor_from_a_warm(self):
        launched, popen = self.warm_inline()
        with popen, review_authors.sweep_deadline(0, "lot #3"):
            with mock.patch.object(grep_cache, "ENABLED", False), \
                    self.assertRaises(review_authors.SweepDeadline):
                review_authors._tree_lines(self.repo, self.head, ["un = 1"])
            with mock.patch.object(review_authors, "_WARMING", True), \
                    self.assertRaises(review_authors.SweepDeadline):
                review_authors._tree_lines(self.repo, self.head, ["un = 1"])
        self.assertEqual(launched, [])

    def test_a_second_warm_of_the_same_entry_steps_aside(self):
        launched, popen = self.warm_inline()
        with popen, review_authors.sweep_deadline(0, "lot #4"):
            for _ in range(2):
                with self.assertRaises(review_authors.SweepDeadline):
                    review_authors._tree_lines(self.repo, self.head, self.lines)
        with mock.patch.object(review_authors.fcntl, "flock", side_effect=BlockingIOError), \
                mock.patch.object(grep_cache, "cached") as cached:
            self.assertEqual(self.run_warm(launched[1]), 0)
        cached.assert_not_called()
        self.assertFalse(os.path.exists(launched[1][-1]))

    def test_the_real_detached_warm_fills_the_cache(self):
        with self.over_budget():
            with self.assertRaises(review_authors.SweepDeadline):
                self.passage()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            canon._content_cache_clear()
            grep_cache._reset_process_state()
            with self.over_budget():
                try:
                    found, _sweep = self.passage()
                except review_authors.SweepDeadline:
                    time.sleep(0.2)
                    continue
            self.assertEqual(found, {"un = 1"})
            for proc in getattr(review_authors, "_WARM_PROCS", ()):
                proc.wait(timeout=60)
            return
        self.fail("the detached warm never filled the host cache")

    def test_an_oversized_entry_warmed_in_another_process_is_served(self):
        """B/P1 cx2, ds : au-delà de MAX_ENTRY_BYTES, l'entrée chauffée est
        publiée et relue par un autre processus, pas seulement mémoïsée."""
        small = mock.patch.object(grep_cache, "MAX_ENTRY_BYTES", 1)
        entry = mock.patch.object(
            review_authors, "WARM_ENTRY",
            "import sys; from ameesh import grep_cache, review_authors; "
            "grep_cache.MAX_ENTRY_BYTES = 1; "
            "sys.exit(review_authors._warm_main(sys.argv[1]))")
        with small, entry:
            # Un passage qui finit son balayage ne publie pas l'entrée trop
            # grosse : le processus suivant n'a rien sur disque.
            self.assertEqual(self.passage()[0], {"un = 1"})
            self.assertEqual(grep_cache.stats()["oversized"], 1)
            with self.over_budget():
                with self.assertRaises(review_authors.SweepDeadline):
                    self.passage()
            for proc in review_authors._WARM_PROCS:
                self.assertEqual(proc.wait(timeout=60), 0)
            with self.over_budget():
                found, sweep = self.passage()   # mémo vidé : lu sur disque
        self.assertEqual(found, {"un = 1"})
        self.assertEqual(sweep.tripped, "")
        self.assertEqual(grep_cache.stats()["memo_hits"], 0)


if __name__ == "__main__":
    unittest.main()

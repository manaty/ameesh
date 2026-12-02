# SPDX-License-Identifier: AGPL-3.0-only
"""#9600 — un lot validé doit pouvoir s'inscrire au train, même quand Git
rend un ancêtre de la cible comme « hors cible ».

Trois défauts distincts, une même panne :
1. `rev-list --not <cible>` peut laisser fuiter un ancêtre quand une date de
   commit précède celle de ses parents (commit de train daté 2000-01-01) ;
   `_not_in_target` doit alors trancher par `merge-base --is-ancestor`.
2. la date fixe des commits de train rendait ce désordre possible ; elle est
   désormais déterministe et strictement postérieure aux parents.
3. `queue add` refuse une tête de travail sur une cible d'intégration ; quand
   un train sert cette cible, il accepte l'inscription (sans fusion directe).
"""
from __future__ import annotations

import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from ameesh import review_authors, train_git


class _GitRepo:
    """Un dépôt minimal, sans base ni canon."""

    def __init__(self, root):
        from .test_2447_review_designation_activation import _Repo
        self.root = root
        self.inner = _Repo(root)

    def git(self, *args, env=None):
        return self.inner.git(*args, env=env)

    def write(self, path, text):
        self.inner.write(path, text)

    def commit(self, message):
        return self.inner.commit(message)


class RevListLeakTest(unittest.TestCase):
    """#9600 (1) : la fuite de `rev-list` ne retire plus un auteur de la cible."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-9600-rev-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = _GitRepo(os.path.join(self.tmp, "depot"))
        self.repo.write("base.txt", "base\n")
        self.base = self.repo.commit("base")
        self.repo.write("target.txt", "target\n")
        self.target = self.repo.commit("target lot")
        self.repo.git("checkout", "-q", "-b", "lot-9600", self.base)
        self.repo.write("lot.txt", "lot\n")
        self.outside = self.repo.commit("lot outside")

    def leak(self, leaked):
        real = review_authors._read_out

        def read(repo, *args, **kwargs):
            if args and args[0] == "rev-list":
                return leaked + "\n"
            return real(repo, *args, **kwargs)
        return mock.patch.object(review_authors, "_read_out", side_effect=read)

    def test_a_leaked_ancestor_is_removed_by_exact_ancestry(self):
        # Sans la preuve d'ascendance, `base` resterait dans `kept` : il est
        # présent dans la sortie simulée de rev-list, donc « hors cible ».
        with self.leak(self.base):
            self.assertEqual(
                review_authors._not_in_target(self.repo.root, [self.base], self.target),
                [])

    def test_a_leaked_outside_commit_stays(self):
        with self.leak(self.outside):
            self.assertEqual(
                review_authors._not_in_target(self.repo.root, [self.outside], self.target),
                [self.outside])


class TrainCommitDateTest(unittest.TestCase):
    """#9600 (2) : la date du commit de train suit ses parents, sans hasard."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-9600-date-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(self.tmp, exist_ok=True)
        self.repo = _GitRepo(self.tmp)
        self.repo.write("f.txt", "x\n")
        self.repo.git("add", "-A")
        self.tree = self.repo.git("write-tree")
        self.repository = train_git.Repository.__new__(train_git.Repository)
        self.repository.clone = types.SimpleNamespace(path=self.repo.root)

    def parent(self, stamp, message):
        env = dict(self.repo.inner.dry, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        self.repo.git("commit", "-qm", message, env=env)
        return self.repo.git("rev-parse", "HEAD")

    def date(self, sha):
        return int(self.repo.git("show", "-s", "--format=%ct", sha))

    def test_the_train_commit_is_dated_strictly_after_its_parents(self):
        parent = self.parent("2026-01-02T03:04:05Z", "parent")
        first = self.repository._commit(self.tree, [parent], "train 1")
        self.assertEqual(self.date(first), self.date(parent) + 1)
        second = self.repository._commit(self.tree, [first], "train 2")
        self.assertEqual(self.date(second), self.date(first) + 1)

    def test_the_same_plan_replays_the_same_commit(self):
        parent = self.parent("2026-01-02T03:04:05Z", "parent")
        first = self.repository._commit(self.tree, [parent], "same")
        again = self.repository._commit(self.tree, [parent], "same")
        self.assertEqual(first, again)


class QueueAddTrainEnrollmentTest(unittest.TestCase):
    """#9600 (3) : une cible servie par un train actif passe par
    l'inscription de paquet, jamais par une ligne de fusion directe."""

    def setUp(self):
        from ameesh import merge_queue, pilot_gesture, train_assembly
        self.merge_queue = merge_queue
        self.train_assembly = train_assembly
        self.project = types.SimpleNamespace(name="p", target="main")
        self.cfg = types.SimpleNamespace(train={"mode": "active"})

    def call(self):
        return self.merge_queue.train_enrollment(
            self.cfg, None, self.project, 4, clone=object(), actor="orch")

    def test_no_train_configuration_falls_back_to_the_radar_queue(self):
        with mock.patch.object(
                self.train_assembly, "project_of",
                side_effect=self.train_assembly.ConfigurationError("no train")):
            self.assertIsNone(self.call())

    def test_a_host_without_a_declared_radar_project_opens_the_disposable_queue(self):
        # #1761: project=None is a supported path; no attribute may be read.
        self.assertIsNone(self.merge_queue.train_enrollment(
            self.cfg, None, None, 4, clone=object(), actor="orch"))

    def test_an_active_train_candidate_is_enrolled_as_a_packet(self):
        from ameesh import pilot_gesture
        spec = types.SimpleNamespace(candidate=True, target="main")
        entry = {"work_item_id": 4, "target": "main", "frozen_sha": "a" * 40}
        with mock.patch.object(self.train_assembly, "project_of", return_value=spec), \
                mock.patch.object(self.train_assembly, "enroll_lot",
                                  return_value={"entry": entry}) as enroll, \
                mock.patch.object(pilot_gesture, "guard", return_value=None):
            self.assertEqual(self.call(), entry)
        enroll.assert_called_once()
        self.assertEqual(enroll.call_args.args[3], 4)

    def test_a_refused_enrollment_is_named_not_turned_into_a_direct_row(self):
        spec = types.SimpleNamespace(candidate=True, target="main")
        with mock.patch.object(self.train_assembly, "project_of", return_value=spec), \
                mock.patch.object(self.train_assembly, "enroll_lot",
                                  side_effect=self.train_assembly.train.TrainError(
                                      "candidate refused: pilot-hold by orchestrateur")):
            with self.assertRaisesRegex(self.merge_queue.QueueError, "pilot-hold"):
                self.call()

    def test_a_shadow_train_does_not_enroll(self):
        self.cfg.train = {"mode": "shadow"}
        spec = types.SimpleNamespace(candidate=True, target="main")
        with mock.patch.object(self.train_assembly, "project_of", return_value=spec):
            self.assertIsNone(self.call())


if __name__ == "__main__":
    unittest.main()

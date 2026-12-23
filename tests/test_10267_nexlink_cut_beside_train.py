# SPDX-License-Identifier: AGPL-3.0-only
"""#10267: a Nexlink train landing is cut without `--force`; a missing `node`
is named.

11/12 02:09Z: the train landed on develop (80a86bbf9), then recomposed at
once (#9866) and held the develop lease again: the release tick answered
`waiting-packet` at every pass until the bureau's `cutoff --force`. That
`--force`, run from a shell without /opt/node/bin, then failed as "final-tree
CI plan unavailable" (the planner's OSError).
"""
import contextlib
import os
import stat
import tempfile
import types
import unittest
from unittest import mock

from ameesh import ci, release_cutoff as rc
from ameesh.modules.nexlink import release as nx

AT = 1_765_418_940.0  # the landing's committer time
NOW = AT + 3600.0
LANDING = "80a86bbf9" + "0" * 31


def _lease(holder):
    @contextlib.contextmanager
    def lease(db, project):
        if holder is None:
            yield {"held": True, "holder": None, "key": "k", "owner": "release:x",
                   "epoch": 3}
        else:
            yield {"held": False, "holder": holder, "key": "k", "owner": None,
                   "epoch": None}
    return lease


class CutBesideTrainTests(unittest.TestCase):
    def setUp(self):
        self.project = types.SimpleNamespace(name="nexlink", repo="/nonexistent",
                                             window_s=1800.0)
        self.rules = types.SimpleNamespace(release_debounce_seconds=300)
        self.saved = []

    def cut(self, holder, *, state=None, head_merge=None):
        slot = dict(state or {})
        head_merge = head_merge or {"sha": LANDING, "at": AT, "pr": None}
        with mock.patch.object(nx, "_signature_held_candidates", return_value=[]), \
                mock.patch.object(rc, "packet_trigger", return_value=True), \
                mock.patch.object(rc, "packet_lease", _lease(holder)), \
                mock.patch.object(rc, "release_slot",
                                  return_value=(AT, "train 80a86bbf9")), \
                mock.patch.object(nx, "snapshot",
                                  return_value=("h" * 40, "h" * 40, "m" * 40, {}, "packet")), \
                mock.patch.object(nx, "previous_release", return_value="p" * 40), \
                mock.patch.object(nx, "already_cut", return_value=None), \
                mock.patch.object(nx, "choose_version", return_value="11dp"), \
                mock.patch.object(nx, "merge_candidate", return_value="c" * 40), \
                mock.patch.object(rc, "same_tree", return_value=False), \
                mock.patch.object(rc, "last_packet_merge",
                                  return_value=head_merge) as self.head_slot:
            return nx._cut(None, object(), self.project, slot, {}, self.rules,
                           types.SimpleNamespace(commit="canon"), now=NOW, at=AT,
                           label="train 80a86bbf9", force=False, version=None,
                           save=lambda: self.saved.append(True))

    def test_a_landing_under_a_train_lease_is_cut(self):
        cut = self.cut("train:ameesh-agents-2")
        self.assertIn("pending", cut, cut)
        self.assertEqual(cut["pending"]["base"], "h" * 40)
        self.assertEqual(cut["pending"]["label"], "train 80a86bbf9")
        self.assertTrue(self.saved)
        self.assertEqual(self.head_slot.call_args.args[1], "h" * 40)

    def test_a_train_landing_after_the_slot_read_waits_for_its_debounce(self):
        # reviews #53788/#53792: the slot read gave A (80a86bbf9), the train
        # promoted B before `snapshot`: B is not cut under A's slot
        landed = AT + 600.0
        cut = self.cut("train:ameesh-agents-2",
                       head_merge={"sha": "h" * 40, "at": landed, "pr": None})
        self.assertNotIn("pending", cut)
        self.assertEqual(cut["result"], "debounce", cut)
        self.assertEqual(cut["cutoff_at"], landed)
        self.assertEqual(cut["resume_at"], landed + 300)
        self.assertFalse(self.saved)

    def test_a_landing_already_cut_still_waits_beside_the_train(self):
        cut = self.cut("train:ameesh-agents-2", state={"last_cutoff": AT})
        self.assertNotIn("pending", cut)
        self.assertFalse(self.saved)

    def test_another_holder_still_defers(self):
        for holder in ("release:abc", "land:10091", "", "paquet:7440"):
            with self.subTest(holder=holder):
                cut = self.cut(holder)
                self.assertEqual(cut["result"], "waiting-packet", cut)
                self.assertEqual(cut["holder"], holder)
        self.assertFalse(self.saved)

    def test_a_free_lease_cuts_as_before(self):
        self.assertIn("pending", self.cut(None))


class NodeProgramTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.node = os.path.join(self.temp.name, "node")
        with open(self.node, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(self.node, stat.S_IRWXU)
        self.empty = os.path.join(self.temp.name, "empty")
        os.mkdir(self.empty)

    def env(self, **values):
        return mock.patch.dict(os.environ, values, clear=False)

    def test_the_path_comes_first(self):
        with self.env(PATH=self.temp.name, AMEESH_NODE=""):
            self.assertEqual(rc.node_program(), self.node)

    def test_the_service_directories_cover_a_bare_shell(self):
        with self.env(PATH=self.empty, AMEESH_NODE=""), \
                mock.patch.object(rc, "NODE_DIRS", (self.temp.name,)):
            self.assertEqual(rc.node_program(), self.node)

    def test_an_explicit_path_wins_and_a_wrong_one_is_none(self):
        with self.env(PATH=self.empty, AMEESH_NODE=self.node):
            self.assertEqual(rc.node_program(), self.node)
        with self.env(PATH=self.temp.name,
                      AMEESH_NODE=os.path.join(self.empty, "node")):
            self.assertIsNone(rc.node_program())

    def test_the_release_plan_names_a_missing_node(self):
        pending = {"sha": "c" * 40, "integration": "integration/release-11dp",
                   "main": "m" * 40}
        with mock.patch.object(rc, "node_program", return_value=None), \
                mock.patch.object(rc, "_worktree") as worktree:
            with self.assertRaises(rc.ReleaseError) as raised:
                nx.ci_plan(types.SimpleNamespace(repo="/nonexistent"), pending)
        self.assertIn("node introuvable", str(raised.exception))
        self.assertNotIn("unavailable", str(raised.exception))
        worktree.assert_not_called()

    def test_the_repository_planner_names_a_missing_node(self):
        api = mock.Mock(return_value={"content": "eA=="})
        with mock.patch.object(rc, "node_program", return_value=None), \
                mock.patch.object(rc, "_git") as git:
            with self.assertRaises(ci.GelError) as raised:
                ci._repository_dispatch_plan(
                    None, None, None, api, "o/r", "integration/x", "c" * 40,
                    script="scripts/ci/dispatch.mjs", checkout="/nonexistent")
        self.assertIn("node introuvable", str(raised.exception))
        git.assert_not_called()


if __name__ == "__main__":
    unittest.main()

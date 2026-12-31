# SPDX-License-Identifier: AGPL-3.0-only
"""The reason for preserving a worktree matches the preservation guard."""
import unittest

from ameesh import housekeeping


class WorktreeReasonTest(unittest.TestCase):
    def test_integrated_but_unpushed_commit_is_reported(self):
        state = {"head": "abc123", "clean": True, "integrated": True,
                 "pushed": False, "reason": ""}
        self.assertIn("commits not pushed", housekeeping.kept_detail("lot delivered", state))
        self.assertEqual("commits not pushed", housekeeping._unsaved_work(state))

    def test_integrated_and_pushed_commit_is_not_reported_as_unpushed(self):
        state = {"head": "abc123", "clean": False, "integrated": True,
                 "pushed": True, "reason": "modified or untracked files"}
        self.assertNotIn("commits not pushed", housekeeping.kept_detail("lot delivered", state))
        self.assertEqual("modified or untracked files", housekeeping._unsaved_work(state))

# SPDX-License-Identifier: AGPL-3.0-only
"""Delivered notes do not hide merge corrections in progress milestones."""
import unittest

from ameesh import progress


class DeliveredNoteMilestonesTest(unittest.TestCase):
    def test_note_and_correction_cancel_merge(self):
        events = [{"state": state, "created_ts": at} for state, at in (
            ("intake", 0), ("merged", 10), ("delivered", 20), ("build", 30))]
        rows = [{"kind": "merged", "at_ts": 10}]
        self.assertIsNone(progress._work_item_milestones({}, events, [], rows)["merged"])

    def test_note_alone_preserves_merge(self):
        events = [{"state": state, "created_ts": at} for state, at in (
            ("intake", 0), ("merged", 10), ("delivered", 20))]
        rows = [{"kind": "merged", "at_ts": 10}]
        self.assertEqual(progress._work_item_milestones({}, events, [], rows)["merged"], 10)

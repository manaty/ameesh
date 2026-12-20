import unittest

from ameesh import slo


class VehicleExitsTest(unittest.TestCase):
    def test_queue_and_train_exits_restart_each_lot_clock(self):
        events = [
            {"work_item_id": 1, "note": "merge queue: taken out (red)", "created_ts": 60},
            {"work_item_id": 2, "note": "merge queue of main: ejected, conflict", "created_ts": 61},
            {"work_item_id": 3, "note": "train: deferred at composition: conflict", "created_ts": 62},
            {"work_item_id": 4, "note": "integration train: CI red", "created_ts": 63},
            {"work_item_id": 5, "note": "merge queue of main: queued", "created_ts": 64},
            {"work_item_id": 6, "note": "train: deferred: source changed", "created_ts": 65},
            {"work_item_id": 7, "note": "merge queue: withdrawn (production review quorum "
             "missing #8101)", "created_ts": 66},
        ]
        self.assertEqual(slo.vehicle_exits(events), {1: 60, 2: 61, 3: 62, 4: 63, 6: 65, 7: 66})

    def test_packet_and_queue_exits_keep_latest(self):
        events = [
            {"work_item_id": 9, "note": "merge queue: taken out", "created_ts": 60},
            {"work_item_id": 99, "note": "packet composition recorded: x; removed: #9", "created_ts": 70},
        ]
        self.assertEqual(slo.vehicle_exits(events), {9: 70})


class RecentAuthorTest(unittest.TestCase):
    def test_only_recent_author_actions_or_branch_head_count(self):
        from ameesh.exploitation import _recent_author_activity
        row = {"assignee": "author", "branch_head_ts": 70}
        self.assertTrue(_recent_author_activity(row, [], [], 74, 30))
        row["branch_head_ts"] = 40
        self.assertFalse(_recent_author_activity(row, [{"actor": "pilot", "created_ts": 73}], [], 74, 30))
        self.assertTrue(_recent_author_activity(row, [{"actor": "author", "created_ts": 70}], [], 74, 30))
        self.assertTrue(_recent_author_activity(row, [], [{"actor": "author", "at_ts": 70}], 74, 30))
        self.assertFalse(_recent_author_activity(row, [], [], 74, 30))
        self.assertFalse(_recent_author_activity({"assignee": "author", "branch_head_ts": 80}, [], [], 74, 30))


class RuntimeDeferralTest(unittest.TestCase):
    def test_preflight_receipts_distinguish_compositions(self):
        from unittest import mock
        from ameesh import train, train_runtime
        runtime = object.__new__(train_runtime.Runtime)
        runtime.admissions = mock.Mock()
        runtime.admissions.note_deferred.return_value = ""
        runtime.notify = mock.Mock()
        row = {"work_item_id": 1, "generation": 1, "frozen_id": 1,
               "frozen_sha": "a" * 40, "target": "main", "source": "repo"}
        for attempt in (3600, 3601):
            with self.assertRaises(train.MemberDeferred):
                runtime._defer_member(row, "CI source changed", attempt)
        notes = [call.args[1] for call in runtime.admissions.note_deferred.call_args_list]
        self.assertEqual(notes, ["CI source changed [composition 3600]",
                                 "CI source changed [composition 3601]"])

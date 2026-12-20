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
        ]
        self.assertEqual(slo.vehicle_exits(events), {1: 60, 2: 61, 3: 62, 4: 63})

    def test_packet_and_queue_exits_keep_latest(self):
        events = [
            {"work_item_id": 9, "note": "merge queue: taken out", "created_ts": 60},
            {"work_item_id": 99, "note": "packet composition recorded: x; removed: #9", "created_ts": 70},
        ]
        self.assertEqual(slo.vehicle_exits(events), {9: 70})

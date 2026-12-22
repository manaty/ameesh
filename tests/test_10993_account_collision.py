import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ameesh import account_collision


class Operations:
    def __init__(self, rows):
        self.rows = rows

    def listing(self):
        return [{"name": "one", "host": "alpha"},
                {"name": "two", "host": "beta"}]

    def latest_gauges(self, **kwargs):
        return self.rows


def reading(source, used, stamp=990, reset=2000):
    return {"harness": "codex", "account": "primary", "key": "seven_day",
            "source": source, "used": used, "produced_ts": stamp,
            "resets_at_ts": reset}


class CollisionTests(unittest.TestCase):
    def find(self, rows):
        with patch.object(account_collision.storage, "of", return_value=SimpleNamespace(
                operations=Operations(rows))):
            return account_collision.suspects(None, 1000)

    def test_divergence_and_reset(self):
        expected = [("codex", "primary", ["alpha", "beta"])]
        self.assertEqual(self.find([reading("one", .4), reading("two", .55)]), expected)
        self.assertEqual(self.find([reading("one", .4), reading("two", .4, reset=2400)]), expected)

    def test_no_evidence_for_jitter_stale_or_unknown_source(self):
        for second in (reading("two", .45, reset=2100), reading("two", .9, stamp=1),
                       reading("unknown", .9)):
            self.assertEqual(self.find([reading("one", .4), second]), [])

    def test_doctor_only_local_declared_and_no_raw_readings(self):
        cfg = SimpleNamespace(host="alpha", accounts={})
        with patch.object(account_collision, "suspects", return_value=[
                ("codex", "primary", ["alpha", "beta"])]), patch.object(
                account_collision.accounts, "parse", return_value={"codex": [SimpleNamespace(name="primary")]}):
            lines = account_collision.doctor_lines(cfg, None, 1000)
        self.assertEqual(len(lines), 1)
        self.assertIn("alpha, beta", lines[0])
        self.assertIn("possibly", lines[0])
        self.assertNotIn(".55", lines[0])

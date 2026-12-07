# SPDX-License-Identifier: AGPL-3.0-only
"""#9964 : relevé horaire de la consommation GitHub par hôte, et sa vue."""
from __future__ import annotations

import json
import os
import tempfile
import types
import unittest
from unittest import mock

from ameesh import github_usage

HOUR = 499_062  # 2026-12-07T06:00Z


def _gestes(state_dir, lines):
    folder = os.path.join(state_dir, "github")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "gestes-2026-12.jsonl"), "w", encoding="utf-8") as fh:
        for ts, agent, argv in lines:
            fh.write(json.dumps({"ts": ts, "agent": agent, "argv": argv}) + "\n")


class HostUsageTest(unittest.TestCase):

    def test_shared_cost_excludes_304_and_keeps_lowest_remaining(self):
        consumers = {str(HOUR): {
            "a": {"agent": "impl-1", "caller": "notify", "role": "", "resource": "core",
                  "requests": 10, "not_modified": 4, "remaining": 900, "reset": 7},
            "b": {"agent": "impl-1", "caller": "notify", "role": "", "resource": "core",
                  "requests": 5, "not_modified": 0, "remaining": 300, "reset": 7}},
            str(HOUR - 1): {"c": {"requests": 99}}}
        shared, observed = github_usage.shared_usage(consumers, HOUR)
        self.assertEqual((shared["requests"], shared["not_modified"], shared["cost"]),
                         (15, 4, 11))
        self.assertEqual(shared["top"][0]["requests"], 15)
        self.assertEqual(observed, {"core:7": 300})

    def test_direct_counts_only_the_hour_by_bucket(self):
        with tempfile.TemporaryDirectory() as d:
            _gestes(d, [
                ("2026-12-07T06:01:00+0000", "impl-1", ["run", "list", "--repo", "x"]),
                ("2026-12-07T06:02:00+0000", "impl-1", ["run", "list", "--repo", "x"]),
                ("2026-12-07T06:03:00+0000", "impl-2", ["pr", "view", "1"]),
                ("2026-12-07T06:04:00+0000", "impl-2", ["pr", "merge", "1"]),
                ("2026-12-07T06:05:00+0000", "", ["api", "--paginate", "repos/o/r/issues"]),
                ("2026-12-07T07:00:00+0000", "impl-2", ["run", "list"])])
            direct = github_usage.direct_usage(d, HOUR)
        self.assertEqual(direct["invocations"], 5)
        self.assertEqual(direct["by_resource"], {"core": 3, "graphql": 1, "write": 1})
        self.assertEqual(direct["paginated"], 1)
        self.assertEqual(direct["top"][0],
                         {"agent": "impl-1", "command": "run list", "resource": "core",
                          "requests": 2})


class PublishTest(unittest.TestCase):

    def test_once_per_host_hour(self):
        recorded = []
        events = types.SimpleNamespace(record=lambda *a: recorded.append(a) or 1)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("ameesh.storage.of", return_value=types.SimpleNamespace(events=events)):
            cfg = types.SimpleNamespace(state_dir=d, host="h1")
            now = (HOUR + 1) * 3600 + 30
            first = github_usage.publish(cfg, object(), now=now)
            again = github_usage.publish(cfg, object(), now=now + 60)
        self.assertEqual(first["hour"], HOUR)
        self.assertIsNone(again)
        self.assertEqual([(a[0], a[1]) for a in recorded], [("github.usage", "h1:%d" % HOUR)])

    def test_failed_record_is_retried(self):
        def boom(*a):
            raise OSError("db")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("ameesh.storage.of",
                           return_value=types.SimpleNamespace(
                               events=types.SimpleNamespace(record=boom))):
            cfg = types.SimpleNamespace(state_dir=d, host="h1")
            with self.assertRaises(OSError):
                github_usage.publish(cfg, object(), now=(HOUR + 1) * 3600)
            self.assertFalse(os.path.exists(os.path.join(d, "github", github_usage.MARKER)))


class AggregateTest(unittest.TestCase):

    def test_hosts_summed_against_observed(self):
        def usage(host, cost, direct, remaining):
            return {"schema": github_usage.SCHEMA, "host": host, "hour": HOUR,
                    "shared": {"cost": cost, "not_modified": 0, "top": []},
                    "direct": {"invocations": direct, "by_resource": {}, "top": []},
                    "observed": {"core:9": remaining}}
        rows = github_usage.aggregate([usage("a1", 600, 10, 2000), usage("a3", 0, 9, 1500),
                                       usage("a1", 1, 1, 0), {"schema": "other"}])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["attributed"], 619)
        self.assertEqual(rows[0]["observed"], {"core:9": 1500})
        text = "\n".join(github_usage.render(rows))
        self.assertIn("619 attribués", text)
        self.assertIn("≥ 3500", text)


if __name__ == "__main__":
    unittest.main()

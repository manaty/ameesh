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
        # relevés d'avant #10778 (sans `windows`) : la dernière réponse seule
        self.assertEqual(observed, {"core:7": {"token": "notify", "hi": 900, "lo": 300, "cost": 0, "hi_cost": None}})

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
        self.assertEqual(rows[0]["windows"],
                         {"core:9": {"token": "", "hi": 2000, "lo": 1500, "cost": 0, "hi_cost": None}})
        text = "\n".join(github_usage.render(rows))
        self.assertIn("619 attribués", text)
        self.assertIn("consommé ≥ 3500", text)


class WindowTest(unittest.TestCase):
    """#10778 : le core observé se groupe par fenêtre (jeton, reset), jamais
    par heure civile ni entre jetons."""

    R47, R15 = HOUR * 3600 + 47 * 60, HOUR * 3600 + 15 * 60 + 3600

    def _record(self, token, reset, hi, lo, cost):
        return {"agent": "a", "caller": "c-" + token, "role": "", "resource": "core",
                "requests": cost, "not_modified": 0, "remaining": lo, "reset": reset,
                "token": token, "windows": {str(reset): {"hi": hi, "lo": lo, "cost": cost}}}

    def test_two_tokens_same_hour_give_two_windows_without_cross_gap(self):
        consumers = {str(HOUR): {"x": self._record("aaaa", self.R47, 4900, 1900, 150),
                                 "y": self._record("bbbb", self.R15, 4990, 4800, 191)}}
        _, observed = github_usage.shared_usage(consumers, HOUR)
        usage = {"schema": github_usage.SCHEMA, "host": "ag2", "hour": HOUR,
                 "shared": {"cost": 341, "not_modified": 0, "top": []},
                 "direct": {"invocations": 0, "by_resource": {}, "top": []},
                 "observed": observed}
        rows = github_usage.aggregate([usage])
        self.assertEqual(sorted(rows[0]["windows"]),
                         sorted(["core:%d" % self.R15, "core:%d" % self.R47]))
        text = "\n".join(github_usage.render(rows))
        # jeton :47 : 3000 perdus, 149 attribués après la 1re réponse
        self.assertIn("jeton aaaa, remise 06:47:00Z : restant 4900 → 1900, consommé ≥ 3100 "
                      "depuis la remise ; attribué 150, non attribué 2850–2851", text)
        # jeton :15 : 190 perdus, tous attribués — aucun écart croisé
        self.assertIn("jeton bbbb, remise 07:15:00Z : restant 4990 → 4800, consommé ≥ 200 "
                      "depuis la remise ; attribué 191, non attribué 0", text)
        self.assertNotIn("≥ 3200", text)

    def test_window_spanning_two_hours_is_merged(self):
        def usage(hour, hi, lo, cost):
            return {"schema": github_usage.SCHEMA, "host": "ag2", "hour": hour,
                    "shared": {"cost": cost, "not_modified": 0, "top": []},
                    "direct": {"invocations": 0, "by_resource": {}, "top": []},
                    "observed": {"core:%d" % self.R15: {"token": "bbbb", "hi": hi,
                                                         "lo": lo, "cost": cost}}}
        rows = github_usage.aggregate([usage(HOUR, 4000, 3000, 10),
                                       usage(HOUR + 1, 2900, 2000, 20)])
        for row in rows:
            self.assertEqual(row["windows"]["core:%d" % self.R15],
                             {"token": "bbbb", "hi": 4000, "lo": 2000, "cost": 30, "hi_cost": None})

    def test_high_water_status_survives_merge_and_unknown_ties(self):
        windows = {}
        github_usage._merge_window(windows, "core:7", {"hi": 90, "lo": 80, "cost": 2, "hi_cost": 1})
        github_usage._merge_window(windows, "core:7", {"hi": 100, "lo": 95, "cost": 1, "hi_cost": 0})
        self.assertIn("non attribué 17", github_usage._window_line("core:7", windows["core:7"], 5000))
        github_usage._merge_window(windows, "core:7", {"hi": 100, "lo": 99, "cost": 1, "hi_cost": 1})
        self.assertIn("non attribué 16–17", github_usage._window_line("core:7", windows["core:7"], 5000))

    def test_v1_events_still_read(self):
        old = {"schema": "ameesh-github-usage/1", "host": "a1", "hour": HOUR,
               "shared": {"cost": 1}, "direct": {}, "observed": {"core:9": 1200}}
        rows = github_usage.aggregate([old])
        self.assertEqual(rows[0]["windows"]["core:9"]["lo"], 1200)


class SharedClientWindowTest(unittest.TestCase):
    """#10778 : le client partagé note par fenêtre hi/lo/coût et l'empreinte
    du jeton (jamais le jeton)."""

    def test_two_tokens_on_one_host_feed_two_windows(self):
        from ameesh import plan_github
        now = HOUR * 3600 + 600
        with tempfile.TemporaryDirectory() as d:
            for token, remaining, reset in (("secret-a", 4000, 47), ("secret-a", 3000, 47),
                                            ("secret-b", 4900, 15)):
                reads = plan_github.SharedReads(
                    d, caller="ci", scope=plan_github.reads_scope(None, token), env={})
                reads.note({"X-RateLimit-Remaining": str(remaining),
                            "X-RateLimit-Reset": str(reset),
                            "X-RateLimit-Resource": "core"}, status=200, now=now)
            consumers = plan_github.SharedReads(d)._load()["consumers"]
            self.assertNotIn("secret", json.dumps(consumers))
        _, observed = github_usage.shared_usage(consumers, HOUR)
        a = plan_github.reads_scope(None, "secret-a").rpartition("|")[2]
        b = plan_github.reads_scope(None, "secret-b").rpartition("|")[2]
        self.assertEqual(observed, {"core:47": {"token": a, "hi": 4000, "lo": 3000, "cost": 2, "hi_cost": 1},
                                    "core:15": {"token": b, "hi": 4900, "lo": 4900, "cost": 1, "hi_cost": 1}})

    def test_304_at_high_water_mark_is_not_counted_as_paid(self):
        from ameesh import plan_github
        record = {}
        plan_github._note_window(record, 100, 7, 304)
        plan_github._note_window(record, 90, 7, 200)
        seen = record["windows"]["7"]
        self.assertIn("attribué 1, non attribué 9", github_usage._window_line("core:7", seen, 5000))

    def test_note_window(self):
        from ameesh import plan_github
        record = {}
        plan_github._note_window(record, 900, 7, 200)
        plan_github._note_window(record, 950, 7, 304)
        plan_github._note_window(record, 800, 7, 200)
        plan_github._note_window(record, 4999, 8, 200)
        plan_github._note_window(record, None, 8, 200)
        self.assertEqual(record["windows"], {"7": {"hi": 950, "lo": 800, "cost": 2, "hi_cost": 0},
                                             "8": {"hi": 4999, "lo": 4999, "cost": 1, "hi_cost": 1}})


if __name__ == "__main__":
    unittest.main()

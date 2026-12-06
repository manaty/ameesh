# SPDX-License-Identifier: AGPL-3.0-only
"""#9914 : `host_disk_soon_full` ne clignote plus et la projection disque tient
compte du GC d'images du nœud.

Constat TPK (06/12 07:40-07:50Z) : l'alerte était levée, résolue 42 s plus
tard par le GC kubelet, puis relancée ~2 min après par un tirage d'image —
deux messages Slack par cycle, et un « floor in 22.9 h » que le GC empêche.
Les témoins ci-dessous couvrent : l'hystérésis d'épisode (échantillons
alternés, résolution après N échantillons clairs), l'escalade critique une
seule fois, la paire `image_gc_*`, `warn_disk_trend: false`, les seuils
`used`/`free` inchangés et le conseil de l'hôte conteneur.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import canon, exploitation, notify, resources, storage

from .test_l43_perimetre_hote import HOST, _Canons, codes, host

GIB = 1024 ** 3
HOUR = 3600.0
MIN = 60.0
TOTAL = 500 * GIB
FLOOR = 2 * GIB

LIMITS = resources.thresholds(None)
GC_LIMITS = resources.thresholds({"resources": {
    "image_gc_high": "85%", "image_gc_target": "80%"}})


def reading(ts, free, total=TOTAL, path="/", cgroup=None, rid=99, paths=None):
    out = {"id": rid, "host": "pc", "sampled_ts": ts,
           "volumes": [{"path": path, "paths": list(paths or [path]),
                        "disk_free_bytes": free, "disk_total_bytes": total}]}
    if cgroup is not None:
        out["cgroup"] = {"container": cgroup, "bounded": cgroup}
    return out


def stored(one: dict) -> dict:
    return {"id": one["id"], "sampled_ts": one["sampled_ts"],
            "volumes": one["volumes"]}


def declining_history(end_ts: float, *, hours: float = 6.0, start=200 * GIB,
                      per_hour=10 * GIB, total=TOTAL, path="/") -> list[dict]:
    """One sample per 5-minute bucket, ending at `end_ts`, free space falling
    by `per_hour`."""
    step = resources.DISK_TREND_STEP_S
    count = int(hours * HOUR // step) + 1
    out = []
    for index in range(count):
        when = end_ts - hours * HOUR + index * step
        free = start - per_hour * (index * step / HOUR)
        out.append(stored(reading(when, int(free), total, path, rid=index + 1)))
    return out


def episode_history(ts: float) -> list[dict]:
    """The history of the oscillation: three flat hours, then a 15 GiB/h
    decline over the last three hours (155 GiB free at `ts - 5 min`)."""
    out = []
    count = 73
    for index in range(count):
        when = ts - 6 * HOUR + index * resources.DISK_TREND_STEP_S
        age_h = (count - 1 - index) * resources.DISK_TREND_STEP_S / HOUR
        drop = max(0.0, 3.0 - age_h) * 15.0
        out.append(stored(reading(when, int(200 * GIB - drop * GIB),
                                  rid=index + 1)))
    return out


def alert_at(history, when, free, limits=LIMITS, cgroup=None, rid=99,
             path="/", paths=None):
    """`_disk_soon_full_alert` over a mocked `disk_history`."""
    store = mock.MagicMock()
    store.hosts.disk_history.return_value = list(history)
    store.housekeeping.last_measure.return_value = []
    store.housekeeping.latest_by_path.return_value = []
    with mock.patch.object(storage, "of", return_value=store):
        return exploitation._disk_soon_full_alert(
            None, reading(when, free, cgroup=cgroup, rid=rid, path=path,
                          paths=paths), limits)


class ThresholdsTest(unittest.TestCase):
    def test_defaults_and_declared(self):
        limits = resources.thresholds(None)
        self.assertEqual(limits["warn_disk_used"], 0.85)
        self.assertEqual(limits["warn_disk_free"], 15 * GIB)
        self.assertIs(limits["warn_disk_trend"], True)
        self.assertIsNone(limits["image_gc_high"])
        self.assertIsNone(limits["image_gc_target"])
        limits = resources.thresholds({"resources": {
            "warn_disk_trend": False,
            "image_gc_high": "85%", "image_gc_target": "80%"}})
        self.assertIs(limits["warn_disk_trend"], False)
        self.assertEqual(limits["image_gc_high"], 0.85)
        self.assertEqual(limits["image_gc_target"], 0.8)

    def test_an_incomplete_or_inverted_gc_pair_is_ignored(self):
        for raw in ({"image_gc_high": "85%"},
                    {"image_gc_target": "80%"},
                    {"image_gc_high": "80%", "image_gc_target": "85%"}):
            with self.subTest(raw=raw):
                limits = resources.thresholds({"resources": raw})
                self.assertIsNone(limits["image_gc_high"])
                self.assertIsNone(limits["image_gc_target"])


class LevelHysteresisTest(unittest.TestCase):
    """`used`/`free` gardent leurs seuils de DÉCLENCHEMENT ; seule la
    résolution passe par un seuil bas."""

    def test_used_fires_at_85_and_releases_under_80(self):
        history = [stored(reading(98 * HOUR, 70 * GIB, rid=1)),
                   stored(reading(98 * HOUR + 300, 70 * GIB, rid=2))]
        # 88 % used: the trigger is unchanged
        found = resources.disk_warnings(reading(99 * HOUR, 60 * GIB),
                                        LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["used"])
        # 82 % used: between the high and the low-water marks, the reason is
        # held (70 GiB, 86 %, held on the previous sample)
        found = resources.disk_warnings(reading(99 * HOUR, 90 * GIB),
                                        LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["used"])
        # 78 % used: under the low-water mark, it releases
        found = resources.disk_warnings(reading(99 * HOUR, 110 * GIB),
                                        LIMITS, history)
        self.assertEqual(found, [])

    def test_a_band_held_past_the_hold_stays_one_episode(self):
        # raised at 86 %, then steady at 82 % (band 80-85 %) for five samples:
        # still one episode, never a release after DISK_HOLD_SAMPLES samples.
        history = [stored(reading(99 * HOUR, 70 * GIB, rid=1))]
        for index in range(5):
            history.append(stored(reading(99 * HOUR + 300 * (index + 1),
                                          90 * GIB, rid=index + 2)))
        found = resources.disk_warnings(
            reading(99 * HOUR + 1800, 90 * GIB), LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["used"])
        # 78 % is under the 80 % low-water mark: the episode releases
        released = resources.disk_warnings(
            reading(99 * HOUR + 2100, 110 * GIB), LIMITS, history)
        self.assertEqual(released, [])

    def test_a_free_band_held_past_the_hold_stays_one_episode(self):
        total = 40 * GIB
        history = [stored(reading(99 * HOUR, 14 * GIB, total, rid=1))]
        for index in range(5):
            history.append(stored(reading(99 * HOUR + 300 * (index + 1),
                                          int(15.5 * GIB), total,
                                          rid=index + 2)))
        found = resources.disk_warnings(
            reading(99 * HOUR + 1800, int(15.5 * GIB), total), LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["free"])
        released = resources.disk_warnings(
            reading(99 * HOUR + 2100, 17 * GIB, total), LIMITS, history)
        self.assertEqual(released, [])

    def test_free_fires_under_15_and_releases_above_the_margin(self):
        total = 40 * GIB        # 14 GiB free is 65 % used: no `used` reason
        history = [stored(reading(98 * HOUR, int(14.5 * GIB), total, rid=1)),
                   stored(reading(98 * HOUR + 300, int(14.5 * GIB), total, rid=2))]
        found = resources.disk_warnings(reading(99 * HOUR, 14 * GIB, total),
                                        LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["free"])
        # 15.5 GiB: above the trigger, under the 16.5 GiB low-water mark
        found = resources.disk_warnings(reading(99 * HOUR, int(15.5 * GIB), total),
                                        LIMITS, history)
        self.assertEqual(found[0]["reasons"], ["free"])
        found = resources.disk_warnings(reading(99 * HOUR, 17 * GIB, total),
                                        LIMITS, history)
        self.assertEqual(found, [])


class EpisodeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ts = 100 * HOUR
        self.history = episode_history(self.ts)
        self.alerts = []

    def pass_at(self, offset: float, free: float) -> dict | None:
        when = self.ts + offset
        rid = 100 + len(self.alerts)
        alert = alert_at(self.history, when, int(free * GIB), rid=rid)
        self.alerts.append(alert)
        self.history.append(stored(reading(when, int(free * GIB), rid=rid)))
        return alert

    def test_alternating_samples_are_one_episode(self):
        # raise (21.9 h), GC at +5 min (clear, held), image pull at +10 min
        # (trend again), GC at +15 and +20 min (clear, held), +25 min clear
        expected = [True, True, True, True, True, False]
        etas = [21.9, None, 23.5, None, None, None]
        for index, (offset, free) in enumerate(
                ((0, 155), (300, 230), (600, 160), (900, 230),
                 (1200, 230), (1500, 230))):
            alert = self.pass_at(offset, free)
            with self.subTest(offset=offset, free=free):
                self.assertEqual(alert is not None, expected[index])
                if alert is not None:
                    self.assertEqual(alert["type"], "host_disk_soon_full")
                    if etas[index] is None:
                        self.assertIsNone(alert["floor_eta_s"])
                        self.assertNotIn("floor in", alert["detail"])
                    else:
                        self.assertAlmostEqual(alert["floor_eta_s"] / HOUR,
                                               etas[index], delta=0.3)
        keys = [exploitation.alert_key(a) for a in self.alerts if a is not None]
        self.assertEqual(len(keys), 5)
        self.assertEqual(len(set(keys)), 1, "one episode, one alert identity")

    def test_gc_does_not_flicker_the_notification(self):
        """The producer keeps the alert through the GC; `notify` then sends
        one raised and one resolved, whatever the alternating samples."""
        sent = []
        notifier = notify.Notifier(
            None, notify.parse_config({"default": ["desktop"]}),
            sender=mock.Mock(send=lambda channel, message: sent.append(message)),
            log=lambda text: None, clock=lambda: 1000.0)
        events = []
        with mock.patch.multiple(notify.Notifier,
                                 _brief_agents=mock.DEFAULT,
                                 _github_issues=mock.DEFAULT,
                                 _ci_failures=mock.DEFAULT):
            for offset, free in ((0, 155), (300, 230), (600, 160),
                                 (900, 230), (1200, 230), (1500, 230)):
                alert = self.pass_at(offset, free)
                if alert is not None:
                    alert = dict(alert, responsible="human:proprio")
                events.append([r["event"] for r in notifier.run_pass(
                    None, current=[alert] if alert is not None else [])])
        self.assertEqual(events, [["raised"], [], [], [], [], ["resolved"]])
        self.assertEqual([(m.urgent, "resolved" in m.title) for m in sent],
                         [(False, False), (False, True)])

    def test_critical_is_escalated_once_per_episode(self):
        sent = []
        notifier = notify.Notifier(
            None, notify.parse_config({"default": ["desktop"]}),
            sender=mock.Mock(send=lambda channel, message: sent.append(message)),
            log=lambda text: None, clock=lambda: 1000.0)

        def alert(critical: bool) -> dict:
            return {"type": "host_disk_soon_full", "agent": None, "since": None,
                    "value": 1, "threshold": 1, "host": "pc",
                    "critical": critical, "urgent": critical,
                    "responsible": "human:proprio", "detail": "disk"}

        events = []
        with mock.patch.multiple(notify.Notifier,
                                 _brief_agents=mock.DEFAULT,
                                 _github_issues=mock.DEFAULT,
                                 _ci_failures=mock.DEFAULT):
            for current in ([alert(False)], [alert(True)], [alert(False)], []):
                events.append([r["event"] for r in notifier.run_pass(
                    None, current=current)])
            events.append([r["event"] for r in notifier.run_pass(
                None, current=[alert(True)])])
        self.assertEqual(events, [["raised"], ["raised"], [], ["resolved"],
                                  ["raised"]])
        self.assertEqual([m.urgent for m in sent],
                         [False, True, False, True])


class ImageGCTest(unittest.TestCase):
    def test_the_projection_steps_over_the_image_gc(self):
        history = declining_history(99 * HOUR, hours=6)
        current = reading(100 * HOUR, 200 * GIB)
        without = resources.disk_warnings(current, LIMITS, history)
        self.assertEqual(without[0]["reasons"], ["trend"])
        with_gc = resources.disk_warnings(current, GC_LIMITS, history)
        self.assertEqual(with_gc, [])

    def test_the_gc_cannot_hide_a_floor_its_target_does_not_clear(self):
        limits = resources.thresholds({"resources": {
            "min_disk_free": "20GiB", "warn_disk_free": "15GiB",
            "image_gc_high": "85%", "image_gc_target": "80%"}})
        history = [{"sampled_ts": 94 * HOUR + i * HOUR,
                    "volumes": [{"path": "/", "paths": ["/"],
                                 "disk_free_bytes": (30 - i) * GIB,
                                 "disk_total_bytes": 100 * GIB}]}
                   for i in range(6)]
        found = resources.disk_warnings(
            reading(100 * HOUR, 24 * GIB, total=100 * GIB), limits, history)
        self.assertEqual(found[0]["reasons"], ["trend"])
        self.assertAlmostEqual(found[0]["floor_eta_s"] / HOUR, 4.0, delta=0.2)

    def test_warn_disk_trend_false_keeps_the_levels_and_a_breach(self):
        limits = resources.thresholds({"resources": {"warn_disk_trend": False}})
        history = declining_history(99 * HOUR, hours=6)
        self.assertEqual(resources.disk_warnings(
            reading(100 * HOUR, 200 * GIB), limits, history), [])
        used = resources.disk_warnings(reading(100 * HOUR, 60 * GIB), limits)
        self.assertEqual(used[0]["reasons"], ["used"])
        free = resources.disk_warnings(
            reading(100 * HOUR, 14 * GIB, total=50 * GIB), limits)
        self.assertEqual(free[0]["reasons"], ["free"])
        # a measured floor breach still warns, and is critical, even when the
        # projection is off (small `warn_disk_free`: only the trend is left)
        breach_limits = resources.thresholds({"resources": {
            "warn_disk_trend": False, "warn_disk_free": "0.5GiB"}})
        breach = resources.disk_warnings(
            reading(100 * HOUR, 1 * GIB, total=4 * GIB), breach_limits)
        self.assertEqual(breach[0]["reasons"], ["trend"])
        self.assertTrue(breach[0]["floor_crossed"])
        self.assertTrue(breach[0]["critical"])

    def test_a_separate_volume_keeps_its_trend(self):
        history = declining_history(99 * HOUR, hours=6, path="/data")
        current = reading(100 * HOUR, 200 * GIB, path="/data")
        self.assertEqual(resources.disk_warnings(current, GC_LIMITS, history)[0]
                         ["reasons"], ["trend"])


class ContainerAdviceTest(unittest.TestCase):
    def test_the_detail_names_the_runtime_gc_not_menage(self):
        alert = alert_at([], 100 * HOUR, 60 * GIB, GC_LIMITS, cgroup=True)
        self.assertEqual(alert["type"], "host_disk_soon_full")
        self.assertIn("node root", alert["detail"])
        self.assertIn("`ameesh menage` does not free them", alert["detail"])
        self.assertIn("the image GC reclaims at 85 % used and targets 80 %",
                      alert["detail"])
        self.assertIn("crictl rmi --prune", alert["detail"])
        self.assertNotIn("space on the listed volumes", alert["detail"])

    def test_a_container_without_a_declared_gc_still_does_not_advise_menage(self):
        alert = alert_at([], 100 * HOUR, 60 * GIB, LIMITS, cgroup=True)
        self.assertIn("crictl rmi --prune", alert["detail"])
        self.assertIn("does not free them", alert["detail"])
        self.assertNotIn("space on the listed volumes", alert["detail"])

    def test_a_plain_host_keeps_the_menage_advice(self):
        alert = alert_at([], 100 * HOUR, 60 * GIB, LIMITS)
        self.assertIn("space on the listed volumes (`ameesh menage`)",
                      alert["detail"])

    def test_a_node_root_mounted_elsewhere_gets_the_gc_advice(self):
        # N #9914: the advice follows `paths`, like `_volume_node_root`
        alert = alert_at([], 100 * HOUR, 60 * GIB, GC_LIMITS, cgroup=True,
                         path="/var/lib/containers",
                         paths=["/", "/var/lib/containers"])
        self.assertIn("node root", alert["detail"])
        self.assertIn("crictl rmi --prune", alert["detail"])
        self.assertNotIn("space on the listed volumes", alert["detail"])

    def test_the_gc_deadline_is_named_instead_of_the_floor(self):
        limits = resources.thresholds({"resources": {
            "warn_disk_free": "80GiB",
            "image_gc_high": "85%", "image_gc_target": "80%"}})
        history = []
        for index in range(6):
            history.append({"id": index + 1,
                            "sampled_ts": 94 * HOUR + index * HOUR,
                            "volumes": [{"path": "/", "paths": ["/"],
                                         "disk_free_bytes": (102 - 4 * index) * GIB,
                                         "disk_total_bytes": TOTAL}]})
        alert = alert_at(history, 100 * HOUR, 78 * GIB, limits, cgroup=True)
        self.assertEqual(alert["type"], "host_disk_soon_full")
        self.assertIsNone(alert["floor_eta_s"])
        self.assertIn("image GC expected in 45 min", alert["detail"])


class CanonHostResourcesTest(_Canons, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._canons = 0

    def load(self, resources_yaml: str):
        self._canons += 1
        text = host("bob", resources_yaml=resources_yaml)
        return canon.load(self.acme(name="t%d" % self._canons, host_text=text),
                          default=False)

    def test_the_new_keys_are_accepted(self):
        loaded = self.load("  resources:\n    warn_disk_trend: false\n"
                           "    image_gc_high: 85%\n    image_gc_target: 80%\n")
        found = canon.validate(loaded)
        self.assertNotIn("host-policy-invalid", codes(found, canon.ERROR))
        policy = loaded.host(HOST).policy.resources
        self.assertIs(policy["warn_disk_trend"], False)
        self.assertEqual(policy["image_gc_high"], 0.85)
        self.assertEqual(policy["image_gc_target"], 0.8)

    def test_a_lone_inverted_or_non_boolean_declaration_is_an_error(self):
        for resources_yaml in (
                "  resources:\n    image_gc_high: 85%\n",
                "  resources:\n    image_gc_high: 80%\n"
                "    image_gc_target: 85%\n",
                "  resources:\n    warn_disk_trend: yes-please\n"):
            with self.subTest(resources_yaml=resources_yaml):
                loaded = self.load(resources_yaml)
                found = canon.validate(loaded)
                self.assertIn("host-policy-invalid", codes(found, canon.ERROR))


if __name__ == "__main__":
    unittest.main()

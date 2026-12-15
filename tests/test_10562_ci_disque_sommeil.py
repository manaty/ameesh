# SPDX-License-Identifier: AGPL-3.0-only
"""#10562 : la sonde disque ne réveille plus seule les VM CI arrêtées.

Constat (run 49422524776, 15/12) : le cron de `ci-disque.yml` mettait en file
un job par VM ; ceux des VM arrêtées formaient des groupes `ci_queue_wait`
qui les rallumaient, et retenaient `before_drain` des autres. Correctif à la
source : plus de calendrier GitHub, le veilleur dispatche vers les seules VM
éveillées ; une sonde ne forme jamais de groupe de réveil ; celle qui attend
un hôte sans runner en ligne est annulée ; un hôte en sommeil confirmé garde
sa dernière mesure sans alerte, un hôte inconnu alerte comme avant.
"""
from __future__ import annotations

import json
import pathlib
import time
import unittest
from unittest import mock

from tests.support import PgTestCase
from tests.test_8031_ci_wake import (GuardApi, guard_job, guard_run, guard_runner,
                                     iso)
from ameesh import ci, ci_disk, config, host_release, storage
from ameesh.ci_transition_guard import before_drain

REPO = "manaty/ameesh"
NOW = 1_800_000_000.0
ROOT = pathlib.Path(__file__).resolve().parents[1]
LABELS = ["self-hosted", "linux"]


def runner(name, online, *, seen=NOW - 60):
    return {"repo": REPO, "name": name, "online": online, "seen_ts": seen, "state_seen_ts": seen}


def obs(host, state, *, on=None, off=None, seen=NOW - 30):
    return {"host": host, "provider_state": state, "on_ts": on, "off_ts": off, "seen_ts": seen}


def disk(host, sampled):
    return {"repo": REPO, "host": host, "volume": "/", "run_id": 1, "free_bytes": 40 * 1024**3,
            "total_bytes": 80 * 1024**3, "sampled_ts": sampled, "first_seen_ts": NOW - 86400}


def probe_run(run_id, *, status="in_progress", event="workflow_dispatch", branch="main"):
    return dict(guard_run(run_id, status=status), path=ci_disk.PATH, event=event,
                head_branch=branch)


class WorkflowTest(unittest.TestCase):
    def test_no_github_calendar_and_hosts_from_the_watcher(self):
        text = (ROOT / ".github/workflows/ci-disque.yml").read_text()
        self.assertNotIn("schedule:", text)
        self.assertNotIn("cron:", text)
        self.assertIn("fromJSON(inputs.hosts", text)
        # l'entrée n'est jamais interpolée dans la commande
        self.assertIn('--host "$HOST"', text)
        self.assertNotIn("--host '${{", text)


class PowerTest(unittest.TestCase):
    HOSTS = ["ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3"]

    def test_awake_asleep_offline_and_unknown(self):
        runners = [runner("ameesh-ci-1-1", True), runner("ameesh-ci-1-2", False),
                   runner("ameesh-ci-2-1", False), runner("ameesh-ci-3-1", False)]
        states = ci_disk.power(self.HOSTS, runners, [
            obs("ameesh-ci-1", "running", on=NOW - 600),
            obs("ameesh-ci-2", "stopped", off=NOW - 400),
            obs("ameesh-ci-3", "running", on=NOW - 9000)], NOW)
        self.assertEqual(states, {"ameesh-ci-1": ("awake", NOW - 600),
                                  "ameesh-ci-2": ("asleep", NOW - 400),
                                  "ameesh-ci-3": ("offline", None)})

    def test_doubt_is_never_sleep(self):
        stale = [runner("ameesh-ci-2-1", False, seen=NOW - 4000)]
        self.assertEqual(ci_disk.power(["ameesh-ci-2"], stale,
                                       [obs("ameesh-ci-2", "stopped", off=NOW - 400)], NOW), {})
        undated = [dict(runner("ameesh-ci-2-1", False), state_seen_ts=None)]
        self.assertEqual(ci_disk.power(["ameesh-ci-2"], undated, [], NOW), {})
        old_obs = [obs("ameesh-ci-2", "stopped", off=NOW - 9000, seen=NOW - 4000)]
        self.assertEqual(ci_disk.power(["ameesh-ci-2"], [runner("ameesh-ci-2-1", False)],
                                       old_obs, NOW), {"ameesh-ci-2": ("offline", None)})
        self.assertEqual(ci_disk.power(["ameesh-ci-2"], [], [], NOW), {})


class FindingsTest(unittest.TestCase):
    def unreadable(self, rows, states):
        return [f["host"] for f in ci_disk.findings(rows, [], NOW, states=states)
                if f["type"] == "ci_disk_unreadable"]

    def test_confirmed_sleep_freezes_a_measure_fresh_at_the_stop(self):
        rows = [disk("ameesh-ci-2", NOW - 10 * 3600)]
        asleep = {"ameesh-ci-2": ("asleep", NOW - 9.5 * 3600)}
        self.assertEqual(self.unreadable(rows, asleep), [])
        # mesure déjà vieille à l'arrêt : l'alerte reste
        late = {"ameesh-ci-2": ("asleep", NOW - 5 * 3600)}
        self.assertEqual(self.unreadable(rows, late), ["ameesh-ci-2"])

    def test_offline_or_unknown_still_alerts(self):
        rows = [disk("ameesh-ci-2", NOW - 3 * 3600)]
        self.assertEqual(self.unreadable(rows, {"ameesh-ci-2": ("offline", None)}), ["ameesh-ci-2"])
        self.assertEqual(self.unreadable(rows, {}), ["ameesh-ci-2"])
        self.assertEqual(self.unreadable(rows, None), ["ameesh-ci-2"])

    def test_a_woken_host_waits_for_its_probe_then_alerts(self):
        rows = [disk("ameesh-ci-1", NOW - 10 * 3600)]
        self.assertEqual(self.unreadable(rows, {"ameesh-ci-1": ("awake", NOW - 1800)}), [])
        self.assertEqual(self.unreadable(rows, {"ameesh-ci-1": ("awake", NOW - 2 * 3600)}),
                         ["ameesh-ci-1"])
        self.assertEqual(self.unreadable(rows, {"ameesh-ci-1": ("awake", None)}), ["ameesh-ci-1"])

    def test_a_low_measure_of_a_sleeping_host_stays_raised(self):
        low = dict(disk("ameesh-ci-2", NOW - 10 * 3600), free_bytes=1024**3)
        found = ci_disk.findings([low], [], NOW, states={"ameesh-ci-2": ("asleep", NOW - 9.5 * 3600)})
        self.assertEqual([f["type"] for f in found], ["ci_disk_low"])


class CollectTest(unittest.TestCase):
    def api(self, runs, jobs):
        def read(path):
            if "/workflows/" in path:
                return {"workflow_runs": runs}
            if "/jobs" in path:
                return {"jobs": jobs[int(path.split("/runs/")[1].split("/")[0])]}
            return []
        return read

    def store(self):
        return mock.Mock()

    def test_stuck_probe_on_a_sleeping_host_is_designated_and_inventory_kept(self):
        runs = [dict(id=7, head_branch="main", event="schedule", status="in_progress")]
        jobs = {7: [dict(name="disque ameesh-ci-3", status="completed", conclusion="success"),
                    dict(name="disque ameesh-ci-1", status="queued", created_at=iso(NOW - 700)),
                    dict(name="disque ameesh-ci-2", status="queued", created_at=iso(NOW - 700))]}
        store, stuck = self.store(), []
        states = {"ameesh-ci-1": ("asleep", NOW - 600), "ameesh-ci-2": ("offline", None),
                  "ameesh-ci-3": ("awake", None), "ameesh-ci-4": ("asleep", NOW - 3 * 86400)}
        self.assertTrue(ci_disk.collect(self.api(runs, jobs), REPO, "main", store,
                                        states=states, now=NOW, stuck=stuck))
        self.assertEqual(stuck, [7])
        kept = store.forget_disks.call_args.args[1]
        self.assertIn("ameesh-ci-4", kept)

    def test_young_or_unknown_or_served_probe_is_left(self):
        runs = [dict(id=7, head_branch="main", event="workflow_dispatch", status="queued")]
        for host, state, age in (("ameesh-ci-1", ("asleep", NOW), 60),
                                 ("ameesh-ci-1", None, 3600),
                                 ("ameesh-ci-1", ("awake", None), 3600)):
            jobs = {7: [dict(name="disque " + host, status="queued", created_at=iso(NOW - age))]}
            stuck = []
            ci_disk.collect(self.api(runs, jobs), REPO, "main", self.store(),
                            states={host: state} if state else {}, now=NOW, stuck=stuck)
            self.assertEqual(stuck, [], (state, age))


class GuardTest(PgTestCase):
    """R1 : la sonde ne forme aucun groupe de réveil ; un vrai job, si."""

    def setUp(self):
        super().setUp()
        for table in ("ci_runner_state", "ci_queue_state", "ci_queue_wait",
                      "ci_queue_wait_scan", "ci_guard_scan", "ci_guard_run"):
            self.db.execute("DELETE FROM %s" % table)
        self.horloge = time.time()
        self.api = GuardApi()
        self.api.runners = [guard_runner("ameesh-ci-1-1", LABELS + ["ameesh-ci-1"]),
                            dict(guard_runner("ameesh-ci-3-1", LABELS + ["ameesh-ci-3"],
                                              status="online"), id=3)]

    def scan(self):
        self.horloge += ci.GUARD_SCAN_S
        ci.Watcher(config.Config(), api=self.api, clock=lambda: self.horloge,
                   log=lambda _t: None)._guard(self.db, REPO)
        return host_release.ci_wake_evidence(self.db, "ameesh-ci-1", now=self.horloge)

    def test_a_probe_never_wakes_a_stopped_vm(self):
        self.api.runs = [probe_run(90, event="schedule")]
        self.api.jobs = {90: [dict(guard_job(901, LABELS + ["ameesh-ci-1"]), name="disque ameesh-ci-1")]}
        self.assertEqual(self.scan()["state"], "idle")
        self.assertEqual(storage.of(self.db).ci.queue_wait(), [])
        # la file de capacité la voit toujours
        (queue,) = storage.of(self.db).ci.queued_oldest()
        self.assertEqual(int(queue["queued"]), 1)

    def test_a_real_job_still_wakes_and_a_probe_off_base_counts(self):
        self.api.runs = [guard_run(91)]
        self.api.jobs = {91: [guard_job(911, LABELS + ["ameesh-ci-1"])]}
        self.assertEqual(self.scan()["state"], "waiting")
        self.api.runs = [probe_run(92, branch="lot/x")]
        self.api.jobs = {92: [guard_job(921, LABELS + ["ameesh-ci-1"])]}
        self.assertEqual(self.scan()["state"], "waiting")

    def test_before_drain_is_unchanged_by_a_probe(self):
        # R2 : la garde d'arrêt compte toujours la sonde ; c'est son
        # annulation, pas la garde, qui libère les autres VM.
        self.api.runners = [guard_runner("ameesh-ci-3-1", LABELS, status="online")]
        self.api.runs = [probe_run(90)]
        self.api.jobs = {90: [guard_job(901, LABELS + ["ameesh-ci-1"])]}

        def read(path):
            data = self.api(path)
            if "/actions/runs?" in path and "status=queued" not in path:
                return {"total_count": 0, "workflow_runs": []}
            return data
        self.assertFalse(before_drain(read, REPO, {"ameesh-ci-3-1"}))
        self.api.runs = []
        self.assertTrue(before_drain(read, REPO, {"ameesh-ci-3-1"}))


class DispatchTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE ci_disk_state, ci_disk_dispatch, ci_runner_state")
        self.st = storage.of(self.db).ci
        for host in ("ameesh-ci-1", "ameesh-ci-2"):
            self.st.observe_disk(REPO, host=host, volume="/", run_id=1, sampled_ts=NOW - 7200,
                                 free_bytes=1, total_bytes=2)

    def run_disks(self, states, *, pending=False, stuck=()):
        watcher = ci.Watcher(config.Config(), api=lambda _p: {}, clock=lambda: NOW,
                             log=lambda _t: None, cancel=mock.Mock())

        def collect(*_a, stuck=None, **_kw):
            stuck.extend(stuck_ids)
            return pending
        stuck_ids = list(stuck)
        with mock.patch.object(watcher, "discovered_workflows", return_value=(ci_disk.WORKFLOW,)), \
                mock.patch.object(ci_disk, "power", return_value=states), \
                mock.patch.object(ci_disk, "collect", side_effect=collect), \
                mock.patch.object(watcher, "_dispatch_disk") as dispatch, \
                mock.patch.object(watcher, "_cancel_disk_probe", return_value=True) as cancel:
            watcher._disks(self.db, REPO, ("main",))
        return dispatch, cancel

    def test_only_awake_hosts_are_probed(self):
        dispatch, _ = self.run_disks({"ameesh-ci-1": ("awake", None),
                                      "ameesh-ci-2": ("asleep", NOW - 3600)})
        dispatch.assert_called_once_with(REPO, "main", ["ameesh-ci-1"])

    def test_nothing_awake_dispatches_nothing(self):
        dispatch, _ = self.run_disks({"ameesh-ci-1": ("asleep", NOW - 3600),
                                      "ameesh-ci-2": ("offline", None)})
        dispatch.assert_not_called()
        dispatch, _ = self.run_disks({})
        dispatch.assert_not_called()

    def test_stuck_probe_is_cancelled(self):
        _, cancel = self.run_disks({}, pending=True, stuck=[77])
        cancel.assert_called_once_with(REPO, 77, "main")

    def test_dispatch_body_names_the_hosts(self):
        watcher = ci.Watcher(config.Config(), api=lambda _p: {}, log=lambda _t: None)
        with mock.patch("ameesh.plan_github.Gh") as gh:
            gh.return_value.run.return_value = (0, "", "")
            watcher._dispatch_disk(REPO, "main", ["ameesh-ci-3", "ameesh-ci-1"])
        body = json.loads(gh.return_value.run.call_args.args[1])
        self.assertEqual(body, {"ref": "main",
                                "inputs": {"hosts": '["ameesh-ci-1", "ameesh-ci-3"]'}})

    def test_cancel_rereads_the_run_and_spares_others(self):
        cancel = mock.Mock()
        runs = {5: probe_run(5), 6: dict(probe_run(6), path=".github/workflows/tests.yml"),
                8: probe_run(8, status="completed")}
        watcher = ci.Watcher(config.Config(), api=lambda p: runs[int(p.rsplit("/", 1)[1])],
                             log=lambda _t: None, cancel=cancel)
        self.assertTrue(watcher._cancel_disk_probe(REPO, 5, "main"))
        self.assertFalse(watcher._cancel_disk_probe(REPO, 6, "main"))
        self.assertFalse(watcher._cancel_disk_probe(REPO, 8, "main"))
        cancel.assert_called_once_with(REPO, 5)


if __name__ == "__main__":
    unittest.main()

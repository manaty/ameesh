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

    def test_an_awake_host_without_fresh_probe_alerts_when_the_watcher_stops(self):
        # condition 1 : le veilleur seul planifie ; un hôte éveillé dont la
        # mesure dépasse 2 × DISPATCH_AGE alerte, quel que soit son réveil
        # au-delà de la grâce.
        self.assertEqual(ci_disk.MAX_AGE, 2 * ci_disk.DISPATCH_AGE)
        rows = [disk("ameesh-ci-1", NOW - 2 * ci_disk.DISPATCH_AGE - 60)]
        for state in (("awake", None), ("awake", NOW - 86400),
                      ("awake", NOW - ci_disk.WAKE_GRACE - 1)):
            self.assertEqual(self.unreadable(rows, {"ameesh-ci-1": state}), ["ameesh-ci-1"], state)
        self.assertEqual(self.unreadable([disk("ameesh-ci-1", NOW - 3600)],
                                         {"ameesh-ci-1": ("awake", None)}), [])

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
                                        states=states, now=NOW, stuck=stuck,
                                        keep={"ameesh-ci-4"}))
        self.assertEqual(stuck, [7])
        kept = store.forget_disks.call_args.args[1]
        self.assertIn("ameesh-ci-4", kept)

    def test_only_runs_whose_every_pending_job_waits_a_dark_host(self):
        # condition 2 (mesh-design #256544) : un job démarré, un vrai job ou
        # un hôte éveillé dans la même exécution la garde.
        dark = {"ameesh-ci-1": ("asleep", NOW - 600), "ameesh-ci-2": ("offline", None),
                "ameesh-ci-3": ("awake", None)}
        old = iso(NOW - 700)
        cases = {
            "probe + real job": [dict(name="disque ameesh-ci-1", status="queued", created_at=old),
                                 dict(name="tests", status="queued", created_at=old)],
            "probe in_progress": [dict(name="disque ameesh-ci-1", status="queued", created_at=old),
                                  dict(name="disque ameesh-ci-2", status="in_progress",
                                       created_at=old)],
            "awake host waits": [dict(name="disque ameesh-ci-1", status="queued", created_at=old),
                                 dict(name="disque ameesh-ci-3", status="queued", created_at=old)],
            "waiting status": [dict(name="disque ameesh-ci-1", status="waiting", created_at=old)],
            "nothing pending": [dict(name="disque ameesh-ci-1", status="completed")],
        }
        runs = [dict(id=7, head_branch="main", event="workflow_dispatch", status="in_progress")]
        for label, listed in cases.items():
            stuck = []
            ci_disk.collect(self.api(runs, {7: listed}), REPO, "main", self.store(),
                            states=dark, now=NOW, stuck=stuck)
            self.assertEqual(stuck, [], label)
            self.assertFalse(ci_disk.stuck_run(listed, dark, NOW), label)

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
        self.assertEqual(cancel.call_args.args[:3], (REPO, 77, "main"))

    def test_dispatch_body_names_the_hosts(self):
        watcher = ci.Watcher(config.Config(), api=lambda _p: {}, log=lambda _t: None)
        with mock.patch("ameesh.plan_github.Gh") as gh:
            gh.return_value.run.return_value = (0, "", "")
            watcher._dispatch_disk(REPO, "main", ["ameesh-ci-3", "ameesh-ci-1"])
        body = json.loads(gh.return_value.run.call_args.args[1])
        self.assertEqual(body, {"ref": "main",
                                "inputs": {"hosts": '["ameesh-ci-1", "ameesh-ci-3"]'}})

    def test_inventory_beyond_forget_age_only_drops_hosts_without_runners(self):
        # B de ameesh-cx2 / ameesh-dev3 (#55005, #55006) : un hôte endormi,
        # hors ligne ou d'état inconnu, non sondé depuis plus de FORGET_AGE,
        # garde sa ligne et ses alertes ; seul un hôte sans aucun runner
        # inscrit (relevé frais) sort de l'inventaire.
        self.db.execute("TRUNCATE ci_disk_state")
        hosts = ("ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3", "ameesh-ci-4", "ameesh-ci-9")
        now = time.time()
        for host in hosts:
            self.st.observe_disk(REPO, host=host, volume="/", run_id=1, sampled_ts=now - 3 * 86400,
                                 free_bytes=40 * 1024**3, total_bytes=80 * 1024**3)
        self.db.execute("UPDATE ci_disk_state SET seen_at = now() - interval '3 days'")
        fresh = now - 60
        runners = [dict(runner("ameesh-ci-1-1", True), seen_ts=fresh, state_seen_ts=fresh),
                   dict(runner("ameesh-ci-2-1", False), seen_ts=fresh, state_seen_ts=fresh),
                   dict(runner("ameesh-ci-3-1", False), seen_ts=fresh, state_seen_ts=fresh),
                   dict(runner("ameesh-ci-4-1", False), seen_ts=fresh, state_seen_ts=fresh)]
        states = {"ameesh-ci-1": ("awake", None), "ameesh-ci-2": ("asleep", now - 3 * 86400 + 60),
                  "ameesh-ci-3": ("offline", None)}  # ameesh-ci-4 : inconnu
        run = dict(id=50, head_branch="main", event="workflow_dispatch", status="completed")
        api = CollectTest().api([run], {50: [dict(name="disque ameesh-ci-1", status="completed",
                                                  conclusion="failure")]})
        watcher = ci.Watcher(config.Config(), api=api, clock=lambda: now, log=lambda _t: None)
        store_type = type(self.st)
        with mock.patch.object(watcher, "discovered_workflows", return_value=(ci_disk.WORKFLOW,)), \
                mock.patch.object(store_type, "all_runners", return_value=runners), \
                mock.patch.object(ci_disk, "power", return_value=states), \
                mock.patch.object(watcher, "_dispatch_disk"):
            watcher._disks(self.db, REPO, ("main",))
        left = sorted(r["host"] for r in self.st.disks())
        self.assertEqual(left, ["ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3", "ameesh-ci-4"])
        unreadable = sorted(f["host"] for f in ci_disk.findings(self.st.disks(), [], now, states=states)
                            if f["type"] == "ci_disk_unreadable")
        # éveillé sans sonde fraîche, hors ligne et inconnu alertent ; le
        # sommeil confirmé garde sa mesure gelée sans alerte
        self.assertEqual(unreadable, ["ameesh-ci-1", "ameesh-ci-3", "ameesh-ci-4"])

    def test_doubt_on_the_runners_forgets_nothing(self):
        self.assertEqual(ci_disk.retired(["ameesh-ci-9"], [], REPO, NOW), set())
        stale = [runner("ameesh-ci-1-1", True, seen=NOW - 4000)]
        self.assertEqual(ci_disk.retired(["ameesh-ci-9"], stale, REPO, NOW), set())
        self.assertEqual(ci_disk.retired(["ameesh-ci-1", "ameesh-ci-9"], [runner("ameesh-ci-1-1", True)],
                                         REPO, NOW), {"ameesh-ci-9"})
        store = mock.Mock()
        run = dict(id=7, head_branch="main", event="schedule", status="completed")
        ci_disk.collect(CollectTest().api([run], {7: [dict(name="disque ameesh-ci-1",
                                                            status="completed")]}),
                        REPO, "main", store, keep=False)
        store.forget_disks.assert_not_called()

    def test_cancel_rereads_the_run_and_its_jobs_and_spares_others(self):
        cancel = mock.Mock()
        dark = {"ameesh-ci-1": ("asleep", NOW - 600)}
        queued = [dict(name="disque ameesh-ci-1", status="queued", created_at=iso(NOW - 700))]
        mixed = queued + [dict(name="tests", status="queued", created_at=iso(NOW - 700))]
        started = [dict(queued[0], status="in_progress")]
        runs = {5: probe_run(5), 6: dict(probe_run(6), path=".github/workflows/tests.yml"),
                8: probe_run(8, status="completed"), 9: probe_run(9), 10: probe_run(10),
                11: probe_run(11, branch="lot/x")}
        jobs = {5: queued, 6: queued, 8: queued, 9: mixed, 10: started, 11: queued}

        def api(path):
            run_id = int(path.split("/runs/")[1].split("/")[0])
            if path.endswith("/jobs?per_page=100"):
                return {"total_count": len(jobs[run_id]), "jobs": jobs[run_id]}
            return runs[run_id]
        watcher = ci.Watcher(config.Config(), api=api, log=lambda _t: None, cancel=cancel)
        self.assertTrue(watcher._cancel_disk_probe(REPO, 5, "main", dark, NOW))
        for run_id in (6, 8, 9, 10, 11):
            self.assertFalse(watcher._cancel_disk_probe(REPO, run_id, "main", dark, NOW), run_id)
        cancel.assert_called_once_with(REPO, 5)

    def test_a_host_woken_after_the_dispatch_waits_for_the_next_cycle(self):
        # condition 3 : aucune relance dans le même cycle ; mesuré au suivant.
        watcher = ci.Watcher(config.Config(), api=lambda _p: {}, log=lambda _t: None)
        clock = [NOW]
        watcher.clock = lambda: clock[0]
        states = [{"ameesh-ci-1": ("awake", None), "ameesh-ci-2": ("asleep", NOW - 3600)}]
        with mock.patch.object(watcher, "discovered_workflows", return_value=(ci_disk.WORKFLOW,)), \
                mock.patch.object(ci_disk, "power", side_effect=lambda *a, **k: states[0]), \
                mock.patch.object(ci_disk, "collect", return_value=False), \
                mock.patch.object(watcher, "_dispatch_disk") as dispatch:
            watcher._disks(self.db, REPO, ("main",))
            dispatch.assert_called_once_with(REPO, "main", ["ameesh-ci-1"])
            states[0] = {"ameesh-ci-1": ("awake", None), "ameesh-ci-2": ("awake", NOW + 600)}
            # #11312 : le relevé est borné en base à un par READ_INTERVAL
            for at in (ci_disk.READ_INTERVAL, ci_disk.DISPATCH_AGE - ci_disk.READ_INTERVAL):
                clock[0] = NOW + at
                watcher._disk_reads.clear()
                watcher._disks(self.db, REPO, ("main",))
            self.assertEqual(dispatch.call_count, 1)
            clock[0] = NOW + ci_disk.DISPATCH_AGE
            watcher._disk_reads.clear()
            watcher._disks(self.db, REPO, ("main",))
            self.assertEqual(dispatch.call_count, 2)
            self.assertEqual(dispatch.call_args.args, (REPO, "main", ["ameesh-ci-1", "ameesh-ci-2"]))

if __name__ == "__main__":
    unittest.main()

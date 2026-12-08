# SPDX-License-Identifier: AGPL-3.0-only
"""#10053: un paquet ne réveille pas un hôte en vidange manuelle datée.

RCA du 08/12 15:45:57Z (note du lot, lecture seule) : le `busy` d'AG1 ne vient
pas de `need_return` mais de la branche `released` de `_advance` : l'arrêt
venait d'être acquitté (`idle-drained`), la dernière lecture A avait 7 minutes
(> 180 s), `runs_interface: guest` laissait le compte de runs inconnu, et
`not runs_known` demandait `busy` : l'adaptateur a rallumé la VM.

Deux gardes sont posées :
* la fenêtre manuelle datée (#8129) couvre aussi les deux causes de capacité
  qu'un paquet peut créer (job CI en attente, demande de prévalidation) ;
  la vidange automatique et les autres causes (travail dû, courrier urgent,
  prompt, redémarrage, retour daté) sont inchangées ;
* sur un hôte acquitté `idle-drained`, une lecture absente ou périmée n'est
  plus une cause de réveil : seul un compte de runs *mesuré* positif, ou une
  lecture fraîche dont les runs restent illisibles (doute : l'hôte est
  debout), demande `busy`.

#9696 est conservé : un lot `validated` qui attend son paquet n'est pas du
travail dû et ne réveille pas l'hôte.
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from unittest import mock

from tests.support import PgTestCase
from ameesh import host_release, registry, storage, vm_adapter as vm, work


HOST = "ag1"
OTHER = "ag2"
NOW = 10_000_000.0
RETURN = NOW + 4200.0
# no release window within the horizon: only the evidence under test wakes
TARGET = dict(timezone="Europe/Paris", release_windows=["11:00", "23:00"])


def manual(**over):
    control = dict(host=HOST, mode="draining", automatic=False,
                   actor="human:smichea", return_ts=RETURN)
    control.update(over)
    return control


def automatic(**over):
    return manual(automatic=True, actor="vm-adapter", return_ts=None, **over)


def agent(**over):
    row = dict(name="mty-amh-impl-04", host=HOST, admitted_hosts=[HOST],
               releve="hote", mode="execute", status="idle",
               actionable_lots=0, unread=0, urgent_unread=0,
               has_pending_prompt=False, restart_requested_ts=None)
    row.update(over)
    return row


def wake(control, *, listing=(), due=None, **evidence):
    controls = {HOST: control, OTHER: {"host": OTHER, "mode": "available"}}
    return vm.wake_due(HOST, control, list(listing), [], controls, {}, now=NOW,
                       horizon=900, target=TARGET, due=due, **evidence)


class WakeDueTest(unittest.TestCase):
    """Le réveil de l'adaptateur : la fenêtre manuelle datée tient le paquet."""

    def test_dated_manual_drain_defers_a_packet_created_demand(self):
        for evidence in (dict(ci={"state": "waiting"}),
                         dict(prevalidation={"state": "waiting"})):
            with self.subTest(**evidence):
                self.assertFalse(wake(manual(), **evidence))
                # témoins : la vidange automatique réveille toujours, et une
                # vidange manuelle sans retour annoncé n'est pas une fenêtre
                self.assertTrue(wake(automatic(), **evidence))
                self.assertTrue(wake(manual(return_ts=None), **evidence))

    def test_dated_manual_drain_still_wakes_on_its_return_and_due_work(self):
        self.assertTrue(wake(manual(return_ts=NOW + 300), listing=[agent()]))
        row = agent(actionable_lots=1)
        self.assertTrue(wake(manual(), listing=[row], due={row["name"]: {10053}}))

    def test_a_validated_lot_waiting_for_its_packet_is_not_due_work(self):
        # #9696 : la vidange a été acceptée parce que le lot ne doit rien ;
        # son entrée dans le paquet ne doit pas annuler la fenêtre.
        row = agent(actionable_lots=1)
        self.assertFalse(wake(manual(), listing=[row], due={row["name"]: set()}))


class AdvanceReleasedTest(PgTestCase):
    """La cause exacte du 15:45:57Z : un hôte acquitté, sans lecture fraîche."""

    def setUp(self):
        super().setUp()
        self.api = storage.of(self.db)
        self.cfg = dataclasses.replace(
            self.cfg, lifecycle_hooks={HOST: "true"},
            host_release_interval=0, resource_interval=60,
            host_release_settle=0, host_release_drain_bound=3600,
            host_release_retry=1)
        patcher = mock.patch.object(host_release, "_run_transition")
        self.transition = patcher.start()
        self.addCleanup(patcher.stop)
        self.advances = []
        self._reset()

    def _reset(self):
        self.db.execute("TRUNCATE host_lifecycle, host_resources, "
                        "host_release_locks CASCADE")
        self.transition.reset_mock()
        self.advances = []

    def release(self, *, automatic=False):
        self.api.host_lifecycle.drain(HOST, actor="human:test", duration=3600,
                                      automatic=automatic, close_claims=True)
        self.db.execute(
            "UPDATE host_lifecycle SET release_state='idle-drained', "
            "hook_state='idle-drained', released_at=clock_timestamp() "
            "WHERE host=%s", (HOST,))
        control = self.api.host_lifecycle.get(HOST)
        self.assertEqual(control["mode"], "draining")
        self.assertEqual(control["release_state"], "idle-drained")
        self.assertFalse(control["claims_open"])
        return control

    def reading(self, ts):
        row = self.api.hosts.record(dict(
            host=HOST, turns_in_progress=0, cpu_count=8,
            mem_total_bytes=16 * 1024 ** 3, mem_available_bytes=12 * 1024 ** 3,
            app_cpu=0.1, load1=0.1,
            cgroup={"container": False, "limits_readable": True}))
        self.db.execute("UPDATE host_resources SET sampled_at=to_timestamp(%s) "
                        "WHERE id=%s", (float(ts), row["id"]))
        return row

    def add_agent(self):
        name = "mty-amh-impl-04"
        registry.upsert(self.db, name, harness="deepseek", host=HOST,
                        cwd="/work/" + name, mode="execute")
        self.db.execute(
            "UPDATE agent_registry SET status='idle', "
            "admitted_hosts=string_to_array(%s, ',') WHERE name=%s",
            (HOST, name))
        return name

    def once(self, *, footprint=None, ci=None, prevalidation=None, due=None,
             now=None):
        """One scanner pass; `self.advances` keeps every `_advance` outcome."""
        outcomes = []
        original = host_release._advance

        def advance(*args, **kwargs):
            result = original(*args, **kwargs)
            outcomes.append(result)
            return result

        with mock.patch.object(host_release, "ci_wake_evidence",
                               return_value=ci or {"state": "idle"}), \
                mock.patch.object(host_release, "prevalidation_wake_evidence",
                                  return_value=prevalidation
                                  or {"state": "idle"}), \
                mock.patch.object(host_release, "_host_footprint",
                                  return_value=footprint), \
                mock.patch.object(host_release, "due_map",
                                  return_value=due or {}), \
                mock.patch.object(host_release, "_advance",
                                  side_effect=advance):
            out = host_release.once(self.cfg, self.db, hosts=[HOST],
                                    actor="test",
                                    now=time.time() if now is None else now)
        self.advances = outcomes
        return out

    def test_released_host_without_a_reading_does_not_wake(self):
        self.release()
        self.once(footprint=None)
        self.assertEqual(self.advances, ["idle-drained"])
        self.transition.assert_not_called()
        control = self.api.host_lifecycle.get(HOST)
        self.assertEqual(control["release_state"], "idle-drained")
        self.assertIsNone(control["return_requested_ts"])

    def test_released_host_with_a_stale_reading_does_not_wake(self):
        # AG1 à 15:45:57Z : dernière lecture à 15:38:59Z, arrêt acquitté à
        # 15:45:54Z, runs illisibles (interface guest).
        self.release()
        self.reading(time.time() - 3600)
        self.once(footprint=None)
        self.assertEqual(self.advances, ["idle-drained"])
        self.transition.assert_not_called()

    def test_a_fresh_reading_with_unreadable_runs_is_doubt_and_wakes(self):
        # L'hôte publie encore : les runs restent illisibles, on ne parie pas.
        self.release()
        now = time.time() + 60
        self.reading(now - 10)
        self.once(footprint=None, now=now)
        self.assertEqual(self.advances, ["busy"])
        self.assertEqual(self.transition.call_args.args[4], "busy")

    def test_a_measured_positive_run_count_still_wakes(self):
        self.release()
        self.once(footprint={"runs": 2, "runs_source": "host measure"})
        self.assertEqual(self.advances, ["busy"])
        self.assertEqual(self.transition.call_args.args[4], "busy")

    def test_a_packetized_validated_lot_stays_stopped(self):
        # Le scénario du lot : AG1 vidé à la main, un lot `validated` de son
        # agent entre dans un paquet. Le lot n'est pas dû (#9696) et l'hôte
        # acquitté ne se réveille pas.
        self.release()
        worker = self.add_agent()
        lot = work.add(self.db, title="paquet #10052", assignee=worker,
                       app="ameesh")
        self.db.execute("UPDATE work_items SET state='validated' WHERE id=%s",
                        (lot["id"],))
        self.once(footprint=None, due={worker: set()})
        self.assertEqual(self.advances, ["idle-drained"])
        self.transition.assert_not_called()
        self.assertIsNone(self.api.host_lifecycle.get(HOST)["return_requested_ts"])

    def _waiting(self, field, *, automatic):
        self._reset()
        self.release(automatic=automatic)
        evidence = ({"state": "waiting", "lot": 10053} if field == "prevalidation"
                    else {"state": "waiting"})
        self.once(footprint=None,
                  ci=evidence if field == "ci" else None,
                  prevalidation=evidence if field == "prevalidation" else None)
        return self.transition, self.api.host_lifecycle.get(HOST)

    def test_a_dated_manual_drain_defers_a_packet_created_demand(self):
        for field in ("ci", "prevalidation"):
            with self.subTest(field=field):
                transition, control = self._waiting(field, automatic=False)
                self.assertEqual(self.advances, ["idle-drained"])
                transition.assert_not_called()
                self.assertIsNone(control["return_requested_ts"])

    def test_an_automatic_drain_still_wakes_on_a_packet_created_demand(self):
        for field in ("ci", "prevalidation"):
            with self.subTest(field=field):
                transition, control = self._waiting(field, automatic=True)
                self.assertEqual(self.advances, ["busy"])
                self.assertEqual(transition.call_args.args[4], "busy")
                self.assertIsNotNone(control["return_requested_ts"])


if __name__ == "__main__":
    unittest.main()

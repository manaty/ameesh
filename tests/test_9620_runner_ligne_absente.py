# SPDX-License-Identifier: AGPL-3.0-only
"""#9620 : une ligne de registre disparue ne tue plus le worker en silence.

Témoin du lot : supprimer la ligne d'un agent servi → le worker se gare, le
processus reste vivant et le journal dit la cause ; la ligne revient → le bail
est repris et le service reprend. La readiness/alerte voit « runner vivant,
0 worker servi » quand un tour attend sans bail ; une ligne supprimée ne
supprime plus la preuve de vie, l'alerte `runner_row_missing` lit l'unité
vivante dans le relevé de l'hôte (`cgroup.runners`).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from unittest import mock

from tests.support import PgTestCase
from ameesh import exploitation, registry, storage
from ameesh.runner import AgentWorker, Runner


class _LeaseLostSpy:
    """Event `lease_lost` qui journalise son `set()` dans l'ordre des gestes.

    `probe` est appelé juste avant le `set()` : c'est le point d'entrelacement
    où un autre fil peut lire l'état du worker.
    """

    def __init__(self, event, events, probe=None):
        self._event = event
        self._events = events
        self._probe = probe

    def set(self):
        if self._probe is not None:
            self._events.append(("probe", self._probe()))
        self._events.append("lease_lost")
        self._event.set()

    def is_set(self):
        return self._event.is_set()

    def clear(self):
        return self._event.clear()

    def wait(self, timeout=None):
        return self._event.wait(timeout)


class _WorkerCase(PgTestCase):
    NAME = "absent"

    def setUp(self):
        super().setUp()
        registry.upsert(self.db, self.NAME, harness="claude", host=self.cfg.host)
        self.runner = Runner(self.cfg, self.db, once=True)
        lease = registry.claim(
            self.db, self.NAME, self.runner.runner_id,
            max(1.0, self.runner.lease_ttl))
        self.assertIsNotNone(lease)
        self.worker = AgentWorker(
            self.runner, registry.get(self.db, self.NAME), lease)
        # Le saut de sélection au repos n'a pas à décider ce témoin.
        self.worker._turn_selection_quiet = lambda: False
        self.addCleanup(self.worker.watchdog_stop.set)

    def delete_row(self):
        self.db.execute("DELETE FROM agent_registry WHERE name = %s", (self.NAME,))
        self.assertIsNone(registry.get(self.db, self.NAME))


class MissingRowParksTest(_WorkerCase):
    def test_missing_row_parks_without_stopping_the_worker(self):
        self.delete_row()
        with mock.patch("ameesh.runner.log") as journal:
            self.assertIsNone(self.worker._pick())
        self.assertTrue(self.worker._row_missing)
        self.assertFalse(self.worker.stopping.is_set())
        self.assertEqual(self.worker.lease_deadline, 0.0)
        self.assertFalse(self.worker.lease_lost.is_set())
        texte = " ".join(str(call.args[0]) for call in journal.call_args_list)
        self.assertIn("registry row missing", texte)
        self.assertIn("runner process stays alive", texte)

    def test_stopped_row_still_stops_the_worker(self):
        self.db.execute(
            "UPDATE agent_registry SET status = 'stopped', status_text = 'manuel'"
            " WHERE name = %s", (self.NAME,))
        with mock.patch("ameesh.runner.log") as journal:
            self.assertIsNone(self.worker._pick())
        self.assertTrue(self.worker.stopping.is_set())
        self.assertFalse(self.worker._row_missing)
        texte = " ".join(str(call.args[0]) for call in journal.call_args_list)
        self.assertIn("stopped in the registry", texte)

    def test_parked_heartbeat_neither_renews_nor_declares_the_lease_lost(self):
        self.delete_row()
        self.worker._park_row_missing("test")
        with mock.patch.object(registry, "renew") as renew:
            self.assertFalse(self.worker.renew())
            renew.assert_not_called()
        self.assertFalse(self.worker.lease_lost.is_set())
        self.assertTrue(self.worker._row_missing)

    def test_returning_row_reacquires_the_lease_and_serves_again(self):
        self.delete_row()
        self.worker._park_row_missing("test")
        registry.upsert(self.db, self.NAME, harness="claude", host=self.cfg.host)
        with mock.patch("ameesh.runner.log") as journal:
            self.assertTrue(self.worker._retry_missing_row("test"))
        self.assertFalse(self.worker._row_missing)
        self.assertFalse(self.worker.lease_lost.is_set())
        self.assertGreater(self.worker.lease_deadline, 0.0)
        row = registry.get(self.db, self.NAME)
        self.assertEqual(row["lease_owner"], self.runner.runner_id)
        texte = " ".join(str(call.args[0]) for call in journal.call_args_list)
        self.assertIn("lease re-acquired", texte)

    def test_renewal_on_a_missing_row_parks_instead_of_losing_the_worker(self):
        self.delete_row()
        self.assertFalse(self.worker.renew())
        self.assertTrue(self.worker._row_missing)
        self.assertTrue(self.worker.lease_lost.is_set())
        self.assertFalse(self.worker.stopping.is_set())
        registry.upsert(self.db, self.NAME, harness="claude", host=self.cfg.host)
        self.assertTrue(self.worker._retry_missing_row("test"))
        self.assertFalse(self.worker.lease_lost.is_set())
        self.assertFalse(self.worker._row_missing)

    def _assert_renewal_order(self, *, active: bool) -> list:
        """Le garage est publié avant `lease_lost`, le signal vient ensuite."""
        events = []
        self.worker.lease_lost = _LeaseLostSpy(
            self.worker.lease_lost, events,
            probe=lambda: self.worker._row_missing)
        self.worker.stop_group_now = mock.Mock(
            side_effect=lambda *a, **k: events.append("stop"))
        self.worker._close_resident = mock.Mock(
            side_effect=lambda *a, **k: events.append("resident"))
        self.worker._renew_call = lambda: (True, None, None)
        if active:
            self.worker.proc = object()
        self.delete_row()
        with mock.patch("ameesh.runner.log",
                        side_effect=lambda msg: events.append("log")):
            self.assertFalse(self.worker.renew())
        # Au point d'entrelacement de `lease_lost.set()`, le garage est déjà
        # publié : veilleur, battement et boucle du worker ne peuvent pas
        # sortir sur `lease_lost and not _row_missing`.
        self.assertEqual(events[0], ("probe", True))
        self.assertEqual(events[1:4], ["lease_lost", "stop", "log"])
        self.assertTrue(self.worker._row_missing)
        return events

    def test_renewal_missing_row_kills_before_parking_an_active_turn(self):
        """Tour actif : le harnais publié est tué avant le journal du garage."""
        events = self._assert_renewal_order(active=True)
        self.assertNotIn("resident", events)

    def test_renewal_missing_row_kills_before_parking_a_preparing_turn(self):
        """Tour en préparation : latch posé avant la fermeture du résident."""
        events = self._assert_renewal_order(active=False)
        self.assertIn("resident", events)
        self.assertGreater(events.index("resident"), events.index("stop"))



class RunnerNoWorkerAlertTest(PgTestCase):
    """#9620 : preuve de vie fraîche + aucun bail + tour qui attend = alerte."""

    def setUp(self):
        super().setUp()
        self.now = time.time()
        registry.upsert(self.db, "attente", harness="claude", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = 'queued', pending_prompt = 'travail',"
            " lease_owner = NULL, lease_expires_at = NULL, mode = 'execute',"
            " responsible = 'human:proprio', runner_seen_owner = %s,"
            " runner_seen_host = %s, runner_seen_at = to_timestamp(%s)"
            " WHERE name = 'attente'",
            ("runner-attente@%s" % self.cfg.host, self.cfg.host, self.now - 10))

    def alertes(self):
        return [a for a in exploitation.alerts(self.cfg, self.db, now=self.now,
                                               local_pool=False)
                if a["type"] == "runner_no_worker"]

    def test_listing_exposes_the_runner_liveness_proof(self):
        row = next(r for r in storage.of(self.db).operations.listing()
                   if r["name"] == "attente")
        self.assertAlmostEqual(row["runner_seen_ts"], self.now - 10, places=0)
        self.assertEqual(row["runner_seen_host"], self.cfg.host)
        self.assertEqual(row["runner_seen_owner"],
                         "runner-attente@%s" % self.cfg.host)

    def test_fresh_runner_with_pending_turn_and_no_lease_alerts(self):
        out = self.alertes()
        self.assertEqual(len(out), 1, out)
        self.assertIsNone(out[0]["agent"])
        self.assertEqual(out[0]["runner"],
                         "runner-attente@%s" % self.cfg.host)
        self.assertEqual(out[0]["host"], self.cfg.host)
        self.assertIn("holds no live lease", out[0]["detail"])
        self.assertIn("attente", out[0]["detail"])

    def test_alert_identity_is_the_runner_and_host(self):
        out = self.alertes()
        self.assertEqual(len(out), 1, out)
        self.assertEqual(
            exploitation.alert_key(out[0]),
            ("runner_no_worker", "runner-attente@%s" % self.cfg.host,
             self.cfg.host))

    def test_runner_serving_another_agent_is_not_a_dead_worker(self):
        registry.upsert(self.db, "servi", harness="claude", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = 'running', lease_owner = %s,"
            " lease_expires_at = now() + interval '1 hour',"
            " runner_seen_owner = %s, runner_seen_host = %s,"
            " runner_seen_at = to_timestamp(%s) WHERE name = 'servi'",
            ("runner-attente@%s" % self.cfg.host,
             "runner-attente@%s" % self.cfg.host, self.cfg.host, self.now - 10))
        # La file d'attente à capacité normale ne doit pas crier : le runner
        # tient déjà un bail vivant, il sert.
        self.assertEqual(self.alertes(), [])

    def test_live_lease_resolves_the_alert(self):
        self.db.execute(
            "UPDATE agent_registry SET lease_owner = %s,"
            " lease_expires_at = now() + interval '1 hour' WHERE name = 'attente'",
            ("runner-attente@%s" % self.cfg.host,))
        self.assertEqual(self.alertes(), [])

    def test_stale_runner_seen_does_not_alert(self):
        self.db.execute(
            "UPDATE agent_registry SET runner_seen_at = to_timestamp(%s)"
            " WHERE name = 'attente'", (self.now - 3600,))
        self.assertEqual(self.alertes(), [])

    def test_stopped_row_does_not_alert(self):
        self.db.execute(
            "UPDATE agent_registry SET status = 'stopped' WHERE name = 'attente'")
        self.assertEqual(self.alertes(), [])

    def test_idle_row_without_work_does_not_alert(self):
        self.db.execute(
            "UPDATE agent_registry SET status = 'idle', pending_prompt = NULL"
            " WHERE name = 'attente'")
        self.assertEqual(self.alertes(), [])


class RunnerRowMissingAlertTest(PgTestCase):
    """#9620 : la ligne supprimée ne supprime plus la preuve de vie.

    La présence vient du relevé de l'hôte (`host_resources.cgroup.runners`,
    mesuré dans les cgroups), pas de `agent_registry` : supprimer la ligne d'un
    agent servi laisse une unité vivante et lève `runner_row_missing`.
    """

    NAME = "phenix"

    def setUp(self):
        super().setUp()
        registry.upsert(self.db, self.NAME, harness="claude", host=self.cfg.host)
        self.record_unit(self.NAME)

    def record_unit(self, agent, *, host=None):
        """Le relevé que l'exécuteur publie : son unité est mesurée vivante."""
        host = host or self.cfg.host
        storage.of(self.db).hosts.record({
            "host": host,
            "runner_id": "runner-%s@%s" % (agent, host),
            "mem_available_bytes": 8 * 1024 ** 3,
            "cgroup": {"runners": [{
                "agent": agent,
                "unit": "ameesh-runner-agent@%s.service" % agent,
                "path": "/sys/fs/cgroup/ameesh.slice/ameesh-agents.slice/"
                        "ameesh-runner-agent@%s.service" % agent,
                "mem_used": 0.1,
            }]},
        })

    def delete_row(self):
        self.db.execute("DELETE FROM agent_registry WHERE name = %s", (self.NAME,))
        self.assertIsNone(registry.get(self.db, self.NAME))

    def alerts(self):
        return [a for a in exploitation.alerts(
                    self.cfg, self.db, now=time.time(), local_pool=False)
                if a["type"] == "runner_row_missing"]

    def test_missing_row_alerts_from_the_independent_unit_reading(self):
        self.delete_row()
        out = self.alerts()
        self.assertEqual(len(out), 1, out)
        alert = out[0]
        self.assertEqual(alert["agent"], self.NAME)
        self.assertEqual(alert["host"], self.cfg.host)
        self.assertEqual(alert["unit"],
                         "ameesh-runner-agent@%s.service" % self.NAME)
        self.assertIn("no registry row", alert["detail"])
        self.assertIn("ameesh-runner-agent@%s.service" % self.NAME,
                      alert["detail"])
        self.assertEqual(exploitation.alert_key(alert),
                         ("runner_row_missing", self.NAME, self.cfg.host))

    def test_the_returning_row_resolves_the_alert(self):
        self.delete_row()
        self.assertEqual(len(self.alerts()), 1)
        registry.upsert(self.db, self.NAME, harness="claude", host=self.cfg.host)
        self.assertEqual(self.alerts(), [])

    def test_a_renamed_agent_does_not_alert_on_its_old_unit(self):
        # L'unité garde le nom d'avant le renommage ; la ligne porte l'alias.
        self.delete_row()
        registry.upsert(self.db, "nouveau", harness="claude", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET aliases = %s WHERE name = 'nouveau'",
            (["phenix"],))
        self.assertEqual(self.alerts(), [])

    def test_a_stale_reading_does_not_prove_the_unit_alive(self):
        self.delete_row()
        self.db.execute(
            "UPDATE host_resources SET sampled_at = now() - interval '1 hour'")
        self.assertEqual(self.alerts(), [])

    def test_a_reading_without_the_unit_does_not_alert(self):
        self.delete_row()
        self.db.execute("UPDATE host_resources SET cgroup = '{}'::jsonb")
        self.assertEqual(self.alerts(), [])

    def test_the_alert_is_pushed_by_default(self):
        from ameesh import notify
        self.assertIn("runner_row_missing", notify.DEFAULT_TYPES)
        self.assertIn("runner_row_missing", notify.TYPE_LABELS)


class RunnerServiceParkTest(PgTestCase):
    """Témoin de service : la ligne disparaît, le processus reste vivant et
    reprend un tour quand elle revient (#9620)."""

    NAME = "phenix"

    def setUp(self):
        super().setUp()
        self.cwd = os.path.join(self.tmp, "work", self.NAME)
        os.makedirs(self.cwd, exist_ok=True)
        proc = self.register(self.NAME, "claude", cwd=self.cwd,
                             prompt="premier tour")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.log_path = os.path.join(self.tmp, "runner-9620.log")
        self._log = open(self.log_path, "w", encoding="utf-8")
        self.addCleanup(self._log.close)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ameesh.runner", "--agents", self.NAME],
            stdout=self._log, stderr=subprocess.STDOUT, text=True,
            env=self.env(), cwd=self.tmp)
        self.addCleanup(self._stop_runner)

    def _stop_runner(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def log(self) -> str:
        try:
            with open(self.log_path, encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def test_missing_row_keeps_the_runner_and_resumes_on_return(self):
        self.wait_for(lambda: len(self.turns()) >= 1, timeout=30,
                      msg="premier tour non tenu : %s" % self.log()[-2000:])
        self.db.execute("DELETE FROM agent_registry WHERE name = %s", (self.NAME,))
        self.wait_for(lambda: "registry row missing" in self.log(), timeout=30,
                      msg="le garage n'a pas été journalisé : %s" % self.log()[-2000:])
        self.assertIsNone(self.proc.poll(), "le processus du runner est mort")
        self.assertIn("worker parked", self.log())
        self.assertIn("runner process stays alive", self.log())

        registry.upsert(self.db, self.NAME, harness="claude",
                        host=self.cfg.host, cwd=self.cwd)
        self.db.execute(
            "UPDATE agent_registry SET status = 'queued', pending_prompt = %s"
            " WHERE name = %s", ("second tour", self.NAME))
        self.wait_for(lambda: len(self.turns()) >= 2, timeout=60,
                      msg="pas de reprise après retour de la ligne : %s"
                          % self.log()[-3000:])
        self.assertIn("lease re-acquired", self.log())
        self.assertIn("serving again", self.log())
        self.assertIsNone(self.proc.poll(), "le runner est mort après reprise")


if __name__ == "__main__":
    import unittest
    unittest.main()

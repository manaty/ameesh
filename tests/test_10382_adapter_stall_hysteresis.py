# SPDX-License-Identifier: AGPL-3.0-only
"""#10382 : l'alerte d'intention d'arrêt bloquée respecte l'hystérésis min_on_s.

Cas réel (12/12 21:12Z, #254316) : après une reprise du staging, l'adaptateur
a rouvert `on_since` à 20:58:40 puis retenu l'arrêt par `min_on_s=3600`
(enrôlement). Une intention d'arrêt écrite avant cette réouverture restait
âgée depuis sa seule écriture : `host_release_adapter_stalled` a tiré à
917 s alors que la VM ne pouvait pas être arrêtée avant 21:58:40, et s'est
arrêtée normalement à 22:05Z.

La borne d'une intention d'arrêt part de `max(intention, on_since +
min_on_s)` quand l'observation du worker est fraîche ; une observation
périmée (worker arrêté) ne prolonge pas l'attente. Le second défaut est le
destinataire : un porteur retiré (`orchestrateur`, Nexlink) n'est plus
désigné, et l'alerte va au pilote du projet de l'hôte ou au bureau, pas à
l'auditeur par repli.
"""
from __future__ import annotations

import dataclasses
import time
import unittest

from ameesh import alert_briefs, host_release, storage, sous_utilisation

from .support import PgTestCase

STALL = 900.0
MIN_ON = 3600.0


class PoweroffHysteresisTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.db.execute("DELETE FROM host_lifecycle")
        self.api = storage.of(self.db).host_lifecycle
        self.cfg = dataclasses.replace(
            self.cfg, host_release_adapter_stall=STALL,
            host_release_drain_bound=2100, host_release_retry=300)
        self.api.drain("vm", actor="human:op", close_claims=True)
        control = self.api.get("vm")
        self.generation = control["generation"]
        self.epoch = control["release_epoch"]

    def queue(self, age_s=1000.0):
        """A durable poweroff intent aged `age_s` seconds."""
        self.db.execute(
            "INSERT INTO vm_adapter_requests(host,generation,release_epoch,state,"
            "status,result,created_at,updated_at) VALUES "
            "('vm',%s,%s,'idle-drained','pending','poweroff intent',"
            "clock_timestamp(),clock_timestamp()-make_interval(secs=>%s))",
            (self.generation, self.epoch, float(age_s)))

    def observe(self, *, on_age_s=100.0, min_on_s=MIN_ON, seen_age_s=0.0):
        self.db.execute(
            "INSERT INTO vm_adapter_observations(host,provider_state,on_since,"
            "min_on_s,updated_at) VALUES "
            "('vm','running',clock_timestamp()-make_interval(secs=>%s),%s,"
            "clock_timestamp()-make_interval(secs=>%s)) "
            "ON CONFLICT(host) DO UPDATE SET provider_state=excluded.provider_state,"
            "on_since=excluded.on_since,min_on_s=excluded.min_on_s,"
            "updated_at=excluded.updated_at",
            (float(on_age_s), min_on_s, float(seen_age_s)))

    def alerts(self, now=None):
        now = time.time() if now is None else float(now)
        return [alert for alert in host_release.alerts(self.cfg, self.db, now)
                if alert["type"] == "host_release_adapter_stalled"]

    def on_ts(self):
        return float(self.db.query(
            "SELECT extract(epoch from on_since)::float8 AS on_ts "
            "FROM vm_adapter_observations WHERE host='vm'")[0]["on_ts"])

    def seen_at(self, now):
        """Simulate the worker's tick at `now` (its observation is fresh)."""
        self.db.execute(
            "UPDATE vm_adapter_observations SET updated_at=to_timestamp(%s) "
            "WHERE host='vm'", (float(now),))

    def test_an_intent_inside_the_hysteresis_does_not_alert(self):
        self.observe(on_age_s=100.0)
        self.queue(age_s=1000.0)
        self.assertEqual(self.alerts(), [])
        # Not before on_since + min_on_s + the stall bound.
        bound = self.on_ts() + MIN_ON + STALL
        self.seen_at(bound - 1.0)
        self.assertEqual(self.alerts(now=bound - 1.0), [])
        self.seen_at(bound + 1.0)
        found = self.alerts(now=bound + 1.0)
        self.assertEqual([alert["reason"] for alert in found], ["poweroff"])
        self.assertAlmostEqual(found[0]["since"], self.on_ts() + MIN_ON, delta=1.0)
        self.assertGreater(found[0]["value"], STALL)

    def test_an_intent_past_the_hysteresis_still_alerts(self):
        # The observed run started long before the intent: the hysteresis is
        # already satisfied and the intent's own age is the bound.
        self.observe(on_age_s=MIN_ON + STALL + 500.0)
        self.queue(age_s=1000.0)
        found = self.alerts()
        self.assertEqual([alert["reason"] for alert in found], ["poweroff"])

    def test_a_stale_observation_does_not_extend_the_bound(self):
        # The worker stopped ticking: its last reading must not silence the
        # worker-stall alert for a power-on window it no longer proves.
        self.observe(on_age_s=100.0, seen_age_s=STALL + 100.0)
        self.queue(age_s=1000.0)
        found = self.alerts()
        self.assertEqual([alert["reason"] for alert in found], ["poweroff"])

    def test_an_observation_without_min_on_keeps_the_old_bound(self):
        # N-1 worker, or a reading written before migration 0663: unknown
        # hysteresis, the intent's own age rules (no regression).
        self.observe(on_age_s=100.0, min_on_s=None)
        self.queue(age_s=1000.0)
        found = self.alerts()
        self.assertEqual([alert["reason"] for alert in found], ["poweroff"])

    def test_observe_publishes_min_on_with_on_since(self):
        from ameesh.storage.postgres.vm_adapter import Queue
        self.observe(on_age_s=100.0, min_on_s=None)
        before = self.on_ts()
        Queue(self.db).observe("vm", "running", 90, MIN_ON)
        row = self.db.query(
            "SELECT min_on_s, extract(epoch from on_since)::float8 AS on_ts "
            "FROM vm_adapter_observations WHERE host='vm'")[0]
        self.assertEqual(row["min_on_s"], MIN_ON)
        # A fresh running reading keeps the uninterrupted run's start.
        self.assertAlmostEqual(row["on_ts"], before, delta=1.0)


class AdapterStallRecipientsTest(unittest.TestCase):
    def rows(self, *, pilot_live=True):
        return [
            {"name": "mesh-design", "team": "ameesh",
             "roles": ["orchestrateur"], "lease_live": pilot_live,
             "status": "idle"},
            {"name": "orchestrateur", "team": "nexlink",
             "roles": ["orchestrateur"], "lease_live": True,
             "status": "idle", "retired_ts": 1.0},
            {"name": "auditeur", "team": "ameesh", "roles": ["auditeur"],
             "lease_live": True, "status": "idle"},
            {"name": "bureau", "mode": "externe", "roles": ["bureau"]},
        ]

    def alert(self, rows):
        orchestras = sous_utilisation.alert_orchestrators(
            None, None, rows, declared=("mesh-design", "orchestrateur"),
            canons=[])
        return dict(type="host_release_adapter_stalled", agent=None, since=1.0,
                    value=901, threshold=STALL, host="ameesh-agents-1",
                    reason="poweroff",
                    detail="Host ameesh-agents-1: VM adapter poweroff intent "
                           "stalled (stall bound 900s).",
                    orchestrators=orchestras), orchestras

    def test_a_retired_holder_is_not_designated(self):
        rows = self.rows()
        self.assertEqual(
            sous_utilisation.alert_orchestrators(
                None, None, rows, declared=("orchestrateur",), canons=[]), [])

    def test_the_pilot_and_the_bureau_receive_it_without_the_auditor(self):
        rows = self.rows()
        alert, orchestras = self.alert(rows)
        self.assertEqual(orchestras, ["mesh-design"])
        out = alert_briefs.briefs(
            alert, rows, auditor_names=("auditeur",),
            orchestrator_names=orchestras, avatar_names=("bureau",))
        self.assertEqual(set(out), {"mesh-design", "thread:bureau"})
        self.assertNotIn("No live recipient", out["mesh-design"])
        self.assertNotIn("orchestrateur", out["mesh-design"])

    def test_the_bureau_takes_over_when_the_pilot_is_not_live(self):
        rows = self.rows(pilot_live=False)
        alert, orchestras = self.alert(rows)
        out = alert_briefs.briefs(
            alert, rows, auditor_names=("auditeur",),
            orchestrator_names=orchestras, avatar_names=("bureau",))
        self.assertEqual(set(out), {"thread:bureau"})
        self.assertIn("mesh-design", out["thread:bureau"])
        self.assertNotIn("orchestrateur", out["thread:bureau"])


if __name__ == "__main__":
    unittest.main()

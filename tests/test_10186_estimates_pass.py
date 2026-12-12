# SPDX-License-Identifier: AGPL-3.0-only
"""#10186 : la table de référence (L157b) se publie depuis un rôle auditeur.

Décision owner #250098 (signée, 2026-12-12), option `auditor-pass` : le
maillage déclare une identité d'auditeur, ameesh lance la passe
(`work estimates --publish`) à cadence. Témoins :

* la fiche qui déclare `auditeur` porte une minuterie quotidienne
  `ameesh-estimates`, sous `role run` (seul le détenteur du bail publie) ;
* `work.publisher` accepte `AMEESH_ROLE` + `AMEESH_LEASE_EPOCH` quand le rôle
  est l'auditeur déclaré (EP4, `pilot_gesture`), refuse tout autre rôle ou une
  époque périmée, et ne fabrique jamais d'autorité depuis un `--actor` seul ;
* la publication réelle, par la CLI, est attribuée à l'auditeur et journalisée
  comme `pilot.gesture` ; le bail est renouvelé et le geste journalisé dans la
  transaction d'écriture, donc une relève entre le calcul et l'insertion est
  refusée (B de revue de ameesh-cx2) ;
* un maillage sans rôle auditeur n'installe pas la minuterie.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import estimates, pilot_gesture, registry, role_timers, work

from .support import PgTestCase

IDENTITY_KEYS = ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID",
                 "AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH",
                 "AMEESH_ROLE", "AMEESH_ROLE_HOST", "AMEESH_LEASE_OWNER")


def auditor_row(candidates=("agents-a", "agents-b")):
    return {"name": "auditeur", "roles": ["auditeur"], "releve": "election",
            "host": "agents-a", "candidats": list(candidates)}


class RoleTimerTest(unittest.TestCase):
    def test_the_auditor_card_gets_the_nightly_estimates_pass(self):
        report = role_timers.plan(host="agents-a", role="auditeur",
                                  row=auditor_row(), settings=None,
                                  watch_intervals=())
        specs = {item["name"]: item for item in report["timers"]}
        self.assertEqual(specs["estimates"]["unit"], "ameesh-estimates")
        self.assertEqual(specs["estimates"]["interval_s"], 24 * 3600)
        # la passe courte reste là : les deux vivent sous le même bail
        self.assertIn("auditeur-court", specs)

    def test_a_non_candidate_installs_nothing(self):
        report = role_timers.plan(host="poste", role="auditeur",
                                  row=auditor_row(), settings=None,
                                  watch_intervals=())
        self.assertEqual(report["timers"], [])

    def test_the_nightly_timer_is_on_the_wall_clock(self):
        spec = role_timers.TimerSpec("estimates", "estimates", 24 * 3600, "d")
        timer = role_timers.render_timer(spec)
        self.assertIn("OnCalendar=*-*-* 02:20:00 UTC\n", timer)
        self.assertIn("Persistent=true", timer)

    def test_the_nightly_service_publishes_under_the_role_lease(self):
        spec = role_timers.TimerSpec("estimates", "estimates", 24 * 3600, "d")
        service = role_timers.render_service(spec, role="auditeur")
        self.assertIn(
            "ExecStart=%h/.local/share/ameesh/venv/bin/ameesh role run auditeur -- "
            "%h/.local/share/ameesh/venv/bin/ameesh work estimates --publish\n",
            service)


class PublisherRoleTest(unittest.TestCase):
    """#10186 : la minuterie de rôle publie en tant qu'auditeur, rien d'autre."""

    def _publisher(self, *, role="auditeur", explicit="", auditor=("auditeur",),
                   gate=None, refusal=None):
        fake = gate or types.SimpleNamespace(agent="auditeur", hold=mock.Mock())
        options = ({"side_effect": refusal} if refusal is not None
                   else {"return_value": fake})
        env = {key: "" for key in IDENTITY_KEYS}
        env.update(AMEESH_ROLE=role, AMEESH_LEASE_EPOCH="7")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("ameesh.agent_names.resolve", side_effect=lambda t, **_: t), \
                mock.patch.object(pilot_gesture, "gate", **options) as gate_mock, \
                mock.patch.object(work, "is_auditor",
                                  side_effect=lambda cfg, db, n: n in auditor):
            result = work.publisher_with_fence(None, None, explicit)
        return result, fake, gate_mock

    def test_the_auditor_role_publishes_under_its_live_lease(self):
        result, fake, gate = self._publisher()
        self.assertEqual(result, ("auditeur", fake))
        gate.assert_called_once()
        self.assertEqual(gate.call_args.args[2], "publish")
        # #10186 (B de revue) : la porte n'est pas clôturée ici ; le bail est
        # renouvelé et journalisé dans la transaction d'écriture de la table.
        fake.hold.assert_not_called()

    def test_another_role_is_refused_even_with_a_live_lease(self):
        fake = types.SimpleNamespace(agent="dev1", hold=mock.Mock())
        with self.assertRaisesRegex(work.WorkError, "dev1 is not the auditor"):
            self._publisher(gate=fake, auditor=("auditeur",))
        fake.hold.assert_not_called()

    def test_the_role_does_not_publish_on_behalf_of_another_actor(self):
        with self.assertRaisesRegex(work.WorkError, "publishes as auditeur"):
            self._publisher(explicit="dev1")

    def test_a_stale_epoch_is_refused(self):
        with self.assertRaisesRegex(work.WorkError, "stale epoch"):
            self._publisher(refusal=pilot_gesture.GestureRefused("stale epoch"))


class EstimatesPublishPgTest(PgTestCase):
    """#10186 : `ameesh role run auditeur -- ameesh work estimates --publish`."""

    def setUp(self) -> None:
        super().setUp()
        self.name = "auditeur-10186"
        registry.upsert(self.db, self.name, harness="claude", host=self.cfg.host,
                        cwd=self.tmp, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET releve = 'election', candidats = ARRAY[%s],"
            " roles = ARRAY['auditeur'] WHERE name = %s",
            (self.cfg.host, self.name))
        lease = registry.claim(self.db, self.name, "runner-10186", 600,
                               host=self.cfg.host)
        self.epoch = int(lease["lease_epoch"])

    def role_env(self, **extra):
        return super().env(AMEESH_ROLE=self.name,
                           AMEESH_LEASE_EPOCH=str(self.epoch),
                           AMEESH_LEASE_OWNER="runner-10186", **extra)

    def events(self):
        return self.db.query(
            "SELECT data FROM ameesh_events WHERE type = 'pilot.gesture'"
            " AND object = %s ORDER BY id", ("agent:" + self.name,))

    def test_the_nightly_role_publishes_the_table(self):
        proc = self.mesh("work", "estimates", "--publish", env=self.role_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ref = estimates.current_reference(self.db)
        self.assertEqual(ref["published_by"], self.name)
        rows = self.events()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["data"]["gesture"], "publish")
        self.assertEqual(rows[0]["data"]["epoch"], self.epoch)
        # la passe est idempotente : une seconde exécution ne crée pas de ligne
        second = self.mesh("work", "estimates", "--publish", env=self.role_env())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("unchanged", second.stdout)
        self.assertEqual(estimates.current_reference(self.db)["id"], ref["id"])

    def test_a_takeover_between_calculation_and_write_is_refused(self):
        """#10186 (B de revue) : la relève ne doit pas laisser l'ancien
        détenteur écrire après le calcul. Le bail est repris pendant
        `build_reference_v2`, donc après la vérification de la porte et avant
        l'insertion ; la publication échoue, sans ligne ni geste journalisé."""
        fence = pilot_gesture.Gate(self.name, "runner-10186", self.epoch,
                                   "publish", "work estimates --publish",
                                   role=self.name)
        build = estimates.build_reference_v2

        def takeover(*args, **kwargs):
            body = build(*args, **kwargs)
            registry.release(self.db, self.name, "runner-10186", self.epoch)
            registry.claim(self.db, self.name, "runner-2", 600,
                           host=self.cfg.host)
            return body

        with mock.patch.object(estimates, "build_reference_v2",
                               side_effect=takeover):
            with self.assertRaises(pilot_gesture.GestureRefused):
                estimates.publish(self.db, actor=self.name, fence=fence)
        self.assertIsNone(estimates.current_reference(self.db))
        self.assertEqual(self.events(), [])

    def test_the_scheduled_pass_keeps_the_published_mesh_name(self):
        # la minuterie ne passe pas --mesh : sans reprise du nom en vigueur,
        # elle changerait l'étiquette du maillage et republierait chaque nuit.
        proc = self.mesh("work", "estimates", "--publish",
                         "--actor", "human:smichea", "--mesh", "Manaty",
                         env=self.env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = estimates.current_reference(self.db)
        self.assertEqual(first["body"]["mesh"]["name"], "Manaty")

        proc = self.mesh("work", "estimates", "--publish", env=self.role_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unchanged", proc.stdout)
        self.assertEqual(estimates.current_reference(self.db)["id"], first["id"])
        self.assertEqual(estimates.current_reference(self.db)["body"]["mesh"]["name"],
                         "Manaty")

    def test_a_role_that_is_not_the_auditor_is_refused(self):
        self.db.execute(
            "UPDATE agent_registry SET roles = ARRAY['conception'] WHERE name = %s",
            (self.name,))
        proc = self.mesh("work", "estimates", "--publish", env=self.role_env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("%s is not the auditor" % self.name, proc.stderr)
        self.assertIsNone(estimates.current_reference(self.db))
        self.assertEqual(self.events(), [])

    def test_a_stale_epoch_is_refused(self):
        env = self.role_env()
        env["AMEESH_LEASE_EPOCH"] = str(self.epoch + 1)
        proc = self.mesh("work", "estimates", "--publish", env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("epoch", proc.stderr)
        self.assertIsNone(estimates.current_reference(self.db))

    def test_a_role_command_without_epoch_is_refused(self):
        env = super().env(AMEESH_ROLE=self.name,
                          AMEESH_LEASE_OWNER="runner-10186")
        proc = self.mesh("work", "estimates", "--publish", env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("AMEESH_LEASE_EPOCH", proc.stderr)
        self.assertIsNone(estimates.current_reference(self.db))

    def test_the_role_does_not_publish_on_behalf_of_another_actor(self):
        proc = self.mesh("work", "estimates", "--publish", "--actor", "dev1",
                         env=self.role_env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("publishes as %s" % self.name, proc.stderr)
        self.assertIsNone(estimates.current_reference(self.db))


if __name__ == "__main__":
    unittest.main()

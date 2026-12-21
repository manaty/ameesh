# SPDX-License-Identifier: AGPL-3.0-only
"""#10453 : les avis sans geste n'ouvrent plus de tour du pilote.

Analyse de nuit du 14/12 : 43 tours « rien à faire » de mesh-design, ouverts
par les comptes rendus de release, les verts de paquet déjà fusionnés et le
réveil sur le porteur horaire que `paquet-auto` composait. Un écart réel
(rouge, blocage, geste dû) garde son réveil.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import config, release_cutoff, storage, work
from .support import PgTestCase


class SendReportInfoTest(unittest.TestCase):
    def send(self, **kwargs):
        project = release_cutoff.ProjectRelease(name="ameesh", repo="/fixture", target="main")
        with mock.patch.object(release_cutoff, "report_recipients", return_value=["pilot"]), \
                mock.patch.object(release_cutoff.mail, "send", return_value=7) as send, \
                mock.patch("ameesh.fil.record"):
            release_cutoff.send_report(config.Config(), object(), project, "corps",
                                       {"result": "released"}, **kwargs)
        return send.call_args.kwargs["payload"]

    def test_info_report_is_passive(self):
        self.assertEqual(self.send(info=True), {"result": "released", "info": True})

    def test_default_report_still_wakes(self):
        self.assertEqual(self.send(), {"result": "released"})

    def test_urgent_is_never_passive(self):
        self.assertEqual(self.send(urgent=True, info=True),
                         {"result": "released", "urgent": True})

    def send_also(self, recipients=("pilot",), **kwargs):
        project = release_cutoff.ProjectRelease(name="ameesh", repo="/fixture", target="main")
        sent = {}

        def fake_send(db, sender, recipient, body, **kw):
            sent[recipient] = kw["payload"]
            return 7

        with mock.patch.object(release_cutoff, "report_recipients",
                               return_value=list(recipients)), \
                mock.patch.object(release_cutoff.mail, "send", side_effect=fake_send), \
                mock.patch("ameesh.fil.record"):
            release_cutoff.send_report(config.Config(), object(), project, "corps",
                                       {"result": "waiting-attestation"},
                                       also=("bureau",), **kwargs)
        return sent

    def test_10957_info_informs_report_recipients_but_wakes_the_also_actor(self):
        """#10957 : la remise de staging informe le pilote (passif) ; le
        bureau, qui applique et atteste, reste réveillé."""
        sent = self.send_also(info=True)
        self.assertEqual(sent["pilot"],
                         {"result": "waiting-attestation", "info": True})
        self.assertEqual(sent["bureau"], {"result": "waiting-attestation"})

    def test_10957_also_info_keeps_the_copy_passive_too(self):
        sent = self.send_also(info=True, also_info=True)
        self.assertEqual(sent["bureau"],
                         {"result": "waiting-attestation", "info": True})

    def test_10957_urgent_wakes_the_also_actor_even_when_info(self):
        sent = self.send_also(urgent=True, info=True)
        self.assertEqual(sent["pilot"],
                         {"result": "waiting-attestation", "urgent": True})
        self.assertEqual(sent["bureau"],
                         {"result": "waiting-attestation", "urgent": True})

    def test_10957_overlap_also_wins_over_report_recipients(self):
        """Relecture ameesh-cx2 : si le bureau est aussi destinataire du
        rapport (pilote ou rapport configuré), sa remise reste active."""
        sent = self.send_also(recipients=("pilot", "bureau"), info=True)
        self.assertEqual(sent["pilot"],
                         {"result": "waiting-attestation", "info": True})
        self.assertEqual(sent["bureau"], {"result": "waiting-attestation"})


class CarrierLotWakeTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.clear_leases()
        self.addCleanup(self.clear_leases)
        self.register("pilot", "claude", cwd=self.tmp)
        self.carrier = work.add(self.db, title="Paquet horaire h-20261214-03 — composition",
                                assignee="pilot", app="ameesh")["id"]
        self.db.execute("UPDATE work_items SET branch = %s WHERE id = %s",
                        ("integration/paquet-h-20261214-03", self.carrier))
        self.other = work.add(self.db, title="lot ordinaire", assignee="pilot",
                              app="ameesh", force="test: two lots for one agent (#540)")["id"]

    def clear_leases(self):
        self.db.execute("DELETE FROM merge_locks WHERE starts_with(target, 'packet-compose:')")

    def age(self, *ids):
        self.db.execute("UPDATE work_items SET created_at = now() - interval '1 hour'"
                        " WHERE id = ANY(%s)", (list(ids),))

    def lease(self, key, *, live=True, owner="paquet-auto:ameesh-agents-2:1:abc"):
        self.db.execute(
            "INSERT INTO merge_locks (target, owner, epoch, expires_at)"
            " VALUES (%s, %s, 1, clock_timestamp() + make_interval(secs => %s))"
            " ON CONFLICT (target) DO UPDATE SET owner = excluded.owner,"
            "   expires_at = excluded.expires_at",
            (key, owner, 300 if live else -300))

    def due(self):
        return {row["id"] for row in storage.of(self.db).lot_sessions.actionable("pilot")}

    def test_fresh_carrier_is_left_to_the_composer(self):
        self.assertEqual(self.due(), {self.other})

    def test_carrier_under_a_live_composition_lease_does_not_wake(self):
        self.age(self.carrier, self.other)
        self.lease("packet-compose:carrier:ameesh:%d" % self.carrier)
        self.assertEqual(self.due(), {self.other})

    def test_project_creation_lease_also_counts(self):
        self.age(self.carrier)
        self.lease("packet-compose:ameesh")
        self.assertEqual(self.due(), {self.other})

    def test_dead_or_released_composition_gives_the_carrier_back(self):
        self.age(self.carrier)
        key = "packet-compose:carrier:ameesh:%d" % self.carrier
        self.lease(key, live=False)
        self.assertEqual(self.due(), {self.carrier, self.other})
        self.lease(key, owner=None)
        self.assertEqual(self.due(), {self.carrier, self.other})

    def test_another_project_lease_does_not_hide_the_carrier(self):
        self.age(self.carrier)
        self.lease("packet-compose:carrier:nexlink:%d" % self.carrier)
        self.lease("packet-compose:nexlink")
        self.assertEqual(self.due(), {self.carrier, self.other})

    def test_an_ordinary_lot_is_never_hidden(self):
        self.lease("packet-compose:carrier:ameesh:%d" % self.other)
        self.lease("packet-compose:ameesh")
        self.assertIn(self.other, self.due())


if __name__ == "__main__":
    unittest.main()


class KeptActiveDivergenceTest(unittest.TestCase):
    """Relecture cx2 de 278767b8b428 : une candidate seulement plus ancienne
    est un avis passif ; une candidate divergente du staging actif (aucun
    tag, aucun déploiement, créneau consommé) garde le réveil."""

    def setUp(self):
        import subprocess
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        repo = self.tmp.name

        def git(*args):
            return subprocess.run(["git", "-C", repo, *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@ameesh.invalid")
        git("config", "user.name", "t")
        git("commit", "-q", "--allow-empty", "-m", "old")
        self.old = git("rev-parse", "HEAD")
        git("commit", "-q", "--allow-empty", "-m", "active")
        self.active = git("rev-parse", "HEAD")
        git("checkout", "-q", "-b", "side", self.old)
        git("commit", "-q", "--allow-empty", "-m", "divergent")
        self.divergent = git("rev-parse", "HEAD")
        self.project = release_cutoff.ProjectRelease(name="ameesh", repo=repo,
                                                     target="main")

    def tearDown(self):
        self.tmp.cleanup()

    def kept(self, candidate, active):
        with mock.patch.object(release_cutoff, "send_report") as send, \
                mock.patch.object(release_cutoff, "save_state"), \
                mock.patch.object(release_cutoff, "write_report", return_value="/r"):
            report = release_cutoff._kept_active(
                config.Config(), object(), self.project, {}, {}, 1.0, "23:00",
                candidate, active, "canon")
        self.assertEqual(send.call_count, 1)
        return report, send.call_args

    def test_older_candidate_is_passive(self):
        report, call = self.kept(self.old, {"vm": self.active})
        self.assertEqual(report["divergent"], {})
        self.assertTrue(call.kwargs.get("info"))
        self.assertIn("plus ancienne", call.args[3])

    def test_divergent_candidate_keeps_the_wake(self):
        report, call = self.kept(self.divergent, {"vm": self.active})
        self.assertEqual(report["divergent"], {"vm": self.active})
        self.assertFalse(call.kwargs.get("info"))
        self.assertIn("divergente", call.args[3])
        self.assertIn("geste est dû", call.args[3])

    def test_unreadable_ancestry_keeps_the_wake(self):
        report, call = self.kept(self.old, {"vm": "f" * 40})
        self.assertEqual(report["divergent"], {"vm": "f" * 40})
        self.assertFalse(call.kwargs.get("info"))

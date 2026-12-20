# SPDX-License-Identifier: AGPL-3.0-only
"""#10935 : le drainage d'un hôte ne retire pas le dernier candidat d'un rôle
de gouvernance.

Constat (auditeur, 20/12 17:00Z, #263629) : ameesh-agents-2 passe en `gate
draining` (roadmap ameesh épuisée) alors qu'il est le seul candidat prêt du
rôle élu `orchestrateur` (Nexlink) et de la veille GitHub nexlink. Canon §11 :
un mesh ne s'arrête jamais avec un hôte ; chaque rôle de gouvernance a
plusieurs candidats ; relève < 5 min. Le drainage accordé sans vérifier qu'un
autre candidat vivant et prêt reprend chaque bail détenu retire le dernier
candidat.

Témoins négatifs : hôte unique candidat prêt d'un rôle détenu, drainage
demandé (manuel puis automatique) → refusé, motif nommé et alerte au pilote ;
un candidat prêt ailleurs laisse passer (relève préalable). Le rôle
`preference` (avatar) n'est pas un rôle de gouvernance élu.
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from unittest import mock

from ameesh import (
    alert_briefs,
    election,
    exploitation,
    host_lifecycle,
    host_release,
    notify,
    registry,
    storage,
)

from .support import PgTestCase

HOST = "vm-gov"
OTHER = "vm-other"
ALERT = "host_release_governance_blocked"


class GovernanceBlockerUnitTest(unittest.TestCase):
    def blocker(self, status, names=("gouv",)):
        db = mock.Mock()
        with mock.patch.object(election, "governance_names", return_value=list(names)), \
                mock.patch.object(election, "status", return_value=status):
            return host_release.governance_drain_blocker(db, "vm")

    def test_a_sole_candidate_holder_blocks_its_host(self):
        reason = self.blocker({
            "holder": "vm", "stopped": False, "epoch": 7,
            "candidates": [
                {"host": "vm", "ready": True, "diagnostic": ""},
                {"host": "other", "ready": False,
                 "diagnostic": "no standing (host silent)"},
            ]})
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(host_release.GOVERNANCE_BLOCKED_PREFIX))
        self.assertIn("gouv", reason)
        self.assertIn("epoch 7", reason)
        self.assertIn("other: no standing (host silent)", reason)

    def test_a_ready_candidate_elsewhere_allows_the_drain(self):
        self.assertIsNone(self.blocker({
            "holder": "vm", "stopped": False, "epoch": 7,
            "candidates": [
                {"host": "vm", "ready": True, "diagnostic": ""},
                {"host": "other", "ready": True, "diagnostic": ""},
            ]}))

    def test_a_role_not_held_here_or_stopped_does_not_block(self):
        self.assertIsNone(self.blocker({
            "holder": "other", "stopped": False, "epoch": 7,
            "candidates": [{"host": "vm", "ready": True, "diagnostic": ""}]}))
        self.assertIsNone(self.blocker({
            "holder": "vm", "stopped": True, "epoch": 7,
            "candidates": [{"host": "vm", "ready": False, "diagnostic": "stopped"}]}))

    def test_unreadable_election_state_is_doubt_and_refuses(self):
        db = mock.Mock()
        with mock.patch.object(election, "governance_names",
                               side_effect=RuntimeError("boom")):
            reason = host_release.governance_drain_blocker(db, "vm")
        self.assertTrue(reason.startswith(host_release.GOVERNANCE_BLOCKED_PREFIX))
        self.assertIn("unreadable", reason)
        self.assertIn("boom", reason)

    def test_the_alert_type_is_registered_and_briefed(self):
        self.assertIn(ALERT, exploitation.ALERT_TYPES)
        self.assertIn(ALERT, alert_briefs.BRIEFED_TYPES)
        self.assertIn(ALERT, notify.TYPE_LABELS)


class GovernanceDrainPgTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute(
            "TRUNCATE host_lifecycle, host_release_locks, host_resources, host_holds"
            " CASCADE")
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})

    def add_elected(self, name="gouv", *, host=HOST, other=OTHER,
                    stopped=False, preference=False):
        registry.upsert(self.db, name, harness="claude", host=host,
                        cwd=self.tmp, mode="execute")
        self.db.execute(
            "UPDATE agent_registry SET releve=%s, candidats=ARRAY[%s,%s],"
            " status=%s, lease_owner=%s,"
            " lease_expires_at=now() + interval '10 minutes' WHERE name=%s",
            ("preference" if preference else "election", host, other,
             "stopped" if stopped else "running", "runner-" + host, name))
        return name

    def test_governance_names_keeps_election_roles_only(self):
        self.add_elected("gouv")
        self.add_elected("avatar", preference=True)
        self.assertEqual(election.governance_names(self.db), ["gouv"])

    def test_manual_drain_refused_when_holder_is_the_last_ready_candidate(self):
        self.add_elected("gouv")
        with self.assertRaises(ValueError) as caught:
            host_lifecycle.drain(self.cfg, self.db, HOST, duration=7200,
                                 actor="human:test")
        message = str(caught.exception)
        self.assertIn("drain refused", message)
        self.assertIn("governance", message)
        self.assertIn("gouv", message)
        self.assertIn(OTHER, message)
        self.assertIsNone(storage.of(self.db).host_lifecycle.get(HOST))

    def test_manual_drain_accepted_when_a_ready_candidate_exists_elsewhere(self):
        self.add_elected("gouv")
        status = {
            "holder": HOST, "stopped": False, "epoch": 3,
            "candidates": [
                {"host": HOST, "ready": True, "diagnostic": ""},
                {"host": OTHER, "ready": True, "diagnostic": ""},
            ]}
        with mock.patch.object(election, "status", return_value=status):
            row = host_lifecycle.drain(self.cfg, self.db, HOST, duration=7200,
                                       actor="human:test")
        self.assertEqual(row["mode"], "draining")

    def test_manual_drain_force_overrides_governance_and_journals_it(self):
        self.add_elected("gouv")
        row = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=7200, actor="human:test",
            force_reason="urgence d'exploitation, candidat relancé à la main")
        self.assertEqual(row["mode"], "draining")
        events = self.db.query(
            "SELECT data FROM ameesh_events WHERE type = 'host.drain_forced'"
            " AND object = %s", ("host:" + HOST,))
        self.assertTrue(events)

    def test_automatic_drain_refused_and_blocked_reason_recorded(self):
        self.add_elected("gouv")
        api = mock.Mock()
        footprint = dict(state="idle", capacity="burst", baseline_guard=False,
                         unknown=[], runs=0, runs_source="host measure",
                         idle_since=900.0, idle_after_s=60.0)
        with mock.patch.object(host_release, "_staging_hold", return_value=None), \
                mock.patch.object(host_release, "hook_for", return_value="hook"), \
                mock.patch.object(host_release, "_fresh_reading",
                                  return_value={"sampled_ts": 1000.0}), \
                mock.patch.object(host_release.host_idle, "snapshot",
                                  return_value={HOST: footprint}):
            out = host_release._auto_drain(
                self.cfg, api, self.db, HOST, owner="scan:test", listing=[],
                canons=[], holds={}, controls={}, actor="runner-test",
                now=1000.0, runner=None, clock=time.time)
        self.assertIsNone(out)
        api.drain.assert_not_called()
        api.note_release_blocked.assert_called_once()
        kwargs = api.note_release_blocked.call_args.kwargs
        self.assertEqual(kwargs.get("owner"), "scan:test")
        self.assertEqual(kwargs.get("source"), "governance")
        self.assertIn("gouv", kwargs.get("reason") or "")

    def test_auto_drain_due_is_false_until_a_ready_successor_exists(self):
        self.add_elected("gouv")
        footprint = dict(unknown=[], capacity="burst", baseline_guard=False,
                         state="idle", idle_since=900.0, idle_after_s=60.0,
                         runs=0, runs_source="host measure")
        ready = {
            "holder": HOST, "stopped": False, "epoch": 3,
            "candidates": [
                {"host": HOST, "ready": True, "diagnostic": ""},
                {"host": OTHER, "ready": True, "diagnostic": ""},
            ]}
        with mock.patch.object(host_release, "_fresh_reading",
                               return_value={"sampled_ts": 1000.0}), \
                mock.patch.object(host_release.host_idle, "snapshot",
                                  return_value={HOST: footprint}):
            self.assertFalse(host_release._auto_drain_due(
                self.cfg, self.db, [], HOST, hook="hook", control=None,
                listing=[], holds={}, now=1000.0))
            with mock.patch.object(election, "status", return_value=ready):
                self.assertTrue(host_release._auto_drain_due(
                    self.cfg, self.db, [], HOST, hook="hook", control=None,
                    listing=[], holds={}, now=1000.0))

    def test_governance_block_raises_a_pilot_alert(self):
        self.add_elected("gouv")
        reason = host_release.governance_drain_blocker(self.db, HOST)
        self.assertIsNotNone(reason)
        api = storage.of(self.db).host_lifecycle
        lock = api.claim_release_scan(HOST, owner="scan:test",
                                      lock_seconds=120.0, scan_interval=0.0)
        self.assertIsNotNone(lock)
        self.assertTrue(api.note_release_blocked(
            HOST, owner="scan:test", reason=reason, source="governance"))
        alerts = host_release.alerts(self.cfg, self.db, time.time(),
                                     orchestrators=["mesh-design"])
        found = [alert for alert in alerts if alert["type"] == ALERT]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["host"], HOST)
        self.assertEqual(found[0]["orchestrators"], ["mesh-design"])
        self.assertIn("gouv", found[0]["detail"])
        self.assertIn("--force", found[0]["detail"])


if __name__ == "__main__":
    unittest.main()

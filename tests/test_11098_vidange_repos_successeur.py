# SPDX-License-Identifier: AGPL-3.0-only
"""#11098 : au repos complet, un candidat réveillable suffit comme successeur
d'un rôle de gouvernance élu.

Constat : la garde #10935 exige un candidat `ready` ailleurs, ce qui refuse
la vidange du dernier hôte burst portant un rôle élu même au repos complet
(aucun lot prêt, aucun tour ni job en cours) et empêche le « hub seul »
(#8026). Attendu : au repos, un candidat sur un hôte burst arrêté ou
idle-drained avec un `lifecycle_hook` de réveil actif est accepté ; le bail
est libéré (époque incrémentée) et le réveil #8028 reprend au premier
courrier ou lot. Hors repos, la garde #10935 reste inchangée ; toute lecture
illisible (élection, repos, hook) refuse comme avant.

Témoins : repos + candidat réveillable avec preuve positive d'arrêt ⇒ vidange
permise ; activité ⇒ refus ; aucun hook ⇒ refus ; télémetrie absente ou périmée
sans preuve d'arrêt soldée ⇒ doute et refus (le hook seul ne prouve qu'une
configuration, pas l'arrêt ni le réveil effectif).
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import election, host_idle, host_lifecycle, host_release, registry, storage

from .support import PgTestCase

HOST = "vm-rest"
OTHER = "vm-sleep"
NOW = 1_800_000_000.0


def card(name, *, capacity="burst", hook=None, intermittent=False,
         max_agents=None, runs_interface=None):
    data = {"capacity": capacity}
    if max_agents is not None:
        data["policy"] = {"max_agents": max_agents}
    return NS(
        title=name,
        policy=NS(lifecycle_hook=hook, intermittent=intermittent,
                  max_agents=max_agents, runs_interface=runs_interface),
        fiche=NS(data=data))


def canon(*cards):
    return NS(hosts=list(cards))


def cfg_for(hooks):
    return NS(host="hub", lifecycle_hooks=dict(hooks), resource_interval=60,
              idle_after_s=60)


def status_for(*, declared=True, admitted=True):
    return {
        "holder": HOST, "stopped": False, "epoch": 7,
        "candidates": [
            {"host": HOST, "ready": True, "diagnostic": "",
             "declared": True, "admitted": True},
            {"host": OTHER, "ready": False,
             "diagnostic": "no standing (host silent)",
             "declared": declared, "admitted": admitted},
        ],
    }


class GovernanceRestUnitTest(unittest.TestCase):
    def blocker(self, *, cfg, canons, rest=None, controls=None, readings=None,
                listing=None, holds=None, status=None, stopped=()):
        db = mock.Mock()

        def stop_proof(cfg, db, host, *, canons=None):
            return "burst idle-drained: proof" if host in stopped else None

        with mock.patch.object(election, "governance_names",
                               return_value=["gouv"]), \
                mock.patch.object(election, "status",
                                  return_value=status or status_for()), \
                mock.patch.object(host_release, "_mesh_rest_blocker",
                                  return_value=rest), \
                mock.patch.object(host_release, "staging_off_reason",
                                  side_effect=stop_proof):
            return host_release.governance_drain_blocker(
                db, HOST, cfg=cfg, canons=canons, listing=listing or [],
                controls=controls or {}, readings=readings or {},
                holds=holds or {}, now=NOW)

    STOPPED = {"mode": "draining", "claims_open": False,
               "release_state": "idle-drained"}

    def test_rest_with_proven_stopped_wakeable_candidate_allows_the_drain(self):
        for readings in ({}, {OTHER: {"sampled_ts": NOW - 9999}}):
            reason = self.blocker(
                cfg=cfg_for({OTHER: "hook"}),
                canons=[canon(card(HOST), card(OTHER))],
                controls={OTHER: self.STOPPED},
                readings=readings, stopped={OTHER})
            self.assertIsNone(reason)

    def test_rest_with_hook_but_no_settled_stop_proof_refuses(self):
        # The hook only proves a configuration: absent or stale telemetry
        # without the settled stop proof (`staging_off_reason`) is doubt.
        for readings in ({}, {OTHER: {"sampled_ts": NOW - 9999}},
                         {OTHER: {"sampled_ts": NOW, "turns_in_progress": 0}}):
            for controls in ({}, {OTHER: self.STOPPED}):
                reason = self.blocker(
                    cfg=cfg_for({OTHER: "hook"}),
                    canons=[canon(card(HOST), card(OTHER))],
                    controls=controls, readings=readings)
                self.assertIsNotNone(reason)
                self.assertTrue(reason.startswith(
                    host_release.GOVERNANCE_BLOCKED_PREFIX))
                self.assertIn("no wakeable candidate", reason)
                self.assertIn(OTHER, reason)

    def test_a_running_or_partitioned_hook_host_is_not_a_successor(self):
        # Fresh telemetry means the host is awake; even a stale-looking host
        # with no positive proof must not be taken for a stopped successor.
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: {"mode": "returning", "claims_open": True}},
            readings={OTHER: {"sampled_ts": NOW - 9999}},
            stopped=())
        self.assertIsNotNone(reason)
        self.assertIn("no wakeable candidate", reason)

    def test_rest_without_a_lifecycle_hook_refuses(self):
        reason = self.blocker(
            cfg=cfg_for({}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: self.STOPPED}, stopped={OTHER})
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(host_release.GOVERNANCE_BLOCKED_PREFIX))
        self.assertIn("no wakeable candidate", reason)
        self.assertIn(OTHER, reason)

    def test_candidate_can_be_woken_on_a_live_host_with_an_active_hook(self):
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: {"mode": "available", "claims_open": True}},
            readings={OTHER: {"sampled_ts": NOW, "turns_in_progress": 0}},
            stopped={OTHER})
        self.assertIsNotNone(reason)
        self.assertIn("no wakeable candidate", reason)

    def test_candidate_must_be_declared_and_admitted(self):
        for kwargs in ({"declared": False}, {"admitted": False}):
            reason = self.blocker(
                cfg=cfg_for({OTHER: "hook"}),
                canons=[canon(card(HOST), card(OTHER))],
                controls={OTHER: self.STOPPED}, stopped={OTHER},
                status=status_for(**kwargs))
            self.assertIsNotNone(reason)

    def test_candidate_must_be_burst(self):
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER, capacity="baseline"))],
            controls={OTHER: self.STOPPED}, stopped={OTHER})
        self.assertIsNotNone(reason)
        self.assertIn("no wakeable candidate", reason)

    def test_activity_keeps_the_ready_successor_guard(self):
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: self.STOPPED}, stopped={OTHER},
            rest="mesh not at rest: host vm-rest is busy")
        self.assertIsNotNone(reason)
        self.assertIn("mesh not at rest", reason)

    def test_unreadable_rest_is_doubt_and_refuses(self):
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: self.STOPPED}, stopped={OTHER},
            rest="rest unreadable: host readings unreadable")
        self.assertIsNotNone(reason)
        self.assertIn("rest unreadable", reason)

    def test_a_held_candidate_is_not_a_wakeable_successor(self):
        reason = self.blocker(
            cfg=cfg_for({OTHER: "hook"}),
            canons=[canon(card(HOST), card(OTHER))],
            controls={OTHER: self.STOPPED}, stopped={OTHER},
            holds={OTHER: {"reason": "maintenance"}})
        self.assertIsNotNone(reason)


class MeshRestUnitTest(unittest.TestCase):
    def rest(self, *, readings, snapshot, startable=(), controls=None,
             canons=(), listing=(), stopped=()):
        db = mock.Mock()

        def stop_proof(cfg, db, host, *, canons=None):
            return "burst idle-drained: proof" if host in stopped else None

        with mock.patch.object(host_idle, "view_startable",
                               return_value=lambda: startable), \
                mock.patch.object(host_release, "staging_off_reason",
                                  side_effect=stop_proof), \
                mock.patch.object(host_idle, "snapshot", **snapshot):
            return host_release._mesh_rest_blocker(
                cfg_for({}), db, list(canons), listing=list(listing),
                readings=readings, controls=controls or {}, now=NOW)

    def test_idle_projection_and_empty_ready_lots_is_rest(self):
        reading = {"sampled_ts": NOW, "turns_in_progress": 0}
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host config)")
        self.assertIsNone(self.rest(
            readings={HOST: reading},
            snapshot={"return_value": {HOST: footprint}}))

    def test_a_ready_lot_is_activity(self):
        reason = self.rest(
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
            snapshot={"return_value": {}},
            startable=[{"id": 42}])
        self.assertIsNotNone(reason)
        self.assertIn("ready lot", reason)

    def test_a_busy_host_is_not_rest(self):
        reading = {"sampled_ts": NOW, "turns_in_progress": 0}
        footprint = dict(state="busy", capacity="burst", unknown=[], runs=0)
        reason = self.rest(
            readings={HOST: reading},
            snapshot={"return_value": {HOST: footprint}})
        self.assertIsNotNone(reason)
        self.assertIn("not at rest", reason)

    def test_unknown_declared_runs_on_a_burst_host_is_doubt(self):
        reading = {"sampled_ts": NOW, "turns_in_progress": 0}
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=None,
                         runs_source="aucune interface de déclaration")
        reason = self.rest(
            readings={HOST: reading},
            snapshot={"return_value": {HOST: footprint}})
        self.assertIsNotNone(reason)
        self.assertIn("runs unknown", reason)

    def test_unreadable_projection_is_doubt(self):
        reading = {"sampled_ts": NOW, "turns_in_progress": 0}
        reason = self.rest(
            readings={HOST: reading},
            snapshot={"side_effect": RuntimeError("boom")})
        self.assertIsNotNone(reason)
        self.assertIn("rest unreadable", reason)
        self.assertIn("boom", reason)

    def test_a_host_without_any_fresh_reading_is_doubt(self):
        reason = self.rest(
            readings={HOST: {"sampled_ts": NOW - 9999, "turns_in_progress": 0}},
            snapshot={"return_value": {}})
        self.assertIsNotNone(reason)
        self.assertIn("no fresh reading", reason)

    def test_a_capacity_none_host_without_reading_is_dormant(self):
        # ameesh-tests has no reading, no control row and max_agents: 0.
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        self.assertIsNone(self.rest(
            canons=[canon(card(HOST),
                          card("vm-tests", max_agents=0, runs_interface="none"))],
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
            snapshot={"return_value": {HOST: footprint}}))

    def test_an_intermittent_lost_host_without_reading_is_dormant(self):
        # pc-smichea, owner workstation off: intermittent and mode lost.
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        self.assertIsNone(self.rest(
            canons=[canon(card(HOST), card("pc", intermittent=True))],
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
            controls={"pc": {"mode": "lost", "claims_open": True}},
            snapshot={"return_value": {HOST: footprint}}))

    def test_a_non_intermittent_lost_host_is_doubt(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        reason = self.rest(
            canons=[canon(card(HOST), card("vm-lost"))],
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
            controls={"vm-lost": {"mode": "lost", "claims_open": False}},
            snapshot={"return_value": {HOST: footprint}})
        self.assertIsNotNone(reason)
        self.assertIn("vm-lost is lost", reason)

    def test_an_active_agent_on_a_dormant_host_refuses_rest(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        for listing in (
                [{"name": "a1", "host": "pc", "status": "running",
                  "lease_live": False}],
                [{"name": "a1", "host": "pc", "status": "idle",
                  "lease_live": True, "session_lot_state": "build"}]):
            reason = self.rest(
                canons=[canon(card(HOST), card("pc", intermittent=True))],
                readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
                controls={"pc": {"mode": "lost", "claims_open": True}},
                listing=listing,
                snapshot={"return_value": {HOST: footprint}})
            self.assertIsNotNone(reason)
            self.assertIn("active agent", reason)
            self.assertIn("pc", reason)

    def test_a_proven_stopped_burst_host_is_dormant(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        for card_spec in (card("vm-sleep", hook="hook"), card("vm-sleep")):
            self.assertIsNone(self.rest(
                canons=[canon(card(HOST), card_spec)],
                readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
                stopped={"vm-sleep"},
                snapshot={"return_value": {HOST: footprint}}))

    def test_a_burst_host_with_hook_but_no_stop_proof_is_doubt(self):
        # The hook proves a configuration, not that a silent/partitioned host
        # is stopped: absent or stale telemetry without the settled stop proof
        # refuses rest.
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        for reading in (None, {"sampled_ts": NOW - 9999,
                               "turns_in_progress": 0}):
            readings = {HOST: {"sampled_ts": NOW, "turns_in_progress": 0}}
            if reading is not None:
                readings["vm-sleep"] = reading
            for control in ({}, {"vm-sleep": {"mode": "draining",
                                               "claims_open": False,
                                               "release_state": "idle-drained"}}):
                reason = self.rest(
                    canons=[canon(card(HOST),
                                  card("vm-sleep", hook="hook"))],
                    readings=readings, controls=control,
                    snapshot={"return_value": {HOST: footprint}})
                self.assertIsNotNone(reason)
                self.assertIn("vm-sleep", reason)
                if control:
                    self.assertIn("not at rest", reason)
                    self.assertIn("draining", reason)
                else:
                    self.assertIn("rest unreadable", reason)
                    self.assertIn("no fresh reading", reason)

    def test_an_intermittent_host_without_lost_control_is_doubt(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        for control in ({}, {"pc": {"mode": "available",
                                    "claims_open": True}}):
            reason = self.rest(
                canons=[canon(card(HOST), card("pc", intermittent=True))],
                readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
                controls=control,
                snapshot={"return_value": {HOST: footprint}})
            self.assertIsNotNone(reason)
            self.assertIn("no fresh reading", reason)
            self.assertIn("pc", reason)

    def test_a_draining_host_without_idle_drained_proof_is_not_at_rest(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        reason = self.rest(
            canons=[canon(card(HOST), card("vm-sleep", hook="hook"))],
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0}},
            controls={"vm-sleep": {"mode": "draining", "claims_open": False,
                                   "release_state": "draining"}},
            snapshot={"return_value": {HOST: footprint}})
        self.assertIsNotNone(reason)
        self.assertIn("not at rest", reason)
        self.assertIn("draining", reason)

    def test_a_fresh_idle_drained_host_with_activity_refuses_rest(self):
        footprint = dict(state="idle-drained", capacity="burst", unknown=[],
                         active_turns=1, leases=0)
        reason = self.rest(
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 1}},
            controls={HOST: {"mode": "draining", "claims_open": False,
                             "release_state": "idle-drained"}},
            snapshot={"return_value": {HOST: footprint}})
        self.assertIsNotNone(reason)
        self.assertIn("idle-drained with activity", reason)

    def test_a_fresh_busy_host_is_not_rest_even_if_intermittent(self):
        footprint = dict(state="idle", capacity="burst", unknown=[], runs=0,
                         runs_source="runs_interface: none (Host card)")
        reason = self.rest(
            canons=[canon(card(HOST), card("pc", intermittent=True))],
            readings={HOST: {"sampled_ts": NOW, "turns_in_progress": 0},
                      "pc": {"sampled_ts": NOW, "turns_in_progress": 1}},
            snapshot={"return_value": {HOST: footprint,
                                       "pc": dict(footprint, state="busy")}})
        self.assertIsNotNone(reason)
        self.assertIn("not at rest", reason)
        self.assertIn("pc", reason)

    def test_unreadable_canon_is_doubt(self):
        db = mock.Mock()
        with mock.patch.object(host_idle, "view_startable",
                               return_value=lambda: []):
            reason = host_release._mesh_rest_blocker(
                cfg_for({}), db, None, listing=[], readings={}, controls={},
                now=NOW)
        self.assertIsNotNone(reason)
        self.assertIn("canon unavailable", reason)


class GovernanceRestDrainPgTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute(
            "TRUNCATE host_lifecycle, host_release_locks, host_resources,"
            " host_holds, role_handover, vm_adapter_requests,"
            " vm_adapter_observations CASCADE")
        self.cfg = dataclasses.replace(
            self.cfg, lifecycle_hooks={OTHER: "hook"},
            runs_interfaces={HOST: "none"}, idle_after_s=60,
            resource_interval=60)

    def sleeping_candidate(self, *, settled=True):
        self.db.execute(
            "INSERT INTO host_lifecycle(host,mode,actor,claims_open,"
            "release_state,hook_state) VALUES (%s,'draining','tester',false,"
            "'idle-drained','idle-drained')", (OTHER,))
        if settled:
            control = storage.of(self.db).host_lifecycle.get(OTHER)
            self.db.execute(
                "INSERT INTO vm_adapter_requests(host,generation,release_epoch,"
                "state,status,result,created_at,updated_at) VALUES "
                "(%s,%s,%s,'idle-drained','done','stopped',"
                "clock_timestamp(),clock_timestamp())",
                (OTHER, control["generation"], control["release_epoch"]))

    def add_elected(self, *, epoch=3):
        registry.upsert(self.db, "gouv-rest", harness="claude", host=HOST,
                        cwd=self.tmp, mode="execute")
        self.db.execute(
            "UPDATE agent_registry SET releve='election',"
            " candidats=ARRAY[%s,%s], status='idle', lease_owner=%s,"
            " lease_expires_at=now() + interval '10 minutes', lease_epoch=%s,"
            " status_since=now() - interval '1 hour',"
            " updated_at=now() - interval '1 hour' WHERE name='gouv-rest'",
            (HOST, OTHER, "runner-" + HOST, epoch))
        self.db.execute(
            "INSERT INTO agent_candidates(name, host, canon, cwd, placement_ok,"
            " placement_diagnostic, placement_ref, placement_profile, updated_at)"
            " SELECT 'gouv-rest', %s, '', %s, true, '',"
            " 'canon:placements/test@abc',"
            " ameesh_placement_profile(%s, 'claude', NULL, NULL, NULL), now()"
            " ON CONFLICT (name, host) DO UPDATE SET placement_ok=true,"
            " placement_diagnostic='', updated_at=now()", (OTHER, self.tmp, OTHER))
        return epoch

    def idle_host_reading(self, *, turns=0):
        hosts = storage.of(self.db).hosts
        reading = dict(
            host=HOST, turns_in_progress=turns, cpu_count=8,
            mem_total_bytes=16 * 1024 ** 3,
            mem_available_bytes=12 * 1024 ** 3,
            app_cpu=0.1, load1=0.1,
            cgroup={"container": False, "limits_readable": True})
        hosts.record(reading)
        self.db.execute(
            "UPDATE host_resources SET sampled_at = now() - interval '120 seconds'"
            " WHERE host=%s", (HOST,))
        hosts.record(reading)

    def test_drain_allowed_at_rest_with_wakeable_candidate_and_lease_released(self):
        self.sleeping_candidate()
        self.add_elected(epoch=3)
        self.idle_host_reading()
        self.assertIsNone(host_release.governance_drain_blocker(
            self.db, HOST, cfg=self.cfg, canons=[], listing=[],
            controls=None, now=time.time()))
        row = host_lifecycle.drain(self.cfg, self.db, HOST, duration=7200,
                                   actor="human:test")
        self.assertEqual(row["mode"], "draining")
        agent = self.db.query(
            "SELECT lease_owner, lease_epoch FROM agent_registry"
            " WHERE name='gouv-rest'")[0]
        self.assertIsNone(agent["lease_owner"])
        self.assertEqual(agent["lease_epoch"], 4)

    def test_drain_refused_when_activity_is_in_progress(self):
        self.sleeping_candidate()
        self.add_elected()
        self.idle_host_reading(turns=1)
        reason = host_release.governance_drain_blocker(
            self.db, HOST, cfg=self.cfg, canons=[], listing=[],
            controls=None, now=time.time())
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(host_release.GOVERNANCE_BLOCKED_PREFIX))
        self.assertIn("host", reason)
        with self.assertRaises(ValueError) as caught:
            host_lifecycle.drain(self.cfg, self.db, HOST, duration=7200,
                                 actor="human:test")
        self.assertIn("drain refused", str(caught.exception))
        agent = self.db.query(
            "SELECT lease_owner, lease_epoch FROM agent_registry"
            " WHERE name='gouv-rest'")[0]
        self.assertEqual(agent["lease_owner"], "runner-" + HOST)
        self.assertEqual(agent["lease_epoch"], 3)

    def test_drain_refused_at_rest_without_any_hook(self):
        self.sleeping_candidate()
        self.add_elected()
        self.idle_host_reading()
        cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        reason = host_release.governance_drain_blocker(
            self.db, HOST, cfg=cfg, canons=[], listing=[], controls=None,
            now=time.time())
        self.assertIsNotNone(reason)
        self.assertIn("no wakeable candidate", reason)
        with self.assertRaises(ValueError):
            host_lifecycle.drain(cfg, self.db, HOST, duration=7200,
                                 actor="human:test")

    def test_drain_refused_at_rest_with_hook_but_no_settled_stop_proof(self):
        # `idle-drained` control and active hook are not enough: without the
        # settled stop request proof the candidate is doubt, not a successor.
        self.sleeping_candidate(settled=False)
        self.add_elected()
        self.idle_host_reading()
        reason = host_release.governance_drain_blocker(
            self.db, HOST, cfg=self.cfg, canons=[], listing=[], controls=None,
            now=time.time())
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(
            host_release.GOVERNANCE_BLOCKED_PREFIX))
        self.assertIn(OTHER, reason)
        with self.assertRaises(ValueError):
            host_lifecycle.drain(self.cfg, self.db, HOST, duration=7200,
                                 actor="human:test")

    def test_auto_drain_due_at_rest_with_wakeable_candidate(self):
        self.sleeping_candidate()
        self.add_elected()
        self.idle_host_reading()
        now = time.time()
        footprint = dict(state="idle", capacity="burst", baseline_guard=False,
                         unknown=[], runs=0,
                         runs_source="runs_interface: none",
                         idle_since=now - 900, idle_after_s=60)
        listing = storage.of(self.db).operations.listing()
        cfg = dataclasses.replace(
            self.cfg, lifecycle_hooks={HOST: "hook", OTHER: "hook"})
        with mock.patch.object(host_release, "_fresh_reading",
                               return_value={"sampled_ts": now}), \
                mock.patch.object(host_release.host_idle, "snapshot",
                                  return_value={HOST: footprint}):
            self.assertTrue(host_release._auto_drain_due(
                cfg, self.db, [], HOST, hook="hook", control=None,
                listing=listing, holds={}, now=now))
            self.assertFalse(host_release._auto_drain_due(
                dataclasses.replace(cfg, lifecycle_hooks={}), self.db, [],
                HOST, hook="hook", control=None, listing=listing, holds={},
                now=now))


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10501 : rattraper au reveil une VM burst reportee (idle-drained).

Une VM d'agents `burst` reportee dans l'attestation active au commit cible
(arret solde pendant une release) revient sur un runtime en retard. Le module
`staging_wake` porte la demande durable (`staging.wake`), l'adaptateur VM la
cree au retour de l'hote et garde ses prises fermees tant qu'elle n'est pas
`done`, l'executeur de staging la joue (`staging.sh --reveil`) et complete
l'attestation partagee avec la preuve du journal.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from tests.support import PgTestCase
from tests.test_5925_vm_adapter import TARGET, policy
from ameesh import (
    canon, host_release, release_cutoff, staging_wake, storage, vm_adapter as vm,
)
from ameesh.storage.postgres.vm_adapter import Queue

SHA = "a" * 40
OTHER = "b" * 40
HOST = "burst"
REASON = host_release.STAGING_OFF_MARKER + ": stop request done"


def topology(host=HOST, burst=True):
    return canon.StagingTopology(
        hosts=(host,), agents=(host,),
        burst=frozenset({host}) if burst else frozenset())


def base_attestation(sha=SHA, *, host=HOST, reported=True, reason=REASON):
    if reported:
        return {
            "schema": "ameesh-staging-actif/1",
            "cle": sha[:12] + "-0hotes-1reporte",
            "date": "2026-12-14T10:00:00Z",
            "sha": sha,
            "sha_court": sha[:9],
            "hotes": {},
            "reportes": {host: {"raison": reason}},
            "non_concluants": {},
            "sans_objet": {},
        }
    return {
        "schema": "ameesh-staging-actif/1",
        "cle": sha[:12] + "-1hotes",
        "date": "2026-12-14T10:00:00Z",
        "sha": sha,
        "sha_court": sha[:9],
        "hotes": {host: {"actif": sha, "etapes": {"installer": "ok"}}},
        "reportes": {},
        "non_concluants": {},
        "sans_objet": {},
    }


def partial_attestation(sha=SHA, *, host=HOST, reason=REASON,
                        non_attestes=None, reveilles=None, hosts=None):
    """Preuve partielle #10564 : `host` reporte en reveil non verifie."""
    reveilles = [host] if reveilles is None else list(reveilles)
    return {
        "schema": "ameesh-staging-actif/1",
        "cle": sha[:12] + "-0hotes-1reporte-partiel",
        "date": "2026-12-14T10:00:00Z",
        "sha": sha,
        "sha_court": sha[:9],
        "hotes": dict(hosts or {}),
        "reportes": {h: {"raison": reason} for h in reveilles},
        "non_concluants": {},
        "sans_objet": {},
        "partiel": True,
        "non_attestes": dict(non_attestes or {}),
        "reveilles": reveilles,
    }


def proof_rows(sha=SHA, host=HOST):
    return [
        {"ts": "2026-12-14T11:00:00Z", "hote": host, "etape": "installer",
         "verdict": "ok", "sha": sha},
        {"ts": "2026-12-14T11:00:01Z", "hote": host, "etape": "redemarrer",
         "verdict": "ok", "sha": sha},
        {"ts": "2026-12-14T11:00:02Z", "hote": host, "etape": "controler",
         "verdict": "ok", "sha": sha},
        {"ts": "2026-12-14T11:00:03Z", "hote": host, "etape": "sante",
         "verdict": "non-concluant", "sha": sha,
         "detail": json.dumps({
             "hote": host, "sha": sha, "verdict": "non-concluant",
             "pourquoi": "plateforme de sonde indisponible"})},
        {"ts": "2026-12-14T11:00:04Z", "hote": host, "etape": "actif",
         "verdict": "ok", "sha": sha, "detail": sha},
    ]


class StagingWakeTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.host = "ag-" + self._testMethodName[:16]

    def seed_attestation(self, data):
        return int(storage.of(self.db).events.record(
            release_cutoff.STAGING_EVENT, "staging:" + data["sha"],
            "ameesh", data))

    def write_journal(self, rows):
        path = os.path.join(self.tmp, "reveil.jsonl")
        with open(path, "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        return path

    def test_current_target_reads_reported_burst_only(self):
        event_id = self.seed_attestation(base_attestation(host=self.host))
        target = staging_wake.current_target(self.db, self.host,
                                            topology=topology(self.host))
        self.assertIsNotNone(target)
        self.assertEqual(target["sha"], SHA)
        self.assertEqual(target["event_id"], event_id)
        self.assertTrue(target["raison"].startswith(
            host_release.STAGING_OFF_MARKER))
        # Hote actif dans une attestation plus recente : plus rien a reveiller.
        newer = self.seed_attestation(
            base_attestation(host=self.host, reported=False))
        self.assertIsNotNone(newer)
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host)))

    def test_current_target_none_for_other_reason_or_topology(self):
        self.seed_attestation(base_attestation(host=self.host, reason="indisponible"))
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host)))
        self.seed_attestation(base_attestation(host=self.host))
        # Topologie vide ou hote non burst : aucun reveil.
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=canon.StagingTopology()))
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host, burst=False)))
        self.assertIsNone(staging_wake.current_target(
            self.db, "autre-hote", topology=topology(self.host)))

    def test_ensure_request_is_idempotent_and_terminal(self):
        target = {"sha": SHA, "raison": REASON}
        with mock.patch.object(staging_wake, "release_busy",
                               return_value="release in progress"):
            busy = staging_wake.ensure_request(
                self.db, self.cfg, self.host, target, now=1000.0)
        self.assertEqual(busy["state"], "busy")
        self.assertIsNone(staging_wake.latest(self.db, self.host))
        first = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, runtime_commit=OTHER, now=1000.0)
        self.assertEqual(first["state"], "requested")
        wake = first["wake"]
        self.assertEqual(wake["state"], "pending")
        self.assertEqual(wake["runtime_commit"], OTHER)
        self.assertEqual(
            [row["host"] for row in staging_wake.pending_requests(self.db)],
            [self.host])
        again = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=1001.0)
        self.assertEqual(again["state"], "pending")
        self.assertEqual(again["wake"]["request"], wake["request"])
        # running perime : failed terminal, plus jamais de nouvelle demande.
        staging_wake.update(self.db, self.host, wake, state="running", now=1002.0,
                            started=1002.0, deadline=1010.0)
        stale = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=1020.0)
        self.assertEqual(stale["state"], "failed")
        self.assertEqual(staging_wake.latest(self.db, self.host)["state"], "failed")
        self.assertEqual(staging_wake.pending_requests(self.db), [])
        terminal = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=1030.0)
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(staging_wake.latest(self.db, self.host)["request"],
                         wake["request"])
        done = staging_wake.update(
            self.db, self.host, terminal["wake"], state="done", now=1040.0)
        self.assertEqual(done["state"], "done")
        self.assertEqual(staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=1041.0)["state"], "done")

    def test_partial_target_allows_catch_up_then_promotes_to_complete(self):
        """#10564 : un reveil non verifie est reporte dans une preuve partielle
        lue par current_target ; la preuve du reveil la complete en preuve
        complete valide."""
        self.seed_attestation(partial_attestation(host=self.host))
        target = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertIsNotNone(target)
        self.assertTrue(target["attestation"].get("partiel"))
        self.assertEqual(target["sha"], SHA)
        proof = staging_wake.read_proof(
            self.write_journal(proof_rows(host=self.host)), self.host, SHA)
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            merged, event_id = staging_wake.complete_attestation(
                self.db, target, self.host, proof,
                topology=topology(self.host), now=1765700000.0)
        self.assertIsInstance(event_id, int)
        self.assertTrue(release_cutoff._attestation_valid(
            merged, SHA, topology(self.host)))
        self.assertNotIn("partiel", merged)
        self.assertNotIn("reveilles", merged)
        self.assertEqual(merged["hotes"][self.host]["actif"], SHA)
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host)))
        self.assertTrue(not release_cutoff._attestation_valid(
            partial_attestation(host=self.host), SHA, topology(self.host)))

    def test_partial_with_other_non_attested_stays_partial_after_wake(self):
        """#10564 : un autre hote non atteste maintient la preuve partielle."""
        hosts = (self.host, "autre", "ko")
        topo = canon.StagingTopology(
            hosts=hosts, agents=hosts,
            burst=frozenset({self.host}))
        base = partial_attestation(
            host=self.host,
            hosts={"autre": {"actif": SHA, "etapes": {"installer": "ok"}}},
            non_attestes={"ko": {"raison": "sante ko", "etat": "ko"}})
        self.seed_attestation(base)
        target = staging_wake.current_target(
            self.db, self.host, topology=topo)
        self.assertIsNotNone(target)
        proof = staging_wake.read_proof(
            self.write_journal(proof_rows(host=self.host)), self.host, SHA)
        merged = staging_wake.merge_attestation(
            target, self.host, proof, topology=topo, now=1765700000.0)
        self.assertTrue(merged.get("partiel"))
        self.assertTrue(release_cutoff.partial_attestation_valid(
            merged, SHA, topo))
        self.assertFalse(release_cutoff._attestation_valid(merged, SHA, topo))
        self.assertEqual(merged["reveilles"], [])
        self.assertIn("ko", merged["non_attestes"])

    def test_same_sha_new_partial_rearms_terminal_wake(self):
        """#10564 B (ameesh-cx2) : un wake done/failed d'une preuve du meme
        commit ne couvre pas une nouvelle partielle qui reporte encore l'hote ;
        la nouvelle preuve rearre une demande dediee."""
        premier = self.seed_attestation(partial_attestation(host=self.host))
        target = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertEqual(target["event_id"], premier)
        cree = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=100.0)
        self.assertEqual(cree["state"], "requested")
        self.assertEqual(cree["wake"]["proof_event"], premier)
        done = staging_wake.update(
            self.db, self.host, cree["wake"], state="done", now=101.0,
            outcome="descendant")
        self.assertEqual(staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=102.0)["state"], "done")
        seconde = self.seed_attestation(
            dict(partial_attestation(host=self.host),
                 date="2026-12-14T10:05:00Z"))
        self.assertNotEqual(seconde, premier)
        target2 = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertEqual(target2["event_id"], seconde)
        rearme = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target2, now=103.0)
        self.assertEqual(rearme["state"], "requested")
        self.assertNotEqual(rearme["wake"]["request"], done["request"])
        self.assertEqual(rearme["wake"]["proof_event"], seconde)
        self.assertEqual(staging_wake.latest(self.db, self.host)["state"],
                         "pending")
        echec = staging_wake.update(
            self.db, self.host, rearme["wake"], state="failed", now=104.0,
            outcome="failed")
        self.assertEqual(staging_wake.ensure_request(
            self.db, self.cfg, self.host, target2, now=105.0)["state"], "failed")
        troisieme = self.seed_attestation(
            dict(partial_attestation(host=self.host),
                 date="2026-12-14T10:10:00Z"))
        target3 = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertEqual(target3["event_id"], troisieme)
        encore = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target3, now=106.0)
        self.assertEqual(encore["state"], "requested")
        self.assertEqual(encore["wake"]["proof_event"], troisieme)
        self.assertNotEqual(encore["wake"]["request"], echec["request"])
        staging_wake.update(
            self.db, self.host, encore["wake"], state="done", now=107.0)

    def test_demander_reveils_allow_busy_creates_catch_up(self):
        """#10564 : apres l'attestation partielle, actif.py cree la demande de
        reveil meme pendant la sequence qui se ferme (allow_busy) et identifie
        la preuve par son evenement partage."""
        import importlib.util
        from pathlib import Path
        att = dict(partial_attestation(host=self.host), evenement_id=4242)
        module_path = (Path(__file__).resolve().parents[1]
                       / "deploy/mise-a-jour/actif.py")
        spec = importlib.util.spec_from_file_location("actif_10564", module_path)
        actif = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(actif)
        with mock.patch.object(staging_wake, "release_busy",
                               return_value="staging sequence active"):
            busy = staging_wake.ensure_request(
                self.db, self.cfg, self.host, {"sha": SHA, "raison": REASON},
                now=1000.0)
            self.assertEqual(busy["state"], "busy")
            self.assertIsNone(staging_wake.latest(self.db, self.host))
            resultats = actif.demander_reveils(
                att, conn=self.db, cfg=self.cfg)
        self.assertEqual([r["state"] for r in resultats], ["requested"])
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "pending")
        self.assertEqual(wake["sha"], SHA)
        self.assertEqual([r["host"] for r in staging_wake.pending_requests(self.db)],
                         [self.host])
        self.assertEqual(wake["proof_event"], 4242)
        staging_wake.update(self.db, self.host, wake, state="done", now=1001.0)

    def test_read_proof_accepts_non_concluant_and_rejects_bad_trace(self):
        path = self.write_journal(proof_rows(host=self.host))
        proof = staging_wake.read_proof(path, self.host, SHA)
        self.assertEqual(proof["actif"], SHA)
        self.assertEqual(proof["etapes"]["sante"], "non-concluant")
        self.assertIn("sonde non concluante", proof["non_concluant"])
        for label, mutate in (
                ("sans actif", lambda rows: rows[:-1]),
                ("actif autre commit", lambda rows: rows[:-1] + [dict(
                    rows[-1], detail=OTHER)]),
                ("trace d'un autre commit", lambda rows: rows[1:]),
                ("retour dans un reveil", lambda rows: rows + [{
                    "ts": "2026-12-14T11:00:05Z", "hote": self.host,
                    "etape": "retour", "verdict": "ok", "sha": SHA}]),
                ("sante ko", lambda rows: [
                    dict(row, verdict="ko") if row["etape"] == "sante"
                    else row for row in rows]),
                ("etape posterieure", lambda rows: rows + [{
                    "ts": "2026-12-14T11:00:05Z", "hote": self.host,
                    "etape": "controler", "verdict": "ok", "sha": SHA}])):
            with self.subTest(label):
                rows = mutate(proof_rows(host=self.host))
                with self.assertRaises(staging_wake.WakeProofError):
                    staging_wake.read_proof(
                        self.write_journal(rows), self.host, SHA)
        with self.assertRaises(staging_wake.WakeProofError):
            staging_wake.read_proof(path, self.host, OTHER)

    def test_complete_attestation_merges_proof_and_clears_report(self):
        self.seed_attestation(base_attestation(host=self.host))
        target = staging_wake.current_target(self.db, self.host,
                                            topology=topology(self.host))
        proof = staging_wake.read_proof(
            self.write_journal(proof_rows(host=self.host)), self.host, SHA)
        local_path = os.path.join(
            self.tmp, ".local", "state", "ameesh", "mise-a-jour",
            "actif-%s.json" % SHA[:12])
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            merged, event_id = staging_wake.complete_attestation(
                self.db, target, self.host, proof, topology=topology(self.host),
                now=1765700000.0)
            with open(local_path, encoding="utf-8") as stream:
                local = json.load(stream)
        self.assertTrue(release_cutoff._attestation_valid(
            merged, SHA, topology(self.host)))
        self.assertEqual(merged["hotes"][self.host]["actif"], SHA)
        self.assertEqual(merged["reportes"], {})
        self.assertNotIn("evenement_id", merged)
        self.assertIsInstance(event_id, int)
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host)))
        self.assertEqual(local["evenement_id"], event_id)
        self.assertEqual(local["hotes"][self.host]["actif"], SHA)
        # L'ancienne preuve partagee n'est jamais mutee.
        self.assertEqual(
            release_cutoff.stored_attestations(self.db)[-1]["reportes"],
            {self.host: {"raison": REASON}})
        with self.assertRaises(staging_wake.WakeProofError):
            staging_wake.merge_attestation(
                target, self.host, staging_wake.active_proof(OTHER, OTHER),
                topology=topology(self.host), now=1765700000.0)


class AdapterWakeTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.db.execute("DELETE FROM host_lifecycle")
        self.host = "w-" + self._testMethodName[:16]
        self.db.execute(
            "INSERT INTO host_lifecycle(host,mode,actor,claims_open,"
            "release_state,hook_state) VALUES (%s,'draining','tester',false,"
            "'draining','draining')", (self.host,))
        self.q = Queue(self.db)
        self.cfg = replace(self.cfg, idle_after_s=1800)
        self.provider = mock.Mock()
        self.provider.state.return_value = "running"
        operations = mock.Mock()
        operations.listing.return_value = []
        operations.open_lots_activity.return_value = []
        hosts = mock.Mock()
        hosts.holds.return_value = []
        real = storage.of(self.db)
        self.store = SimpleNamespace(
            host_lifecycle=real.host_lifecycle, events=real.events,
            operations=operations, hosts=hosts)
        self.probe = mock.Mock(return_value=True)
        control = self.q.control(self.host)
        self.q.request(self.host, control["generation"], control["release_epoch"],
                       "busy")
        self.q.observe(self.host, "running", 90)
        self.db.execute(
            "UPDATE vm_adapter_observations SET "
            "on_since=clock_timestamp()-interval '2 hours'")

    def seed_attestation(self, data):
        return int(self.store.events.record(
            release_cutoff.STAGING_EVENT, "staging:" + data["sha"],
            "ameesh", data))

    def wake_event(self, state, **fields):
        data = {"schema": staging_wake.SCHEMA, "host": self.host,
                "state": state,
                "sha": SHA, "request": "wake1", "created_ts": 1.0,
                "updated_ts": 1.0}
        data.update(fields)
        return staging_wake.record(self.db, self.host, data, now=100.0)

    def tick(self, *, busy=None, topo=None):
        patches = [
            mock.patch("ameesh.vm_adapter.storage.of",
                       return_value=self.store),
            mock.patch("ameesh.vm_adapter.host_release._fresh_reading",
                       return_value={"sampled_ts": 1,
                                     "ameesh_commit": OTHER}),
            mock.patch("ameesh.release_cutoff.staging_topology_of",
                       return_value=(topology(self.host) if topo is None
                                     else topo)),
        ]
        if busy is not None:
            patches.append(mock.patch("ameesh.staging_wake.release_busy",
                                      return_value=busy))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return vm.tick_host(
            self.cfg, self.db, policy(targets={self.host: dict(TARGET)}), self.host, self.provider,
            probe=self.probe,
            evidence=lambda *a, **k: {"idle_since": k["now"] - 7200})

    def control(self):
        control = self.q.control(self.host)
        return control["mode"], control["claims_open"]

    def busy(self):
        return self.db.query(
            "SELECT * FROM vm_adapter_requests WHERE state='busy' "
            "ORDER BY generation DESC LIMIT 1")[0]

    def test_pending_wake_keeps_claims_closed_until_done(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.assertEqual(self.tick(), "probe admitted")
        self.assertEqual(self.tick(), "wake requested")
        self.assertEqual(self.tick(), "wake staging pending")
        self.assertEqual(self.control(), ("returning", False))
        self.assertEqual(self.busy()["status"], "pending")
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "pending")
        self.assertEqual(wake["sha"], SHA)
        self.assertEqual(wake["runtime_commit"], OTHER)
        staging_wake.update(self.db, self.host, wake, state="done", now=200.0,
                            outcome="attested")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.busy()["status"], "done")
        self.assertEqual(staging_wake.latest(self.db, self.host)["state"], "done")

    def test_failed_wake_returns_to_draining_with_claims_closed(self):
        event_id = self.seed_attestation(base_attestation(host=self.host))
        self.wake_event("failed", proof_event=event_id,
                        reason="reveil staging en echec")
        self.assertEqual(self.tick(), "probe admitted")
        self.assertEqual(self.tick(), "wake staging failed")
        self.assertEqual(self.control(), ("draining", False))
        self.assertEqual(self.busy()["status"], "pending")
        self.assertEqual(self.busy()["result"], "health refused")
        self.provider.action.assert_not_called()

    def test_busy_release_waits_without_writing_a_wake(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.assertEqual(self.tick(busy="release in progress"),
                         "probe admitted")
        self.assertEqual(self.tick(busy="release in progress"),
                         "release in progress; wake wait")
        self.assertEqual(self.control(), ("returning", False))
        self.assertIsNone(staging_wake.latest(self.db, self.host))
        self.assertEqual(self.busy()["status"], "pending")

    def test_host_active_in_latest_attestation_needs_no_wake(self):
        self.seed_attestation(base_attestation(host=self.host, reported=False))
        self.assertEqual(self.tick(), "probe admitted")
        self.assertEqual(self.tick(), "ready")
        self.assertIsNone(staging_wake.latest(self.db, self.host))

    def test_done_wake_of_old_proof_does_not_ready_new_partial(self):
        """#10564 B (ameesh-cx2) : un wake done d'une preuve du meme commit
        ne rend pas l'hote pret quand une nouvelle partielle le reporte
        encore ; une demande dediee est creee, les prises restent fermees."""
        premier = self.seed_attestation(partial_attestation(host=self.host))
        self.wake_event("done", proof_event=premier, outcome="descendant")
        seconde = self.seed_attestation(
            dict(partial_attestation(host=self.host),
                 date="2026-12-14T10:05:00Z"))
        self.assertNotEqual(seconde, premier)
        self.assertEqual(self.tick(), "probe admitted")
        self.assertEqual(self.tick(), "wake requested")
        self.assertEqual(self.control(), ("returning", False))
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "pending")
        self.assertNotEqual(wake["request"], "wake1")
        self.assertEqual(wake["proof_event"], seconde)
        staging_wake.update(self.db, self.host, wake, state="done", now=200.0,
                            outcome="attested")
        self.assertEqual(self.tick(), "ready")

    def test_retour_baseline_non_retenu_pendant_sequence(self):
        """#10573 : seule une VM burst peut être reportée par la séquence ;
        un retour baseline n'est pas retenu par staging_hold et aboutit."""
        from ameesh import staging_watch
        self.seed_attestation(base_attestation(host=self.host, reported=False))
        def snap(state):
            return dict(run="staging-" + self.host[:12], sha=SHA, state=state,
                        started=1.0, deadline=time.time() + 600.0, hosts={})
        staging_watch.record(self.db, snap("running"), exclusive=True)
        self.addCleanup(lambda: staging_watch.record(
            self.db, snap("completed")))
        self.assertEqual(self.tick(topo=topology(self.host, burst=False)),
                         "probe admitted")
        self.assertEqual(self.tick(topo=topology(self.host, burst=False)),
                         "ready")
        self.assertEqual(self.busy()["status"], "done")
        self.assertIsNone(staging_wake.latest(self.db, self.host))

    def test_topologie_inconnue_retient_le_retour(self):
        """#10573 : topologie vide ou illisible reste un doute : le retour
        attend la fin de la séquence comme avant."""
        from ameesh import staging_watch
        def snap(state):
            return dict(run="staging-" + self.host[:12], sha=SHA, state=state,
                        started=1.0, deadline=time.time() + 600.0, hosts={})
        staging_watch.record(self.db, snap("running"), exclusive=True)
        self.addCleanup(lambda: staging_watch.record(
            self.db, snap("completed")))
        self.assertEqual(self.tick(topo=canon.StagingTopology()),
                         "probe admitted")
        self.assertEqual(self.tick(topo=canon.StagingTopology()),
                         "staging in progress; wake wait")
        self.assertEqual(self.control(), ("returning", False))

    def test_ready_waits_for_sequence_then_reads_partial_and_requests_catch_up(self):
        """#10564 B1 (auditeur) : un retour qui atteint ready pendant la
        sequence attend (aucune prise rouverte, current_target ne lit pas
        l'attestation precedente) ; la preuve partielle publiee le reporte,
        le reveil de rattrapage est cree et consomme avant ready."""
        from ameesh import staging_watch
        def snap(state):
            return dict(run="staging-" + self.host[:12], sha=SHA, state=state,
                        started=1.0, deadline=time.time() + 600.0, hosts={})
        staging_watch.record(self.db, snap("running"), exclusive=True)
        self.assertEqual(self.tick(), "probe admitted")
        self.assertEqual(self.tick(), "staging in progress; wake wait")
        self.assertEqual(self.control(), ("returning", False))
        self.assertIsNone(staging_wake.latest(self.db, self.host))
        # La sequence publie sa preuve partielle puis ferme son journal.
        att = partial_attestation(host=self.host)
        self.seed_attestation(att)
        target = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertIsNotNone(target)
        made = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=100.0, allow_busy=True)
        self.assertEqual(made["state"], "requested")
        staging_watch.record(self.db, snap("partial"))
        self.assertEqual(self.tick(), "wake staging pending")
        self.assertEqual(self.control(), ("returning", False))
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "pending")
        self.assertEqual(wake["sha"], SHA)
        staging_wake.update(self.db, self.host, wake, state="done", now=200.0,
                            outcome="attested")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.busy()["status"], "done")


class StagingReveilShellTest(unittest.TestCase):
    """Argumentaire de `staging.sh --reveil` et journal dedie."""

    def setUp(self):
        import subprocess
        import tempfile
        from pathlib import Path
        self.subprocess = subprocess
        self.tmpdir = tempfile.TemporaryDirectory(prefix="ameesh-10501-")
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)
        # Dépôt jetable : le script résout la cible dans son arbre git
        # (`git rev-parse`), absent d'un instantané de prévalidation.
        self.repo = self.root / "repo"
        self.script = self.repo / "deploy/mise-a-jour/staging.sh"
        self.script.parent.mkdir(parents=True)
        self.script.write_text(
            (Path(__file__).resolve().parents[1]
             / "deploy/mise-a-jour/staging.sh").read_text(encoding="utf-8"),
            encoding="utf-8")
        git_env = dict(
            __import__("os").environ,
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@invalid")
        (self.repo / "marque").write_text("x\n", encoding="utf-8")
        for argv in (["init", "-q"], ["add", "."],
                     ["-c", "user.email=t@invalid", "-c", "user.name=t",
                      "commit", "-qm", "base"],
                     ["update-ref", "refs/remotes/origin/main", "HEAD"]):
            self.subprocess.run(
                ["git", "-C", str(self.repo), *argv], env=git_env,
                check=True, capture_output=True)
        self.env_file = self.root / "bascule.env"
        self.env_file.write_text(
            'HOTES_STAGING="ameesh-agents-1=root@10.77.0.3 '
            'ameesh-agents-2=root@10.77.0.4 ameesh-agents-3=root@10.77.0.5 '
            'manaty-mesh-1=root@10.77.0.1 pc-smichea=poste"\n'
            "VM=10.77.0.1\nAMEESH_CONFIG=/nonexistent.json\n",
            encoding="utf-8")

    def run_script(self, *args, extra_env=None):
        import os
        env = dict(os.environ, HOME=str(self.root),
                   BASCULE_ENV=str(self.env_file),
                   HOTE_LOCAL="ameesh-agents-1")
        for name in ("STAGING_JOURNAL", "AMEESH_SEQUENCE_DSN", "AMEESH_DSN",
                     "AGENT_MESH_DSN", "AMEESH_DATABASE_URL",
                     "AGENT_MESH_DATABASE_URL", "AMEESH_HOST", "AGENT_MESH_HOST"):
            env.pop(name, None)
        if extra_env:
            env.update(extra_env)
        return self.subprocess.run(
            ["bash", str(self.script), *args], env=env,
            capture_output=True, text=True, timeout=60)

    def test_option_guards_reject_unknown_non_agent_and_hotes(self):
        for args, message in (
                (("--reveil", "inconnu", "--a-blanc"),
                 "n'est pas dans HOTES_STAGING"),
                (("--reveil", "pc-smichea", "--a-blanc"),
                 "doit etre une VM d'agents"),
                (("--reveil", "ameesh-agents-1", "--hotes",
                  "ameesh-agents-1", "--a-blanc"),
                 "incompatible avec --hotes")):
            with self.subTest(args=args):
                done = self.run_script(*args)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(message, done.stderr)

    def test_reveil_dry_run_targets_one_host_and_uses_dedicated_journal(self):
        journal = self.root / "custom-reveil.jsonl"
        done = self.run_script(
            "--reveil", "ameesh-agents-1", "--a-blanc",
            extra_env={"STAGING_JOURNAL": str(journal)})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("plan staging : ameesh-agents-1 ;", done.stdout)
        self.assertIn("sequence partielle", done.stdout)
        self.assertNotIn("ameesh-agents-2  agents", done.stdout)
        self.assertTrue(journal.exists())
        self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        default_journal = (self.root / ".local/state/ameesh/mise-a-jour"
                           / ("staging-%s.jsonl" % time.strftime("%Y-%m-%d")))
        self.assertFalse(default_journal.exists())


class ExecutorWakeTest(PgTestCase):
    """L'executeur elu consomme la demande et complete l'attestation."""

    def setUp(self):
        super().setUp()
        from ameesh import staging_executor
        self.executor = staging_executor
        self.host = "e-" + self._testMethodName[:16]
        self.cfg = replace(self.cfg, host="executeur")
        self.options = {
            "role": "mesh-design", "candidates": ["executeur"],
            "timeout_s": 600, "repo": self.tmp,
            "script": "deploy/mise-a-jour/staging.sh",
        }
        self.lease = SimpleNamespace(owner="staging-execution:executeur:test")
        self.execution = SimpleNamespace(stop_reason=None, lost=None)

    def patch(self, target, **kw):
        item = mock.patch(target, **kw)
        started = item.start()
        self.addCleanup(item.stop)
        return started

    def patch_object(self, target, name, **kw):
        item = mock.patch.object(target, name, **kw)
        started = item.start()
        self.addCleanup(item.stop)
        return started

    def seed_attestation(self, data):
        return int(storage.of(self.db).events.record(
            release_cutoff.STAGING_EVENT, "staging:" + data["sha"],
            "ameesh", data))

    def pending_wake(self, sha=SHA):
        staging_wake.record(
            self.db, self.host,
            {"schema": staging_wake.SCHEMA, "host": self.host,
             "state": "pending", "sha": sha, "request": "wake-exec",
             "runtime_commit": OTHER, "created_ts": 1.0, "updated_ts": 1.0,
             "raison": REASON}, now=100.0)

    def common(self, *, commit=OTHER):
        self.patch("ameesh.role_run.live",
                   return_value={"held": True, "holder": "executeur"})
        self.patch_object(self.executor, "sequence_problem", return_value=None)
        self.patch_object(self.executor, "activation_problem", return_value=None)
        self.patch_object(self.executor, "fingerprints",
                          return_value=({}, None))
        self.patch("ameesh.release_cutoff.staging_topology_of",
                   return_value=topology(self.host))
        self.patch("ameesh.host_release._fresh_reading",
                   return_value={"ameesh_commit": commit})
        self.patch("ameesh.staging_executor.subprocess", new=SimpleNamespace(
            run=mock.Mock(return_value=SimpleNamespace(returncode=0)),
            TimeoutExpired=subprocess.TimeoutExpired,
            DEVNULL=subprocess.DEVNULL))

    def test_busy_release_keeps_the_wake_pending(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.pending_wake()
        self.patch("ameesh.staging_wake.release_busy",
                   return_value="release in progress")
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "waiting")
        self.assertIn("release in progress", result["reason"])
        self.assertEqual(staging_wake.latest(self.db, self.host)["state"],
                         "pending")

    def test_changed_target_fails_superseded(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.pending_wake(sha=OTHER)
        self.common()
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "wake_failed")
        self.assertEqual(result["outcome"], "superseded")
        self.assertEqual(staging_wake.latest(self.db, self.host)["outcome"],
                         "superseded")

    def test_runtime_already_at_target_completes_without_staging(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.pending_wake()
        self.common(commit=SHA)
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "wake_done")
        self.assertEqual(result["outcome"], "attested")
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "done")
        self.assertEqual(wake["outcome"], "attested")
        self.assertTrue(release_cutoff._attestation_valid(
            release_cutoff.stored_attestations(self.db)[0], SHA,
            topology(self.host)))

    def test_descendant_wake_takes_current_proof_generation(self):
        """#10564 B (ameesh-cx2) : un wake pending d'une ancienne preuve qui
        trouve un runtime descendant scelle la preuve courante (nouvel
        evenement), pour ne pas rearmer en boucle la meme preuve."""
        premier = self.seed_attestation(partial_attestation(host=self.host))
        seconde = self.seed_attestation(
            dict(partial_attestation(host=self.host),
                 date="2026-12-14T10:05:00Z"))
        self.assertNotEqual(seconde, premier)
        self.pending_wake()
        self.common(commit=OTHER)
        self.patch("ameesh.staging_executor._git_ancestor", return_value=True)
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "wake_done", result)
        self.assertEqual(result["outcome"], "descendant")
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "done")
        self.assertEqual(wake["proof_event"], seconde)
        target = staging_wake.current_target(
            self.db, self.host, topology=topology(self.host))
        self.assertEqual(target["event_id"], seconde)
        self.assertEqual(staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=200.0)["state"], "done")

    def test_successful_reveil_run_reads_proof_and_completes(self):
        self.seed_attestation(base_attestation(host=self.host))
        self.pending_wake()
        self.common(commit=OTHER)
        self.patch("ameesh.staging_executor._git_ancestor", return_value=False)
        self.patch_object(self.executor, "tree_problem", return_value=None)
        folder = os.path.join(self.tmp, "wt-folder")
        tree = os.path.join(self.tmp, "wt-tree")
        self.patch("ameesh.release_cutoff._worktree",
                   return_value=(folder, tree))
        drop = self.patch("ameesh.release_cutoff._drop_worktree")
        self.patch("ameesh.platform.child_environment.execution_transport",
                   side_effect=lambda env: dict(env))
        seen = {}

        def run(argv, env, lease, execution, **kwargs):
            seen.update(argv=argv, env=dict(env), kwargs=kwargs,
                        journal_mode=None)
            seen["journal_mode"] = os.stat(env["STAGING_JOURNAL"]).st_mode & 0o777
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                  time.gmtime(time.time() + 5))
            rows = proof_rows(host=self.host)
            for row in rows:
                row["ts"] = stamp
            with open(env["STAGING_JOURNAL"], "w", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row) + "\n")
            return 0, False

        self.patch("ameesh.role_run._run_under_lease", side_effect=run)
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "wake_done", result)
        self.assertEqual(result["outcome"], "attested")
        self.assertEqual(seen["argv"][-3:],
                         ["--reveil", self.host, SHA])
        run_id = staging_wake.latest(self.db, self.host)["run"]
        self.assertEqual(seen["env"]["STAGING_RUN_ID"], run_id)
        self.assertEqual(
            seen["env"]["STAGING_JOURNAL"],
            os.path.join(self.tmp, ".local", "state", "ameesh",
                         "mise-a-jour", "reveil-%s.jsonl" % run_id))
        self.assertEqual(seen["journal_mode"], 0o600)
        drop.assert_called_once()
        self.assertEqual(drop.call_args.args[1:], (folder, tree))
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "done")
        self.assertEqual(wake["outcome"], "attested")
        self.assertIsNone(staging_wake.current_target(
            self.db, self.host, topology=topology(self.host)))


if __name__ == "__main__":
    unittest.main()

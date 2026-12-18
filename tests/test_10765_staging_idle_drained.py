# SPDX-License-Identifier: AGPL-3.0-only
"""#10765: un hôte burst idle-drained sans travail n'est pas réveillé.

Le 18/12 à 01:11Z, une prévalidation vivante a posé un retour automatique
sur AG3 (idle-drained depuis 19:07Z) ; la demande a expiré avant la fin de la
séquence mais l'intention automatique est restée collée. La requête `busy`
en attente a rallumé la VM à 01:25:54Z, et la revalidation finale du staging
a lu la preuve d'arrêt comme perdue : attestation partielle, `reveille` et
`staging.wake`. Le retour automatique sans cause doit être retiré, la requête
`busy` en attente soldée, et une attestation remplacée ne doit pas laisser
un réveil ancien s'exécuter.
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import host_release, release_cutoff, staging_wake, storage
from ameesh.storage.postgres.vm_adapter import Queue

from .support import PgTestCase
from .test_10501_wake_reveil import (
    SHA, base_attestation, partial_attestation, topology,
)

HOST = "ag3-10765"


class AutoReturnWithdrawalTest(PgTestCase):
    """Witness 1/2 : cause disparue -> reporté sans réveil ; cause vivante ->
    retour normal."""

    def setUp(self):
        super().setUp()
        self.mark = self.db.query(
            "SELECT coalesce(max(id),0) AS id FROM ameesh_events")[0]["id"]
        self.db.execute(
            "TRUNCATE host_lifecycle, host_release_locks, host_resources, "
            "host_holds, vm_adapter_requests, vm_adapter_observations CASCADE")
        self.db.execute(
            "UPDATE ci_vm_transition_lease SET host=NULL, epoch=0, "
            "expires_at=NULL, phase='idle', resume_epoch=NULL, "
            "proof_after=NULL, return_requested=false, "
            "return_requested_ci=false, return_requested_host_at=NULL, "
            "updated_at=clock_timestamp() WHERE singleton")
        self.api = storage.of(self.db)
        self.cfg = dataclasses.replace(
            self.cfg, host=HOST, resource_interval=60, idle_after_s=60,
            host_release_settle=0, host_release_drain_bound=3600,
            host_release_retry=1, host_release_interval=0,
            lifecycle_hooks={HOST: "true"})
        self.db.execute(
            "INSERT INTO host_lifecycle(host,mode,actor,generation,"
            "release_epoch,release_state,hook_state,claims_open,automatic,"
            "released_at,return_requested_at,return_requested_by,"
            "return_requested_automatic,hook_wait_at,hook_wait_state,"
            "hook_wait_generation,hook_wait_epoch) VALUES "
            "(%s,'draining','runner-test',70,77,'idle-drained','idle-drained',"
            "false,true,clock_timestamp()-interval '6 hours',"
            "clock_timestamp()-interval '10 minutes','runner-auditeur',true,"
            "clock_timestamp()-interval '10 minutes','busy',70,77)",
            (HOST,))
        self.db.execute(
            "INSERT INTO vm_adapter_requests(host,generation,release_epoch,"
            "state,status,result) VALUES "
            "(%s,70,77,'draining','done','claims closed; no cloud effect'),"
            "(%s,70,77,'idle-drained','done','compute stopped'),"
            "(%s,70,77,'busy','pending',NULL)", (HOST, HOST, HOST))
        self.db.execute(
            "UPDATE ci_vm_transition_lease SET host=%s, epoch=1, "
            "expires_at=clock_timestamp()+interval '1 hour', phase='halted', "
            "return_requested=true, return_requested_ci=false, "
            "return_requested_host_at=clock_timestamp(), "
            "updated_at=clock_timestamp() WHERE singleton", (HOST,))

    def canon(self):
        return NS(hosts=[NS(title=HOST,
                            fiche=NS(data={"capacity": "burst"}))])

    def advance(self, *, prevalidation="idle", ci="idle"):
        row = self.api.host_lifecycle.get(HOST)
        with mock.patch.object(host_release, "hook_for", return_value="true"), \
                mock.patch.object(host_release, "ci_wake_evidence",
                                  return_value={"state": ci}), \
                mock.patch.object(host_release, "prevalidation_wake_evidence",
                                  return_value={"state": prevalidation}), \
                mock.patch.object(host_release, "_fresh_reading",
                                  return_value=None), \
                mock.patch.object(host_release, "_host_footprint",
                                  return_value={"runs": 0,
                                                "runs_source": "host measure"}), \
                mock.patch.object(host_release, "_run_transition") as transition:
            reason = host_release._advance(
                self.cfg, self.api.host_lifecycle, self.db, row,
                controls={}, listing=[], canons=[object()], canon_unknown=False,
                holds={}, known=set(), actor="runner-test", runner=None,
                now=time.time(), clock=time.time)
        return reason, transition

    def dropped_events(self):
        return self.db.query(
            "SELECT data FROM ameesh_events WHERE id > %s "
            "AND type='host.return_request_dropped' "
            "AND object=%s ORDER BY id", (self.mark, "host:" + HOST))

    def test_idle_drained_without_work_drops_stale_return_and_stays_reported(self):
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "idle-drained")
        transition.assert_not_called()
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNone(control["return_requested_ts"])
        self.assertIsNone(control["return_requested_by"])
        self.assertFalse(control["return_requested_automatic"])
        self.assertIsNone(control["hook_wait_state"])
        busy = self.db.query(
            "SELECT status,result FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "obsolete")
        self.assertIn("automatic return withdrawn", busy["result"])
        events = self.dropped_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"]["previous_by"], "runner-auditeur")
        self.assertEqual(events[0]["data"]["actor"], "runner-test")
        self.assertEqual(events[0]["data"]["generation"], 70)
        self.assertEqual(events[0]["data"]["release_epoch"], 77)
        lease = self.db.query(
            "SELECT return_requested,return_requested_host_at "
            "FROM ci_vm_transition_lease WHERE singleton")[0]
        self.assertFalse(lease["return_requested"])
        self.assertIsNone(lease["return_requested_host_at"])
        # Le staging lit de nouveau la preuve d'arrêt soldée : pas de
        # DRAINED_PERDUES, donc pas d'attestation partielle ni de staging.wake.
        off = host_release.staging_off_reason(
            self.cfg, self.db, HOST, canons=[self.canon()])
        self.assertIsNotNone(off)
        self.assertTrue(off.startswith(host_release.STAGING_OFF_MARKER))
        self.assertIsNone(staging_wake.latest(self.db, HOST))

    def test_live_work_keeps_the_automatic_return_and_normal_wake(self):
        reason, transition = self.advance(prevalidation="waiting", ci="idle")
        self.assertEqual(reason, "busy")
        transition.assert_called_once()
        self.assertEqual(transition.call_args.args[4], "busy")
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertTrue(control["return_requested_automatic"])
        busy = self.db.query(
            "SELECT status FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "pending")
        self.assertEqual(self.dropped_events(), [])

    def test_adapter_requested_return_is_never_withdrawn(self):
        # Une intention de l'adaptateur VM (rôle élu à relever, échéance de
        # réveil planifiée) porte une cause que le scanner ne voit pas : le
        # retrait ne doit jamais l'emporter.
        self.db.execute(
            "UPDATE host_lifecycle SET return_requested_by='vm-adapter' "
            "WHERE host=%s", (HOST,))
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "busy")
        transition.assert_called_once()
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertTrue(control["return_requested_automatic"])
        self.assertEqual(control["return_requested_by"], "vm-adapter")
        busy = self.db.query(
            "SELECT status FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "pending")
        self.assertEqual(self.dropped_events(), [])

    def test_adapter_cause_after_scanner_intent_is_preserved(self):
        # #10765 B (ameesh-cx2) : une intention du scanner (prévalidation)
        # puis une cause propre à l'adaptateur (rôle élu, réveil planifié).
        # return_intent renouvelle l'intention et marque la provenance
        # vm-adapter ; quand la prévalidation expire, le scanner ne retire ni
        # l'intention ni le busy. Un passage ultérieur du scanner ne
        # réécrit pas non plus cette provenance.
        Queue(self.db).return_intent(
            HOST, reason="elected role wake: mesh-design", adapter_cause=True)
        control = self.api.host_lifecycle.get(HOST)
        self.assertEqual(control["return_requested_by"], "vm-adapter")
        self.assertEqual(self.dropped_events(), [])
        self.api.host_lifecycle.note_return_request(
            HOST, actor="runner-auditeur", reason="prevalidation waiting",
            automatic=True)
        self.assertEqual(
            self.api.host_lifecycle.get(HOST)["return_requested_by"],
            "vm-adapter")
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "busy")
        transition.assert_called_once()
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertTrue(control["return_requested_automatic"])
        self.assertEqual(control["return_requested_by"], "vm-adapter")
        busy = self.db.query(
            "SELECT status FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "pending")
        self.assertEqual(self.dropped_events(), [])

    def test_adapter_repeat_without_cause_keeps_scanner_intent_withdrawable(self):
        # #10765 B (ameesh-cx2) : le tick de l'adaptateur rappelle
        # return_intent à chaque passage tant que return_requested_ts existe,
        # même sans cause propre. Cette reprise ne doit pas promouvoir la
        # provenance scanner en vm-adapter ; à l'expiration de la
        # prévalidation, le scanner retire l'intention et le busy.
        Queue(self.db).return_intent(HOST, reason="return already requested")
        control = self.api.host_lifecycle.get(HOST)
        self.assertEqual(control["return_requested_by"], "runner-auditeur")
        self.assertTrue(control["return_requested_automatic"])
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "idle-drained")
        transition.assert_not_called()
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNone(control["return_requested_ts"])
        busy = self.db.query(
            "SELECT status FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "obsolete")
        self.assertEqual(len(self.dropped_events()), 1)

    def test_adapter_cause_disappearing_restores_withdrawable_intent(self):
        # Une cause adaptateur réelle marque vm-adapter ; sa disparition
        # (reprise sans cause) restaure la provenance d'origine pour que le
        # scanner puisse ensuite retirer l'intention automatique sans cause.
        Queue(self.db).return_intent(
            HOST, reason="elected role wake: mesh-design", adapter_cause=True)
        self.assertEqual(
            self.api.host_lifecycle.get(HOST)["return_requested_by"],
            "vm-adapter")
        Queue(self.db).return_intent(HOST, reason="return already requested")
        control = self.api.host_lifecycle.get(HOST)
        self.assertNotEqual(control["return_requested_by"], "vm-adapter")
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "idle-drained")
        transition.assert_not_called()
        self.assertIsNone(
            self.api.host_lifecycle.get(HOST)["return_requested_by"])

    def test_pending_busy_request_keeps_its_phase_timestamp(self):
        # #10765 B (ameesh-cx2) : redemander `busy` à chaque tick ne doit pas
        # repousser updated_at, dont dépend le délai borné de `probe admitted`.
        self.db.execute(
            "UPDATE vm_adapter_requests SET result='probe admitted',"
            "updated_at=clock_timestamp()-interval '1 minute' "
            "WHERE host=%s AND state='busy'", (HOST,))
        before = self.db.query(
            "SELECT updated_at,result FROM vm_adapter_requests "
            "WHERE host=%s AND state='busy'", (HOST,))[0]
        status = Queue(self.db).request(HOST, 70, 77, "busy")
        self.assertEqual(status, "pending")
        after = self.db.query(
            "SELECT updated_at,result FROM vm_adapter_requests "
            "WHERE host=%s AND state='busy'", (HOST,))[0]
        self.assertEqual(after["updated_at"], before["updated_at"])
        self.assertEqual(after["result"], "probe admitted")

    def test_work_returning_after_withdrawal_rearms_the_busy_request(self):
        reason, transition = self.advance(prevalidation="idle", ci="idle")
        self.assertEqual(reason, "idle-drained")
        transition.assert_not_called()
        # Le travail revient : le scanner repose le retour, et la requête busy
        # obsolète de la même vague est réarmée pending par l'adaptateur.
        reason, transition = self.advance(prevalidation="waiting", ci="idle")
        self.assertEqual(reason, "busy")
        transition.assert_called_once()
        self.assertEqual(transition.call_args.args[4], "busy")
        control = self.api.host_lifecycle.get(HOST)
        self.assertIsNotNone(control["return_requested_ts"])
        status = Queue(self.db).request(
            HOST, control["generation"], control["release_epoch"], "busy")
        self.assertEqual(status, "pending")
        busy = self.db.query(
            "SELECT status,result FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy'", (HOST,))[0]
        self.assertEqual(busy["status"], "pending")
        self.assertIsNone(busy["result"])


class PartialSupersededTest(PgTestCase):
    """Witness 3 : une attestation partielle suivie d'une nouvelle séquence
    (preuve plus récente du même commit reportant toujours l'hôte) ne laisse
    pas le réveil ancien s'exécuter."""

    def setUp(self):
        super().setUp()
        from ameesh import staging_executor
        self.executor = staging_executor
        self.host = "p-" + self._testMethodName[:16]
        self.cfg = dataclasses.replace(self.cfg, host="executeur")
        self.options = {
            "role": "mesh-design", "candidates": ["executeur"],
            "timeout_s": 600, "repo": self.tmp,
            "script": "deploy/mise-a-jour/staging.sh",
        }
        self.lease = NS(owner="staging-execution:executeur:test")
        self.execution = NS(stop_reason=None, lost=None)

    def seed_attestation(self, data):
        return int(storage.of(self.db).events.record(
            release_cutoff.STAGING_EVENT, "staging:" + data["sha"],
            "ameesh", data))

    def patch(self, target, **kw):
        item = mock.patch(target, **kw)
        started = item.start()
        self.addCleanup(item.stop)
        return started

    def test_new_sequence_attestation_supersedes_the_partial_wake_without_reveil(self):
        partial = self.seed_attestation(partial_attestation(host=self.host))
        topo = topology(self.host)
        target = staging_wake.current_target(self.db, self.host, topology=topo)
        self.assertEqual(target["event_id"], partial)
        made = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target, now=100.0, allow_busy=True)
        self.assertEqual(made["state"], "requested")
        self.assertEqual(made["wake"]["proof_event"], partial)
        # La séquence suivante publie une preuve complète du même commit qui
        # reporte toujours l'hôte burst idle-drained (il n'a pas été réveillé).
        newer = self.seed_attestation(
            dict(base_attestation(host=self.host),
                 date="2026-12-14T10:05:00Z"))
        self.assertNotEqual(newer, partial)
        self.patch("ameesh.staging_wake.release_busy", return_value=None)
        self.patch("ameesh.role_run.live",
                   return_value={"held": True, "holder": "executeur"})
        self.patch("ameesh.release_cutoff.staging_topology_of",
                   return_value=topo)
        run = self.patch("ameesh.role_run._run_under_lease")
        with mock.patch.dict(os.environ, {"HOME": self.tmp}):
            result = self.executor._wake_tick(
                self.db, self.cfg, self.options, {}, self.lease,
                self.execution, {})
        self.assertEqual(result["state"], "wake_failed", result)
        self.assertEqual(result["outcome"], "superseded")
        run.assert_not_called()
        wake = staging_wake.latest(self.db, self.host)
        self.assertEqual(wake["state"], "failed")
        self.assertEqual(wake["outcome"], "superseded")
        self.assertEqual(staging_wake.pending_requests(self.db), [])
        # L'hôte revient plus tard : l'adaptateur redemande un réveil sur la
        # preuve courante, qui n'est pas bloqué par l'ancien wake.
        target2 = staging_wake.current_target(self.db, self.host, topology=topo)
        self.assertEqual(target2["event_id"], newer)
        rearmed = staging_wake.ensure_request(
            self.db, self.cfg, self.host, target2, now=200.0, allow_busy=True)
        self.assertEqual(rearmed["state"], "requested")
        self.assertEqual(rearmed["wake"]["proof_event"], newer)
        self.assertEqual(rearmed["wake"]["sha"], SHA)


if __name__ == "__main__":
    unittest.main()

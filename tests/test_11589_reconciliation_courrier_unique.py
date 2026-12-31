# SPDX-License-Identifier: AGPL-3.0-only
"""#11589: une release produit un seul courrier.

Constat du 31/12 : la coupure 2.60.11 (paquet #8568, tag v2.60.11 sur
73a531cdd93a) a été annoncée deux fois au bureau et à mesh-design, à 06:52Z
(coupure, staging en cours) puis à 07:05Z avec l'écart « reconciled an
existing tag created at/after the cutoff ». La même demande de staging était
citée les deux fois : seul le courrier était dupliqué.

Une réconciliation sans changement (même tag, même commit, même demande de
staging déjà annoncée) est consignée dans le rapport JSON sans nouveau
courrier. Un vrai changement (staging relancé ou repris, notes régénérées)
part explicitement comme une mise à jour.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import config, release_cutoff
from tests import test_2448_release_cutoff as base
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris
from tests.test_6520_release_staging_busy import FakeRules

SHA = "a" * 40
NOW = 100.0
RECIPIENTS = ["bureau", "mesh-design"]


def queued(request="req-1", state="running", host="ameesh-agents-2"):
    return {"exit": None, "queued": True, "request": request,
            "request_state": state, "request_host": host,
            "duration_s": 0.0, "log": "", "summary": [], "attestation": None}


def attested():
    return {"exit": 0, "duration_s": 1.0, "log": "/tmp/log",
            "summary": [], "attestation": {"sha": SHA},
            "skipped": "already attested"}


def report(result="reconciled", **extra):
    data = {"schema": release_cutoff.SCHEMA, "result": result,
            "project": "ameesh", "version": "2.60.11", "tag": "v2.60.11",
            "release_sha": SHA, "cutoff_at": NOW, "label": "paquet #8568",
            "started_at": 95.0}
    data.update(extra)
    return data


class ReconciliationMailTest(unittest.TestCase):
    def cfg(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return config.Config(state_dir=folder.name)

    def project(self, cfg):
        return release_cutoff.ProjectRelease(
            name="ameesh", repo=cfg.state_dir, target="main", report="bureau")

    def finish(self, cfg, project, state, slot, data, staging, *,
               send_effect=None):
        effect = {"side_effect": send_effect} if send_effect is not None else {}
        with mock.patch.object(release_cutoff, "report_recipients",
                               return_value=list(RECIPIENTS)), \
                mock.patch.object(release_cutoff, "send_report", **effect) as send:
            out = release_cutoff.finish(
                cfg, object(), project, dict(data), state, slot, NOW,
                "paquet #8568", FakeRules(), None, None, staging, False)
        return send, out

    def stored(self, out):
        with open(out["report_path"], encoding="utf-8") as stream:
            return json.load(stream)

    def test_reconciliation_sans_changement_consignee_sans_nouveau_courrier(self):
        """Coupure annoncée (même tag, même commit, même demande) puis
        réconciliation : aucun second courrier, l'écart est dans le JSON."""
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        first_send, _first = self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(first_send.call_count, 1)
        self.assertIs(first_send.call_args.kwargs.get("info"), True)
        # Reconciliation of the same tag and the same staging request.
        second_send, second = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-1"))
        self.assertEqual(second_send.call_count, 0)
        saved = self.stored(second)
        self.assertEqual(saved["reconciliation"]["state"], "unchanged")
        self.assertFalse(saved["reconciliation"]["changed"])
        self.assertEqual(saved["reconciliation"]["changes"], [])
        self.assertIn("reconciled an existing tag created at/after the cutoff",
                      saved["deviations"])
        # The attestation lands: closing the cutoff stays silent too.
        third_send, third = self.finish(
            cfg, project, state, slot, report("reconciled"), attested())
        self.assertEqual(third_send.call_count, 0)
        self.assertEqual(slot["last_cutoff"], NOW)
        self.assertEqual(self.stored(third)["reconciliation"]["state"],
                         "unchanged")

    def test_etat_ancien_sans_temoin_est_adopte_sans_renvoyer_le_courrier(self):
        """Incident 2.60.11 : l'état de la coupure (code 2.60.10) portait
        `staging_queued_request` et `last_release` mais aucun témoin
        `release_notices`. La réconciliation du nouveau code ne renvoie rien."""
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        slot.update({
            "last_release": {"version": "2.60.11", "tag": "v2.60.11",
                             "sha": SHA, "at": 90.0},
            "staging_queued_request": "req-1",
            "staging_queued_cutoff": NOW,
            "last_label": "paquet #8568", "last_result": "released",
        })
        send, out = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-1"))
        send.assert_not_called()
        saved = self.stored(out)
        self.assertEqual(saved["reconciliation"]["state"], "unchanged")
        self.assertIn("reconciled an existing tag created at/after the cutoff",
                      saved["deviations"])
        # The already-sent notice is witnessed, so the final attestation does
        # not produce a second mail either.
        self.assertEqual(sorted(slot["release_notices"]["2.60.11"]["info"]),
                         sorted(RECIPIENTS))
        final_send, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), attested())
        final_send.assert_not_called()
        self.assertEqual(slot["last_cutoff"], NOW)

    def test_changement_de_staging_part_explicitement_comme_mise_a_jour(self):
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        first_send, _ = self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(first_send.call_count, 1)
        update_send, update = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(update_send.call_count, 1)
        self.assertIs(update_send.call_args.kwargs.get("info"), True)
        body = update_send.call_args.args[3]
        self.assertIn("Mise à jour", body)
        self.assertIn("staging repris (demande req-2)", body)
        saved = self.stored(update)
        self.assertEqual(saved["reconciliation"]["state"], "update")
        self.assertTrue(saved["reconciliation"]["changed"])
        self.assertIn("staging repris (demande req-2)",
                      saved["reconciliation"]["changes"])
        self.assertIn("mise à jour : staging repris (demande req-2)",
                      saved["deviations"])
        # Same update on the next tick: no repetition.
        again_send, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"))
        again_send.assert_not_called()

    def test_notes_regenerees_partent_comme_mise_a_jour(self):
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        first_send, _ = self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(first_send.call_count, 1)
        data = report("reconciled", reconciliation={
            "tag": "v2.60.11", "release_sha": SHA,
            "notes": "0123456789abcdef", "notes_regenerated": True})
        update_send, update = self.finish(
            cfg, project, state, slot, data, queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(update_send.call_count, 1)
        body = update_send.call_args.args[3]
        self.assertIn("Mise à jour", body)
        self.assertIn("notes de version régénérées", body)
        saved = self.stored(update)
        self.assertEqual(saved["reconciliation"]["state"], "update")
        self.assertIn("notes de version régénérées",
                      saved["reconciliation"]["changes"])
        again_send, _ = self.finish(
            cfg, project, state, slot, dict(data, result="reconciled"),
            queued("req-1"))
        again_send.assert_not_called()

    def test_mise_a_jour_partielle_reprend_les_seuls_manquants(self):
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        first, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"),
            send_effect=[{"bureau": True, "mesh-design": False}])
        self.assertEqual(first.call_count, 1)
        second, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"),
            send_effect=[{"mesh-design": True}])
        self.assertEqual(second.call_count, 1)
        self.assertEqual(second.call_args.kwargs.get("only"),
                         ["mesh-design"])
        third, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"))
        third.assert_not_called()


    def test_echec_total_de_la_mise_a_jour_reprend_apres_rechargement(self):
        """Relecture #60752 : si tous les envois échouent, l'intention de mise
        à jour reste sur disque et le passage suivant, après rechargement du
        fichier, reprend l'envoi au lieu de classer la réconciliation
        inchangée."""
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        failed_send, _ = self.finish(
            cfg, project, state, slot, report("reconciled"), queued("req-2"),
            send_effect=[{"bureau": False, "mesh-design": False}])
        self.assertEqual(failed_send.call_count, 1)
        # The reconciliation memory moved to req-2, and the pending update
        # intent was persisted before the failed send.
        reloaded = release_cutoff.load_state(cfg)
        rslot = release_cutoff.project_state(reloaded, "ameesh")
        self.assertEqual(
            rslot["reconciliations"]["2.60.11"]["staging_request"], "req-2")
        pending = rslot["reconciliation_notices"]["2.60.11"]
        self.assertEqual(pending["changes"],
                         ["staging repris (demande req-2)"])
        self.assertEqual(pending["recipients"], [])
        # Fresh process: finish reads the reloaded state and resumes.
        retry_send, retry = self.finish(
            cfg, project, reloaded, rslot, report("reconciled"),
            queued("req-2"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(retry_send.call_count, 1)
        self.assertNotIn("only", retry_send.call_args.kwargs)
        self.assertIn("Mise à jour", retry_send.call_args.args[3])
        saved = self.stored(retry)
        self.assertEqual(saved["reconciliation"]["state"], "update")
        self.assertEqual(
            sorted(rslot["reconciliation_notices"]["2.60.11"]["recipients"]),
            sorted(RECIPIENTS))
        quiet_send, _ = self.finish(
            cfg, project, reloaded, rslot, report("reconciled"),
            queued("req-2"))
        quiet_send.assert_not_called()

    def test_interruption_entre_envoi_et_temoin_reprend_la_mise_a_jour(self):
        """Relecture #60752 : une chute entre l'envoi et l'écriture du témoin
        laisse l'intention sur disque ; la reprise renvoie la mise à jour une
        fois (au moins une fois, borné à la fenêtre de panne), puis silence."""
        cfg = self.cfg()
        project = self.project(cfg)
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        self.finish(
            cfg, project, state, slot, report("released"), queued("req-1"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        crash = RuntimeError("chute entre envoi et témoin")
        with mock.patch.object(release_cutoff, "record_release_notice",
                               side_effect=crash):
            with self.assertRaises(RuntimeError):
                self.finish(
                    cfg, project, state, slot, report("reconciled"),
                    queued("req-2"),
                    send_effect=[{"bureau": True, "mesh-design": True}])
        # On disk, the intent is still pending with no recipient witnessed.
        reloaded = release_cutoff.load_state(cfg)
        rslot = release_cutoff.project_state(reloaded, "ameesh")
        pending = rslot["reconciliation_notices"]["2.60.11"]
        self.assertEqual(pending["recipients"], [])
        self.assertEqual(pending["changes"],
                         ["staging repris (demande req-2)"])
        retry_send, _ = self.finish(
            cfg, project, reloaded, rslot, report("reconciled"),
            queued("req-2"),
            send_effect=[{"bureau": True, "mesh-design": True}])
        self.assertEqual(retry_send.call_count, 1)
        self.assertIn("Mise à jour", retry_send.call_args.args[3])
        quiet_send, _ = self.finish(
            cfg, project, reloaded, rslot, report("reconciled"),
            queued("req-2"))
        quiet_send.assert_not_called()


class CutoffThenReconcileTest(ReleaseFixtureMixin, unittest.TestCase):
    """Une coupure réelle suivie d'une réconciliation du même tag ne produit
    qu'un courrier, et l'écart de réconciliation est dans le rapport JSON."""

    def run_tick(self, db, staging, *, now):
        original_plan = release_cutoff.build_plan
        original_packets = release_cutoff.packets_between

        def plan_without_db(*args, **kwargs):
            return original_plan(*args, **dict(kwargs, db=None))

        def packets_without_db(*args, **kwargs):
            return original_packets(*args, **dict(kwargs, db=None))

        with mock.patch.dict(
                os.environ,
                {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
                mock.patch.object(release_cutoff, "ci_reading",
                                  return_value={"green": True}), \
                mock.patch.object(release_cutoff, "last_green",
                                  return_value=self.head), \
                mock.patch.object(release_cutoff, "tree_green",
                                  return_value=None), \
                mock.patch.object(release_cutoff, "build_plan",
                                  side_effect=plan_without_db), \
                mock.patch.object(release_cutoff, "packets_between",
                                  side_effect=packets_without_db), \
                mock.patch.object(release_cutoff, "ensure_github_release",
                                  return_value=True), \
                mock.patch.object(release_cutoff, "maybe_staging",
                                  return_value=staging), \
                mock.patch("ameesh.staging_pending.regressions",
                           return_value={}), \
                mock.patch.object(release_cutoff, "report_recipients",
                                  return_value=list(RECIPIENTS)), \
                mock.patch.object(release_cutoff, "_acquire_target",
                                  return_value=("test-key", "test-owner", None)), \
                mock.patch.object(release_cutoff, "send_report",
                                  return_value={name: True
                                                for name in RECIPIENTS}) as send:
            out = release_cutoff.execute(self.cfg, db, self.project, now=now)
        return out, send

    def test_coupure_puis_reconciliation_du_meme_tag_un_seul_courrier(self):
        first, send = self.run_tick(object(), queued("req-1"),
                                    now=_paris(11, 5))
        self.assertEqual(first["result"], "released", first)
        self.assertEqual(send.call_count, 1)
        tag_at = float(self.git(
            self.clone, "for-each-ref", "--format=%(taggerdate:unix)",
            "refs/tags/v1.11.8"))
        second, send = self.run_tick(object(), queued("req-1"),
                                     now=tag_at + 10)
        self.assertEqual(second["result"], "reconciled", second)
        self.assertEqual(second["release_sha"], first["release_sha"])
        send.assert_not_called()
        self.assertEqual(second["reconciliation"]["state"], "unchanged")
        self.assertIn("reconciled an existing tag created at/after the cutoff",
                      second["deviations"])
        with open(second["report_path"], encoding="utf-8") as stream:
            saved = json.load(stream)
        self.assertEqual(saved["reconciliation"]["state"], "unchanged")
        self.assertIn("reconciled an existing tag created at/after the cutoff",
                      saved["deviations"])


if __name__ == "__main__":
    unittest.main()

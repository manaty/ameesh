# SPDX-License-Identifier: AGPL-3.0-only
"""#11584: un seul avis « coupure paquet #N déjà taguée » par version et
par destinataire.

Constat du 30/12 : une même version (v2.57.3, v2.58.3, v2.60.2) a reçu deux
ou trois avis Release, par deux chemins différents (`staging-info` transitoire
puis `refused`, deux `refused` successifs, puis l'avis final `reconciled`).
Le témoin de notice, par version et par destinataire, empêche la répétition
et reprend seulement les destinataires qui n'ont pas été servis.
"""
from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import config, release, release_cutoff
from tests.test_6520_release_staging_busy import FakeRules, tag

SHA = "a" * 40
OTHER = "b" * 40
AG1 = "ameesh-agents-1"
NOW = 1000.0
DEFAULT = object()


def iso(when):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def holder(**fields):
    data = {"kind": "elected", "active": True, "host": AG1,
            "execution": "exec-1", "sha": OTHER, "state": "running",
            "version": "1.45.0", "tag": "v1.45.0",
            "expires_at": iso(NOW + 30.0)}
    data.update(fields)
    return data


class OneNoticePerVersionTest(unittest.TestCase):
    def cfg(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return config.Config(state_dir=folder.name, host=AG1)

    def report(self, *, cfg, cutoff_tag=DEFAULT, holders=(), now=NOW,
               exception=None, send_effect=None):
        if cutoff_tag is DEFAULT:
            cutoff_tag = tag()
        if exception is None:
            exception = release_cutoff.ReleaseBusy(
                "staging execution busy; request not replaced")
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=cfg.state_dir, target="main", report="bureau")
        effect = ({"side_effect": send_effect} if send_effect is not None
                  else {})
        with mock.patch.object(release_cutoff, "report_recipients",
                               return_value=["bureau", "mesh-design"]), \
                mock.patch.object(release_cutoff, "compiled_rules",
                                  return_value=(FakeRules(), SimpleNamespace(commit="c"))), \
                mock.patch.object(release_cutoff, "cutoff_slot",
                                  return_value=(100.0, "11:00")), \
                mock.patch.object(release_cutoff, "cutoff_tag",
                                  return_value=cutoff_tag), \
                mock.patch.object(release_cutoff, "staging_holders",
                                  return_value=list(holders)), \
                mock.patch.object(release_cutoff, "send_report", **effect) as send:
            release._report_error(cfg, object(), project, exception, now=now)
        return send

    def witness(self, cfg, version="1.46.0"):
        state = release_cutoff.load_state(cfg)
        slot = release_cutoff.project_state(state, "ameesh")
        return slot.get("release_notices", {}).get(version)

    def test_un_seul_avis_par_version_et_par_destinataire(self):
        """Témoin #11584 : transitoire puis refusée, un seul avis par version."""
        cfg = self.cfg()
        first = self.report(
            cfg=cfg, now=NOW,
            holders=[holder(expires_at=iso(NOW + 30.0))],
            exception=release_cutoff.ReleaseBusy(
                "staging execution busy; request not replaced"))
        second = self.report(
            cfg=cfg, now=NOW + 60.0, holders=[],
            exception=release_cutoff.ReleaseBusy(
                "staging execution busy; request not replaced"))
        self.assertEqual(first.call_count, 1)
        self.assertEqual(second.call_count, 0)
        body = first.call_args.args[3]
        self.assertIn("déjà taguée", body)
        self.assertIs(first.call_args.kwargs.get("urgent"), False)
        self.assertIs(first.call_args.kwargs.get("info"), True)
        entry = self.witness(cfg)
        self.assertIsNotNone(entry)
        self.assertEqual(sorted(entry["recipients"]),
                         ["bureau", "mesh-design"])

    def test_deux_refus_de_la_meme_version_ne_repete_pas_l_avis(self):
        cfg = self.cfg()
        blocked = release_cutoff.ReleaseBusy(
            "staging request blocked: forge CI: no tests run for aaaaaaaaaaaa")
        expired = release_cutoff.ReleaseBusy(
            "staging request 364a for aaaaaaaaaaaa ended expired "
            "(start deadline exceeded): no new request for this commit")
        first = self.report(
            cfg=cfg, now=NOW,
            holders=[holder(active=False, state="pending", sha=SHA,
                            blocked_reason="forge CI: no tests run")],
            exception=blocked)
        second = self.report(cfg=cfg, now=NOW + 60.0, holders=[],
                             exception=expired)
        self.assertEqual(first.call_count, 1)
        self.assertEqual(second.call_count, 0)
        self.assertIs(first.call_args.kwargs.get("urgent"), True)
        self.assertIn("déjà taguée", first.call_args.args[3])

    def test_livraison_partielle_reprend_les_seuls_manquants(self):
        cfg = self.cfg()
        first = self.report(
            cfg=cfg, now=NOW, holders=[holder()],
            send_effect=[{"bureau": True, "mesh-design": False}])
        self.assertEqual(first.call_count, 1)
        second = self.report(
            cfg=cfg, now=NOW + 1.0, holders=[holder()],
            send_effect=[{"mesh-design": True}])
        self.assertEqual(second.call_count, 1)
        self.assertEqual(second.call_args.kwargs.get("only"), ["mesh-design"])
        third = self.report(
            cfg=cfg, now=NOW + 2.0, holders=[holder()])
        self.assertEqual(third.call_count, 0)
        entry = self.witness(cfg)
        self.assertEqual(sorted(entry["recipients"]),
                         ["bureau", "mesh-design"])

    def test_avis_transitoire_supprime_l_avis_final_de_concordance(self):
        cfg = self.cfg()
        first = self.report(
            cfg=cfg, now=NOW, holders=[holder()],
            exception=release_cutoff.ReleaseBusy(
                "staging execution busy; request not replaced"))
        self.assertEqual(first.call_count, 1)
        state = release_cutoff.load_state(cfg)
        slot = release_cutoff.project_state(state, "ameesh")
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=cfg.state_dir, target="main", report="bureau")
        report = {"schema": release_cutoff.SCHEMA, "result": "reconciled",
                  "project": "ameesh", "version": "1.46.0", "tag": "v1.46.0",
                  "release_sha": SHA, "cutoff_at": 100.0, "label": "11:00",
                  "started_at": 95.0}
        attested = {"exit": 0, "duration_s": 1.0, "log": "/tmp/log",
                    "summary": [], "attestation": {"sha": SHA}}
        with mock.patch.object(release_cutoff, "report_recipients",
                               return_value=["bureau", "mesh-design"]), \
                mock.patch.object(release_cutoff, "send_report") as send:
            release_cutoff.finish(
                cfg, object(), project, dict(report), state, slot, 100.0,
                "11:00", FakeRules(), None, None, attested, False)
        send.assert_not_called()

    def test_annonce_queued_puis_refus_ne_repete_pas_l_avis(self):
        cfg = self.cfg()
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=cfg.state_dir, target="main", report="bureau")
        state = {"schema": release_cutoff.SCHEMA, "projects": {}}
        slot = release_cutoff.project_state(state, "ameesh")
        report = {"schema": release_cutoff.SCHEMA, "result": "reconciled",
                  "project": "ameesh", "version": "1.46.0", "tag": "v1.46.0",
                  "release_sha": SHA, "cutoff_at": 100.0, "label": "11:00",
                  "started_at": 95.0}
        queued = {"exit": None, "queued": True, "request": "req-1",
                  "request_state": "pending", "request_host": AG1,
                  "duration_s": 0.0, "log": "", "summary": [],
                  "attestation": None}
        with mock.patch.object(release_cutoff, "report_recipients",
                               return_value=["bureau", "mesh-design"]), \
                mock.patch.object(release_cutoff, "compiled_rules",
                                  return_value=(FakeRules(), SimpleNamespace(commit="c"))), \
                mock.patch.object(release_cutoff, "cutoff_slot",
                                  return_value=(100.0, "11:00")), \
                mock.patch.object(release_cutoff, "cutoff_tag",
                                  return_value=tag()), \
                mock.patch.object(release_cutoff, "staging_holders",
                                  return_value=[]), \
                mock.patch.object(release_cutoff, "send_report") as send:
            release_cutoff.finish(
                cfg, object(), project, dict(report), state, slot, 100.0,
                "11:00", FakeRules(), None, None, queued, False)
            release._report_error(
                cfg, object(), project,
                release_cutoff.ReleaseBusy(
                    "staging request blocked: forge CI: no tests run"),
                now=NOW)
        send.assert_called_once()
        self.assertIn("staging en cours", send.call_args.args[3])


if __name__ == "__main__":
    unittest.main()

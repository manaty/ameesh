# SPDX-License-Identifier: AGPL-3.0-only
"""#10733: a tagged cutoff behind a live staging lease retries alone.

The four false urgent alerts of 16-17/12 (16:58, 16:59, 03:35, 03:37) said
"Aucun second tag ne sera posé ; corriger la cause nommée" while the staging
lease was alive on the release host: the previous sequence was still running
or finishing. The expected classification is transient, informed passively,
and an urgent alarm only when the lock outlives its lease plus a margin or
when the holder is dead, blocked, on another host, or unreadable.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import config, release, release_cutoff
from tests.test_6520_release_staging_busy import FakeRules, tag

SHA = "a" * 40
OTHER = "b" * 40
AG1 = "ameesh-agents-1"
AG2 = "ameesh-agents-2"
NOW = 1000.0
DEFAULT = object()


def iso(when):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def holder(**fields):
    data = {"kind": "elected", "active": True, "host": AG1,
            "execution": "exec-1", "sha": OTHER, "state": "running",
            "version": "1.45.0", "tag": "v1.45.0",
            "expires_at": iso(NOW + 30.0)}
    data.update(fields)
    return data


class LiveStagingLockTest(unittest.TestCase):
    """`release._live_staging_lock`: only a live lease of this host proves it."""

    def test_live_holders_return_the_latest_deadline(self):
        first = holder(expires_at=iso(NOW + 30.0))
        second = holder(execution="exec-2", expires_at=iso(NOW + 90.0))
        self.assertEqual(release._live_staging_lock([first, second], NOW, AG1),
                         NOW + 90.0)

    def test_host_is_compared_without_case_or_spaces(self):
        found = holder(host=" AMEESH-AGENTS-1 ",
                       expires_at=iso(NOW + 30.0))
        self.assertEqual(release._live_staging_lock([found], NOW, AG1),
                         NOW + 30.0)

    def test_each_non_proof_rejects_the_retry(self):
        cases = {
            "expired": holder(expires_at=iso(NOW - 1.0)),
            "missing expiry": holder(expires_at=""),
            "unreadable expiry": holder(expires_at="not-a-date"),
            "blocked": holder(blocked_reason="manifest"),
            "another host": holder(host=AG2),
            "inactive orphan lease": holder(active=False, sha="",
                                             state="held",
                                             expires_at=iso(NOW + 30.0)),
        }
        for name, found in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(release._live_staging_lock([found], NOW, AG1))
        self.assertIsNone(release._live_staging_lock([], NOW, AG1))
        self.assertIsNone(release._live_staging_lock([holder()], NOW, ""))


class ReportTest(unittest.TestCase):
    """`release._report_error`: info once, urgent only past the grace/dead."""

    def cfg(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return config.Config(state_dir=folder.name, host=AG1)

    def report(self, *, cfg=None, cutoff_tag=DEFAULT, holders=(), now=NOW,
               exception=None, side_effect=None):
        cfg = cfg or self.cfg()
        if cutoff_tag is DEFAULT:
            cutoff_tag = tag()
        if exception is None:
            exception = release_cutoff.ReleaseBusy(
                "staging execution busy; request not replaced")
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=cfg.state_dir, target="main", report="bureau")
        effect = ({"side_effect": side_effect} if side_effect is not None
                  else {"return_value": list(holders)})
        with mock.patch.object(release_cutoff, "compiled_rules",
                               return_value=(FakeRules(), SimpleNamespace(commit="c"))), \
                mock.patch.object(release_cutoff, "cutoff_slot",
                                  return_value=(100.0, "11:00")), \
                mock.patch.object(release_cutoff, "cutoff_tag",
                                  return_value=cutoff_tag), \
                mock.patch.object(release_cutoff, "staging_holders", **effect), \
                mock.patch.object(release_cutoff, "send_report") as send:
            release._report_error(cfg, object(), project, exception, now=now)
        return send

    def assert_called_once_info(self, send):
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), False)
        self.assertIs(send.call_args.kwargs.get("info"), True)

    def assert_transient(self, send, *, tag_present=True):
        send.assert_called_once()
        body = send.call_args.args[3]
        report = send.call_args.args[4]
        if tag_present:
            self.assertIn("déjà taguée", body)
            self.assertEqual(report["tag"], "v1.46.0")
            self.assertEqual(report["release_sha"], SHA)
        else:
            self.assertIn("erreur transitoire", body)
            self.assertIn("Aucun tag, aucun déploiement", body)
        self.assertIn("transitoire", body)
        self.assertIn("Rien à corriger" if tag_present else "réessaiera seul", body)
        self.assertNotIn("corriger la cause nommée", body)
        self.assertNotIn("Aucun second tag", body)
        self.assertTrue(report["transient"])
        self.assertEqual(report["result"], "staging-info")
        self.assertIs(send.call_args.kwargs.get("urgent"), False)
        self.assertIs(send.call_args.kwargs.get("info"), True)

    def test_tagged_live_local_lease_is_transient_information(self):
        self.assert_transient(self.report(holders=[holder()]))

    def test_inactive_orphan_lease_is_urgent(self):
        found = holder(active=False, sha="", state="held",
                       execution="previous-execution",
                       expires_at=iso(NOW + 30.0))
        send = self.report(holders=[found])
        send.assert_called_once()
        body = send.call_args.args[3]
        self.assertIn("déjà taguée", body)
        self.assertIn("activité non prouvée", body)
        self.assertIn("Aucun second tag", body)
        self.assertIs(send.call_args.kwargs.get("urgent"), True)
        self.assertNotIn("transitoire", body)

    def test_same_tag_active_sequence_alarms_after_lease_plus_margin(self):
        cfg = self.cfg()
        first = self.report(
            cfg=cfg, now=NOW,
            holders=[holder(sha=SHA, state="running",
                            expires_at=iso(NOW + 30.0))])
        self.assert_called_once_info(first)
        self.assertIn("Coupure 1.46.0 faite", first.call_args.args[3])
        # #10851: the grace follows the renewed lease (1120 + 60 = 1180),
        # never the first one; urgent only once that lease lapsed past it.
        renewed = holder(sha=SHA, state="running", expires_at=iso(NOW + 120.0))
        self.report(cfg=cfg, holders=[renewed], now=NOW + 91.0).assert_not_called()
        boundary = self.report(cfg=cfg, holders=[renewed], now=NOW + 180.0)
        boundary.assert_not_called()
        urgent = self.report(cfg=cfg, holders=[renewed], now=NOW + 181.0)
        urgent.assert_called_once()
        self.assertIn("déjà taguée", urgent.call_args.args[3])
        self.assertIn("Aucun second tag", urgent.call_args.args[3])
        self.assertIs(urgent.call_args.kwargs.get("urgent"), True)
        again = self.report(cfg=cfg, holders=[renewed], now=NOW + 182.0)
        again.assert_not_called()

    def test_same_tag_active_sequence_with_expired_lease_is_urgent(self):
        send = self.report(
            holders=[holder(sha=SHA, state="running",
                            expires_at=iso(NOW - 1.0))])
        send.assert_called_once()
        self.assertIn("déjà taguée", send.call_args.args[3])
        self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_same_tag_sequence_with_inactive_orphan_lease_is_urgent(self):
        # B mty-amh-impl-11 (5bd5062): un détenteur mort (bail orphelin
        # active=False) n'est jamais masqué par une séquence active sur le SHA
        # du tag, quel que soit l'ordre des détenteurs.
        sequence = holder(kind="sequence", active=True, sha=SHA,
                          state="running", execution="exec-seq",
                          expires_at="")
        orphan = holder(kind="elected", active=False, sha="", state="held",
                        execution="previous-execution",
                        expires_at=iso(NOW + 30.0))
        for name, holders in {"sequence first": [sequence, orphan],
                              "orphan first": [orphan, sequence]}.items():
            with self.subTest(name):
                send = self.report(cfg=self.cfg(), holders=holders)
                send.assert_called_once()
                body = send.call_args.args[3]
                self.assertIn("déjà taguée", body)
                self.assertIn("activité non prouvée", body)
                self.assertIn("Aucun second tag", body)
                self.assertNotIn("transitoire", body)
                self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_same_tag_legacy_information_without_lease_stays_passive(self):
        send = self.report(holders=[holder(sha=SHA, state="running",
                                            expires_at="")])
        self.assert_called_once_info(send)
        self.assertIn("Coupure 1.46.0 faite", send.call_args.args[3])

    def test_untagged_live_local_lease_is_transient_information(self):
        self.assert_transient(self.report(cutoff_tag=None, holders=[holder()]),
                              tag_present=False)

    def test_renewed_lease_still_information_once_within_the_grace(self):
        cfg = self.cfg()
        first = self.report(cfg=cfg, holders=[holder(expires_at=iso(NOW + 30.0))],
                            now=NOW)
        renewed = holder(expires_at=iso(NOW + 60.0))
        second = self.report(cfg=cfg, holders=[renewed], now=NOW + 30.0)
        self.assertEqual(first.call_count + second.call_count, 1)
        self.assert_transient(first if first.call_count else second)

    def test_lock_beyond_lease_plus_margin_alarms_urgent_once(self):
        cfg = self.cfg()
        live = self.report(cfg=cfg, holders=[holder(expires_at=iso(NOW + 30.0))],
                           now=NOW)
        self.assert_transient(live)
        # #10851: the renewed lease (1120) moves the grace to 1180; once it
        # stops being renewed, still transient at 1180, urgent at 1181.
        renewed = holder(expires_at=iso(NOW + 120.0))
        self.report(cfg=cfg, holders=[renewed], now=NOW + 91.0).assert_not_called()
        boundary = self.report(cfg=cfg, holders=[renewed], now=NOW + 180.0)
        boundary.assert_not_called()
        urgent = self.report(cfg=cfg, holders=[renewed], now=NOW + 181.0)
        urgent.assert_called_once()
        body = urgent.call_args.args[3]
        self.assertIn("déjà taguée", body)
        self.assertIn("Aucun second tag", body)
        self.assertIs(urgent.call_args.kwargs.get("urgent"), True)
        self.assertNotIn("transitoire.", body)
        again = self.report(cfg=cfg, holders=[renewed], now=NOW + 182.0)
        again.assert_not_called()

    def test_holder_dead_or_gone_after_information_alarms_urgent(self):
        cfg = self.cfg()
        live = self.report(cfg=cfg, holders=[holder(expires_at=iso(NOW + 30.0))],
                           now=NOW)
        self.assert_transient(live)
        gone = self.report(cfg=cfg, holders=[], now=NOW + 10.0)
        gone.assert_called_once()
        self.assertIs(gone.call_args.kwargs.get("urgent"), True)
        self.assertIn("Détenteur du verrou non lisible", gone.call_args.args[3])

    def test_expired_lease_is_urgent(self):
        send = self.report(holders=[holder(expires_at=iso(NOW - 1.0))])
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)
        self.assertIn("Aucun second tag", send.call_args.args[3])

    def test_other_host_live_lease_is_urgent(self):
        send = self.report(holders=[holder(host=AG2)])
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_blocked_live_lease_is_urgent(self):
        send = self.report(holders=[holder(blocked_reason="manifest")])
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)
        self.assertIn("bloqué : manifest", send.call_args.args[3])

    def test_unreadable_or_missing_expiry_is_urgent(self):
        for expires in ("", "not-a-date"):
            with self.subTest(expires=expires):
                send = self.report(holders=[holder(expires_at=expires)])
                send.assert_called_once()
                self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_no_holders_is_urgent(self):
        send = self.report(holders=[])
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_another_busy_cause_is_not_turned_into_staging_retry(self):
        send = self.report(
            holders=[holder()],
            exception=release_cutoff.ReleaseBusy(
                "target lease refs/heads/main still held after 60s"))
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)
        self.assertIn("Aucun second tag", send.call_args.args[3])


if __name__ == "__main__":
    unittest.main()

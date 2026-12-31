# SPDX-License-Identifier: AGPL-3.0-only
"""#10848: three non-blocking notes of the #10733 review.

A live lease of another declared staging candidate is a handoff like a local
one; only the staging handoff refusals may be excused by a live lease (a
settled request stays urgent); a holder changing state within the grace
continues the same episode (one notice, escalation at the first deadline).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from ameesh import release, release_cutoff
from tests import test_10733_release_busy_transient as base
from tests.test_10733_release_busy_transient import AG1, AG2, NOW, SHA, holder, iso

AG3 = "ameesh-agents-3"


class LiveLockCandidatesTest(unittest.TestCase):

    def test_candidate_host_lease_proves_the_handoff(self):
        found = holder(host=AG2, expires_at=iso(NOW + 30.0))
        self.assertEqual(release._live_staging_lock([found], NOW, AG1, [AG1, " ameesh-agents-2 "]),
                         NOW + 30.0)

    def test_host_outside_the_candidates_is_no_proof(self):
        found = holder(host=AG3)
        self.assertIsNone(release._live_staging_lock([found], NOW, AG1, [AG1, AG2]))

    def test_candidate_expired_or_orphan_lease_is_no_proof(self):
        for found in (holder(host=AG2, expires_at=iso(NOW - 1.0)),
                      holder(host=AG2, active=False, state="held", sha="")):
            with self.subTest(found=found):
                self.assertIsNone(release._live_staging_lock([found], NOW, AG1, [AG2]))


class CandidatesReadTest(unittest.TestCase):

    def project(self, path, name="ameesh"):
        return release_cutoff.ProjectRelease(
            name=name, repo="/unused", target="main", report="bureau",
            staging_executor=path)

    def test_candidates_of_the_project_executor(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "staging.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"candidates": [AG1, AG2]}, handle)
            settings = {"project": "ameesh", "candidates": [AG1, AG2]}
            with mock.patch("ameesh.staging_executor.settings", return_value=settings):
                self.assertEqual(release._staging_candidates(self.project(path)), [AG1, AG2])
                self.assertEqual(release._staging_candidates(self.project(path, "other")), [])
            with mock.patch("ameesh.staging_executor.settings", side_effect=ValueError("bad")):
                self.assertEqual(release._staging_candidates(self.project(path)), [])
        self.assertEqual(release._staging_candidates(self.project("")), [])


class HandoffReportTest(base.ReportTest):
    """Reuses the #10733 harness; every inherited case still holds."""

    def report(self, *args, candidates=(), **kwargs):
        with mock.patch.object(release, "_staging_candidates",
                               return_value=list(candidates)):
            return super().report(*args, **kwargs)

    def test_candidate_host_live_lease_is_transient_information(self):
        self.assert_transient(self.report(holders=[holder(host=AG2)],
                                          candidates=[AG1, AG2]))

    def test_non_candidate_host_live_lease_stays_urgent(self):
        send = self.report(holders=[holder(host=AG3)], candidates=[AG1, AG2])
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)

    def test_handoff_causes_are_excused_by_a_live_lease(self):
        for text in ("staging execution busy; request not replaced",
                     "an unfinished staging request already exists",
                     "staging is running (code 75, single-operator lock)"):
            with self.subTest(text=text):
                self.assert_transient(self.report(
                    cfg=self.cfg(), holders=[holder()],
                    exception=release_cutoff.ReleaseBusy(text)))

    def test_settled_or_other_staging_error_stays_urgent(self):
        for text in ("staging request 1f for aaaaaaaaaaaa ended failed: no new "
                     "request for this commit; resume it once the cause is fixed",
                     "staging request blocked: manifest",
                     "staging candidate would roll back active content"):
            with self.subTest(text=text):
                send = self.report(cfg=self.cfg(), holders=[holder()],
                                   exception=release_cutoff.ReleaseBusy(text))
                send.assert_called_once()
                self.assertIs(send.call_args.kwargs.get("urgent"), True)
                self.assertNotIn("transitoire", send.call_args.args[3])

    def test_holder_state_change_within_grace_keeps_the_episode(self):
        cfg = self.cfg()
        first = self.report(cfg=cfg, now=NOW, holders=[
            holder(state="pending", expires_at=iso(NOW + 30.0))])
        self.assert_transient(first)
        # pending → running (same execution: #10851, the grace follows its
        # lease, 1080 + 60 = 1140), then a new execution inside it: no
        # second notice, and the new holder never extends the deadline.
        running = self.report(cfg=cfg, now=NOW + 20.0, holders=[
            holder(state="running", expires_at=iso(NOW + 80.0))])
        running.assert_not_called()
        relayed = holder(execution="exec-2", state="running",
                         expires_at=iso(NOW + 150.0))
        self.report(cfg=cfg, now=NOW + 60.0, holders=[relayed]).assert_not_called()
        self.report(cfg=cfg, now=NOW + 140.0, holders=[relayed]).assert_not_called()
        urgent = self.report(cfg=cfg, now=NOW + 141.0, holders=[relayed])
        urgent.assert_called_once()
        self.assertIs(urgent.call_args.kwargs.get("urgent"), True)

    def test_new_holder_after_the_deadline_sends_no_second_notice(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        later = holder(execution="exec-3", expires_at=iso(NOW + 330.0))
        # #11584: one notice per version and recipient, whatever the holder.
        self.report(cfg=cfg, now=NOW + 300.0, holders=[later]).assert_not_called()

    def test_same_tag_candidate_sequence_is_cutoff_information(self):
        send = self.report(holders=[holder(host=AG2, sha=SHA)],
                           candidates=[AG1, AG2])
        self.assert_called_once_info(send)
        self.assertIn("Coupure 1.46.0 faite", send.call_args.args[3])


if __name__ == "__main__":
    unittest.main()

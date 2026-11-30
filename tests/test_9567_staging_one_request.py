# SPDX-License-Identifier: AGPL-3.0-only
"""#9567: one staging request per commit; a settled one is resumed, never
re-emitted by the next release pass."""
import time
import unittest
from unittest import mock

from ameesh import release_cutoff, staging_executor as executor
from tests import canon_staging
from tests import test_4880_staging_executor as simulated

SHA = "a" * 40


class OneRequestTest(unittest.TestCase):
    # The simulated executor of #4880, without re-running its own tests.
    setUp = simulated.ExecutorTest.setUp
    record = simulated.ExecutorTest.record
    recent = simulated.ExecutorTest.recent
    run_child = simulated.ExecutorTest.run_child

    def fail_next_attempt(self):
        def failing(argv, env, *_args, **_kwargs):
            self.calls.append((argv, env))
            return 1, False
        executor.role_run._run_under_lease.side_effect = failing

    def release_pass(self):
        """One release pass for the commit, on the real submit."""
        project = release_cutoff.ProjectRelease(
            name="test", repo=self.tmp.name, target="main",
            staging_executor="/fixture/executor.json",
            staging_topology=canon_staging.topology())
        with mock.patch.object(executor, "settings", return_value=self.options), \
                mock.patch("ameesh.config.load", return_value=self.cfg), \
                mock.patch.object(release_cutoff, "staging_holders", return_value=[]):
            return release_cutoff.run_staging(project, SHA, [7], state_dir=self.tmp.name,
                                              db=self.db)

    def test_n_passes_with_a_failed_preflight_emit_one_request(self):
        self.request = None
        first = self.release_pass()
        self.assertTrue(first["queued"])
        ident = first["request"]
        self.fail_next_attempt()
        self.assertEqual(executor.tick(self.db, self.cfg, self.options)["state"],
                         "failed")
        for _ in range(5):
            with self.assertRaises(release_cutoff.ReleaseBusy) as caught:
                self.release_pass()
            self.assertIn("ended failed", str(caught.exception))
            self.assertIn("resume %s" % ident, str(caught.exception))
            self.assertEqual(self.request["request"], ident)
            self.assertEqual(self.request["state"], "failed")
            self.assertEqual(executor.tick(self.db, self.cfg, self.options),
                             {"state": "idle"})
        # Only the first attempt ever ran: no pass re-armed the commit.
        self.assertEqual(len([argv for argv, _ in self.calls if argv[0] == "bash"]), 1)

    def test_submit_refuses_a_failed_or_cancelled_request_of_the_same_commit(self):
        for state in ("failed", executor.CANCELLED):
            self.request = dict(request="request-1", sha=SHA, state=state,
                                host="host-a", run="run-a", reason="echec du preflight")
            with self.assertRaises(executor.RequestSettled) as caught:
                executor.submit(self.db, self.cfg, self.options, SHA)
            self.assertIs(caught.exception.request, self.request)
            self.assertEqual(self.request["state"], state)

    def test_an_expiry_after_a_refusal_stays_the_alarm(self):
        self.request = dict(request="request-1", sha=SHA, state=executor.EXPIRED,
                            last_blocked_reason="forge CI: pending")
        with self.assertRaisesRegex(executor.RequestSettled, "forge CI: pending"):
            executor.submit(self.db, self.cfg, self.options, SHA)

    def test_an_expiry_no_candidate_took_is_reopened_as_the_same_request(self):
        self.request = dict(request="request-1", sha=SHA, state=executor.EXPIRED,
                            included=[7], deadline=time.time() - 10)
        queued = executor.submit(self.db, self.cfg, self.options, SHA)
        self.assertEqual(queued["request"], "request-1")
        self.assertEqual(queued["state"], "pending")
        self.assertEqual(queued["included"], [7])
        self.assertEqual(queued["reopened"], 1)
        self.assertGreater(queued["deadline"], time.time())
        self.assertIs(self.request, queued)

    def test_another_commit_still_gets_its_own_request(self):
        self.request = dict(request="request-1", sha=SHA, state="failed",
                            host="host-a", run="run-a")
        queued = executor.submit(self.db, self.cfg, self.options, "b" * 40)
        self.assertNotEqual(queued["request"], "request-1")
        self.assertEqual(queued["previous_run"], "run-a")

    def test_resume_reopens_the_same_request_with_its_quiescence(self):
        self.request = dict(request="request-1", sha=SHA, state="failed",
                            host="host-a", run="run-a", included=[7], exit=1,
                            reason="echec du preflight")
        data = executor.resume(self.db, self.cfg, self.options, "request-1",
                               reason="AG1 verifier repaired", actor="agent:pilot")
        self.assertIs(self.request, data)
        self.assertEqual(data["request"], "request-1")
        self.assertEqual(data["state"], "pending")
        self.assertEqual(data["previous_run"], "run-a")
        self.assertEqual(data["resumed_by"], "agent:pilot")
        self.assertEqual(data["resume_reason"], "AG1 verifier repaired")
        self.assertNotIn("reason", data)
        self.assertNotIn("exit", data)
        self.assertEqual(executor.tick(self.db, self.cfg, self.options)["state"],
                         "completed")
        self.assertEqual(self.calls[0][1]["STAGING_PREVIOUS_RUN"], "run-a")

    def test_resume_refuses_an_unsettled_or_foreign_request(self):
        with self.assertRaisesRegex(RuntimeError, "not settled"):
            executor.resume(self.db, self.cfg, self.options, "request-1",
                            reason="x", actor="agent:pilot")
        self.request["state"] = "failed"
        with self.assertRaisesRegex(RuntimeError, "not the current"):
            executor.resume(self.db, self.cfg, self.options, "other",
                            reason="x", actor="agent:pilot")
        with self.assertRaisesRegex(ValueError, "reason"):
            executor.resume(self.db, self.cfg, self.options, "request-1",
                            reason=" ", actor="agent:pilot")
        executor.ExecutionLease.return_value.acquire.return_value = None
        with self.assertRaisesRegex(RuntimeError, "busy"):
            executor.resume(self.db, self.cfg, self.options, "request-1",
                            reason="x", actor="agent:pilot")
        self.assertEqual(self.request["state"], "failed")


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
import argparse
import subprocess
import unittest
from unittest import mock

from ameesh import freeze_detach, mesh_cli, work


class DetachedFreezeTest(unittest.TestCase):
    def args(self, **kw):
        values = dict(id=42, kind="frozen", sha="a" * 40, verdict=None,
                      note="", actor="author", repo="/a repo", prevalidation_map="",
                      prevalidation_budget=12.5, no_static_checks=None,
                      supersedes=[3, 5], detach=True)
        values.update(kw)
        return argparse.Namespace(**values)

    @mock.patch("ameesh.freeze_detach.subprocess.run")
    def test_launch_preserves_options_and_disables_expansion(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict("os.environ", {"AGENT_MAIL_NAME": "author",
                                            "AMEESH_DSN": "secret"}, clear=True):
            unit = freeze_detach.launch(self.args(), "literal ${HOME}")
        command = run.call_args.args[0]
        self.assertIn("--expand-environment=no", command)
        self.assertIn("--setenv=AMEESH_DSN", command)
        self.assertNotIn("secret", " ".join(command))
        self.assertIn("--note=literal ${HOME}", command)
        self.assertIn("--repo=/a repo", command)
        self.assertIn("--prevalidation-budget=12.5", command)
        self.assertIn("--supersedes=3", command)
        self.assertIn("--supersedes=5", command)
        self.assertTrue(unit.startswith("ameesh-freeze-42-"))
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    @mock.patch("ameesh.freeze_detach.subprocess.run")
    def test_failure_and_timeout_are_not_success(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "no user manager")
        with self.assertRaisesRegex(work.WorkError, "no user manager"):
            freeze_detach.launch(self.args(), "")
        run.side_effect = subprocess.TimeoutExpired("systemd-run", 10)
        with self.assertRaisesRegex(work.WorkError, "status unknown.*before retrying"):
            freeze_detach.launch(self.args(), "")

    @mock.patch("ameesh.freeze_detach.subprocess.run")
    def test_only_freezes_can_be_detached(self, run):
        with self.assertRaisesRegex(work.WorkError, "only applies"):
            freeze_detach.launch(self.args(kind="verdict"), "")
        run.assert_not_called()

    @mock.patch("ameesh.freeze_detach.launch", return_value="unit-42")
    @mock.patch("ameesh.mesh_cli._open", side_effect=AssertionError("foreground database"))
    def test_dispatch_does_not_wait_for_database_or_claim_freeze(self, _open, launch):
        with mock.patch("builtins.print") as output:
            self.assertEqual(mesh_cli.cmd_work(None, self.args(work_command="milestone")), 0)
        self.assertIn("not yet recorded", output.call_args.args[0])
        launch.assert_called_once()


from ameesh import storage
from .support import PgTestCase


class RecentTurnsTest(PgTestCase):
    def test_limit_applies_per_agent_after_excluding_non_turns(self):
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, turn, turn_id, recorded_at) VALUES "
            "('a', 'codex', 'normal', 'a-old', now() - interval '3 seconds'),"
            "('a', 'codex', 'normal', 'a-new', now() - interval '2 seconds'),"
            "('a', 'codex', 'sonde-executeur', 'probe', now()),"
            "('b', 'codex', 'normal', 'b-old', now() - interval '3 seconds'),"
            "('b', 'codex', 'normal', 'b-new', now() - interval '1 second'),"
            "('b', 'codex', 'provider-response', 'relay', now())")
        rows = storage.of(self.db).turn_costs.last_turns(['b', 'a', 'a'], count=1)
        self.assertEqual([(r['agent'], r['turn_id']) for r in rows],
                         [('a', 'a-new'), ('b', 'b-new')])


if __name__ == "__main__":
    unittest.main()

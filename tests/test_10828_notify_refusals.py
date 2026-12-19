# SPDX-License-Identifier: AGPL-3.0-only
"""A durable projection refusal must not consume the next pass's writes."""
from unittest import mock
from pathlib import Path

from ameesh import plan_github as pg, work
from .test_l126_issues import _Base, PUBLIC


class ProjectionRefusalsTest(_Base):
    def test_existing_body_refusal_does_not_spend_next_pass_and_recovers(self):
        first = work.add(self.db, title="First", app="web")
        self.project()
        issue = self.issue(PUBLIC, "First")
        issue["body"] += "\nprivate-example"
        work.close(self.db, first["id"], abandoned=True)
        second = work.add(self.db, title="Second", app="web")
        guard = pg.Guard(exclude_terms=("private-example",))
        run = self.gh.run

        def guarded_run(argv, stdin=None, timeout=None):
            if argv[:3] == ["api", "-X", "PATCH"] and "private-example" in (stdin or ""):
                return 1, "", "publication refused: excluded content"
            return run(argv, stdin, timeout)

        self.gh.run = guarded_run

        def project_limited(limit=1):
            writes = pg._Writes(self.gh, writes_per_pass=limit, write_interval=0)
            with mock.patch.object(pg, "make_guard", return_value=guard), \
                 mock.patch.object(pg, "_writes_for", return_value=writes):
                report = self.project()
            return report, writes

        report, writes = project_limited()
        self.assertIsNotNone(self.gh.issue(PUBLIC, "Second"))
        self.assertEqual(len(report["durable_refusals"]), 1)
        fingerprint = report["durable_refusals"][0]["fingerprint"]
        checkpoint = (Path(self.state) / "github-projection-refusals.json").read_text()
        self.assertIn(fingerprint, checkpoint)
        self.assertNotIn("private-example", checkpoint)
        self.assertEqual(writes.writes, 1)  # useful second issue, not first
        self.assertIsNotNone(self.gh.issue(PUBLIC, "Second"))
        self.assertEqual(issue["state"], "open")
        work.add(self.db, title="Third", app="web")
        report, writes = project_limited()
        self.assertEqual(report["durable_refusals"], [])
        self.assertEqual(writes.writes, 1)
        self.assertIsNotNone(self.gh.issue(PUBLIC, "Third"))
        self.assertEqual(issue["state"], "open")
        self.assertEqual(report["errors"], [])
        issue["body"] += " changed"
        report, _ = project_limited()
        self.assertNotEqual(report["durable_refusals"][0]["fingerprint"], fingerprint)
        self.assertEqual(issue["state"], "open")
        issue["body"] = issue["body"].replace("private-example", "safe")
        report, writes = project_limited(limit=3)
        self.assertEqual(issue["state"], "closed", report)
        self.assertGreaterEqual(writes.writes, 1)
        self.assertEqual(report["errors"], [])

    def test_missing_delivery_stage_does_not_retry_reference_until_fixed(self):
        lot = work.add(self.db, title="Restored", app="web")
        self.project()
        self.db.execute("UPDATE work_items SET issue_ref = NULL, state = 'merged' WHERE id = %s",
                        (lot["id"],))
        item = work.get(self.db, lot["id"])
        item["workflow_stage"] = None  # restored historical row
        first = self.project(feed=[item])
        self.assertEqual(first["durable_refusals"][0]["action"], "issue-ref-state")
        self.assertEqual(first["errors"], [])
        self.assertIsNone(work.get(self.db, lot["id"])["issue_ref"])
        second = self.project(feed=[item])
        self.assertEqual(second["durable_refusals"], [])
        self.assertEqual(second["errors"], [])
        item["workflow_stage"] = "merged"
        self.project(feed=[item])
        self.assertIsNotNone(work.get(self.db, lot["id"])["issue_ref"])

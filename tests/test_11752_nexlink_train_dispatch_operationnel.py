# SPDX-License-Identifier: AGPL-3.0-only
"""#11752: un workflow_dispatch opérationnel rouge (Provision a page's server)
lancé sur la tête du train ne la rend pas non prouvée ; un dispatch de suite
due rouge la retient toujours (canon §3, §11 bis) — vrai Git, fausse CI."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh import train_ci
from ameesh.modules.nexlink import packet_ci
from ameesh.modules.nexlink import release as nx

SUITES = (
    ("backend-suite", "Backend suite", 10, "lot/backend-suite"),
    ("website-suite", "Website suite", 11, "lot/website-suite"),
    ("scripts-suite", "Scripts suite", 12, "lot/scripts-suite"),
    ("sync-checks", "Sync checks", 13, "lot/sync-checks"),
    ("rollback-checks", "Rollback checks", 14, "lot/rollback-checks"),
)
PARTS = {context: "success" for _slug, _name, _run, context in SUITES}
OPERATIONAL = "Provision a page's server"


def run(workflow, run_id, conclusion, event="workflow_dispatch", jobs=None):
    return {"id": run_id, "url": "https://example/runs/%d" % run_id,
            "workflow": workflow, "event": event, "conclusion": conclusion,
            "jobs": jobs or [{"name": "suite", "status": "completed",
                              "conclusion": conclusion}]}


class TrainDispatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        (self.repo / "base").write_text("base")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        (self.repo / "lot").write_text("lot")
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        for slug, name, _run_id, _context in SUITES:
            (workflows / ("%s.yml" % slug)).write_text(
                "name: %s\non: workflow_dispatch\n" % name)
        (workflows / "provision.yml").write_text(
            "name: %s\non: workflow_dispatch\n" % OPERATIONAL)
        self.git("add", ".")
        self.git("commit", "-qm", "Integration train\n\n{\"target\": \"develop\"}")
        self.head = self.git("rev-parse", "HEAD")
        self.project = rc.ProjectRelease("nexlink", str(self.repo), target="develop",
                                         github="acme/nexlink", model="nexlink")
        self.due = [train_ci.DueWorkflow(".github/workflows/%s.yml" % slug, context)
                    for slug, _name, _run_id, context in SUITES]
        self.runs = [run(name, run_id, "success")
                     for _slug, name, run_id, _context in SUITES]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True,
                                       stderr=subprocess.STDOUT).strip()

    def reading(self, **changes):
        base = {"green": False, "acceptable": False, "negative": [],
                "inconclusive": [], "pending": [], "failed": [], "missing": [],
                "unconcluded": [], "statuses": dict(PARTS),
                "events": {name: "workflow_dispatch"
                           for _slug, name, _run_id, _context in SUITES}}
        base.update(changes)
        return base

    def proof(self, reading):
        suite = {"head": self.head, "runs": self.runs}

        def resolve(contract, plan, *, repo, cache=None):
            self.assertEqual(plan["base"], self.git("rev-parse", "%s^1" % plan["head"]))
            return tuple(self.due)
        with mock.patch.object(rc, "suite_reading", return_value=suite), \
                mock.patch.object(packet_ci.Nexlink, "resolve", resolve):
            return nx.tree_green(self.project, self.head, reading)

    def test_green_head_with_a_red_operational_dispatch_is_proven(self):
        """Témoin 1 : tête verte plus un dispatch opérationnel rouge, prouvée."""
        self.runs.append(run(
            OPERATIONAL, 53205350356, "failure",
            jobs=[{"name": "Check the machine size", "status": "completed",
                   "conclusion": "failure"}]))
        reading = self.reading(
            negative=[OPERATIONAL], failed=[OPERATIONAL],
            events={name: "workflow_dispatch"
                    for _slug, name, _run_id, _context in SUITES}
            | {OPERATIONAL: "workflow_dispatch"})
        proof = self.proof(reading)
        self.assertIsNotNone(proof)
        self.assertTrue(proof["train"])
        self.assertEqual(proof["required"], sorted(PARTS))
        self.assertEqual(sorted(row["id"] for row in proof["runs"]), [10, 11, 12, 13, 14])
        self.assertNotIn(OPERATIONAL, [row["workflow"] for row in proof["runs"]])
        self.assertIn("train commit %s carries its packet CI, green" % self.head[:12],
                      nx.tree_proof_text(self.head, proof))

    def test_a_red_due_suite_dispatch_is_not_proven(self):
        """Témoin 2 : un dispatch de suite due rouge, non prouvée."""
        self.runs = [row for row in self.runs if row["workflow"] != "Website suite"]
        self.runs.append(run("Website suite", 21, "failure"))
        reading = self.reading(
            negative=["Website suite"], failed=["Website suite"],
            events={name: "workflow_dispatch"
                    for _slug, name, _run_id, _context in SUITES})
        self.assertIsNone(self.proof(reading))

    def test_cb5518982_case_is_replayed(self):
        """Témoin 3 : cas cb5518982 rejoué (run 53205350356 rouge, job infra)."""
        self.runs.append(run(
            OPERATIONAL, 53205350356, "failure",
            jobs=[{"name": "Check the machine size", "status": "completed",
                   "conclusion": "failure"}]))
        reading = self.reading(
            negative=[OPERATIONAL], failed=[OPERATIONAL],
            events={name: "workflow_dispatch"
                    for _slug, name, _run_id, _context in SUITES}
            | {OPERATIONAL: "workflow_dispatch"})
        self.assertEqual(rc.ci_state_text(reading), "rouge")
        proof = self.proof(reading)
        self.assertIsNotNone(proof)
        self.assertTrue(proof["train"])
        self.assertEqual(proof["head"], self.head)
        self.assertEqual(proof["tree"], self.git("rev-parse", "%s^{tree}" % self.head))
        self.assertEqual(sorted(row["id"] for row in proof["runs"]), [10, 11, 12, 13, 14])
        self.assertEqual(sorted(reading["statuses"]), sorted(PARTS))
        self.assertIn("green", nx.tree_proof_text(self.head, proof))


if __name__ == "__main__":
    unittest.main()

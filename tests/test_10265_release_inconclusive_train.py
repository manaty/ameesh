# SPDX-License-Identifier: AGPL-3.0-only
"""#10265: a check that declares its failure non-conclusive (Docs gate, shallow
history) is not a proven red, and a Nexlink train commit promoted as is on
develop is green by its own packet CI (canon §3, §11 bis) — real Git, fake CI."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import plan_github, train_ci
from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import packet_ci
from ameesh.modules.nexlink import release as nx
from ameesh.train import PublicationRefused, TrainError

PARTS = {"lot/backend-suite": "success", "lot/website-suite": "success"}


def run(workflow, run_id, conclusion, event="workflow_dispatch"):
    return {"id": run_id, "url": "https://example/runs/%d" % run_id,
            "workflow": workflow, "event": event, "conclusion": conclusion,
            "jobs": [{"name": "suite", "status": "completed", "conclusion": conclusion}]}


class TrainProofTest(unittest.TestCase):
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
        (workflows / "backend-suite.yml").write_text("name: Backend suite\non: workflow_dispatch\n")
        (workflows / "website-suite.yml").write_text("name: 'Website suite'\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Integration train\n\n{\"target\": \"develop\"}")
        self.head = self.git("rev-parse", "HEAD")
        self.project = rc.ProjectRelease("nexlink", str(self.repo), target="develop",
                                         github="acme/nexlink", model="nexlink")
        self.runs = [run("Backend suite", 10, "success"), run("Website suite", 11, "success"),
                     run("Backend suite", 20, "", event="push"),
                     run("Docs gate", 21, "failure", event="push")]
        #: the parts the train's own selector makes due (review cx2 #251805)
        self.due = [train_ci.DueWorkflow(".github/workflows/%s.yml" % name[4:], name)
                    for name in sorted(PARTS)]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True,
                                       stderr=subprocess.STDOUT).strip()

    def reading(self, **changes):
        base = {"green": False, "acceptable": False, "negative": [], "inconclusive": [],
                "pending": ["Backend suite"], "failed": [], "missing": [], "unconcluded": [],
                "statuses": dict(PARTS)}
        base.update(changes)
        return base

    def proof(self, reading, sha=None):
        suite = {"head": self.head, "runs": self.runs}

        def resolve(contract, plan, *, repo, cache=None):
            self.assertEqual(plan["base"], self.git("rev-parse", "%s^1" % plan["head"]))
            if isinstance(self.due, Exception):
                raise self.due
            return tuple(self.due)
        with mock.patch.object(rc, "suite_reading", return_value=suite), \
                mock.patch.object(packet_ci.Nexlink, "resolve", resolve):
            return nx.tree_green(self.project, sha or self.head, reading)

    def test_the_incident_head_is_green_once_the_docs_gate_is_non_conclusive(self):
        proof = self.proof(self.reading(inconclusive=["Docs gate"]))
        self.assertTrue(proof["train"])
        self.assertEqual(proof["head"], self.head)
        self.assertEqual(proof["required"], sorted(PARTS))
        self.assertEqual([r["id"] for r in proof["runs"]], [10, 11])
        self.assertIn("train commit %s carries its packet CI" % self.head[:12],
                      nx.tree_proof_text(self.head, proof))

    def test_a_red_workflow_the_train_did_not_run_retains_the_head(self):
        self.assertIsNone(self.proof(self.reading(negative=["Docs gate"])))

    def test_a_green_dispatch_outside_the_due_parts_never_excuses_its_push_red(self):
        """B d'ameesh-dev3 (#251851) : un Docs gate dispatché à la main."""
        self.runs.append(run("Docs gate", 22, "success"))
        self.assertIsNone(self.proof(self.reading(negative=["Docs gate"])))
        self.assertIsNone(self.proof(self.reading(pending=["Docs gate"])))

    def test_a_red_push_run_of_a_proven_workflow_does_not(self):
        self.assertTrue(self.proof(self.reading(negative=["Backend suite"]))["train"])

    def test_a_running_workflow_the_train_did_not_run_waits(self):
        self.assertIsNone(self.proof(self.reading(pending=["Docs gate"])))

    def test_a_red_or_absent_part_never_proves(self):
        self.assertIsNone(self.proof(self.reading(
            statuses=dict(PARTS, **{"lot/website-suite": "failed"}))))
        self.assertIsNone(self.proof(self.reading(statuses={})))
        self.assertIsNone(self.proof(self.reading(missing=["lot/"])))

    def test_a_red_dispatched_run_never_proves(self):
        self.runs.append(run("Website suite", 12, "failure"))
        self.assertIsNone(self.proof(self.reading()))

    def test_a_due_part_without_its_status_never_proves(self):
        # review cx2 #251805: one `lot/*` success is not the packet CI
        self.due.append(train_ci.DueWorkflow(".github/workflows/website-suite.yml",
                                             "lot/mobile-suite"))
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))

    def test_a_due_part_without_its_dispatched_run_never_proves(self):
        self.runs = [r for r in self.runs if r["id"] != 11]
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))
        self.runs = [r for r in self.runs if r["event"] != "workflow_dispatch"]
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))

    def test_an_unproven_or_empty_selection_never_proves(self):
        self.due = TrainError("the due parts of the packet cannot be proven")
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))
        self.due = PublicationRefused("no due part")
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))
        self.due = []
        self.assertIsNone(self.proof(self.reading(inconclusive=["Docs gate"])))

    def test_only_a_train_commit_proves_itself(self):
        (self.repo / "other").write_text("x")
        self.git("add", ".")
        self.git("commit", "-qm", "Merge branch 'feature' into develop")
        self.assertIsNone(self.proof(self.reading(), sha=self.git("rev-parse", "HEAD")))


class DeclaredInconclusiveTest(unittest.TestCase):
    def setUp(self):
        self.project = rc.ProjectRelease("nexlink", ".", target="develop",
                                         github="acme/nexlink", model="nexlink")
        self.suite = {"head": "a" * 40, "runs": [run("Docs gate", 21, "failure", event="push")]}
        # B d'ameesh-dev3 : l'id du job (7) n'est pas celui du check run (70).
        check = "https://api.github.com/repos/acme/nexlink/check-runs/%d"
        self.jobs = [{"id": 7, "name": "docs", "conclusion": "failure",
                      "check_run_url": check % 70},
                     {"id": 8, "name": "lint", "conclusion": "success",
                      "check_run_url": check % 80}]
        self.notes = {70: [{"title": "", "message": "Process completed with exit code 2."}]}
        #: B cx2 #251844: jobs served by pages of this size (GitHub: 100)
        self.page_size = 100
        self.total = None

    def gh(self, gh, argv, stdin=None):
        path = argv[1].split("?")[0].split("/")
        if path[-1] == "jobs":
            self.assertEqual(path[-2], "21")
            query = dict(item.split("=") for item in argv[1].split("?")[1].split("&"))
            page = int(query["page"])
            rows = self.jobs[(page - 1) * self.page_size:page * self.page_size]
            total = len(self.jobs) if self.total is None else self.total
            return {"total_count": total, "jobs": rows}
        self.assertEqual(path[-1], "annotations")
        return self.notes[int(path[-2])]

    def read(self, **changes):
        reading = {"runs": 3, "green": False, "acceptable": False, "negative": ["Docs gate"],
                   "failed": ["Docs gate"], "inconclusive": [], "pending": [], "missing": [],
                   "unconcluded": [], "required_negative": []}
        reading.update(changes)
        with mock.patch.object(rc.radar, "commit_suite", return_value=self.suite), \
                mock.patch.object(plan_github, "_json", side_effect=self.gh), \
                mock.patch.object(plan_github, "Gh"):
            return rc.declared_inconclusive(self.project, "a" * 40, reading)

    def test_an_undeclared_failure_stays_a_proven_red(self):
        reading = self.read()
        self.assertEqual(reading["negative"], ["Docs gate"])
        self.assertFalse(rc.reading_is_green(reading))

    def test_a_declared_failure_is_non_conclusive(self):
        self.notes[70].append({"title": "inconclusive", "message": "shallow history"})
        reading = self.read()
        self.assertEqual(reading["negative"], [])
        self.assertEqual(reading["inconclusive"], ["Docs gate"])
        self.assertEqual(reading["declared_inconclusive"], ["Docs gate"])
        self.assertTrue(rc.reading_is_green(reading))
        self.assertEqual(rc.ci_state_text(reading), "verte")

    def test_every_failed_job_must_declare_it(self):
        self.jobs[1]["conclusion"] = "failure"
        self.notes[70].append({"title": "inconclusive"})
        self.notes[80] = []
        self.assertEqual(self.read()["negative"], ["Docs gate"])

    def test_a_failed_job_on_a_later_page_stays_a_proven_red(self):
        # B cx2 #251844: the declared job on page 1, a real failure on page 2
        self.page_size = 1
        self.jobs[1]["conclusion"] = "failure"
        self.notes[70].append({"title": "inconclusive"})
        self.notes[80] = []
        self.assertEqual(self.read()["negative"], ["Docs gate"])
        # every page declared: non-conclusive, all pages read
        self.notes[80] = [{"title": "inconclusive"}]
        self.assertEqual(self.read()["negative"], [])

    def test_an_incomplete_job_listing_is_transient(self):
        self.notes[70].append({"title": "inconclusive"})
        self.total = 3
        with self.assertRaises(rc.TransientReleaseError):
            self.read()

    def test_a_timed_out_or_cancelled_job_must_declare_it(self):
        self.notes[70].append({"title": "inconclusive"})
        self.notes[80] = []
        for conclusion in ("timed_out", "cancelled"):
            self.jobs[1]["conclusion"] = conclusion
            self.assertEqual(self.read()["negative"], ["Docs gate"], conclusion)

    def test_a_required_red_is_never_reclassified(self):
        self.notes[70].append({"title": "inconclusive"})
        reading = self.read(required_negative=["Docs gate"])
        self.assertEqual(reading["negative"], ["Docs gate"])

    def test_still_running_head_is_not_green(self):
        self.notes[70].append({"title": "inconclusive"})
        self.assertFalse(rc.reading_is_green(self.read(pending=["Backend suite"])))

    def test_a_check_run_of_another_repository_is_never_read(self):
        self.jobs[0]["check_run_url"] = "https://api.github.com/repos/evil/x/check-runs/70"
        self.notes[70].append({"title": "inconclusive"})
        self.assertEqual(self.read()["negative"], ["Docs gate"])

    def test_unreadable_annotations_are_transient(self):
        def broken(gh, argv, stdin=None):
            raise plan_github.GithubError("503")
        with mock.patch.object(rc.radar, "commit_suite", return_value=self.suite), \
                mock.patch.object(plan_github, "_json", side_effect=broken), \
                mock.patch.object(plan_github, "Gh"), \
                self.assertRaises(rc.TransientReleaseError):
            rc.declared_inconclusive(self.project, "a" * 40,
                                     {"negative": ["Docs gate"], "runs": 1})


if __name__ == "__main__":
    unittest.main()

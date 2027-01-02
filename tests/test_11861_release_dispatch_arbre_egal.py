# SPDX-License-Identifier: AGPL-3.0-only
"""#11861: à arbre égal, le plan d'arbre final reste calculé ; seules les parts
dont le même workflow a un run vert sur un commit au même arbre sont retirées
(jamais les parts SQL ancrées sur main, jamais une preuve vide). Un arbre
différent garde son plan et son rang ; la preuve réutilisée sert aussi un
delta d'atterrissage."""
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx

SUITE_NAMES = ("zero", "one", "two", "three")


def run(workflow, run_id, conclusion="success", event="push"):
    return {"id": run_id, "url": "https://example/runs/%d" % run_id,
            "workflow": workflow, "event": event, "conclusion": conclusion,
            "jobs": [{"name": "suite", "status": "completed",
                      "conclusion": conclusion}]}


class EqualTreeDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        for index, suffix in enumerate(SUITE_NAMES):
            (workflows / ("suite-%d.yml" % index)).write_text(
                "name: Suite %s\non: workflow_dispatch\n" % suffix)
        (self.repo / "base").write_text("base")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "main")
        self.git("checkout", "-q", "develop")
        (self.repo / "develop").write_text("develop")
        self.git("add", ".")
        self.git("commit", "-qm", "develop")
        self.head = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        self.cfg = types.SimpleNamespace(
            state_dir=os.path.join(self.temp.name, "state"))
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop",
            github="acme/nexlink", model="nexlink")
        for name, value in (
                ("compiled_rules", (object(), types.SimpleNamespace(commit="d" * 40))),
                ("cutoff_slot", (1000, "23:00")),
                ("fetch", None)):
            patcher = mock.patch.object(rc, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("ensure_ref", "release_tags"):
            value = {} if name == "release_tags" else None
            patcher = mock.patch.object(nx, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True,
            stderr=subprocess.STDOUT).strip()

    def state(self, sha, *, head=None, base=None, tree_green=None):
        pending = dict(
            schema=rc.SCHEMA, project="nexlink", version="11w",
            tag="release-11w", integration="integration/release-11w",
            head=head or self.head, base=base or self.head, main=self.base,
            sha=sha, cutoff_at=100, label="11:00", previous=self.base,
            empty=False, tree_green=tree_green,
            handoff_preflight={
                "migrations": [], "migration_safety": [],
                "staging_migration_guard": True,
                "migration_inventory": nx.INVENTORY_LEDGER,
                "migration_sha": sha,
            })
        rc.save_state(self.cfg, {
            "schema": rc.SCHEMA,
            "projects": {"nexlink": {"pending_nexlink": pending}}})
        return pending

    def run_execute(self, calls, close, *, parts=None, suite_runs=None):
        if parts is None:
            parts = [{"workflow": "suite-0.yml"}, {"workflow": "suite-1.yml"}]
        plan = {"parts": parts, "max_inflight": 2}

        def step(project, pending, workflow, *, staging, save, now):
            calls.append((workflow, staging))
            return staging  # an unproven final-tree part stays pending

        with mock.patch.object(nx, "ci_plan", return_value=plan) as ci_plan, \
                mock.patch.object(nx, "workflow_step", side_effect=step), \
                mock.patch.object(nx, "publish", return_value="https://example/pr/1"), \
                mock.patch.object(nx, "migration_gate", return_value={}), \
                mock.patch.object(nx, "_close", side_effect=close), \
                mock.patch.object(rc, "suite_reading",
                                  return_value={"runs": suite_runs or []}) as suite:
            report = rc.execute(self.cfg, None, self.project, now=100000)
        return report, ci_plan, suite

    def test_equal_tree_keeps_plan_but_reuses_proven_parts(self):
        """Témoin : tête develop verte, l'arbre final coupe le plan mais réutilise
        les parts dont le workflow a un run vert sur le même arbre."""
        sha = nx.merge_candidate(self.project, self.head, self.base,
                                 version="11w", cutoff_at=100)
        self.assertTrue(rc.same_tree(self.repo, sha, self.head))
        self.state(sha)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        report, ci_plan, suite = self.run_execute(
            calls, close, suite_runs=[run("Suite zero", 10), run("Suite one", 11)])
        ci_plan.assert_called_once()
        suite.assert_called_once_with(self.project, self.head)
        self.assertEqual(report, {"result": "reached-close"})
        self.assertTrue(closed)
        self.assertTrue(calls)
        self.assertTrue(all(staging for _workflow, staging in calls), calls)
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertEqual(saved["ci_parts"], [])
        self.assertEqual(saved["ci_reuse"]["head"], self.head)
        self.assertEqual(saved["ci_reuse"]["tree"], self.tree)
        self.assertEqual(saved["ci_reuse"]["workflows"],
                         ["suite-0.yml", "suite-1.yml"])
        self.assertEqual({row["workflow"] for row in saved["ci_reuse"]["runs"]},
                         {"Suite zero", "Suite one"})

    def test_partial_proof_keeps_unproven_and_anchored_parts(self):
        """Plan due ⊄ parts de la tête : les parts non prouvées ou ancrées sur
        main restent dans le plan et sont dispatchées dans leur ordre."""
        self.git("commit", "--allow-empty", "-qm", "same tree")
        develop_head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), self.tree)
        sha = nx.merge_candidate(self.project, develop_head, self.base,
                                 version="11w", cutoff_at=100)
        self.assertTrue(rc.same_tree(self.repo, sha, develop_head))
        proof = {"head": self.head, "tree": self.tree,
                 "required": ["Suite zero", "Suite one"],
                 "runs": [run("Suite zero", 10), run("Suite one", 11)]}
        self.state(sha, head=develop_head, base=develop_head, tree_green=proof)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        parts = [
            {"workflow": "suite-0.yml"},
            {"workflow": "suite-1.yml", "anchor_input": "landing_target"},
            {"workflow": "suite-2.yml"},
            {"workflow": "suite-3.yml"},
        ]
        report, ci_plan, suite = self.run_execute(
            calls, close, parts=parts)
        ci_plan.assert_called_once()
        suite.assert_not_called()
        self.assertEqual(report["result"], "waiting-ci")
        self.assertFalse(closed)
        self.assertEqual(calls, [("suite-1.yml", False), ("suite-2.yml", False)])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertEqual([part["workflow"] for part in saved["ci_parts"]],
                         ["suite-1.yml", "suite-2.yml", "suite-3.yml"])
        self.assertEqual(saved["ci_parts"][0].get("anchor_input"), "landing_target")
        self.assertEqual(saved["ci_reuse"]["workflows"], ["suite-0.yml"])
        self.assertEqual([row["workflow"] for row in saved["ci_reuse"]["runs"]],
                         ["Suite zero"])

    def test_different_tree_keeps_plan_and_dispatch_rank(self):
        """Cas négatif : un arbre différent garde le plan et l'ordre du planner."""
        self.git("checkout", "-q", "main")
        (self.repo / "main-only").write_text("main")
        self.git("add", ".")
        self.git("commit", "-qm", "main only")
        main = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "develop")
        sha = nx.merge_candidate(self.project, self.head, main,
                                 version="11w", cutoff_at=100)
        self.assertFalse(rc.same_tree(self.repo, sha, self.head))
        self.state(sha)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        parts = [{"workflow": "suite-%d.yml" % n} for n in range(4)]
        report, ci_plan, suite = self.run_execute(
            calls, close, parts=parts,
            suite_runs=[run("Suite zero", 10), run("Suite one", 11)])
        ci_plan.assert_called_once()
        suite.assert_not_called()
        self.assertEqual(report["result"], "waiting-ci")
        self.assertFalse(closed)
        self.assertEqual(calls, [("suite-0.yml", False), ("suite-1.yml", False)])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertNotIn("ci_reuse", saved)
        self.assertEqual([part["workflow"] for part in saved["ci_parts"]],
                         ["suite-0.yml", "suite-1.yml", "suite-2.yml", "suite-3.yml"])

    def test_empty_proof_is_refused(self):
        """Preuve vide (aucun run vert) : aucune part retirée, plan complet."""
        sha = nx.merge_candidate(self.project, self.head, self.base,
                                 version="11w", cutoff_at=100)
        proof = {"head": self.head, "tree": self.tree, "runs": []}
        self.state(sha, tree_green=proof)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        parts = [{"workflow": "suite-0.yml"}, {"workflow": "suite-1.yml"}]
        report, ci_plan, suite = self.run_execute(calls, close, parts=parts)
        ci_plan.assert_called_once()
        suite.assert_not_called()
        self.assertEqual(report["result"], "waiting-ci")
        self.assertFalse(closed)
        self.assertEqual(calls, [("suite-0.yml", False), ("suite-1.yml", False)])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertNotIn("ci_reuse", saved)
        self.assertEqual([part["workflow"] for part in saved["ci_parts"]],
                         ["suite-0.yml", "suite-1.yml"])

    def test_landing_retag_accepts_reused_and_dispatched_evidence(self):
        reuse_run = {"workflow": "Suite zero", "id": 10,
                     "url": "https://example/runs/10"}
        part_run = {"headSha": "a" * 40,
                    "headBranch": "integration/release-11w",
                    "event": "workflow_dispatch", "status": "completed",
                    "conclusion": "success", "databaseId": 20,
                    "url": "https://example/runs/20"}
        pending = {"sha": "a" * 40, "integration": "integration/release-11w",
                   "ci_parts": [{"workflow": "suite-1.yml"}],
                   "ci_reuse": {"head": "b" * 40, "tree": "c" * 40,
                                "workflows": ["suite-0.yml"], "runs": [reuse_run]},
                   "dispatches": {"ci/suite-1.yml": {"run": part_run}}}
        self.assertEqual(nx.frozen_ci_evidence(pending, "a" * 40), [
            reuse_run,
            {"workflow": "suite-1.yml", "id": 20,
             "url": "https://example/runs/20"}])
        empty = dict(pending, ci_parts=[], ci_reuse={"runs": []})
        with self.assertRaises(rc.ReleaseError):
            nx.frozen_ci_evidence(empty, "a" * 40)
        without_plan = {"sha": "a" * 40, "ci_parts": []}
        with self.assertRaises(rc.ReleaseError):
            nx.frozen_ci_evidence(without_plan, "a" * 40)


if __name__ == "__main__":
    unittest.main()

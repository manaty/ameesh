# SPDX-License-Identifier: AGPL-3.0-only
"""#11861: à arbre égal (arbre d'un commit develop déjà qualifié), le moteur
de release ne dispatche aucune part d'arbre final — les runners servent
d'abord le train qui porte du travail nouveau. Un arbre différent garde son
plan et son rang ; la preuve réutilisée sert aussi un delta d'atterrissage."""
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx


class EqualTreeDispatchTests(unittest.TestCase):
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

    def run_execute(self, pending, calls, close):
        plan = {"parts": [{"workflow": "suite-%d.yml" % n} for n in range(4)],
                "max_inflight": 2}

        def step(project, pending, workflow, *, staging, save, now):
            calls.append((workflow, staging))
            return staging  # an unproven final-tree part stays pending

        with mock.patch.object(nx, "ci_plan", return_value=plan) as ci_plan, \
                mock.patch.object(nx, "workflow_step", side_effect=step), \
                mock.patch.object(nx, "publish", return_value="https://example/pr/1"), \
                mock.patch.object(nx, "migration_gate", return_value={}), \
                mock.patch.object(nx, "_close", side_effect=close):
            report = rc.execute(self.cfg, None, self.project, now=100000)
        return report, ci_plan

    def test_equal_tree_skips_final_ci_and_reaches_close(self):
        """Témoin : l'arbre de la coupe est celui de la tête develop verte."""
        sha = nx.merge_candidate(self.project, self.head, self.base,
                                 version="11w", cutoff_at=100)
        self.assertTrue(rc.same_tree(self.repo, sha, self.head))
        self.state(sha)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        report, ci_plan = self.run_execute(None, calls, close)
        ci_plan.assert_not_called()
        self.assertEqual(report, {"result": "reached-close"})
        self.assertTrue(closed)
        self.assertTrue(calls)
        self.assertTrue(all(staging for _workflow, staging in calls), calls)
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertEqual(saved["ci_parts"], [])
        self.assertEqual(saved["ci_reuse"]["head"], self.head)
        self.assertEqual(saved["ci_reuse"]["tree"], self.tree)

    def test_inherited_tree_proof_is_reused(self):
        """La preuve d'arbre héritée du paquet/train développeur est réutilisée."""
        self.git("commit", "--allow-empty", "-qm", "same tree")
        develop_head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), self.tree)
        sha = nx.merge_candidate(self.project, develop_head, self.base,
                                 version="11w", cutoff_at=100)
        self.assertTrue(rc.same_tree(self.repo, sha, develop_head))
        proof = {"head": self.head, "tree": self.tree,
                 "required": ["Backend suite"],
                 "runs": [{"workflow": "Backend suite", "id": 10,
                           "url": "https://example/runs/10", "event": "push",
                           "jobs": 2}]}
        self.state(sha, head=develop_head, base=develop_head, tree_green=proof)
        calls, closed = [], []

        def close(*args, **kwargs):
            closed.append(True)
            return {"result": "reached-close"}

        report, ci_plan = self.run_execute(None, calls, close)
        ci_plan.assert_not_called()
        self.assertEqual(report, {"result": "reached-close"})
        self.assertTrue(all(staging for _workflow, staging in calls), calls)
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertEqual(saved["ci_reuse"]["head"], self.head)
        self.assertEqual(saved["ci_reuse"]["runs"], proof["runs"])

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

        report, ci_plan = self.run_execute(None, calls, close)
        ci_plan.assert_called_once()
        self.assertEqual(report["result"], "waiting-ci")
        self.assertFalse(closed)
        self.assertEqual(calls, [("suite-0.yml", False), ("suite-1.yml", False)])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]
        self.assertNotIn("ci_reuse", saved)
        self.assertEqual([part["workflow"] for part in saved["ci_parts"]],
                         ["suite-0.yml", "suite-1.yml", "suite-2.yml", "suite-3.yml"])

    def test_reused_tree_proof_serves_a_landing_retag(self):
        runs = [{"workflow": "Backend suite", "id": 10,
                 "url": "https://example/runs/10"}]
        pending = {"sha": "a" * 40, "ci_parts": [],
                   "ci_reuse": {"head": "b" * 40, "tree": "c" * 40, "runs": runs}}
        self.assertEqual(nx.frozen_ci_evidence(pending, "a" * 40), runs)
        with self.assertRaises(rc.ReleaseError):
            nx.frozen_ci_evidence({"sha": "a" * 40, "ci_parts": []}, "a" * 40)


if __name__ == "__main__":
    unittest.main()

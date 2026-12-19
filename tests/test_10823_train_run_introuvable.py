# SPDX-License-Identifier: AGPL-3.0-only
"""#10823 : le run attendu reste introuvable après une poussée confirmée.

Suite de #10819 : sans run, la cible restait tenue sans fin. La preuve qui
libère est une borne, pas une absence : poussée confirmée + mise en file +
plus grand `timeout-minutes` dû (lu à la tête) + marge. Après la borne, seule
une lecture réussie (même vide) libère ; une API en erreur ne libère rien.
"""
import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import train, train_ci, train_runner
from .test_1467_train import MemoryPorts, row

PUSHED = 3600
MINUTES = 60
BOUND = (PUSHED + train.RUN_QUEUE_MAX_S + MINUTES * 60 + train.RUN_BOUND_MARGIN_S)


class BoundPorts(MemoryPorts):
    def __init__(self, rows):
        super().__init__(rows)
        self.reading = "absent"
        self.bounds = []

    def ci(self, plan):
        if isinstance(self.reading, Exception):
            raise self.reading
        return dict(head=plan["head"], tree=plan["tree"],
                    complete=self.reading not in ("absent", "pending"),
                    status=self.reading, workflows=[],
                    pending=self.reading == "pending")

    def ci_run_bound(self, plan):
        self.bounds.append(plan["head"])
        return MINUTES


class RunUnfindableTest(unittest.TestCase):

    def setUp(self):
        self.ports = BoundPorts([row(1)])
        self.engine = self.make()
        result = self.engine.step(PUSHED)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(self.ports.document["ci_pushed_ts"], PUSHED)

    def make(self):
        return train.Engine(self.ports, source="github.com/o/r", target="main",
                            policy=train.Policy(enabled=True, build_beta=False))

    def assertHeld(self, result, expected="ci"):
        self.assertEqual(result["result"], expected, result)
        self.assertTrue(self.ports.held)
        self.assertNotIn(self.ports.document["phase"], train.TERMINAL)

    def test_run_appearing_before_the_bound_is_awaited(self):
        self.assertHeld(self.engine.step(PUSHED + 60))
        self.ports.reading = "pending"
        self.assertHeld(self.engine.step(BOUND - 1))
        # Un run dû encore en cours retient la cible, borne échue ou non.
        self.assertHeld(self.engine.step(BOUND + 3600))
        self.ports.ci_by_head[self.ports.document["plan"]["head"]] = "green"
        self.ports.reading = "green"
        self.ports.fired = True
        self.assertEqual(self.engine.step(BOUND + 3601)["result"], "landed")

    def test_bound_passed_with_a_successful_empty_read_fails_the_plan(self):
        self.assertHeld(self.engine.step(BOUND - 1))
        result = self.engine.step(BOUND)
        self.assertEqual(result["result"], "invalidated", result)
        state = self.ports.document
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual(state["diagnosis"]["stage"], "run-introuvable")
        self.assertIn("run introuvable", state["error"])
        self.assertIn("workflow bound 60 min", state["error"])
        self.assertTrue(any("run introuvable" in n for n in self.ports.notices))
        self.assertFalse(self.ports.held)
        self.assertFalse(any(e[0] == "promote" for e in self.ports.effects))

    def test_partial_absence_with_a_running_run_keeps_the_target(self):
        real = self.ports.ci

        def partial(plan):
            return dict(real(plan), pending=True)

        self.ports.ci = partial
        self.assertHeld(self.engine.step(BOUND + 60))

    def test_bound_passed_with_an_api_error_releases_nothing(self):
        self.ports.reading = train.TrainError("cannot read exact train CI evidence")
        result = self.engine.step(BOUND + 60)
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertTrue(self.ports.held)
        self.assertTrue(self.ports.notices)
        result = self.engine.step(BOUND + 120)
        self.assertEqual(result["result"], "refused", result)
        self.assertTrue(self.ports.held)
        # Réessai : la première lecture réussie, vide, conclut en draining.
        self.ports.reading = "absent"
        result = self.engine.step(BOUND + 180)
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(self.ports.document["diagnosis"]["stage"], "run-introuvable")
        self.assertFalse(self.ports.held)

    def test_unreadable_bound_keeps_the_target_and_alerts(self):
        def unreadable(plan):
            raise train.TrainError("invalid timeout-minutes for job x")

        self.ports.ci_run_bound = unreadable
        self.assertHeld(self.engine.step(BOUND + 86400))
        self.assertTrue(any("run bound unreadable" in n for n in self.ports.notices))

    def test_new_holder_rereads_the_push_time_from_the_state(self):
        self.assertHeld(self.engine.step(PUSHED + 60))
        self.ports.held = False
        successor = self.make()
        self.assertHeld(successor.step(BOUND - 1))
        self.assertEqual(self.ports.document["ci_pushed_ts"], PUSHED)
        self.assertEqual(successor.step(BOUND)["result"], "invalidated")
        self.assertFalse(self.ports.held)

    def test_unconfirmed_dispatch_has_no_bound(self):
        state = self.ports.document
        state["ci_dispatch"] = dict(state="uncertain", since=PUSHED, at=PUSHED)
        self.ports.document = state
        self.assertHeld(self.engine.step(BOUND + 86400))
        self.assertEqual(self.ports.bounds, [])


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


class WorkflowBoundTest(unittest.TestCase):

    def repo(self, files):
        directory = tempfile.mkdtemp(prefix="ameesh-10823-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(subprocess.run, ["rm", "-rf", directory])
        _git(directory, "init", "-q")
        for path, text in files.items():
            full = os.path.join(directory, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as handle:
                handle.write(text)
        _git(directory, "add", "-A")
        _git(directory, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "w")
        head = subprocess.run(["git", "-C", directory, "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        return directory, dict(head=head, base=head, tree="t", branch="train/x")

    def adapter(self, directory, *workflows):
        contract = tuple(train_ci.Workflow(path=w, event="push", jobs=("j",),
                                           sources=((w, "0" * 40),)) for w in workflows)
        return train_ci.GitHub("o/r", contract, gh=None, repo=directory)

    def bound(self, files, *workflows):
        directory, plan = self.repo(files)
        return self.adapter(directory, *(workflows or (".github/workflows/a.yml",))) \
            .run_bound_minutes(plan)

    def test_sequential_jobs_sum_along_the_needs_path(self):
        # B cx2 sur 7ca756588669 : plan → attente (65) → psycopg (60) → tests,
        # le plus grand timeout seul (65) laissait échoir la borne en cours.
        q = train_ci.JOB_QUEUE_MINUTES
        self.assertEqual(self.bound({".github/workflows/a.yml": (
            "jobs:\n"
            "  plan:\n    timeout-minutes: 5\n"
            "  attente:\n    needs: plan\n    timeout-minutes: 65\n"
            "  psycopg:\n    needs: [attente]\n    timeout-minutes: 60\n"
            "  tests:\n    needs: [plan, psycopg]\n    timeout-minutes: 10\n"
            "  court:\n    timeout-minutes: 3\n")}),
            4 * q + 5 + 65 + 60 + 10)

    def test_local_reusable_after_needs_and_parallel_workflows(self):
        q = train_ci.JOB_QUEUE_MINUTES
        files = {
            ".github/workflows/a.yml": "jobs:\n  couverture:\n    timeout-minutes: 20\n"
                                       "  suite:\n    needs: couverture\n"
                                       "    uses: ./.github/workflows/c.yml\n",
            ".github/workflows/c.yml": "jobs:\n  x:\n    timeout-minutes: 75\n"
                                       "  y:\n    needs: x\n",
            ".github/workflows/b.yml": "jobs:\n  w:\n    timeout-minutes: 5\n"}
        self.assertEqual(self.bound(files, ".github/workflows/a.yml",
                                    ".github/workflows/b.yml"),
                         (q + 20) + (q + 75) + (q + train_ci.GITHUB_JOB_TIMEOUT_MINUTES))

    def test_max_parallel_serializes_the_matrix(self):
        q = train_ci.JOB_QUEUE_MINUTES
        job = "jobs:\n  m:\n    timeout-minutes: 10\n    strategy:\n%s"
        static = ("      max-parallel: 2\n      matrix:\n        a: [1, 2, 3]\n"
                  "        include: [{a: 4}, {a: 5}]\n")
        self.assertEqual(self.bound({".github/workflows/a.yml": job % static}), 3 * (q + 10))
        # B ameesh-cx2 : la capacité des runners n'est pas lisible ; sans
        # `max-parallel`, les trois entrées peuvent passer une à une.
        free = "      matrix:\n        a: [1, 2, 3]\n"
        self.assertEqual(self.bound({".github/workflows/a.yml": job % free}), 3 * (q + 10))
        choice = ("      max-parallel: ${{ inputs.full && 4 || 12 }}\n"
                  "      matrix:\n        part: ${{ fromJSON(needs.plan.outputs.p) }}\n")
        self.assertEqual(self.bound({".github/workflows/a.yml": job % choice}),
                         min(64 * (q + 10), train_ci.WORKFLOW_RUN_MAX_MINUTES))
        static_choice = choice.replace("${{ fromJSON(needs.plan.outputs.p) }}",
                                       "[1, 2, 3, 4, 5, 6, 7, 8, 9]")
        self.assertEqual(self.bound({".github/workflows/a.yml": job % static_choice}),
                         3 * (q + 10))
        # `a || b && 4 || 12` peut valoir `a` : une seule à la fois.
        loose = ("      max-parallel: ${{ inputs.n || inputs.f && 4 || 12 }}\n"
                 "      matrix:\n        a: [1, 2, 3]\n")
        self.assertEqual(self.bound({".github/workflows/a.yml": job % loose}), 3 * (q + 10))

    def test_guaranteed_limits_and_the_run_cap(self):
        # B ameesh-cx2 : file garantie de GitHub (24 h par job), pas supposée.
        self.assertEqual(train_ci.JOB_QUEUE_MINUTES, 24 * 60)
        dynamic = ("jobs:\n  m:\n    timeout-minutes: 60\n    strategy:\n"
                   "      matrix:\n        part: ${{ fromJSON(needs.plan.outputs.p) }}\n")
        self.assertEqual(self.bound({".github/workflows/a.yml": dynamic}),
                         train_ci.WORKFLOW_RUN_MAX_MINUTES)

    def test_unprovable_bound_is_refused(self):
        for text in ("jobs:\n  x:\n    timeout-minutes: ${{ inputs.t }}\n",
                     "jobs:\n  x:\n    timeout-minutes: 0\n",
                     "jobs:\n  x:\n    uses: o/r/.github/workflows/c.yml@main\n",
                     "jobs:\n  x:\n    needs: y\n  y:\n    needs: x\n",
                     "jobs:\n  x:\n    needs: inconnu\n"):
            with self.subTest(text=text), self.assertRaises(train.TrainError):
                self.bound({".github/workflows/a.yml": text})
        with self.assertRaises(train.TrainError):
            self.bound({".github/workflows/a.yml": "jobs:\n  x:\n    uses: ./.github/workflows/a.yml\n"})


class PendingMeansRunningTest(unittest.TestCase):
    """B ameesh-dev3 sur 6b685f399268 : un refus différé par un workflow
    absent n'est pas un run en cours ; seul un run non terminal retient."""
    plan = dict(head="b" * 40, base="a" * 40, tree="c" * 40, branch="integration/train-x")

    def read(self, runs_by_workflow):
        def gh(args):
            path = args[-1]
            name = path.split("/workflows/", 1)[1].split("/", 1)[0] \
                if "/workflows/" in path else ""
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(
                [dict(workflow_runs=runs_by_workflow.get(name, []))]), stderr="")
        ci = train_ci.GitHub("o/r", tuple(train_ci.Workflow(
            ".github/workflows/%s" % name, ("suite",), "workflow_dispatch",
            sources=((".github/workflows/%s" % name, "d" * 40),))
            for name in ("a.yml", "b.yml")), gh=gh)
        with mock.patch.object(train_ci.GitHub, "verify"):
            return ci.read(self.plan)

    def make_run(self, status, conclusion=None):
        return dict(id=7, head_sha=self.plan["head"], path=".github/workflows/a.yml",
                    event="workflow_dispatch", status=status, conclusion=conclusion,
                    head_branch=self.plan["branch"])

    def test_a_cancelled_run_beside_an_absent_workflow_is_not_running(self):
        proof = self.read({"a.yml": [self.make_run("completed", "cancelled")]})
        self.assertEqual(proof["status"], "absent")
        self.assertIs(proof["pending"], False)

    def test_an_in_progress_run_is_running(self):
        proof = self.read({"a.yml": [self.make_run("in_progress")]})
        self.assertEqual(proof["status"], "absent")
        self.assertIs(proof["pending"], True)
        self.assertIs(self.read({})["pending"], False)


class PilotAlertTest(unittest.TestCase):
    """B ameesh-dev3 : `notify` n'est qu'un journal ; le pilote reçoit un
    courrier, une fois par plan."""

    def passage(self):
        passage = object.__new__(train_runner.Passage)
        passage.cfg, passage.owner = object(), "runner@h"
        passage.project = types.SimpleNamespace(name="ameesh", target="main")
        passage.notify = mock.Mock()
        return passage

    def test_run_introuvable_mails_the_pilot_once_per_plan(self):
        result = dict(result="invalidated", unfindable=True, error="run introuvable: x",
                      plan=dict(id="e69f", head="b" * 40,
                                members=[dict(work_item_id=12)]))
        with mock.patch("ameesh.train_canon.pilot_of",
                        return_value=lambda db: "pilote"), \
                mock.patch("ameesh.mail.send") as send:
            self.passage()._notify_unfindable(object(), result)
            self.passage()._notify_unfindable(object(), dict(result="invalidated",
                                                             error="autre"))
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], "pilote")
        self.assertIn("run introuvable", send.call_args.args[3])
        self.assertIn("#12", send.call_args.args[3])
        self.assertEqual(send.call_args.kwargs["idempotency_key"],
                         "train-run-introuvable:e69f:pilote")

    def test_an_alert_failure_never_breaks_the_pass(self):
        passage = self.passage()
        with mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: None):
            passage._notify_unfindable(object(), dict(unfindable=True, plan={}))
        self.assertIn("run introuvable alert failed", passage.notify.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

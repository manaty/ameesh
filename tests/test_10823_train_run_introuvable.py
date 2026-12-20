# SPDX-License-Identifier: AGPL-3.0-only
"""#10823 : le run attendu reste introuvable après une poussée confirmée.

Suite de #10819 : sans run, la cible restait tenue sans fin. Règle mesh-design
#261655 : borne courte lue au canon (`train.run_unfindable_seconds`, poussée +
30 min par défaut) ; après elle, sur lecture réussie et vide, neutraliser
(tête abandonnée, référence d'intégration retirée sous verrou) puis libérer.
Un run apparu plus tard est annulé et ne compte jamais. API en erreur : rien
n'est libéré.
"""
import json
import os
import types
import unittest
from unittest import mock

from ameesh import land, mechanics, resolutions, train, train_ci, train_git, train_runner
from . import test_1467_train as base
from .test_1467_train import MemoryPorts, row
from .test_l160b_radar import _git

PUSHED = 3600
BOUND = PUSHED + 1800


class BoundPorts(MemoryPorts):
    def __init__(self, rows):
        super().__init__(rows)
        self.reading = "absent"
        self.retracted, self.late = [], {}
        self.retract_error = None

    def ci(self, plan):
        if isinstance(self.reading, Exception):
            raise self.reading
        return dict(head=plan["head"], tree=plan["tree"],
                    complete=self.reading not in ("absent", "pending"),
                    status=self.reading, workflows=[],
                    pending=self.reading == "pending")

    def retract(self, plan, epoch):
        if not self.held or epoch != self.epoch:
            raise train.TrainError("target reservation lost before train effect")
        if self.retract_error:
            raise train.TrainError(self.retract_error)
        self.retracted.append(plan["head"])
        self.effects.append(("retract", plan["head"]))

    def cancel_late_runs(self, head):
        runs = self.late.get(head, [])
        if isinstance(runs, Exception):
            raise runs
        return [dict(r) for r in runs]


class RunUnfindableTest(unittest.TestCase):

    def setUp(self):
        self.ports = BoundPorts([row(1)])
        self.engine = self.make()
        result = self.engine.step(PUSHED)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(self.ports.document["ci_pushed_ts"], PUSHED)
        self.head = self.ports.document["plan"]["head"]

    def make(self, **policy):
        return train.Engine(self.ports, source="github.com/o/r", target="main",
                            policy=train.Policy(enabled=True, build_beta=False, **policy),
                            clock=lambda: PUSHED)

    def assertHeld(self, result, expected="ci"):
        self.assertEqual(result["result"], expected, result)
        self.assertTrue(self.ports.held)
        self.assertNotIn(self.ports.document["phase"], train.TERMINAL)
        self.assertEqual(self.ports.retracted, [])

    def test_run_appearing_before_the_bound_is_awaited(self):
        self.assertHeld(self.engine.step(PUSHED + 60))
        self.ports.reading = "pending"
        self.assertHeld(self.engine.step(BOUND - 1))
        # Un run dû encore en cours retient la cible, borne échue ou non.
        self.assertHeld(self.engine.step(BOUND + 3600))
        self.ports.ci_by_head[self.head] = "green"
        self.ports.reading = "green"
        self.ports.fired = True
        self.assertEqual(self.engine.step(BOUND + 3601)["result"], "landed")

    def test_bound_passed_neutralises_then_frees(self):
        self.assertHeld(self.engine.step(BOUND - 1))
        result = self.engine.step(BOUND)
        self.assertEqual(result["result"], "invalidated", result)
        self.assertTrue(result["unfindable"])
        state = self.ports.document
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual(state["diagnosis"]["stage"], "run-introuvable")
        self.assertIn("run introuvable", state["error"])
        self.assertIn("integration ref retracted", state["error"])
        # Neutraliser d'abord : le retrait a lieu sous le bail, avant la libération.
        self.assertEqual(self.ports.retracted, [self.head])
        self.assertEqual([e["head"] for e in state["unfindable_heads"]], [self.head])
        self.assertTrue(any("run introuvable" in n for n in self.ports.notices))
        self.assertFalse(self.ports.held)
        self.assertFalse(any(e[0] == "promote" for e in self.ports.effects))

    def test_the_bound_is_read_from_the_canon(self):
        self.ports.held = False
        short = self.make(run_unfindable=600)
        self.assertEqual(short.step(PUSHED + 600)["result"], "invalidated")
        self.assertIn("(10 min)", self.ports.document["error"])

    def test_failed_retraction_frees_nothing(self):
        self.ports.retract_error = "atomic train ref retraction refused"
        result = self.engine.step(BOUND + 60)
        self.assertEqual(result["result"], "ci-uncertain", result)
        self.assertTrue(self.ports.held)
        self.assertEqual(self.ports.document["phase"], "ci")
        self.assertFalse(self.ports.document.get("unfindable_heads"))
        self.assertTrue(any("neutralisation failed" in n for n in self.ports.notices))
        self.ports.retract_error = None
        self.assertEqual(self.engine.step(BOUND + 120)["result"], "invalidated")
        self.assertFalse(self.ports.held)

    def test_interrupted_after_the_deletion_a_new_holder_concludes(self):
        # B ameesh-cx2 sur 9c3341947596 : arrêt après le push de suppression,
        # avant la sauvegarde ; le nouveau détenteur ne peut plus lire la tête.
        real = self.ports.retract

        def crash(plan, epoch):
            real(plan, epoch)
            raise SystemExit("runner killed after the remote deletion")

        self.ports.retract = crash
        with self.assertRaises(SystemExit):
            self.engine.step(BOUND)
        self.assertIn("unfindable_intent", self.ports.document)
        self.assertEqual(self.ports.document["phase"], "ci")
        self.ports.held = False
        self.ports.retract = real

        def missing(plan):
            raise train.TrainObjectMissing(plan.get("id"), plan["head"], "branch deleted")

        self.ports.ci = missing
        result = self.make().step(BOUND + 60)
        self.assertEqual(result["result"], "invalidated", result)
        self.assertTrue(result["unfindable"])
        state = self.ports.document
        self.assertNotIn("unfindable_intent", state)
        self.assertEqual([e["head"] for e in state["unfindable_heads"]], [self.head])
        self.assertEqual(self.ports.retracted, [self.head, self.head])
        self.assertFalse(self.ports.held)

    def test_partial_absence_with_a_running_run_keeps_the_target(self):
        real = self.ports.ci
        self.ports.ci = lambda plan: dict(real(plan), pending=True)
        self.assertHeld(self.engine.step(BOUND + 60))

    def test_bound_passed_with_an_api_error_releases_nothing(self):
        self.ports.reading = train.TrainError("cannot read exact train CI evidence")
        result = self.engine.step(BOUND + 60)
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertTrue(self.ports.held)
        self.assertEqual(self.ports.retracted, [])
        result = self.engine.step(BOUND + 120)
        self.assertEqual(result["result"], "refused", result)
        self.assertTrue(self.ports.held)
        # Réessai : la première lecture réussie, vide, conclut en draining.
        self.ports.reading = "absent"
        result = self.engine.step(BOUND + 180)
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(self.ports.document["diagnosis"]["stage"], "run-introuvable")
        self.assertEqual(self.ports.retracted, [self.head])
        self.assertFalse(self.ports.held)

    def test_new_holder_rereads_the_push_time_from_the_state(self):
        self.assertHeld(self.engine.step(PUSHED + 60))
        self.ports.held = False
        successor = self.make()
        self.assertHeld(successor.step(BOUND - 1))
        self.assertEqual(successor.step(BOUND)["result"], "invalidated")
        self.assertFalse(self.ports.held)

    def test_unconfirmed_dispatch_has_no_bound(self):
        state = self.ports.document
        state["ci_dispatch"] = dict(state="uncertain", since=PUSHED, at=PUSHED)
        self.ports.document = state
        self.assertHeld(self.engine.step(BOUND + 86400))

    def test_a_late_run_after_release_is_cancelled_ignored_and_alerted(self):
        self.assertEqual(self.engine.step(BOUND)["result"], "invalidated")
        # Le run invisible apparaît après la libération, et finit vert.
        self.ports.late[self.head] = [dict(id=91, status="in_progress", conclusion=None,
                                           path=".github/workflows/tests.yml",
                                           cancelled=True)]
        self.ports.ci_by_head[self.head] = "green"
        late = BOUND + train.LATE_RUN_RECHECK_S
        engine = self.make()
        result = engine.step(late)
        self.assertEqual([(r["id"], r["head"]) for r in engine.late_runs], [(91, self.head)])
        self.assertTrue(any("late run 91" in n and "ignored" in n
                            for n in self.ports.notices))
        # Le plan abandonné reste en échec : le run vert ne porte rien.
        state = self.ports.document
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual([e["head"] for e in state["unfindable_heads"]], [self.head])
        self.assertNotIn(("promote", self.head),
                         [(e[0], e[1]) for e in self.ports.effects if len(e) > 1])
        self.assertNotEqual(result.get("result"), "landed")
        # Signalé une fois : le même run n'est plus remonté.
        self.ports.held = False
        again = self.make()
        again.step(late + train.LATE_RUN_RECHECK_S)
        self.assertEqual(again.late_runs, [])

    def test_late_run_watch_ends_and_errors_never_break_the_pass(self):
        self.assertEqual(self.engine.step(BOUND)["result"], "invalidated")
        self.ports.late[self.head] = train.TrainError("cannot read exact train CI evidence")
        engine = self.make()
        engine.step(BOUND + train.LATE_RUN_RECHECK_S)
        self.assertTrue(any("late run check failed" in n for n in self.ports.notices))
        self.ports.late[self.head] = [dict(id=92, status="queued", cancelled=True)]
        self.ports.held = False
        later = self.make()
        later.step(BOUND + train.LATE_RUN_WATCH_S + 1)
        self.assertEqual(later.late_runs, [])


class CanonKeyTest(unittest.TestCase):

    def test_block_is_optional_strict_and_compiles_identically_when_absent(self):
        self.assertEqual(mechanics.TRAIN_RUN_UNFINDABLE_SECONDS, 1800)
        self.assertEqual(mechanics._train({"run_unfindable_seconds": 900}, "m.train"), 900)
        for bad in ({"run_unfindable_seconds": 0}, {"run_unfindable_seconds": True},
                    {"run_unfindable_seconds": 900, "autre": 1}, {}):
            with self.subTest(bad=bad), self.assertRaises(mechanics.MechanicsError):
                mechanics._train(bad, "m.train")
        self.assertIn("train", mechanics._DOCUMENT_KEYS)


class CancelHeadTest(unittest.TestCase):
    head = "b" * 40
    contract = (train_ci.Workflow(".github/workflows/a.yml", ("suite",), "push",
                                  sources=((".github/workflows/a.yml", "d" * 40),)),)

    def test_cancels_only_nonterminal_runs_of_the_exact_head(self):
        calls = []

        def gh(args):
            calls.append(args)
            if args[0] == "api":
                return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([dict(
                    workflow_runs=[dict(id=5, head_sha=self.head, status="in_progress"),
                                   dict(id=6, head_sha=self.head, status="completed",
                                        conclusion="success"),
                                   dict(id=7, head_sha="c" * 40, status="queued")])]))
            return types.SimpleNamespace(returncode=0, stderr="", stdout="")

        runs = train_ci.GitHub("o/r", self.contract, gh=gh).cancel_head(self.head)
        self.assertEqual([(r["id"], r["cancelled"]) for r in runs], [(5, True), (6, False)])
        self.assertIn("head_sha=%s" % self.head, calls[0][-1])
        self.assertEqual([c for c in calls if c[0] == "run"],
                         [["run", "cancel", "5", "--repo", "o/r"]])
        with self.assertRaises(train.TrainError):
            train_ci.GitHub("o/r", self.contract, gh=gh).cancel_head("main")


class RetractTest(base._Land):
    plan = base.TrainGitTest.plan

    def setUp(self):
        super().setUp()
        path = ".github/workflows/tests.yml"
        os.makedirs(os.path.join(self.repo, ".github/workflows"))
        with open(os.path.join(self.repo, path), "w") as fh:
            fh.write("audited test workflow\n")
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "add", path)
        _git(self.repo, "commit", "-qm", "test CI contract")
        _git(self.repo, "push", "-q", "origin", "main")
        self.workflows = (train_ci.Workflow(path, ("suite",), sources=(
            (path, _git(self.repo, "rev-parse", "main:" + path)),)),)
        self.clone = resolutions.Replayer(self.repo, os.path.join(self.tmp, "train.clone"))
        self.repository = train_git.Repository(self.project, self.clone)

    def test_retract_deletes_the_exact_train_ref_under_the_lease(self):
        plan = self.plan()
        self.repository.publish(plan, key="p:main", epoch=1, owner="one",
                                workflows=self.workflows)
        with self.assertRaises(land._LeaseRefused):
            self.repository.retract(plan, key="p:main", epoch=0, owner="zero")
        self.assertEqual(self.repository.published(plan), plan["head"])
        self.repository.retract(plan, key="p:main", epoch=1, owner="one")
        self.assertEqual(self.repository.published(plan), "")
        # Réponse perdue : déjà absente, rien à faire.
        self.repository.retract(plan, key="p:main", epoch=1, owner="one")
        with self.assertRaisesRegex(train.TrainError, "ref moved"):
            self.repository.promote(plan, key="p:main", epoch=1, owner="one")
        self.assertEqual(_git(self.origin, "rev-parse", "main"), plan["base"])

    def test_retract_from_a_fresh_clone_needs_no_head_object(self):
        # B ameesh-cx2 sur 9c3341947596 : la reprise se fait sur un clone neuf.
        plan = self.plan()
        self.repository.publish(plan, key="p:main", epoch=1, owner="one",
                                workflows=self.workflows)
        fresh = train_git.Repository(self.project, resolutions.Replayer(
            self.repo, os.path.join(self.tmp, "fresh.clone")))
        fresh.retract(plan, key="p:main", epoch=1, owner="one")
        self.assertEqual(self.repository.published(plan), "")
        empty = train_git.Repository(self.project, resolutions.Replayer(
            self.repo, os.path.join(self.tmp, "empty.clone")))
        empty.retract(plan, key="p:main", epoch=1, owner="one")

    def test_a_ref_naming_another_head_is_not_retracted(self):
        plan = self.plan()
        self.repository.publish(plan, key="p:main", epoch=1, owner="one",
                                workflows=self.workflows)
        _git(self.origin, "update-ref", "refs/heads/" + plan["branch"], plan["base"])
        with self.assertRaisesRegex(train.TrainError, "another head"):
            self.repository.retract(plan, key="p:main", epoch=1, owner="one")
        self.assertEqual(_git(self.origin, "rev-parse", plan["branch"]), plan["base"])


class PilotAlertTest(unittest.TestCase):
    """B ameesh-dev3 : `notify` n'est qu'un journal ; le pilote reçoit un
    courrier, une fois par plan, et une fois par run tardif."""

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

    def test_a_late_run_mails_the_pilot_once_per_run(self):
        result = dict(result="idle", late_runs=[dict(id=91, head="b" * 40, plan="e69f",
                                                     cancelled=True)])
        with mock.patch("ameesh.train_canon.pilot_of",
                        return_value=lambda db: "pilote"), \
                mock.patch("ameesh.mail.send") as send:
            self.passage()._notify_unfindable(object(), result)
        send.assert_called_once()
        self.assertIn("résultat ignoré, annulé", send.call_args.args[3])
        self.assertEqual(send.call_args.kwargs["idempotency_key"],
                         "train-run-tardif:91:pilote")

    def test_an_alert_failure_never_breaks_the_pass(self):
        passage = self.passage()
        with mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: None):
            passage._notify_unfindable(object(), dict(unfindable=True, plan={}))
        self.assertIn("run introuvable alert failed", passage.notify.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

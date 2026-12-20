# SPDX-License-Identifier: AGPL-3.0-only
"""#10691 : un paquet publié dont la CI n'est jamais dispatchée.

Le rapport (nexlink, paquet `train-20261216-1633`, plan e69f090c) : publié et
enrôlé à 16:33Z, puis la lecture `gh api` du contrat a échoué au dispatch.
Aucun `workflow run` n'est parti, le plan a glissé en `draining` (« cannot
read exact train CI evidence »), sans run, sans issue (CI absente mais
publiée : « peut encore apparaître ») et sans alerte avant deux heures.

1. Un refus d'avant tout appel (`DispatchNotSent`) est noté et rejoué.
2. Un dispatch incertain n'est jamais rejoué, mais il est noté.
3. Un plan `unsent` en `draining` (ou expiré) sans run se termine sans
   promotion après un délai de grâce, et la passe suivante recompose.
4. `train_stuck` nomme un paquet sans dispatch après 15 min.
"""
import json
import types
import unittest
from unittest import mock

from ameesh import exploitation, train, train_ci
from .test_1467_train import MemoryPorts, row
from . import test_6014_release_missed


class EngineDispatchTest(unittest.TestCase):

    def make(self, start):
        self.now = 3600
        self.ports = MemoryPorts([row(1)])
        self.ports.start_ci = start
        self.engine = train.Engine(self.ports, source="github.com/o/r", target="main",
                                   policy=train.Policy(enabled=True, build_beta=False),
                                   clock=lambda: self.now)

    def test_unsent_dispatch_is_retried_at_the_next_pass(self):
        calls = []

        def start(plan):
            calls.append(plan["head"])
            if len(calls) == 1:
                raise train.DispatchNotSent("train CI not dispatched: cannot read "
                                            "exact train CI evidence: gh exit 1")
            self.ports.effects.append(("ci", plan["head"]))

        self.make(start)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "ci-unsent", result)
        self.assertTrue(result["recheck"])
        state = self.ports.document
        self.assertEqual(state["phase"], "ci-intent")
        self.assertEqual(state["ci_dispatch"]["state"], "unsent")
        self.assertEqual(state["ci_dispatch"]["attempts"], 1)
        self.assertTrue(self.ports.held)
        # Avant #10691, cette passe lisait des runs absents et attendait pour
        # toujours ; une lecture en échec glissait en `draining`.
        self.ports.ci = mock.Mock(side_effect=train.TrainError(
            "cannot read exact train CI evidence"))
        self.now = 3660
        result = self.engine.step(3660)
        self.assertEqual(result["result"], "ci", result)
        head = self.ports.document["plan"]["head"]
        self.assertEqual(calls, [head, head])
        self.assertEqual(self.ports.effects, [("publish", head), ("ci", head)])
        self.assertEqual(self.ports.document["phase"], "ci")
        self.assertEqual(self.ports.document["phase_started_ts"], 3660)
        self.assertNotIn("ci_dispatch", self.ports.document)

    def test_phase_start_uses_transition_time_after_slow_composition(self):
        self.make(mock.Mock(side_effect=train.DispatchNotSent("gh down")))
        compose = self.ports.compose

        def slow_compose(*args, **kwargs):
            self.now = 7200
            return compose(*args, **kwargs)

        self.ports.compose = slow_compose
        self.engine.step(3600)
        state = self.ports.document
        self.assertEqual(state["phase"], "ci-intent")
        self.assertEqual(state["phase_started_ts"], 7200)
        self.assertEqual((state["ci_dispatch"]["since"], state["ci_dispatch"]["at"]),
                         (7200, 7200))
        self.assertFalse(self.engine._never_dispatched(
            state, {"status": "absent", "no_run": True}, 7202))
        db = test_6014_release_missed.TrainPausedAlertTest.Db([
            {"target_key": "nexlink:develop", "revision": 1, "document": state}])
        self.assertEqual(exploitation._train_stuck(db, 7202), [])
        self.assertEqual(len(exploitation._train_stuck(db, 7200 + 16 * 60)), 1)
        self.now = 7300
        self.engine.step(7300)
        self.assertEqual(self.ports.document["phase_started_ts"], 7200)

    def test_slow_composition_does_not_consume_run_bound(self):
        self.make(mock.Mock())
        compose = self.ports.compose

        def slow_compose(*args, **kwargs):
            self.now = 7200
            return compose(*args, **kwargs)

        self.ports.compose = slow_compose
        self.engine.step(3600)
        state = self.ports.document
        self.assertEqual(state["ci_pushed_ts"], 7200)
        self.assertIsNone(self.engine._run_unfindable(
            state, {"status": "absent", "pending": False}, 7202))

    def test_repeated_unsent_keeps_its_first_instant(self):
        self.make(mock.Mock(side_effect=train.DispatchNotSent("gh down")))
        self.engine.step(3600)
        self.assertEqual(self.ports.document["phase_started_ts"], 3600)
        self.now = 3700
        self.engine.step(3700)
        self.assertEqual(self.ports.document["phase_started_ts"], 3600)
        dispatch = self.ports.document["ci_dispatch"]
        self.assertEqual((dispatch["since"], dispatch["at"], dispatch["attempts"]),
                         (3600, 3700, 2))
        self.assertEqual(self.ports.document["phase"], "ci-intent")

    def test_uncertain_dispatch_is_recorded_and_never_repeated(self):
        start = mock.Mock(side_effect=train.TrainError(
            "train dispatch failed or uncertain: .github/workflows/x.yml"))
        self.make(start)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "ci-uncertain", result)
        self.assertEqual(self.ports.document["ci_dispatch"]["state"], "uncertain")
        self.ports.ci_by_head = {}
        result = self.engine.step(3660)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(start.call_count, 1)

    def draining(self, now, **kw):
        """Un plan publié, `draining`, dispatch noté `unsent` à 3600."""
        self.make(mock.Mock(side_effect=train.DispatchNotSent("gh down")))
        self.engine.step(3600)
        state = self.ports.document
        state["phase"] = "draining"
        state.update(kw)
        self.ports.document = state
        self.ports.ci_by_head = {state["plan"]["head"]: "absent"}
        self.no_run = True
        ports_ci = self.ports.ci

        def ci(plan):
            proof = ports_ci(plan)
            if self.no_run and proof["status"] == "absent":
                proof["no_run"] = True
            return proof

        self.ports.ci = ci
        return self.engine.step(now)

    def test_draining_unsent_without_run_ends_after_the_grace(self):
        result = self.draining(3600 + train.DISPATCH_UNSENT_GRACE_S - 1)
        self.assertEqual(result["result"], "draining", result)
        result = self.engine.step(3600 + train.DISPATCH_UNSENT_GRACE_S)
        self.assertEqual(result["result"], "invalidated", result)
        state = self.ports.document
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual(state["diagnosis"]["stage"], "dispatch")
        self.assertIn("never sent", state["error"])
        self.assertFalse(self.ports.held)
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_draining_with_a_fire_is_kept(self):
        result = self.draining(3600 + 2 * train.DISPATCH_UNSENT_GRACE_S, fire={"id": 3})
        self.assertEqual(result["result"], "draining", result)
        self.assertTrue(self.ports.held)

    def test_draining_unsent_with_a_pending_run_is_kept(self):
        self.draining(3600)
        head = self.ports.document["plan"]["head"]
        self.ports.ci_by_head = {head: "pending"}
        result = self.engine.step(3600 + 2 * train.DISPATCH_UNSENT_GRACE_S)
        self.assertEqual(result["result"], "draining", result)

    def test_expired_reservation_ends_an_unsent_plan(self):
        later = 3600 + 2 * train.DISPATCH_UNSENT_GRACE_S
        result = self.draining(later, reservation={"deadline": 3700.0})
        self.assertEqual(result["result"], "invalidated", result)
        self.assertIn("packet reservation expired", self.ports.document["error"])
        self.assertIn("never sent", self.ports.document["error"])

    def test_one_absent_workflow_beside_a_run_keeps_the_target(self):
        # dev3 #259107 (2) : `absent` dit qu'un workflow dû n'a pas de run,
        # pas qu'aucun run n'existe ; un run dû peut encore courir (§11 bis).
        self.draining(3600)
        self.no_run = False
        result = self.engine.step(3600 + 2 * train.DISPATCH_UNSENT_GRACE_S)
        self.assertEqual(result["result"], "draining", result)
        self.assertTrue(self.ports.held)

    def test_retry_is_guarded_by_the_current_admission(self):
        # dev3 #259107 (1) : un membre regelé entre l'échec et le rejeu.
        start = mock.Mock(side_effect=[train.DispatchNotSent("gh down"), None])
        self.make(start)
        self.engine.step(3600)
        self.ports.rows[0]["generation"] += 1
        result = self.engine.step(3660)
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(start.call_count, 1)
        self.assertNotIn("ci", [e[0] for e in self.ports.effects])

    def test_a_death_after_a_retried_call_is_never_replayed(self):
        # cx2 #259102, dev3 #259107 (3) : l'appel part, le processus meurt
        # avant la sauvegarde ; la reprise ne le rejoue pas et ne conclut pas
        # à un dispatch absent.
        calls = []

        def start(plan):
            calls.append(plan["head"])
            if len(calls) == 1:
                raise train.DispatchNotSent("gh down")
            raise OSError("killed after workflow run")

        self.make(start)
        self.engine.step(3600)
        with self.assertRaises(OSError):
            self.engine.step(3660)
        self.assertEqual(self.ports.document["ci_dispatch"]["state"], "sending")
        self.assertEqual(self.ports.document["phase"], "ci-intent")
        self.engine.epoch = None
        self.ports.held = False
        result = self.engine.step(3720)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(len(calls), 2)
        head = self.ports.document["plan"]["head"]
        self.ports.ci_by_head = {head: "absent"}
        state = self.ports.document
        state["phase"] = "draining"
        self.ports.document = state
        self.ports.ci = lambda plan: dict(head=plan["head"], tree=plan["tree"],
                                          complete=False, status="absent", no_run=True)
        result = self.engine.step(3600 + 2 * train.DISPATCH_UNSENT_GRACE_S)
        self.assertEqual(result["result"], "draining", result)
        self.assertEqual(len(calls), 2)

    def test_draining_without_the_record_keeps_waiting(self):
        self.draining(3600)
        state = self.ports.document
        state.pop("ci_dispatch", None)
        state["phase"] = "draining"
        self.ports.document = state
        result = self.engine.step(3600 + 2 * train.DISPATCH_UNSENT_GRACE_S)
        self.assertEqual(result["result"], "draining", result)


class AdapterTest(unittest.TestCase):
    plan = dict(head="b" * 40, base="a" * 40, tree="c" * 40, branch="integration/train-x")

    def ci(self, gh):
        return train_ci.GitHub("o/r", (train_ci.Workflow(
            ".github/workflows/tests.yml", ("suite",), "workflow_dispatch",
            sources=((".github/workflows/tests.yml", "d" * 40),)),), gh=gh)

    def test_a_contract_read_failure_dispatches_nothing(self):
        gh = mock.Mock()
        ci = self.ci(gh)
        with mock.patch.object(ci, "verify", side_effect=train.TrainError(
                "cannot read exact train CI evidence")):
            with self.assertRaises(train.DispatchNotSent):
                ci.start(self.plan)
        gh.assert_not_called()

    def test_a_dispatch_call_failure_stays_uncertain(self):
        gh = mock.Mock(return_value=types.SimpleNamespace(returncode=1, stdout="",
                                                          stderr="HTTP 502"))
        ci = self.ci(gh)
        with mock.patch.object(ci, "verify"):
            with self.assertRaises(train.TrainError) as raised:
                ci.start(self.plan)
        self.assertNotIsInstance(raised.exception, train.DispatchNotSent)

    def runs_gh(self, runs_by_workflow):
        def gh(args):
            path = args[-1]
            name = path.split("/workflows/", 1)[1].split("/", 1)[0] if "/workflows/" in path else ""
            runs = runs_by_workflow.get(name, [])
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(
                [dict(workflow_runs=runs)]), stderr="")
        return gh

    def two(self, gh):
        return train_ci.GitHub("o/r", tuple(train_ci.Workflow(
            ".github/workflows/%s" % name, ("suite",), "workflow_dispatch",
            sources=((".github/workflows/%s" % name, "d" * 40),))
            for name in ("a.yml", "b.yml")), gh=gh)

    def test_no_run_only_when_no_due_workflow_ran(self):
        with mock.patch.object(train_ci.GitHub, "verify"):
            proof = self.two(self.runs_gh({})).read(self.plan)
            self.assertEqual((proof["status"], proof.get("no_run")), ("absent", True))
            running = dict(id=7, head_sha=self.plan["head"], path=".github/workflows/a.yml",
                           event="workflow_dispatch", status="in_progress",
                           head_branch=self.plan["branch"])
            proof = self.two(self.runs_gh({"a.yml": [running]})).read(self.plan)
            self.assertEqual(proof["status"], "absent")
            self.assertNotIn("no_run", proof)

    def test_the_gh_cause_is_kept(self):
        gh = mock.Mock(return_value=types.SimpleNamespace(
            returncode=1, stdout="", stderr="HTTP 401: Bad credentials\n"))
        with self.assertRaises(train.TrainError) as raised:
            self.ci(gh)._api("actions/runs")
        self.assertIn("cannot read exact train CI evidence", str(raised.exception))
        self.assertIn("HTTP 401: Bad credentials", str(raised.exception))


class UndispatchedAlertTest(unittest.TestCase):
    Db = test_6014_release_missed.TrainPausedAlertTest.Db

    def alerts(self, age, phase="draining", **document):
        db = self.Db([{"target_key": "nexlink:develop", "revision": 2736,
                       "document": dict({"phase": phase, "started_ts": 1000.0,
                                         "failures": 0, "plan": {"id": "e69f"}},
                                        **document)}])
        return exploitation._train_stuck(db, 1000.0 + age)

    def test_an_unsent_dispatch_alerts_after_fifteen_minutes(self):
        unsent = dict(state="unsent", since=1000.0, attempts=3, error="gh exit 1")
        self.assertEqual(self.alerts(14 * 60, ci_dispatch=unsent), [])
        alerts = self.alerts(16 * 60, ci_dispatch=unsent)
        self.assertEqual(len(alerts), 1)
        self.assertIn("CI dispatch unsent (3 attempt(s), last error: gh exit 1)",
                      alerts[0]["detail"])
        self.assertIn("head_sha", alerts[0]["detail"])

    def test_ci_intent_alerts_after_fifteen_minutes(self):
        alerts = self.alerts(16 * 60, phase="ci-intent")
        self.assertEqual(len(alerts), 1)
        self.assertIn("CI dispatch not confirmed", alerts[0]["detail"])

    def test_phase_age_starts_at_transition_not_train_start(self):
        self.assertEqual(self.alerts(2 * 3600, phase="ci-intent",
                                     phase_started_ts=1000.0 + 2 * 3600 - 120), [])
        alerts = self.alerts(2 * 3600, phase="ci-intent",
                             phase_started_ts=1000.0 + 2 * 3600 - 16 * 60)
        self.assertEqual(len(alerts), 1)
        self.assertIn("started 1970-01-01T00:16Z", alerts[0]["detail"])

    def test_a_dispatched_packet_keeps_the_cadence(self):
        self.assertEqual(self.alerts(16 * 60, phase="ci"), [])
        self.assertEqual(self.alerts(16 * 60), [])


if __name__ == "__main__":
    unittest.main()

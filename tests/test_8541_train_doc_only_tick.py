# SPDX-License-Identifier: AGPL-3.0-only
"""#8541 : un paquet doc seule conclut dans la passe qui le publie.

Le service de train ne se réveille que sur `ci-terminal`, `verdict`, `fire`
ou le créneau suivant. Un paquet doc seule (#8175) ne dispatche aucun run :
aucun `ci-terminal` ne viendra. Le paquet #8528 a ainsi tenu la réservation
de develop environ 1 h 25 en phase `ci`.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import train, train_ci, train_runner

from .test_1467_train import MemoryPorts, row


class NoRunPorts(MemoryPorts):
    """Un port CI qui prouve (ou non) qu'aucun run n'est dû."""

    def __init__(self, rows, owes=False):
        super().__init__(rows)
        self.owes = owes
        self.reads = 0
        self.read_error = None

    def ci_owes_runs(self, plan):
        if isinstance(self.owes, Exception):
            raise self.owes
        return self.owes

    def ci(self, plan):
        self.reads += 1
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        return dict(head=plan["head"], tree=plan["tree"], complete=True,
                    status="green" if self.owes is False else "pending",
                    workflows=[], doc_only=self.owes is False)


class EngineDocOnlyTickTest(unittest.TestCase):
    def make(self, owes=False):
        self.ports = NoRunPorts([row(1)], owes=owes)
        return train.Engine(self.ports, source="github.com/o/r", target="main",
                            policy=train.Policy(enabled=True, build_beta=False))

    def test_doc_only_packet_lands_in_the_publishing_pass(self):
        engine = self.make()
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "landed", outcome)
        self.assertEqual([e[0] for e in self.ports.effects], ["publish", "ci", "promote"])
        self.assertEqual(self.ports.document["attempts"][-1]["ci"]["doc_only"], True)
        self.assertFalse(self.ports.held)

    def test_a_packet_that_owes_runs_still_waits_for_its_event(self):
        engine = self.make(owes=True)
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "ci")
        self.assertNotIn("recheck", outcome)
        self.assertEqual(self.ports.reads, 0)
        self.assertEqual(self.ports.document["phase"], "ci")

    def test_an_unreadable_owed_set_asks_a_short_recheck(self):
        """B cx2 #237798 : une lecture impossible ne garantit aucun réveil."""
        engine = self.make(owes=train.TrainError("clone without the head"))
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "ci")
        self.assertIs(outcome.get("recheck"), True)
        self.assertEqual(self.ports.reads, 0)
        # La lecture revenue, la passe suivante conclut sans dispatch nouveau.
        self.ports.owes = False
        self.assertEqual(engine.step(3660)["result"], "landed")
        self.assertEqual([e[0] for e in self.ports.effects], ["publish", "ci", "promote"])

    def test_an_uncertain_dispatch_without_runs_owed_asks_a_recheck(self):
        engine = self.make()

        def refuse(plan):
            raise train.TrainError("API rate limit exceeded")

        self.ports.start_ci = refuse
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "ci-uncertain", outcome)
        self.assertIs(outcome.get("recheck"), True)
        self.assertEqual(engine.step(3660)["result"], "landed")

    def test_an_uncertain_dispatch_with_runs_owed_waits_for_its_event(self):
        engine = self.make(owes=True)

        def refuse(plan):
            raise train.TrainError("dispatch uncertain")

        self.ports.start_ci = refuse
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "ci-uncertain", outcome)
        self.assertNotIn("recheck", outcome)

    def test_a_transient_read_error_asks_a_short_recheck(self):
        engine = self.make()
        self.ports.read_error = train.TrainError("API rate limit exceeded")
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertIs(outcome.get("recheck"), True)
        self.assertEqual(self.ports.document["phase"], "draining")
        # La passe suivante relit la preuve doc seule et rend la cible.
        self.assertEqual(engine.step(3660)["result"], "invalidated")
        self.assertFalse(self.ports.held)

    def test_a_refusal_with_runs_owed_has_no_recheck(self):
        engine = self.make(owes=True)
        engine.step(3600)
        self.ports.base = "f" * 40
        outcome = engine.step(3601)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertNotIn("recheck", outcome)


class GitHubOwesRunsTest(unittest.TestCase):
    plan = dict(head="a" * 40, base="b" * 40, tree="c" * 40, branch="train/x")

    def adapter(self, due, doc_only):
        contract = mock.Mock()
        contract.verified_heads = set()
        contract.resolve.return_value = due
        contract.doc_only.return_value = doc_only
        return train_ci.GitHub("o/r", contract, gh=mock.Mock(), repo="/nonexistent")

    def test_proven_doc_only_owes_no_run(self):
        self.assertFalse(self.adapter((), True).owes_runs(self.plan))

    def test_a_due_suite_or_an_unproven_empty_set_owes_runs(self):
        due = (train_ci.DueWorkflow(path=".github/workflows/a.yml", context="lot/a"),)
        self.assertTrue(self.adapter(due, False).owes_runs(self.plan))
        self.assertTrue(self.adapter((), False).owes_runs(self.plan))


class PassageRecheckTest(unittest.TestCase):
    def test_a_recheck_caps_the_next_wake(self):
        passage = train_runner.Passage.__new__(train_runner.Passage)
        passage.policy = train.Policy(enabled=True)
        runtime = mock.Mock()
        runtime.policy.schedule.next_packet.return_value = 10_000
        passage.runtime = mock.Mock(return_value=runtime)
        passage._step = mock.Mock(return_value={"result": "refused", "recheck": True})
        _, deadline = passage.scheduled_step(object(), 100)
        self.assertEqual(deadline, 100 + train_runner.PASSAGE_RETRY_S)
        passage._step.return_value = {"result": "refused"}
        self.assertEqual(passage.scheduled_step(object(), 100)[1], 10_000)


if __name__ == "__main__":
    unittest.main()

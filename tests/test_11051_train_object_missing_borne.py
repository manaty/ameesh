# SPDX-License-Identifier: AGPL-3.0-only
"""#11051 : un plan en `publishing` dont la tête n'est jamais poussée
(TrainObjectMissing) ne tient plus la réservation sans borne.

Le 18/12, le plan ed473edd de nexlink:develop a tenu la cible de 21:12Z à au
moins 23:15Z : sa tête c20846f5 n'avait jamais été publiée, le fetch borné ne
la trouvait pas et #8480 remettait la phase à `publishing` à chaque passe.
Au-delà de la borne (passes et durée), un plan sans feu dont la référence
distante est lue absente est invalidé, réservation rendue, pilote prévenu.
Une tête publiée ailleurs, une lecture impossible ou un feu gardent #8480.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import resolutions, train, train_git, train_runner
from .test_l160e2_land import _Land
from .test_l160b_radar import _git

HEAD = "c" * 40
BRANCH = "integration/train-20261218-2112-ed473edd00000000"


def engine_for(state, *, remote=""):
    ports = mock.Mock()
    ports.acquire.return_value = 7
    ports.load.return_value = state
    ports.publish.side_effect = train.TrainObjectMissing("ed473edd", HEAD, "missing")
    if isinstance(remote, Exception):
        ports.remote_head.side_effect = remote
    else:
        ports.remote_head.return_value = remote
    engine = train.Engine(ports, source="s", target="develop",
                          policy=train.Policy(enabled=True))
    return engine, ports


def publishing():
    return dict(source="s", target="develop", phase="publishing",
                plan=dict(id="ed473edd", head=HEAD, branch="integration/train-x"),
                attempts=[{}])


class BoundTest(unittest.TestCase):
    def passes(self, state, times, **kw):
        engine, ports = engine_for(state, **kw)
        with mock.patch.object(train.Engine, "_current"), \
                mock.patch.object(train.Engine, "_members_delivered", return_value=False), \
                mock.patch.object(train.Engine, "_expired_reservation", return_value=None), \
                mock.patch.object(train.Engine, "_save", side_effect=lambda doc: doc):
            results = [engine.step(t) for t in times]
        return results, ports

    def test_first_passes_keep_the_8480_resume(self):
        state = publishing()
        results, ports = self.passes(state, [1000.0, 1600.0])
        self.assertEqual([r["result"] for r in results], ["refused", "refused"])
        self.assertEqual(state["phase"], "publishing")
        self.assertEqual(state["object_missing"]["since_ts"], 1000.0)
        self.assertEqual(state["object_missing"]["passes"], 2)
        ports.release.assert_not_called()

    def test_never_pushed_head_is_invalidated_after_the_bound(self):
        state = publishing()
        t0 = 1000.0
        results, ports = self.passes(
            state, [t0, t0 + 600, t0 + 1200, t0 + train.OBJECT_MISSING_S])
        last = results[-1]
        self.assertEqual(last["result"], "invalidated")
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual(state["diagnosis"]["stage"], "publication")
        self.assertIn("never pushed", state["diagnosis"]["why"])
        self.assertEqual(last["incident"]["kind"], "train-object-missing")
        self.assertTrue(last["incident"]["bounded"])
        ports.release.assert_called_once_with(7)

    def test_duration_alone_is_not_enough(self):
        state = publishing()
        results, ports = self.passes(state, [1000.0, 1000.0 + 10 * train.OBJECT_MISSING_S])
        self.assertEqual(results[-1]["result"], "refused")
        self.assertEqual(state["phase"], "publishing")
        ports.release.assert_not_called()

    def test_passes_alone_are_not_enough(self):
        state = publishing()
        results, ports = self.passes(state, [1000.0 + i for i in range(10)])
        self.assertEqual(state["phase"], "publishing")
        ports.release.assert_not_called()

    def test_a_head_published_elsewhere_keeps_the_reservation(self):
        state = publishing()
        t0 = 1000.0
        self.passes(state, [t0, t0 + 600, t0 + 1200, t0 + 3600], remote=HEAD)
        self.assertEqual(state["phase"], "publishing")

    def test_an_unreadable_remote_proves_nothing(self):
        state = publishing()
        t0 = 1000.0
        _r, ports = self.passes(state, [t0, t0 + 600, t0 + 1200, t0 + 3600],
                                remote=train.TrainError("cannot read remote train"))
        self.assertEqual(state["phase"], "publishing")
        ports.release.assert_not_called()

    def test_a_fire_keeps_the_reservation(self):
        state = publishing()
        state["fire"] = {"id": 1}
        t0 = 1000.0
        self.passes(state, [t0, t0 + 600, t0 + 1200, t0 + 3600])
        self.assertEqual(state["phase"], "publishing")

    def test_a_head_recovered_before_the_bound_resumes(self):
        state = publishing()
        engine, ports = engine_for(state)
        with mock.patch.object(train.Engine, "_current"), \
                mock.patch.object(train.Engine, "_members_delivered", return_value=False), \
                mock.patch.object(train.Engine, "_expired_reservation", return_value=None), \
                mock.patch.object(train.Engine, "_save", side_effect=lambda doc: doc):
            engine.step(1000.0)
            ports.publish.side_effect = None
            engine.step(1000.0 + 2 * train.OBJECT_MISSING_S)
        ports.publish.assert_called()
        self.assertNotIn(state["phase"], ("invalidated", "publishing"))
        ports.remote_head.assert_not_called()


class RemoteHeadTest(_Land):
    """La référence distante se lit sans la tête dans le clone (le 18/12)."""
    def setUp(self):
        super().setUp()
        composer = resolutions.Replayer(self.repo, os.path.join(self.tmp, "composer.clone"))
        self.composer = train_git.Repository(self.project, composer)
        members = [self.queued(1)]
        base = self.composer.target("main")
        merged = self.composer.compose("main", base, members)
        self.plan = dict(id="ed473edd", source=self.composer.source, target="main",
                         base=base, branch=BRANCH, members=members, **merged)
        mine = resolutions.Replayer(self.repo, os.path.join(self.tmp, "train.clone"))
        self.repository = train_git.Repository(self.project, mine)
        self.repository.target("main")

    def publish(self):
        _git(self.composer.clone.path, "push", "-q", self.origin,
             "%s:refs/heads/%s" % (self.plan["head"], BRANCH))

    def present(self):
        return self.repository._present(self.plan["head"])

    def test_a_divergent_never_pushed_head_reads_absent(self):
        plan = dict(self.plan, head="a" * 40)
        with self.assertRaises(train.TrainObjectMissing):
            self.repository.published(plan)
        self.assertEqual(self.repository.remote_head(plan), "")

    def test_a_pushed_head_reads_present_without_fetch(self):
        self.publish()
        self.assertEqual(self.repository.remote_head(self.plan), self.plan["head"])
        self.assertFalse(self.present())

    def test_a_plan_branch_outside_the_train_namespace_is_refused(self):
        with self.assertRaises(train.TrainError):
            self.repository.remote_head(dict(self.plan, branch="develop"))


class RecheckTest(unittest.TestCase):
    def passage(self, result):
        passage = object.__new__(train_runner.Passage)
        passage.policy = train.Policy(enabled=True)
        passage.runtime = mock.Mock()
        passage.canon_refusal = mock.Mock(return_value=None)
        passage._step = mock.Mock(return_value=result)
        for name in ("_notify_paused", "_notify_incident", "_notify_unfindable",
                     "_notify_migration_blocked"):
            setattr(passage, name, mock.Mock())
        return passage

    def test_a_missing_object_is_reread_within_the_bound(self):
        result = {"result": "refused", "error": "missing",
                  "incident": dict(kind="train-object-missing", plan="ed473edd", sha=HEAD)}
        _r, deadline = self.passage(result).scheduled_step(object(), 0.0)
        self.assertLessEqual(deadline, train.OBJECT_MISSING_S / train.OBJECT_MISSING_PASSES)


class PilotTest(unittest.TestCase):
    def test_the_bounded_end_is_a_second_distinct_mail(self):
        passage = object.__new__(train_runner.Passage)
        passage.cfg, passage.owner = object(), "runner@ameesh-agents-2"
        passage.project = types.SimpleNamespace(name="nexlink", target="develop")
        passage.notify = mock.Mock()
        seen = dict(kind="train-object-missing", plan="ed473edd", sha=HEAD)
        with mock.patch("ameesh.train_canon.pilot_of",
                        return_value=lambda db: "orchestrateur"), \
                mock.patch("ameesh.mail.send") as send:
            passage._notify_incident(object(), {"result": "refused", "incident": seen})
            passage._notify_incident(object(), {
                "result": "invalidated", "error": "never pushed",
                "incident": dict(seen, bounded=True)})
        keys = [c.kwargs["idempotency_key"] for c in send.call_args_list]
        self.assertEqual(len(set(keys)), 2)
        self.assertIn("réservation rendue", send.call_args.args[3])


if __name__ == "__main__":
    unittest.main()

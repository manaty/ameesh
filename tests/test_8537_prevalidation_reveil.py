# SPDX-License-Identifier: AGPL-3.0-only
"""#8537 : un gel vivant sans rapport de prévalidation réveille son hôte.

Le prédicat est **dérivé du gel** (pas de ligne de demande) : lot encore en
`qa`, dernier jalon `frozen`, aucun rapport de prévalidation sur cette tête,
gel plus récent que la borne du canon (`prevalidation.timeout_seconds`), et
l'hôte déclaré par le bloc `prevalidation` effectif du projet. Il arme la
cause de retour de `wake_due` (même rang que la file CI, #8031) ; une lecture
impossible ne réveille pas et interdit l'arrêt. L'appel synchrone du gel
attend ensuite le retour de l'hôte, hors créneau heavy, dans la limite du
canon.
"""
from __future__ import annotations

import itertools
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from ameesh import config, host_release, prevalidation_calls as calls, storage
from ameesh import vm_adapter as vm
from ameesh.mechanics import Prevalidation
from ameesh.prevalidation_calls import Parameters

from tests.support import PgTestCase
from tests.test_5925_vm_adapter import TARGET

HOST = "ameesh-agents-3"
NOW = 1_800_000_000.0
SHA = "a" * 40


def canon(*sources):
    return SimpleNamespace(id="home", root="home", sources=list(sources))


def source(repo="/canon", commit="c" * 40, *, mode="git", prefix=""):
    return SimpleNamespace(repo=repo, commit=commit, mode=mode, prefix=prefix)


def block(*hosts, timeout=3600):
    return {"state": "block", "hosts": tuple(hosts), "timeout_seconds": timeout}


def rows(*values):
    return list(values)


class FreezesWithoutReportTest(PgTestCase):
    """Le prédicat de stockage sur un schéma Postgres réel (0450)."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM work_item_milestones WHERE work_item_id >= 98537")
        self.db.execute("DELETE FROM work_items WHERE id >= 98537")
        self.db.execute("DELETE FROM prevalidation_reports")
        self.store = storage.of(self.db).prevalidation

    def lot(self, ident, *, state="qa", app="nexlink"):
        self.db.execute(
            "INSERT INTO work_items (id, type, source, title, app, state)"
            " VALUES (%s, 'evolution', 'test', %s, %s, %s)",
            (ident, "lot %d" % ident, app, state))

    def frozen(self, ident, sha, at, *, kind="frozen"):
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at, sha)"
            " VALUES (%s, %s, to_timestamp(%s), %s)",
            (ident, kind, at, sha))

    def report(self, ident, sha):
        self.store.record({"schema": "ameesh-prevalidation/1", "lot": ident,
                           "sha": sha, "outcome": "green", "ok": True,
                           "causes": []})

    def test_a_live_freeze_without_report_is_due(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        got = self.store.freezes_without_report()
        self.assertEqual([row["work_item_id"] for row in got], [98537])
        self.assertEqual(got[0]["app"], "nexlink")
        self.assertEqual(got[0]["head_sha"], SHA)
        self.assertAlmostEqual(got[0]["frozen_ts"], NOW - 60, places=3)

    def test_a_report_on_the_head_closes_the_demand(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.report(98537, SHA)
        self.assertEqual(self.store.freezes_without_report(), [])

    def test_a_report_on_another_head_does_not_close_it(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.report(98537, "b" * 40)
        self.assertEqual([row["work_item_id"] for row in
                          self.store.freezes_without_report()], [98537])

    def test_only_the_latest_freeze_and_only_qa(self):
        self.lot(98537)
        self.frozen(98537, "b" * 40, NOW - 120)
        self.frozen(98537, SHA, NOW - 30)
        self.lot(98538, state="build")
        self.frozen(98538, "c" * 40, NOW - 10)
        got = self.store.freezes_without_report()
        self.assertEqual([(row["work_item_id"], row["head_sha"]) for row in got],
                         [(98537, SHA)])

    def test_most_recent_freeze_first_and_limit(self):
        for ident, at in ((98537, NOW - 300), (98538, NOW - 60)):
            self.lot(ident)
            self.frozen(ident, SHA, at)
        got = self.store.freezes_without_report(limit=1)
        self.assertEqual([row["work_item_id"] for row in got], [98538])
        got = self.store.freezes_without_report()
        self.assertEqual([row["work_item_id"] for row in got], [98538, 98537])


class PrevalidationBlockTest(unittest.TestCase):
    def test_first_readable_source_with_a_block_wins(self):
        canons = [canon(source(repo="/a"), source(repo="/b"))]
        with mock.patch.object(
                host_release, "_prevalidation_block_at",
                side_effect=[("absent",), ("block", ("ameesh-agents-3",), 900)]):
            got = host_release.prevalidation_block(canons, "nexlink")
        self.assertEqual(got, {"state": "block",
                               "hosts": ("ameesh-agents-3",),
                               "timeout_seconds": 900})

    def test_no_block_anywhere_is_absent(self):
        with mock.patch.object(host_release, "_prevalidation_block_at",
                               return_value=("absent",)):
            self.assertEqual(
                host_release.prevalidation_block([canon(source())], "nexlink"),
                {"state": "absent"})

    def test_an_unreadable_source_is_doubt(self):
        with mock.patch.object(host_release, "_prevalidation_block_at",
                               side_effect=RuntimeError("boom")):
            got = host_release.prevalidation_block([canon(source())], "nexlink")
        self.assertEqual(got["state"], "unknown")
        self.assertIn("boom", got["reason"])

    def test_a_source_without_exact_commit_is_doubt(self):
        got = host_release.prevalidation_block(
            [canon(source(commit=""))], "nexlink")
        self.assertEqual(got["state"], "unknown")


class PrevalidationWakeEvidenceTest(unittest.TestCase):
    def fake(self, rows, *, canons=None):
        store = SimpleNamespace(prevalidation=SimpleNamespace(
            freezes_without_report=lambda limit=100: list(rows)))
        return mock.patch.object(host_release.storage, "of", return_value=store)

    def evidence(self, rows, *, blocks=None, canons=None, host=HOST, now=NOW):
        with self.fake(rows):
            def at(repo, commit, project):
                found = (blocks or {}).get(project, ("absent",))
                if isinstance(found, Exception):
                    raise found
                return found

            with mock.patch.object(host_release, "_prevalidation_block_at",
                                   side_effect=at):
                return host_release.prevalidation_wake_evidence(
                    None, object(), host, now=now, canons=canons or [canon(source())])

    def test_a_recent_live_freeze_for_the_host_waits(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "frozen_ts": NOW - 60}],
            blocks={"nexlink": ("block", (HOST,), 3600)})
        self.assertEqual(got["state"], "waiting")
        self.assertEqual((got["lot"], got["sha"], got["project"]),
                         (8537, SHA, "nexlink"))

    def test_another_host_is_not_a_wake_cause(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "frozen_ts": NOW - 60}],
            blocks={"nexlink": ("block", ("ameesh-agents-1",), 3600)})
        self.assertEqual(got["state"], "idle")

    def test_a_stale_freeze_no_longer_wakes(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "frozen_ts": NOW - 4000}],
            blocks={"nexlink": ("block", (HOST,), 3600)})
        self.assertEqual(got["state"], "idle")

    def test_a_project_without_a_block_is_idle(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "omarchy", "head_sha": SHA,
              "frozen_ts": NOW - 60}])
        self.assertEqual(got["state"], "idle")

    def test_an_unreadable_canon_is_doubt(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "frozen_ts": NOW - 60}],
            blocks={"nexlink": RuntimeError("boom")})
        self.assertEqual(got["state"], "unknown")

    def test_an_unreadable_store_is_doubt(self):
        with mock.patch.object(host_release.storage, "of",
                               side_effect=RuntimeError("db down")):
            got = host_release.prevalidation_wake_evidence(
                None, object(), HOST, now=NOW, canons=[canon(source())])
        self.assertEqual(got["state"], "unknown")

    def test_a_storage_without_the_domain_is_inert(self):
        with mock.patch.object(host_release.storage, "of",
                               return_value=SimpleNamespace()):
            got = host_release.prevalidation_wake_evidence(
                None, object(), HOST, now=NOW, canons=[canon(source())])
        self.assertEqual(got["state"], "inert")

    def test_an_empty_reading_is_idle(self):
        self.assertEqual(self.evidence([])["state"], "idle")


class WakeAndBlockerTest(unittest.TestCase):
    CFG = replace(config.Config(), host_release_settle=1.0,
                  host_release_drain_bound=3600.0)

    def test_wake_due_takes_a_due_prevalidation(self):
        control = {"host": HOST, "mode": "draining"}
        args = dict(now=NOW, horizon=900, target=dict(TARGET, release_windows=[]))
        self.assertTrue(vm.wake_due(
            HOST, control, [], [], {HOST: control}, {},
            prevalidation={"state": "waiting", "lot": 8537}, **args))
        for state in ({"state": "unknown"}, {"state": "idle"}, {"state": "inert"}):
            self.assertFalse(vm.wake_due(
                HOST, control, [], [], {HOST: control}, {},
                prevalidation=state, **args))

    def blocker(self, prevalidation):
        return host_release.release_blocker(
            {"host": HOST, "requested_ts": 1000}, [],
            {"sampled_ts": 1010, "turns_in_progress": 0},
            footprint={"runs": 0, "runs_source": "host measure"},
            cfg=self.CFG, now=1030, prevalidation=prevalidation)

    def test_a_due_prevalidation_blocks_the_stop(self):
        reason = self.blocker({"state": "waiting", "lot": 8537, "sha": SHA})
        self.assertIn("prevalidation due", reason)
        self.assertIn("#8537", reason)

    def test_an_unreadable_prevalidation_blocks_the_stop(self):
        reason = self.blocker({"state": "unknown", "reason": "db down"})
        self.assertIn("prevalidation due unreadable", reason)

    def test_idle_or_inert_prevalidation_does_not_block(self):
        for evidence in ({"state": "idle"}, {"state": "inert"}, None):
            self.assertIsNone(self.blocker(evidence))


class AdvanceTest(unittest.TestCase):
    def advance(self, evidence):
        row = {"host": HOST, "mode": "draining", "generation": 1,
               "release_epoch": 1, "claims_open": False,
               "hook_state": "draining", "release_state": "draining",
               "requested_ts": NOW - 7200, "released_ts": None}
        api = mock.Mock()
        api.transition_journal.return_value = [{"state": "draining",
                                                "generation": 1}]
        cfg = replace(config.Config(), host_release_settle=1.0,
                      host_release_drain_bound=86400.0)
        with mock.patch.object(host_release, "hook_for", return_value="true"), \
                mock.patch.object(host_release, "ci_wake_evidence",
                                  return_value={"state": "idle"}), \
                mock.patch.object(host_release, "prevalidation_wake_evidence",
                                  return_value=evidence), \
                mock.patch.object(host_release, "_fresh_reading",
                                  return_value={"sampled_ts": NOW - 10,
                                                "turns_in_progress": 0}), \
                mock.patch.object(host_release, "_host_footprint",
                                  return_value={"runs": 0,
                                                "runs_source": "mesure"}), \
                mock.patch.object(host_release, "_run_transition") as transition:
            host_release._advance(
                cfg, api, mock.Mock(), row, controls={}, listing=[],
                canons=[object()], canon_unknown=False, holds={}, known=set(),
                actor="tester", runner=None, now=NOW, clock=time.time)
        return transition

    def test_a_due_prevalidation_asks_for_the_return(self):
        transition = self.advance({"state": "waiting", "lot": 8537,
                                   "sha": SHA})
        transition.assert_called_once()
        self.assertEqual(transition.call_args.args[4], "busy")

    def test_an_unreadable_prevalidation_does_not_wake(self):
        transition = self.advance({"state": "unknown", "reason": "db down"})
        transition.assert_not_called()

    def test_an_idle_prevalidation_lets_the_stop_go_on(self):
        transition = self.advance({"state": "idle"})
        transition.assert_called_once()
        self.assertEqual(transition.call_args.args[4], "idle-drained")


class HostWaitTest(unittest.TestCase):
    def wait(self, ready, *, limit=100.0, deadline=None):
        now = [0.0]

        def clock():
            return now[0]

        def sleep(seconds):
            now[0] += seconds

        with mock.patch.object(
                calls, "_ready_prevalidation_hosts",
                side_effect=itertools.chain(ready, itertools.repeat(ready[-1]))):
            return calls.wait_for_prevalidation_host(
                object(), [HOST], deadline=deadline, limit=limit,
                say=lambda _text: None, sleep=sleep, clock=clock)

    def test_a_ready_host_is_not_waited_for(self):
        self.assertEqual(self.wait([{HOST}]), (None, 0.0))

    def test_a_returning_host_is_waited_for(self):
        self.assertEqual(self.wait([set(), set(), {HOST}]), (HOST, 20.0))

    def test_the_declared_limit_bounds_the_wait(self):
        self.assertEqual(self.wait([set()], limit=25.0), (None, 25.0))

    def test_a_zero_limit_does_not_wait(self):
        self.assertEqual(self.wait([set()], limit=0.0), (None, 0.0))

    def test_an_unreadable_lifecycle_does_not_wait(self):
        self.assertEqual(self.wait([set(), None]), (None, 10.0))

    def test_the_caller_wall_shortens_the_wait(self):
        deadline = calls.Deadline(10_000.0, wall=time.monotonic() + 35.0)
        host, waited = self.wait([set()], limit=1000.0, deadline=deadline)
        self.assertIsNone(host)
        self.assertAlmostEqual(waited, 5.0, delta=0.2)


class RunWaitsBeforeHeavyTest(unittest.TestCase):
    def test_wait_host_runs_before_the_heavy_slot(self):
        order = []
        params = Parameters(params=SimpleNamespace(hosts=(HOST, ),
                                                   timeout_seconds=60),
                            repo="/canon", commit="c" * 40, project="nexlink")

        @contextmanager
        def heavy(*_args, **_kwargs):
            order.append("heavy")
            yield 0.0

        def wait(*_args, **_kwargs):
            order.append("wait")
            return HOST, 3.0

        def prepare(*_args, **_kwargs):
            raise RuntimeError("stop after the heavy slot")

        with mock.patch.object(calls, "parameters", return_value=params), \
                mock.patch.object(calls, "wait_for_prevalidation_host",
                                  side_effect=wait), \
                mock.patch.object(calls, "tooling"), \
                mock.patch.object(calls, "seen_elsewhere", return_value={}), \
                mock.patch.object(calls, "map_for", return_value=(None, None)), \
                mock.patch.object(calls, "heavy_queue", side_effect=heavy), \
                mock.patch.object(calls, "prepare", side_effect=prepare):
            with self.assertRaises(RuntimeError):
                calls.run(object(), object(), 8537, repo="/tree", head=SHA,
                          base="b" * 40, project="nexlink", wait_host=True)
        self.assertEqual(order, ["wait", "heavy"])

    def test_the_host_wait_does_not_eat_the_work_budget(self):
        params = Parameters(params=Prevalidation(classes=("P0",), contracts=(),
                                                 hosts=(HOST,),
                                                 timeout_seconds=60),
                            repo="/canon", commit="c" * 40, project="nexlink")
        deadline = calls.Deadline(420.0, wall=time.monotonic() + 570.0)
        before = deadline.at

        @contextmanager
        def heavy(*_args, **_kwargs):
            yield 0.0

        with mock.patch.object(calls, "parameters", return_value=params), \
                mock.patch.object(calls, "wait_for_prevalidation_host",
                                  return_value=(HOST, 3.0)), \
                mock.patch.object(calls, "tooling"), \
                mock.patch.object(calls, "seen_elsewhere", return_value={}), \
                mock.patch.object(calls, "map_for", return_value=(None, None)), \
                mock.patch.object(calls, "heavy_queue", side_effect=heavy), \
                mock.patch.object(calls, "prepare",
                                  side_effect=RuntimeError("stop after the slot")):
            with self.assertRaises(RuntimeError):
                calls.run(object(), object(), 8537, repo="/tree", head=SHA,
                          base="b" * 40, project="nexlink", deadline=deadline,
                          wait_host=True)
        #: #7161 : l'attente du retour est suspendue du budget, comme celle du
        #: créneau heavy ; la borne murale, elle, n'est pas repoussée.
        self.assertAlmostEqual(deadline.at - before, 3.0, delta=0.2)


if __name__ == "__main__":
    unittest.main()

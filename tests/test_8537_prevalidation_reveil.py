# SPDX-License-Identifier: AGPL-3.0-only
"""#8537 : un gel qui attend vraiment sa prévalidation réveille son hôte.

La cause de réveil n'est plus dérivée du gel : l'appel synchrone du gel écrit
une ligne ``waiting-host`` (avec ``waiting_until``) dans
``prevalidation_reports``, sur la clé (lot, tête), juste avant d'attendre son
hôte. ``wake_due`` ne lit que ces lignes non expirées ; le vrai rapport ou un
non concluant les remplace, et la ligne est levée à la sortie de l'appel quelle
que soit l'issue. Une lecture impossible ne réveille pas et interdit l'arrêt.

Témoins de la relecture (auditeur B1, ameesh-cx2) :

* (a) un porteur ``integration/**`` déjà testé par son composeur est « sauté »
  avant l'appel : ni run, ni demande, donc pas de réveil ;
* (b) sans arbre portant la tête, sans cible lisible, sans ``--sha`` ou sans
  outillage, le refus tombe avant la demande ;
* (c) un transport qui échoue (``no-vm``, ``gate-preempted``,
  ``transport-lost``) lève la demande et nomme le temps déjà donné à l'hôte ;
  aucun réveil ne survit à l'appelant.
"""
from __future__ import annotations

import itertools
import time
import unittest
from contextlib import ExitStack, contextmanager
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


class DemandStorageTest(PgTestCase):
    """La demande matérialisée sur un schéma Postgres réel (0450)."""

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

    def test_an_open_demand_is_due(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60, hosts=[HOST])
        got = self.store.due_demands(NOW)
        self.assertEqual([row["work_item_id"] for row in got], [98537])
        self.assertEqual(got[0]["app"], "nexlink")
        self.assertEqual(got[0]["head_sha"], SHA)
        self.assertAlmostEqual(got[0]["waiting_until"], NOW + 60, places=3)

    def test_the_waiting_line_is_marked_non_conclusive(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60, hosts=[HOST])
        row = self.db.query(
            "SELECT outcome, ok, causes, report FROM prevalidation_reports"
            " WHERE work_item_id = %s AND head_sha = %s", (98537, SHA))[0]
        self.assertEqual(row["outcome"], "waiting-host")
        self.assertFalse(row["ok"])
        self.assertEqual(row["causes"],
                         ["hôte de prévalidation arrêté : attente"])
        self.assertEqual(row["report"]["schema"], "ameesh-prevalidation/1")
        self.assertEqual(row["report"]["host"], HOST)
        self.assertAlmostEqual(row["report"]["waiting_until"], NOW + 60, places=3)

    def test_a_final_report_replaces_the_demand(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.report(98537, SHA)
        self.assertEqual(self.store.due_demands(NOW), [])
        self.assertEqual(self.store.report(98537, SHA)["outcome"], "green")

    def test_close_demand_lifts_it_without_erasing_a_report(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.store.close_demand(98537, SHA)
        self.assertEqual(self.store.due_demands(NOW), [])
        self.report(98537, SHA)
        self.store.close_demand(98537, SHA)
        self.assertEqual(self.store.report(98537, SHA)["outcome"], "green")

    def test_an_expired_demand_is_not_due(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW - 1)
        self.assertEqual(self.store.due_demands(NOW), [])

    def test_a_re_frozen_head_drops_the_old_demand(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 120)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.frozen(98537, "b" * 40, NOW - 30)
        self.assertEqual(self.store.due_demands(NOW), [])

    def test_a_lot_out_of_qa_is_not_due(self):
        self.lot(98537, state="build")
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.assertEqual(self.store.due_demands(NOW), [])

    def test_a_report_on_another_head_does_not_close_it(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.report(98537, "b" * 40)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.assertEqual([row["work_item_id"] for row in
                          self.store.due_demands(NOW)], [98537])

    def test_open_demand_does_not_overwrite_a_final_report(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.report(98537, SHA)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.assertEqual(self.store.due_demands(NOW), [])
        self.assertEqual(self.store.report(98537, SHA)["outcome"], "green")

    def test_a_previous_waiting_host_is_rewritten(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 10)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 120)
        got = self.store.due_demands(NOW)
        self.assertAlmostEqual(got[0]["waiting_until"], NOW + 120, places=3)

    def test_waiting_host_is_never_read_as_a_report(self):
        self.lot(98537)
        self.frozen(98537, SHA, NOW - 60)
        self.store.open_demand(98537, SHA, waiting_until=NOW + 60)
        self.assertIsNone(self.store.report(98537, SHA))
        self.assertIsNone(self.store.latest(98537))
        self.assertEqual(self.store.failures_since(999, 3600), [])

    def test_due_demands_order_and_limit(self):
        for ident, until in ((98537, NOW + 300), (98538, NOW + 60)):
            self.lot(ident)
            self.frozen(ident, SHA, NOW - 60)
            self.store.open_demand(ident, SHA, waiting_until=until)
        got = self.store.due_demands(NOW, limit=1)
        self.assertEqual([row["work_item_id"] for row in got], [98538])
        got = self.store.due_demands(NOW)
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
    def fake(self, rows):
        store = SimpleNamespace(prevalidation=SimpleNamespace(
            due_demands=lambda now, limit=100: list(rows)))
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

    def test_a_live_demand_for_the_host_waits(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "waiting_until": NOW + 60}],
            blocks={"nexlink": ("block", (HOST,), 3600)})
        self.assertEqual(got["state"], "waiting")
        self.assertEqual((got["lot"], got["sha"], got["project"]),
                         (8537, SHA, "nexlink"))

    def test_another_host_is_not_a_wake_cause(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "waiting_until": NOW + 60}],
            blocks={"nexlink": ("block", ("ameesh-agents-1",), 3600)})
        self.assertEqual(got["state"], "idle")

    def test_an_expired_demand_no_longer_wakes(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "waiting_until": NOW - 1}],
            blocks={"nexlink": ("block", (HOST,), 3600)})
        self.assertEqual(got["state"], "idle")

    def test_a_project_without_a_block_is_idle(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "omarchy", "head_sha": SHA,
              "waiting_until": NOW + 60}])
        self.assertEqual(got["state"], "idle")

    def test_an_unreadable_canon_is_doubt(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA,
              "waiting_until": NOW + 60}],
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

    def test_a_row_without_a_reading_is_doubt(self):
        got = self.evidence(
            [{"work_item_id": 8537, "app": "nexlink", "head_sha": SHA}],
            blocks={"nexlink": ("block", (HOST,), 3600)})
        self.assertEqual(got["state"], "unknown")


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
                mock.patch("ameesh.staging_watch.active_run",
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
    """#8537 : plan d'abord, demande, attente hors créneau, run ensuite."""

    def setUp(self):
        self.order = []
        self.heavy_active = 0
        self.slots = 0
        self.params = Parameters(
            params=Prevalidation(classes=("P0",), contracts=(), hosts=(HOST,),
                                 timeout_seconds=60),
            repo="/canon", commit="c" * 40, project="nexlink")
        self.prepared = SimpleNamespace(
            plan={"classes": {"test_x": ["P0"]}, "parts": {},
                  "contract": [], "selection": {"mode": "impacted"}},
            path="/tree/plan.json", tree="/tree",
            close=lambda **_kwargs: None)

    @contextmanager
    def _slot(self):
        self.slots += 1
        label = "slot%d" % self.slots
        self.order.append("enter:" + label)
        self.heavy_active += 1
        try:
            yield 0.0
        finally:
            self.heavy_active -= 1
            self.order.append("exit:" + label)

    def _heavy_queue(self, *_args, **_kwargs):
        return self._slot()

    def _prepare(self, *_args, **_kwargs):
        self.assertEqual(self.heavy_active, 1)
        self.order.append("prepare")
        return self.prepared

    def _open(self, *_args, **_kwargs):
        self.assertEqual(self.heavy_active, 0)
        self.order.append("demand")
        return object()

    def _close(self, store, *_args, **_kwargs):
        if store is not None:
            self.order.append("close")

    def _wait(self, *_args, **_kwargs):
        self.assertEqual(self.heavy_active, 0)
        self.order.append("wait")
        return HOST, 3.0

    def _run(self, *_args, **_kwargs):
        self.assertEqual(self.heavy_active, 1)
        self.order.append("run")
        return {"ok": True, "outcome": "run-green", "causes": []}

    def _patchers(self):
        return {
            "parameters": mock.patch.object(
                calls, "parameters", return_value=self.params),
            "tooling": mock.patch.object(calls, "tooling"),
            "seen_elsewhere": mock.patch.object(
                calls, "seen_elsewhere", return_value={}),
            "map_for": mock.patch.object(
                calls, "map_for", return_value=(None, None)),
            "prepare": mock.patch.object(
                calls, "prepare", side_effect=self._prepare),
            "contract_fallback": mock.patch.object(
                calls, "contract_fallback", return_value=None),
            "ready": mock.patch.object(
                calls, "_ready_prevalidation_hosts", return_value=set()),
            "open": mock.patch.object(
                calls, "_open_demand", side_effect=self._open),
            "close": mock.patch.object(
                calls, "_close_demand", side_effect=self._close),
            "wait": mock.patch.object(
                calls, "wait_for_prevalidation_host", side_effect=self._wait),
            "hosts": mock.patch.object(
                calls, "_run_hosts", side_effect=self._run),
            "heavy": mock.patch.object(
                calls, "heavy_queue", side_effect=self._heavy_queue),
        }

    def _run_lot(self, *, deadline=None, wait_host=True, overrides=None):
        patchers = self._patchers()
        patchers.update(overrides or {})
        with ExitStack() as stack:
            for patcher in patchers.values():
                stack.enter_context(patcher)
            return calls.run(object(), object(), 8537, repo="/tree", head=SHA,
                             base="b" * 40, project="nexlink",
                             deadline=deadline, wait_host=wait_host)

    def test_plan_then_demand_then_wait_then_run(self):
        self._run_lot()
        self.assertEqual(self.order, [
            "enter:slot1", "prepare", "exit:slot1",
            "demand", "wait",
            "enter:slot2", "run", "exit:slot2", "close"])

    def test_the_host_wait_does_not_eat_the_work_budget(self):
        deadline = calls.Deadline(420.0, wall=time.monotonic() + 570.0)
        before = deadline.at
        self._run_lot(deadline=deadline)
        #: #7161 : l'attente du retour est suspendue du budget, comme celle du
        #: créneau heavy ; la borne murale, elle, n'est pas repoussée.
        self.assertAlmostEqual(deadline.at - before, 3.0, delta=0.2)

    def test_the_historical_path_has_one_slot_and_no_demand(self):
        self._run_lot(wait_host=False)
        self.assertEqual(self.order, [
            "enter:slot1", "prepare", "run", "exit:slot1"])

    def test_a_transport_refusal_lifts_the_demand_and_names_the_wait(self):
        for cause in calls.TRANSPORT_OUTCOMES:
            with self.subTest(cause=cause):
                self.order.clear()
                self.slots = 0
                self.heavy_active = 0

                def refused(*_args, **_kwargs):
                    self.assertEqual(self.heavy_active, 1)
                    self.order.append("run")
                    raise calls.prevalidation.PrevalidationError(
                        cause, "agent endormi")

                overrides = {"hosts": mock.patch.object(
                    calls, "_run_hosts", side_effect=refused)}
                with self.assertRaises(
                        calls.prevalidation.PrevalidationError) as got:
                    self._run_lot(overrides=overrides)
                self.assertEqual(got.exception.cause, cause)
                self.assertIn("agent endormi", got.exception.why)
                self.assertIn("hôte attendu 3s", got.exception.why)
                self.assertEqual(self.order[-1], "close")

    def test_no_demand_when_the_selection_has_no_declared_class(self):
        self.prepared.plan = {"classes": {"test_x": ["P2"]}, "parts": {},
                              "contract": [], "selection": {"mode": "impacted"}}
        with self.assertRaises(calls.prevalidation.PrevalidationError) as got:
            self._run_lot()
        self.assertEqual(got.exception.cause, "selection-unsafe")
        self.assertNotIn("demand", self.order)
        self.assertNotIn("wait", self.order)

    def test_no_demand_when_the_project_is_not_tooled(self):
        missing = calls.prevalidation.PrevalidationError(
            "tooling-missing", "plan absent au SHA")
        overrides = {"tooling": mock.patch.object(
            calls, "tooling", side_effect=missing)}
        with self.assertRaises(calls.prevalidation.PrevalidationError) as got:
            self._run_lot(overrides=overrides)
        self.assertEqual(got.exception.cause, "tooling-missing")
        self.assertEqual(self.order, [])
        self.assertNotIn("demand", self.order)

    def test_no_demand_when_the_caller_wall_is_already_spent(self):
        deadline = calls.Deadline(0.0)
        with self.assertRaises(calls.prevalidation.PrevalidationError) as got:
            self._run_lot(deadline=deadline)
        self.assertEqual(got.exception.cause, "run-incomplete")
        self.assertEqual(self.order, [])
        self.assertNotIn("demand", self.order)


class _FakeDemandDomain:
    """Le domaine `prevalidation` minimal : une ligne par (lot, tête)."""

    def __init__(self):
        self.rows = {}
        self.opened = []

    def open_demand(self, lot, head, *, waiting_until, hosts=()):
        self.opened.append((lot, head, waiting_until, tuple(hosts)))
        self.rows[(int(lot), str(head))] = float(waiting_until)

    def close_demand(self, lot, head):
        self.rows.pop((int(lot), str(head)), None)


class _Clock:
    """#9960 : horloge injectée, murale et monotone, avancées ensemble.

    Les deux bases restent distinctes (epoch murale, monotone) pour qu'un
    mélange des deux horloges se voie au lieu de passer par coïncidence."""

    def __init__(self, *, wall=NOW, monotonic=1_000.0):
        self.wall = float(wall)
        self.monotonic_now = float(monotonic)

    def time(self):
        return self.wall

    def monotonic(self):
        return self.monotonic_now

    def advance(self, seconds):
        self.wall += float(seconds)
        self.monotonic_now += float(seconds)


class AfterFreezeSkipTest(unittest.TestCase):
    """Témoins (a)/(b)/(c) : la demande naît et meurt avec l'appel du gel."""

    ITEM = {"id": 8537, "app": "nexlink", "branch": "lot/8537-x",
            "branch_target": "main", "assignee": "mty-amh-impl-08"}

    def setUp(self):
        self.domain = _FakeDemandDomain()
        self.journal = []
        self.params = Parameters(
            params=Prevalidation(classes=("P0",), contracts=(), hosts=(HOST,),
                                 timeout_seconds=60),
            repo="/canon", commit="c" * 40, project="nexlink")
        self.prepared = SimpleNamespace(
            plan={"classes": {"test_x": ["P0"]}, "parts": {},
                  "contract": [], "selection": {"mode": "impacted"}},
            path="/tree/plan.json", tree="/tree",
            close=lambda **_kwargs: None)

    @contextmanager
    def _slot(self, *_args, **_kwargs):
        yield 0.0

    def _stack(self):
        stack = ExitStack()
        stack.enter_context(mock.patch.object(
            calls.work, "get", return_value=dict(self.ITEM)))
        stack.enter_context(mock.patch.object(
            storage, "of", return_value=SimpleNamespace(prevalidation=self.domain)))
        stack.enter_context(mock.patch.object(
            calls, "_journal", side_effect=lambda _db, _lot, text, **_k:
            self.journal.append(text)))
        return stack

    def test_a_carrier_already_tested_by_its_composer_never_arms_a_demand(self):
        with self._stack() as stack:
            run = stack.enter_context(mock.patch.object(calls, "run"))
            stack.enter_context(mock.patch.object(
                calls, "composer_tested", return_value={"manifest": "m", "tests": 3}))
            got = calls.after_freeze(None, object(), 8537, SHA)
        self.assertEqual(got["state"], "skipped")
        run.assert_not_called()
        self.assertEqual(self.domain.opened, [])
        self.assertEqual(self.domain.rows, {})

    def _unavailable_before_run(self, **patches):
        with self._stack() as stack:
            run = stack.enter_context(mock.patch.object(calls, "run"))
            stack.enter_context(mock.patch.object(
                calls, "composer_tested", return_value=None))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(calls, name, **value))
            got = calls.after_freeze(None, object(), 8537, SHA)
        self.assertEqual(got["state"], "unavailable")
        run.assert_not_called()
        self.assertEqual(self.domain.opened, [])
        self.assertEqual(self.domain.rows, {})

    def test_no_tree_carrying_the_head_never_arms_a_demand(self):
        self._unavailable_before_run(repository={"return_value": ""})

    def test_an_unreadable_target_never_arms_a_demand(self):
        self._unavailable_before_run(repository={"return_value": "/tree"},
                                     target_base={"return_value": ""})

    def test_a_freeze_without_sha_never_arms_a_demand(self):
        with self._stack() as stack:
            run = stack.enter_context(mock.patch.object(calls, "run"))
            got = calls.after_freeze(None, object(), 8537, "")
        self.assertEqual(got["state"], "unavailable")
        run.assert_not_called()
        self.assertEqual(self.domain.opened, [])

    def test_a_transport_refusal_opens_then_lifts_the_demand(self):
        def refused(*_args, **_kwargs):
            raise calls.prevalidation.PrevalidationError("no-vm", "agent endormi")

        with self._stack() as stack:
            stack.enter_context(mock.patch.object(
                calls, "composer_tested", return_value=None))
            stack.enter_context(mock.patch.object(
                calls, "repository", return_value="/tree"))
            stack.enter_context(mock.patch.object(
                calls, "target_base", return_value="b" * 40))
            stack.enter_context(mock.patch.object(
                calls, "parameters", return_value=self.params))
            stack.enter_context(mock.patch.object(calls, "tooling"))
            stack.enter_context(mock.patch.object(
                calls, "seen_elsewhere", return_value={}))
            stack.enter_context(mock.patch.object(
                calls, "map_for", return_value=(None, None)))
            stack.enter_context(mock.patch.object(
                calls, "heavy_queue", side_effect=self._slot))
            stack.enter_context(mock.patch.object(
                calls, "prepare", return_value=self.prepared))
            stack.enter_context(mock.patch.object(
                calls, "contract_fallback", return_value=None))
            stack.enter_context(mock.patch.object(
                calls, "_ready_prevalidation_hosts", return_value=set()))
            stack.enter_context(mock.patch.object(
                calls, "wait_for_prevalidation_host",
                return_value=(None, 3.0)))
            stack.enter_context(mock.patch.object(
                calls, "_run_hosts", side_effect=refused))
            got = calls.after_freeze(None, object(), 8537, SHA)

        self.assertEqual(got["state"], "unavailable")
        self.assertIn("hôte attendu 3s", got["why"])
        self.assertEqual(len(self.domain.opened), 1)
        self.assertGreater(self.domain.opened[0][2], time.time())
        self.assertEqual(self.domain.rows, {})
        self.assertTrue(any("hôte attendu 3s" in text for text in self.journal))

    def test_a_non_conclusive_freeze_never_holds_the_host_past_its_wall(self):
        """#9739 : un gel non concluant ne garde pas l'hôte éveillé.

        Sous l'échéance du gel (`caller_deadline(limit=freeze_deadline())`,
        comme `work milestone ... frozen`), chaque issue de transport lève la
        demande ; et un appelant tué avant sa sortie laisse une ligne qui
        expire au plus à la borne murale du gel (`FREEZE_BUDGET_S`).

        #9960 : l'horloge du témoin est injectée dans les deux lectures du
        code (monotone pour la borne, murale pour `waiting_until`) ; la borne
        attendue est celle du gel, jamais l'instant où le banc a monté ses
        mocks. La latence simulée de 90 s (un runner chargé) ne la déplace
        pas."""
        for cause in calls.TRANSPORT_OUTCOMES:
            for killed in (False, True):
                with self.subTest(cause=cause, killed=killed):
                    self.domain = _FakeDemandDomain()
                    clock = _Clock()
                    freeze = calls.freeze_deadline(clock=clock.monotonic)
                    started = clock.time()
                    # latence simulée : contrôles statiques du gel et runner
                    # chargé, entre la borne du gel et l'appel du gel.
                    clock.advance(90.0)
                    deadline = calls.caller_deadline(
                        clock=clock.monotonic, limit=freeze)

                    def refused(*_args, cause=cause, **_kwargs):
                        raise calls.prevalidation.PrevalidationError(cause, "x")

                    with self._stack() as stack:
                        stack.enter_context(mock.patch.object(
                            calls, "time", SimpleNamespace(
                                time=clock.time, monotonic=clock.monotonic)))
                        for name, value in (
                                ("composer_tested", None),
                                ("repository", "/tree"),
                                ("target_base", "b" * 40),
                                ("parameters", self.params),
                                ("seen_elsewhere", {}),
                                ("map_for", (None, None)),
                                ("prepare", self.prepared),
                                ("contract_fallback", None),
                                ("_ready_prevalidation_hosts", set()),
                                ("wait_for_prevalidation_host", (None, 3.0))):
                            stack.enter_context(mock.patch.object(
                                calls, name, return_value=value))
                        stack.enter_context(mock.patch.object(calls, "tooling"))
                        stack.enter_context(mock.patch.object(
                            calls, "heavy_queue", side_effect=self._slot))
                        stack.enter_context(mock.patch.object(
                            calls, "_run_hosts", side_effect=refused))
                        if killed:
                            stack.enter_context(mock.patch.object(
                                calls, "_close_demand"))
                        got = calls.after_freeze(
                            None, object(), 8537, SHA, deadline=deadline)
                    self.assertEqual(got["state"], "unavailable")
                    self.assertEqual(len(self.domain.opened), 1)
                    until = self.domain.opened[0][2]
                    # La demande expire exactement à la borne murale du gel,
                    # ni après (l'hôte resterait éveillé) ni avant (elle
                    # serait levée trop tôt) : les 90 s de latence simulée
                    # sont absorbées par l'échéance, pas ajoutées au mur.
                    self.assertEqual(until, started + calls.FREEZE_BUDGET_S)
                    if killed:
                        self.assertEqual(list(self.domain.rows.values()), [until])
                    else:
                        self.assertEqual(self.domain.rows, {})


if __name__ == "__main__":
    unittest.main()

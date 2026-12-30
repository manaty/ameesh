# SPDX-License-Identifier: AGPL-3.0-only
"""Train safety: durable intents, fresh CI after isolation, exact publication."""
from __future__ import annotations

import copy
import contextlib
import dataclasses
import io
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from ameesh import land, merge_queue, radar, resolutions, train, train_ci, train_git

from .test_l160e2_land import _Land
from .test_l160b_radar import MIG, _git, _write


def row(lot, **kw):
    return dict(work_item_id=lot, generation=lot, frozen_id=lot,
                frozen_sha=("%040x" % lot), target="main", source="github.com/o/r",
                branch="lot/%d" % lot, queued_ts=0, **kw)


class MemoryPorts:
    """External effects and CAS persistence are independent of engine instances."""
    def __init__(self, rows):
        self.rows, self.document = rows, None
        self.base = "a" * 40
        self.epoch = 0
        self.held = False
        self.effects, self.probes, self.notices = [], [], []
        self.ci_by_head = {}
        self.fired, self.admitted = True, True
        self.synced = None
        self.edges = []
        #: #8096: ensemble complet des fautifs déclaré pour le plan paused.
        self.faults = set()
        #: #11541: déclaration complète détaillée (liste vide et motif).
        self.fault_declaration = None

    def acquire(self, epoch):
        if epoch is not None:
            return epoch if self.held and self.epoch == epoch else None
        if self.held:
            return None
        self.epoch += 1
        self.held = True
        return self.epoch

    def release(self, epoch):
        if self.epoch == epoch:
            self.held = False

    def load(self):
        return copy.deepcopy(self.document)

    def save(self, state, expected, epoch):
        if not self.held or epoch != self.epoch:
            raise train.TrainError("stale target lease")
        if expected != (self.document or {}).get("revision", 0):
            raise train.TrainError("stale train revision")
        self.document = copy.deepcopy(dict(state, revision=expected + 1))
        return self.load()

    def entries(self):
        return copy.deepcopy(self.rows)

    def dependencies(self, rows):
        return copy.deepcopy(self.edges)

    def plan_faults(self, plan):
        return set(self.faults)

    def plan_fault_declaration(self, plan):
        if self.fault_declaration is not None:
            return copy.deepcopy(self.fault_declaration)
        if self.faults:
            return {"lots": set(self.faults), "reason": ""}
        return None

    def target(self):
        return self.base

    def qualify(self, rows, base, mode):
        if not self.admitted:
            raise train.TrainError("unknown historical author or missing review")
        return dict(base=base, mode=mode, members=[train.identity(r) for r in rows])

    def compose(self, base, rows, nonce, sync=None):
        self.probes.append([r["work_item_id"] for r in rows])
        token = train.digest([base, [train.identity(r) for r in rows], nonce])[:40]
        merged = dict(head=token, tree=train.digest([token, "tree"])[:40])
        if sync is not None:
            side = train.digest([base, sync, "sync"])[:40]
            merged["sync"] = dict(sync, base=base, head=side,
                                  tree=train.digest([side, "sync-tree"])[:40])
        return merged

    def sync(self, base):
        return copy.deepcopy(self.synced)

    def publish(self, plan, epoch):
        self.effects.append(("publish", plan["head"]))

    def start_ci(self, plan):
        self.effects.append(("ci", plan["head"]))

    def ci(self, plan):
        return dict(head=plan["head"], tree=plan["tree"], complete=True,
                    status=self.ci_by_head.get(plan["head"], "pending"))

    def authorize(self, plan):
        return dict(id=1, head=plan["head"]) if self.fired else None

    def promote(self, plan, fire, epoch):
        self.effects.append(("promote", plan["head"]))
        self.base = plan["head"]

    def reconcile(self, plan, fire, epoch):
        if self.base != plan["head"]:
            if self.base == plan["base"]:
                return None  # train_fire.reconcile: nothing pushed
            raise train.TrainError("remote target does not prove promotion")
        self.effects.append(("reconcile", plan["head"]))
        return dict(id=fire["id"], state="landed", plan=copy.deepcopy(plan))

    def quarantine(self, rows, reason, epoch):
        ids = {r["work_item_id"] for r in rows}
        self.rows = [r for r in self.rows if r["work_item_id"] not in ids]
        self.effects.append(("quarantine", sorted(ids)))

    def notify(self, reason, state):
        self.notices.append(reason)


class TrainTest(unittest.TestCase):
    def make(self, rows=None, **kw):
        self.ports = MemoryPorts(rows or [row(1)])
        self.engine = train.Engine(self.ports, source="github.com/o/r", target="main",
                                   policy=train.Policy(enabled=True, build_beta=False, **kw))
        return self.engine

    def test_disabled_has_no_storage_or_external_effect(self):
        ports = mock.Mock()
        engine = train.Engine(ports, source="x", target="main", policy=train.Policy())
        self.assertEqual(engine.step(3600), {"result": "off"})
        self.assertEqual(ports.mock_calls, [])

    def test_hour_or_five_ready_lots(self):
        engine = self.make()
        self.assertEqual(engine.step(3599)["result"], "idle")
        self.assertEqual(engine.step(3600)["result"], "ci")
        engine = self.make([row(i) for i in range(1, 6)])
        self.assertEqual(engine.step(1)["result"], "ci")

    def test_dependencies_before_priority_and_missing_blocker_waits(self):
        edges = [dict(work_item_id=1, blocker_id=2, blocking=True),
                 dict(work_item_id=3, blocker_id=99, blocking=True)]
        rows = [row(1, priority=1), row(2, priority=2), row(3, priority=1)]
        self.assertEqual([r["work_item_id"] for r in train.ordered(rows, edges)], [2, 1])
        edges.append(dict(work_item_id=2, blocker_id=1, blocking=True))
        self.assertEqual(train.ordered(rows, edges), [])

    def test_red_or_pending_never_promotes(self):
        engine = self.make()
        engine.step(3600)
        self.assertEqual(engine.step(3601)["result"], "ci")
        self.assertFalse(any(e[0] == "promote" for e in self.ports.effects))

    def test_one_ci_and_green_promotes_exact_head(self):
        engine = self.make()
        first = engine.step(3600)
        engine.step(3601)
        self.ports.ci_by_head[first["plan"]["head"]] = "green"
        self.assertEqual(engine.step(3602)["result"], "landed")
        self.assertEqual([e[0] for e in self.ports.effects], ["publish", "ci", "promote"])
        self.assertEqual(self.ports.base, first["plan"]["head"])
        self.assertFalse(self.ports.held)

    def test_mechanical_main_sync_is_persisted_with_the_plan(self):
        # #2727: a main commit unknown to the target is a mechanical member,
        # not a reviewed lot; the plan keeps its exact sha and tree.
        engine = self.make()
        self.ports.synced = dict(ref="main", sha="b" * 40)
        plan = engine.step(3600)["plan"]
        self.assertEqual(plan["sync"]["ref"], "main")
        self.assertEqual(plan["sync"]["sha"], "b" * 40)
        self.assertEqual(plan["sync"]["base"], plan["base"])
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.assertEqual(self.ports.document["plan"]["sync"], plan["sync"])
        # A restart rebuilds the same intent, with the same sync.
        self.ports.held = False  # the previous process died
        resumed = train.Engine(self.ports, source=engine.source, target=engine.target,
                               policy=train.Policy(enabled=True, build_beta=False))
        self.assertEqual(resumed.step(3601)["result"], "ci")
        self.assertEqual(self.ports.probes[-1], [1])

    def test_composition_sync_receipt_must_match_the_sync_adapter(self):
        engine = self.make()
        self.ports.synced = dict(ref="main", sha="b" * 40)
        compose = self.ports.compose
        self.ports.compose = lambda base, rows, nonce, sync=None: {
            key: value for key, value in compose(base, rows, nonce).items() if key != "sync"}
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertIn("no exact main sync receipt", outcome["error"])
        self.assertNotIn("publish", [e[0] for e in self.ports.effects])
        self.ports.compose = compose

    def test_composition_migration_mapping_is_persisted_with_the_plan(self):
        # #2400: a reconstruction reads the numbers from the plan, so the
        # engine must carry them exactly like the transport receipts.
        engine = self.make()
        compose = self.ports.compose
        mapping = [dict(work_item_id=1, reserved=525, landed=517, files=[])]
        self.ports.compose = lambda base, rows, nonce: dict(
            compose(base, rows, nonce), migrations=mapping)
        plan = engine.step(3600)["plan"]
        self.assertEqual(plan["migrations"], mapping)
        self.assertEqual(self.ports.document["plan"]["migrations"], mapping)
        self.ports.compose = compose

    def test_malformed_composition_migration_mapping_is_refused(self):
        for mapping in ([], [dict(work_item_id=99, reserved=1, landed=2)],
                        [dict(work_item_id=1, reserved="525", landed=517)]):
            with self.subTest(mapping=mapping):
                engine = self.make()
                compose = self.ports.compose
                self.ports.compose = lambda base, rows, nonce, mapping=mapping: dict(
                    compose(base, rows, nonce), migrations=mapping)
                outcome = engine.step(3600)
                self.assertEqual(outcome["result"], "refused", outcome)
                self.assertNotIn("publish", [e[0] for e in self.ports.effects])

    def test_missing_fire_and_withdrawal_prevent_promotion(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        self.ports.fired = False
        self.assertEqual(engine.step(3601)["result"], "awaiting-fire")
        self.ports.rows = []  # pilot removed a member from the queue
        self.assertEqual(engine.step(3602)["result"], "refused")
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_new_ci_attempt_after_waiting_for_fire_supersedes_green(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        self.ports.fired = False
        self.assertEqual(engine.step(3601)["result"], "awaiting-fire")
        self.ports.fired = True
        self.ports.ci_by_head[plan["head"]] = "pending"
        self.assertEqual(engine.step(3602)["result"], "ci")
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.ports.ci_by_head[plan["head"]] = "green"
        self.assertEqual(engine.step(3603)["result"], "landed")

    def test_red_after_waiting_for_fire_isolates_instead_of_promoting(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        self.ports.fired = False
        engine.step(3601)
        self.ports.fired = True
        self.ports.ci_by_head[plan["head"]] = "red"
        self.assertEqual(engine.step(3602)["result"], "empty")
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_ready_rechecks_exact_complete_ci_after_restart(self):
        for change in ("head", "complete"):
            with self.subTest(change=change):
                engine = self.make()
                plan = engine.step(3600)["plan"]
                self.ports.ci_by_head[plan["head"]] = "green"
                self.ports.fired = False
                engine.step(3601)
                old = self.ports.ci(plan)
                old[change] = "f" * 40 if change == "head" else False
                self.ports.ci = lambda p: old
                self.ports.fired = True
                self.assertEqual(engine.step(3602)["result"], "refused")
                self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_requeue_same_sha_invalidates_old_admission(self):
        engine = self.make()
        engine.step(3600)
        self.ports.rows[0]["generation"] += 1
        self.assertEqual(engine.step(3601)["result"], "refused")

    def test_target_move_unknown_review_wrong_ci_head_refuse(self):
        for change in ("target", "review", "ci"):
            with self.subTest(change=change):
                engine = self.make()
                plan = engine.step(3600)["plan"]
                if change == "target":
                    self.ports.base = "b" * 40
                elif change == "review":
                    self.ports.admitted = False
                else:
                    self.ports.ci = lambda p: dict(head="b" * 40, tree=p["tree"],
                                                   status="green", complete=True)
                self.assertEqual(engine.step(3601)["result"], "refused")
                self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_dispatch_intent_restart_does_not_duplicate_ci(self):
        engine = self.make()
        def lost(plan):
            raise OSError("dispatch response lost")
        self.ports.start_ci = lost
        with self.assertRaises(OSError):
            engine.step(3600)
        self.assertEqual(self.ports.document["phase"], "ci-intent")
        self.ports.held = False  # process died and its lease expired
        resumed = train.Engine(self.ports, source=engine.source, target=engine.target,
                                policy=engine.policy)
        self.assertEqual(resumed.step(3601)["result"], "ci")
        self.assertEqual([e[0] for e in self.ports.effects], ["publish"])

    def test_lost_merge_response_reconciles_without_second_merge(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        original = self.ports.promote
        def lost(plan, fire, epoch):
            original(plan, fire, epoch)
            raise OSError("push response lost")
        self.ports.promote = lost
        with self.assertRaises(OSError):
            engine.step(3601)
        self.assertEqual(self.ports.document["phase"], "promoting")
        self.assertEqual(self.ports.document["fire"], dict(id=1, head=plan["head"]))
        self.ports.held = False  # holder died; a new process resumes the intent
        resumed = train.Engine(self.ports, source=engine.source, target=engine.target,
                               policy=engine.policy)
        self.assertEqual(resumed.step(3602)["result"], "landed")
        self.assertEqual([e[0] for e in self.ports.effects].count("promote"), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("reconcile"), 1)

    def test_reconciliation_needs_exact_landed_receipt_before_changing_phase(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        original = self.ports.promote
        def lost(plan, fire, epoch):
            original(plan, fire, epoch)
            raise OSError("response lost")
        self.ports.promote = lost
        with self.assertRaises(OSError):
            engine.step(3601)
        self.ports.reconcile = lambda *args: None
        self.assertEqual(engine.step(3602)["result"], "refused")
        self.assertEqual(self.ports.document["phase"], "promoting")
        self.assertEqual([e[0] for e in self.ports.effects].count("promote"), 1)

    def _promotion_lost_before_effect(self):
        engine = self.make()
        plan = engine.step(3600)["plan"]
        self.ports.ci_by_head[plan["head"]] = "green"
        def lost(plan, fire, epoch):
            raise train.TrainError("target reservation lost before automatic promotion")
        self.ports.promote = lost
        self.assertEqual(engine.step(3601)["result"], "refused")
        self.assertEqual(self.ports.document["phase"], "promoting")
        self.ports.held = False  # the holder's lease expired
        return train.Engine(self.ports, source=engine.source, target=engine.target,
                            policy=engine.policy), plan

    def test_10222_promoting_with_target_at_base_terminates_without_promotion(self):
        resumed, plan = self._promotion_lost_before_effect()
        result = resumed.step(3602)
        self.assertEqual(result["result"], "invalidated")
        self.assertEqual(self.ports.document["phase"], "invalidated")
        self.assertEqual(self.ports.document["diagnosis"]["stage"], "promotion")
        self.assertIn("nothing promoted", self.ports.notices[-1])
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.assertEqual(self.ports.base, plan["base"])
        self.assertFalse(self.ports.held)  # reservation released for a fresh CI

    def test_10222_promoting_target_moved_during_reconciliation_stays_uncertain(self):
        resumed, plan = self._promotion_lost_before_effect()
        self.ports.reconcile = lambda *args: dict(id=1, state="landed", plan=plan)
        self.assertEqual(resumed.step(3602)["result"], "refused")
        self.assertEqual(self.ports.document["phase"], "promoting")

    def test_10222_promoting_target_neither_base_nor_head_stays_uncertain(self):
        resumed, _ = self._promotion_lost_before_effect()
        self.ports.base = "c" * 40
        result = resumed.step(3602)
        self.assertEqual(result["result"], "refused")
        self.assertIn("uncertain promotion: inspect", result["error"])
        self.assertEqual(self.ports.document["phase"], "promoting")

    def test_bisect_then_retest_remaining_union(self):
        engine = self.make([row(1), row(2)], threshold=2)
        plan = engine.step(0)["plan"]
        self.ports.ci_by_head[plan["head"]] = "red"
        self.assertEqual(engine.step(1)["result"], "recomposed")
        for at, outcome in ((2, "red"), (4, "green")):
            plan = engine.step(at)["plan"]
            self.ports.ci_by_head[plan["head"]] = outcome
            result = engine.step(at + 1)
            self.assertEqual(result["result"], "recomposed")
        final = engine.step(6)["plan"]
        self.assertFalse(final["diagnostic"])
        # Even a final composition with a previously tested tree has a new
        # commit identity, so the preceding probe's CI cannot certify it.
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 4)
        self.assertEqual([r["work_item_id"] for r in final["members"]], [2])
        self.assertEqual(engine.step(7)["result"], "ci")
        self.ports.ci_by_head[final["head"]] = "green"
        self.assertEqual(engine.step(8)["result"], "landed")

    def test_green_halves_red_union_pauses_without_loop_or_merge(self):
        engine = self.make([row(1), row(2)], threshold=2)
        plan = engine.step(0)["plan"]
        self.ports.ci_by_head[plan["head"]] = "red"
        engine.step(1)
        for at in (2, 4):
            plan = engine.step(at)["plan"]
            self.ports.ci_by_head[plan["head"]] = "green"
            result = engine.step(at + 1)
        self.assertEqual(result["result"], "paused")
        self.assertEqual(engine.step(36000)["result"], "paused")
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])

    def test_bisection_includes_proven_prerequisite_context(self):
        engine = self.make([row(1), row(2)], threshold=2)
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        root = engine.step(0)["plan"]
        self.ports.ci_by_head[root["head"]] = "red"
        engine.step(1)
        first = engine.step(2)["plan"]
        self.ports.ci_by_head[first["head"]] = "green"
        engine.step(3)
        second = engine.step(4)["plan"]
        self.assertEqual([r["work_item_id"] for r in second["suspects"]], [2])
        self.assertEqual([r["work_item_id"] for r in second["members"]], [1, 2])
        self.ports.ci_by_head[second["head"]] = "red"
        result = engine.step(5)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])
        self.assertIn(("quarantine", [2]), self.ports.effects)

    def test_faulty_prerequisite_defers_dependent_without_false_blame(self):
        engine = self.make([row(1), row(2)], threshold=2)
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        root = engine.step(0)["plan"]
        self.ports.ci_by_head[root["head"]] = "red"
        engine.step(1)
        first = engine.step(2)["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(3)["result"], "empty")
        self.assertEqual([r["work_item_id"] for r in self.ports.rows], [2])
        self.assertEqual([e for e in self.ports.effects if e[0] == "quarantine"],
                         [("quarantine", [1])])

    def test_second_diagnostic_never_reintroduces_quarantined_members(self):
        engine = self.make([row(1), row(2), row(3)], threshold=3)
        plan = engine.step(0)["plan"]
        self.ports.ci_by_head[plan["head"]] = "red"
        engine.step(1)
        first = engine.step(2)["plan"]
        self.ports.ci_by_head[first["head"]] = "red"  # exclude 1
        engine.step(3)
        rest = engine.step(4)["plan"]
        self.ports.ci_by_head[rest["head"]] = "green"  # diagnostic 2,3
        engine.step(5)
        union = engine.step(6)["plan"]
        # A later complete run can fail even when the probe was green.
        self.ports.ci_by_head[union["head"]] = "red"
        # If a new dependency points at the excluded lot, 2 must wait;
        # including 1 as prerequisite context would resurrect a quarantine.
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        last = engine.step(7)["plan"]
        self.assertEqual([r["work_item_id"] for r in last["members"]], [3])
        self.assertNotIn(1, self.ports.probes[-1])


class TrainGitTest(_Land):
    def setUp(self):
        super().setUp()
        path = ".github/workflows/tests.yml"
        os.makedirs(os.path.join(self.repo, ".github/workflows"))
        with open(os.path.join(self.repo, path), "w") as fh:
            fh.write("audited test workflow\n")
        script = "planner.py"
        with open(os.path.join(self.repo, script), "w") as fh:
            fh.write("audited executable planner\n")
        os.chmod(os.path.join(self.repo, script), 0o755)
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "add", path, script)
        _git(self.repo, "commit", "-qm", "test CI contract")
        _git(self.repo, "push", "-q", "origin", "main")
        blob = _git(self.repo, "rev-parse", "main:" + path)
        self.workflows = (train_ci.Workflow(path, ("suite",), sources=(
            (path, blob), (script, _git(self.repo, "rev-parse", "main:" + script)))),)
        self.clone = resolutions.Replayer(self.repo, os.path.join(self.tmp, "train.clone"))
        self.repository = train_git.Repository(self.project, self.clone)

    def plan(self):
        members = [self.queued(1), self.queued(4)]
        base = self.repository.target("main")
        merged = self.repository.compose("main", base, members)
        return dict(source=self.repository.source, target="main", base=base, members=members,
                    branch="integration/train-test-1", **merged)

    def test_deterministic_composition_publish_then_atomic_exact_promotion(self):
        plan = self.plan()
        self.assertEqual(self.repository.compose("main", plan["base"], plan["members"]),
                         {k: plan[k] for k in ("head", "tree")})
        self.assertEqual(self.repository.published(plan), "")   # #6978 : absente
        self.repository.publish(plan, key="p:main", epoch=1, owner="one", workflows=self.workflows)
        self.assertEqual(self.repository.published(plan), plan["head"])
        self.assertEqual(_git(self.origin, "rev-parse", "main"), plan["base"])
        self.assertEqual(_git(self.origin, "rev-parse", plan["branch"]), plan["head"])
        self.repository.promote(plan, key="p:main", epoch=1, owner="one")
        self.assertEqual(_git(self.origin, "rev-parse", "main"), plan["head"])
        self.assertEqual(_git(self.origin, "rev-parse", "main^{tree}"), plan["tree"])

    def test_stale_freeze_names_every_moved_lot_and_both_exact_heads(self):
        # #753: a favorable verdict on a later head must not make the
        # published branch silently eligible on an obsolete declared freeze.
        members = [self.queued(1), self.queued(4)]
        stale = members[0]["frozen_sha"]
        published = members[1]["frozen_sha"]
        _git(self.repo, "push", "-q", "origin", "+lot/4-d:lot/1-a")
        _git(self.repo, "push", "-q", "origin", "+lot/1-a:lot/4-d")
        with self.assertRaisesRegex(train.TrainError, "member moved beyond its exact freeze") as caught:
            self.repository.check_members("main", members)
        for expected in ("#1", "#4", "lot/1-a", "lot/4-d",
                         "frozen=" + stale, "published=" + published):
            self.assertIn(expected, str(caught.exception))
        self.assertEqual(_git(self.origin, "for-each-ref", "--format=%(refname)",
                              "refs/heads/integration/", self.project.lease_ref), "")

    def test_unqualified_conflict_names_exact_lot_and_composition_context(self):
        # #1651: a raw conflict must name the context requiring a qualified
        # transport, rather than invite another attempt at the same raw head.
        members = [self.queued(1), self.queued(2)]
        base = self.repository.target("main")
        with self.assertRaisesRegex(train.TrainError, "train conflict needs a reviewed delta") as caught:
            self.repository.compose("main", base, members)
        for expected in ("#2", "base=", "frozen=" + members[1]["frozen_sha"], "shared.py"):
            self.assertIn(expected, str(caught.exception))
        self.assertEqual(_git(self.origin, "rev-parse", "main"), base)
        self.assertEqual(_git(self.origin, "for-each-ref", "--format=%(refname)",
                              "refs/heads/integration/", self.project.lease_ref), "")

    def test_moved_train_ref_and_older_epoch_never_promote(self):
        plan = self.plan()
        self.repository.publish(plan, key="p:main", epoch=2, owner="two", workflows=self.workflows)
        with self.assertRaises(land._LeaseRefused):
            self.repository.promote(plan, key="p:main", epoch=1, owner="one")
        _git(self.origin, "update-ref", "refs/heads/" + plan["branch"], plan["base"])
        with self.assertRaisesRegex(train.TrainError, "ref moved"):
            self.repository.promote(plan, key="p:main", epoch=2, owner="two")
        self.assertEqual(_git(self.origin, "rev-parse", "main"), plan["base"])

    def test_stale_or_missing_ci_contract_refuses_before_any_remote_write(self):
        plan = self.plan()
        stale = dataclasses.replace(self.workflows[0], sources=((self.workflows[0].path, "f" * 40),))
        for contract in ((), (stale,)):
            with self.subTest(contract=contract), self.assertRaises(train.TrainError):
                self.repository.publish(plan, key="p:main", epoch=1, owner="one",
                                        workflows=contract)
            self.assertEqual(_git(self.origin, "for-each-ref", "--format=%(refname)",
                                  "refs/heads/integration/", self.project.lease_ref), "")

    def test_symlink_with_audited_blob_is_not_an_executable_ci_source(self):
        plan = self.plan()
        path, blob = self.workflows[0].sources[0]
        _git(self.clone.path, "read-tree", plan["head"])
        _git(self.clone.path, "update-index", "--cacheinfo", "120000", blob, path)
        tree = _git(self.clone.path, "write-tree")
        head = _git(self.clone.path, "commit-tree", tree, "-p", plan["head"], "-m", "symlink")
        with self.assertRaisesRegex(train.TrainError, "full-suite source differs"):
            self.repository.publish(dict(plan, head=head, tree=tree), key="p:main", epoch=1,
                                    owner="one", workflows=self.workflows)
        self.assertEqual(_git(self.origin, "for-each-ref", "--format=%(refname)",
                              "refs/heads/integration/", self.project.lease_ref), "")

    def test_protected_target_refuses_before_publication(self):
        project = dataclasses.replace(self.project, protected=("main",))
        repository = train_git.Repository(project, self.clone)
        with self.assertRaisesRegex(train.TrainError, "protected"):
            repository.target("main")

    def test_missing_radar_profile_is_diagnosed_without_implicit_clone(self):
        args = types.SimpleNamespace(queue_command="add", repo=self.repo, id=1, actor="runner")
        # #1761 : la garde ne vaut que pour un hôte qui DÉCLARE des projets de
        # radar (ici un seul, qui ne correspond pas à ce dépôt) ; sans aucun
        # projet déclaré, `queue add` garde son clone jetable.
        cfg = dataclasses.make_dataclass("Cfg", ["state_dir", "radar"])(
            self.cfg.state_dir,
            {"projects": {"other": {"repo": os.path.join(self.tmp, "other-repo")}}})
        err = io.StringIO()
        with mock.patch.object(merge_queue, "radar_project", return_value=None), \
                mock.patch.object(merge_queue, "enter") as enter, contextlib.redirect_stderr(err):
            self.assertEqual(merge_queue.run(cfg, None, args), 1)
        enter.assert_not_called()
        self.assertIn("radar.projects", err.getvalue())
        self.assertIn("local checkout", err.getvalue())


class Recorder:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def reserve(self, row, path, old, number, target, base=None):
        self.calls.append((row["work_item_id"], old, number))
        if self.fail:
            raise train.MemberDeferred(row, "reservation refused by fixture")


class MigrationCompositionTest(_Land):
    """#2400 : the train composes a member whose migration is stale."""

    def setUp(self):
        super().setUp()
        _write(self.repo, MIG + "/0005_base.sql", "-- 5\n")
        _write(self.repo, "src/ameesh/rollback/0005_restore.sql", "-- 5\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base migration")
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "checkout", "-q", "-b", "lot/9-migration", "main")
        _write(self.repo, MIG + "/0009_stale.sql", "-- 9 stale\n")
        _write(self.repo, "src/ameesh/rollback/0009_restore.sql", "-- 9 restore\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "stale migration 9")
        _git(self.repo, "push", "-q", "origin", "lot/9-migration")
        self.frozen = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        self.clone = resolutions.Replayer(self.repo, os.path.join(self.tmp, "migration.clone"))
        self.recorder = Recorder()
        self.repository = train_git.Repository(self.project, self.clone,
                                               migrations=self.recorder)
        self.member = dict(work_item_id=9, generation=1, frozen_id=1,
                           frozen_sha=self.frozen, target="main",
                           source=self.repository.source, branch="lot/9-migration",
                           queued_ts=0)

    def compose(self, **kw):
        base = self.repository.target("main")
        return self.repository.compose("main", base, [self.member], **kw)

    def test_stale_number_continues_the_target_and_the_plan_is_reconstructible(self):
        plan = self.compose()
        self.assertEqual(self.recorder.calls, [(9, 9, 6)])
        self.assertEqual(plan["migrations"], [{
            "work_item_id": 9, "reserved": 9, "landed": 6,
            "files": [
                {"from": MIG + "/0009_stale.sql", "to": MIG + "/0006_stale.sql"},
                {"from": "src/ameesh/rollback/0009_restore.sql",
                 "to": "src/ameesh/rollback/0006_restore.sql"},
            ]}])
        self.assertEqual(_git(self.clone.path, "show", plan["head"] + ":" + MIG + "/0006_stale.sql"),
                         "-- 6 stale")
        self.assertIn("ameesh-migration: 9 9 6", _git(self.clone.path, "log", "-1",
                                                      "--format=%B", plan["head"]))
        with self.assertRaises(AssertionError):
            _git(self.clone.path, "show", plan["head"] + ":" + MIG + "/0009_stale.sql")
        again = self.compose(migrations=plan["migrations"])
        self.assertEqual(again["head"], plan["head"])
        self.assertEqual(again["tree"], plan["tree"])
        self.assertEqual(self.recorder.calls, [(9, 9, 6)])

    def test_a_project_that_names_no_migration_directory_still_renumbers(self):
        """#10301 : le projet du train ne porte pas le dossier de migrations.

        La composition le lit alors dans le clone qu'elle compose, au lieu de
        reprendre le numéro réservé tel quel (NONCONTIGUOUS_ADDITION).
        """
        project = dataclasses.replace(self.project, migrations="")
        repository = train_git.Repository(project, self.clone,
                                          migrations=self.recorder)
        base = repository.target("main")
        plan = repository.compose("main", base, [self.member])
        self.assertEqual(self.recorder.calls, [(9, 9, 6)])
        self.assertEqual([(entry["reserved"], entry["landed"])
                          for entry in plan["migrations"]], [(9, 6)])
        self.assertEqual(_git(self.clone.path, "show",
                              plan["head"] + ":" + MIG + "/0006_stale.sql"),
                         "-- 6 stale")

    def test_reservation_refusal_defers_the_member_before_publication(self):
        self.repository.migrations = Recorder(fail=True)
        with self.assertRaisesRegex(train.MemberDeferred, "reservation refused"):
            self.compose()
        self.assertEqual(_git(self.origin, "rev-parse", "main"),
                         _git(self.repo, "rev-parse", "main"))

    def test_a_historical_migration_change_defers_the_member(self):
        _git(self.repo, "checkout", "-q", "-b", "lot/8-history", "main")
        _write(self.repo, MIG + "/0005_base.sql", "-- changed\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "change history")
        _git(self.repo, "push", "-q", "origin", "lot/8-history")
        frozen = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        member = dict(self.member, work_item_id=8, generation=8, frozen_id=8,
                      frozen_sha=frozen, branch="lot/8-history", source=self.repository.source)
        base = self.repository.target("main")
        with self.assertRaisesRegex(train.MemberDeferred, "historical migration"):
            self.repository.compose("main", base, [member])


class MainSyncTest(unittest.TestCase):
    """#2727 : main en avance est un membre mécanique, sans avis ni lot."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-2727-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _write(self.repo, "base.txt", "base\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "base")
        self.origin = os.path.join(self.tmp, "origin.git")
        _git(self.tmp, "clone", "-q", "--bare", self.repo, self.origin)
        _git(self.repo, "remote", "add", "origin", self.origin)
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "checkout", "-qb", "develop")
        _git(self.repo, "push", "-q", "origin", "develop")
        _git(self.repo, "checkout", "-q", "main")
        _write(self.repo, "prod.txt", "prod\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "prod")
        _git(self.repo, "push", "-q", "origin", "main")
        self.main_tip = _git(self.repo, "rev-parse", "main")
        _git(self.repo, "checkout", "-q", "develop")
        _git(self.repo, "checkout", "-qb", "lot/1")
        _write(self.repo, "lot.txt", "lot\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "lot 1")
        _git(self.repo, "push", "-q", "origin", "lot/1")
        self.clone = resolutions.Replayer(self.repo, os.path.join(self.tmp, "clone"))
        self.project = radar.Project(name="p", repo=self.repo, target="develop",
                                     github="o/r")
        self.repository = train_git.Repository(self.project, self.clone)
        self.member = dict(work_item_id=1, generation=1, frozen_id=1,
                           frozen_sha=_git(self.repo, "rev-parse", "lot/1"),
                           target="develop", source=merge_queue.source_of(self.repo),
                           branch="lot/1", queued_ts=0)

    def test_main_ahead_is_a_mechanical_member_before_the_lots(self):
        base = self.repository.target("develop")
        sync = self.repository.main_sync("develop", base)
        self.assertEqual(sync, dict(ref="main", sha=self.main_tip))
        composed = self.repository.compose("develop", base, [self.member], sync=sync)
        self.assertEqual(composed["sync"]["sha"], self.main_tip)
        self.assertEqual(composed["sync"]["base"], base)
        self.assertEqual(_git(self.clone.path, "rev-parse", composed["head"] + "^2"),
                         self.main_tip)
        self.assertIn("ameesh-sync: main " + self.main_tip,
                      _git(self.clone.path, "show", "-s", "--format=%B", composed["head"]))
        self.assertEqual(_git(self.clone.path, "show", composed["head"] + ":prod.txt"), "prod")
        self.assertEqual(_git(self.clone.path, "show", composed["head"] + ":lot.txt"), "lot")
        # The exact persisted receipt rebuilds the same tree and head.
        again = self.repository.compose("develop", base, [self.member],
                                        sync=composed["sync"])
        self.assertEqual((again["head"], again["tree"]),
                         (composed["head"], composed["tree"]))

    def test_main_already_merged_needs_no_sync(self):
        _git(self.repo, "checkout", "-q", "develop")
        _git(self.repo, "merge", "--no-ff", "-m", "merge main", "main")
        _git(self.repo, "push", "-q", "origin", "develop")
        self.assertIsNone(self.repository.main_sync("develop",
                                                    self.repository.target("develop")))

    def test_main_target_has_no_mechanical_sync(self):
        self.assertIsNone(self.repository.main_sync("main", self.repository.target("main")))

    def test_main_sync_conflict_is_named_and_never_composed(self):
        _git(self.repo, "checkout", "-q", "develop")
        _write(self.repo, "base.txt", "develop\n")
        _git(self.repo, "commit", "-qam", "develop edit")
        _git(self.repo, "push", "-q", "origin", "develop")
        _git(self.repo, "checkout", "-q", "main")
        _write(self.repo, "base.txt", "main\n")
        _git(self.repo, "commit", "-qam", "main edit")
        _git(self.repo, "push", "-q", "origin", "main")
        tip = _git(self.repo, "rev-parse", "main")
        base = self.repository.target("develop")
        sync = self.repository.main_sync("develop", base)
        with self.assertRaisesRegex(train.TrainError,
                                    "main sync conflict .*base.txt") as caught:
            self.repository.compose("develop", base, [self.member], sync=sync)
        self.assertIn(tip, str(caught.exception))

    def test_persisted_sync_no_longer_on_main_is_refused(self):
        base = self.repository.target("develop")
        sync = self.repository.main_sync("develop", base)
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "reset", "-q", "--hard", "develop")
        _git(self.repo, "commit", "--allow-empty", "-qm", "rewritten main")
        _git(self.repo, "push", "-q", "--force", "origin", "main")
        with self.assertRaisesRegex(train.TrainError, "no longer on main"):
            self.repository.validate_sync(dict(sync, base=base))

    def test_main_sync_regenerates_a_generated_file_instead_of_refusing(self):
        # dev1: a generated file (domains.json on Nexlink) conflicts on a main
        # sync; land.merge regenerates it, the sync must not refuse the packet.
        generated = (radar.Generated(
            "generated.txt", "printf 'generated\\n' > generated.txt"),)
        project = radar.Project(name="p", repo=self.repo, target="develop",
                                github="o/r", generated=generated)
        repository = train_git.Repository(project, self.clone)
        _git(self.repo, "checkout", "-q", "develop")
        _write(self.repo, "generated.txt", "develop\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "develop generated")
        _git(self.repo, "push", "-q", "origin", "develop")
        _git(self.repo, "checkout", "-q", "main")
        _write(self.repo, "generated.txt", "main\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "main generated")
        _git(self.repo, "push", "-q", "origin", "main")
        base = repository.target("develop")
        sync = repository.main_sync("develop", base)
        self.assertIsNotNone(sync)
        composed = repository.compose("develop", base, [self.member], sync=sync)
        self.assertEqual(_git(self.clone.path, "show",
                              composed["head"] + ":generated.txt"), "generated")

# SPDX-License-Identifier: AGPL-3.0-only
"""Real SQL receipts through the runtime, including final-gate races/restart."""
import types
import unittest
from unittest import mock

from ameesh import land, merge_queue, train, train_ci, train_fire, train_runtime, train_store, work
from .support import PgTestCase
from .test_1467_train import MemoryPorts, row


class MigrationReconcileTest(unittest.TestCase):
    def test_landing_bookkeeping_requires_a_confirmed_receipt(self):
        for receipt in (None, {"state": "landed"}):
            with self.subTest(receipt=receipt):
                runtime = object.__new__(train_runtime.Runtime)
                runtime.repository = mock.Mock(source="github.com/o/r")
                runtime.target_branch = "main"
                runtime.ledger = mock.Mock()
                runtime.ledger.acquire.return_value = 7
                runtime.fires = mock.Mock()
                runtime.fires.reconcile.return_value = receipt
                runtime.migrations = mock.Mock()
                runtime.migrations.landed.return_value = []
                runtime.settlement = None
                runtime.notify = mock.Mock()
                plan = dict(source="github.com/o/r", target="main",
                            migrations=[dict(work_item_id=1, reserved=525, landed=517)])
                self.assertIs(runtime.reconcile(plan, {"id": "fire"}, 7), receipt)
                if receipt is None:
                    runtime.migrations.landed.assert_not_called()
                else:
                    runtime.migrations.landed.assert_called_once_with(
                        plan, path=runtime.repository.clone.path)


class SettlementReconcileTest(unittest.TestCase):
    def test_landing_receipt_leaves_member_delivery_to_the_durable_pass(self):
        for receipt in (None, {"state": "landed"}):
            with self.subTest(receipt=receipt):
                runtime = object.__new__(train_runtime.Runtime)
                runtime.repository = mock.Mock(source="github.com/o/r")
                runtime.target_branch = "main"
                runtime.ledger = mock.Mock()
                runtime.ledger.acquire.return_value = 7
                runtime.fires = mock.Mock()
                runtime.fires.reconcile.return_value = receipt
                runtime.migrations = None
                runtime.settlement = mock.Mock()
                runtime.settlement.reconcile.return_value = ([{"lot": 1}], ["down"])
                runtime.notify = mock.Mock()
                plan = dict(source="github.com/o/r", target="main", head="a" * 40,
                            members=[dict(work_item_id=1, generation=1, target="main",
                                          frozen_id=3, frozen_sha="b" * 40)])
                self.assertIs(runtime.reconcile(plan, {"id": "fire"}, 7), receipt)
                runtime.settlement.reconcile.assert_not_called()
                entries = [dict(lot=1, head=plan["head"], target="main", frozen_id=3)]
                self.assertEqual(runtime.settle_pending(entries, now=10),
                                 ([{"lot": 1}], ["down"]))
                runtime.settlement.reconcile.assert_called_once_with(
                    entries, path=runtime.repository.clone.path, now=10)


class TrainRuntimeTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE merge_locks RESTART IDENTITY CASCADE")
        self.memory = MemoryPorts([row(1)])
        self.project = types.SimpleNamespace(name="runtime-test", github="o/r")
        self.ledger = train_store.Ledger(self.db, self.project, "main", "runner")
        self.fires = train_fire.Fires(None, self.ledger)
        self.repository = mock.Mock(project=self.project, source="github.com/o/r")
        self.repository.target.side_effect = lambda target: self.memory.target()
        self.repository.main_sync.return_value = None
        self.repository.compose.side_effect = lambda target, base, rows, nonce, sync=None: \
            self.memory.compose(base, rows, nonce, sync=sync)
        self.repository.publish.side_effect = lambda plan, **kw: self.memory.effects.append(
            ("publish", plan["head"]))
        self.repository.promote.side_effect = lambda plan, **kw: self.memory.promote(plan, {}, kw["epoch"])
        self.ci = mock.Mock(slug="o/r", workflows=(train_ci.Workflow(
            ".github/workflows/tests.yml", ("suite",),
            sources=((".github/workflows/tests.yml", "d" * 40),)),))
        self.ci.read.side_effect = self.memory.ci
        self.admissions = mock.Mock()
        self.admissions.entries.side_effect = self.memory.entries
        self.admissions.qualify.side_effect = self.memory.qualify
        self.admissions.dependencies.side_effect = self.memory.dependencies
        self.policy = train.Policy(enabled=True, build_beta=False)
        self.role = mock.patch.object(train_fire.Fires, "_still_pilot", return_value=True)
        self.role.start()
        self.addCleanup(self.role.stop)
        self.runtime = self.runtime_for()
        self.engine = self.engine_for(self.runtime)

    def runtime_for(self, **kw):
        return train_runtime.Runtime(**dict(dict(ledger=self.ledger, repository=self.repository,
            ci=self.ci, fires=self.fires, admissions=self.admissions, target="main",
            policy=self.policy, notify=self.memory.notify), **kw))

    def engine_for(self, runtime):
        return train.Engine(runtime, source=self.repository.source, target="main", policy=self.policy)

    def test_8096_plan_faults_reads_the_declaration_through_admissions(self):
        """#45460/#231037 : le runtime expose la déclaration persistante au moteur."""
        plan = {"id": "a" * 64}
        self.admissions.plan_faults.return_value = {7}
        self.assertEqual(self.runtime.plan_faults(plan), {7})
        self.admissions.plan_faults.assert_called_once_with(plan)

    def test_11541_plan_fault_declaration_reads_through_admissions(self):
        plan = {"id": "a" * 64}
        declaration = {"lots": set(), "reason": "instable"}
        self.admissions.plan_fault_declaration.return_value = declaration
        self.assertEqual(self.runtime.plan_fault_declaration(plan), declaration)
        self.admissions.plan_fault_declaration.assert_called_once_with(plan)

    def test_queue_alias_is_refused_before_any_remote_effect(self):
        self.admissions.entries.side_effect = lambda: [dict(row(1), target="origin/main")]
        raw_key = lambda project, target: "%s:%s" % (project.name, target)
        with mock.patch.object(land, "lock_key", side_effect=raw_key):
            result = self.engine.step(3600)
        self.assertEqual(result["result"], "refused", result)
        self.assertIn("queue target alias", result["error"])
        self.repository.publish.assert_not_called()
        self.repository.promote.assert_not_called()

    def test_alias_can_land_only_when_every_target_uses_the_shared_canonical_key(self):
        # #1374's shared lock contract; retain the raw admission target in
        # the manifest so a queue change still invalidates its identity.
        key = lambda project, target: "%s:%s" % (project.name, merge_queue._remote_branch(target))
        self.memory.rows[0]["target"] = "origin/main"
        with mock.patch.object(land, "lock_key", side_effect=key):
            ledger = train_store.Ledger(self.db, self.project, "refs/heads/main", "other")
            self.assertEqual(ledger.key, self.ledger.key)
            plan, _ = self.ready()
            self.assertEqual(plan["members"][0]["target"], "origin/main")
            self.assertEqual(self.engine.step(3602)["result"], "landed")

    def ready(self):
        outcome = self.engine.step(3600)
        self.assertEqual(outcome["result"], "ci", outcome)
        plan = self.ledger.load()["plan"]
        self.memory.ci_by_head[plan["head"]] = "green"
        outcome = self.engine.step(3601)
        self.assertEqual(outcome["result"], "awaiting-fire", outcome)
        with mock.patch.object(work, "corrector", return_value="pilot"):
            fire = self.fires.give(plan, actor="pilot")
        return plan, fire

    def test_sql_roundtrip_of_engine_tuple_proofs_can_publish_and_land(self):
        plan, fire = self.ready()
        outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "landed", outcome)
        current = self.ledger.ops.train_fire_read(self.ledger.key, plan["id"])
        self.assertEqual((current["state"], current["id"]), ("landed", fire["id"]))
        self.repository.publish.assert_called_once()
        self.assertEqual(self.repository.publish.call_args.kwargs["workflows"], self.ci.workflows)
        self.repository.promote.assert_called_once()

    def test_prevalidation_runs_before_publication(self):
        # #2644 : le port est appelé avant tout effet distant, donc avant le
        # bail et la publication ; une indisponibilité est décidée par le port.
        seen = []

        def port(head, base):
            seen.append((head, base, self.repository.publish.called))

        self.runtime = self.runtime_for(prevalidation=port)
        self.engine = self.engine_for(self.runtime)
        plan, _fire = self.ready()
        outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "landed", outcome)
        self.assertEqual(seen, [(plan["head"], plan["base"], False)])
        self.repository.publish.assert_called_once()

    def test_prevalidation_red_prevents_publication(self):
        # B1 dev1 : un rouge exécuté est un résultat, pas une publication
        # incertaine ; le paquet est arrêté (paused, terminal) et la
        # réservation rendue, sans rejouer la composition.
        def port(head, base):
            raise train.PrevalidationRed("run-red: tests.test_x")

        self.runtime = self.runtime_for(prevalidation=port)
        self.engine = self.engine_for(self.runtime)
        outcome = self.engine.step(3600)
        self.assertEqual(outcome["result"], "paused", outcome)
        self.assertIn("tests.test_x", outcome.get("error") or "")
        self.repository.publish.assert_not_called()
        self.ci.start.assert_not_called()
        state = self.ledger.load()
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["diagnosis"],
                         {"stage": "prevalidation", "why": "run-red: tests.test_x"})

    def test_migration_mapping_is_persisted_and_recorded_after_promotion(self):
        # #2400: composition reserves and the runtime records the landed
        # number only after a confirmed promotion, then frees it.
        compose = self.memory.compose
        mapping = [dict(work_item_id=1, reserved=525, landed=517, files=[])]
        self.memory.compose = lambda base, rows, nonce, sync=None: dict(
            compose(base, rows, nonce, sync=sync), migrations=mapping)
        allocator = mock.Mock()
        allocator.landed.return_value = []
        self.engine = self.engine_for(self.runtime_for(migrations=allocator))
        plan, _ = self.ready()
        self.assertEqual(plan["migrations"], mapping)
        self.assertEqual(self.ledger.load()["plan"]["migrations"], mapping)
        self.assertEqual(self.engine.step(3602)["result"], "landed")
        allocator.landed.assert_called_once()
        landed, = allocator.landed.call_args.args
        self.assertEqual(landed["migrations"], mapping)
        self.assertEqual(allocator.landed.call_args.kwargs["path"],
                         self.repository.clone.path)

    def test_migration_landing_record_failure_never_revokes_the_merge(self):
        compose = self.memory.compose
        mapping = [dict(work_item_id=1, reserved=525, landed=517, files=[])]
        self.memory.compose = lambda base, rows, nonce, sync=None: dict(
            compose(base, rows, nonce, sync=sync), migrations=mapping)
        allocator = mock.Mock()
        allocator.landed.return_value = ["record unavailable"]
        self.engine = self.engine_for(self.runtime_for(migrations=allocator))
        self.ready()
        outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "landed", outcome)
        self.assertIn("migration landing record incomplete: record unavailable",
                      self.memory.notices)

    def test_member_settlement_failure_never_revokes_the_merge(self):
        settlement = mock.Mock()
        settlement.reconcile.side_effect = lambda entries, **kw: (
            [dict(e) for e in entries], ["lot #1 not closed: db down"])
        self.engine = self.engine_for(self.runtime_for(settlement=settlement))
        plan, _ = self.ready()
        outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "landed", outcome)
        entries = settlement.reconcile.call_args.args[0]
        self.assertEqual([(e["lot"], e["head"], e["frozen_id"]) for e in entries],
                         [(1, plan["head"], 1)])
        self.assertEqual(settlement.reconcile.call_args.kwargs["path"],
                         self.repository.clone.path)
        self.assertIn("train member landing record incomplete: lot #1 not closed: db down",
                      self.memory.notices)
        state = self.ledger.load()
        self.assertEqual(state["phase"], "landed")
        self.assertEqual([e["lot"] for e in state["settlement_pending"]], [1])

    def test_already_landed_plan_delivers_its_members_once_on_the_next_pass(self):
        # #11531 : plan atterri avant le déploiement du correctif, sans file
        # de livraison : la passe suivante l'enrôle et livre ses membres.
        plan, _ = self.ready()
        self.assertEqual(self.engine.step(3602)["result"], "landed")
        persisted = self.ledger.load()
        self.assertEqual(persisted["phase"], "landed")
        # état écrit avant le correctif : ni file ni plan de livraison
        state = dict(persisted)
        state.pop("settlement_plan", None)
        state.pop("settlement_pending", None)
        epoch = self.ledger.acquire(None)
        self.addCleanup(self.ledger.release, epoch)
        self.ledger.save(state, int(state.get("revision", 0)), epoch)
        self.ledger.release(epoch)
        settlement = mock.Mock()
        settlement.reconcile.return_value = ([], [])
        self.engine = self.engine_for(self.runtime_for(settlement=settlement))
        self.engine.step(3603)
        settlement.reconcile.assert_called_once()
        entries = settlement.reconcile.call_args.args[0]
        self.assertEqual([(e["lot"], e["head"], e["plan"]) for e in entries],
                         [(1, plan["head"], plan["id"])])
        state = self.ledger.load()
        self.assertEqual(state["settlement_plan"], plan["id"])
        self.assertEqual(state["settlement_pending"], [])
        self.engine.step(3604)
        self.assertEqual(settlement.reconcile.call_count, 1)

    def test_settlement_failure_survives_a_new_composition_and_clears_on_retry(self):
        # #11531/#11542 : une retenue ou un échec temporaire garde l'entrée,
        # la file survit à la composition du paquet suivant, puis se solde.
        self.policy = train.Policy(enabled=True, build_beta=True)
        self.admissions.admitted.side_effect = lambda rows, slot, target, **kw: list(rows)
        settlement = mock.Mock()
        calls = []

        def reconcile(entries, **kw):
            calls.append([dict(e) for e in entries])
            if len(calls) == 1:
                return [dict(e) for e in entries], [
                    "lot #1 not closed: closure withheld: hold"]
            if len(calls) == 2:
                return [dict(e) for e in entries], []
            return [], []

        settlement.reconcile.side_effect = reconcile
        self.engine = self.engine_for(self.runtime_for(settlement=settlement))
        plan, _ = self.ready()
        self.assertEqual(self.engine.step(3602)["result"], "landed")
        self.assertEqual(len(calls), 1)
        state = self.ledger.load()
        self.assertEqual([e["lot"] for e in state["settlement_pending"]], [1])
        self.assertIn("closure withheld", self.memory.notices[-1])
        self.memory.rows.append(row(2))
        outcome = self.engine.step(3603)
        self.assertEqual(outcome["result"], "ci", outcome)
        self.assertEqual(len(calls), 2)
        state = self.ledger.load()
        self.assertEqual(state["phase"], "ci")
        self.assertEqual([e["lot"] for e in state["settlement_pending"]], [1])
        self.assertEqual(state["settlement_pending"][0]["head"], plan["head"])
        outcome = self.engine.step(3604)
        self.assertEqual(outcome["result"], "ci", outcome)
        self.assertEqual(len(calls), 3)
        self.assertEqual([(e["lot"], e["head"]) for e in calls[2]],
                         [(1, plan["head"])])
        state = self.ledger.load()
        self.assertEqual(state["settlement_pending"], [])

    def test_ci_rerun_after_engine_green_before_effect_retains_claim_without_push(self):
        plan, fire = self.ready()
        reads = 0
        def changed(plan):
            nonlocal reads
            reads += 1
            result = self.memory.ci(plan)
            if reads > 1:
                result.update(status="pending", complete=False)
            return result
        self.ci.read.side_effect = changed
        outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.repository.promote.assert_not_called()
        self.assertEqual(self.ledger.load()["phase"], "promoting")
        self.assertEqual(self.ledger.ops.train_fire_read(self.ledger.key, plan["id"])["state"],
                         "promoting")
        # Seeing the base on a fresh pass cannot authorize a replay (#10222 :
        # it ends the plan without promotion instead).
        self.assertEqual(self.engine_for(self.runtime_for()).step(3603)["result"], "invalidated")
        self.repository.promote.assert_not_called()
        self.assertEqual(self.ledger.load()["phase"], "invalidated")

    def test_withdrawal_after_authorization_before_claim_prevents_push(self):
        plan, fire = self.ready()
        authorize = self.runtime.authorize
        def withdraw(plan):
            receipt = authorize(plan)
            with mock.patch.object(work, "corrector", return_value="pilot"):
                self.fires.withdraw(plan, fire["id"], actor="pilot")
            return receipt
        with mock.patch.object(self.runtime, "authorize", side_effect=withdraw):
            outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.repository.promote.assert_not_called()
        self.assertEqual(self.ledger.ops.train_fire_read(self.ledger.key, plan["id"])["state"],
                         "revoked")

    def test_generation_changed_after_engine_validation_prevents_effect(self):
        plan, fire = self.ready()
        original = self.runtime.authorize
        def requeue(plan):
            receipt = original(plan)
            self.memory.rows[0]["generation"] += 1
            return receipt
        with mock.patch.object(self.runtime, "authorize", side_effect=requeue):
            outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertIn("requeued", outcome["error"])
        self.repository.promote.assert_not_called()

    def test_remote_member_moved_after_authorization_prevents_effect(self):
        self.ready()
        original = self.runtime.authorize
        def moved(plan):
            receipt = original(plan)
            self.repository.check_members.side_effect = train.TrainError("member moved beyond freeze")
            return receipt
        with mock.patch.object(self.runtime, "authorize", side_effect=moved):
            outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.repository.promote.assert_not_called()

    def test_new_open_prerequisite_after_authorization_prevents_effect(self):
        self.ready()
        original = self.runtime.authorize
        def dependency(plan):
            receipt = original(plan)
            self.memory.edges = [dict(work_item_id=1, blocker_id=2, blocking=True)]
            return receipt
        with mock.patch.object(self.runtime, "authorize", side_effect=dependency):
            outcome = self.engine.step(3602)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertIn("prerequisites changed", outcome["error"])
        self.repository.promote.assert_not_called()

    def test_lost_push_response_reconciles_real_receipt_under_new_epoch_without_replay(self):
        plan, fire = self.ready()
        def lost(plan, **kw):
            self.memory.base = plan["head"]
            raise train.TrainError("successful push response lost")
        self.repository.promote.side_effect = lost
        self.assertEqual(self.engine.step(3602)["result"], "refused")
        prior_epoch = self.engine.epoch
        restarted = self.engine_for(self.runtime_for())
        outcome = restarted.step(3603)
        self.assertEqual(outcome["result"], "landed", outcome)
        self.repository.promote.assert_called_once()
        completed = self.ledger.ops.train_fire_read(self.ledger.key, plan["id"])
        self.assertEqual(completed["state"], "landed")
        self.assertGreater(completed["epoch"], prior_epoch)

    def test_wrong_ci_source_or_target_or_missing_provider_cannot_construct_runtime(self):
        for kw in (dict(ci=mock.Mock(slug="other/repo")), dict(target="develop"),
                   dict(admissions=None)):
            with self.subTest(kw=kw), self.assertRaises(train.TrainError):
                self.runtime_for(**kw)

    def test_unknown_historical_proof_refuses_before_publication(self):
        self.memory.admitted = False
        outcome = self.engine.step(3600)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.repository.publish.assert_not_called()
        self.ci.start.assert_not_called()

    def test_reconciliation_for_another_source_cannot_use_this_targets_observation(self):
        plan, fire = self.ready()
        self.repository.target.reset_mock()
        with self.assertRaisesRegex(train.TrainError, "another runtime source"):
            self.runtime.reconcile(dict(plan, source="github.com/other/repo"), fire, self.engine.epoch)
        self.repository.target.assert_not_called()

    def test_missing_epoch_never_allows_quarantine_when_target_is_busy(self):
        with mock.patch.object(self.ledger, "acquire", return_value=None):
            with self.assertRaisesRegex(train.TrainError, "reservation lost"):
                self.runtime.quarantine([row(1)], "isolated failure", None)
        self.admissions.quarantine.assert_not_called()

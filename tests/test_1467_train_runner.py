# SPDX-License-Identifier: AGPL-3.0-only
"""One passage across real queue, policy Git, clone, leases and promotion.

CI and the provenance provider are explicit fixtures, never live services.
"""
import dataclasses
import json
import os
import shutil
import subprocess
import tempfile
import types
from datetime import datetime
from unittest import mock

from ameesh import (db as db_mod, prevalidation_calls, radar, registry, storage, train, train_ci,
                    train_fire, train_candidates, train_git, train_policy, train_runner,
                    train_transports, train_transport_journal, work)

from .support import PgTestCase
from .test_1467_train_review import author, verdict


class FixtureMechanics(train_policy.Versioned):
    """Explicit #1616 boundary fixture; integration probes use the real loader."""
    schema = "ameesh-mechanics/1"
    ci_packet = "full"
    # This fixture explicitly exercises the older named-fire policy too.
    # The new canon and automatic path are tested with both policy values.
    merge_named_fire = True
    merge_repeat_freeze = False
    merge_on_green_packet = True
    merge_post_merge_red = "forward_or_revert"
    families = ("codex", "claude", "deepseek")
    exclude_author_family = distinct_families = True
    # #9866 : plus de calendrier de paquet. Le train actif part dès qu'un lot
    # est admissible ; les méthodes de coupure de release ne le planifient pas.
    def cutoff(self, now):
        raise AssertionError("release calendar must not schedule a packet")

    next_cutoff = cutoff

    @property
    def review_policy(self):
        return self.policy

    def reviews_for(self, paths):
        risk, count = self._need(paths)
        return types.SimpleNamespace(risk=risk, reviews=count)


class TrainRunnerTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE merge_locks RESTART IDENTITY CASCADE")
        folder = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.publisher, self.host, self.origin = [os.path.join(self.root, name)
                                                for name in ("publisher", "host", "origin.git")]
        os.mkdir(self.publisher)
        self.git(self.publisher, "init", "-q", "-b", "main")
        for key, value in (("user.name", "fixture"), ("user.email", "fixture@example.invalid"),
                           ("core.hooksPath", os.devnull)):
            self.git(self.publisher, "config", key, value)
        self.cfg = types.SimpleNamespace(state_dir=os.path.join(self.root, "state"))
        self.project = radar.Project(name="runner-test", repo=self.host, target="main", github="o/r")
        self.write("federation.yaml", json.dumps(dict(review_policies=dict(
            risk_classes=dict(projects={self.project.name: dict(default="sensitive", rules=[])}),
            train_reviews=dict(schema="ameesh-train-reviews-policy/1", projects={
                self.project.name: dict(rules=[dict(paths=["**"], reviews=2)])})))))
        self.write(".github/workflows/tests.yml", "fixture workflow\n")
        self.base = self.commit("base")
        blob = self.git(self.publisher, "rev-parse", "HEAD:.github/workflows/tests.yml")
        self.workflows = (train_ci.Workflow(".github/workflows/tests.yml", ("suite",),
            sources=((".github/workflows/tests.yml", blob),)),)
        self.git(self.root, "clone", "-q", "--bare", self.publisher, self.origin)
        self.git(self.root, "clone", "-q", self.origin, self.host)
        self.git(self.publisher, "remote", "add", "origin", self.origin)
        self.git(self.publisher, "checkout", "-qb", "lot/member")
        self.write("content", "reviewed change\n")
        self.head = self.commit("member")
        self.git(self.publisher, "push", "-q", "origin", "lot/member")
        # The host's repository has never fetched the lot. The passage must
        # fetch it into its own clone before asking the historical provider.
        self.assertNotEqual(subprocess.run(["git", "-C", self.host, "cat-file", "-e", self.head],
                                          capture_output=True).returncode, 0)
        self.ops = storage.of(self.db).work
        registry.upsert(self.db, "author", harness="deepseek", host="fixture",
                        cwd=self.host, status="idle")
        item = work.add(self.db, title="runner fixture", app=self.project.name, source="fixture",
                        actor="fixture", assignee="author", branch="lot/member",
                        branch_target="main")
        mark = self.ops.add_milestone(item["id"], "frozen", sha=self.head, actor="fixture",
                                      verdict=None, note="")
        from ameesh import merge_queue
        self.ops.queue_add(item["id"], target="main", frozen_sha=self.head, note="", actor="fixture",
                           source=merge_queue.source_of(self.host), frozen_id=mark["id"])
        self.db.execute("INSERT INTO turn_costs (agent, harness, session, recorded_at)"
                        " VALUES ('author', 'deepseek', 's-author', now())")
        self.receipts = {}
        self.record_commit_receipt(self.head, harness="deepseek", item_id=item["id"])
        for reader, family in (("r1", "claude"), ("r2", "codex")):
            mark = self.ops.add_milestone(item["id"], "verdict", sha=self.head,
                                          actor=reader, verdict="ok", note="")
            _, receipt = verdict(mark["id"], reader, family, commit=self.head)
            receipt = dataclasses.replace(receipt, milestone={key: mark[key]
                for key in ("id", "actor", "at_ts", "sha", "verdict")})
            self.receipts[receipt.subject] = dataclasses.asdict(receipt)
            # #2928 : la porte sensible lit le reçu exact dans la base.
            self.db.execute(
                "INSERT INTO provenance_receipts"
                " (subject, sha, actor, session, turn, harness, work_item_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (subject) DO NOTHING",
                (receipt.subject, self.head, reader, "s-" + family, "t", family,
                 item["id"]))
        self.provider = types.SimpleNamespace(ProvenanceError=RuntimeError,
            receipt_for_commit=lambda db, sha: self.receipts.get("commit:" + sha),
            receipt_for_milestone=lambda db, mid: self.receipts.get("milestone:%d" % mid))
        self.mechanics = types.SimpleNamespace(MechanicsError=train.TrainError,
            load=mock.Mock(side_effect=FixtureMechanics))
        self.notices, self.api_calls = [], []
        # #2644 : le canon du banc n'a pas de `processus/mecanique.yaml` et le
        # port de prévalidation du train est couvert par
        # test_2644_prevalidation_calls et test_1467_train_runtime ; ce banc
        # reste hermétique (aucun plan ni hôte réel).
        gate = mock.patch.object(prevalidation_calls, "gate_train",
                                 return_value={"state": "green"})
        gate.start()
        self.addCleanup(gate.stop)
        self.key = self.project.name + ":main"
        self.now = datetime.fromisoformat("2026-10-15T11:00:00+02:00").timestamp()
        self.db.execute("UPDATE merge_queue SET queued_at=to_timestamp(%s)", [self.now - 3600])
        api = mock.patch.object(train_ci.GitHub, "_api", side_effect=self.api)
        api.start()
        self.addCleanup(api.stop)

    def git(self, path, *args):
        return subprocess.check_output(["git", "-C", path, *args], text=True,
                                       stderr=subprocess.PIPE).strip()

    def write(self, name, content):
        path = os.path.join(self.publisher, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(content)

    def commit(self, message):
        self.git(self.publisher, "add", "-A")
        self.git(self.publisher, "commit", "-qm", message)
        return self.git(self.publisher, "rev-parse", "HEAD")

    def record_commit_receipt(self, sha, *, actor="author", harness="deepseek", item_id=None):
        """Écrit le reçu de commit dans le fournisseur du banc **et** en base.

        #10048 : la porte du train lit la provenance des commits dans la base,
        comme en production (le fournisseur du train n'est qu'un adaptateur de
        lecture) ; depuis que la classe porte la base gelée, son attribution
        par delta lit réellement ce reçu. Un banc qui ne l'écrivait que dans le
        fournisseur faisait dire « author provenance unknown » à la porte.
        """
        receipt = dataclasses.asdict(author(sha, actor=actor, harness=harness))
        self.receipts["commit:" + sha] = receipt
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            (receipt["subject"], sha, receipt["actor"], receipt["session"],
             receipt["turn"], receipt["harness"], item_id))
        return receipt

    def passage(self, **kw):
        return train_runner.Passage(**dict(dict(cfg=self.cfg, project=self.project, owner="runner-a",
            policy=train.Policy(enabled=True),
            policy_path=self.publisher, policy_commit=self.base, workflows=self.workflows,
            provider=self.provider, mechanics=self.mechanics,
            notify=lambda reason, state: self.notices.append(reason)), **kw))

    def api(self, path):
        self.api_calls.append(path)
        if path.startswith("contents/"):
            return [dict(type="file", sha=self.workflows[0].sources[0][1])]
        if "/jobs?" in path:
            return [dict(jobs=[dict(id=1, name="suite", status="completed", conclusion="success")])]
        plan = self.ops.train_read(self.key)["plan"]
        return [dict(workflow_runs=[dict(id=1, run_attempt=1, head_sha=plan["head"],
            head_branch=plan["branch"], path=self.workflows[0].path, event="push",
            status="completed", conclusion="success")])]

    def test_disabled_passage_has_no_storage_git_or_ci_effect(self):
        passage = self.passage(policy=train.Policy())
        with mock.patch.object(passage, "runtime", side_effect=AssertionError("must stay off")):
            self.assertEqual(passage.step(mock.Mock(), self.now), {"result": "off"})
        self.assertIsNone(self.ops.train_read(self.key))
        self.assertFalse(os.path.exists(self.cfg.state_dir))
        self.assertEqual(self.api_calls, [])

    def packet_intake(self):
        original = self.ops.queue(None)[0]
        item_id = original["work_item_id"]
        self.db.execute("DELETE FROM merge_queue WHERE work_item_id = %s", (item_id,))
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (item_id,))
        freeze = next(mark for mark in self.ops.milestones(item_id, None)
                      if mark["id"] == original["frozen_id"])
        # Explicit #1756 boundary fixture; its real object has a separate probe.
        reader = mock.Mock(return_value=dict(sha=self.head, origin="frozen", declared=freeze, causes=[]))
        return original, reader

    def test_passage_intake_replays_real_generation_at_admission_then_keeps_active_manifest(self):
        original, reader = self.packet_intake()
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        # #2965/#9866: the candidate is really late until its admission proof
        # exists; there is no packet cutoff, so it composes on the first pass
        # after the freeze, not at a later slot.
        freeze_at = next(mark["at_ts"] for mark in
                         self.ops.milestones(original["work_item_id"], None)
                         if mark["id"] == original["frozen_id"])
        before = freeze_at - 1
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage(candidate=reader, initial=lambda db, **context: True)
        result = passage.step(self.db, before)
        self.assertEqual(result["result"], "idle", result)
        entry = result["enrollment"]["admitted"][0]["entry"]
        # #9866: the admission instant is when freeze *and verdicts* complete
        # (a few DB writes after `freeze_at`); step from it, never from a
        # fixed second after the freeze, or a slow bench makes the row late.
        admitted_at = float(result["enrollment"]["admitted"][0]["proof"]["members"][0]
                            ["history"]["reviews"]["admitted_ts"])
        self.assertGreater(entry["generation"], original["generation"])
        self.assertEqual(result["enrollment"]["deferred"], [])
        self.assertEqual(self.api_calls, [])
        self.assertIsNone(self.ops.train_read(self.key))
        shutil.rmtree(passage.repository_path())
        other_db = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other_db.close)
        restarted = self.passage(candidate=reader)  # No initial-history fixture on replay.
        result = restarted.step(other_db, admitted_at + 1)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(result["enrollment"]["admitted"][0]["entry"], entry)
        plan = result["plan"]
        self.assertEqual([train.identity(row) for row in plan["members"]], [train.identity(entry)])
        self.assertEqual(self.git(self.origin, "rev-parse", plan["branch"]), plan["head"])
        reader.reset_mock()
        result = restarted.step(other_db, admitted_at + 2)
        self.assertEqual(result["result"], "awaiting-fire", result)
        self.assertNotIn("enrollment", result)
        reader.assert_not_called()
        self.assertEqual(train.digest(self.ops.train_read(self.key)["plan"]), train.digest(plan))
        # #3139: the composed packet keeps the enrollment record of its pass.
        self.assertEqual(self.ops.train_read(self.key)["enrollment_deferred"], [])
        self.assertEqual(len(self.ops.train_read(self.key)["attempts"]), 1)
        self.assertEqual(self.ops.queue(None)[0]["generation"], entry["generation"])
        self.assertEqual(self.notices, [])

    def test_passage_intake_without_initial_history_names_the_refusal_without_allocation(self):
        original, reader = self.packet_intake()
        before = work.events(self.db, original["work_item_id"])
        result = self.passage(candidate=reader).step(self.db, self.now)
        self.assertEqual(result["result"], "idle", result)
        self.assertEqual(result["enrollment"]["admitted"], [])
        refused = result["enrollment"]["deferred"]
        self.assertEqual([row["work_item_id"] for row in refused], [original["work_item_id"]])
        self.assertIn("queue-history-unknown", refused[0]["reason"])
        # #3139: the refusal names the lot and its freeze, and the journal
        # carries the same facts lot by lot instead of one generic line.
        self.assertEqual(refused[0]["frozen_sha"], self.head)
        self.assertEqual(refused[0]["frozen_id"], original["frozen_id"])
        self.assertEqual(len(self.notices), 1)
        self.assertIn("lot #%d" % original["work_item_id"], self.notices[0])
        self.assertIn(self.head[:12], self.notices[0])
        self.assertIn("queue-history-unknown", self.notices[0])
        state = self.ops.train_read(self.key)
        self.assertEqual(state["phase"], "empty")
        self.assertEqual([row["lot"] for row in state["enrollment_deferred"]],
                         [original["work_item_id"]])
        self.assertEqual(state["enrollment_deferred"][0]["frozen_sha"], self.head)
        self.assertIn("queue-history-unknown",
                      state["enrollment_deferred"][0]["reason"])
        self.assertIsInstance(state["enrollment_checked_ts"], float)
        self.assertEqual(self.ops.queue(None), [])
        self.assertEqual(work.events(self.db, original["work_item_id"]), before)
        self.assertEqual(self.api_calls, [])
        # A second pass replaces the record instead of stacking stale refusals.
        self.passage(candidate=reader).step(self.db, self.now + 1)
        replay = self.ops.train_read(self.key)
        self.assertGreater(replay["revision"], state["revision"])
        self.assertEqual(len(replay["enrollment_deferred"]), 1)

    def test_competing_passage_cannot_read_candidates_or_allocate_without_target_reservation(self):
        _, reader = self.packet_intake()
        runtime = self.passage().runtime(self.db)
        epoch = runtime.acquire(None)
        self.addCleanup(runtime.release, epoch)
        passage = self.passage(owner="competing", candidate=reader,
                               initial=lambda db, **context: True)
        result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "busy", result)
        self.assertIn("lock train:", result["holder"])  # #10236
        reader.assert_not_called()
        self.assertEqual(self.ops.queue(None), [])
        self.assertFalse(os.path.exists(passage.repository_path()))
        self.assertEqual(self.api_calls, [])

    def test_passage_intake_refuses_epoch_lost_after_qualification_before_allocation(self):
        original, reader = self.packet_intake()
        before = work.events(self.db, original["work_item_id"])
        other_db = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other_db.close)

        def initial(db, **context):
            other_db.execute("UPDATE merge_locks SET owner = 'other', epoch = epoch + 1"
                             " WHERE target = %s", (self.key,))
            return True

        result = self.passage(candidate=reader, initial=initial).step(self.db, self.now)
        self.assertEqual(result["result"], "refused", result)
        self.assertIn("reservation lost", result["error"])
        self.assertEqual(result["enrollment"]["admitted"], [])
        self.assertEqual(self.ops.queue(None), [])
        self.assertEqual(work.events(self.db, original["work_item_id"]), before)
        self.assertEqual(self.db.query("SELECT * FROM integration_train_queue_receipts"), [])
        self.assertIsNone(self.ops.train_read(self.key))
        self.assertEqual(self.api_calls, [])

    def test_new_clone_reads_real_history_then_lands_exact_ci_head_across_connections(self):
        passage = self.passage()
        result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        plan, epoch = result["plan"], passage.epoch
        self.assertEqual(plan["proof"]["members"][0]["policy"]["reviews"], 2)
        self.assertTrue(plan["proof"]["members"][0]["history"]["reviews"]["gate"]["ok"])
        self.assertEqual(self.git(self.origin, "rev-parse", plan["branch"]), plan["head"])
        other_db = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other_db.close)
        result = passage.step(other_db, self.now + 1)
        self.assertEqual(result["result"], "awaiting-fire", result)
        self.assertEqual(passage.epoch, epoch)
        runtime = passage.runtime(other_db)
        with mock.patch.object(work, "corrector", return_value="pilot"):
            runtime.fires.give(plan, actor="pilot")
        with mock.patch.object(train_fire.Fires, "_still_pilot", return_value=True):
            result = passage.step(other_db, self.now + 2)
        self.assertEqual(result["result"], "landed", result)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
        self.assertEqual(self.git(self.host, "rev-parse", "HEAD"), self.base)
        self.assertIsNone(passage.epoch)
        self.assertEqual(self.notices, [])

    def test_train_landing_delivers_its_members_without_a_branch_sweep(self):
        """#11542 : la fusion du train solde chaque membre sur la tête promue,
        sans attendre le balayage des branches ni une PR."""
        passage = self.passage()
        result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        plan = result["plan"]
        self.assertEqual(passage.step(self.db, self.now + 1)["result"], "awaiting-fire")
        runtime = passage.runtime(self.db)
        with mock.patch.object(work, "corrector", return_value="pilot"):
            runtime.fires.give(plan, actor="pilot")
        with mock.patch.object(train_fire.Fires, "_still_pilot", return_value=True):
            result = passage.step(self.db, self.now + 2)
        self.assertEqual(result["result"], "landed", result)
        lot = plan["members"][0]["work_item_id"]
        item = work.get(self.db, lot)
        self.assertIn(item["state"], work.MERGED_STATES, item)
        merged = [mark for mark in work.milestones(self.db, lot)
                  if mark["kind"] == "merged" and not mark.get("annulled")]
        self.assertEqual([mark["sha"] for mark in merged], [plan["head"]])
        notes = [event["note"] for event in work.events(self.db, lot)]
        self.assertTrue(any("merge seen by the integration train of main" in note
                            for note in notes), notes)
        queue = next(row for row in self.ops.queue(None)
                     if int(row["work_item_id"]) == lot)
        self.assertEqual((queue["state"], queue["landing_sha"]),
                         ("landed", plan["head"]))

    def test_failed_member_settlement_is_retried_until_delivered(self):
        """#11542 : un échec temporaire ou une retenue de `work.deliver` garde
        le membre dans la file durable ; les passes suivantes le reprennent et
        le soldent, sans rejouer la fusion."""
        passage = self.passage()
        result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        plan = result["plan"]
        self.assertEqual(passage.step(self.db, self.now + 1)["result"], "awaiting-fire")
        runtime = passage.runtime(self.db)
        with mock.patch.object(work, "corrector", return_value="pilot"):
            runtime.fires.give(plan, actor="pilot")
        lot = plan["members"][0]["work_item_id"]
        real_deliver = work.deliver
        attempts = []

        def flaky(db, target_lot, **kw):
            attempts.append(target_lot)
            if len(attempts) == 1:
                raise RuntimeError("db temporarily unavailable")
            if len(attempts) == 2:
                return {"result": "withheld", "detail": "retention",
                        "retention": {"what": "hold", "motif": "waiting for pilot"}}
            return real_deliver(db, target_lot, **kw)

        with mock.patch.object(work, "deliver", side_effect=flaky), \
                mock.patch.object(train_fire.Fires, "_still_pilot", return_value=True):
            result = passage.step(self.db, self.now + 2)
            self.assertEqual(result["result"], "landed", result)
        self.assertEqual(work.get(self.db, lot)["state"], "qa")
        state = runtime.load()
        self.assertEqual([e["lot"] for e in state["settlement_pending"]], [lot])
        self.assertIn("db temporarily unavailable",
                      state["settlement_pending"][0]["last_error"])
        self.assertTrue(any("train member landing record incomplete" in notice
                            and "db temporarily unavailable" in notice
                            for notice in self.notices), self.notices)
        with mock.patch.object(work, "deliver", side_effect=flaky):
            result, deadline = passage.scheduled_step(self.db, self.now + 3)
        self.assertIn(result["result"], ("idle", "empty"), result)
        self.assertLessEqual(deadline, self.now + 3 + train_runner.PASSAGE_RETRY_S)
        state = runtime.load()
        self.assertEqual([e["lot"] for e in state["settlement_pending"]], [lot])
        self.assertIn("closure withheld: waiting for pilot",
                      state["settlement_pending"][0]["last_error"])
        with mock.patch.object(work, "deliver", side_effect=flaky):
            result = passage.step(self.db, self.now + 4)
        self.assertIn(result["result"], ("idle", "empty"), result)
        item = work.get(self.db, lot)
        self.assertIn(item["state"], work.MERGED_STATES, item)
        merged = [mark for mark in work.milestones(self.db, lot)
                  if mark["kind"] == "merged" and not mark.get("annulled")]
        self.assertEqual([mark["sha"] for mark in merged], [plan["head"]])
        queue = next(row for row in self.ops.queue(None)
                     if int(row["work_item_id"]) == lot)
        self.assertEqual((queue["state"], queue["landing_sha"]),
                         ("landed", plan["head"]))
        self.assertEqual(runtime.load()["settlement_pending"], [])
        self.assertEqual(attempts, [lot, lot, lot])

    def test_packet_enrollment_keeps_its_generation_through_cutoff_and_fresh_passage(self):
        original = self.ops.queue(None)[0]
        item_id = original["work_item_id"]
        # Known disposable history: remove this fixture's individual entry
        # without claiming a legacy-history qualification for any real lot.
        self.db.execute("DELETE FROM merge_queue WHERE work_item_id = %s", (item_id,))
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (item_id,))
        marks = self.ops.milestones(item_id, None)
        freeze = next(mark for mark in marks if mark["id"] == original["frozen_id"])
        candidate = dict(work_item_id=item_id, branch=original["branch"], target="main",
                         causes=[], candidate=dict(sha=self.head, origin="frozen", declared=freeze))
        passage = self.passage()
        runtime = passage.runtime(self.db)
        preparation = train_candidates.Preparation(self.db, self.project,
            repository=runtime.repository, history=runtime.admissions.history,
            policy=runtime.admissions.policy)
        enrolled = train_candidates.Enrollment(preparation, runtime.admissions,
            initial=lambda db, **context: True).enroll(candidate, self.base, actor="fixture")
        entry = enrolled["entry"]
        self.assertGreater(entry["generation"], original["generation"])
        self.assertNotIn("targeted_ci", enrolled["proof"]["members"][0])
        self.assertEqual(self.ops.milestones(item_id, None), marks)
        self.assertEqual(self.api_calls, [])

        # #2965/#9866: before its admission instant the candidate is late;
        # no cutoff is involved, and the first pass after that instant composes.
        slot = freeze["at_ts"] - 1
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        self.assertEqual(passage.step(self.db, slot + 1), {"result": "idle"})
        self.assertIsNone(self.ops.train_read(self.key))
        self.assertEqual(self.api_calls, [])

        shutil.rmtree(runtime.repository.clone.path)
        other_db = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other_db.close)
        restarted = self.passage()
        fresh = restarted.runtime(other_db)
        preparation = train_candidates.Preparation(other_db, self.project,
            repository=fresh.repository, history=fresh.admissions.history,
            policy=fresh.admissions.policy)
        # Unknown initial history after restart permits the typed replay,
        # with no new generation or journal entry.
        replay = train_candidates.Enrollment(preparation, fresh.admissions).enroll(
            candidate, self.base, actor="restarted-fixture")
        self.assertEqual(replay, enrolled)
        self.assertEqual(self.ops.milestones(item_id, None), marks)
        # The freeze and its two verdicts complete the admission a few DB
        # writes later; stepping at a fixed second after the freeze made the
        # row late on a slow bench (packet #9923). Read the actual instant.
        admitted_at = float(enrolled["proof"]["members"][0]["history"]["reviews"]
                            ["admitted_ts"])
        result = restarted.step(other_db, admitted_at + 1)
        self.assertEqual(result["result"], "ci", result)
        plan = result["plan"]
        self.assertEqual([train.identity(row) for row in plan["members"]], [train.identity(entry)])
        self.assertEqual(plan["proof"], enrolled["proof"])
        self.assertEqual(self.git(self.origin, "rev-parse", plan["branch"]), plan["head"])
        self.assertEqual(restarted.step(other_db, slot + 3601)["result"], "awaiting-fire")
        with mock.patch.object(work, "corrector", return_value="pilot"):
            restarted.runtime(other_db).fires.give(plan, actor="pilot")
        with mock.patch.object(train_fire.Fires, "_still_pilot", return_value=True):
            result = restarted.step(other_db, slot + 3602)
        self.assertEqual(result["result"], "landed", result)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
        self.assertEqual(self.ops.queue(None)[0]["generation"], entry["generation"])
        receipts = self.db.query(
            "SELECT generation, kind FROM integration_train_queue_receipts WHERE work_item_id = %s",
            (item_id,))
        self.assertEqual(receipts, [dict(generation=entry["generation"], kind="packet")])
        self.assertEqual(self.notices, [])

    def test_candidate_admissible_before_the_pass_is_composed_on_it(self):
        """#2965 (a): the train's own enrollment is not a late admission."""
        _, reader = self.packet_intake()
        slot = self.db.query(
            "SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage(candidate=reader, initial=lambda db, **context: True)
        result = passage.step(self.db, slot)
        self.assertEqual(result["result"], "ci", result)
        entry = result["enrollment"]["admitted"][0]["entry"]
        # The queue insertion is after the pass instant; only the admission
        # proof, completed before it, admits the candidate into this packet.
        self.assertGreater(entry["queued_ts"], slot)
        self.assertLess(
            result["enrollment"]["admitted"][0]["proof"]["members"][0]["history"]
            ["reviews"]["admitted_ts"], slot)
        self.assertEqual([train.identity(row) for row in result["plan"]["members"]],
                         [train.identity(entry)])
        self.assertEqual(self.git(self.origin, "rev-parse", result["plan"]["branch"]),
                         result["plan"]["head"])

    def test_last_verdict_after_the_pass_makes_the_candidate_late(self):
        """#2965 (b): the completing verdict is dated, not the enrollment."""
        original, reader = self.packet_intake()
        item_id = original["work_item_id"]
        marks = self.ops.milestones(item_id, None)
        verdicts = sorted((mark for mark in marks if mark["kind"] == "verdict"),
                          key=lambda mark: (mark["at_ts"], mark["id"]))
        self.assertEqual(len(verdicts), 2)
        self.assertLess(verdicts[0]["at_ts"], verdicts[1]["at_ts"])
        slot = (verdicts[0]["at_ts"] + verdicts[1]["at_ts"]) / 2
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage(candidate=reader, initial=lambda db, **context: True)
        result = passage.step(self.db, slot)
        self.assertEqual(result["result"], "idle", result)
        entry = result["enrollment"]["admitted"][0]["entry"]
        self.assertIsNone(self.ops.train_read(self.key))
        result = passage.step(self.db, verdicts[1]["at_ts"] + 1)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([train.identity(row) for row in result["plan"]["members"]],
                         [train.identity(entry)])

    def test_manual_queue_admission_after_the_pass_stays_late(self):
        """#2965 (d): a hand-queued admission is never re-dated by its gate."""
        original = self.ops.queue(None)[0]
        slot = self.db.query(
            "SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
        self.db.execute("UPDATE merge_queue SET queued_at = to_timestamp(%s)"
                        " WHERE work_item_id = %s", (slot + 60, original["work_item_id"]))
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage()
        self.assertEqual(passage.step(self.db, slot + 1), {"result": "idle"})
        self.assertIsNone(self.ops.train_read(self.key))
        result = passage.step(self.db, slot + 61)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([row["work_item_id"] for row in result["plan"]["members"]],
                         [original["work_item_id"]])

    def test_scheduled_passage_uses_the_service_recheck_with_real_sql_and_reservation(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage()
        result, deadline = passage.scheduled_step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(deadline, self.now + train_runner.IDLE_RECHECK_S)
        self.mechanics.load.assert_called_once()
        self.assertEqual(self.passage(owner="competing").step(self.db, self.now)["result"], "busy")
        self.assertEqual(self.ops.train_read(self.key)["plan"]["head"], result["plan"]["head"])

    def test_active_train_does_not_require_a_compiled_packet_calendar(self):
        """#9866 : la cadence n'est plus lue, ni exigée, par le train actif."""
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        result, deadline = self.passage().scheduled_step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(deadline, self.now + train_runner.IDLE_RECHECK_S)
        self.assertEqual(self.ops.train_read(self.key)["plan"]["head"], result["plan"]["head"])

    def test_competing_runner_cannot_touch_the_reserved_train_or_share_its_clone(self):
        first, second = self.passage(), self.passage(owner="runner-b")
        first_runtime, second_runtime = first.runtime(self.db), second.runtime(self.db)
        self.assertNotEqual(first_runtime.repository.clone.path, second_runtime.repository.clone.path)
        self.assertNotEqual(first_runtime.repository.clone.path, radar.clone_dir(self.cfg, self.project.name))
        result = first.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        busy = second.step(self.db, self.now + 1)
        self.assertEqual(busy["result"], "busy", busy)
        self.assertIn("lock train:", busy["holder"])  # #10236
        self.assertFalse(os.path.exists(second_runtime.repository.clone.path))
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    def test_missing_provenance_cannot_publish_or_be_replaced_by_current_registry(self):
        self.receipts.clear()
        result = self.passage().step(self.db, self.now)
        self.assertEqual(result["result"], "empty", result)
        self.assertIn("unknown historical author", result["selection"][0]["reason"])
        self.assertEqual(self.git(self.origin, "for-each-ref", "--format=%(refname)",
                                  "refs/heads/integration/"), "")
        self.assertEqual(self.api_calls, [])

    def test_missing_member_history_defers_dependents_and_publishes_independent_member(self):
        original = self.ops.queue(None)[0]
        added = []
        for branch, base, agent in (("lot/dependent", self.head, "dep"),
                                    ("lot/independent", self.base, "indep")):
            registry.upsert(self.db, agent, harness="deepseek", host="fixture",
                            cwd=self.host, status="idle")
            self.db.execute("INSERT INTO turn_costs (agent, harness, session, recorded_at)"
                            " VALUES (%s, 'deepseek', %s, now())",
                            (agent, "s-" + agent))
            self.git(self.publisher, "checkout", "-qb", branch, base)
            self.write(branch.rsplit("/", 1)[1], "independent reviewed fixture\n")
            head = self.commit(branch)
            self.git(self.publisher, "push", "-q", "origin", branch)
            item = work.add(self.db, title=branch, app=self.project.name, source="fixture",
                            actor="fixture", assignee=agent, branch=branch,
                            branch_target="main")
            freeze = self.ops.add_milestone(item["id"], "frozen", sha=head, actor=agent,
                                           verdict=None, note="")
            member = self.ops.queue_add(item["id"], target="main", frozen_sha=head,
                note="", actor="fixture", source=original["source"], frozen_id=freeze["id"])
            self.record_commit_receipt(head, actor=agent, harness="deepseek",
                                       item_id=item["id"])
            for reader, family in (("r1", "claude"), ("r2", "codex")):
                mark = self.ops.add_milestone(item["id"], "verdict", sha=head,
                    actor=reader, verdict="ok", note="")
                _, receipt = verdict(mark["id"], reader, family, commit=head)
                receipt = dataclasses.replace(receipt, milestone={key: mark[key]
                    for key in ("id", "actor", "at_ts", "sha", "verdict")})
                self.receipts[receipt.subject] = dataclasses.asdict(receipt)
                # #2928 : la porte sensible lit le reçu exact dans la base.
                self.db.execute(
                    "INSERT INTO provenance_receipts"
                    " (subject, sha, actor, session, turn, harness, work_item_id)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT (subject) DO NOTHING",
                    (receipt.subject, head, reader, "s-" + family, "t", family,
                     item["id"]))
            added.append(member)
        dependent, independent = added
        storage.of(self.db).work_dependencies.add(dependent["work_item_id"],
            original["work_item_id"], actor="fixture")
        self.db.execute("UPDATE merge_queue SET queued_at=to_timestamp(%s)", [self.now - 3600])
        del self.receipts["commit:" + self.head]
        passage = self.passage()
        with mock.patch.object(train_ci.GitHub, "start") as dispatch:
            result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([row["work_item_id"] for row in result["plan"]["members"]],
                         [independent["work_item_id"]])
        state = self.ops.train_read(self.key)
        self.assertEqual({row["work_item_id"] for row in state["deferred"]},
                         {original["work_item_id"], dependent["work_item_id"]})
        self.assertIn("unknown historical author", state["selection"][0]["reason"])
        self.assertEqual(state["selection"][0]["admission"], list(train.identity(original)))
        dispatch.assert_called_once()
        self.assertTrue(all(row["state"] == "queued" for row in self.ops.queue(None)))
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)

    def test_provider_and_ci_contract_are_required_before_reserving_target(self):
        for overrides, message in ((dict(provider=None), "provenance provider"),
                                   (dict(mechanics=None), "mechanics provider"),
                                   (dict(policy=train.Policy(enabled=True, build_beta=False)), "build/beta packet mode"),
                                   (dict(workflows=()), "complete required workflow"),
                                   (dict(policy_commit="HEAD"), "exact audited canon commit")):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(
                    (train.TrainError, ValueError), message):
                self.passage(**overrides).step(self.db, self.now)
        self.assertEqual(self.db.query("SELECT target FROM merge_locks"), [])

    def test_admission_instant_controls_the_packet_and_survives_restart(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        # The admission instant is the actual queue timestamp; no calendar is
        # involved. Choosing times relative to it keeps this independent of
        # wall time.
        queued = self.ops.queue(None)[0]["queued_ts"]
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        passage = self.passage(policy=train.Policy(enabled=True))
        self.assertEqual(passage.step(self.db, queued - 50)["result"], "idle")
        self.assertEqual(self.api_calls, [])
        result = passage.step(self.db, queued + 100)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(result["plan"]["proof"]["members"][0]["policy"]["policy_commit"], self.base)
        self.assertEqual(passage.step(self.db, queued + 101)["result"], "awaiting-fire")
        self.assertEqual(len(self.ops.train_read(self.key)["attempts"]), 1)
        self.mechanics.load.assert_called_with(self.publisher, self.base, self.project.name)

    def test_pending_packet_survives_a_restart_on_a_fresh_connection(self):
        """#9866: no cutoff to replay; a pending packet is read on its head."""
        first = self.now
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        rules.merge_named_fire = False  # automatic merge: the green packet lands
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        self.db.execute("UPDATE merge_queue SET queued_at=to_timestamp(%s)", [first - 1])
        passage = self.passage()
        start = train_ci.GitHub.start
        with mock.patch.object(train_ci.GitHub, "start", autospec=True, side_effect=start) as ci_start:
            result, deadline = passage.scheduled_step(self.db, first)
            self.assertEqual(result["result"], "ci", result)
            self.assertEqual(deadline, first + train_runner.IDLE_RECHECK_S)
            plan = result["plan"]
            other_db = db_mod.connect(self.__class__.cfg)
            self.addCleanup(other_db.close)
            resumed = self.passage()
            pending = dict(head=plan["head"], tree=plan["tree"], status="pending", complete=False)
            with mock.patch.object(train_ci.GitHub, "read", return_value=pending):
                result, deadline = resumed.scheduled_step(other_db, first + 100)
            self.assertEqual(result["result"], "ci", result)
            self.assertEqual(train.digest(result["plan"]), train.digest(plan))
            self.assertEqual(deadline, first + 100 + train_runner.IDLE_RECHECK_S)
            self.assertEqual(len(self.ops.train_read(self.key)["attempts"]), 1)
            self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
            result, deadline = resumed.scheduled_step(other_db, first + 101)
            self.assertEqual(result["result"], "landed", result)
            self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
            ci_start.assert_called_once()
        self.assertEqual(self.git(self.origin, "for-each-ref", "--format=%(refname)",
                                  "refs/heads/integration/").splitlines(),
                         ["refs/heads/" + plan["branch"]])

    def test_missing_invalid_or_incompatible_compiled_policy_refuses_before_effect(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        self.mechanics.load.side_effect = train.TrainError("mechanics absent")
        with self.assertRaisesRegex(train.TrainError, "mechanics absent"):
            self.passage().step(self.db, self.now)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        for fields in (dict(ci_packet="impacted"), dict(ci_packet="none"),
                       dict(commit="a" * 40), dict(project="other")):
            modified = types.SimpleNamespace(**dict(vars(rules), **fields))
            self.mechanics.load.return_value = modified
            with self.subTest(fields=fields), self.assertRaises(train.TrainError):
                self.passage().step(self.db, self.now)
        self.assertEqual(self.db.query("SELECT target FROM merge_locks"), [])
        self.assertEqual(self.api_calls, [])
        self.assertFalse(os.path.exists(self.cfg.state_dir))

    def test_compiled_families_are_used_by_real_historical_admission(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        rules.families = ("codex", "claude")
        # L'auteur est rattaché à codex par le journal et le reçu ; les avis
        # sont claude et codex, donc un seul est indépendant sous la famille
        # compilée : la porte refuse avant tout effet.
        self.db.execute("UPDATE turn_costs SET harness = 'codex' WHERE agent = 'author'")
        self.receipts["commit:" + self.head] = dataclasses.asdict(
            author(self.head, harness="codex"))
        self.db.execute("UPDATE provenance_receipts SET harness = 'codex'"
                        " WHERE subject = %s", ("commit:" + self.head,))
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        result = self.passage().step(self.db, self.now)
        self.assertEqual(result["result"], "empty", result)
        self.assertIn("2 independent review verdict(s) required",
                      result["selection"][0]["reason"])
        self.assertEqual(self.api_calls, [])

    def test_lost_member_history_during_ci_preserves_plan_until_terminal_outcome(self):
        passage = self.passage()
        with mock.patch.object(train_ci.GitHub, "start") as dispatch:
            plan = passage.step(self.db, self.now)["plan"]
            del self.receipts["commit:" + self.head]
            result = passage.step(self.db, self.now + 1)
        self.assertEqual(result["result"], "refused", result)
        self.assertIn("unknown historical author", result["error"])
        state = self.ops.train_read(self.key)
        self.assertEqual(state["phase"], "draining")
        self.assertEqual(state["plan"], json.loads(json.dumps(plan)))
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(state["deferred"], [])
        dispatch.assert_called_once()
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        self.assertIsNotNone(passage.epoch)

    def automatic_passage(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        rules.merge_named_fire = False
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = rules
        return self.passage()

    def test_compiled_automatic_policy_lands_green_packet_without_pilot_across_connections(self):
        passage = self.automatic_passage()
        plan = passage.step(self.db, self.now)["plan"]
        other_db = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other_db.close)
        with mock.patch.object(work, "corrector", side_effect=AssertionError("no named fire")):
            result = passage.step(other_db, self.now + 1)
        self.assertEqual(result["result"], "landed", result)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
        self.assertIsNone(self.ops.train_fire_read(self.key, plan["id"]))
        state = self.ops.train_read(self.key)
        self.assertEqual(state["fire"]["policy_commit"], self.base)
        self.assertFalse(state["fire"]["merge"]["named_fire"])
        self.assertIsNone(passage.epoch)

    def test_qualified_transport_survives_sql_restart_and_missing_clone_without_refreeze(self):
        self.automatic_passage()  # install the explicit fixture's automatic policy
        member = self.ops.queue(None)[0]
        source_identity = list(train.identity(member))
        self.git(self.publisher, "checkout", "main")
        self.git(self.publisher, "merge", "--no-ff", "--no-edit", self.head)
        self.write("adapted-test", "qualified adaptation fixture\n")
        self.git(self.publisher, "add", "adapted-test")
        self.git(self.publisher, "commit", "--amend", "--no-edit")
        head = self.git(self.publisher, "rev-parse", "HEAD")
        receipt = dict(schema=train_transports.SCHEMA, source=member["source"], target="main",
            admission=source_identity, base=self.base, head=head,
            tree=self.git(self.publisher, "rev-parse", "HEAD^{tree}"),
            delta=train_transports.delta(self.publisher, self.base, head),
            ref="refs/ameesh/resolutions/%d/qualified-fixture" % member["work_item_id"],
            qualification=dict(kind="adapted", references=[dict(kind="work-event", id=1)]))
        self.git(self.publisher, "push", "-q", "origin", head + ":" + receipt["ref"])
        connections = []
        def reader(db, **context):
            connections.append(db)
            return json.loads(json.dumps(receipt))
        passage = self.passage(transports=reader)
        plan = passage.step(self.db, self.now)["plan"]
        self.assertEqual(plan["transports"], [receipt])
        self.assertEqual(list(train.identity(plan["members"][0])), source_identity)
        self.assertNotIn("transports", plan["proof"])
        shutil.rmtree(passage.repository_path())
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        result = passage.step(other, self.now + 1)
        self.assertEqual(result["result"], "landed", result)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
        self.assertIn(head, self.git(self.origin, "rev-list", "--parents", "-n", "1", plan["head"]).split()[1:])
        self.assertIs(connections[-1], other)
        state = self.ops.train_read(self.key)
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(state["plan"], json.loads(json.dumps(plan)))
        self.assertEqual(list(train.identity(self.ops.queue(None)[0])), source_identity)
        rows = passage.incident_facts(other).lands("o/r", plan["head"])
        self.assertEqual(rows[0]["files"], ["adapted-test", "content"])
        self.assertEqual(rows[0]["sha"], self.head)

    def indexed_transport(self, *, kind="adapted"):
        self.automatic_passage()
        member = self.ops.queue(None)[0]
        self.git(self.publisher, "checkout", "main")
        self.git(self.publisher, "merge", "--no-ff", "--no-edit", self.head)
        self.write("adapted-test", "existing qualified adaptation fixture\n")
        self.git(self.publisher, "add", "adapted-test")
        self.git(self.publisher, "commit", "--amend", "--no-edit")
        head = self.git(self.publisher, "rev-parse", "HEAD")
        ref = "refs/ameesh/resolutions/%d/journal-fixture" % member["work_item_id"]
        self.git(self.publisher, "push", "-q", "origin", head + ":" + ref)
        work.note(self.db, member["work_item_id"], "existing qualification fixture " + head,
                  actor="fixture-pilot")
        original = self.ops.events(member["work_item_id"], 1)[0]
        qualification = dict(kind=kind, references=[dict(kind="work-event", id=original["id"])])
        self.import_transport = lambda db=self.db: train_transport_journal.import_ref(
            db, self.project, self.publisher, ref, lot=member["work_item_id"],
            source_head=self.head, qualification=qualification, actor="fixture-importer")
        document = self.import_transport()
        self.transport_connections = []

        def resolve(db, *, facts, qualification, originals, history):
            # Authority remains an explicit fixture. All supplied sources and
            # their original authors are nevertheless read from real SQL.
            self.transport_connections.append(db)
            self.assertEqual(originals[0]["author"], "fixture-pilot")
            self.assertEqual(originals[0]["record"], original)
            self.assertEqual(facts, document["facts"])
            active = not any(r["note"] == "withdraw fixture qualification" for r in history["events"])
            return dict(facts=facts, qualification=qualification, active=active)
        reader = train_transport_journal.Recorded(self.project, resolve=resolve)
        return member, document, reader

    def test_journal_import_real_sources_to_plan_then_fresh_connection_and_lost_clone(self):
        member, document, reader = self.indexed_transport()
        self.assertNotIn("admission", document)
        self.assertNotIn("generation", document["facts"])
        self.assertEqual(self.import_transport(), document)
        indexed = self.ops.events_noted(train_transport_journal._prefix(member["work_item_id"]), 0)
        self.assertEqual(len(indexed), 1)
        passage = self.passage(transports=reader)
        plan = passage.step(self.db, self.now)["plan"]
        self.assertEqual(plan["transports"][0]["head"], document["facts"]["head"])
        self.assertEqual(plan["transports"][0]["admission"], list(train.identity(member)))
        shutil.rmtree(passage.repository_path())
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        resumed = self.passage(transports=train_transport_journal.Recorded(self.project, resolve=reader.resolve))
        result = resumed.step(other, self.now + 1)
        self.assertEqual(result["result"], "landed", result)
        self.assertIs(self.transport_connections[-1], other)
        state = self.ops.train_read(self.key)
        self.assertEqual(state["plan"], json.loads(json.dumps(plan)))
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(list(train.identity(self.ops.queue(None)[0])), list(train.identity(member)))

    def test_normalized_original_author_qualification_to_plan_then_lost_clone_on_fresh_connection(self):
        member, document, _ = self.indexed_transport(kind="mechanical")
        facts = document["facts"]
        normalization = dict(schema=train_transport_journal.QUALIFICATION_SCHEMA,
            work_item_id=member["work_item_id"], frozen_sha=facts["source_head"],
            base=facts["base"], head=facts["head"], kind="mechanical", state="maintained",
            source_reference=document["qualification"]["references"][0])
        work.note(self.db, member["work_item_id"], json.dumps(normalization), actor="fixture-pilot")
        reader = train_transport_journal.Recorded(self.project, resolve=train_transport_journal.Normalized())
        passage = self.passage(transports=reader)
        result = passage.step(self.db, self.now)
        self.assertEqual(result["result"], "ci", result)
        plan = result["plan"]
        self.assertEqual(plan["transports"][0]["qualification"], document["qualification"])
        shutil.rmtree(passage.repository_path())
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        result = self.passage(transports=reader).step(other, self.now + 1)
        self.assertEqual(result["result"], "landed", result)
        state = self.ops.train_read(self.key)
        self.assertEqual(state["plan"], json.loads(json.dumps(plan)))
        self.assertEqual(len(state["attempts"]), 1)
        self.assertEqual(list(train.identity(self.ops.queue(None)[0])), list(train.identity(member)))

    def test_journal_reader_rechecks_withdrawal_before_promotion_on_fresh_connection(self):
        member, _, reader = self.indexed_transport()
        passage = self.passage(transports=reader)
        passage.step(self.db, self.now)
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        work.note(other, member["work_item_id"], "withdraw fixture qualification", actor="fixture-pilot")
        result = passage.step(other, self.now + 1)
        self.assertEqual(result["result"], "refused", result)
        self.assertIn("withdrawn", result["error"])
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        self.assertEqual(len(self.ops.train_read(self.key)["attempts"]), 1)

    def test_journal_reader_refuses_missing_originals_resolver_stale_context_and_ref(self):
        member, document, reader = self.indexed_transport()
        path = self.publisher
        context = dict(source=member["source"], target="main", row=member, base=self.base, path=path)
        with self.assertRaisesRegex(train.TrainError, "resolver unavailable"):
            train_transport_journal.Recorded(self.project)(self.db, **context)
        with self.assertRaisesRegex(train.TrainError, "current freeze and intermediate base"):
            reader(self.db, **dict(context, base=self.head))
        reader.resolve = lambda db, **kw: dict(facts=dict(kw["facts"], target="another"),
                                              qualification=kw["qualification"], active=True)
        with self.assertRaisesRegex(train.TrainError, "outside context"):
            reader(self.db, **context)
        original = document["qualification"]["references"][0]["id"]
        with self.db.transaction() as tx:
            tx.execute("DELETE FROM work_item_events WHERE id = %s", (original,))
            with self.assertRaisesRegex(train.TrainError, "absent or outside lot"):
                reader(tx, **context)
        self.git(self.publisher, "push", "-q", "origin", self.head + ":" + document["facts"]["ref"], "--force")
        with self.assertRaisesRegex(train.TrainError, "withdrawn or moved"):
            reader(self.db, **context)

    def test_journal_sources_keep_exact_milestone_mail_and_manifest_without_delivery_metadata(self):
        lot = self.ops.queue(None)[0]["work_item_id"]
        mark = self.ops.add_milestone(lot, "verdict", sha=self.head,
                                      actor="fixture-pilot", verdict="ok", note="existing fixture")
        mailbox = storage.of(self.db).mailbox
        message = mailbox.send("fixture-pilot", "fixture-reader", "private qualification fixture",
            host=None, kind="notify", payload={}, work_item_id=str(lot), signature=None,
            signature_key=None, signed_payload=None, nonce=None, created_us=None, expires_us=None)
        references = [dict(kind="milestone", id=mark["id"]), dict(kind="mail", id=message["id"]),
                      dict(kind="manifest", commit=self.base, path=".github/workflows/tests.yml")]
        before = train_transport_journal.originals(self.db, self.publisher, lot, references)
        self.assertEqual([r["reference"] for r in before], references)
        mailbox.mark_delivered([message["id"]])
        self.assertEqual(train_transport_journal.originals(self.db, self.publisher, lot, references), before)
        indexed = train_transport_journal._fingerprints(before)
        self.assertNotIn("private qualification fixture", json.dumps(indexed))
        self.assertEqual(indexed[1]["author"], "fixture-pilot")

    def test_journal_snapshot_uses_current_generation_and_refuses_ambiguous_or_changed_originals(self):
        member, document, reader = self.indexed_transport()
        context = dict(source=member["source"], target="main", row=member, base=self.base, path=self.publisher)
        next_member = dict(member, generation=member["generation"] + 1, frozen_id=member["frozen_id"] + 1)
        receipt = reader(self.db, **dict(context, row=next_member))
        self.assertEqual(receipt["admission"], list(train.identity(next_member)))
        self.assertNotIn("admission", self.import_transport())
        original = document["qualification"]["references"][0]["id"]
        self.db.execute("UPDATE work_item_events SET actor = 'changed' WHERE id = %s", (original,))
        with self.assertRaisesRegex(train.TrainError, "original transport qualification facts changed"):
            reader(self.db, **context)
        self.db.execute("UPDATE work_item_events SET actor = 'fixture-pilot' WHERE id = %s", (original,))
        alternative = json.loads(json.dumps(document))
        alternative["qualification"]["kind"] = "mechanical"
        work.note(self.db, member["work_item_id"], train_transport_journal._prefix(member["work_item_id"])
                  + json.dumps(alternative), actor="another-importer")
        with self.assertRaisesRegex(train.TrainError, "ambiguous existing transport qualification"):
            reader(self.db, **context)

    def test_automatic_claim_before_effect_crash_is_never_replayed(self):
        passage = self.automatic_passage()
        plan = passage.step(self.db, self.now)["plan"]
        with mock.patch.object(train_fire.Automatic, "promote", side_effect=train.TrainError("crash")):
            self.assertEqual(passage.step(self.db, self.now + 1)["result"], "refused")
        self.assertEqual(self.ops.train_read(self.key)["phase"], "promoting")
        restarted = self.automatic_passage()
        with mock.patch.object(train_git.Repository, "promote", side_effect=AssertionError("no replay")):
            result = restarted.step(self.db, self.now + 2)
        # #10222 : la cible relue à la base sous le bail termine le plan sans
        # promotion (CI fraîche à la passe suivante), jamais par un rejeu.
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), self.base)
        self.assertEqual(self.ops.train_read(self.key)["plan"]["id"], plan["id"])
        self.assertEqual(self.ops.train_read(self.key)["phase"], "invalidated")

    def test_automatic_lost_push_response_reconciles_without_second_push(self):
        passage = self.automatic_passage()
        plan = passage.step(self.db, self.now)["plan"]
        promote = train_git.Repository.promote
        def lost_response(repository, *args, **kwargs):
            promote(repository, *args, **kwargs)
            raise train.TrainError("response lost")
        with mock.patch.object(train_git.Repository, "promote", new=lost_response):
            self.assertEqual(passage.step(self.db, self.now + 1)["result"], "refused")
        self.assertEqual(self.ops.train_read(self.key)["phase"], "promoting")
        self.assertEqual(self.git(self.origin, "rev-parse", "main"), plan["head"])
        with mock.patch.object(train_git.Repository, "promote", side_effect=AssertionError("no replay")):
            result = self.automatic_passage().step(self.db, self.now + 2)
        self.assertEqual(result["result"], "landed", result)
        self.assertEqual(self.ops.train_read(self.key)["phase"], "landed")

    def assert_automatic_recheck(self, invalidate):
        passage = self.automatic_passage()
        passage.step(self.db, self.now)
        authorize, api = train_fire.Automatic.authorize, self.api
        def changed(authority, plan):
            receipt = authorize(authority, plan)
            if invalidate == "review":
                self.receipts.clear()
            else:
                train_ci.GitHub._api.side_effect = lambda path: (
                    [dict(workflow_runs=[])] if "/runs?" in path else api(path))
            return receipt
        with mock.patch.object(train_fire.Automatic, "authorize", new=changed), \
                mock.patch.object(train_git.Repository, "promote") as effect:
            result = passage.step(self.db, self.now + 1)
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(self.ops.train_read(self.key)["phase"], "promoting")
        effect.assert_not_called()

    def test_automatic_rechecks_reviews_after_persisted_claim(self):
        self.assert_automatic_recheck("review")

    def test_automatic_rechecks_ci_after_persisted_claim(self):
        self.assert_automatic_recheck("ci")

    def test_missing_merge_contract_never_falls_back_to_named_fire(self):
        rules = FixtureMechanics(self.publisher, self.base, self.project.name)
        # le gabarit porte les champs lus avant la politique de fusion ; les
        # champs de fusion, eux, manquent volontairement au SimpleNamespace.
        fields = dict(vars(rules), schema=rules.schema, ci_packet=rules.ci_packet)
        self.mechanics.load.side_effect = None
        self.mechanics.load.return_value = types.SimpleNamespace(**fields)
        with self.assertRaisesRegex(train.TrainError, "explicit compiled packet merge policy"):
            self.passage().step(self.db, self.now)
        self.assertEqual(self.db.query("SELECT target FROM merge_locks"), [])
        self.assertEqual(self.api_calls, [])

    def test_red_packet_reports_unknown_causes_without_accusing_a_member_or_starting_more_ci(self):
        passage = self.automatic_passage()
        plan = passage.step(self.db, self.now)["plan"]
        api = self.api
        def failed(path):
            rows = api(path)
            if "/jobs?" in path:
                rows[0]["jobs"][0]["conclusion"] = "failure"
            elif "/runs?" in path:
                rows[0]["workflow_runs"][0]["conclusion"] = "failure"
            return rows
        train_ci.GitHub._api.side_effect = failed
        with mock.patch.object(train_ci.GitHub, "start") as start, \
                mock.patch.object(train_git.Repository, "promote") as promote, \
                mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: "fixture-pilot"):
            result = passage.step(self.db, self.now + 1)
        self.assertEqual(result["result"], "paused", result)
        messages = self.db.query("SELECT kind, body FROM agent_mailbox WHERE recipient = %s", ("fixture-pilot",))
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["kind"], "notify")
        self.assertIn(plan["id"], messages[0]["body"])
        report = self.ops.train_read(self.key)["diagnosis"]
        self.assertEqual(report["packet"]["head"], plan["head"])
        self.assertEqual(report["ci"][0]["attempt"], 1)
        self.assertEqual(report["environment"]["status"], "unknown")
        self.assertEqual(report["attribution"]["proven_lots"], [])
        self.assertTrue(report["missing"])
        start.assert_not_called()
        promote.assert_not_called()
        self.assertIsNone(passage.epoch)

    def test_post_landing_facts_read_sql_manifest_on_fresh_connection_without_ci(self):
        passage = self.automatic_passage()
        plan = passage.step(self.db, self.now)["plan"]
        self.assertEqual(passage.step(self.db, self.now + 1)["result"], "landed")
        runtime = passage.runtime(self.db)
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        with mock.patch.object(passage, "runtime", side_effect=AssertionError("current runtime")):
            facts = passage.incident_facts(other)
        self.assertEqual(facts.path, runtime.repository.clone.path)
        calls = list(self.api_calls)
        with mock.patch.object(train_ci.GitHub, "read", side_effect=AssertionError("CI read")), \
                mock.patch.object(train_git.Repository, "target", side_effect=AssertionError("fetch")):
            rows = facts.lands("o/r", plan["head"])
            self.assertIsNone(facts.diagnoses("o/r", plan["head"]))
            self.assertIsNone(facts.links_for("o/r", plan["head"]))
        self.assertEqual([(r["sha"], r["lot"], r["files"], r["author"]) for r in rows],
                         [(self.head, plan["members"][0]["work_item_id"], ["content"], "")])
        self.assertEqual(self.api_calls, calls)
        self.assertIsNone(passage.epoch)

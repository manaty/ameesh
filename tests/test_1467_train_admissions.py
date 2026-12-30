# SPDX-License-Identifier: AGPL-3.0-only
"""Queue changes and exclusion races through real admission storage."""
import dataclasses
import json
import os
import shutil
import subprocess
import threading
import types
import unittest
from unittest import mock

from ameesh import (merge_queue, plan_github, radar, registry, resolutions, storage, train,
                    train_admissions, train_candidates, train_git, train_history, train_policy, work)
from ameesh.db import DbError
from .support import PgTestCase
from .test_1467_train_review import author, verdict

BASE, HEAD = "a" * 40, "b" * 40


class TrainAdmissionsTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.project = types.SimpleNamespace(name="ameesh", repo=self.tmp, target="main")
        self.ops = storage.of(self.db).work
        self.history = mock.Mock(db=self.db, path=self.tmp)
        self.history.qualify.side_effect = lambda row, base, **kw: dict(
            head=row["frozen_sha"], required=kw["required"])
        self.requirement = mock.Mock(side_effect=lambda item, row, base, path:
            train_admissions.Requirement(row["work_item_id"], base, row["frozen_sha"],
                                         "sensitive", 2, "c" * 40,
                                         files=({"path": "content", "class": "sensitive",
                                                 "rule": ["content"]},),
                                         target=str(row.get("target") or "")))
        self.admissions = train_admissions.Admissions(
            self.db, self.project, self.history, policy=self.requirement)
        registry.upsert(self.db, "author", harness="deepseek", host=self.cfg.host,
                        cwd=self.tmp, status="idle")
        self.entry = self.enqueue()

    def enqueue(self, *, source=None, target="main"):
        item = work.add(self.db, title="train member", app=self.project.name, source="fixture",
                        actor="fixture", assignee="author", branch="lot/admission",
                        branch_target=target)
        # #8096 : seuls les lots prêts (qa/validated) entrent dans un paquet ;
        # le lot du fixture est donc validé avant sa mise en file.
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (item["id"],))
        freeze = self.ops.add_milestone(item["id"], "frozen", sha=HEAD, actor="author",
                                         verdict=None, note="")
        self.db.execute("INSERT INTO turn_costs (agent, harness, session, recorded_at)"
                        " VALUES ('author', 'deepseek', 's-author', now())")
        return self.ops.queue_add(item["id"], target=target, frozen_sha=HEAD, note="", actor="fixture",
            source=self.admissions.source if source is None else source, frozen_id=freeze["id"])

    def qualify(self, mode="packet"):
        return self.admissions.qualify([self.entry], BASE, mode)

    def lease(self):
        key = self.project.name + ":main"
        epoch = self.ops.land_lock(key, "train:fixture", 60)
        return key, "train:fixture", epoch

    def test_packet_binds_versioned_requirement_and_reads_no_individual_ci(self):
        self.admissions.targeted_ci = mock.Mock(side_effect=AssertionError("unexpected lot CI"))
        proof = self.qualify()
        member = proof["members"][0]
        self.assertEqual(member["policy"]["reviews"], 2)
        self.assertEqual(member["policy"]["policy_commit"], "c" * 40)
        self.history.qualify.assert_called_once_with(
            self.entry, BASE, required=2,
            klass={"class": "sensitive",
                   "files": [{"path": "content", "class": "sensitive",
                              "rule": ["content"]}],
                   "project": "", "base_sha": BASE, "target": "main",
                   "train_reviews_paths": {},
                   "train_reviews_wide": 0})

    def test_other_source_and_inactive_queue_rows_do_not_enter(self):
        foreign = self.enqueue(source="github.com/foreign/repository")
        ejected = self.enqueue()
        self.ops.queue_update(ejected["work_item_id"], state="ejected")
        self.assertEqual([r["work_item_id"] for r in self.admissions.entries()],
                         [self.entry["work_item_id"]])
        self.assertNotEqual(foreign["work_item_id"], self.entry["work_item_id"])

    def test_8096_a_build_lot_with_a_surviving_queue_row_is_not_a_packet_member(self):
        """#8096: même si une ligne de file périmée subsistait, un lot en build
        (ou intake) n'est pas un membre de paquet."""
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (self.entry["work_item_id"],))
        self.assertEqual(self.admissions.entries(), [])
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s",
                        (self.entry["work_item_id"],))
        self.assertEqual([r["work_item_id"] for r in self.admissions.entries()],
                         [self.entry["work_item_id"]])

    def test_8096_only_a_complete_declaration_links_the_culprits_to_the_plan(self):
        """#45468/#231037 : une déclaration atomique, jamais un marqueur partiel.

        Le journal des membres est persistant : le pilote y déclare d'un seul
        geste l'ensemble complet des fautifs. Un marqueur par lot, un retrait
        pour dépendance ou une note qui cite seulement l'identifiant
        n'attribuent rien. La déclaration la plus récente fait foi.
        """
        other = self.enqueue()
        entry_id, other_id = self.entry["work_item_id"], other["work_item_id"]
        plan_id = "25d1a5fb" + "a" * 56
        plan = {"id": plan_id, "members": [self.entry, other]}
        self.ops.move(entry_id, "build", current="qa", loops=0,
                      note="train-fault: %s lots=%d sql-rules red"
                      % (plan_id[:8], entry_id), actor="orchestrator")
        self.ops.move(other_id, "build", current="qa", loops=0,
                      note="retiré pour dépendance, cite %s sans faute"
                      % plan_id[:8], actor="orchestrator")
        self.ops.note(other_id, "build",
                      "note citant %s sans déclaration" % plan_id[:8], "fixture")
        self.assertEqual(self.admissions.plan_faults(plan), set())
        # Déclaration atomique : les deux fautifs, partis ou non.
        self.ops.note(other_id, "build",
                      "train-faults: %s lots=[%d,%d]; sql-rules red"
                      % (plan_id[:8], entry_id, other_id), "orchestrator")
        self.assertEqual(self.admissions.plan_faults(plan), {entry_id, other_id})
        # Une déclaration plus récente mais illisible ne prouve rien et ne
        # retombe pas sur l'ancienne : la liste close est vérifiable.
        self.ops.note(other_id, "build",
                      "train-faults: %s lots=[%d,%d] sans clôture"
                      % (plan_id[:8], entry_id, other_id), "orchestrator")
        self.assertEqual(self.admissions.plan_faults(plan), set())
        # Une déclaration plus récente et valide remplace la précédente.
        self.ops.note(entry_id, "build",
                      "train-faults: %s lots=[%d]; correction" % (plan_id[:8], entry_id),
                      "orchestrator")
        self.assertEqual(self.admissions.plan_faults(plan), {entry_id})
        self.assertEqual(self.admissions.plan_faults(dict(plan, id="b" * 64)), set())
        self.assertEqual(self.admissions.plan_faults({"id": plan_id}), set())

    def test_11541_empty_fault_list_is_a_complete_declaration_with_reason(self):
        """La note `lots=[]; motif` est valide et rend son motif au moteur."""
        other = self.enqueue()
        entry_id, other_id = self.entry["work_item_id"], other["work_item_id"]
        plan_id = "25d1a5fb" + "a" * 56
        plan = {"id": plan_id, "members": [self.entry, other]}
        self.ops.note(other_id, "validated",
                      "train-faults: %s lots=[]; instable : rouge sans lien"
                      % plan_id[:8], "orchestrator")
        declaration = self.admissions.plan_fault_declaration(plan)
        self.assertEqual(declaration["lots"], set())
        self.assertEqual(declaration["reason"], "instable : rouge sans lien")
        self.assertEqual(declaration["plan"], plan_id)
        self.assertEqual(self.admissions.plan_faults(plan), set())
        # Une déclaration non vide plus récente remplace la liste vide.
        self.ops.note(entry_id, "validated",
                      "train-faults: %s lots=[%d]; fautif" % (plan_id[:8], entry_id),
                      "orchestrator")
        declaration = self.admissions.plan_fault_declaration(plan)
        self.assertEqual(declaration["lots"], {entry_id})
        self.assertEqual(declaration["reason"], "fautif")

    def test_same_sha_requeue_invalidates_previous_admission(self):
        self.ops.queue_add(self.entry["work_item_id"], target="main", frozen_sha=HEAD,
                           note="new generation", actor="fixture", source=self.admissions.source)
        with self.assertRaisesRegex(train.TrainError, "requeued"):
            self.qualify()

    def test_cutoff_dates_train_enrollment_by_its_admission_not_the_insertion(self):
        """#2965: the queue instant the train wrote after the cutoff is skipped.

        A manual insertion keeps its own instant, so a hand-queued admission
        after the cutoff stays late even when its freeze and verdicts are old.
        """
        slot = 1000.0
        packet = dict(self.entry, queued_ts=2000.0)
        manual = dict(packet)
        proofs = {"admitted": [dict(entry=packet, proof={"members": [dict(
            history={"reviews": {"admitted_ts": 900.0}})]})], "deferred": []}
        self.assertEqual(self.admissions.admitted([packet], slot, BASE, proofs=proofs),
                         [packet])
        self.assertEqual(self.admissions.admitted([manual], slot, BASE), [])
        # An unreadable instant never borrows the other one.
        proofs["admitted"][0]["proof"]["members"][0]["history"]["reviews"]["admitted_ts"] = None
        self.assertEqual(self.admissions.admitted([packet], slot, BASE, proofs=proofs), [])
        proofs["admitted"][0]["proof"]["members"][0]["history"]["reviews"]["admitted_ts"] = 3000.0
        self.assertEqual(self.admissions.admitted([packet], slot, BASE, proofs=proofs), [])
        # B2 (cx1) : c'est la période ouverte courante qui classe au cutoff ;
        # 1050 est tard pour le cutoff 1000, 800 ne l'est pas.
        proofs["admitted"][0]["proof"]["members"][0]["history"]["reviews"]["admitted_ts"] = 1050.0
        self.assertEqual(self.admissions.admitted([packet], 1000.0, BASE, proofs=proofs), [])
        proofs["admitted"][0]["proof"]["members"][0]["history"]["reviews"]["admitted_ts"] = 800.0
        self.assertEqual(self.admissions.admitted([packet], 1000.0, BASE, proofs=proofs),
                         [packet])

    def test_waiting_lot_and_changed_project_target_or_branch_refuse(self):
        item = self.entry["work_item_id"]
        for field, value in (("state", "blocked"), ("state", "waiting_human"),
                             ("app", "other"), ("branch", "lot/other"),
                             ("branch_target", "develop")):
            original = self.ops.get(item)[field]
            # Identifiers come from this fixed fixture list, never from input.
            self.db.execute("UPDATE work_items SET " + field + " = %s WHERE id = %s", (value, item))
            with self.subTest(field=field, value=value), self.assertRaises(train.TrainError):
                self.qualify()
            self.db.execute("UPDATE work_items SET " + field + " = %s WHERE id = %s", (original, item))

    def test_release_target_is_refused_even_with_a_frozen_queued_entry(self):
        release = self.enqueue(target="release/1.0")
        with self.assertRaisesRegex(train.TrainError, "release lots"):
            self.admissions.qualify([release], BASE, "packet")
        self.requirement.assert_not_called()

    def test_policy_must_name_exact_subject_and_version_with_valid_review_count(self):
        valid = self.requirement(None, self.entry, BASE, self.tmp)
        for fields in (dict(lot=999999), dict(base=HEAD), dict(head=BASE), dict(policy_commit=""),
                       dict(risk="release"), dict(risk="sensitive", reviews=0), dict(reviews=True),
                       dict(train_reviews_paths={"content": 3}),
                       dict(train_reviews_paths=[]), dict(train_reviews_wide=3)):
            self.requirement.side_effect = None
            self.requirement.return_value = dataclasses.replace(valid, **fields)
            with self.subTest(fields=fields), self.assertRaises(train.TrainError):
                self.qualify()
        self.history.qualify.assert_not_called()

    def test_unknown_history_stops_admission_after_policy(self):
        self.history.qualify.side_effect = train.TrainError("unknown historical author")
        with self.assertRaisesRegex(train.TrainError, "unknown historical author"):
            self.qualify()

    def recorded_admission(self, *, light=False, reviewed=True, path="content",
                           reviews=2, reviewers=(("r1", "claude"), ("r2", "codex")),
                           rule_paths=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        def git(*args):
            return subprocess.check_output(["git", "-C", self.tmp, *args], env=env,
                                           text=True, stderr=subprocess.PIPE).strip()
        # Enrollment creates main at base after these commits.
        git("init", "-q", "-b", "fixture")
        def commit(content):
            destination = os.path.join(self.tmp, path)
            folder = os.path.dirname(destination)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with open(destination, "w") as fh:
                fh.write(content)
            git("add", path)
            git("commit", "-qm", content)
            return git("rev-parse", "HEAD")
        with open(os.path.join(self.tmp, "federation.yaml"), "w") as fh:
            json.dump(dict(review_policies=dict(
                risk_classes=dict(projects={self.project.name: dict(
                    default="light" if light else "sensitive", rules=[])}),
                train_reviews=dict(schema="ameesh-train-reviews-policy/1", projects={
                    self.project.name: dict(rules=[] if light else [
                        dict(paths=list(rule_paths or [path]), reviews=reviews)])}))), fh)
        git("add", "federation.yaml")
        base, first, head = commit("base"), commit("author"), commit("correction")
        self.admissions.policy = train_policy.Versioned(self.tmp, base, self.project.name)
        item = self.entry["work_item_id"]
        # #2924 : le gel d'attente du banc (SHA factice, sans objet Git) est
        # remplacé par le gel réel ; gardé, il serait un gel antérieur illisible
        # et la lecture stricte du train refuserait l'admission.
        self.db.execute("DELETE FROM work_item_milestones WHERE work_item_id = %s"
                        " AND kind = 'frozen'", (item,))
        freeze = self.ops.add_milestone(item, "frozen", sha=head, actor="author", verdict=None, note="")
        entry = self.ops.queue_add(item, target="main", frozen_sha=head, note="", actor="fixture",
                                  source=self.admissions.source, frozen_id=freeze["id"])
        receipts = {"commit:" + sha: dataclasses.asdict(author(sha, harness="deepseek"))
                    for sha in (first, head)}
        # #10048 : la porte du train lit la provenance des commits dans la
        # base, comme en production (le fournisseur du train n'est qu'un
        # adaptateur de lecture) ; depuis que la classe porte la base gelée,
        # son attribution par delta lit réellement ces reçus.
        for sha in (first, head):
            receipt = receipts["commit:" + sha]
            self.db.execute(
                "INSERT INTO provenance_receipts"
                " (subject, sha, actor, session, turn, harness, work_item_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (subject) DO NOTHING",
                (receipt["subject"], sha, receipt["actor"], receipt["session"],
                 receipt["turn"], receipt["harness"], item))
        for reader, family in (reviewers if reviewed else ()):
            mark = self.ops.add_milestone(item, "verdict", sha=head, actor=reader, verdict="ok", note="")
            _, receipt = verdict(mark["id"], reader, family, commit=head)
            receipt = dataclasses.replace(receipt, milestone={
                key: mark[key] for key in ("id", "actor", "at_ts", "sha", "verdict")})
            receipts[receipt.subject] = dataclasses.asdict(receipt)
            # #2928 : la porte sensible ne compte un verdict que sur son reçu
            # exact lu dans la base, pas seulement dans le fournisseur du train.
            self.db.execute(
                "INSERT INTO provenance_receipts"
                " (subject, sha, actor, session, turn, harness, work_item_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (subject) DO NOTHING",
                (receipt.subject, head, reader, "s-" + family, "t", family, item))
        provider = types.SimpleNamespace(ProvenanceError=RuntimeError,
            receipt_for_commit=lambda db, sha: receipts.get("commit:" + sha),
            receipt_for_milestone=lambda db, mid: receipts.get("milestone:%d" % mid))
        self.admissions.history = train_history.Recorded(self.db, self.tmp, provider=provider)
        return base, first, head, entry

    def test_real_git_history_and_sql_freezes_cover_correction_then_refuse_new_freeze(self):
        base, first, head, entry = self.recorded_admission()
        proof = self.admissions.qualify([entry], base, "packet")
        self.assertEqual(proof["members"][0]["policy"]["policy_commit"], base)
        reviews = proof["members"][0]["history"]["reviews"]
        self.assertTrue(reviews["gate"]["ok"], reviews["gate"])
        self.assertEqual(len(reviews["gate"]["accepted"]), 2)
        self.assertEqual({row["name"] for row in reviews["authors"]}, {"author"})
        self.ops.add_milestone(entry["work_item_id"], "frozen", sha=head,
                               actor="fixture", verdict=None, note="new gel")
        with self.assertRaisesRegex(train.TrainError, "latest exact freeze"):
            self.admissions.qualify([entry], base, "packet")

    def enrollment_fixture(self):
        base, first, head, old_entry = self.recorded_admission()
        item = old_entry["work_item_id"]
        self.db.execute("DELETE FROM merge_queue WHERE work_item_id = %s", (item,))
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (item,))
        for name, sha in (("main", base), ("lot/admission", head)):
            subprocess.run(["git", "-C", self.tmp, "branch", name, sha],
                           check=True, capture_output=True)
        clone = resolutions.Replayer(self.tmp, os.path.join(self.tmp, "private.clone"))
        repository = train_git.Repository(self.project, clone)
        history = train_history.Recorded(self.db, clone.path, provider=self.admissions.history.provider)
        self.admissions.history = history
        preparation = train_candidates.Preparation(self.db, self.project,
            repository=repository, history=history, policy=self.admissions.policy)
        freeze = next(mark for mark in self.ops.milestones(item, None)
                      if mark["id"] == old_entry["frozen_id"])
        candidate = dict(work_item_id=item, branch="lot/admission", target="main", causes=[],
                         candidate=dict(sha=head[:12], origin="frozen", declared=freeze))
        return base, first, head, item, candidate, preparation, old_entry

    def enrollment(self, preparation):
        # The initial history of this disposable schema is a known fixture.
        # No production legacy-history reader is selected by the product.
        return train_candidates.Enrollment(preparation, self.admissions,
                                          initial=lambda db, **context: True)

    def test_qa_preparation_precedes_real_generation_and_keeps_packet_ci_pending(self):
        base, first, head, item, candidate, preparation, old_entry = self.enrollment_fixture()
        marks_before = self.ops.milestones(item, None)
        subject = preparation.prepare(candidate, base)["subject"]
        self.assertEqual(self.ops.queue(None), [])
        self.assertNotIn("generation", subject)
        enrollment = self.enrollment(preparation)
        result = enrollment.enroll(candidate, base, actor="fixture")
        entry = result["entry"]
        self.assertGreater(entry["generation"], old_entry["generation"])
        proof = result["proof"]["members"][0]
        self.assertTrue(proof["history"]["reviews"]["gate"]["ok"])
        self.assertNotIn("targeted_ci", proof)
        self.assertEqual(self.ops.milestones(item, None), marks_before)
        replay = enrollment.enroll(candidate, base, actor="restarted-fixture")
        self.assertEqual(replay, result)

    def test_enrollment_rechecks_fresh_generation_and_reviews_after_allocation(self):
        base, _, _, item, candidate, preparation, _ = self.enrollment_fixture()
        enrollment = self.enrollment(preparation)
        other = self.connect()
        self.addCleanup(other.close)
        actual = preparation.ops.queue_add
        def withdrawn(*args, **kwargs):
            row = actual(*args, **kwargs)
            storage.of(other).work.queue_remove(item, note="withdrawn before reread", actor="fixture")
            return row
        with mock.patch.object(preparation.ops, "queue_add", side_effect=withdrawn):
            with self.assertRaisesRegex(train.TrainError, "admission withdrawn"):
                enrollment.enroll(candidate, base, actor="fixture")
        self.assertEqual(self.ops.queue(None), [])
        with self.assertRaisesRegex(train.TrainError, "allocation of this freeze was withdrawn"):
            enrollment.enroll(candidate, base, actor="fixture")

    def test_enrollment_rechecks_a_blocking_vote_committed_after_allocation(self):
        base, _, head, item, candidate, preparation, _ = self.enrollment_fixture()
        other = self.connect()
        self.addCleanup(other.close)
        actual = preparation.ops.queue_add
        def blocked(*args, **kwargs):
            row = actual(*args, **kwargs)
            mark = storage.of(other).work.add_milestone(
                item, "verdict", sha=head, actor="blocked-reader",
                verdict="blocked", note="fresh blockage")
            # #2928 : un avis sensible ne compte que sur son reçu exact ; ce
            # vote réel porte donc sa preuve, sinon le blocage n'existerait pas.
            other.execute(
                "INSERT INTO provenance_receipts"
                " (subject, sha, actor, session, turn, harness, work_item_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (subject) DO NOTHING",
                ("milestone:%d" % int(mark["id"]), head, "blocked-reader",
                 "s-claude", "t", "claude", item))
            return row
        with mock.patch.object(preparation.ops, "queue_add", side_effect=blocked):
            with self.assertRaisesRegex(train.TrainError, "blocked verdict"):
                self.enrollment(preparation).enroll(
                    candidate, base, actor="fixture")

    def test_enrollment_refuses_refreeze_between_preparation_and_allocation(self):
        base, _, head, item, candidate, preparation, _ = self.enrollment_fixture()
        other = self.connect()
        self.addCleanup(other.close)
        actual = preparation.ops.queue_add
        def refrozen(*args, **kwargs):
            storage.of(other).work.add_milestone(item, "frozen", sha=head, actor="fixture",
                                                 verdict=None, note="new freeze before write")
            return actual(*args, **kwargs)
        with mock.patch.object(preparation.ops, "queue_add", side_effect=refrozen):
            with self.assertRaisesRegex(train.TrainError, "reservation lost, or the subject or freeze changed"):
                self.enrollment(preparation).enroll(
                    candidate, base, actor="fixture")
        self.assertEqual(self.ops.queue(None), [])

    def test_enrollment_names_a_refused_candidate_and_continues_independent_candidates(self):
        base, _, _, item, candidate, preparation, _ = self.enrollment_fixture()
        result = self.enrollment(preparation).enroll_many(
            [dict(candidate, work_item_id=999), candidate], base, actor="fixture")
        self.assertEqual([r["entry"]["work_item_id"] for r in result["admitted"]], [item])
        self.assertEqual([r["work_item_id"] for r in result["deferred"]], [999])
        self.assertIn("QA branch", result["deferred"][0]["reason"])

    def test_ambiguous_legacy_history_refuses_first_insert_but_known_replay_needs_no_bootstrap(self):
        base, _, _, item, candidate, preparation, _ = self.enrollment_fixture()
        unknown = train_candidates.Enrollment(preparation, self.admissions)
        with self.assertRaisesRegex(train.TrainError, "queue-history-unknown"):
            unknown.enroll(candidate, base, actor="fixture")
        self.assertEqual(self.ops.queue(None), [])
        admitted = self.enrollment(preparation).enroll(candidate, base, actor="fixture")
        self.assertEqual(unknown.enroll(candidate, base, actor="restart"), admitted)

    def test_3560_legacy_queue_row_is_not_marked_as_a_train_enrollment(self):
        self.recorded_admission()
        (row,) = self.ops.queue(None)
        self.assertIs(row["packet_allocated"], False)

    def test_3560_enrolled_row_is_marked_and_an_other_ejection_names_the_blocking_cause(self):
        base, _, _, item, candidate, preparation, _ = self.enrollment_fixture()
        admitted = self.enrollment(preparation).enroll(candidate, base, actor="fixture")
        self.assertIs(admitted["entry"]["packet_allocated"], True)
        (row,) = self.ops.queue(None)
        self.assertIs(row["packet_allocated"], True)
        self.ops.queue_update(item, state="ejected", reason="stacked trial: conflict not covered on a.py",
                              note="ejected", actor="radar")
        self.assertFalse(self.enrollment(preparation).decide(candidate, base)["recover"])
        with self.assertRaisesRegex(train.TrainError,
                                    r"existing queue row blocks it \(state ejected.*stacked trial"):
            self.enrollment(preparation).enroll(candidate, base, actor="next-cutoff")

    def test_3560_enrolled_then_ejected_ci_required_is_enrolled_again_at_the_next_composition(self):
        base, _, head, item, candidate, preparation, _ = self.enrollment_fixture()
        admitted = self.enrollment(preparation).enroll(candidate, base, actor="fixture")
        first = admitted["entry"]
        # what the radar queue did to #2376 and #3537 before #3560
        self.ops.queue_update(item, state="ejected", note="ejected", actor="radar",
                              reason="project fixture %s: no run on %s yet"
                                     % (storage.interface.CI_REQUIRED_EJECTION, head[:12]))
        decision = self.enrollment(preparation).decide(candidate, base)
        self.assertIs(decision["initial"], False)
        self.assertIs(decision["recover"], True)
        again = self.enrollment(preparation).enroll(candidate, base, actor="next-cutoff")
        entry = again["entry"]
        self.assertEqual((entry["state"], entry["reason"], entry["packet_allocated"]), ("queued", "", True))
        self.assertGreater(entry["generation"], first["generation"])
        self.assertEqual((entry["frozen_id"], entry["frozen_sha"]), (first["frozen_id"], first["frozen_sha"]))
        # a replay at the following cutoff keeps the requeued generation
        self.assertEqual(self.enrollment(preparation).enroll(candidate, base, actor="replay")["entry"], entry)

    def test_3560_ci_required_ejection_of_a_refrozen_allocation_still_refuses(self):
        base, _, head, item, candidate, preparation, _ = self.enrollment_fixture()
        self.enrollment(preparation).enroll(candidate, base, actor="fixture")
        reason = "project fixture %s: no run" % storage.interface.CI_REQUIRED_EJECTION
        self.ops.queue_update(item, state="ejected", reason=reason, note="ejected", actor="radar")
        self.ops.add_milestone(item, "frozen", sha=head, actor="author", verdict=None, note="regel")
        refrozen = next(mark for mark in self.ops.milestones(item, None)
                        if mark["kind"] == "frozen" and mark["note"] == "regel")
        with self.assertRaisesRegex(train.TrainError, "latest exact freeze"):
            self.enrollment(preparation).enroll(candidate, base, actor="next-cutoff")
        candidate = dict(candidate, candidate=dict(candidate["candidate"], declared=refrozen))
        with self.assertRaisesRegex(train.TrainError, "existing queue row blocks it"):
            self.enrollment(preparation).enroll(candidate, base, actor="next-cutoff")
        self.assertEqual(self.ops.queue(None)[0]["state"], "ejected")

    def test_10575_removed_receipt_does_not_block_same_head_refreeze_enrollment(self):
        """#10575 : un vrai regel sur la même tête crée un nouveau gel et réarme."""
        base, _, head, item, candidate, preparation, old_entry = self.enrollment_fixture()
        enrollment = self.enrollment(preparation)
        first = enrollment.enroll(candidate, base, actor="fixture")
        self.assertTrue(self.ops.queue_remove(item, note="taken out", actor="fixture"))
        with self.assertRaisesRegex(train.TrainError, "allocation of this freeze was withdrawn"):
            enrollment.enroll(candidate, base, actor="fixture")
        refreeze = self.ops.add_milestone(item, "frozen", sha=head, actor="fixture",
                                          verdict=None, note="regel sur la meme tete")
        self.assertNotEqual(refreeze["id"], old_entry["frozen_id"])
        renewed = dict(candidate, candidate=dict(candidate["candidate"], declared=refreeze))
        result = enrollment.enroll(renewed, base, actor="fixture")
        self.assertEqual(result["entry"]["frozen_id"], refreeze["id"])
        self.assertEqual(result["entry"]["frozen_sha"], head)
        self.assertGreater(result["entry"]["generation"], first["entry"]["generation"])

    def test_10575_withdrawn_receipt_refusal_names_exact_refreeze_gesture(self):
        """#10575 : le refus nomme le gel courant et le geste exact de regel.

        Un `work move` vers qa/validated ne crée pas de nouveau gel (#5481) ;
        le message doit donc porter la commande de gel et le dire explicitement.
        """
        base, _, head, item, candidate, preparation, old_entry = self.enrollment_fixture()
        enrollment = self.enrollment(preparation)
        enrollment.enroll(candidate, base, actor="fixture")
        self.assertTrue(self.ops.queue_remove(item, note="taken out", actor="fixture"))
        with self.assertRaises(train.TrainError) as caught:
            enrollment.enroll(candidate, base, actor="fixture")
        message = str(caught.exception)
        self.assertIn("allocation of this freeze was withdrawn", message)
        self.assertIn("#%d" % old_entry["frozen_id"], message)
        self.assertIn("ameesh work milestone %d frozen --sha %s" % (item, head), message)
        self.assertIn("does not create a new freeze", message)

    def test_10575_existing_row_refusal_names_exact_refreeze_gesture(self):
        """#10575 : le retrait manuel puis le regel sont nommés sans ambiguïté."""
        base, _, head, item, candidate, preparation, _ = self.enrollment_fixture()
        enrollment = self.enrollment(preparation)
        enrollment.enroll(candidate, base, actor="fixture")
        self.ops.queue_update(item, state="ejected", reason="stacked trial",
                              note="ejected", actor="radar")
        with self.assertRaises(train.TrainError) as caught:
            enrollment.enroll(candidate, base, actor="fixture")
        message = str(caught.exception)
        self.assertIn("existing queue row blocks it", message)
        self.assertIn("ameesh work queue remove %d" % item, message)
        self.assertIn("ameesh work milestone %d frozen --sha %s" % (item, head), message)
        self.assertIn("does not create a new freeze", message)

    def test_recorded_enrollment_survives_clone_loss_and_fresh_connection_then_reports_withdrawal(self):
        base, _, _, item, candidate, preparation, _ = self.enrollment_fixture()
        admitted = self.enrollment(preparation).enroll(candidate, base, actor="fixture")
        before = work.events(self.db, item)
        sequence = self.db.query("SELECT last_value FROM merge_queue_generation_seq")
        clone_path = preparation.repository.clone.path
        shutil.rmtree(clone_path)
        other = self.connect()
        self.addCleanup(other.close)
        repository = train_git.Repository(self.project, resolutions.Replayer(self.tmp, clone_path))
        history = train_history.Recorded(other, clone_path, provider=preparation.history.provider)
        admissions = train_admissions.Admissions(other, self.project, history,
            policy=self.admissions.policy,
            targeted_ci=mock.Mock(side_effect=AssertionError("unexpected individual CI")))
        fresh = train_candidates.Preparation(other, self.project, repository=repository,
                                             history=history, policy=admissions.policy)
        unknown = mock.Mock(return_value=None)
        restarted = train_candidates.Enrollment(fresh, admissions, initial=unknown)
        result = restarted.enroll_many([candidate], base, actor="restarted-fixture")
        self.assertEqual(result, dict(admitted=[admitted], deferred=[]))
        unknown.assert_called_once_with(other, subject=preparation.prepare(candidate, base)["subject"])
        self.assertEqual(work.events(self.db, item), before)
        self.assertEqual(self.db.query("SELECT last_value FROM merge_queue_generation_seq"), sequence)
        self.ops.queue_remove(item, note="withdrawn after restart", actor="fixture")
        refused = restarted.enroll_many([candidate], base, actor="restarted-fixture")
        self.assertEqual(refused["admitted"], [])
        self.assertEqual([r["work_item_id"] for r in refused["deferred"]], [item])
        self.assertIn("allocation of this freeze was withdrawn", refused["deferred"][0]["reason"])
        self.assertEqual(self.ops.queue(None), [])

    def test_light_admission_with_no_verdict_uses_versioned_zero_review_policy(self):
        # #1734: a LIGHT lot must not disappear behind a positive-vote filter.
        base, first, head, entry = self.recorded_admission(light=True, reviewed=False)
        self.admissions.targeted_ci = mock.Mock(side_effect=AssertionError("unexpected lot CI"))
        self.assertIn(entry, self.admissions.entries())
        proof = self.admissions.qualify([entry], base, "packet")["members"][0]
        self.assertEqual((proof["policy"]["risk"], proof["policy"]["reviews"]), ("light", 0))
        self.assertTrue(proof["history"]["reviews"]["gate"]["ok"])
        self.assertEqual(proof["history"]["reviews"]["gate"]["accepted"], [])

    def test_sensitive_admission_with_no_verdict_still_refuses(self):
        base, _, _, entry = self.recorded_admission(reviewed=False)
        with self.assertRaisesRegex(train.TrainError, "no review verdict ok"):
            self.admissions.qualify([entry], base, "packet")

    def test_critical_sensitive_lot_with_two_same_family_reviews_is_refused_at_admission(self):
        # #3542 : deploy/** est un chemin critique, mais aucune règle ne le
        # nomme ici : une règle `**` à un avis ne baisse pas le plancher de
        # deux familles. L'admission doit lire le même besoin que la porte.
        base, _, _, entry = self.recorded_admission(
            path="deploy/mise-a-jour/bascule.py", reviews=1,
            reviewers=(("r1", "claude"), ("r2", "claude")), rule_paths=["**"])
        with self.assertRaisesRegex(train.TrainError, "no review verdict ok"):
            self.admissions.qualify([entry], base, "packet")

    def test_critical_sensitive_lot_with_two_families_is_admitted(self):
        base, first, head, entry = self.recorded_admission(
            path="deploy/mise-a-jour/bascule.py", reviews=1,
            reviewers=(("r1", "claude"), ("r2", "codex")), rule_paths=["**"])
        proof = self.admissions.qualify([entry], base, "packet")["members"][0]
        self.assertEqual((proof["policy"]["risk"], proof["policy"]["reviews"]),
                         ("sensitive", 2))
        self.assertEqual(proof["policy"]["files"], (
            {"path": "deploy/mise-a-jour/bascule.py", "class": "sensitive", "rule": None},))
        accepted = proof["history"]["reviews"]["gate"]["accepted"]
        self.assertEqual(len(accepted), 2)
        self.assertEqual(len({row["family"] for row in accepted}), 2)

    def test_requirement_refuses_a_critical_class_with_one_review(self):
        valid = self.requirement(None, self.entry, BASE, self.tmp)
        files = ({"path": "deploy/mise-a-jour/bascule.py", "class": "sensitive",
                  "rule": ["deploy/**"]},)
        with self.assertRaisesRegex(train.TrainError, "requires 2 independent"):
            dataclasses.replace(valid, reviews=1, files=files).check(self.entry, BASE)
        with self.assertRaisesRegex(train.TrainError, "understates"):
            dataclasses.replace(valid, risk="light", reviews=0, files=files).check(
                self.entry, BASE)
        # An absent classification is never read as a reassuring light one.
        with self.assertRaisesRegex(train.TrainError, "classified frozen paths required"):
            dataclasses.replace(valid, files=()).check(self.entry, BASE)
        self.assertEqual(dataclasses.replace(valid, files=files).check(self.entry, BASE),
                         None)

    def test_light_admission_still_preserves_an_explicit_blockage(self):
        base, _, head, entry = self.recorded_admission(light=True, reviewed=False)
        self.ops.add_milestone(entry["work_item_id"], "verdict", sha=head,
                               actor="blocked-reader", verdict="blocked", note="")
        with self.assertRaisesRegex(train.TrainError, "blocked verdict.*blocked-reader"):
            self.admissions.qualify([entry], base, "packet")

    def test_dependency_read_keeps_open_prerequisite_outside_packet(self):
        prereq = self.enqueue()
        storage.of(self.db).work_dependencies.add(self.entry["work_item_id"],
                                                  prereq["work_item_id"], actor="fixture")
        edges = self.admissions.dependencies([self.entry])
        self.assertEqual(train.ordered([self.entry], edges), [])
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (prereq["work_item_id"],))
        edges = self.admissions.dependencies([self.entry])
        self.assertEqual(len(edges), 1)
        self.assertEqual(train.ordered([self.entry], edges), [self.entry])

    def test_targeted_mode_requires_exact_runs_and_packet_does_not_inherit_them(self):
        for ci in (None, dict(head=HEAD, status="green", complete=True, runs=[]),
                   dict(head=BASE, status="green", complete=True, runs=[1]),
                   dict(head=HEAD, status="pending", complete=False, runs=[1])):
            self.admissions.targeted_ci = lambda row: ci
            with self.subTest(ci=ci), self.assertRaisesRegex(train.TrainError, "targeted lot CI"):
                self.qualify("targeted")
        self.admissions.targeted_ci = lambda row: dict(head=HEAD, status="green", complete=True, runs=[1])
        self.assertEqual(self.qualify("targeted")["members"][0]["targeted_ci"]["runs"], [1])
        self.assertNotIn("targeted_ci", self.qualify()["members"][0])

    def test_exclusion_is_guarded_by_live_lease_and_exact_generation(self):
        lease = self.lease()
        self.admissions.quarantine([self.entry], "isolated complete CI red", lease=lease)
        row = self.ops.queue(None)[0]
        self.assertEqual((row["state"], row["reason"]), ("ejected", "isolated complete CI red"))

    def test_exclusion_cannot_overwrite_requeue_between_read_and_write(self):
        lease = self.lease()
        update = self.ops.queue_update
        def raced(*args, **kw):
            self.ops.queue_add(self.entry["work_item_id"], target="main", frozen_sha=HEAD,
                              note="requeue", actor="fixture", source=self.admissions.source)
            return update(*args, **kw)
        with mock.patch.object(self.admissions.ops, "queue_update", side_effect=raced):
            with self.assertRaisesRegex(train.TrainError, "exclusion refused"):
                self.admissions.quarantine([self.entry], "old diagnosis", lease=lease)
        self.assertEqual(self.ops.queue(None)[0]["state"], "queued")

    def test_expired_or_unrelated_target_lease_cannot_eject(self):
        lease = self.lease()
        with self.assertRaisesRegex(train.TrainError, "target reservation"):
            self.admissions.quarantine([self.entry], "red", lease=("other:main", lease[1], lease[2]))
        self.db.execute("UPDATE merge_locks SET expires_at = clock_timestamp() - interval '1 second'"
                        " WHERE target = %s", (lease[0],))
        with self.assertRaisesRegex(train.TrainError, "exclusion refused"):
            self.admissions.quarantine([self.entry], "red", lease=lease)
        self.assertEqual(self.ops.queue(None)[0]["state"], "queued")


class PacketAllocationTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.ops = storage.of(self.db).work
        self.item = work.add(self.db, title="packet allocation", app="fixture", branch="lot/member",
                             branch_target="main", actor="fixture")["id"]
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (self.item,))
        item = self.ops.get(self.item)
        self.snapshot = {key: item[key] for key in ("app", "branch", "branch_target", "type")}
        self.snapshot["resolved_target"] = "main"
        mark = self.ops.add_milestone(self.item, "frozen", sha=HEAD, actor="fixture", verdict=None, note="")
        self.arguments = dict(target="main", frozen_sha=HEAD, frozen_id=mark["id"], source="fixture-origin",
                              actor="fixture", note="packet fixture", packet=self.snapshot,
                              packet_initial=True)

    def allocate(self, ops=None, **changes):
        return (ops or self.ops).queue_add(self.item, **dict(self.arguments, **changes))

    def test_packet_timestamp_uses_insertion_time_inside_an_existing_transaction(self):
        with self.db.transaction() as tx:
            cutoff = tx.query("SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
            row = self.allocate(storage.of(tx).work)
        self.assertGreaterEqual(row["queued_ts"], cutoff)

    def test_packet_allocation_and_replay_refuse_a_lost_or_expired_lease(self):
        key, owner = "fixture:main", "train:fixture"
        epoch = self.ops.land_lock(key, owner, 1800)
        before = work.events(self.db, self.item)
        for lease in ((key, "other", epoch), (key, owner, epoch + 1), ("missing", owner, epoch)):
            with self.subTest(lease=lease):
                self.assertIsNone(self.allocate(lease=lease))
        self.assertEqual(work.events(self.db, self.item), before)
        self.assertEqual(self.ops.queue(None), [])
        row = self.allocate(lease=(key, owner, epoch))
        before = work.events(self.db, self.item)
        self.db.execute("UPDATE merge_locks SET expires_at = clock_timestamp() - interval '1 second'"
                        " WHERE target = %s", (key,))
        self.assertIsNone(self.allocate(lease=(key, owner, epoch)))
        self.assertEqual(self.ops.queue(None), [row])
        self.assertEqual(work.events(self.db, self.item), before)

    def test_restart_reuses_exact_generation_without_new_event_or_sequence_allocation(self):
        row = self.allocate()
        before = work.events(self.db, self.item)
        sequence = self.db.query("SELECT last_value FROM merge_queue_generation_seq")
        other = self.connect()
        self.addCleanup(other.close)
        self.assertEqual(self.allocate(storage.of(other).work, actor="restart"), row)
        self.assertEqual(work.events(self.db, self.item), before)
        self.assertEqual(self.db.query("SELECT last_value FROM merge_queue_generation_seq"), sequence)
        for change in (dict(source="another-origin"), dict(target="develop"), dict(frozen_sha=BASE)):
            with self.subTest(change=change):
                self.assertIsNone(self.allocate(**change))
        self.assertEqual(self.ops.queue(None)[0], row)

    def test_existing_generations_are_never_adopted_overwritten_or_resurrected(self):
        existing = self.allocate(packet=None)
        for state in ("queued", "landing", "ejected", "landed"):
            self.ops.queue_update(self.item, state=state)
            with self.subTest(state=state):
                self.assertIsNone(self.allocate())
                self.assertEqual(self.ops.queue(None)[0]["generation"], existing["generation"])
                self.assertEqual(self.ops.queue(None)[0]["state"], state)

    def eject_for_want_of_ci(self, reason=None):
        self.ops.queue_update(self.item, state="ejected", note="radar landing", actor="radar",
                              reason=reason or "project fixture %s: no run on %s yet"
                              % (storage.interface.CI_REQUIRED_EJECTION, HEAD[:12]))

    def receipts(self):
        return self.db.query("SELECT generation, kind FROM integration_train_queue_receipts"
                             " WHERE work_item_id = %s ORDER BY id", (self.item,))

    def test_3560_ci_required_ejection_of_the_allocation_is_requeued_under_a_new_generation(self):
        row = self.allocate()
        self.eject_for_want_of_ci()
        again = self.allocate(actor="next-cutoff")
        self.assertEqual((again["state"], again["reason"], again["rank"], again["landing_sha"]),
                         ("queued", "", None, None))
        self.assertGreater(again["generation"], row["generation"])
        self.assertIs(again["packet_allocated"], True)
        self.assertEqual(self.ops.queue(None), [again])
        self.assertEqual(self.receipts(), [{"generation": row["generation"], "kind": "packet"},
                                           {"generation": again["generation"], "kind": "packet"}])
        self.assertTrue(any("#3560" in (event.get("note") or "")
                            for event in work.events(self.db, self.item)))
        self.assertEqual(self.allocate(actor="replay"), again)
        # a writer still on the ejected generation is fenced out
        self.assertIsNone(self.ops.queue_update(
            self.item, state="ejected", reason="stale", entry=(row["generation"], "main",
                                                               row["frozen_id"], HEAD)))
        self.assertEqual(self.ops.queue(None), [again])

    def test_3560_a_concurrent_ejection_for_another_cause_wins_over_the_requeue(self):
        row = self.allocate()
        self.eject_for_want_of_ci()
        other = self.connect()
        self.addCleanup(other.close)
        # #7650 : `queue_add` lit la file depuis le stockage du module `dev`
        # (le délégué `WorkItems._queue_row` n'est plus le point de lecture).
        read, raced_once = self.ops._dev._queue_row, []
        def raced(db, item_id):
            current = read(db, item_id)
            if not raced_once:
                # an ejection only writes merge_queue: it commits between the
                # read and the requeue, same generation, for a cause that refuses
                raced_once.append(storage.of(other).work.queue_update(
                    item_id, state="ejected", note="radar landing", actor="radar",
                    reason="stacked trial: conflict"))
            return current
        with mock.patch.object(self.ops._dev, "_queue_row", side_effect=raced):
            self.assertIsNone(self.allocate(actor="next-cutoff"))
        self.assertEqual(raced_once[0]["reason"], "stacked trial: conflict")
        (current,) = self.ops.queue(None)
        self.assertEqual((current["state"], current["reason"], current["generation"]),
                         ("ejected", "stacked trial: conflict", row["generation"]))
        self.assertEqual([r["kind"] for r in self.receipts()], ["packet"])

    def test_3560_only_a_ci_required_ejection_of_the_same_allocation_is_requeued(self):
        self.allocate()
        self.eject_for_want_of_ci(reason="stacked trial: conflict not covered on a.py")
        self.assertIsNone(self.allocate())
        self.eject_for_want_of_ci()
        for change in (dict(source="another-origin"), dict(target="develop"), dict(frozen_sha=BASE)):
            with self.subTest(change=change):
                self.assertIsNone(self.allocate(**change))
        self.assertEqual(self.ops.queue(None)[0]["state"], "ejected")

    def test_3560_ci_required_ejection_of_an_individual_row_is_not_adopted(self):
        existing = self.allocate(packet=None)
        self.eject_for_want_of_ci()
        self.assertIsNone(self.allocate())
        self.assertEqual(self.ops.queue(None)[0]["generation"], existing["generation"])
        self.assertEqual(self.receipts(), [])

    def test_3560_ci_required_ejection_after_refreeze_is_not_requeued(self):
        self.allocate()
        self.eject_for_want_of_ci()
        mark = self.ops.add_milestone(self.item, "frozen", sha=HEAD, actor="fixture",
                                      verdict=None, note="regel")
        self.assertIsNone(self.allocate())
        self.assertIsNone(self.allocate(frozen_id=mark["id"]))
        self.assertEqual(self.ops.queue(None)[0]["state"], "ejected")

    def test_8096_build_transition_takes_the_lot_out_of_the_queue_atomically(self):
        """#8096: un lot revenu en build ne peut pas rester en file.

        La ligne de file et le reçu `removed` sont écrits dans la transaction
        du mouvement ; un nouveau gel du lot peut ensuite se réinscrire."""
        row = self.allocate()
        moved = self.ops.move(self.item, "build", current="qa", loops=0,
                              note="reprise après échec", actor="fixture")
        self.assertEqual(moved["state"], "build")
        self.assertEqual(self.ops.queue(None), [])
        self.assertEqual(self.receipts(), [
            {"generation": row["generation"], "kind": "packet"},
            {"generation": row["generation"], "kind": "removed"}])
        self.assertTrue(any("taken out" in (event.get("note") or "")
                            for event in work.events(self.db, self.item)))
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (self.item,))
        mark = self.ops.add_milestone(self.item, "frozen", sha=BASE, actor="fixture",
                                      verdict=None, note="nouveau gel après reprise")
        again = self.allocate(frozen_sha=BASE, frozen_id=mark["id"])
        self.assertEqual((again["state"], again["frozen_sha"]), ("queued", BASE))
        self.assertNotEqual(again["generation"], row["generation"])

    def test_8096_stale_ejected_row_of_another_freeze_is_replaced_by_the_new_freeze(self):
        """#8096: une éjection du gel précédent ne bloque plus le nouveau gel.

        La branche a avancé depuis l'éjection : la ligne ne vise que l'ancien
        SHA. Un nouveau gel validé, d'une autre tête, la remplace sous une
        nouvelle génération et son reçu de paquet, sans geste manuel."""
        old = self.allocate()
        self.eject_for_want_of_ci()
        mark = self.ops.add_milestone(self.item, "frozen", sha=BASE, actor="fixture",
                                      verdict=None, note="nouvelle tête")
        again = self.allocate(frozen_sha=BASE, frozen_id=mark["id"])
        self.assertEqual((again["state"], again["reason"], again["rank"],
                          again["landing_sha"], again["frozen_sha"], again["frozen_id"]),
                         ("queued", "", None, None, BASE, mark["id"]))
        self.assertGreater(again["generation"], old["generation"])
        self.assertIs(again["packet_allocated"], True)
        self.assertEqual(self.ops.queue(None), [again])
        self.assertEqual(self.receipts(), [
            {"generation": old["generation"], "kind": "packet"},
            {"generation": again["generation"], "kind": "packet"}])
        self.assertTrue(any("#8096" in (event.get("note") or "")
                            for event in work.events(self.db, self.item)))
        # Rejouer la même allocation est idempotent, pas une seconde écriture.
        self.assertEqual(self.allocate(frozen_sha=BASE, frozen_id=mark["id"]), again)

    def test_8096_landing_or_landed_rows_are_never_replaced(self):
        self.allocate()
        for state in ("landing", "landed"):
            with self.subTest(state=state):
                self.ops.queue_update(self.item, state=state)
                mark = self.ops.add_milestone(self.item, "frozen", sha=BASE, actor="fixture",
                                              verdict=None, note="nouvelle tête")
                self.assertIsNone(self.allocate(frozen_sha=BASE, frozen_id=mark["id"]))
                self.assertEqual(self.ops.queue(None)[0]["state"], state)
        self.assertEqual([r["kind"] for r in self.receipts()], ["packet"])

    def test_3560_withdrawn_allocation_is_not_requeued(self):
        self.allocate()
        self.eject_for_want_of_ci()
        self.assertTrue(self.ops.queue_remove(self.item, note="withdrawn", actor="assignee"))
        self.assertIsNone(self.allocate())
        self.assertEqual(self.ops.queue(None), [])

    def test_free_text_packet_receipt_cannot_adopt_an_individual_generation(self):
        existing = self.allocate(packet=None)
        forged = "ameesh-queue-receipt/1 " + json.dumps(dict(
            kind="packet", frozen_id=existing["frozen_id"], generation=existing["generation"]))
        writers = (
            lambda: self.ops.note(self.item, "qa", forged, "another-agent"),
            lambda: self.ops._event(self.item, "qa", forged, "fixture"),
            lambda: self.ops.queue_update(self.item, note=forged, actor="another-agent"),
        )
        for index, writer in enumerate(writers):
            with self.subTest(writer=index):
                writer()
                # An old binary's prefixed event is indistinguishable from
                # these notes. No actor or historical prefix is authoritative.
                self.assertIsNone(self.allocate(packet_initial=False))
                actual = self.ops.queue(None)
                self.assertEqual(len(actual), 1)
                # queue_update legitimately refreshes updated_at.
                self.assertEqual({k: v for k, v in actual[0].items() if k != "updated_ts"},
                                 {k: v for k, v in existing.items() if k != "updated_ts"})
                self.assertFalse(self.db.query("SELECT * FROM integration_train_queue_receipts"))

    def test_withdrawal_after_refreeze_records_the_deleted_entry_freeze(self):
        previous = self.allocate()
        mark = self.ops.add_milestone(self.item, "frozen", sha=HEAD, actor="fixture",
                                      verdict=None, note="legitimate new freeze")
        other = self.connect()
        self.addCleanup(other.close)
        self.assertTrue(storage.of(other).work.queue_remove(self.item, note="old entry removed", actor="fixture"))
        renewed = self.allocate(frozen_id=mark["id"])
        self.assertIsNotNone(renewed)
        self.assertNotEqual(renewed["generation"], previous["generation"])
        self.assertEqual(renewed["frozen_id"], mark["id"])
        self.assertEqual(other.query("SELECT kind, generation, frozen_id"
                                     " FROM integration_train_queue_receipts ORDER BY id"), [
            dict(kind="packet", generation=previous["generation"], frozen_id=previous["frozen_id"]),
            dict(kind="removed", generation=previous["generation"], frozen_id=previous["frozen_id"]),
            dict(kind="packet", generation=renewed["generation"], frozen_id=mark["id"]),
        ])

    def test_free_text_withdrawal_does_not_override_a_typed_allocation(self):
        row = self.allocate()
        forged = "ameesh-queue-receipt/1 " + json.dumps(dict(
            kind="removed", frozen_id=row["frozen_id"], generation=row["generation"]))
        row = self.ops.queue_update(self.item, note=forged, actor="another-agent")
        self.assertEqual(self.allocate(packet_initial=False), row)

    def test_changed_subject_or_absent_expected_freeze_cannot_allocate(self):
        for field, value in (("state", "build"), ("app", "another"), ("branch", "lot/other"),
                             ("branch_target", "develop")):
            old = self.ops.get(self.item)[field]
            self.db.execute("UPDATE work_items SET " + field + " = %s WHERE id = %s", (value, self.item))
            with self.subTest(field=field):
                self.assertIsNone(self.allocate())
            self.db.execute("UPDATE work_items SET " + field + " = %s WHERE id = %s", (old, self.item))
        self.assertIsNone(self.allocate(frozen_id=None))
        self.assertIsNone(self.allocate(packet=dict(self.snapshot, type="release")))
        self.assertIsNone(self.allocate(packet_initial=False))
        self.assertIsNone(self.allocate(target="develop"))
        self.assertEqual(self.ops.queue(None), [])

    def concurrent_change(self, change):
        other = self.connect()
        result, started = {}, threading.Event()
        def allocate():
            started.set()
            try:
                result["row"] = self.allocate()
            except BaseException as exc:
                result["error"] = exc
        writer = threading.Thread(target=allocate)
        try:
            with other.transaction() as tx:
                tx.query("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE", (self.item,))
                change(storage.of(tx).work)
                writer.start()
                self.assertTrue(started.wait(timeout=10))
            writer.join(timeout=30)
            self.assertFalse(writer.is_alive())
            if "error" in result:
                raise result["error"]
            self.assertIn("row", result)
            return result["row"]
        finally:
            other.close()
            if writer.ident is not None:
                writer.join(timeout=30)

    def test_concurrent_same_sha_refreeze_refuses_old_native_freeze(self):
        result = self.concurrent_change(lambda ops: ops.add_milestone(
            self.item, "frozen", sha=HEAD, actor="fixture", verdict=None, note="new native freeze"))
        self.assertIsNone(result)
        self.assertEqual(self.ops.queue(None), [])

    def test_concurrent_initial_enrollments_share_one_generation(self):
        row = self.concurrent_change(lambda ops: self.allocate(ops))
        self.assertEqual(self.ops.queue(None), [row])
        markers = self.db.query("SELECT * FROM integration_train_queue_receipts")
        self.assertEqual(len(markers), 1)

    def test_concurrent_withdrawal_survives_deletion_and_repeated_fresh_attempts(self):
        self.allocate()
        result = self.concurrent_change(lambda ops: ops.queue_remove(self.item, note="withdrawn", actor="fixture"))
        self.assertIsNone(result)
        self.assertIsNone(self.allocate())
        self.assertEqual(self.ops.queue(None), [])

    def test_withdrawal_of_an_individual_entry_also_prevents_automatic_readmission(self):
        self.allocate(packet=None)
        self.ops.queue_remove(self.item, note="individual withdrawal", actor="fixture")
        self.assertIsNone(self.allocate())
        # The existing explicit individual gesture remains available.
        self.assertIsNotNone(self.allocate(packet=None))

    def test_rollback_discards_both_allocation_and_replay_receipt(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction() as tx:
                self.assertIsNotNone(self.allocate(storage.of(tx).work))
                raise RuntimeError("rollback")
        self.assertEqual(self.ops.queue(None), [])
        self.assertFalse(self.db.query("SELECT * FROM integration_train_queue_receipts"))
        self.assertIsNotNone(self.allocate())

    def test_rollback_restores_withdrawn_entry_and_discards_removal_receipt(self):
        row = self.allocate()
        before = work.events(self.db, self.item)
        other = self.connect()
        self.addCleanup(other.close)
        receipts = other.query("SELECT * FROM integration_train_queue_receipts")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction() as tx:
                self.assertTrue(storage.of(tx).work.queue_remove(self.item, note="rollback", actor="fixture"))
                self.assertEqual(tx.query("SELECT kind FROM integration_train_queue_receipts ORDER BY id"),
                                 [dict(kind="packet"), dict(kind="removed")])
                raise RuntimeError("rollback")
        self.assertEqual(storage.of(other).work.queue(None), [row])
        self.assertEqual(work.events(other, self.item), before)
        self.assertEqual(other.query("SELECT * FROM integration_train_queue_receipts"), receipts)
        self.assertEqual(self.allocate(storage.of(other).work, packet_initial=False), row)

    def test_receipt_insert_error_rolls_back_allocation_with_its_event(self):
        self.assert_receipt_insert_error_rolls_back("packet")

    def test_receipt_insert_error_rolls_back_withdrawal_with_its_event(self):
        self.allocate()
        self.assert_receipt_insert_error_rolls_back("removed")

    def assert_receipt_insert_error_rolls_back(self, kind):
        other = self.connect()
        self.addCleanup(other.close)
        ops = storage.of(other).work
        before = (ops.queue(None), work.events(other, self.item),
                  other.query("SELECT * FROM integration_train_queue_receipts"))
        # A real SQL failure after the queue mutation and journal write;
        # constraints and all data live only in this disposable test schema.
        check = {"packet": "kind <> 'packet'", "removed": "kind <> 'removed'"}[kind]
        self.db.execute("ALTER TABLE integration_train_queue_receipts"
                        " ADD CONSTRAINT fixture_receipt_failure CHECK (" + check + ")")
        try:
            with self.assertRaisesRegex(DbError, "fixture_receipt_failure"):
                if kind == "packet":
                    self.allocate()
                else:
                    self.ops.queue_remove(self.item, note="failed removal", actor="fixture")
        finally:
            self.db.execute("ALTER TABLE integration_train_queue_receipts"
                            " DROP CONSTRAINT fixture_receipt_failure")
        self.assertEqual((ops.queue(None), work.events(other, self.item),
                          other.query("SELECT * FROM integration_train_queue_receipts")), before)
        # A successful retry writes exactly the one corresponding receipt.
        if kind == "packet":
            self.assertIsNotNone(self.allocate(ops))
        else:
            self.assertTrue(ops.queue_remove(self.item, note="retry removal", actor="fixture"))
        self.assertEqual(other.query("SELECT kind FROM integration_train_queue_receipts WHERE kind = %s",
                                     (kind,)), [dict(kind=kind)])


class CiRequiredEjectionTextTest(unittest.TestCase):
    """#3560: the queue writes the text `queue_add` recognizes, and only for
    a project that requires CI on the frozen commit."""

    def eject(self, ci_required, reader):
        project = radar.Project("nexlink", "/r", github="o/nexlink", ci_required=ci_required)
        with self.assertRaises(merge_queue.QueueError) as raised:
            merge_queue._required_ci(project, HEAD, reader)
        return dict(state="ejected", reason=str(raised.exception))

    def test_no_run_or_unreadable_ci_is_recognized_only_under_ci_required(self):
        def unreadable(sha):
            raise plan_github.GithubError("gh down")
        for reader in (lambda sha: {"runs": []}, unreadable):
            with self.subTest(reader=reader):
                self.assertTrue(storage.interface.ci_required_ejection(self.eject(True, reader)))
                self.assertFalse(storage.interface.ci_required_ejection(self.eject(False, reader)))
        red = self.eject(True, lambda sha: {"runs": ["x"], "pending": [], "failed": ["x"]})
        self.assertFalse(storage.interface.ci_required_ejection(red))
        self.assertFalse(storage.interface.ci_required_ejection(dict(red, state="queued",
            reason=storage.interface.CI_REQUIRED_EJECTION)))

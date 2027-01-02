# SPDX-License-Identifier: AGPL-3.0-only
"""#11818 — sortie de provenance signée reportée sur une nouvelle tête quand
ameesh prouve le contenu inchangé par range-diff (renumérotation pure de
migration+rollback au-dessus de la cible, ou conflit résolu en gardant les deux
côtés). Tout autre écart refuse avec la ligne exacte et demande une nouvelle
signature ; le report est journalisé dans la note du gel et relu par la porte
et par la relecture après fusion.

Positif : le cas réel #11711 (`c03073e88` -> `a20b7502c9fc`) rejoué et un dépôt
temporaire synthétique. Témoins négatifs : ligne SQL changée, côté de conflit
perdu, fichier en plus, commit ajouté hors renumérotation, renumérotation sous
la cible.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

from ameesh import (decisions, review_exception, review_provenance_exit as rpe,
                    work)
from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture

HEAD_OLD = "c03073e88"
HEAD_NEW = "a20b7502c9fc"
BASE_NEW = "258a6fd7f9d6"
T = 1792812000.0
OPTIONS = [{"key": "a", "label": "oui"}, {"key": "b", "label": "non"}]
EXC_OPTIONS = [{"key": "a", "label": "un avis + CI"},
               {"key": "b", "label": "deux avis"}]
UNTIL = "2026-10-24T19:20:00Z"


class _GitRepo:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="ameesh-11818-")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def git(self, *args, check=True):
        proc = subprocess.run(["git", "-C", self.root, *args],
                              capture_output=True, text=True)
        if check and proc.returncode != 0:
            raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr))
        return proc

    def write(self, path, text):
        where = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(where), exist_ok=True)
        with open(where, "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def checkout(self, ref, *, create=False):
        args = ["checkout", "-q"]
        if create:
            args.append("-b")
        args.append(ref)
        self.git(*args)


def _build_case(repo, *, sql_line=None, new_sql_line=None, conflict="both",
                extra=False, renumber=679, renumber_commit=True,
                rename_in_pair=False):
    """Rejoue #11711 en miniature : cible 0678 + ligne voisine, lot 0677."""
    repo.write("list.txt", 'ITEMS = (\n    "base",\n)\n')
    repo.write("names.py", 'REF = "none"\n')
    repo.write("src/ameesh/migrations/0676_seed.sql",
               "-- 0676 seed\nSELECT 1;\n")
    base_old = repo.commit("base")
    repo.checkout("old", create=True)
    repo.write("list.txt", 'ITEMS = (\n    "base", "lot",\n)\n')
    repo.write("names.py", 'REF = "0677"\n')
    sql = "-- 0677 demo\nSELECT 1;\n" if sql_line is None else sql_line
    repo.write("src/ameesh/migrations/0677_demo.sql", sql)
    repo.write("src/ameesh/migrations/rollback/0677_restore.sql",
               "-- 0677 rollback\n")
    old_head = repo.commit("lot")
    # La cible avance : migration 0678 et ligne voisine de celle du lot.
    repo.checkout("main")
    repo.write("list.txt", 'ITEMS = (\n    "base", "target",\n)\n')
    repo.write("src/ameesh/migrations/0678_target.sql",
               "-- 0678 target\nSELECT 1;\n")
    new_base = repo.commit("target")
    repo.checkout("new", create=True)
    if conflict == "both":
        repo.write("list.txt",
                   'ITEMS = (\n    "base", "target",\n    "lot",\n)\n')
    elif conflict == "lot":
        repo.write("list.txt", 'ITEMS = (\n    "base", "lot",\n)\n')
    elif conflict == "target":
        repo.write("list.txt", 'ITEMS = (\n    "base", "target",\n)\n')
    else:
        raise AssertionError(conflict)
    if rename_in_pair:
        repo.write("names.py", 'REF = "none"\n')
        migration_path = ("src/ameesh/migrations/%s_demo.sql"
                          % (renumber - 2 if renumber else 677))
        repo.write(migration_path, sql)
        repo.write("src/ameesh/migrations/rollback/%s_restore.sql"
                   % (renumber - 2 if renumber else 677),
                   "-- rollback\n")
    else:
        repo.write("names.py", 'REF = "0677"\n')
        repo.write("src/ameesh/migrations/0677_demo.sql",
                   sql if new_sql_line is None else new_sql_line)
        repo.write("src/ameesh/migrations/rollback/0677_restore.sql",
                   "-- 0677 rollback\n")
    if extra:
        repo.write("extra.txt", "en plus\n")
    new_head = repo.commit("lot rebased")
    if renumber_commit and renumber:
        old_num = (renumber - 2) if rename_in_pair else 677
        new_num = renumber
        repo.write("names.py", 'REF = "%04d"\n' % new_num)
        old_sql_path = "src/ameesh/migrations/%04d_demo.sql" % old_num
        new_sql_path = "src/ameesh/migrations/%04d_demo.sql" % new_num
        old_rb_path = ("src/ameesh/migrations/rollback/%04d_restore.sql"
                       % old_num)
        new_rb_path = ("src/ameesh/migrations/rollback/%04d_restore.sql"
                       % new_num)
        repo.git("mv", old_sql_path, new_sql_path)
        repo.git("mv", old_rb_path, new_rb_path)
        new_head = repo.commit("renumerotation")
    if not renumber_commit:
        repo.write("extra_commit.txt", "hors renumérotation\n")
        new_head = repo.commit("commit ajoute hors renumeration")
    return {"base_old": base_old, "new_base": new_base,
            "old_head": old_head, "new_head": new_head}


class RangeDiffProofTest(unittest.TestCase):

    def test_positive_real_11711_replay(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        check = subprocess.run(["git", "-C", root, "cat-file", "-t", HEAD_OLD],
                               capture_output=True, text=True)
        if check.returncode != 0:
            self.skipTest("real #11711 commits not present in this clone")
        proof = rpe.prove_range_diff(root, HEAD_OLD, HEAD_NEW, base=BASE_NEW)
        self.assertTrue(proof["ok"], proof)
        self.assertTrue(proof["from_base"].startswith("8301094eb"))
        self.assertEqual(len(proof["fingerprint"]), 64)
        # Recalculée, la preuve porte la même empreinte.
        again = rpe.prove_range_diff(root, HEAD_OLD, HEAD_NEW, base=BASE_NEW)
        self.assertEqual(again["fingerprint"], proof["fingerprint"])

    def setUp(self):
        self.repo = _GitRepo()

    def tearDown(self):
        self.repo.cleanup()

    def proof(self, case):
        return rpe.prove_range_diff(
            self.repo.root, case["old_head"], case["new_head"],
            base=case["new_base"])

    def test_positive_synthetic_replay_with_conflict_and_renumbering(self):
        case = _build_case(self.repo)
        proof = self.proof(case)
        self.assertTrue(proof["ok"], proof)
        self.assertEqual(proof["from_base"], case["base_old"])
        self.assertEqual(proof["to_base"], case["new_base"])
        self.assertEqual(len(proof["fingerprint"]), 64)

    def test_positive_renumbering_inside_the_paired_commit(self):
        repo = _GitRepo()
        try:
            repo.write("list.txt", 'ITEMS = (\n    "base",\n)\n')
            repo.write("names.py", 'REF = "none"\n')
            repo.write("src/ameesh/migrations/0676_seed.sql",
                       "-- 0676 seed\nSELECT 1;\n")
            repo.commit("base")
            repo.checkout("old", create=True)
            repo.write("list.txt", 'ITEMS = (\n    "base", "lot",\n)\n')
            repo.write("names.py", 'REF = "0677"\n')
            repo.write("src/ameesh/migrations/0677_demo.sql",
                       "-- 0677 demo\nSELECT 1;\n")
            repo.write("src/ameesh/migrations/rollback/0677_restore.sql",
                       "-- 0677 rollback\n")
            old_head = repo.commit("lot")
            repo.checkout("main")
            repo.write("list.txt", 'ITEMS = (\n    "base", "target",\n)\n')
            repo.write("src/ameesh/migrations/0678_target.sql",
                       "-- 0678 target\nSELECT 1;\n")
            new_base = repo.commit("target")
            repo.checkout("new", create=True)
            repo.write("list.txt",
                       'ITEMS = (\n    "base", "target",\n    "lot",\n)\n')
            repo.write("names.py", 'REF = "0679"\n')
            repo.write("src/ameesh/migrations/0679_demo.sql",
                       "-- 0679 demo\nSELECT 1;\n")
            repo.write("src/ameesh/migrations/rollback/0679_restore.sql",
                       "-- 0679 rollback\n")
            new_head = repo.commit("lot renumbere")
            proof = rpe.prove_range_diff(
                repo.root, old_head, new_head, base=new_base)
            self.assertTrue(proof["ok"], proof)
        finally:
            repo.cleanup()

    def test_negative_sql_line_changed_names_the_exact_line(self):
        case = _build_case(self.repo,
                           new_sql_line="-- 0677 demo\nSELECT 2;\n")
        proof = self.proof(case)
        self.assertFalse(proof["ok"], proof)
        self.assertIn("0677_demo.sql", proof["reason"])
        self.assertIn("SELECT 2;", proof["reason"])

    def test_negative_conflict_side_lost_is_refused(self):
        for side in ("lot", "target"):
            with self.subTest(side=side):
                repo = _GitRepo()
                try:
                    case = _build_case(repo, conflict=side)
                    proof = rpe.prove_range_diff(
                        repo.root, case["old_head"], case["new_head"],
                        base=case["new_base"])
                    self.assertFalse(proof["ok"], proof)
                    self.assertIn("list.txt", proof["reason"])
                finally:
                    repo.cleanup()

    def conflict_case(self, lot_text, target_text, result_text):
        repo = _GitRepo()
        try:
            repo.write("probe.txt", "")
            repo.commit("base")
            repo.checkout("old", create=True)
            repo.write("probe.txt", lot_text)
            old_head = repo.commit("lot")
            repo.checkout("main")
            repo.write("probe.txt", target_text)
            new_base = repo.commit("target")
            repo.checkout("new", create=True)
            repo.write("probe.txt", result_text)
            new_head = repo.commit("lot rebased")
            return rpe.prove_range_diff(
                repo.root, old_head, new_head, base=new_base)
        finally:
            repo.cleanup()

    def test_negative_conflict_dedent_is_refused(self):
        # B auditeur : le check() du lot déplacé hors du bloc `if x:` garde
        # les mêmes jetons mais perd son indentation : refusé.
        proof = self.conflict_case(
            "    check()\n", "if x:\n", "if x:\ncheck()\n")
        self.assertFalse(proof["ok"], proof)
        self.assertIn("probe.txt", proof["reason"])

    def test_negative_conflict_lot_line_joined_to_comment_is_refused(self):
        # B auditeur : la ligne REVOKE du lot recollée sur le commentaire de
        # la cible garde les mêmes jetons mais devient un commentaire : refusé.
        proof = self.conflict_case(
            "REVOKE ALL ON t FROM anon;\n", "-- target note\n",
            "-- target note REVOKE ALL ON t FROM anon;\n")
        self.assertFalse(proof["ok"], proof)
        self.assertIn("probe.txt", proof["reason"])

    def test_negative_extra_file_is_refused(self):
        case = _build_case(self.repo, extra=True)
        proof = self.proof(case)
        self.assertFalse(proof["ok"], proof)
        self.assertIn("extra.txt", proof["reason"])

    def test_negative_renumbering_below_target_is_refused(self):
        case = _build_case(self.repo, renumber=678)
        proof = self.proof(case)
        self.assertFalse(proof["ok"], proof)
        self.assertIn("sous la cible", proof["reason"])

    def test_negative_added_commit_outside_renumbering_is_refused(self):
        case = _build_case(self.repo, renumber_commit=False)
        proof = self.proof(case)
        self.assertFalse(proof["ok"], proof)
        self.assertIn("hors renumérotation", proof["reason"])

    def test_negative_extra_file_in_renumbering_commit_is_refused(self):
        case = _build_case(self.repo, renumber=679, renumber_commit=False)
        proof = self.proof(case)
        self.assertFalse(proof["ok"], proof)
        self.assertIn("extra_commit.txt", proof["reason"])


class ReportTest(unittest.TestCase):

    def setUp(self):
        self.repo = _GitRepo()
        self.case = _build_case(self.repo)
        self.item = {"id": 7, "app": "ameesh", "branch_target": "main"}

    def tearDown(self):
        self.repo.cleanup()

    def provenance_view(self, sha, **over):
        base = {"id": 1181801, "lot": 7, "state": "answered",
                "needs_signature": True, "created_ts": T - 100.0,
                "question": "Sortie ?\nprovenance-exit/1 lot=7 sha=%s "
                            "freeze=next grant=a\n" % sha,
                "options": OPTIONS,
                "answer": {"option": "a", "by": "human:smichea"}}
        base.update(over)
        return base

    def exception_view(self, sha, **over):
        base = {"id": 1181802, "lot": 7, "state": "answered",
                "needs_signature": True, "created_ts": T - 100.0,
                "question": "Exception ?\nreview-exception/1 lot=7 sha=%s "
                            "reviews=1 after=codex grant=a until=%s\n"
                            % (sha, UNTIL),
                "options": EXC_OPTIONS,
                "answer": {"option": "a", "by": "human:smichea"}}
        base.update(over)
        return base

    def scan(self, views, *, valid=True, current=True):
        rows = [{"id": view["id"]} for view in views]
        fake = types.SimpleNamespace(
            decisions=types.SimpleNamespace(for_work_item=lambda lot: rows),
            work=types.SimpleNamespace(
                events_noted=lambda *args, **kwargs: []))
        by_id = {view["id"]: view for view in views}
        effect = None if current else decisions.DecisionError("replaced")
        return (mock.patch.object(rpe.storage, "of", return_value=fake),
                mock.patch.object(decisions, "view_of",
                                  side_effect=lambda row, now: by_id[row["id"]]),
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(valid, "" if valid else "unsigned")),
                mock.patch.object(decisions, "require_current", side_effect=effect))

    def test_freeze_reports_old_signed_decision_after_proof(self):
        old = self.case["old_head"]
        new = self.case["new_head"]
        view = self.provenance_view(old)
        patches = self.scan([view])
        with patches[0], patches[1], patches[2] as proof, patches[3]:
            payloads = rpe.reports_at_freeze(
                object(), self.item, new, repo=self.repo.root, now=T)
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        self.assertEqual((payload["kind"], payload["decision"],
                          payload["from"], payload["to"]),
                         (rpe.KIND_PROVENANCE, 1181801, old, new))
        self.assertEqual(payload["from_base"], self.case["base_old"])
        self.assertEqual(payload["to_base"], self.case["new_base"])
        proof.assert_called()
        # La ligne machine se relit et lie la décision au gel de la nouvelle tête.
        line = rpe.report_line(payload)
        self.assertTrue(line.startswith(rpe.REPORT_PREFIX))
        self.assertEqual(rpe.reports_in_note(line)[0], payload)
        freezes = [{"id": 50, "kind": "frozen", "sha": new, "at_ts": T,
                    "note": line}]
        with patches[0], patches[1], patches[2], patches[3]:
            signed = rpe.decision(
                object(), 7, new, now=T, freeze_id=50, freezes=freezes)
            self.assertEqual(signed["decision"], 1181801)
            self.assertEqual(signed["reported_from"], old)
            reading = rpe.of_head(object(), 7, new, freeze=freezes[0],
                                  freezes=freezes, now=T, klass={"files": []})
        self.assertTrue(reading["applies"], reading)
        self.assertEqual(reading["kind"], "decision")
        # Sans le report sur ce gel, la décision de l'ancienne tête ne compte pas.
        with patches[0], patches[1], patches[2], patches[3]:
            bare = [{"id": 51, "kind": "frozen", "sha": new, "at_ts": T,
                     "note": ""}]
            self.assertIsNone(rpe.decision(
                object(), 7, new, now=T, freeze_id=51, freezes=bare))
            self.assertIsNone(rpe.of_head(
                object(), 7, new, freeze=bare[0], freezes=bare, now=T,
                klass={"files": []}))

    def test_provisional_freeze_recomputes_proof_live(self):
        old = self.case["old_head"]
        new = self.case["new_head"]
        view = self.provenance_view(old)
        patches = self.scan([view])
        provisional = {"id": 99, "kind": "frozen", "sha": new,
                       "at_ts": T, "provisional": True}
        with patches[0], patches[1], patches[2], patches[3]:
            reading = rpe.of_head(
                object(), 7, new, freeze=provisional, freezes=[provisional],
                now=T, klass={"files": []}, repo=self.repo.root,
                base=self.case["new_base"])
        self.assertTrue(reading["applies"], reading)
        self.assertEqual(reading["reported_from"], old)

    def test_freeze_refuses_when_content_differs_and_names_line(self):
        # Une tête rebasée dont le SQL diffère du contenu signé.
        repo = _GitRepo()
        try:
            case = _build_case(
                repo, new_sql_line="-- 0677 demo\nSELECT 2;\n")
            old = case["old_head"]
            changed = case["new_head"]
            view = self.provenance_view(old)
            patches = self.scan([view])
            with patches[0], patches[1], patches[2], patches[3]:
                with self.assertRaises(work.WorkError) as caught:
                    rpe.reports_at_freeze(
                        object(), self.item, changed, repo=repo.root, now=T)
        finally:
            repo.cleanup()
        message = str(caught.exception)
        self.assertIn("0677_demo.sql", message)
        self.assertIn("SELECT 2;", message)
        self.assertIn("new signature", message)

    def test_direct_decision_on_new_head_suppresses_report(self):
        old = self.case["old_head"]
        new = self.case["new_head"]
        views = [self.provenance_view(old),
                 self.provenance_view(new, id=1181803)]
        patches = self.scan(views)
        with patches[0], patches[1], patches[2], patches[3]:
            self.assertEqual(rpe.reports_at_freeze(
                object(), self.item, new, repo=self.repo.root, now=T), [])

    def test_review_exception_is_reported_and_read(self):
        old = self.case["old_head"]
        new = self.case["new_head"]
        view = self.exception_view(old)
        patches = self.scan([view])
        with patches[0], patches[1], patches[2], patches[3]:
            payloads = rpe.reports_at_freeze(
                object(), self.item, new, repo=self.repo.root, now=T)
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        self.assertEqual(payload["kind"], rpe.KIND_EXCEPTION)
        self.assertEqual(payload["decision"], 1181802)
        with patches[0], patches[1], patches[2], patches[3]:
            evidence = review_exception.of_lot(
                object(), 7, new, now=T, reports=[payload])
            self.assertEqual((evidence["decision"], evidence["family"]),
                             (1181802, "codex"))
            self.assertEqual(evidence["reported_from"], old)
            verified = review_exception.verified(
                object(), 7, {"freeze": new, "decision": 1181802}, now=T,
                reports=[payload])
            self.assertEqual(verified["family"], "codex")
            self.assertIsNone(review_exception.of_lot(
                object(), 7, new, now=T, reports=[]))
            self.assertIsNone(review_exception.verified(
                object(), 7, {"freeze": new, "decision": 1181802}, now=T,
                reports=[]))


class FreezeReportPgTest(_ActivationFixture, PgTestCase):
    """#11818 : le crochet réel du gel écrit le report dans la note, le relit
    et refuse la tête dont le contenu diffère ; en base (décisions simulées,
    seules les preuves de décision signée sont substituées)."""

    def rebased_head(self, content="lot\n"):
        self.repo.git("checkout", "-q", self.base)
        self.repo.write("src/ameesh/mail.py", content)
        return self.repo.commit("lot rebasé")

    def freeze(self, sha):
        return work.milestone(self.db, self.lot, "frozen", sha=sha,
                              actor="author", repo=self.repo.root)

    def old_provenance(self, now):
        return {"decision": 1181801, "option": "a", "actor": "human:smichea",
                "sha": self.frozen, "freeze": rpe.NEXT, "created_ts": now - 60}

    def scan(self, provenance=(), exceptions=()):
        return (mock.patch.object(rpe, "_valid_provenance",
                                  return_value=list(provenance)),
                mock.patch.object(rpe, "_valid_exception",
                                  return_value=list(exceptions)))

    def test_freeze_writes_report_note_and_reading_accepts_it(self):
        now = time.time()
        new = self.rebased_head()
        first, second = self.scan([self.old_provenance(now)])
        with first, second:
            mark = self.freeze(new)
        note = mark.get("note") or ""
        payloads = rpe.reports_in_note(note)
        self.assertEqual(len(payloads), 1, note)
        payload = payloads[0]
        self.assertEqual((payload["kind"], payload["decision"],
                          payload["from"], payload["to"]),
                         (rpe.KIND_PROVENANCE, 1181801, self.frozen, new))
        self.assertEqual(len(payload["fingerprint"]), 64)
        self.assertIn(rpe.REPORT_PREFIX, note)
        marks = work.milestones(self.db, self.lot)
        frozen_marks = [row for row in marks
                        if row.get("kind") == "frozen"
                        and row.get("sha") == new]
        self.assertTrue(frozen_marks)
        with first, second:
            reading = rpe.of_head(
                self.db, self.lot, new, freeze=frozen_marks[0], freezes=marks,
                now=now + 60, klass={"files": []}, repo=self.repo.root,
                base=self.base)
        self.assertTrue(reading and reading["applies"], reading)
        self.assertEqual(reading["kind"], "decision")
        self.assertEqual(reading["reported_from"], self.frozen)
        self.assertEqual(reading["decision"], 1181801)

    def test_freeze_refuses_changed_content_and_leaves_no_freeze(self):
        now = time.time()
        new = self.rebased_head("changed\n")
        before = [row for row in work.milestones(self.db, self.lot)
                  if row.get("kind") == "frozen"]
        first, second = self.scan([self.old_provenance(now)])
        with first, second:
            with self.assertRaises(work.WorkError) as caught:
                self.freeze(new)
        message = str(caught.exception)
        self.assertIn("mail.py", message)
        self.assertIn("changed", message)
        self.assertIn("new signature", message)
        after = [row for row in work.milestones(self.db, self.lot)
                 if row.get("kind") == "frozen"]
        self.assertEqual(len(before), len(after))

    def test_review_exception_report_is_written_and_read_from_note(self):
        now = time.time()
        new = self.rebased_head()
        until = "2099-01-01T00:00:00Z"
        view = {"id": 1181802, "lot": self.lot, "state": "answered",
                "needs_signature": True, "created_ts": now - 60,
                "question": ("Exception ?\nreview-exception/1 lot=%d sha=%s "
                             "reviews=1 after=codex grant=a until=%s\n"
                             % (self.lot, self.frozen, until)),
                "options": EXC_OPTIONS,
                "answer": {"option": "a", "by": "human:smichea"}}
        row = {"decision": 1181802, "sha": self.frozen, "until": until,
               "family": "codex"}
        first, second = self.scan([], [row])
        with first, second:
            mark = self.freeze(new)
        payloads = rpe.reports_in_note(mark.get("note"))
        self.assertEqual(len(payloads), 1, mark.get("note"))
        self.assertEqual((payloads[0]["kind"], payloads[0]["decision"],
                          payloads[0]["from"], payloads[0]["to"]),
                         (rpe.KIND_EXCEPTION, 1181802, self.frozen, new))
        on_head = review_exception._reports_on_head(self.db, self.lot, new)
        self.assertEqual(on_head, payloads, mark.get("note"))
        marks = work.milestones(self.db, self.lot)
        fake = types.SimpleNamespace(
            decisions=types.SimpleNamespace(
                for_work_item=lambda lot: [{"id": view["id"]}]),
            work=types.SimpleNamespace(
                milestones=lambda item_id, limit=100: list(marks)))
        with mock.patch.object(review_exception.storage, "of",
                               return_value=fake), \
                mock.patch.object(decisions, "view_of",
                                  side_effect=lambda item, when: view), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(True, "")), \
                mock.patch.object(decisions, "require_current",
                                  side_effect=None):
            evidence = review_exception.of_lot(
                self.db, self.lot, new, now=now + 60)
        self.assertIsNotNone(evidence)
        self.assertEqual((evidence["decision"], evidence["family"],
                          evidence["reported_from"]),
                         (1181802, "codex", self.frozen))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

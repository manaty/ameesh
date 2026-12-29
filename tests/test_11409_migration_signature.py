"""#11409 (manaty/ameesh#8424): a decision citing a migration carries the
frozen SHA-256 in its signed field (filled by ameesh, or refused), and a lot
whose migration the staging gate would refuse is not a train candidate."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import decisions, migration_signature as ms, registry, staging_migrations as sm, work

from .support import PgTestCase

DESTRUCTIVE = "DROP TABLE public.legacy;\n"
ADDITIVE = "CREATE TABLE public.fresh (id uuid PRIMARY KEY);\n"
PATH = "supabase/migrations/901_drop_legacy.sql"
POLICY = {"schema": "ameesh-staging-migrations/1", "sign_at_freeze": True}


class _Repo:
    def __init__(self, test):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        test.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        self.put("supabase/migrations/900_base.sql", "CREATE TABLE public.legacy (id int);\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.path), *args], text=True).strip()

    def put(self, path, text):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message="frozen"):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, "--allow-empty")
        return self.git("rev-parse", "HEAD")


class CitedTests(unittest.TestCase):
    def test_cited_names_migrations_not_rollbacks(self):
        question = ("Autoriser supabase/migrations/901_drop_legacy.sql et 902_x.sql "
                    "(rollback supabase/rollback/901_restore.sql) ?")
        self.assertEqual(ms.cited(question), ["901_drop_legacy.sql", "902_x.sql"])
        self.assertEqual(ms.cited("Autoriser la release 2.54.2 ?"), [])


class AskSumsTests(unittest.TestCase):
    def setUp(self):
        self.repo = _Repo(self)
        self.repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        self.repo.put(PATH, DESTRUCTIVE)
        self.sha = self.repo.commit()
        self.digest = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()

    def sums(self, question="Autoriser 901_drop_legacy.sql ?", approved=(), frozen=None):
        return ms.ask_sums(question, approved, repo=str(self.repo.path),
                           frozen_sha=self.sha if frozen is None else frozen,
                           policy_sha=self.sha)

    def test_frozen_sum_is_filled(self):
        self.assertEqual(self.sums(), [self.digest])

    def test_matching_explicit_sum_is_kept(self):
        self.assertIsNone(self.sums(approved=[self.digest]))

    def test_other_explicit_sum_is_refused(self):
        with self.assertRaises(ms.SignatureError):
            self.sums(approved=["0" * 64])

    def test_absent_file_is_refused(self):
        with self.assertRaises(ms.SignatureError):
            self.sums(question="Autoriser 999_absent.sql ?")

    def test_unfrozen_lot_is_refused(self):
        with self.assertRaises(ms.SignatureError):
            self.sums(frozen="")

    def test_question_without_migration_is_untouched(self):
        self.assertIsNone(self.sums(question="Autoriser la release ?"))

    def test_project_without_setting_is_untouched(self):
        self.repo.put(sm.POLICY_PATH, json.dumps({"schema": "ameesh-staging-migrations/1"}))
        self.sha = self.repo.commit("policy off")
        self.assertIsNone(self.sums())


class CandidateRefusalTests(unittest.TestCase):
    def setUp(self):
        self.repo = _Repo(self)
        self.repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        self.base = self.repo.commit("base")
        self.project = types.SimpleNamespace(name="demo", migrations="supabase/migrations",
                                             migrations_width=3, repo=str(self.repo.path),
                                             github="")

    def refusal(self, sql, policy=POLICY):
        self.repo.git("checkout", "-q", "-B", "lot", self.base)
        self.repo.put(PATH, sql)
        self.repo.put(sm.POLICY_PATH, json.dumps(policy))
        head = self.repo.commit("lot")
        return ms.candidate_refusal(str(self.repo.path), self.base, head, self.project,
                                    connection=mock.Mock(side_effect=AssertionError))

    def test_destructive_without_signature_is_refused_with_reason(self):
        reason = self.refusal(DESTRUCTIVE)
        self.assertIn(ms.CAUSE, reason)
        self.assertIn("901_drop_legacy.sql", reason)

    def test_additive_passes(self):
        self.assertIsNone(self.refusal(ADDITIVE))

    def test_project_without_setting_keeps_behaviour(self):
        self.assertIsNone(self.refusal(DESTRUCTIVE,
                                       policy={"schema": "ameesh-staging-migrations/1"}))

    def test_unanswered_decision_is_refused(self):
        digest = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
        policy = dict(POLICY, declarations={PATH: {
            "checksum": digest, "lot": 11409, "decision": 42, "approval_option": "a"}})
        with mock.patch.object(sm, "decision_verifier",
                               return_value=lambda *a, **k: False):
            connection = mock.Mock()
            connection.query.return_value = [{"present": True}]
            self.repo.git("checkout", "-q", "-B", "lot", self.base)
            self.repo.put(PATH, DESTRUCTIVE)
            self.repo.put(sm.POLICY_PATH, json.dumps(policy))
            head = self.repo.commit("lot")
            reason = ms.candidate_refusal(str(self.repo.path), self.base, head,
                                          self.project, connection=connection)
        self.assertIn("signed owner agreement", reason)


class AskFillsSignedFieldTest(PgTestCase):
    """Case 2 of 29/12: the sums go in the signed option field, not the prose."""

    def setUp(self):
        super().setUp()
        for name in ("orch", "dev1"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.lot = work.add(self.db, title="RT-11409 : migration signée", assignee="dev1")
        work.move(self.db, self.lot["id"], "build")
        self.repo = _Repo(self)
        self.repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        self.repo.put(PATH, DESTRUCTIVE)
        self.sha = self.repo.commit()
        self.digest = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
        for target, value in (("ameesh.freeze_gate.frozen_head", self.sha),
                              ("ameesh.migration_signature.lot_repository",
                               str(self.repo.path))):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, **kw):
        kw.setdefault("requester", "orch")
        kw.setdefault("question", "Autoriser supabase/migrations/901_drop_legacy.sql ?")
        kw.setdefault("options", ["a=oui", "b=non"])
        kw.setdefault("recommend", "a")
        kw.setdefault("lot", str(self.lot["id"]))
        return decisions.ask(self.cfg, self.db, **kw)

    def test_sums_filled_on_the_affirmative_option(self):
        view = self.ask()
        options = {option["key"]: option for option in view["options"]}
        self.assertEqual(options["a"].get("approved_sha256"), self.digest)
        self.assertNotIn("approved_sha256", options["b"])

    def test_wrong_explicit_sum_is_not_deposited(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(approved_checksums=["1" * 64])

    def test_ambiguous_affirmative_option_is_not_deposited(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(recommend=None)


if __name__ == "__main__":
    unittest.main()

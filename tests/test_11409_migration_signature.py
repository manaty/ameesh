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
LOGICAL = "supabase/migrations/drop_legacy.sql"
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
        self.assertEqual(ms.cited("Autoriser 901_drop_legacy.sql."), ["901_drop_legacy.sql"])
        self.assertEqual(ms.cited("(901_x.SQL), 902_y.sql;"), ["901_x.SQL", "902_y.sql"])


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
        self.assertEqual(self.sums(), {LOGICAL: self.digest})

    def test_matching_explicit_sum_is_named(self):
        self.assertEqual(self.sums(approved=[self.digest]), {LOGICAL: self.digest})

    def test_extra_explicit_sum_is_refused(self):
        with self.assertRaises(ms.SignatureError):
            self.sums(approved=[self.digest, "0" * 64])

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

    def test_additive_without_declaration_or_signature_is_refused(self):
        reason = self.refusal(ADDITIVE)
        self.assertIn(ms.CAUSE, reason)
        self.assertIn("missing declaration for this checksum", reason)

    def test_additive_with_signed_decision_passes(self):
        digest = hashlib.sha256(ADDITIVE.encode()).hexdigest()
        policy = dict(POLICY, declarations={PATH: {
            "checksum": digest, "lot": 11409}})
        finder = lambda lot: ([(42, "a", {LOGICAL: digest})], [])
        with mock.patch.object(sm, "decision_finder", return_value=finder):
            connection = mock.Mock()
            connection.query.return_value = [{"present": True}]
            self.repo.git("checkout", "-q", "-B", "lot", self.base)
            self.repo.put(PATH, ADDITIVE)
            self.repo.put(sm.POLICY_PATH, json.dumps(policy))
            head = self.repo.commit("lot")
            self.assertIsNone(ms.candidate_refusal(
                str(self.repo.path), self.base, head, self.project,
                connection=connection))

    def test_project_without_setting_keeps_behaviour(self):
        self.assertIsNone(self.refusal(DESTRUCTIVE,
                                       policy={"schema": "ameesh-staging-migrations/1"}))

    def test_unanswered_decision_is_refused(self):
        digest = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
        policy = dict(POLICY, declarations={PATH: {
            "checksum": digest, "lot": 11409, "decision": 42, "approval_option": "a"}})
        # #11421: the gate looks the decision up by sum; a pending one is excluded.
        finder = lambda lot: ([], [(42, "not answered (state pending)")])
        with mock.patch.object(sm, "decision_finder", return_value=finder):
            connection = mock.Mock()
            connection.query.return_value = [{"present": True}]
            self.repo.git("checkout", "-q", "-B", "lot", self.base)
            self.repo.put(PATH, DESTRUCTIVE)
            self.repo.put(sm.POLICY_PATH, json.dumps(policy))
            head = self.repo.commit("lot")
            reason = ms.candidate_refusal(str(self.repo.path), self.base, head,
                                          self.project, connection=connection)
        self.assertIn("no signed decision of the carrier lot", reason)
        self.assertIn("#42 not answered", reason)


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
        self.assertEqual(options["a"].get("approved_sha256"), {LOGICAL: self.digest})
        self.assertNotIn("approved_sha256", options["b"])

    def test_wrong_explicit_sum_is_not_deposited(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(approved_checksums=["1" * 64])

    def test_ambiguous_affirmative_option_is_not_deposited(self):
        with self.assertRaises(decisions.DecisionError):
            self.ask(recommend=None)


if __name__ == "__main__":
    unittest.main()


class RequestAtFreezeTest(PgTestCase):
    """B1 (ameesh-cx2): the signature is requested at freeze, with the sums."""

    def setUp(self):
        super().setUp()
        for name in ("orch", "dev1"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.lot = work.add(self.db, title="RT-11409 : demande au gel", assignee="dev1")
        work.move(self.db, self.lot["id"], "build")
        self.lot = work.get(self.db, self.lot["id"])
        self.repo = _Repo(self)
        self.repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        self.repo.commit("base")
        self.repo.git("checkout", "-q", "-b", "lot")
        self.repo.put(PATH, DESTRUCTIVE)
        self.sha = self.repo.commit("lot")
        self.digest = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
        project = types.SimpleNamespace(name=self.lot["app"], migrations="supabase/migrations",
                                        migrations_width=3, repo=str(self.repo.path),
                                        github="", target="main")
        patcher = mock.patch("ameesh.radar.settings_of",
                             return_value=types.SimpleNamespace(
                                 projects={self.lot["app"]: project}))
        patcher.start()
        self.addCleanup(patcher.stop)
        # The hook runs once the freeze milestone is written.
        frozen = mock.patch("ameesh.freeze_gate.frozen_head", side_effect=lambda db, i: self.sha)
        frozen.start()
        self.addCleanup(frozen.stop)

    def request(self):
        return ms.request_at_freeze(self.cfg, self.db, self.lot, self.sha,
                                    repo=str(self.repo.path), actor="dev1")

    def test_signature_requested_once_with_frozen_sum(self):
        view = self.request()
        options = {option["key"]: option for option in view["options"]}
        self.assertEqual(options["a"].get("approved_sha256"), {LOGICAL: self.digest})
        self.assertTrue(view["needs_signature"])
        self.assertIn(PATH, view["question"])
        self.assertIsNone(self.request())

    def test_signature_requested_for_additive_migration(self):
        digest = hashlib.sha256(ADDITIVE.encode()).hexdigest()
        policy = dict(POLICY, declarations={PATH: {
            "checksum": digest, "lot": int(self.lot["id"])}})
        self.repo.put(sm.POLICY_PATH, json.dumps(policy))
        self.repo.put(PATH, ADDITIVE)
        self.sha = self.repo.commit("additive")
        view = self.request()
        self.assertIsNotNone(view)
        options = {option["key"]: option for option in view["options"]}
        self.assertEqual(options["a"].get("approved_sha256"), {LOGICAL: digest})
        self.assertTrue(view["needs_signature"])
        self.assertIn(PATH, view["question"])

    def test_project_without_setting_requests_nothing(self):
        self.repo.put(sm.POLICY_PATH, json.dumps({"schema": "ameesh-staging-migrations/1"}))
        self.sha = self.repo.commit("policy off")
        self.assertIsNone(self.request())


class UnreadableTargetTest(unittest.TestCase):
    """B2 (ameesh-cx2): an unfrozen lot whose project cannot be read refuses."""

    def test_unreadable_target_refuses(self):
        item = {"id": 1, "app": "demo"}
        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""), \
                mock.patch.object(ms, "_target_repository", return_value=None):
            with self.assertRaises(ms.SignatureError):
                ms.ask_for_lot(None, None, item, "Autoriser 901_x.sql ?", ())

    def test_question_without_migration_needs_nothing(self):
        with mock.patch.object(ms, "_target_repository", side_effect=AssertionError):
            self.assertIsNone(ms.ask_for_lot(None, None, {"id": 1, "app": "demo"},
                                             "Autoriser la release ?", ()))

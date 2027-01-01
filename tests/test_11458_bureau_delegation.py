"""Owner decision #272525: bureau signs only declared routine decisions."""
import unittest
from unittest import mock

from ameesh import decisions, identity, mandates, programme, migration_signature
import hashlib


class BureauDelegationTest(unittest.TestCase):
    def setUp(self):
        self.signer = {"by": "delegated", "agent": "bureau", "delegation": "§10", "decision": 272525}
        self.text = "a — saisi par le bureau, délégation §10"
        self.view = {"id": 1, "category": "courante", "question": "Choix courant", "options": [], "created_ts": 1}

    def test_explicit_category_and_reserved_categories(self):
        item = {"id": 10, "app": "project"}
        view = {"lot": 10, "project": "project", "needs_signature": True}
        text = "a — saisi par le bureau, délégation §10, #272525"
        for category in ("prod", "depense", "publication", "donnees", "securite", "vie-privee", "unknown"):
            with self.subTest(category=category), self.assertRaisesRegex(decisions.DecisionError, "unrelated"):
                decisions.check_delegation(dict(view, category=category), self.signer, text, "key",
                                           db=object(), item=item, option="a")
        with self.assertRaises(decisions.DecisionError):
            decisions.check_delegation(view, self.signer, "a", "key", db=object(), item=item, option="a")

    def test_only_verified_frozen_migration_is_allowed(self):
        from ameesh import freeze_gate
        item = {"id": 10, "app": "project"}
        view = {"lot": 10, "project": "project", "needs_signature": True}
        text = "a — saisi par le bureau, délégation §10, #272525"
        with mock.patch.object(freeze_gate, "frozen_head", return_value="abc"), \
             mock.patch.object(migration_signature, "lot_repository", return_value="repo"), \
             mock.patch.object(migration_signature, "verify_delegable_request") as verify:
            decisions.check_delegation(view, self.signer, text, "key", cfg=None,
                                              db=object(), item=item, option="a")
            verify.assert_called_once_with(view, "repo", "abc", "a")
            for bad in (dict(view, project="other"), dict(view, category="prod"), dict(view, key_provenance=True),
                        dict(view, repair_plan={"key": "reserved"})):
                with self.subTest(view=bad), self.assertRaises(decisions.DecisionError):
                    decisions.check_delegation(bad, self.signer, text, "key", cfg=None,
                                                      db=object(), item=item, option="a")

    def test_requester_cannot_grant_delegation_with_category(self):
        # A free request may declare a category; that declaration is not an
        # independently authorized decision type (mesh-design #272577).
        with self.assertRaises(decisions.DecisionError):
            decisions.check_delegation(self.view, self.signer, self.text, "key")

    def test_requester_and_executor_cannot_sign_own_work(self):
        agent = "delegated-agent"
        decisions.check_delegation_conflict({"requester": "other"}, agent, {"assignee": "another"})
        for requester, item in ((agent, {"assignee": "other"}),
                                ("other", {"assignee": agent}),
                                ("", {"assignee": "other"}), ("other", None)):
            with self.subTest(requester=requester, item=item), self.assertRaises(decisions.DecisionError):
                decisions.check_delegation_conflict({"requester": requester}, agent, item)

    def test_only_bound_bureau(self):
        for name in ("other-agent", ""):
            with self.subTest(name=name), mock.patch.object(identity, "require_bound", return_value=identity.Binding(name=name, source="runner", runner_id="runner", epoch=1, ok=True)), \
                 mock.patch.object(decisions, "delegated_signer_policy", return_value=("bureau", 272525)):
                with self.assertRaises(decisions.DecisionError):
                    decisions.delegated_answerer(None, None)
        with mock.patch.object(identity, "require_bound", return_value=identity.Binding(name="bureau", source="runner", runner_id="runner", epoch=1, ok=True)), mock.patch.object(decisions, "avatar_human", return_value="human:owner"), \
             mock.patch.object(decisions, "delegated_signer_policy", return_value=("bureau", 272525)):
            who, signer = decisions.delegated_answerer(None, None)
            self.assertEqual(who.human, "human:owner")
            self.assertEqual(signer, self.signer)

    def test_signer_policy_is_required_and_unambiguous(self):
        from ameesh import canon
        def entry(value):
            return mock.Mock(readable=True, federation={"extensions": {"ameesh": {"delegated_decision_signer": value}}})
        with mock.patch.object(canon, "load_configured", return_value=[entry({"role": "other", "decision": 42})]):
            self.assertEqual(decisions.delegated_signer_policy(None), ("other", 42))
        for entries in ([], [mock.Mock(readable=False)], [entry({"role": "", "decision": 42})],
                        [entry({"role": "other", "decision": True})],
                        [entry({"role": "other", "decision": 42})] * 2):
            with self.subTest(entries=entries), mock.patch.object(canon, "load_configured", return_value=entries), \
                 self.assertRaises(decisions.DecisionError):
                decisions.delegated_signer_policy(None)

    def test_delegation_requires_live_runner_lease(self):
        for binding in (identity.Binding(name="bureau", source="session", ok=True),
                        identity.Binding(name="bureau", source="explicit", ok=True),
                        identity.Binding(name="bureau", source="runner", runner_id="runner", epoch=1, ok=False),
                        identity.Binding(name="bureau", source="runner", ok=True)):
            with self.subTest(binding=binding), mock.patch.object(identity, "require_bound", return_value=binding), \
                 self.assertRaises(decisions.DecisionError):
                decisions.delegated_answerer(None, None)

    def test_self_declared_bureau_is_not_bound(self):
        binding = identity.Binding(name="bureau", source="explicit", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding):
            with self.assertRaises(decisions.DecisionError):
                decisions.delegated_answerer(None, None)

    def test_delegation_uses_owner_document(self):
        delegated = decisions.answer_document(self.view, self.text, "a", "human:owner", self.signer)
        owner = decisions.answer_document(self.view, self.text, "a", "human:owner", None)
        self.assertEqual(delegated, owner)
        self.assertNotIn("category", delegated["request"])
        self.assertNotIn("signer", delegated)
        self.assertEqual(programme.check_category("courante"), "courante")


class DelegableMigrationTest(unittest.TestCase):
    def test_request_reads_frozen_git_tree(self):
        import json
        from .test_11409_migration_signature import _Repo
        repo = _Repo(self)
        path = "supabase/migrations/901_add.sql"
        restore = "supabase/rollback/901_restore.sql"
        data = "CREATE TABLE public.fresh (id int);\n"
        digest = hashlib.sha256(data.encode()).hexdigest()
        repo.put(path, data)
        repo.put(restore, "DROP TABLE public.fresh;\n")
        repo.put(migration_signature.staging_migrations.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1", "sign_at_freeze": True,
            "declarations": {path: {"checksum": digest, "lot": 10, "rejects_previous_writes": False,
                                    "restore": restore}}}))
        sha = repo.commit()
        sums = migration_signature.logical_sums({path: digest})
        options = decisions.parse_options(["a=Staging application granted for these exact sums",
                                           "b=Refused: the lot does not enter the integration branch"])
        decisions.bind_approved_checksums(options, sums, recommend="a")
        view = {"lot": 10, "question": migration_signature.QUESTION % {
            "lot": 10, "sha": sha[:12], "files": path}, "options": options, "recommend": "a"}
        repo.put(path, "DROP TABLE public.fresh;\n")
        migration_signature.verify_delegable_request(view, str(repo.path), sha, "a")
        altered_sha = repo.commit("changed")
        with self.assertRaises(migration_signature.SignatureError):
            migration_signature.verify_delegable_request(view, str(repo.path), altered_sha, "a")

    def test_new_replaced_function_uses_frozen_history(self):
        import json
        from .test_11409_migration_signature import _Repo
        repo = _Repo(self)
        path = "supabase/migrations/901_new_function.sql"
        restore = "supabase/rollback/901_restore.sql"
        sql = "CREATE OR REPLACE FUNCTION public.fresh() RETURNS integer LANGUAGE sql AS $$ SELECT 1 $$;\n"
        digest = hashlib.sha256(sql.encode()).hexdigest()
        repo.put(path, sql)
        repo.put(restore, "DROP FUNCTION public.fresh();\n")
        repo.put(migration_signature.staging_migrations.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1",
            "declarations": {path: {"checksum": digest, "lot": 10, "restore": restore}}}))
        sha = repo.commit()
        self.assertTrue(migration_signature.delegable_additive_sums(str(repo.path), sha, [path]))

    def test_request_must_bind_exact_frozen_migrations_and_choices(self):
        path, sha, digest = "migrations/123_add.sql", "a" * 40, "b" * 64
        sums = {"123_add": digest}
        options = decisions.parse_options(["a=Staging application granted for these exact sums",
                                           "b=Refused: the lot does not enter the integration branch"])
        decisions.bind_approved_checksums(options, sums, recommend="a")
        view = {"lot": 10, "question": migration_signature.QUESTION % {
            "lot": 10, "sha": sha[:12], "files": path}, "options": options, "recommend": "a"}
        with mock.patch.object(migration_signature, "enabled", return_value=True), \
             mock.patch.object(migration_signature, "_tree"), \
             mock.patch.object(migration_signature, "frozen_sums", return_value={path: digest}), \
             mock.patch.object(migration_signature, "delegable_additive_sums", return_value=sums):
            migration_signature.verify_delegable_request(view, "repo", sha, "a")
            for altered, option in ((dict(view, question=view["question"] + " extra"), "a"),
                                    (dict(view, options=options[:1]), "a"),
                                    (dict(view, recommend="b"), "a"), (view, "b")):
                with self.subTest(altered=altered, option=option), \
                     self.assertRaises(migration_signature.SignatureError):
                    migration_signature.verify_delegable_request(altered, "repo", sha, option)

    def test_unreadable_frozen_policy_is_refused(self):
        tree = mock.Mock()
        tree.policy.side_effect = migration_signature.staging_migrations.Refused("bad declaration")
        with mock.patch.object(migration_signature, "_tree", return_value=tree), \
             self.assertRaises(migration_signature.SignatureError):
            migration_signature.delegable_additive_sums("repo", "sha", ["migrations/123_add.sql"])

    def test_requires_frozen_additive_file_checksum_and_restore(self):
        path = "migrations/123_add.sql"
        data = b"CREATE TABLE sample (id integer);"
        declaration = {"checksum": hashlib.sha256(data).hexdigest(), "lot": 10,
                       "rejects_previous_writes": False, "restore": "migrations/123_restore.sql"}
        tree = mock.Mock()
        tree.policy.return_value = dict(migration_signature.staging_migrations.load_policy(),
                                        declarations={path: declaration})
        tree.read.side_effect = lambda name: {path: data, "migrations/123_restore.sql": b"DROP TABLE sample;"}[name]
        with mock.patch.object(migration_signature, "_tree", return_value=tree):
            self.assertTrue(migration_signature.delegable_additive_sums("repo", "sha", [path]))
            del declaration["rejects_previous_writes"]
            self.assertTrue(migration_signature.delegable_additive_sums("repo", "sha", [path]))
            declaration["rejects_previous_writes"] = False
            for change in ({"lot": 0}, {"checksum": "wrong"}, {"rejects_previous_writes": True},
                           {"rejects_previous_writes": None}, {"restore": "../123_restore.sql"}):
                with self.subTest(change=change), mock.patch.dict(declaration, change), \
                     self.assertRaises(migration_signature.SignatureError):
                    migration_signature.delegable_additive_sums("repo", "sha", [path])
            destructive = b"DROP TABLE sample;"
            tree.read.side_effect = lambda name: {path: destructive, "migrations/123_restore.sql": b"SELECT 1;"}[name]
            declaration["checksum"] = hashlib.sha256(destructive).hexdigest()
            with self.assertRaises(migration_signature.SignatureError):
                migration_signature.delegable_additive_sums("repo", "sha", [path])

from .test_l124_decisions import ALICE, _Base
from ameesh import authority, signing
import os


class AncestorIdentityTest(unittest.TestCase):
    def test_unreadable_ancestor_does_not_hide_runner(self):
        def environ(pid):
            if pid == 102:
                raise decisions.platform.NotAvailable("process environment", "denied")
            return {"AMEESH_RUNNER_ID": "runner-1"} if pid == 103 else {}

        self.assertIn("process 103: agent ? run by runner-1",
                      decisions.agent_in_ancestry(chain=[101, 102, 103], environ_of=environ) or "")


class BureauSignedIntegrationTest(_Base):
    def setUp(self):
        super().setUp()
        self.private, public, _ = signing.write_keypair(os.path.join(self.tmp, "keys"), "alice")
        authority.register_human_key(self.db, ALICE, signing.read_public(public), role="owner")

    def test_routine_decision_is_signed_and_tamper_evident(self):
        view = self.ask(category="courante", needs_signature=True)
        signer = {"by": "delegated", "agent": "bureau", "delegation": "§10", "decision": 272525}
        who = decisions.Answerer("human:alice", "cli")
        # #11711 : sans mandat inscrit, le canon seul vaut (ses familles)
        with mock.patch.object(decisions, "delegated_answerer", return_value=(who, signer)), \
             mock.patch.object(decisions, "check_delegation"), \
             mock.patch.object(mandates, "canon_families", return_value=mandates.DEFAULT_FAMILIES):
            result = self.answer(view["id"], "a — saisi par le bureau, délégation §10, #272525", key_path=self.private, signer=signer)
        signed = result["decision"]
        guard = self.db.query("SELECT pg_get_functiondef('ameesh_decision_answer_guard()'::regprocedure) AS body")
        self.assertNotIn("delegated", guard[0]["body"])
        self.assertEqual(signed["answer"]["signer"], {"by": "owner"})
        self.assertTrue(decisions.verify_proof(self.db, signed)[0])
        from ameesh import reserved_gestures
        import time
        journal = reserved_gestures.journal(self.db, since_ts=0, until_ts=time.time() + 1)
        entry = next(g for g in journal["gestures"] if g.get("decision") == view["id"])
        self.assertEqual((entry["signed_by"], entry["agent"], entry["delegation"],
                          entry["delegation_decision"]), ("delegated", "bureau", "§10", 272525))
        self.assertFalse(any(s.get("approval_id") == entry["approval_id"] for s in journal["signals"]))
        with self.assertRaisesRegex(decisions.DecisionError, "closed decision"):
            self.answer(view["id"], "a — saisi par le bureau, délégation §10, #272525", key_path=self.private, signer=signer)
        self.assertTrue(decisions.verify_proof(self.db, dict(signed, category="prod"))[0])
        notices = self.db.query("SELECT payload FROM agent_mailbox WHERE recipient = %s "
                                "AND sender = %s AND kind = 'notify'", (ALICE, "bureau"))
        self.assertTrue(any(row["payload"].get("info") is True for row in notices))

    def test_owner_signature_remains_valid(self):
        view = self.ask(needs_signature=True)
        result = self.answer(view["id"], "a", key_path=self.private)
        self.assertTrue(decisions.verify_proof(self.db, result["decision"])[0])

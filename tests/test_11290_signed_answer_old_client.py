# SPDX-License-Identifier: AGPL-3.0-only
"""#11290 : une réponse signée par un client antérieur à #10946 (document sans
`request.checksum_fields`) ne doit plus être enregistrée pour une demande qui
porte des champs de somme ; la décision reste en attente."""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from ameesh import authority, decisions, registry, signing, storage, work

from .support import PgTestCase

ALICE = "human:alice"
SHA = "1fd8bf897cb63301b9edc269c982dfcebc1fa17b85df10c7c8ff58156e19165f"
_IDENTITY = ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID",
             "AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH", "AMEESH_CHAT", "AMEESH_CHAT_PID")


def legacy_digest(view, text="a", option="a"):
    """Empreinte du document d'un client d'avant #10946 (sans checksum_fields)."""
    document = decisions.answer_document(view, text, option, ALICE)
    document["request"].pop("checksum_fields")
    return authority.hash_artifact(json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


class SignedAnswerOldClientTest(PgTestCase):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k not in _IDENTITY}
        env["USER"] = "alice"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("orch", "dev1"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'orch'",
                        (ALICE,))
        self.lot = work.add(self.db, title="RT-11290 : réponse signée ancien client",
                            assignee="dev1")
        work.move(self.db, self.lot["id"], "build")
        registry.upsert(self.db, "alice", harness="other", host=self.cfg.host)
        private, public, _fp = signing.write_keypair(
            os.path.join(self.tmp, "cles-alice"), "alice")
        authority.register_key(self.db, "alice", signing.read_public(public), role="owner")
        self.private = private

    def ask(self, **kw):
        kw.setdefault("requester", "orch")
        kw.setdefault("question", "Autoriser la migration ?")
        kw.setdefault("options", ["a=oui", "b=non"])
        kw.setdefault("recommend", "a")
        kw.setdefault("approved_checksums", [SHA])
        kw.setdefault("needs_signature", True)
        kw.setdefault("lot", str(self.lot["id"]))
        return decisions.ask(self.cfg, self.db, **kw)

    def events(self):
        return [e["note"] for e in work.events(self.db, self.lot["id"])]

    def test_signed_answer_on_legacy_document_is_refused(self):
        view = self.ask()
        digest = legacy_digest(view)
        self.assertNotEqual(digest, decisions.answer_digest(view, "a", "a", ALICE))
        authority.create_approval(
            self.db, signing.read_private(self.private), approver="alice",
            action=decisions.APPROVAL_ACTION, artifact_kind=decisions.APPROVAL_KIND,
            artifact_hash=digest)
        approval = self.db.query(
            "SELECT id FROM mesh_approvals ORDER BY id DESC LIMIT 1")[0]
        with self.assertRaises(decisions.DecisionError) as ctx:
            decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                             channel="cli", signed=True)
        self.assertIn("2.43.29", str(ctx.exception))
        current = decisions.get(self.db, view["id"])
        self.assertEqual(current["state"], "pending")
        self.assertIsNone(current["answer"])
        self.assertFalse(any("answered" in note for note in self.events()))
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "waiting_human")
        row = self.db.query("SELECT consumed_by FROM mesh_approvals WHERE id = %s",
                            (approval["id"],))[0]
        self.assertIsNone(row["consumed_by"])
        self.assertEqual(self.db.query(
            "SELECT id FROM agent_mailbox WHERE kind = 'reply'"), [])

    def test_storage_close_refuses_signed_record_with_legacy_digest(self):
        """Le dépôt direct d'un enregistrement d'ancien client est refusé."""
        view = self.ask()
        digest = legacy_digest(view)
        record = {"state": "answered", "answer": {
            "by": ALICE, "channel": "signed", "text": "a", "option": "a",
            "option_label": "oui", "ts": round(time.time(), 3),
            "host": self.cfg.host, "signer": {"by": "owner"},
            "proof": {"approval_id": 1, "approver": "alice", "digest": digest,
                      "signature_key": "e" * 64, "signed_by": "owner"}}}
        with self.assertRaises(decisions.DecisionError) as ctx:
            storage.of(self.db).decisions.close(
                view["id"], status="answered", record=record)
        self.assertIn("2.43.29", str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        self.assertFalse(any("answered" in note for note in self.events()))

    def test_storage_close_refuses_tampered_digest_on_checksum_request(self):
        view = self.ask()
        record = {"state": "answered", "answer": {
            "by": ALICE, "channel": "signed", "text": "a", "option": "a",
            "ts": round(time.time(), 3), "host": self.cfg.host,
            "signer": {"by": "owner"},
            "proof": {"approval_id": 1, "approver": "alice", "digest": "0" * 64,
                      "signature_key": "e" * 64, "signed_by": "owner"}}}
        with self.assertRaises(decisions.DecisionError) as ctx:
            storage.of(self.db).decisions.close(
                view["id"], status="answered", record=record)
        self.assertIn("2.43.29", str(ctx.exception))
        self.assertIn("does not match the recorded answer", str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        self.assertFalse(any("answered" in note for note in self.events()))

    def test_storage_close_refuses_tampered_digest_without_checksums(self):
        view = self.ask(approved_checksums=())
        record = {"state": "answered", "answer": {
            "by": ALICE, "channel": "signed", "text": "a", "option": "a",
            "ts": round(time.time(), 3), "host": self.cfg.host,
            "signer": {"by": "owner"},
            "proof": {"approval_id": 1, "approver": "alice", "digest": "0" * 64,
                      "signature_key": "e" * 64, "signed_by": "owner"}}}
        with self.assertRaises(decisions.DecisionError) as ctx:
            storage.of(self.db).decisions.close(
                view["id"], status="answered", record=record)
        self.assertIn("does not match the recorded answer", str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_current_signed_answer_with_checksums_still_records(self):
        view = self.ask()
        out = decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                               channel="cli", key_path=self.private)
        answer = out["decision"]["answer"]
        self.assertEqual(answer["channel"], "signed")
        self.assertEqual(answer["proof"]["digest"],
                         decisions.answer_digest(view, "a", "a", ALICE))
        self.assertTrue(decisions.verify_proof(self.db, out["decision"])[0])

    def test_signed_answer_without_checksum_fields_is_unchanged(self):
        view = self.ask(approved_checksums=())
        digest = decisions.answer_digest(view, "a", "a", ALICE)
        authority.create_approval(
            self.db, signing.read_private(self.private), approver="alice",
            action=decisions.APPROVAL_ACTION, artifact_kind=decisions.APPROVAL_KIND,
            artifact_hash=digest)
        out = decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                               channel="cli", signed=True)
        self.assertEqual(out["decision"]["state"], "answered")
        self.assertTrue(decisions.verify_proof(self.db, out["decision"])[0])


if __name__ == "__main__":
    unittest.main()

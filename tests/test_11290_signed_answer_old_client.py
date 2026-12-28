# SPDX-License-Identifier: AGPL-3.0-only
"""#11290 : une réponse signée par un client antérieur à #10946 (document sans
`request.checksum_fields`) ne doit plus être enregistrée pour une demande qui
porte des champs de somme ; la décision reste en attente."""
from __future__ import annotations

import dataclasses
import json
import os
import time
import unittest
from unittest import mock

from ameesh import authority, decisions, registry, signing, storage, version, work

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
        registry.upsert(self.db, "bureau", harness="other", host=self.cfg.host)
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'bureau'",
                        (ALICE,))
        self.cfg = dataclasses.replace(
            self.cfg, release={"projects": {"ameesh": {"report": "bureau"}}})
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

    def signed_record(self, view, digest, *, extra=None, client_version=None):
        answer = {
            "by": ALICE, "channel": "signed", "text": "a", "option": "a",
            "option_label": "oui", "ts": round(time.time(), 3),
            "host": self.cfg.host, "signer": {"by": "owner"},
            "proof": {"approval_id": 1, "approver": "alice", "digest": digest,
                      "signature_key": "e" * 64, "signed_by": "owner"}}
        answer.update(extra or {})
        if client_version is not None:
            answer["client_version"] = client_version
        return {"state": "answered", "answer": answer}

    def raw_close(self, decision_id, record):
        """Écriture directe d'un ancien client, sans le contrôle Python local."""
        self.db.execute(
            "UPDATE agent_mailbox SET status = 'answered', delivered_at = now(),"
            " payload = jsonb_set(payload, '{decision}',"
            " (payload->'decision') || %s::jsonb) WHERE id = %s",
            (json.dumps(record), int(decision_id)))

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
        self.assertEqual(answer["client_version"], version())
        self.assertEqual(answer["proof"]["digest"],
                         decisions.answer_digest(view, "a", "a", ALICE))
        self.assertTrue(decisions.verify_proof(self.db, out["decision"])[0])

    def test_storage_close_refuses_pending_view_digest_with_checksum_answer(self):
        """Un digest calculé sur la vue pending omet `answer.approved_checksums`
        alors que `verify_proof` le recalcule sur la vue enregistrée."""
        view = self.ask()
        record = self.signed_record(
            view, "0" * 64, extra={"approved_checksums": [SHA]},
            client_version=version())
        final_view = dict(view, state="answered", answer=record["answer"])
        pending_digest = decisions.answer_digest(view, "a", "a", ALICE)
        final_digest = decisions.answer_digest(final_view, "a", "a", ALICE)
        self.assertNotEqual(pending_digest, final_digest)
        record["answer"]["proof"]["digest"] = pending_digest
        with self.assertRaises(decisions.DecisionError) as ctx:
            storage.of(self.db).decisions.close(
                view["id"], status="answered", record=record)
        self.assertIn("does not match the recorded answer", str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_storage_close_accepts_final_view_digest_with_checksum_answer(self):
        """Le cas réciproque : un digest valide pour la réponse complète,
        champs de somme de `answer` inclus, est accepté et reste vérifiable."""
        view = self.ask()
        record = self.signed_record(
            view, "0" * 64, extra={"approved_checksums": [SHA]},
            client_version=version())
        final_view = dict(view, state="answered", answer=record["answer"])
        final_digest = decisions.answer_digest(final_view, "a", "a", ALICE)
        self.assertNotEqual(final_digest,
                            decisions.answer_digest(view, "a", "a", ALICE))
        authority.create_approval(
            self.db, signing.read_private(self.private), approver="alice",
            action=decisions.APPROVAL_ACTION, artifact_kind=decisions.APPROVAL_KIND,
            artifact_hash=final_digest)
        approval, verdict = authority.find_approval(
            self.db, decisions.APPROVAL_ACTION, final_digest,
            consume_by="decision:%d" % view["id"])
        self.assertTrue(verdict.ok)
        record["answer"]["proof"].update({
            "approval_id": approval["id"], "approver": "alice",
            "signature_key": approval["signature_key"], "digest": final_digest})
        closed = storage.of(self.db).decisions.close(
            view["id"], status="answered", record=record)
        self.assertIsNotNone(closed)
        stored = decisions.get(self.db, view["id"])
        self.assertEqual(stored["state"], "answered")
        ok, detail = decisions.verify_proof(self.db, stored)
        self.assertTrue(ok, detail)

    def sweep_mails(self, recipient=None):
        rows = self.db.query(
            "SELECT id, sender, recipient, body, payload, kind FROM agent_mailbox"
            " WHERE sender = 'ameesh' ORDER BY id")
        if recipient is not None:
            rows = [r for r in rows if r["recipient"] == recipient]
        return rows

    def test_old_client_direct_close_is_reopened_and_alerted_by_sweep(self):
        """Le client 2.29.5 écrit directement en base : le balayage serveur
        constate la preuve invalide, rouvre la demande en attente et alerte
        le demandeur et le bureau."""
        view = self.ask()
        record = self.signed_record(view, legacy_digest(view))
        self.raw_close(view["id"], record)
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")
        reopened = decisions.sweep_signed_answers(self.cfg, self.db)
        self.assertEqual([r["id"] for r in reopened], [view["id"]])
        self.assertEqual(reopened[0]["outcome"], "reopened")
        current = decisions.get(self.db, view["id"])
        self.assertEqual(current["state"], "pending")
        self.assertIsNone(current["answer"])
        self.assertIsNone(current["closed_ts"])
        row = self.db.query(
            "SELECT status, delivered_at, payload, meta FROM agent_mailbox WHERE id = %s",
            (view["id"],))[0]
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["delivered_at"])
        self.assertNotIn("answer", row["payload"]["decision"])
        self.assertNotIn("state", row["payload"]["decision"])
        self.assertIn("proof_sweep", row["meta"])
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "waiting_human")
        notes = self.events()
        self.assertTrue(any("reopened pending" in n and "2.43.29" in n for n in notes), notes)
        mails = self.sweep_mails()
        recipients = [m["recipient"] for m in mails]
        self.assertIn("orch", recipients)
        self.assertIn("bureau", recipients)
        for mail in mails:
            self.assertEqual(mail["kind"], "event")
            self.assertIn("2.43.29", mail["body"])
            self.assertIn("pending again", mail["body"])
            self.assertIn("#11290", mail["body"])
            self.assertEqual(
                mail["payload"]["decision_proof_reopened"]["decision"], view["id"])
        self.assertEqual(decisions.sweep_signed_answers(self.cfg, self.db), [])
        self.assertEqual(len(self.sweep_mails()), len(mails))

    def test_old_client_version_marker_below_minimum_is_reopened_by_sweep(self):
        view = self.ask()
        record = self.signed_record(
            view, legacy_digest(view), client_version="2.29.5")
        self.raw_close(view["id"], record)
        reopened = decisions.sweep_signed_answers(self.cfg, self.db)
        self.assertEqual([r["id"] for r in reopened], [view["id"]])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        body = self.sweep_mails("orch")[-1]["body"]
        self.assertIn("2.29.5", body)

    def test_fresh_valid_signed_answer_is_kept_and_checked_once(self):
        view = self.ask()
        out = decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                               channel="cli", key_path=self.private)
        self.assertEqual(decisions.sweep_signed_answers(self.cfg, self.db), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")
        rows = self.db.query(
            "SELECT digest FROM decision_proof_checks WHERE decision_id = %s",
            (view["id"],))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["digest"], out["decision"]["answer"]["proof"]["digest"])
        self.assertEqual(decisions.sweep_signed_answers(self.cfg, self.db), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")

    def test_historical_invalid_answer_before_migration_is_not_reopened(self):
        view = self.ask()
        self.raw_close(view["id"], self.signed_record(view, legacy_digest(view)))
        self.addCleanup(
            self.db.execute,
            "UPDATE decision_proof_sweep SET since = now() WHERE id = 1")
        self.db.execute(
            "UPDATE decision_proof_sweep SET since = now() + interval '1 hour' WHERE id = 1")
        self.assertEqual(decisions.sweep_signed_answers(self.cfg, self.db), [])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")

    def test_validation_deadlines_sweep_also_reopens_old_client_answers(self):
        from ameesh import validation_deadlines
        view = self.ask()
        self.raw_close(view["id"], self.signed_record(view, legacy_digest(view)))
        validation_deadlines.sweep(self.cfg, self.db)
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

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

# SPDX-License-Identifier: AGPL-3.0-only
"""#11667 (cadrage #11664, A3) : ameesh accepte et vérifie la réponse à une
décision signée sur le téléphone par la clé d'appareil (reçu kind decision),
relevée chiffrée chez Nexlink."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
import unittest
import uuid
from unittest import mock

from ameesh import (decision_device as dd, decisions, jcs, p256, receipts, storage)
from ameesh.modules.nexlink import alerts, decision_answers as da, decision_feed

from .support import apply_authenticators
from .test_l124_decisions import ALICE, _Base
from .webauthn_soft import SoftDevice, SoftEd25519, b64u, make_receipt, es256_sign

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
VECTORS = os.path.join(FIXTURES, "decision-answer-vectors.json")
RECEIPT_VECTORS = os.path.join(FIXTURES, "decision-receipt-vectors.json")
RESULT_VECTORS = os.path.join(FIXTURES, "mesh-answer-result-vectors.json")


def decision_request(view: dict, text: str, option, human: str = ALICE, *,
                     iat: int | None = None, ttl: int = 840, nonce: str | None = None,
                     digest_view: dict | None = None) -> dict:
    """La requête que l'application construit depuis ce qu'elle affiche."""
    now = int(time.time()) if iat is None else iat
    digest = "sha256:" + decisions.answer_digest(digest_view or view, text, option, human)
    return {"v": 1, "approver": human, "decision": "approve",
            "decision_id": int(view["id"]), "digest": digest, "option": option,
            "requested_by": decisions.requested_by(view), "summary_digest": digest,
            "nonce": nonce or b64u(os.urandom(32)), "iat": now - 60, "exp": now - 60 + ttl}


def _member(entry: dict) -> dict:
    return {"title": "alice", "canon_ref": "members/alice.md@%s" % ("c" * 40),
            "authenticators": [entry]}


class _Device(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE authenticators RESTART IDENTITY CASCADE")
        self.device = SoftDevice()
        self.enroll(self.device)

    def enroll(self, device, operations=(dd.OPERATION,)):
        entry = device.entry()
        if operations:
            entry["operations"] = list(operations)
            entry["enrollment_decision"] = 4242
        with mock.patch.object(dd, "enrollment_refusal", return_value=None):
            result = apply_authenticators(self.db, [_member(entry)])
        self.assertEqual(result["errors"], [])

    def pending(self, **kw):
        kw.setdefault("needs_signature", True)
        return self.ask(**kw)

    def device_answer(self, view, text, option, **kw):
        device = kw.pop("device", self.device)
        receipt = device.receipt(decision_request(view, text, option, **kw))
        return decisions.answer(self.cfg, self.db, view["id"], text, human=ALICE,
                                channel="signed", receipt=receipt), receipt

    def refused(self, code, view, text, option, **kw):
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            self.device_answer(view, text, option, **kw)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        return ctx.exception


class DeviceAnswerTest(_Device):
    def test_valid_receipt_is_applied_and_journaled(self):
        view = self.pending()
        result, receipt = self.device_answer(view, "a", "a")
        answered = result["decision"]
        self.assertEqual(answered["state"], "answered")
        answer = answered["answer"]
        fp = "sha256:" + dd.fingerprint(self.device.public_key())
        self.assertEqual(answer["signer"], {"by": "device", "fingerprint": fp,
                                            "credential_id": self.device.credential_id})
        self.assertEqual(answer["proof"]["signed_by"], "device")
        self.assertEqual(answer["channel"], "signed")
        ok, why = decisions.verify_proof(self.db, answered)
        self.assertTrue(ok, why)
        nonce = storage.of(self.db).nonces.state(ALICE, receipt["request"]["nonce"])
        self.assertEqual(nonce["consumed_by"], "decision:%d" % view["id"])
        lines = "\n".join(decisions.format_view(answered))
        self.assertIn("signed_by: device, key %s" % fp, lines)
        # preuve d'appareil : jamais une autorité « live » (dépense, exception)
        self.assertFalse(decisions.verify_proof(self.db, answered, live=True)[0])

    def test_answer_mail_says_device_not_owner_key(self):
        """Revue mty-amh-docs-01 #275580 : le courrier au demandeur."""
        view = self.pending()
        result, _ = self.device_answer(view, "a", "a")
        text = decisions.answer_text(result["decision"])
        fp = "sha256:" + dd.fingerprint(self.device.public_key())
        self.assertIn("SIGNED on the device of %s, key %s (%s)"
                      % (ALICE, fp, self.device.credential_id), text)
        self.assertNotIn("owner key", text)
        self.assertNotIn("approval #", text)
        mail = storage.of(self.db).decisions.reply_for(view["id"])
        self.assertIsNotNone(mail)
        self.assertIn("SIGNED on the device", mail.get("body") or "")

    def test_free_answer_is_signed_with_a_null_option(self):
        view = self.pending()
        result, _ = self.device_answer(view, "ni l'un ni l'autre : lundi", None)
        self.assertIsNone(result["decision"]["answer"]["option"])
        self.assertTrue(decisions.verify_proof(self.db, result["decision"])[0])

    def test_modified_view_text_or_option_is_refused(self):
        view = self.pending()
        changed = dict(view, question="Fusionner la branche APRÈS la démo ?")
        self.refused(receipts.DIGEST_MISMATCH, view, "a", "a", digest_view=changed)
        options = dict(view, options=[dict(o) for o in view["options"]][:1])
        self.refused(receipts.DIGEST_MISMATCH, view, "a", "a", digest_view=options)
        # option changée : le reçu dit b, le texte a
        receipt = self.device.receipt(decision_request(view, "b", "b"))
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                             channel="signed", receipt=receipt)
        self.assertIn(ctx.exception.code, (receipts.DIGEST_MISMATCH,
                                           receipts.DECISION_MISMATCH))
        # texte libre changé après signature
        receipt = self.device.receipt(decision_request(view, "lundi", None))
        with self.assertRaises(decisions.DeviceAnswerRefused):
            decisions.answer(self.cfg, self.db, view["id"], "mardi", human=ALICE,
                             channel="signed", receipt=receipt)

    def test_view_modified_after_the_answer_invalidates_the_proof(self):
        view = self.pending()
        result, _ = self.device_answer(view, "a", "a")
        forged = dict(result["decision"], question="Autre question")
        self.assertFalse(decisions.verify_proof(self.db, forged)[0])

    def test_replayed_nonce_is_refused(self):
        first, second = self.pending(), self.pending()
        _result, receipt = self.device_answer(first, "a", "a")
        self.refused(receipts.REPLAY, second, "a", "a", nonce=receipt["request"]["nonce"])

    def test_expired_or_too_long_receipt_is_refused(self):
        view = self.pending()
        self.refused(receipts.EXPIRED, view, "a", "a", iat=int(time.time()) - 2000)
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            self.device_answer(view, "a", "a", ttl=901)
        self.assertEqual(ctx.exception.code, receipts.FORMAT)

    def test_revoked_or_unnamed_device_is_refused(self):
        view = self.pending()
        plain = SoftDevice()
        self.enroll(plain, operations=())
        self.refused(receipts.OPERATION, view, "a", "a", device=plain)
        dd.revoke(self.db, dd.fingerprint(self.device.public_key()), by=ALICE)
        self.refused(receipts.REVOKED, view, "a", "a")

    def test_revocation_after_the_answer_invalidates_the_proof(self):
        view = self.pending()
        result, _ = self.device_answer(view, "a", "a")
        dd.revoke(self.db, dd.fingerprint(self.device.public_key()), by=ALICE)
        self.assertFalse(decisions.verify_proof(self.db, result["decision"])[0])

    def test_already_answered_withdrawn_or_overdue_is_refused(self):
        view = self.pending()
        self.device_answer(view, "a", "a")
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            self.device_answer(view, "a", "a")
        self.assertEqual(ctx.exception.code, "closed")
        self.assertIn("already answered", str(ctx.exception))
        other = self.pending()
        decisions.withdraw(self.cfg, self.db, other["id"], requester="orch")
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            self.device_answer(other, "a", "a")
        self.assertIn("withdrawn", str(ctx.exception))
        late = self.pending()
        self.db.execute(
            "UPDATE agent_mailbox SET payload = jsonb_set(payload, '{decision,due_ts}', "
            "to_jsonb(%s::float)) WHERE id = %s", (time.time() - 10, late["id"]))
        self.refused("overdue", decisions.get(self.db, late["id"]), "a", "a")

    def _after_early_check(self, change):
        """Passe le contrôle précoce, puis `change()` avant la transaction :
        la fenêtre que la revue ameesh-cx2 (#275495) a relevée."""
        original, calls = decisions._device_gate, []

        def gate(db, view):
            calls.append(view["id"])
            original(db, view)
            if len(calls) == 1:
                change()
        return mock.patch.object(decisions, "_device_gate", side_effect=gate), calls

    def test_deadline_crossed_before_the_transaction_is_refused(self):
        view = self.pending()

        def expire():
            self.db.execute(
                "UPDATE agent_mailbox SET payload = jsonb_set(payload, '{decision,due_ts}',"
                " to_jsonb(%s::float)) WHERE id = %s", (time.time() - 1, view["id"]))
        patch, calls = self._after_early_check(expire)
        receipt = self.device.receipt(decision_request(view, "a", "a"))
        with patch, self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                             channel="signed", receipt=receipt)
        self.assertEqual(ctx.exception.code, "overdue")
        self.assertEqual(len(calls), 2)        # recontrôlé sous verrou
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        self.assertIsNone(storage.of(self.db).nonces.state(
            ALICE, receipt["request"]["nonce"]))   # rien n'est consommé

    def test_withdrawn_or_answered_meanwhile_is_refused_without_consuming(self):
        for name in ("withdraw", "answer"):
            with self.subTest(name):
                view = self.pending()

                def concurrent(view=view, name=name):
                    if name == "withdraw":
                        decisions.withdraw(self.cfg, self.db, view["id"], requester="orch")
                    else:
                        self.device_answer(view, "b", "b")
                patch, calls = self._after_early_check(concurrent)
                receipt = self.device.receipt(decision_request(view, "a", "a"))
                with patch, self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
                    decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                                     channel="signed", receipt=receipt)
                self.assertEqual(ctx.exception.code, "closed")
                self.assertIsNone(storage.of(self.db).nonces.state(
                    ALICE, receipt["request"]["nonce"]))
                latest = decisions.get(self.db, view["id"])
                self.assertNotEqual((latest.get("answer") or {}).get("option"), "a")

    def test_malformed_production_declaration_is_refused_not_raised(self):
        """Revue mty-amh-docs-01 : ProdGoError ne fait jamais tomber la relève."""
        for marker in ("prod-go/1 until=demain", "prod-op/1 ???"):
            with self.subTest(marker):
                # `ask` refuse une telle déclaration : décision ancienne ou
                # écrite hors de ask, relue telle quelle
                view = self.pending()
                self.db.execute(
                    "UPDATE agent_mailbox SET payload = jsonb_set(payload, "
                    "'{decision,question}', to_jsonb(%s::text)) WHERE id = %s",
                    ("Déployer ?\n%s" % marker, view["id"]))
                view = decisions.get(self.db, view["id"])
                err = self.refused("operation", view, "a", "a")
                self.assertIn("ameesh decide %d" % view["id"], str(err))

    def test_replacement_decision_is_refused_as_superseded(self):
        """Note mesh-design #275527 : code `superseded`, renvoi vers le PC."""
        old, view = self.pending(), self.pending()
        self.db.execute(
            "UPDATE agent_mailbox SET payload = jsonb_set(payload, '{decision,supersedes}',"
            " to_jsonb(%s::bigint)) WHERE id = %s", (old["id"], view["id"]))
        view = decisions.get(self.db, view["id"])
        err = self.refused("superseded", view, "a", "a")
        self.assertIn("ameesh decide %d" % view["id"], str(err))

    def test_key_provenance_and_enrollment_decisions_stay_on_the_pc(self):
        view = self.pending(key_provenance=True)
        err = self.refused("operation", view, "a", "a")
        self.assertIn("owner key on the PC: ameesh decide %d" % view["id"], str(err))
        fp = dd.fingerprint(SoftDevice().public_key())
        enroll = self.pending(question=dd.question(ALICE, "device:x", fp),
                              options=dd.OPTIONS)
        self.refused("operation", enroll, dd.OPTION_ENROLL, dd.OPTION_ENROLL)

    def test_other_human_or_owner_facade_is_refused(self):
        view = self.pending()
        receipt = self.device.receipt(decision_request(view, "a", "a", human="human:bob"))
        with self.assertRaises(decisions.DecisionError):
            decisions.answer(self.cfg, self.db, view["id"], "a", human="human:bob",
                             channel="signed", receipt=receipt)
        ed = SoftEd25519()
        receipt = ed.receipt(decision_request(view, "a", "a"))
        with self.assertRaises(decisions.DeviceAnswerRefused) as ctx:
            decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                             channel="signed", receipt=receipt)
        self.assertEqual(ctx.exception.code, receipts.FACADE)


class TransportTest(_Device):
    def setUp(self):
        super().setUp()
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.key_path = os.path.join(tmp, "answer.key")
        self.public = da.init_key(self.key_path)
        self.private = da.load_key(self.key_path)

    def sealed(self, view, text, option, **kw):
        receipt = self.device.receipt(decision_request(view, text, option))
        return da.seal(self.public, answer_id=str(uuid.uuid4()), decision_id=view["id"],
                       text=text, receipt=receipt, **kw)

    def test_fetched_answer_is_applied_once(self):
        view = self.pending()
        envelope = self.sealed(view, "b", "b")
        out = da.apply(self.cfg, self.db, self.private, envelope)
        self.assertEqual((out["result"], out["code"]), (da.APPLIED, da.APPLIED), out)
        self.assertEqual(decisions.get(self.db, view["id"])["answer"]["option"], "b")
        again = da.apply(self.cfg, self.db, self.private, envelope)
        self.assertEqual(again["result"], da.APPLIED)
        self.assertEqual(again["reason"], "already processed")
        self.assertEqual(again["code"], da.APPLIED)
        self.assertEqual(da.result_body(out), {"answer_id": envelope["answer_id"],
                                               "result": "applied", "code": "applied"})

    def test_tampered_or_misdirected_answer_is_refused(self):
        view = self.pending()
        envelope = self.sealed(view, "a", "a")
        raw = bytearray(base64.b64decode(envelope["ciphertext"]))
        raw[0] ^= 1
        tampered = dict(envelope, ciphertext=base64.b64encode(bytes(raw)).decode())
        self.assertEqual(da.apply(self.cfg, self.db, self.private, tampered)["code"],
                         "format")
        moved = dict(envelope, subject_id=decision_feed.subject_id(view["id"] + 1))
        self.assertEqual(da.apply(self.cfg, self.db, self.private, moved)["code"],
                         "format")
        other = da.public_of(os.urandom(32))
        foreign = da.seal(other, answer_id=str(uuid.uuid4()), decision_id=view["id"],
                          text="a", receipt={"request": {"decision_id": view["id"]}})
        self.assertEqual(da.apply(self.cfg, self.db, self.private, foreign)["code"], "format")
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

    def test_answer_id_is_bound_to_its_content_and_result(self):
        """Note mesh-design 11:22 point b ; revues mty-amh-docs-01, ameesh-cx2."""
        view = self.pending()
        receipt = self.device.receipt(decision_request(view, "a", "a"))
        first = da.seal(self.public, answer_id=str(uuid.uuid4()), decision_id=view["id"],
                        text="a", receipt=receipt)
        self.assertEqual(da.apply(self.cfg, self.db, self.private, first)["code"],
                         da.APPLIED)
        proof = decisions.get(self.db, view["id"])["answer"]["proof"]
        self.assertEqual(proof["answer_id"], first["answer_id"])
        # même reçu (même nonce) sous un autre answer_id : replay
        other_id = da.seal(self.public, answer_id=str(uuid.uuid4()),
                           decision_id=view["id"], text="a", receipt=receipt)
        out = da.apply(self.cfg, self.db, self.private, other_id)
        self.assertEqual(da.result_body(out), {"answer_id": other_id["answer_id"],
                                               "result": "refused", "code": "replay"})
        # même answer_id pour un autre pli : replay, rien n'est appliqué
        second = self.pending()
        reused = self.sealed(second, "b", "b")
        reused = da.seal(self.public, answer_id=first["answer_id"], decision_id=second["id"],
                         text="b", receipt=self.device.receipt(
                             decision_request(second, "b", "b")))
        self.assertEqual(da.apply(self.cfg, self.db, self.private, reused)["code"], "replay")
        self.assertEqual(decisions.get(self.db, second["id"])["state"], "pending")
        # un refus gardé est rendu tel quel au second passage
        closed = self.sealed(view, "b", "b")
        once = da.apply(self.cfg, self.db, self.private, closed)
        twice = da.apply(self.cfg, self.db, self.private, closed)
        self.assertEqual((once["code"], twice["code"]), ("closed", "closed"))
        self.assertEqual(twice["reason"], "already processed")

    def test_answer_id_reused_after_a_day_on_another_decision_is_a_replay(self):
        """Revue ameesh-cx2 #275532 : le registre n'est jamais purgé."""
        first = self.pending()
        envelope = self.sealed(first, "a", "a")
        self.assertEqual(da.apply(self.cfg, self.db, self.private, envelope)["code"],
                         da.APPLIED)
        self.db.execute("UPDATE decision_device_answers SET created_at = now() - "
                        "interval '400 days' WHERE answer_id = %s",
                        (envelope["answer_id"],))
        later = self.pending()
        reused = da.seal(self.public, answer_id=envelope["answer_id"],
                         decision_id=later["id"], text="a",
                         receipt=self.device.receipt(decision_request(later, "a", "a")))
        self.assertEqual(da.apply(self.cfg, self.db, self.private, reused)["code"], "replay")
        self.assertEqual(decisions.get(self.db, later["id"])["state"], "pending")

    def test_same_answer_id_from_another_approver_is_a_replay(self):
        view = self.pending()
        envelope = self.sealed(view, "a", "a")
        da.apply(self.cfg, self.db, self.private, envelope)
        bob_device = SoftDevice()
        other = self.pending()
        receipt = bob_device.receipt(decision_request(other, "a", "a", human="human:bob"))
        reused = da.seal(self.public, answer_id=envelope["answer_id"],
                         decision_id=other["id"], text="a", receipt=receipt)
        self.assertEqual(da.apply(self.cfg, self.db, self.private, reused)["code"], "replay")
        self.assertEqual(decisions.get(self.db, other["id"])["state"], "pending")

    def test_ledger_conflict_in_the_transaction_rolls_everything_back(self):
        """answer_id inscrit entre la lecture et la clôture (autre passe) :
        la réponse, la clôture et le nonce sont annulés, replay."""
        view = self.pending()
        envelope = self.sealed(view, "a", "a")
        store = storage.of(self.db).decisions
        original = store.device_answer
        receipt = da.open_answer(self.private, envelope)["receipt"]

        def racing(answer_id):
            row = original(answer_id)
            storage.of(self.db).decisions.record_device_answer(
                answer_id, fingerprint="0" * 64, decision_id=view["id"], approver=ALICE,
                result="refused", code="format")
            return row
        with mock.patch.object(type(store), "device_answer", side_effect=racing):
            out = da.apply(self.cfg, self.db, self.private, envelope)
        self.assertEqual(out["code"], "replay")
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        self.assertIsNone(storage.of(self.db).nonces.state(
            ALICE, receipt["request"]["nonce"]))

    def test_database_error_records_nothing(self):
        view = self.pending()
        envelope = self.sealed(view, "a", "a")
        with mock.patch.object(decisions, "answer", side_effect=RuntimeError("db down")), \
                self.assertRaises(RuntimeError):
            da.apply(self.cfg, self.db, self.private, envelope)
        self.assertIsNone(storage.of(self.db).decisions.device_answer(envelope["answer_id"]))
        self.assertEqual(da.apply(self.cfg, self.db, self.private, envelope)["code"],
                         da.APPLIED)

    def test_only_contract_codes_leave(self):
        for code in ("undecryptable", "key", "decision_mismatch", "bad_signature",
                     "facade_refused", "overdue", "unknown_authenticator", "weird"):
            with self.subTest(code):
                self.assertIn(da.code_of(code), da.CODES)
        self.assertEqual(da.code_of("decision_mismatch"), "digest_mismatch")
        self.assertEqual(da.code_of("facade_refused"), "operation")

    def test_refusal_code_goes_back_to_the_hub(self):
        view = self.pending()
        self.device_answer(view, "a", "a")
        late = self.sealed(view, "b", "b")
        out = da.apply(self.cfg, self.db, self.private, late)
        self.assertEqual(da.result_body(out), {"answer_id": late["answer_id"],
                                               "result": "refused", "code": "closed"})

    def test_channel_fetches_applies_and_reports(self):
        from types import SimpleNamespace
        from ameesh.modules.nexlink import notify as channel_mod
        view = self.pending()
        envelope = self.sealed(view, "a", "a")
        calls = []

        def call(_sender, _channel, method, path, payload, _timeout):
            calls.append((method, path, payload))
            body = {"answers": [envelope, {"v": 1}]} if method == "GET" else {"ok": True}
            return json.dumps(body).encode("utf-8")

        channel = SimpleNamespace(name="nexlink", options={
            "answers": True, "answer_key_file": self.key_path, "timeout": 5})
        self.assertTrue(channel_mod.answers_enabled(channel))
        self.assertFalse(channel_mod.answers_enabled(SimpleNamespace(options={"answers": True})))
        with mock.patch.object(channel_mod, "signed_call", side_effect=call):
            outcomes = channel_mod.fetch_answers(SimpleNamespace(timeout=5), channel,
                                                 self.cfg, self.db, time.time())
        self.assertEqual([o["result"] for o in outcomes], [da.APPLIED, da.REFUSED])
        self.assertEqual(calls, [
            ("GET", "/mesh/alerts/answers", None),
            ("POST", "/mesh/alerts/answers/%s/result" % envelope["answer_id"],
             {"answer_id": envelope["answer_id"], "result": "applied", "code": "applied"})])
        # #11733 : le HMAC ne couvre pas le chemin, le corps porte l'id du chemin
        _, path, payload = calls[1]
        self.assertEqual(path.split("/")[-2], payload["answer_id"])
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")

    def test_answer_key_command_reached_through_the_module_registry(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = dd.main(self.cfg, ["answer-key", "show", "--key-file", self.key_path,
                                      "--human", "alice", "--json"])
        self.assertEqual(code, 0)
        shown = json.loads(out.getvalue())
        self.assertEqual(shown, da.enrollment_code(ALICE, "", self.public))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = dd.main(self.cfg, ["answer-key", "init", "--key-file", self.key_path,
                                      "--human", "alice"])
        self.assertEqual(code, 1)
        self.assertIn("never overwritten", err.getvalue())

    def test_key_is_never_overwritten_and_stays_private(self):
        with self.assertRaises(FileExistsError):
            da.init_key(self.key_path)
        self.assertEqual(os.stat(self.key_path).st_mode & 0o777, 0o600)
        os.chmod(self.key_path, 0o644)
        with self.assertRaises(da.AnswerError):
            da.load_key(self.key_path)


class FormTest(unittest.TestCase):
    VIEW = {"id": 7, "requester": "orch", "lot": 1, "question": "Q ?",
            "options": [{"key": "a", "label": "oui"}], "created_ts": 1798758000.0}

    def request(self, **over):
        request = decision_request(self.VIEW, "a", "a")
        request.update(over)
        return request

    def test_decision_kind_form(self):
        self.assertEqual(receipts.check_request(self.request()), "decision")
        bad = {
            "deny": self.request(decision="deny"),
            "summary": self.request(summary_digest="sha256:" + "0" * 64),
            "ttl": self.request(exp=self.request()["iat"] + 901),
            "option": self.request(option=["a"]),
            "id": self.request(decision_id=0),
            "extra": dict(self.request(), action_id="act_" + "0" * 26),
            "short nonce": self.request(nonce=b64u(os.urandom(8))),
        }
        for name, request in bad.items():
            with self.subTest(name), self.assertRaises(receipts.ReceiptError):
                receipts.check_request(request)

    def test_decision_receipt_never_consumed_unbound(self):
        receipt = SoftDevice().receipt(self.request())
        verdict = receipts.verify_receipt(None, receipt, kind="decision",
                                          consume_by="decision:7")
        self.assertEqual(verdict.code, receipts.UNBOUND)
        verdict = receipts.verify_receipt(None, receipt, kind="decision",
                                          expected_digest=self.request()["digest"])
        self.assertEqual(verdict.code, receipts.KIND)

    def test_requested_by_prefix(self):
        self.assertEqual(decisions.requested_by({"requester": "orch"}), "agent:orch")
        self.assertEqual(decisions.requested_by({"requester": "human:bob"}), "human:bob")


class VectorsTest(unittest.TestCase):
    """Vecteurs de A1 signés par une clé P-256 de test, et fixtures requête /
    défi / reçu / réponse scellée pour l'application (N2)."""

    def test_a1_vectors_signed_by_a_test_p256_key(self):
        with open(VECTORS, encoding="utf-8") as handle:
            vectors = json.load(handle)["vectors"]
        device = SoftDevice()
        key = receipts.parse_public_key("device-es256",
                                        base64.urlsafe_b64decode(device.public_key() + "=="))
        for vector in vectors:
            with self.subTest(vector["name"]):
                view, choice = vector["view"], vector["choice"]
                request = decision_request(view, choice["text"], choice["option"],
                                           choice["by"])
                self.assertEqual(request["digest"], "sha256:" + vector["sha256"])
                receipt = device.receipt(request)
                parsed = receipts.parse_receipt(receipt)
                self.assertEqual(parsed.kind, "decision")
                self.assertTrue(key.verify(parsed.challenge,
                                           parsed.proof_bytes["signature"]))

    def test_app_fixture(self):
        with open(RECEIPT_VECTORS, encoding="utf-8") as handle:
            fixture = json.load(handle)
        sec1 = base64.urlsafe_b64decode(fixture["device"]["public_key"] + "==")
        self.assertEqual(fixture["device"]["credential_id"],
                         "nexlink:" + hashlib.sha256(sec1).hexdigest())
        private = int(fixture["device"]["private_scalar_hex"], 16)
        self.assertEqual(p256.encode_point(*p256.scalar_mult(private, (p256.GX, p256.GY))),
                         sec1)
        key = receipts.parse_public_key("device-es256", sec1)
        with open(VECTORS, encoding="utf-8") as handle:
            source = {v["name"]: v for v in json.load(handle)["vectors"]}
        for case in fixture["cases"]:
            with self.subTest(case["vector"]):
                vector = source[case["vector"]]
                request = case["request"]
                self.assertEqual(request["digest"], "sha256:" + vector["sha256"])
                self.assertEqual(receipts.check_request(request), "decision")
                self.assertEqual(jcs.canonicalize(request).decode("utf-8"), case["jcs"])
                self.assertEqual(receipts.challenge(request).hex(), case["challenge_hex"])
                receipt = receipts.parse_receipt(case["receipt"])
                self.assertTrue(key.verify(receipt.challenge, receipt.proof_bytes["signature"]))
        self.assertEqual(fixture["enrollment_code"]["kid"], str(uuid.uuid5(
            uuid.uuid5(uuid.NAMESPACE_URL, "ameesh:decision-answer-key:v1"),
            hashlib.sha256(base64.b64decode(
                fixture["enrollment_code"]["answer_key"])).hexdigest())))
        sealed = fixture["sealed_answer"]
        answer_private = base64.b64decode(sealed["answer_key_private"])
        public = da.public_of(answer_private)
        self.assertEqual(fixture["enrollment_code"]["answer_key"], alerts.b64e(public))
        self.assertEqual(fixture["enrollment_code"]["kid"], da.key_id(public))
        case = fixture["cases"][0]
        again = da.seal(public, answer_id=sealed["envelope"]["answer_id"],
                        decision_id=case["request"]["decision_id"],
                        text=source[case["vector"]]["choice"]["text"],
                        receipt=case["receipt"],
                        cek=base64.b64decode(sealed["cek"]),
                        nonce=base64.b64decode(sealed["nonce"]),
                        ephemeral_private=base64.b64decode(sealed["ephemeral_private"]),
                        wrap_nonce=base64.b64decode(sealed["wrap_nonce"]))
        self.assertEqual(again, sealed["envelope"])
        opened = da.open_answer(answer_private, sealed["envelope"])
        self.assertEqual(opened["receipt"], case["receipt"])


class ResultVectorsTest(unittest.TestCase):
    """#11733 : vecteur partagé avec le hub nexlink : même corps de résultat,
    même HMAC v1 (le chemin n'est pas signé, l'answer_id du corps le lie)."""

    def test_result_body_and_signature_match_the_shared_vector(self):
        from ameesh.modules.nexlink import notify as channel_mod
        with open(RESULT_VECTORS, encoding="utf-8") as handle:
            fixture = json.load(handle)
        answer_id = fixture["answer_id"]
        for case in fixture["cases"]:
            with self.subTest(case["name"]):
                expected = json.loads(case["body"])
                self.assertEqual(expected["answer_id"], answer_id)
                self.assertEqual(case["path"].split("/")[-2], answer_id)
                body = da.result_body({"answer_id": answer_id,
                                       "result": expected["result"],
                                       "code": expected["code"]})
                self.assertEqual(body, expected)
                sent = []

                def request(_url, data, headers, _timeout, **_kw):
                    sent.append((data, headers))
                    return 200, b"{}"

                channel = mock.Mock(options={"url": "https://hub.invalid"})
                with mock.patch.object(channel_mod, "_secret",
                                       return_value=fixture["secret"]), \
                        mock.patch.object(channel_mod, "_key_id",
                                          return_value=fixture["key_id"]), \
                        mock.patch.object(channel_mod.core, "_request",
                                          side_effect=request), \
                        mock.patch.object(alerts.time, "time",
                                          return_value=int(fixture["timestamp"])):
                    channel_mod.signed_call(mock.Mock(), channel, case["method"],
                                            case["path"], body, 5)
                data, headers = sent[0]
                self.assertEqual(data, case["body"].encode("utf-8"))
                self.assertEqual(headers["X-Mesh-Signature"], case["signature"])
                self.assertEqual(headers["X-Mesh-Timestamp"], fixture["timestamp"])
                self.assertEqual(headers["X-Mesh-Key-Id"], fixture["key_id"])


def build_fixture() -> dict:   # pragma: no cover - régénération manuelle
    """`python -c 'from tests.test_11667_decision_device_receipt import *;
    print(json.dumps(build_fixture(), ensure_ascii=False, indent=1))'`"""
    with open(VECTORS, encoding="utf-8") as handle:
        vectors = json.load(handle)["vectors"]
    private = int.from_bytes(hashlib.sha256(b"ameesh #11667 test device key").digest(),
                             "big") % p256.N
    sec1 = p256.encode_point(*p256.scalar_mult(private, (p256.GX, p256.GY)))
    credential = "nexlink:" + hashlib.sha256(sec1).hexdigest()
    cases = []
    for index, vector in enumerate(vectors):
        choice = vector["choice"]
        request = decision_request(vector["view"], choice["text"], choice["option"],
                                   choice["by"], iat=1798758060 + index,
                                   nonce=b64u(hashlib.sha256(b"nonce %d" % index).digest()))
        signature = es256_sign(private, receipts.challenge(request))
        cases.append({"vector": vector["name"], "request": request,
                      "jcs": jcs.canonicalize(request).decode("utf-8"),
                      "challenge_hex": receipts.challenge(request).hex(),
                      "receipt": make_receipt(request, "device-es256", credential,
                                              {"signature": b64u(signature)})})
    answer_private = hashlib.sha256(b"ameesh #11667 test answer key").digest()
    public = da.public_of(answer_private)
    fixed = {name: hashlib.sha256(name.encode()).digest()[:size]
             for name, size in (("cek", 32), ("nonce", 12), ("ephemeral_private", 32),
                                ("wrap_nonce", 12))}
    first = cases[0]
    envelope = da.seal(public, answer_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "answer 1")),
                       decision_id=first["request"]["decision_id"],
                       text=vectors[0]["choice"]["text"], receipt=first["receipt"],
                       **fixed)
    return {"schema": "ameesh-decision-receipt-vectors/1",
            "source": "#11667; TEST KEYS ONLY. request = decisions receipt kind decision "
                      "over the A1 vectors; challenge = SHA-256('ameesh-approval/1\\0' || "
                      "JCS(request)); ES256 DER signature on the challenge; sealed answer "
                      "per ameesh.modules.nexlink.decision_answers",
            "device": {"private_scalar_hex": "%064x" % private,
                       "public_key": b64u(sec1), "credential_id": credential},
            "cases": cases,
            "enrollment_code": da.enrollment_code(ALICE, "", public),
            "sealed_answer": {"answer_key_private": alerts.b64e(answer_private),
                              **{k: alerts.b64e(v) for k, v in fixed.items()},
                              "envelope": envelope}}


if __name__ == "__main__":
    unittest.main()

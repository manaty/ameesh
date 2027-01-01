# SPDX-License-Identifier: AGPL-3.0-only
"""#11711 (A1 de #11706) : le mandat signé de l'avatar délégué — reçu
`mandate` (device-es256, mandate-set), journal `avatar_mandates` à seq
monotone, relu à chaque signature déléguée."""
from __future__ import annotations

import os
import time
import uuid
from unittest import mock

from ameesh import decision_device as dd, decisions, mandates, receipts

from .test_11667_decision_device_receipt import _Device
from .test_l124_decisions import ALICE
from .webauthn_soft import SoftDevice, b64u

FAMILIES = mandates.DEFAULT_FAMILIES


def mandate_request(seq: int, state: str = "actif", families=FAMILIES, *,
                    not_after=None, ttl: int = 840, iat: int | None = None,
                    human: str = ALICE) -> dict:
    now = int(time.time()) if iat is None else iat
    request = {"v": 1, "approver": human, "decision": "approve", "requested_by": human,
               "state": state, "families": list(families), "not_after": not_after,
               "seq": seq, "nonce": b64u(os.urandom(32)), "iat": now - 60,
               "exp": now - 60 + ttl}
    request["summary_digest"] = receipts.mandate_digest(request)
    return request


class _Mandate(_Device):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE avatar_mandates")
        self.enroll(self.device, operations=(dd.OPERATION, dd.OPERATION_MANDATE))
        patcher = mock.patch.object(mandates, "canon_families", return_value=FAMILIES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def apply(self, request, device=None, **kw):
        receipt = (device or self.device).receipt(request)
        return mandates.apply(self.cfg, self.db, receipt, by="test", **kw)

    def refused(self, code, request, **kw):
        with self.assertRaises(mandates.MandateError) as ctx:
            self.apply(request, **kw)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception

    def refusal(self, family=mandates.FAMILY_STAGING):
        return mandates.delegation_refusal(self.cfg, self.db, ALICE, family)


class MandateApplyTest(_Mandate):
    def test_no_mandate_means_canon(self):
        self.assertIsNone(self.refusal())
        self.assertIsNone(self.refusal(mandates.FAMILY_COURANTE))

    def test_suspend_refuses_then_restore_accepts(self):
        self.apply(mandate_request(1, "suspendu"))
        self.assertIn("suspended", self.refusal())
        self.assertIn("suspended", self.refusal(mandates.FAMILY_COURANTE))
        self.apply(mandate_request(2, "actif"))
        self.assertIsNone(self.refusal())

    def test_family_withdrawn_and_expiry(self):
        self.apply(mandate_request(1, families=[mandates.FAMILY_STAGING]))
        self.assertIsNone(self.refusal())
        self.assertIn("family courante", self.refusal(mandates.FAMILY_COURANTE))
        self.apply(mandate_request(2, not_after=int(time.time()) + 1))
        self.assertIsNone(mandates.delegation_refusal(
            self.cfg, self.db, ALICE, mandates.FAMILY_STAGING, now=time.time()))
        self.assertIn("expired", mandates.delegation_refusal(
            self.cfg, self.db, ALICE, mandates.FAMILY_STAGING, now=time.time() + 5))

    def test_family_outside_canon_refused(self):
        with mock.patch.object(mandates, "canon_families",
                               return_value=(mandates.FAMILY_STAGING,)):
            self.refused(mandates.FAMILY, mandate_request(1))
        with self.assertRaises(receipts.ReceiptError):
            receipts.check_request(mandate_request(1, families=["Prod"]))
        self.refused(mandates.FAMILY, mandate_request(1, families=["prod"]))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM avatar_mandates")[0]["n"], 0)

    def test_old_or_replayed_seq_refused(self):
        self.apply(mandate_request(5, "suspendu"))
        self.refused(mandates.STALE_SEQ, mandate_request(5, "actif"))
        self.refused(mandates.STALE_SEQ, mandate_request(4, "actif"))
        self.assertIn("suspended", self.refusal())

    def test_replayed_receipt_and_mandate_id(self):
        request = mandate_request(1)
        receipt = self.device.receipt(request)
        mid = str(uuid.uuid4())
        first = mandates.apply(self.cfg, self.db, receipt, by="test", mandate_id=mid)
        self.assertFalse(first["replayed"])
        again = mandates.apply(self.cfg, self.db, receipt, by="test", mandate_id=mid)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["seq"], 1)
        with self.assertRaises(mandates.MandateError) as ctx:
            mandates.apply(self.cfg, self.db, self.device.receipt(mandate_request(2)),
                           by="test", mandate_id=mid)
        self.assertEqual(ctx.exception.code, mandates.REPLAY)
        # même reçu sans mandate_id : seq déjà appliqué
        with self.assertRaises(mandates.MandateError) as ctx:
            mandates.apply(self.cfg, self.db, receipt, by="test")
        self.assertEqual(ctx.exception.code, mandates.STALE_SEQ)

    def test_nonce_replay_refused(self):
        request = mandate_request(1)
        self.apply(request)
        replay = dict(request, seq=2)
        replay["summary_digest"] = receipts.mandate_digest(replay)
        self.refused(mandates.REPLAY, replay)

    def test_expired_receipt_refused(self):
        self.refused(receipts.EXPIRED, mandate_request(1, iat=int(time.time()) - 2000))
        with self.assertRaises(receipts.ReceiptError):
            receipts.check_request(mandate_request(1, ttl=901))

    def test_revoked_authenticator_refused(self):
        dd.revoke(self.db, dd.fingerprint(self.device.public_key()), by=ALICE)
        code = self.refused(receipts.REVOKED, mandate_request(1)).code
        self.assertEqual(code, receipts.REVOKED)

    def test_device_without_mandate_set_refused(self):
        other = SoftDevice()
        self.enroll(other, operations=(dd.OPERATION,))
        self.refused(receipts.OPERATION, mandate_request(1), device=other)

    def test_device_with_mandate_set_needs_enrollment_proof(self):
        other = SoftDevice()
        entry = other.entry()
        entry["operations"] = [dd.OPERATION_MANDATE]
        from .support import apply_authenticators
        from .test_11667_decision_device_receipt import _member
        result = apply_authenticators(self.db, [_member(entry)])
        self.assertTrue(result["errors"])
        self.assertIn("device enrollment refused", result["errors"][0])

    def test_unreadable_state_refused(self):
        with mock.patch.object(mandates.storage, "of", side_effect=RuntimeError("down")):
            self.assertIn("unreadable", self.refusal())
        with mock.patch.object(mandates, "canon_families",
                               side_effect=mandates.MandateError(mandates.UNREADABLE, "x")):
            self.assertIn("delegation refused", self.refusal())

    def test_forged_summary_or_requester_refused(self):
        request = mandate_request(1)
        request["state"] = "suspendu"
        self.refused(mandates.FORMAT, request)
        request = mandate_request(1)
        request["requested_by"] = "agent:bureau"
        self.refused(mandates.FORMAT, request)

    def test_mandate_receipt_never_answers_a_decision(self):
        verdict = receipts.verify_receipt(
            self.db, self.device.receipt(mandate_request(1)),
            receipts.Policy(allow_facades=frozenset({"device-es256"})),
            kind="decision")
        self.assertEqual(verdict.code, receipts.KIND)


class DelegatedAnswerMandateTest(_Mandate):
    def test_delegated_signature_refused_when_suspended(self):
        view = self.ask(category="courante", needs_signature=True)
        signer = {"by": "delegated", "agent": "bureau", "delegation": "§10",
                  "decision": 272525}
        who = decisions.Answerer(ALICE, "cli")
        self.apply(mandate_request(1, "suspendu"))
        with mock.patch.object(decisions, "delegated_answerer", return_value=(who, signer)), \
                mock.patch.object(decisions, "check_delegation", return_value=None):
            with self.assertRaises(decisions.DecisionError) as ctx:
                decisions.answer(self.cfg, self.db, view["id"], "a", human=ALICE,
                                 channel="cli", signer=signer, key_path="k")
        self.assertIn("suspended", str(ctx.exception))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")

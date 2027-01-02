# SPDX-License-Identifier: AGPL-3.0-only
"""#11865 (suite A1 de #11706) : état courant authentifié du mandat publié
scellé à l'owner, refus `stale_seq` avec état/seq courant, et enrôlement
d'une clé d'appareil pour `decision-sign` et `mandate-set` (preuve liée aux
opérations nommées)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from ameesh import decision_device as dd, decisions, mandates, receipts, storage
from ameesh import notify as core
from ameesh.modules.nexlink import alerts, decision_answers as da
from ameesh.modules.nexlink import mandate_relay as relay

from .support import PgTestCase, apply_authenticators
from .test_11667_decision_device_receipt import _Device, _member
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


def snapshot(**kw) -> dict:
    base = {"approver": ALICE, "state": "suspendu",
            "families": [mandates.FAMILY_STAGING],
            "not_after": 1_800_000_000, "seq": 7,
            "canon_families": list(FAMILIES), "occurred_ts": 1_799_999_000.0}
    base.update(kw)
    return base


class _MandateBase(_Device):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE avatar_mandates")
        self.enroll(self.device, operations=(dd.OPERATION, dd.OPERATION_MANDATE))
        patcher = mock.patch.object(mandates, "canon_families", return_value=FAMILIES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def apply(self, request, **kw):
        return mandates.apply(self.cfg, self.db, self.device.receipt(request),
                              by="test", **kw)


class MandateStateTest(_MandateBase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.key_path = os.path.join(tmp, "answer.key")
        self.public = da.init_key(self.key_path)
        self.private = da.load_key(self.key_path)
        self.owner_private = os.urandom(32)
        self.account = str(uuid.uuid4())
        self.keys = {"account_id": self.account, "keys": [
            {"key_id": "k1", "gen": 1, "public_key": da.public_of(self.owner_private)}]}
        self.channel = SimpleNamespace(name="nexlink", options={
            "mandates": True, "answer_key_file": self.key_path, "timeout": 5})
        self.sender = SimpleNamespace(timeout=5)

    def sealed(self, request):
        return relay.seal(self.public, mandate_id=str(uuid.uuid4()),
                          receipt=self.device.receipt(request))

    def test_no_mandate_then_effective_snapshot(self):
        snap = mandates.state_snapshot(self.cfg, self.db, ALICE)
        self.assertEqual(snap, {
            "approver": ALICE, "state": "actif", "families": list(FAMILIES),
            "not_after": None, "seq": 0, "canon_families": list(FAMILIES),
            "occurred_ts": 0.0})
        self.assertEqual(mandates.effective(self.cfg, self.db, ALICE), {
            "state": "actif", "families": list(FAMILIES), "not_after": None, "seq": 0})
        end = int(time.time()) + 3600
        self.apply(mandate_request(1, "suspendu", [mandates.FAMILY_STAGING],
                                   not_after=end))
        snap = mandates.state_snapshot(self.cfg, self.db, ALICE)
        self.assertEqual(snap["state"], "suspendu")
        self.assertEqual(snap["families"], [mandates.FAMILY_STAGING])
        self.assertEqual(snap["canon_families"], list(FAMILIES))
        self.assertEqual(snap["not_after"], float(end))
        self.assertEqual(snap["seq"], 1)
        self.assertGreater(snap["occurred_ts"], 0.0)
        self.assertEqual(mandates.effective(self.cfg, self.db, ALICE), {
            "state": "suspendu", "families": [mandates.FAMILY_STAGING],
            "not_after": float(end), "seq": 1})

    def test_canon_families_bound_the_snapshot_even_without_mandate(self):
        with mock.patch.object(mandates, "canon_families",
                               return_value=(mandates.FAMILY_STAGING,)):
            snap = mandates.state_snapshot(self.cfg, self.db, ALICE)
        self.assertEqual(snap["families"], [mandates.FAMILY_STAGING])
        self.assertEqual(snap["canon_families"], [mandates.FAMILY_STAGING])
        self.assertEqual(snap["seq"], 0)

    def test_unreadable_state_is_a_mandate_error(self):
        with mock.patch.object(mandates.storage, "of", side_effect=RuntimeError("down")):
            with self.assertRaises(mandates.MandateError) as caught:
                mandates.state_snapshot(self.cfg, self.db, ALICE)
        self.assertEqual(caught.exception.code, mandates.UNREADABLE)


    def test_identity_and_content_are_deterministic(self):
        snap = snapshot()
        content = relay.state_content(snap)
        self.assertEqual(content, {
            "kind": relay.STATE_KIND, "approver": ALICE, "state": "suspendu",
            "families": [mandates.FAMILY_STAGING], "not_after": 1_800_000_000,
            "seq": 7, "canon_families": list(FAMILIES)})
        ident = relay.state_alert_id(content)
        subject = relay.state_subject_id(ALICE)
        self.assertEqual(ident, relay.state_alert_id(relay.state_content(snap)))
        self.assertEqual(subject, relay.state_subject_id(ALICE))
        self.assertEqual(relay.state_aad("a", "2027-01-02T00:00:00Z", "s", "actif"),
                         b"1|a|2027-01-02T00:00:00Z|mandate-state|s|actif")
        changed = []
        for patch in ({"seq": 8}, {"state": "actif"},
                      {"families": list(FAMILIES)}, {"not_after": None},
                      {"canon_families": [mandates.FAMILY_STAGING]}):
            altered = dict(snap)
            altered.update(patch)
            changed.append(relay.state_alert_id(relay.state_content(altered)))
        self.assertNotIn(ident, changed)
        self.assertEqual(len(set(changed)), len(changed))
        other = relay.state_content(snapshot(approver="human:bob"))
        self.assertNotEqual(relay.state_subject_id("human:bob"), subject)
        self.assertNotEqual(relay.state_alert_id(other), ident)

    def test_seal_and_open_vector(self):
        snap = snapshot()
        kw = {"cek": bytes.fromhex("11" * 32), "nonce": bytes.fromhex("22" * 12),
              "ephemeral_private": bytes.fromhex("33" * 32),
              "wrap_nonce": bytes.fromhex("44" * 12)}
        first = relay.state_envelope(snap, self.keys, iso_utc=core.iso_utc, **kw)
        second = relay.state_envelope(snap, self.keys, iso_utc=core.iso_utc, **kw)
        self.assertEqual(first, second)
        content = relay.state_content(snap)
        self.assertEqual(first["alert_id"], relay.state_alert_id(content))
        self.assertEqual(first["subject_id"], relay.state_subject_id(ALICE))
        self.assertEqual((first["kind"], first["state"], first["severity"]),
                         ("mandate-state", "suspendu", "normal"))
        self.assertEqual(first["occurred_at"], "2027-01-15T07:43:20Z")
        opened = relay.open_state(self.owner_private, first, account_id=self.account,
                                  gen=1, wrap_key_id="k1")
        self.assertEqual(opened, content)
        # altération du clair ou de l'identité : refusée
        for field, value in (("state", "actif"), ("alert_id", str(uuid.uuid4())),
                             ("occurred_at", "2027-01-13T00:00:00Z"),
                             ("ciphertext", alerts.b64e(b"\x00" * 48))):
            forged = dict(first)
            forged[field] = value
            with self.subTest(field=field), self.assertRaises(relay.MandateRelayError):
                relay.open_state(self.owner_private, forged, account_id=self.account,
                                 gen=1)
        with self.assertRaises(relay.MandateRelayError):
            relay.open_state(os.urandom(32), first, account_id=self.account, gen=1)
        with self.assertRaises(relay.MandateRelayError):
            relay.open_state(self.owner_private, first, account_id=self.account, gen=2)

    def test_no_active_key_and_multiple_wraps(self):
        snap = snapshot()
        self.assertIsNone(relay.state_envelope(snap, {"keys": []},
                                               iso_utc=core.iso_utc))
        other_private = os.urandom(32)
        keys = {"account_id": self.account, "keys": self.keys["keys"] + [
            {"key_id": "k2", "gen": 2, "public_key": da.public_of(other_private)}]}
        envelope = relay.state_envelope(snap, keys, iso_utc=core.iso_utc)
        self.assertEqual(len(envelope["wraps"]), 2)
        self.assertEqual(relay.open_state(other_private, envelope,
                                          account_id=self.account, gen=2,
                                          wrap_key_id="k2"),
                         relay.state_content(snap))


    def test_stale_seq_reports_current_state_and_seq(self):
        self.apply(mandate_request(2, "suspendu", [mandates.FAMILY_COURANTE]))
        outcome = relay.apply(self.cfg, self.db, self.private,
                              self.sealed(mandate_request(1, "actif")))
        self.assertEqual((outcome["result"], outcome["code"], outcome["seq"]),
                         ("refused", "stale_seq", None))
        expected = {"approver": ALICE, "state": "suspendu",
                    "families": [mandates.FAMILY_COURANTE], "not_after": None,
                    "seq": 2, "canon_families": list(FAMILIES)}
        self.assertEqual(outcome["current"], expected)
        self.assertEqual(relay.result_body(outcome), {
            "result": "refused", "code": "stale_seq", "seq": None,
            "current": expected})
        self.assertEqual(mandates.effective(self.cfg, self.db, ALICE)["state"],
                         "suspendu")

    def test_fetch_mandates_ack_carries_stale_seq_current(self):
        import json as json_mod
        from ameesh.modules.nexlink import notify as channel_mod
        self.apply(mandate_request(2, "suspendu"))
        late = self.sealed(mandate_request(1, "actif"))
        calls = []

        def call(_sender, _channel, method, path, payload, _timeout):
            calls.append((method, path, payload))
            body = {"mandates": [late]} if method == "GET" else {"ok": True}
            return json_mod.dumps(body).encode("utf-8")

        channel = SimpleNamespace(name="nexlink", options={
            "mandates": True, "answer_key_file": self.key_path, "timeout": 5})
        with mock.patch.object(channel_mod, "signed_call", side_effect=call):
            outcomes = channel_mod.fetch_mandates(
                SimpleNamespace(timeout=5), channel, self.cfg, self.db, time.time())
        self.assertEqual(outcomes[0]["code"], "stale_seq")
        self.assertEqual(calls[1][2]["code"], "stale_seq")
        self.assertEqual(calls[1][2]["current"]["seq"], 2)
        self.assertEqual(calls[1][2]["current"]["state"], "suspendu")


    def test_publish_mandate_state_sealed_once_per_effective_state(self):
        from ameesh.modules.nexlink import notify as channel_mod
        snap = mandates.state_snapshot(self.cfg, self.db, ALICE)
        ledger, posted = {}, []

        def post(_sender, _channel, envelope, delivery, _timeout):
            posted.append((envelope, delivery))
            return json.dumps({"accepted": True}).encode("utf-8")

        with mock.patch.object(channel_mod, "_keys_for", return_value=self.keys), \
                mock.patch.object(channel_mod, "_post", side_effect=post):
            self.assertEqual(channel_mod.publish_mandate_state(
                self.sender, self.channel, snap, ledger, 100.0), 1)
            self.assertEqual(channel_mod.publish_mandate_state(
                self.sender, self.channel, snap, ledger, 101.0), 0)
            self.apply(mandate_request(1, "suspendu"))
            changed = mandates.state_snapshot(self.cfg, self.db, ALICE)
            self.assertEqual(channel_mod.publish_mandate_state(
                self.sender, self.channel, changed, ledger, 102.0), 1)
        self.assertEqual(len(posted), 2)
        envelope, delivery = posted[0]
        self.assertEqual(delivery, envelope["alert_id"])
        self.assertEqual(envelope["kind"], "mandate-state")
        self.assertEqual(envelope["state"], "actif")
        opened = relay.open_state(self.owner_private, envelope,
                                  account_id=self.account, gen=1)
        self.assertEqual((opened["approver"], opened["seq"], opened["state"]),
                         (ALICE, 0, "actif"))
        self.assertIn("nexlink|%s" % envelope["alert_id"], ledger)
        self.assertEqual(posted[1][0]["state"], "suspendu")
        opened = relay.open_state(self.owner_private, posted[1][0],
                                  account_id=self.account, gen=1)
        self.assertEqual((opened["seq"], opened["state"]), (1, "suspendu"))

    def test_no_active_key_refuses_without_marking(self):
        from ameesh.modules.nexlink import notify as channel_mod
        snap = mandates.state_snapshot(self.cfg, self.db, ALICE)
        ledger = {}
        with mock.patch.object(channel_mod, "_keys_for",
                               return_value={"account_id": self.account, "keys": []}), \
                mock.patch.object(channel_mod, "_post", side_effect=AssertionError("sent")):
            with self.assertRaises(core.ChannelError):
                channel_mod.publish_mandate_state(
                    self.sender, self.channel, snap, ledger, 100.0)
        self.assertEqual(ledger, {})


class NotifierStateHookTest(unittest.TestCase):
    def test_notifier_publishes_current_state_once(self):
        import types
        from ameesh import notify
        calls = []
        snap = snapshot(approver="human:owner", seq=3)
        fake = types.SimpleNamespace(
            mandates_enabled=lambda channel: True,
            fetch_mandates=lambda sender, channel, cfg, db, now:
            calls.append(("fetch", channel.name)) or [],
            publish_delegations=lambda sender, channel, entries, ledger, now: 0,
            publish_mandate_state=lambda sender, channel, state, ledger, now:
            calls.append(("state", channel.name, state["seq"])) or 1)
        ncfg = notify.parse_config({
            "routes": {"human:owner": ["d"]},
            "channels": {"d": {"type": "desktop"}}})
        notifier = types.SimpleNamespace(
            ncfg=ncfg, cfg=object(), dry_run=False, state={},
            sender=notify.Sender(env={}), delivery_dirty=False,
            log=lambda text: None, _hold_tripped=lambda: False,
            _effects_open=lambda: True)
        with mock.patch.object(notify, "channel_provider", return_value=fake), \
                mock.patch.object(decisions, "delegated_signer_policy",
                                  return_value=("bureau", 272525)), \
                mock.patch.object(decisions, "avatar_human", return_value="human:owner"), \
                mock.patch.object(mandates, "state_snapshot", return_value=snap), \
                mock.patch.object(mandates, "delegated_signatures", return_value=[]):
            notify.Notifier._avatar_mandates(notifier, object(), 1_800_000_000.0)
        self.assertEqual(calls, [("fetch", "d"), ("state", "d", 3)])
        self.assertTrue(notifier.delivery_dirty)
        self.assertIn("mandate_state_feed", notifier.state)


class EnrollmentOperationsTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE authenticators RESTART IDENTITY CASCADE")
        self.device = SoftDevice()

    def entry(self, operations=(dd.OPERATION,), decision=4242):
        entry = self.device.entry()
        if operations is not None:
            entry["operations"] = list(operations)
        if decision is not None:
            entry["enrollment_decision"] = decision
        return entry

    def view(self, device=None, operations=None, **kw):
        device = device or self.device
        fp = dd.fingerprint(device.public_key())
        view = {"id": 4242, "state": "answered", "needs_signature": True,
                "question": dd.question(ALICE, device.credential_id, fp, operations),
                "answer": {"option": dd.OPTION_ENROLL, "by": ALICE,
                           "signer": {"by": decisions.SIGNED_BY_OWNER},
                           "proof": {"signed_by": decisions.SIGNED_BY_OWNER}}}
        view.update(kw)
        return view

    def sync(self, entry, view, valid=True):
        with mock.patch.object(decisions, "get", return_value=view), \
                mock.patch.object(decisions, "require_current", return_value=None), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(valid, "" if valid else "bad signature")):
            return apply_authenticators(self.db, [_member(entry)])

    def rows(self):
        return [r for r in storage.of(self.db).authenticators.registered(
            approver=ALICE, include_revoked=True)
            if r["credential_id"] == self.device.credential_id]

    def test_enrollment_names_operations_and_accepts_both(self):
        both = (dd.OPERATION, dd.OPERATION_MANDATE)
        result = self.sync(self.entry(both), self.view(operations=both))
        self.assertEqual(result["errors"], [])
        row = self.rows()[-1]
        self.assertEqual(row["accord_operations"], [dd.OPERATION, dd.OPERATION_MANDATE])
        for operation in both:
            live = dd.check_signer(self.db, ALICE, self.device.credential_id, operation)
            self.assertEqual(live["facade"], dd.FACADE)

    def test_mandate_set_requires_a_proof_that_names_it(self):
        both = (dd.OPERATION, dd.OPERATION_MANDATE)
        result = self.sync(self.entry(both), self.view())
        self.assertTrue(any("device enrollment refused" in e and "mandate-set" in e
                            for e in result["errors"]), result["errors"])
        self.assertEqual(self.rows(), [])
        # enrôlée decision-sign seulement, la même clé ne gagne pas mandate-set
        # sans une preuve qui le nomme
        self.assertEqual(self.sync(self.entry(), self.view())["errors"], [])
        self.assertEqual(self.rows()[-1]["accord_operations"], [dd.OPERATION])
        result = self.sync(self.entry(both), self.view())
        self.assertTrue(any("mandate-set" in e for e in result["errors"]),
                        result["errors"])
        self.assertEqual(self.rows()[-1]["accord_operations"], [dd.OPERATION])
        self.assertIsNone(self.rows()[-1]["revoked_ts"])

    def test_add_mandate_set_to_enrolled_key_with_new_proof(self):
        both = (dd.OPERATION, dd.OPERATION_MANDATE)
        self.assertEqual(self.sync(self.entry(), self.view())["errors"], [])
        result = self.sync(self.entry(both, decision=4243),
                           self.view(operations=both, id=4243))
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["updated"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["accord_operations"], [dd.OPERATION, dd.OPERATION_MANDATE])
        self.assertIsNone(rows[0]["revoked_ts"])
        dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION_MANDATE)

    def test_legacy_declaration_proves_decision_sign_only(self):
        fp = dd.fingerprint(self.device.public_key())
        legacy = ("Enrôler ?\ndecision-device/1 approver=%s credential=%s "
                  "fingerprint=sha256:%s" % (ALICE, self.device.credential_id, fp))
        self.assertEqual(dd.parse_declaration(legacy)["operations"], [dd.OPERATION])
        view = self.view(question=legacy)
        self.assertEqual(self.sync(self.entry(), view)["errors"], [])
        result = self.sync(self.entry((dd.OPERATION, dd.OPERATION_MANDATE)), view)
        self.assertTrue(any("mandate-set" in e for e in result["errors"]),
                        result["errors"])
        # une opération inconnue dans la ligne n'est jamais une preuve
        bad = legacy + " operations=prod-deploy"
        with self.assertRaises(dd.DeviceError):
            dd.parse_declaration(bad)
        bad = legacy + " operations=decision-sign,decision-sign"
        with self.assertRaises(dd.DeviceError):
            dd.parse_declaration(bad)

    def test_question_and_declaration_name_operations(self):
        fp = "ab" * 32
        default = dd.question(ALICE, "device:x", fp)
        self.assertIn("opération decision-sign", default)
        self.assertEqual(dd.parse_declaration(default)["operations"], [dd.OPERATION])
        both = (dd.OPERATION_MANDATE, dd.OPERATION)
        q = dd.question(ALICE, "device:x", fp, both)
        self.assertIn("opérations decision-sign, mandate-set", q)
        rule = dd.parse_declaration(q)
        self.assertEqual((rule["approver"], rule["credential"], rule["fingerprint"],
                          rule["operations"]),
                         (ALICE, "device:x", fp, [dd.OPERATION, dd.OPERATION_MANDATE]))
        self.assertEqual(dd.declaration(ALICE, "device:x", fp, both),
                         dd.declaration(ALICE, "device:x", fp,
                                        [dd.OPERATION, dd.OPERATION_MANDATE]))
        with self.assertRaises(dd.DeviceError):
            dd.question(ALICE, "device:x", fp, ["prod-deploy"])
        with self.assertRaises(dd.DeviceError):
            dd.question(ALICE, "device:x", fp, [])


class EnrollCommandOperationsTest(unittest.TestCase):
    def run_cmd(self, argv):
        from ameesh import db as db_mod, identity
        device = self.device
        ask = mock.Mock(return_value={"id": 77})

        class Proxy:
            def close(self):
                pass

        binding = SimpleNamespace(ok=True, name="orch", reason="")
        out = io.StringIO()
        with mock.patch.object(db_mod, "open_db", return_value=Proxy()), \
                mock.patch.object(identity, "resolve_binding", return_value=binding), \
                mock.patch.object(decisions, "ask", ask), \
                contextlib.redirect_stdout(out):
            code = dd.cmd_enroll(object(), [
                "--public-key", device.public_key(),
                "--credential-id", device.credential_id,
                "--human", "human:alice", "--lot", "1", "--json", *argv])
        return code, out.getvalue(), ask

    def setUp(self):
        super().setUp()
        self.device = SoftDevice()

    def test_cli_default_is_decision_sign_only(self):
        code, out, ask = self.run_cmd([])
        self.assertEqual(code, 0)
        entry = json.loads(out)["canon_entry"]
        self.assertEqual(entry["operations"], [dd.OPERATION])
        rule = dd.parse_declaration(ask.call_args.kwargs["question"])
        self.assertEqual(rule["operations"], [dd.OPERATION])
        self.assertIn("decision-sign", ask.call_args.kwargs["question"])

    def test_cli_enrolls_both_and_refuses_unknown_operation(self):
        code, out, ask = self.run_cmd(["--operations", "decision-sign,mandate-set"])
        self.assertEqual(code, 0)
        entry = json.loads(out)["canon_entry"]
        self.assertEqual(entry["operations"], [dd.OPERATION, dd.OPERATION_MANDATE])
        rule = dd.parse_declaration(ask.call_args.kwargs["question"])
        self.assertEqual(rule["approver"], ALICE)
        self.assertEqual(rule["operations"], [dd.OPERATION, dd.OPERATION_MANDATE])
        self.assertIn("mandate-set", ask.call_args.kwargs["question"])
        with self.assertRaises(dd.DeviceError):
            self.run_cmd(["--operations", "prod-deploy"])


class NotAfterJcsTest(unittest.TestCase):
    """not_after lu en base (numeric -> float) : clair haché en JCS."""

    def test_integral_not_after_is_an_integer_in_the_content(self):
        from ameesh import mandates
        from ameesh.modules.nexlink import mandate_relay as relay
        row = {"state": "actif", "families": ["courante"], "seq": 3,
               "not_after": 1767225600.0, "applied_ts": 1767139200.5}
        snap = mandates._state_snapshot("human:x", row, ("courante",))
        self.assertIs(type(snap["not_after"]), int)
        self.assertIn(b'"not_after":1767225600,', relay._content_json(
            relay.state_content(snap)))
        row["not_after"] = 1767225600.25
        self.assertEqual(mandates._state_snapshot(
            "human:x", row, ("courante",))["not_after"], 1767225600.25)

# SPDX-License-Identifier: AGPL-3.0-only
"""#11711 (A1 de #11706) : le mandat signé de l'avatar délégué — reçu
`mandate` (device-es256, mandate-set), journal `avatar_mandates` à seq
monotone, relu à chaque signature déléguée."""
from __future__ import annotations

import os
import threading
import time
import uuid
from unittest import mock

from ameesh import decision_device as dd, decisions, mandates, receipts

from .support import scaled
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


class DelegatedAnswerRaceTest(_Mandate):
    """#11711 (relecture B de concurrence) : le mandat est relu sous le verrou
    partagé par approbateur, dans la transaction qui signe et clôture ;
    `mandates.apply` tient le verrou exclusif. Une suspension en cours est
    donc attendue puis vue, et une suspension qui arrive pendant la signature
    attend que celle-ci soit validée."""

    def setUp(self):
        super().setUp()
        if not hasattr(self.db, "conn"):
            # Pilote psql : un backend par requête, pg_backend_pid ne désigne
            # pas la connexion qui attend le verrou ; l'attente n'est pas
            # observable. Couvert par la part psycopg.
            self.skipTest("course de verrous observable sous psycopg seulement")
        from ameesh import authority, signing
        self.private, public, _ = signing.write_keypair(
            os.path.join(self.tmp, "keys"), "alice")
        authority.register_human_key(self.db, ALICE, signing.read_public(public),
                                     role="owner")
        self.signer = {"by": "delegated", "agent": "bureau", "delegation": "§10",
                       "decision": 272525}
        self.who = decisions.Answerer(ALICE, "cli")

    def _signed_question(self):
        return self.ask(category="courante", needs_signature=True)

    def _delegated_answer(self, db, view):
        with mock.patch.object(decisions, "delegated_answerer",
                               return_value=(self.who, self.signer)), \
                mock.patch.object(decisions, "check_delegation", return_value=None):
            return decisions.answer(
                self.cfg, db, view["id"], "a", human=ALICE, channel="cli",
                signer=self.signer, key_path=self.private)

    def _wait_blocked(self, pid: int, mode: str) -> bool:
        """État, pas durée : la connexion `pid` attend un verrou `mode`."""
        deadline = time.time() + scaled(10)
        while time.time() < deadline:
            if self.db.query(
                    "SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
                    " AND NOT granted AND pid = %s AND mode = %s", (pid, mode)):
                return True
            time.sleep(0.05)
        return False

    def test_suspension_in_flight_is_waited_then_refuses_delegated_answer(self):
        view = self._signed_question()
        receipt = self.device.receipt(mandate_request(1, "suspendu"))
        in_apply, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_verify = receipts.verify_receipt
        suspend_errors, answer_errors, answers = [], [], []
        pids, started = {}, threading.Event()

        def paused_verify(*args, **kwargs):
            if kwargs.get("kind") == "mandate":
                in_apply.set()
                release.wait(timeout=scaled(10))
            return real_verify(*args, **kwargs)

        def suspender():
            db = self.connect()
            try:
                mandates.apply(self.cfg, db, receipt, by="test")
            except Exception as exc:  # noqa: BLE001 - remonté par le test
                suspend_errors.append(exc)
            finally:
                db.close()

        def answerer():
            db = self.connect()
            try:
                pids["answer"] = db.query(
                    "SELECT pg_backend_pid() AS pid")[0]["pid"]
                started.set()
                answers.append(self._delegated_answer(db, view))
            except Exception as exc:  # noqa: BLE001
                answer_errors.append(exc)
            finally:
                db.close()

        with mock.patch.object(receipts, "verify_receipt", paused_verify):
            suspension = threading.Thread(target=suspender, daemon=True)
            suspension.start()
            self.assertTrue(in_apply.wait(timeout=scaled(10)),
                            "l'application du mandat n'a pas pris le verrou")
            answer = threading.Thread(target=answerer, daemon=True)
            answer.start()
            self.assertTrue(started.wait(timeout=scaled(10)))
            self.assertTrue(self._wait_blocked(pids["answer"], "ShareLock"),
                            "la signature déléguée n'attend pas le verrou du mandat")
            release.set()
            suspension.join(timeout=scaled(15))
            answer.join(timeout=scaled(15))
        self.assertFalse(suspension.is_alive())
        self.assertFalse(answer.is_alive())
        self.assertEqual(suspend_errors, [])
        self.assertEqual(answers, [])
        self.assertEqual(len(answer_errors), 1, answer_errors)
        self.assertIsInstance(answer_errors[0], decisions.DecisionError)
        self.assertIn("suspended", str(answer_errors[0]))
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")
        self.assertEqual(mandates.effective(self.cfg, self.db, ALICE)["state"],
                         "suspendu")

    def test_suspension_waits_for_delegated_signature_in_progress(self):
        view = self._signed_question()
        receipt = self.device.receipt(mandate_request(1, "suspendu"))
        in_sign, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_sign = decisions._sign
        sign_errors, suspend_errors, answers = [], [], []
        pids, started = {}, threading.Event()

        def paused_sign(*args, **kwargs):
            proof = real_sign(*args, **kwargs)
            in_sign.set()
            release.wait(timeout=scaled(10))
            return proof

        def answerer():
            db = self.connect()
            try:
                answers.append(self._delegated_answer(db, view))
            except Exception as exc:  # noqa: BLE001
                sign_errors.append(exc)
            finally:
                db.close()

        def suspender():
            db = self.connect()
            try:
                pids["suspend"] = db.query(
                    "SELECT pg_backend_pid() AS pid")[0]["pid"]
                started.set()
                mandates.apply(self.cfg, db, receipt, by="test")
            except Exception as exc:  # noqa: BLE001
                suspend_errors.append(exc)
            finally:
                db.close()

        with mock.patch.object(decisions, "_sign", paused_sign):
            answer = threading.Thread(target=answerer, daemon=True)
            answer.start()
            self.assertTrue(in_sign.wait(timeout=scaled(10)),
                            "la signature déléguée n'a pas atteint _sign")
            suspension = threading.Thread(target=suspender, daemon=True)
            suspension.start()
            self.assertTrue(started.wait(timeout=scaled(10)))
            self.assertTrue(self._wait_blocked(pids["suspend"], "ExclusiveLock"),
                            "l'application du mandat ne cède pas au verrou partagé")
            self.assertEqual(self.db.query(
                "SELECT count(*)::int AS n FROM avatar_mandates")[0]["n"], 0)
            release.set()
            answer.join(timeout=scaled(15))
            suspension.join(timeout=scaled(15))
        self.assertFalse(answer.is_alive())
        self.assertFalse(suspension.is_alive())
        self.assertEqual(sign_errors, [])
        self.assertEqual(suspend_errors, [])
        self.assertEqual(len(answers), 1)
        self.assertEqual(decisions.get(self.db, view["id"])["state"], "answered")
        self.assertEqual(mandates.effective(self.cfg, self.db, ALICE)["state"],
                         "suspendu")


class RelayTest(_Mandate):
    def setUp(self):
        super().setUp()
        import tempfile
        from ameesh.modules.nexlink import decision_answers as da
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.key_path = os.path.join(tmp, "answer.key")
        self.public = da.init_key(self.key_path)
        self.private = da.load_key(self.key_path)

    def sealed(self, request, mandate_id=None):
        from ameesh.modules.nexlink import mandate_relay as relay
        return relay.seal(self.public, mandate_id=mandate_id or str(uuid.uuid4()),
                          receipt=self.device.receipt(request))

    def test_fetch_apply_and_ack(self):
        import json
        from types import SimpleNamespace
        from ameesh.modules.nexlink import notify as channel_mod
        suspend = self.sealed(mandate_request(2, "suspendu"))
        late = self.sealed(mandate_request(1, "actif"))
        calls = []

        def call(_sender, _channel, method, path, payload, _timeout):
            calls.append((method, path, payload))
            body = ({"mandates": [suspend, late, {"v": 1}]} if method == "GET"
                    else {"ok": True})
            return json.dumps(body).encode("utf-8")

        channel = SimpleNamespace(name="nexlink", options={
            "mandates": True, "answer_key_file": self.key_path, "timeout": 5})
        self.assertTrue(channel_mod.mandates_enabled(channel))
        self.assertFalse(channel_mod.mandates_enabled(
            SimpleNamespace(options={"mandates": True})))
        with mock.patch.object(channel_mod, "signed_call", side_effect=call):
            outcomes = channel_mod.fetch_mandates(SimpleNamespace(timeout=5), channel,
                                                  self.cfg, self.db, time.time())
        self.assertEqual([(o["result"], o["code"]) for o in outcomes],
                         [("applied", "applied"), ("refused", "stale_seq"),
                          ("refused", "format")])
        self.assertEqual(calls, [
            ("GET", "/mesh/alerts/mandates", None),
            ("POST", "/mesh/alerts/mandates/%s/result" % suspend["mandate_id"],
             {"result": "applied", "code": "applied", "seq": 2}),
            ("POST", "/mesh/alerts/mandates/%s/result" % late["mandate_id"],
             {"result": "refused", "code": "stale_seq", "seq": None})])
        self.assertIn("suspended", self.refusal())

    def test_same_mandate_id_idempotent_and_tamper_refused(self):
        from ameesh.modules.nexlink import mandate_relay as relay
        envelope = self.sealed(mandate_request(1))
        first = relay.apply(self.cfg, self.db, self.private, envelope)
        again = relay.apply(self.cfg, self.db, self.private, envelope)
        self.assertEqual((first["code"], again["code"]), ("applied", "applied"))
        self.assertEqual(again["reason"], "already applied")
        forged = dict(self.sealed(mandate_request(2)), approver="human:mallory")
        self.assertEqual(relay.apply(self.cfg, self.db, self.private, forged)["code"],
                         "format")
        outside = self.sealed(mandate_request(3, families=["prod"]))
        self.assertEqual(relay.apply(self.cfg, self.db, self.private, outside)["code"],
                         "family")


class DelegationsListTest(_Mandate):
    def delegated_answer(self):
        from ameesh import authority, signing
        private, public, _ = signing.write_keypair(os.path.join(self.tmp, "keys"), "alice")
        authority.register_human_key(self.db, ALICE, signing.read_public(public), role="owner")
        view = self.ask(category="courante", needs_signature=True)
        signer = {"by": "delegated", "agent": "bureau", "delegation": "§10",
                  "decision": 272525}
        who = decisions.Answerer(ALICE, "cli")
        with mock.patch.object(decisions, "delegated_answerer", return_value=(who, signer)), \
                mock.patch.object(decisions, "check_delegation", return_value=None):
            decisions.answer(self.cfg, self.db, view["id"],
                             "a — saisi par le bureau, délégation §10, #272525",
                             human=ALICE, channel="cli", signer=signer, key_path=private)
        return view

    def test_list_and_sealed_envelope(self):
        import json
        from ameesh.modules.nexlink import alerts, mandate_relay as relay
        from ameesh import notify as core
        view = self.delegated_answer()
        listed = mandates.delegated_signatures(self.db, since_ts=0)
        self.assertEqual(len(listed), 1)
        entry = listed[0]
        self.assertEqual((entry["decision"], entry["signer"], entry["approver"],
                          entry["family"]), (view["id"], "bureau", ALICE,
                                             mandates.FAMILY_STAGING))
        self.assertTrue(entry["motif"])
        owner_private = os.urandom(32)
        from ameesh.modules.nexlink import decision_answers as da
        account = str(uuid.uuid4())
        keys = {"account_id": account, "keys": [
            {"key_id": "k1", "gen": 1, "public_key": da.public_of(owner_private)}]}
        envelope = relay.delegation_envelope(entry, keys, iso_utc=core.iso_utc)
        self.assertEqual((envelope["kind"], envelope["state"]), ("delegation", "signed"))
        self.assertIsNone(relay.delegation_envelope(entry, {"keys": []},
                                                    iso_utc=core.iso_utc))
        cek = alerts.unwrap_from_x25519(owner_private, alerts.WrapContext(account, 1),
                                        alerts.b64d(envelope["wraps"][0]["wrap"]))
        plain = json.loads(alerts.open_content(
            cek, alerts.b64d(envelope["nonce"]), alerts.b64d(envelope["ciphertext"]),
            relay.delegation_aad(envelope["alert_id"], envelope["occurred_at"],
                                 envelope["subject_id"])))
        self.assertEqual((plain["decision"], plain["signer"], plain["option"]),
                         (view["id"], "bureau", entry["option"]))

    def test_decide_delegations_command(self):
        import contextlib
        import io
        import json
        self.delegated_answer()
        self.apply(mandate_request(1, families=[mandates.FAMILY_COURANTE]))
        out = io.StringIO()
        with mock.patch.object(decisions.config_mod, "load", return_value=self.cfg), \
                mock.patch.object(decisions, "_open", return_value=self.db), \
                mock.patch.object(self.db, "close"), contextlib.redirect_stdout(out):
            code = decisions.main(["delegations", "--human", "alice", "--json"])
        self.assertEqual(code, 0)
        shown = json.loads(out.getvalue())
        self.assertEqual(shown["mandate"]["families"], [mandates.FAMILY_COURANTE])
        self.assertEqual(len(shown["delegations"]), 1)


class NotifierHookTest(__import__("unittest").TestCase):
    """La passe du notificateur relève les mandats puis publie les signatures
    déléguées de chaque approbateur, une fois."""

    def test_fetch_then_publish_per_approver(self):
        import types
        from ameesh import notify
        calls = []
        fake = types.SimpleNamespace(
            mandates_enabled=lambda channel: True,
            fetch_mandates=lambda sender, channel, cfg, db, now:
            calls.append(("fetch", channel.name)) or [],
            publish_delegations=lambda sender, channel, entries, ledger, now:
            calls.append(("publish", channel.name, [e["decision"] for e in entries]))
            or len(entries))
        ncfg = notify.parse_config({
            "routes": {"human:owner": ["d"], "human:autre": ["d2"]},
            "channels": {"d": {"type": "desktop"}, "d2": {"type": "desktop"}}})
        notifier = types.SimpleNamespace(
            ncfg=ncfg, cfg=None, dry_run=False, state={}, sender=notify.Sender(env={}),
            delivery_dirty=False, log=lambda text: None,
            _hold_tripped=lambda: False, _effects_open=lambda: True)
        listed = [{"decision": 1, "approver": "human:owner"},
                  {"decision": 2, "approver": "human:autre"}]
        with mock.patch.object(notify, "channel_provider", return_value=fake), \
                mock.patch.object(mandates, "delegated_signatures", return_value=listed):
            notify.Notifier._avatar_mandates(notifier, object(), 1_800_000_000.0)
        self.assertEqual(sorted(calls), [("fetch", "d"), ("fetch", "d2"),
                                         ("publish", "d", [1]), ("publish", "d2", [2])])
        self.assertTrue(notifier.delivery_dirty)
        self.assertIn("delegation_feed", notifier.state)

    def test_no_channel_enabled_reads_nothing(self):
        import types
        from ameesh import notify
        fake = types.SimpleNamespace(mandates_enabled=lambda channel: False,
                                     fetch_mandates=lambda *a: self.fail("fetched"),
                                     publish_delegations=lambda *a: self.fail("published"))
        ncfg = notify.parse_config({"routes": {"human:owner": ["d"]},
                                    "channels": {"d": {"type": "desktop"}}})
        notifier = types.SimpleNamespace(
            ncfg=ncfg, cfg=None, dry_run=False, state={}, sender=notify.Sender(env={}),
            delivery_dirty=False, log=lambda text: None,
            _hold_tripped=lambda: False, _effects_open=lambda: True)
        with mock.patch.object(notify, "channel_provider", return_value=fake), \
                mock.patch.object(mandates, "delegated_signatures",
                                  side_effect=AssertionError("read")):
            notify.Notifier._avatar_mandates(notifier, object(), 1_800_000_000.0)
        self.assertEqual(notifier.state, {})

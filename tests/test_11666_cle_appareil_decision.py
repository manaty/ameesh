# SPDX-License-Identifier: AGPL-3.0-only
"""#11666 (cadrage #11664, A2) : enrôler et révoquer la clé d'appareil de
décision de l'owner (device-es256, opération decision-sign)."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import canon as canon_mod, decision_device as dd, decisions, storage

from .support import PgTestCase, apply_authenticators
from .webauthn_soft import SoftDevice

ALICE = "human:alice"
COMMIT = "c" * 40


def member(*entries: dict) -> dict:
    return {"title": "alice", "canon_ref": "members/alice.md@%s" % COMMIT,
            "authenticators": list(entries)}


def signed_view(device: SoftDevice, *, fp: str | None = None, option=dd.OPTION_ENROLL,
                by=ALICE, signed_by=decisions.SIGNED_BY_OWNER, **kw) -> dict:
    fp = fp or dd.fingerprint(device.public_key())
    view = {"id": 4242, "state": "answered", "needs_signature": True,
            "question": dd.question(ALICE, device.credential_id, fp),
            "answer": {"option": option, "by": by, "signer": {"by": signed_by},
                       "proof": {"signed_by": signed_by}}}
    view.update(kw)
    return view


class RegistryTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE authenticators RESTART IDENTITY CASCADE")
        self.device = SoftDevice()

    def entry(self, decision=4242, operations=(dd.OPERATION,)) -> dict:
        entry = self.device.entry()
        if operations is not None:
            entry["operations"] = list(operations)
        if decision is not None:
            entry["enrollment_decision"] = decision
        return entry

    def sync(self, entry, view=None, valid=True):
        with mock.patch.object(decisions, "get", return_value=view), \
                mock.patch.object(decisions, "require_current", return_value=None), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(valid, "" if valid else "bad signature")):
            return apply_authenticators(self.db, [member(entry)])

    def row(self):
        rows = [r for r in storage.of(self.db).authenticators.registered(
            approver=ALICE, include_revoked=True)
            if r["credential_id"] == self.device.credential_id]
        return rows[-1] if rows else None

    def test_enrolment_with_owner_proof_names_decision_sign(self):
        result = self.sync(self.entry(), signed_view(self.device))
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.row()["accord_operations"], [dd.OPERATION])
        live = dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION)
        self.assertEqual(live["facade"], dd.FACADE)

    def test_enrolment_without_proof_is_refused(self):
        result = self.sync(self.entry(decision=None), None)
        self.assertTrue(any("device enrollment refused" in e for e in result["errors"]))
        self.assertIsNone(self.row())
        self.assertEqual(result["frozen"], [])      # le reste du membre s'applique

    def test_every_doubtful_proof_is_refused(self):
        other = dd.fingerprint(SoftDevice().public_key())
        cases = {
            "other fingerprint": (signed_view(self.device, fp=other), True),
            "refused option": (signed_view(self.device, option=dd.OPTION_REFUSE), True),
            "avatar": (signed_view(self.device, signed_by=decisions.SIGNED_BY_AVATAR), True),
            "other human": (signed_view(self.device, by="human:bob"), True),
            "pending": (signed_view(self.device, state="pending"), True),
            "unsigned": (signed_view(self.device, needs_signature=False), True),
            "invalid owner signature": (signed_view(self.device), False),
            "not an enrolment": (signed_view(self.device, question="Autre chose"), True),
        }
        for name, (view, valid) in cases.items():
            with self.subTest(name):
                result = self.sync(self.entry(), view, valid)
                self.assertTrue(any("device enrollment refused" in e
                                    for e in result["errors"]), result["errors"])
                self.assertIsNone(self.row())

    def test_unproven_operation_does_not_upgrade_an_enrolled_device(self):
        self.sync(self.entry(decision=None, operations=None))
        self.assertEqual(self.row()["accord_operations"], [])
        self.sync(self.entry(decision=None))
        self.assertEqual(self.row()["accord_operations"], [])
        self.assertIsNone(self.row()["revoked_ts"])
        with self.assertRaises(dd.DeviceError):
            dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION)

    def test_decision_sign_key_is_never_admitted_on_a_device(self):
        result = self.sync(self.entry(operations=[dd.OPERATION_KEY]),
                           signed_view(self.device))
        self.assertTrue(any("decision-sign-key is never admitted" in e
                            for e in result["errors"]), result["errors"])
        self.assertIsNone(self.row())
        self.sync(self.entry(), signed_view(self.device))
        with self.assertRaisesRegex(dd.DeviceError, "never signed from a device"):
            dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION_KEY)

    def test_revocation_is_immediate_and_final(self):
        self.sync(self.entry(), signed_view(self.device))
        fp = dd.fingerprint(self.device.public_key())
        done = dd.revoke(self.db, "sha256:" + fp, by="human:alice")
        self.assertEqual([r["credential_id"] for r in done], [self.device.credential_id])
        with self.assertRaisesRegex(dd.DeviceError, "revoked"):
            dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION)
        # le canon porte encore l'entrée : jamais réenrôlée
        result = self.sync(self.entry(), signed_view(self.device))
        self.assertTrue(any("was revoked" in e for e in result["errors"]), result["errors"])
        self.assertIsNotNone(self.row()["revoked_ts"])
        self.assertEqual(dd.revoke(self.db, fp, by="human:alice"), [])


    def test_revoke_then_canon_sync_cycle(self):
        """Revue ameesh-cx2 : révoquer, retirer du canon, resynchroniser."""
        kept = SoftDevice()
        self.sync(self.entry(), signed_view(self.device))
        fp = dd.fingerprint(self.device.public_key())
        dd.revoke(self.db, fp, by="human:alice")
        card = "---\ntitle: alice\nauthenticators: %s\n---\n" % dd.json.dumps(
            [self.entry(), kept.entry()])
        new = dd.card_without(card, self.device.credential_id)
        entries = canon_mod.load_yaml(canon_mod.split_frontmatter(new))["authenticators"]
        self.assertEqual([e["credential_id"] for e in entries], [kept.credential_id])
        with mock.patch.object(decisions, "get", return_value=None):
            result = apply_authenticators(self.db, [member(*entries)])
        self.assertEqual(result["errors"], [])
        self.assertIsNotNone(self.row()["revoked_ts"])
        with self.assertRaisesRegex(dd.DeviceError, "revoked"):
            dd.check_signer(self.db, ALICE, self.device.credential_id, dd.OPERATION)


CARD = """---
type: Member
title: alice
# commentaire gardé
authenticators:
  - facade: device-es256
    credential_id: device:one
    public_key: AAAA
  # une passkey
  - {facade: webauthn, credential_id: pk, public_key: BBBB}

github: alice
---
Corps.
"""


class CanonRemovalTest(unittest.TestCase):
    def test_card_without_keeps_everything_else(self):
        new = dd.card_without(CARD, "device:one")
        data = canon_mod.load_yaml(canon_mod.split_frontmatter(new))
        self.assertEqual([e["credential_id"] for e in data["authenticators"]], ["pk"])
        self.assertEqual((data["github"], data["title"]), ("alice", "alice"))
        self.assertIn("# commentaire gardé", new)
        self.assertTrue(new.endswith("---\nCorps.\n"))
        self.assertIsNone(dd.card_without(CARD, "device:absent"))
        with self.assertRaises(dd.DeviceError):
            dd.card_without("---\ntitle: x\n---\n", "device:one")

    def test_removal_pull_request_from_the_canonical_revision(self):
        def git(*argv, cwd=None):
            subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True)

        with tempfile.TemporaryDirectory() as tmp:
            origin, clone = os.path.join(tmp, "origin.git"), os.path.join(tmp, "clone")
            git("init", "--quiet", "--bare", "-b", "main", origin)
            git("clone", "--quiet", origin, clone)
            os.makedirs(os.path.join(clone, "membres"))
            with open(os.path.join(clone, "membres", "alice.md"), "w") as handle:
                handle.write(CARD)
            git("add", ".", cwd=clone)
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m",
                "card", cwd=clone)
            git("push", "--quiet", "origin", "HEAD:main", cwd=clone)
            calls = []

            def run(argv, *, cwd=None, stdin=None):
                calls.append(argv)
                if argv[0] == "gh":
                    return "https://example.invalid/pr/1"
                if argv[:3] == ["git", "-C", argv[2]] and "commit" in argv:
                    argv = argv[:3] + ["-c", "user.name=t", "-c", "user.email=t@t"] + argv[3:]
                return dd._run(argv, cwd=cwd, stdin=stdin)

            found = (SimpleNamespace(repo=clone, rev="origin/main"),
                     SimpleNamespace(path="membres/alice.md"))
            with mock.patch.object(dd, "_card_of", return_value=found), \
                    mock.patch.dict(os.environ, {"TMPDIR": tmp}):
                out = dd.propose_canon_removal(
                    None, {"approver": ALICE, "credential_id": "device:one"}, "ab" * 32,
                    run=run)
            self.assertEqual(out["status"], "proposed")
            self.assertEqual(out["branch"], "device-revoke/" + "ab" * 8)
            shown = subprocess.run(
                ["git", "-C", origin, "show", out["branch"] + ":membres/alice.md"],
                capture_output=True, text=True, check=True).stdout
            self.assertNotIn("device:one", shown)
            self.assertIn("pk", shown)
            self.assertEqual(sorted(os.listdir(tmp)), ["clone", "origin.git"])


class PureTest(unittest.TestCase):
    def test_operations_only_on_device_keys(self):
        self.assertEqual(dd.normalize_operations(dd.FACADE, None), [])
        self.assertEqual(dd.normalize_operations(dd.FACADE, [dd.OPERATION]), [dd.OPERATION])
        for facade, value in (("ed25519", [dd.OPERATION]), ("webauthn", [dd.OPERATION]),
                              (dd.FACADE, ["prod-deploy"]), (dd.FACADE, [dd.OPERATION] * 2),
                              (dd.FACADE, dd.OPERATION), (dd.FACADE, [dd.OPERATION_KEY])):
            with self.subTest(facade=facade, value=value), self.assertRaises(ValueError):
                dd.normalize_operations(facade, value)

    def test_signer_gate(self):
        row = {"facade": dd.FACADE, "accord_operations": [dd.OPERATION], "revoked_ts": None}
        self.assertIsNone(dd.signer_refusal(row, dd.OPERATION))
        self.assertIn("never signed", dd.signer_refusal(row, dd.OPERATION_KEY))
        self.assertIn("names no decision-sign",
                      dd.signer_refusal(dict(row, accord_operations=[]), dd.OPERATION))
        self.assertIn("revoked", dd.signer_refusal(dict(row, revoked_ts=1.0), dd.OPERATION))
        self.assertIn("not a device", dd.signer_refusal(dict(row, facade="ed25519"),
                                                        dd.OPERATION))

    def test_declaration_is_exact(self):
        fp = "ab" * 32
        q = dd.question(ALICE, "device:x", fp)
        self.assertEqual(dd.parse_declaration(q)["fingerprint"], fp)
        self.assertIsNone(dd.parse_declaration("Une question"))
        for bad in (q + "\n" + dd.declaration(ALICE, "device:x", fp),
                    q.replace("sha256:" + fp, "sha256:" + fp[:-1])):
            with self.subTest(bad=bad), self.assertRaises(dd.DeviceError):
                dd.parse_declaration(bad)
        self.assertEqual(dd.normalize_fingerprint("SHA256:" + fp.upper()), fp)


if __name__ == "__main__":
    unittest.main()

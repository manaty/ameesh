# SPDX-License-Identifier: AGPL-3.0-only
"""#11666 (cadrage #11664, A2) : enrôler et révoquer la clé d'appareil de
décision de l'owner (device-es256, opération decision-sign)."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import (canon as canon_mod, decision_device as dd, decisions, registry,
                    storage, work)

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

    def test_revoked_fingerprint_is_refused_even_without_operations(self):
        """Revue mty-amh-docs-01 : une fiche resynchronisée sans `operations`
        (champ retiré ou version antérieure) ne réenrôle jamais une empreinte
        révoquée : la ligne révoquée ne bloque pas l'INSERT actif."""
        self.sync(self.entry(), signed_view(self.device))
        fp = dd.fingerprint(self.device.public_key())
        dd.revoke(self.db, fp, by="human:alice")
        result = self.sync(self.entry(decision=None, operations=None))
        self.assertTrue(any("was revoked" in e for e in result["errors"]),
                        result["errors"])
        rows = [r for r in storage.of(self.db).authenticators.registered(
            approver=ALICE, include_revoked=True)
            if r["credential_id"] == self.device.credential_id]
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["revoked_ts"])
        active = [r for r in storage.of(self.db).authenticators.registered(
            approver=ALICE, include_revoked=False)
            if r["credential_id"] == self.device.credential_id]
        self.assertEqual(active, [])

    def test_revoked_rows_lists_command_revocations_for_retry(self):
        self.sync(self.entry(), signed_view(self.device))
        fp = dd.fingerprint(self.device.public_key())
        self.assertEqual(dd.revoked_rows(self.db, fp), [])
        dd.revoke(self.db, fp, by="human:alice")
        self.assertEqual(
            [(row["approver"], row["credential_id"])
             for row in dd.revoked_rows(self.db, fp)],
            [(ALICE, self.device.credential_id)])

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
            self.assertEqual(out["branch"], dd.removal_branch("ab" * 32, "device:one"))
            shown = subprocess.run(
                ["git", "-C", origin, "show", out["branch"] + ":membres/alice.md"],
                capture_output=True, text=True, check=True).stdout
            self.assertNotIn("device:one", shown)
            self.assertIn("pk", shown)
            self.assertEqual(sorted(os.listdir(tmp)), ["clone", "origin.git"])

    def _canon_repo(self, tmp):
        def git(*argv, cwd=None):
            subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True)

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
        found = (SimpleNamespace(repo=clone, rev="origin/main"),
                 SimpleNamespace(path="membres/alice.md"))
        return origin, found

    def test_retry_after_push_succeeded_and_pull_request_failed(self):
        """Revue ameesh-cx2 : un push réussi suivi d'un échec de création de
        PR se reprend sans réécrire la branche (le second push serait refusé)."""
        with tempfile.TemporaryDirectory() as tmp:
            origin, found = self._canon_repo(tmp)
            gh_calls = []

            def run(argv, *, cwd=None, stdin=None):
                if argv[0] == "gh":
                    gh_calls.append(list(argv[:3]))
                    if argv[:3] == ["gh", "pr", "create"] and gh_calls.count(
                            ["gh", "pr", "create"]) == 1:
                        raise dd.DeviceError("gh pr create failed: HTTP 502")
                    if argv[:3] == ["gh", "pr", "create"]:
                        return "https://example.invalid/pr/2"
                    if argv[:3] == ["gh", "pr", "list"]:
                        return "[]"
                if argv[:3] == ["git", "-C", argv[2]] and "commit" in argv:
                    argv = argv[:3] + ["-c", "user.name=t", "-c", "user.email=t@t"] + argv[3:]
                return dd._run(argv, cwd=cwd, stdin=stdin)

            with mock.patch.object(dd, "_card_of", return_value=found), \
                    mock.patch.dict(os.environ, {"TMPDIR": tmp}):
                with self.assertRaises(dd.DeviceError):
                    dd.propose_canon_removal(
                        None, {"approver": ALICE, "credential_id": "device:one"},
                        "ab" * 32, run=run)
                branch = dd.removal_branch("ab" * 32, "device:one")
                first = subprocess.run(
                    ["git", "-C", origin, "rev-parse", branch],
                    capture_output=True, text=True, check=True).stdout.strip()
                out = dd.propose_canon_removal(
                    None, {"approver": ALICE, "credential_id": "device:one"},
                    "ab" * 32, run=run)
                second = subprocess.run(
                    ["git", "-C", origin, "rev-parse", branch],
                    capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out["status"], "proposed")
            self.assertEqual(out["pr"], "https://example.invalid/pr/2")
            self.assertEqual(first, second)      # branche réutilisée telle quelle
            self.assertEqual(gh_calls, [["gh", "pr", "create"], ["gh", "pr", "list"],
                                        ["gh", "pr", "create"]])
            shown = subprocess.run(
                ["git", "-C", origin, "show", branch + ":membres/alice.md"],
                capture_output=True, text=True, check=True).stdout
            self.assertNotIn("device:one", shown)
            self.assertIn("pk", shown)

    def test_existing_open_pull_request_is_reused_after_create_error(self):
        """La PR a pu naître malgré l'erreur : on rend son URL au lieu d'échouer."""
        with tempfile.TemporaryDirectory() as tmp:
            origin, found = self._canon_repo(tmp)

            def run(argv, *, cwd=None, stdin=None):
                if argv[:3] == ["gh", "pr", "create"]:
                    raise dd.DeviceError("gh pr create failed: HTTP 502")
                if argv[:3] == ["gh", "pr", "list"]:
                    return '[{"url": "https://example.invalid/pr/3"}]'
                if argv[:3] == ["git", "-C", argv[2]] and "commit" in argv:
                    argv = argv[:3] + ["-c", "user.name=t", "-c", "user.email=t@t"] + argv[3:]
                return dd._run(argv, cwd=cwd, stdin=stdin)

            with mock.patch.object(dd, "_card_of", return_value=found), \
                    mock.patch.dict(os.environ, {"TMPDIR": tmp}):
                out = dd.propose_canon_removal(
                    None, {"approver": ALICE, "credential_id": "device:one"},
                    "cd" * 32, run=run)
            self.assertEqual(out["status"], "proposed")
            self.assertEqual(out["pr"], "https://example.invalid/pr/3")


class EnrollCommandTest(PgTestCase):
    """Revue mty-amh-docs-01 : le défaut de `--human` est l'owner du lot/de la
    décision (même résolution que `decisions.ask`), jamais l'utilisateur Unix
    du processus (`human:ameesh` sur un hôte d'agent)."""

    def setUp(self):
        super().setUp()
        self.device = SoftDevice()
        self.ask = mock.Mock(return_value={"id": 77})
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host)
        self.lot = work.add(self.db, title="enrôlement", assignee="orch")
        self.cfg = dataclasses.replace(self.cfg, notify={}, humans="")

    def run_cmd(self, argv, *, cfg=None):
        db = self.db

        class Proxy:
            def __getattr__(self, name):
                return getattr(db, name)

            def close(self):
                pass

        binding = SimpleNamespace(ok=True, name="orch", reason="")
        out = io.StringIO()
        with mock.patch("ameesh.db.open_db", return_value=Proxy()), \
                mock.patch("ameesh.identity.resolve_binding", return_value=binding), \
                mock.patch("ameesh.decisions.ask", self.ask), \
                mock.patch.object(decisions, "current_human",
                                  side_effect=AssertionError("Unix user read")), \
                contextlib.redirect_stdout(out):
            return dd.cmd_enroll(cfg or self.cfg, argv)

    def argv(self, *extra):
        return ["--public-key", self.device.public_key(),
                "--credential-id", self.device.credential_id, *extra]

    def approver(self):
        self.ask.assert_called_once()
        return dd.parse_declaration(self.ask.call_args.kwargs["question"])["approver"]

    def test_default_owner_comes_from_the_lot_card_not_the_unix_user(self):
        packages = storage.of(self.db).packages
        packages.upsert({"id": "E1", "kind": "epic", "title": "epic",
                         "responsible": "human:smichea", "canon_ref": "plan/e1.md",
                         "team": "ameesh"})
        self.db.execute("UPDATE work_items SET package_id = 'E1' WHERE id = %s",
                        (self.lot["id"],))
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'orch'",
                        ("human:other",))
        self.assertEqual(self.run_cmd(self.argv("--lot", str(self.lot["id"]))), 0)
        self.assertEqual(self.approver(), "human:smichea")

    def test_new_lot_default_owner_comes_from_request_owner(self):
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'orch'",
                        ("human:smichea",))
        self.assertEqual(self.run_cmd(self.argv("--new-lot", "DEC-1")), 0)
        self.assertEqual(self.approver(), "human:smichea")

    def test_explicit_human_overrides_the_resolution(self):
        self.assertEqual(
            self.run_cmd(self.argv("--human", "human:bob",
                                   "--lot", str(self.lot["id"]))), 0)
        self.assertEqual(self.approver(), "human:bob")

    def test_no_resolvable_owner_refuses_and_asks_for_human(self):
        self.db.execute("UPDATE agent_registry SET responsible = NULL WHERE name = 'orch'")
        with self.assertRaises(dd.DeviceError) as caught:
            self.run_cmd(self.argv("--lot", str(self.lot["id"])))
        self.assertIn("--human", str(caught.exception))
        self.ask.assert_not_called()


class RevokeCommandTest(unittest.TestCase):
    """Revue ameesh-cx2/mty-amh-docs-01 : un échec de la PR du canon après la
    révocation du registre se retente au prochain `decide device revoke`."""

    def test_revoke_retries_canon_removal_after_a_failed_pr(self):
        fp = "ab" * 32
        rows = [{"id": 3, "approver": ALICE, "credential_id": "device:one",
                 "canon": ""}]
        calls = []

        def propose(cfg, row, fingerprint):
            calls.append((row["credential_id"], fingerprint))
            if len(calls) == 1:
                raise dd.DeviceError("git push failed")
            return {"status": "proposed", "branch": "device-revoke/abababababababab",
                    "path": "members/alice.md", "pr": "https://example.invalid/pr/1"}

        db = mock.Mock()
        with mock.patch("ameesh.db.open_db", return_value=db), \
                mock.patch.object(dd, "revoke", return_value=[]), \
                mock.patch.object(dd, "revoked_rows", return_value=rows), \
                mock.patch.object(dd, "propose_canon_removal", side_effect=propose), \
                mock.patch.object(decisions, "current_human", return_value=ALICE), \
                contextlib.redirect_stderr(io.StringIO()):
            with contextlib.redirect_stdout(io.StringIO()):
                first = dd.cmd_revoke(object(), [fp])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                second = dd.cmd_revoke(object(), [fp])
        self.assertEqual((first, second), (1, 0))
        self.assertEqual(calls, [("device:one", fp), ("device:one", fp)])
        self.assertIn("already revoked", out.getvalue())


class SharedKeyRemovalTest(unittest.TestCase):
    """Revue ameesh-cx2 (#61033) : deux credentials d'une même clé."""

    CARD = CARD.replace("""  # une passkey""", """  - facade: device-es256
    credential_id: device:two
    public_key: AAAA
  # une passkey""")

    def test_each_credential_has_its_own_branch_and_retry(self):
        def git(*argv, cwd=None):
            subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True)

        def run(argv, *, cwd=None, stdin=None):
            if argv[:3] == ["gh", "pr", "create"]:
                return "https://example.invalid/pr/%s" % argv[argv.index("--head") + 1]
            if argv[:3] == ["gh", "pr", "list"]:
                return "[]"
            if argv[:2] == ["git", "-C"] and "commit" in argv:
                argv = argv[:3] + ["-c", "user.name=t", "-c", "user.email=t@t"] + argv[3:]
            return dd._run(argv, cwd=cwd, stdin=stdin)

        with tempfile.TemporaryDirectory() as tmp:
            origin, clone = os.path.join(tmp, "origin.git"), os.path.join(tmp, "clone")
            git("init", "--quiet", "--bare", "-b", "main", origin)
            git("clone", "--quiet", origin, clone)
            os.makedirs(os.path.join(clone, "membres"))
            with open(os.path.join(clone, "membres", "alice.md"), "w") as handle:
                handle.write(self.CARD)
            git("add", ".", cwd=clone)
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m",
                "card", cwd=clone)
            git("push", "--quiet", "origin", "HEAD:main", cwd=clone)
            found = (SimpleNamespace(repo=clone, rev="origin/main"),
                     SimpleNamespace(path="membres/alice.md"))
            fp = "ab" * 32
            with mock.patch.object(dd, "_card_of", return_value=found), \
                    mock.patch.dict(os.environ, {"TMPDIR": tmp}):
                for attempt in ("first", "retry"):
                    outs = {cred: dd.propose_canon_removal(
                        None, {"approver": ALICE, "credential_id": cred}, fp, run=run)
                        for cred in ("device:one", "device:two")}
                    with self.subTest(attempt):
                        self.assertEqual({o["status"] for o in outs.values()},
                                         {"proposed"}, outs)
                        self.assertEqual(len({o["branch"] for o in outs.values()}), 2)
            for cred, out in outs.items():
                shown = subprocess.run(
                    ["git", "-C", origin, "show", out["branch"] + ":membres/alice.md"],
                    capture_output=True, text=True, check=True).stdout
                creds = [e["credential_id"] for e in canon_mod.load_yaml(
                    canon_mod.split_frontmatter(shown))["authenticators"]]
                other = "device:two" if cred == "device:one" else "device:one"
                self.assertEqual(creds, [other, "pk"])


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

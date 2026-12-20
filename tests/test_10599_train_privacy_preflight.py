# SPDX-License-Identifier: AGPL-3.0-only
"""#10599 : le contrôle de confidentialité du train avant publication.

La garde du projet est déclarée par le contrat (`trusted_checks`) et ses
fichiers sont lus au **commit de base** du train, jamais dans l'arbre candidat.
Un rouge est attribué au delta propre du lot (arbre : ligne blâmée dans sa
plage ; messages : commit intermédiaire de sa plage). Une base déjà fautive,
un fichier de sync ou une preuve incomplète ne nomment aucun lot ; un rouge
nouveau non attribuable arrête la composition sans nommer de lot. Aucun nom
client n'apparaît dans la raison ni dans les journaux.
"""
from __future__ import annotations

import hashlib
import pathlib
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import train, train_ci, train_contracts, train_runtime
from .test_1467_train import MemoryPorts, row

ROOT = pathlib.Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "garde-confidentialite-clients.py"
GUARD_REL = "scripts/garde-confidentialite-clients.py"
PRINTS_REL = "tests/client_fingerprints.txt"
FAKE = "fakeclient"
FAKE2 = "otherclient"


def _fingerprint(name: str) -> str:
    return hashlib.sha256(("ameesh-client-literal:" + name).encode()).hexdigest()


class Contract:
    trusted_checks = train_contracts.TRUSTED_CHECKS

    def __iter__(self):
        return iter(())


class Repo:
    def __init__(self, root: pathlib.Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "banc")
        self.git("config", "user.email", "banc@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        (root / "tests").mkdir(exist_ok=True)
        shutil.copy(GUARD, root / GUARD_REL)
        self.write(PRINTS_REL, "fingerprint %s %d\n" % (_fingerprint(FAKE), len(FAKE))
                   + "fingerprint %s %d\n" % (_fingerprint(FAKE2), len(FAKE2)))
        self.write("pkg/base.txt", "base\n")
        self.commit("base")
        self.base = self.rev("HEAD")

    def git(self, *args: str, check=True) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", "-C", str(self.root), *args],
                              capture_output=True, text=True)
        if check and proc.returncode:
            raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr))
        return proc

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", ref).stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.rev("HEAD")

    def branch(self, name: str, edits: dict[str, str | None], *,
               base: str | None = None, message: str | None = None) -> str:
        self.git("checkout", "-q", "-b", name, base or self.base)
        for path, text in edits.items():
            if text is None:
                (self.root / path).unlink()
            else:
                self.write(path, text)
        tip = self.commit(message or name)
        self.git("checkout", "-q", "main")
        return tip

    def compose(self, tips: list[str], *, base: str | None = None,
                extra: tuple[dict[str, str], str] | None = None) -> str:
        base = base or self.base
        self.git("checkout", "-q", "-B", "integration", base)
        for tip in tips:
            self.git("merge", "-q", "--no-ff", "-m", "integration", tip)
        if extra is not None:
            for path, text in extra[0].items():
                self.write(path, text)
            self.commit(extra[1])
        head = self.rev("HEAD")
        self.git("checkout", "-q", "main")
        return head


def member(lot: int, sha: str) -> dict:
    item = row(lot)
    item["frozen_sha"] = sha
    return item


class PrivacyPreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="train-privacy-10599-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(pathlib.Path(self.tmp.name) / "repo")

    def plan(self, head: str, members: list[dict], base: str | None = None) -> dict:
        return dict(source="github.com/o/r", target="main",
                    base=base or self.repo.base, head=head,
                    members=members)

    def verdict(self, head, members, *, base=None, contract=None):
        return train_ci.privacy_preflight(
            str(self.repo.root), self.plan(head, members, base),
            contract if contract is not None else Contract(), members)

    def test_two_units_names_only_the_first_faulty_one(self):
        bad = self.repo.branch("lot/1-bad", {
            "tests/test_bad.py": "# %s\n" % FAKE,
            "pkg/a.txt": "a\n"})
        good = self.repo.branch("lot/2-good", {"pkg/b.txt": "b\n"})
        head = self.repo.compose([bad, good])
        members = [member(1, bad), member(2, good)]
        found, reason, status = self.verdict(head, members)
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertIn("tests/test_bad.py:1", reason)
        self.assertIn("#1", reason)
        self.assertNotIn(FAKE, reason)
        self.assertNotIn(_fingerprint(FAKE)[:12], reason)
        self.assertEqual(
            train_ci.deferred_privacy_member(
                str(self.repo.root), self.plan(head, members), Contract(), members)[0],
            found)
        faults, why = train_ci.privacy_check_faults(
            str(self.repo.root), self.plan(head, members), Contract(), members)
        self.assertEqual((list(faults), why), ([1], ""))

    def test_parses_ameesh_and_nexlink_guard_outputs(self):
        output = ("client-confidentiality: 3 forbidden mention(s) of the pilot client\n"
                  "  backend/src/a.ts:12 (232bea94b2f0)\n"
                  "%s.txt:path (cs:050b509e5da6)\n"
                  "  commit fba0fe6598ea message:3 (232bea94b2f0)\n"
                  "nom de client cité dans le dépôt public (#9934)\n"
                  "  src/x.py:4\n"
                  "  src/y.py (chemin)\n"
                  "  commit 2a064352e848:2\n" % FAKE)
        parsed = [(f["kind"], f["value"], f["line"], f["display"])
                  for f in train_ci._parse_findings(output)]
        self.assertEqual(parsed, [
            ("path", "backend/src/a.ts", 12, "backend/src/a.ts:12"),
            ("path", "%s.txt" % FAKE, 0,
             train_ci._masked_path("%s.txt" % FAKE, 0)),
            ("commit", "fba0fe6598ea", 3, "commit fba0fe6598ea:3"),
            ("path", "src/x.py", 4, "src/x.py:4"),
            ("path", "src/y.py", 0, train_ci._masked_path("src/y.py", 0)),
            ("commit", "2a064352e848", 2, "commit 2a064352e848:2"),
        ])
        displays = [entry[3] for entry in parsed]
        self.assertNotIn(FAKE, str(displays))
        self.assertNotIn("src/y.py", displays[4])

    def test_a_path_only_finding_names_the_lot_that_added_the_path(self):
        bad = self.repo.branch("lot/1-path", {"%s.txt" % FAKE: "clean\n"})
        good = self.repo.branch("lot/2-good", {"pkg/b.txt": "b\n"})
        head = self.repo.compose([bad, good])
        members = [member(1, bad), member(2, good)]
        found, reason, status = self.verdict(head, members)
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertNotIn(FAKE, reason)
        self.assertIn(train_ci._path_fingerprint("%s.txt" % FAKE), reason)
        self.assertIn("(chemin)", reason)
        deferred = train_ci.deferred_privacy_member(
            str(self.repo.root), self.plan(head, members), Contract(), members)
        self.assertEqual(deferred[0]["work_item_id"], 1)
        self.assertNotIn(FAKE, deferred[1])

    def test_a_path_finding_on_a_faulty_file_masks_the_path_too(self):
        bad = self.repo.branch(
            "lot/1-path-line", {"%s.txt" % FAKE: "# %s\n" % FAKE})
        head = self.repo.compose([bad])
        found, reason, status = self.verdict(head, [member(1, bad)])
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertNotIn(FAKE, reason)
        self.assertIn(train_ci._path_fingerprint("%s.txt" % FAKE), reason)

    def test_shared_file_line_is_blamed_on_the_lot_that_introduced_it(self):
        bad = self.repo.branch("lot/1-first", {"shared.txt": "ligne\n# %s\n" % FAKE})
        good = self.repo.branch("lot/2-second", {
            "shared.txt": "entête\nligne\n# %s\n" % FAKE}, base=bad)
        head = self.repo.compose([bad, good])
        found, reason, status = self.verdict(head, [member(1, bad), member(2, good)])
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertIn("shared.txt:3", reason)

    def test_replacement_on_the_same_line_names_the_replacing_lot_only(self):
        first = self.repo.branch("lot/1-first", {"shared.txt": "clean\n"})
        second = self.repo.branch("lot/2-second", {
            "shared.txt": "# %s\n" % FAKE}, base=first)
        head = self.repo.compose([first, second])
        found, reason, status = self.verdict(head, [member(1, first), member(2, second)])
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 2)
        self.assertIn("shared.txt:1", reason)

    def test_an_already_faulty_base_names_nobody(self):
        self.repo.write("legacy/old.txt", "# %s\n" % FAKE)
        self.repo.commit("base with old mention")
        base = self.repo.rev("HEAD")
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"}, base=base)
        head = self.repo.compose([good], base=base)
        found, reason, status = self.verdict(
            head, [member(1, good)], base=base)
        self.assertEqual(status, "green")
        self.assertIsNone(found)
        self.assertEqual(reason, "")

    def test_replacing_an_inherited_mention_on_the_same_line_is_attributed(self):
        self.repo.write("legacy/old.txt", "# %s\n" % FAKE)
        self.repo.commit("base with old mention")
        base = self.repo.rev("HEAD")
        bad = self.repo.branch("lot/1-replace", {
            "legacy/old.txt": "# %s\n" % FAKE2}, base=base)
        head = self.repo.compose([bad], base=base)
        found, reason, status = self.verdict(
            head, [member(1, bad)], base=base)
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertIn("legacy/old.txt:1", reason)
        self.assertNotIn(FAKE2, reason)

    def test_an_inherited_line_shifted_by_a_lot_names_nobody(self):
        self.repo.write("legacy/old.txt", "# %s\n" % FAKE)
        self.repo.commit("base with old mention")
        base = self.repo.rev("HEAD")
        good = self.repo.branch("lot/1-shift", {
            "legacy/old.txt": "entête\n# %s\n" % FAKE}, base=base)
        head = self.repo.compose([good], base=base)
        found, reason, status = self.verdict(
            head, [member(1, good)], base=base)
        self.assertEqual(status, "green")
        self.assertIsNone(found)

    def test_an_intermediate_commit_message_is_attributed_to_its_lot(self):
        self.repo.git("checkout", "-q", "-b", "lot/1-messages", self.repo.base)
        self.repo.write("pkg/a.txt", "a\n")
        first = self.repo.commit("étape 1 cite %s" % FAKE)
        self.repo.write("pkg/b.txt", "b\n")
        tip = self.repo.commit("étape 2 propre")
        self.repo.git("checkout", "-q", "main")
        head = self.repo.compose([tip])
        found, reason, status = self.verdict(head, [member(1, tip)])
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertIn("commit %s:" % first[:12], reason)
        self.assertNotIn(FAKE, reason)

    def test_candidate_guard_and_fingerprints_are_never_used(self):
        bad = self.repo.branch("lot/1-fake-guard", {
            GUARD_REL: "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
            PRINTS_REL: None,
            "pkg/bad.txt": "# %s\n" % FAKE,
        })
        head = self.repo.compose([bad])
        found, reason, status = self.verdict(head, [member(1, bad)])
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)
        self.assertIn("pkg/bad.txt:1", reason)

    def test_conventional_declaration_still_checks_the_base_guard(self):
        bad = self.repo.branch("lot/1-bad", {"pkg/bad.txt": "# %s\n" % FAKE})
        head = self.repo.compose([bad])
        members = [member(1, bad)]
        found, reason, status = train_ci.privacy_preflight(
            str(self.repo.root), self.plan(head, members),
            (train_ci.Workflow(
                ".github/workflows/tests.yml", ("suite",),
                sources=((".github/workflows/tests.yml", "d" * 40),)),),
            members)
        self.assertEqual(status, "faults")
        self.assertEqual(found["work_item_id"], 1)

    def test_missing_base_guard_is_an_incomplete_proof_naming_nobody(self):
        root = pathlib.Path(self.tmp.name) / "no-guard"
        root.mkdir()
        subprocess.run(["git", "-C", str(root), "init", "-q", "-b", "main"],
                       check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "banc"],
                       check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email",
                        "banc@example.invalid"], check=True)
        (root / "pkg").mkdir()
        (root / "pkg" / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"],
                       check=True)
        base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["git", "-C", str(root), "checkout", "-q", "-b", "lot/1"],
                       check=True)
        (root / "pkg" / "bad.txt").write_text("# %s\n" % FAKE, encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "bad"],
                       check=True)
        tip = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        plan = dict(source="github.com/o/r", target="main", base=base,
                    head=tip, members=[member(1, tip)])
        found, reason, status = train_ci.privacy_preflight(
            str(root), plan, Contract(), [member(1, tip)])
        self.assertIsNone(found)
        self.assertEqual(status, "incomplete")
        self.assertIn("preuve incomplète", reason)
        self.assertIn("aucun lot nommé", reason)
        self.assertIn("composition retenue", reason)
        self.assertNotIn("lot #1", reason)
        faults, why = train_ci.privacy_check_faults(
            str(root), plan, Contract(), [member(1, tip)])
        self.assertEqual(faults, {})
        self.assertIn("preuve incomplète", why)
        self.assertIn(why, reason)

    def test_an_invalid_guard_exit_is_an_incomplete_proof(self):
        # Empreintes vides : la garde sort 2, jamais un vert muet.
        self.repo.git("checkout", "-q", "-b", "empty-base", self.repo.base)
        self.repo.write(PRINTS_REL, "# aucune empreinte\n")
        self.repo.commit("empty fingerprints")
        base = self.repo.rev("HEAD")
        self.repo.git("checkout", "-q", "main")
        bad = self.repo.branch("lot/1-bad", {"pkg/bad.txt": "# %s\n" % FAKE},
                               base=base)
        head = self.repo.compose([bad], base=base)
        found, reason, status = self.verdict(head, [member(1, bad)], base=base)
        self.assertIsNone(found)
        self.assertEqual(status, "incomplete")
        self.assertIn("preuve incomplète", reason)
        self.assertIn("composition retenue", reason)
        self.assertNotIn("lot #1", reason)

    def test_an_incomplete_proof_is_retried_once_and_can_turn_green(self):
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose([good])
        check = train_ci.TrustedCheck(
            name="confidentialite", files=(GUARD_REL,),
            argv=("{python}", "{trusted}/" + GUARD_REL),
            timeout=30)
        with mock.patch.object(
                train_ci, "_run_check",
                side_effect=[(2, "contrôle confidentialite expiré après 30 s", True),
                             (0, "", False)]) as run:
            found, reason, status = train_ci.privacy_preflight(
                str(self.repo.root), self.plan(head, [member(1, good)]),
                Contract(), [member(1, good)], check=check)
        self.assertEqual(run.call_count, 2)
        self.assertIsNone(found)
        self.assertEqual((reason, status), ("", "green"))

    def test_a_deterministic_incomplete_proof_is_not_retried(self):
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose([good])
        check = train_ci.TrustedCheck(
            name="confidentialite", files=(GUARD_REL,),
            argv=("{python}", "{trusted}/" + GUARD_REL),
            timeout=30)
        with mock.patch.object(
                train_ci, "_run_check",
                side_effect=[(2, "code 2", False)]) as run:
            found, reason, status = train_ci.privacy_preflight(
                str(self.repo.root), self.plan(head, [member(1, good)]),
                Contract(), [member(1, good)], check=check)
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(found)
        self.assertEqual(status, "incomplete")
        self.assertIn("preuve incomplète : code 2", reason)
        self.assertIn("composition retenue", reason)

    def test_a_check_that_exceeds_its_timeout_holds_the_composition(self):
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose([good])
        check = train_ci.TrustedCheck(
            name="lente", files=(GUARD_REL,),
            argv=("{python}", "-c", "import time; time.sleep(30)"),
            timeout=1)
        found, reason, status = train_ci.privacy_preflight(
            str(self.repo.root), self.plan(head, [member(1, good)]),
            Contract(), [member(1, good)], check=check)
        self.assertIsNone(found)
        self.assertEqual(status, "incomplete")
        self.assertIn("contrôle de confidentialité (lente)", reason)
        self.assertIn("expiré après 1 s", reason)
        self.assertIn("aucun lot nommé", reason)
        self.assertIn("composition retenue", reason)
        self.assertNotIn("lot #1", reason)

    def test_contracts_declare_their_trusted_check_timeout(self):
        from ameesh.modules.nexlink import packet_ci
        for contract in (train_contracts.ameesh(), packet_ci.Nexlink()):
            checks = train_ci.trusted_checks(contract)
            self.assertTrue(checks)
            for check in checks:
                self.assertIs(type(check.timeout), int)
                self.assertGreater(check.timeout, 0)
        with self.assertRaises(TypeError):
            train_ci.TrustedCheck(name="sans-delai", files=(GUARD_REL,),
                                  argv=("true",))

    def test_a_novel_finding_of_the_train_itself_is_unattributable(self):
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose(
            [good], extra=({"pkg/train.txt": "t\n"}, "train cite %s" % FAKE))
        found, reason, status = self.verdict(head, [member(1, good)])
        self.assertIsNone(found)
        self.assertEqual(status, "unattributable")
        self.assertIn("non attribuables", reason)

    def test_runtime_preflight_defers_the_faulty_lot_and_notes_it_once(self):
        bad = self.repo.branch("lot/1-bad", {"pkg/bad.txt": "# %s\n" % FAKE})
        good = self.repo.branch("lot/2-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose([bad, good])
        members = [member(1, bad), member(2, good)]
        plan = self.plan(head, members)
        runtime = object.__new__(train_runtime.Runtime)
        runtime.repository = types.SimpleNamespace(
            source="github.com/o/r", target=lambda _target: self.repo.base,
            clone=types.SimpleNamespace(path=str(self.repo.root)))
        runtime.ci_adapter = mock.Mock(workflows=Contract())
        runtime.admissions = mock.Mock()
        runtime.admissions.note_deferred.return_value = ""
        runtime.target_branch = "main"
        runtime.notify = mock.Mock()
        with self.assertRaises(train.MemberDeferred) as caught:
            runtime.preflight(plan)
        self.assertEqual(caught.exception.admission, train.identity(members[0]))
        self.assertIn("pkg/bad.txt:1", str(caught.exception))
        runtime.admissions.note_deferred.assert_called_once()
        self.assertTrue(caught.exception.noted)
        runtime.notify.assert_not_called()

    def test_runtime_preflight_holds_two_lots_on_incomplete_without_cascade(self):
        good1 = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        good2 = self.repo.branch("lot/2-good", {"pkg/b.txt": "b\n"})
        head = self.repo.compose([good1, good2])
        members = [member(1, good1), member(2, good2)]
        plan = self.plan(head, members)
        runtime = object.__new__(train_runtime.Runtime)
        runtime.repository = types.SimpleNamespace(
            source="github.com/o/r", target=lambda _target: self.repo.base,
            clone=types.SimpleNamespace(path=str(self.repo.root)))
        # Contrôle invalide : preuve incomplète déterministe. Aucun lot n'est
        # différé ni nommé — la composition entière est retenue, sans cascade.
        runtime.ci_adapter = mock.Mock(
            workflows=types.SimpleNamespace(trusted_checks=("invalide",)))
        runtime.admissions = mock.Mock()
        runtime.admissions.note_deferred.return_value = ""
        runtime.target_branch = "main"
        runtime.notify = mock.Mock()
        with self.assertRaises(train.TrainError) as caught:
            runtime.preflight(plan)
        self.assertNotIsInstance(caught.exception, train.MemberDeferred)
        self.assertIn("train privacy preflight incomplete",
                      str(caught.exception))
        self.assertIn("contrôle de confiance invalide",
                      str(caught.exception))
        self.assertIn("composition retenue", str(caught.exception))
        runtime.admissions.note_deferred.assert_not_called()
        runtime.notify.assert_called_once()
        self.assertIn("no lot deferred", runtime.notify.call_args.args[0])
        self.assertIn("contrôle de confiance invalide",
                      runtime.notify.call_args.args[0])

    def test_runtime_preflight_stops_without_naming_on_unattributable(self):
        good = self.repo.branch("lot/1-good", {"pkg/a.txt": "a\n"})
        head = self.repo.compose(
            [good], extra=({"pkg/train.txt": "t\n"}, "train cite %s" % FAKE))
        members = [member(1, good)]
        plan = self.plan(head, members)
        runtime = object.__new__(train_runtime.Runtime)
        runtime.repository = types.SimpleNamespace(
            source="github.com/o/r", target=lambda _target: self.repo.base,
            clone=types.SimpleNamespace(path=str(self.repo.root)))
        runtime.ci_adapter = mock.Mock(workflows=Contract())
        runtime.admissions = mock.Mock()
        runtime.target_branch = "main"
        runtime.notify = mock.Mock()
        with self.assertRaisesRegex(train.TrainError, "non attribuables"):
            runtime.preflight(plan)
        runtime.admissions.note_deferred.assert_not_called()


class EnginePrivacyDeferralTest(unittest.TestCase):
    def test_a_privacy_member_is_deferred_alone_and_the_rest_is_published(self):
        ports = MemoryPorts([row(1), row(2)])
        first = ports.rows[0]
        notes = []
        ports.note_deferred = lambda r, reason: notes.append(
            (r["work_item_id"], reason)) or ""

        def preflight(plan):
            if len(ports.probes) == 1:
                exc = train.MemberDeferred(first, "contrôle de confidentialité rouge")
                exc.noted = True
                raise exc

        ports.preflight = preflight
        engine = train.Engine(ports, source="github.com/o/r", target="main",
                              policy=train.Policy(enabled=True, build_beta=False))
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "ci", outcome)
        state = ports.document
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [2])
        self.assertEqual(tuple(state["selection"][0]["admission"]),
                         train.identity(first))
        self.assertIn("confidentialité", state["selection"][0]["reason"])
        self.assertEqual(notes, [])
        self.assertEqual(ports.effects, [("publish", state["plan"]["head"]),
                                         ("ci", state["plan"]["head"])])

    def test_an_incomplete_privacy_proof_holds_composition_without_publish(self):
        ports = MemoryPorts([row(1), row(2)])

        def preflight(plan):
            ports.notify("train privacy preflight incomplete, no lot deferred: "
                         "composition retenue", ports.document)
            raise train.TrainError(
                "train privacy preflight incomplete: contrôle de confidentialité "
                "non concluant ; composition retenue")

        ports.preflight = preflight
        engine = train.Engine(ports, source="github.com/o/r", target="main",
                              policy=train.Policy(enabled=True, build_beta=False))
        outcome = engine.step(3600)
        self.assertEqual(outcome["result"], "refused", outcome)
        self.assertIn("composition retenue", outcome["error"])
        self.assertEqual(ports.probes, [[1, 2]])
        self.assertEqual(ports.effects, [])
        self.assertTrue(any("no lot deferred" in notice
                            for notice in ports.notices))


if __name__ == "__main__":
    unittest.main()

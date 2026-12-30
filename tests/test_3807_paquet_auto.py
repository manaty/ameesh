# SPDX-License-Identifier: AGPL-3.0-only
"""#3807 — composition scriptée du paquet, sans agent.

Le banc monte un dépôt git jetable : une unité propre, un candidat en conflit
(écarté sans commit), une unité propre après lui, puis le rejeu d'un manifeste
gelé et le contrôle d'inclusion sur le manifeste produit. Aucune base, aucun
réseau.
"""
from __future__ import annotations

import argparse
import datetime
import importlib.util
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "paquet-auto.py"
COMPOSE = REPO / "scripts" / "paquet-compose.py"
INCLUSION = REPO / "scripts" / "paquet-inclusion.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_paquet_auto_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_paquet_auto_script"] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()


def _kept_ci(departed_ts: float, checked_ts: float = 2000.0) -> "paquet_auto.KeptCI":
    """#9889 : un relevé lisible dont le départ réel est `departed_ts`."""
    return paquet_auto.KeptCI(readable=True, departed_ts=departed_ts,
                              checked_ts=checked_ts)


def _has_ref(ref: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", ref],
        capture_output=True)
    return proc.returncode == 0


class PaquetAutoBanc(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="paquet-auto-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = pathlib.Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.repo)
        self.git("config", "user.name", "banc", cwd=self.repo)
        self.git("config", "user.email", "banc@example.invalid", cwd=self.repo)
        self.git("config", "commit.gpgsign", "false", cwd=self.repo)
        self.write("base.txt", "base\n")
        self.write("shared.txt", "base\n")
        self.git("add", "-A", cwd=self.repo)
        self.git("commit", "-qm", "base", cwd=self.repo)
        self.base = self.rev("HEAD")

    # -- helpers -----------------------------------------------------------
    def git(self, *args: str, cwd: pathlib.Path | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", "-C", str(cwd or self.repo), *args],
                              capture_output=True, text=True)
        if check and proc.returncode != 0:
            raise AssertionError(
                "git %s a échoué : %s" % (" ".join(args), proc.stderr))
        return proc

    def rev(self, ref: str, cwd: pathlib.Path | None = None) -> str:
        return self.git("rev-parse", ref, cwd=cwd).stdout.strip()

    def write(self, name: str, content: str, cwd: pathlib.Path | None = None) -> None:
        path = (cwd or self.repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def commit(self, message: str, cwd: pathlib.Path | None = None) -> str:
        where = cwd or self.repo
        self.git("add", "-A", cwd=where)
        self.git("commit", "-qm", message, cwd=where)
        return self.rev("HEAD", cwd=where)

    def lot(self, lot: int, name: str, content: str) -> str:
        self.git("switch", "-q", "-c", "lot/%d" % lot, "main", cwd=self.repo)
        self.write(name, content)
        sha = self.commit("#%d : %s" % (lot, name))
        self.git("switch", "-q", "main", cwd=self.repo)
        return sha

    def worktree(self, name: str, head: str = None) -> pathlib.Path:
        path = pathlib.Path(self.tmp.name) / name
        branch = "integration/paquet-%s" % name
        self.git("worktree", "add", "-b", branch, str(path),
                 head or self.base, cwd=self.repo)
        self.addCleanup(self.git, "worktree", "remove", "--force", str(path),
                        cwd=self.repo, check=False)
        return path

    def fixture(self) -> tuple[str, str, str]:
        """Un candidat propre, un conflictuel, un propre après lui."""
        first = self.lot(1, "shared.txt", "un\n")
        conflict = self.lot(2, "shared.txt", "deux\n")
        third = self.lot(3, "trois.txt", "trois\n")
        return first, conflict, third

    def install_contract(self) -> None:
        """#8395 : le contrat module v1 et ses deux satellites dans la base."""
        for rel in ("docs/api/module-contract-v1.md",
                    "docs/api/module-contract-v1.surface.json",
                    "src/ameesh/public/__init__.py"):
            self.write(rel, (REPO / rel).read_text(encoding="utf-8"))
        self.commit("contrat de base")
        self.base = self.rev("HEAD")

    def contract_lot(self, lot: int, content: str, *, path: str | None = None,
                     code: bool = True) -> str:
        """Un lot qui ajoute un fragment (ou le contenu brut donné)."""
        self.git("switch", "-q", "-c", "lot/%d" % lot, "main", cwd=self.repo)
        self.write(path or "docs/api/module-contract-v1.d/%d.md" % lot, content)
        if code:
            self.write("lot-%d.txt" % lot, "lot %d\n" % lot)
        sha = self.commit("#%d : contrat" % lot)
        self.git("switch", "-q", "main", cwd=self.repo)
        return sha

    @staticmethod
    def contract_revisions() -> tuple[str, str, str]:
        """La révision de base du contrat et les deux suivantes (#8395).

        Le contrat copié dans le banc est celui de l'arbre courant : ses
        numéros ne sont pas écrits ici, le composeur les attribue à partir de
        l'en-tête.
        """
        import re

        text = (REPO / "docs/api/module-contract-v1.md").read_text(
            encoding="utf-8")
        match = re.search(r"(?m)^Contract revision: \*\*(\d+)\.(\d+),", text)
        assert match, "en-tête du contrat introuvable"
        major, minor = int(match.group(1)), int(match.group(2))
        return ("%d.%d" % (major, minor),
                "%d.%d" % (major, minor + 1),
                "%d.%d" % (major, minor + 2))

    @staticmethod
    def contract_table(units) -> str:
        """La table `## Composition` du manifeste, sans lancer paquet-compose."""
        rows = "\n".join(
            "| %d | #%d | `%s` | `%s` | composition |"
            % (index, unit.lot, unit.source, unit.commit[:12])
            for index, unit in enumerate(units, start=1))
        return ("## Composition (%d unités, %d lots)\n\n"
                "| unité | lot(s) | source | commit | note |\n"
                "|---|---|---|---|---|\n%s\n" % (len(units), len(units), rows))

    # -- témoins -----------------------------------------------------------
    def test_fresh_base_rapatrie_un_tag_sans_changement_de_branche(self):
        clone = pathlib.Path(self.tmp.name) / "composeur"
        self.git("clone", "--no-tags", str(self.repo), str(clone))
        self.git("tag", "v1.39.0", cwd=self.repo)
        self.assertEqual(self.git("tag", "--list", cwd=clone).stdout, "")
        self.assertEqual(paquet_auto.fresh_base(clone, "main"), self.base)
        self.assertEqual(self.git("tag", "--list", cwd=clone).stdout.strip(), "v1.39.0")
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=clone)
                         .stdout.strip(), "false")

    def test_fresh_base_remplace_un_tag_local_divergent(self):
        self.git("tag", "v1.39.0")
        clone = pathlib.Path(self.tmp.name) / "composeur"
        self.git("clone", str(self.repo), str(clone))
        self.write("release.txt", "nouvelle release\n")
        upstream = self.commit("release")
        self.git("tag", "--force", "v1.39.0", upstream)
        self.assertEqual(self.rev("v1.39.0", cwd=clone), self.base)
        self.assertEqual(paquet_auto.fresh_base(clone, "main"), upstream)
        self.assertEqual(self.rev("v1.39.0", cwd=clone), upstream)
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=clone)
                         .stdout.strip(), "false")

    def test_non_concluant_consigne_sans_retirer_d_unite(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "0" * 40, "1" * 40)],
            discarded=[], head="2" * 40)
        unit_run = paquet_auto.TestRun(
            "unité #1", ["tests.test_unit"], 1,
            "OperationalError: could not connect to server", 0.1)
        contract_run = paquet_auto.TestRun(
            "contrats", ["tests.test_contract"], None,
            "did not finish in 1 s", 1.0, timed_out=True)
        with mock.patch.object(paquet_auto, "unit_test_modules",
                               return_value=["tests.test_unit"]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contract"]), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=[unit_run, contract_run]):
            runs, faulty, _removals = paquet_auto.check_local_tests(
                pathlib.Path(self.tmp.name), composition, timeout=1,
                log=lambda _line: None)
        self.assertEqual(faulty, [])
        self.assertEqual([run.label for run in runs], ["unité #1", "contrats"])
        self.assertTrue(runs[0].inconclusive)
        self.assertTrue(runs[1].inconclusive)
        self.assertFalse(runs[0].real_failure)
        self.assertFalse(runs[1].real_failure)
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha=self.base, carrier=99,
            composition=composition,
            table="## Composition (1 unité, 1 lot)\n", tests=runs,
            freeze_seconds=0.0)
        self.assertIn("Non concluants (canon §3", manifest)
        self.assertIn("tests.test_unit", manifest)
        self.assertIn("could not connect", manifest)
        self.assertIn("délai dépassé", manifest)

    def test_rouge_reel_retire_l_unite(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "0" * 40, "1" * 40)],
            discarded=[], head="2" * 40)
        red = paquet_auto.TestRun(
            "unité #1", ["tests.test_unit"], 1,
            "FAIL: test_x (tests.test_unit.TestX)\nAssertionError", 0.1)
        red.log_path = "/state/test-logs/series-rouge.log"
        logs = []
        green = paquet_auto.TestRun(
            "contrats", ["tests.test_contract"], 0,
            "Ran 1 test in 0.1s\n\nOK", 0.1)
        with mock.patch.object(paquet_auto, "unit_test_modules",
                               return_value=["tests.test_unit"]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contract"]), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=[red, green]):
            runs, faulty, _removals = paquet_auto.check_local_tests(
                pathlib.Path(self.tmp.name), composition, timeout=1,
                log=logs.append)
        self.assertIn(red.log_path, "\n".join(logs))
        self.assertIn("tests.test_unit", "\n".join(logs))
        self.assertEqual(faulty, [1])
        self.assertFalse(runs[0].inconclusive)

    def test_run_mixte_fail_et_operationalerror_est_rouge(self) -> None:
        mixed = paquet_auto.TestRun(
            "unité #1", ["tests.test_unit"], 1,
            "======================================================================\n"
            "FAIL: test_regression (tests.test_unit.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "  ...\n"
            "AssertionError: wrong result\n"
            "\n"
            "======================================================================\n"
            "ERROR: test_db (tests.test_unit.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "  ...\n"
            "psycopg.OperationalError: connection refused\n"
            "\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.1s\n"
            "\n"
            "FAILED (failures=1, errors=1)\n",
            0.1)
        self.assertTrue(mixed.real_failure)
        self.assertFalse(mixed.inconclusive)
        summary = paquet_auto._tests_summary([mixed])
        self.assertIn("1 échec(s)", summary)
        self.assertIn("0 non concluant(s)", summary)
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "0" * 40, "1" * 40)],
            discarded=[], head="2" * 40)
        green = paquet_auto.TestRun(
            "contrats", ["tests.test_contract"], 0,
            "Ran 1 test in 0.1s\n\nOK", 0.1)
        with mock.patch.object(paquet_auto, "unit_test_modules",
                               return_value=["tests.test_unit"]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contract"]), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=[mixed, green]):
            runs, faulty, _removals = paquet_auto.check_local_tests(
                pathlib.Path(self.tmp.name), composition, timeout=1,
                log=lambda _line: None)
        self.assertEqual(faulty, [1])
        self.assertFalse(runs[0].inconclusive)

    def test_error_assertion_avec_motif_environment_est_rouge(self) -> None:
        # Le nom du type prime : une AssertionError qui cite « OperationalError »
        # dans son message reste un rouge réel, pas une panne d'environnement.
        run = paquet_auto.TestRun(
            "unité #1", ["tests.test_unit"], 1,
            "======================================================================\n"
            "ERROR: test_regression (tests.test_unit.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "  ...\n"
            "AssertionError: expected OperationalError: connection refused\n"
            "\n"
            "FAILED (errors=1)\n",
            0.1)
        self.assertTrue(run.real_failure)
        self.assertFalse(run.inconclusive)

    def test_contrat_mixte_est_rouge(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "0" * 40, "1" * 40)],
            discarded=[], head="2" * 40)
        green = paquet_auto.TestRun(
            "unité #1", ["tests.test_unit"], 0,
            "Ran 1 test in 0.1s\n\nOK", 0.1)
        mixed = paquet_auto.TestRun(
            "contrats", ["tests.test_contract"], 1,
            "======================================================================\n"
            "FAIL: test_regression (tests.test_contract.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "  ...\n"
            "AssertionError: wrong result\n"
            "\n"
            "======================================================================\n"
            "ERROR: test_db (tests.test_contract.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "  ...\n"
            "psycopg.OperationalError: connection refused\n"
            "\n"
            "FAILED (failures=1, errors=1)\n",
            0.1)
        with mock.patch.object(paquet_auto, "unit_test_modules",
                               return_value=["tests.test_unit"]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contract"]), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=[green, mixed]):
            with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
                paquet_auto.check_local_tests(
                    pathlib.Path(self.tmp.name), composition, timeout=1,
                    log=lambda _line: None)
        self.assertIn("contrat rouges", str(caught.exception))

    def test_non_concluant_poursuit_jusqu_au_gel(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[], head="c" * 40)
        inconclusive = paquet_auto.TestRun(
            "unité #1", ["tests.test_x"], 1,
            "OperationalError: could not connect", 0.1)
        worktree = pathlib.Path(self.tmp.name) / "wt"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=False, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=False, tests_timeout=10,
            pilot="pilote")
        calls: dict[str, object] = {}

        def record(name, result):
            def side_effect(*_args, **_kwargs):
                calls[name] = True
                return result
            return side_effect

        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value="a" * 40), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=([paquet_auto.Candidate(1, "a" * 40)],
                                                {"ready": [1], "waiting": []})), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  return_value=composition), \
                mock.patch.multiple(paquet_auto,
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([inconclusive], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value="## Composition (1 unité, 1 lot)\n"), \
                mock.patch.object(paquet_auto, "write_composition",
                                  return_value="d" * 40), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "push_branch",
                                  side_effect=record("push", "pushed")), \
                mock.patch.object(paquet_auto, "ensure_pull_request",
                                  side_effect=record("pr", (1, "http://pr"))), \
                mock.patch.object(paquet_auto, "freeze_carrier",
                                  side_effect=record("freeze", "gel")), \
                mock.patch.multiple(paquet_auto,
                                    request_full_ci=mock.Mock(return_value="ci-full"),
                                    note_carrier=mock.Mock(return_value="note"),
                                    pull_request_state=mock.Mock(return_value="OPEN")), \
                mock.patch.object(paquet_auto, "send_mail",
                                  side_effect=record("mail", "sent")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(set(calls), {"push", "pr", "freeze", "mail"})

    def test_only_keeps_the_parallel_group_and_explains_the_other(self) -> None:
        # #3256 C : un paquet parallèle ne compose que son groupe ; l'autre
        # lot prêt est écrit aux écartés avec le motif du paquet parallèle.
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[], head="c" * 40)
        worktree = pathlib.Path(self.tmp.name) / "wt-only"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=True, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=False, tests_timeout=10,
            pilot="pilote", only=[1], exclude=[], exclude_reason=[])
        seen: dict = {}

        def compose_side_effect(_worktree, candidates, *_args, **_kwargs):
            seen["lots"] = [candidate.lot for candidate in candidates]
            return composition

        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value="a" * 40), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=(
                                      [paquet_auto.Candidate(1, "a" * 40),
                                       paquet_auto.Candidate(2, "b" * 40)],
                                      {"ready": [1, 2], "waiting": []})), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  side_effect=compose_side_effect), \
                mock.patch.multiple(paquet_auto,
                    note_carrier=mock.Mock(return_value="note"),
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value="## Composition (1 unité, 1 lot)\n"), \
                mock.patch.object(paquet_auto, "write_composition",
                                  return_value="d" * 40), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(seen["lots"], [1])
        self.assertEqual([(item.lot, item.reason) for item in composition.discarded],
                         [(2, paquet_auto.PARALLEL_EXCLUDE_REASON)])

    def test_only_discards_a_group_lot_that_is_no_longer_ready(self) -> None:
        # B2 (auditeur #4275) : `resume`/`recompose` repassent le même groupe ;
        # un lot devenu non prêt est écarté avec son motif, pas une erreur qui
        # garde la cible réservée.
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[], head="c" * 40)
        worktree = pathlib.Path(self.tmp.name) / "wt-only-missing"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=True, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=False, tests_timeout=10,
            pilot="pilote", only=[1, 2], exclude=[], exclude_reason=[])
        seen: dict = {}

        def compose_side_effect(_worktree, candidates, *_args, **_kwargs):
            seen["lots"] = [candidate.lot for candidate in candidates]
            return composition

        payload = {
            "ready": [1], "waiting": [2],
            "candidates": [
                {"work_item": 1, "ready": True, "causes": [], "error": ""},
                {"work_item": 2, "ready": False, "error": "",
                 "causes": [{"code": "verdicts-missing"}]}]}
        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value="a" * 40), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=(
                                      [paquet_auto.Candidate(1, "a" * 40)],
                                      payload)), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  side_effect=compose_side_effect), \
                mock.patch.multiple(paquet_auto,
                    note_carrier=mock.Mock(return_value="note"),
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value="## Composition (1 unité, 1 lot)\n"), \
                mock.patch.object(paquet_auto, "write_composition",
                                  return_value="d" * 40), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(seen["lots"], [1])
        self.assertEqual(
            [(item.lot, item.reason) for item in composition.discarded],
            [(2, paquet_auto.PARALLEL_GROUP_NOT_READY)])
        self.assertIn("verdicts-missing", composition.discarded[0].detail)

    def test_exclude_reason_s_apparie_par_ordre(self) -> None:
        # #4201 : la i-ème raison décrit le i-ème --exclude.
        discards = paquet_auto.exclude_discards(
            [7, 8], ["B de relecture", "rouge local test_l84_serve"], set())
        self.assertEqual([(item.lot, item.reason) for item in discards],
                         [(7, "B de relecture"),
                          (8, "rouge local test_l84_serve")])

    def test_exclude_sans_motif_ecrit_le_motif_neutre(self) -> None:
        # #4201 : sans --exclude-reason, plus de motif générique faux.
        discards = paquet_auto.exclude_discards([7, 8], [], set())
        self.assertEqual([(item.lot, item.reason) for item in discards],
                         [(7, paquet_auto.EXCLUDE_DEFAULT_REASON),
                          (8, paquet_auto.EXCLUDE_DEFAULT_REASON)])
        self.assertEqual(paquet_auto.EXCLUDE_DEFAULT_REASON, "exclu par le pilote")

    def test_exclude_reason_ne_glisse_pas_sur_un_lot_deja_en_erreur(self) -> None:
        # Le lot déjà écarté par la liste calculée n'est pas répété, mais sa
        # raison reste appariée : la raison de #8 ne décrit pas #7.
        discards = paquet_auto.exclude_discards([7, 8], ["sept", "huit"], {7})
        self.assertEqual([(item.lot, item.reason) for item in discards],
                         [(8, "huit")])

    def test_exclude_reason_sans_lot_refuse(self) -> None:
        with self.assertRaises(paquet_auto.InputError):
            paquet_auto.exclude_discards([], ["motif orphelin"], set())

    # -- #4581 : la recomposition garde les membres de la composition ---------
    def test_keep_composition_garde_les_membres_a_leur_source(self) -> None:
        # Témoin #4581 : composition A = {1, 2, 3}, lot 4 prêt, --exclude 2 :
        # on recompose {1, 3} ; 4 est nommé pour la coupure suivante.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        third = self.lot(3, "trois.txt", "3\n")
        candidates = [paquet_auto.Candidate(1, first),
                      paquet_auto.Candidate(2, second),
                      paquet_auto.Candidate(3, third),
                      paquet_auto.Candidate(4, "d" * 40)]
        specs = [([1], first), ([2], second), ([3], third)]
        members, discarded = paquet_auto.keep_composition(
            candidates, specs, worktree=self.repo, already_discarded={2})
        self.assertEqual([member.lot for member in members], [1, 3])
        self.assertEqual([item.lot for item in discarded], [4])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)
        self.assertEqual(discarded[0].reason, "coupure suivante : recomposition")

    def test_keep_composition_source_abregee_est_reprise(self) -> None:
        # #4581 (auditeur) : le manifeste écrit la source en --short=12 et le
        # candidat porte le SHA complet ; la source composée est résolue dans
        # le worktree (second parent de la tête gelée) avant comparaison.
        first = self.lot(1, "un.txt", "1\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first)], [([1], first[:12])],
            worktree=self.repo, already_discarded=set())
        self.assertEqual([member.lot for member in members], [1])
        self.assertEqual(discarded, [])

    def test_keep_composition_source_composee_absente_est_ecartee(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first)], [([1], "0" * 12)],
            worktree=self.repo, already_discarded=set())
        self.assertEqual(members, [])
        self.assertEqual([item.lot for item in discarded], [1])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_NOT_READY_REASON)
        self.assertIn("introuvable", discarded[0].detail)

    def test_keep_composition_ecarte_une_tete_regelee(self) -> None:
        # #4581 : un membre gelé sur une nouvelle tête n'est jamais réadmis
        # sans ci de paquet sur cette tête ; il va à la coupure suivante.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        third = self.lot(3, "trois.txt", "3\n")
        refrozen = self.lot(4, "quatre.txt", "4\n")
        candidates = [paquet_auto.Candidate(1, first),
                      paquet_auto.Candidate(2, refrozen),
                      paquet_auto.Candidate(3, third)]
        specs = [([1], first[:12]), ([2], second[:12]), ([3], third[:12])]
        members, discarded = paquet_auto.keep_composition(
            candidates, specs, worktree=self.repo, already_discarded=set())
        self.assertEqual([member.lot for member in members], [1, 3])
        self.assertEqual([item.lot for item in discarded], [2])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_REFROZEN_REASON)
        self.assertIn("nouvelle tête", discarded[0].detail)

    def test_keep_composition_admet_un_membre_revalide_sur_refresh(self) -> None:
        # #10013 : le tic nomme le membre revalidé ; il entre à sa NOUVELLE
        # tête gelée dans la même composition (et la même ci-full), au lieu
        # d'aller à la coupure suivante.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        refrozen = self.lot(4, "quatre.txt", "4\n")
        candidates = [paquet_auto.Candidate(1, first),
                      paquet_auto.Candidate(2, refrozen)]
        specs = [([1], first[:12]), ([2], second[:12])]
        members, discarded = paquet_auto.keep_composition(
            candidates, specs, worktree=self.repo, already_discarded=set(),
            refresh=[2])
        self.assertEqual(discarded, [])
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual(members[1].source, refrozen)
        # sans le rafraîchissement, le même membre reste écarté (#4581)
        members, discarded = paquet_auto.keep_composition(
            candidates, specs, worktree=self.repo, already_discarded=set())
        self.assertEqual([member.lot for member in members], [1])
        self.assertEqual([item.lot for item in discarded], [2])

    def test_refresh_exige_keep_composition(self) -> None:
        # #10013 : --refresh ne rafraîchit qu'un membre d'une composition
        # conservée ; seul, il ne compose rien et le dit.
        self.assertEqual(
            paquet_auto.main(["--name", "h-x", "--carrier", "9",
                              "--refresh", "2"]), 2)

    def test_keep_composition_nomme_le_membre_absent(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        third = self.lot(3, "trois.txt", "3\n")
        candidates = [paquet_auto.Candidate(1, first),
                      paquet_auto.Candidate(3, third)]
        specs = [([1], first), ([2], second), ([3], third)]
        members, discarded = paquet_auto.keep_composition(
            candidates, specs, worktree=self.repo, already_discarded=set())
        self.assertEqual([member.lot for member in members], [1, 3])
        self.assertEqual([item.lot for item in discarded], [2])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_NOT_READY_REASON)


    def test_keep_composition_ecarte_une_resolution(self) -> None:
        # Une unité à plusieurs lots ne se reprend pas sans la relire ; chaque
        # lot est nommé aux écartés, sinon les suivants ne seraient ni composés
        # ni expliqués au contrôle d'inclusion (#4593).
        candidates = [paquet_auto.Candidate(1, "a" * 40),
                      paquet_auto.Candidate(2, "b" * 40)]
        members, discarded = paquet_auto.keep_composition(
            candidates, [([1, 2], "a" * 40)], worktree=self.repo, already_discarded=set())
        self.assertEqual(members, [])
        self.assertEqual([item.lot for item in discarded], [1, 2])
        self.assertTrue(all("résolution" in item.detail for item in discarded))
        self.assertEqual({item.reason for item in discarded},
                         {paquet_auto.KEEP_NOT_READY_REASON})

    def test_keep_composition_lit_le_manifeste_gele(self) -> None:
        manifest = ("# Paquet\n\n## Composition (2 unités, 2 lots)\n\n"
                    "| unité | lot(s) | source | commit | note |\n"
                    "|---|---|---|---|---|\n"
                    "| 1 | #7 | `%s` | `1111111` | composition |\n"
                    "| 2 | #8 | `%s` | `2222222` | composition |\n"
                    % ("a" * 12, "b" * 12))
        self.write("reviews/integration-paquet-banc.md", manifest)
        self.git("add", "-A", cwd=self.repo)
        self.git("commit", "-qm", "manifeste", cwd=self.repo)
        specs = paquet_auto.composition_specs(self.repo, self.rev("HEAD"), "banc")
        self.assertEqual(specs, [([7], "a" * 12), ([8], "b" * 12)])

    def test_keep_composition_ref_inconnue_refusee(self) -> None:
        with self.assertRaises(paquet_auto.InputError):
            paquet_auto.composition_specs(self.repo, "0" * 40, "banc")

    def test_manifeste_nomme_les_prets_non_admis(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[paquet_auto.Discarded(
                4, paquet_auto.KEEP_READY_REASON, "hors composition conservée")],
            head="c" * 40)
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha=self.base, carrier=99,
            composition=composition, table="", tests=[], freeze_seconds=0.0)
        self.assertIn("| #4 | coupure suivante : recomposition — hors composition "
                      "conservée |", manifest)

    def test_recomposition_keep_composition_borne_les_candidats(self) -> None:
        # #4581 : au niveau de la composition, --exclude 2 + la composition
        # précédente {1, 2} ne composent que #1 ; #3, prêt depuis, est nommé aux
        # écartés pour la coupure suivante, jamais composé.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        manifest = ("# Paquet\n\n## Composition (2 unités, 2 lots)\n\n"
                    "| unité | lot(s) | source | commit | note |\n"
                    "|---|---|---|---|---|\n"
                    "| 1 | #1 | `%s` | `1111111` | composition |\n"
                    "| 2 | #2 | `%s` | `2222222` | composition |\n"
                    % (first[:12], second[:12]))
        self.write("reviews/integration-paquet-banc.md", manifest)
        keep = self.commit("manifeste")
        worktree = pathlib.Path(self.tmp.name) / "wt-keep"
        self.git("worktree", "add", "--detach", str(worktree), self.base,
                 cwd=self.repo)
        self.addCleanup(paquet_auto.remove_worktree, self.repo, worktree)
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, first, "d" * 40)],
            discarded=[], head="e" * 40)
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=True, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=True, tests_timeout=10,
            pilot="pilote", exclude=[2], exclude_reason=["rouge ci-full"],
            keep_composition=keep)
        seen: dict[str, list[int]] = {}
        manifests: list[str] = []

        def fake_compose(_worktree, candidates, *_args, **_kwargs):
            seen["candidates"] = [candidate.lot for candidate in candidates]
            return composition

        def capture(_worktree, _rel, text, **_kwargs):
            manifests.append(text)
            return "d" * 40

        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value=self.base), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=(
                                      [paquet_auto.Candidate(1, first),
                                       paquet_auto.Candidate(2, second),
                                       paquet_auto.Candidate(3, "c" * 40)],
                                      {"ready": [1, 2, 3], "waiting": []})), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  side_effect=fake_compose), \
                mock.patch.multiple(paquet_auto,
                    note_carrier=mock.Mock(return_value="note"),
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value="## Composition (1 unité, 1 lot)\n"), \
                mock.patch.object(paquet_auto, "write_composition",
                                  side_effect=capture), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(seen["candidates"], [1])
        self.assertEqual(len(manifests), 1)
        self.assertIn("| #2 | rouge ci-full — --exclude, recomposition sans lui |",
                      manifests[0])
        self.assertIn("| #3 | coupure suivante : recomposition — hors de la "
                      "composition conservée ; non admis, coupure suivante |",
                      manifests[0])

    def test_recomposition_admet_un_p1_devenu_pret(self) -> None:
        # #9889 : le manifeste conservé {1, 2} ne nomme pas #3, P1 devenu prêt
        # depuis le début de la composition ; la recomposition l'admet avec
        # les membres et le manifeste dit pourquoi.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        manifest = ("# Paquet\n\n## Composition (2 unités, 2 lots)\n\n"
                    "| unité | lot(s) | source | commit | note |\n"
                    "|---|---|---|---|---|\n"
                    "| 1 | #1 | `%s` | `1111111` | composition |\n"
                    "| 2 | #2 | `%s` | `2222222` | composition |\n"
                    % (first[:12], second[:12]))
        self.write("reviews/integration-paquet-banc.md", manifest)
        keep = self.commit("manifeste")
        worktree = pathlib.Path(self.tmp.name) / "wt-p1"
        self.git("worktree", "add", "--detach", str(worktree), self.base,
                 cwd=self.repo)
        self.addCleanup(paquet_auto.remove_worktree, self.repo, worktree)
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        seen: dict[str, list[int]] = {}
        manifests: list[str] = []

        def fake_compose(_worktree, candidates, *_args, **_kwargs):
            seen["candidates"] = [candidate.lot for candidate in candidates]
            return paquet_auto.Composition(
                units=[paquet_auto.Unit(
                    candidate.lot, candidate.source,
                    "%040x" % (100 + candidate.lot))
                    for candidate in candidates],
                discarded=[], head="e" * 40)

        def capture(_worktree, _rel, text, **_kwargs):
            manifests.append(text)
            return "d" * 40

        table = ("## Composition (3 unités, 3 lots)\n\n"
                 "| unité | lot(s) | source | commit | note |\n"
                 "|---|---|---|---|---|\n"
                 "| 1 | #1 | `%s` | `%s` | composition |\n"
                 "| 2 | #2 | `%s` | `%s` | composition |\n"
                 "| 3 | #3 | `%s` | `%s` | composition |\n"
                 % (first[:12], "%040x" % 101, second[:12], "%040x" % 102,
                    late[:12], "%040x" % 103))
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=True, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=True, tests_timeout=10,
            pilot="pilote", exclude=[], exclude_reason=[],
            keep_composition=keep)
        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value=self.base), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=(
                                      [paquet_auto.Candidate(1, first),
                                       paquet_auto.Candidate(2, second),
                                       paquet_auto.Candidate(
                                           3, late, priority=1,
                                           state="validated",
                                           ready_ts=1000.0)],
                                      {"ready": [1, 2, 3], "waiting": []})), \
                mock.patch.object(paquet_auto, "kept_ci_started",
                                  return_value=_kept_ci(2000.0)), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  side_effect=fake_compose), \
                mock.patch.multiple(paquet_auto,
                    note_carrier=mock.Mock(return_value="note"),
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value=table), \
                mock.patch.object(paquet_auto, "write_composition",
                                  side_effect=capture), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(seen["candidates"], [1, 2, 3])
        self.assertEqual(len(manifests), 1)
        self.assertIn("| #3 | `%s` |" % late[:12], manifests[0])
        self.assertIn("## Recomposition (#9889)", manifests[0])
        self.assertIn("P1 admis : #3.", manifests[0])
        self.assertNotIn("| #3 | coupure suivante", manifests[0])

    # -- #9889 : un P1 devenu prêt pendant la composition est admis ----------
    def test_keep_composition_admet_un_p1_devenu_pret(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated",
                                   ready_ts=900.0)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base, kept_ci=_kept_ci(1000.0))
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_keep_composition_admet_un_p1_valide_entre_le_commit_et_le_depart_ci(self) -> None:
        # #9889 (revue cx2) : la borne est le départ réel de la ci-full, pas la
        # date du commit. Commit 1000, P1 validé 1060, ci-full lancée 1120 : le
        # P1 a manqué la composition sans arriver après le départ, il est admis.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated",
                                   ready_ts=1060.0)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base, kept_ci=_kept_ci(1120.0))
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_keep_composition_admet_un_p1_si_la_cible_a_bouge_avant_le_depart(self) -> None:
        # #9889 (revue cx2) : une cible déplacée avant le premier départ de
        # ci-full n'a par définition aucun run sur la tête conservée ; la
        # fenêtre reste ouverte, et le P1 validé pendant la composition est
        # admis si sa source fusionne proprement sur la nouvelle base.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        self.write("cible.txt", "avance\n")
        base = self.commit("cible avance avant le départ")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated",
                                   ready_ts=1060.0)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=base,
            kept_ci=paquet_auto.KeptCI(readable=True, departed_ts=0.0,
                                       checked_ts=2000.0))
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_keep_composition_refuse_un_p1_valide_apres_le_depart_de_la_ci_full(self) -> None:
        # #9889 : le P1 était encore en qa quand la ci-full du paquet conservé
        # est partie ; sa validation, après ce départ, ne le fait pas entrer
        # dans ce paquet rouge : il attend la coupure suivante.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated",
                                   ready_ts=1180.0)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base, kept_ci=_kept_ci(1120.0))
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)
        self.assertIn("après le départ réel", discarded[0].detail)

    # -- #9889 : le départ se lit à la forge, frais, au moment du relevé ----
    @staticmethod
    def _iso(ts: float) -> str:
        return datetime.datetime.fromtimestamp(
            ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _keep_p1_with_reading(self, runs=(), *, ready_ts: float = 1060.0,
                              move_base: bool = False, proc=None,
                              checked_ts: float = 2000.0):
        """Joue le relevé forgeron réel puis l'admission du P1 #3.

        `runs` sont les exécutions de la tête conservée `head` (remplie par le
        banc), lues par le vrai payload de `gh api .../actions/runs
        --paginate --slurp` ; sauf mention contraire, ce sont des ci-full
        (run-name `ci-full-<tête>` de `tests.yml`). `keep_composition` reçoit
        le résultat du relevé, jamais un horodatage fabriqué.
        """
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        base = self.base
        if move_base:
            self.write("cible.txt", "avance\n")
            base = self.commit("cible avance avant le départ")
        head = "c" * 40
        if proc is None:
            entries = []
            for run in runs:
                entry = {"head_sha": head, "event": "pull_request",
                         "run_attempt": 1, "status": "in_progress",
                         "display_title": "[PR #7 ci-full-%s base %s]"
                                          % (head, "d" * 40)}
                entry.update(run)
                entries.append(entry)
            payload = [{"total_count": len(entries), "workflow_runs": entries}]
            proc = subprocess.CompletedProcess(
                ["gh"], 0, json.dumps(payload).encode(), b"")
        with mock.patch.object(paquet_auto, "run_command", return_value=proc):
            with mock.patch.object(paquet_auto.time, "time",
                                   return_value=checked_ts):
                kept_ci = paquet_auto.kept_ci_started(self.repo, 99, head)
        return paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated",
                                   ready_ts=ready_ts)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(), prior_discarded=set(), base=base,
            kept_ci=kept_ci)

    def test_recomposition_admet_un_p1_valide_pendant_l_attente_en_file(self) -> None:
        # #9889 (3e revue cx2) : le run est créé à 1000 et ne démarre qu'à
        # 1120 (attente de runner) ; un P1 validé à 1060 est avant le départ
        # réel, il est admis — la création du run ne borne plus la fenêtre.
        members, discarded = self._keep_p1_with_reading(
            [{"created_at": self._iso(1000.0),
              "run_started_at": self._iso(1120.0)}], ready_ts=1060.0)
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_recomposition_refuse_un_p1_valide_apres_le_demarrage_reel(self) -> None:
        # #9889 (3e revue cx2) : le run démarre à 1060 ; un P1 validé à 1120
        # est postérieur au départ réel, il reste à la coupure suivante.
        members, discarded = self._keep_p1_with_reading(
            [{"created_at": self._iso(1000.0),
              "run_started_at": self._iso(1060.0)}], ready_ts=1120.0)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertIn("après le départ réel", discarded[0].detail)

    def test_recomposition_run_en_file_ouvre_la_fenetre_jusqu_au_releve(self) -> None:
        # #9889 (3e revue cx2) : le run n'est pas parti (file) au relevé de
        # 2000 ; un P1 validé à 1060 le précède forcément : admis.
        members, discarded = self._keep_p1_with_reading(
            [{"created_at": self._iso(1000.0), "run_started_at": None,
              "status": "queued"}], ready_ts=1060.0, checked_ts=2000.0)
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_recomposition_cible_deplacee_avant_le_premier_depart_admet_le_p1(self) -> None:
        # #9889 (revue cx2, 2e tour) : aucun run de la tête conservée (cible
        # déplacée avant la première ci-full) : la fenêtre reste ouverte et le
        # P1 validé pendant la composition est admis s'il fusionne proprement
        # sur la nouvelle base.
        members, discarded = self._keep_p1_with_reading(
            [], ready_ts=1060.0, move_base=True, checked_ts=2000.0)
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_recomposition_p1_valide_apres_le_releve_sans_depart_refuse(self) -> None:
        # #9889 (3e revue cx2) : aucun départ au relevé de 1000, le P1 n'est
        # prêt qu'à 1060 : le run peut démarrer entre les deux, aucune preuve
        # que le P1 précède le départ ; il reste à la coupure suivante.
        members, discarded = self._keep_p1_with_reading(
            [], ready_ts=1060.0, checked_ts=1000.0)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertIn("après le relevé forgeron", discarded[0].detail)

    def test_recomposition_ignore_un_run_push_de_la_meme_tete(self) -> None:
        # #9889 : le workflow de paquet part aussi sur un push de la tête ; ce
        # n'est pas la ci-full et son départ ne ferme pas la fenêtre.
        members, discarded = self._keep_p1_with_reading(
            [{"event": "push", "created_at": self._iso(900.0),
              "run_started_at": self._iso(950.0)}], ready_ts=1060.0)
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_recomposition_ignore_un_run_de_pr_etranger_avant_la_ci_full(self) -> None:
        # #9889 (4e revue cx2) : tests.yml part sur toute étiquette PR ; une
        # étiquette étrangère à 10:00 (run de PR sans run-name ci-full) ne
        # borne pas le départ. P1 validé à 1060, vraie ci-full à 1120 : admis.
        members, discarded = self._keep_p1_with_reading(
            [{"display_title": "[PR #7 étiquette étrangère sur %s]" % ("c" * 40),
              "created_at": self._iso(900.0),
              "run_started_at": self._iso(950.0)},
             {"created_at": self._iso(1000.0),
              "run_started_at": self._iso(1120.0)}], ready_ts=1060.0)
        self.assertEqual([member.lot for member in members], [1, 2, 3])
        self.assertEqual(discarded, [])

    def test_recomposition_run_relance_borne_par_la_creation(self) -> None:
        # #9889 : un rerun date l'essai courant ; sa création est la seule
        # borne sûre du premier départ. P1 validé à 1060 > création 1000.
        members, discarded = self._keep_p1_with_reading(
            [{"created_at": self._iso(1000.0),
              "run_started_at": self._iso(1120.0),
              "run_attempt": 2}], ready_ts=1060.0)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertIn("après le départ réel", discarded[0].detail)

    def test_recomposition_releve_illisible_refuse_le_p1(self) -> None:
        # #9889 : un relevé en échec ne prouve aucun départ, donc aucun P1.
        refused = subprocess.CompletedProcess(["gh"], 1, b"", b"refus")
        members, discarded = self._keep_p1_with_reading(proc=refused)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertIn("sans relevé de ci-full lisible", discarded[0].detail)

    def test_keep_composition_refuse_un_p1_sans_jalon_date(self) -> None:
        # Sans date de jalon, rien ne prouve que le P1 a manqué le paquet
        # conservé avant sa ci-full : il n'est pas admis (doute → coupure
        # suivante), jamais daté d'office.
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1, state="validated")],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base, kept_ci=_kept_ci(1120.0))
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertIn("sans date", discarded[0].detail)

    def test_keep_composition_laisse_un_p2_a_la_coupure_suivante(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=2)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)

    def test_keep_composition_p1_deja_considere_au_depart_n_est_pas_admis(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        late = self.lot(3, "trois.txt", "3\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(3, late, priority=1)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded={3}, base=self.base)
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [3])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)
        self.assertIn("déjà écarté au départ", discarded[0].detail)

    def test_keep_composition_p1_en_conflit_sur_la_base_est_refuse(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        second = self.lot(2, "deux.txt", "2\n")
        # Une branche partie de la base, puis la cible avance sur le même
        # fichier : la fusion du P1 sur la base est un conflit.
        self.git("switch", "-q", "-c", "lot/9", self.base)
        self.write("shared.txt", "neuf\n")
        conflict = self.commit("#9 : conflit")
        self.git("switch", "-q", "main")
        self.write("shared.txt", "cible\n")
        base = self.commit("cible avance")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, second),
             paquet_auto.Candidate(9, conflict, priority=1,
                                   ready_ts=900.0)],
            [([1], first), ([2], second)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=base, kept_ci=_kept_ci(1000.0))
        self.assertEqual([member.lot for member in members], [1, 2])
        self.assertEqual([item.lot for item in discarded], [9])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)
        self.assertIn("ne fusionne pas proprement", discarded[0].detail)

    def test_keep_composition_p1_sans_source_dans_le_clone_est_refuse(self) -> None:
        first = self.lot(1, "un.txt", "1\n")
        members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(8, "d" * 40, priority=1,
                                   ready_ts=900.0)],
            [([1], first)], worktree=self.repo,
            already_discarded=set(),
            prior_discarded=set(), base=self.base, kept_ci=_kept_ci(1000.0))
        self.assertEqual([member.lot for member in members], [1])
        self.assertEqual([item.lot for item in discarded], [8])
        self.assertEqual(discarded[0].reason, paquet_auto.KEEP_READY_REASON)

    def test_parse_discarded_lots_ne_prend_que_le_sujet_de_la_ligne(self) -> None:
        text = (
            "## Composition (1 unité, 1 lot)\n\n"
            "| unité | lot(s) | source | commit | note |\n"
            "|---|---|---|---|---|\n"
            "| 1 | #1 | `%s` | `%s` | composition |\n\n"
            "## Écartés\n\n| lot | motif |\n|---|---|\n"
            "| #4 | conflit avec #5 |\n| #6 | exclu |\n\n"
            "## En attente (lots validés, motif calculé)\n\n"
            "| lot | motif | geste |\n|---|---|---|\n| #7 | freeze | regeler |\n"
            % ("a" * 12, "b" * 12))
        self.assertEqual(paquet_auto.parse_discarded_lots(text), {4, 6})

    def test_composition_snapshot_lit_les_ecartes_du_manifeste(self) -> None:
        manifest = ("# Paquet\n\n## Composition (1 unité, 1 lot)\n\n"
                    "| unité | lot(s) | source | commit | note |\n"
                    "|---|---|---|---|---|\n"
                    "| 1 | #7 | `%s` | `1111111` | composition |\n\n"
                    "## Écartés\n\n| lot | motif |\n|---|---|\n"
                    "| #4 | conflit |\n| #6 | déjà porté |\n"
                    % ("a" * 12))
        self.write("reviews/integration-paquet-banc.md", manifest)
        head = self.commit("manifeste")
        specs, prior = paquet_auto.composition_snapshot(
            self.repo, head, "banc")
        self.assertEqual(specs, [([7], "a" * 12)])
        self.assertEqual(set(prior), {4, 6})  # #11508 : {lot: motif}

    def test_manifeste_nomme_les_p1_admis_a_la_recomposition(self) -> None:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40),
                   paquet_auto.Unit(3, "c" * 40, "d" * 40)],
            discarded=[], head="e" * 40, admitted=[3])
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha=self.base, carrier=99,
            composition=composition, table="", tests=[], freeze_seconds=0.0)
        self.assertIn("## Recomposition (#9889)", manifest)
        self.assertIn("P1 admis : #3.", manifest)
        self.assertIn("La règle « %s »" % paquet_auto.KEEP_READY_REASON,
                      manifest)

    def test_manifeste_porte_le_motif_exclude_reason(self) -> None:
        # Témoin #4201 : une recomposition --exclude écrit au manifeste le vrai
        # motif du pilote, pas la phrase figée « ci-full rouge attribuée ».
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[], head="c" * 40)
        worktree = pathlib.Path(self.tmp.name) / "wt-exclude"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        args = argparse.Namespace(
            repo=str(self.repo), name="banc", target="main", carrier=99,
            base=None, local=True, no_packet_record=True, keep_worktree=False,
            keep_failed_hours=24.0, force=False, tests_timeout=10,
            pilot="pilote", exclude=[2],
            exclude_reason=["B de relecture posé après la composition"])
        manifests: list[str] = []

        def capture(_worktree, _rel, text, **_kwargs):
            manifests.append(text)
            return "d" * 40

        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value="a" * 40), \
                mock.patch.object(paquet_auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(paquet_auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(paquet_auto, "reader_worktree",
                                  return_value=worktree / "reader"), \
                mock.patch.object(paquet_auto, "compute_candidates",
                                  return_value=(
                                      [paquet_auto.Candidate(1, "a" * 40),
                                       paquet_auto.Candidate(2, "e" * 40)],
                                      {"ready": [1, 2], "waiting": []})), \
                mock.patch.object(paquet_auto, "compose_candidates",
                                  return_value=composition), \
                mock.patch.multiple(paquet_auto,
                    note_carrier=mock.Mock(return_value="note"),
                    contract_budget=mock.Mock(return_value=10),
                    prepublication_contracts=mock.Mock(return_value=paquet_auto.ContractPass(
                        "d" * 40, "e" * 40, paquet_auto.TestRun("contrats", [], 0, "", 0.0))),
                    verify_contract_scope=mock.Mock()), \
                mock.patch.object(paquet_auto, "run_freeze_checks",
                                  return_value=(0, "ok", 0.1)), \
                mock.patch.object(paquet_auto, "check_local_tests",
                                  return_value=([], [], [])), \
                mock.patch.object(paquet_auto, "composition_table",
                                  return_value="## Composition (1 unité, 1 lot)\n"), \
                mock.patch.object(paquet_auto, "write_composition",
                                  side_effect=capture), \
                mock.patch.object(paquet_auto, "run_inclusion",
                                  return_value=(0, "inclusion ok")), \
                mock.patch.object(paquet_auto, "remove_worktree"):
            self.assertEqual(paquet_auto.compose_packet(args), 0)
        self.assertEqual(len(manifests), 1)
        manifest = manifests[0]
        self.assertIn("| #2 | B de relecture posé après la composition — "
                      "--exclude, recomposition sans lui |", manifest)
        self.assertNotIn("ci-full rouge attribuée", manifest)

    def test_manifeste_echappe_le_motif_du_pilote(self) -> None:
        # Le motif est du texte libre : ni `|` ni saut de ligne dans la table.
        composition = paquet_auto.Composition(
            units=[], discarded=[paquet_auto.Discarded(
                7, "rouge local | test_l84_serve", "")], head="a" * 40)
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha=self.base, carrier=99,
            composition=composition, table="", tests=[], freeze_seconds=0.0)
        self.assertIn("| #7 | rouge local / test_l84_serve |", manifest)

    def test_worktree_d_echec_ancien_est_purge(self) -> None:
        path = pathlib.Path(self.tmp.name) / "paquet-auto-vieux"
        self.git("worktree", "add", "-b", "tmp/vieux", str(path), self.base,
                 cwd=self.repo)
        removed = paquet_auto.prune_stale_worktrees(
            self.repo, 1, now=time.time() + 3600)
        self.assertIn(str(path), removed)
        self.assertFalse(path.exists())

    def test_11494_arbre_d_unite_orphelin_purge_sans_attendre(self) -> None:
        # une passe tuée avant son `finally` laisse son arbre d'unité détaché :
        # la passe suivante le retire, même récent et même avec 0 h de garde
        path = pathlib.Path(self.tmp.name) / "paquet-auto-unite-orphelin"
        self.git("worktree", "add", "--detach", str(path), self.base,
                 cwd=self.repo)
        diag = pathlib.Path(self.tmp.name) / "paquet-auto-recent"
        self.git("worktree", "add", "-b", "tmp/recent", str(diag), self.base,
                 cwd=self.repo)
        self.addCleanup(lambda: self.git(
            "worktree", "remove", "--force", str(diag), cwd=self.repo,
            check=False))
        removed = paquet_auto.prune_stale_worktrees(self.repo, 0)
        self.assertEqual(removed, [str(path)])
        self.assertFalse(path.exists())
        self.assertTrue(diag.exists())

    def test_11494_arbre_d_unite_garde_si_une_composition_vit(self) -> None:
        path = pathlib.Path(self.tmp.name) / "paquet-auto-unite-en-vol"
        self.git("worktree", "add", "--detach", str(path), self.base,
                 cwd=self.repo)
        self.addCleanup(lambda: self.git(
            "worktree", "remove", "--force", str(path), cwd=self.repo,
            check=False))
        lock = paquet_auto.package_lock_path(self.repo, "h-autre")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("hote:12345", encoding="ascii")
        with mock.patch.object(paquet_auto, "composition_holder",
                               return_value=("hote", 12345)):
            removed = paquet_auto.prune_stale_worktrees(self.repo, 24)
            self.assertEqual(removed, [])
            # ni la borne d'âge : une composition longue garde son arbre
            removed = paquet_auto.prune_stale_worktrees(
                self.repo, 1, now=time.time() + 48 * 3600)
        self.assertEqual(removed, [])
        self.assertTrue(path.exists())
        # une composition qui démarre pendant la purge (après la lecture de
        # la liste) arrête le retrait : la vie est relue avant chaque arbre
        alive = iter([None, ("hote", 999)])
        with mock.patch.object(paquet_auto, "composition_holder",
                               side_effect=lambda *_a: next(alive, ("hote", 999))):
            removed = paquet_auto.prune_stale_worktrees(self.repo, 24)
        self.assertEqual(removed, [])
        self.assertTrue(path.exists())
        # la composition finie, l'arbre part au passage suivant
        removed = paquet_auto.prune_stale_worktrees(self.repo, 24)
        self.assertEqual(removed, [str(path)])

    def test_reprise_ferme_le_worktree_garde_par_la_tentative_1(self) -> None:
        # #3916 : la tentative 1 a échoué et gardé son worktree sur la branche
        # du paquet ; la reprise (--force) le ferme puis recompose.
        branch = "integration/paquet-h-reprise"
        kept = paquet_auto.make_worktree(self.repo, self.base, branch)
        self.addCleanup(shutil.rmtree, kept, True)
        self.assertTrue(kept.name.startswith("paquet-auto-"))
        logged: list[str] = []
        paquet_auto.clear_local_branch(self.repo, branch, log=logged.append)
        self.assertFalse(kept.exists())
        self.assertIn(str(kept), "\n".join(logged))
        again = paquet_auto.make_worktree(self.repo, self.base, branch)
        self.addCleanup(paquet_auto.remove_worktree, self.repo, again)
        self.assertEqual(paquet_auto.rev(again, "HEAD"), self.base)

    def test_reprise_refuse_un_worktree_qui_n_est_pas_le_sien(self) -> None:
        branch = "integration/paquet-autre"
        path = pathlib.Path(self.tmp.name) / "a-la-main"
        self.git("worktree", "add", "-b", branch, str(path), self.base)
        with self.assertRaises(paquet_auto.InputError):
            paquet_auto.clear_local_branch(self.repo, branch, log=lambda _l: None)
        self.assertTrue(path.exists())

    # -- #4329 : verrou de composition par nom de paquet -------------------
    def test_verrou_de_composition_par_nom(self) -> None:
        name = "h-verrou"
        self.assertIsNone(paquet_auto.composition_holder(self.repo, name))
        lock = paquet_auto.PackageLock(self.repo, name)
        lock.acquire()
        try:
            self.assertEqual(
                paquet_auto.composition_holder(self.repo, name),
                (socket.gethostname(), os.getpid()))
            with self.assertRaises(paquet_auto.CompositionBusy):
                paquet_auto.PackageLock(self.repo, name).acquire()
            self.assertIsNone(paquet_auto.composition_holder(self.repo, "h-autre"))
        finally:
            lock.release()
        self.assertIsNone(paquet_auto.composition_holder(self.repo, name))

    def test_clear_ignore_son_propre_verrou(self) -> None:
        # La composition qui recompose tient elle-même le verrou : la reprise
        # doit continuer à fermer le worktree de sa tentative morte.
        branch = "integration/paquet-h-propre"
        kept = paquet_auto.make_worktree(self.repo, self.base, branch)
        self.addCleanup(shutil.rmtree, kept, True)
        lock = paquet_auto.PackageLock(self.repo, "h-propre")
        lock.acquire()
        try:
            paquet_auto.clear_local_branch(self.repo, branch,
                                           log=lambda _l: None)
        finally:
            lock.release()
        self.assertFalse(kept.exists())
        self.assertIsNone(paquet_auto.rev(self.repo, "refs/heads/" + branch))

    def test_recomposition_ne_touche_pas_un_worktree_vivant(self) -> None:
        # #4329 : le lancement manuel et le tic ne se partagent pas le même
        # nom de paquet ; le worktree du vivant reste, puis se nettoie à sa
        # mort (le noyau rend le flock).
        branch = "integration/paquet-h-verrou-vivant"
        kept = paquet_auto.make_worktree(self.repo, self.base, branch)
        self.addCleanup(shutil.rmtree, kept, True)
        marker = pathlib.Path(self.tmp.name) / "verrou-pris"
        code = (
            "import importlib.util, pathlib, sys, time\n"
            "spec = importlib.util.spec_from_file_location("
            "'paquet_auto_lock', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "sys.modules[spec.name] = module\n"
            "spec.loader.exec_module(module)\n"
            "module.PackageLock(pathlib.Path(sys.argv[2]), sys.argv[3]).acquire()\n"
            "pathlib.Path(sys.argv[4]).write_text('locked', encoding='ascii')\n"
            "time.sleep(120)\n")
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(SCRIPT), str(self.repo),
             "h-verrou-vivant", str(marker)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def stop() -> None:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
            for pipe in (child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()

        self.addCleanup(stop)
        deadline = time.time() + 20
        while (not marker.exists() and child.poll() is None
               and time.time() < deadline):
            time.sleep(0.05)
        if not marker.exists():
            child.kill()
            _out, err = child.communicate(timeout=10)
            self.fail("verrou enfant non pris : %s" % err)
        with self.assertRaises(paquet_auto.CompositionBusy) as caught:
            paquet_auto.clear_local_branch(self.repo, branch,
                                           log=lambda _l: None)
        message = str(caught.exception)
        self.assertIn("composition en cours", message)
        self.assertIn("%s:%d" % (socket.gethostname(), child.pid), message)
        self.assertTrue(kept.exists())
        child.kill()
        child.wait(timeout=10)
        paquet_auto.clear_local_branch(self.repo, branch, log=lambda _l: None)
        self.assertFalse(kept.exists())
        self.assertIsNone(paquet_auto.rev(self.repo, "refs/heads/" + branch))

    def test_purge_ne_touche_pas_une_composition_vivante(self) -> None:
        path = pathlib.Path(self.tmp.name) / "paquet-auto-vivant"
        branch = "integration/paquet-h-purge-vivante"
        self.git("worktree", "add", "-b", branch, str(path), self.base,
                 cwd=self.repo)
        self.addCleanup(lambda: self.git(
            "worktree", "remove", "--force", str(path), cwd=self.repo,
            check=False))
        with mock.patch.object(paquet_auto, "composition_holder",
                               return_value=("hote", 12345)):
            removed = paquet_auto.prune_stale_worktrees(
                self.repo, 1, now=time.time() + 3600)
        self.assertNotIn(str(path), removed)
        self.assertTrue(path.exists())

    def test_main_rend_le_code_de_composition_en_cours(self) -> None:
        with mock.patch.object(
                paquet_auto, "compose_packet",
                side_effect=paquet_auto.CompositionBusy("banc", "hote", 7)):
            code = paquet_auto.main(["--name", "banc", "--carrier", "1"])
        self.assertEqual(code, paquet_auto.IN_PROGRESS_RC)

    def test_compose_packet_refuse_une_composition_vivante(self) -> None:
        # Deux compositions du même nom : la seconde s'arrête au verrou, avant
        # de lire l'état ou de toucher au worktree de la première.
        name = "h-compose-vivante"
        args = argparse.Namespace(
            repo=str(self.repo), name=name, target="main", carrier=99,
            force=True, no_packet_record=True, local=True, keep_worktree=False,
            keep_failed_hours=24.0, tests_timeout=10, pilot="pilote")
        lock = paquet_auto.PackageLock(self.repo, name)
        lock.acquire()
        try:
            with self.assertRaises(paquet_auto.CompositionBusy) as caught:
                paquet_auto.compose_packet(args)
        finally:
            lock.release()
        self.assertIn("composition en cours", str(caught.exception))
        branch = paquet_auto.package_branch(name)
        self.assertIsNone(paquet_auto.rev(self.repo, "refs/heads/" + branch))
        self.assertEqual(paquet_auto._worktrees_on(self.repo, branch), [])

    def test_branche_de_candidat_invalide_refusee_avant_fetch(self) -> None:
        candidate = paquet_auto.Candidate(
            1, "deadbeef" * 5, branch="--upload-pack=evil")
        with self.assertRaises(paquet_auto.InputError):
            paquet_auto.ensure_source(self.repo, candidate)

    def test_source_remise_fetchee_par_sa_ref(self) -> None:
        # #3916 : la remise n'est que sous refs/ameesh/resolutions/ d'origin ;
        # fetcher la branche ne l'apporte pas, sa ref si.
        origin = pathlib.Path(self.tmp.name) / "origin"
        self.git("clone", "-q", "--bare", str(self.repo), str(origin))
        remise = self.lot(7, "remise.txt", "remise\n")
        ref = "refs/ameesh/resolutions/7/main-%s" % remise[:9]
        self.git("push", "-q", str(origin), "%s:%s" % (remise, ref))
        self.git("branch", "-D", "lot/7")
        clone = pathlib.Path(self.tmp.name) / "clone"
        self.git("clone", "-q", "--no-local", str(origin), str(clone))
        self.assertIsNone(paquet_auto.rev(clone, remise))
        candidate = paquet_auto.Candidate(
            7, remise, branch="lot/7", remise_ref=ref)
        paquet_auto.ensure_source(clone, candidate)
        self.assertEqual(candidate.source, remise)

    def test_remise_d_un_autre_lot_refusee_avant_fetch(self) -> None:
        for ref in ("refs/ameesh/resolutions/8/main-abc",
                    "refs/heads/main", "--upload-pack=evil",
                    "refs/ameesh/resolutions/7/"):
            candidate = paquet_auto.Candidate(7, "deadbeef" * 5, remise_ref=ref)
            with self.assertRaises(paquet_auto.InputError, msg=ref):
                paquet_auto.ensure_source(self.repo, candidate)

    def test_conflit_ecarte_sans_rien_commiter(self) -> None:
        first, conflict, third = self.fixture()
        worktree = self.worktree("banc")
        composition = paquet_auto.compose_candidates(
            worktree,
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, conflict),
             paquet_auto.Candidate(3, third)],
            99,
            compose_script=COMPOSE,
            record_package=False,
            log=lambda _line: None,
        )
        self.assertEqual([unit.lot for unit in composition.units], [1, 3])
        self.assertEqual(len(composition.discarded), 1)
        self.assertEqual(composition.discarded[0].lot, 2)
        self.assertEqual(composition.discarded[0].reason, "conflit, coupure suivante")
        self.assertIn("shared.txt", composition.discarded[0].detail)
        # Aucun commit du candidat conflictuel, aucune fusion en cours, arbre propre.
        log = self.git("log", "--first-parent", "--format=%s",
                       cwd=worktree).stdout
        self.assertNotIn("#2", log)
        self.assertEqual(
            self.git("status", "--porcelain", cwd=worktree).stdout, "")
        self.assertNotEqual(
            self.git("rev-parse", "--verify", "--quiet", "MERGE_HEAD",
                     cwd=worktree, check=False).returncode, 0)
        self.assertEqual(self.rev("HEAD", cwd=worktree), composition.head)

    # -- #8395 : fragments de révision du contrat --------------------------
    def _compose_contract(self, lots, name: str):
        worktree = self.worktree(name)
        composition = paquet_auto.compose_candidates(
            worktree,
            [paquet_auto.Candidate(lot, source) for lot, source in lots],
            99, compose_script=COMPOSE, record_package=False,
            log=lambda _line: None, contract_date="2026-11-28")
        return worktree, composition

    def assertFold(self, worktree, composition, name: str) -> None:
        from ameesh import review_contract_fold

        manifest = paquet_auto.build_manifest(
            name=name, target="main", base_sha=self.base, carrier=99,
            composition=composition,
            table=self.contract_table(composition.units), tests=[],
            freeze_seconds=0.0)
        commit, errors = review_contract_fold.verified_fold_commit(
            worktree, composition.head, manifest)
        self.assertEqual(errors, [])
        self.assertEqual(commit, self.rev(composition.contract.head,
                                          cwd=worktree))

    def test_two_fragments_are_folded_in_one_contract_commit(self) -> None:
        self.install_contract()
        first = self.contract_lot(
            4, "adds: `ameesh quatre --json` (#4): a read; it is additive to "
               "{previous}.\n\n## Quatre\n\nThe quatre read.\n")
        second = self.contract_lot(
            5, "adds: `ameesh cinq --json` (#5): a read; it is additive to "
               "{previous}.\n")
        worktree, composition = self._compose_contract(
            [(4, first), (5, second)], "contrat-deux")
        self.assertEqual([unit.lot for unit in composition.units], [4, 5])
        self.assertIsNotNone(composition.contract)
        self.assertEqual(composition.head, composition.contract.head)
        self.assertNotEqual(composition.head, composition.units[-1].commit)
        self.assertEqual(self.rev("HEAD", cwd=worktree), composition.head)
        subject = self.git("log", "-1", "--format=%s", cwd=worktree).stdout
        self.assertIn("contrat module v1", subject)
        base, four, five = self.contract_revisions()
        text = (worktree / "docs/api/module-contract-v1.md").read_text(
            encoding="utf-8")
        self.assertIn("Contract revision: **%s, 28 November 2026**" % five, text)
        self.assertIn("Revision %s adds `ameesh quatre --json` (#4)" % four, text)
        self.assertIn("additive to %s" % base, text)
        self.assertIn("Revision %s adds `ameesh cinq --json` (#5)" % five, text)
        self.assertIn("additive to %s" % four, text)
        self.assertIn("## Quatre\n\nThe quatre read.", text)
        self.assertLess(text.index("## Quatre"), text.index(
            "<!-- contract-revision-sections:"))
        self.assertFalse((worktree / "docs/api/module-contract-v1.d/4.md").exists())
        self.assertFalse((worktree / "docs/api/module-contract-v1.d/5.md").exists())
        surface = json.loads((worktree / "docs/api/module-contract-v1.surface.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(surface["contract"], five)
        version = (worktree / "src/ameesh/public/__init__.py").read_text(
            encoding="utf-8")
        self.assertIn('CONTRACT_VERSION = "%s"' % five, version)
        manifest = paquet_auto.build_manifest(
            name="contrat-deux", target="main", base_sha=self.base, carrier=99,
            composition=composition,
            table=self.contract_table(composition.units), tests=[],
            freeze_seconds=0.0)
        self.assertIn("## Contrat module v1", manifest)
        self.assertIn("%s (#4, fragment), %s (#5, fragment)" % (four, five),
                      manifest)
        self.assertIn("`%s`" % composition.contract.head, manifest)
        # #8417 : le pliage réel du composeur passe le contrôle partagé
        self.assertFold(worktree, composition, "contrat-deux")

    def test_a_fold_without_date_uses_the_module_clock(self) -> None:
        # #8506 : le tic horaire ne passe aucune date de composition ; le
        # pliage doit prendre celle de l'horloge du module au lieu de lever
        # NameError sur `datetime` (utilisé au niveau module sans import,
        # #8395). L'horloge est figée : aucune fixture ne dépend du jour (H3).
        self.install_contract()
        first = self.contract_lot(
            4, "adds: `ameesh quatre --json` (#4): a read; it is additive to "
               "{previous}.\n")
        worktree = self.worktree("contrat-sans-date")
        fixed = datetime.datetime(2026, 11, 29, 12, 0, 0)
        with mock.patch.object(paquet_auto, "datetime",
                               mock.Mock(now=lambda: fixed)):
            composition = paquet_auto.compose_candidates(
                worktree, [paquet_auto.Candidate(4, first)], 99,
                compose_script=COMPOSE, record_package=False,
                log=lambda _line: None)
        self.assertIsNotNone(composition.contract)
        base, revision, _ = self.contract_revisions()
        self.assertEqual(composition.contract.revisions,
                         [(revision, 4, "fragment")])
        text = (worktree / "docs/api/module-contract-v1.md").read_text(
            encoding="utf-8")
        self.assertIn("Contract revision: **%s, 29 November 2026**" % revision,
                      text)
        self.assertIn("additive to %s" % base, text)
        self.assertFold(worktree, composition, "contrat-sans-date")

    def test_an_old_style_revision_is_renumbered_after_a_fragment(self) -> None:
        self.install_contract()
        base, first, second = self.contract_revisions()
        # Le lot 4 écrit son numéro à l'ancienne manière (base + 1, son en-tête).
        self.git("switch", "-q", "-c", "lot/4", "main", cwd=self.repo)
        text = (self.repo / "docs/api/module-contract-v1.md").read_text(
            encoding="utf-8")
        text = text.replace("Contract revision: **%s," % base,
                            "Contract revision: **%s," % first)
        text = text.replace(
            "\n\nThe [Contoso mapping]",
            "\nRevision %s adds `ameesh ancien` (#4); it is additive to %s."
            "\n\nThe [Contoso mapping]" % (first, base), 1)
        self.write("docs/api/module-contract-v1.md", text)
        old_style = self.commit("#4 : révision écrite")
        self.git("switch", "-q", "main", cwd=self.repo)
        fragment_lot = self.contract_lot(
            5, "adds: `ameesh cinq --json` (#5): a read; it is additive to "
               "{previous}.\n")
        worktree, composition = self._compose_contract(
            [(5, fragment_lot), (4, old_style)], "contrat-ancien")
        self.assertEqual(composition.contract.revisions,
                         [(first, 5, "fragment"), (second, 4, "legacy")])
        text = (worktree / "docs/api/module-contract-v1.md").read_text(
            encoding="utf-8")
        self.assertIn("Contract revision: **%s, 28 November 2026**" % second,
                      text)
        self.assertIn("Revision %s adds `ameesh ancien` (#4); it is additive "
                      "to %s." % (second, first), text)
        self.assertNotIn("Revision %s adds `ameesh ancien`" % first, text)
        self.assertFold(worktree, composition, "contrat-ancien")

    def test_a_malformed_fragment_refuses_composition_naming_the_lot(self) -> None:
        self.install_contract()
        broken = self.contract_lot(4, "## section without adds\n\ntext\n")
        worktree = self.worktree("contrat-casse")
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            paquet_auto.compose_candidates(
                worktree, [paquet_auto.Candidate(4, broken)], 99,
                compose_script=COMPOSE, record_package=False,
                log=lambda _line: None, contract_date="2026-11-28")
        self.assertIn("#4", str(caught.exception))
        self.assertIn("adds:", str(caught.exception))
        # Aucun commit de pliage : la tête reste la fusion de l'unité.
        self.assertNotIn("contrat module v1", self.git(
            "log", "--format=%s", cwd=worktree).stdout)

    def _fake_candidates(self, payload: dict, code: int) -> str:
        data = pathlib.Path(self.tmp.name) / "candidats.json"
        data.write_text(json.dumps(payload), encoding="utf-8")
        fake = (
            "import pathlib, sys\n"
            "print(pathlib.Path(%r).read_text(encoding='utf-8'))\n"
            "sys.exit(%d)\n" % (str(data), code)
        )
        self.write("scripts/paquet-candidats.py", fake)
        return self.commit("faux candidats")

    def test_lot_en_erreur_jamais_compose(self) -> None:
        payload = {
            "schema": "ameesh-packet-candidates/1",
            "base_source": "option",
            "ready": [7, 8],
            "candidates": [
                {"work_item": 7, "source": self.base},
                {"work_item": 8, "source": self.base},
            ],
            "errors": ["#7 : porte illisible"],
            "errors_by_lot": [{"work_item": 7, "error": "porte illisible"}],
        }
        head = self._fake_candidates(payload, 3)
        worktree = self.worktree("candidats", head)
        ready = pathlib.Path(self.tmp.name) / "prets.txt"
        candidates, got = paquet_auto.compute_candidates(
            worktree, "main", self.base, ready)
        self.assertEqual([candidate.lot for candidate in candidates], [8])
        errors = paquet_auto.error_discards(got)
        self.assertEqual([item.lot for item in errors], [7])
        self.assertIn("jamais composé", errors[0].reason)
        self.assertIn("porte illisible", errors[0].detail)

    def test_remise_portee_par_le_candidat(self) -> None:
        ref = "refs/ameesh/resolutions/7/main-fb029a526"
        payload = {
            "schema": "ameesh-packet-candidates/1",
            "base_source": "option",
            "ready": [7, 8],
            "candidates": [
                {"work_item": 7, "source": self.base,
                 "remise": {"ref": ref, "sha": self.base}},
                {"work_item": 8, "source": self.base, "remise": None},
            ],
            "errors": [],
        }
        head = self._fake_candidates(payload, 0)
        worktree = self.worktree("candidats-remise", head)
        ready = pathlib.Path(self.tmp.name) / "prets.txt"
        candidates, _got = paquet_auto.compute_candidates(
            worktree, "main", self.base, ready)
        self.assertEqual([c.remise_ref for c in candidates], [ref, ""])

    def test_candidat_porte_priorite_etat_et_jalons(self) -> None:
        # #9889 : l'admission d'un P1 à la recomposition lit la liste calculée,
        # y compris la date de ses jalons (gel effectif et dernier avis).
        payload = {
            "schema": "ameesh-packet-candidates/1",
            "base_source": "option",
            "ready": [7, 8],
            "candidates": [
                {"work_item": 7, "source": self.base, "priority": 1,
                 "state": "validated",
                 "freeze": {"declared": {"at_ts": 100.0},
                            "verdict": {"at_ts": 200.0}}},
                {"work_item": 8, "source": self.base, "priority": 2,
                 "state": "qa"},
            ],
            "errors": [],
        }
        head = self._fake_candidates(payload, 0)
        worktree = self.worktree("candidats-priorite", head)
        ready = pathlib.Path(self.tmp.name) / "prets.txt"
        candidates, _got = paquet_auto.compute_candidates(
            worktree, "main", self.base, ready)
        self.assertEqual([(c.priority, c.state, c.ready_ts) for c in candidates],
                         [(1, "validated", 200.0), (2, "qa", 0.0)])

    def test_candidate_ready_ts_sans_jalon_date_vaut_zero(self) -> None:
        self.assertEqual(paquet_auto.candidate_ready_ts({}), 0.0)
        self.assertEqual(paquet_auto.candidate_ready_ts({"freeze": None}), 0.0)
        self.assertEqual(paquet_auto.candidate_ready_ts(
            {"freeze": {"declared": {"at_ts": "illisible"}}}), 0.0)

    def _pr_run(self, head: str, *, start=None, created=None, attempt: int = 1,
                status: str = "in_progress", label: str = "full",
                title: str | None = None, event: str = "pull_request",
                run_id: int | None = None) -> dict:
        """#9889 : une exécution telle que la liste `actions/runs` la rend."""
        run = {"head_sha": head, "event": event, "run_attempt": attempt,
               "status": status,
               "display_title": title if title is not None else
               "[PR #7 ci-%s-%s base %s]" % (label, head, "d" * 40),
               "created_at": self._iso(created) if created is not None else None,
               "run_started_at": self._iso(start) if start is not None else None}
        if run_id is not None:
            run["id"] = run_id
        return run

    def _reading(self, runs, *, payload=None, **patches):
        head = "a" * 40
        if payload is None:
            payload = [{"total_count": len(runs), "workflow_runs": runs}]
        proc = subprocess.CompletedProcess(
            ["gh"], 0, json.dumps(payload).encode(), b"")
        with mock.patch.object(paquet_auto, "run_command", return_value=proc):
            for name, value in patches.items():
                patch = mock.patch.object(paquet_auto, name, return_value=value)
                patch.start()
                self.addCleanup(patch.stop)
            return paquet_auto.kept_ci_started(self.repo, 99, head)

    def test_kept_ci_started_lit_le_depart_reel_de_la_ci_full(self) -> None:
        # #9889 (revues cx2) : la borne est `run_started_at` des exécutions
        # **de la ci-full** (run-name `ci-full-<tête>`), la plus tôt ; ni la
        # création, ni un push du même commit, ni un run de PR ordinaire ne
        # datent ce départ.
        head = "a" * 40
        runs = [
            self._pr_run(head, start=300.0, created=200.0),
            self._pr_run(head, start=260.0, created=150.0),
            self._pr_run(head, event="push", start=60.0, created=50.0),
            self._pr_run(head, start=100.0, created=90.0,
                         title="[PR #7 tests ordinaires]"),
        ]
        reading = self._reading(runs)
        self.assertTrue(reading.readable)
        self.assertEqual(reading.departed_ts, 260.0)
        self.assertGreater(reading.checked_ts, 0)

    def test_kept_ci_started_run_en_file_ouvre_la_fenetre(self) -> None:
        # #9889 (3e revue cx2) : un run encore en file n'a pas de départ ; la
        # fenêtre reste ouverte et `checked_ts` est l'instant d'avant la
        # requête, seule borne pour un P1 déjà prêt.
        head = "a" * 40
        runs = [self._pr_run(head, status="queued", created=200.0)]
        with mock.patch.object(paquet_auto.time, "time", return_value=1000.0):
            reading = self._reading(runs)
        self.assertTrue(reading.readable)
        self.assertEqual(reading.departed_ts, 0.0)
        self.assertEqual(reading.checked_ts, 1000.0)

    def test_kept_ci_started_relance_borne_par_la_creation(self) -> None:
        # #9889 : `run_started_at` date l'essai courant d'un rerun ; la
        # création, antérieure au premier départ, est la seule borne sûre.
        head = "a" * 40
        reading = self._reading(
            [self._pr_run(head, attempt=2, created=200.0, start=300.0)])
        self.assertTrue(reading.readable)
        self.assertEqual(reading.departed_ts, 200.0)

    def test_kept_ci_started_dispatch_correle_par_seen(self) -> None:
        # #9889 : une ci-full dispatchée n'a pas de run-name d'étiquette ; la
        # marque `applied` de la demande porte `seen`, le plus grand id connu
        # avant la pose. Seul un dispatch postérieur (id > seen) compte.
        head = "a" * 40
        runs = [self._pr_run(head, event="workflow_dispatch", run_id=120,
                             created=200.0, start=300.0),
                self._pr_run(head, event="workflow_dispatch", run_id=90,
                             created=50.0, start=60.0)]
        reading = self._reading(runs, _ci_full_request_mark={"seen": 100})
        self.assertTrue(reading.readable)
        self.assertEqual(reading.departed_ts, 300.0)

    def test_kept_ci_started_dispatch_sans_marque_ne_prouve_rien(self) -> None:
        # #9889 : sans marque corrélable, un dispatch ne prouve pas qu'il est
        # la ci-full de cette demande ; aucun P1 n'est admis.
        head = "a" * 40
        reading = self._reading(
            [self._pr_run(head, event="workflow_dispatch", run_id=120,
                          created=200.0, start=300.0)],
            _ci_full_request_mark=None)
        self.assertFalse(reading.readable)
        self.assertIn("sans marque", reading.why)

    def test_kept_ci_started_releve_incomplet_ne_prouve_rien(self) -> None:
        # #9889 : `total_count` dit plus de runs que la liste n'en porte ; le
        # run cherché peut manquer, aucune preuve du départ.
        head = "a" * 40
        payload = [{"total_count": 2, "workflow_runs": [
            self._pr_run(head, created=200.0, start=300.0)]}]
        reading = self._reading([], payload=payload)
        self.assertFalse(reading.readable)
        self.assertIn("incomplet", reading.why)

    def test_kept_ci_started_run_sans_demarrage_ne_prouve_rien(self) -> None:
        # #9889 : un run qui n'est plus en file sans `run_started_at` a pu
        # démarrer ; sans date, aucune preuve, aucun P1 admis.
        head = "a" * 40
        reading = self._reading(
            [self._pr_run(head, status="in_progress", created=200.0)])
        self.assertFalse(reading.readable)
        self.assertIn("sans date de démarrage", reading.why)

    def test_kept_ci_started_autre_tete_ne_prouve_rien(self) -> None:
        # #9889 : une réponse qui ne porte pas la tête demandée est inattendue ;
        # elle ne prouve rien de son départ.
        head = "a" * 40
        reading = self._reading(
            [self._pr_run("b" * 40, status="queued", created=200.0)])
        self.assertFalse(reading.readable)
        self.assertIn("autre tête", reading.why)

    def test_kept_ci_started_lit_la_forge_pas_la_collecte_locale(self) -> None:
        # #9889 (3e revue cx2) : la preuve est une lecture forgeron fraîche,
        # complète, de la tête ; jamais la collecte asynchrone `ameesh ci
        # status`, qui peut ignorer un run déjà démarré.
        head = "a" * 40
        proc = subprocess.CompletedProcess(
            ["gh"], 0, b'[{"total_count": 0, "workflow_runs": []}]', b"")
        with mock.patch.object(paquet_auto, "run_command",
                               return_value=proc) as launched:
            reading = paquet_auto.kept_ci_started(self.repo, 99, head)
        self.assertTrue(reading.readable)
        cmd = launched.call_args.args[0]
        self.assertEqual(cmd[0], "gh")
        self.assertEqual(cmd[1], "api")
        endpoint = next(arg for arg in cmd if "head_sha=%s" % head in arg)
        self.assertIn("per_page=%d" % paquet_auto.KEEP_CI_RUNS_PER_PAGE, endpoint)
        self.assertIn("--paginate", cmd)
        self.assertIn("--slurp", cmd)
        self.assertNotIn("ameesh", cmd)

    def test_kept_ci_started_repli_sans_slurp(self) -> None:
        # #9889 (revue impl-12) : le gh 2.45 des hôtes refuse `--slurp` ; la
        # lecture est rejouée sans lui, pages concaténées décodées une à une.
        head = "a" * 40
        unsupported = subprocess.CompletedProcess(
            ["gh"], 2, b"", b"unknown flag: --slurp")
        page = {"total_count": 1,
                "workflow_runs": [self._pr_run(head, created=200.0, start=300.0)]}
        fallback = subprocess.CompletedProcess(
            ["gh"], 0, json.dumps(page).encode(), b"")
        with mock.patch.object(paquet_auto, "run_command",
                               side_effect=[unsupported, fallback]) as launched:
            reading = paquet_auto.kept_ci_started(self.repo, 99, head)
        self.assertTrue(reading.readable)
        self.assertEqual(reading.departed_ts, 300.0)
        first, second = launched.call_args_list
        self.assertIn("--slurp", first.args[0])
        self.assertNotIn("--slurp", second.args[0])

    def test_kept_ci_started_illisible_ne_prouve_rien(self) -> None:
        # #9889 : sans relevé lisible, aucune preuve du départ, aucun P1 admis.
        with mock.patch.object(paquet_auto, "run_command",
                               side_effect=paquet_auto.PaquetAutoError("ko")):
            self.assertFalse(
                paquet_auto.kept_ci_started(self.repo, 99, "a" * 40).readable)
        refused = subprocess.CompletedProcess(["gh"], 1, b"", b"refus")
        with mock.patch.object(paquet_auto, "run_command",
                               return_value=refused):
            self.assertFalse(
                paquet_auto.kept_ci_started(self.repo, 99, "a" * 40).readable)
        garbage = subprocess.CompletedProcess(["gh"], 0, b"pas du json", b"")
        with mock.patch.object(paquet_auto, "run_command",
                               return_value=garbage):
            self.assertFalse(
                paquet_auto.kept_ci_started(self.repo, 99, "a" * 40).readable)
        empty = subprocess.CompletedProcess(["gh"], 0, b"[]", b"")
        with mock.patch.object(paquet_auto, "run_command", return_value=empty):
            self.assertFalse(
                paquet_auto.kept_ci_started(self.repo, 99, "a" * 40).readable)

    def test_erreur_globale_interrompt_la_composition(self) -> None:
        payload = {
            "schema": "ameesh-packet-candidates/1",
            "base_source": "option",
            "ready": [],
            "candidates": [],
            "errors": ["base illisible"],
            "errors_by_lot": [],
        }
        head = self._fake_candidates(payload, 1)
        worktree = self.worktree("candidats-erreur", head)
        ready = pathlib.Path(self.tmp.name) / "prets.txt"
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            paquet_auto.compute_candidates(worktree, "main", self.base, ready)
        self.assertIn("base illisible", str(caught.exception))

    def test_grouped_composition_admits_every_lot(self):
        source = "a" * 40
        composition = paquet_auto.Composition(
            [paquet_auto.Unit(1, source, "b" * 40)], [], "b" * 40)
        table = ("## Composition\n\n| ordre | lots | source | commit | note |\n"
                 "|---|---|---|---|---|\n"
                 "| 1 | #1, #2 | `%s` | `%s` | résolution |\n" % (source, "b" * 40))
        manifest = paquet_auto.build_manifest(
            name="grouped", target="main", base_sha=self.base, carrier=99,
            composition=composition, table=table, tests=[], freeze_seconds=0.0)
        from ameesh import packet_parallel
        self.assertEqual(packet_parallel.manifest_units(manifest), [
            {"work_item": 1, "source": source},
            {"work_item": 2, "source": source}])
        self.assertIn("1 unités, 2 lots", manifest)

    def test_manifeste_lu_par_le_controle_d_inclusion(self) -> None:
        first, conflict, third = self.fixture()
        worktree = self.worktree("inclusion")
        composition = paquet_auto.compose_candidates(
            worktree,
            [paquet_auto.Candidate(1, first),
             paquet_auto.Candidate(2, conflict),
             paquet_auto.Candidate(3, third)],
            99,
            compose_script=COMPOSE,
            record_package=False,
            log=lambda _line: None,
        )
        table = paquet_auto.composition_table(worktree, self.base, COMPOSE)
        # #4581 : un lot prêt depuis la composition (jamais composé) est nommé
        # aux écartés ; le contrôle d'inclusion l'accepte comme expliqué.
        composition.discarded.append(paquet_auto.Discarded(
            4, paquet_auto.KEEP_READY_REASON, "hors composition conservée"))
        # #9889 : la section d'admission d'un P1 composé ne trouble pas le
        # contrôle d'inclusion (aucun tableau, ids non sujets).
        composition.admitted = [3]
        manifest = paquet_auto.build_manifest(
            name="inclusion", target="main", base_sha=self.base, carrier=99,
            composition=composition, table=table, tests=[], freeze_seconds=0.0)
        self.assertIn("## Recomposition (#9889)", manifest)
        rel = "reviews/integration-paquet-inclusion.md"
        self.write(rel, manifest, cwd=worktree)
        head = self.commit("manifeste", cwd=worktree)
        ready = pathlib.Path(self.tmp.name) / "prets.txt"
        ready.write_text("#1\n#2\n#3\n#4\n", encoding="utf-8")
        expected = pathlib.Path(self.tmp.name) / "attendus.txt"
        expected.write_text("#1\n#3\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(INCLUSION), "--repo", str(worktree),
             "--manifest", str(worktree / rel), "--head", head,
             "--ready-file", str(ready), "--expected-file", str(expected)],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("VERDICT : aucun défaut", proc.stdout)
        # La table d'admissions ne cite que les lots composés : #2 est écarté
        # au manifeste, pas attendu ; #4 prêt depuis la composition non plus.
        parse = self._parse_manifest(worktree / rel)
        self.assertEqual(parse.admissions, [1, 3])
        self.assertIn(2, parse.ecartes)
        self.assertIn("conflit", parse.ecartes[2])
        self.assertIn(4, parse.ecartes)
        self.assertIn(paquet_auto.KEEP_READY_REASON, parse.ecartes[4])

    def _parse_manifest(self, path: pathlib.Path):
        spec = importlib.util.spec_from_file_location("test_paquet_inclusion_script",
                                                      INCLUSION)
        module = importlib.util.module_from_spec(spec)
        sys.modules["test_paquet_inclusion_script"] = module
        spec.loader.exec_module(module)
        return module.parse_manifest(path)

    def test_rejeu_rend_le_meme_arbre(self) -> None:
        first = self.lot(11, "onze.txt", "onze\n")
        second = self.lot(12, "douze.txt", "douze\n")
        reference = self.worktree("reference")
        composition = paquet_auto.compose_candidates(
            reference,
            [paquet_auto.Candidate(11, first),
             paquet_auto.Candidate(12, second)],
            99, compose_script=COMPOSE, record_package=False,
            log=lambda _line: None)
        table = paquet_auto.composition_table(reference, self.base, COMPOSE)
        manifest = paquet_auto.build_manifest(
            name="fixture", target="main", base_sha=self.base, carrier=99,
            composition=composition, table=table, tests=[], freeze_seconds=0.0)
        self.write("reviews/integration-paquet-fixture.md", manifest, cwd=reference)
        ref = self.commit("manifeste de référence", cwd=reference)
        expected_tree = self.rev("HEAD^{tree}", cwd=reference)
        self.git("worktree", "remove", "--force", str(reference), cwd=self.repo)
        code = paquet_auto.replay(
            self.repo, ref, "fixture", self.base, compose_script=COMPOSE,
            log=lambda _line: None)
        self.assertEqual(code, 0)
        # Le rejeu supprime son worktree et sa branche temporaire ; l'arbre
        # comparé est celui de la référence.
        branches = self.git("branch", "--list", "tmp/paquet-auto-rejeu-*",
                            cwd=self.repo).stdout
        self.assertEqual(branches.strip(), "")
        self.assertEqual(self.rev(ref + "^{tree}"), expected_tree)
        # Admission (#3813) : #12 en erreur dans la liste calculée est refusé ;
        # une liste sans erreur laisse passer le même manifeste.
        bad = pathlib.Path(self.tmp.name) / "candidats-legacy.json"
        bad.write_text(json.dumps({
            "base": self.base, "ready": [11],
            "errors": ["#12 : porte illisible"],
        }), encoding="utf-8")
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            paquet_auto.replay(
                self.repo, ref, "fixture", self.base, compose_script=COMPOSE,
                candidates_json=bad, log=lambda _line: None)
        self.assertIn("#12", str(caught.exception))
        self.assertIn("erreur", str(caught.exception))
        good = pathlib.Path(self.tmp.name) / "candidats-prets.json"
        good.write_text(json.dumps({
            "base": self.base, "ready": [11, 12], "errors": [],
        }), encoding="utf-8")
        self.assertEqual(paquet_auto.replay(
            self.repo, ref, "fixture", self.base, compose_script=COMPOSE,
            candidates_json=good, log=lambda _line: None), 0)

    @unittest.skipUnless(_has_ref("b57c0380") and _has_ref("f444955b"),
                         "témoin h-31 v3 : références absentes de ce clone")
    def test_rejeu_h31_v3_refuse_le_lot_en_erreur(self) -> None:
        # Le snapshot minimal des entrées h-31 : #3506 est en erreur de porte,
        # les six autres unités de la v4 sont prêtes.
        snapshot = pathlib.Path(self.tmp.name) / "h31-candidats.json"
        snapshot.write_text(json.dumps({
            "base": "f444955b2eebcde5b096175e2c52e7a32bceda06",
            "ready": [3779, 3782, 3755, 3792, 3788, 3735],
            "errors": ["#3506 : provenance de gel illisible (cas #3781)"],
        }), encoding="utf-8")
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            paquet_auto.replay(
                REPO, "b57c0380", "h-20261026-31", "f444955b",
                candidates_json=snapshot, log=lambda _line: None)
        self.assertIn("#3506", str(caught.exception))
        self.assertIn("erreur", str(caught.exception))

    @unittest.skipUnless(_has_ref("fc59a14e") and _has_ref("f444955b"),
                         "témoin h-31 v4 : références absentes de ce clone")
    def test_rejeu_h31_v4_arbre_identique(self) -> None:
        self.assertEqual(
            paquet_auto.main(["--repo", str(REPO), "--replay", "fc59a14e",
                              "--name", "h-20261026-31", "--base", "f444955b"]),
            0)


class KeepCompositionOptionTest(unittest.TestCase):
    """#4581 : l'option de recomposition est transmise, et refuse le rejeu."""

    def test_main_transmet_keep_composition(self) -> None:
        parsed: list[str] = []
        original = paquet_auto.compose_packet
        paquet_auto.compose_packet = (
            lambda args: parsed.append(args.keep_composition) or 0)
        try:
            rc = paquet_auto.main(["--name", "h-x", "--carrier", "9",
                                   "--keep-composition", "a" * 40])
        finally:
            paquet_auto.compose_packet = original
        self.assertEqual(rc, 0)
        self.assertEqual(parsed, ["a" * 40])

    def test_rejeu_refuse_keep_composition(self) -> None:
        self.assertEqual(
            paquet_auto.main(["--name", "h-x", "--replay", "HEAD",
                              "--base", "HEAD", "--keep-composition", "a" * 40]),
            2)

    def test_publication_refuse_keep_composition(self) -> None:
        self.assertEqual(
            paquet_auto.main(["--name", "h-x", "--carrier", "9",
                              "--publish", "refs/ameesh/paquet-auto/teste/h-x",
                              "--publish-sha", "a" * 40,
                              "--keep-composition", "b" * 40]), 2)


class ContratAdditifTest(unittest.TestCase):
    """#6147 : la série locale du composeur joue le contrat additif du staging."""

    def test_la_liste_toujours_du_paquet_porte_le_contrat_additif(self) -> None:
        # #6147 : les deux séries locales du composeur (146 modules, vertes)
        # lisent tests/parts/toujours.txt ; sans `test_migrations_additives`,
        # la migration 0555 de #6090, non additive, ne les a pas fait rougir et
        # seule la ci-full l'a vue (run 42360221506).
        modules = paquet_auto.contract_modules(REPO)
        self.assertIn("tests.test_migrations_additives", modules)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10210 — garde confidentialité #9934 jouée avant la poussée d'un paquet.

Le composeur jouait `freeze-checks` sur l'arbre composé, mais pas la garde
#9934 : le paquet h-20261210-04 a été poussé avec un nom de client dans un
fichier de test, et la ci-full a rougi dans l'étape `plan`. Le tri post-rouge
a de plus annoncé « aucun échec propre au paquet (hérités seulement) » alors
qu'aucun échec de test n'avait été lu : la garde est une étape de job, pas un
test publié par `ci-flow.py`.

Ici, sans base ni forge : la garde est jouée sur une vraie pile git et le
finding est attribué au diff de l'unité (fichier ou message de commit) ; un
fichier touché par plusieurs unités est tranché par le delta de chacune, sur
le finding pertinent (une ligne décalée est retrouvée par son texte) et non
sur un autre rouge du même fichier. La boucle de `compose_packet` retire
l'unité et recompose. Un run rouge de la CI dont l'étape `garde
confidentialité clients` a échoué est lu de la même façon par
`paquet-horaire.client_guard_verdict`.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
AUTO = ROOT / "scripts" / "paquet-auto.py"
HORAIRE = ROOT / "scripts" / "paquet-horaire.py"
GUARD = ROOT / "scripts" / "garde-confidentialite-clients.py"

FAKE = "fakeclient"


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


auto = _load(AUTO, "test_paquet_auto_10210")
ph = _load(HORAIRE, "test_paquet_horaire_10210")


def _fingerprint(name: str) -> str:
    return hashlib.sha256(("ameesh-client-literal:" + name).encode()).hexdigest()


class Repo:
    """Une pile git synthétique : base, puis des unités commit par commit."""

    def __init__(self, root: pathlib.Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "banc")
        self.git("config", "user.email", "banc@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("remote", "add", "origin", "https://github.com/manaty/ameesh.git")
        (root / "scripts").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "pkg").mkdir()
        shutil.copy(GUARD, root / "scripts" / GUARD.name)
        (root / "tests" / "client_fingerprints.txt").write_text(
            "fingerprint %s %d\n" % (_fingerprint(FAKE), len(FAKE)),
            encoding="utf-8")
        (root / "pkg" / "base.txt").write_text("base\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.rev("HEAD")

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(self.root), *args],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise AssertionError("git %s : %s" % (" ".join(args), proc.stderr))
        return proc.stdout.strip()

    def rev(self, ref: str) -> str:
        return self.git("rev-parse", ref)

    def unit(self, files: dict[str, str | None], message: str) -> str:
        for path, text in files.items():
            target = self.root / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.rev("HEAD")

    def composition(self, commits: list[str], sources: list[str] | None = None):
        sources = sources or ["%040x" % (index + 1)
                              for index in range(len(commits))]
        return auto.Composition(
            units=[auto.Unit(index + 1, source, commit)
                   for index, (source, commit) in enumerate(zip(sources, commits))],
            discarded=[], head=commits[-1])


class ClientGuardFaultsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="paquet-10210-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(pathlib.Path(self.tmp.name) / "repo")

    def test_rouge_situe_l_unite_du_fichier(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        guilty = self.repo.unit(
            {"tests/test_guilty.py": "import unittest\n# %s:7\n" % FAKE},
            "unité 2")
        third = self.repo.unit({"pkg/b.txt": "b\n"}, "unité 3")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, guilty, third]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(list(found), [2])
        self.assertTrue(any(line.startswith("tests/test_guilty.py:")
                            for line in found[2]))

    def test_vert_ne_retire_rien(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        clean = self.repo.unit(
            {"tests/test_clean.py": "# contoso:7\n"}, "unité 2")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, clean]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual((found, why), ({}, ""))

    def test_fichier_partage_situe_la_premiere_unite(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        guilty = self.repo.unit(
            {"shared.txt": "une ligne\n# %s:7\n" % FAKE}, "unité 2")
        after = self.repo.unit(
            {"shared.txt": "une ligne\n# %s:7\nautre\n" % FAKE}, "unité 3")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, guilty, after]),
            self.repo.base, log=lambda _line: None)
        # Les deux deltas touchent le fichier ; le premier de l'empilement est
        # celui qui a introduit la citation.
        self.assertEqual(why, "")
        self.assertEqual(list(found), [2])

    def test_fichier_partage_situe_chaque_finding_sur_son_unite(self) -> None:
        """A et B touchent le même fichier : le finding de B n'est pas mis sur A.

        L'unité 2 porte le finding de la ligne 3, l'unité 3 celui de la ligne 4
        (décalés à 3 et 4 par l'unité 4 qui allonge le fichier) ; le rejeu de
        l'unité 2 est rouge, mais pas sur le finding de l'unité 3.
        """
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        red_a = self.repo.unit(
            {"shared.txt": "ligne\n# %s:7\n" % FAKE}, "unité 2")
        red_b = self.repo.unit(
            {"shared.txt": "ligne\n# %s:7\n# %s:9\n" % (FAKE, FAKE)},
            "unité 3")
        after = self.repo.unit(
            {"shared.txt": "entête\nligne\n# %s:7\n# %s:9\n" % (FAKE, FAKE)},
            "unité 4")
        found, why = auto.client_guard_faults(
            self.repo.root,
            self.repo.composition([first, red_a, red_b, after]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(sorted(found), [2, 3])
        self.assertEqual(found[2], ["shared.txt:3"])
        self.assertEqual(found[3], ["shared.txt:4"])

    def test_ligne_decalee_situe_l_unite_au_texte(self) -> None:
        """La ligne citée a bougé entre le delta de l'unité et la tête composée."""
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        guilty = self.repo.unit(
            {"tests/test_guilty.py": "# %s:7\n" % FAKE}, "unité 2")
        shifted = self.repo.unit(
            {"tests/test_guilty.py": "entête\n# %s:7\n" % FAKE}, "unité 3")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, guilty, shifted]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(found, {2: ["tests/test_guilty.py:2"]})

    def test_plusieurs_findings_d_une_unite(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        guilty = self.repo.unit(
            {"tests/test_two.py": "# %s:7\n# %s:9\n" % (FAKE, FAKE)},
            "unité 2")
        after = self.repo.unit(
            {"tests/test_two.py": "entête\n# %s:7\n# %s:9\n" % (FAKE, FAKE)},
            "unité 3")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, guilty, after]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(list(found), [2])
        self.assertEqual(found[2], ["tests/test_two.py:2",
                                    "tests/test_two.py:3"])

    def test_meme_ligne_remplacee_par_une_autre_citation(self) -> None:
        """Le numéro ne prouve pas le finding : B remplace A au même endroit."""
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        red_a = self.repo.unit(
            {"shared.txt": "ligne\n# %s:7\n" % FAKE}, "unité 2")
        red_b = self.repo.unit(
            {"shared.txt": "ligne\n# %s:9\n" % FAKE}, "unité 3")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, red_a, red_b]),
            self.repo.base, log=lambda _line: None)
        # La citation de l'unité 2 a disparu de la tête ; celle de l'unité 3
        # est à la même ligne 2, mais ce n'est pas le même finding.
        self.assertEqual(why, "")
        self.assertEqual(found, {3: ["shared.txt:2"]})

    def test_message_de_commit_situe_l_unite(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        guilty = self.repo.unit({"pkg/b.txt": "b\n"},
                                "unité 2 cite %s" % FAKE)
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first, guilty]),
            self.repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(list(found), [2])
        self.assertTrue(any(line.startswith("commit ")
                            for line in found[2]))

    def test_message_d_un_commit_intermediaire_situe_l_unite(self) -> None:
        # #10355 : la composition fusionne chaque source en `--no-ff` ; la
        # garde lit tous les messages `base..HEAD`, dont le premier commit
        # d'une source à deux commits, qui n'est ni la fusion ni la tête.
        repo = self.repo
        repo.git("checkout", "-q", "-b", "lot-a", repo.base)
        source_a = repo.unit({"pkg/a.txt": "a\n"}, "lot a")
        repo.git("checkout", "-q", "-b", "lot-b", repo.base)
        faulty = repo.unit({"pkg/b.txt": "b\n"}, "lot b cite %s" % FAKE)
        source_b = repo.unit({"pkg/b.txt": "b2\n"}, "lot b suite")
        repo.git("checkout", "-q", "-b", "paquet", repo.base)
        repo.git("merge", "-q", "--no-ff", "-m", "unité 1", "lot-a")
        first = repo.rev("HEAD")
        repo.git("merge", "-q", "--no-ff", "-m", "unité 2", "lot-b")
        second = repo.rev("HEAD")
        found, why = auto.client_guard_faults(
            repo.root, repo.composition([first, second], [source_a, source_b]),
            repo.base, log=lambda _line: None)
        self.assertEqual(why, "")
        self.assertEqual(list(found), [2])
        self.assertTrue(any(line.startswith("commit " + faulty[:12])
                            for line in found[2]), found)

    def test_garde_illisible_ne_conclut_pas(self) -> None:
        first = self.repo.unit(
            {"tests/client_fingerprints.txt": None}, "unité 1 retire les empreintes")
        found, why = auto.client_guard_faults(
            self.repo.root, self.repo.composition([first]), self.repo.base,
            log=lambda _line: None)
        self.assertEqual(found, {})
        self.assertIn("illisible", why)

    def test_finding_non_attribuable_ne_retire_rien(self) -> None:
        first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        # La citation est dans le message d'un commit qui n'est l'unité
        # d'aucun lot du manifeste (tête de composition hors unités) : la
        # garde la lit, mais rien ne permet de la retirer.
        extra = self.repo.unit({"pkg/b.txt": "b\n"},
                               "composition cite %s" % FAKE)
        composition = self.repo.composition([first])
        composition.head = extra
        found, why = auto.client_guard_faults(
            self.repo.root, composition, self.repo.base, log=lambda _line: None)
        self.assertEqual(found, {})
        self.assertIn("non attribuable", why)


class ComposePacketClientGuardTest(unittest.TestCase):
    """La boucle de `compose_packet` retire l'unité citée et recompose (#10210).

    Le rouge de garde était jusqu'ici seulement couvert par des appels directs
    à `client_guard_faults` : le `join` des clés du dict levait un TypeError
    avant `remove_and_recompose`, donc le cas visé ne retirait rien.
    """

    class Stop(Exception):
        """Arrête la boucle après la recomposition, sans pousser de paquet."""

    def test_garde_rouge_retire_l_unite_et_recompose(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="paquet-10210-flux-")
        self.addCleanup(tmp.cleanup)
        repo = pathlib.Path(tmp.name) / "repo"
        repo.mkdir()
        worktree = pathlib.Path(tmp.name) / "wt"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text(
            "", encoding="utf-8")
        kept = auto.Unit(3801, "1" * 40, "c" * 40)
        faulty = auto.Unit(3802, "2" * 40, "b" * 40)
        composition = auto.Composition(units=[kept, faulty], discarded=[],
                                       head="b" * 40)
        remaining = auto.Composition(units=[kept], discarded=[],
                                     head="c" * 40)
        args = argparse.Namespace(
            repo=str(repo), name="h-20261210-99", target="main", carrier=99,
            base=None, local=False, no_packet_record=False,
            keep_worktree=False, keep_failed_hours=24.0, force=False,
            tests_timeout=10, pilot="pilote", sender="mesh-design",
            exclude=[], exclude_reason=[])
        seen: dict[str, object] = {}
        guard_calls: list[int] = []

        def guard_side_effect(*_args, **_kwargs):
            guard_calls.append(1)
            if len(guard_calls) == 1:
                return {3802: ["tests/test_guilty.py:3"]}, ""
            return {}, ""

        def recompose_side_effect(_worktree, _base, candidates, *_args,
                                  **_kwargs):
            seen["lots"] = [candidate.lot for candidate in candidates]
            return remaining

        def freeze_side_effect(*_args, **_kwargs):
            # La garde a été rejouée verte sur la tête recomposée ; on arrête
            # ici, la poussée n'est pas l'objet du témoin.
            raise self.Stop()

        with mock.patch.object(auto, "PackageLock"), \
                mock.patch.object(auto, "CompositionClaim"), \
                mock.patch.object(auto, "check_epoch"), \
                mock.patch.object(auto, "check_carrier_open"), \
                mock.patch.object(auto, "fresh_base", return_value="a" * 40), \
                mock.patch.object(auto, "remote_branch", return_value=None), \
                mock.patch.object(auto, "ensure_carrier_branch"), \
                mock.patch.object(auto, "prune_stale_worktrees",
                                  return_value=[]), \
                mock.patch.object(auto, "make_worktree",
                                  return_value=worktree), \
                mock.patch.object(
                    auto, "compute_candidates",
                    return_value=([auto.Candidate(3801, "1" * 40),
                                   auto.Candidate(3802, "2" * 40)],
                                  {"ready": [3801, 3802], "waiting": []})), \
                mock.patch.object(
                    auto, "carried_elsewhere",
                    side_effect=lambda _tree, _carrier, candidates:
                        (candidates, [])), \
                mock.patch.object(auto, "compose_candidates",
                                  return_value=composition), \
                mock.patch.object(auto, "client_guard_faults",
                                  side_effect=guard_side_effect), \
                mock.patch.object(auto, "notify_removals",
                                  return_value=[]) as notify, \
                mock.patch.object(auto, "recompose",
                                  side_effect=recompose_side_effect), \
                mock.patch.object(auto, "run_freeze_checks",
                                  side_effect=freeze_side_effect), \
                mock.patch.object(auto, "remove_worktree"):
            with self.assertRaises(self.Stop):
                auto.compose_packet(args)
        # une unité portant le finding est retirée, l'autre reste composée.
        self.assertEqual(seen["lots"], [3801])
        self.assertEqual(notify.call_count, 1)
        removals = notify.call_args.args[2]
        self.assertEqual([removal.lot for removal in removals], [3802])
        self.assertEqual(removals[0].proof, "client-guard")
        self.assertEqual(removals[0].evidence,
                         ["tests/test_guilty.py:3"])
        self.assertEqual(len(guard_calls), 2)


class ClientGuardVerdictTest(unittest.TestCase):
    """Le tri post-rouge d'un run dont la garde du job `plan` a échoué."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="paquet-10210-ci-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repo(pathlib.Path(self.tmp.name) / "repo")
        self.first = self.repo.unit({"pkg/a.txt": "a\n"}, "unité 1")
        self.guilty = self.repo.unit(
            {"tests/test_guilty.py": "import unittest\n# %s:7\n" % FAKE},
            "unité 2")
        self.head = self.repo.unit({"pkg/b.txt": "b\n"}, "unité 3")
        self.manifest = """\
# Paquet h-test

Base : `main` **`%s`** (tête exacte d'`origin/main`).

## Composition (3 unités)

| unité | lot(s) | source | commit | note |
|---|---|---|---|---|
| 1 | #3801 | `111111111111` | `%s` | composition |
| 2 | #3802 | `222222222222` | `%s` | composition |
| 3 | #3803 | `333333333333` | `%s` | composition |
""" % (self.repo.base, self.first, self.guilty, self.head)
        self.item = {"id": 4000, "branch": "integration/paquet-h-test"}
        self.run = {"run_id": 123, "run_attempt": 1, "head_sha": self.head,
                    "status": "failure", "failures": []}

    def context(self, steps, *, rc=0):
        jobs = {"jobs": [{"conclusion": "failure", "steps": [
            {"name": name, "conclusion": "failure"} for name in steps]}]}

        class Shell:
            def run(self, cmd, *, cwd=None, input_text=None, timeout=0):
                self.cmd = list(cmd)
                return ph.Result(rc, json.dumps(jobs) if rc == 0 else "", "")

        return SimpleNamespace(repo=self.repo.root, shell=Shell(),
                               say=lambda _line: None)

    def test_garde_du_job_plan_attribue_l_unite(self) -> None:
        ctx = self.context(["garde confidentialité clients (#9934)"])
        with mock.patch.object(ph, "manifest_at", return_value=self.manifest):
            verdict = ph.client_guard_verdict(ctx, self.item, self.head, self.run)
        self.assertIsNotNone(verdict)
        self.assertTrue(verdict.deterministic)
        self.assertEqual(verdict.lots, [3802])
        self.assertEqual(verdict.proof, ph.PROOF_CLIENT_GUARD)
        self.assertIn("tests/test_guilty.py", " ".join(verdict.tests))

    def test_autre_echec_de_job_n_attribue_rien(self) -> None:
        ctx = self.context(["bilan des parts"])
        with mock.patch.object(ph, "manifest_at", return_value=self.manifest):
            self.assertIsNone(
                ph.client_guard_verdict(ctx, self.item, self.head, self.run))

    def test_forge_illisible_n_invente_rien(self) -> None:
        ctx = self.context(["garde confidentialité clients (#9934)"], rc=1)
        with mock.patch.object(ph, "manifest_at", return_value=self.manifest):
            self.assertIsNone(
                ph.client_guard_verdict(ctx, self.item, self.head, self.run))

    def test_run_sans_echec_de_test_n_est_pas_dit_herite(self) -> None:
        verdict = ph.classify(self.run)
        self.assertFalse(verdict.deterministic)
        self.assertNotIn("hérités", verdict.why)
        self.assertIn("job", verdict.why)


if __name__ == "__main__":
    unittest.main()

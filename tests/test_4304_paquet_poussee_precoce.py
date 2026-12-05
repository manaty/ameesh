# SPDX-License-Identifier: AGPL-3.0-only
"""#4304/#7740 — le manifeste précède les tests, la poussée les suit.

#4304 avait poussé la branche de paquet dès les freeze-checks, pour que la CI
complète parte pendant les tests par unité. #7740 renverse ce point : chaque
série directe joue **avant la poussée**, sur le préfixe composé de son unité,
pour voir un conflit de sens avec une unité antérieure. Le manifeste et le gel
du porteur n'existent donc qu'après les contrats et les séries, et un rouge
recompose **sans rien pousser** : le composeur ne remplace plus une tête
poussée par ce lancement. Le manifeste, écrit avant les tests, déclare la
série sur préfixe et dispense toujours de la prévalidation (#4136).
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ameesh import prevalidation_calls as calls

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "paquet-auto.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_4304_paquet_auto", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_4304_paquet_auto"] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()

NAME = "h-20261028-07"
BRANCH = "integration/paquet-" + NAME


def green(label="unité #1"):
    return paquet_auto.TestRun(label, ["tests.test_x"], 0, "Ran 1 test in 0.1s\n\nOK\n", 0.1)


class Flux:
    """Le flux de `compose_packet`, chaque geste extérieur consigné dans l'ordre."""

    def __init__(self, test, *, tests, compositions, states=("OPEN",), local=False,
                 record=False, contract_result=None, candidate_reads=None,
                 fresh_bases=None, contracts=None, tests_timeout=10, **extra):
        self.test = test
        self.extra = extra
        self.extra.setdefault("contracts_budget", 10)
        self.contract_result = contract_result
        #: #9820 : geste de contrats du banc (peut avancer l'horloge) ; None
        #: garde le contrat vert instantané des autres témoins.
        self.contracts = contracts
        self.tests_timeout = tests_timeout
        self.events: list[tuple] = []
        self.tests = list(tests)
        self.compositions = list(compositions)
        self.states = list(states)
        self.local = local
        self.record = record
        self.heads = iter("%x" % n * 40 for n in range(1, 10))
        self.manifests: list = []
        self.manifest_compositions: list = []
        #: #6566 : lectures successives de la liste prête (composition, relecture).
        self.candidate_reads = list(candidate_reads or [])
        self.candidate_calls = 0
        #: #6981 : options de chaque lecture (`tolerate_landing`).
        self.candidate_kwargs: list[dict] = []
        #: #6891 : têtes successives lues de la cible (base, puis relecture
        #: avant les tests). La dernière valeur se répète.
        self.fresh_bases = list(fresh_bases or ["a" * 40])

    def log(self, name, result=None):
        def side_effect(*args, **kwargs):
            self.events.append((name, args, kwargs))
            return result
        return side_effect

    def run(self) -> int:
        tmp = tempfile.mkdtemp(prefix="paquet-4304-")
        self.test.addCleanup(shutil.rmtree, tmp, True)
        worktree = pathlib.Path(tmp) / "wt"
        (worktree / "scripts").mkdir(parents=True)
        (worktree / "scripts" / "paquet-compose.py").write_text("")
        args = argparse.Namespace(
            repo=tmp, name=NAME, target="main", carrier=4304, base=None,
            local=self.local, no_packet_record=not self.record, keep_worktree=False,
            keep_failed_hours=24.0, force=False, tests_timeout=self.tests_timeout,
            pilot="mesh-design", sender="mesh-design", **self.extra)
        first, *rest = self.compositions

        def recompose(*args, **kwargs):
            self.events.append(("recompose", args, kwargs))
            return rest.pop(0)

        def manifest(**kwargs):
            self.manifests.append(kwargs["tests"])
            self.manifest_compositions.append(kwargs["composition"])
            return "manifeste"

        def write(*_args, **_kwargs):
            head = next(self.heads)
            self.events.append(("manifest", (head,), {}))
            return head

        def tests(*_args, **kwargs):
            self.events.append(("tests", (), {}))
            entry = self.tests.pop(0)
            # #4463 : une entrée appelable joue la garde des séries
            return entry(**kwargs) if callable(entry) else entry

        def state(*_args):
            self.events.append(("state", (), {}))
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]

        # #6566 : la lecture initiale puis la relecture du gel avant poussée.
        # Par défaut, les deux lisent la même liste, celle de la composition :
        # aucun gel ne change et la poussée part directement.
        initial = [(unit.lot, unit.source) for unit in first.units]

        def candidates(*_args, **kwargs):
            self.candidate_calls += 1
            self.candidate_kwargs.append(kwargs)
            if self.candidate_reads:
                return self.candidate_reads.pop(0)
            return ([paquet_auto.Candidate(lot, source) for lot, source in initial],
                    {"ready": [lot for lot, _ in initial], "waiting": []})

        patches = [
            mock.patch.object(paquet_auto, "check_epoch"),
            mock.patch.object(paquet_auto, "read_carrier", return_value={
                "state": "qa", "close_reason": "", "carried": {}}),
            # #6891 : base de composition, puis relecture avant les tests.
            mock.patch.object(paquet_auto, "fresh_base",
                              side_effect=lambda *_a, **_k: (
                                  self.fresh_bases.pop(0)
                                  if len(self.fresh_bases) > 1
                                  else self.fresh_bases[0])),
            mock.patch.object(paquet_auto, "prune_stale_worktrees", return_value=[]),
            mock.patch.object(paquet_auto, "make_worktree", return_value=worktree),
            # #6566 : la relecture du gel se fait sur un worktree à la base.
            mock.patch.object(paquet_auto, "reader_worktree",
                              return_value=worktree / "reader"),
            mock.patch.object(paquet_auto, "compute_candidates",
                              side_effect=candidates),
            mock.patch.object(paquet_auto, "compose_candidates", return_value=first),
            mock.patch.object(paquet_auto, "recompose", side_effect=recompose),
            # #4501 : la liaison en base est mockée, mais ses arguments sont
            # consignés (tête poussée attendue).
            mock.patch.object(paquet_auto, "remote_branch", return_value=None),
            mock.patch.object(paquet_auto, "ensure_carrier_branch"),
            mock.patch.object(paquet_auto, "record_packet",
                              side_effect=self.log("record", "record")),
            mock.patch.object(paquet_auto, "notify_removals", return_value=[]),
            mock.patch.object(paquet_auto, "run_freeze_checks",
                              side_effect=self.log("freeze-checks", (0, "ok", 0.1))),
            mock.patch.object(paquet_auto, "prepublication_contracts",
                              side_effect=self.contracts or self.log(
                                  "contracts", paquet_auto.ContractPass(
                                      "d" * 40, "e" * 40,
                                      self.contract_result or green("contrats")))),
            mock.patch.object(paquet_auto, "verify_contract_scope"),
            mock.patch.object(paquet_auto, "check_local_tests", side_effect=tests),
            mock.patch.object(paquet_auto, "composition_table", return_value="## Composition\n"),
            mock.patch.object(paquet_auto, "build_manifest", side_effect=manifest),
            mock.patch.object(paquet_auto, "write_composition", side_effect=write),
            mock.patch.object(paquet_auto, "run_inclusion",
                              side_effect=self.log("inclusion", (0, "ok"))),
            mock.patch.object(paquet_auto, "pull_request_state", side_effect=state),
            mock.patch.object(paquet_auto, "push_branch", side_effect=self.log("push", "poussée")),
            mock.patch.object(paquet_auto, "ensure_pull_request",
                              side_effect=self.log("pr", (3281, "http://pr"))),
            mock.patch.object(paquet_auto, "freeze_carrier",
                              side_effect=self.log("freeze", "gel")),
            mock.patch.object(paquet_auto, "request_full_ci",
                              side_effect=self.log("ci-full", "ci-full demandée")),
            mock.patch.object(paquet_auto, "withdraw_packet",
                              side_effect=self.log("withdraw", [])),
            mock.patch.object(paquet_auto, "note_carrier", side_effect=self.log("note", "note")),
            mock.patch.object(paquet_auto, "send_mail", side_effect=self.log("mail", "envoyé")),
            mock.patch.object(paquet_auto, "remove_worktree"),
            # #4329 : le verrou de composition exige un dépôt git réel ; ce
            # banc monte un dépôt factice et mocke déjà tous les gestes git.
            mock.patch.object(paquet_auto, "PackageLock"),
            # #6563 : le bail de composition du porteur, comme les autres
            # gestes, est mocké : le banc ne touche pas la base réelle.
            mock.patch.object(paquet_auto, "CompositionClaim"),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return paquet_auto.compose_packet(args)

    def names(self) -> list[str]:
        return [event[0] for event in self.events]

    def calls(self, name) -> list[tuple]:
        return [event for event in self.events if event[0] == name]


class PousseePrecoceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.two = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40),
                   paquet_auto.Unit(2, "c" * 40, "d" * 40)],
            discarded=[], head="e" * 40)
        self.one = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)],
            discarded=[], head="f" * 40)
        self.none = paquet_auto.Composition(units=[], discarded=[], head="a" * 40)

    def test_les_tests_directs_precedent_la_poussee_et_la_ci(self) -> None:
        flux = Flux(self, tests=[([green()], [], [])], compositions=[self.two])
        self.assertEqual(flux.run(), 0)
        names = flux.names()
        first_test = names.index("tests")
        for gesture in ("freeze-checks", "manifest", "inclusion", "contracts"):
            self.assertLess(names.index(gesture), first_test, (gesture, names))
        # #7740 : la poussée, la PR, le gel et la ci-full viennent après les
        # séries directes, jamais avant.
        for gesture in ("push", "pr", "freeze", "ci-full"):
            self.assertGreater(names.index(gesture), first_test, (gesture, names))
        head = flux.calls("manifest")[0][1][0]
        self.assertEqual(flux.calls("freeze")[0][1][2], head)
        self.assertEqual(flux.calls("ci-full")[0][1][2], head)
        self.assertIn("après les contrats et les séries directes",
                      flux.calls("freeze")[0][1][3])
        # le manifeste écrit avant les tests ne prétend aucun résultat ; la PR
        # et le courrier, après, portent la table des modules directs
        self.assertEqual(flux.manifests, [None])
        self.assertEqual(len(flux.calls("push")), 1)
        self.assertEqual(len(flux.calls("pr")), 2)
        for event in flux.calls("pr"):
            self.assertIn("Modules directs par lot (#4887, #7740)",
                          event[1][4])
        self.assertEqual(names[-2:], ["note", "mail"])

    def test_rouge_d_unite_recompose_avant_toute_poussee(self) -> None:
        removal = paquet_auto.Removal(2, tests=["tests.test_x.T.test_y"], attributed=True)
        red = paquet_auto.TestRun("unité #2", ["tests.test_x"], 1,
                                  "FAIL: test_y (tests.test_x.T.test_y)\n", 0.1)
        flux = Flux(self, tests=[([red], [2], [removal]), ([green()], [], [])],
                    compositions=[self.two, self.one])
        self.assertEqual(flux.run(), 0)
        pushes = flux.calls("push")
        # le rouge n'a rien poussé : une seule poussée, celle de la
        # composition verte, sans bail à remplacer.
        self.assertEqual(len(pushes), 1)
        first, second = [event[1][0] for event in flux.calls("manifest")]
        self.assertIsNone(pushes[0][2]["force_lease"])
        self.assertNotEqual(first, second)
        self.assertEqual([event[1][2] for event in flux.calls("freeze")], [second])
        self.assertEqual([event[1][2] for event in flux.calls("ci-full")], [second])
        self.assertEqual(flux.manifests, [None, None])
        self.assertEqual([event[0] for event in flux.events].count("state"), 1)

    def test_aucune_tete_poussee_a_remplacer_par_la_recomposition(self) -> None:
        """#4501 : le bail ne sert plus à remplacer une tête poussée avant les
        tests, puisque #7740 ne pousse qu'après eux."""
        removal = paquet_auto.Removal(2, tests=["tests.test_x.T.test_y"], attributed=True)
        red = paquet_auto.TestRun("unité #2", ["tests.test_x"], 1,
                                  "FAIL: test_y (tests.test_x.T.test_y)\n", 0.1)
        flux = Flux(self, tests=[([red], [2], [removal]), ([green()], [], [])],
                    compositions=[self.two, self.one], record=True)
        self.assertEqual(flux.run(), 0)
        self.assertEqual([event[2].get("expect_pushed")
                          for event in flux.calls("record")], ["", ""])
        self.assertEqual(flux.calls("recompose")[0][2]["expect_pushed"], "")

    def test_pr_closee_apres_la_poussee_ne_recompose_pas(self) -> None:
        # #4322 : la PR ne peut plus se fermer « pendant les tests » puisqu'elle
        # naît après eux ; lue close après la poussée, le corps n'est pas mis à
        # jour et rien n'est recomposé.
        flux = Flux(self, tests=[([green()], [], [])],
                    compositions=[self.two], states=("CLOSED",))
        out = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(
                " ".join(str(x) for x in a))):
            self.assertEqual(flux.run(), 0)
        self.assertEqual(len(flux.calls("push")), 1)
        self.assertEqual(len(flux.calls("manifest")), 1)
        self.assertEqual(flux.calls("recompose"), [])
        self.assertTrue(any("corps non mis à jour" in line for line in out), out)

    def test_plus_aucune_unite_avant_poussee_ne_retire_rien(self) -> None:
        removal = paquet_auto.Removal(1, tests=["t"], attributed=True)
        red = paquet_auto.TestRun("unité #1", ["tests.test_x"], 1, "FAIL: t\n", 0.1)
        flux = Flux(self, tests=[([red], [1], [removal])],
                    compositions=[self.one, self.none])
        out = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: out.append(
                " ".join(str(x) for x in a))):
            self.assertEqual(flux.run(), 0)
        # rien n'a été poussé : il n'y a ni PR ni paquet à retirer.
        self.assertEqual(flux.calls("withdraw"), [])
        self.assertEqual(flux.calls("push"), [])
        # #6561 : paquet-horaire ne lit plus cette ligne comme « rien composé »
        self.assertTrue(any(line.startswith("aucune unité après recomposition")
                            for line in out), out)
        self.assertEqual(flux.calls("mail"), [])

    def test_local_ne_pousse_rien_et_joue_les_tests(self) -> None:
        flux = Flux(self, tests=[([green()], [], [])], compositions=[self.two], local=True)
        self.assertEqual(flux.run(), 0)
        for gesture in ("push", "pr", "freeze", "ci-full", "note", "mail"):
            self.assertEqual(flux.calls(gesture), [], gesture)
        self.assertEqual(len(flux.calls("tests")), 1)


class ManifesteTest(unittest.TestCase):
    def manifest(self) -> str:
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(1, "a" * 40, "b" * 40)], discarded=[], head="c" * 40)
        return paquet_auto.build_manifest(
            name=NAME, target="main", base_sha="a" * 40, carrier=4304,
            composition=composition, table="## Composition\n", tests=None,
            freeze_seconds=1.0)

    def test_le_manifeste_declare_la_serie_directe_sur_prefixe(self) -> None:
        text = self.manifest()
        self.assertIn(paquet_auto.TESTS_PARALLEL_LINE, text)
        self.assertIn("avant la poussée (#7740)", text)
        self.assertNotIn("tests exécutés", text)

    def test_les_deux_marqueurs_de_manifeste_restent_reconnus(self) -> None:
        # #7740 : les manifestes déjà poussés portent l'ancienne ligne (#4304) ;
        # les nouveaux la remplacent. Prévalidation et instantané lisent les deux.
        from ameesh import packet_snapshot
        old = ("- Tests locaux : joués par le composeur après la poussée, en "
               "parallèle de la CI complète (#4304) ; résultat à la PR.")
        new = paquet_auto.TESTS_PARALLEL_LINE
        for line in (old, new):
            self.assertIsNotNone(calls.COMPOSER_PARALLEL_RE.search(line), line)
            self.assertIsNotNone(packet_snapshot.PARALLEL_TESTS_RE.search(line),
                                 line)

    def test_la_prevalidation_dispense_le_manifeste_des_tests_avant_poussee(self) -> None:
        root = tempfile.mkdtemp(prefix="ameesh-4304-")
        self.addCleanup(shutil.rmtree, root, True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*args):
            return subprocess.run(["git", "-C", root, *args], check=True, env=env,
                                  capture_output=True, text=True).stdout.strip()

        git("init", "-q", "-b", "main")
        path = pathlib.Path(root) / paquet_auto.manifest_rel(NAME)
        path.parent.mkdir(parents=True)
        path.write_text(self.manifest(), encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "manifeste")
        head = git("rev-parse", "HEAD")
        got = calls.composer_tested(None, None, {"id": 4304, "branch": BRANCH},
                                    head, repo=root)
        self.assertEqual(got, {"manifest": paquet_auto.manifest_rel(NAME), "sha": head,
                               "tests": 0, "parallel": True})
        self.assertIn("tested by its composer before the push",
                      calls.skipped_text(got))


if __name__ == "__main__":
    unittest.main()

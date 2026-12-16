# SPDX-License-Identifier: AGPL-3.0-only
"""#8533 — un contrat ne prend plus toute la borne de la passe.

Constat (auditeur, 29/11) : les contrats de h-03, h-05 et h-06 n'ont pas
conclu. Sur h-06, test_l161c_failures_realtime a tenu sa lane 879 s sans rendre
de code et 32 modules ne sont jamais partis ; sur h-05, test_6298_vm_probe a
fait de même 317 s. Isolés sur un hôte au repos, ces modules durent 90 s et
40 s. Hors de la fin de passe, le premier module recevait toute la borne : il
n'en reçoit plus qu'un tiers tant que d'autres attendent. La preuve dit aussi
où la série a tourné (déport #8437 ou composeur), ce que celles du 29/11 ne
pouvaient pas dire.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import packet_contract_proof as proof
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, flow, reset_offload

_spec = importlib.util.spec_from_file_location(
    "parts_8533", Path(__file__).resolve().parents[1] / "scripts" / "test-parts.py")
parts = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = parts
_spec.loader.exec_module(parts)

HEAD, TREE, BASE = "a" * 40, "b" * 40, "c" * 40


class ModuleShareTest(unittest.TestCase):
    def test_a_module_gets_a_third_of_the_budget_while_others_wait(self):
        # h-06 : 879 s de borne, 48 modules après le premier, deux lanes.
        self.assertEqual(auto.contract_module_share(879, 48, 879, 2), 293)
        self.assertEqual(auto.contract_module_share(1200, 10, 1200, 1), 400)

    def test_the_last_module_to_start_keeps_the_remaining_time(self):
        self.assertEqual(auto.contract_module_share(600, 0, 879, 2), 600)

    def test_the_cap_never_goes_below_its_floor(self):
        self.assertEqual(auto.contract_module_share(300, 5, 300, 2),
                         auto.CONTRACT_MODULE_MIN_S)

    def test_the_tail_share_wins_when_it_is_shorter(self):
        tail = auto.contract_tail_share(150, 6, 1200, 2)
        self.assertLess(tail, 400)
        self.assertEqual(auto.contract_module_share(150, 6, 1200, 2), tail)


class HungModuleTest(unittest.TestCase):
    def test_a_module_that_never_returns_no_longer_starves_the_others(self):
        clock = [0.0]
        seen: list[tuple[str, int]] = []

        def execute(*args, **kwargs):
            module = args[2][0]
            seen.append((module, kwargs["timeout"]))
            if module == "tests.test_l161c_failures_realtime":
                # ne rend pas la main : coupé à sa borne
                clock[0] += kwargs["timeout"]
                return auto.TestRun("contrats", [module], None, "cut",
                                    kwargs["timeout"], timed_out=True)
            clock[0] += 10
            return auto.TestRun("contrats", [module], 0,
                                "Ran 1 test in 10s\n\nOK\n", 10.0)

        modules = ["tests.test_l161c_failures_realtime", "tests.test_a",
                   "tests.test_b", "tests.test_c"]
        with mock.patch.object(auto.time, "monotonic",
                               side_effect=lambda: clock[0]), \
                mock.patch.object(auto, "contract_order",
                                  side_effect=lambda _, names: names), \
                mock.patch.object(auto, "run_tests", side_effect=execute), \
                mock.patch.object(auto, "save_test_log",
                                  side_effect=lambda run: run):
            run = auto._local_contract_modules(Path("."), modules, end=879,
                                               parallel=1)

        # Avant #8533 : 879 s au premier, les trois autres jamais lancés.
        self.assertEqual(seen[0], ("tests.test_l161c_failures_realtime", 293))
        self.assertEqual([module for module, _ in seen], modules)
        hung = run.children[0]
        self.assertEqual(hung.share_cut, 293)
        self.assertIn("coupé par sa part (293 s)", hung.motive())
        self.assertTrue(all(child.green for child in run.children[1:]))
        self.assertFalse(any(child.not_started for child in run.children))


class ExecutorEvidenceTest(unittest.TestCase):
    def project(self, run):
        return proof.projection(auto.ContractPass(HEAD, TREE, run),
                                base=BASE, target="main")

    def green(self, module):
        return auto.TestRun("contrats", [module], 0, "Ran 1 test\n\nOK\n", 0.1)

    def test_a_local_pass_names_the_composer_host(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")])
        run.local_host = "ameesh-agents-2"
        projected = self.project(run)
        self.assertEqual(projected["executor"], "local:ameesh-agents-2")
        self.assertNotIn("offload_refused", projected)

    def test_an_offloaded_pass_names_the_guest_host(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")],
                                       "ameesh-agents-3")
        self.assertEqual(self.project(run)["executor"], "ameesh-agents-3")

    def test_a_refused_offload_says_so_and_stays_readable(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")])
        run.local_host, run.offload_refused = "ameesh-agents-2", "ameesh-agents-3"
        note = proof.encode(auto.ContractPass(HEAD, TREE, run), base=BASE, target="main")
        value = json.loads(note[len(proof.MARK):])
        self.assertEqual((value["executor"], value["offload_refused"]),
                         ("local:ameesh-agents-2", "ameesh-agents-3"))
        item = {"events": [{"id": 1, "created_ts": 1.0, "note": note}]}
        self.assertEqual(proof.read(item, head=HEAD, tree=TREE, target="main"), value)

    def test_a_plain_series_carries_no_executor(self):
        self.assertNotIn("executor", self.project(self.green("tests.test_a")))



def _module(name, **attrs):
    """Un module de test factice `tests.<name>` (une classe `T`), importable."""
    module = types.ModuleType("tests." + name)
    module.T = type("T", (unittest.TestCase,), dict(attrs, __module__=module.__name__))
    return module


class LauncherModuleBoundTest(unittest.TestCase):
    """Le lanceur du guest (`test-parts.py run --module-timeout`) : import,
    fixtures, tests et fin de chaque module sous sa part (cx2 #237739, dev3
    #237746)."""

    def setUp(self):
        self.ran: list[str] = []
        self.tmp = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        import tests
        tests.__path__.append(str(self.tmp))
        self.addCleanup(tests.__path__.remove, str(self.tmp))

    def install(self, *modules):
        import tests
        for module in modules:
            short = module.__name__.removeprefix("tests.")
            sys.modules[module.__name__] = module
            setattr(tests, short, module)
            self.addCleanup(sys.modules.pop, module.__name__, None)
            self.addCleanup(delattr, tests, short)
        return [module.__name__.removeprefix("tests.") for module in modules]

    def following(self):
        return _module("test_m8533_suivant",
                       test_ok=lambda self_: self.ran.append("suivant"))

    #: #10420 : la part des modules témoins qui suivent le module sous test
    #: n'est pas ce que le témoin mesure. Elle garde la grâce de fin de
    #: module : une CI chargée (import, setUpClass) ne la coupe plus (run
    #: 49089989135 : le setUpClass du témoin avait sauté, 3 sauts au lieu de 2).
    WITNESS_SHARE_S = parts.MODULE_GRACE_S

    def run_part(self, names, seconds=0.3, hook=None, import_share=False):
        """Joue `names` sous une part de `seconds` pour le premier module.

        `import_share` : sa part court dès l'import (les témoins d'import) ;
        sinon le chargement se fait sous une part large et les `seconds`
        commencent à l'exécution — une CI chargée ne décide pas du témoin.
        Les modules suivants sont des témoins : ils jouent sous
        `WITNESS_SHARE_S`.
        """
        groupes: dict[str, list[str]] = {}
        for nom in names:
            groupes.setdefault(parts._module_nom(nom), []).append(nom)
        premier, *suivants = list(groupes.values())
        borne = parts._BorneModule(seconds if import_share else self.WITNESS_SHARE_S)
        borne.installer()
        try:
            start = time.monotonic()
            suites = list(parts._load_borne(premier, None, borne))
            if not import_share:
                for suite in suites:
                    suite.reste = seconds
            if suivants:
                borne.secondes = self.WITNESS_SHARE_S
                suites += list(parts._load_borne(
                    [nom for groupe in suivants for nom in groupe], None, borne))
            borne.secondes = seconds
            suite = unittest.TestSuite(suites)
            result_cls = parts._result_class(None, {}, None, None, None, borne)
            if hook is not None:
                result_cls = type("Hooked", (result_cls,), {"stopTest": hook(borne)})
            runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=result_cls)
            try:
                result = runner.run(suite)
            except unittest.SkipTest as exc:
                # ModuleTimeout est un SkipTest : échappé, il sauterait ce
                # témoin au lieu de le faire échouer
                self.fail("la part entière est tombée : %s" % exc)
        finally:
            borne.retirer()
        return result, time.monotonic() - start

    def assert_bounded(self, result, seconds, skips):
        self.assertLess(seconds, 10)
        # sauté : non concluant, jamais rouge
        self.assertEqual((len(result.errors), len(result.failures)), (0, 0),
                         result.errors + result.failures)
        self.assertEqual(len(result.skipped), skips, result.skipped)
        self.assertTrue(all("au-delà de sa part" in why for _, why in result.skipped))
        self.assertEqual(self.ran, ["suivant"])

    def test_a_hung_test_skips_the_rest_of_its_module(self):
        """Le test pendu est coupé, le reste du module saute, le suivant joue.

        #10420 : le module suivant ne court pas sous la part du module pendu
        (voir `run_part`) : une CI chargée ne le coupe plus.
        """
        names = self.install(_module(
            "test_m8533_pendu",
            test_1_pendu=lambda self_: time.sleep(30),
            test_2_suivant=lambda self_: self.ran.append("pendu.2")), self.following())
        result, seconds = self.run_part(names)
        self.assert_bounded(result, seconds, 2)

    def test_a_slow_next_module_setup_is_not_cut_by_the_previous_part(self):
        """#10420 : la part du module pendu ne court pas après lui.

        Sous une CI chargée, le setUpClass du module témoin avait dépassé sa
        part de 0.3 s (run 49089989135 : 3 sauts au lieu de 2). La part du
        module suivant n'est pas sous l'horloge de celle du module pendu :
        son setUpClass de 0.4 s joue.
        """
        names = self.install(_module(
            "test_m8533_pendu",
            test_1_pendu=lambda self_: time.sleep(30),
            test_2_suivant=lambda self_: self.ran.append("pendu.2")), _module(
            "test_m8533_suivant_lent",
            setUpClass=classmethod(lambda cls: time.sleep(0.4)),
            test_ok=lambda self_: self.ran.append("suivant")))
        result, seconds = self.run_part(names)
        self.assert_bounded(result, seconds, 2)

    def test_a_hung_class_fixture_is_bounded(self):
        names = self.install(_module(
            "test_m8533_fixture",
            setUpClass=classmethod(lambda cls: time.sleep(30)),
            test_x=lambda self_: self.ran.append("fixture.x")), self.following())
        result, seconds = self.run_part(names)
        self.assert_bounded(result, seconds, 1)

    def test_a_hung_teardown_runs_under_its_own_module_bound(self):
        names = self.install(_module(
            "test_m8533_fin",
            tearDownClass=classmethod(lambda cls: time.sleep(30)),
            test_x=lambda self_: None), self.following())
        result, seconds = self.run_part(names)
        self.assert_bounded(result, seconds, 1)
        self.assertEqual(result.testsRun, 2)

    def test_a_hung_import_becomes_a_skipped_module(self):
        (self.tmp / "test_m8533_import.py").write_text(
            "import time\ntime.sleep(30)\n", encoding="utf-8")
        self.addCleanup(sys.modules.pop, "tests.test_m8533_import", None)
        names = ["test_m8533_import"] + self.install(self.following())
        result, seconds = self.run_part(names, import_share=True)
        self.assert_bounded(result, seconds, 1)
        (test, _why), = result.skipped
        self.assertEqual(parts._module_of(test), "test_m8533_import")

    def test_a_hung_import_is_skipped_once_under_load(self):
        """#9843 : la part épuisée à l'import, le saut du module ne court plus
        après une alarme de 1 ms (CI chargée : un second saut
        `test_part_epuisee`)."""
        (self.tmp / "test_m8533_import_lent.py").write_text(
            "import time\ntime.sleep(30)\n", encoding="utf-8")
        self.addCleanup(sys.modules.pop, "tests.test_m8533_import_lent", None)
        names = ["test_m8533_import_lent"] + self.install(self.following())

        def hook(borne):
            def stop_test(result, test):
                super(type(result), result).stopTest(test)
                if borne.module == "test_m8533_import_lent":
                    time.sleep(0.05)  # la charge : le reste de la part passe
            return stop_test
        result, seconds = self.run_part(names, hook=hook, import_share=True)
        self.assert_bounded(result, seconds, 1)
        (test, _why), = result.skipped
        self.assertEqual(parts._module_of(test), "test_m8533_import_lent")

    def test_import_and_run_share_one_part(self):
        """dev3 #48039 : l'import consomme la part, le run n'a que le reste."""
        (self.tmp / "test_m8533_lent.py").write_text(
            "import time, unittest\ntime.sleep(1.5)\n"
            "class T(unittest.TestCase):\n"
            "    def test_pendu(self):\n        time.sleep(30)\n", encoding="utf-8")
        self.addCleanup(sys.modules.pop, "tests.test_m8533_lent", None)
        names = ["test_m8533_lent"] + self.install(self.following())
        result, seconds = self.run_part(names, seconds=2.0, import_share=True)
        # deux parts auraient laissé ~3,5 s au module ; une seule en laisse 2
        self.assertLess(seconds, 3.0)
        self.assert_bounded(result, 0, 1)

    def two_classes(self, name, second_setup):
        module = types.ModuleType("tests." + name)
        module.A = type("A", (unittest.TestCase,), {
            "__module__": module.__name__,
            "test_pendu": lambda self_: time.sleep(30)})
        module.B = type("B", (unittest.TestCase,), {
            "__module__": module.__name__,
            "setUpClass": classmethod(second_setup),
            "test_x": lambda self_: self.ran.append(name + ".B")})
        return module

    def test_a_failing_class_fixture_after_the_deadline_is_skipped(self):
        def fails(cls):
            raise RuntimeError("préparation impossible")
        names = self.install(self.two_classes("test_m8533_deux_echec", fails),
                             self.following())
        result, seconds = self.run_part(names)
        # le test pendu, puis la classe B sautée sans jouer son setUpClass
        self.assert_bounded(result, seconds, 2)

    def test_a_hung_class_fixture_after_the_deadline_is_not_played(self):
        names = self.install(self.two_classes(
            "test_m8533_deux_pendu", lambda cls: time.sleep(30)), self.following())
        result, seconds = self.run_part(names)
        # sans neutralisation, B.setUpClass prendrait MODULE_GRACE_S (30 s)
        self.assertLess(seconds, parts.MODULE_GRACE_S / 3)
        self.assert_bounded(result, seconds, 2)

    def test_a_deadline_between_two_tests_does_not_bring_the_part_down(self):
        """dev3 #48048 : l'échéance tombe dans stopTest, hors de tout test."""
        names = self.install(_module(
            "test_m8533_entre",
            test_1=lambda self_: None,
            test_2=lambda self_: self.ran.append("entre.2")), self.following())

        def hook(borne):
            fired = []

            def stop_test(result, test):
                super(type(result), result).stopTest(test)
                if not fired and borne.module == "test_m8533_entre":
                    fired.append(True)
                    borne._sonner(parts.signal.SIGALRM, None)
            return stop_test
        result, seconds = self.run_part(names, seconds=5.0, hook=hook)
        # test_1 joué, puis l'échéance : test_2 ne joue pas, le module est
        # sauté (non concluant) et le module suivant part
        self.assert_bounded(result, seconds, 1)
        (test, _why), = result.skipped
        self.assertEqual(parts._module_of(test), "test_m8533_entre")

    def test_an_error_left_by_the_cut_is_not_red(self):
        """dev3 #48048 : l'alarme laisse une autre exception que la sienne
        (`GeneratorExit` dans unittest, ou un code qui l'enveloppe)."""
        def wraps(self_):
            try:
                time.sleep(30)
            except unittest.SkipTest as exc:
                raise RuntimeError("enveloppée") from exc
        names = self.install(_module("test_m8533_enveloppe", test_x=wraps),
                             self.following())
        result, seconds = self.run_part(names)
        self.assert_bounded(result, seconds, 1)
        self.assertIn("RuntimeError à la coupure", result.skipped[0][1])

    def test_an_independent_failure_after_the_cut_stays_red(self):
        """cx2 #48060 / dev3 : un tearDown qui constate une vraie violation
        après l'interruption du test reste un échec."""
        def tear_down(self_):
            raise AssertionError("violation réelle")
        names = self.install(_module("test_m8533_violation",
                                     test_x=lambda self_: time.sleep(30),
                                     tearDown=tear_down), self.following())
        result, seconds = self.run_part(names)
        self.assertLess(seconds, 10)
        self.assertEqual(len(result.failures), 1, result.failures)
        self.assertIn("violation réelle", result.failures[0][1])
        self.assertEqual(self.ran, ["suivant"])

    def test_a_real_deadline_racing_the_end_of_a_test_never_escapes(self):
        """dev3 #48048 : test de 49 ms pour une part de 50 ms, vingt fois.

        #10244 : le témoin a lui aussi une part de 50 ms ; sous une CI
        chargée il peut être coupé avant d'avoir joué. Son saut est alors
        non concluant (canon §3), pas un échec : le contrat est qu'aucune
        erreur ne fuit et que la série ne tombe pas.
        """
        following = self.install(self.following())
        for attempt in range(20):
            self.ran.clear()
            name = "test_m8533_course%d" % attempt
            names = self.install(_module(name, test_x=lambda self_: time.sleep(0.049)))
            names += following
            result, _seconds = self.run_part(names, seconds=0.05)
            self.assertEqual((len(result.errors), len(result.failures)), (0, 0),
                             result.errors + result.failures)
            if self.ran == ["suivant"]:
                continue
            # Le témoin lui-même au-delà de sa part : sa preuve manque, son
            # saut ne dit rien du contrat et ne doit pas rendre le lot rouge.
            self.assertEqual(self.ran, [], attempt)
            skipped = [why for test, why in result.skipped
                       if parts._module_of(test) == "test_m8533_suivant"]
            self.assertTrue(skipped, result.skipped)
            self.assertTrue(all("au-delà de sa part" in why for why in skipped),
                            skipped)

    def test_without_the_option_the_plain_loader_is_kept(self):
        names = self.install(self.following())
        suite = parts._load(names, None)
        self.assertNotIn("_Suite", [type(s).__name__ for s in suite])

    def test_run_offers_the_option(self):
        out = subprocess.run([sys.executable, parts.__file__, "run", "--help"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--module-timeout", out.stdout)


class OffloadedModuleBoundTest(unittest.TestCase):
    """cx2 (#237724) : le job déporté borne aussi chaque module."""

    def setUp(self):
        reset_offload()
        self.addCleanup(reset_offload)
        for patch in (mock.patch.object(auto, "_TOOLING", TOOLING),
                      mock.patch.object(auto, "save_test_log", side_effect=lambda run: run),
                      mock.patch.object(auto, "_offload_snapshot", return_value="f" * 40),
                      mock.patch.object(auto, "git", return_value=subprocess.CompletedProcess(
                          [], 0, b"a" * 40, b""))):
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, modules, budget):
        proc = subprocess.CompletedProcess(
            [], 0, flow(*[(m.removeprefix("tests."), m + ".T.test_1", "succes")
                          for m in modules]).encode(), b"")
        with mock.patch.object(auto, "_offload_call",
                               return_value=(proc, "green")) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            auto.offload_contract_flow(Path("."), modules,
                                       end=time.monotonic() + budget,
                                       host="ameesh-agents-3", parallel=2)
        return call.call_args.args[2]

    def test_the_guest_job_carries_the_module_share(self):
        script = self.call(["tests.test_a", "tests.test_b"], 880)
        self.assertRegex(script, r" --parallel 2 --module-timeout 29[23] --echeance \$\(\( debut\+\d+ < \d+ \? debut\+\d+ : \d+ \)\) --flow ")

    def test_a_single_module_keeps_the_whole_bound(self):
        self.assertNotIn("--module-timeout", self.call(["tests.test_a"], 880))


class OffloadChoiceTest(unittest.TestCase):
    """mesh-design (#237719) : le choix de déport est toujours écrit."""

    def setUp(self):
        reset_offload()
        self.addCleanup(reset_offload)

    def choose(self, tooling, which="/bin/ameesh"):
        out = io.StringIO()
        with mock.patch.object(auto.shutil, "which", return_value=which), \
                mock.patch.dict(auto.os.environ, {auto.OFFLOAD_ENV: ""}), \
                contextlib.redirect_stdout(out):
            host = auto.offload_host(tooling)
        return host, out.getvalue(), auto._OFFLOAD["why"]

    def test_an_early_return_says_why(self):
        cases = [
            (auto.Tooling(project="ameesh"), "/bin/ameesh",
             "aucun hôte admis dans le bloc prevalidation de ameesh"),
            (auto.Tooling(), "/bin/ameesh", "aucun projet"),
            (TOOLING, None, "ameesh absent du PATH"),
        ]
        for tooling, which, why in cases:
            reset_offload()
            host, printed, recorded = self.choose(tooling, which)
            self.assertEqual(host, "")
            self.assertIn("déport des séries heavy : local (" + why, printed)
            self.assertTrue(recorded.startswith("local (" + why), recorded)

    def test_the_choice_reaches_the_evidence(self):
        run = auto.merge_contract_runs(["tests.test_a"], [
            auto.TestRun("contrats", ["tests.test_a"], 0, "Ran 1 test\n\nOK\n", 0.1)])
        run.local_host = "ameesh-agents-2"
        run.offload_choice = "local (ameesh absent du PATH (/usr/bin:/bin))"
        projected = proof.projection(auto.ContractPass(HEAD, TREE, run),
                                     base=BASE, target="main")
        self.assertEqual(projected["offload"], run.offload_choice)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#9820 — l'échéance des séries part après les contrats, avec un plancher.

h-20261204-14 (PR #7112) : la passe de contrats a consommé 1010 s de la borne
totale de 1800 s. Les séries #9777 et #9802 ont été coupées (0 module rendu) et
#9798 et #9804 ne sont jamais parties : quatre unités sur six sans preuve
locale. La racine est l'échéance `--tests-budget` armée avant
`prepublication_contracts` (#6182), alors que les contrats ont leur propre
budget (`--contracts-budget`).

Témoins :

* l'échéance est ré-armée après les contrats : contrats à 0,9 × budget, puis
  une échéance pleine pour les séries ;
* chaque série directe laisse `UNIT_SERIES_FLOOR_S` à chaque unité encore à
  partir : quatre unités, même si chacune consomme tout son mur, démarrent
  toutes avec au moins le plancher ;
* une recomposition ne redonne pas un budget neuf : le temps des séries déjà
  dépensé est cumulé, la passe de contrats de chaque tentative restant hors du
  cumul.

Aucune base, aucun réseau : le flux de composition et les séries sont des
bancs de `test_4304`.
"""
from __future__ import annotations

import contextlib
import io
import pathlib
import unittest
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import Flux, green, paquet_auto

BUDGET = 600
CONTRACTS = int(0.9 * BUDGET)


def _composition(lots=(1, 2, 3, 4)):
    return paquet_auto.Composition(
        units=[paquet_auto.Unit(lot, "%040x" % lot, "%040x" % (lot + 10))
               for lot in lots],
        discarded=[], head="e" * 40)


def _green(label, modules, **_kwargs):
    return paquet_auto.TestRun(label, list(modules), 0,
                               "Ran 1 test in 0.1s\n\nOK\n", 0.1)


class PlancherDesSeriesTest(unittest.TestCase):
    def test_contrats_a_0_9_puis_quatre_unites_demarrent_au_plancher(self):
        clock = [1000.0]
        composition = _composition()
        seen: dict = {}
        calls: list[tuple[str, int, int | None]] = []
        real_check = paquet_auto.check_local_tests

        def contracts(*_args, **_kwargs):
            # la passe de contrats consomme 0,9 × la borne des séries
            clock[0] += CONTRACTS
            return paquet_auto.ContractPass("d" * 40, "e" * 40,
                                            green("contrats"))

        def tests(**_kwargs):
            seen["deadline"] = _kwargs["deadline"]
            seen["now"] = clock[0]

            def fake(_tree, label, modules, *, timeout, heavy=False, wall=None):
                calls.append((label, timeout, wall))
                clock[0] += wall or 0
                return _green(label, modules)

            with mock.patch.object(
                    paquet_auto, "unit_test_modules",
                    side_effect=lambda _w, unit, **_k: [
                        "tests.test_u%d" % unit.lot]), \
                    mock.patch.object(paquet_auto, "local_commits",
                                      return_value=set()), \
                    mock.patch.object(paquet_auto, "contract_modules",
                                      return_value=[]), \
                    mock.patch.object(paquet_auto.shutil, "which",
                                      return_value=None), \
                    mock.patch.object(paquet_auto, "run_tests",
                                      side_effect=fake):
                return real_check(
                    pathlib.Path("."), composition, timeout=900,
                    base_sha="b" * 40, parallel=1,
                    deadline=_kwargs["deadline"],
                    contract_report=_kwargs["contract_report"],
                    legacy_contracts=False, select=lambda *_: ({}, ""),
                    log=lambda _line: None)

        flux = Flux(self, tests=[tests], compositions=[composition], local=True,
                    contracts=contracts, tests_timeout=900,
                    tests_budget=BUDGET, contracts_budget=CONTRACTS)
        with mock.patch.object(paquet_auto.time, "monotonic",
                               side_effect=lambda: clock[0]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(flux.run(), 0)

        # #9820 : l'échéance part à la fin des contrats, pas à leur début.
        self.assertEqual(seen["now"], 1000.0 + CONTRACTS)
        self.assertEqual(seen["deadline"], 1000.0 + CONTRACTS + BUDGET)
        # les quatre unités démarrent ; chacune laisse le plancher aux suivantes
        self.assertEqual([label for label, _timeout, _wall in calls],
                         ["unité #%d" % lot for lot in (1, 2, 3, 4)])
        self.assertEqual([wall for _label, _timeout, wall in calls],
                         [300, 60, 60, 60])
        self.assertTrue(all(wall >= paquet_auto.UNIT_SERIES_FLOOR_S
                            for _label, _timeout, wall in calls), calls)


class RecompositionBudgetTest(unittest.TestCase):
    """#9820 : le budget des séries ne repart pas à zéro à chaque tentative."""

    def test_une_recomposition_ne_redonne_pas_le_budget(self):
        clock = [1000.0]
        two = _composition((1, 2))
        one = _composition((1,))
        seen: list[tuple[float | None, float]] = []

        def contracts(*_args, **_kwargs):
            clock[0] += CONTRACTS
            return paquet_auto.ContractPass("d" * 40, "e" * 40,
                                            green("contrats"))

        def first(**_kwargs):
            seen.append((_kwargs["deadline"], clock[0]))
            clock[0] += 400  # séries de la première tentative
            red = paquet_auto.TestRun("unité #2", ["tests.test_u2"], 1,
                                      "FAIL: test_u2 (tests.test_u2)\n", 0.1)
            return ([red], [2],
                    [paquet_auto.Removal(2, tests=["tests.test_u2"],
                                         attributed=True)])

        def second(**_kwargs):
            seen.append((_kwargs["deadline"], clock[0]))
            return ([_green("unité #1", ["tests.test_u1"])], [], [])

        flux = Flux(self, tests=[first, second], compositions=[two, one],
                    local=True, contracts=contracts, tests_timeout=900,
                    tests_budget=BUDGET, contracts_budget=CONTRACTS)
        with mock.patch.object(paquet_auto.time, "monotonic",
                               side_effect=lambda: clock[0]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(flux.run(), 0)

        self.assertEqual(len(seen), 2)
        # première tentative : échéance pleine, armée après les contrats
        self.assertEqual(seen[0], (1000.0 + CONTRACTS + BUDGET,
                                   1000.0 + CONTRACTS))
        # 400 s de séries consommés : la seconde tentative ne reçoit que les
        # 200 s restants (et les contrats de la tentative restent hors cumul).
        self.assertEqual(seen[1],
                         (1000.0 + 2 * CONTRACTS + 400 + (BUDGET - 400),
                          1000.0 + 2 * CONTRACTS + 400))


class PlancherIsoleTest(unittest.TestCase):
    """#9820 : le mur d'une série directe, sans horloge qui avance."""

    def test_le_dernier_garde_tout_le_temps_restant(self):
        with mock.patch.object(paquet_auto.time, "monotonic",
                               return_value=1000.0):
            self.assertEqual(
                paquet_auto.direct_series_wall(900, 1600.0, 4, 120), 300)
            self.assertEqual(
                paquet_auto.direct_series_wall(900, 1600.0, 3, 120), 360)
            self.assertEqual(
                paquet_auto.direct_series_wall(900, 1600.0, 1, 120), 480)

    def test_une_borne_epuisee_ne_repousse_pas_l_echeance(self):
        with mock.patch.object(paquet_auto.time, "monotonic",
                               return_value=1000.0):
            self.assertIsNone(
                paquet_auto.direct_series_wall(900, 1120.0, 3, 120))
            # moins que la réserve : une seconde au moins par unité, jamais
            # plus que le temps restant (l'échéance ne bouge pas).
            self.assertLessEqual(
                paquet_auto.direct_series_wall(900, 1130.0, 3, 120), 10)


if __name__ == "__main__":
    unittest.main()

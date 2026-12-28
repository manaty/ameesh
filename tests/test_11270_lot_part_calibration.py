# SPDX-License-Identifier: AGPL-3.0-only
"""#11270 — le dimensionnement d'un lot lit le débit calibré des paquets.

Le 27/12, deux PR de lot (#8307, #8311) ont vu des parts psql/psycopg coupées
à 60 min : leur sélection impactés + contrat pèse à l'échelle de la carte, et
le dimensionnement d'un lot gardait un débit figé (`LOT_PART_DEBIT = 1,6`)
alors que l'hôte lent de la flotte n'en tenait que ~0,42 (psql) / ~0,64
(psycopg) sur l'échelle de la carte. Le plan d'un lot lit désormais la
calibration fraîche des paquets (même source que le routage, jamais
`AMEESH_CI_HOSTS`, jamais `off`) pour convertir sa charge à l'échelle du
découpage ; le débit calibré ne peut que relever les parts, jamais les
réduire sous le débit par défaut. Sans mesure exploitable, le repli reste
`LOT_PART_DEBIT`.

Témoins sans base : le plan et ses fonctions de dimensionnement.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import pathlib
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
NOW = datetime.datetime(2026, 12, 27, 22, 0, tzinfo=datetime.timezone.utc)
HOSTS = ("ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3")
HOSTS_JSON = json.dumps({h: {"runners": 8, "speed": 1.0} for h in HOSTS})
MODULES = [f"test_11270_{i:03d}" for i in range(60)]
PSQL_CARD = 16_800.0 / len(MODULES)
PSYCOPG_CARD = 21_688.0 / len(MODULES)


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_11270", "test-plan.py")


def _ts(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _measure(charges: dict[str, float] | None = None, *,
             completed_at: datetime.datetime | None = None) -> dict:
    charges = {"psql": 2.0, "psycopg": 2.0} if charges is None else charges
    return {
        "schema": plan.CALIBRATION_SCHEMA,
        "run": 99,
        "completed_at": _ts(completed_at or NOW - datetime.timedelta(hours=1)),
        "hosts": {h: {"speed": 0.5 + 0.25 * i, "samples": 4}
                  for i, h in enumerate(HOSTS)},
        "drivers": {
            driver: {h: {"charge_per_s": charge, "samples": 2} for h in HOSTS}
            for driver, charge in charges.items()
        },
    }


class LotPartDebitTest(unittest.TestCase):
    def _calibration(self, charges: dict[str, float]):
        return {"applied": True, "run": 99,
                "drivers": {driver: {h: {"charge_per_s": charge}
                                     for h in HOSTS}
                            for driver, charge in charges.items()}}

    def test_charge_is_converted_to_the_card_scale_of_the_lot(self):
        calibration = self._calibration({"psql": 2.0, "psycopg": 4.0})
        weighed = {m: 10.0 for m in MODULES}
        with mock.patch.object(plan, "split_weights",
                               return_value={m: 50.0 for m in MODULES}):
            debit, calibrated = plan.lot_part_debit(
                "psql", calibration, MODULES, weighed, None, list(HOSTS))
        # 2,0 s de l'échelle statique × (600 / 3 000) = 0,4 s de l'échelle carte.
        self.assertTrue(calibrated)
        self.assertAlmostEqual(debit, 0.4)

    def test_fast_measurement_never_reduces_parts_below_default(self):
        calibration = self._calibration({"psql": 100.0})
        weighed = {m: 10.0 for m in MODULES}
        with mock.patch.object(plan, "split_weights",
                               return_value={m: 50.0 for m in MODULES}):
            debit, calibrated = plan.lot_part_debit(
                "psql", calibration, MODULES, weighed, None, list(HOSTS))
        self.assertEqual(debit, plan.LOT_PART_DEBIT)
        self.assertFalse(calibrated)

    def test_missing_or_invalid_host_charge_falls_back(self):
        weighed = {m: 10.0 for m in MODULES}
        base = self._calibration({"psql": 2.0})
        cases = [
            ("not applied", "psql", {"applied": False, "why": "périmée"}),
            ("driver missing", "psycopg", base),
            ("host missing", "psql", {**base, "drivers": {"psql": {
                "ameesh-ci-1": {"charge_per_s": 2.0}}}}),
            ("zero charge", "psql", {**base, "drivers": {"psql": {
                **base["drivers"]["psql"], "ameesh-ci-3": {"charge_per_s": 0}}}}),
        ]
        for name, driver, calibration in cases:
            with self.subTest(name=name), \
                    mock.patch.object(plan, "split_weights",
                                      return_value={m: 50.0 for m in MODULES}):
                debit, calibrated = plan.lot_part_debit(
                    driver, calibration, MODULES, weighed, None, list(HOSTS))
                self.assertEqual(debit, plan.LOT_PART_DEBIT)
                self.assertFalse(calibrated)

    def test_target_and_refusal_follow_the_debit(self):
        self.assertEqual(
            plan.part_target_s("psql", 0.4),
            plan.PART_CAP_MIN["psql"] * 60 * plan.parts.MARGE_PLAFOND * 0.4)
        message = plan.lot_part_refusal("psql", 24, {"m": 1.0}, 9_999.0,
                                        debit=0.4)
        self.assertIn("at 0.4 s per wall second", message)
        self.assertIn(f"~{plan.part_target_s('psql', 0.4):.0f} s target", message)


class LotSizingCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.state = {
            "map": {"commit": "c" * 40, "generated": NOW.isoformat(), "age_h": 0.0,
                    "used": True, "problem": "", "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True,
            "phase2_why": "", "unsure": [], "untested": [], "unknown_blocks": [],
            "foundation": [], "changed": 1, "always": [],
            "contract": [MODULES[0]],
            "classes": {m: ["P1", "x"] for m in MODULES},
        }
        self.card_weights = {
            "psql": {m: PSQL_CARD for m in MODULES},
            "psycopg": {m: PSYCOPG_CARD for m in MODULES},
        }

    def _plan(self, *, map_used: bool = True, event: str = "pull_request",
              **kw) -> dict:
        kw.setdefault("base_ref", "main")
        kw.setdefault("head_ref", "lot/11270-ci-timeouts")
        kw.setdefault("priority", True)
        kw.setdefault("hosts_file", plan.HOSTS_FILE)
        state = dict(self.state)
        if not map_used:
            state = {**state, "map": {**state["map"], "used": False}, "sure": False,
                     "lot_safe": False, "phase2_safe": False,
                     "phase2_why": "no map", "unsure": ["no map"]}
        nature = {"version_only": False, "docs_only": False, "why": "", "files": []}

        def weights(mods, driver, card=None):
            return {m: self.card_weights[driver].get(m, 1.0) for m in mods}

        def split_weights(mods, driver, card=None):
            return {m: self.card_weights[driver].get(m, 1.0) * 5.0 for m in mods}

        with mock.patch.object(plan, "classify", return_value=dict(state)), \
                mock.patch.object(plan, "nature", return_value=nature), \
                mock.patch.object(plan, "read_list", lambda *a, **k: list(MODULES)), \
                mock.patch.object(plan.parts, "modules", lambda *a: list(MODULES)), \
                mock.patch.object(plan, "weights", side_effect=weights), \
                mock.patch.object(plan, "split_weights",
                                  side_effect=split_weights):
            return plan.make_plan(event, {}, NOW, contract_policy=None, **kw)

    def _check_parts(self, p: dict, debit: float) -> None:
        for driver in ("psql", "psycopg"):
            entries = p["parts"][driver]
            target = plan.part_target_s(driver, debit)
            self.assertGreater(len(entries), plan.PARTS[driver][0], driver)
            self.assertEqual(len(entries), p["lot_sizing"][driver]["parts"])
            self.assertLessEqual(max(e["estimate_s"] for e in entries), target)
            self.assertFalse(any("host" in e for e in entries))
        self.assertFalse(p["routing"]["routed"])

    def test_slow_host_calibration_raises_lot_parts(self):
        p = self._plan(hosts_measured=_measure())
        self._check_parts(p, 0.4)
        self.assertEqual(p["lot_sizing"]["psql"]["debit_s_per_wall_s"], 0.4)
        self.assertEqual(p["lot_sizing"]["psycopg"]["debit_s_per_wall_s"], 0.4)
        self.assertEqual(p["lot_sizing"]["psql"]["source"], "calibration")
        self.assertTrue(p["routing"]["calibration"]["applied"])
        summary = plan.summary(p)
        self.assertIn("* lot part sizing (#11270):", summary)
        self.assertIn("(calibration, target ~", summary)

    def test_without_measure_lot_keeps_the_default_debit(self):
        p = self._plan()
        self.assertEqual(len(p["parts"]["psql"]), 4)
        self.assertEqual(len(p["parts"]["psycopg"]), 5)
        self.assertEqual(p["lot_sizing"]["psql"]["source"], "default")
        self.assertEqual(p["lot_sizing"]["psql"]["debit_s_per_wall_s"],
                         plan.LOT_PART_DEBIT)
        self.assertIn("(default, target ~", plan.summary(p))

    def test_explicit_variable_and_kill_switch_never_fetch(self):
        fetcher = mock.Mock(side_effect=AssertionError("ne doit pas être appelé"))
        p = self._plan(hosts=HOSTS_JSON, calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertFalse(p["routing"]["calibration"]["applied"])
        self.assertIn("AMEESH_CI_HOSTS", p["routing"]["calibration"]["why"])
        self.assertEqual(len(p["parts"]["psql"]), 4)
        off = self._plan(hosts="off", calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertNotIn("routing", off)
        self.assertEqual(len(off["parts"]["psycopg"]), 5)
        self.assertEqual(off["lot_sizing"]["psycopg"]["source"], "default")

    def test_full_fallback_and_plain_push_never_fetch(self):
        fetcher = mock.Mock(side_effect=AssertionError("ne doit pas être appelé"))
        full = self._plan(map_used=False, calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertNotIn("lot_sizing", full)
        push = self._plan(ref="refs/heads/lot/11270-ci-timeouts", event="push",
                          base_ref="", head_ref="", calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertNotIn("lot_sizing", push)

    def test_fetch_error_or_stale_measure_falls_back(self):
        def broken(spec, now):
            raise plan.CalibrationError("API HTTP 502")

        p = self._plan(calibration_fetcher=broken)
        self.assertFalse(p["routing"]["calibration"]["applied"])
        self.assertIn("API HTTP 502", p["routing"]["calibration"]["why"])
        self.assertEqual(len(p["parts"]["psql"]), 4)
        self.assertIn("not applied (API HTTP 502)", plan.summary(p))
        stale = _measure(completed_at=NOW - datetime.timedelta(hours=25))
        p = self._plan(hosts_measured=stale)
        self.assertFalse(p["routing"]["calibration"]["applied"])
        self.assertIn("périmées", p["routing"]["calibration"]["why"])
        self.assertEqual(len(p["parts"]["psycopg"]), 5)

    def test_partial_or_fast_calibration_falls_back_per_driver(self):
        partial = _measure({"psql": 2.0, "psycopg": 0})
        p = self._plan(hosts_measured=partial)
        self.assertEqual(p["lot_sizing"]["psql"]["source"], "calibration")
        self.assertEqual(p["lot_sizing"]["psycopg"]["source"], "default")
        self.assertEqual(len(p["parts"]["psycopg"]), 5)
        fast = self._plan(hosts_measured=_measure({"psql": 100.0, "psycopg": 100.0}))
        self.assertEqual(len(fast["parts"]["psql"]), 4)
        self.assertEqual(len(fast["parts"]["psycopg"]), 5)
        self.assertEqual(fast["lot_sizing"]["psql"]["source"], "default")


if __name__ == "__main__":
    unittest.main()

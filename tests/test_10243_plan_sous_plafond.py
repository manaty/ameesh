# SPDX-License-Identifier: AGPL-3.0-only
"""#10243 — le plan d'un lot borne ses parts sous le plafond du job.

Le 10/12, la CI 48608132501 d'un lot (PR #7338) a figé psql 3/3 et
psycopg 4/4 : la part psql 3/3, ~5 556 s estimées, s'est arrêtée à son
échéance de 57 min sans aucun test en échec, deux tentatives de suite
(psql 1/3 ~5 701 s, 2/3 ~5 738 s ; psycopg 1/4 et 2/4 ~5 422 s, annulées à
60 min). Le compte d'un lot (3 psql, 4 psycopg) était un plafond, pas un
plancher : il ne suivait pas l'estimation. Le plan relève maintenant les
parts jusqu'à `PARTS[driver][1]` tant que la plus lourde dépasse la cible
sous le plafond (`PART_CAP_MIN`, `MARGE_PLAFOND`, `LOT_PART_DEBIT`) ; quand
aucun compte sous `PARTS` ne la borne (module insécable, ou maximum atteint),
il refuse le plan au lieu de lancer une part qui serait coupée à son
échéance.

Témoins sans base : le plan et `tests.yml`.
"""
from __future__ import annotations

import contextlib
import datetime
import importlib.util
import io
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

from ameesh import canon

# #7109 : la configuration de l'hôte n'est jamais lue (AMEESH_CONFIG vide).
from tests import support  # noqa: F401  (L142 : environnement isolé)

REPO = pathlib.Path(__file__).resolve().parent.parent
NOW = datetime.datetime(2026, 12, 10, 22, 0, tzinfo=datetime.timezone.utc)


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_10243", "test-plan.py")

MODULES = [f"test_10243_{i:03d}" for i in range(60)]
#: les estimations réelles des parts du run 48608132501 : psql 1/3-3/3
#: ~5 600 s pour 3 parts (16 800 s), psycopg 1/4-2/4 ~5 422 s pour 4 parts
#: (21 688 s). Le découpage doit les relever sous la cible de 4 212 s
#: (60 min × 0,9 × 1,3).
PSQL_UNIT = 16_800.0 / len(MODULES)
PSYCOPG_UNIT = 21_688.0 / len(MODULES)


class PartsSousPlafondTest(unittest.TestCase):
    """Le découpage d'un lot suit l'estimation, pas un compte figé."""

    def setUp(self):
        state = {
            "map": {"commit": "c" * 40, "generated": NOW.isoformat(), "age_h": 0.0,
                    "used": True, "problem": "", "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True,
            "phase2_why": "", "unsure": [], "untested": [], "unknown_blocks": [],
            "foundation": [], "changed": 1, "always": [],
            "contract": [MODULES[0]],
            "classes": {m: ["P1", "x"] for m in MODULES},
        }
        self.state = state
        self.weights: dict[str, dict[str, float]] = {}

    def _plan(self, weights: dict[str, float] | None = None, *,
              psql: dict[str, float] | None = None,
              psycopg: dict[str, float] | None = None) -> dict:
        def build(explicit, default):
            if explicit is not None:
                return dict(explicit)
            if weights is not None:
                return dict(weights)
            return default

        self.weights = {
            "psycopg": build(psycopg, {m: PSYCOPG_UNIT for m in MODULES}),
            "psql": build(psql, {m: PSQL_UNIT for m in MODULES}),
        }
        nature = {"version_only": False, "docs_only": False, "why": "", "files": []}

        def read_list(path, known, required=False):
            return list(MODULES)

        with mock.patch.object(plan, "classify", return_value=dict(self.state)), \
                mock.patch.object(plan, "nature", return_value=dict(nature)), \
                mock.patch.object(plan, "read_list", read_list), \
                mock.patch.object(plan.parts, "modules", lambda *a: list(MODULES)), \
                mock.patch.object(plan, "weights",
                                  lambda mods, driver, card=None: {
                                      m: self.weights[driver].get(m, 1.0)
                                      for m in mods}):
            return plan.make_plan("pull_request", {}, NOW, base_ref="main",
                                  head_ref="lot/x")

    def _shape(self, p: dict, driver: str) -> list[dict]:
        got = p["parts"][driver]
        n = len(got)
        self.assertEqual([e["part"] for e in got], list(range(1, n + 1)))
        self.assertEqual({e["of"] for e in got}, {n})
        self.assertEqual(sorted(m for e in got for m in e["modules"]),
                         sorted(MODULES))
        return got

    def test_les_parts_sont_relevees_sous_le_plafond(self):
        # Le run 48608132501 : psql 3 parts de ~5 600 s, psycopg 4 parts de
        # ~5 422 s. Les deux dépassent la cible de 4 212 s ; le plan doit
        # ajouter des parts, sans dépasser PARTS.
        p = self._plan()
        self.assertEqual(p["selection"]["mode"], "impacted")
        for driver in ("psycopg", "psql"):
            got = self._shape(p, driver)
            self.assertLessEqual(len(got), plan.PARTS[driver][1], driver)
            self.assertLessEqual(max(e["estimate_s"] for e in got),
                                 plan.part_target_s(driver), driver)
        self.assertEqual(len(p["parts"]["psycopg"]), 6)
        self.assertEqual(len(p["parts"]["psql"]), 4)
        self.assertFalse([a for a in plan.annotations(p) if "#10243" in a])
        self.assertIn("* parts raised under the job cap (#10243): psycopg 6, psql 4",
                      plan.summary(p))

    def test_trois_parts_psql_de_5600_sont_relevees(self):
        # Témoin direct de l'estimation du run : 36 modules de 466,7 s font
        # 3 parts de 5 600 s ; la cible 4 212 s en demande 4 (4 200 s).
        poids = {f"m{i:02d}": 16_800.0 / 36 for i in range(36)}
        n = plan.parts.nombre_de_parts(poids, 3, plan.PART_CAP_MIN["psql"],
                                       plan.PARTS["psql"][1],
                                       debit=plan.LOT_PART_DEBIT)
        self.assertEqual(n, 4)
        self.assertLessEqual(
            max(sum(poids[m] for m in p) for p in plan.parts.split(poids, n)),
            plan.part_target_s("psql"))

    def test_quatre_parts_psycopg_de_5422_sont_relevees(self):
        # 24 modules de 903,7 s font 4 parts de 5 422 s ; la cible en demande 6.
        poids = {f"m{i:02d}": 21_688.0 / 24 for i in range(24)}
        n = plan.parts.nombre_de_parts(poids, 4, plan.PART_CAP_MIN["psycopg"],
                                       plan.PARTS["psycopg"][1],
                                       debit=plan.LOT_PART_DEBIT)
        self.assertEqual(n, 6)

    def test_une_petite_selection_garde_une_part(self):
        p = self._plan({m: 1.0 for m in MODULES})
        self.assertEqual({e["of"] for e in p["parts"]["psycopg"]}, {1})
        self.assertEqual({e["of"] for e in p["parts"]["psql"]}, {1})
        self.assertNotIn("parts raised", plan.summary(p))

    def test_un_module_insecable_refuse_le_plan(self):
        # Un seul module au-delà de la cible : ajouter des parts ne l'allège
        # pas. Le plan refuse de lancer une part vouée à l'échéance.
        weights = {m: 1.0 for m in MODULES}
        weights[MODULES[0]] = plan.part_target_s("psql") * 1.2
        with self.assertRaises(plan.PlanRefused) as caught:
            self._plan(psql=weights, psycopg={m: 1.0 for m in MODULES})
        message = str(caught.exception)
        self.assertIn("psql:", message)
        self.assertIn(MODULES[0], message)
        self.assertIn("above the", message)
        self.assertIn("plan is refused", message)

    def test_le_compte_maximum_refuse_le_plan(self):
        # 25 modules de 10 000 s : même à 12 parts, la plus lourde reste
        # au-delà de la cible. Le plan refuse au lieu de dépasser PARTS ou de
        # lancer une part vouée à l'échéance.
        with self.assertRaises(plan.PlanRefused) as caught:
            self._plan(psql={m: 10_000.0 for m in MODULES[:25]},
                       psycopg={m: 1.0 for m in MODULES})
        message = str(caught.exception)
        self.assertIn("psql:", message)
        self.assertIn("PARTS max (12)", message)
        self.assertIn("plan is refused", message)

    def test_un_refus_de_plan_ne_retombe_pas_sur_la_suite_complete(self):
        # #10243 : le refus est un échec explicite du job `plan` (aucune part
        # lancée), jamais le repli sur la suite complète, qui aurait la même
        # part au-delà du plafond.
        d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        out, summary = d / "plan.json", d / "summary.md"
        refused = plan.PlanRefused("psql: heaviest part still above the target; "
                                   "the plan is refused (#10243)")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(plan, "make_plan", side_effect=refused), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = plan.main(["plan", "--out", str(out), "--summary", str(summary),
                              "--annotations"])
        self.assertEqual(code, 3)
        self.assertFalse(out.exists())
        self.assertIn("plan refused", stderr.getvalue())
        self.assertIn("plan refused (#10243)", summary.read_text(encoding="utf-8"))
        self.assertIn("::error", stdout.getvalue())

    def test_les_plafonds_sont_ceux_du_workflow(self):
        doc = canon.load_yaml((REPO / ".github" / "workflows" / "tests.yml")
                              .read_text(encoding="utf-8"))
        for driver in ("psycopg", "psql"):
            job = doc["jobs"][driver]
            self.assertEqual(job["timeout-minutes"], plan.PART_CAP_MIN[driver])
            self.assertEqual(int(job["env"]["AMEESH_PLAFOND_MIN"]),
                             plan.PART_CAP_MIN[driver])


if __name__ == "__main__":
    unittest.main()

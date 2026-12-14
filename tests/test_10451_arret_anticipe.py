# SPDX-License-Identifier: AGPL-3.0-only
"""#10451 — arrêt anticipé du paquet sur un test rouge au profil nu.

« profil nu » conclut en ~1 min ; les parts psql et psycopg tournaient encore
13 à 21 min avant une annulation à la main (h-20261214-02, run 49182734220).
Le job `arret-anticipe` de `tests.yml` annule le run quand un **test** du
profil nu échoue, sur un run de paquet seulement. Témoins, sans réseau :

* le job ne part que sur un négatif (`negatif`, posé par une étape qui lit
  l'issue des deux étapes de test, jamais celle de l'installation) ;
* seuls la PR d'un paquet (même dépôt) et l'appel de paquet.yml sur
  `integration/**` annulent ; PR de lot, main, release, nocturne non — la
  branche est lue par l'étape via `env:` (#1237), le script est joué ici
  avec un `curl` témoin ;
* droits minimaux (`actions: write` seul), aucun checkout, plafond court ;
* l'agrégat requis et le contrat du train ne dépendent pas de ce job : un
  run vert est inchangé.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest

from ameesh import canon, train_contracts

from .test_1468_ci_prio import evaluate, pr, push

WORKFLOW = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"


def contexte(base: dict, negatif: str | None = "true") -> dict:
    ctx = dict(base)
    ctx["needs"] = {"profil-nu": {"outputs": {"negatif": negatif or ""}}}
    return ctx


class ArretAnticipeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = canon.load_yaml(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
        cls.job = cls.jobs["arret-anticipe"]
        cond = cls.job["if"]
        # `cancelled()` n'est pas dans l'évaluateur de #1468 : un run annulé
        # ne lance de toute façon plus ce job ; on évalue le reste.
        assert "!cancelled() && " in cond, cond
        cls.cond = cond.replace("!cancelled() && ", "")

    def part(self, ctx) -> bool:
        return bool(evaluate(self.cond, ctx))

    def test_negatif_vient_des_etapes_de_test_seules(self):
        nu = self.jobs["profil-nu"]
        self.assertEqual(nu["outputs"]["negatif"], "${{ steps.negatif.outputs.negatif }}")
        steps = {s.get("id"): s for s in nu["steps"] if s.get("id")}
        self.assertEqual(steps["tests-nu"]["name"], "tests au profil nu")
        self.assertIn("ameesh modules et canon check", steps["canon-nu"]["name"])
        marque = steps["negatif"]
        self.assertEqual(marque["if"], "failure() && (steps.tests-nu.outcome == 'failure'"
                                       " || steps.canon-nu.outcome == 'failure')")
        self.assertIn('negatif=true', marque["run"])
        # l'installation n'a pas d'identifiant : son échec n'est pas un négatif
        install = next(s for s in nu["steps"] if s.get("name") == "installation")
        self.assertNotIn("id", install)
        self.assertIs(nu["steps"][-1], marque)

    def test_job_sur_negatif_du_meme_depot(self):
        for nom, ctx in {"PR du paquet": pr("integration/paquet-h-20261214-02"),
                         "appel de paquet.yml": push("integration/train-x"),
                         "PR de lot": pr("lot/10451-x")}.items():
            with self.subTest(nom):
                self.assertTrue(self.part(contexte(ctx)))
                self.assertFalse(self.part(contexte(ctx, negatif=None)))
        # une fourche n'a pas de jeton en écriture : le job ne part pas
        self.assertFalse(self.part(contexte(pr("integration/x", fork=True))))
        # #1237 : aucun nom de branche dans le `if:` du job
        self.assertNotIn("_ref", self.job["if"])

    def lancer(self, event: str, ref: str, head_ref: str = "") -> tuple[int, str]:
        """Joue le script de l'étape avec un `curl` témoin ; rend (code, appels)."""
        step = self.job["steps"][0]
        self.assertEqual(step["env"]["HEAD_REF"], "${{ github.head_ref }}")
        with tempfile.TemporaryDirectory() as tmp:
            bin_ = pathlib.Path(tmp, "bin")
            bin_.mkdir()
            appels = pathlib.Path(tmp, "appels")
            curl = bin_ / "curl"
            curl.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % appels, encoding="utf-8")
            curl.chmod(0o755)
            env = {"PATH": "%s:%s" % (bin_, os.environ.get("PATH", "")),
                   "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "HEAD_REF": head_ref,
                   "GH_TOKEN": "jeton", "GITHUB_RUN_ID": "49182734220",
                   "RUN_URL": "https://api.github.com/repos/o/r/actions/runs/49182734220",
                   "GITHUB_STEP_SUMMARY": str(pathlib.Path(tmp, "resume"))}
            out = subprocess.run(["bash", "-e", "-c", step["run"]], env=env,
                                 capture_output=True, text=True, check=False)
            return out.returncode, appels.read_text(encoding="utf-8") if appels.exists() else ""

    def test_annule_sur_un_paquet_seulement(self):
        oui = {"PR du paquet": ("pull_request", "refs/pull/7569/merge",
                                "integration/paquet-h-20261214-02"),
               "appel de paquet.yml": ("push", "refs/heads/integration/train-x", "")}
        non = {"PR de lot": ("pull_request", "refs/pull/1/merge", "lot/10451-x"),
               "PR de lot vers un paquet": ("pull_request", "refs/pull/2/merge", "lot/1-x"),
               "push main / nocturne": ("push", "refs/heads/main", ""),
               "release": ("push", "refs/heads/release/2.22", ""),
               "dispatch main": ("workflow_dispatch", "refs/heads/main", ""),
               "integration/ nu": ("push", "refs/heads/integration/", "")}
        for nom, args in oui.items():
            with self.subTest(nom):
                code, appels = self.lancer(*args)
                self.assertEqual(code, 0)
                self.assertIn("-X POST", appels)
                self.assertIn("/actions/runs/49182734220/cancel", appels)
        for nom, args in non.items():
            with self.subTest(nom):
                self.assertEqual(self.lancer(*args), (0, ""))

    def test_droits_minimaux_sans_code_du_depot(self):
        self.assertEqual(self.job["needs"], "profil-nu")
        self.assertEqual(self.job["permissions"], {"actions": "write"})
        self.assertLessEqual(self.job["timeout-minutes"], 5)
        self.assertEqual(len(self.job["steps"]), 1)
        step = self.job["steps"][0]
        self.assertNotIn("uses", step)
        self.assertIn("actions/runs/${{ github.run_id }}", step["env"]["RUN_URL"])
        self.assertIn('-X POST', step["run"])
        self.assertIn('"$RUN_URL/cancel"', step["run"])
        self.assertIn("::error", step["run"])

    def test_vert_inchange(self):
        # l'agrégat requis n'attend ni « profil nu » ni l'arrêt anticipé, et
        # le contrat du train ne l'exige pas : sur un run vert, il est sauté.
        self.assertNotIn("arret-anticipe", self.jobs["tests"]["needs"])
        self.assertNotIn("profil-nu", self.jobs["tests"]["needs"])
        (contrat,) = train_contracts.ameesh()
        self.assertFalse(any("arrêt" in job for job in contrat.jobs))


if __name__ == "__main__":
    unittest.main()

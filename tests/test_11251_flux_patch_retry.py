# SPDX-License-Identifier: AGPL-3.0-only
"""#11251 — le PATCH d'un check run survit à une panne passagère de la forge.

Le 27/12/2026, un HTTP 500 sur le PATCH final de `close` a laissé
« tests (flux) psycopg 8/12 » en cours alors que la part était verte ; le sweep
l'a conclu `cancelled` (non concluant). Le PATCH, idempotent, est réessayé sur
5xx, 429 et erreur réseau ; un 4xx ou un POST ne l'est pas.
"""
from __future__ import annotations

import importlib.util
import pathlib
import urllib.error
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent


def _charger(nom: str, fichier: str):
    spec = importlib.util.spec_from_file_location(nom, REPO / "scripts" / fichier)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ciflux = _charger("ci_flux_11251", "ci-flow.py")


def _http(code):
    return urllib.error.HTTPError("https://api.github.test", code, "x", {}, None)


class Forge(ciflux.GitHub):
    def __init__(self, reponses):
        super().__init__(env={"GH_TOKEN": "t", "GITHUB_REPOSITORY": "o/r",
                              "GITHUB_SHA": "a" * 40})
        self.reponses, self.appels, self.sommes = list(reponses), [], []
        self.dormir = self.sommes.append

    def _request_une_fois(self, methode, chemin, corps=None):
        self.appels.append(methode)
        rep = self.reponses.pop(0)
        if isinstance(rep, Exception):
            raise rep
        return rep


class PatchRetry(unittest.TestCase):
    def test_500_puis_succes_conclut(self):
        gh = Forge([_http(500), {}])
        gh.update(7, {"title": "t", "summary": "s"}, "success")
        self.assertEqual(gh.appels, ["PATCH", "PATCH"])
        self.assertEqual(gh.sommes, [2.0])

    def test_reseau_et_429_reessayes(self):
        gh = Forge([urllib.error.URLError("reset"), _http(429), {}])
        gh.update(7, {"title": "t", "summary": "s"})
        self.assertEqual(len(gh.appels), 3)

    def test_borne_puis_erreur_remontee(self):
        gh = Forge([_http(502)] * 4)
        with self.assertRaises(urllib.error.HTTPError):
            gh.update(7, {"title": "t", "summary": "s"}, "success")
        self.assertEqual(len(gh.appels), 4)
        self.assertEqual(gh.sommes, list(ciflux.GitHub.ESSAIS_PATCH))

    def test_4xx_non_reessaye(self):
        gh = Forge([_http(422)])
        with self.assertRaises(urllib.error.HTTPError):
            gh.update(7, {"title": "t", "summary": "s"})
        self.assertEqual(gh.appels, ["PATCH"])

    def test_post_non_reessaye(self):
        gh = Forge([_http(500)])
        with self.assertRaises(urllib.error.HTTPError):
            gh.create("tests (flux) psql 1/1", {"title": "t", "summary": "s"})
        self.assertEqual(gh.appels, ["POST"])

    def test_close_publie_apres_un_500(self):
        import argparse, tempfile
        with tempfile.TemporaryDirectory() as d:
            flux = pathlib.Path(d) / "flux.jsonl"
            flux.write_text('{"v": 1, "type": "fin", "statut": "succes"}\n')
            (pathlib.Path(str(flux) + ".check")).write_text('{"id": 7}')
            gh = Forge([_http(500), {}])
            ciflux.close(argparse.Namespace(file=str(flux), name="n"), gh)
            self.assertEqual(gh.appels, ["PATCH", "PATCH"])
            etat = (pathlib.Path(str(flux) + ".check")).read_text()
            self.assertIn('"conclusion": "success"', etat)


if __name__ == "__main__":
    unittest.main()

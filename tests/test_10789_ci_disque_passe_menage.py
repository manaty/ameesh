# SPDX-License-Identifier: AGPL-3.0-only
"""#10789 : chaque passe du ménage est horodatée dans le relevé publié.

#10788 n'a pu ni confirmer ni infirmer que le timer ameesh-ci-disque
recouvrait un export docker : son heure n'était lisible que par journalctl
sur la VM. Le ménage (uid runner) écrit sa dernière passe par origine ; la
mesure root la recopie, validée, dans snapshot.json que ci-disque.yml publie.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import tempfile
import types
import unittest
from unittest import mock

from .test_5325_ci_disque import disque

GIB = 1024 ** 3


class PasseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dossier = pathlib.Path(tmp.name)
        patch = mock.patch.object(disque, "MENAGE_DIR", self.dossier)
        patch.start()
        self.addCleanup(patch.stop)
        # L'origine de la passe suit GITHUB_ACTIONS : la CI ne doit pas la changer.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GITHUB_ACTIONS", None)

    def _menage(self, env, verrou):
        def etape(nom):
            def f(dry_run):
                return {"etape": nom, "libere": 0, "sortie": ""}
            f.__name__ = "_" + nom
            return f

        patches = [mock.patch.object(disque, "_" + nom, etape(nom))
                   for nom in disque.MENAGE_ETAPES]
        with contextlib.ExitStack() as pile:
            for patch in patches:
                pile.enter_context(patch)
            pile.enter_context(mock.patch.dict(os.environ, env, clear=True))
            pile.enter_context(mock.patch.object(disque, "docker_pret",
                                                 return_value=(True, "27.3.1")))
            pile.enter_context(mock.patch.object(
                disque, "espace", return_value={"chemin": "/", "total": 36 * GIB,
                                                "libre": 9 * GIB, "utilise_pct": 75.0}))
            pile.enter_context(mock.patch.object(disque, "_verrou", verrou))
            pile.enter_context(mock.patch.object(disque, "_resume"))
            pile.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(disque.menage(force=True), 0)

    def test_passe_du_timer_horodatee_et_publiee(self):

        self._menage({}, lambda motif=None: types.SimpleNamespace(close=lambda: None))
        brut = json.loads((self.dossier / "passe-timer.json").read_text())
        self.assertEqual(brut["outcome"], "faite")
        self.assertLessEqual(brut["start_ts"], brut["end_ts"])
        passes = disque.lire_passes()
        timer = passes["timer"]
        self.assertIsNone(passes["job"])
        self.assertEqual(timer["outcome"], "faite")
        self.assertEqual(timer["docker_steps"],
                         ["conteneurs", "volumes", "images", "cache_build"])
        self.assertEqual(timer["steps"][-4:], ["temp", "diag", "updates", "tmp"])
        self.assertEqual(timer["declared_by"], "runner")

    def test_verrou_tenu_est_une_passe_sautee(self):
        def verrou(motif=None):
            motif.append("verrou_tenu")
            return None

        self._menage({"GITHUB_ACTIONS": "true"}, verrou)
        job = disque.lire_passes()["job"]
        self.assertEqual(job["outcome"], "verrou_tenu")
        self.assertEqual(job["steps"], [])
        self.assertIsNotNone(job["end_ts"])

    def test_vrai_verrou_tenu_note_le_motif(self):
        with mock.patch.object(disque, "_dossier_verrou", return_value=self.dossier), \
                contextlib.redirect_stdout(io.StringIO()):
            premier = disque._verrou()
            motif = []
            self.assertIsNone(disque._verrou(motif))
            premier.close()
        self.assertEqual(motif, ["verrou_tenu"])

    def test_passe_tuee_reste_en_cours(self):
        debut = 1_800_000_000.0
        disque._noter_passe("en_cours", debut)
        timer = disque.lire_passes()["timer"]
        self.assertEqual((timer["outcome"], timer["start_ts"], timer["end_ts"]),
                         ("en_cours", debut, None))

    def test_releve_forge_ou_lien_ignore(self):
        cible = self.dossier / "ailleurs.json"
        cible.write_text(json.dumps({"schema": disque.MENAGE_SCHEMA, "origin": "timer",
                                     "outcome": "faite", "start_ts": 1.0, "end_ts": 2.0,
                                     "steps": []}))
        (self.dossier / "passe-timer.json").symlink_to(cible)
        (self.dossier / "passe-job.json").write_text(json.dumps(
            {"schema": disque.MENAGE_SCHEMA, "origin": "job", "outcome": "faite",
             "start_ts": 5.0, "end_ts": 2.0, "steps": ["rm -rf /"], "extra": "x" * 50}))
        self.assertEqual(disque.lire_passes(), {"timer": None, "job": None})
        # Champ inconnu jamais recopié, étape hors vocabulaire refusée.
        (self.dossier / "passe-job.json").write_text(json.dumps(
            {"schema": disque.MENAGE_SCHEMA, "origin": "job", "outcome": "faite",
             "start_ts": 1.0, "end_ts": 2.0, "steps": ["tmp"], "extra": "x"}))
        self.assertNotIn("extra", disque.lire_passes()["job"])

    def test_entree_forgee_ne_fige_pas_la_mesure_root(self):
        valide = {"schema": disque.MENAGE_SCHEMA, "origin": "job", "outcome": "faite",
                  "start_ts": 1.0, "end_ts": 2.0, "steps": []}
        (self.dossier / "passe-timer.json").write_text(
            '{"schema": "%s", "origin": "timer", "outcome": "faite", "start_ts": 1%s, '
            '"end_ts": null, "steps": []}' % (disque.MENAGE_SCHEMA, "0" * 400))
        (self.dossier / "passe-job.json").write_text(
            json.dumps(dict(valide, steps=None))[:-1] + ', "x": ' + "[" * 5000 + "]" * 5000 + "}")
        self.assertEqual(disque.lire_passes(), {"timer": None, "job": None})
        with tempfile.TemporaryDirectory() as natif, \
                mock.patch.object(disque, "NATIVE_DIR", pathlib.Path(natif)), \
                mock.patch.object(disque.os, "geteuid", return_value=0), \
                contextlib.redirect_stdout(io.StringIO()):
            disque.mesure("ci-a", snapshot=True)
            ecrit = json.loads((pathlib.Path(natif) / "snapshot.json").read_text())
        self.assertEqual(ecrit["menage"], {"timer": None, "job": None})

    def test_dossier_absent_rien_ne_casse(self):
        absent = self.dossier / "absent"
        with mock.patch.object(disque, "MENAGE_DIR", absent):
            disque._noter_passe("faite", 1.0, 2.0)
            self.assertEqual(disque.lire_passes(), {"timer": None, "job": None})

    def test_snapshot_root_porte_les_passes(self):
        disque._noter_passe("faite", 10.0, 20.0, ["conteneurs", "tmp"])
        with tempfile.TemporaryDirectory() as natif, \
                mock.patch.object(disque, "NATIVE_DIR", pathlib.Path(natif)), \
                mock.patch.object(disque.os, "geteuid", return_value=0), \
                contextlib.redirect_stdout(io.StringIO()):
            document = disque.mesure("ci-a", snapshot=True)
            ecrit = json.loads((pathlib.Path(natif) / "snapshot.json").read_text())
        self.assertEqual(ecrit["menage"]["timer"]["start_ts"], 10.0)
        self.assertEqual(ecrit["menage"]["timer"]["docker_steps"], ["conteneurs"])
        self.assertEqual(document["menage"], ecrit["menage"])
        self.assertLess(len(json.dumps(ecrit)), 16384)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10403 — le témoin L66 `osascript` est borné et ne bloque plus macOS.

Le job `plateforme macOS` de `tests.yml` affichait réellement le script
AppleScript produit, sans borne : un `osascript` muet (pas de session GUI,
démon bloqué) tenait l'étape jusqu'au timeout du job, qui ne rendait qu'une
annulation — `tests` vert mais `tests (bilan des parts)` neutral, non
concluant (run 49052643600, tête c92f143e).

`scripts/ci/macos-osascript-smoke.py` tente l'affichage par le chemin produit
`notify.send()` (délai 10 s), puis se replie sur `osacompile` (compilation
seule). Ces témoins prouvent les trois issues avec de faux binaires, sans
macOS : affichage vert, délai/échec puis compilation verte, compilation
négative, et les deux bornes quand même osascript et osacompile ne répondent
jamais.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke = _load("macos_osascript_smoke_10403",
              "scripts/ci/macos-osascript-smoke.py")


class OsascriptSmokeTest(unittest.TestCase):
    """La borne du sous-processus, prouvée avec de faux binaires."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="l10403-")
        self.dir = pathlib.Path(self._tmp.name)
        self.log = self.dir / "calls.log"

    def tearDown(self):
        self._tmp.cleanup()

    def fake(self, name: str, body: str) -> str:
        path = self.dir / name
        path.write_text("#!/bin/sh\necho %s >> '%s'\n%s\n"
                        % (name, self.log, body), encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def osascript(self, body: str = "exit 0") -> str:
        return self.fake("osascript", body)

    def osacompile(self, body: str = "exit 0") -> str:
        return self.fake("osacompile", body)

    def run_smoke(self, *args: str) -> subprocess.CompletedProcess:
        commande = [sys.executable,
                    str(REPO / "scripts/ci/macos-osascript-smoke.py"), *args]
        return subprocess.run(commande, capture_output=True, text=True,
                              timeout=30, check=False)

    def calls(self) -> list:
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").split()

    def test_display_success_is_green_without_compiling(self):
        proc = self.run_smoke(
            "--osascript", self.osascript("exit 0"),
            "--osacompile", self.osacompile("exit 1"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("notification affichée", proc.stdout)
        self.assertEqual(self.calls(), ["osascript"])

    def test_unresponsive_osascript_falls_back_to_compile(self):
        # La régression #10403 : sans borne, ce scénario attend 30 s (le
        # job réel a attendu 24 min). La borne de 0,2 s doit rendre la main.
        debut = time.monotonic()
        proc = self.run_smoke(
            "--osascript", self.osascript("exec sleep 30"),
            "--osacompile", self.osacompile("exit 0"),
            "--timeout", "0.2")
        ecoule = time.monotonic() - debut
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("repli sur osacompile", proc.stdout)
        self.assertIn("le script compile sans erreur", proc.stdout)
        self.assertEqual(self.calls(), ["osascript", "osacompile"])
        self.assertLess(ecoule, 15)

    def test_failed_display_falls_back_to_compile(self):
        proc = self.run_smoke(
            "--osascript", self.osascript("exit 1"),
            "--osacompile", self.osacompile("exit 0"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("repli sur osacompile", proc.stdout)
        self.assertEqual(self.calls(), ["osascript", "osacompile"])

    def test_a_script_that_does_not_compile_is_a_negative(self):
        proc = self.run_smoke(
            "--osascript", self.osascript("exit 1"),
            "--osacompile", self.osacompile("exit 1"))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("ne compile pas", proc.stderr)

    def test_both_binaries_silent_stay_bounded_and_negative(self):
        debut = time.monotonic()
        proc = self.run_smoke(
            "--osascript", self.osascript("exec sleep 30"),
            "--osacompile", self.osacompile("exec sleep 30"),
            "--timeout", "0.2", "--compile-timeout", "0.2")
        ecoule = time.monotonic() - debut
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("osacompile : pas de réponse", proc.stderr)
        self.assertIn("ne compile pas", proc.stderr)
        self.assertLess(ecoule, 15)

    def test_the_produced_script_is_the_product_one(self):
        script = smoke.applescript()
        self.assertIn("display notification", script)
        self.assertIn("ameesh CI", script)
        self.assertIn("’accent", script)

    def test_it_runs_from_a_clean_checkout_without_pythonpath(self):
        # B d'ameesh-cx2 #54222 : la CI pose `PYTHONPATH=src`, mais un
        # lancement direct sur un checkout propre n'a pas cette variable ; le
        # script doit trouver `src/` lui-même, sinon `ModuleNotFoundError`.
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable,
             str(REPO / "scripts/ci/macos-osascript-smoke.py"),
             "--osascript", self.osascript("exit 0"),
             "--osacompile", self.osacompile("exit 1")],
            cwd=str(REPO), env=env, capture_output=True, text=True,
            timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("notification affichée", proc.stdout)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

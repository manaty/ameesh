# SPDX-License-Identifier: AGPL-3.0-only
"""#9685 : un Python hôte mis à jour ne rend plus le staging muet.

Le venv versionné de l'exécuteur pointe `bin/python` vers l'interpréteur de
l'hôte ; une mise à jour de paquet change les octets derrière ce lien sans
toucher au venv. Le manifeste scellé et les empreintes `expected_sha256`
décrivent alors l'ancien binaire. Témoins de ce lot :

* `venv-staging.py produire --version` écrit le nom de build dans le marqueur
  et le manifeste se vérifie (test de production #5666) ;
* `bascule.py` accepte une version qualifiée seulement si son suffixe est
  l'empreinte que le manifeste a mesurée, et réépingle les chemins d'un venv
  dont le nom porte ce suffixe ;
* `staging_executor` ne déclenche la reconstruction que si le seul écart est
  l'interpréteur du venv vivant (lien vers l'interpréteur configuré), et
  reconstruit le même commit sous `venv-<sha7>-<interpréteur7>`.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _charger(nom, chemin):
    spec = importlib.util.spec_from_file_location(nom, chemin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bascule = _charger("bascule_9685", ROOT / "deploy" / "mise-a-jour" / "bascule.py")


class VersionQualifieeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="9685-version-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sha = "a" * 40
        self.interpreteur = os.path.realpath("/usr/bin/python3")
        if not os.path.isfile(self.interpreteur):
            self.skipTest("interpréteur de base absent")
        self.python_sha = "b" * 64
        self.lock = self.root / "requirements-staging.lock"
        self.lock.write_bytes(b"ameesh==1.0 --hash=sha256:" + b"c" * 64 + b"\n")
        self.wheelhouse = self.root / "wheelhouse"
        self.wheelhouse.mkdir()
        self.verificateur = self.root / "venv-staging.py"
        self.verificateur.write_text("# vérificateur du banc\n")
        self.manifeste = self.root / "manifeste.json"
        document = {
            "format": bascule.FORMAT_SCELLE,
            "sha": self.sha,
            "python": {
                "version": "3.12.3",
                "home": "/usr/bin",
                "executable": self.interpreteur,
                "sha256": self.python_sha,
            },
            "lock": {"sha256": hashlib.sha256(self.lock.read_bytes()).hexdigest(),
                     "distributions": []},
            "scellement": {
                "regle": "lecture-seule",
                "pip_sha256": hashlib.sha256(
                    bascule._PIP_REFUS.encode("utf-8")).hexdigest(),
            },
        }
        self.manifeste.write_text(json.dumps(document))
        self.verrou = dict(lock=str(self.lock), wheelhouse=str(self.wheelhouse),
                           manifeste=str(self.manifeste),
                           verificateur=str(self.verificateur))

    def test_version_qualifiee_acceptee_seulement_avec_l_empreinte_mesuree(self):
        qualifiee = self.sha[:7] + "-" + self.python_sha[:7]
        document, resolu = bascule._valider_arguments_verrouilles(
            self.verrou, qualifiee, "/usr/bin/python3")
        self.assertEqual(document["sha"], self.sha)
        self.assertEqual(resolu, self.interpreteur)
        for refusee in (self.sha[:7] + "-deadbee",
                        self.sha[:7] + "-" + "0" * 7,
                        self.sha[:7] + "-" + self.python_sha[:7] + "-2"):
            with self.subTest(version=refusee):
                with self.assertRaises(SystemExit):
                    bascule._valider_arguments_verrouilles(
                        self.verrou, refusee, "/usr/bin/python3")

    def test_le_reepinglage_suit_un_venv_a_suffixe(self):
        live = self.root / ("venv-" + self.sha[:7] + "-" + self.python_sha[:7])
        (live / "bin").mkdir(parents=True)
        (live / "lib" / "python3.12" / "site-packages" / "ameesh").mkdir(parents=True)
        (live / "lib" / "python3.12" / "site-packages" / "ameesh" / "__init__.py").write_text(
            "CODE = 1\n")
        os.symlink(self.interpreteur, live / "bin" / "python")
        config = self.root / "staging-executor.json"
        config.write_text(json.dumps({
            "expected_sha256": {
                str(self.root / "venv-old" / "bin" / "python"): "0" * 64,
                str(self.root / "venv-old" / "lib" / "python3.12"
                    / "site-packages" / "ameesh"): "1" * 64,
            },
        }))
        payload, _original, changes = bascule._repin_staging_config(
            str(config), str(live))
        self.assertIsNotNone(payload)
        document = json.loads(payload)
        expected = document["expected_sha256"]
        self.assertIn(str(live / "bin" / "python"), expected)
        self.assertIn(str(live / "lib" / "python3.12"
                          / "site-packages" / "ameesh"), expected)
        self.assertEqual(len(changes), 2)
        self.assertEqual(expected[str(live / "bin" / "python")],
                         bascule._pin_digest(live / "bin" / "python"))

    def test_le_motif_des_epingles_accepte_le_suffixe_de_build(self):
        self.assertIsNotNone(
            bascule._VENV_PIN.fullmatch("venv-" + self.sha[:7] + "-abcdef0"))
        self.assertIsNotNone(bascule._VENV_PIN.fullmatch("venv-courant"))
        self.assertIsNone(bascule._VENV_PIN.fullmatch("venv-../evil"))


if __name__ == "__main__":
    unittest.main()

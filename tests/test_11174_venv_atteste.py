# SPDX-License-Identifier: AGPL-3.0-only
"""#11174 : le ménage garde un venv versionné encore servi par un processus vivant.

Incident : sur bureau-goal, le rattrapage CLI a supprimé un venv versionné
alors que l'exécuteur `ameesh run` tournait encore dessus. Son lien de
lancement ne nomme pas le répertoire versionné ; `/proc/<pid>/exe` montre
l'interpréteur système et le processus non dumpable (#5100) cache le reste.

Le ménage lit donc les attestations `venv-vivant/*.json` (PID vivant et
`start_ticks` identiques) pour garder le préfixe résolu qui y est publié, et
résout aussi les arguments de `/proc/<pid>/cmdline` par `realpath`. Une
attestation illisible ou non fiable laisse tout en place.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ameesh import platform
from ameesh.platform import process as process_mod

from tests import support  # noqa: F401 — environnement isolé du poste

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/mise-a-jour"
SPEC = importlib.util.spec_from_file_location("bascule_11174", DEPLOY / "bascule.py")
bascule = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bascule)


def faux_venv(base: Path, version: str) -> Path:
    path = base / ("venv-%s" % version)
    (path / "bin").mkdir(parents=True, exist_ok=True)
    (path / bascule.MARKER).write_text(json.dumps({"version": version}))
    return path


def ligne_stat(pid: int, ticks: int) -> str:
    """Une ligne `/proc/<pid>/stat` minimale, champ 22 = start_ticks."""
    champs = ["S"] * 20
    champs[19] = str(ticks)
    return "%d (ameesh) %s\n" % (pid, " ".join(champs))


def cmdline(*arguments: str) -> bytes:
    return b"".join(os.fsencode(argument) + b"\0" for argument in arguments)


@unittest.skipUnless(platform.is_linux(), "attestation lue via /proc : Linux")
class AttestationPrefixeTest(unittest.TestCase):
    def test_publie_sys_prefix_resolu(self):
        tmp = tempfile.TemporaryDirectory(prefix="atteste-11174-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        reel = root / "share" / "venv-aaaaaaa"
        reel.mkdir(parents=True)
        lien = root / "share" / "venv"
        lien.symlink_to(reel, target_is_directory=True)
        etat = root / "state"
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(etat)}), \
             mock.patch.object(process_mod.sys, "prefix", str(lien)):
            chemin = process_mod.publish_venv_attestation()
        self.assertIsNotNone(chemin)
        lu = json.loads(Path(chemin).read_text(encoding="utf-8"))
        self.assertEqual(os.path.realpath(str(reel)), lu["prefix"])
        self.assertEqual(0o600, stat.S_IMODE(os.stat(chemin).st_mode))


class MenageAttesteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="menage-11174-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "share"
        self.base.mkdir()
        (self.base / "venv").mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.etat = self.root / "state"
        self.dossier = self.etat / "ameesh-host" / "venv-vivant"
        self.dossier.mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.etat)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def lien(self, cible: str) -> None:
        (self.base / bascule.CURRENT).symlink_to(cible)

    def attestation(self, pid: int, ticks: int, prefix: Path, *,
                    mode: int = 0o600, contenu=None):
        chemin = self.dossier / ("%d.json" % pid)
        if contenu is None:
            contenu = json.dumps({"pid": pid, "start_ticks": str(ticks),
                                  "prefix": str(prefix)})
        chemin.write_text(contenu, encoding="utf-8")
        chemin.chmod(mode)
        return chemin

    def processus(self, pid: int, ticks: int, *arguments: str):
        dossier = self.proc / str(pid)
        dossier.mkdir()
        (dossier / "stat").write_text(ligne_stat(pid, ticks), encoding="utf-8")
        (dossier / "cmdline").write_bytes(cmdline(*arguments))

    def menager(self, appliquer: bool = True):
        return bascule._menager(str(self.base / "venv"), appliquer=appliquer,
                                racine=str(self.proc))

    def test_prefixe_atteste_gardé_et_autre_ancien_retire(self):
        courant = faux_venv(self.base, "1111111")
        atteste = faux_venv(self.base, "2222222")
        autre = faux_venv(self.base, "3333333")
        self.lien(courant.name)
        self.processus(4242, 12345)
        self.attestation(4242, 12345, atteste)
        rapport = self.menager()
        self.assertIsNone(rapport["probleme"])
        self.assertTrue(atteste.is_dir(), "le venv du processus attesté a été retiré")
        self.assertFalse(autre.exists())
        self.assertEqual(["venv-3333333"], rapport["retires"])
        self.assertEqual("utilisé par un processus vivant",
                         dict(rapport["gardes"])["venv-2222222"])

    def test_pid_mort_ou_start_ticks_different_ne_garde_pas(self):
        courant = faux_venv(self.base, "1111111")
        recycle = faux_venv(self.base, "2222222")
        mort = faux_venv(self.base, "3333333")
        self.lien(courant.name)
        # 4242 : vivant, mais l'attestation porte un autre start_ticks (PID recyclé).
        self.processus(4242, 99999)
        self.attestation(4242, 12345, recycle)
        # 5252 : attesté, mais le processus n'existe plus.
        self.attestation(5252, 12345, mort)
        rapport = self.menager()
        self.assertIsNone(rapport["probleme"])
        self.assertEqual(["venv-2222222", "venv-3333333"],
                         sorted(rapport["retires"]))
        self.assertFalse(recycle.exists())
        self.assertFalse(mort.exists())

    def test_attestation_illisible_ne_retire_rien(self):
        courant = faux_venv(self.base, "1111111")
        ancien = faux_venv(self.base, "2222222")
        self.lien(courant.name)
        self.processus(4242, 12345)
        for nom, contenu, mode, symlink in (
            ("json invalide", "{", 0o600, False),
            ("lisible par d'autres", None, 0o644, False),
            ("sans préfixe", json.dumps({"pid": 4242, "start_ticks": "12345"}),
             0o600, False),
            ("lien symbolique", None, 0o600, True),
        ):
            with self.subTest(nom):
                chemin = self.dossier / "4242.json"
                chemin.unlink(missing_ok=True)
                if symlink:
                    copie = self.root / "copie.json"
                    copie.write_text(json.dumps({
                        "pid": 4242, "start_ticks": "12345",
                        "prefix": str(ancien)}), encoding="utf-8")
                    copie.chmod(0o600)
                    chemin.symlink_to(copie)
                else:
                    self.attestation(4242, 12345, ancien,
                                     mode=mode, contenu=contenu)
                rapport = self.menager()
                self.assertIn("attestation", rapport["probleme"] or "")
                self.assertEqual([], rapport["retires"])
                self.assertTrue(ancien.is_dir())

    def test_argument_de_cmdline_resolu_par_realpath(self):
        courant = faux_venv(self.base, "1111111")
        ancien = faux_venv(self.base, "2222222")
        self.lien(courant.name)
        alias = self.root / "alias-venv"
        alias.symlink_to(ancien, target_is_directory=True)
        self.processus(4242, 12345, str(alias / "bin" / "python"))
        rapport = self.menager()
        self.assertIsNone(rapport["probleme"])
        self.assertTrue(ancien.is_dir(), "le chemin réel du cmdline n'a pas gardé le venv")
        self.assertEqual([], rapport["retires"])


@unittest.skipUnless(platform.is_linux(), "attestation lue via /proc : Linux")
class DeuxBasculesAttesteesTest(unittest.TestCase):
    """A→B→C : l'exécuteur attesté sur A garde A, même sans chemin dans cmdline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bascules-11174-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "share"
        self.base.mkdir()
        (self.base / "venv").mkdir()
        self.etat = self.root / "state"
        self.enfants = []

    def tearDown(self):
        for enfant in self.enfants:
            if enfant.poll() is None:
                enfant.kill()
            enfant.wait(timeout=10)
            if enfant.stdout is not None:
                enfant.stdout.close()

    def activer(self, version: str) -> int:
        avec = redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())
        with avec[0], avec[1]:
            return bascule.main(["activer", "--venv", str(self.base / "venv"),
                                 "--version", version])

    def test_deux_bascules_gardent_le_venv_atteste(self):
        a = faux_venv(self.base, "aaaaaaa")
        b = faux_venv(self.base, "bbbbbbb")
        (self.base / bascule.CURRENT).symlink_to(a.name)
        env = dict(os.environ, XDG_STATE_HOME=str(self.etat),
                   PYTHONPATH=os.pathsep.join(
                       [str(ROOT / "src")] + [p for p in sys.path if p]),
                   TEST_PREFIX=str(a))
        code = (
            "import os, sys, time\n"
            "from ameesh.platform.process import become_undumpable, "
            "publish_venv_attestation\n"
            "sys.prefix = os.environ['TEST_PREFIX']\n"
            "assert become_undumpable()\n"
            "publish_venv_attestation()\n"
            "print('ready', flush=True)\n"
            "time.sleep(120)\n")
        enfant = subprocess.Popen([sys.executable, "-c", code], env=env,
                                  stdout=subprocess.PIPE, text=True)
        self.enfants.append(enfant)
        self.assertEqual("ready", enfant.stdout.readline().strip())
        attestation = (self.etat / "ameesh-host" / "venv-vivant"
                       / ("%d.json" % enfant.pid))
        self.assertTrue(attestation.is_file())
        self.assertEqual(os.path.realpath(str(a)),
                         json.loads(attestation.read_text())["prefix"])

        # La cmdline ne doit pas suffire : le ménage ne voit que l'attestation.
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.etat)}), \
             mock.patch.object(bascule, "_chemins_des_processus",
                               return_value=set()):
            self.assertEqual(0, self.activer("bbbbbbb"))
            c = faux_venv(self.base, "ccccccc")
            d = faux_venv(self.base, "ddddddd")
            self.assertEqual(0, self.activer("ccccccc"))
        self.assertTrue(a.is_dir(), "venv-A attesté supprimé après deux bascules")
        self.assertTrue(b.is_dir(), "le précédent B a été retiré")
        self.assertTrue(c.is_dir(), "le courant C a été retiré")
        self.assertFalse(d.exists(), "le ménage n'a pas retiré l'ancien libre D")

    def test_attestation_illisible_bloque_les_deux_bascules(self):
        a = faux_venv(self.base, "aaaaaaa")
        faux_venv(self.base, "bbbbbbb")
        (self.base / bascule.CURRENT).symlink_to(a.name)
        dossier = self.etat / "ameesh-host" / "venv-vivant"
        dossier.mkdir(parents=True)
        (dossier / "4242.json").write_text("{", encoding="utf-8")
        (dossier / "4242.json").chmod(0o600)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.etat)}), \
             mock.patch.object(bascule, "_chemins_des_processus",
                               return_value=set()):
            self.assertEqual(0, self.activer("bbbbbbb"))
            faux_venv(self.base, "ccccccc")
            d = faux_venv(self.base, "ddddddd")
            self.assertEqual(0, self.activer("ccccccc"))
        self.assertTrue(d.is_dir(), "une attestation illisible a laissé retirer D")


if __name__ == "__main__":
    unittest.main()

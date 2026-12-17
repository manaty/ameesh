# SPDX-License-Identifier: AGPL-3.0-only
"""#10741 : interpréteur système remplacé après le démarrage (« (deleted) »).

Un unattended-upgrade de python sur une VM d'agents remplace le binaire système
derrière le lien du venv : `/proc/PID/exe` garde l'ancien inode, marqué
« (deleted) », alors que le processus exécute bien le venv installé. Le
préflight ne doit pas le classer « mauvais venv » : il prouve le venv par le
chemin de l'interpréteur lancé (`argv[0]`), signale à part « interpréteur
remplacé, redémarrage au repos dû » et reste vert. Un autre venv ou un autre
exécutable reste refusé.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest

from tests import support  # noqa: F401 — environnement isolé du poste

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy/mise-a-jour/venv-processus.py"
REAL_PYTHON = os.path.realpath(sys.executable)
LIBDIR = (sysconfig.get_config_var("LIBDIR")
          if sysconfig.get_config_var("Py_ENABLE_SHARED") else None)


def env_enfant(env=None):
    """Environnement d'une copie hors préfixe de l'interpréteur.

    Python partagé/relogeable (setup-python, uv) : la copie ne trouve plus ni
    libpython (LD_LIBRARY_PATH) ni la stdlib (PYTHONHOME) dans son préfixe.
    """
    env = dict(os.environ if env is None else env)
    if LIBDIR:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            p for p in (LIBDIR, env.get("LD_LIBRARY_PATH")) if p)
    env.setdefault("PYTHONHOME", sys.base_prefix)
    return env


@unittest.skipUnless(sys.platform.startswith("linux") and os.path.isfile(REAL_PYTHON),
                     "preuve du venv vivant via /proc : Linux")
class InterpreteurRemplaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-10741-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.share = self.root / "share"
        self.stable = self.share / "venv"
        self.live = self.share / "venv-aaaa1111"
        self.old = self.share / "venv-bbbb2222"
        for venv in (self.live, self.old):
            (venv / "bin").mkdir(parents=True)
            self.copier_interpreteur(venv / "bin/python")
        (self.share / "venv-courant").symlink_to(self.live.name)

    @staticmethod
    def copier_interpreteur(destination: Path):
        shutil.copyfile(REAL_PYTHON, destination)
        destination.chmod(0o755)

    def processus(self, venv: Path, code: str | None = None, env=None,
                  executable=None):
        if code is None:
            code = "import time; print('ready', flush=True); time.sleep(60)"
        env = env_enfant(env)
        enfant = subprocess.Popen(
            [str(venv / "bin/python"), "-c", code], executable=executable,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self.addCleanup(self.arreter, enfant)
        ligne = enfant.stdout.readline().strip()
        if ligne != "ready":
            if enfant.poll() is None:
                enfant.kill()
            _, erreur = enfant.communicate(timeout=5)
            self.fail("enfant non démarré (%r) : %s" % (ligne, erreur))
        return enfant

    @staticmethod
    def arreter(enfant):
        if enfant.poll() is None:
            enfant.terminate()
        try:
            enfant.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            enfant.kill()
            enfant.communicate(timeout=5)

    def remplacer(self, chemin: Path):
        # Fichier neuf (nouvel inode, ctime postérieur au démarrage), comme
        # unattended-upgrade remplaçant /usr/bin/python3.12.
        time.sleep(0.2)
        temporaire = chemin.with_name(chemin.name + ".nouveau")
        self.copier_interpreteur(temporaire)
        os.replace(temporaire, chemin)

    def lancer(self, pid, libelle="unite-test", env=None):
        return subprocess.run(
            [sys.executable, str(HELPER), str(pid), str(self.stable), libelle],
            capture_output=True, text=True, timeout=20, env=env)

    def test_exe_supprime_avec_bon_venv_prouve_et_signale(self):
        """Témoin #10741 : exe (deleted) + bon venv → vert et signal."""
        enfant = self.processus(self.live)
        self.remplacer(self.live / "bin/python")
        self.assertIn("(deleted)",  # hermeticity: allow — état /proc de l'enfant du témoin
                      os.readlink("/proc/%d/exe" % enfant.pid))
        fait = self.lancer(enfant.pid)
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("MainPID vivant sur le venv courant", fait.stdout)
        self.assertIn("interpréteur remplacé, redémarrage au repos dû",
                      fait.stdout + fait.stderr)
        self.assertNotIn("venv courant non prouvé",
                         fait.stdout + fait.stderr)

    def test_exe_supprime_avec_mauvais_venv_reste_refuse(self):
        enfant = self.processus(self.old)
        self.remplacer(self.old / "bin/python")
        self.assertIn("(deleted)",  # hermeticity: allow — état /proc de l'enfant du témoin
                      os.readlink("/proc/%d/exe" % enfant.pid))
        fait = self.lancer(enfant.pid)
        self.assertEqual(fait.returncode, 1, fait.stdout + fait.stderr)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("interpréteur remplacé", fait.stdout + fait.stderr)

    def test_autre_executable_derriere_l_argv_0_du_venv_reste_refuse(self):
        # argv[0] dans le venv courant, mais le binaire exécuté est ailleurs :
        # un chemin d'exe différent (non supprimé) ne doit pas passer.
        enfant = self.processus(
            self.live, executable=str(self.old / "bin/python"))
        fait = self.lancer(enfant.pid)
        self.assertEqual(fait.returncode, 1, fait.stdout + fait.stderr)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("interpréteur remplacé", fait.stdout + fait.stderr)

    def test_attestation_non_dumpable_interpreteur_remplace_prouve_et_signale(self):
        """Même cas sur le poste, où /proc/PID/exe est refusé (#5100)."""
        etat = self.root / "state"
        env = dict(os.environ, XDG_STATE_HOME=str(etat),
                   PYTHONPATH=os.pathsep.join(
                       [str(ROOT / "src")] + [p for p in sys.path if p]))
        code = (
            "from ameesh.platform.process import become_undumpable, "
            "publish_venv_attestation\n"
            "assert become_undumpable()\n"
            "publish_venv_attestation()\n"
            "print('ready', flush=True)\n"
            "import time; time.sleep(60)\n")
        enfant = self.processus(self.live, code=code, env=env)
        with self.assertRaises(PermissionError):
            # hermeticity: allow — vérifie que le noyau refuse bien /proc/PID/exe au même utilisateur
            os.stat("/proc/%d/exe" % enfant.pid)
        self.remplacer(self.live / "bin/python")
        fait = self.lancer(enfant.pid, env=env)
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("MainPID vivant sur le venv courant", fait.stdout)
        self.assertIn("interpréteur remplacé, redémarrage au repos dû",
                      fait.stdout + fait.stderr)

    def test_attestation_non_dumpable_contredite_reste_rouge(self):
        """Une attestation dont l'inode ne correspond pas et sans remplacement
        système reste une contradiction (pas de vert par complaisance)."""
        etat = self.root / "state"
        env = dict(os.environ, XDG_STATE_HOME=str(etat),
                   PYTHONPATH=os.pathsep.join(
                       [str(ROOT / "src")] + [p for p in sys.path if p]))
        code = (
            "from ameesh.platform.process import become_undumpable, "
            "publish_venv_attestation\n"
            "assert become_undumpable()\n"
            "publish_venv_attestation()\n"
            "print('ready', flush=True)\n"
            "import time; time.sleep(60)\n")
        enfant = self.processus(self.live, code=code, env=env)
        attestation = etat / "ameesh-host" / "venv-vivant" / ("%d.json" % enfant.pid)
        donnees = json.loads(attestation.read_text())
        donnees["exe_ino"] = donnees["exe_ino"] + 1
        attestation.write_text(json.dumps(donnees))
        attestation.chmod(0o600)
        fait = self.lancer(enfant.pid, env=env)
        self.assertEqual(fait.returncode, 1, fait.stdout + fait.stderr)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("interpréteur remplacé", fait.stdout + fait.stderr)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#3311 — `poste.sh controler` prouve le venv de chaque exécuteur vivant.

Incident du 24/10/2026 (agents-2) : le lanceur `ExecStart` est stable (#1969),
donc `venv-courant` avait basculé sur le nouveau code alors que quatorze
exécuteurs déjà lancés tournaient encore l'ancien venv. `controler` ne lisait
que le venv du CLI : l'hôte passait pour sain. Le témoin lit l'`argv[0]`
concret de chaque MainPID (comme le helper `venv-processus.py`) : un processus
sur l'ancien venv fait échouer le contrôle. Même preuve côté serveur
(`vm.sh controler`, unités `ameesh-runner@<p>`).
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

from ameesh import platform

from tests import support  # noqa: F401 — environnement isolé du poste

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/mise-a-jour/poste.sh"

SYSTEMCTL = r'''#!/usr/bin/env python3
import os, sys
from pathlib import Path
state = Path(os.environ['TEST_STATE'])
args = sys.argv[1:]
with (state / 'systemctl.log').open('a') as f:
    f.write(' '.join(args) + '\n')
if 'list-units' in args:
    # #3311 : la liste réelle des unités actives du poste.
    if any('ameesh-runner-agent@' in a for a in args):
        path = state / 'units'
        if path.exists():
            print(path.read_text().strip())
    sys.exit(0)
if 'show' in args and 'MainPID' in args:
    unit = args[-1]
    if unit == 'ameesh-notify.service':
        print((state / 'notify.pid').read_text().strip())
    else:
        name = unit.split('@')[1].removesuffix('.service')
        print((state / ('pid-' + name)).read_text().strip())
    sys.exit(0)
sys.exit(0)
'''

AMEESH = '#!/bin/sh\nexit 0\n'


def env_enfant():
    """Copie hors préfixe d'un Python partagé/relogeable (CI, uv) : libpython
    via LD_LIBRARY_PATH, stdlib via PYTHONHOME."""
    env = dict(os.environ)
    if sysconfig.get_config_var("Py_ENABLE_SHARED"):
        libdir = sysconfig.get_config_var("LIBDIR")
        if libdir:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(
                p for p in (libdir, env.get("LD_LIBRARY_PATH")) if p)
    env.setdefault("PYTHONHOME", sys.base_prefix)
    return env


@unittest.skipUnless(platform.is_linux(), "preuve du venv vivant via /proc : Linux")
class ControlerVenvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-3311-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.share = self.home / ".local/share/ameesh"
        self.venv = self.share / "venv"          # venv stable (ExecStart)
        self.live = self.share / "venv-aaaa1111"
        self.old = self.share / "venv-bbbb2222"
        for venv in (self.venv, self.live, self.old):
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").symlink_to(sys.executable)
        (self.share / "venv-courant").symlink_to(self.live.name)
        (self.venv / "bin/ameesh").write_text(AMEESH, encoding="utf-8")
        (self.venv / "bin/ameesh").chmod(0o755)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "units").write_text(
            "ameesh-runner-agent@dev9.service loaded active running runner\n"
            "ameesh-runner-agent@dev8.service loaded active running runner\n",
            encoding="utf-8")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        for nom, texte in (("systemctl", SYSTEMCTL),):
            chemin = self.bin / nom
            chemin.write_text(texte, encoding="utf-8")
            chemin.chmod(0o755)
        self.config = self.root / "bascule.env"
        self.config.write_text("VM=10.77.0.2\n", encoding="utf-8")
        self.env = dict(os.environ, HOME=str(self.home),
                        BASCULE_ENV=str(self.config), TEST_STATE=str(self.state),
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])

    def processus(self, venv):
        """Un MainPID vivant dont l'argv[0] est le python concret du venv."""
        enfant = subprocess.Popen([str(venv / "bin/python"), "-c",
                                    "import time; time.sleep(60)"])
        self.addCleanup(self.arreter, enfant)
        return enfant.pid

    @staticmethod
    def arreter(enfant):
        if enfant.poll() is None:
            enfant.terminate()
        enfant.communicate(timeout=5)

    def lancer(self, pids, notify=None):
        """pids : {agent: pid} ; notify tourne sur le venv courant."""
        notify = self.processus(self.live) if notify is None else notify
        (self.state / "notify.pid").write_text(str(notify) + "\n")
        for agent, pid in pids.items():
            (self.state / ("pid-" + agent)).write_text(str(pid) + "\n")
        return subprocess.run(["bash", str(SCRIPT), "controler"], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_controler_vert_si_chaque_executeur_vit_sur_le_venv_courant(self):
        fait = self.lancer({"dev9": self.processus(self.live),
                            "dev8": self.processus(self.live)})
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("contrôles verts", fait.stdout)
        self.assertEqual(fait.stdout.count("MainPID vivant sur le venv courant"), 3)

    def test_controler_rouge_si_un_executeur_reste_sur_l_ancien_venv(self):
        fait = self.lancer({"dev9": self.processus(self.old),
                            "dev8": self.processus(self.live)})
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("ameesh-runner-agent@dev9.service : venv courant non prouvé",
                      fait.stderr)
        self.assertIn("dev8", fait.stdout)  # l'autre exécuteur reste sain
        self.assertNotIn("contrôles verts", fait.stdout)

    def test_controler_vert_et_signale_un_interpreteur_systeme_remplace(self):
        """#10741 : exe « (deleted) » après mise à jour système, venv juste."""
        chemin = self.live / "bin/python"
        chemin.unlink()
        shutil.copyfile(os.path.realpath(sys.executable), chemin)
        chemin.chmod(0o755)
        enfants = []
        for _ in range(2):
            enfant = subprocess.Popen(
                [str(chemin), "-c",
                 "import time; print('ready', flush=True); time.sleep(60)"],
                stdout=subprocess.PIPE, text=True, env=env_enfant())
            self.addCleanup(self.arreter, enfant)
            self.assertEqual(enfant.stdout.readline().strip(), "ready")
            enfants.append(enfant)
        time.sleep(0.2)
        neuf = chemin.with_name("python.nouveau")
        shutil.copyfile(os.path.realpath(sys.executable), neuf)
        neuf.chmod(0o755)
        os.replace(neuf, chemin)
        # hermeticity: allow — l'objet du lot est l'état /proc/PID/exe du processus enfant
        self.assertIn("(deleted)", os.readlink("/proc/%d/exe" % enfants[0].pid))
        (self.state / "units").write_text(
            "ameesh-runner-agent@dev9.service loaded active running runner\n",
            encoding="utf-8")
        fait = self.lancer({"dev9": enfants[0].pid}, notify=enfants[1].pid)
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("contrôles verts", fait.stdout)
        self.assertIn("interpréteur remplacé, redémarrage au repos dû",
                      fait.stdout + fait.stderr)

    def test_non_dumpable_demande_preuve_root_sans_accepter_cmdline_seule(self):
        enfant = subprocess.Popen(
            [str(self.live / "bin/python"), "-c",
             "import ctypes,time; "
             "assert ctypes.CDLL(None).prctl(4,0,0,0,0)==0; "
             "print('ready',flush=True); time.sleep(60)"],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.arreter, enfant)
        self.assertEqual(enfant.stdout.readline().strip(), "ready")
        preuve = subprocess.run(
            [sys.executable, str(ROOT / "deploy/mise-a-jour/venv-processus.py"),
             str(enfant.pid), str(self.venv), "non-dumpable"],
            capture_output=True, text=True, timeout=10)
        # Le noyau refuse exe malgré la cmdline du bon venv.
        self.assertEqual(preuve.returncode, 3, preuve.stdout + preuve.stderr)
        sudo = self.bin / "sudo"
        sudo.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$TEST_STATE/sudo.log\"\nexit 1\n")
        sudo.chmod(0o755)
        fait = self.seul_dev9(enfant.pid)
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("-n python3", (self.state / "sudo.log").read_text())
        self.assertNotIn("contrôles verts", fait.stdout)
        # Un ancien venv est toujours refusé avant tout accès privilégié.
        courant = self.share / "venv-courant"
        courant.unlink()
        courant.symlink_to(self.old.name)
        mauvais = subprocess.run(
            [sys.executable, str(ROOT / "deploy/mise-a-jour/venv-processus.py"),
             str(enfant.pid), str(self.old), "ancien"],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(mauvais.returncode, 1)

    def non_dumpable(self, venv, durcir="from ameesh import runner\n"
                     "assert runner._harden_executor_environment()\n"):
        """#5100 : un enfant du venv durci par le vrai chemin de l'exécuteur."""
        enfant = subprocess.Popen(
            [str(venv / "bin/python"), "-c",
             "import time\n" + durcir +
             "print('ready', flush=True)\n"
             "time.sleep(60)\n"],
            stdout=subprocess.PIPE, text=True,
            env=dict(self.env, PYTHONPATH=os.pathsep.join(
                [str(ROOT / "src")] + [p for p in sys.path if p])))
        self.addCleanup(enfant.stdout.close)
        self.addCleanup(self.arreter, enfant)
        # Le journal de l'exécuteur précède le témoin sur la même sortie.
        self.assertIn("ready\n", iter(enfant.stdout.readline, ""))
        with self.assertRaises(PermissionError):
            os.stat("/proc/%d/exe" % enfant.pid)
        return enfant

    def sudo_refuse(self):
        sudo = self.bin / "sudo"
        sudo.write_text("#!/bin/sh\ntouch \"$TEST_STATE/sudo.log\"\nexit 1\n")
        sudo.chmod(0o755)
        return self.state / "sudo.log"

    def seul_dev9(self, pid):
        """Sans dev8 : le résultat ne dépend que de ce processus."""
        (self.state / "units").write_text(
            "ameesh-runner-agent@dev9.service loaded active running runner\n",
            encoding="utf-8")
        return self.lancer({"dev9": pid})

    def attestation(self, pid):
        base = (Path(self.env["XDG_STATE_HOME"]) if "XDG_STATE_HOME" in self.env
                else self.home / ".local/state")
        return base / "ameesh-host/venv-vivant" / ("%d.json" % pid)

    def test_non_dumpable_vert_sous_le_dossier_d_etat_par_defaut(self):
        # Le chemin réel d'un poste : la règle est écrite des deux côtés.
        for valeur in (None, "relatif"):
            with self.subTest(XDG_STATE_HOME=valeur):
                self.env.pop("XDG_STATE_HOME", None)
                if valeur:
                    self.env["XDG_STATE_HOME"] = valeur
                journal = self.sudo_refuse()
                enfant = self.non_dumpable(self.live)
                self.assertTrue((self.home / ".local/state/ameesh-host/venv-vivant"
                                 / ("%d.json" % enfant.pid)).exists())
                fait = self.seul_dev9(enfant.pid)
                self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
                self.assertFalse(journal.exists())

    def test_non_dumpable_rouge_sans_blocage_si_l_attestation_est_un_fifo(self):
        enfant = self.non_dumpable(self.live)
        chemin = self.attestation(enfant.pid)
        chemin.unlink()
        os.mkfifo(chemin, 0o600)
        self.sudo_refuse()
        fait = self.seul_dev9(enfant.pid)  # délai de 60 s : un blocage échoue
        self.assertNotEqual(fait.returncode, 0)
        self.assertNotIn("contrôles verts", fait.stdout)

    def test_non_dumpable_vert_sans_privilege_sur_le_venv_courant(self):
        journal = self.sudo_refuse()
        enfant = self.non_dumpable(self.live)
        self.assertEqual(self.attestation(enfant.pid).stat().st_mode & 0o777, 0o600)
        fait = self.lancer({"dev9": enfant.pid, "dev8": self.processus(self.live)})
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("contrôles verts", fait.stdout)
        self.assertFalse(journal.exists(), "sudo appelé alors que l'attestation suffit")

    def test_notify_non_dumpable_vert_sans_privilege(self):
        # `notify.main` durcit par `harden()`, pas par le chemin de l'exécuteur.
        journal = self.sudo_refuse()
        notify = self.non_dumpable(
            self.live, "from ameesh.platform.child_environment import harden\n"
                       "assert harden()\n")
        fait = self.lancer({"dev9": self.processus(self.live),
                            "dev8": self.processus(self.live)}, notify=notify.pid)
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertFalse(journal.exists(), "sudo appelé alors que l'attestation suffit")

    def test_non_dumpable_rouge_sur_l_ancien_venv(self):
        journal = self.sudo_refuse()
        enfant = self.non_dumpable(self.old)
        fait = self.lancer({"dev9": enfant.pid, "dev8": self.processus(self.live)})
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("ameesh-runner-agent@dev9.service : venv courant non prouvé",
                      fait.stderr)
        self.assertNotIn("contrôles verts", fait.stdout)
        self.assertFalse(journal.exists())

    def test_non_dumpable_mort_reste_rouge_malgre_son_attestation(self):
        enfant = self.non_dumpable(self.live)
        self.assertTrue(self.attestation(enfant.pid).exists())
        enfant.kill()
        enfant.wait()
        fait = self.lancer({"dev9": enfant.pid, "dev8": self.processus(self.live)})
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("contrôles verts", fait.stdout)

    def test_non_dumpable_rouge_si_l_attestation_manque_ou_ne_convient_pas(self):
        enfant = self.non_dumpable(self.live)
        chemin = self.attestation(enfant.pid)
        vraie = json.loads(chemin.read_text())
        journal = self.sudo_refuse()
        # Témoin : la même attestation intacte est verte, le rouge vient du cas.
        fait = self.seul_dev9(enfant.pid)
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        cas = {
            "absente": None,
            "pid recyclé": dict(vraie, start_ticks="1"),
            "illisible": "{",
            # Le bon venv en cmdline, mais un autre exécutable attesté.
            "autre exécutable": dict(vraie, exe_ino=vraie["exe_ino"] + 1),
        }
        for nom, contenu in cas.items():
            with self.subTest(nom):
                chemin.unlink(missing_ok=True)
                if contenu is not None:
                    chemin.touch(mode=0o600)
                    chemin.write_text(contenu if isinstance(contenu, str)
                                      else json.dumps(contenu))
                fait = self.seul_dev9(enfant.pid)
                self.assertNotEqual(fait.returncode, 0)
                self.assertNotIn("contrôles verts", fait.stdout)
                self.assertEqual(journal.exists(), nom != "autre exécutable", nom)
                journal.unlink(missing_ok=True)
        with self.subTest("lisible par d'autres"):
            chemin.write_text(json.dumps(vraie))
            chemin.chmod(0o644)
            fait = self.seul_dev9(enfant.pid)
            self.assertNotEqual(fait.returncode, 0)
        with self.subTest("lien symbolique"):
            copie = self.root / "copie.json"
            copie.write_text(json.dumps(vraie))
            copie.chmod(0o600)
            chemin.unlink()
            chemin.symlink_to(copie)
            fait = self.seul_dev9(enfant.pid)
            self.assertNotEqual(fait.returncode, 0)

    def test_controler_rouge_si_un_mainpid_est_absent(self):
        for pid in ("0", "  "):
            with self.subTest(pid=pid):
                fait = self.lancer({"dev9": pid, "dev8": self.processus(self.live)})
                self.assertNotEqual(fait.returncode, 0)
                self.assertIn("venv courant non prouvé", fait.stderr)
                self.assertNotIn("contrôles verts", fait.stdout)


SSH = r'''#!/usr/bin/env python3
import os, subprocess, sys
from pathlib import Path
state = Path(os.environ['TEST_STATE'])
command = sys.argv[-1]
with (state / 'ssh.log').open('a') as f:
    f.write(command + '\n')
if 'MainPID' in command:
    print((state / 'pid').read_text().strip())
    sys.exit(0)
if command.startswith('python3 - ') and command.endswith(' --check'):
    # Le runtime invité appartient à la VM simulée : ne pas exécuter son
    # contrôle root sur l'hôte qui lance ce test de preuve du venv.
    sys.stdin.read()
    print('guest runtime verified')
    sys.exit(0)
if 'python3 -' in command:
    # #3311 : le helper arrive sur stdin ; le venv stable de la VM est simulé.
    command = command.replace('/opt/ameesh/venv', os.environ['TEST_VENV'])
    sys.exit(subprocess.run(['bash', '-c', command]).returncode)
if 'ameesh doctor' in command:
    print('doctor ok')
    sys.exit(0)
sys.exit(0)
'''


@unittest.skipUnless(platform.is_linux(), "preuve du venv vivant via /proc : Linux")
class ControlerServeurTest(unittest.TestCase):
    """`vm.sh controler` (mode serveur) prouve le venv de `ameesh-runner@<p>`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-3311-srv-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".local/share/ameesh/venv/bin").mkdir(parents=True)
        ameesh = self.home / ".local/share/ameesh/venv/bin/ameesh"
        ameesh.write_text(AMEESH, encoding="utf-8")
        ameesh.chmod(0o755)
        self.vmroot = self.root / "vm"
        self.venv = self.vmroot / "venv"
        self.live = self.vmroot / "venv-aaa1111"
        self.old = self.vmroot / "venv-bbbb2222"
        (self.venv / "bin").mkdir(parents=True)
        for venv in (self.live, self.old):
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").symlink_to(sys.executable)
        (self.vmroot / "venv-courant").symlink_to(self.live.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        ssh = self.bin / "ssh"
        ssh.write_text(SSH, encoding="utf-8")
        ssh.chmod(0o755)
        self.config = self.root / "bascule.env"
        self.config.write_text("VM=10.77.0.2\nPERSONAS_VM=dev9\n",
                               encoding="utf-8")
        self.env = dict(os.environ, HOME=str(self.home),
                        BASCULE_ENV=str(self.config), TEST_STATE=str(self.state),
                        TEST_VENV=str(self.venv),
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])

    def processus(self, venv):
        enfant = subprocess.Popen([str(venv / "bin/python"), "-c",
                                    "import time; time.sleep(60)"],
                                   stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(self.arreter, enfant)
        return enfant.pid

    @staticmethod
    def arreter(enfant):
        if enfant.poll() is None:
            enfant.terminate()
        enfant.communicate(timeout=5)

    def controler(self, pid):
        (self.state / "pid").write_text(str(pid) + "\n")
        return subprocess.run(["bash", str(ROOT / "deploy/mise-a-jour/vm.sh"),
                               "controler"], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_controler_vert_si_le_runner_serveur_vit_sur_le_venv_courant(self):
        fait = self.controler(self.processus(self.live))
        self.assertEqual(fait.returncode, 0, fait.stdout + fait.stderr)
        self.assertIn("MainPID vivant sur le venv courant", fait.stdout)
        self.assertIn("contrôles verts", fait.stdout)
        self.assertIn("guest runtime verified", fait.stdout)

    def test_controler_rouge_si_le_runner_serveur_reste_sur_l_ancien_venv(self):
        fait = self.controler(self.processus(self.old))
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("contrôles verts", fait.stdout)

    def test_controler_rouge_si_le_mainpid_serveur_est_invalide(self):
        fait = self.controler("0")
        self.assertNotEqual(fait.returncode, 0)
        self.assertIn("venv courant non prouvé", fait.stderr)
        self.assertNotIn("contrôles verts", fait.stdout)


if __name__ == "__main__":
    unittest.main()

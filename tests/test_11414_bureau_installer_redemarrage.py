# SPDX-License-Identifier: AGPL-3.0-only
"""#11414 : `installer-bureau-goal.sh` redémarre, après la bascule du venv, les
exécuteurs actifs lancés depuis ce venv (bureau en pause, « known descriptors:
none », sur un exécuteur resté sur l'ancien venv)."""
import os
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "deploy", "bureau", "installer-bureau-goal.sh")

FAKE_SYSTEMCTL = """#!/bin/sh
echo "$@" >> "$JOURNAL"
case "$*" in
  *"$ECHEC"*) [ -n "$ECHEC" ] && exit 1 ;;
esac
case "$*" in
  *list-units*) printf 'ameesh-runner-agent@bureau.service loaded active running x\\n'
                printf 'ameesh-runner-agent@autre.service loaded active running x\\n' ;;
  *"show -p ExecStart --value ameesh-runner-agent@bureau.service"*)
     echo "{ path=$BASE/venv/bin/ameesh ; argv[]=$BASE/venv/bin/ameesh run --agents bureau ; }" ;;
  *"show -p ExecStart"*) echo "{ path=/ailleurs/venv/bin/ameesh ; }" ;;
esac
"""


class RetourRedemarre(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11414-")
        self.base = os.path.join(self.tmp, "base")
        for name in ("venv-ancien", "venv-neuf"):
            os.makedirs(os.path.join(self.base, name))
        os.symlink(os.path.join(self.base, "venv-neuf"), os.path.join(self.base, "venv"))
        os.symlink(os.path.join(self.base, "venv-ancien"),
                   os.path.join(self.base, "venv.precedent"))
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        fake = os.path.join(self.bin, "systemctl")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(FAKE_SYSTEMCTL)
        os.chmod(fake, 0o755)
        self.journal = os.path.join(self.tmp, "journal")

    def run_script(self, code=0, **extra):
        env = dict(os.environ, HOME=self.tmp, BASE=self.base, JOURNAL=self.journal,
                   PATH=self.bin + os.pathsep + os.environ["PATH"])
        env.update({"ECHEC": ""}, **extra)
        proc = subprocess.run(["bash", SCRIPT, "retour"], capture_output=True,
                              text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        self.stderr = proc.stderr
        calls = open(self.journal).read() if os.path.exists(self.journal) else ""
        return proc.stdout, calls

    def test_bascule_puis_redemarre_les_executeurs_du_venv(self):
        out, calls = self.run_script()
        self.assertEqual(os.readlink(os.path.join(self.base, "venv")),
                         os.path.join(self.base, "venv-ancien"))
        self.assertIn("--user restart ameesh-runner-agent@bureau.service\n", calls)
        self.assertNotIn("restart ameesh-runner-agent@autre", calls)
        self.assertIn("redémarrage : ameesh-runner-agent@bureau.service", out)

    def test_redemarrer_0_bascule_sans_redemarrer(self):
        out, calls = self.run_script(REDEMARRER="0")
        self.assertEqual(os.readlink(os.path.join(self.base, "venv")),
                         os.path.join(self.base, "venv-ancien"))
        self.assertNotIn("restart", calls)
        self.assertIn("non redémarrés", out)

    def test_lecture_systemd_en_echec_arrete_la_commande(self):
        """Revue impl-11 (B sur da132ab0fc47) : une panne de systemctl ou un
        ExecStart illisible ne passe plus pour « aucun exécuteur »."""
        for echec, attendu in (("list-units", "list-units en échec"),
                               ("show -p ExecStart", "illisible")):
            with self.subTest(echec=echec):
                _, calls = self.run_script(code=1, ECHEC=echec)
                self.assertIn(attendu, self.stderr)
                self.assertNotIn("restart", calls)


if __name__ == "__main__":
    unittest.main()

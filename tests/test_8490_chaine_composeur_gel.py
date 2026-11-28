# SPDX-License-Identifier: AGPL-3.0-only
"""#8490 — chaîne du composeur et du gel : trois défauts de relecture.

* #8467 (relecture de #8437) : une configuration illisible (`SystemExit` de
  `config.load`) ne coupe pas la composition ; le déport se replie ici et
  journalise la cause.
* #8473 (relecture de #8417) : un en-tête parent dont la parenthèse de résumé
  est suivie d'une autre sur la ligne ne laisse pas plier sa queue en silence.
* #8487 (auditeur sur #8485) : le contrôle de gel du classement des colonnes
  (#5697) rougit en le disant si sa classe saute, ne joue rien ou ouvre une
  connexion, au lieu d'un vert sans rien vérifier.
"""
from __future__ import annotations

import contextlib
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ameesh import review_contract_fold as fold

from tests.test_2542_freeze_checks import script as freeze
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, reset_offload

REPO = pathlib.Path(__file__).resolve().parent.parent


class OffloadConfigTest(unittest.TestCase):
    def setUp(self):
        reset_offload()
        self.addCleanup(reset_offload)
        patcher = mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unreadable_config_falls_back_locally_and_logs_the_cause(self):
        out = io.StringIO()
        with mock.patch("ameesh.config.load",
                        side_effect=SystemExit("config.toml illisible")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(auto.offload_host(TOOLING), "")
        self.assertIn("local (relevés illisibles (config.toml illisible))",
                      out.getvalue())


PARENT = ("Contract revision: **1.11, 1 January 2026** (résumé). "
          "Scope: x (voir #1234).\n")


class HeaderTailTest(unittest.TestCase):
    def test_a_second_parenthesis_on_the_parent_line_refuses_the_fold(self):
        # ce que le composeur écrirait : la queue avalée jusqu'à la dernière « ) »
        header = "Contract revision: **1.12, 2 January 2026**."
        self.assertIn("ambigu", fold._header_error(PARENT, header + "\n", header))
        # même la queue conservée : le parent reste ambigu
        kept = "Contract revision: **1.12, 2 January 2026**. Scope: x (voir #1234)."
        self.assertIn("ambigu", fold._header_error(PARENT, kept + "\n", kept))
        nested = "Contract revision: **1.11, 1 January 2026** (a (b)).\n"
        self.assertIn("ambigu", fold._header_error(nested, header + "\n", header))

    def test_a_single_summary_parenthesis_still_folds(self):
        parent = "Contract revision: **1.11, 1 January 2026** (résumé). Scope: x.\n"
        header = "Contract revision: **1.12, 2 January 2026**. Scope: x."
        self.assertIsNone(fold._header_error(parent, header + "\n", header))
        plain = "Contract revision: **1.11, 1 January 2026**. Scope: x (#1).\n"
        header = "Contract revision: **1.12, 2 January 2026**. Scope: x (#1)."
        self.assertIsNone(fold._header_error(plain, header + "\n", header))


TESTS = {
    "vert": "class T(unittest.TestCase):\n    def test_a(self):\n        pass\n",
    "saute": ("class T(unittest.TestCase):\n    @classmethod\n"
              "    def setUpClass(cls):\n        raise unittest.SkipTest('base absente')\n"
              "    def test_a(self):\n        pass\n"),
    "socket": ("import socket\nclass T(unittest.TestCase):\n    def test_a(self):\n"
               "        try:\n            socket.create_connection(('127.0.0.1', 5432), 1)\n"
               "        except OSError:\n            pass\n"),
    "pilote": ("from ameesh import config, db\nclass T(unittest.TestCase):\n"
               "    def test_a(self):\n        try:\n"
               "            db.connect(config.Config())\n"
               "        except Exception:\n            pass\n"),
    "psql": ("import subprocess\nclass T(unittest.TestCase):\n    def test_a(self):\n"
             "        subprocess.run(['psql', '-c', 'select 1'], capture_output=True)\n"),
    "vide": "class T(unittest.TestCase):\n    pass\n",
}


class WithoutDatabaseCheckTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ameesh-8490-")
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "src", "ameesh"))
        os.makedirs(os.path.join(self.root, "tests"))
        open(os.path.join(self.root, "tests", "__init__.py"), "w").close()
        for name, body in TESTS.items():
            with open(os.path.join(self.root, "tests", "test_%s.py" % name), "w",
                      encoding="utf-8") as fh:
                fh.write("import unittest\n" + body)

    def run_check(self, name):
        env = dict(os.environ, PYTHONPATH=str(REPO / "src"), AMEESH_REQUIRE_DB="0")
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "freeze-checks.py"),
             freeze.SANS_BASE, "tests.test_%s.T" % name],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        return proc.returncode, proc.stdout + proc.stderr

    def test_a_database_free_class_is_green(self):
        code, out = self.run_check("vert")
        self.assertEqual(code, 0, out)

    def test_a_skip_an_empty_class_or_a_connection_is_red(self):
        for name, cause in (("saute", "1 test(s) sauté(s)"), ("vide", "aucun test joué"),
                            ("socket", "connexion tentée : socket"),
                            ("pilote", "connexion tentée : ameesh.db"),
                            ("psql", "connexion tentée : psql")):
            with self.subTest(name=name):
                code, out = self.run_check(name)
                self.assertEqual(code, 1, out)
                self.assertIn("#8487 : contrôle sans base rouge, " + cause, out)

    def test_the_columns_check_runs_without_database(self):
        args = dict(freeze.CHECKS)["classement des colonnes #5697"]
        self.assertEqual(args, ["scripts/freeze-checks.py", freeze.SANS_BASE,
                                "tests.test_cluster.ContratDesColonnesTest"])


if __name__ == "__main__":
    unittest.main()

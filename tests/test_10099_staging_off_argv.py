"""#10099 : l'argv `staging-off` écrit dans les scripts de staging est celui
que le parseur de host_cli accepte.

Les stubs des tests shell reproduisaient l'argv des scripts : un argv refusé
par argparse (sortie 2, avalée par `2>/dev/null || return 1`) rendait la VM
burst arrêtée toujours « requise » sans qu'aucun test ne le voie.
"""
import re
import shlex
import unittest
from pathlib import Path

from ameesh import host_cli

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("deploy/mise-a-jour/staging.sh",
           "deploy/mise-a-jour/quiescence-staging.sh")
CALL = re.compile(r"-m ameesh\.host_cli\s*\\?\s*(?P<rest>[^\n)]*staging-off[^\n)]*)")


class StagingOffArgv(unittest.TestCase):
    def test_les_scripts_appellent_la_forme_du_parseur(self):
        for rel in SCRIPTS:
            text = (ROOT / rel).read_text(encoding="utf-8")
            calls = [m.group("rest") for m in CALL.finditer(
                text.replace("\\\n", " "))]
            self.assertTrue(calls, rel)
            for rest in calls:
                argv = [a for a in shlex.split(rest.split("2>")[0])
                        if not a.startswith("$") and a != '"$nom"']
                argv.append("ameesh-agents-1")
                with self.subTest(script=rel, argv=argv):
                    args = host_cli._parser().parse_args(argv)
                    self.assertEqual((args.group, args.command),
                                     ("host", "staging-off"))


if __name__ == "__main__":
    unittest.main()

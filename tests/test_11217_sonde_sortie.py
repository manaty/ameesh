# SPDX-License-Identifier: AGPL-3.0-only
"""#11217: le worker journalise code et dernière ligne d'un `sortir` en échec.

Le 26/12, `host_release_standby_exit_failed` (gén. 61 puis 62) n'avait laissé
aucune cause dans le journal de l'adaptateur : `standby_exit` ne recevait qu'un
booléen du probe. Un échec de `standby_exit_argv` doit désormais écrire une
ligne bornée et expurgée : code de sortie et dernière ligne de la sortie
(stdout + stderr, sous la borne #8083), jamais le texte brut ni un secret.
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest

from tests.support import PgTestCase
from ameesh import vm_adapter as vm

HOST = 'replica-host'
PREFIX = 'standby exit probe %s: ' % HOST


class StandbyExitJournalTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute('DELETE FROM host_lifecycle WHERE host=%s', (HOST,))
        self.db.execute("INSERT INTO host_lifecycle(host,mode,actor,claims_open,"
                        "release_state,hook_state) VALUES "
                        "(%s,'available','tester',true,'busy','busy')", (HOST,))

    def standby_exit(self, argv, timeout=10):
        policy = {'standby_timeout_s': timeout,
                  'targets': {HOST: {'replica': True, 'standby_exit_argv': argv}}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = vm.standby_exit(self.db, policy, HOST, vm.run_probe)
        return result, out.getvalue()

    def script(self, source, timeout=10):
        return self.standby_exit([sys.executable, '-c', source], timeout=timeout)

    def test_failed_exit_journals_code_and_last_line_sans_secret(self):
        result, out = self.script(
            "import sys\n"
            "print('== journal du sortir')\n"
            "print('ERREUR : retour de replica-host non confirmé password=hunter2 "
            "postgresql://ameesh:sekret@10.78.0.10/ameesh', file=sys.stderr)\n"
            "sys.exit(1)\n")
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertTrue(lines[0].startswith(PREFIX + 'exit 1: '), lines[0])
        self.assertIn('retour de replica-host non confirmé', lines[0])
        self.assertNotIn('hunter2', lines[0])
        self.assertNotIn('sekret', lines[0])
        self.assertNotIn('postgresql://', lines[0])
        self.assertLessEqual(len(lines[0]), len(PREFIX + 'exit 1: ') + vm.STANDBY_DETAIL_MAX)

    def test_success_stays_silent(self):
        result, out = self.script("print('mode veille inactif : retour confirmé')")
        self.assertEqual(result, 'ready; standby exited')
        self.assertEqual(out, '')

    def test_empty_failure_output_says_no_output(self):
        result, out = self.script('import sys; sys.exit(3)')
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        self.assertEqual(out, PREFIX + 'exit 3: no output\n')

    def test_last_line_is_redacted_cleaned_and_bounded(self):
        result, out = self.script(
            "import sys\n"
            "sys.stderr.write('\\x1b[31mERREUR\\x1b[0m Bearer tok3n ' + 'x' * 1000 + '\\n')\n"
            "print('ligne de journal ignorée')\n"
            "sys.exit(2)\n")
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        line = out.rstrip('\n')
        self.assertTrue(line.startswith(PREFIX + 'exit 2: ERREUR Bearer [redacted] '), line)
        self.assertNotIn('\x1b', line)
        self.assertNotIn('tok3n', line)
        self.assertLessEqual(len(line), len(PREFIX + 'exit 2: ') + vm.STANDBY_DETAIL_MAX)
        # Sans stderr, la dernière ligne de stdout sert de cause.
        result, out = self.script(
            "import sys; sys.stdout.write('log\\n' + 'y' * 100 + ' Bearer tok3n'"
            " + 'z' * 900); sys.exit(4)\n")
        line = out.rstrip('\n')
        self.assertTrue(line.startswith(PREFIX + 'exit 4: '), line)
        self.assertIn('Bearer [redacted]', line)
        self.assertNotIn('tok3n', line)
        self.assertLessEqual(len(line), len(PREFIX + 'exit 4: ') + vm.STANDBY_DETAIL_MAX)

    def test_a_bound_timeout_is_journalled(self):
        result, out = self.script(
            "import time; print('attente'); time.sleep(5)", timeout=0.2)
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        self.assertEqual(out, PREFIX + 'not run or not ended within its bound\n')

    def test_an_unstarted_probe_is_journalled(self):
        result, out = self.standby_exit(['/nonexistent/mode-veille-sortir'])
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        self.assertEqual(out, PREFIX + 'not run or not ended within its bound\n')

    def test_long_output_keeps_the_last_line_and_a_long_success_stays_silent(self):
        result, out = self.script(
            "import sys; sys.stderr.write('x' * 5000 + '\\nERREUR fin\\n'); sys.exit(5)\n")
        self.assertEqual(result, 'ready; standby exit failed (synchronous list left empty)')
        self.assertEqual(out, PREFIX + 'exit 5: ERREUR fin\n')
        result, out = self.script(
            "import sys; sys.stderr.write('x' * 200000); sys.exit(0)\n")
        self.assertEqual(result, 'ready; standby exited')
        self.assertEqual(out, '')


if __name__ == '__main__':
    unittest.main()

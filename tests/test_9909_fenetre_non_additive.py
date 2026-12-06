# SPDX-License-Identifier: AGPL-3.0-only
"""#9909 — déploiement après une migration non additive (fenêtre 0634).

Incident du 06/12/2026 : après la migration 0634, le code installé sur les VM
refusait toute connexion d'écrivain à la base migrée. `vm.sh agents installer`
lisait schema_migrations avec ce code, avalait le refus (`|| true`) et
concluait à 640 migrations « absentes » ; le préflight de `staging.sh`
exigeait la vie d'exécuteurs arrêtés exprès. Rejeu : base en avance d'une
migration non additive, code installé en retard, exécuteurs arrêtés ; la
fenêtre (`--sans-retour` → FENETRE_NON_ADDITIVE=1) passe.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

from tests.test_1252_vm_agents_install import VmAgentsHarness

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "deploy/mise-a-jour/staging.sh"


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "banc systemd des VM d'agents (Linux)")
class FenetreNonAdditiveTest(VmAgentsHarness):
    def setUp(self):
        super().setUp()
        (self.state / 'base-migree').touch()
        (self.state / 'unites').write_text('alpha\nbeta\n')
        for nom in ('alpha', 'beta'):
            (self.state / ('stopped-' + nom)).touch()

    def run_fenetre(self, action, *args):
        env = self.env
        self.env = dict(env, FENETRE_NON_ADDITIVE='1')
        try:
            return self.run_vm(action, *args)
        finally:
            self.env = env

    def lu(self, nom):
        f = self.state / nom
        return f.read_text() if f.exists() else ''

    def test_preflight_proves_the_stop_without_reading_the_base(self):
        p = self.run_fenetre('verifier')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('arrêté (inactive, MainPID=0)', p.stdout)
        self.assertIn('préflight de fenêtre vert', p.stdout)
        # Ni base ni CLI : l'ancien code serait refusé.
        self.assertNotIn('schema_migrations', self.lu('python.log'))
        self.assertEqual(self.lu('systemd-run.log'), '')

    def test_a_live_executor_in_the_window_fails_the_preflight(self):
        (self.state / 'stopped-beta').unlink()
        p = self.run_fenetre('verifier')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('encore vivant', p.stderr)
        self.assertIn('ameesh-runner-agent@beta.service', p.stderr)
        self.assertNotIn('préflight de fenêtre vert', p.stdout)
        # Aucun contrôle ordinaire en repli : ni CLI ni base.
        self.assertEqual(self.lu('systemd-run.log'), '')

    def test_an_unreadable_active_listing_fails_the_preflight(self):
        (self.state / 'list-units-actives-ko').touch()
        p = self.run_fenetre('verifier')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('unités actives ameesh-runner-agent@ illisibles', p.stderr)

    def test_an_unreadable_full_listing_fails_the_preflight(self):
        (self.state / 'list-units-ko').touch()
        p = self.run_fenetre('verifier')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('arrêt non prouvé', p.stderr)

    def test_outside_the_window_verifier_is_the_ordinary_control(self):
        p = self.run_vm('verifier')
        self.assertNotIn('fenêtre non additive', p.stdout)

    def test_install_reads_the_migrated_base_without_writer_admission(self):
        p = self.run_fenetre('installer', self.target)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.head(self.src), self.target)
        self.assertIn('writer=False', self.lu('python.log'))

    def test_an_unreadable_base_refuses_install_instead_of_all_absent(self):
        (self.state / 'schema-illisible').touch()
        p = self.run_vm('installer', self.target)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('schema_migrations illisible', p.stderr)
        self.assertNotIn('absentes de la base', p.stderr)
        self.assertEqual(self.head(self.src), self.old)
        self.assertEqual(self.pip_calls(), [])


class StagingDeclareLaFenetreTest(unittest.TestCase):
    def test_sans_retour_is_passed_to_the_agent_vm_preflight(self):
        text = STAGING.read_text(encoding='utf-8')
        start = text.index('exec_hote() {')
        body = text[start:text.index('\n}\n', start)]
        self.assertIn('FENETRE_NON_ADDITIVE="$SANS_RETOUR" "$VM_SH" agents', body)


if __name__ == "__main__":
    unittest.main()

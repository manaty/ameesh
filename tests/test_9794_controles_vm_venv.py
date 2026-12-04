# SPDX-License-Identifier: AGPL-3.0-only
"""#9794: the target adapter venv compared with the deployed commit.

#9781 spent a morning on a stale ``/opt/ameesh-vm-adapter/venv``: ``db.py``
and ``config.py`` came from 08/11 while the deployed commit was 1.87.0, so
the forced ``runners`` and ``mail`` verbs failed.  ``controles-vm.py``
already compared the root copies; it now compares the live venv modules too.

The bench builds a throwaway repository and adapter tree: no ssh, no real
``/opt``, no privileged gesture.
"""
from __future__ import annotations

import glob
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy/mise-a-jour'
OUTIL = DEPLOY / 'controles-vm.py'


def charger(nom='controles_vm_9794'):
    spec = importlib.util.spec_from_file_location(nom, OUTIL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def charger_actif():
    spec = importlib.util.spec_from_file_location('actif_9794', DEPLOY / 'actif.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ecrire(chemin: Path, contenu: bytes) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_bytes(contenu)


class ControlesVmVenvTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ameesh-9794-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.adapter = self.root / 'adapter'
        self.sources = {
            'deploy/vm-adapter/remote/checks/health.py': b'health v1\n',
            'deploy/mise-a-jour/venv-processus.py': b'venv v1\n',
            'deploy/vm-adapter/remote/vm-remote.py': b'remote v1\n',
            'src/ameesh/db.py': b'db v1\n',
            'src/ameesh/config.py': b'config v1\n',
        }
        for source, contenu in self.sources.items():
            ecrire(self.repo / source, contenu)
        self.git('init', '-q')
        self.git('add', '.')
        self.git('-c', 'user.email=t@invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'base')
        self.sha = self.git('rev-parse', 'HEAD').stdout.strip()
        self.mod = charger()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args],
                              check=True, capture_output=True, text=True)

    def commit(self, message, source, contenu):
        ecrire(self.repo / source, contenu)
        self.git('add', '.')
        self.git('-c', 'user.email=t@invalid', '-c', 'user.name=t',
                 'commit', '-qm', message)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def relatif(self, source: str) -> str:
        for relatif, attendu in self.mod.FICHIERS:
            if attendu == source:
                return relatif
        raise AssertionError(source)

    def poser(self, *, db=None, config=None, python='3.12', sha=None) -> Path:
        """Pose les copies root et le venv cible; rend le venv vivant."""
        for source in self.sources:
            if source.startswith('src/'):
                continue
            ecrire(self.adapter / self.relatif(source), self.sources[source])
        base = self.adapter / ('venv-' + (sha or self.sha)[:12])
        ecrire(base / 'lib' / ('python%s' % python) / 'site-packages/ameesh/db.py',
               db if db is not None else self.sources['src/ameesh/db.py'])
        ecrire(base / 'lib' / ('python%s' % python) / 'site-packages/ameesh/config.py',
               config if config is not None else self.sources['src/ameesh/config.py'])
        lien = self.adapter / 'venv'
        if not lien.is_symlink():
            lien.symlink_to(base.name)
        return base

    def lancer(self, *args, entree=None):
        return subprocess.run([sys.executable, str(OUTIL), *args],
                              input=entree, capture_output=True, text=True)

    def rapport(self, *args, entree=None):
        p = self.lancer(*args, entree=entree)
        data = json.loads(p.stdout) if p.stdout.strip() else {}
        return p, data

    def local(self, sha=None):
        return self.rapport('--repo', str(self.repo), '--sha', sha or self.sha,
                            '--hote', 'ameesh-agents-3',
                            '--adapter', str(self.adapter), '--local')

    def fiche(self, data, module):
        for fiche in data['fichiers'].values():
            if fiche.get('source') == 'src/ameesh/' + module:
                return fiche
        raise AssertionError(module)

    # --- lectures ---------------------------------------------------------

    def test_venv_a_jour_ok(self):
        self.poser()
        p, data = self.local()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'ok', data)
        self.assertEqual(data['detail'], '')
        for module in ('db.py', 'config.py'):
            fiche = self.fiche(data, module)
            self.assertEqual(fiche['verdict'], 'ok', fiche)
            self.assertEqual(
                fiche['resolu'],
                str(self.adapter / 'venv/lib/python3.12/site-packages/ameesh'
                    / module))
        self.assertEqual(data['lots'], [])
        self.assertTrue(data['lots_complets'])

    def test_lecture_distante_resout_le_motif(self):
        """Le shell distant developpe `python3.*` ; le rapport rattache le
        chemin concret au module controle."""
        self.poser()
        sortie = ''
        for motif, _ in self.mod.controles(str(self.adapter)):
            for chemin in sorted(glob.glob(motif)) or [motif]:
                sortie += '%s  %s\n' % (
                    hashlib.sha256(Path(chemin).read_bytes()).hexdigest(), chemin)
        p, data = self.rapport(
            '--repo', str(self.repo), '--sha', self.sha,
            '--hote', 'ameesh-agents-3', '--adapter', str(self.adapter),
            '--lecture', '-', entree=sortie)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'ok', data)
        fiche = self.fiche(data, 'db.py')
        self.assertEqual(fiche['verdict'], 'ok', fiche)
        self.assertEqual(
            fiche['resolu'],
            str(self.adapter / 'venv/lib/python3.12/site-packages/ameesh/db.py'))

    # --- drift ------------------------------------------------------------

    def test_venv_perime_nomme_le_drift_et_le_lot_inactif(self):
        """#9781 : le venv cible est reste au commit d'avant. Le module en
        ecart est nomme, le lot dont le correctif n'est pas installe passe en
        `lots_inactifs` et n'est donc pas declare actif (canon §5)."""
        base = self.sha
        self.poser()
        sha = self.commit('#9781: rafraichit db dans le venv cible',
                          'src/ameesh/db.py', b'db v2\n')
        p, data = self.local(sha)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard', data)
        fiche = self.fiche(data, 'db.py')
        self.assertEqual(fiche['verdict'], 'retard', fiche)
        self.assertEqual(fiche['source'], 'src/ameesh/db.py')
        self.assertEqual(fiche['installe'],
                         hashlib.sha256(b'db v1\n').hexdigest())
        self.assertEqual(fiche['attendu'],
                         hashlib.sha256(b'db v2\n').hexdigest())
        self.assertEqual(fiche['commit_installe'], base)
        self.assertEqual(fiche['lots'], ['#9781'])
        self.assertEqual(data['lots'], ['#9781'])
        self.assertTrue(data['lots_complets'], data)
        self.assertIn('db.py', data['detail'])
        self.assertIn('retard', data['detail'])
        # Le module voisin (config.py) n'a pas bouge : il n'est pas en cause.
        self.assertEqual(self.fiche(data, 'config.py')['verdict'], 'ok')

        actif = charger_actif()
        agregat = actif.controles_vm(
            [{'etape': 'controles-vm', 'hote': 'ameesh-agents-3',
              'verdict': 'retard', 'rapport': data}],
            {'ameesh-agents-3'})
        self.assertEqual(agregat['lots'], ['#9781'])
        self.assertEqual([entree['lot'] for entree in agregat['lots_inactifs']],
                         ['#9781'])
        self.assertEqual(agregat['lots_inactifs'][0]['fichiers'],
                         [str(self.adapter
                              / 'venv/lib/python3.12/site-packages/ameesh/db.py')])

    def test_module_absent_est_manquant(self):
        self.poser()
        (self.adapter / 'venv/lib/python3.12/site-packages/ameesh/db.py').unlink()
        p, data = self.local()
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard', data)
        fiche = self.fiche(data, 'db.py')
        self.assertEqual(fiche['verdict'], 'manquant')
        self.assertIn('db.py', data['detail'])
        # Le seul commit de l'historique ne nomme aucun lot : l'attribution
        # est dite incomplete, jamais devinee.
        self.assertFalse(data['lots_complets'])

    def test_config_perime_nomme_aussi_le_drift(self):
        self.poser(config=b'config ancien\n')
        p, data = self.local()
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard')
        fiche = self.fiche(data, 'config.py')
        self.assertEqual(fiche['verdict'], 'retard')
        self.assertIn('config.py', data['detail'])
        self.assertEqual(fiche['source'], 'src/ameesh/config.py')

    # --- doutes -----------------------------------------------------------

    def test_deux_python_ambigus_non_concluant(self):
        base = self.poser()
        ecrire(base / 'lib/python3.13/site-packages/ameesh/db.py', b'db v1\n')
        p, data = self.local()
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(data['verdict'], 'non-concluant', data)
        self.assertIn('2 copies', data['detail'])

    def test_lien_venv_hors_installation_non_concluant(self):
        self.poser()
        dehors = self.root / 'dehors'
        ecrire(dehors / 'lib/python3.12/site-packages/ameesh/db.py', b'db v1\n')
        lien = self.adapter / 'venv'
        lien.unlink()
        lien.symlink_to(dehors)
        p, data = self.local()
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(data['verdict'], 'non-concluant', data)
        self.assertIn("lien hors de l'installation", data['detail'])

    def test_module_repertoire_non_concluant(self):
        base = self.poser()
        db = base / 'lib/python3.12/site-packages/ameesh/db.py'
        db.unlink()
        db.mkdir()
        p, data = self.local()
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(data['verdict'], 'non-concluant', data)
        self.assertIn("n'est pas un fichier", data['detail'])

    def test_adaptateur_sans_venv_reste_absent(self):
        """Un adaptateur jamais installe n'est pas un drift du venv."""
        p, data = self.local()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'absent')
        self.assertEqual(data['lots'], [])


if __name__ == '__main__':
    unittest.main()

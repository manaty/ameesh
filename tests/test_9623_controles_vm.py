# SPDX-License-Identifier: AGPL-3.0-only
"""#9623: the root VM controls compared with the deployed commit.

`staging.sh` deploys a commit but never installs `/opt/ameesh-vm-adapter`
(the office poses those files root:root).  This helper says whether the
installed copies follow the deployed commit.  The bench builds a throwaway
repository and adapter tree: no ssh, no real `/opt`, no privileged gesture.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import glob
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy/mise-a-jour'
OUTIL = DEPLOY / 'controles-vm.py'


def charger():
    spec = importlib.util.spec_from_file_location('controles_vm_9623', OUTIL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ecrire(chemin: Path, contenu: bytes) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_bytes(contenu)


class ControlesVmVmTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ameesh-9623-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.adapter = self.root / 'adapter'
        self.objets = {
            'deploy/vm-adapter/remote/checks/health.py': b'health v2\n',
            'deploy/mise-a-jour/venv-processus.py': b'venv v2\n',
            'deploy/vm-adapter/remote/vm-remote.py': b'remote v2\n',
        }
        # #9794 : modules du venv adaptateur cible, importes par runners/mail.
        self.modules = {
            'src/ameesh/db.py': b'db v2\n',
            'src/ameesh/config.py': b'config v2\n',
        }
        for source, contenu in list(self.objets.items()) + list(self.modules.items()):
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

    def commit(self, message, contenu,
               source='deploy/vm-adapter/remote/checks/health.py'):
        ecrire(self.repo / source, contenu)
        self.git('add', '.')
        self.git('-c', 'user.email=t@invalid', '-c', 'user.name=t',
                 'commit', '-qm', message)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def installer(self, contenu=None):
        """Copy the sources to their installed path (optionally overridden)."""
        for source, source_contenu in self.objets.items():
            relatif = self.mod_installe(source)
            ecrire(self.adapter / relatif,
                   (contenu or {}).get(source, source_contenu))
        # #9794 : le venv adaptateur est un lien versionne vers venv-<sha12>.
        base = self.adapter / ('venv-' + self.sha[:12])
        for source, source_contenu in self.modules.items():
            relatif = self.mod_installe_module(source)
            ecrire(base / 'lib/python3.12/site-packages' / relatif,
                   (contenu or {}).get(source, source_contenu))
        lien = self.adapter / 'venv'
        if not lien.is_symlink():
            lien.symlink_to(base.name)
        return base

    def mod_installe(self, source: str) -> str:
        for relatif, attendu in self.mod.FICHIERS:
            if attendu == source:
                return relatif
        raise AssertionError(source)

    def mod_installe_module(self, source: str) -> str:
        for relatif, attendu in self.mod.MODULES:
            if attendu == source:
                return relatif
        raise AssertionError(source)

    def lancer(self, *args, entree=None):
        return subprocess.run([sys.executable, str(OUTIL), *args],
                              input=entree, capture_output=True, text=True)

    def rapport(self, *args, entree=None):
        p = self.lancer(*args, entree=entree)
        return p, json.loads(p.stdout)

    # --- chemins et lecture -------------------------------------------------

    def test_chemins_sont_absolus_sous_l_adapter(self):
        p = self.lancer('--chemins', '--adapter', str(self.adapter))
        self.assertEqual(p.returncode, 0, p.stderr)
        lignes = p.stdout.splitlines()
        self.assertEqual(lignes[:3], [
            str(self.adapter / 'checks/health.py'),
            str(self.adapter / 'checks/venv-processus.py'),
            str(self.adapter / 'remote/vm-remote.py'),
        ])
        # #9794 : le venv cible est un motif `python3.*` que le shell distant
        # developpe ; les deux modules sont nommes.
        self.assertEqual(lignes[3:], [
            str(self.adapter / 'venv/lib/python3.*/site-packages/ameesh/db.py'),
            str(self.adapter / 'venv/lib/python3.*/site-packages/ameesh/config.py'),
        ])
        relative = self.lancer('--chemins', '--adapter', 'adapter-relatif')
        self.assertEqual(relative.returncode, 0, relative.stderr)
        self.assertTrue(all(Path(ligne).is_absolute()
                            for ligne in relative.stdout.splitlines()))

    def test_chemin_de_motif_non_sur_refuse(self):
        """staging.sh passe le motif au shell distant : un adaptateur qui
        porte un autre metacaractere est refuse, jamais echappe a moitie."""
        p = self.lancer('--chemins', '--adapter',
                        str(self.root / 'adaptateur avec espace'))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn('motif non sur', p.stderr)

    def test_lecture_sha256sum_stricte(self):
        bon = 'a' * 64
        contenu = ('%s  /opt/a.py\n'
                   'pas un digest  /opt/b.py\n'
                   '%s */opt/c.py\n'
                   '%s  relatif.py\n'
                   '\\%s  /opt/echappe.py\n'
                   % (bon, bon, bon, bon))
        self.assertEqual(self.mod.lecture_sha256(contenu),
                         {'/opt/a.py': bon})

    # --- verdicts -----------------------------------------------------------

    def test_copies_identiques_ok(self):
        self.installer()
        p, data = self.rapport('--repo', str(self.repo), '--sha', self.sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'ok', data)
        self.assertEqual(data['hote'], 'ameesh-agents-1')
        self.assertEqual(data['lecture'], 'local')
        self.assertEqual({fiche['verdict'] for fiche in data['fichiers'].values()},
                         {'ok'})
        # Une copie a jour ne rend aucun lot inactif (canon §5).
        self.assertEqual(data['lots'], [])
        self.assertTrue(data['lots_complets'])
        self.assertTrue(all(fiche['lots'] == []
                            for fiche in data['fichiers'].values()))
        # #9794 : les modules du venv cible sont lus a travers le lien versionne
        # et comparés au commit, comme les copies root.
        db = data['fichiers'][str(
            self.adapter / 'venv/lib/python3.12/site-packages/ameesh/db.py')]
        self.assertEqual(db['verdict'], 'ok', db)
        self.assertEqual(db['source'], 'src/ameesh/db.py')
        self.assertEqual(
            db['resolu'],
            str(self.adapter / 'venv/lib/python3.12/site-packages/ameesh/db.py'))

    def test_copie_ancienne_retard_et_detail(self):
        self.installer({'deploy/vm-adapter/remote/checks/health.py': b'health v1\n'})
        p, data = self.rapport('--repo', str(self.repo), '--sha', self.sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard', data)
        self.assertIn('retard', data['detail'])
        self.assertIn('health.py', data['detail'])
        fiche = data['fichiers'][str(self.adapter / 'checks/health.py')]
        self.assertEqual(fiche['verdict'], 'retard')
        self.assertEqual(fiche['installe'],
                         hashlib.sha256(b'health v1\n').hexdigest())
        self.assertEqual(fiche['attendu'],
                         hashlib.sha256(b'health v2\n').hexdigest())

    def test_copie_ancienne_nomme_les_lots_non_installes(self):
        """#9623 (3) : le lot dont le correctif dort dans la copie ancienne est
        nomme, avec le commit de la copie installee (rattachement lot/fichier)."""
        base = self.sha
        self.commit('#9577: corrige la sante', b'health v3\n')
        sha = self.commit('#9600: suite de la sante', b'health v4\n')
        self.installer({'deploy/vm-adapter/remote/checks/health.py': b'health v2\n'})
        p, data = self.rapport('--repo', str(self.repo), '--sha', sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard', data)
        self.assertEqual(data['lots'], ['#9577', '#9600'])
        self.assertTrue(data['lots_complets'], data)
        fiche = data['fichiers'][str(self.adapter / 'checks/health.py')]
        self.assertEqual(fiche['lots'], ['#9577', '#9600'])
        self.assertEqual(fiche['commit_installe'], base)
        # Les autres copies n'ont pas bouge : aucun lot ne leur est rattache.
        self.assertEqual(data['fichiers'][str(self.adapter / 'remote/vm-remote.py')]['lots'],
                         [])

    def test_copie_absente_rattache_les_lots_de_l_historique(self):
        """Une copie absente n'a pas de commit de reference : les lots de
        l'historique scanne sont nommes, la liste reste bornee."""
        self.commit('#9577: corrige la sante', b'health v3\n')
        sha = self.git('rev-parse', 'HEAD').stdout.strip()
        self.installer()
        (self.adapter / 'checks/health.py').unlink()
        p, data = self.rapport('--repo', str(self.repo), '--sha', sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['verdict'], 'retard', data)
        fiche = data['fichiers'][str(self.adapter / 'checks/health.py')]
        self.assertEqual(fiche['verdict'], 'manquant')
        self.assertEqual(fiche['lots'], ['#9577'])
        self.assertIsNone(fiche['commit_installe'])
        self.assertIn('#9577', data['lots'])

    def test_un_lot_cite_dans_le_corps_n_est_pas_rattache(self):
        """Le corps cite souvent un autre lot ou une revue ; seul le sujet
        nomme le lot par convention."""
        self.commit('correctif sans reference\n\nvoir #9999 pour le detail',
                    b'health v3\n')
        self.installer({'deploy/vm-adapter/remote/checks/health.py': b'health v2\n'})
        p, data = self.rapport('--repo', str(self.repo), '--sha',
                               self.git('rev-parse', 'HEAD').stdout.strip(),
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['lots'], [])
        # Le correctif n'est pas attribue : la liste se declare incomplete,
        # donc aucun lot touchant ce fichier ne peut etre declare actif.
        self.assertFalse(data['lots_complets'], data)
        fiche = data['fichiers'][str(self.adapter / 'checks/health.py')]
        self.assertEqual(fiche['commits_sans_lot'],
                         [self.git('rev-parse', 'HEAD').stdout.strip()])

    def test_seul_le_premier_lot_du_sujet_est_rattache(self):
        """Un constat cite apres le lot (`#9582: correctif B (#49543)`) n'est
        pas un lot : seul le premier `#N` du sujet nomme le lot."""
        self.commit('#9582: correctif B de cx2 (#49543)', b'health v3\n')
        self.installer({'deploy/vm-adapter/remote/checks/health.py': b'health v2\n'})
        p, data = self.rapport('--repo', str(self.repo), '--sha',
                               self.git('rev-parse', 'HEAD').stdout.strip(),
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['lots'], ['#9582'])
        self.assertTrue(data['lots_complets'], data)

    def test_un_lot_aux_plusieurs_commits_est_nomme_une_fois(self):
        self.commit('#9577: premier correctif', b'health v3\n')
        self.commit('#9577: second correctif', b'health v4\n')
        self.installer({'deploy/vm-adapter/remote/checks/health.py': b'health v2\n'})
        p, data = self.rapport('--repo', str(self.repo), '--sha',
                               self.git('rev-parse', 'HEAD').stdout.strip(),
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(data['lots'], ['#9577'])

    def test_historique_borne_marque_la_liste_incomplete(self):
        self.mod.HISTORIQUE_MAX = 1
        self.commit('#9577: premier', b'health v3\n')
        sha = self.commit('#9600: second', b'health v4\n')
        lots, baseline, sans_lot, complets = self.mod.lots_inactifs(
            str(self.repo), sha, 'deploy/vm-adapter/remote/checks/health.py',
            hashlib.sha256(b'health v2\n').hexdigest())
        # Un seul commit scanne : la liste nomme ce qu'elle a lu et se declare
        # bornee, jamais complete a tort.
        self.assertEqual(lots, ['#9600'])
        self.assertIsNone(baseline)
        self.assertEqual(sans_lot, [])
        self.assertFalse(complets)

    def test_adaptateur_absent_absent_et_non_bloquant(self):
        p, data = self.rapport('--repo', str(self.repo), '--sha', self.sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'absent', data)
        self.assertIn('non installé', data['detail'])
        self.assertEqual({fiche['verdict'] for fiche in data['fichiers'].values()},
                         {'manquant'})
        # Adaptateur jamais installe : aucun lot ne peut etre declare inactif
        # par cette comparaison (le staging ne demande rien).
        self.assertEqual(data['lots'], [])
        self.assertTrue(data['lots_complets'])

    def test_source_disparue_laisse_la_copie_obsolete(self):
        """Un nom installe sans source dans la cible : la fiche le dit, sans
        demande root (le staging ne peut pas retirer la copie)."""
        self.installer()
        (self.repo / 'deploy/vm-adapter/remote/vm-remote.py').unlink()
        self.git('add', '-A')
        self.git('-c', 'user.email=t@invalid', '-c', 'user.name=t',
                 'commit', '-qm', 'retrait')
        sha = self.git('rev-parse', 'HEAD').stdout.strip()
        p, data = self.rapport('--repo', str(self.repo), '--sha', sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 0, p.stderr)
        fiche = data['fichiers'][str(self.adapter / 'remote/vm-remote.py')]
        self.assertEqual(fiche['verdict'], 'obsolete')
        self.assertIsNone(fiche['attendu'])
        self.assertEqual(data['verdict'], 'ok')
        self.assertIn('sans source', data['detail'])
        # Source et copie disparues : rien a retirer, rien a demander.
        (self.adapter / 'remote/vm-remote.py').unlink()
        p, data = self.rapport('--repo', str(self.repo), '--sha', sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(data['verdict'], 'ok')
        self.assertEqual(data['detail'], '')
        self.assertEqual(
            data['fichiers'][str(self.adapter / 'remote/vm-remote.py')]['verdict'],
            'obsolete')

    def test_lecture_distante_et_entree_standard(self):
        self.installer()
        lignes = []
        for motif, _ in self.mod.controles(str(self.adapter)):
            for chemin in sorted(glob.glob(motif)) or [motif]:
                lignes.append('%s  %s\n' % (
                    hashlib.sha256(Path(chemin).read_bytes()).hexdigest(),
                    chemin))
        sortie = ''.join(lignes)
        fichier = self.root / 'lecture.txt'
        fichier.write_text(sortie)
        for args, entree in ((['--lecture', str(fichier)], None),
                             (['--lecture', '-'], sortie)):
            with self.subTest(args=args):
                p, data = self.rapport(
                    '--repo', str(self.repo), '--sha', self.sha,
                    '--hote', 'ameesh-agents-2', '--adapter', str(self.adapter),
                    *args, entree=entree)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(data['verdict'], 'ok', data)

    def test_lecture_illisible_non_concluant(self):
        p, data = self.rapport('--repo', str(self.repo), '--sha', self.sha,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter),
                               '--lecture', str(self.root / 'absente.txt'))
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(data['verdict'], 'non-concluant', data)
        self.assertIn('lecture', data['detail'])

    # --- refus d'usage ------------------------------------------------------

    def test_sha_incomplet_ou_absent_refuse(self):
        for sha in ('abc', 'z' * 40):
            with self.subTest(sha=sha):
                p = self.lancer('--repo', str(self.repo), '--sha', sha,
                                '--hote', 'h', '--local')
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn('commit complet', p.stderr)
        p = self.lancer('--repo', str(self.repo), '--sha', '',
                        '--hote', 'h', '--local')
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn('--sha requis', p.stderr)

    def test_local_et_lecture_exclusifs(self):
        p = self.lancer('--repo', str(self.repo), '--sha', self.sha,
                        '--hote', 'h', '--local', '--lecture', '-')
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn('choisir', p.stderr)

    def test_sha_du_repo_inconnu_non_concluant(self):
        self.installer()
        inconnu = 'f' * 40
        p, data = self.rapport('--repo', str(self.repo), '--sha', inconnu,
                               '--hote', 'ameesh-agents-1',
                               '--adapter', str(self.adapter), '--local')
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertEqual(data['verdict'], 'non-concluant', data)
        self.assertIn('comparaison non concluante', data['detail'])


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11363: plafond journald des hôtes d'agents, sans toucher la machine réelle.

Le helper est exécuté sur une racine temporaire ; les commandes systemd sont
simulées et seules les propriétés root sont remplacées (comme pour R3).
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'deploy/mise-a-jour/journald-hote.py'
SPEC = importlib.util.spec_from_file_location('journald_hote', HELPER)
journald = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(journald)


class JournaldHoteTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'root'
        (self.root / 'etc/systemd').mkdir(parents=True)
        self.dossier = self.root / 'etc/systemd/journald.conf.d'
        self.cible = self.dossier / 'ameesh-journald.conf'
        patch = mock.patch.object(journald, 'trusted', mock.Mock())
        patch.start()
        self.addCleanup(patch.stop)
        self.cat_config = b'[Journal]\nStorage=persistent\nSystemMaxUse=1G\n'
        self.run = mock.Mock(side_effect=self.commande)
        patch = mock.patch.object(journald, 'run', self.run)
        patch.start()
        self.addCleanup(patch.stop)

    def commande(self, argv, **kwargs):
        if argv[:2] == ['/usr/bin/systemd-analyze', 'cat-config']:
            return self.cat_config
        return b''

    def commandes(self):
        return [call.args[0] for call in self.run.call_args_list]

    def ecrire_autre(self):
        self.dossier.mkdir(mode=0o755)
        autre = self.dossier / 'ameesh-vm-adapter.conf'
        autre.write_bytes(b'[Journal]\nSystemMaxUse=500M\n')
        autre.chmod(0o644)
        return autre

    def test_installe_le_dropin_et_applique_le_plafond(self):
        self.assertEqual(journald.installer(self.root), 'installe')
        self.assertEqual(self.cible.read_bytes(), journald.CONTENU)
        self.assertIn(b'[Journal]\n', journald.CONTENU)
        self.assertIn(b'Storage=persistent\n', journald.CONTENU)
        self.assertIn(b'SystemMaxUse=1G\n', journald.CONTENU)
        self.assertEqual(stat.S_IMODE(self.cible.stat().st_mode), 0o644)
        self.assertEqual(self.commandes(), [
            ['/usr/bin/systemd-analyze', 'cat-config',
             'systemd/journald.conf'],
            ['/usr/bin/systemctl', 'restart', 'systemd-journald.service'],
            ['/usr/bin/journalctl', '--flush'],
            ['/usr/bin/journalctl', '--vacuum-size=1G'],
        ])

    def test_dropin_identique_ne_redemarre_pas_journald(self):
        journald.installer(self.root)
        inode = self.cible.stat().st_ino
        self.run.reset_mock()
        self.assertEqual(journald.installer(self.root), 'deja-conforme')
        self.assertEqual(self.cible.stat().st_ino, inode)
        commandes = self.commandes()
        self.assertEqual(commandes, [
            ['/usr/bin/systemd-analyze', 'cat-config',
             'systemd/journald.conf'],
            ['/usr/bin/journalctl', '--flush'],
            ['/usr/bin/journalctl', '--vacuum-size=1G'],
        ])
        self.assertFalse([cmd for cmd in commandes if 'restart' in cmd])

    def test_remplace_ancien_dropin_sans_toucher_les_autres(self):
        autre = self.ecrire_autre()
        autre_avant = autre.read_bytes()
        self.cible.write_bytes(b'[Journal]\nSystemMaxUse=128M\n')
        self.cible.chmod(0o600)
        journald.installer(self.root)
        self.assertEqual(self.cible.read_bytes(), journald.CONTENU)
        self.assertEqual(stat.S_IMODE(self.cible.stat().st_mode), 0o644)
        self.assertEqual(autre.read_bytes(), autre_avant)
        self.assertEqual(stat.S_IMODE(autre.stat().st_mode), 0o644)
        self.assertIn(['/usr/bin/systemctl', 'restart',
                       'systemd-journald.service'], self.commandes())

    def test_refuse_un_dropin_lien_symbolique_sans_toucher_la_cible(self):
        self.dossier.mkdir(mode=0o755)
        dehors = Path(self.temp.name) / 'dehors'
        dehors.write_bytes(b'keep\n')
        self.cible.symlink_to(dehors)
        with self.assertRaises(journald.Refus):
            journald.installer(self.root)
        self.assertEqual(dehors.read_bytes(), b'keep\n')
        self.run.assert_not_called()

    def test_validation_en_echec_restaure_les_octets_precedents(self):
        self.ecrire_autre()
        ancien = b'[Journal]\nSystemMaxUse=256M\n'
        self.cible.write_bytes(ancien)
        self.cible.chmod(0o644)

        def echec(argv, **kwargs):
            if argv[:2] == ['/usr/bin/systemd-analyze', 'cat-config']:
                raise journald.Refus('configuration invalide')
            return b''

        self.run.side_effect = echec
        with self.assertRaises(journald.Refus):
            journald.installer(self.root)
        self.assertEqual(self.cible.read_bytes(), ancien)
        self.assertEqual(stat.S_IMODE(self.cible.stat().st_mode), 0o644)
        self.assertFalse([cmd for cmd in self.commandes()
                          if 'systemctl' in cmd or 'journalctl' in cmd])

    def test_redemarrage_en_echec_restaure_ou_retire_le_dropin(self):
        ancien = b'[Journal]\nSystemMaxUse=256M\n'
        self.dossier.mkdir(mode=0o755)
        self.cible.write_bytes(ancien)

        def echec(argv, **kwargs):
            if argv[:2] == ['/usr/bin/systemctl', 'restart']:
                raise journald.Refus('redemarrage refuse')
            return self.commande(argv, **kwargs)

        self.run.side_effect = echec
        with self.assertRaises(journald.Refus):
            journald.installer(self.root)
        self.assertEqual(self.cible.read_bytes(), ancien)
        self.assertFalse([cmd for cmd in self.commandes()
                          if 'journalctl' in cmd])
        # Sans ancien dropin, le nouveau fichier est retire.
        self.cible.unlink()
        with self.assertRaises(journald.Refus):
            journald.installer(self.root)
        self.assertFalse(os.path.lexists(self.cible))

    def test_refuse_un_dropin_tardif_non_conforme_sans_redemarrer(self):
        for conflit in (
                b'[Journal]\nStorage=persistent\nSystemMaxUse=2G\n',
                b'[Journal]\nStorage=volatile\nSystemMaxUse=1G\n',
                b'[Journal]\nStorage=persistent\nSystemMaxUse=\n'):
            with self.subTest(conflit=conflit):
                self.run.reset_mock()
                self.cat_config = (
                    b'[Journal]\nStorage=persistent\nSystemMaxUse=1G\n'
                    + conflit)
                with self.assertRaises(journald.Refus):
                    journald.installer(self.root)
                self.assertFalse(os.path.lexists(self.cible))
                self.assertEqual(self.commandes(), [[
                    '/usr/bin/systemd-analyze', 'cat-config',
                    'systemd/journald.conf']])

    def test_accepte_un_dropin_plus_strict_comme_sur_ag3(self):
        self.cat_config = (
            b'# /etc/systemd/journald.conf.d/ameesh-journald.conf\n'
            b'[Journal]\nStorage=persistent\nSystemMaxUse=1G\n'
            b'# /etc/systemd/journald.conf.d/ameesh-vm-adapter.conf\n'
            b'[Journal]\nStorage=persistent\nSystemMaxUse=128M\n')
        self.assertEqual(journald.installer(self.root), 'installe')
        self.assertEqual(self.cible.read_bytes(), journald.CONTENU)

    def test_main_refuse_hors_root_ou_avec_argument(self):
        with mock.patch.object(journald, 'installer') as installer:
            with mock.patch.object(journald, 'sys') as sys_mod:
                sys_mod.argv = ['journald-hote.py', '--force']
                self.assertEqual(journald.main(), 1)
            installer.assert_not_called()
        with mock.patch.object(journald.os, 'getuid', return_value=1), \
                mock.patch.object(journald.os, 'geteuid', return_value=1):
            with mock.patch.object(journald, 'sys') as sys_mod:
                sys_mod.argv = ['journald-hote.py']
                self.assertEqual(journald.main(), 1)


if __name__ == '__main__':
    unittest.main()

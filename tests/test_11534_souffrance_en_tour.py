# SPDX-License-Identifier: AGPL-3.0-only
"""#11534 : le courrier d'un agent en tour, ou qui enchaine ses tours, n'est
pas une souffrance de la chaine de remise.

Staging 2.58.2 revenu en arriere sur ameesh-agents-3 le 30/12 : deux courriers
vers claude2 (1469 s, 1054 s) comptes KO alors que claude2 etait en tour et que
la sonde de remplacement etait concluante (recidive de #7976). Temoin negatif :
ce cas sort sans KO, nomme dans `souffrance_en_tour`. Temoin positif : un
destinataire libre qui n'enchaine pas, ou dont le runner est mort, reste KO.
"""
import importlib.util
import io
import json
import pathlib
import unittest
from contextlib import redirect_stdout
from unittest import mock

DEPLOY = pathlib.Path(__file__).resolve().parents[1] / 'deploy' / 'mise-a-jour'

NOW = 10000.0
BAIL = {'lease_owner': 'r', 'lease_expires_ts': NOW + 600}
CONSTATS = [{'destinataire': 'claude2', 'message': 273525, 'age_s': 1469.0},
            {'destinataire': 'claude2', 'message': 273539, 'age_s': 1054.0}]
NON_LUS = [{'id': 273525, 'created_ts': NOW - 1469},
           {'id': 273539, 'created_ts': NOW - 1054}]


class SouffranceEnTourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            'sante_courrier_11534', DEPLOY / 'sante-courrier.py')
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def confirmer(self, row, non_lus=NON_LUS):
        with mock.patch.object(self.mod.registry, 'get', return_value=row), \
             mock.patch.object(self.mod.mail, 'unread_active',
                               return_value=non_lus):
            return self.mod.confirmer_souffrance(object(), CONSTATS, NOW)

    def test_destinataire_en_tour_ecarte(self):
        gardes, ecartes = self.confirmer(dict(BAIL, name='claude2',
                                              status='running'))
        self.assertEqual(gardes, [])
        self.assertEqual([c['message'] for c in ecartes], [273525, 273539])
        self.assertEqual(ecartes[0]['motif'], 'destinataire en tour')

    def test_tours_enchaines_ecartes(self):
        """idle entre deux tours : le dernier vient de finir."""
        gardes, ecartes = self.confirmer(dict(BAIL, name='claude2',
                                              status='idle',
                                              last_turn_ts=NOW - 8))
        self.assertEqual(gardes, [])
        self.assertIn('tours enchaines', ecartes[0]['motif'])

    def test_message_pris_depuis_ecarte(self):
        gardes, ecartes = self.confirmer(
            dict(BAIL, name='claude2', status='idle', last_turn_ts=NOW - 5000),
            non_lus=NON_LUS[1:])
        self.assertEqual([c['message'] for c in gardes], [273539])
        self.assertEqual(ecartes[0]['motif'], 'remis depuis le releve')

    def test_libre_sans_enchainement_reste_ko(self):
        """temoin positif : le runner n'a pas pris le courrier au tour libre."""
        gardes, ecartes = self.confirmer(dict(BAIL, name='claude2',
                                              status='idle',
                                              last_turn_ts=NOW - 5000))
        self.assertEqual(gardes, CONSTATS)
        self.assertEqual(ecartes, [])

    def test_runner_mort_reste_ko(self):
        """temoin positif : bail perdu, un dernier tour recent n'excuse rien."""
        gardes, _ = self.confirmer({'name': 'claude2', 'status': 'running',
                                    'last_turn_ts': NOW - 8,
                                    'lease_owner': 'r',
                                    'lease_expires_ts': NOW - 1})
        self.assertEqual(gardes, CONSTATS)

    def test_sans_constat_aucune_lecture(self):
        with mock.patch.object(self.mod.registry, 'get') as get:
            self.assertEqual(self.mod.confirmer_souffrance(object(), [], NOW),
                             ([], []))
        get.assert_not_called()

    def main_avec(self, row):
        sortie = io.StringIO()
        with mock.patch.object(self.mod.db_mod, 'connect',
                               return_value=mock.MagicMock()), \
             mock.patch.object(self.mod.config, 'load', return_value={}), \
             mock.patch.object(self.mod.registry, 'overview',
                               return_value=[row]), \
             mock.patch.object(self.mod.registry, 'get', return_value=row), \
             mock.patch.object(self.mod, 'stuck', return_value=list(CONSTATS)), \
             mock.patch.object(self.mod, 'sans_executeur', return_value=[]), \
             mock.patch.object(self.mod, 'hote_ferme', return_value=None), \
             mock.patch.object(self.mod, 'dead_letters', return_value=[]), \
             mock.patch.object(self.mod, 'canal_humain', return_value=[]), \
             mock.patch.object(self.mod.mail, 'unread_active',
                               return_value=NON_LUS), \
             mock.patch.object(self.mod.time, 'time', return_value=NOW), \
             redirect_stdout(sortie):
            self.mod.main(['--hote', 'ameesh-agents-3', '--sonde', 'jamais',
                           '--json'])
        return json.loads(sortie.getvalue())

    def test_main_cas_du_30_12_sans_ko(self):
        """temoin negatif : cible en tour, la souffrance n'est pas un KO."""
        rapport = self.main_avec(dict(BAIL, name='claude2', host='ameesh-agents-3',
                                      mode='execute', status='running'))
        self.assertNotEqual(rapport['verdict'], 'ko', rapport)
        self.assertEqual(rapport['souffrance'], [])
        self.assertEqual(len(rapport['souffrance_en_tour']), 2)

    def test_main_destinataire_libre_reste_ko(self):
        rapport = self.main_avec(dict(BAIL, name='claude2', host='ameesh-agents-3',
                                      mode='execute', status='idle',
                                      last_turn_ts=NOW - 5000))
        self.assertEqual(rapport['verdict'], 'ko', rapport)
        self.assertEqual(len(rapport['souffrance']), 2)
        self.assertEqual(rapport['souffrance_en_tour'], [])


if __name__ == '__main__':
    unittest.main()

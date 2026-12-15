# SPDX-License-Identifier: AGPL-3.0-only
"""#10630 : sonde d'un hôte burst en « returning » aux prises fermées.

Le staging 53312fef1 (15/12 20:44Z) a échoué sur AG1 : l'hôte était en
« returning », prises fermées (rattrapage en cours). La sonde a été déposée à
une persona menée et libre, le runner n'a pas pu ouvrir de tour, le tour est
resté « non remis » et la sonde concluante a rendu `ko`, ce qui a fait revenir
le staging en arrière. En « draining », le même hôte était traité « sans
objet ».

Un hôte prouvé fermé (`draining`/`returning`, prises fermées, ou fermeture de
release) ne peut ouvrir aucun tour avant son retour : une sonde auto, nommée
ou forcée réellement tentée mais jamais remise est un état attendu
(`sans-objet`, code 4), pas un échec. Un vrai négatif reste `ko` : prises
ouvertes et tour non remis, ou tour en échec après remise. Une remise partie
sans réponse reste `non-concluant`, un envoi refusé aussi, et une sonde
nommée sans cible menée garde `sans-sonde`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from . import support  # isole l'environnement agents de l'hôte


def _closed(mode='returning'):
    return dict(host='vm', mode=mode, claims_open=False, generation=25)


def _open():
    return dict(host='vm', mode='available', claims_open=True)


def _rows(*, driven=True):
    row = dict(name='mty-amh-impl-02', host='vm', mode='execute',
               status='idle', retired_ts=None, lease_owner=None,
               lease_expires_ts=None)
    if driven:
        row.update(lease_owner='runner@vm', lease_expires_ts=2000.0)
    return [row]


def _undelivered(tour='non remis', **over):
    report = dict(message=9, destinataire='mty-amh-impl-02', delai_s=None,
                  remise_s=None, concluant=True, tour=tour,
                  statut_cible='idle', hote_destinataire='vm')
    report.update(over)
    return report


class SondeReturningTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = (Path(__file__).resolve().parents[1]
                / 'deploy/mise-a-jour/sante-courrier.py')
        spec = importlib.util.spec_from_file_location(
            'sante_courrier_10630', path)
        cls.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.health)

    def run_main(self, control_row, *, rows=None, unread=None, probe=None,
                 extra=None, gate=None):
        h = self.health
        output = io.StringIO()
        rows = rows if rows is not None else _rows()
        unread_effect = (unread if callable(unread)
                         else (lambda _db, _name: unread or []))
        store = SimpleNamespace(
            host_lifecycle=SimpleNamespace(get=lambda _host: control_row),
            hosts=SimpleNamespace(
                current=lambda _host: [gate] if gate else []))
        # `side_effect=None` ferait un Mock appelable (donc une « remise »
        # truthy) : sans sonde simulée, le probe rend explicitement None.
        sonde_patch = (mock.patch.object(h, 'probe', side_effect=probe)
                       if probe is not None
                       else mock.patch.object(h, 'probe', return_value=None))
        with mock.patch.object(h.config, 'load', return_value=object()), \
             mock.patch.object(h.db_mod, 'connect',
                               return_value=mock.Mock()), \
             mock.patch.object(h.storage, 'of', return_value=store), \
             mock.patch.object(h.registry, 'overview', return_value=rows), \
             mock.patch.object(h.registry, 'get',
                               side_effect=lambda _db, name:
                               next(r for r in rows if r['name'] == name)), \
             mock.patch.object(h.mail, 'unread_active',
                               side_effect=unread_effect), \
             mock.patch.object(h.mail, 'maybe_redelivered', return_value=False), \
             mock.patch.object(h, 'dead_letters', return_value=[]), \
             mock.patch.object(h, 'canal_humain', return_value=[]), \
             sonde_patch, \
             mock.patch.object(h.time, 'time', return_value=1000.0), \
             contextlib.redirect_stdout(output):
            code = h.main(['--hote', 'vm', '--json', '--souffrance', '10',
                           '--attente', '0'] + list(extra or []))
        return code, json.loads(output.getvalue())

    def test_sonde_non_remise_sur_hote_returning_est_sans_objet(self):
        # Témoin #10630 : la persona menée et libre est sondée, mais l'hôte
        # returning aux prises fermées n'ouvre aucun tour ; « non remis »
        # n'est pas un échec de la chaîne. Verdict attendu : sans-objet.
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered())
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertIn('returning', report['sans_objet']['raison'])
        self.assertIn('prises fermees', report['sans_objet']['raison'])
        self.assertEqual(report['ferme']['mode'], 'returning')
        self.assertEqual(report['sans_executeur'], [])

    def test_sonde_non_remise_avec_courrier_en_attente_reste_sans_objet(self):
        rows = _rows(driven=True) + [
            dict(name='claude2', host='vm', mode='execute', status='idle',
                 retired_ts=None, lease_owner=None, lease_expires_ts=None)]
        messages = [{'id': 1, 'created_ts': 1}]
        code, report = self.run_main(
            _closed('returning'), rows=rows,
            unread=lambda _db, name: messages if name == 'claude2' else [],
            probe=lambda *_a, **_k: _undelivered())
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual([c['destinataire']
                          for c in report['sans_executeur_vidange']],
                         ['claude2'])
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')

    def test_sonde_nommee_non_remise_sur_hote_returning_est_sans_objet(self):
        # Une cible nommée réellement sondée mais jamais remise à cause des
        # prises fermées est le même état attendu, jamais un KO.
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered(),
            extra=['--sonde', 'mty-amh-impl-02'])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')

    def test_vrai_echec_prises_ouvertes_reste_ko(self):
        # Non-régression : sur un hôte ouvert, un tour non remis reste ko.
        code, report = self.run_main(
            _open(), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered())
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)
        self.assertIsNone(report['sans_objet'])

    def test_echec_de_tour_sur_hote_returning_reste_ko(self):
        # Une remise partie dont le tour échoue est un vrai négatif, même
        # sur un hôte returning : elle reste ko.
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered(
                tour='tour en echec : boom', remise_s=0.2))
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)
        self.assertIsNone(report['sans_objet'])

    def test_remise_sans_reponse_sur_hote_returning_reste_non_concluante(self):
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered(
                remise_s=0.2, concluant=False,
                tour="remis, sans reponse de l'outil"))
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertIsNone(report['sans_objet'])

    def test_envoi_refuse_sur_hote_returning_reste_non_concluant(self):
        # Un envoi refusé (cible retirée) a touché la chaîne : non-concluant.
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=True), unread=[],
            probe=lambda *_a, **_k: _undelivered(
                message=None, concluant=False,
                tour="cible retiree avant l'envoi"))
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertIsNone(report['sans_objet'])

    def test_sonde_nommee_sans_bail_sur_hote_ferme_garde_sans_sonde(self):
        # #9946 : une cible nommée sans bail vivant n'est jamais attendue ;
        # l'opérateur garde sa classification sans-sonde, sans motif.
        code, report = self.run_main(
            _closed('returning'), rows=_rows(driven=False), unread=[],
            extra=['--sonde', 'mty-amh-impl-02'])
        self.assertEqual(report['verdict'], 'sans-sonde')
        self.assertEqual(code, 0)
        self.assertIsNone(report['sans_objet'])


if __name__ == '__main__':
    unittest.main()

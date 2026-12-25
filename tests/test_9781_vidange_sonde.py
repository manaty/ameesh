# SPDX-License-Identifier: AGPL-3.0-only
"""#9781 : hôte en vidange aux prises fermées — courrier actif et sonde.

Deux défauts distincts, constatés sur AG3 le 04/12 :

* le courrier actif de claude2 (2 messages, aucun bail) ne réveillait pas
  l'hôte : claude2 est admis sur AG1 (ouverte en plus d'AG3), et
  `return_targets` laissait tout agent admis ailleurs au chemin de relève,
  même sans bail — donc sans aucun exécuteur nulle part ;
* `sante-courrier.py` comptait ce même courrier en `sans_executeur` (KO) alors
  que l'hôte était en vidange, prises fermées : aucun runner ne peut le servir
  avant le retour. Le staging 1.87.0 est revenu en arrière sur ce faux KO.

#9946 : quand aucune remise n'est possible pour un motif attendu — hôte prouvé
en drainage, ou aucune persona menée — la sonde rend désormais `sans-objet`
(code 4) avec son motif (`hote-en-drainage`, `sans-persona-menee`), au lieu
d'un `non-concluant` à répéter à chaque staging. Les cas ci-dessous gardent
leur preuve : une remise réelle reste `ok`, un courrier bloqué reste `ko`.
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
from ameesh import host_release, vm_adapter as vm


AG3 = 'ameesh-agents-3'
AG1 = 'ameesh-agents-1'
TARGET = dict(timezone="Europe/Paris", release_windows=["11:00", "23:00"])


def control(**over):
    row = dict(host=AG3, mode='draining', automatic=True, actor='vm-adapter',
               return_ts=None, claims_open=False)
    row.update(over)
    return row


def agent(**over):
    row = dict(name='claude2', host=AG3, admitted_hosts=[AG3, AG1],
               releve='hote', mode='execute', status='idle',
               actionable_lots=0, unread=0, urgent_unread=0,
               lease_live=False, has_pending_prompt=False,
               restart_requested_ts=None)
    row.update(over)
    return row


def controls():
    return {AG3: control(), AG1: dict(host=AG1, mode='available')}


def targets(row, ctrl=None):
    ctrl = ctrl or controls()[AG3]
    return host_release.return_targets(
        ctrl, [row], dict(controls(), **{AG3: ctrl}),
        known_hosts={AG3, AG1}, holds={}, due={})


def wake(row):
    return vm.wake_due(AG3, controls()[AG3], [row], [], controls(), {},
                       now=1000.0, horizon=900.0, target=TARGET, due={})


class ReturnTargetsMailElsewhereTest(unittest.TestCase):
    def test_active_mail_without_a_lease_wakes_the_drained_host(self):
        # #9781 : AG1 est ouverte et admet claude2, mais ne la sert pas
        # (aucun bail) ; le courrier n'a donc aucun exécuteur.
        row = agent(unread=2)
        self.assertEqual(targets(row), ['claude2'])
        self.assertTrue(wake(row))

    def test_a_live_lease_keeps_the_handoff_reading(self):
        # Un tour est déjà ouvert : il lira le courrier, ne réveille pas.
        row = agent(unread=2, lease_live=True, lease_owner='runner@ameesh-agents-3')
        self.assertEqual(targets(row), [])
        self.assertFalse(wake(row))

    def test_a_lot_still_leaves_the_agent_to_the_other_open_host(self):
        # Le lot peut être travaillé sur AG1 : la relève reste la voie.
        row = agent(actionable_lots=1)
        self.assertEqual(targets(row), [])
        self.assertFalse(wake(row))

    def test_pending_prompt_and_restart_also_wake_without_a_lease(self):
        for over in (dict(has_pending_prompt=True),
                     dict(restart_requested_ts=900.0)):
            with self.subTest(**over):
                self.assertEqual(targets(agent(**over)), ['claude2'])

    def test_dated_manual_drain_keeps_ordinary_mail_waiting(self):
        # #8129 unchanged: a dated manual drain only wakes on urgent mail.
        row = agent(unread=2)
        self.assertEqual(targets(row, control(automatic=False,
                                              return_ts=2000.0)), [])
        self.assertEqual(targets(agent(unread=2, urgent_unread=1),
                                 control(automatic=False, return_ts=2000.0)),
                         ['claude2'])

    def test_agent_admitted_only_here_is_unchanged(self):
        row = agent(unread=1, admitted_hosts=[AG3])
        self.assertEqual(targets(row), ['claude2'])


def _closed(mode='draining'):
    return dict(host='vm', mode=mode, claims_open=False, generation=4)


class MailHealthClosedHostTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = (Path(__file__).resolve().parents[1]
                / 'deploy/mise-a-jour/sante-courrier.py')
        spec = importlib.util.spec_from_file_location('sante_courrier_9781', path)
        cls.health = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.health)

    def rows(self, *, driven=False):
        row = dict(name='claude2', host='vm', mode='execute', status='idle',
                   retired_ts=None, lease_owner=None, lease_expires_ts=None)
        if driven:
            row.update(lease_owner='runner@vm', lease_expires_ts=2000.0)
        return [row]

    def run_main(self, control_row, *, rows=None, unread=None, probe=None,
                 extra=None, gate=None):
        h = self.health
        output = io.StringIO()
        rows = rows if rows is not None else self.rows()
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

    def test_closed_drain_is_sans_objet_not_a_repeated_non_conclusive(self):
        # Le cas AG3 : 2 messages actifs, aucun bail, hôte en vidange.
        # #9946 : aucune remise n'est possible avant le retour, donc l'état
        # attendu est nommé `sans-objet` (code 4), jamais reporté sans fin.
        code, report = self.run_main(
            _closed(), unread=[{'id': 1, 'created_ts': 1},
                               {'id': 2, 'created_ts': 2}])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertIn('prises fermees', report['sans_objet']['raison'])
        self.assertIn('prises fermees', report['pourquoi'])
        self.assertEqual(report['sans_executeur'], [])
        self.assertEqual([c['destinataire']
                          for c in report['sans_executeur_vidange']],
                         ['claude2'])
        self.assertEqual(report['ferme']['mode'], 'draining')

    def test_closed_return_is_also_sans_objet(self):
        code, report = self.run_main(
            _closed('returning'), unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertEqual(report['ferme']['mode'], 'returning')

    def test_closed_host_without_any_mail_is_also_sans_objet(self):
        # L'hôte fermé n'a aucune remise possible avant son retour : le motif
        # est le drainage, même sans courrier en attente à nommer.
        code, report = self.run_main(_closed(), unread=[])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertEqual(report['sans_executeur_vidange'], [])

    def test_open_host_without_any_driven_persona_is_sans_objet(self):
        # Aucun bail vivant : personne ne peut recevoir la sonde, et il n'y a
        # aucun non-concluant à répéter à chaque staging (#9946).
        code, report = self.run_main(
            dict(host='vm', mode='available', claims_open=True), unread=[])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'sans-persona-menee')
        self.assertIn('sans persona menee', report['sans_objet']['raison'])

    def test_a_forced_or_named_probe_keeps_the_operator_classification(self):
        # La classification d'une sonde nommée ou désactivée reste celle de
        # l'opérateur : le motif attendu ne l'écrase pas. La cible nommée
        # sans bail vivant n'est jamais attendue (#4126) : `sans-sonde`.
        for sonde in ('jamais', 'claude2'):
            with self.subTest(sonde=sonde):
                code, report = self.run_main(
                    _closed(), unread=[], extra=['--sonde', sonde])
                self.assertEqual(report['verdict'], 'sans-sonde')
                # `sans-sonde` sort en 0 (le rapport JSON porte le verdict) :
                # `actif.py` le lit comme non concluant, jamais comme prouvé.
                self.assertEqual(code, 0)
                self.assertIsNone(report['sans_objet'])

    def test_a_delivered_probe_without_answer_stays_non_conclusive(self):
        # Une remise réelle a eu lieu : la chaîne a été touchée, ce n'est plus
        # un état sans objet même sans fin de tour.
        rows = self.rows(driven=True)
        code, report = self.run_main(
            dict(host='vm', mode='available', claims_open=True), rows=rows,
            unread=[],
            probe=lambda *_a, **_k: dict(
                message=9, destinataire='claude2', delai_s=None,
                concluant=False, tour='mail', hote_destinataire='vm'))
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertIsNone(report['sans_objet'])

    def test_server_cross_probe_is_never_sans_objet(self):
        # Le serveur sans exécutant n'a aucune persona locale par
        # construction : sa sonde croisée sans cible reste `sans-sonde`, jamais
        # un motif « sans persona menée » (#9946, garde #1323).
        code, report = self.run_main(
            dict(host='vm', mode='serveur', claims_open=True), rows=[],
            unread=[], extra=['--serveur'])
        self.assertEqual(report['verdict'], 'sans-sonde')
        self.assertEqual(code, 0)
        self.assertIsNone(report['sans_objet'])

    def test_closed_host_keeps_the_agent_reason(self):
        # L'hote ferme explique l'attente, il n'efface pas le motif de l'agent.
        blocked = dict(name='claude2', host='vm', mode='execute',
                       status='blocked', retired_ts=None, lease_owner=None,
                       lease_expires_ts=None, last_error='quota epuise')
        code, report = self.run_main(
            _closed(), rows=[blocked], unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertEqual(report['sans_executeur_vidange'][0]['motif_agent'],
                         'bloqué : quota epuise')

    def test_open_host_keeps_the_strict_ko(self):
        code, report = self.run_main(
            dict(host='vm', mode='available', claims_open=True),
            unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)
        self.assertEqual(report['sans_executeur_vidange'], [])
        self.assertEqual([c['destinataire'] for c in report['sans_executeur']],
                         ['claude2'])

    def test_claims_open_drain_is_not_an_excuse(self):
        code, report = self.run_main(
            dict(host='vm', mode='draining', claims_open=True),
            unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)

    def test_live_lease_mail_on_a_closed_host_waits_for_the_return(self):
        # #11138 : prises fermées, `begin_turn` refuse tout tour hors sonde de
        # retour (#7799, #8552) : un bail vivant ne lit pas le courrier
        # ordinaire. Son courrier attend le retour : nommé en vidange, jamais
        # un KO (staging 2.48.0 revenu en arrière sur AG1 le 25/12).
        code, report = self.run_main(
            _closed(), rows=self.rows(driven=True),
            unread=[{'id': 1, 'created_ts': 1}],
            probe=lambda *_a, **_k: dict(
                message=0, destinataire='claude2', delai_s=None,
                concluant=False, tour='mail', hote_destinataire='vm'))
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertEqual(report['souffrance'], [])
        vidange = report['sans_executeur_vidange']
        self.assertEqual([c['destinataire'] for c in vidange], ['claude2'])
        self.assertIn('prises fermees', vidange[0]['motif'])
        self.assertIn('bail vivant', vidange[0]['motif_agent'])

    def test_live_lease_returning_probe_never_delivered_is_sans_objet(self):
        # #11138, le cas AG1 : `returning`, bail vivant, courrier ancien, sonde
        # envoyée mais jamais remise (prises fermées) : état attendu.
        code, report = self.run_main(
            _closed('returning'), rows=self.rows(driven=True),
            unread=[{'id': 1, 'created_ts': 1}],
            probe=lambda *_a, **_k: dict(
                message=7, destinataire='claude2', delai_s=None,
                remise_s=None, concluant=True, tour='non remis',
                hote_destinataire='vm'))
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['souffrance'], [])

    def test_live_lease_stuck_mail_on_an_open_host_stays_ko(self):
        # Prises ouvertes : le bail vivant peut lire, le courrier bloqué reste
        # une panne de remise.
        code, report = self.run_main(
            dict(host='vm', mode='available', claims_open=True),
            rows=self.rows(driven=True),
            unread=[{'id': 1, 'created_ts': 1}],
            probe=lambda *_a, **_k: dict(
                message=0, destinataire='claude2', delai_s=None,
                concluant=False, tour='mail', hote_destinataire='vm'))
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)
        self.assertEqual([c['destinataire'] for c in report['souffrance']],
                         ['claude2'])

    def test_a_successful_probe_keeps_the_closed_host_ok(self):
        # La remise réelle est prouvée sur une persona menée : le courrier en
        # attente du retour est une mention, pas un KO.
        rows = [dict(name='probe1', host='vm', mode='execute', status='idle',
                     retired_ts=None, lease_owner='runner@vm',
                     lease_expires_ts=2000.0),
                dict(name='claude2', host='vm', mode='execute', status='idle',
                     retired_ts=None, lease_owner=None, lease_expires_ts=None)]
        messages = [{'id': 1, 'created_ts': 1}]
        code, report = self.run_main(
            _closed(), rows=rows,
            unread=lambda _db, name: messages if name == 'claude2' else [],
            probe=lambda *_a, **_k: dict(
                message=9, destinataire='claude2', delai_s=0.5,
                tour='mail', hote_destinataire='vm'))
        self.assertEqual(report['sonde']['delai_s'], 0.5)
        self.assertEqual([c['destinataire']
                          for c in report['sans_executeur_vidange']],
                         ['claude2'])
        self.assertEqual(report['verdict'], 'ok')
        self.assertEqual(code, 0)

    def test_unreadable_control_is_not_an_excuse(self):
        code, report = self.run_main(
            mock.Mock(), unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'ko')
        self.assertEqual(code, 1)

    def test_release_fence_draining_is_also_sans_objet(self):
        # #9946 : une fermeture de release ferme les prises sans changer le
        # mode de cycle de vie ; le releve courant la porte (`gate_state`).
        code, report = self.run_main(
            dict(host='vm', mode='available', claims_open=True),
            unread=[{'id': 1, 'created_ts': 1}],
            gate={'host': 'vm', 'gate_state': 'draining'})
        self.assertEqual(report['verdict'], 'sans-objet')
        self.assertEqual(code, 4)
        self.assertEqual(report['sans_objet']['motif'], 'hote-en-drainage')
        self.assertIn('fermeture de release',
                      report['sans_objet']['raison'])
        self.assertIn('prises fermees', report['pourquoi'])

    def test_refused_probe_keeps_non_conclusive_even_on_closed_host(self):
        # Un envoi refuse (cible retiree entre la selection et l'envoi) a
        # touche la chaine : ce n'est pas un etat sans objet, même sur un
        # hote ferme (#9946).
        code, report = self.run_main(
            _closed(), rows=self.rows(driven=True), unread=[],
            probe=lambda *_a, **_k: dict(
                message=None, destinataire='claude2', delai_s=None,
                remise_s=None, concluant=False,
                tour='cible retiree avant l\'envoi',
                hote_destinataire='vm'))
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertIsNone(report['sans_objet'])

    def test_hote_ferme_release_fence_draining(self):
        h = self.health
        row = dict(host='vm', mode='available', claims_open=True)
        releves = {'vm': [{'host': 'vm', 'gate_state': 'draining'}]}
        store = SimpleNamespace(
            host_lifecycle=SimpleNamespace(get=lambda _host: row),
            hosts=SimpleNamespace(current=lambda host: releves.get(host, [])))
        with mock.patch.object(h.storage, 'of', return_value=store):
            ferme = h.hote_ferme(mock.Mock(), 'vm')
        self.assertEqual(ferme['mode'], 'draining (fermeture de release)')

    def test_hote_ferme_gate_state_ouvert_ou_illisible_n_est_pas_un_motif(self):
        h = self.health
        row = dict(host='vm', mode='available', claims_open=True)
        for releves, cas in (([{'host': 'vm', 'gate_state': 'available'}], 'ouvert'),
                             ([], 'sans releve'),
                             (RuntimeError('base'), 'illisible')):
            with self.subTest(cas=cas):
                def current(_host, _releves=releves):
                    if isinstance(_releves, Exception):
                        raise _releves
                    return _releves
                store = SimpleNamespace(
                    host_lifecycle=SimpleNamespace(get=lambda _host: row),
                    hosts=SimpleNamespace(current=current))
                with mock.patch.object(h.storage, 'of', return_value=store):
                    self.assertIsNone(h.hote_ferme(mock.Mock(), 'vm'))

    def test_hote_ferme_rejects_unproven_rows(self):
        h = self.health
        for bad in (None, 'vm', dict(host='other', mode='draining',
                                     claims_open=False),
                    dict(host='vm', mode='lost', claims_open=False),
                    dict(host='vm', mode='draining')):
            with self.subTest(bad=bad):
                store = SimpleNamespace(host_lifecycle=SimpleNamespace(
                    get=lambda _host, _bad=bad: _bad))
                with mock.patch.object(h.storage, 'of', return_value=store):
                    self.assertIsNone(h.hote_ferme(mock.Mock(), 'vm'))


if __name__ == '__main__':
    unittest.main()

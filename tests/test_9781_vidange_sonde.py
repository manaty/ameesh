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

    def run_main(self, control_row, *, rows=None, unread=None, probe=None):
        h = self.health
        output = io.StringIO()
        rows = rows if rows is not None else self.rows()
        unread_effect = (unread if callable(unread)
                         else (lambda _db, _name: unread or []))
        store = SimpleNamespace(host_lifecycle=SimpleNamespace(
            get=lambda _host: control_row))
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
             mock.patch.object(h, 'probe', side_effect=probe), \
             mock.patch.object(h.time, 'time', return_value=1000.0), \
             contextlib.redirect_stdout(output):
            code = h.main(['--hote', 'vm', '--json', '--souffrance', '10',
                           '--attente', '0'])
        return code, json.loads(output.getvalue())

    def test_closed_drain_makes_missing_executor_non_conclusive(self):
        # Le cas AG3 : 2 messages actifs, aucun bail, hôte en vidange.
        code, report = self.run_main(
            _closed(), unread=[{'id': 1, 'created_ts': 1},
                               {'id': 2, 'created_ts': 2}])
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertEqual(report['sans_executeur'], [])
        self.assertEqual([c['destinataire']
                          for c in report['sans_executeur_vidange']],
                         ['claude2'])
        self.assertEqual(report['ferme']['mode'], 'draining')
        self.assertIn('prises fermees', report['pourquoi'])

    def test_closed_return_also_makes_it_non_conclusive(self):
        code, report = self.run_main(
            _closed('returning'), unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
        self.assertEqual(report['ferme']['mode'], 'returning')

    def test_closed_host_keeps_the_agent_reason(self):
        # L'hote ferme explique l'attente, il n'efface pas le motif de l'agent.
        blocked = dict(name='claude2', host='vm', mode='execute',
                       status='blocked', retired_ts=None, lease_owner=None,
                       lease_expires_ts=None, last_error='quota epuise')
        code, report = self.run_main(
            _closed(), rows=[blocked], unread=[{'id': 1, 'created_ts': 1}])
        self.assertEqual(report['verdict'], 'non-concluant')
        self.assertEqual(code, 3)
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

    def test_a_real_stuck_mail_still_blocks_on_a_closed_host(self):
        # Un bail vivant peut lire : son courrier en souffrance reste un KO.
        code, report = self.run_main(
            _closed(), rows=self.rows(driven=True),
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

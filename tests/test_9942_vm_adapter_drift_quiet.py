# SPDX-License-Identifier: AGPL-3.0-only
"""#9942 : la dérive de l'adaptateur VM ne réveille que le bureau.

Le rattrapage de l'adaptateur VM est un geste root du bureau : aucun staging ne
le fait (le worker tourne hors des VM d'agents). Les pilotes et l'auditeur
lisent donc la dérive en `info`, sans tour ; la route humaine (le bureau) garde
le réveil. Sans route résolue, le repli est l'ancien comportement : l'alerte
réveille ses destinataires plutôt que de rester muette.
"""
from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import alert_briefs, mail, notify, staging_watch, storage

NOW = 10000
SHA = 'a' * 40


def drift_alert():
    alert, = staging_watch.vm_adapter_findings(
        None, [{'id': 1, 'data': {'sha': SHA}}], 'same', now=NOW)
    return alert


LISTING = [
    dict(name='mesh-design', mode='execute', lease_live=True),
    dict(name='orchestrateur', mode='execute', lease_live=True),
    dict(name='auditeur', mode='execute', lease_live=True),
    dict(name='bureau', mode='externe', status='idle'),
]


class VmAdapterDriftQuietTest(unittest.TestCase):
    def setUp(self):
        self.alert = drift_alert()
        self.by_name = {row['name']: row for row in LISTING}

    def briefs(self, listing=LISTING, **kwargs):
        return alert_briefs.briefs(
            self.alert, listing,
            orchestrator_names=['mesh-design', 'orchestrateur'],
            auditor_names=['auditeur'], avatar_names=['bureau'], **kwargs)

    def test_brief_still_names_pilots_auditor_and_bureau(self):
        self.assertEqual({'mesh-design', 'orchestrateur', 'auditeur',
                          'thread:bureau'}, set(self.briefs()))

    def test_only_the_bureau_keeps_the_wake(self):
        briefs = self.briefs()
        quiet = alert_briefs.quiet_modes(
            self.alert, briefs, self.by_name, avatar_names=['bureau'])
        self.assertEqual({'mesh-design', 'orchestrateur', 'auditeur'},
                         set(quiet))
        for name in quiet:
            self.assertEqual(quiet[name]['payload'],
                             {'info': True, 'urgent': False})
        self.assertIn('bureau', quiet['mesh-design']['reason'])

    def test_a_bureau_in_the_registry_is_not_quiet(self):
        listing = [dict(row) for row in LISTING]
        listing[-1] = dict(name='bureau', mode='execute', lease_live=True)
        by_name = {row['name']: row for row in listing}
        briefs = self.briefs(listing)
        self.assertIn('bureau', briefs)
        quiet = alert_briefs.quiet_modes(
            self.alert, briefs, by_name, avatar_names=['bureau'])
        self.assertNotIn('bureau', quiet)
        self.assertIn('mesh-design', quiet)

    def test_a_configured_desk_keeps_the_wake(self):
        listing = [row for row in LISTING if row['name'] != 'bureau']
        listing.append(dict(name='desk', mode='execute', lease_live=True))
        by_name = {row['name']: row for row in listing}
        briefs = alert_briefs.briefs(
            self.alert, listing,
            orchestrator_names=['mesh-design', 'orchestrateur'],
            auditor_names=['auditeur'], desk_names=['desk'])
        quiet = alert_briefs.quiet_modes(
            self.alert, briefs, by_name, desk_names=['desk'])
        self.assertEqual({'mesh-design', 'orchestrateur', 'auditeur'},
                         set(quiet))

    def test_no_route_keeps_the_previous_wake(self):
        quiet = alert_briefs.quiet_modes(
            self.alert, {'mesh-design': 'texte', 'auditeur': 'texte'},
            self.by_name)
        self.assertEqual({}, quiet)

    def test_info_is_passive(self):
        quiet = alert_briefs.quiet_modes(
            self.alert, {'mesh-design': 'texte'}, self.by_name,
            avatar_names=['bureau'])
        payload = {'alert': 'vm_adapter_drift', 'urgent': False,
                   **quiet['mesh-design']['payload']}
        self.assertEqual('info', mail.passive_reason({'payload': payload}))

    def test_urgent_drift_wakes_everyone(self):
        alert = dict(self.alert, urgent=True)
        self.assertEqual({}, alert_briefs.quiet_modes(
            alert, {'mesh-design': 'texte'}, self.by_name,
            avatar_names=['bureau']))


class VmAdapterDriftNotifierWiringTest(unittest.TestCase):
    """La passe de notification transmet bien la route humaine à `quiet_modes`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = SimpleNamespace(canon=(), state_dir=self.tmp.name)
        self.listing = [dict(name='mesh-design', mode='execute', lease_live=True),
                        dict(name='bureau', mode='externe', status='idle')]
        self.store = mock.Mock()
        self.store.operations.listing.side_effect = lambda: self.listing
        patch = mock.patch.object(storage, 'of', return_value=self.store)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(mail, 'send', return_value=11)
        self.send = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(notify.fil, 'record', return_value='thread-id')
        self.fil = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(
            alert_briefs, 'briefs',
            return_value={'mesh-design': 'VM adapter REPORTE',
                          'thread:bureau': 'VM adapter REPORTE'})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(
            notify.avatars, 'from_canons',
            return_value={'human:smichea': 'bureau'})
        patch.start()
        self.addCleanup(patch.stop)
        self.router = SimpleNamespace(
            resolve=lambda alert, for_avatar=False: ('human:smichea', 'defaut'))
        self.notifier = notify.Notifier(
            self.cfg, notify.parse_config({'default': []}),
            sender=object(), log=lambda text: None)

    def test_pilot_is_quiet_and_the_bureau_thread_is_not(self):
        self.notifier._brief_agents(object(), [drift_alert()], self.router, NOW)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[2], 'mesh-design')
        payload = self.send.call_args.kwargs['payload']
        self.assertEqual('info', mail.passive_reason({'payload': payload}))
        self.fil.assert_called_once()
        self.assertEqual(self.fil.call_args.kwargs['recipients'], ['bureau'])
        self.assertFalse(self.fil.call_args.kwargs['meta'].get('info'))


if __name__ == '__main__':
    unittest.main()

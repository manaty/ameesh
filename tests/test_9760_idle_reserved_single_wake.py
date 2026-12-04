# SPDX-License-Identifier: AGPL-3.0-only
"""#9760 : « host idle reserved » ne réveille qu'un pilote, une fois par épisode.

L'analyse de nuit du 03→04/12 (angle 2, §10) a mesuré 103 corps identiques en
232 copies, surtout « Host ameesh-agents-3 idle with reserved capacity » :
trois destinataires (auditeur, mesh-design, orchestrateur) pour un seul geste
(`ameesh host drain`, tenue ou arrêt de la réserve), trois sessions réveillées
dont deux sans action. Le courrier part maintenant à un seul pilote ; les
autres le lisent en copie `cc`, qui n'ouvre pas de tour (L125). #9694 garde
l'épisode ouvert : une absence courte ne refait pas un second courrier.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import alert_briefs, mail, notify, registry

from .support import PgTestCase

NOW = 10000


class QuietCapacityModesTest(unittest.TestCase):
    """Le mode de chaque destinataire, sans base ni envoi."""

    def test_la_liste_couvre_les_types_de_capacite(self):
        from ameesh import host_capacity_alerts
        self.assertEqual(alert_briefs.CAPACITY_WAKE_TYPES,
                         host_capacity_alerts.TYPES)

    def listing(self):
        return [dict(name=name, team=team, status='idle', lease_live=True,
                     lease_owner='runner-' + name)
                for name, team in (('mesh-design', 'ameesh'),
                                   ('orchestrateur', 'nexlink'),
                                   ('auditeur', 'ameesh'))]

    def test_un_seul_pilote_reveille_les_autres_en_copie(self):
        by_name = {row['name']: row for row in self.listing()}
        for kind in alert_briefs.CAPACITY_WAKE_TYPES:
            with self.subTest(kind=kind):
                alert = dict(type=kind, host='ameesh-agents-3',
                             since=NOW - 1800,
                             orchestrators=['mesh-design', 'orchestrateur'])
                modes = alert_briefs.quiet_modes(
                    alert, ['auditeur', 'mesh-design', 'orchestrateur'], by_name)
                # Le premier pilote vivant est réveillé ; les deux copies
                # n'ouvrent pas de tour et nomment le réveillé.
                self.assertNotIn('mesh-design', modes)
                self.assertEqual(modes['auditeur']['payload'],
                                 {'cc': 'mesh-design'})
                self.assertEqual(modes['orchestrateur']['payload'],
                                 {'cc': 'mesh-design'})
                self.assertIn('mesh-design', modes['auditeur']['reason'])

    def test_un_pilote_en_dormance_laisse_le_pilote_vivant_reveiller(self):
        by_name = {row['name']: row for row in self.listing()}
        # mesh-design n'a pas de bail : il ne lira pas et n'est pas un
        # destinataire à cette passe ; l'autre pilote vivant prend le réveil.
        by_name['mesh-design'] = dict(by_name['mesh-design'], lease_live=False)
        alert = dict(type='host_idle_reserved', host='ameesh-agents-3',
                     orchestrators=['mesh-design', 'orchestrateur'])
        modes = alert_briefs.quiet_modes(
            alert, ['auditeur', 'orchestrateur'], by_name)
        self.assertNotIn('orchestrateur', modes)
        self.assertEqual(modes['auditeur']['payload'], {'cc': 'orchestrateur'})

    def test_urgence_reveille_tout_le_monde(self):
        by_name = {row['name']: row for row in self.listing()}
        alert = dict(type='host_idle_reserved', host='ameesh-agents-3',
                     urgent=True, orchestrators=['mesh-design', 'orchestrateur'])
        self.assertEqual(alert_briefs.quiet_modes(
            alert, ['auditeur', 'mesh-design', 'orchestrateur'], by_name), {})

    def test_une_alerte_sans_orchestrateur_garde_un_seul_reveil(self):
        by_name = {row['name']: row for row in self.listing()}
        names = ['auditeur', 'mesh-design', 'orchestrateur']
        alert = dict(type='baseline_oversized', hosts=['a', 'b'], since=NOW - 1800)
        modes = alert_briefs.quiet_modes(alert, names, by_name)
        # Le réveillé n'a pas d'entrée passive ; une seule personne manque.
        woken, = set(names) - set(modes)
        self.assertEqual({decision['payload']['cc']
                          for decision in modes.values()}, {woken})


class CapacityNotifierTest(PgTestCase):
    """Le courrier réel : un réveil, deux copies, un envoi par épisode."""

    def setUp(self):
        super().setUp()
        for name, roles in (('pilot', ['orchestrateur']),
                            ('other', ['orchestrateur']),
                            ('auditeur', ['auditeur'])):
            registry.upsert(self.db, name, harness='claude', host=self.cfg.host)
            self.db.execute(
                "UPDATE agent_registry SET roles = %s, "
                "lease_owner = 'runner-' || name, "
                "lease_expires_at = now() + interval '1 hour' WHERE name = %s",
                (roles, name))

    def alert(self, since):
        return dict(type='host_idle_reserved', host='ameesh-agents-3',
                    since=since, value=1800, threshold=1800,
                    detail='Host ameesh-agents-3 idle with reserved capacity',
                    orchestrators=['pilot', 'other'])

    def rows(self):
        return self.db.query(
            "SELECT recipient, payload FROM agent_mailbox "
            "WHERE payload->>'alert' = %s ORDER BY recipient",
            ('host_idle_reserved',))

    def test_un_reveil_et_une_remise_par_episode(self):
        clock = [time.time()]
        notifier = notify.Notifier(
            self.cfg,
            notify.parse_config(dict(default_human='human:owner',
                                     default=['desktop'])),
            sender=mock.Mock(), log=lambda text: None, clock=lambda: clock[0])
        alert = self.alert(clock[0] - 1800)
        notifier.run_pass(self.db, current=[alert])
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        woken = [row for row in rows
                 if not mail.passive_reason({'payload': row['payload']})]
        self.assertEqual(len(woken), 1)
        copies = [row for row in rows
                  if mail.passive_reason({'payload': row['payload']})]
        self.assertEqual(len(copies), 2)
        self.assertEqual({row['payload'].get('cc') for row in copies},
                         {woken[0]['recipient']})

        # L'alerte reste : aucune seconde remise à la passe suivante.
        clock[0] += 60
        notifier.run_pass(self.db, current=[dict(alert, since=alert['since'] + 60,
                                                 value=1860)])
        self.assertEqual(len(self.rows()), 3)

        # Une absence courte (relevé périmé, tour d'une minute) puis le retour
        # ne rouvrent pas l'épisode : #9694 garde l'entrée jusqu'à la relance.
        clock[0] += 60
        notifier.run_pass(self.db, current=[])
        clock[0] += 60
        notifier.run_pass(self.db, current=[dict(alert, since=alert['since'] + 120,
                                                 value=1920)])
        self.assertEqual(len(self.rows()), 3)


if __name__ == '__main__':
    unittest.main()

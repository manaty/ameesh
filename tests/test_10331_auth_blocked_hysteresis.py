# SPDX-License-Identifier: AGPL-3.0-only
"""#10331 : `auth_blocked` sans hystérésis.

impl-11, 11/12 01:24Z-10:45Z : un compte codex en 401, relâché à chaque sonde
saine, rebloqué au tour suivant (4 à 7 s) ; l'alerte, clée par agent et par
`since`, était résolue puis relevée à chaque cycle — 159 courriers. La clé est
désormais le compte, et notify tient l'épisode ouvert tant que l'absence dure
moins de `AUTH_BLOCKED_GAP_S`.
"""
from __future__ import annotations

import unittest

from ameesh import exploitation, notify

from .test_l38_notify import _Base, _alert, _desktop_log


def _blocked(agent="impl-11", since=1000.0, account="primaire", host="ag3"):
    return _alert("auth_blocked", agent=agent, since=since, host=host,
                  harness="codex", account=account, responsible="human:proprio",
                  detail="authentication failing on codex/%s (host %s): 401" % (account, host))


class AuthBlockedKeyTest(unittest.TestCase):
    def test_reblocage_et_autre_agent_gardent_la_cle_du_compte(self):
        cles = {notify.key_of(a) for a in (
            _blocked(), _blocked(since=2000.0), _blocked(agent="impl-12", since=3000.0))}
        self.assertEqual(len(cles), 1)

    def test_deux_comptes_ou_deux_hotes_restent_deux_alertes(self):
        cles = {notify.key_of(a) for a in (
            _blocked(), _blocked(account="secondaire"), _blocked(host="ag1"))}
        self.assertEqual(len(cles), 3)

    def test_sans_harnais_la_cle_reste_par_agent(self):
        a = _alert("auth_blocked", agent="a", since=1.0)
        b = _alert("auth_blocked", agent="b", since=1.0)
        self.assertNotEqual(exploitation.alert_key(a), exploitation.alert_key(b))


class AuthBlockedEpisodeTest(_Base):
    def evenements(self, notifier, current):
        return [(r["event"], r["type"]) for r in self.passe(notifier, current)]

    def test_relache_courte_puis_reblocage_ne_refait_aucun_courrier(self):
        notifier = self.notifier(self.ncfg())
        self.assertEqual(self.evenements(notifier, [_blocked(since=self.now)]),
                         [("raised", "auth_blocked")])
        for cycle in range(5):
            # sonde saine : l'agent est relâché, tour court sans 401 mesuré
            self.now += 60
            self.assertEqual(self.evenements(notifier, []), [])
            # le tour suivant reprend le 401 : nouveau `since`
            self.now += 400
            self.assertEqual(self.evenements(notifier, [_blocked(since=self.now)]), [])
        self.assertEqual(len(_desktop_log(self.desk)), 1)

    def test_absence_durable_resout_une_seule_fois(self):
        notifier = self.notifier(self.ncfg())
        self.evenements(notifier, [_blocked(since=self.now)])
        self.now += 60
        self.assertEqual(self.evenements(notifier, []), [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        self.assertEqual(self.evenements(notifier, []), [("resolved", "auth_blocked")])
        self.now += 60
        self.assertEqual(self.evenements(notifier, []), [])
        self.assertEqual(len(_desktop_log(self.desk)), 2)

    def test_le_retour_remet_la_grace_a_zero(self):
        notifier = self.notifier(self.ncfg())
        self.evenements(notifier, [_blocked(since=self.now)])
        self.now += 60
        self.evenements(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S - 120
        self.evenements(notifier, [_blocked(since=self.now)])
        self.now += 60
        # l'absence recommence : la grâce repart de ce passage
        self.assertEqual(self.evenements(notifier, []), [])
        self.now += notify.AUTH_BLOCKED_GAP_S - 1
        self.assertEqual(self.evenements(notifier, []), [])
        self.now += 2
        self.assertEqual(self.evenements(notifier, []), [("resolved", "auth_blocked")])

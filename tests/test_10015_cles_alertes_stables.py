# SPDX-License-Identifier: AGPL-3.0-only
"""#10015 : clés stables pour deux alertes d'état.

`release_progress_unreadable` portait `now` en `since`, `credential_failing`
sa raison et un `failing_since` remis à zéro à chaque retour sain : chaque
passage de l'auditeur voyait une alerte « nouvelle » et notify ouvrait un
épisode par clé.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, host_release, notify, release_progress

NOW = 1_800_000_000.0


class ReleaseProgressKeyTest(unittest.TestCase):
    def _pass(self, now, unknown):
        cfg = SimpleNamespace(idle_after_s=60, host_release_interval=30, release={})
        api = mock.Mock()
        api.listing.return_value = []
        api.release_locks.return_value = []
        with mock.patch.object(host_release.storage, 'of',
                               return_value=SimpleNamespace(host_lifecycle=api)), \
             mock.patch.object(host_release, '_canon_read', return_value=([], False)), \
             mock.patch.object(release_progress, 'due_roles',
                               return_value=([], unknown)):
            return host_release.alerts(cfg, object(), now, listing=[])

    def test_two_passes_keep_one_key(self):
        unknown = [('ameesh', 'coverage read failed: RuntimeError: db down')]
        [first] = self._pass(NOW, unknown)
        [second] = self._pass(NOW + 3600, unknown)
        self.assertEqual(first['type'], 'release_progress_unreadable')
        self.assertIsNone(first['since'])
        self.assertEqual(notify.key_of(first), notify.key_of(second))

    def test_project_and_reason_stay_in_the_key(self):
        [a, b, c] = self._pass(NOW, [('p', 'x'), ('q', 'x'), ('p', 'y')])
        self.assertEqual(len({notify.key_of(a), notify.key_of(b), notify.key_of(c)}), 3)


class CredentialFailingKeyTest(unittest.TestCase):
    def _alerts(self, rows, now):
        creds = mock.Mock()
        creds.listing.return_value = rows
        with mock.patch.object(exploitation.storage, 'of',
                               return_value=SimpleNamespace(credentials=creds)):
            return [a for a in exploitation._credentials(object(), now)
                    if a['type'] == 'credential_failing']

    def _row(self, now, **kw):
        row = {'host': 'h1', 'harness': 'claude', 'account': 'primaire',
               'state': 'healthy', 'reason': '', 'source': 'sentinel',
               'checked_ts': now - 30, 'failing_since_ts': None,
               'expires_ts': None, 'last_failure_ts': None}
        row.update(kw)
        return row

    def test_failing_healthy_failing_is_one_episode(self):
        """Quota 403 puis sonde saine puis 403 : la même clé à chaque passe,
        sans trou (notify ne résout ni ne relève rien), donc un courrier."""
        t0 = NOW
        passes = [
            self._alerts([self._row(t0, state='failing', failing_since_ts=t0 - 60,
                                    last_failure_ts=t0 - 60, source='turn',
                                    reason='403 quota (1)')], t0),
            self._alerts([self._row(t0 + 600, last_failure_ts=t0 - 60,
                                    reason='ok')], t0 + 600),
            self._alerts([self._row(t0 + 1200, state='failing',
                                    failing_since_ts=t0 + 1190,
                                    last_failure_ts=t0 + 1190, source='turn',
                                    reason='403 quota (2)')], t0 + 1200),
        ]
        keys = []
        for alerts in passes:
            self.assertEqual(len(alerts), 1)
            keys.append(notify.key_of(alerts[0]))
        self.assertEqual(len(set(keys)), 1)
        self.assertIn('flapping', passes[1][0]['detail'])

    def test_lasting_recovery_closes_the_episode(self):
        now = NOW + exploitation.CREDENTIAL_FLAP_GUARD_S + 1
        self.assertEqual(self._alerts([self._row(now, last_failure_ts=NOW)], now), [])
        self.assertEqual(self._alerts([self._row(NOW)], NOW), [])

    def test_two_accounts_stay_two_alerts(self):
        rows = [self._row(NOW, account=n, state='failing', failing_since_ts=NOW - 60)
                for n in ('a', 'b')]
        self.assertEqual(len({notify.key_of(a) for a in self._alerts(rows, NOW)}), 2)


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#9640 : `host_unsampled` sur un hôte arrêté par une release automatique.

Le 01/12 à 14:02Z, ameesh-agents-3 était en release automatique (`mode`
draining, `release_state` idle-drained, claims fermés, `return_ts` nul) et sa
VM lue `stopped` : l'alerte de silence le disait en panne et conseillait de
redémarrer son exécuteur. #8386 n'excusait l'arrêt que si le retour était daté
(`due = dated`) ; une release automatique n'a pas de retour daté (§4 :
« drainé, rendu, rallumé à la demande »). Témoins : sans retour daté et avec la
VM lue arrêtée, le silence est voulu sans échéance ; il redevient une alerte
si l'état d'adaptateur est illisible, si la VM n'est pas arrêtée, ou si un
retour demandé dépasse la borne de démarrage. #10059 : une VM lue
`starting`/`running` (réveil demandé) ou `stopping` est tue jusqu'à la
dernière transition plus la borne de démarrage, puis l'alerte revient.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from tests.support import PgTestCase
from ameesh import exploitation, host_release, resources, storage
from ameesh.storage.postgres.vm_adapter import Queue

HOST = "ameesh-agents-3"
NOW = 10_000_000.0
CFG = SimpleNamespace(resource_interval=60.0, host_release_boot_grace=900.0)


def control(**extra) -> dict:
    """L'arrêt automatique observé : aucun retour daté ni demandé."""
    row = {"host": HOST, "mode": "draining", "release_state": "idle-drained",
           "hook_state": "idle-drained", "claims_open": False,
           "automatic": True, "return_ts": None, "return_requested_ts": None,
           "released_ts": NOW - 600.0, "updated_ts": NOW - 600.0}
    row.update(extra)
    return row


class AutoReleaseUnsampledTest(unittest.TestCase):
    def alerts(self, *, now=NOW, controls=(), provider="stopped",
               orphans=(), read=None) -> list[dict]:
        store = mock.MagicMock()
        store.hosts.current.return_value = [
            {"host": HOST, "sampled_ts": NOW - 600.0}]
        store.hosts.disk_history.return_value = []
        store.hosts.runners.return_value = []
        store.turn_resources.orphans.return_value = list(orphans)
        store.turn_resources.stale_running.return_value = []
        if isinstance(controls, Exception):
            store.host_lifecycle.listing.side_effect = controls
        else:
            store.host_lifecycle.listing.return_value = list(controls)

        def physical(_canons, host, *, reading=None):
            return {"limits": resources.thresholds(None), "max_agents": 3,
                    "origin": {}, "fiches": []}

        read = read or mock.Mock(return_value=provider)
        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch("ameesh.canon.load_configured", return_value=[]), \
                mock.patch.object(resources, "host_limits", side_effect=physical), \
                mock.patch.object(host_release, "_adapter_provider_state", read), \
                mock.patch.object(exploitation, "_housekeeping_alerts", return_value=[]):
            return exploitation._host_alerts(CFG, None, now=now + 120.0)

    def types(self, **kw) -> list[str]:
        return [a["type"] for a in self.alerts(**kw)]

    def test_an_automatic_release_without_a_dated_return_is_quiet(self):
        self.assertEqual(self.types(controls=[control()]), [])

    def test_it_stays_quiet_without_any_deadline(self):
        # « rallumé à la demande » : aucun réveil n'est daté, le silence n'a
        # donc pas d'échéance tant que la VM est lue arrêtée.
        self.assertEqual(self.types(now=NOW + 30 * 86400.0,
                                    controls=[control()]), [])

    def test_its_turn_resources_wait_for_the_wake(self):
        orphan = {"turn_id": "t1", "agent": "a", "host": HOST,
                  "started_ts": NOW - 7200.0, "status": "orphan", "pgid": 1}
        self.assertEqual(self.types(controls=[control()], orphans=[orphan]), [])

    def test_the_alert_returns_when_the_vm_is_not_stopped(self):
        # #10059 : une VM lue `starting`/`running` n'est plus une panne : le
        # réveil demandé par l'adaptateur est tu le temps du démarrage, borné
        # par la dernière transition plus la borne de démarrage ; passé la
        # borne, l'alerte revient. Un état illisible, lui, alerte.
        for provider in ("running", "starting"):
            with self.subTest(provider=provider):
                self.assertEqual(self.types(controls=[control()],
                                            provider=provider), [])
                self.assertEqual(self.types(now=NOW + 400.0,
                                            controls=[control()],
                                            provider=provider),
                                 ["host_unsampled"])
        self.assertEqual(self.types(controls=[control()], provider=None),
                         ["host_unsampled"])

    def test_the_provider_read_is_bounded_by_the_adapter_stall_bound(self):
        read = mock.Mock(return_value="stopped")
        self.assertEqual(self.types(controls=[control()], read=read), [])
        read.assert_called_once_with(mock.ANY, HOST, max_age_s=900.0)

    def test_a_lost_reading_after_stopped_alerts(self):
        # Scénario « stopped puis perte de lecture » : l'observation n'est
        # plus fraîche, la borne rend None et l'alerte revient.
        read = mock.Mock(return_value=None)
        self.assertEqual(self.types(controls=[control()], read=read),
                         ["host_unsampled"])

    def test_a_requested_return_is_bounded_by_the_boot_grace(self):
        waking = control(return_requested_ts=NOW)
        self.assertEqual(self.types(now=NOW + 300.0, controls=[waking],
                                    provider="starting"), [])
        self.assertEqual(self.types(now=NOW + 900.0, controls=[waking],
                                    provider="running"), ["host_unsampled"])
        # la demande borne le silence même quand la VM est encore lue arrêtée
        self.assertEqual(self.types(now=NOW + 900.0, controls=[waking],
                                    provider="stopped"), ["host_unsampled"])

    def test_an_unreadable_lifecycle_alerts(self):
        self.assertEqual(self.types(controls=RuntimeError("db")),
                         ["host_unsampled"])


class ProviderObservationFreshnessTest(PgTestCase):
    """#9640 : sur la vraie table, « stopped puis perte de lecture ».

    Le worker VM réécrit `updated_at` à chaque tick (timer de 30 s) tant que
    l'hôte est sous release. Une observation plus vieille que la borne de
    l'adaptateur (`host_release_adapter_stall`) n'est plus une lecture : elle
    ne doit plus prouver que la VM est encore arrêtée. La lecture brute, elle,
    garde le dernier état conservé pour les alertes de l'adaptateur.
    """

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.q = Queue(self.db)

    def test_a_fresh_stopped_observation_is_read(self):
        self.q.observe(HOST, "stopped", 90)
        self.assertEqual(self.q.provider_state(HOST, max_age_s=900.0),
                         "stopped")
        self.assertEqual(
            host_release._adapter_provider_state(self.db, HOST, max_age_s=900.0),
            "stopped")

    def test_a_stale_stopped_observation_is_no_longer_read(self):
        self.q.observe(HOST, "stopped", 90)
        self.db.execute(
            "UPDATE vm_adapter_observations SET updated_at="
            "clock_timestamp()-interval '20 minutes' WHERE host=%s", (HOST,))
        self.assertIsNone(self.q.provider_state(HOST, max_age_s=900.0))
        self.assertIsNone(
            host_release._adapter_provider_state(self.db, HOST, max_age_s=900.0))
        # Sans borne, le dernier état reste lisible : c'est
        # `host_release_adapter_stalled` qui nomme l'arrêt du worker.
        self.assertEqual(self.q.provider_state(HOST), "stopped")


if __name__ == "__main__":
    unittest.main()

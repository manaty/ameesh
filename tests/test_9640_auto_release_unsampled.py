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
retour demandé dépasse la borne de démarrage.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, host_release, resources, storage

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
               orphans=()) -> list[dict]:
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

        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch("ameesh.canon.load_configured", return_value=[]), \
                mock.patch.object(resources, "host_limits", side_effect=physical), \
                mock.patch.object(host_release, "_adapter_provider_state",
                                  return_value=provider), \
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
        for provider in ("running", "starting", None):
            with self.subTest(provider=provider):
                self.assertEqual(self.types(controls=[control()],
                                            provider=provider),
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


if __name__ == "__main__":
    unittest.main()

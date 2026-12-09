# SPDX-License-Identifier: AGPL-3.0-only
"""#10142 : une VM burst en veille automatique (idle-drained, arrêt soldé,
sans retour daté) dont l'adaptateur ne lit plus l'état fournisseur restait
hors de `_planned_halt_until` : `host_unsampled` la disait muette. La preuve
d'arrêt soldé (`staging_off_reason`, #9984) la parque ; un retour demandé
passé la borne de démarrage, ou un hôte actif muet, alertent toujours.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import exploitation, storage

NOW = 10_000_000.0
HOST = "ag1"


def reading(*, sampled=NOW - 2 * 3600):
    return {"host": HOST, "sampled_ts": sampled, "volumes": []}


def control(**extra):
    row = {"host": HOST, "mode": "draining", "release_state": "idle-drained",
           "claims_open": False, "generation": 4, "release_epoch": 2,
           "released_ts": NOW - 1.8 * 3600, "return_ts": None,
           "return_requested_ts": None}
    row.update(extra)
    return row


def alert_types(*, current=None, ctl=None, proof="burst idle-drained: stop done"):
    store = mock.MagicMock()
    store.hosts.current.return_value = [reading() if current is None else current]
    store.hosts.disk_history.return_value = []
    store.hosts.runners.return_value = []
    store.turn_resources.orphans.return_value = []
    store.turn_resources.stale_running.return_value = []
    store.housekeeping.last_measure.return_value = []
    store.housekeeping.worktrees.return_value = []
    store.housekeeping.latest_by_path.return_value = []
    ctl = control() if ctl is None else ctl
    store.host_lifecycle.listing.return_value = [ctl] if ctl else []
    store.host_lifecycle.get.return_value = ctl
    # aucune lecture fournisseur fraîche : `_planned_halt_until` ne prouve rien
    with mock.patch.object(storage, "of", return_value=store), \
            mock.patch("ameesh.canon.load_configured", return_value=[]), \
            mock.patch("ameesh.host_release._adapter_provider_state",
                       return_value=None), \
            mock.patch("ameesh.host_release.staging_off_reason",
                       return_value=proof), \
            mock.patch.object(exploitation.time, "time", return_value=NOW):
        return [a["type"] for a in exploitation._host_alerts(None, None, now=NOW)]


class VeilleAutomatiqueTest(unittest.TestCase):
    def test_a_settled_automatic_stop_is_parked(self):
        self.assertNotIn("host_unsampled", alert_types())

    def test_without_the_proof_the_silence_alerts(self):
        self.assertIn("host_unsampled", alert_types(proof=None))

    def test_a_requested_return_past_the_boot_bound_alerts(self):
        types = alert_types(ctl=control(return_requested_ts=NOW - 3600))
        self.assertIn("host_unsampled", types)

    def test_a_busy_silent_host_alerts(self):
        types = alert_types(ctl=control(mode="active", release_state=None,
                                        claims_open=True, released_ts=None))
        self.assertIn("host_unsampled", types)

    def test_a_reading_after_the_stop_is_not_the_stop(self):
        # relevé postérieur à l'arrêt puis silence : réveil non déclaré
        types = alert_types(ctl=control(released_ts=NOW - 3 * 3600))
        self.assertIn("host_unsampled", types)


if __name__ == "__main__":
    unittest.main()

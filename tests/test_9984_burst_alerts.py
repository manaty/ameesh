# SPDX-License-Identifier: AGPL-3.0-only
"""#9984 : un hôte burst arrêté par l'adaptateur VM (arrêt soldé) se lit comme
un poste éteint. Son dernier relevé, pris pendant l'arrêt, ne fonde plus
`host_disk_soon_full` ni `docker_storage_unavailable` (inventaire périmé) ;
un relevé mesuré après l'arrêt rend la parole, comme pour un poste
intermittent (#5207). Témoin de la règle : `staging_off_reason` (#9984).
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import exploitation, storage

GIB = 1024 ** 3
NOW = 10_000_000.0
DAY = 86400.0
HOST = "ag2"


def reading(*, sampled=NOW - 300, free=10 * GIB):
    return {"host": HOST, "sampled_ts": sampled,
            "volumes": [{"path": "/", "paths": ["/"],
                         "disk_free_bytes": free,
                         "disk_total_bytes": 500 * GIB}]}


def control(**extra):
    row = {"host": HOST, "mode": "draining", "release_state": "idle-drained",
           "claims_open": False, "generation": 4, "release_epoch": 2,
           "released_ts": NOW - 60}
    row.update(extra)
    return row


def mock_store(current, ctl):
    """A store whose only host has a stale Docker inventory."""
    store = mock.MagicMock()
    store.hosts.current.return_value = [current]
    store.hosts.disk_history.return_value = []
    store.hosts.runners.return_value = []
    store.turn_resources.orphans.return_value = []
    store.turn_resources.stale_running.return_value = []
    # inventaire Docker périmé : il a été pris pendant l'arrêt
    store.housekeeping.last_measure.return_value = [
        {"host": HOST, "at_ts": NOW - 4 * DAY,
         "data": {"docker_storage": {"sampled_ts": NOW - 4 * DAY}}}]
    store.housekeeping.worktrees.return_value = []
    store.housekeeping.latest_by_path.return_value = []
    store.host_lifecycle.listing.return_value = [ctl] if ctl else []
    store.host_lifecycle.get.return_value = ctl
    return store


def alert_types(*, current=None, ctl=None, proof="burst idle-drained: stop done"):
    """The alert types of one pass over a mock store."""
    current = reading() if current is None else current
    ctl = control() if ctl is None else ctl
    store = mock_store(current, ctl)
    with mock.patch.object(storage, "of", return_value=store), \
            mock.patch("ameesh.canon.load_configured", return_value=[]), \
            mock.patch("ameesh.host_release.staging_off_reason",
                       return_value=proof), \
            mock.patch.object(exploitation.time, "time", return_value=NOW):
        return [a["type"] for a in exploitation._host_alerts(None, None, now=NOW)]


class ProofWiringTest(unittest.TestCase):
    """#9984 : les alertes lisent la vraie preuve `staging_off_reason`."""

    def alerts(self, *, status, powering=False):
        from types import SimpleNamespace as NS
        card = NS(title=HOST, fiche=NS(data={"capacity": "burst"}, policy=NS()))
        canon = NS(id="c", hosts=[card],
                   host=lambda name: card if name == HOST else None)
        store = mock_store(reading(), control())
        queue = mock.Mock()
        queue.status.return_value = status
        queue.powering.return_value = powering
        # #10374: no settled stop of an earlier epoch either.
        queue.stopped_since_done.return_value = None
        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch("ameesh.canon.load_configured", return_value=[canon]), \
                mock.patch("ameesh.storage.postgres.vm_adapter.Queue",
                           return_value=queue), \
                mock.patch.object(exploitation.time, "time", return_value=NOW):
            return [a["type"] for a in exploitation._host_alerts(None, None, now=NOW)]

    def test_a_settled_request_is_the_proof(self):
        self.assertEqual(self.alerts(status="done"), [])

    def test_a_poweron_in_flight_is_doubt(self):
        types = self.alerts(status="done", powering=True)
        for kind in ("host_disk_soon_full", "docker_storage_unavailable"):
            self.assertIn(kind, types)

    def test_a_pending_request_is_doubt(self):
        types = self.alerts(status="pending")
        for kind in ("host_disk_soon_full", "docker_storage_unavailable"):
            self.assertIn(kind, types)


class BurstStoppedTest(unittest.TestCase):
    def test_a_settled_stop_silences_the_stale_disk_alerts(self):
        # sans la preuve, les deux alertes disent quelque chose du dernier
        # relevé ; avec elle, l'hôte est éteint et elles se soldent.
        self.assertIn("host_disk_soon_full", alert_types(proof=None))
        self.assertIn("docker_storage_unavailable", alert_types(proof=None))
        self.assertEqual(alert_types(), [])

    def test_a_reading_after_the_stop_returns_speech(self):
        # réveil non déclaré : le relevé est postérieur à `released_ts`, donc
        # l'hôte n'est plus éteint ; le doute alerte.
        types = alert_types(current=reading(sampled=NOW - 10))
        for kind in ("host_disk_soon_full", "docker_storage_unavailable"):
            self.assertIn(kind, types)

    def test_any_doubt_keeps_the_alerts(self):
        cases = {
            "claims open": dict(ctl=control(claims_open=True)),
            "wake requested": dict(ctl=control(return_requested_ts=NOW - 5)),
            "not idle-drained": dict(ctl=control(release_state="draining")),
            "lost": dict(ctl=control(mode="lost")),
            "proof refused": dict(proof=None),
            "no control": dict(ctl={}),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                types = alert_types(**kwargs)
                self.assertIn("host_disk_soon_full", types)
                self.assertIn("docker_storage_unavailable", types)

    def test_a_clean_disk_still_raises_no_disk_alert(self):
        # la preuve ne crée pas d'alerte : elle ne fait que taire un relevé
        # périmé ; un disque sain reste silencieux dans tous les cas.
        self.assertEqual(alert_types(current=reading(free=200 * GIB), proof=None),
                         ["docker_storage_unavailable"])


class HousekeepingGateTest(unittest.TestCase):
    def findings(self, *, stopped):
        hk = mock.MagicMock()
        hk.last_measure.return_value = [
            {"host": HOST, "at_ts": NOW - 4 * DAY,
             "data": {"docker_storage": {"sampled_ts": NOW - 4 * DAY}}}]
        hk.worktrees.return_value = []
        hk.latest_by_path.return_value = []
        store = mock.MagicMock()
        store.housekeeping = hk
        store.hosts.current.return_value = [reading()]
        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch.object(exploitation.time, "time", return_value=NOW):
            return [a["type"] for a in exploitation._housekeeping_alerts(
                [], object(), readings=[reading()],
                staging_off=lambda _host: stopped)]

    def test_the_docker_inventory_of_a_stopped_host_is_silent(self):
        self.assertEqual(self.findings(stopped=True), [])

    def test_the_gate_is_off_by_default(self):
        self.assertEqual(self.findings(stopped=False),
                         ["docker_storage_unavailable"])


if __name__ == "__main__":
    unittest.main()

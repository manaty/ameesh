# SPDX-License-Identifier: AGPL-3.0-only
"""#10559 : `host_unsampled` à tort sur une VM dont le réveil attend un staging.

Le 14/12, ameesh-agents-1 (release automatique, §4) : arrêt prouvé à 22:27Z,
VM `stopped` chez Scaleway depuis 22:30Z. À 22:56:26Z, l'exécuteur
runner-mty-amh-impl-05@ameesh-agents-2 demande son retour (« work due:
mty-amh-impl-01 », `return_requested_ts`) et pose l'attente `busy`. Le staging
2.31.3 (8efc0970…) est alors en cours : l'adaptateur refuse le rallumage
(`staging_hold`, « staging in progress »), la VM reste lue arrêtée. À 23:11Z
(demande plus `host_release_boot_grace`, 900 s), l'alerte part et conseille de
redémarrer l'exécuteur d'une VM arrêtée exprès.

Témoins : un réveil retenu par un staging en cours, VM lue fraîchement
arrêtée, se tait ; le silence reste borné par la fin du staging plus la borne
de démarrage ; une VM lue `running` et muette alerte toujours ; un état de
staging illisible alerte.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, host_release, resources, staging_watch, storage

HOST = "ameesh-agents-1"
#: dernier relevé de l'hôte, avant l'arrêt de 22:27Z
READING = 10_000_000.0
#: demande de retour, 22:56:26Z
REQUESTED = READING + 1800.0
#: l'instant de l'alerte, 23:11Z (demande plus 900 s, passée)
NOW = REQUESTED + 1000.0
CFG = SimpleNamespace(resource_interval=60.0, host_release_boot_grace=900.0)
ACTIVE = {"state": "active", "run": "8efc09705eb34fb8b28d565df9c705e0",
          "sha": "bf8ca2477d97", "started": READING + 1500.0, "hosts": {}}
IDLE = {"state": "idle"}
SHA = "bf8ca2477d974d20cd021cec83f03b40aaed0605"


def control(**extra) -> dict:
    """La ligne de l'hôte à 23:11Z : release automatique soldée, claims
    fermés, retour demandé à 22:56Z, hook resté `idle-drained` et attente
    `busy`."""
    row = {"host": HOST, "mode": "draining", "release_state": "idle-drained",
           "hook_state": "idle-drained", "hook_wait_state": "busy",
           "claims_open": False, "automatic": True,
           "return_ts": None, "return_requested_ts": REQUESTED,
           "released_ts": READING + 600.0,
           "hook_wait_ts": REQUESTED, "updated_ts": REQUESTED}
    row.update(extra)
    return row


class StagingWakeUnsampledTest(unittest.TestCase):
    def alerts(self, *, now=NOW, staging=ACTIVE, last_snapshot=None,
               last_state="completed", attested=None,
               provider="stopped") -> list[dict]:
        store = mock.MagicMock()
        store.hosts.current.return_value = [
            {"host": HOST, "sampled_ts": READING}]
        store.hosts.disk_history.return_value = []
        store.hosts.runners.return_value = []
        store.turn_resources.orphans.return_value = []
        store.turn_resources.stale_running.return_value = []
        store.host_lifecycle.listing.return_value = [control()]
        sequence = ([] if last_snapshot is None else
                    [{"id": 10, "type": staging_watch.EVENT, "ts": last_snapshot,
                      "data": {"run": ACTIVE["run"], "sha": SHA,
                               "state": last_state}}])
        attestations = [{"id": 11, "type": "staging.attested", "ts": ts,
                         "data": {"sha": sha}}
                        for sha, ts in (attested or ())]
        store.events.latest_type.side_effect = lambda kind, _days, _limit: (
            sequence if kind == staging_watch.EVENT else attestations)

        def physical(_canons, host, *, reading=None):
            return {"limits": resources.thresholds(None), "max_agents": 3,
                    "origin": {}, "fiches": []}

        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch("ameesh.canon.load_configured", return_value=[]), \
                mock.patch.object(resources, "host_limits", side_effect=physical), \
                mock.patch.object(host_release, "_adapter_provider_state",
                                  return_value=provider), \
                mock.patch.object(staging_watch, "active_run",
                                  return_value=staging), \
                mock.patch.object(exploitation, "_housekeeping_alerts", return_value=[]):
            return exploitation._host_alerts(CFG, None, now=now)

    def types(self, **kw) -> list[str]:
        return [a["type"] for a in self.alerts(**kw)]

    def test_the_incident_is_quiet(self):
        # 23:11Z : staging en cours, VM lue arrêtée, réveil retenu.
        for provider in ("stopped", "stopped in place"):
            with self.subTest(provider=provider):
                self.assertEqual(self.types(provider=provider), [])

    def test_a_long_staging_stays_quiet(self):
        # `vm.sh agents redemarrer` peut attendre un tour 1800 s et plus.
        self.assertEqual(self.types(now=REQUESTED + 4 * 3600.0), [])

    def test_quiet_within_the_bound_after_the_staging_ends(self):
        ended = NOW + 600.0
        self.assertEqual(
            self.types(now=ended + 900.0, staging=IDLE, last_snapshot=ended), [])

    def test_alerts_past_the_bound_after_the_staging_ends(self):
        # Staging fini, aucun réveil dans la borne : le doute alerte.
        ended = NOW + 600.0
        self.assertEqual(
            self.types(now=ended + 901.0, staging=IDLE, last_snapshot=ended),
            ["host_unsampled"])

    def test_a_staging_closed_by_its_attestation_counts_from_it(self):
        # B de ameesh-cx2 sur 2118191702ee : snapshot terminal non publié,
        # la séquence est close par l'attestation de son commit. La borne
        # court de l'attestation, pas du dernier snapshot `running`.
        beat = REQUESTED + 60.0
        attested = NOW + 3600.0
        self.assertEqual(
            self.types(now=attested + 600.0, staging=IDLE, last_snapshot=beat,
                       last_state="running", attested=[(SHA, attested)]), [])
        self.assertEqual(
            self.types(now=attested + 901.0, staging=IDLE, last_snapshot=beat,
                       last_state="running", attested=[(SHA, attested)]),
            ["host_unsampled"])

    def test_a_running_snapshot_without_its_attestation_alerts(self):
        # Fin non datée (attestation d'un autre commit) : le doute alerte.
        self.assertEqual(
            self.types(now=NOW + 600.0, staging=IDLE, last_snapshot=NOW,
                       last_state="running", attested=[("0" * 40, NOW)]),
            ["host_unsampled"])

    def test_a_staging_before_the_request_does_not_extend_it(self):
        self.assertEqual(
            self.types(staging=IDLE, last_snapshot=REQUESTED - 60.0),
            ["host_unsampled"])

    def test_a_running_silent_vm_still_alerts(self):
        # Non-régression : une VM lue `running` et muette est une panne.
        for provider in ("running", "starting", None):
            with self.subTest(provider=provider):
                self.assertEqual(self.types(provider=provider),
                                 ["host_unsampled"])

    def test_an_unreadable_staging_alerts(self):
        self.assertEqual(
            self.types(staging={"state": "unknown", "reason": "truncated"}),
            ["host_unsampled"])

    def test_no_staging_known_alerts(self):
        self.assertEqual(self.types(staging=IDLE), ["host_unsampled"])


if __name__ == "__main__":
    unittest.main()

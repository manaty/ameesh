# SPDX-License-Identifier: AGPL-3.0-only
"""#10059 : `host_unsampled` à tort pendant le réveil d'un hôte burst.

Le 08/12, ameesh-agents-1 (release automatique, §4) : release idle-drained à
18:58Z, dernier relevé 18:50Z, réveil sur demande, VM lue `starting` à 19:01Z,
hôte de nouveau online à 19:07Z. L'alerte urgente #248706 a conseillé de
redémarrer l'exécuteur ou de déclarer `max_agents: 0` / `intermittent` : fausse
alerte, le cycle était voulu.

Cause : `_planned_halt_until` (#8386/#9640) ne taisait qu'une VM lue arrêtée
(`PLANNED_HALT_PROVIDER`). La branche « réveil » exige un `hook_state busy` ou
une demande de retour (`return_requested_ts`), or le réveil demandé par
l'adaptateur laisse `hook_state` à `idle-drained` et ne pose qu'une attente
`busy` (`wait_state busy`) : la VM qui démarre tombait entre les deux
branches, `_planned_halt_until` rendait None et l'alerte partait.

Témoins : sous release automatique, une VM lue `starting`/`running` (réveil en
cours) ou `stopping` se tait, bornée par le début de l'attente (`hook_wait_ts`,
à défaut la dernière transition `updated_ts`) plus `host_release_boot_grace` ;
passé la borne, l'alerte revient (le doute alerte). Une VM lue
`stopped`/`stopped in place` reste tue sans échéance (#9640), et un état
fournisseur illisible alerte.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, host_release, resources, storage

HOST = "ameesh-agents-1"
#: dernier relevé de l'hôte, 18:50Z
READING = 10_000_000.0
#: l'instant de l'alerte, 19:01Z (11 min après le relevé)
NOW = READING + 660.0
CFG = SimpleNamespace(resource_interval=60.0, host_release_boot_grace=900.0)


def control(**extra) -> dict:
    """La ligne de l'hôte à 19:01Z.

    Release automatique acquittée `idle-drained` à 18:58Z, aucun retour daté
    ni demandé, et l'attente `busy` du réveil demandé par l'adaptateur, dont
    le début (`hook_wait_ts`) et la dernière écriture (`updated_ts`) datent de
    19:00Z. Les reprises de l'attente ne déplacent que `updated_ts`.
    """
    row = {"host": HOST, "mode": "draining", "release_state": "idle-drained",
           "hook_state": "idle-drained", "hook_wait_state": "busy",
           "claims_open": False, "automatic": True,
           "return_ts": None, "return_requested_ts": None,
           "released_ts": READING + 480.0,   # 18:58Z
           "hook_wait_ts": READING + 600.0,  # 19:00Z, début de l'attente
           "updated_ts": READING + 600.0}    # 19:00Z, dernière transition
    row.update(extra)
    return row


class AutoWakeUnsampledTest(unittest.TestCase):
    def alerts(self, *, now=NOW, controls=(), provider="starting", read=None,
               sampled=READING) -> list[dict]:
        store = mock.MagicMock()
        store.hosts.current.return_value = [
            {"host": HOST, "sampled_ts": sampled}]
        store.hosts.disk_history.return_value = []
        store.hosts.runners.return_value = []
        store.turn_resources.orphans.return_value = []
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
            return exploitation._host_alerts(CFG, None, now=now)

    def types(self, **kw) -> list[str]:
        return [a["type"] for a in self.alerts(**kw)]

    def test_the_incident_is_quiet(self):
        # 19:01Z : VM lue `starting`, attente `busy` du réveil, aucun retour
        # daté ni demandé : le cycle de release est voulu.
        self.assertEqual(self.types(controls=[control()]), [])

    def test_a_running_vm_is_quiet_within_the_boot_bound(self):
        # La VM a démarré, l'hôte n'a pas encore publié : le démarrage dure.
        self.assertEqual(
            self.types(now=READING + 1200.0, controls=[control()],
                       provider="running"), [])

    def test_a_stopping_vm_is_quiet_within_the_boot_bound(self):
        self.assertEqual(
            self.types(now=READING + 1200.0, controls=[control()],
                       provider="stopping"), [])

    def test_the_alert_returns_past_the_last_transition_and_the_boot_bound(self):
        # 19:00Z + 900 s : passé la borne, le doute alerte de nouveau.
        for provider in ("starting", "running", "stopping"):
            with self.subTest(provider=provider):
                self.assertEqual(
                    self.types(now=READING + 1501.0, controls=[control()],
                               provider=provider), ["host_unsampled"])

    def test_a_stopped_vm_stays_quiet_without_deadline(self):
        # #9640 conservé : « drainé, rendu, rallumé à la demande » n'a pas
        # d'échéance tant que la VM est lue arrêtée.
        for provider in ("stopped", "stopped in place"):
            with self.subTest(provider=provider):
                self.assertEqual(
                    self.types(now=READING + 30 * 86400.0,
                               controls=[control()], provider=provider), [])

    def test_an_unreadable_provider_state_alerts(self):
        # Ni arrêt lu, ni démarrage lu : rien ne prouve le silence voulu.
        self.assertEqual(self.types(controls=[control()], provider=None),
                         ["host_unsampled"])

    def test_a_transition_without_a_last_transition_alerts(self):
        # Une transition sans début d'attente ni dernière transition ne borne
        # rien : le doute alerte.
        self.assertEqual(
            self.types(controls=[control(updated_ts=None, hook_wait_ts=None)],
                       provider="starting"), ["host_unsampled"])

    def test_a_retried_wait_is_bounded_by_its_start(self):
        # B de auditeur sur 039b24191 : chaque reprise de l'attente réécrit
        # `updated_ts` (`begin_transition` puis `wait_transition`, retry 300 s
        # sous une borne de 900 s) ; le début de l'attente (`hook_wait_ts`)
        # est gardé d'une reprise à l'autre. Une VM toujours lue en transition
        # au-delà de ce début plus la borne alerte, même quand la dernière
        # reprise est récente ; en deçà, le silence tient.
        wait_start = READING + 600.0
        late = wait_start + 3600.0
        retried = control(hook_wait_ts=wait_start, updated_ts=late - 60.0)
        self.assertEqual(
            self.types(now=late, controls=[retried], provider="running"),
            ["host_unsampled"])
        self.assertEqual(
            self.types(now=wait_start + 900.0,
                       controls=[control(hook_wait_ts=wait_start)],
                       provider="running"), [])

    def test_the_window_before_the_release_is_sold_is_not_stale(self):
        # 18:57Z : la VM est déjà lue arrêtée mais la release n'est pas encore
        # soldée ; le relevé n'a que 7 min, sous le seuil de silence (10 min).
        self.assertEqual(
            self.types(now=READING + 420.0, sampled=READING,
                       controls=[control(release_state="draining",
                                         hook_state="draining",
                                         hook_wait_state=None)],
                       provider="stopped"), [])

    def test_past_the_threshold_before_the_release_is_sold_alerts(self):
        # Passé les 10 min, l'arrêt n'est plus une preuve si la release n'a
        # pas été soldée : le doute alerte (la lecture manque, rien ne dit que
        # la VM est encore arrêtée).
        self.assertEqual(
            self.types(now=READING + 601.0, sampled=READING,
                       controls=[control(release_state="draining",
                                         hook_state="draining",
                                         hook_wait_state=None)],
                       provider="stopped"), ["host_unsampled"])

    def test_an_unreadable_lifecycle_alerts(self):
        self.assertEqual(self.types(controls=RuntimeError("db")),
                         ["host_unsampled"])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#8443 : sur un hôte à adaptateur, L165 n'est fermée que pendant une
fenêtre ouverte ou imminente, plus en permanence.

Avec #8384 seul, un hook déclaré fermait la prise pour toujours ; #8419
réveille un hôte retiré pour un lot non assigné démarrable : réveillé, l'hôte
ne prenait pas le lot, restait au repos, était retiré après `idle_after_s`,
puis réveillé de nouveau (boucle). Témoins : (1) hors fenêtre l'hôte prend ;
drainage, retour fermé et retrait automatique dû le ferment ; (2) réveil →
prise ; (3) le hook lu par L165 ne dépend pas de l'hôte lecteur."""
from __future__ import annotations

import dataclasses
import types
import unittest
from unittest import mock

from ameesh import host_release, storage, work

from .test_l165_prise_lots import _Lots

HOOK = "ameesh-host-release"
NOW = 1_800_000_000.0


def cfg(**over):
    base = dict(host="hub", lifecycle_hook="", lifecycle_hooks={},
                idle_after_s=1800.0, host_release_settle=60.0)
    base.update(over)
    return types.SimpleNamespace(**base)


def footprint(idle_since, **over):
    row = dict(unknown=[], capacity="burst", baseline_guard=False,
               state="busy", idle_since=idle_since,
               runs=0, runs_source="runs_interface: none (Host card)")
    row.update(over)
    return row


class AutoDrainDueTest(unittest.TestCase):
    """La fenêtre imminente : même lecture que `_auto_drain`."""

    def due(self, fp, *, control=None, holds=None, reading=True):
        with mock.patch.object(host_release, "_fresh_reading",
                               return_value={"sampled_ts": NOW} if reading else None), \
                mock.patch.object(host_release, "governance_drain_blocker",
                                  return_value=None), \
                mock.patch.object(host_release.host_idle, "snapshot",
                                  return_value={"vm": fp}):
            return host_release._auto_drain_due(
                cfg(), None, [], "vm", hook=HOOK, control=control,
                listing=[], holds=holds or {}, now=NOW)

    def test_hysteresis_atteinte_ferme(self):
        self.assertTrue(self.due(footprint(NOW - 1800)))

    def test_hysteresis_imminente_ferme(self):
        # dans la marge `host_release_settle` : le passage suivant retire
        self.assertTrue(self.due(footprint(NOW - 1790)))

    def test_hote_au_repos_depuis_peu_reste_ouvert(self):
        self.assertFalse(self.due(footprint(NOW - 600)))

    def test_hote_occupe_reste_ouvert(self):
        self.assertFalse(self.due(footprint(None)))

    def test_preuve_illisible_ne_ferme_pas(self):
        self.assertFalse(self.due(footprint(NOW - 3600, unknown=["x"])))
        self.assertFalse(self.due(footprint(NOW - 3600), reading=False))

    def test_hote_de_base_ou_tenu_jamais_retire(self):
        self.assertFalse(self.due(footprint(NOW - 3600, capacity="baseline")))
        self.assertFalse(self.due(footprint(NOW - 3600), holds={"vm": {"x": 1}}))


class ScannerHookTest(unittest.TestCase):
    """(3) Le hook global d'une configuration ne rend retirable que l'hôte de
    ce runner : le notificateur du hub et le runner d'AG2 lisent AG1 pareil."""

    def test_hook_global_vaut_pour_son_hote_seulement(self):
        hub = cfg(host="hub", lifecycle_hook=HOOK)
        self.assertEqual(host_release._scanner_hook(hub, [], "hub"), HOOK)
        self.assertIsNone(host_release._scanner_hook(hub, [], "ag1"))
        ag2 = cfg(host="ag2")
        self.assertIsNone(host_release._scanner_hook(ag2, [], "ag1"))
        ag1 = cfg(host="ag1", lifecycle_hook=HOOK)
        self.assertEqual(host_release._scanner_hook(ag1, [], "ag1"), HOOK)

    def test_carte_host_et_carte_par_hote_valent_partout(self):
        card = types.SimpleNamespace(
            title="ag1", policy=types.SimpleNamespace(lifecycle_hook=HOOK))
        canon = types.SimpleNamespace(hosts=[card])
        for reader in ("hub", "ag2", "ag1"):
            self.assertEqual(
                host_release._scanner_hook(cfg(host=reader), [canon], "ag1"), HOOK)
        mapped = cfg(host="hub", lifecycle_hooks={"ag1": HOOK})
        self.assertEqual(host_release._scanner_hook(mapped, [], "ag1"), HOOK)
        # `hook_for` lui-même est inchangé pour le scanner
        self.assertEqual(host_release.hook_for(cfg(lifecycle_hook=HOOK), [], "ag1"),
                         HOOK)


class WindowTakeTest(_Lots):
    def setUp(self):
        super().setUp()
        # un hôte par test : la base du banc est partagée par la classe
        self.vm = "vm-" + self._testMethodName[len("test_"):]
        self.cfg = dataclasses.replace(
            self.cfg, lifecycle_hooks={self.vm: HOOK})

    def take_agents(self):
        return [row["agent"] for row in self.take()]

    def hosts(self):
        return host_release.adapter_lot_hosts(
            self.cfg, self.db, storage.of(self.db).operations.listing(),
            canons=[])

    def test_1_hors_fenetre_l_hote_a_hook_prend(self):
        self.agent("adapter1", team="nexlink", host=self.vm)
        lot = self.lot("travail", app="nexlink")

        self.assertNotIn(self.vm, self.hosts())
        self.assertEqual(self.take_agents(), ["adapter1"])
        self.assertEqual(work.get(self.db, lot["id"])["assignee"], "adapter1")

    def test_1_drainage_ferme_la_prise(self):
        self.agent("adapter1", team="nexlink", host=self.vm)
        lot = self.lot("travail", app="nexlink")
        storage.of(self.db).host_lifecycle.drain(
            self.vm, actor="human:test", close_claims=True)

        self.assertEqual(self.hosts().get(self.vm),
                         "host window open (draining)")
        self.assertEqual(self.take(), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_1_retrait_automatique_du_ferme_la_prise(self):
        self.agent("adapter1", team="nexlink", host=self.vm)
        self.agent("plain1", team="nexlink", host="vm-plain")
        self.lot("travail", app="nexlink")

        with mock.patch.object(host_release, "_auto_drain_due",
                               side_effect=lambda cfg, db, canons, host, **kw:
                               host == self.vm):
            self.assertEqual(self.hosts().get(self.vm),
                             "automatic withdrawal due")
            self.assertEqual(self.take_agents(), ["plain1"])

    def test_2_hote_reveille_par_8419_prend_le_lot(self):
        """Réveil → prise : l'hôte revenu (claims rouverts) prend le lot
        démarrable de son projet, qui ne reste pas libre pour un second
        retrait au repos."""
        self.agent("adapter1", team="nexlink", host=self.vm)
        api = storage.of(self.db).host_lifecycle
        api.drain(self.vm, actor="ameesh", automatic=True,
                  close_claims=True)
        # retour en cours, claims encore fermés : seule la sonde réclame
        self.db.execute("UPDATE host_lifecycle SET mode='returning',"
                        " claims_open=false WHERE host=%s", (self.vm,))
        lot = self.lot("lot démarrable non assigné", app="nexlink")
        self.assertEqual(self.take(), [])

        # `busy` acquitté, relevé frais : claims rouverts
        self.db.execute("UPDATE host_lifecycle SET claims_open=true"
                        " WHERE host=%s", (self.vm,))
        self.assertNotIn(self.vm, self.hosts())
        self.assertEqual(self.take_agents(), ["adapter1"])
        self.assertEqual(work.get(self.db, lot["id"])["assignee"], "adapter1")


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11822 : un staging ne retient plus le rallumage d'un hôte CI hors topologie.

Le 02/01/2027, paquet h-20270102-02 (run 53238966786) : plan-hotes retient
ameesh-ci-1, arrêtée ; son retour est demandé à 03:02:19Z. La séquence staging
ddf6c7d6 (2.65.0), bloquée sur ameesh-agents-3 à « redemarrer », retenait tout
allumage : `_tick_host` (branches `stopped` et `stopped in place`) appliquait
`staging_hold` sans regarder l'hôte, et le refus n'écrivait aucun motif.

Témoins : un hôte CI hors topologie démarre pendant un staging actif ; un hôte
CI de la topologie ou nommé par la séquence, une topologie vide, un état
illisible et un hôte d'agents restent retenus ; un allumage retenu écrit son
motif et son début sur la demande `busy`, lisibles dans `ameesh hosts`.
"""
from __future__ import annotations

import time
import uuid
from unittest import mock

from tests import test_5925_vm_adapter as agent_case
from tests import test_8422_ci_vm_adapter as ci_case
from ameesh import canon as canon_mod
from ameesh import host_idle, mesh_cli, release_cutoff, staging_watch
from ameesh import vm_adapter as vm
from ameesh.storage.postgres.vm_adapter import Queue

HOST = ci_case.HOST
TOPOLOGY = canon_mod.StagingTopology(
    hosts=("ameesh-agents-1", "ameesh-agents-3", "manaty-mesh-1"),
    agents=("ameesh-agents-1", "ameesh-agents-3"), server="manaty-mesh-1")


def running(db, test, hosts=None):
    """La séquence ddf6c7d6 en cours, bloquée sur ameesh-agents-3 ; un
    identifiant par test (le journal partagé refuse un identifiant repris)."""
    run = "ddf6c7d6-" + uuid.uuid4().hex[:8]
    snap = lambda state: dict(
        run=run, sha="b" * 40, state=state, started=1,
        deadline=time.time() + 600,
        hosts=hosts if hosts is not None else {
            "ameesh-agents-3": {"stage": "redemarrer"}})
    staging_watch.record(db, snap("running"), exclusive=True)
    test.addCleanup(staging_watch.record, db, snap("completed"))
    return run


class CiWakeDuringStagingTest(ci_case.CiDomainTest):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.db.execute("DELETE FROM host_lifecycle")
        self.control()
        self.db.execute(
            "UPDATE host_lifecycle SET hook_state='idle-drained',"
            "release_state='idle-drained' WHERE host=%s", (HOST,))
        self.seed_runner(online=False)
        self.seed_waiting_queue()
        self.provider = mock.Mock()
        self.provider.state.return_value = "stopped"
        self.provider.allowed.return_value = {"poweron", "poweroff"}
        self.observe("stopped", off_since=self.now - 7200)

    def tick(self, topology=TOPOLOGY):
        with mock.patch.object(vm.host_release, "_canon_read",
                               return_value=([object()], False)), \
                mock.patch.object(release_cutoff, "staging_topology_of",
                                  return_value=topology):
            return vm.tick_host(
                self.cfg, self.db, policy_ci(), HOST, self.provider,
                probe=mock.Mock(return_value=True))

    def busy(self):
        return next(row for row in Queue(self.db).pending_all(HOST)
                    if row["state"] == "busy")

    def assert_held(self, result):
        self.assertIn("staging", result)
        self.provider.action.assert_not_called()
        self.assertTrue(self.busy()["result"].startswith(vm.POWERON_HELD))

    def test_a_ci_host_outside_the_topology_starts(self):
        running(self.db, self)
        self.assertEqual(self.tick(), "starting")
        self.provider.action.assert_called_once_with(
            policy_ci()["targets"][HOST], "poweron")
        self.assertEqual(self.busy()["result"], vm.POWERON_SENT)

    def test_a_ci_host_outside_the_topology_starts_from_standby(self):
        running(self.db, self)
        self.provider.state.return_value = "stopped in place"
        self.assertEqual(self.tick(), "starting")
        self.provider.action.assert_called_once()

    def test_a_ci_host_of_the_topology_stays_held(self):
        running(self.db, self)
        topology = canon_mod.StagingTopology(hosts=TOPOLOGY.hosts + (HOST,),
                                             agents=TOPOLOGY.agents)
        self.assert_held(self.tick(topology=topology))

    def test_a_ci_host_named_by_the_sequence_stays_held(self):
        running(self.db, self, hosts={HOST: {"stage": "redemarrer"}})
        self.assert_held(self.tick())

    def test_an_empty_topology_still_holds(self):
        running(self.db, self)
        self.assert_held(self.tick(topology=canon_mod.StagingTopology()))

    def test_an_unreadable_staging_state_still_holds(self):
        with mock.patch.object(staging_watch, "active_run",
                               return_value={"state": "unknown",
                                             "reason": "staging history truncated"}):
            self.assert_held(self.tick())

    def test_the_held_reason_and_its_start_are_visible(self):
        run = running(self.db, self)
        motif = "staging in progress (%s, bbbbbbbbbbbb)" % run
        topology = canon_mod.StagingTopology()
        self.tick(topology=topology)
        first = self.busy()
        self.assertEqual(first["result"], vm.POWERON_HELD + motif)
        # Un tick suivant, même motif : le début n'avance pas.
        self.db.execute("UPDATE vm_adapter_requests SET updated_at=updated_at-interval '20 minutes' "
                        "WHERE host=%s AND state='busy'", (HOST,))
        self.tick(topology=topology)
        second = self.busy()
        self.assertEqual(second["result"], first["result"])
        self.assertAlmostEqual(second["updated_ts"], first["updated_ts"] - 1200, delta=1)
        control = Queue(self.db).control(HOST)
        reason, since = mesh_cli.vm_held_wake(self.db, HOST, control)
        self.assertEqual(reason, motif)
        self.assertAlmostEqual(since, second["updated_ts"], delta=1)
        footprint = dict(state="draining", capacity="burst", runs_source="A",
                         unknown=[], release=dict(state="idle-drained",
                                                  claims_open=False,
                                                  wake_held=reason, wake_held_ts=since))
        with mock.patch.object(host_idle, "cost_line", return_value=""):
            line = host_idle.line(footprint)
        self.assertIn("wake held for 12", line)
        self.assertIn("staging in progress (ddf6c7d6", line)


def policy_ci():
    return agent_case.policy(targets={HOST: ci_case.ci_target()})


class AgentWakeDuringStagingTest(agent_case.AdapterTest):
    """Un hôte d'agents, même hors topologie, reste retenu (garde inchangée)."""

    def test_an_agent_host_stays_held_with_its_reason(self):
        running(self.db, self)
        self.db.execute("UPDATE host_lifecycle SET return_requested_at=clock_timestamp()")
        self.provider.state.return_value = "stopped"
        self.observe_old("stopped")
        with mock.patch.object(release_cutoff, "staging_topology_of",
                               return_value=TOPOLOGY):
            result = self.tick()
        self.assertIn("staging in progress", result)
        self.provider.action.assert_not_called()
        busy = next(row for row in self.q.pending_all("burst")
                    if row["state"] == "busy")
        self.assertTrue(busy["result"].startswith(vm.POWERON_HELD))


def load_tests(loader, _tests, _pattern):
    """Seuls les témoins de ce lot : les tests hérités se jouent chez eux."""
    import unittest
    suite = unittest.TestSuite()
    for case in (CiWakeDuringStagingTest, AgentWakeDuringStagingTest):
        for name in sorted(vars(case)):
            if name.startswith("test"):
                suite.addTest(case(name))
    return suite

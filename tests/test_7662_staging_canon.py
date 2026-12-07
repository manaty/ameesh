# SPDX-License-Identifier: AGPL-3.0-only
"""#7662 : la séquence staging se lit au canon, jamais dans le cœur.

Les fiches `Host` déclarent ``staging: {order, kind}`` (canon §14) : trois VM
d'agents toujours requises, un serveur sans exécutant et le poste reportables,
le poste en dernier. Un profil nu ne déclare aucun hôte : ni déploiement ni
attestation par défaut.
"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from ameesh import canon, release_cutoff

from .test_canon import _TmpMixin, codes, write

HOSTE = """---
type: Host
title: %s
responsible: human:alice
staging:
  order: %d
  kind: %s
---
"""


class SequenceTest(_TmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.make_tmp()

    def host(self, title: str, order: int, kind: str) -> None:
        write(self.root, "hotes/%s.md" % title, HOSTE % (title, order, kind))

    def loaded(self):
        return canon.load(self.root, untrusted=True)

    def manaty(self):
        # L'ordre des fichiers ne dit rien : c'est `staging.order` qui classe.
        self.host("pc-smichea", 50, "workstation")
        self.host("manaty-mesh-1", 40, "server")
        self.host("ameesh-agents-2", 20, "agents")
        self.host("ameesh-agents-3", 30, "agents")
        self.host("ameesh-agents-1", 10, "agents")
        return canon.staging_topology([self.loaded()])

    def test_manaty_sequence_is_computed_from_the_host_cards(self):
        topology = self.manaty()
        self.assertEqual(topology.hosts, ("ameesh-agents-1", "ameesh-agents-2",
                                          "ameesh-agents-3", "manaty-mesh-1",
                                          "pc-smichea"))
        self.assertEqual(topology.agents, ("ameesh-agents-1", "ameesh-agents-2",
                                           "ameesh-agents-3"))
        self.assertEqual(topology.server, "manaty-mesh-1")
        self.assertEqual(topology.workstation, "pc-smichea")
        self.assertEqual(topology.vms, ("ameesh-agents-1", "ameesh-agents-2",
                                        "ameesh-agents-3", "manaty-mesh-1"))
        self.assertEqual(topology.reportable, {"manaty-mesh-1", "pc-smichea"})
        # Un poste reporté retire le poste de la preuve, pas une VM d'agents.
        self.assertEqual(topology.required({"pc-smichea"}),
                         ("ameesh-agents-1", "ameesh-agents-2",
                          "ameesh-agents-3", "manaty-mesh-1"))

    def test_a_stopped_burst_agent_is_reportable_with_its_proof_only(self):
        """#9984 : une VM d'agents `burst` arrêtée soldée est reportable avec le
        préfixe exact ; sans preuve, ou pour une VM `baseline`, jamais."""
        topology = canon.StagingTopology(
            hosts=("ag1", "ag2", "srv"), agents=("ag1", "ag2"), server="srv",
            burst=frozenset({"ag1"}))
        proof = {"raison": "burst idle-drained: stop request done"}
        self.assertTrue(topology.reports("ag1", proof))
        self.assertFalse(topology.reports("ag1", {"raison": "indisponible"}))
        self.assertFalse(topology.reports("ag2", proof))
        # Le serveur reste reportable sans preuve d'arrêt ; le détail (raison
        # non vide) est contrôlé par l'attestation.
        self.assertTrue(topology.reports("srv", {"raison": "sans acces root"}))

    def test_attestation_accepts_the_stopped_burst_agent_proof(self):
        sha = "a" * 40
        topology = canon.StagingTopology(
            hosts=("ag1", "srv"), agents=("ag1",), server="srv",
            burst=frozenset({"ag1"}))
        proof = {"raison": "burst idle-drained: stop request done"}
        data = {"sha": sha, "hotes": {"srv": {"actif": sha}},
                "reportes": {"ag1": proof}}
        self.assertTrue(release_cutoff._attestation_valid(data, sha, topology))
        # Le marqueur est la preuve : une simple indisponibilité est refusée,
        # et un report sans raison aussi.
        data["reportes"] = {"ag1": {"raison": "indisponible"}}
        self.assertFalse(release_cutoff._attestation_valid(data, sha, topology))
        data["reportes"] = {"ag1": {"raison": ""}}
        self.assertFalse(release_cutoff._attestation_valid(data, sha, topology))

    def test_an_empty_sequence_is_falsy(self):
        """#7662 : un objet vide ne vaut jamais un hôte dans un `or`."""
        self.assertFalse(canon.StagingTopology())
        self.assertTrue(self.manaty())

    def test_a_bare_canon_declares_no_staging_host_at_all(self):
        topology = canon.staging_topology([self.loaded()])
        self.assertEqual(topology.hosts, ())
        self.assertEqual(topology.agents, ())
        self.assertIsNone(topology.server)
        self.assertIsNone(topology.workstation)
        # Aucune preuve n'est acceptée pour une séquence vide, même complète.
        sha = "a" * 40
        with mock.patch.dict(os.environ, {"HOME": self.root}):
            folder = os.path.dirname(release_cutoff.attestation_path(sha))
            os.makedirs(folder, exist_ok=True)
            with open(release_cutoff.attestation_path(sha), "w",
                      encoding="utf-8") as fh:
                json.dump({"sha": sha, "hotes": {"a1": {"actif": sha}}}, fh)
            self.assertIsNone(
                release_cutoff.read_attestation(sha, topology=topology))
        # Et le déploiement refuse par un nom, avant tout geste.
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=self.root, target="main")
        with self.assertRaisesRegex(release_cutoff.ReleaseError,
                                    "no staging host declared in the canon"):
            release_cutoff.run_staging(project, sha, [], state_dir=self.root)

    def test_another_configured_canon_adds_no_staging_host(self):
        # L42 : seul le canon par défaut (celui du mesh) porte la séquence.
        other_root = self.make_tmp()
        write(other_root, "hotes/autre.md", HOSTE % ("autre", 10, "agents"))
        other = canon.load(other_root, untrusted=True)
        with mock.patch.object(canon, "load_configured",
                               return_value=[self.loaded(), other]):
            topology = release_cutoff.staging_topology_of(mock.Mock())
        self.assertEqual(topology.hosts, ())
        self.assertEqual(topology.agents, ())

    def test_validator_refuses_a_sequence_without_agents_vm(self):
        self.host("manaty-mesh-1", 40, "server")
        self.host("pc-smichea", 50, "workstation")
        self.assertIn("host-staging-no-agents",
                      codes(canon.validate(self.loaded())))

    def test_validator_refuses_duplicate_server_or_workstation(self):
        self.host("a1", 10, "agents")
        self.host("s1", 40, "server")
        self.host("s2", 45, "server")
        self.host("poste", 50, "workstation")
        self.assertIn("host-staging-duplicate",
                      codes(canon.validate(self.loaded())))

    def test_validator_refuses_a_workstation_before_another_host(self):
        self.host("a1", 10, "agents")
        self.host("poste", 20, "workstation")
        self.host("s1", 40, "server")
        findings = canon.validate(self.loaded())
        self.assertIn("host-staging-order", codes(findings))

    def test_the_staging_block_shape_is_validated(self):
        write(self.root, "hotes/ordre.md", """---
type: Host
title: ordre
responsible: human:alice
staging:
  order: -1
  kind: poste
  couleur: rouge
---
""")
        findings = canon.validate(self.loaded())
        self.assertIn("host-staging-invalid", codes(findings))
        self.assertIn("host-staging-unknown", codes(findings, "warning"))

    def test_an_empty_project_sequence_falls_back_to_the_database_canon(self):
        """#7662 B : un projet au profil nu retombe sur le canon de la base."""
        topology = self.manaty()
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=self.root, target="main")
        sha = "a" * 40
        with mock.patch.object(release_cutoff, "topology_for",
                               return_value=topology) as fallback, \
             mock.patch.object(release_cutoff, "read_attestation",
                               return_value={"sha": sha}) as read, \
             mock.patch.object(release_cutoff, "staging_local_host",
                               return_value="ameesh-agents-1"):
            release_cutoff.maybe_staging(project, sha, [], self.root)
        fallback.assert_called_once()
        self.assertIs(read.call_args.args[2], topology)

    def test_the_project_carries_the_canon_sequence(self):
        topology = self.manaty()
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=self.root, target="main")
        cfg = mock.Mock()
        with mock.patch.object(canon, "load_configured",
                               return_value=[self.loaded()]):
            filled = release_cutoff.with_staging_topology(cfg, project)
        self.assertEqual(filled.staging_topology, topology)
        self.assertEqual(project.staging_topology.hosts, ())  # jamais muté


class AccountHoldersTest(_TmpMixin, unittest.TestCase):
    """#9737 : `account_holders` d'une fiche Host, source relue du titulaire."""

    def setUp(self) -> None:
        self.root = self.make_tmp()

    def card(self, block: str):
        write(self.root, "hotes/h1.md", "---\ntype: Host\ntitle: h1\n"
              "responsible: human:alice\n%s---\n" % block)
        return canon.load(self.root, untrusted=True)

    def test_holders_are_read_per_harness_and_account(self):
        loaded = self.card("account_holders:\n  claude:\n    primaire: human:alice\n")
        host = loaded.host("h1")
        self.assertEqual(host.account_holder("claude", "primaire"), "human:alice")
        self.assertIsNone(host.account_holder("codex", "primaire"))
        self.assertNotIn("host-account-holders-invalid", codes(canon.validate(loaded)))

    def test_a_malformed_block_declares_no_holder(self):
        for block in ("account_holders: [human:alice]\n",
                      "account_holders:\n  claude:\n    primaire: alice\n",
                      "account_holders:\n  claude:\n    a: human:alice\n    b: agent:x\n"):
            with self.subTest(block=block):
                loaded = self.card(block)
                self.assertIsNone(loaded.host("h1").account_holders)
                self.assertIn("host-account-holders-invalid", codes(canon.validate(loaded)))


if __name__ == "__main__":
    unittest.main()

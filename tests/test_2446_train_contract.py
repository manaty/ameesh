# SPDX-License-Identifier: AGPL-3.0-only
"""#2446 : le contrat CI du train est celui du portier et de la suite courants.

Un nom de job conservé ne prouve rien si le workflow, le portier ou le
planificateur a changé : ce témoin refuse un contrat dont un blob audité ne
correspond plus au commit. Toute modification de ces sources demande donc un
nouveau contrat audité (et ses deux familles de relecture).

#3198 : la suite complète sous macOS a quitté `tests.yml` pour `macos.yml`
(nocturne et `ci-macos`, hors du chemin du paquet) ; elle n'est donc pas une
source de ce contrat. Le job `plateforme macOS` qu'il exige est le verdict
court L63/L66 resté dans `tests.yml`.
"""
from __future__ import annotations

import os
import re
import unittest

from ameesh import plan_git, train_contracts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ContractTest(unittest.TestCase):
    def test_packet_gate_and_suite_blobs_are_the_current_ones(self):
        contract, = train_contracts.ameesh()
        self.assertEqual(contract.path, ".github/workflows/paquet.yml")
        self.assertEqual(contract.event, "push")
        self.assertEqual(contract.called, ".github/workflows/tests.yml")
        paths = [path for path, _blob in contract.sources]
        self.assertIn(".github/workflows/paquet.yml", paths)
        self.assertIn(".github/workflows/tests.yml", paths)
        # #8208 : la prévalidation de gel exécute un instantané (commit sans
        # parent) dont l'arbre est celui de la tête ; `HEAD:` y désigne
        # l'instantané, pas le commit annoncé. On lit donc le contenu de
        # l'arbre, seule chose que la CI exécute (`git hash-object`, comme
        # `train_contracts.stale_pins`).
        for path, blob in contract.sources:
            with self.subTest(path=path):
                self.assertEqual(plan_git._out(ROOT, "hash-object", "--", path), blob)

    def test_full_packet_matrix_and_aggregate_are_required(self):
        contract, = train_contracts.ameesh()
        jobs = set(contract.jobs)
        self.assertIn("tests", jobs)
        self.assertIn("plan", jobs)
        self.assertIn("plateforme macOS", jobs)
        # #6880 : la flotte est à 8 vCPU par hôte, psycopg passe à 12 parts.
        self.assertEqual({job for job in jobs if job.startswith("psycopg ")},
                         {"psycopg %d/12" % n for n in range(1, 13)})
        # #8436 : 12 + 12 = 24 jobs, le pool des 24 runners.
        self.assertEqual({job for job in jobs if job.startswith("psql ")},
                         {"psql %d/12" % n for n in range(1, 13)})

    def test_required_jobs_match_workflow_display_names(self):
        contract, = train_contracts.ameesh()
        with open(os.path.join(ROOT, contract.called), encoding="utf-8") as f:
            workflow = f.read()
        names = set(re.findall(r"^    name: (.+)$", workflow, re.MULTILINE))
        for job in contract.jobs:
            if re.fullmatch(r"(?:psycopg|psql) \d+/12", job):
                driver = job.split()[0]
                self.assertIn(f"{driver} ${{{{ matrix.part }}}}/${{{{ needs.plan.outputs.{driver}_parts }}}}", names)
            elif job == "tests":
                self.assertTrue(any("|| 'tests')" in name for name in names))
            else:
                self.assertIn(job, names)

    def test_the_aggregate_classifier_is_a_packet_proof_source(self):
        # #3251 : la sémantique de l'agrégat `tests` vit dans
        # scripts/ci-agregat.py ; un paquet ne peut pas la déplacer sans un
        # nouveau contrat audité.
        contract, = train_contracts.ameesh()
        self.assertIn("scripts/ci-agregat.py",
                      [path for path, _blob in contract.sources])

    def test_the_part_execution_wrapper_is_a_packet_proof_source(self):
        # #5742 B2 : ce wrapper peut décider de ne pas exécuter la commande.
        contract, = train_contracts.ameesh()
        self.assertIn("scripts/ci-test-space.py", dict(contract.sources))

    def test_the_full_macos_suite_is_not_a_packet_proof_source(self):
        # #3198 : la suite complète macOS (macos.yml) est nocturne et
        # `ci-macos`, hors du chemin du paquet ; le contrat ne l'épingle pas.
        contract, = train_contracts.ameesh()
        self.assertNotIn(".github/workflows/macos.yml",
                         [path for path, _blob in contract.sources])


if __name__ == "__main__":
    unittest.main()

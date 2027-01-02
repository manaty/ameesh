# SPDX-License-Identifier: AGPL-3.0-only
"""#11813 — un numéro de migration en retard est écarté avant la composition.

Constat h-20270102-02 (02/01, 01:53–02:28Z) : #11708 apportait
`0676_work_open_cap_overflow.sql` alors que `main` était à 0678. Le projet
ameesh ne déclare pas `migrations` dans `radar.projects` : `paquet-candidats`
ne lisait donc ni collisions ni trous (#4429, #7007) et gardait #11708 prêt.
La composition a été testée 35 min, poussée, puis le gel du porteur #11802 a
refusé `migration-gap` (`freeze_checks.migration_gap`, qui résout lui-même la
disposition). `freeze_carrier` en faisait un `PaquetAutoError` : rc 1, et le
tic a ouvert le lot d'empreinte §16 #11813 (récidive de #11693).

Attendu : (1) sans déclaration, le répertoire des migrations lu par les
candidats est celui de la disposition résolue, comme au gel ; une
déclaration garde la priorité. (2) Un refus de gel `migration-gap` au porteur
est un rouge de composition (rc 5, #6272), pas une panne du composeur ;
une migration illisible (`checks-incomplete`) reste rc 1.
"""
from __future__ import annotations

import pathlib
import subprocess
import types
import unittest
from unittest import mock

from ameesh import migrations, packet_candidates
from tests.test_4304_paquet_poussee_precoce import paquet_auto

ROOT = pathlib.Path(__file__).resolve().parents[1]

MIGRATION_GAP = (
    "warning: unknown actor: no identity bound to this session\n"
    "error: freeze refused (migration-gap): migration "
    "src/ameesh/migrations/0676_work_open_cap_overflow.sql: number 676 is at "
    "or below main (678): renumber above the target head, reserve, freeze "
    "again\nfix the lot and freeze again; to freeze anyway: "
    '--no-static-checks "<reason>" (written in the milestone note)\n')

MIGRATION_HOLE = (
    "error: freeze refused (migration-gap): migration "
    "src/ameesh/migrations/0681_x.sql: number 681 leaves a gap after main "
    "(678), missing 679: renumber, reserve, freeze again\n")

MIGRATIONS_UNREADABLE = (
    "error: freeze refused (checks-incomplete): migrations of main cannot be "
    "read: git ls-tree: fatal\n")


def _proc(rc: int, out: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout=b"", stderr=out.encode())


class CandidatsMigrationDirectoryTest(unittest.TestCase):
    def test_undeclared_project_uses_resolved_layout(self) -> None:
        project = types.SimpleNamespace(migrations=None, github="manaty/ameesh")
        layout = migrations.Layout("manaty/ameesh", "src/ameesh/migrations/", 4)
        self.assertEqual(packet_candidates._migration_directory(project, layout),
                         "src/ameesh/migrations")

    def test_declared_directory_wins(self) -> None:
        project = types.SimpleNamespace(migrations="supabase/migrations")
        layout = migrations.Layout("o/r", "autre/migrations", 4)
        self.assertEqual(packet_candidates._migration_directory(project, layout),
                         "supabase/migrations")

    def test_nothing_declared_nor_resolved_reads_nothing(self) -> None:
        project = types.SimpleNamespace(migrations="")
        self.assertEqual(packet_candidates._migration_directory(project), "")
        self.assertEqual(packet_candidates._migration_directory(project, None), "")

    def test_this_repository_infers_its_directory(self) -> None:
        # la disposition que les candidats reçoivent pour ameesh sans déclaration
        layout = migrations.inferred_layout(str(ROOT), "manaty/ameesh")
        self.assertIsNotNone(layout)
        self.assertEqual(layout.directory.strip("/"), "src/ameesh/migrations")

    def test_behind_number_is_excluded_once_directory_is_read(self) -> None:
        # le cas h-20270102-02 : 676 sur une cible à 678
        causes = packet_candidates.migration_gap_causes(
            678, 679, {676: ["src/ameesh/migrations/0676_x.sql"]}, "main")
        self.assertEqual([c["case"] for c in causes], ["behind"])


class GelMigrationGapCompositionTest(unittest.TestCase):
    def _freeze(self, rc: int, out: str) -> str:
        with mock.patch.object(paquet_auto, "run_command",
                               return_value=_proc(rc, out)):
            return paquet_auto.freeze_carrier(
                pathlib.Path("."), 11802, "c" * 40, "note")

    def test_behind_migration_is_composition_red(self) -> None:
        with self.assertRaises(paquet_auto.CompositionRed) as caught:
            self._freeze(1, MIGRATION_GAP)
        self.assertIn("#11802", str(caught.exception))
        self.assertIn("migration-gap", str(caught.exception))

    def test_gap_migration_is_composition_red(self) -> None:
        with self.assertRaises(paquet_auto.CompositionRed):
            self._freeze(1, MIGRATION_HOLE)

    def test_unreadable_migrations_stay_composer_failure(self) -> None:
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            self._freeze(1, MIGRATIONS_UNREADABLE)
        self.assertNotIsInstance(caught.exception, paquet_auto.CompositionRed)


if __name__ == "__main__":
    unittest.main()

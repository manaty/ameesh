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
from tests import test_7007_migration_gap as banc_7007

MIG = banc_7007.MIG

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


class _Registry:
    def __init__(self, rows=None, error=None):
        self.rows, self.error, self.asked = rows or [], error, []

    def for_target(self, repository, branch):
        self.asked.append((repository, branch))
        if self.error:
            raise self.error
        return self.rows


class ReservationsFillGapsTest(unittest.TestCase):
    """Répertoire non déclaré (ameesh) : les candidats jugent comme le gel.

    Le banc git de #7007 (`main` à 0780, 0782), sans rejouer ses tests."""

    setUp = banc_7007.MigrationGapTest.setUp
    branch = banc_7007.MigrationGapTest.branch
    gaps = banc_7007.MigrationGapTest.gaps

    def inferred(self, sources, registry):
        candidates = [{
            "work_item": lot, "ready": True, "error": "", "causes": [],
            "source": tip, "files": [], "priority": 2,
            "created_ts": float(lot)} for lot, tip in sources]
        store = types.SimpleNamespace(migration_reservations=registry)
        with mock.patch.object(packet_candidates.storage, "of",
                               return_value=store):
            packet_candidates._migration_collisions(
                object(), candidates, where=self.repo, package_base=self.base,
                directory=MIG, slug="manaty/ameesh", target_branch="origin/main",
                reservations_fill_gaps=True)
        return {entry["work_item"]: entry for entry in candidates}

    def test_behind_number_is_excluded(self) -> None:
        # h-20270102-02 : 0676 sur une cible à 0678 (ici 781 sur 782)
        tip = self.branch(11708, {MIG + "/0781_late.sql": "-- 781\n"})
        entry = self.inferred([(11708, tip)], _Registry())[11708]
        self.assertFalse(entry["ready"])
        (cause,) = self.gaps(entry)
        self.assertEqual((cause["case"], cause["number"]), ("behind", 781))

    def test_active_reservation_fills_the_gap(self) -> None:
        # 783 réservé par un autre lot, pas prêt : 784 reste prêt, comme au gel
        tip = self.branch(11708, {MIG + "/0784_next.sql": "-- 784\n"})
        registry = _Registry([{"number": 783, "work_item_id": 11711}])
        entry = self.inferred([(11708, tip)], registry)[11708]
        self.assertTrue(entry["ready"], entry["causes"])
        self.assertEqual(registry.asked, [("github.com/manaty/ameesh", "main")])

    def test_unreserved_gap_is_still_excluded(self) -> None:
        tip = self.branch(11708, {MIG + "/0785_far.sql": "-- 785\n"})
        registry = _Registry([{"number": 783, "work_item_id": 11711}])
        entry = self.inferred([(11708, tip)], registry)[11708]
        self.assertFalse(entry["ready"])
        (cause,) = self.gaps(entry)
        self.assertEqual((cause["case"], cause["missing"]), ("gap", 784))

    def test_unreadable_registry_puts_the_lot_in_error(self) -> None:
        tip = self.branch(11708, {MIG + "/0784_next.sql": "-- 784\n"})
        entry = self.inferred([(11708, tip)],
                              _Registry(error=RuntimeError("base")))[11708]
        self.assertFalse(entry["ready"])
        self.assertIn("migration reservations", entry["error"])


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

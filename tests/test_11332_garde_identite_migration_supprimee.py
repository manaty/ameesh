# SPDX-License-Identifier: AGPL-3.0-only
"""#11332 — une migration supprimée du diff gelé n'ajoute aucune colonne.

`AMEESH_FREEZE_PATHS` porte tous les chemins du diff, suppressions comprises
(#5427). La garde des colonnes d'identité (#4299/#8387) ouvrait chacun : une
migration retirée (le revert #11331 retire 0673) rougissait le gel en
« cannot read » (sortie 2). Un fichier absent de l'arbre contrôlé n'ajoute
aucune colonne : il est ignoré. Un chemin présent mais illisible reste un
doute, donc un refus.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from ameesh import freeze_checks
from tests.test_8387_gel_contrats_negatifs import FreezeTree, guard

MIGRATION = "src/ameesh/migrations/0099_test.sql"


class MigrationFilesTest(unittest.TestCase):

    def test_une_migration_absente_de_l_arbre_est_ignoree(self):
        root = tempfile.mkdtemp(prefix="ameesh-11332-")
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "src", "ameesh", "migrations"))
        with open(os.path.join(root, *MIGRATION.split("/")), "w") as handle:
            handle.write("")
        paths = [MIGRATION, "src/ameesh/migrations/0673_retiree.sql"]
        self.assertEqual(guard.migration_files(root, paths), [MIGRATION])

    def test_un_chemin_douteux_refuse_meme_absent(self):
        with self.assertRaises(guard.GuardError):
            guard.migration_files("/nonexistent",
                                  ["src/ameesh/migrations/../x.sql"])

    def test_un_chemin_present_mais_illisible_refuse(self):
        root = tempfile.mkdtemp(prefix="ameesh-11332-")
        self.addCleanup(shutil.rmtree, root, True)
        # un répertoire au nom de migration : présent, illisible comme fichier
        os.makedirs(os.path.join(root, *MIGRATION.split("/")))
        with self.assertRaises(guard.GuardError):
            guard.check(root, [MIGRATION], guard.re.compile("x"), set())


class FreezeTest(unittest.TestCase):

    def setUp(self) -> None:
        self.tree = FreezeTree()
        self.addCleanup(self.tree.cleanup)
        self.tree.agent_rename_stub()

    def test_un_diff_qui_supprime_une_migration_reste_vert(self):
        self.tree.migration(
            "ALTER TABLE work_items ADD COLUMN planned_by text;\n")
        self.tree.commit()
        os.remove(os.path.join(self.tree.root, *MIGRATION.split("/")))
        sha = self.tree.commit()
        result = freeze_checks.run(self.tree.root, sha, gate=[],
                                   paths=[MIGRATION])
        self.assertEqual(result["result"], "green")

    def test_une_suppression_ne_masque_pas_une_migration_ajoutee(self):
        self.tree.migration(
            "ALTER TABLE work_items ADD COLUMN planned_by text;\n")
        self.tree.commit()
        os.remove(os.path.join(self.tree.root, *MIGRATION.split("/")))
        added = "src/ameesh/migrations/0100_ajout.sql"
        self.tree.write(added,
                        "ALTER TABLE work_items ADD COLUMN approved_by text;\n")
        sha = self.tree.commit()
        with self.assertRaises(freeze_checks.Refused) as caught:
            freeze_checks.run(self.tree.root, sha, gate=[],
                              paths=[MIGRATION, added])
        self.assertEqual(caught.exception.cause, "checks-red")
        self.assertIn("work_items.approved_by", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

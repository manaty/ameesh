# SPDX-License-Identifier: AGPL-3.0-only
"""#10900 — l'allocateur de migration lit la même source que la porte
`migration-gap` : la branche cible et ses réservations actives, et propose le
plus petit numéro que la porte accepterait.

Témoin de l'incident : cible `develop` à 853, réservations actives 854..860,
861 libre ; une branche non fusionnée porte 864. L'ancien scan toutes branches
proposait 865 (refusé par la porte : « missing 861 ») ; l'allocateur doit
rendre 861 et le gel passer sans trou. Un numéro exact (`--number`) reste
inchangé : il lit la cible seule et refuse un numéro déjà réservé.
"""
from __future__ import annotations

import os
import subprocess

from ameesh import freeze_checks, migration_reservations, work

from .support import PgTestCase
from .test_l122_numeros_de_migration import (
    NEXLINK, _commit, _declare, _depot, _git,
)


class AllocateurMigrationGapTest(PgTestCase):
    def setUp(self):
        super().setUp()
        # Cible develop à 853 ; une branche non fusionnée porte 864 : elle ne
        # doit plus compter dans l'allocation (#2620, #10900).
        self.repo = _depot(os.path.join(self.tmp, "nexlink"), "manaty/nexlink",
                           NEXLINK.directory, ["853_base.sql"],
                           {"agent/autre": ["864_autre.sql"]})
        _git(self.repo, "config", "ameesh.target", "develop")
        self.cfg = _declare(
            self.db, self.cfg,
            nexlink=(self.repo, "manaty/nexlink", NEXLINK.directory))
        self.holder = self._lot("témoin", 1)
        work.set_branch(self.db, self.holder["id"], "lot/temoin", "develop", actor="dev")
        # Réservations actives 854..860 d'un autre lot : la porte les voit
        # combler le trou au-dessus de 853.
        for number in range(854, 861):
            work.reserve_migration(self.db, self.holder["id"], number, repo=self.repo,
                                   cfg=self.cfg, actor="dev")

    def _lot(self, title, n):
        return work.add(self.db, title=title, issue_ref="manaty/nexlink#%d" % n,
                        actor="mesh-design")

    def _branch_lot(self, title, n):
        lot = self._lot(title, n)
        work.set_branch(self.db, lot["id"], "lot/10900-%d" % n, "develop", actor="dev")
        return lot

    def test_allocateur_rend_861_et_le_gel_passe(self):
        """Incident : 853 + réservations 854..860 → 861, pas 865."""
        lot = self._branch_lot("allocateur", 10)
        got = work.reserve_migration(self.db, lot["id"], repo=self.repo,
                                     cfg=self.cfg, actor="dev")
        self.assertEqual((got["migration"], got["migration_repo"]), (861, "manaty/nexlink"))
        self.assertEqual(got["migration_file"], "supabase/migrations/861_<name>.sql")

        # Le gel du lot avec sa migration 861 ne laisse aucun trou : les
        # réservations 854..860 comblent le run au-dessus de la cible.
        _git(self.repo, "checkout", "-qb", "lot/10900", "develop")
        _commit(self.repo, NEXLINK.directory, "861_nouvelle.sql", "lot 861")
        sha = subprocess.check_output(
            ["git", "-C", self.repo, "rev-parse", "HEAD"], text=True).strip()
        item = work.get(self.db, lot["id"])
        paths = freeze_checks.changed_paths(self.cfg, item, self.repo, sha)
        self.assertIsNotNone(paths)
        self.assertIsNone(freeze_checks.migration_gap(
            self.cfg, item, self.repo, sha, db=self.db, lot=lot["id"], paths=paths))

    def test_plus_petit_libre_au_dessus_de_la_cible(self):
        """Le suivant prend 862 ; libérer 855 rouvre le plus petit trou 855."""
        first = self._branch_lot("premier", 11)
        self.assertEqual(work.reserve_migration(
            self.db, first["id"], repo=self.repo, cfg=self.cfg, actor="dev")["migration"], 861)
        second = self._lot("second", 12)
        self.assertEqual(work.reserve_migration(
            self.db, second["id"], repo=self.repo, cfg=self.cfg, actor="dev")["migration"], 862)
        work.reserve_migration(self.db, self.holder["id"], 855, release=True,
                               repo=self.repo, cfg=self.cfg, actor="dev")
        third = self._lot("troisieme", 13)
        self.assertEqual(work.reserve_migration(
            self.db, third["id"], repo=self.repo, cfg=self.cfg, actor="dev")["migration"], 855)

    def test_scalaire_d_une_autre_cible_est_saute_et_creneau_aligne(self):
        """B (impl-11, auditeur) : `work_items_migration_repo_idx` (0390) est
        global au dépôt ; un scalaire 861 tenu sur `main` ne doit pas faire
        boucler l'allocation `develop` sur 861. Le créneau `default` du lot
        alloué suit la cible lue (develop), même si le lot n'a pas de
        `branch_target` enregistrée."""
        _git(self.repo, "branch", "main", "develop")
        other = self._branch_lot("main-861", 30)
        work.set_branch(self.db, other["id"], "lot/main-861", "main", actor="dev")
        self.assertEqual(work.reserve_migration(
            self.db, other["id"], 861, repo=self.repo, cfg=self.cfg,
            actor="dev")["migration"], 861)
        # Lot sans branch_target : la cible develop vient de `ameesh.target`.
        lot = self._lot("develop-spans-scalar", 31)
        got = work.reserve_migration(self.db, lot["id"], repo=self.repo,
                                     cfg=self.cfg, actor="dev")
        self.assertEqual((got["migration"], got["migration_repo"]), (862, "manaty/nexlink"))
        rows = migration_reservations.listing(self.db, lot["id"])
        default = next(row for row in rows if row["slot"] == "default")
        self.assertEqual((default["number"], default["target"]["branch"]), (862, "develop"))

    def test_allocation_sans_cible_declaree_refuse(self):
        """Même résolution de cible que `--number` (#2620, #2660) : sans cible
        déclarée, on refuse plutôt que de lire `origin/HEAD` ou toutes les
        branches."""
        _git(self.repo, "config", "--unset", "ameesh.target")
        lot = self._lot("sans cible", 30)
        with self.assertRaises(work.WorkError) as ctx:
            work.reserve_migration(self.db, lot["id"], repo=self.repo,
                                   cfg=self.cfg, actor="dev")
        self.assertIn("no target branch", str(ctx.exception))
        self.assertIn("#2620", str(ctx.exception))
        self.assertIsNone(work.get(self.db, lot["id"])["migration"])

    def test_numero_exact_inchange(self):
        """`--number` lit la cible seule et garde ses refus de réservation."""
        lot = self._branch_lot("exact", 20)
        # 853 est sur la cible : refus.
        with self.assertRaises(work.WorkError) as ctx:
            work.reserve_migration(self.db, lot["id"], 853, repo=self.repo,
                                   cfg=self.cfg, actor="dev")
        self.assertIn("already in manaty/nexlink", str(ctx.exception))
        # 854 est réservé par un autre lot : refus nommant le détenteur.
        with self.assertRaises(work.WorkError) as ctx:
            work.reserve_migration(self.db, lot["id"], 854, repo=self.repo,
                                   cfg=self.cfg, actor="dev")
        self.assertIn("lot #%d" % self.holder["id"], str(ctx.exception))
        # 861 est libre sur la cible et sans réservation : accepté, comme
        # pendant l'incident (#2620 inchangé). 864 n'existe que sur une
        # branche non fusionnée : accepté aussi.
        self.assertEqual(work.reserve_migration(
            self.db, lot["id"], 861, repo=self.repo, cfg=self.cfg,
            actor="dev")["migration"], 861)
        other = self._branch_lot("exact-branche", 21)
        self.assertEqual(work.reserve_migration(
            self.db, other["id"], 864, repo=self.repo, cfg=self.cfg,
            actor="dev")["migration"], 864)

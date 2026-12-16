# SPDX-License-Identifier: AGPL-3.0-only
"""#10334 — le gel refuse une migration qui laisse un trou après la cible.

Constat auditeur (#252985) : la contiguïté des numéros de migration n'était
vérifiée qu'au train (`migration-gap`, #7007). Nexlink #10291 a été éjecté
deux fois pour un trou, et #10313 (P1, move prod) n'a pas été composé pendant
~1 h 30. Le gel applique la même qualification, seul porteur contre la tête de
sa cible, avant la relecture.

Témoins : 832 sur develop à 829 est refusé avec le premier numéro manquant, le
remède et l'échappatoire ; 830, ou 830 et 831, sont admis ; un numéro à ou sous
la tête est refusé ; un `.sql` numéroté hors d'un dossier `migrations` ne
refuse rien ; le contrôle passe aussi quand le dépôt est nu (disposition
illisible, répertoires lus dans le diff). B auditeur : une réservation active
d'un autre lot comble son trou (A réserve 830, B gèle 831), mais pas un trou
plus bas, et la réservation du lot lui-même ne comble pas son propre trou.
B cx2 : dans le repli sans layout (dépôt nu), un chemin déjà atterri sur la
cible depuis la base commune n'est pas une migration ajoutée.
B auditeur/cx2 : dans ce repli, la branche cible n'est pas écrasée par le
dictionnaire des migrations ; le détail nomme `develop` et une réservation
active d'un autre lot comble le trou, même en dépôt nu.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import freeze_checks

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
#: Nexlink : migrations à trois chiffres, sur `develop`
MIG = "supabase/migrations"
ITEM = {"id": 10334, "branch_target": "develop"}


def _git(root: str, *args: str) -> str:
    return subprocess.run(["git", "-C", root, *args], check=True, env=ENV,
                          capture_output=True, text=True).stdout.strip()


def _commit(root: str, files: dict[str, str], message: str = "c") -> str:
    for path, text in files.items():
        full = os.path.join(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def registry(rows: list[dict]) -> SimpleNamespace:
    """Le registre de réservations simulé : `for_target` rend `rows`."""
    return SimpleNamespace(migration_reservations=SimpleNamespace(
        for_target=mock.Mock(return_value=list(rows))))


class GelMigrationGapTest(unittest.TestCase):
    """Une cible `develop` à 829 ; les branches de lot ajoutent au-dessus."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10334-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "develop")
        _git(self.repo, "config", "user.name", "banc")
        _git(self.repo, "config", "user.email", "banc@example.invalid")
        _git(self.repo, "config", "commit.gpgsign", "false")
        # le slug GitHub porte le registre des réservations (#4430)
        _git(self.repo, "remote", "add", "origin",
             "https://github.com/manaty/nexlink.git")
        _commit(self.repo, {MIG + "/829_base.sql": "-- 829\n"}, "cible : 829")
        _git(self.repo, "switch", "-q", "-c", "lot/test", "develop")

    def lot(self, files: dict[str, str]) -> str:
        return _commit(self.repo, files, "lot")

    def gap(self, sha: str, *, repo: str | None = None,
            db: SimpleNamespace | None = None) -> str | None:
        root = repo or self.repo
        paths = freeze_checks.changed_paths(None, ITEM, root, sha)
        if db is None:
            return freeze_checks.migration_gap(None, ITEM, root, sha, paths=paths)
        with mock.patch("ameesh.storage.of", return_value=db):
            return freeze_checks.migration_gap(
                None, ITEM, root, sha, db=object(), lot=ITEM["id"], paths=paths)

    def before(self, sha: str, *, repo: str | None = None,
               db: SimpleNamespace | None = None) -> mock.Mock:
        root = repo or self.repo
        patched = (mock.patch("ameesh.storage.of", return_value=db)
                   if db is not None else contextlib.nullcontext())
        with mock.patch("ameesh.work.get", return_value=dict(ITEM)), \
                mock.patch.object(freeze_checks, "run",
                                  return_value={"result": "none"}) as run, patched:
            freeze_checks.before_freeze(
                None, object() if db is not None else None, ITEM["id"], sha,
                repo=root, say=lambda *_: None)
        return run

    def test_832_on_develop_at_829_is_refused(self) -> None:
        """Le cas #10313 : 832 sur une cible à 829 (830 et 831 manquent)."""
        sha = self.lot({MIG + "/832_initial.sql": "-- 832\n"})
        detail = self.gap(sha)
        self.assertIsNotNone(detail)
        self.assertIn("832", detail)
        self.assertIn("develop", detail)
        self.assertIn("829", detail)
        self.assertIn("missing 830", detail)
        self.assertIn("renumber", detail)
        self.assertIn("reserve", detail)
        self.assertIn("freeze again", detail)
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.before(sha)
        self.assertEqual(caught.exception.cause, "migration-gap")
        self.assertIn("832_initial.sql", str(caught.exception))
        self.assertIn("missing 830", str(caught.exception))
        self.assertIn("--no-static-checks", str(caught.exception))

    def test_an_exhausted_freeze_budget_still_refuses_a_migration_gap(self) -> None:
        """#10687 B (claude) : un budget de gel épuisé ne saute plus
        `migration-gap`, garde déterministe sans script ; il ne saute que le
        script et ses entrées."""
        from ameesh.deadline import Deadline
        sha = self.lot({MIG + "/832_initial.sql": "-- 832\n"})
        with mock.patch("ameesh.work.get", return_value=dict(ITEM)), \
                mock.patch.object(freeze_checks, "run") as run:
            with self.assertRaises(freeze_checks.Refused) as caught:
                freeze_checks.before_freeze(
                    None, None, ITEM["id"], sha, repo=self.repo,
                    deadline=Deadline(0.0), say=lambda *_: None)
        self.assertEqual(caught.exception.cause, "migration-gap")
        self.assertIn("missing 830", str(caught.exception))
        run.assert_not_called()

    def test_contiguous_number_is_admitted(self) -> None:
        sha = self.lot({MIG + "/830_contiguous.sql": "-- 830\n"})
        self.assertIsNone(self.gap(sha))
        run = self.before(sha)
        run.assert_called_once()

    def test_two_contiguous_numbers_are_admitted(self) -> None:
        sha = self.lot({MIG + "/830_a.sql": "-- 830\n",
                        MIG + "/831_b.sql": "-- 831\n"})
        self.assertIsNone(self.gap(sha))
        self.before(sha)

    def test_a_number_at_or_below_the_head_is_refused(self) -> None:
        sha = self.lot({MIG + "/829_again.sql": "-- 829 bis\n"})
        detail = self.gap(sha)
        self.assertIsNotNone(detail)
        self.assertIn("at or below develop (829)", detail)
        self.assertIn("renumber above the target head", detail)
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.before(sha)
        self.assertEqual(caught.exception.cause, "migration-gap")

    def test_a_numbered_sql_outside_migrations_is_ignored(self) -> None:
        sha = self.lot({"deploy/0832_seed.sql": "-- pas une migration\n"})
        self.assertIsNone(self.gap(sha))
        self.before(sha)

    def test_no_migration_in_the_diff_runs_nothing(self) -> None:
        sha = self.lot({"docs/note.md": "x\n"})
        self.assertIsNone(self.gap(sha))
        self.before(sha)

    def test_a_reservation_by_another_lot_fills_the_gap(self) -> None:
        """B gèle 831, A réserve 830 : le paquet comblera le trou (B auditeur)."""
        sha = self.lot({MIG + "/831_b.sql": "-- 831\n"})
        store = registry([{"work_item_id": 9001, "number": 830},
                          {"work_item_id": ITEM["id"], "number": 831}])
        self.assertIsNone(self.gap(sha, db=store))
        store.migration_reservations.for_target.assert_called_once_with(
            "github.com/manaty/nexlink", "develop")
        run = self.before(sha, db=store)
        run.assert_called_once()

    def test_without_the_other_reservation_the_gap_is_refused(self) -> None:
        sha = self.lot({MIG + "/831_b.sql": "-- 831\n"})
        store = registry([{"work_item_id": ITEM["id"], "number": 831}])
        detail = self.gap(sha, db=store)
        self.assertIsNotNone(detail)
        self.assertIn("missing 830", detail)
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.before(sha, db=store)
        self.assertEqual(caught.exception.cause, "migration-gap")

    def test_a_reservation_cannot_skip_a_hole(self) -> None:
        """A réserve 830 ; B ajoute 832 : 831 manque encore."""
        sha = self.lot({MIG + "/832_b.sql": "-- 832\n"})
        store = registry([{"work_item_id": 9001, "number": 830}])
        detail = self.gap(sha, db=store)
        self.assertIsNotNone(detail)
        self.assertIn("missing 831", detail)

    def test_the_lot_own_reservation_does_not_fill_its_gap(self) -> None:
        """B réserve 830 mais ne l'ajoute pas dans ce gel : 831 reste un trou."""
        sha = self.lot({MIG + "/831_b.sql": "-- 831\n"})
        store = registry([{"work_item_id": ITEM["id"], "number": 830}])
        detail = self.gap(sha, db=store)
        self.assertIsNotNone(detail)
        self.assertIn("missing 830", detail)

    def test_behind_stays_refused_even_with_another_reservation(self) -> None:
        sha = self.lot({MIG + "/829_again.sql": "-- 829 bis\n"})
        store = registry([{"work_item_id": 9001, "number": 829}])
        detail = self.gap(sha, db=store)
        self.assertIsNotNone(detail)
        self.assertIn("at or below develop (829)", detail)

    def test_two_reservations_fill_both_holes_before_832(self) -> None:
        """Le cas de l'auditeur : 830 et 831 réservés, B ajoute 832."""
        sha = self.lot({MIG + "/832_c.sql": "-- 832\n"})
        store = registry([{"work_item_id": 9001, "number": 830},
                          {"work_item_id": 9002, "number": 831}])
        self.assertIsNone(self.gap(sha, db=store))

    def test_a_path_already_landed_on_the_target_is_not_a_new_migration(self) -> None:
        """B cx2 : le repli sans layout ne compte pas un chemin déjà atterri."""
        _git(self.repo, "switch", "-q", "develop")
        _commit(self.repo, {MIG + "/830_same.sql": "-- cible\n"}, "cible : 830")
        _git(self.repo, "switch", "-q", "lot/test")
        sha = self.lot({MIG + "/830_same.sql": "-- lot\n"})
        # layout connu : `added_migrations` filtre déjà les chemins atterris
        self.assertIsNone(self.gap(sha))
        # dépôt nu : le repli doit appliquer le même filtre, sinon « at or
        # below develop (830) » sur une migration déjà sur la cible.
        bare = os.path.join(self.tmp, "bare-landed.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare],
                       check=True, env=ENV)
        self.assertIsNone(self.gap(sha, repo=bare))

    def test_an_unreadable_registry_refuses_an_open_gap(self) -> None:
        sha = self.lot({MIG + "/831_b.sql": "-- 831\n"})
        store = SimpleNamespace(migration_reservations=SimpleNamespace(
            for_target=mock.Mock(side_effect=RuntimeError("registre illisible"))))
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.gap(sha, db=store)
        self.assertEqual(caught.exception.cause, "checks-incomplete")
        self.assertIn("registre illisible", str(caught.exception))

    def test_a_contiguous_number_does_not_read_the_registry(self) -> None:
        sha = self.lot({MIG + "/830_contiguous.sql": "-- 830\n"})
        store = SimpleNamespace(migration_reservations=SimpleNamespace(
            for_target=mock.Mock(side_effect=RuntimeError("registre illisible"))))
        self.assertIsNone(self.gap(sha, db=store))
        store.migration_reservations.for_target.assert_not_called()

    def test_a_bare_repository_falls_back_to_the_diff_directories(self) -> None:
        """Un `--repo` nu n'a pas d'arbre : les répertoires viennent du diff."""
        sha = self.lot({MIG + "/832_initial.sql": "-- 832\n"})
        bare = os.path.join(self.tmp, "bare.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare],
                       check=True, env=ENV)
        detail = self.gap(sha, repo=bare)
        self.assertIsNotNone(detail)
        self.assertIn("missing 830", detail)
        # B auditeur (#10334) : `target` ne doit pas être écrasé par le
        # dictionnaire des migrations dans le repli sans layout.
        self.assertIn("after develop (829)", detail)
        self.assertNotIn("numbers", detail)

    def test_a_bare_repository_reads_another_lots_reservation(self) -> None:
        """B auditeur (#10334) : en dépôt nu, la réservation active d'un autre
        lot comble le trou ; la branche cible reste « develop », jamais le
        dictionnaire des migrations (`checks-incomplete` à tort)."""
        sha = self.lot({MIG + "/831_b.sql": "-- 831\n"})
        bare = os.path.join(self.tmp, "bare-reservation.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare],
                       check=True, env=ENV)
        # le clone nu garde l'URL source ; le slug du registre vient de
        # l'`origin` GitHub comme sur un hôte réel.
        _git(bare, "remote", "set-url", "origin",
             "https://github.com/manaty/nexlink.git")
        store = registry([{"work_item_id": 9001, "number": 830}])
        self.assertIsNone(self.gap(sha, repo=bare, db=store))
        store.migration_reservations.for_target.assert_called_once_with(
            "github.com/manaty/nexlink", "develop")

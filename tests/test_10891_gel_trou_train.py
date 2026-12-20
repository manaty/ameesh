# SPDX-License-Identifier: AGPL-3.0-only
"""#10891 — un trou que le train comble ne refuse plus le gel.

Écart #262567 (orchestrateur) : Nexlink #10535 gelait 866 sur develop à 849,
850–859 réservés par d'autres lots ; la porte de gel refusait `migration-gap`
(trou à 860) alors que le train renumérote lui-même chaque migration ajoutée
au premier numéro libre de son préfixe composé (#10724, #10865).

Témoins : avec un train sur `nexlink:develop`, le gel passe, avertit et note
le trou dans le jalon ; la composition renumérote 866 en 860 ; sans train,
registre des trains illisible, dépôt compagnon, disposition de migrations
illisible (B mty-amh-impl-11), dossier de migrations encore vide sur la cible
(lu seulement dans le checkout du lot) ou numéro sous la tête, le gel
refuse comme avant ; une migration historique modifiée reste refusée par le
train.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import freeze_checks, train_migrations

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
MIG = "supabase/migrations"
ITEM = {"id": 10535, "app": "nexlink", "branch_target": "develop"}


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


def store(*, trains=("nexlink:develop",), train_error=None) -> SimpleNamespace:
    """Réservations 850–859 tenues par d'autres lots ; `trains` les cibles."""
    rows = [{"work_item_id": 9000 + n, "number": n} for n in range(850, 860)]
    rows.append({"work_item_id": ITEM["id"], "number": 866})
    projects = mock.Mock(return_value=list(trains), side_effect=train_error)
    return SimpleNamespace(
        migration_reservations=SimpleNamespace(for_target=mock.Mock(return_value=rows)),
        work=SimpleNamespace(train_projects=projects))


class GelTrouTrainTest(unittest.TestCase):
    """develop à 849 ; le lot ajoute 866 (le cas #10535)."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10891-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "develop")
        _git(self.repo, "config", "commit.gpgsign", "false")
        _git(self.repo, "remote", "add", "origin",
             "https://github.com/manaty/nexlink.git")
        self.base = _commit(self.repo, {MIG + "/849_base.sql": "-- 849\n"}, "cible : 849")
        _git(self.repo, "switch", "-q", "-c", "lot/10535", "develop")

    def lot(self, files: dict[str, str]) -> str:
        return _commit(self.repo, files, "lot")

    def gap(self, sha: str, db: SimpleNamespace, tolerated=None) -> str | None:
        paths = freeze_checks.changed_paths(None, ITEM, self.repo, sha)
        with mock.patch("ameesh.storage.of", return_value=db):
            return freeze_checks.migration_gap(
                None, ITEM, self.repo, sha, db=object(), lot=ITEM["id"],
                paths=paths, tolerated=tolerated)

    def before(self, sha: str, db: SimpleNamespace):
        warned: list[str] = []
        with mock.patch("ameesh.work.get", return_value=dict(ITEM)), \
                mock.patch("ameesh.storage.of", return_value=db), \
                mock.patch.object(freeze_checks, "run",
                                  return_value={"result": "none"}) as run:
            note = freeze_checks.before_freeze(
                None, object(), ITEM["id"], sha, repo=self.repo, note="gel",
                say=lambda *_: None, warn=warned.append)
        return note, warned, run

    def test_a_gap_behind_reservations_is_admitted_when_a_train_renumbers(self) -> None:
        sha = self.lot({MIG + "/866_hosting.sql": "-- 866\n"})
        db = store()
        tolerated: list[str] = []
        self.assertIsNone(self.gap(sha, db, tolerated))
        self.assertEqual(len(tolerated), 1)
        self.assertIn("866", tolerated[0])
        self.assertIn("missing 860", tolerated[0])
        db.work.train_projects.assert_called_once_with()
        note, warned, run = self.before(sha, db)
        run.assert_called_once()
        self.assertTrue(note.startswith("gel — "))
        self.assertIn("#10891", note)
        self.assertIn("missing 860", note)
        self.assertEqual(len(warned), 1)
        self.assertIn("866_hosting.sql", warned[0])

    def test_without_a_train_the_gap_is_still_refused(self) -> None:
        sha = self.lot({MIG + "/866_hosting.sql": "-- 866\n"})
        db = store(trains=("nexlink:main", "ameesh:develop"))
        self.assertIn("missing 860", self.gap(sha, db, []))
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.before(sha, db)
        self.assertEqual(caught.exception.cause, "migration-gap")

    def test_an_unreadable_train_registry_keeps_the_refusal(self) -> None:
        sha = self.lot({MIG + "/866_hosting.sql": "-- 866\n"})
        db = store(train_error=RuntimeError("trains illisibles"))
        with self.assertRaises(freeze_checks.Refused) as caught:
            self.before(sha, db)
        self.assertEqual(caught.exception.cause, "migration-gap")

    def test_a_companion_repository_keeps_the_refusal(self) -> None:
        sha = self.lot({MIG + "/866_hosting.sql": "-- 866\n"})
        with mock.patch("ameesh.lot_class.companion_repository",
                        return_value="manaty/manaty-its"):
            self.assertIn("missing 860", self.gap(sha, store(), []))

    def test_without_a_migration_layout_the_gap_is_still_refused(self) -> None:
        """B mty-amh-impl-11 : sans disposition, le train saute `rewrite` ;
        le repli par les répertoires du diff ne tolère donc aucun trou
        (ajout initial `migrations/005_x.sql` sur une cible sans dossier)."""
        sha = self.lot({"migrations/005_x.sql": "-- 005\n"})
        tolerated: list[str] = []
        with mock.patch("ameesh.migrations.layout_for", return_value=None), \
                mock.patch("ameesh.migrations.inferred_layout", return_value=None):
            detail = self.gap(sha, store(), tolerated)
        self.assertIn("005", detail)
        self.assertIn("missing 1", detail)
        self.assertEqual(tolerated, [])

    def test_a_layout_read_only_on_the_lot_checkout_keeps_the_refusal(self) -> None:
        """B mty-amh-impl-11/mty-amh-docs-01 (302567bce) : la cible n'a aucun
        dossier `migrations` ; le lot ajoute `migrations/005_x.sql`. Le
        checkout du lot infère une disposition, le clone de la cible du train
        n'en voit aucune et ne renumérote rien : refus gardé, sans mock."""
        repo = os.path.join(self.tmp, "first")
        os.makedirs(repo)
        _git(repo, "init", "-q", "-b", "develop")
        _git(repo, "config", "commit.gpgsign", "false")
        _git(repo, "remote", "add", "origin", "https://github.com/manaty/nexlink.git")
        _commit(repo, {"README.md": "cible\n"}, "cible sans migrations")
        _git(repo, "switch", "-q", "-c", "lot/10535", "develop")
        sha = _commit(repo, {"migrations/005_x.sql": "-- 005\n"}, "lot")
        from ameesh import migrations
        self.assertIsNotNone(migrations.inferred_layout(repo, "manaty/nexlink"))
        tolerated: list[str] = []
        paths = freeze_checks.changed_paths(None, ITEM, repo, sha)
        with mock.patch("ameesh.storage.of", return_value=store()):
            detail = freeze_checks.migration_gap(
                None, ITEM, repo, sha, db=object(), lot=ITEM["id"],
                paths=paths, tolerated=tolerated)
        self.assertIn("005", detail)
        self.assertIn("missing 1", detail)
        self.assertEqual(tolerated, [])

    def test_a_declared_layout_empty_on_the_target_keeps_the_refusal(self) -> None:
        """Même une disposition déclarée ne prouve rien tant que la cible n'a
        aucune migration dans ce dossier : la composition lit son clone."""
        sha = self.lot({"db/migrations/005_x.sql": "-- 005\n"})
        from ameesh import migrations
        declared = migrations.Layout("manaty/nexlink", "db/migrations", 3)
        tolerated: list[str] = []
        with mock.patch("ameesh.migrations.layout_for", return_value=declared):
            detail = self.gap(sha, store(), tolerated)
        self.assertIn("005", detail)
        self.assertEqual(tolerated, [])

    def test_an_ambiguous_target_layout_keeps_the_refusal(self) -> None:
        """B mty-amh-impl-11/mty-amh-docs-01 (ab2622af5) : la cible porte
        `db1/migrations` et `db2/migrations`, sans préférence : le train n'y
        infère aucune disposition. Le lot supprime le fichier de db1 et
        ajoute 005 dans db2 : son checkout devient univoque et db2 est peuplé
        sur la cible, mais le train ne renumérotera rien : refus gardé."""
        repo = os.path.join(self.tmp, "ambigu")
        os.makedirs(repo)
        _git(repo, "init", "-q", "-b", "develop")
        _git(repo, "config", "commit.gpgsign", "false")
        _git(repo, "remote", "add", "origin", "https://github.com/manaty/nexlink.git")
        base = _commit(repo, {"db1/migrations/001_a.sql": "-- a\n",
                              "db2/migrations/001_b.sql": "-- b\n"}, "cible ambiguë")
        _git(repo, "switch", "-q", "-c", "lot/10535", "develop")
        _git(repo, "rm", "-q", "db1/migrations/001_a.sql")
        sha = _commit(repo, {"db2/migrations/005_x.sql": "-- 005\n"}, "lot")
        from ameesh import migrations
        self.assertIsNone(migrations.inferred_layout_at(repo, base))
        self.assertEqual(migrations.inferred_layout(repo).directory, "db2/migrations")
        tolerated: list[str] = []
        paths = freeze_checks.changed_paths(None, ITEM, repo, sha)
        with mock.patch("ameesh.storage.of", return_value=store()):
            detail = freeze_checks.migration_gap(
                None, ITEM, repo, sha, db=object(), lot=ITEM["id"],
                paths=paths, tolerated=tolerated)
        self.assertIn("005", detail)
        self.assertIn("missing 2", detail)
        self.assertEqual(tolerated, [])

    def test_target_layout_is_read_in_the_git_tree_like_the_checkout(self) -> None:
        """`inferred_layout_at` suit la règle d'`inferred_layout` : même
        dossier et largeur sur la base, préférence `src/ameesh/migrations`,
        dossiers ignorés, profondeur bornée, référence illisible = None."""
        from ameesh import migrations
        found = migrations.inferred_layout_at(self.repo, self.base, "manaty/nexlink")
        self.assertEqual((found.directory, found.width), (MIG, 3))
        repo = os.path.join(self.tmp, "regle")
        os.makedirs(repo)
        _git(repo, "init", "-q", "-b", "develop")
        _git(repo, "config", "commit.gpgsign", "false")
        head = _commit(repo, {
            "src/ameesh/migrations/0001_a.sql": "-- a\n",
            "other/migrations/001_b.sql": "-- b\n",
            "node_modules/x/migrations/001_c.sql": "-- c\n",
            "a/b/c/d/migrations/001_d.sql": "-- d\n"}, "règle")
        tree = migrations.inferred_layout_at(repo, head)
        work = migrations.inferred_layout(repo)
        self.assertEqual((tree.directory, tree.width), (work.directory, work.width))
        self.assertEqual(tree.directory, "src/ameesh/migrations")
        self.assertIsNone(migrations.inferred_layout_at(repo, "refs/heads/absente"))

    def test_a_number_below_the_head_is_refused_even_with_a_train(self) -> None:
        sha = self.lot({MIG + "/849_again.sql": "-- 849 bis\n"})
        tolerated: list[str] = []
        detail = self.gap(sha, store(), tolerated)
        self.assertIn("at or below develop (849)", detail)
        self.assertEqual(tolerated, [])

    def test_a_contiguous_number_reads_no_train(self) -> None:
        sha = self.lot({MIG + "/850_next.sql": "-- 850\n"})
        db = store()
        self.assertIsNone(self.gap(sha, db, []))
        db.work.train_projects.assert_not_called()


class CompositionRenumbersTest(unittest.TestCase):
    """Le train compose 850–859 puis le lot 866 : il atterrit à 860."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10891-train-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "develop")
        _git(self.repo, "config", "commit.gpgsign", "false")
        self.base = _commit(self.repo, {MIG + "/849_base.sql": "-- 849\n"}, "cible : 849")
        self.layout = train_migrations.layout(types.SimpleNamespace(
            migrations=MIG, github="manaty/nexlink", repo=self.repo))
        self.row = dict(work_item_id=ITEM["id"], branch="lot/10535", generation=1,
                        target="develop", frozen_id=1, frozen_sha="0" * 40,
                        source="github.com/manaty/nexlink")

    def merge_on_prefix(self, files: dict[str, str]) -> tuple[str, str]:
        """Le préfixe composé (850–859 atterris), puis la fusion du lot."""
        _git(self.repo, "switch", "-q", "-c", "lot/10535", self.base)
        _commit(self.repo, files, "lot")
        _git(self.repo, "switch", "-q", "develop")
        prefix = _commit(self.repo, {
            "%s/%d_other.sql" % (MIG, n): "-- %d\n" % n for n in range(850, 860)},
            "préfixe composé")
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge lot", "lot/10535")
        return prefix, _git(self.repo, "rev-parse", "HEAD")

    def test_composition_renumbers_866_to_860(self) -> None:
        prefix, head = self.merge_on_prefix({MIG + "/866_hosting.sql": "-- 866\n"})
        out = train_migrations.rewrite(self.repo, prefix, head, self.layout, self.row)
        self.assertEqual([(m["reserved"], m["landed"]) for m in out["migrations"]],
                         [(866, 860)])
        names = _git(self.repo, "ls-tree", "--name-only", out["tree"], MIG + "/")
        self.assertIn(MIG + "/860_hosting.sql", names.splitlines())
        self.assertNotIn(MIG + "/866_hosting.sql", names.splitlines())

    def test_a_changed_historical_migration_is_still_refused_by_the_train(self) -> None:
        prefix, head = self.merge_on_prefix({MIG + "/849_base.sql": "-- 849 modifiée\n"})
        with self.assertRaises(train_migrations.MemberDeferred):
            train_migrations.rewrite(self.repo, prefix, head, self.layout, self.row)


if __name__ == "__main__":
    unittest.main()

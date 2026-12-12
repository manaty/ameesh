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
illisible, répertoires lus dans le diff).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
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
        _commit(self.repo, {MIG + "/829_base.sql": "-- 829\n"}, "cible : 829")
        _git(self.repo, "switch", "-q", "-c", "lot/test", "develop")

    def lot(self, files: dict[str, str]) -> str:
        return _commit(self.repo, files, "lot")

    def gap(self, sha: str, *, repo: str | None = None) -> str | None:
        root = repo or self.repo
        paths = freeze_checks.changed_paths(None, ITEM, root, sha)
        return freeze_checks.migration_gap(None, ITEM, root, sha, paths=paths)

    def before(self, sha: str, *, repo: str | None = None) -> mock.Mock:
        root = repo or self.repo
        with mock.patch("ameesh.work.get", return_value=dict(ITEM)), \
                mock.patch.object(freeze_checks, "run",
                                  return_value={"result": "none"}) as run:
            freeze_checks.before_freeze(
                None, None, ITEM["id"], sha, repo=root, say=lambda *_: None)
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

    def test_a_bare_repository_falls_back_to_the_diff_directories(self) -> None:
        """Un `--repo` nu n'a pas d'arbre : les répertoires viennent du diff."""
        sha = self.lot({MIG + "/832_initial.sql": "-- 832\n"})
        bare = os.path.join(self.tmp, "bare.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare],
                       check=True, env=ENV)
        detail = self.gap(sha, repo=bare)
        self.assertIsNotNone(detail)
        self.assertIn("missing 830", detail)

# SPDX-License-Identifier: AGPL-3.0-only
"""#10237 (récidive de #9922) : une tête de paquet qui n'est qu'une fusion
propre de la cible, poussée et gelée à la main, se relit sur la composition
de son premier parent ; une fusion retouchée ou une autre tête reste
illisible."""
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from ameesh import packet_snapshot
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto

NAME = "h-20261210-06"
MANIFEST = "## Composition\n| 1 | #10094 | abc |\n"


def run(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


class TargetMergeReadTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = self.repo = Path(tmp.name)
        run(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("a\n")
        run(repo, "add", ".")
        run(repo, "commit", "-qm", "base")
        run(repo, "checkout", "-qb", "paquet")
        (repo / "lot.txt").write_text("lot\n")
        run(repo, "add", ".")
        run(repo, "commit", "-qm", "composition : #10094")
        self.composed = run(repo, "rev-parse", "HEAD")
        run(repo, "checkout", "-q", "main")
        (repo / "b.txt").write_text("b\n")
        run(repo, "add", ".")
        run(repo, "commit", "-qm", "cible avancée")
        run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        run(repo, "checkout", "-q", "paquet")
        run(repo, "merge", "-q", "--no-edit", "main")
        self.merged = run(repo, "rev-parse", "HEAD")
        # Seule la composition du paquet a un reçu (#7477).
        receipts = {self.composed: MANIFEST}
        self.lookup = mock.patch.object(
            packet_snapshot, "text",
            side_effect=lambda *, fallback, head, **kw: receipts.get(head) or fallback())
        self.lookup.start()
        self.addCleanup(self.lookup.stop)

    def read(self, head: str, **kw) -> str:
        return auto.composition_text(self.repo, head, NAME, target="main",
                                     carrier=10229, **kw)

    def test_clean_target_merge_reads_first_parent_composition(self):
        self.assertEqual(MANIFEST, self.read(self.merged, through_target_merge=True))
        self.assertEqual(MANIFEST, auto.composition_manifest(
            self.repo, self.merged, NAME, target="main", carrier=10229))

    def test_publication_reader_stays_exact(self):
        with self.assertRaisesRegex(auto.InputError, "composition illisible"):
            self.read(self.merged)

    def test_retouched_merge_stays_unreadable(self):
        (self.repo / "lot.txt").write_text("retouche\n")
        run(self.repo, "commit", "-qa", "--amend", "--no-edit")
        retouched = run(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(auto.InputError, "composition illisible"):
            self.read(retouched, through_target_merge=True)

    def test_merge_of_a_non_target_branch_stays_unreadable(self):
        run(self.repo, "checkout", "-qb", "autre", self.composed + "~1")
        (self.repo / "c.txt").write_text("c\n")
        run(self.repo, "add", ".")
        run(self.repo, "commit", "-qm", "hors cible")
        run(self.repo, "checkout", "-q", "paquet")
        run(self.repo, "reset", "-q", "--hard", self.composed)
        run(self.repo, "merge", "-q", "--no-edit", "autre")
        foreign = run(self.repo, "rev-parse", "HEAD")
        with self.assertRaisesRegex(auto.InputError, "composition illisible"):
            self.read(foreign, through_target_merge=True)


class HourlyReaderTest(TestCase):
    def test_tick_reads_through_a_clean_target_merge(self):
        from types import SimpleNamespace
        from tests.test_3845_paquet_horaire import ph
        ctx = SimpleNamespace(repo=Path("/unused"), target="main",
                              git=mock.Mock(return_value=ph.Result(0, "")))
        item = {"id": 10229, "branch": "integration/paquet-" + NAME}
        with mock.patch.object(ph.auto, "composition_text",
                               return_value=MANIFEST) as read:
            self.assertEqual(MANIFEST, ph.manifest_at(ctx, item, "a" * 40))
        self.assertTrue(read.call_args.kwargs["through_target_merge"])

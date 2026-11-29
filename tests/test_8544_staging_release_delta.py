# SPDX-License-Identifier: AGPL-3.0-only
"""#8544: staging catches up on a packet merged on a cutoff landing.

A packet composed before a cutoff landing and merged onto it carries the
landing's version and notes in its tree; `packet_head` refuses it (the trees
differ) and its push CI is still running. Its code is the green PR head's,
the delta being validated release content. A real repository is used, no
network, no database, no staging.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff, staging_executor


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def run(sha, *, event="push", title="tests [main]", status="completed",
        conclusion="success", ident=1, name="tests"):
    return dict(head_sha=sha, path=".github/workflows/tests.yml", event=event,
                status=status, name=name, conclusion=conclusion,
                display_title=title, id=ident, html_url="https://forge/run/%d" % ident)


class PacketMergeFixture(unittest.TestCase):
    """Base, a packet branch, a cutoff landing, then the packet's merge."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="8544-")
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        Path(self.repo, "pyproject.toml").write_text(
            '[project]\nversion = "1.0.0"\n\n[tool]\nname = "base"\n')
        Path(self.repo, "code.txt").write_text("base\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def packet(self, text="lot\n"):
        git(self.repo, "checkout", "-q", "-B", "integration/paquet-x", self.base)
        Path(self.repo, "code.txt").write_text("base\n" + text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "lot")
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        return head

    def landing(self, version="1.1.0", code=None):
        """A cutoff landing on main: version line and notes, `[skip ci]`."""
        Path(self.repo, "pyproject.toml").write_text(
            '[project]\nversion = "%s"\n\n[tool]\nname = "base"\n' % version)
        notes = Path(self.repo, "docs/versions") / ("%s.md" % version)
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text("notes %s\n" % version)
        if code is not None:
            hook = Path(self.repo, "scripts/hook.sh")
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(code)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm",
            "release: %s [skip ci]\n\nameesh-release: %s" % (version, version))
        return git(self.repo, "rev-parse", "HEAD")

    def merge(self, pr=9):
        git(self.repo, "merge", "-q", "--no-ff", "integration/paquet-x",
            "-m", "Merge pull request #%d from o/integration/paquet-x" % pr)
        return git(self.repo, "rev-parse", "HEAD")

    def landing_merge(self, version="1.1.0"):
        """V on the base, landed as M = merge(main, V): a red target's cutoff."""
        git(self.repo, "checkout", "-q", "-B", "release-8544", self.base)
        notes = Path(self.repo, "docs/versions") / ("%s.md" % version)
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text("notes %s\n" % version)
        Path(self.repo, "pyproject.toml").write_text(
            '[project]\nversion = "%s"\n\n[tool]\nname = "base"\n' % version)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm",
            "release: %s [skip ci]\n\nameesh-release: %s" % (version, version))
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "release-8544", "-m",
            "release: %s landing [skip ci]\n\nameesh-release: %s" % (version, version))
        return git(self.repo, "rev-parse", "HEAD")

    def commit(self, path, text, message):
        target = Path(self.repo, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD")


class PacketReleaseHeadTest(PacketMergeFixture):
    def test_a_packet_merged_on_a_cutoff_landing_names_its_green_head(self):
        head = self.packet()
        self.landing()
        merge = self.merge()
        self.assertIsNone(release_cutoff.packet_head(self.repo, merge))
        self.assertEqual(release_cutoff.packet_release_head(self.repo, merge), head)

    def test_a_same_tree_merge_stays_with_packet_head(self):
        head = self.packet()
        merge = self.merge()
        self.assertEqual(release_cutoff.packet_head(self.repo, merge), head)
        self.assertIsNone(release_cutoff.packet_release_head(self.repo, merge))

    def test_a_landing_merge_on_a_red_target_is_also_a_release_delta(self):
        # A red target lands V through M = merge(main, V); the packet then
        # merges onto M. Both release commits are in the delta.
        head = self.packet()
        self.landing_merge()
        merge = self.merge()
        self.assertIsNone(release_cutoff.packet_head(self.repo, merge))
        self.assertEqual(release_cutoff.packet_release_head(self.repo, merge), head)

    def test_a_non_release_commit_in_the_delta_is_refused(self):
        self.packet()
        self.landing()
        self.commit("other.txt", "fix\n", "fix")
        merge = self.merge()
        self.assertIsNone(release_cutoff.packet_release_head(self.repo, merge))

    def test_a_landing_that_changes_code_is_refused(self):
        self.packet()
        self.landing(code="unreviewed\n")
        merge = self.merge()
        self.assertIsNone(release_cutoff.packet_release_head(self.repo, merge))

    def test_a_merge_touching_more_than_the_release_files_is_refused(self):
        # A conflict resolution would add content the PR head's suite never saw.
        self.packet()
        self.landing()
        merge = self.merge()
        Path(self.repo, "resolved.txt").write_text("manual\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        amended = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(amended, merge)
        self.assertIsNone(release_cutoff.packet_release_head(self.repo, amended))

    def test_a_merge_rewriting_an_allowed_file_is_refused(self):
        # B of ameesh-cx2 (#8544): comparing file names admitted an amended
        # merge that added a dependency next to the landing's version line.
        self.packet()
        self.landing()
        merge = self.merge()
        Path(self.repo, "pyproject.toml").write_text(
            '[project]\nversion = "1.1.0"\ndependencies = ["evil"]\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        amended = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(amended, merge)
        self.assertIsNone(release_cutoff.packet_release_head(self.repo, amended))

    def test_a_head_change_next_to_the_landing_is_the_exact_merge(self):
        # The head changes the tool block, the landing the version line: the
        # clean merge carries both, and that exact tree is the proof, not a
        # refusal, because the content is compared, not the file names.
        git(self.repo, "checkout", "-q", "-B", "integration/paquet-x", self.base)
        Path(self.repo, "pyproject.toml").write_text(
            '[project]\nversion = "1.0.0"\n\n[tool]\nname = "packet"\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "lot dependency")
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        self.landing()
        merge = self.merge()
        self.assertIsNone(release_cutoff.packet_head(self.repo, merge))
        self.assertEqual(release_cutoff.packet_release_head(self.repo, merge), head)

    def test_the_release_delta_is_green_only_with_the_head_green(self):
        self.packet()
        self.landing()
        merge = self.merge()
        with mock.patch.object(release_cutoff, "commit_is_green", return_value=True) as green:
            self.assertTrue(release_cutoff.packet_release_green(self.repo, object(), merge))
        green.assert_called_once()
        with mock.patch.object(release_cutoff, "commit_is_green", return_value=False):
            self.assertFalse(release_cutoff.packet_release_green(self.repo, object(), merge))


class ForgeCiReleaseDeltaTest(PacketMergeFixture):
    def verdict(self, sha, runs):
        return staging_executor.forge_ci(
            self.repo, "o/r", sha, runs_of=lambda slug, commit: runs.get(commit, []))

    def test_a_release_delta_merge_is_the_pr_heads_proof(self):
        head = self.packet()
        self.landing()
        merge = self.merge()
        runs = {merge: [run(merge, status="in_progress", conclusion=None)],
                head: [run(head, event="pull_request",
                           title="tests [PR #9 ci-full-%s base x]" % head)]}
        refusal, evidence = self.verdict(merge, runs)
        self.assertIsNone(refusal)
        self.assertIn("release delta", evidence)
        self.assertIn(head, evidence)

    def test_a_red_or_targeted_pr_head_still_refuses(self):
        head = self.packet()
        self.landing()
        merge = self.merge()
        for label, head_runs in {
                "red": [run(head, event="pull_request", conclusion="failure",
                            title="tests [PR #9 ci-full-%s]" % head)],
                "targeted": [run(head, event="pull_request",
                                 title="tests [PR #9 ci-lot-%s]" % head)]}.items():
            with self.subTest(label):
                runs = {merge: [run(merge, status="queued", conclusion=None)],
                        head: head_runs}
                self.assertIsNotNone(self.verdict(merge, runs)[0])

    def test_a_non_release_delta_is_refused(self):
        head = self.packet()
        self.landing()
        self.commit("other.txt", "fix\n", "fix")
        merge = self.merge()
        runs = {merge: [run(merge, status="queued", conclusion=None)],
                head: [run(head, event="pull_request",
                           title="tests [PR #9 ci-full-%s]" % head)]}
        self.assertIsNotNone(self.verdict(merge, runs)[0])


if __name__ == "__main__":
    unittest.main()

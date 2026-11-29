# SPDX-License-Identifier: AGPL-3.0-only
"""Read release progress locally, with no fetch or network."""
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import release_cutoff as release


class UnpublishedCommitsTest(unittest.TestCase):
    def test_cutoff_requires_both_a_window_and_unpublished_content(self):
        project = SimpleNamespace(window_s=30)
        rules = mock.Mock()
        rules.cutoff.return_value = 100
        rules.next_cutoff.return_value = 200
        read = mock.Mock(return_value=True)
        self.assertFalse(release.wake_for_cutoff(project, rules, now=150,
                                                 horizon=10, unpublished=read))
        read.assert_not_called()
        self.assertTrue(release.wake_for_cutoff(project, rules, now=190,
                                                horizon=10, unpublished=read))
        self.assertTrue(release.wake_for_cutoff(project, rules, now=120,
                                                horizon=10, unpublished=read))
        read.return_value = False
        self.assertFalse(release.wake_for_cutoff(project, rules, now=190,
                                                 horizon=10, unpublished=read))

    def test_release_tags_and_new_commits_for_both_models(self):
        for model, tag, branch in (("semver", "v1.2.3", "main"),
                                   ("nexlink", "release-11az", "develop")):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as folder:
                def git(*args):
                    return subprocess.run(["git", "-C", folder, *args], check=True,
                                          capture_output=True, text=True)
                git("init", "-q", "-b", branch)
                git("config", "user.name", "Test")
                git("config", "user.email", "test@example.invalid")
                pathlib.Path(folder, "file").write_text("one", encoding="utf-8")
                git("add", "file")
                git("commit", "-qm", "initial")
                git("tag", tag)
                git("update-ref", "refs/remotes/origin/" + branch, "HEAD")
                project = release.ProjectRelease(name="fixture", repo=folder,
                                                 target=branch, model=model)
                with mock.patch.object(release, "fetch", side_effect=AssertionError("network")):
                    self.assertFalse(release.unpublished_commits(project))
                    pathlib.Path(folder, "file").write_text("two", encoding="utf-8")
                    git("commit", "-qam", "next")
                    git("update-ref", "refs/remotes/origin/" + branch, "HEAD")
                    self.assertTrue(release.unpublished_commits(project))
                    git("tag", "unrelated")
                    self.assertTrue(release.unpublished_commits(project))
                    git("tag", "-d", tag)
                    self.assertTrue(release.unpublished_commits(project))
                    git("update-ref", "-d", "refs/remotes/origin/" + branch)
                    with self.assertRaises(release.ReleaseError):
                        release.unpublished_commits(project)


if __name__ == "__main__":
    unittest.main()

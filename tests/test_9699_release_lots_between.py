# SPDX-License-Identifier: AGPL-3.0-only
"""#9699: the lots of a release read on a train-composed first-parent chain."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import release_cutoff as rc


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class LotsBetweenTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.repo = temp.name
        git(self.repo, "init", "-q", "-b", "develop")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        self.previous = self.commit("previous release")

    def commit(self, message):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def test_train_commits_carry_their_trailer_lots(self):
        """The Nexlink 11co shape: packets land as `Integration train` commits
        whose `ameesh-work:` trailers name the lots, never as PR merges."""
        self.commit('Integration train\n\n{"members": []}\n\n'
                    "ameesh-work: 9606\nameesh-work: 9580\n")
        # A lot cited in another commit's body is not delivered by it.
        self.commit("docs: mention\n\nameesh-work: 4242\n")
        base = self.commit("Integration train\n\n{}\n\nameesh-work: 9599\n")
        self.assertEqual(rc.lots_between(self.repo, self.previous, base),
                         [9580, 9599, 9606])
        # The previous release's own lots are outside the range.
        self.assertEqual(rc.lots_between(self.repo, base, base), [])

    def merge_packet(self, branch, lots):
        git(self.repo, "checkout", "-q", "-b", branch)
        package = branch.split("/", 1)[-1]
        path = os.path.join(self.repo, "reviews", "integration-%s.md" % package)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("## Composition\n\n"
                         "| unité | lot(s) | source | commit | note |\n"
                         "| --- | --- | --- | --- | --- |\n"
                         "| a | %s | t | 1 | x |\n"
                         % " ".join("#%d" % lot for lot in lots))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "packet %s" % package)
        git(self.repo, "checkout", "-q", "develop")
        # GitHub writes an empty body for a merge with no description.
        git(self.repo, "merge", "--no-ff", "-q", branch,
            "-m", "Merge pull request #%d from manaty/%s" % (lots[0], branch))
        return git(self.repo, "rev-parse", "HEAD")

    def test_last_packet_merge_with_empty_body_is_read(self):
        """#9866: `_out` stripped the trailing `\\x1f`/`\\x1e` of a last record
        with no body, so the newest packet of a range disappeared."""
        self.merge_packet("integration/a", [101])
        base = self.merge_packet("integration/b", [202])
        with mock.patch("ameesh.packet_snapshot.lookup", return_value=None):
            packets, _direct = rc.packets_between(self.repo, self.previous, base)
        self.assertEqual([packet.units for packet in packets], [[101], [202]])


if __name__ == "__main__":
    unittest.main()

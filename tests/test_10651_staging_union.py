# SPDX-License-Identifier: AGPL-3.0-only
"""#10651: `.ameesh/staging-migrations.json` merged key by key in the train,
the landing, the radar and `work resolve`, instead of an end-of-file conflict."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import ci, land, packet_candidates, radar, resolutions, staging_union

SCHEMA = "ameesh-staging-migrations/1"


def _text(declarations, **extra):
    return (json.dumps(dict(schema=SCHEMA, declarations=declarations, **extra),
                       indent=2, ensure_ascii=False) + "\n").encode()


def _entry(lot, checksum="a" * 64):
    return {"checksum": checksum, "lot": lot,
            "restore": "src/ameesh/migrations/rollback/%d_restore.sql" % lot}


K1 = "src/ameesh/migrations/0700_one.sql"
K2 = "src/ameesh/migrations/0701_two.sql"
K0 = "src/ameesh/migrations/0600_old.sql"


class MergeTest(unittest.TestCase):
    def test_one_addition_per_side_is_a_sorted_union(self):
        base = _text({K0: _entry(1)})
        out = staging_union.merge(base, _text({K0: _entry(1), K2: _entry(2)}),
                                  _text({K0: _entry(1), K1: _entry(3)}))
        data = json.loads(out)
        self.assertEqual(list(data["declarations"]), [K0, K1, K2])
        self.assertEqual(data["schema"], SCHEMA)
        self.assertTrue(out.endswith(b"}\n"))

    def test_same_key_identical_content_is_kept(self):
        base = _text({})
        side = _text({K1: _entry(3)})
        self.assertEqual(json.loads(staging_union.merge(base, side, side))["declarations"],
                         {K1: _entry(3)})

    def test_same_key_divergent_content_is_a_named_refusal(self):
        with self.assertRaises(staging_union.UnionRefused) as caught:
            staging_union.merge(_text({}), _text({K1: _entry(3)}),
                                _text({K1: _entry(3, "b" * 64)}))
        self.assertIn(K1, str(caught.exception))

    def test_malformed_side_is_refused(self):
        for bad in (b"{not json", _text({}).replace(SCHEMA.encode(), b"other/2"),
                    b'{"schema": "%s", "declarations": []}' % SCHEMA.encode()):
            with self.assertRaises(staging_union.UnionRefused):
                staging_union.merge(_text({}), _text({K1: _entry(3)}), bad)

    def test_one_sided_removal_and_change_win(self):
        base = _text({K0: _entry(1), K1: _entry(3)})
        ours = _text({K1: _entry(3, "c" * 64)})           # K0 removed, K1 changed
        theirs = _text({K0: _entry(1), K1: _entry(3), K2: _entry(2)})
        self.assertEqual(json.loads(staging_union.merge(base, ours, theirs))["declarations"],
                         {K1: _entry(3, "c" * 64), K2: _entry(2)})

    def test_removal_against_change_is_refused(self):
        base = _text({K1: _entry(3)})
        with self.assertRaises(staging_union.UnionRefused):
            staging_union.merge(base, _text({}), _text({K1: _entry(3, "d" * 64)}))

    def test_deleted_file_is_refused(self):
        with self.assertRaises(staging_union.UnionRefused):
            staging_union.merge(_text({}), None, _text({K1: _entry(3)}))

    def test_other_keys_merge_three_ways_as_whole_values(self):
        rule = {"additive": [{"pattern": "x", "reason": "#1: r"}]}
        out = staging_union.merge(_text({}), _text({K1: _entry(3)}, exceptions=rule),
                                  _text({K2: _entry(2)}))
        self.assertEqual(json.loads(out)["exceptions"], rule)
        other = {"additive": [{"pattern": "y", "reason": "#2: r"}]}
        with self.assertRaises(staging_union.UnionRefused):
            staging_union.merge(_text({}), _text({}, exceptions=rule),
                                _text({}, exceptions=other))

    def test_order_does_not_depend_on_the_side(self):
        base = _text({K0: _entry(1)})
        a, b = _text({K0: _entry(1), K2: _entry(2)}), _text({K0: _entry(1), K1: _entry(3)})
        self.assertEqual(staging_union.merge(base, a, b), staging_union.merge(base, b, a))


def _git(cwd, *args, check=True):
    proc = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                          check=False)
    if check and proc.returncode:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


class _Replayer:
    """What `land.merge` needs from a replayer when no resolution is recorded."""
    def __init__(self, path):
        self.path = path

    def _empty_cache(self):
        pass

    def trained(self):
        return []


class _RepoCase(unittest.TestCase):
    """Two lots that each append a declaration at the end of the file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10651-")
        # a guest has no git identity: `land.merge` commits, `git merge` checks it
        patcher = mock.patch.dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                                  GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".ameesh"))
        _git(self.repo, "init", "-q", "-b", "main")
        self.base = self._commit({K0: _entry(1)}, "base")
        self.one = self._commit({K0: _entry(1), K1: _entry(3)}, "lot one", parent=self.base)
        self.two = self._commit({K0: _entry(1), K2: _entry(2)}, "lot two", parent=self.base)
        self.bad = self._commit({K0: _entry(1), K1: _entry(3, "e" * 64)}, "divergent",
                                parent=self.base)

    def _commit(self, declarations, message, parent=None):
        return self._commit_raw(_text(declarations), message, parent)

    def _commit_raw(self, content, message, parent=None):
        if parent:
            _git(self.repo, "checkout", "-q", "--detach", parent)
        with open(os.path.join(self.repo, staging_union.PATH), "wb") as fh:
            fh.write(content)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def _row(self, sha, lot=2):
        return {"work_item_id": lot, "frozen_sha": sha, "title": "t", "branch": "lot/%d" % lot}


class GitMergeTest(_RepoCase):

    def test_git_alone_conflicts_on_the_appended_entries(self):
        """The witness: without the union, git leaves an end-of-file conflict."""
        _git(self.repo, "checkout", "-q", "--detach", self.one)
        proc = subprocess.run(["git", "-C", self.repo, "merge", "--no-commit", self.two],
                              capture_output=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        _git(self.repo, "merge", "--abort")

    def test_land_merge_unions_two_declarations(self):
        merged = land.merge(_Replayer(self.repo), self.one, self._row(self.two), [])
        self.assertEqual(merged["state"], "clean")
        self.assertEqual(merged["files"], [])
        self.assertEqual(merged["unioned"], [staging_union.PATH])
        data = json.loads(_git(self.repo, "show", "%s:%s" % (merged["sha"], staging_union.PATH)))
        self.assertEqual(list(data["declarations"]), [K0, K1, K2])

    def test_land_merge_refuses_a_divergent_key_by_name(self):
        merged = land.merge(_Replayer(self.repo), self.one, self._row(self.bad), [])
        self.assertEqual(merged["state"], "conflict")
        self.assertEqual(merged["files"], [staging_union.PATH])
        self.assertIn(K1, merged["error"])
        self.assertEqual(_git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")

    def test_radar_trial_merge_sees_no_conflict(self):
        scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(scratch)
        objects = os.path.join(self.repo, ".git", "objects")
        self.assertEqual(radar.trial_merge(self.repo, objects, scratch, self.one, self.two), [])
        self.assertEqual(radar.trial_merge(self.repo, objects, scratch, self.one, self.bad),
                         [staging_union.PATH])

    def test_resolve_index_stages_the_union_in_a_conflicted_worktree(self):
        """What `work resolve` and the main sync do after their `git merge`."""
        _git(self.repo, "checkout", "-q", "--detach", self.one)
        _git(self.repo, "merge", "--no-commit", self.two, check=False)
        files = _git(self.repo, "diff", "--name-only", "--diff-filter=U").split()
        self.assertEqual(staging_union.resolve_index(self.repo, files), [staging_union.PATH])
        self.assertEqual(_git(self.repo, "diff", "--name-only", "--diff-filter=U"), "")
        with open(os.path.join(self.repo, staging_union.PATH), "rb") as fh:
            self.assertEqual(list(json.loads(fh.read())["declarations"]), [K0, K1, K2])


    def test_replay_keeps_a_refusal_away_from_rerere(self):
        replayer = resolutions.Replayer(self.repo, os.path.join(self.tmp, "clone"),
                                        follow_forge=False)
        replayer.ensure()
        out = replayer.replay(self.one, self.bad, "0" * 40)
        self.assertEqual((out["state"], out["remaining"]), ("stale", [staging_union.PATH]))
        self.assertIn(K1, out["error"])

class CleanDivergenceTest(_RepoCase):
    """The reviewers' case (#10651 B): both sides change one declaration on
    lines far enough apart for git to merge them cleanly."""

    def setUp(self):
        super().setUp()
        self.checksum = self._commit({K0: _entry(1, "f" * 64)}, "checksum", parent=self.base)
        restore = dict(_entry(1), restore="src/ameesh/migrations/rollback/other.sql")
        self.restore = self._commit({K0: restore}, "restore", parent=self.base)

    def _clean_git_merge(self):
        _git(self.repo, "checkout", "-q", "--detach", self.checksum)
        return subprocess.run(["git", "-C", self.repo, "merge", "--no-commit", self.restore],
                              capture_output=True, check=False).returncode

    def test_git_alone_merges_it_cleanly(self):
        self.assertEqual(self._clean_git_merge(), 0)
        _git(self.repo, "merge", "--abort")

    def test_land_merge_refuses_it_by_name(self):
        merged = land.merge(_Replayer(self.repo), self.checksum, self._row(self.restore), [])
        self.assertEqual(merged["state"], "conflict")
        self.assertIn(K0, merged["error"])

    def test_resolve_index_refuses_it(self):
        self.assertEqual(self._clean_git_merge(), 0)
        with self.assertRaises(staging_union.UnionRefused):
            staging_union.resolve_index(self.repo, [])
        _git(self.repo, "merge", "--abort")

    def test_merge_tree_gates_refuse_it(self):
        merged = staging_union.merge_tree(self.repo, self.checksum, self.restore)
        self.assertEqual(merged["conflicts"], [staging_union.PATH])
        self.assertIn(K0, merged["refused"])
        self.assertEqual(packet_candidates.merge_tree(
            self.repo, self.checksum, self.restore)["state"], "conflict")
        with self.assertRaises(ci.GelError):
            ci._merge_tree(self.repo, self.checksum, self.restore)


class OneSidedMalformedTest(_RepoCase):
    """The second review's case (#10651 B): only the lot changes the file, to
    a malformed one; git merges it cleanly, the gates must still refuse it."""

    def setUp(self):
        super().setUp()
        _git(self.repo, "checkout", "-q", "--detach", self.base)
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "target moves")
        self.target = _git(self.repo, "rev-parse", "HEAD")
        self.malformed = self._commit_raw(_text({K0: _entry(1)})[:-3] + b"\n",
                                          "malformed", parent=self.base)

    def test_git_alone_merges_it_cleanly(self):
        _git(self.repo, "checkout", "-q", "--detach", self.target)
        self.assertEqual(subprocess.run(
            ["git", "-C", self.repo, "merge", "--no-commit", self.malformed],
            capture_output=True, check=False).returncode, 0)
        with self.assertRaises(staging_union.UnionRefused):
            staging_union.resolve_index(self.repo, [])
        _git(self.repo, "merge", "--abort")

    def test_merge_gates_refuse_it(self):
        merged = land.merge(_Replayer(self.repo), self.target, self._row(self.malformed), [])
        self.assertEqual(merged["state"], "conflict")
        self.assertIn("malformed", merged["error"])
        tree = staging_union.merge_tree(self.repo, self.target, self.malformed)
        self.assertEqual(tree["conflicts"], [staging_union.PATH])
        self.assertIn("malformed", tree["refused"])
        self.assertEqual(packet_candidates.merge_tree(
            self.repo, self.target, self.malformed)["state"], "conflict")
        with self.assertRaises(ci.GelError):
            ci._merge_tree(self.repo, self.target, self.malformed)

    def test_a_malformed_target_does_not_block_an_unrelated_lot(self):
        """Nothing the lot brings: the result equals the target, no refusal."""
        other = self._commit_raw(b"{oops\n", "broken target", parent=self.base)
        with open(os.path.join(self.repo, "README"), "w") as fh:
            fh.write("x\n")
        _git(self.repo, "checkout", "-q", "--detach", self.base)
        _git(self.repo, "add", "README")
        _git(self.repo, "commit", "-q", "-m", "unrelated")
        unrelated = _git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(staging_union.merge_tree(self.repo, other, unrelated)["refused"])


class SameTreeTest(_RepoCase):
    """Every gate that recomputes a merge tree finds the train's tree."""

    def test_gates_see_the_landing_tree(self):
        landed = land.merge(_Replayer(self.repo), self.one, self._row(self.two), [])
        tree = _git(self.repo, "rev-parse", landed["sha"] + "^{tree}")
        self.assertEqual(staging_union.merge_tree(self.repo, self.one, self.two)["tree"], tree)
        candidate = packet_candidates.merge_tree(self.repo, self.one, self.two)
        self.assertEqual((candidate["state"], candidate["tree"]), ("clean", tree))
        self.assertEqual(ci._merge_tree(self.repo, self.one, self.two), tree)
        self.assertEqual(packet_candidates.mechanical_union(
            self.repo, self.one, self.two, landed["sha"]), "")

    def test_a_divergent_key_is_never_a_mechanical_line_union(self):
        merged = packet_candidates.merge_tree(self.repo, self.one, self.bad)
        self.assertEqual(merged["files"], [staging_union.PATH])
        self.assertIn(K1, merged["detail"])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#9816 (manaty/ameesh#7113): the host gate signs the canon read, not the
host's checkout.

The periodic sync signature hashed every loader finding, text included:
`canon-local-divergence` names the checkout HEAD, `member-absent` a local
path, `canon-fetch-failed` a transient error. Two reads of the same snapshot
then differed (a fast-forward of the checkout changed the signature) and the
host gate logged a snapshot mismatch every pass while `canon check` was
green. Those observations are no longer signed; a content finding still is.

Sensitive class (canon, host gate): review by another family.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import canon, canon_sync
from ameesh import runner as runner_mod

from .test_canon import EXAMPLE, _TmpMixin, commit_all, fiche, git, publish, write


def _signature(loaded) -> str:
    with mock.patch.object(canon_sync, "configured_ref", return_value="origin/main"):
        return canon_sync._sync_signature(None, loaded)


def _canon(findings) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id="team", is_default=True, load_findings=list(findings),
        sources=[types.SimpleNamespace(member="home", commit="abc", mode="git")])


class HostObservationTest(_TmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.make_tmp()
        _bare, self.upstream = publish(workspace, "acme", EXAMPLE)
        self.clone = os.path.join(workspace, "host-clone")
        git(workspace, "clone", "-q", os.path.join(workspace, "remotes", "acme.git"),
            self.clone)

    def test_a_checkout_behind_the_read_commit_signs_like_an_aligned_one(self):
        # the canon moves upstream; this host fetched it but its checkout did
        # not follow: only origin/main is read, HEAD is merely observed
        write(self.upstream, "agents/ouvrier.md", fiche(
            type="Agent", title="ouvrier", responsible="human:bruno"))
        commit_all(self.upstream)
        git(self.clone, "fetch", "-q", "origin")
        behind = canon.load(self.clone)
        self.assertIn("canon-local-divergence", {f.code for f in behind.load_findings})
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        aligned = canon.load(self.clone)
        self.assertNotIn("canon-local-divergence", {f.code for f in aligned.load_findings})
        self.assertEqual([s.commit for s in behind.sources],
                         [s.commit for s in aligned.sources])
        self.assertEqual(_signature(behind), _signature(aligned))

    def test_uncommitted_local_files_do_not_change_the_signature(self):
        clean = canon.load(self.clone)
        write(self.clone, "agents/intrus.md", fiche(type="Agent", title="intrus"))
        dirty = canon.load(self.clone)
        self.assertIn("canon-worktree-dirty", {f.code for f in dirty.load_findings})
        self.assertEqual(_signature(clean), _signature(dirty))

    def test_a_new_canon_commit_still_changes_the_signature(self):
        before = _signature(canon.load(self.clone))
        write(self.upstream, "agents/ouvrier.md", fiche(
            type="Agent", title="ouvrier", responsible="human:bruno"))
        commit_all(self.upstream)
        git(self.clone, "pull", "-q", "--ff-only")
        self.assertNotEqual(before, _signature(canon.load(self.clone)))


class SignedFindingsTest(unittest.TestCase):
    def test_host_observations_are_not_signed(self):
        observed = [
            canon.Finding("member-absent", canon.WARNING,
                          "member api-gw without workspace_path: not read", member="api-gw"),
            canon.Finding("member-absent", canon.WARNING,
                          "member dw missing locally (/Users/x/dev/dw): not read",
                          member="dw"),
            canon.Finding("canon-local-divergence", canon.WARNING,
                          "the local clone (HEAD 0123456789ab) differs", member="home"),
            canon.Finding("canon-fetch-failed", canon.WARNING, "timeout", member="home"),
        ]
        self.assertEqual(_signature(_canon([])), _signature(_canon(observed)))

    def test_a_content_finding_is_still_signed(self):
        content = canon.Finding("fiche-invalid", canon.ERROR, "bad card",
                                member="home", path="agents/x.md")
        self.assertNotEqual(_signature(_canon([])), _signature(_canon([content])))


class IncompleteLogTest(unittest.TestCase):
    """The runner logs an incomplete pass once per reason, not every 30 s."""

    def test_same_reason_logged_once_until_recovery(self):
        host = types.SimpleNamespace()
        log = runner_mod.Runner._canon_incomplete
        with mock.patch.object(runner_mod, "log_async") as log_async:
            for _ in range(3):
                log(host, "team", "canon team: snapshot mismatch: local a, shared b")
            self.assertEqual(log_async.call_count, 1)
            log(host, "team", "canon team: snapshot mismatch: local a, shared c")
            self.assertEqual(log_async.call_count, 2)
            # a result too old: its age moves each pass, the reason does not
            log(host, "team", "canon team: too old (age 61.0s, max 60.0s)")
            log(host, "team", "canon team: too old (age 91.5s, max 60.0s)")
            self.assertEqual(log_async.call_count, 3)
            log(host, "other", "canon other: snapshot mismatch: local a, shared b")
            self.assertEqual(log_async.call_count, 4)
            log(host, "team", None)          # the pass completed: rearmed
            log(host, "team", "canon team: too old (age 61.0s, max 60.0s)")
            self.assertEqual(log_async.call_count, 5)
        self.assertIn("host gate: canon sync incomplete: canon team",
                      log_async.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

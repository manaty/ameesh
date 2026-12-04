# SPDX-License-Identifier: AGPL-3.0-only
"""#9788 (manaty/ameesh#7035): a canon sync from a scoped subtree must never
delete the shared `project_modules` rows.

A host may configure `AMEESH_CANON=<home>/ameesh`, the subtree that the root
`federation.yaml` of the enclosing repository scopes (`extensions.ameesh.scope:
ameesh`). Before this lot, `canon.load` left `canon.federation` empty for it,
`modules.sync` resolved no declaration and deleted every module row of the
canon key, undoing the correct sync another writer did of the same commit.

* `canon.load` of such a subtree reads the root manifest at the same commit;
  a subtree the root manifest does not scope stays without a manifest;
* `modules.sync` of a canon without any manifest writes nothing; a reviewed
  withdrawal still arrives with a manifest and still removes its rows;
* `canon_sync: off` (`AMEESH_CANON_SYNC=0`): the runner never syncs, not even
  once at startup (`canon_sync_interval: 0` still did).
"""
from __future__ import annotations

import os
import types as types_mod
import unittest
from unittest import mock

from tests import support  # noqa: F401  isolate host config before product imports
from ameesh import canon, config, modules
from ameesh import runner as runner_mod
from ameesh.modules.storage import ModuleStore

from . import test_canon
from .test_canon import _TmpMixin, commit_all, git, publish, write
from .test_l98_modules_activation import (FakeEntryPoint, canon_with, external_points,
                                          federation, sample)

ROOT_MANIFEST = (
    'federation: "0.1"\nroot: home\nmembers:\n'
    "  - id: home\n    ref: main\n    bundle: .\n    entrypoint: index.md\n"
    "    workspace_path: home\n    enforcement: required\n"
    "extensions:\n  ameesh:\n    scope: %s\n    projects:\n"
    "      thepackengers:\n        modules: [%s]\n")

PACKAGE = ("---\ntype: WorkPackage\ntitle: jalon pt\nkind: milestone\n"
           "responsible: human:bob\nteam: thepackengers\n---\n")


def pairs(db):
    return sorted((row["project"], row["module"]) for row in ModuleStore(db).stored())


def tpk_points():
    return external_points(FakeEntryPoint(sample(types=("parcel",), name="tpk"),
                                          name="tpk"))


class ScopedSubtreeLoadTest(_TmpMixin, unittest.TestCase):
    """`canon.load` of the subtree the root manifest scopes."""

    def home(self, scope="ameesh", modules_="tpk"):
        _bare, clone = publish(self.make_tmp(), "home")
        write(clone, "federation.yaml", ROOT_MANIFEST % (scope, modules_))
        write(clone, "org/index.md", "---\ntype: Index\ntitle: org\n---\n")
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        commit_all(clone, "home")
        return clone

    def test_the_subtree_reads_the_root_manifest(self):
        clone = self.home()
        whole = canon.load(clone)
        scoped = canon.load(os.path.join(clone, "ameesh"))
        self.assertIsNotNone(scoped.federation)
        self.assertEqual(scoped.federation, whole.federation)
        # the subtree is the scope: every card of it is read, no scope inside
        self.assertEqual([p.id for p in scoped.packages], ["pt"])
        self.assertEqual(scoped.scopes, {})
        # the canon's identity is unchanged (state key, card references)
        self.assertEqual((scoped.id, scoped.id_source), ("ameesh", canon.ID_FROM_DIRECTORY))
        with tpk_points():
            self.assertEqual(modules.declarations(scoped.federation, scoped),
                             modules.declarations(whole.federation, whole))
            self.assertEqual([(r["project"], r["module"])
                              for r in modules.declarations(scoped.federation, scoped)],
                             [("thepackengers", "tpk")])
        self.assertIn("federation-root-inherited", {f.code for f in scoped.load_findings})

    def test_the_root_manifest_is_read_at_the_loaded_commit(self):
        clone = self.home()
        # a local, unpublished change of the root manifest is not the snapshot
        write(clone, "federation.yaml", ROOT_MANIFEST % ("ameesh", "it"))
        commit_all(clone, "local", push=False)
        scoped = canon.load(os.path.join(clone, "ameesh"))
        projects = scoped.federation["extensions"]["ameesh"]["projects"]
        self.assertEqual(projects["thepackengers"]["modules"], ["tpk"])
        # an explicit ref reads the manifest of that commit
        head = git(clone, "rev-parse", "HEAD")
        pinned = canon.load(os.path.join(clone, "ameesh"), ref=head)
        projects = pinned.federation["extensions"]["ameesh"]["projects"]
        self.assertEqual(projects["thepackengers"]["modules"], ["it"])

    def test_a_subtree_outside_the_scope_gets_no_manifest(self):
        clone = self.home(scope="ameesh")
        self.assertIsNone(canon.load(os.path.join(clone, "org")).federation)

    def test_a_root_manifest_without_scope_is_not_inherited(self):
        clone = self.home()
        manifest = (ROOT_MANIFEST % ("ameesh", "tpk")).replace("    scope: ameesh\n", "")
        write(clone, "federation.yaml", manifest)
        commit_all(clone, "no scope")
        self.assertIsNone(canon.load(os.path.join(clone, "ameesh")).federation)

    def test_a_subtree_with_its_own_manifest_keeps_it(self):
        clone = self.home()
        write(clone, "ameesh/federation.yaml",
              'federation: "0.1"\nmembers: []\nextensions:\n  ameesh:\n    projects:\n'
              "      acme:\n        modules: [it]\n")
        commit_all(clone, "own manifest")
        scoped = canon.load(os.path.join(clone, "ameesh"))
        self.assertEqual(list(scoped.federation["extensions"]["ameesh"]["projects"]),
                         ["acme"])


class NoManifestSyncTest(test_canon._CanonDbCase):
    """`modules.sync` never shrinks the rows of a canon without a manifest."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM project_modules")

    def test_a_canon_without_manifest_deletes_no_row(self):
        applied = canon_with(packages=("thepackengers",), federation_=federation(
            projects={"thepackengers": {"modules": ["tpk"]}}))
        with tpk_points():
            modules.sync(self.db, applied)
            self.assertEqual(pairs(self.db), [("thepackengers", "tpk")])
            bare = canon_with(packages=("thepackengers",))
            bare.federation = None
            modules.sync(self.db, bare)
        self.assertEqual(pairs(self.db), [("thepackengers", "tpk")])

    def test_a_reviewed_withdrawal_still_removes_the_rows(self):
        applied = canon_with(packages=("thepackengers",), federation_=federation(
            projects={"thepackengers": {"modules": ["tpk"]}}))
        withdrawn = canon_with(packages=("thepackengers",), federation_=federation())
        with tpk_points():
            modules.sync(self.db, applied)
            modules.sync(self.db, withdrawn)
        self.assertEqual(pairs(self.db), [])


class ScopedSubtreeSyncTest(test_canon._CanonDbCase):
    """The incident of the ticket: the root writer, then a runner child."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM project_modules")

    def test_the_subtree_sync_keeps_the_root_writer_rows(self):
        _bare, clone = publish(self.make_tmp(), "home")
        write(clone, "federation.yaml", ROOT_MANIFEST % ("ameesh", "tpk"))
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        commit_all(clone, "home")
        with tpk_points():
            modules.sync(self.db, canon.load(clone))
            self.assertEqual(pairs(self.db), [("thepackengers", "tpk")])
            modules.sync(self.db, canon.load(os.path.join(clone, "ameesh")))
        self.assertEqual(pairs(self.db), [("thepackengers", "tpk")])

    def test_a_complete_subtree_writes_the_same_rows(self):
        # the scope is exactly the subtree and no other member: nothing more
        # is read by the whole canon, the subtree is a full writer
        _bare, clone = publish(self.make_tmp(), "home")
        write(clone, "federation.yaml", ROOT_MANIFEST % ("ameesh", "tpk"))
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        commit_all(clone, "home")
        scoped = canon.load(os.path.join(clone, "ameesh"))
        self.assertIs(scoped.federation_partial, False)
        with tpk_points():
            modules.sync(self.db, scoped)
        self.assertEqual(pairs(self.db), [("thepackengers", "tpk")])

    def partial_home(self, extra_members=""):
        _bare, clone = publish(self.make_tmp(), "home")
        write(clone, "federation.yaml", (
            'federation: "0.1"\nroot: home\nmembers:\n'
            "  - id: home\n    ref: main\n    bundle: .\n    entrypoint: index.md\n"
            "    workspace_path: home\n    enforcement: required\n%s"
            "extensions:\n  ameesh:\n    scope: [ameesh, autre]\n    modules: [tpk]\n"
            % extra_members))
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        write(clone, "autre/plan/pa.md", PACKAGE.replace("thepackengers", "acme")
              .replace("jalon pt", "jalon pa"))
        commit_all(clone, "home")
        return clone

    def test_a_partial_subtree_never_shrinks_the_whole_canon_rows(self):
        # review B (mty-amh-impl-11): a federation module, a project read only
        # under another folder of the scope
        clone = self.partial_home()
        with tpk_points():
            modules.sync(self.db, canon.load(clone))
            self.assertEqual(pairs(self.db), [("acme", "tpk"), ("thepackengers", "tpk")])
            scoped = canon.load(os.path.join(clone, "ameesh"))
            self.assertIs(scoped.federation_partial, True)
            modules.sync(self.db, scoped)
            self.assertEqual(pairs(self.db), [("acme", "tpk"), ("thepackengers", "tpk")])
            # alone, a partial view writes nothing either (no wrong options)
            self.db.execute("DELETE FROM project_modules")
            modules.sync(self.db, scoped)
        self.assertEqual(pairs(self.db), [])

    def test_another_member_makes_the_subtree_partial(self):
        clone = self.partial_home(
            "  - id: ext\n    ref: main\n    bundle: .\n    workspace_path: ext\n")
        write(clone, "federation.yaml", open(os.path.join(clone, "federation.yaml"),
                                             encoding="utf-8").read()
              .replace("scope: [ameesh, autre]", "scope: ameesh"))
        commit_all(clone, "one folder, two members")
        scoped = canon.load(os.path.join(clone, "ameesh"))
        self.assertIsNotNone(scoped.federation)
        self.assertIs(scoped.federation_partial, True)


class ScopedSubtreeRevisionTest(_TmpMixin, unittest.TestCase):
    """Review B (mty-amh-impl-11): the subtree reads the revision the whole
    canon reads, the root member's `ref` of its manifest."""

    def test_the_subtree_follows_the_root_member_ref(self):
        _bare, clone = publish(self.make_tmp(), "home")
        git(clone, "checkout", "-q", "-b", "stable")
        write(clone, "federation.yaml",
              (ROOT_MANIFEST % ("ameesh", "tpk")).replace("ref: main", "ref: stable"))
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "stable")
        git(clone, "push", "-q", "origin", "stable")
        git(clone, "checkout", "-q", "main")
        write(clone, "federation.yaml",
              (ROOT_MANIFEST % ("ameesh", "it")).replace("ref: main", "ref: stable"))
        write(clone, "ameesh/plan/pt.md", PACKAGE)
        commit_all(clone, "main")
        whole = canon.load(clone)
        scoped = canon.load(os.path.join(clone, "ameesh"))
        self.assertEqual(whole.rev, "origin/stable")
        self.assertEqual(scoped.rev, "origin/stable")
        self.assertEqual(scoped.sources[0].commit, whole.sources[0].commit)
        self.assertEqual(scoped.federation, whole.federation)
        self.assertEqual(scoped.federation_root,
                         "federation.yaml@%s" % whole.sources[0].commit)


class CanonSyncOffTest(unittest.TestCase):
    def cfg(self, env=None, raw="{}"):
        path = os.path.join(self.tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(raw)
        env = dict(env or {}, AMEESH_CONFIG=path, AMEESH_STATE=self.tmp)
        with mock.patch.dict(os.environ, env, clear=False):
            return config.load(dict(os.environ), register_credentials=False)

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="ameesh-9788-")
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def test_default_is_on(self):
        self.assertIs(self.cfg().canon_sync, True)

    def test_environment_and_file_turn_it_off(self):
        self.assertIs(self.cfg({"AMEESH_CANON_SYNC": "off"}).canon_sync, False)
        self.assertIs(self.cfg(raw='{"canon_sync": "off"}').canon_sync, False)
        self.assertIs(self.cfg(raw='{"canon_sync": false}').canon_sync, False)
        with self.assertRaises(SystemExit):
            self.cfg(raw='{"canon_sync": "sometimes"}')

    def test_the_runner_never_syncs_when_off(self):
        import threading
        fake = types_mod.SimpleNamespace(
            mediated=False, once=False, canon_thread=None, canon_sync_interval=0.0,
            cfg=types_mod.SimpleNamespace(canon="/canon", canon_sync=False, tenant=""),
            _gate_settled=threading.Event(),
            _canon_sync_pass=mock.Mock(side_effect=AssertionError("synced")))
        runner_mod.Runner.start_canon_sync(fake)
        self.assertTrue(fake._gate_settled.is_set())
        fake._canon_sync_pass.assert_not_called()
        # the guard runs before any write: the writer admission is not needed
        self.assertIs(runner_mod.Runner.canon_sync_once.__wrapped__(fake), True)


if __name__ == "__main__":
    unittest.main()

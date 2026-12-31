# SPDX-License-Identifier: AGPL-3.0-only
"""#10474 : diff prouvé depuis git et gel retenu = celui de la fusion.

Le 14/12, 17 lots livrés portaient 51 holds `hold_undeployed` à tort : les
jalons sont rendus du plus récent au plus ancien et `_lot_inputs` gardait le
dernier lu, donc le **premier** gel ; l'empreinte (écrite au dernier gel)
était alors jugée périmée et le lot retenait tous les composants hors
staging. Les témoins couvrent le choix du gel, la preuve par l'empreinte
(dernier gel ou fusion), le recalcul depuis git (delta de regel, commit de
fusion) et le repli conservateur compté.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import deployed_paths as dp
from ameesh import mechanics
from ameesh import undeployed_holds as uh

REPO = Path(__file__).resolve().parents[1]


def component(name, placement="staging", executor="staging"):
    return {"name": name, "host_classes": ["agents"], "placement": placement,
            "executor": executor, "proof": "venv-path",
            "probe": ["/bin/true"], "requires": []}


REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [component("runtime"),
                   component("vm-adapter", "root", "bureau"),
                   component("adapter-catchup", "root", "bureau"),
                   component("adapter-reinstall", "root", "bureau")]}))


def path_map(*rules):
    return dp.compile_path_map(
        json.dumps({"schema": dp.SCHEMA, "rules": list(rules)}), REGISTRY)


MAP = path_map(
    {"id": "code", "paths": ["src/*"], "components": ["runtime"]},
    {"id": "adapter", "paths": ["deploy/vm-adapter/*"],
     "components": ["vm-adapter"]},
    {"id": "helpers", "paths": ["deploy/vm-adapter/remote/*"],
     "components": ["adapter-catchup", "adapter-reinstall"]},
    {"id": "docs", "paths": ["docs/*"], "components": []})


def release(sha="a" * 40, version="2.30.0", activated_at=1000.0):
    return cr.Release(sha, activated_at, 1, version)


def pair(host, name, state, *, placement="root", age_s=1000.0):
    return cr.Pair(host=host, component=name, required=True, state=state,
                   detail="", age_s=age_s, placement=placement, online=None)


def report(pairs):
    return cr.Report(release(), tuple(pairs), stable=True, now=2000.0,
                     previous=())


def milestones(*rows):
    """Les jalons tels que la base les rend : du plus récent au plus ancien."""
    return [{"kind": kind, "sha": sha, "at_ts": at, "annulled": False}
            for kind, sha, at in rows]


def lot_inputs(rows, marks, *, repo="", target="", ident=10474):
    item = {"id": ident, "title": "lot", "state": "delivered",
            "app": "ameesh", "branch": "lot/test", "branch_target": "main"}
    with mock.patch.object(uh.work, "get", return_value=item), \
         mock.patch.object(uh.storage, "of") as of:
        of.return_value.work.milestones.return_value = marks
        of.return_value.work_footprints.for_items.return_value = rows
        return uh._lot_inputs(object(), ident, {"activated_at": 1000.0},
                              REGISTRY, MAP, repo=repo or None, target=target)


def diff_rows(head, *paths):
    return [{"source": "diff", "path": path, "head": head} for path in paths]


class GitRepo:
    """Un dépôt git de témoin, isolé de la configuration de l'hôte."""

    def __init__(self, root):
        Path(root).mkdir(parents=True, exist_ok=True)
        self.root = str(root)
        self.env = dict(os.environ, HOME=self.root, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="témoin",
                        GIT_AUTHOR_EMAIL="temoin@example.invalid",
                        GIT_COMMITTER_NAME="témoin",
                        GIT_COMMITTER_EMAIL="temoin@example.invalid")
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env,
                              check=True, capture_output=True, text=True)

    def commit(self, path, text, message):
        target = Path(self.root) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def checkout(self, *args):
        self.git("checkout", "-q", *args)


class DeliveredFreezeTest(unittest.TestCase):
    """Le gel retenu est celui de la fusion, pas le premier de l'histoire."""

    FIRST = "1" * 40
    LAST = "2" * 40

    def test_footprint_at_the_latest_freeze_is_conclusive(self):
        marks = milestones(("merged", self.LAST, 2000.0),
                           ("frozen", self.LAST, 1900.0),
                           ("frozen", self.FIRST, 1000.0))
        lot = lot_inputs(diff_rows(self.LAST, "docs/guide.md"), marks)
        self.assertTrue(lot.conclusive,
                        "l'empreinte du dernier gel est une preuve")
        self.assertEqual((), tuple(touch for touch in lot.touches
                                   if touch.placement != "staging"))

    def test_the_first_freeze_is_never_the_proof(self):
        marks = milestones(("frozen", self.LAST, 1900.0),
                           ("frozen", self.FIRST, 1000.0))
        lot = lot_inputs(diff_rows(self.FIRST, "docs/guide.md"), marks)
        self.assertFalse(lot.conclusive,
                         "l'empreinte du premier gel ne couvre pas le dernier")

    def test_footprint_at_the_merge_head_is_a_proof(self):
        rows = diff_rows(self.LAST, "src/ameesh/run.py")
        changes, complete = uh._diff_changes(
            rows, frozen_sha=self.FIRST, merge_sha=self.LAST)
        self.assertTrue(complete)
        self.assertEqual(["src/ameesh/run.py"],
                         [change.path for change in changes])

    def test_a_freeze_after_the_merge_is_not_the_delivered_content(self):
        # Un regel postérieur (même tête ou non) ne décrit pas la livraison.
        post = "3" * 40
        self.assertEqual("", uh._delivered_freeze(
            [(post, 3000.0)], self.LAST, 2000.0))
        self.assertEqual(self.LAST, uh._delivered_freeze(
            [(post, 3000.0), (self.LAST, 1900.0), (self.FIRST, 1000.0)],
            self.LAST, 2000.0))

    def test_missing_merge_timestamp_does_not_guess_a_freeze(self):
        # B de cx2 : sans horodatage de fusion, un gel postérieur n'est pas
        # daté avant elle ; on ne le promeut pas en preuve du contenu livré.
        self.assertEqual("", uh._delivered_freeze(
            [("3" * 40, 3000.0)], self.LAST, 0.0))

    def test_the_latest_freeze_before_the_merge_is_kept(self):
        before = "4" * 40
        older = "5" * 40
        self.assertEqual(before, uh._delivered_freeze(
            [("3" * 40, 3000.0), (before, 1900.0), (older, 1000.0)],
            self.LAST, 2000.0))


class GitProofTest(unittest.TestCase):
    """Le diff manquant se recalcule de git, jamais d'une estimation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = GitRepo(Path(self.tmp.name) / "repo")

    def test_refrozen_lot_extends_the_footprint_with_the_git_delta(self):
        base = self.repo.commit("docs/base.md", "base\n", "base")
        self.repo.checkout("-b", "lot")
        first = self.repo.commit("deploy/vm-adapter/remote/check.py",
                                 "check\n", "premier gel")
        last = self.repo.commit("docs/guide.md", "guide\n", "regel")
        self.assertNotEqual(base, first)
        marks = milestones(("merged", last, 2000.0),
                           ("frozen", last, 1900.0),
                           ("frozen", first, 1000.0))
        rows = diff_rows(first, "deploy/vm-adapter/remote/check.py")
        lot = lot_inputs(rows, marks, repo=self.repo.root, target="main")
        self.assertTrue(lot.conclusive, "le delta git prouve le diff")
        self.assertEqual({"adapter-catchup", "adapter-reinstall", "vm-adapter"},
                         {touch.component for touch in lot.touches
                          if touch.placement != "staging"})
        self.assertIn("docs/guide.md", lot.paths)

    def test_merged_lot_is_proved_by_its_landing_merge(self):
        self.repo.commit("docs/base.md", "base\n", "base")
        self.repo.checkout("-b", "lot")
        head = self.repo.commit("deploy/vm-adapter/remote/check.py",
                                "check\n", "lot")
        self.repo.checkout("main")
        self.repo.git("merge", "-q", "--no-ff", "lot", "-m", "composition")
        marks = milestones(("merged", head, 2000.0),
                           ("frozen", head, 1900.0))
        lot = lot_inputs(diff_rows("f" * 40, "stale.py"), marks,
                         repo=self.repo.root, target="main")
        self.assertTrue(lot.conclusive, "le commit de fusion prouve le lot")
        self.assertEqual({"adapter-catchup", "adapter-reinstall", "vm-adapter"},
                         {touch.component for touch in lot.touches
                          if touch.placement != "staging"})

    def test_post_merge_freeze_does_not_hide_the_delivered_hold(self):
        # B de cx2 : fusion livrant les helpers, puis regel doc seule sans
        # gel antérieur conservé. L'empreinte du regel ne prouve pas la
        # livraison ; le commit de fusion rend le hold vm-adapter.
        self.repo.commit("docs/base.md", "base\n", "base")
        self.repo.checkout("-b", "lot")
        head = self.repo.commit("deploy/vm-adapter/remote/check.py",
                                "check\n", "lot")
        self.repo.checkout("main")
        self.repo.git("merge", "-q", "--no-ff", "lot", "-m", "composition")
        self.repo.checkout("lot")
        post = self.repo.commit("docs/guide.md", "guide\n", "regel post-fusion")
        marks = milestones(("frozen", post, 3000.0),
                           ("merged", head, 2000.0))
        lot = lot_inputs(diff_rows(post, "docs/guide.md"), marks,
                         repo=self.repo.root, target="main")
        self.assertTrue(lot.conclusive, "la fusion prouve le contenu livré")
        self.assertEqual({"adapter-catchup", "adapter-reinstall", "vm-adapter"},
                         {touch.component for touch in lot.touches
                          if touch.placement != "staging"})
        self.assertEqual(("deploy/vm-adapter/remote/check.py",), lot.paths)

    def test_forge_merge_commit_is_proved_by_its_first_parent(self):
        # Fusion GitHub enregistrée par la forge : la tête de preuve est le
        # commit de fusion lui-même ; son premier parent donne le contenu.
        self.repo.commit("docs/base.md", "base\n", "base")
        self.repo.checkout("-b", "lot")
        self.repo.commit("deploy/vm-adapter/remote/check.py",
                         "check\n", "lot")
        self.repo.checkout("main")
        self.repo.git("merge", "-q", "--no-ff", "lot", "-m",
                      "Merge pull request")
        merge = self.repo.git("rev-parse", "HEAD").stdout.strip()
        self.repo.checkout("lot")
        post = self.repo.commit("docs/guide.md", "guide\n", "regel post-fusion")
        marks = milestones(("frozen", post, 3000.0),
                           ("merged", merge, 2000.0))
        lot = lot_inputs(diff_rows(post, "docs/guide.md"), marks,
                         repo=self.repo.root, target="main")
        self.assertTrue(lot.conclusive)
        self.assertEqual(("deploy/vm-adapter/remote/check.py",), lot.paths)

    def test_branch_merge_commit_is_not_taken_for_the_landing(self):
        # La tête gelée a fusionné la cible dans la branche : son diff contre
        # son premier parent est la cible, pas le lot. Seule la fusion qui l'a
        # posée dans la cible prouve le contenu livré.
        self.repo.commit("docs/base.md", "base\n", "base")
        self.repo.checkout("-b", "lot")
        self.repo.commit("deploy/vm-adapter/remote/check.py",
                         "check\n", "lot")
        self.repo.checkout("main")
        self.repo.commit("docs/base.md", "base v2\n", "cible avance")
        self.repo.checkout("lot")
        self.repo.git("merge", "-q", "--no-ff", "main", "-m",
                      "merge de la cible dans la branche")
        head = self.repo.git("rev-parse", "HEAD").stdout.strip()
        self.repo.checkout("main")
        self.repo.git("merge", "-q", "--no-ff", "lot", "-m", "composition")
        marks = milestones(("merged", head, 2000.0),
                           ("frozen", head, 1900.0))
        lot = lot_inputs(diff_rows("f" * 40, "stale.py"), marks,
                         repo=self.repo.root, target="main")
        self.assertTrue(lot.conclusive)
        self.assertEqual(("deploy/vm-adapter/remote/check.py",), lot.paths,
                         "le diff de la fusion de la cible ne doit pas fuir")

    def test_unreadable_git_keeps_the_conservative_fallback(self):
        marks = milestones(("merged", "a" * 40, 2000.0),
                           ("frozen", "a" * 40, 1900.0))
        lot = lot_inputs(diff_rows("f" * 40, "stale.py"), marks,
                         repo=self.repo.root, target="main")
        self.assertFalse(lot.conclusive)
        self.assertTrue(lot.diff_complete is False)


class MapProofTest(unittest.TestCase):
    """La carte réelle : helpers root et fermeture de `ameesh.vm_adapter`."""

    @classmethod
    def setUpClass(cls):
        cls.registry = dc.load_registry(REPO / "deploy" / "components.json")
        cls.map = dp.load_path_map(REPO / "deploy" / "deployed-paths.json",
                                   cls.registry)

    def touched(self, *paths):
        return dp.components_touched(
            self.registry, self.map,
            [dp.Change("M", path) for path in paths])

    def test_remote_helper_scripts_hold_their_own_component(self):
        # #10488 : la carte ne range plus tout ``remote/*`` sous les deux
        # helpers ; chaque script porte le sien.
        for path, name in (
                ("deploy/vm-adapter/remote/adapter-catchup.py",
                 "adapter-catchup"),
                ("deploy/vm-adapter/remote/adapter-reinstall.py",
                 "adapter-reinstall")):
            with self.subTest(path=path):
                self.assertEqual((name,),
                                 self.touched(path).components())

    def test_checks_file_holds_no_helper(self):
        # #10452 : health.py est reposé par le staging (adapter-catchup) ; il
        # ne doit plus retenir les helpers root.
        impact = self.touched("deploy/vm-adapter/remote/checks/health.py")
        self.assertTrue(impact.conclusive)
        self.assertEqual((), impact.components())

    def test_package_code_outside_the_closure_does_not_hold_vm_adapter(self):
        impact = self.touched("src/ameesh/debit.py")
        self.assertIn("runtime", impact.components())
        self.assertNotIn("vm-adapter", impact.components())

    def test_doc_only_lot_poses_no_hold(self):
        impact = self.touched("docs/guide.md")
        self.assertTrue(impact.conclusive)
        plans = uh.assess(
            [uh.Lot(10474, "doc", "b" * 40, 1000.0, impact.touches,
                    impact.unknown_paths, impact.invalid_changes)],
            report=report([pair("a", "vm-adapter", dc.BEHIND),
                           pair("a", "adapter-catchup", dc.BEHIND),
                           pair("a", "adapter-reinstall", dc.BEHIND)]),
            bounds=mechanics.DeployedBounds(staging_missed_releases=1,
                                            root_age_seconds=86400,
                                            poste_missed_releases=1, bureau_goal_catchup_age_seconds=9600),
            registry=self.registry, current={}, now=2000.0)
        self.assertEqual((), plans)


class UnprovenCountTest(unittest.TestCase):
    """Le repli conservateur d'un diff non prouvé est compté, jamais muet."""

    def document(self, bounds):
        import types
        return types.SimpleNamespace(deployed=bounds)

    def test_reconcile_lists_the_unproven_lots(self):
        bounds = mechanics.DeployedBounds(staging_missed_releases=1,
                                          root_age_seconds=86400,
                                          poste_missed_releases=1, bureau_goal_catchup_age_seconds=9600)
        proven = uh.Lot(10474, "prouvé", "b" * 40, 1000.0, (), (), (),
                        diff_complete=True)
        unproven = uh.Lot(10475, "non prouvé", "c" * 40, 1000.0, (), (), (),
                          diff_complete=False)
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=self.document(bounds)), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10474: {}, 10475: {}}), \
             mock.patch.object(uh, "_lot_inputs",
                               side_effect=[proven, unproven]), \
             mock.patch.object(uh, "_current_holds", return_value={}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_deferrals", return_value={}), \
             mock.patch.object(uh, "_write", return_value=True):
            outcome = uh.reconcile_from_db(
                object(), object(), report([pair("a", "vm-adapter", dc.BEHIND)]),
                dry_run=True)
        self.assertEqual([10475], outcome["unproven"])
        self.assertEqual(2, outcome["lots"])


if __name__ == "__main__":
    unittest.main()

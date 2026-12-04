# SPDX-License-Identifier: AGPL-3.0-only
"""#9812 — un gel marqué sur un dépôt secondaire dont l'hôte n'a aucun clone.

Cas réel #9808 : les gels #50857/#50860/#50861 portent
`ameesh-freeze-repo: manaty/manaty-its`, mais l'hôte qui rejoue la
désignation (review-canon-refresh) n'a aucun clone de ce dépôt : « no
repository holds the frozen head », porte illisible, alerte « review GO →
merge » sans GO. L'hôte ouvre désormais un miroir nu du dépôt nommé (même
propriétaire qu'un dépôt déjà déclaré), y fetche la tête exacte, et le refus
nomme le dépôt quand rien ne l'obtient.
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import unittest
from unittest import mock

from ameesh import lot_class
from ameesh import review_designation_activation as act

from .test_6735_companion_freeze import _CompanionFixture


class MirrorOfAnUnclonedCompanionTest(_CompanionFixture):
    """Le clone compagnon n'est découvrable par aucune piste (#9812)."""

    companion_dir = "ailleurs"

    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(self.cfg,
                                       state_dir=os.path.join(self.tmp, "state"))
        self.db.execute("UPDATE work_items SET issue_ref = %s WHERE id = %s",
                        ("manaty/ameesh#9812", self.lot))
        # La « forge » : github.com/manaty/manaty-its servi par un dépôt nu
        # local ; aucun accès réseau.
        forge = os.path.join(self.tmp, "forge")
        bare = os.path.join(forge, "manaty", "manaty-its.git")
        os.makedirs(os.path.dirname(bare))
        subprocess.run(["git", "clone", "--quiet", "--bare", self.companion.root, bare],
                       check=True, capture_output=True)
        gitconfig = os.path.join(self.tmp, "gitconfig")
        with open(gitconfig, "w", encoding="utf-8") as handle:
            handle.write('[url "file://%s/"]\n\tinsteadOf = https://github.com/\n' % forge)
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": gitconfig})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Le clone compagnon n'est plus une piste : il a quitté l'hôte.
        subprocess.run(["rm", "-rf", self.companion.root], check=True)
        self.mirror = lot_class.mirror_path(self.cfg, "manaty/manaty-its")

    def mark(self, slug):
        row = self.companion_row()
        note = str(row.get("note") or "").replace("manaty/manaty-its", slug)
        self.db.execute("UPDATE work_item_milestones SET note = %s WHERE id = %s",
                        (note, int(row["id"])))

    def test_the_host_opens_a_mirror_and_reads_the_exact_head(self):
        repo = act._repository(self.db, self.cfg, self.lot_item(), self.part)
        self.assertEqual(os.path.realpath(repo), os.path.realpath(self.mirror))
        self.assertEqual(lot_class.named_repo_paths(self.cfg, self.lot_item(),
                                                    "manaty/manaty-its"),
                         [self.mirror])
        # Une seconde lecture, sans réseau, trouve la tête dans le miroir.
        self.assertEqual(os.path.realpath(act._repository(
            self.db, self.cfg, self.lot_item(), self.part, fetch=False)),
            os.path.realpath(self.mirror))

    def test_the_freeze_transaction_never_opens_a_mirror(self):
        self.assertEqual(act._repository(self.db, self.cfg, self.lot_item(),
                                         self.part, fetch=False), "")
        self.assertFalse(os.path.exists(self.mirror))

    def test_another_owner_never_opens_a_mirror_and_the_refusal_names_it(self):
        self.mark("intrus/manaty-its")
        self.assertEqual(act._repository(self.db, self.cfg, self.lot_item(),
                                         self.part), "")
        self.assertFalse(os.path.exists(
            lot_class.mirror_path(self.cfg, "intrus/manaty-its")))
        out = act.prepare_target(self.cfg, self.db, self.lot_item(), self.part)
        self.assertIsInstance(out, act.Unavailable)
        self.assertIn("freeze mark names intrus/manaty-its", str(out.why))


class MirrorPathTest(unittest.TestCase):
    def test_only_a_plain_github_slug_has_a_mirror(self):
        cfg = mock.Mock(state_dir="/state")
        self.assertEqual(lot_class.mirror_path(cfg, "Manaty/manaty-its"),
                         "/state/mirrors/manaty/manaty-its.git")
        for slug in ("", "manaty", "../x/y", "manaty/..", "-x/y", "a/b/c",
                     "manaty/its.git"):
            self.assertEqual(lot_class.mirror_path(cfg, slug), "", slug)


class CompanionTargetWarningTest(unittest.TestCase):
    """#9812 (2) : la cible d'un compagnon n'est pas celle du projet nexlink."""

    item = {"id": 9808, "app": "nexlink", "branch": "agent/x",
            "branch_target": "main"}

    def warn(self, declared_for_companion, named="manaty/manaty-its"):
        from ameesh import intake_neighbors

        def target(cfg, app, slug=""):
            if slug == "manaty/manaty-its":
                return declared_for_companion
            return "develop"

        with mock.patch.object(intake_neighbors, "_project_slug",
                               return_value="manaty/nexlink"), \
                mock.patch.object(intake_neighbors, "project_target", side_effect=target), \
                mock.patch.object(lot_class, "canon_clones", return_value=[]):
            return lot_class.target_warning(object(), dict(self.item), None,
                                            named_repo=named)

    def test_the_companion_target_is_not_compared_with_the_project(self):
        self.assertEqual(self.warn(""), "")
        self.assertEqual(self.warn("main"), "")

    def test_a_target_declared_for_the_companion_is_enforced(self):
        self.assertIn("declared for repository manaty/manaty-its", self.warn("release"))

    def test_the_project_repository_keeps_the_project_warning(self):
        self.assertIn("project nexlink declares develop",
                      self.warn("", named="manaty/nexlink"))


if __name__ == "__main__":
    unittest.main()

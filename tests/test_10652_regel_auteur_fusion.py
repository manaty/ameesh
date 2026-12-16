# SPDX-License-Identifier: AGPL-3.0-only
"""#10652 : le regel d'un réalignement contrôle aussi l'auteur des fusions.

La porte de fusion lit l'auteur Git des fusions du delta gelé
(`merge_queue._complete_authors` -> `_merge_authors`) et l'ajoute aux auteurs
de la tête. Si la fusion de la cible dans la branche a été écrite par un
relecteur désigné (ou par un agent d'une autre famille que l'auteur du lot),
la porte refuserait l'avis reporté par le regel (#9949) et le lot perdrait sa
validation (#10648). Le regel doit donc s'abstenir, comme pour un commit de
contenu écrit par un relecteur.
"""
from __future__ import annotations

import subprocess

from ameesh import verdict_carry, work

from .test_2487_designation_carry import ENV, _Fixture
from . import test_9943_auto_regel as base


def _git_as(root: str, name: str, *args: str) -> str:
    env = dict(ENV, GIT_AUTHOR_NAME=name,
               GIT_AUTHOR_EMAIL="%s@ameesh.invalid" % name,
               GIT_COMMITTER_NAME=name,
               GIT_COMMITTER_EMAIL="%s@ameesh.invalid" % name)
    return subprocess.run(["git", "-C", root, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


class MergeAuthorRefreezeTest(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        verdict_carry._refreeze_seen.clear()
        self.addCleanup(verdict_carry._refreeze_seen.clear)

    _validated = base.AutoRefreezeTest._validated
    _observe = base.AutoRefreezeTest._observe
    _freeze = base.AutoRefreezeTest._freeze
    _verdicts_on = base.AutoRefreezeTest._verdicts_on
    _mine = base.AutoRefreezeTest._mine

    def _merge_target_as(self, name: str) -> str:
        """La fusion de la cible dans la branche du lot, écrite par `name`."""
        _git_as(self.repo.root, name, "switch", "-q", "lot/9-x")
        _git_as(self.repo.root, name, "merge", "-q", "--no-edit", "main")
        return _git_as(self.repo.root, name, "rev-parse", "HEAD")

    def _kept(self, frozen: str) -> None:
        self.assertEqual(self._mine(verdict_carry.run_pass(self.cfg, self.db)), [])
        self.assertEqual(self._freeze()["sha"], frozen)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(self.notes(verdict_carry.AUTO_REGEL), [])

    def _refrozen(self, head: str) -> None:
        report = verdict_carry.run_pass(self.cfg, self.db)
        mine = self._mine(report)
        self.assertEqual([entry["result"] for entry in mine], ["refrozen"], report)
        self.assertEqual(mine[0]["kind"], "realignment")
        self.assertEqual(self._freeze()["sha"], head)
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(sorted(mark["actor"] for mark in self._verdicts_on(head)),
                         ["rev1", "rev2"])
        self.assertEqual(self.review_mail(), [])
        self.assertTrue(self.gate(head)["ok"], self.gate(head)["why"])

    def test_a_merge_written_by_a_designated_reviewer_is_not_refrozen(self):
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._merge_target_as("rev1")
        self._observe(head)

        result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot, dry_run=True)

        self.assertEqual(result["result"], "not-applicable", result)
        self.assertIn("merge", result["detail"])
        self.assertIn("designated reviewer", result["detail"])
        self._kept(frozen)

    def test_a_merge_written_by_another_family_agent_is_not_refrozen(self):
        # `pilot` (claude) n'est pas relecteur désigné, mais sa famille est
        # celle de rev1 : la porte rejetterait l'avis claude de la tête.
        self._validated()
        frozen = self._freeze()["sha"]
        head = self._merge_target_as("pilot")
        self._observe(head)

        result = verdict_carry.auto_refreeze(self.cfg, self.db, self.lot, dry_run=True)

        self.assertEqual(result["result"], "not-applicable", result)
        self.assertIn("merge", result["detail"])
        self.assertIn("another family", result["detail"])
        self._kept(frozen)

    def test_a_merge_written_by_the_author_family_is_refrozen(self):
        self._validated()
        head = self._merge_target_as("author")
        self._observe(head)
        self._refrozen(head)
        notes = self.notes(verdict_carry.AUTO_REGEL)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("#10648", notes[0])

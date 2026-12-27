# SPDX-License-Identifier: AGPL-3.0-only
"""#11222: a reassignment never erases the proven author of a lot's commits.

Nexlink #11204: every commit of the frozen range came from codex1 (tests only);
the lot was reassigned to codex3 (codex1's host drained) and frozen there. The
reading took codex3 as reference and codex1 as a third party adapting a test
(#6103): codex1 became an excluded corrector, the range named no author and the
gate refused an independent ok verdict ("names no author"). A holder of the lot
(current or past assignee) is the producer of its commits, never that third.
"""
from __future__ import annotations

import unittest

from ameesh import work
from . import test_3518_test_only_corrector as base


class ReassignedAuthorTest(base.TestOnlyCorrectorTest):

    def setUp(self):
        super().setUp()
        # the range under review starts after the fixture's product commit:
        # every commit of the lot is the author's test-only fix
        self.base = self.author_commit
        self.db.execute("UPDATE work_items SET branch_target = %s WHERE id = %s",
                        (self.base, self.lot))
        self.repo.write("tests/test_product.py", "deterministic\n")
        self.frozen = self.repo.commit("author: deterministic test")
        self.receipt("author", "deepseek", [self.frozen])

    def reassign_and_freeze(self, to="cx3"):
        work.assign(self.db, self.lot, to, actor="orchestrateur", force="host drained")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor=to)
        # the new holder's freezing turn is traced: it is the reference author
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES (%s, 'codex', 's-codex', now())", (to,))
        for name, family in (("cx2", "codex"), ("dev1", "claude")):
            mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                                  actor=name, verdict="ok")
            self.verdict_receipt(mark, family)

    def test_reassigned_lot_keeps_its_author_and_the_gate_opens(self):
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["author_families"], ["deepseek"])
        self.assertEqual(out["corrections"], [])
        self.assertEqual({row["actor"] for row in out["accepted"]}, {"cx2", "dev1"})

    def test_lot_handed_back_after_the_freeze_keeps_its_author(self):
        # the workaround on #11204: the lot returned to codex1 after the freeze
        self.reassign_and_freeze()
        work.assign(self.db, self.lot, "author", actor="orchestrateur",
                    force="workaround")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])

    def test_former_holder_also_designated_reviewer_stays_author(self):
        # avis cx2 : un ancien détenteur que la colonne nomme aussi relecteur
        # (désignation historique) écrit des commits d'auteur, pas des
        # corrections : sa famille reste auteur et la porte s'ouvre
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['cx2', 'author']"
                        " WHERE id = %s", (self.lot,))
        self.reassign_and_freeze()
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['cx2', 'author']"
                        " WHERE id = %s", (self.lot,))
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["author_families"], ["deepseek"])
        self.assertEqual(out["corrections"], [])

    def test_lot_released_by_drained_host_keeps_its_author(self):
        # avis docs-01 sur b9efb61f2917 : le chemin « hôte de l'auteur
        # drainé » rend d'abord le lot à la file (`release_lots`), puis
        # l'attribue (`before: nobody`) ; le rendu ferme la détention de
        # l'auteur, qui reste auteur de ses commits passés
        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " - interval '2 minutes' WHERE work_item_id = %s",
                        (self.lot,))
        work.release_lots(self.db, "author", reason="host drained",
                          actor="orchestrateur")
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["corrections"], [])

    def test_lot_returned_by_wip_sweep_keeps_its_author(self):
        # avis docs-01 sur 5ab58a97a9bf (1) : le rendu du balayage §4 nomme
        # le détenteur, même sur un lot créé assigné (aucune note de prise)
        from ameesh import storage

        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " - interval '2 minutes' WHERE work_item_id = %s",
                        (self.lot,))
        storage.of(self.db).work.unassign_surplus(
            self.lot, current="author", marker=work.WIP_EXCEPTION_MARK,
            prefixes=work.ASSIGN_NOTES, max_build=0,
            note="returned to the queue by ameesh (§4: 2 lots in build, at most"
                 " 1 kept) — least recently active", actor="ameesh")
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["corrections"], [])

    def test_occupation_release_closes_and_names_the_holder(self):
        # avis docs-01 sur 5ab58a97a9bf (2) : `work_footprints.release`
        # retire l'assigné ; sa note est un rendu qui nomme le détenteur
        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " - interval '2 minutes' WHERE work_item_id = %s",
                        (self.lot,))
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, 'intake', %s, 'pilote')",
            (self.lot, "occupation released by pilote (build → intake, assignee"
                       " author → none; #6092)"))
        self.db.execute("UPDATE work_items SET assignee = NULL WHERE id = %s",
                        (self.lot,))
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])

    def test_first_note_naming_the_holder_twice_keeps_it_from_the_start(self):
        # avis docs-01 sur 5ab58a97a9bf (4) : `assigned to X (before: X)`
        # (exception §4 sur un lot créé assigné X) ne rouvre pas X à sa date
        self.db.execute("UPDATE work_items SET assignee = 'author' WHERE id = %s",
                        (self.lot,))
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, 'build', 'assigned to author (before: author)', 'pilote',"
            " now() + interval '1 minute')", (self.lot,))
        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " - interval '2 minutes' WHERE work_item_id = %s",
                        (self.lot,))
        # le commit de l'auteur précède la note (reçu à 3 minutes)
        self.db.execute("UPDATE provenance_receipts SET at = at"
                        " - interval '3 minutes' WHERE sha = %s", (self.frozen,))
        self.reassign_and_freeze()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])

    def test_author_family_stays_excluded_after_reassignment(self):
        # the proven author's family never reviews its own delta, reassigned or not
        self.reassign_and_freeze()
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor="author", verdict="ok")
        self.verdict_receipt(mark, "deepseek")
        out = self.gate()
        self.assertNotIn("author", {row["actor"] for row in out["accepted"]})


class AttestedTimeTest(base.TestOnlyCorrectorTest):
    """Avis cx2 sur 2460cb500fd7 : la date d'auteur Git se règle ; seul
    l'instant du reçu exact date un commit."""

    def test_backdated_author_date_keeps_the_holder_author(self):
        work.assign(self.db, self.lot, "cx3", actor="orchestrateur",
                    force="host drained")
        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " - interval '2 minutes' WHERE work_item_id = %s",
                        (self.lot,))
        self.repo.write("tests/test_product.py", "holder\n")
        self.repo.git("add", "-A")
        self.repo.git("commit", "-qm", "cx3: backdated test",
                      env=dict(self.repo.dry, GIT_AUTHOR_DATE="2001-01-01T00:00:00Z"))
        self.frozen = self.repo.git("rev-parse", "HEAD")
        self.receipt("cx3", "codex", [self.frozen])
        work.assign(self.db, self.lot, "author", actor="orchestrateur",
                    force="handed back")
        self.db.execute("UPDATE work_item_events SET created_at = created_at"
                        " + interval '2 minutes' WHERE work_item_id = %s"
                        " AND note LIKE 'assigned to author%%'", (self.lot,))
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        for name, family in (("cx2", "codex"), ("dev1", "claude")):
            mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                                  actor=name, verdict="ok")
            self.verdict_receipt(mark, family)
        out = self.gate()
        self.assertIn("cx3", {row["name"] for row in out["authors"]})
        self.assertEqual(out["corrections"], [])
        # la famille de cx3 reste auteur de son delta (#7745) : codex ne le
        # relit pas
        codex_delta = [row for row in out["deltas"] if "codex" in row["families"]]
        self.assertEqual(len(codex_delta), 1, out["deltas"])
        self.assertNotIn("codex", codex_delta[0]["eligible"])


class ReviewerCorrectionThenReassignedTest(base.TestOnlyCorrectorTest):
    """Avis cx2/docs-01 sur 7dfad056ae70 : le rôle se lit à l'instant du
    commit. Une correction de relecteur reste une correction quand le lot est
    ensuite confié à son auteur sans nouveau commit."""

    def test_reassignment_without_commit_changes_nothing(self):
        self.freeze(["tests/test_product.py"])
        before = self.gate()
        self.assertTrue(before["ok"], before)
        self.assertEqual(before["corrections"], ["cx2"])
        work.assign(self.db, self.lot, "cx2", actor="orchestrateur",
                    force="host drained")
        after = self.gate()
        self.assertTrue(after["ok"], after)
        self.assertEqual(after["corrections"], ["cx2"])
        self.assertEqual([row["name"] for row in after["authors"]], ["author"])
        self.assertEqual({row["actor"] for row in after["accepted"]},
                         {row["actor"] for row in before["accepted"]})
        # avis docs-01 sur 8776025d3b91 : une seconde passation sans commit
        # ne réécrit pas la détention de cx2 depuis toujours
        work.assign(self.db, self.lot, "cx3", actor="orchestrateur",
                    force="host drained")
        again = self.gate()
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["corrections"], ["cx2"])
        self.assertEqual([row["name"] for row in again["authors"]], ["author"])

    def test_unreceived_correction_stays_a_correction_once_assigned(self):
        # avis cx2 sur b9efb61f2917 : sans reçu exact, la correction de tests
        # de cx2 est lue au journal des tours (relecteur) ; lui confier le
        # lot ensuite, sans commit, ne la rend pas commit d'auteur
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES ('cx2', 'codex', 's-cx2', now() - interval '1 minute')")
        self.repo.write("tests/test_product.py", "correction\n")
        self.frozen = self.repo.commit("cx2: unreceived test fix", agent="cx2")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        for name, family in (("cx3", "codex"), ("dev1", "claude")):
            mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                                  actor=name, verdict="ok")
            self.verdict_receipt(mark, family)
        # lue après l'attribution seulement : un premier gel lu fige déjà le
        # quorum (le lot passe validé), le témoin ne verrait rien
        work.assign(self.db, self.lot, "cx2", actor="orchestrateur",
                    force="host drained")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["corrections"], ["cx2"])
        self.assertEqual([row["name"] for row in out["authors"]], ["author"])
        self.assertEqual(out["author_families"], ["deepseek"])

    def shift(self, minutes: int, table: str, where: str = "") -> None:
        """Décale les instants du journal : la seconde du commit n'est pas
        ambiguë (même seconde = lecture d'avant #11222)."""
        column = "at" if table == "work_item_milestones" else "created_at"
        self.db.execute(
            "UPDATE %s SET %s = %s + make_interval(mins => %%s)"
            " WHERE work_item_id = %%s %s" % (table, column, column, where),
            (minutes, self.lot))

    def test_verdict_before_holding_keeps_later_author_commit(self):
        # avis cx2 sur 8776025d3b91 : cx2 relit (B), reçoit le lot, écrit un
        # commit de tests en détenteur, puis le lot repart : ce commit est
        # d'auteur, son verdict antérieur ne l'interdit pas
        self.frozen = self.author_commit
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.author_commit,
                              actor="cx2", verdict="blocked")
        self.verdict_receipt(mark, "codex")
        work.assign(self.db, self.lot, "cx2", actor="orchestrateur",
                    force="host drained")
        self.shift(-2, "work_item_events")
        self.shift(-2, "work_item_milestones")
        self.repo.write("tests/test_product.py", "holder\n")
        self.frozen = self.repo.commit("cx2: holder test")
        self.receipt("cx2", "codex", [self.frozen])
        work.assign(self.db, self.lot, "author", actor="orchestrateur",
                    force="handed back")
        self.shift(2, "work_item_events", "AND note LIKE 'assigned to author%%'")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="author")
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor="dev1", verdict="ok")
        self.verdict_receipt(mark, "claude")
        out = self.gate()
        self.assertEqual({row["name"] for row in out["authors"]}, {"author", "cx2"})
        self.assertEqual(out["corrections"], [])


class HandoverNotesTest(unittest.TestCase):
    """Avis docs-01 sur b9efb61f2917 : toutes les passations du journal."""

    def test_every_holder_change_is_read(self):
        from ameesh import basket_assign, handoff
        from ameesh.review_authors import _handover
        from ameesh.storage import interface

        item = {"state": "build"}
        cases = {
            "assigned to cx3 (before: nobody)": ("cx3", ""),
            "assigned to cx3 (before: author); delegation from x cancelled":
                ("cx3", "author"),
            "delegated to cx3 by p, due in 2h (before: author)": ("cx3", "author"),
            "%s par cx3, au repos" % interface.LOT_TAKE_NOTE: ("cx3", ""),
            "%s par cx3 (valeur 40) : v" % interface.AUTO_TAKE_NOTE: ("cx3", ""),
            handoff.handoff_note(item, "author", "cx3", "plafond"): ("cx3", "author"),
            handoff.return_note(item, "author", "plafond"): ("", "author"),
            basket_assign.NOTE % (7, "cx3", ""): ("cx3", ""),
            "delegation expired: back to author (no turn from cx3 on the lot"
            " since the delegation)": ("author", ""),
            interface.returned_from("%s by ameesh: host drained"
                                    % interface.RETURNED_NOTE, "author"):
                ("", "author"),
            "build → qa — frozen (#3467)": None,
            "not assigned to cx3 (before: author, now: nobody)": None,
            # avis docs-01 sur 5ab58a97a9bf (2, 3)
            "occupation released by p (build → intake, assignee author → none;"
            " #6092)": ("", "author"),
            "assigned to human:smichea (before: nobody)": ("human:smichea", ""),
            "assigned to cx3 (before: human:smichea)": ("cx3", "human:smichea"),
            interface.returned_from("%s by human:smichea (§4: test)"
                                    % interface.RETURNED_NOTE, "agent1"):
                ("", "agent1"),
        }
        for note, expected in cases.items():
            self.assertEqual(_handover(note), expected, note)
        self.assertEqual(
            interface.returned_from("%s by human:smichea (§4: test)"
                                    % interface.RETURNED_NOTE, "agent1"),
            "%s by human:smichea (before: agent1) (§4: test)"
            % interface.RETURNED_NOTE)


def load_tests(loader, tests, pattern):
    """Only this module's witnesses: the fixture's own tests run in #3518."""
    suite = unittest.TestSuite()
    for case in (ReassignedAuthorTest, AttestedTimeTest,
                 ReviewerCorrectionThenReassignedTest, HandoverNotesTest):
        own = [name for name in vars(case) if name.startswith("test_")]
        suite.addTests(case(name) for name in sorted(own))
    return suite

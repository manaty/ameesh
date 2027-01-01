# SPDX-License-Identifier: AGPL-3.0-only
"""#11695 : qa_designation de provenance couverte par une décision owner.

Témoin #11682 (nexlink, qa) : la désignation du gel attend la provenance du
commit 39fadf84bf56 (« author provenance unknown for 1 commit(s) of the frozen
range »). Cette provenance est déjà soumise à l'owner par la décision ouverte
#275305 (portée par #11679), qui cite le commit et son lot. Le débit comptait
pourtant l'attente dans `slow_waits` et `--check` sortait 2, alors qu'un hold
qui cite une décision est rangé dans `decision_waits`.

Une décision owner ouverte qui couvre le lot (champ `lot`, ou `#N` de son
texte) ou qui cite le commit inconnu couvre donc l'attente `qa_designation`
de provenance : hors `slow_waits`, hors `--check`. Une décision sans rapport
ne masque rien ; une indisponibilité technique de désignation reste un geste
d'agent.
"""
from __future__ import annotations

import json
import unittest

from ameesh import debit
from tests.test_3292_debit import H, T, event, frozen, item, run

LOT = 11682
OTHER_LOT = 11679
DECISION = 275305
FREEZE = 61104
HEAD = "51ac1f6702de21c4bc1738d599f251cb3257c8d2"
UNKNOWN = "39fadf84bf56"
FULL = "39fadf84bf5654a775fb1948e8163865dc454d37"
PROVENANCE = ("author provenance unknown for 1 commit(s) of the frozen "
              "range: " + UNKNOWN)
FAMILIES = ("claude", "codex", "deepseek")


def provenance_mark(ident=LOT, freeze_id=FREEZE, *, state="waiting",
                    why=PROVENANCE, unknown=(UNKNOWN,)):
    return "review-designation:%d:%d: %s" % (ident, freeze_id, json.dumps({
        "state": state, "required": 1, "missing": 1,
        "reviewers": [], "authors": [{"family": "claude", "name": "claude2"}],
        "why": why, "freeze": {"id": freeze_id, "sha": HEAD},
        "sent": [], "unknown_authors": list(unknown), "policy_ref": ""},
        ensure_ascii=False, sort_keys=True))


def decision(ident=DECISION, lot=OTHER_LOT, question="", why="",
             options=None):
    return {"id": ident, "state": "pending", "lot": lot, "due_ts": T + 2 * H,
            "owner": "human:smichea", "created_ts": T - 30 * 60,
            "question": question, "why": why, "options": options or []}


def report(decisions=(), *, ident=LOT, mark=None, history=()):
    events = [event(ident, 1, T - 4 * H,
                    mark if mark is not None else provenance_mark(ident=ident))]
    return run(items=[item(ident, assignee="claude2", app="nexlink")],
               milestones=[frozen(ident, FREEZE, T - 4 * H, sha=HEAD)],
               events=events, families=FAMILIES,
               decisions=list(decisions), decision_history=list(history))


def qa_designation_rows(report_, bucket="slow_waits"):
    return [row for row in report_[bucket]
            if row["lot"] == LOT and row["kind"] == "qa_designation"]


class DesignationDecisionTest(unittest.TestCase):
    def test_decision_open_for_the_lot_puts_the_wait_out_of_check(self):
        """Témoin de l'énoncé : décision ouverte citant le lot → hors --check."""
        out = report([decision(lot=LOT, question="Provenance du commit ?")])
        self.assertEqual(qa_designation_rows(out), [])
        self.assertEqual(out["totals"]["slow_waits"], 0)
        covered = qa_designation_rows(out, "decision_waits")
        self.assertEqual(len(covered), 1)
        wait = covered[0]
        self.assertTrue(wait["decided"])
        self.assertFalse(wait["human"])
        self.assertEqual(wait["decision_ids"], [DECISION])
        self.assertTrue(wait["provenance"])
        self.assertIn("author provenance unknown", wait["cause"])
        self.assertIn("#%d" % DECISION, wait["gesture"])
        text = debit.format_text(out)
        self.assertIn("décision owner", text)
        self.assertIn("#%d" % DECISION, text)
        self.assertIn("hors --check", text)

    def test_decision_citing_the_lot_in_its_text_covers_it(self):
        out = report([decision(
            lot=999, question="Débloquer la relecture de #%d." % LOT,
            options=[{"key": "a", "label": "oui"}])])
        self.assertEqual(qa_designation_rows(out), [])
        self.assertEqual(len(qa_designation_rows(out, "decision_waits")), 1)

    def test_decision_citing_the_commit_covers_the_stacked_lot(self):
        """Témoin réel #11682 : la décision #275305 porte #11679, cite le commit."""
        out = report([decision(
            lot=OTHER_LOT,
            question=("Provenance du commit %s (branche prototype, lot "
                      "#%d)." % (FULL, OTHER_LOT)),
            options=[{"key": "a",
                      "label": "Oui : le commit %s vient de ma session."
                               % UNKNOWN}])])
        self.assertEqual(qa_designation_rows(out), [])
        self.assertEqual(out["totals"]["slow_waits"], 0)
        covered = qa_designation_rows(out, "decision_waits")
        self.assertEqual([row["decision_ids"] for row in covered],
                         [[DECISION]])

    def test_order_humain_existant_garde_sa_priorite(self):
        """L'état waiting_human ou la voie owner consignée reste humain."""
        out = report([decision(lot=LOT)], ident=LOT)
        self.assertEqual(len(qa_designation_rows(out, "decision_waits")), 1)
        # La même décision sur le lot porté par #11679 (waiting_human) : la
        # voie humaine existante n'est pas réécrite.
        waiting = run(
            items=[item(OTHER_LOT, assignee="orchestrateur", app="nexlink")],
            milestones=[frozen(OTHER_LOT, FREEZE, T - 4 * H, sha=HEAD)],
            events=[event(OTHER_LOT, 1, T - 4 * H,
                          "build → qa — frozen (#3467)"),
                    event(OTHER_LOT, 2, T - 4 * H + 60,
                          provenance_mark(ident=OTHER_LOT)),
                    event(OTHER_LOT, 3, T - 3 * H,
                          "waiting_human", state="waiting_human")],
            families=FAMILIES,
            decisions=[decision(lot=OTHER_LOT)])
        self.assertEqual(
            [w["lot"] for w in waiting["slow_waits"]], [])
        self.assertEqual(
            [w["lot"] for w in waiting["human_waits"] if
             w["kind"] == "qa_designation"], [OTHER_LOT])

    def test_unrelated_decision_does_not_mask_the_wait(self):
        for other in (
                decision(lot=999, question="Faut-il changer le logo ?"),
                decision(lot=OTHER_LOT,
                         question="Provenance du commit deadbeefcafe ?"),
                decision(lot=OTHER_LOT + 1, question="Autre sujet")):
            with self.subTest(question=other["question"]):
                out = report([other])
                self.assertEqual(
                    [row["lot"] for row in qa_designation_rows(out)], [LOT])
                self.assertEqual(qa_designation_rows(out, "decision_waits"), [])
                self.assertGreaterEqual(out["totals"]["slow_waits"], 1)

    def test_closed_decision_does_not_cover(self):
        out = report([], history=[dict(decision(lot=LOT), state="answered")])
        self.assertEqual(
            [row["lot"] for row in qa_designation_rows(out)], [LOT])
        self.assertEqual(qa_designation_rows(out, "decision_waits"), [])

    def test_technical_designation_wait_is_not_covered(self):
        mark = provenance_mark(
            state="unavailable",
            why="no repository holds the frozen head %s: cannot read the "
                "frozen diff" % HEAD, unknown=())
        out = report([decision(lot=LOT)], mark=mark)
        rows = qa_designation_rows(out)
        self.assertEqual([row["lot"] for row in rows], [LOT])
        self.assertFalse(rows[0]["provenance"])
        self.assertEqual(qa_designation_rows(out, "decision_waits"), [])

    def test_decision_without_commit_prefix_match_does_not_cover(self):
        # Un commit différent ne prouve rien, même sur le même gel.
        out = report([decision(lot=999, question="Commit feedface1234 ?")])
        self.assertEqual(
            [row["lot"] for row in qa_designation_rows(out)], [LOT])


if __name__ == "__main__":
    unittest.main()

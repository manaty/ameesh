# SPDX-License-Identifier: AGPL-3.0-only
"""#10179 — la retenue « critère » (#10088) se relance une fois par gel et par motif.

Témoin : #10142 a reçu cinq notes « fermeture retenue » et cinq courriers, un
à chaque mouvement de main : la ligne nomme la tête de la cible, et la
déduplication portait sur le texte exact. Une même retenue depuis le dernier
gel ne se renote pas ; un nouveau gel ou un autre motif relance. Le rappel
suivant est celui de la fenêtre déclarée : un réveil armé non échu tait
l'attente `criterion` du débit, l'échéance la ramène.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import debit, storage, work
from ameesh.modules.dev import plan_git

from .support import PgTestCase

SHA = "a" * 40
T = 1_800_000_000.0
H = 3600.0
BODY = "Objectif. Critère : deux runs consécutifs sous 30 min."


def due(ts: float) -> str:
    """L'échéance telle que `work.schedule_wake` l'écrit au journal."""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


class RelanceParGelTest(PgTestCase):
    def setUp(self):
        super().setUp()
        row = work.add(self.db, title="critère", body=BODY, app="ameesh")
        work.move(self.db, row["id"], "build")
        self.lot = int(row["id"])
        self.freeze()

    def freeze(self) -> None:
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '')", (self.lot, SHA))

    def sweep(self, head: str) -> None:
        st = storage.of(self.db)
        row = work.get(self.db, self.lot)
        retention = work.criterion_retention(st, row)
        entry = {"ref": head, "how": "ancestor %s" % SHA[:12]}
        plan_git.record_content_withheld(self.db, st, row, entry, retention,
                                         target="main", actor="packet:main")

    def withheld_notes(self) -> list[str]:
        return [e["note"] for e in work.events(self.db, self.lot, None)
                if "fermeture retenue" in (e.get("note") or "")]

    def test_main_qui_bouge_ne_relance_pas(self):
        with mock.patch.object(plan_git, "_wake_retention") as wake:
            for head in ("b" * 40, "c" * 40, "origin/main", "d" * 40):
                self.sweep(head)
        self.assertEqual(len(self.withheld_notes()), 1)
        self.assertEqual(wake.call_count, 1)

    def test_un_nouveau_gel_relance_une_fois(self):
        with mock.patch.object(plan_git, "_wake_retention") as wake:
            self.sweep("b" * 40)
            # le gel suivant doit être postérieur à la première note
            self.db.execute(
                "UPDATE work_item_events SET created_at = created_at - interval '1 hour'"
                " WHERE work_item_id = %s", (self.lot,))
            self.freeze()
            self.sweep("c" * 40)
            self.sweep("d" * 40)
        self.assertEqual(len(self.withheld_notes()), 2)
        self.assertEqual(wake.call_count, 2)

    def test_un_nouveau_gel_relance_meme_cible_inchangee(self):
        # cx1 (#250364) : même cible, même texte ; la note du gel précédent
        # ne doit pas taire celle du nouveau gel
        with mock.patch.object(plan_git, "_wake_retention") as wake:
            self.sweep("b" * 40)
            self.db.execute(
                "UPDATE work_item_events SET created_at = created_at - interval '1 hour'"
                " WHERE work_item_id = %s", (self.lot,))
            self.freeze()
            self.sweep("b" * 40)
            self.sweep("b" * 40)
        notes = self.withheld_notes()
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0], notes[1])
        self.assertEqual(wake.call_count, 2)

    def test_un_autre_motif_relance(self):
        with mock.patch.object(plan_git, "_wake_retention") as wake:
            self.sweep("b" * 40)
            self.db.execute("UPDATE work_items SET body = %s WHERE id = %s",
                            ("Critère : un seul run sous 20 min.", self.lot))
            self.sweep("c" * 40)
        self.assertEqual(len(self.withheld_notes()), 2)
        self.assertEqual(wake.call_count, 2)


class RappelAEcheanceTest(unittest.TestCase):
    def report(self, *extra_notes: str) -> dict:
        events = [
            {"work_item_id": 91, "id": 1, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:91:10: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 91, "id": 2, "state": "validated", "at_ts": T - 4 * H,
             "actor": "ameesh", "note": "qa → validated — review quorum (#4423)"},
            {"work_item_id": 91, "id": 3, "state": "validated", "at_ts": T - 3 * H,
             "actor": "packet:main",
             "note": "contenu fusionné, fermeture retenue : critère d'acceptation "
                     "non vérifié : deux runs — main (merged abcdef123456)"},
        ]
        for index, note in enumerate(extra_notes):
            events.append({"work_item_id": 91, "id": 10 + index,
                           "state": "validated", "at_ts": T - 2 * H,
                           "actor": "dev-a", "note": note})
        return debit.build(
            items=[{"id": 91, "title": "critère", "app": "ameesh",
                    "assignee": "dev-a", "state": "validated", "body": BODY}],
            milestones=[
                {"work_item_id": 91, "id": 10, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": SHA, "actor": "dev-a",
                 "verdict": None, "note": ""},
                {"work_item_id": 91, "id": 11, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": SHA, "actor": "rev",
                 "verdict": "ok", "note": ""}],
            events=events, now=T)

    @staticmethod
    def kinds(report) -> list:
        return [(row["kind"], row["lot"]) for row in report["slow_waits"]]

    def test_reveil_non_echu_tait_la_relance(self):
        report = self.report("wake: fenêtre de 24 h (due %s)" % due(T + 6 * H))
        self.assertNotIn(("criterion", 91), self.kinds(report))
        self.assertNotIn(("qa_merge", 91), self.kinds(report))
        self.assertEqual([row["lot"] for row in report["wakes"]], [91])

    def test_reveil_echu_ramene_la_relance(self):
        report = self.report("wake: fenêtre de 24 h (due %s)" % due(T - H))
        self.assertIn(("criterion", 91), self.kinds(report))

    def test_sans_reveil_la_relance_reste(self):
        self.assertIn(("criterion", 91), self.kinds(self.report()))


if __name__ == "__main__":
    unittest.main()

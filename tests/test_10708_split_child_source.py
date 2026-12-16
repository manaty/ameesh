# SPDX-License-Identifier: AGPL-3.0-only
"""#10708 — la sentinelle de découpage garde sa source exacte, les enfants
ont une source enfant distincte et fidèle (`file-decoupage:<projet> #<parent>`).

Témoins : `is_split_lot` ne reconnaît que la sentinelle exacte ; la création
par `work.add` dérive la source enfant quand la sentinelle existe déjà ; un
enfant est prenable (L165) et n'est plus classé `split` par
`take_refusals.explain` ; un enfant confondu existant est diagnostiqué et
re-source sur place sans perdre sa filiation ni son hold ; un enfant plus
ancien ne bloque pas `_open_split` (le prochain découpage).
"""
from __future__ import annotations

import time
import unittest

from ameesh import (backlog, debit, file_decoupage as fd, planned_waits,
                    storage, take_refusals, work)
from ameesh import work_footprints as fp
from ameesh import work_lifecycle as lifecycle

from .support import PgTestCase
from .test_l165_prise_lots import _Lots


class SourceHelpersTest(unittest.TestCase):
    def test_sentinel_is_exact_and_children_keep_filiation(self):
        sentinel = "file-decoupage:nexlink"
        child = fd.child_source_of("nexlink", 10704)
        self.assertEqual(child, "file-decoupage:nexlink #10704")
        self.assertEqual(fd.sentinel_project(sentinel), "nexlink")
        self.assertTrue(fd.is_split_lot({"source": sentinel}))
        self.assertFalse(fd.is_split_lot({"source": child}))
        self.assertFalse(fd.is_split_lot(
            {"source": "file-decoupage:nexlink #10287"}))
        self.assertFalse(fd.is_split_lot({"source": "file-decoupage:nexlink/x"}))
        self.assertTrue(fd.is_child_lot({"source": child}))
        self.assertEqual(fd.child_filiation(child), ("nexlink", 10704))
        self.assertIsNone(fd.child_filiation(sentinel))
        self.assertIsNone(fd.sentinel_project(child))

    def test_debit_and_footprints_do_not_treat_a_child_as_the_sentinel(self):
        sentinel = "file-decoupage:nexlink"
        child = "file-decoupage:nexlink #10704"
        self.assertEqual(debit._decoupage_project({"source": sentinel}), "nexlink")
        self.assertIsNone(debit._decoupage_project({"source": child}))
        self.assertTrue(fp.is_exempt({"source": sentinel}))
        self.assertFalse(fp.is_exempt({"source": child}))
        self.assertFalse(fp.is_exempt(
            {"source": "file-decoupage:nexlink #10287"}))

    def test_lot_takeable_refuses_the_sentinel_and_accepts_a_child(self):
        base = {"state": lifecycle.REQUESTED, "assignee": None,
                "lot_team": "nexlink"}
        self.assertFalse(backlog.lot_takeable(dict(base, source="file-decoupage:nexlink")))
        self.assertTrue(backlog.lot_takeable(
            dict(base, source="file-decoupage:nexlink #10704")))


class CreationAndTakeTest(_Lots):
    def setUp(self):
        super().setUp()
        self.agent("nxl1", harness="deepseek", team="nexlink")

    def test_child_creation_gets_a_distinct_source_and_is_taken(self):
        sentinel = self.lot(
            "Découper la feuille de route de nexlink : des lots démarrables pour 1 agent(s)",
            app="nexlink", source="file-decoupage:nexlink", priority=1)
        child = self.lot(
            "B1a White-label org : provisionner un serveur de page",
            app="nexlink", source="file-decoupage:nexlink", priority=2)
        self.assertEqual(sentinel["source"], "file-decoupage:nexlink")
        self.assertEqual(child["source"],
                         "file-decoupage:nexlink #%d" % int(sentinel["id"]))
        self.assertTrue(fd.is_sentinel_lot(self.db, sentinel))
        self.assertFalse(fd.is_split_lot(child))
        self.assertTrue(fd.is_child_lot(child))

        rows = take_refusals.explain(self.cfg, self.db, now=self.now)
        by_id = {int(row["id"]): row for row in rows}
        self.assertEqual(by_id[int(sentinel["id"])]["reason"], "split")
        self.assertNotEqual(by_id[int(child["id"])]["reason"], "split")

        prises = self.take()
        pris = [int(p["item"]["id"]) for p in prises if p.get("kind") == "lot"]
        self.assertIn(int(child["id"]), pris)
        self.assertNotIn(int(sentinel["id"]), pris)
        self.assertIsNone(work.get(self.db, int(sentinel["id"]))["assignee"])

    def test_first_lot_with_sentinel_source_is_not_renamed(self):
        # Une base sans sentinelle existante garde la source exacte : la
        # fixture (et une sentinelle manuelle) reste possible.
        sentinel = self.lot("Découper la feuille de route de nexlink",
                            app="nexlink", source="file-decoupage:nexlink")
        self.assertEqual(sentinel["source"], "file-decoupage:nexlink")
        self.assertTrue(fd.is_split_lot(sentinel))

    def test_closed_sentinel_then_new_manual_sentinel_stays_protected(self):
        # B de cx2 : une nouvelle sentinelle manuelle créée après fermeture de
        # la précédente reste une sentinelle exacte, protégée et détectée ;
        # elle ne devient pas un enfant prenable.
        title = ("Découper la feuille de route de nexlink : des lots "
                 "démarrables pour 1 agent(s)")
        old = self.lot(title, app="nexlink",
                       source="file-decoupage:nexlink", priority=1)
        work.close(self.db, int(old["id"]), abandoned=True)
        new = self.lot(title, app="nexlink",
                       source="file-decoupage:nexlink", priority=1)
        self.assertEqual(new["source"], "file-decoupage:nexlink")
        self.assertTrue(fd.is_split_lot(new))
        self.assertTrue(fd.is_sentinel_lot(self.db, new))
        opened = fd._open_split(self.db, "nexlink")
        self.assertIsNotNone(opened)
        self.assertEqual(int(opened["id"]), int(new["id"]))
        self.assertEqual(fd.diagnose_split_children(self.db), [])

        child = self.lot(
            "B1a White-label org : provisionner un serveur de page",
            app="nexlink", source="file-decoupage:nexlink", priority=2)
        self.assertEqual(child["source"],
                         "file-decoupage:nexlink #%d" % int(new["id"]))

        rows = take_refusals.explain(self.cfg, self.db, now=self.now)
        by_id = {int(row["id"]): row for row in rows}
        self.assertEqual(by_id[int(new["id"])]["reason"], "split")
        self.assertNotEqual(by_id[int(child["id"])]["reason"], "split")
        pris = [int(p["item"]["id"]) for p in self.take()
                if p.get("kind") == "lot"]
        self.assertIn(int(child["id"]), pris)
        self.assertNotIn(int(new["id"]), pris)
        self.assertIsNone(work.get(self.db, int(new["id"]))["assignee"])


class NormalizeCreationSourceTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()

    def sentinel(self):
        return work.add(
            self.db,
            title="Découper la feuille de route de nexlink : des lots démarrables pour 1 agent(s)",
            app="nexlink", source="file-decoupage:nexlink", actor="pilote")

    def test_no_real_sentinel_never_takes_a_confused_child_as_parent(self):
        orphan = work.add(
            self.db, title="B1a serveur de page régional", app="nexlink",
            actor="pilote")
        self.db.execute(
            "UPDATE work_items SET source = %s WHERE id = %s",
            ("file-decoupage:nexlink", int(orphan["id"])))
        orphan = work.get(self.db, int(orphan["id"]))
        self.assertFalse(fd.is_sentinel_lot(self.db, orphan))
        self.assertEqual(
            fd.normalize_creation_source(
                self.db, "file-decoupage:nexlink",
                title="B1b entités", note=""),
            "file-decoupage:nexlink")
        other = work.add(
            self.db, title="B1c suite", app="nexlink",
            source="file-decoupage:nexlink", actor="pilote")
        self.assertEqual(other["source"], "file-decoupage:nexlink")

    def test_case_mismatch_does_not_attach_to_another_source(self):
        sentinel = self.sentinel()
        self.assertEqual(
            fd.normalize_creation_source(
                self.db, "file-decoupage:Nexlink",
                title="B1a serveur de page", note=""),
            "file-decoupage:Nexlink")
        self.assertEqual(
            fd.normalize_creation_source(
                self.db, "file-decoupage:nexlink",
                title="B1a serveur de page", note=""),
            "file-decoupage:nexlink #%d" % int(sentinel["id"]))


class DiagnosisAndRecoveryTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()

    def sentinel(self):
        return work.add(
            self.db,
            title="Découper la feuille de route de nexlink : des lots démarrables pour 1 agent(s)",
            app="nexlink", source="file-decoupage:nexlink", actor="pilote")

    def corrupted_child(self, sentinel):
        child = work.add(
            self.db, title="B1a serveur de page régional", app="nexlink",
            body="Découpé de #10528 par le lot de découpage #%d." % int(sentinel["id"]),
            actor="pilote")
        self.db.execute(
            "UPDATE work_items SET source = %s WHERE id = %s",
            ("file-decoupage:nexlink", int(child["id"])))
        return work.get(self.db, int(child["id"]))

    def events(self, item_id):
        return [dict(row) for row in self.db.query(
            "SELECT id, state, actor, note FROM work_item_events"
            " WHERE work_item_id = %s ORDER BY id", (int(item_id),))]

    def test_malformed_child_is_diagnosed_and_recovered_without_losing_holds(self):
        sentinel = self.sentinel()
        work.close(self.db, int(sentinel["id"]), abandoned=True)
        child = self.corrupted_child(sentinel)
        child_id = int(child["id"])
        work.note(self.db, child_id, "hold: attente de la décision de périmètre",
                  actor="human:proprio")

        # Un enfant plus ancien que la sentinelle ne bloque pas le prochain
        # découpage : `_open_split` cherche la vraie sentinelle.
        self.assertIsNone(fd._open_split(self.db, "nexlink"))

        entries = fd.diagnose_split_children(self.db)
        self.assertEqual([entry["id"] for entry in entries], [child_id])
        entry = entries[0]
        self.assertEqual(entry["parent"], int(sentinel["id"]))
        self.assertEqual(entry["proposed_source"],
                         "file-decoupage:nexlink #%d" % int(sentinel["id"]))
        self.assertTrue(entry["recoverable"])

        before = self.events(child_id)
        dry = fd.recover_split_children(self.db, dry_run=True)
        self.assertTrue(dry[0]["dry_run"])
        self.assertFalse(dry[0]["recovered"])
        self.assertEqual(work.get(self.db, child_id)["source"],
                         "file-decoupage:nexlink")

        out = fd.recover_split_children(self.db, dry_run=False)
        self.assertTrue(out[0]["recovered"])
        item = work.get(self.db, child_id)
        self.assertEqual(item["source"],
                         "file-decoupage:nexlink #%d" % int(sentinel["id"]))
        self.assertTrue(fd.is_child_lot(item))
        self.assertFalse(fd.is_split_lot(item))
        self.assertIsNone(work.open_with_source(
            self.db, "file-decoupage:nexlink"))

        after = self.events(child_id)
        self.assertEqual(after[:len(before)], before)
        self.assertTrue(any(fd.RECOVERY_NOTE_PREFIX in row["note"]
                            for row in after[len(before):]))
        events = list(storage.of(self.db).progress.lot_hold_events(
            [child_id], planned_waits.HOLD_NOTE_PATTERNS))
        self.assertIn("human:proprio",
                      planned_waits.active_holds(self.db, events).get(child_id, {}))

        rows = take_refusals.explain(self.cfg, self.db, now=self.now)
        by_id = {int(row["id"]): row for row in rows}
        self.assertNotEqual(by_id[child_id]["reason"], "split")

    def test_old_style_child_and_true_sentinel_are_not_diagnosed(self):
        sentinel = self.sentinel()
        old_child = work.add(
            self.db, title="ancien enfant", app="nexlink",
            source="file-decoupage:nexlink #%d" % int(sentinel["id"]),
            actor="pilote")
        self.assertFalse(fd.is_split_lot(old_child))
        self.assertTrue(fd.is_sentinel_lot(self.db, sentinel))
        self.assertEqual(fd.diagnose_split_children(self.db), [])
        self.assertEqual(fd.diagnose_split_children(
            self.db, project="ameesh"), [])

    def test_child_source_does_not_override_the_sentinel_hold(self):
        sentinel = self.sentinel()
        work.note(self.db, int(sentinel["id"]),
                  "hold: roadmap: épuisée nexlink", actor="human:owner")
        child = self.corrupted_child(sentinel)
        work.note(self.db, int(child["id"]), "hold: attente",
                  actor="human:proprio")
        out = fd.recover_split_children(self.db, dry_run=False)
        self.assertTrue(out[0]["recovered"])
        # La sentinelle garde son hold et son épuisement ; l'enfant re-source
        # n'a pas hérité d'un hold de sentinelle.
        from ameesh import creation_gate
        self.assertIsNotNone(creation_gate.project_hold(self.db, "nexlink",
                                                        now=self.now))


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11299 (volet 4 de #11296) — le goulot de l'exécutant externe, mesuré.

Constat du 28/12 : dix lots ameesh réservés au bureau, un geste à la fois,
sans signal au pilote.

Témoins :
* six lots réservés dont un de trois jours → UNE tâche « répartir » au
  pilote par jour et par projet ; le jour suivant la renvoie ;
* sous le seuil (cinq lots récents), aucune tâche ;
* le bilan affiche le compte et l'âge du plus ancien ;
* les seuils `file.external_lots` / `file.external_age_s` sont lus du canon,
  facultatifs : sans eux, le bilan mesure et aucune tâche ne part (aucun
  défaut codé en dur, garde mécanique #2449).
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import goulot_externe as ge, mechanics, registry, work

from .support import PgTestCase
from .test_l1616_mechanics import MECHANICS

DAY = 86400.0
#: les valeurs proposées au canon (5 lots ou 48 h)
SETTINGS = mechanics.QueueFill(repos_part=0.2, repos_s=1800, external_lots=5,
                               external_age_s=172800)


def lot(ident, *, age_s=0.0, now=1_000_000.0, executor="bureau", **extra):
    row = {"id": ident, "state": "intake", "app": "ameesh",
           "external_executor": executor, "created_ts": now - age_s}
    row.update(extra)
    return row


class MeasureTest(unittest.TestCase):
    now = 1_000_000.0

    def test_count_oldest_and_executors(self):
        lots = [lot(3, age_s=3 * DAY + 7200), lot(1, age_s=3600),
                lot(2, age_s=DAY, executor="human:smichea"),
                {"id": 4, "state": "intake", "app": "ameesh"},  # libre
                lot(5, app="nexlink"),
                lot(6, state="merged"),  # fermé
                lot(7, state="build", age_s=600),
                lot(8, state="waiting_human", age_s=300),
                lot(9, app="acme", state="blocked")]  # projet sans intake
        item = ge.measure(lots, "ameesh", self.now)
        # un lot réservé passé en build ou en attente attend toujours
        # l'exécutant (avis mty-amh-impl-11, gel #59315)
        self.assertEqual(item["count"], 5)
        self.assertEqual(item["oldest"], 3)
        self.assertEqual(item["lots"], [3, 2, 1, 7, 8])
        self.assertEqual(item["executors"], {"bureau": 4, "human:smichea": 1})
        self.assertEqual(ge.line(item),
                         "ameesh : 5 lot(s) réservé(s) (bureau 4, human:smichea 1), "
                         "plus ancien #3 depuis 3 j 2 h")
        self.assertEqual(ge.projects_of(lots), ["acme", "ameesh", "nexlink"])
        self.assertEqual(ge.measure(lots, "acme", self.now)["lots"], [9])

    def test_threshold_is_more_than_five_lots_or_older_than_48_hours(self):
        five = [lot(i, age_s=3600) for i in range(1, 6)]
        self.assertFalse(ge.exceeded(ge.measure(five, "ameesh", self.now), SETTINGS))
        six = five + [lot(6)]
        self.assertTrue(ge.exceeded(ge.measure(six, "ameesh", self.now), SETTINGS))
        old = [lot(1, age_s=2 * DAY + 1)]
        self.assertTrue(ge.exceeded(ge.measure(old, "ameesh", self.now), SETTINGS))
        self.assertFalse(ge.exceeded(ge.measure([], "ameesh", self.now), SETTINGS))
        # sans borne au canon : rien ne se déclenche
        self.assertFalse(ge.exceeded(ge.measure(six + old, "ameesh", self.now)))
        only_age = mechanics.QueueFill(repos_part=0.2, repos_s=1800,
                                       external_age_s=172800)
        self.assertFalse(ge.exceeded(ge.measure(six, "ameesh", self.now), only_age))
        self.assertTrue(ge.exceeded(ge.measure(old, "ameesh", self.now), only_age))
        tight = mechanics.QueueFill(repos_part=0.2, repos_s=1800,
                                    external_lots=10, external_age_s=4 * DAY)
        self.assertFalse(ge.exceeded(ge.measure(six + old, "ameesh", self.now), tight))

    def test_canon_keys_are_optional_and_positive(self):
        doc = mechanics.compile_document(MECHANICS + "file:\n  repos_part: 0.2\n  repos_s: 1800\n"
                                   "  external_lots: 8\n  external_age_s: 86400\n")
        self.assertEqual(ge.thresholds(doc.queue_fill), (8, 86400))
        self.assertEqual(doc.queue_fill.to_dict(),
                         {"repos_part": 0.2, "repos_s": 1800,
                          "external_lots": 8, "external_age_s": 86400})
        bare = mechanics.compile_document(MECHANICS + "file:\n  repos_part: 0.2\n  repos_s: 1800\n")
        self.assertEqual(ge.thresholds(bare.queue_fill), (None, None))
        with self.assertRaises(mechanics.MechanicsError):
            mechanics.compile_document(MECHANICS + "file:\n  repos_part: 0.2\n  repos_s: 1800\n"
                                 "  external_lots: 0\n")


class BottleneckTaskTest(PgTestCase):
    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "pilote", harness="claude", host=self.cfg.host,
                        cwd=self.tmp)
        registry.upsert(self.db, "bureau", harness="codex", host=self.cfg.host,
                        cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name = 'bureau'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.now = time.time()

    def reserved(self, count, *, oldest_days=0.0):
        ids = [int(work.add(self.db, title="geste bureau %d" % i, app="ameesh",
                            external_executor="bureau", actor="human:alice",
                            cfg=self.cfg)["id"]) for i in range(count)]
        if oldest_days:
            self.db.execute("UPDATE work_items SET created_at = now() - make_interval("
                            "secs => %s) WHERE id = %s", (oldest_days * DAY, ids[0]))
        # horloge du témoin lue après `now()` de la base (#j : horloge + Δ)
        self.now = time.time()
        return ids

    def mails(self):
        return [r["body"] for r in self.db.query(
            "SELECT body FROM agent_mailbox WHERE recipient = 'pilote' ORDER BY id")]

    def run_pass(self, offset=0.0):
        return ge.run(None, self.db, now=self.now + offset, listing=[],
                      settings=SETTINGS)

    def test_six_reserved_one_three_days_old_sends_one_task_a_day(self):
        ids = self.reserved(6, oldest_days=3)
        out = self.run_pass()
        self.assertEqual([g["kind"] for g in out], ["external_bottleneck"])
        self.assertEqual(out[0]["count"], 6)
        self.assertEqual(out[0]["oldest"], ids[0])
        self.assertEqual(out[0]["lot"], ids[0])  # sans découpage : le plus ancien
        self.assertEqual(out[0]["pilots"], ["pilote"])
        bodies = self.mails()
        self.assertEqual(len(bodies), 1)
        self.assertIn("6 lot(s) réservé(s) (bureau 6), plus ancien #%d depuis 3 j"
                      % ids[0], bodies[0])
        self.assertIn("rôle VM outillé", bodies[0])
        self.assertIn("lot d'outillage", bodies[0])
        # Une seule fois dans la journée, même si l'ancrage change.
        work.close(self.db, ids[0], done=True, note="livré", actor="human:alice")
        now = self.now
        self.reserved(1)  # toujours six lots, l'ancrage n'est plus le même
        self.now = now
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(len(self.mails()), 1)
        # Le lendemain (UTC), la tâche repart.
        out = self.run_pass(DAY)
        self.assertEqual([g["kind"] for g in out], ["external_bottleneck"])
        self.assertEqual(len(self.mails()), 2)

    def test_below_threshold_no_task(self):
        self.reserved(5)
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.mails(), [])

    def test_without_canon_bounds_no_task(self):
        self.reserved(6, oldest_days=3)
        self.assertEqual(ge.run(None, self.db, now=self.now, listing=[]), [])
        self.assertEqual(self.mails(), [])

    def test_report_feeds_the_bilan(self):
        ids = self.reserved(6, oldest_days=3)
        items = ge.report(None, self.db, now=self.now, settings=SETTINGS)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["count"], 6)
        self.assertEqual(items[0]["oldest"], ids[0])
        self.assertTrue(items[0]["exceeded"])
        self.assertGreaterEqual(items[0]["oldest_age_s"], 3 * DAY - 60)

    def test_a_reserved_lot_out_of_intake_still_counts(self):
        ids = self.reserved(6, oldest_days=3)
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (ids[0],))
        items = ge.report(None, self.db, now=self.now, settings=SETTINGS)
        self.assertEqual(items[0]["count"], 6)
        self.assertEqual(items[0]["oldest"], ids[0])
        out = self.run_pass()
        self.assertEqual([(g["kind"], g["count"]) for g in out],
                         [("external_bottleneck", 6)])

    def test_cli_prints_the_bilan_line(self):
        # le canon du banc ne déclare pas `file.external_*` : mesure seule,
        # sortie 0 (la sortie 1 au-delà du seuil suit `report`, témoin ci-dessus)
        ids = self.reserved(6, oldest_days=3)
        proc = self.mesh("work", "external-executor", "--bottleneck")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ameesh : 6 lot(s) réservé(s) (bureau 6), plus ancien #%d "
                      "depuis 3 j" % ids[0], proc.stdout)
        self.assertNotIn("beyond threshold", proc.stdout)
        refused = self.mesh("work", "external-executor", "--bottleneck", "--list")
        self.assertNotEqual(refused.returncode, 0)

    def test_dry_run_measures_without_mail(self):
        self.reserved(6)
        out = ge.run(None, self.db, now=self.now, listing=[], dry_run=True,
                     settings=SETTINGS)
        self.assertEqual([(g["kind"], g["count"]) for g in out],
                         [("external_bottleneck", 6)])
        self.assertEqual(self.mails(), [])


if __name__ == "__main__":
    unittest.main()

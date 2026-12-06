# SPDX-License-Identifier: AGPL-3.0-only
"""#9899 : effacer une estimation EN VIGUEUR posée par un client, jamais une
estimation humaine, avec journal (manaty/ameesh#7207).

La source exacte (`estimate_source`, normalisée) est la garde ; un auteur
`human:*` ou vide (`work plan` sans `--actor`) n'est jamais effacé, ni
l'estimation du module. L'effacement écrit une ligne `kind = 'clear'` dans
l'historique (ancienne durée, source, auteur, instant) et remet
`work_items.estimate_*` à NULL ; les lecteurs (`work estimates`, `work show`)
ne comptent pas cette ligne comme une révision ni comme l'estimation au début.
"""
from __future__ import annotations

import json

from ameesh import estimates, registry, storage, work

from .support import PgTestCase


class ClearEstimatePgTest(PgTestCase):

    def setUp(self) -> None:
        super().setUp()
        for name in ("client-agent", "dev5"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host)

    def _lot(self, *, minutes="4h", source="client-backlog-default", actor="client-agent"):
        return work.add(self.db, title="client placeholder", type="evolution",
                        actor=actor, estimate=minutes, estimate_source=source,
                        app="p")

    def _history(self, lot_id):
        return storage.of(self.db).work.estimates(lot_id)

    def test_clear_journal_show_and_json(self):
        lot = self._lot()
        before = work.get(self.db, lot["id"])
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "client-backlog-default", "--actor", "dev5")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no estimate in force", proc.stdout)
        self.assertIn("cleared 4 h", proc.stdout)
        self.assertIn("client-backlog-default", proc.stdout)

        item = work.get(self.db, lot["id"])
        # l'estimation en vigueur est à NULL, les autres champs ne bougent pas
        self.assertIsNone(item["estimate_minutes"])
        self.assertIsNone(item["estimate_source"])
        self.assertIsNone(item["estimate_by"])
        self.assertIsNone(item["estimate_ts"])
        self.assertEqual(item["change_size"], before["change_size"])
        self.assertEqual(item["created_ts"], before["created_ts"])
        self.assertEqual(item["state"], before["state"])

        hist = self._history(lot["id"])
        self.assertEqual([row["kind"] for row in hist], ["human", "clear"])
        clear = hist[-1]
        self.assertIsNone(clear["minutes"])
        self.assertEqual(clear["previous_minutes"], 240)
        self.assertEqual(clear["previous_source"], "client-backlog-default")
        self.assertEqual(clear["previous_by"], "client-agent")
        self.assertEqual(clear["estimated_by"], "dev5")
        self.assertIsNotNone(clear["at_ts"])
        self.assertIsNotNone(clear["previous_at_ts"])

        # work show : plus de valeur en vigueur, mais la ligne d'effacement
        proc = self.mesh("work", "show", str(lot["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("estimate : no estimate", proc.stdout)
        self.assertIn("cleared 4 h (source: client-backlog-default, by client-agent) "
                      "by dev5", proc.stdout)
        self.assertIn("estimates:", proc.stdout)

        shown = json.loads(self.mesh("work", "show", str(lot["id"]),
                                     "--json").stdout)
        self.assertIsNone(shown["estimate"]["minutes"])
        self.assertIsNone(shown["estimate"]["source"])
        self.assertIsNone(shown["estimate"]["by"])
        self.assertIsNone(shown["estimate"]["at_ts"])
        self.assertEqual(shown["estimates"][-1]["kind"], "clear")
        self.assertEqual(shown["estimates"][-1]["previous_minutes"], 240)

    def test_clear_json_output(self):
        lot = self._lot()
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "client-backlog-default", "--actor", "dev5",
                         "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["target"], lot["id"])
        self.assertIsNone(out["estimate"]["minutes"])
        self.assertIsNone(out["estimate"]["source"])
        self.assertIsNone(out["estimate"]["by"])
        self.assertIsNone(out["estimate"]["at_ts"])
        self.assertEqual(out["estimate_clear"]["previous_minutes"], 240)
        self.assertEqual(out["estimate_clear"]["previous_source"], "client-backlog-default")
        self.assertEqual(out["estimate_clear"]["previous_by"], "client-agent")
        self.assertEqual(out["estimate_clear"]["estimated_by"], "dev5")
        self.assertEqual([row["kind"] for row in out["estimates"]], ["human", "clear"])

    def test_source_is_normalized_and_an_alias_is_accepted(self):
        lot = work.add(self.db, title="spaced source", actor="client-agent", estimate="2h",
                       estimate_source="client  backlog  default", app="p")
        self.assertEqual(work.get(self.db, lot["id"])["estimate_source"],
                         "client backlog default")
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "  client   backlog default  ", "--actor", "dev5")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(work.get(self.db, lot["id"])["estimate_minutes"])
        # --estimate-source est le même jeton pour ce geste
        other = self._lot()
        proc = self.mesh("work", "plan", str(other["id"]), "--estimate-clear",
                         "--estimate-source", "client-backlog-default", "--actor", "dev5")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_human_estimate_is_never_cleared(self):
        lot = self._lot()
        estimates.set_estimate(self.db, lot["id"], "2h", source="hand",
                               actor="human:o")
        before = self._history(lot["id"])
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "hand", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("human estimate is never cleared", proc.stderr)
        self.assertEqual(self._history(lot["id"]), before)
        self.assertEqual(work.get(self.db, lot["id"])["estimate_minutes"], 120)

    def test_empty_author_is_human_and_never_cleared(self):
        lot = self._lot()
        estimates.set_estimate(self.db, lot["id"], "2h", source="hand", actor="")
        before = self._history(lot["id"])
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "hand", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("has no author", proc.stderr)
        self.assertEqual(self._history(lot["id"]), before)
        self.assertEqual(work.get(self.db, lot["id"])["estimate_minutes"], 120)

    def test_module_estimate_is_never_cleared(self):
        lot = work.add(self.db, title="module only", actor="human:o", app="p")
        storage.of(self.db).work.record_module_estimate(
            lot["id"], minutes=180, p80=240, metric="effort")
        item = work.get(self.db, lot["id"])
        self.assertEqual((item["estimate_source"], item["estimate_by"]),
                         ("module", "module"))
        before = self._history(lot["id"])
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "module", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("module", proc.stderr)
        self.assertEqual(self._history(lot["id"]), before)
        self.assertEqual(work.get(self.db, lot["id"])["estimate_minutes"], 180)

    def test_refusals_write_nothing(self):
        lot = self._lot()
        before = self._history(lot["id"])

        for source, expected in (
                ("", "is required"),
                ("other", "does not match"),
                ("module", "does not match")):
            proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                             "--source", source, "--actor", "dev5")
            self.assertEqual(proc.returncode, 1, source)
            self.assertIn(expected, proc.stderr)
            self.assertEqual(self._history(lot["id"]), before, source)
            self.assertEqual(work.get(self.db, lot["id"])["estimate_minutes"], 240)

        # un second effacement refuse sans écrire
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        after_first = self._history(lot["id"])
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "client-backlog-default", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no estimate in force", proc.stderr)
        self.assertEqual(self._history(lot["id"]), after_first)

        # lot sans estimation en vigueur
        bare = work.add(self.db, title="bare", actor="human:o", app="p")
        proc = self.mesh("work", "plan", str(bare["id"]), "--estimate-clear",
                         "--source", "anything", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no estimate in force", proc.stderr)
        self.assertEqual(self._history(bare["id"]), [])

        # lot terminé : estimation figée, comme set_estimate
        done = self._lot()
        work.move(self.db, done["id"], "build")
        work.close_merged(self.db, done["id"], sha="abcdef1")
        frozen = self._history(done["id"])
        proc = self.mesh("work", "plan", str(done["id"]), "--estimate-clear",
                         "--source", "client-backlog-default", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("frozen", proc.stderr)
        self.assertEqual(self._history(done["id"]), frozen)

    def test_gesture_is_single_and_for_a_task(self):
        lot = self._lot()
        before = self._history(lot["id"])
        for option, value in (("--estimate", "2h"), ("--fin", "2026-12-20")):
            proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                             "--source", "client-backlog-default", option, value,
                             "--actor", "dev5")
            self.assertEqual(proc.returncode, 1, option)
            self.assertEqual(self._history(lot["id"]), before, option)
        proc = self.mesh("work", "plan", str(lot["id"]), "--estimate-clear",
                         "--source", "client-backlog-default",
                         "--estimate-source", "other", "--actor", "dev5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("disagree", proc.stderr)
        self.assertEqual(self._history(lot["id"]), before)
        proc = self.mesh("work", "plan", "fiche-x", "--estimate-clear",
                         "--source", "anything")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("applies to a task", proc.stderr)

    def test_clear_is_not_a_revision_nor_the_estimate_at_start(self):
        lot = self._lot()
        work.move(self.db, lot["id"], "build")
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        work.close_merged(self.db, lot["id"], sha="abcdef1")
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["delivered"], 1)
        row = report["lots"][0]
        self.assertEqual(row["estimate_minutes"], 240)
        self.assertEqual(row["revisions"], 1)
        self.assertFalse(row["late"])
        self.assertEqual(report["excluded"]["no_estimate"], 0)

    def test_a_new_estimate_can_be_placed_after_a_clear(self):
        lot = self._lot()
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        estimates.set_estimate(self.db, lot["id"], "90m", source="design",
                               actor="dev5")
        item = work.get(self.db, lot["id"])
        self.assertEqual((item["estimate_minutes"], item["estimate_source"],
                          item["estimate_by"]), (90, "design", "dev5"))
        self.assertEqual([row["kind"] for row in self._history(lot["id"])],
                         ["human", "clear", "human"])

    def test_a_clear_before_the_start_leaves_no_estimate_at_start(self):
        lot = self._lot()
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        work.move(self.db, lot["id"], "build")
        work.close_merged(self.db, lot["id"], sha="abcdef1")

        # le lecteur du rapport ne ressuscite pas l'estimation effacée par le
        # repli `f` : l'état au début est « aucune estimation ».
        history = storage.of(self.db).work.estimate_history(app="p", limit=10)
        self.assertEqual(len(history), 1)
        self.assertIsNone(history[0]["estimate_minutes"])
        self.assertFalse(history[0]["late"])
        self.assertEqual(history[0]["revisions"], 1)

        report = estimates.report(self.db, app="p")
        self.assertEqual(report["delivered"], 1)
        self.assertEqual(report["lots"], [])
        self.assertEqual(report["excluded"]["no_estimate"], 1)
        self.assertIn(lot["id"], report["excluded"]["no_estimate_ids"])
        self.assertEqual(report["overall"]["lots"], 0)

    def test_estimate_after_a_clear_before_the_start_is_the_one_at_start(self):
        lot = self._lot()
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        estimates.set_estimate(self.db, lot["id"], "90m", source="design",
                               actor="dev5")
        work.move(self.db, lot["id"], "build")
        work.close_merged(self.db, lot["id"], sha="abcdef1")

        history = storage.of(self.db).work.estimate_history(app="p", limit=10)
        self.assertEqual(history[0]["estimate_minutes"], 90)
        self.assertEqual(history[0]["estimate_source"], "design")
        self.assertFalse(history[0]["late"])
        self.assertEqual(history[0]["revisions"], 2)
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"][0]["estimate_minutes"], 90)
        self.assertFalse(report["lots"][0]["late"])

    def test_estimate_after_the_start_is_late_even_after_an_earlier_clear(self):
        lot = self._lot()
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        work.move(self.db, lot["id"], "build")
        estimates.set_estimate(self.db, lot["id"], "90m", source="design",
                               actor="dev5")
        work.close_merged(self.db, lot["id"], sha="abcdef1")

        # le repli `f` prend la première estimation POSÉE APRÈS le début : la
        # 4 h effacée avant le début ne revient pas comme estimation tardive.
        history = storage.of(self.db).work.estimate_history(app="p", limit=10)
        self.assertEqual(history[0]["estimate_minutes"], 90)
        self.assertEqual(history[0]["estimate_source"], "design")
        self.assertTrue(history[0]["late"])
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"][0]["estimate_minutes"], 90)
        self.assertTrue(report["lots"][0]["late"])
        self.assertEqual(report["overall"]["lots"], 0)

    def test_a_late_estimate_removed_by_a_clear_is_not_reported(self):
        lot = self._lot()
        estimates.clear_estimate(self.db, lot["id"],
                                 source="client-backlog-default", actor="dev5")
        work.move(self.db, lot["id"], "build")
        estimates.set_estimate(self.db, lot["id"], "90m", source="design",
                               actor="dev5")
        estimates.clear_estimate(self.db, lot["id"], source="design", actor="dev5")
        work.close_merged(self.db, lot["id"], sha="abcdef1")

        # le repli `f` saute aussi l'estimation tardive qu'un `clear` a retirée
        history = storage.of(self.db).work.estimate_history(app="p", limit=10)
        self.assertIsNone(history[0]["estimate_minutes"])
        self.assertFalse(history[0]["late"])
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"], [])
        self.assertEqual(report["excluded"]["no_estimate"], 1)
        self.assertIn(lot["id"], report["excluded"]["no_estimate_ids"])

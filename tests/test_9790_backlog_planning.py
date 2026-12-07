# SPDX-License-Identifier: AGPL-3.0-only
"""#9790 (manaty/ameesh#7044) : planification du backlog par un planificateur
externe (Contoso).

1. `work subject add --order N` : phase ordonnée, idempotente (0636) ;
2. un lot qui a des parts (`part_of`) est un conteneur dans la prévision de
   capacité : seule la charge de ses parts compte ;
3. `work dependencies --project P/--ids` : toutes les arêtes, satisfaites
   comprises ;
4. `work show --unique-ref KEY…` : les lots de ces clés, tous projets.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest

from ameesh import capacity_plan as plan, estimates, storage, work, work_subjects
from ameesh import work_dependencies as dependencies
from tests.support import PgTestCase, scaled

from .test_l119_backlog import _Base

APP = "t9790"


def lot(i, **kw):
    return dict(id=i, **dict({"estimate_minutes": 60, "created_ts": i,
                             "project": "acme", "repository": "acme/repo",
                             "footprint_paths": ["src/module%s" % i]}, **kw))


def snapshot(rows, slots=2, **kw):
    return dict(now=1800000000, hosts=[{"name": "worker", "slots": slots}], lots=rows, **kw)


class ContainerForecastTest(unittest.TestCase):
    def test_a_lot_with_parts_counts_only_its_parts(self):
        # #1 épique (estimation plate 10 h), parts #2 et #3 ; #4 suit l'épique
        rows = [lot(1, estimate_minutes=600), lot(2, epic=1), lot(3, epic=1),
                lot(4, depends_on=[1])]
        out = plan.forecast(snapshot(rows, 2))
        entries = {r["id"]: r for r in out["lots"]}
        epic = entries[1]
        self.assertTrue(epic["container"])
        self.assertEqual(epic["parts"], [2, 3])
        self.assertIsNone(epic["host"])
        self.assertNotIn("duration_minutes", epic)
        self.assertEqual(epic["start_ts"], min(entries[2]["start_ts"], entries[3]["start_ts"]))
        self.assertEqual(epic["end_ts"], max(entries[2]["end_ts"], entries[3]["end_ts"]))
        # deux parts d'une heure en parallèle, puis #4 : deux heures, pas douze
        self.assertEqual(out["end_ts"] - out["now"], 2 * 3600)
        self.assertGreaterEqual(entries[4]["start_ts"], epic["end_ts"])
        self.assertEqual(out["critical_path"][-1], 4)
        self.assertNotIn(1, [i for wave in out["waves"] for i in wave["lots"]])
        self.assertEqual(sorted(out["epics"]["1"]["lots"]), [2, 3])

    def test_a_container_needs_no_estimate_and_its_parts_wait_its_prerequisites(self):
        rows = [lot(1), lot(2, estimate_minutes=None, depends_on=[1]),
                lot(3, epic=2), lot(4, epic=2)]
        entries = {r["id"]: r for r in plan.forecast(snapshot(rows, 3))["lots"]}
        for part in (3, 4):
            self.assertGreaterEqual(entries[part]["start_ts"], entries[1]["end_ts"])

    def test_nested_containers_and_completed_parts(self):
        now = 1800000000
        rows = [lot(1), lot(2, epic=1), lot(3, epic=2), lot(4, epic=2, completed_ts=now - 60)]
        entries = {r["id"]: r for r in plan.forecast(snapshot(rows, 1))["lots"]}
        self.assertTrue(entries[1]["container"] and entries[2]["container"])
        self.assertEqual(entries[2]["start_ts"], now - 60)
        self.assertEqual(entries[2]["end_ts"], entries[3]["end_ts"])
        self.assertEqual(entries[1]["end_ts"], entries[3]["end_ts"])

    def test_a_completed_epic_and_a_string_epic_are_not_containers(self):
        now = 1800000000
        rows = [lot(1, completed_ts=now - 60), lot(2, epic=1), lot(3, epic="card-1")]
        entries = {r["id"]: r for r in plan.forecast(snapshot(rows, 2))["lots"]}
        self.assertFalse(any(e.get("container") for e in entries.values()))

    def test_a_part_depending_on_its_container_is_a_cycle(self):
        with self.assertRaises(plan.PlanningError):
            plan.forecast(snapshot([lot(1), lot(2, epic=1, depends_on=[1])]))


class OrderedSubjectTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE work_subjects RESTART IDENTITY")

    def test_order_is_set_replayed_and_sorts_the_project(self):
        late, created = work_subjects.add(self.db, "beta", "Beta", project=APP, order=2)
        self.assertTrue(created)
        self.assertEqual(late["position"], 2)
        work_subjects.add(self.db, "alpha", "Alpha", project=APP, order=1)
        work_subjects.add(self.db, "unranked", "Sans rang", project=APP)
        self.assertEqual([s["slug"] for s in work_subjects.list_subjects(self.db, project=APP)],
                         ["alpha", "beta", "unranked"])
        # rejeu : même rang, rien ne change ; autre rang, la phase bouge
        same, created = work_subjects.add(self.db, "beta", "Beta", project=APP, order=2)
        self.assertEqual((created, same["position"]), (False, 2))
        moved, _ = work_subjects.add(self.db, "beta", "Beta", project=APP, order=0)
        self.assertEqual(moved["position"], 0)
        # sans --order, un rejeu garde le rang
        kept, _ = work_subjects.add(self.db, "beta", "Beta", project=APP)
        self.assertEqual(kept["position"], 0)
        self.assertEqual([s["slug"] for s in work_subjects.list_subjects(self.db, project=APP)],
                         ["beta", "alpha", "unranked"])
        for bad in (-1, True, 10 ** 7):
            with self.subTest(order=bad), self.assertRaises(work.WorkError):
                work_subjects.add(self.db, "gamma", "Gamma", project=APP, order=bad)

    def test_cli_order(self):
        work.add(self.db, title="porte le projet", app=APP, actor="human:proprio", footprint=[])
        proc = self.mesh("work", "subject", "add", "phase-1", "--title", "Phase 1",
                         "--app", APP, "--order", "3", "--actor", "human:proprio", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["created"], out["subject"]["position"]), (True, 3))
        proc = self.mesh("work", "subject", "list", "--app", APP)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ORDER", proc.stdout)
        self.assertRegex(proc.stdout, r"\n3 +phase-1")


class BulkDependenciesTest(PgTestCase):
    def setUp(self):
        self.db.execute("TRUNCATE work_items, work_creation_gate CASCADE")
        self.store = storage.of(self.db).work_dependencies

    def edges(self, out):
        return {row["id"]: [(e["blocker_id"], e["blocking"]) for e in row["dependencies"]]
                for row in out["lots"]}

    def test_project_lists_satisfied_edges_too(self):
        a, b, c = [work.add(self.db, title=t, app="nexlink")["id"] for t in "abc"]
        work.add(self.db, title="ailleurs", app="autre")
        dependencies.add(self.db, a, b, actor="test")
        dependencies.add(self.db, a, c, actor="test")
        work.close(self.db, c, abandoned=True)
        out = dependencies.bulk(self.db, project="nexlink")
        self.assertEqual(out["project"], "nexlink")
        self.assertEqual(self.edges(out), {a: [(b, True), (c, False)], b: []})
        ids = dependencies.bulk(self.db, ids=[a, c, 999999])
        self.assertEqual(self.edges(ids), {a: [(b, True), (c, False)], c: []})
        self.assertEqual(ids["missing"], [999999])

    def test_cli(self):
        a, b = [work.add(self.db, title=t, app="nexlink")["id"] for t in "ab"]
        dependencies.add(self.db, a, b, actor="test")
        work.close(self.db, b, abandoned=True)
        proc = self.mesh("work", "dependencies", "--project", "nexlink", "--since", "1d",
                         "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertIn("closed_since", out)
        self.assertEqual(self.edges(out), {a: [(b, False)], b: []})
        proc = self.mesh("work", "dependencies", "--ids", str(a))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("#%d depends on #%d (closed, satisfied)" % (a, b), proc.stdout)
        proc = self.mesh("work", "dependencies", str(a))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("satisfied", proc.stdout)
        for args, message in ((("--since", "1d"), "--since goes with --project"),
                              (("--project", "nexlink", "--ids", "1"), "not both"),
                              (("--ids", str(a), "--add", str(b)), "no lot, no edit"),
                              ((), "needs a lot")):
            with self.subTest(args=args):
                proc = self.mesh("work", "dependencies", *args)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(message, proc.stderr)


class UniqueRefLookupTest(PgTestCase):
    def setUp(self):
        self.db.execute("TRUNCATE work_items, work_creation_gate CASCADE")

    def test_lookup_across_projects_and_states(self):
        a = work.add(self.db, title="a", app="nexlink", unique_ref="contoso:a#1")
        b = work.add(self.db, title="b", app="ameesh", unique_ref="contoso:b#2")
        work.close(self.db, b["id"], abandoned=True)
        out = work.by_unique_refs(self.db, ["contoso:b#2", " contoso:a#1 ", "contoso:b#2", "contoso:none"])
        self.assertEqual(out["unique_refs"], ["contoso:b#2", "contoso:a#1", "contoso:none"])
        self.assertEqual([(r["id"], r["project"], r["state"]) for r in out["lots"]],
                         [(b["id"], "ameesh", "closed"), (a["id"], "nexlink", "intake")])
        self.assertEqual(out["missing"], ["contoso:none"])
        # la clé est à la casse près
        self.assertEqual(work.by_unique_refs(self.db, ["Contoso:A#1"])["missing"], ["Contoso:A#1"])
        with self.assertRaises(work.WorkError):
            work.by_unique_refs(self.db, [])
        with self.assertRaises(work.WorkError):
            work.by_unique_refs(self.db, ["k%d" % i for i in range(work.MAX_UNIQUE_REFS + 1)])

    def test_cli_repeated_and_stdin(self):
        a = work.add(self.db, title="a", app="nexlink", unique_ref="contoso:a#1")
        b = work.add(self.db, title="b", app="ameesh", unique_ref="contoso:b,2")
        proc = self.mesh("work", "show", "--unique-ref", "contoso:a#1", "--unique-ref", "contoso:b,2",
                         "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([r["id"] for r in out["lots"]], [a["id"], b["id"]])
        proc = subprocess.run(
            [sys.executable, "-m", "ameesh.main", "work", "show", "--unique-ref", "-"],
            input="contoso:b,2\n\ncontoso:none\n", capture_output=True, text=True,
            timeout=scaled(60), env=self.env(), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("contoso:b,2 → #%d b (ameesh, intake)" % b["id"], proc.stdout)
        self.assertIn("contoso:none → not found", proc.stdout)
        proc = self.mesh("work", "show", str(a["id"]), "--unique-ref", "contoso:a#1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("not both", proc.stderr)
        proc = self.mesh("work", "show")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        proc = self.mesh("work", "show", str(a["id"]), "--json")
        self.assertEqual(json.loads(proc.stdout)["id"], a["id"])


class ContosoRoundTripTest(PgTestCase):
    """#9798 : l'aller-retour de Contoso chaîne les quatre gestes (Fini quand de
    manaty/ameesh#7044) : epic GitHub → phases ordonnées, lot conteneur,
    dépendances lues en masse, lien inter-projets par unique-ref ; rejoué,
    il ne crée rien."""
    HOME, OTHER = "t9798", "t9798-autre"

    def setUp(self):
        self.db.execute("TRUNCATE work_items, work_creation_gate CASCADE")
        self.db.execute("TRUNCATE work_subjects RESTART IDENTITY")

    def mirror(self):
        """Une passe du miroir : ce que Contoso écrit depuis l'epic GitHub."""
        created = []
        for slug, order in (("phase-2", 2), ("phase-1", 1)):
            _, new = work_subjects.add(self.db, slug, slug.title(), project=self.HOME,
                                       order=order, actor="contoso")
            created.append(new)
        ids = {}
        for key, app, phase, minutes in (("epic", self.HOME, "phase-1", "10h"),
                                         ("part-a", self.HOME, "phase-1", "1h"),
                                         ("part-b", self.HOME, "phase-1", "1h"),
                                         ("suite", self.HOME, "phase-2", "1h"),
                                         ("amont", self.OTHER, None, "1h")):
            ref = "contoso:gh#%s" % key
            existing = work.existing_by_unique_ref(self.db, ref)
            row = existing or work.add(self.db, title=key, app=app, unique_ref=ref,
                                       footprint=["src/%s" % key])
            created.append(existing is None)
            ids[key] = row["id"]
            if existing is None:
                estimates.set_estimate(self.db, row["id"], minutes, actor="contoso")
                if phase:
                    work_subjects.attach(self.db, row["id"], phase, actor="contoso")
        # le prérequis inter-projets se résout par sa clé, pas par un numéro
        found = work.by_unique_refs(self.db, ["contoso:gh#amont"])
        self.assertEqual([(r["id"], r["project"]) for r in found["lots"]],
                         [(ids["amont"], self.OTHER)])
        edges = dependencies.bulk(self.db, ids=sorted(ids.values()))
        known = {(row["id"], e["blocker_id"]) for row in edges["lots"]
                 for e in row["dependencies"]}
        for key in ("part-a", "part-b"):  # un lien rejoué n'est pas recréé
            created.append(dependencies.add_link(self.db, ids[key], ids["epic"],
                                                 "part_of", actor="contoso"))
        # un prérequis rejoué sur un lot fermé serait refusé : le miroir lit
        # d'abord toutes les arêtes, satisfaites comprises
        for lot_, blocker in ((ids["suite"], ids["epic"]), (ids["part-a"], ids["amont"])):
            if (lot_, blocker) not in known:
                created.append(dependencies.add(self.db, lot_, blocker, actor="contoso"))
        return ids, created, edges

    def test_round_trip_then_replay(self):
        ids, created, _ = self.mirror()
        self.assertTrue(all(created), created)
        # l'amont livré : l'arête reste lue (satisfaite), le miroir ne la renvoie pas
        work.close(self.db, ids["amont"], abandoned=True)
        again, created, edges = self.mirror()
        self.assertEqual(again, ids)
        self.assertFalse(any(created), created)
        deps = {row["id"]: [(e["blocker_id"], e["blocking"]) for e in row["dependencies"]]
                for row in edges["lots"]}
        self.assertEqual(deps[ids["part-a"]], [(ids["amont"], False)])
        self.assertEqual(deps[ids["suite"]], [(ids["epic"], True)])
        # phases dans l'ordre du jalon GitHub
        self.assertEqual([s["slug"] for s in work_subjects.list_subjects(self.db, project=self.HOME)],
                         ["phase-1", "phase-2"])
        # prévision lue en base : l'epic est un conteneur, sa charge plate ignorée
        now = time.time() + 60
        out = plan.forecast(plan.project_snapshot(
            self.db, self.HOME, {"now": now, "hosts": [{"name": "worker", "slots": 2}]}))
        entries = {r["id"]: r for r in out["lots"]}
        epic = entries[ids["epic"]]
        self.assertTrue(epic["container"])
        self.assertEqual(epic["parts"], sorted([ids["part-a"], ids["part-b"]]))
        self.assertIsNone(epic["host"])
        self.assertGreaterEqual(entries[ids["suite"]]["start_ts"], epic["end_ts"])
        # deux parts d'une heure en parallèle puis la suite : deux heures, pas douze
        self.assertEqual(out["end_ts"] - out["now"], 2 * 3600)


if __name__ == "__main__":
    unittest.main()

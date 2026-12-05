# SPDX-License-Identifier: AGPL-3.0-only
"""#9836 (manaty/ameesh#7139): a subject's major floor lives in the registry.

The 10:00Z cutoff of 05/12 ran on a host whose configuration lacked
`major_subjects` (#9742): 1.88.0 and 1.89.0 shipped in 1.x despite décision
owner #242966 a. The floor is now `work_subjects.major` (0646), read by the
cutoff of whichever host holds the release lease; a floor only in a host's
configuration refuses the cutoff.
"""
from __future__ import annotations

import dataclasses
import json
import types
import unittest
from unittest import mock

from ameesh import release_cutoff, storage, work, work_subjects
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris
from tests.test_9742_release_major_subject import FakeStore, _view

from .test_l119_backlog import _Base

APP = "t9836"
CONFIGURED = (("v2-gestion-projet", 2, 9742),)


class RegistryStore(FakeStore):
    def __init__(self, floors=(), unsettled=(), **kw):
        super().__init__(**kw)
        self.work.major_subjects = lambda project=None: [
            {"slug": slug, "major": major, "major_lot": lot} for slug, major, lot in floors]
        self.work.major_unsettled = lambda project=None: [
            {"id": 7, "slug": slug} for slug in unsettled]


class CutoffHostWithoutKeyTest(ReleaseFixtureMixin, unittest.TestCase):

    def plan(self, store, *, configured=()):
        project = dataclasses.replace(self.project, major_subjects=configured)
        views = {row["id"]: row for row in store.rows}
        real = release_cutoff.packets_between

        def packets(repo, since, target, *, db=None, target_branch=None):
            return real(repo, since, target, db=None, target_branch=target_branch)

        with mock.patch.object(release_cutoff, "ci_reading", return_value={"green": True}), \
                mock.patch.object(release_cutoff, "packets_between", side_effect=packets), \
                mock.patch.object(release_cutoff.storage, "of", return_value=store), \
                mock.patch("ameesh.decisions.view_of", side_effect=lambda row, now=None: row), \
                mock.patch("ameesh.decisions.get",
                           side_effect=lambda db, i, now=None: views.get(int(i))), \
                mock.patch("ameesh.decisions.require_current"), \
                mock.patch("ameesh.decisions.verify_proof", return_value=(True, "")), \
                mock.patch("ameesh.decisions.ask", return_value={"id": 555}):
            return release_cutoff.build_plan(self.cfg, project, now=_paris(11, 5),
                                             db=object(), ask=False)

    def test_a_cutoff_host_without_the_key_still_opens_the_major(self):
        plan = self.plan(RegistryStore(CONFIGURED, decisions=[_view(42)]))
        self.assertEqual((plan.version, plan.floor, plan.major_go), ("2.0.0", "major", 42))

    def test_a_cutoff_host_without_the_key_waits_for_the_go(self):
        plan = self.plan(RegistryStore(CONFIGURED))
        self.assertEqual(plan.version, "2.0.0")
        self.assertIn("waits for the owner's signed go", plan.major_waiting)

    def test_a_floor_only_in_the_host_configuration_refuses_loudly(self):
        with self.assertRaisesRegex(
                release_cutoff.ReleaseError,
                r"only in this host's configuration.*ameesh work subject major "
                r"v2-gestion-projet --major 2 --lot 9742 --app ameesh.*no release"):
            self.plan(RegistryStore(()), configured=CONFIGURED)

    def test_a_configuration_disagreeing_with_the_registry_refuses(self):
        with self.assertRaisesRegex(release_cutoff.ReleaseError,
                                    "configuration says 3.0.0.*registry 2.0.0"):
            self.plan(RegistryStore(CONFIGURED), configured=(("v2-gestion-projet", 3, 9742),))

    def test_no_floor_anywhere_is_an_ordinary_cutoff(self):
        plan = self.plan(RegistryStore(()))
        self.assertEqual(plan.version, "1.11.8")
        self.assertIsNone(plan.major_waiting)

    def test_the_deployment_window_holds_a_host_without_the_key(self):
        # 0646 applied, gesture not made yet: the registry has no floor, this
        # host no key, and the range carries a lot of the subject.
        with self.assertRaisesRegex(
                release_cutoff.ReleaseError,
                r"v2-gestion-projet \(#2000\) carry lots in the range but their major "
                r"floor is not settled.*--none --app ameesh\): no release"):
            self.plan(RegistryStore((), unsettled=("v2-gestion-projet",)))

    def test_the_window_holds_a_host_with_the_key_too(self):
        with self.assertRaisesRegex(release_cutoff.ReleaseError,
                                    "only in this host's configuration"):
            self.plan(RegistryStore((), unsettled=("v2-gestion-projet",)),
                      configured=CONFIGURED)

    def test_an_unsettled_subject_without_lot_in_the_range_holds_nothing(self):
        plan = self.plan(RegistryStore((), unsettled=("v2-gestion-projet",), members=(1,)))
        self.assertEqual(plan.version, "1.11.8")


class ModuleDryRunWithoutRegistryTest(unittest.TestCase):
    def test_a_module_provider_previews_without_opening_the_database(self):
        from ameesh import release
        project = release_cutoff.ProjectRelease(name="nx", repo="/nonexistent", model="nexlink")
        seen = []

        def build_plan(cfg, project, *, db, **kw):
            seen.append(db)
            raise release_cutoff.ReleaseError("stop")

        with mock.patch.object(release_cutoff, "release_provider",
                               return_value=types.SimpleNamespace()), \
                mock.patch("ameesh.db.open_db", side_effect=AssertionError("no db")), \
                mock.patch.object(release_cutoff, "build_plan", side_effect=build_plan), \
                self.assertRaisesRegex(release_cutoff.ReleaseError, "stop"):
            release._dry_run(types.SimpleNamespace(), project, now=0, version=None,
                             as_json=True)
        self.assertEqual(seen, [None])


class MajorFloorsUnitTest(unittest.TestCase):
    project = release_cutoff.ProjectRelease(name="ameesh", repo="/nonexistent")

    def test_without_registry_only_the_configuration_is_known(self):
        self.assertEqual(release_cutoff.major_floors(None, self.project), ())
        configured = dataclasses.replace(self.project, major_subjects=CONFIGURED)
        self.assertEqual(release_cutoff.major_floors(None, configured), CONFIGURED)

    def test_registry_floors_are_sorted_and_typed(self):
        store = types.SimpleNamespace(work=types.SimpleNamespace(major_subjects=lambda project:
            [{"slug": "zeta", "major": 3, "major_lot": "12"},
             {"slug": "alpha", "major": 2, "major_lot": 11}]))
        with mock.patch.object(release_cutoff.storage, "of", return_value=store):
            self.assertEqual(release_cutoff.major_floors(object(), self.project),
                             (("alpha", 2, 11), ("zeta", 3, 12)))


class SubjectMajorRegistryTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE work_subjects RESTART IDENTITY")
        work_subjects.add(self.db, "v2", "Version 2", project=APP)
        work_subjects.add(self.db, "plain", "Sans plancher", project=APP)

    def test_set_is_idempotent_and_never_moved(self):
        row = work_subjects.set_major(self.db, "v2", 2, 9742, project=APP)
        self.assertEqual((row["major"], row["major_lot"]), (2, 9742))
        again = work_subjects.set_major(self.db, "v2", 2, 9742, project=APP)
        self.assertEqual(again["id"], row["id"])
        for major, lot in ((3, 9742), (2, 1)):
            with self.subTest(major=major, lot=lot), \
                    self.assertRaisesRegex(work.WorkError, "never moved"):
                work_subjects.set_major(self.db, "v2", major, lot, project=APP)
        for bad in ((0, 1), (2, 0), (True, 1), ("2", 1)):
            with self.subTest(bad=bad), self.assertRaises(work.WorkError):
                work_subjects.set_major(self.db, "plain", *bad, project=APP)
        floors = storage.of(self.db).work.major_subjects(project=APP)
        self.assertEqual([(r["slug"], r["major"], r["major_lot"]) for r in floors],
                         [("v2", 2, 9742)])
        project = release_cutoff.ProjectRelease(name=APP, repo="/nonexistent")
        self.assertEqual(release_cutoff.major_floors(self.db, project), (("v2", 2, 9742),))

    def _old_subject(self, slug):
        # created before 0646 was applied: its floor may live in a host's config
        self.db.execute("UPDATE work_subjects SET created_at = (SELECT applied_at"
                        " FROM schema_migrations WHERE version = 646) - interval '1 day'"
                        " WHERE project = %s AND slug = %s", (APP, slug))

    def unsettled(self):
        return [row["slug"] for row in
                storage.of(self.db).work.major_unsettled(project=APP)]

    def test_subjects_older_than_0646_are_unsettled_until_the_gesture(self):
        self.assertEqual(self.unsettled(), [])  # created after 0646: settled
        self._old_subject("v2")
        self._old_subject("plain")
        self.assertEqual(self.unsettled(), ["plain", "v2"])
        work_subjects.set_major(self.db, "v2", 2, 9742, project=APP)
        row = work_subjects.settle_no_major(self.db, "plain", project=APP)
        self.assertIsNotNone(row["major_settled_ts"])
        self.assertEqual(self.unsettled(), [])
        self.assertEqual(work_subjects.settle_no_major(self.db, "plain", project=APP)
                         ["major_settled_ts"], row["major_settled_ts"])
        with self.assertRaisesRegex(work.WorkError, "never removed"):
            work_subjects.settle_no_major(self.db, "v2", project=APP)

    def test_n1_writer_against_the_new_schema_and_readers(self):
        # Compatibilité N-1 : l'écrivain d'avant 0646 n'écrit ni major,
        # major_lot ni major_settled_at.
        added = ("major", "major_lot", "major_settled_at")
        self.previous_insert("work_subjects", {
            "project": APP, "slug": "n1", "title": "Ecrit par N-1", "author": "",
            "position": None}, added=added)
        self.previous_update("work_subjects", {"title": "Renomme par N-1"},
                             where={"project": APP, "slug": "n1"}, added=added)
        project = release_cutoff.ProjectRelease(name=APP, repo="/nonexistent")
        self.assertEqual(release_cutoff.major_floors(self.db, project), ())
        self.assertEqual(self.unsettled(), [])  # written after 0646: settled
        self._old_subject("n1")
        self.assertEqual(self.unsettled(), ["n1"])
        row = work_subjects.set_major(self.db, "n1", 2, 9742, project=APP)
        self.assertEqual((row["major"], row["major_lot"]), (2, 9742))
        self.assertEqual(release_cutoff.major_floors(self.db, project), (("n1", 2, 9742),))

    def test_the_constraint_refuses_a_half_floor(self):
        with self.assertRaises(Exception):
            self.db.execute("UPDATE work_subjects SET major = 2 WHERE slug = 'plain'")

    def test_cli(self):
        work.add(self.db, title="porte le projet", app=APP, actor="human:proprio", footprint=[])
        proc = self.mesh("work", "subject", "major", "v2", "--major", "2", "--lot", "9742",
                         "--app", APP, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["major"], 2)
        proc = self.mesh("work", "subject", "show", "v2", "--app", APP)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("major    : 2.0.0 (owner go on lot #9742)", proc.stdout)
        proc = self.mesh("work", "subject", "major", "v2", "--major", "3", "--lot", "9742",
                         "--app", APP)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("never moved", proc.stderr)
        proc = self.mesh("work", "subject", "major", "plain", "--none", "--app", APP)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("subject plain (%s): no major floor" % APP, proc.stdout)
        for bad in (("--none", "--major", "2"), ("--major", "2")):
            with self.subTest(bad=bad):
                proc = self.mesh("work", "subject", "major", "plain", *bad, "--app", APP)
                self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()

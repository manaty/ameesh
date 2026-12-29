# SPDX-License-Identifier: AGPL-3.0-only
"""#9742 (décision owner #242966 a): a subject's first cutoff is its major.

A lot of a configured subject in the cutoff's range forces the major floor;
the cutoff waits for the owner's signed go, asked once on the anchor lot and
scoped to `release-major:<project>@<version>`. Later cutoffs are N.x.
"""
from __future__ import annotations

import io
import types
import unittest
from unittest import mock

from ameesh import release_cutoff
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris

SCOPE = "release-major:ameesh@2.0.0"


def _view(ident, *, state="answered", option="go", label="publier 2.0.0 " + SCOPE,
          created=None, closed=None):
    now = _paris(11, 5)
    return {"id": ident, "state": state, "project": "ameesh",
            "options": [{"key": "go", "label": label},
                        {"key": "hold", "label": "attendre la coupure suivante"}],
            "answer": {"option": option} if state == "answered" else None,
            "created_ts": created if created is not None else now - 60,
            "closed_ts": closed if closed is not None else
            (now - 30 if state != "pending" else None)}


class FakeStore:
    def __init__(self, members=(2000,), decisions=()):
        self.members = list(members)
        self.rows = list(decisions)
        self.work = types.SimpleNamespace(
            subjects=lambda project=None, slug=None, open_only=False:
                [{"id": 7, "slug": slug}] if slug == "v2-gestion-projet" else [],
            subject_items=lambda subject_id=None, package_id=None:
                [{"id": n} for n in self.members],
            # #9836: the floor is the registry's
            major_subjects=lambda project=None:
                [{"slug": "v2-gestion-projet", "major": 2, "major_lot": 9742}],
            major_unsettled=lambda project=None: [])
        # #9861: a go is also read by its scope among the open and recent
        # requests (filed on a substitute lot when the anchor was delivered)
        self.elsewhere = []
        self.decisions = types.SimpleNamespace(
            for_work_item=lambda lot: list(self.rows),
            pending=lambda limit: [r for r in self.elsewhere if r["state"] == "pending"],
            history=lambda limit: [r for r in self.elsewhere if r["state"] != "pending"])
        self.anchor_state = "intake"


class MajorSubjectTest(ReleaseFixtureMixin, unittest.TestCase):

    def setUp(self):
        super().setUp()
        import dataclasses
        self.project = dataclasses.replace(
            self.project, major_subjects=(("v2-gestion-projet", 2, 9742),))
        self.db = object()

    def plan(self, store, *, version=None, verify=(True, ""), preview=False):
        views = {row["id"]: row for row in store.rows + store.elsewhere}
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
                mock.patch("ameesh.decisions.verify_proof", return_value=verify), \
                mock.patch("ameesh.decisions.ask", return_value={"id": 555}) as asked, \
                mock.patch.object(release_cutoff.work, "get",
                                  side_effect=lambda db, n: {"id": n,
                                                             "state": store.anchor_state}):
            self.ask = asked
            return release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5),
                                             version=version, db=self.db, ask=not preview)

    def test_first_subject_cutoff_asks_the_go_once_and_waits(self):
        with self.assertRaisesRegex(release_cutoff.MajorGoPending,
                                    r"2\.0\.0 waits .*#555 requested.*#2000"):
            self.plan(FakeStore())
        self.assertEqual(self.ask.call_count, 1)
        kwargs = self.ask.call_args.kwargs
        self.assertEqual(kwargs["lot"], "9742")
        self.assertTrue(kwargs["needs_signature"])
        self.assertEqual(kwargs["category"], "publication")
        self.assertIn(SCOPE, kwargs["options"][0].split())
        self.assertTrue(kwargs["options"][0].startswith("go="))

    def test_preview_never_asks_and_shows_the_wait(self):
        plan = self.plan(FakeStore(), preview=True)
        self.ask.assert_not_called()
        self.assertEqual(plan.version, "2.0.0")
        self.assertIsNone(plan.major_go)
        self.assertIn("waits for the owner's signed go", plan.major_waiting)

    def test_dry_run_reads_the_registry_without_asking(self):
        from ameesh import release
        closed = []
        fake_db = types.SimpleNamespace(close=lambda: closed.append(True))
        store = FakeStore()
        real = release_cutoff.packets_between

        def packets(repo, since, target, *, db=None, target_branch=None):
            return real(repo, since, target, db=None, target_branch=target_branch)

        with mock.patch("ameesh.db.open_db", return_value=fake_db), \
                mock.patch.object(release_cutoff, "ci_reading", return_value={"green": True}), \
                mock.patch.object(release_cutoff, "packets_between", side_effect=packets), \
                mock.patch.object(release_cutoff.storage, "of", return_value=store), \
                mock.patch("ameesh.decisions.view_of", side_effect=lambda row, now=None: row), \
                mock.patch("ameesh.decisions.ask") as ask, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            status = release._dry_run(self.cfg, self.project, now=_paris(11, 5),
                                      version=None, as_json=False)
        ask.assert_not_called()
        self.assertEqual(closed, [True])
        self.assertIn(status, (0, None))
        self.assertIn("release 2.0.0", out.getvalue())
        self.assertIn("en attente du go owner", out.getvalue())

    def test_go_of_another_project_does_not_count(self):
        other = dict(_view(47), project="nexlink")
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "for project nexlink"):
            self.plan(FakeStore(decisions=[other]))

    def test_a_delivered_anchor_gets_the_request_on_a_new_lot(self):
        # #9861 (05/12: #9742 delivered, the request was refused)
        store = FakeStore()
        store.anchor_state = "delivered"
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "#555 requested"):
            self.plan(store)
        kwargs = self.ask.call_args.kwargs
        self.assertNotIn("lot", kwargs)
        self.assertEqual(kwargs["parent_lot"], "9742")
        self.assertIn("ameesh 2.0.0", kwargs["new_lot"])
        self.assertIn("#9742 delivered", kwargs["new_lot"])

    def test_a_request_filed_away_from_the_anchor_is_found_by_its_scope(self):
        store = FakeStore()
        store.anchor_state = "delivered"
        store.elsewhere = [_view(61, state="pending")]
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "decision #61"):
            self.plan(store)
        self.ask.assert_not_called()
        store.elsewhere = [_view(62)]
        plan = self.plan(store)
        self.assertEqual(plan.major_go, 62)
        self.ask.assert_not_called()

    def test_a_pending_request_is_not_asked_again(self):
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "decision #41"):
            self.plan(FakeStore(decisions=[_view(41, state="pending")]))
        self.ask.assert_not_called()

    def test_signed_go_releases_two_zero_zero(self):
        plan = self.plan(FakeStore(decisions=[_view(42)]))
        self.assertEqual(plan.version, "2.0.0")
        self.assertEqual(plan.floor, "major")
        self.assertEqual(plan.major_go, 42)
        self.assertIn("décision #42", plan.notes)
        self.ask.assert_not_called()

    def test_go_without_valid_proof_is_refused(self):
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "without a valid proof"):
            self.plan(FakeStore(decisions=[_view(43)]), verify=(False, "unsigned"))
        self.ask.assert_not_called()

    def test_go_of_another_version_does_not_count(self):
        other = _view(44, label="publier 3.0.0 release-major:ameesh@3.0.0")
        with self.assertRaises(release_cutoff.MajorGoPending):
            self.plan(FakeStore(decisions=[other]))
        self.assertEqual(self.ask.call_count, 1)

    def test_hold_waits_this_cutoff_and_is_asked_again_later(self):
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "no valid owner go yet"):
            self.plan(FakeStore(decisions=[_view(45, option="hold")]))
        self.ask.assert_not_called()
        old = _paris(11, 5) - release_cutoff.MAJOR_ASK_AGAIN_S - 60
        with self.assertRaisesRegex(release_cutoff.MajorGoPending, "#555 requested"):
            self.plan(FakeStore(decisions=[_view(46, option="hold", created=old, closed=old)]))
        self.assertEqual(self.ask.call_count, 1)

    def test_explicit_version_must_be_the_subject_major(self):
        with self.assertRaisesRegex(release_cutoff.ReleaseError, "this cutoff is 2.0.0"):
            self.plan(FakeStore(decisions=[_view(42)]), version="1.12.0")

    def test_no_subject_lot_in_range_is_an_ordinary_cutoff(self):
        plan = self.plan(FakeStore(members=(9999,)))
        self.assertEqual(plan.version, "1.11.8")
        self.assertIsNone(plan.major_go)
        self.ask.assert_not_called()


class SubjectMajorUnitTest(unittest.TestCase):
    project = release_cutoff.ProjectRelease(
        name="ameesh", repo="/nonexistent", major_subjects=(("v2-gestion-projet", 2, 9742),))

    def test_released_major_raises_no_floor(self):
        with mock.patch.object(release_cutoff.storage, "of", return_value=FakeStore()):
            self.assertIsNone(release_cutoff.subject_major(object(), self.project,
                                                           [2000], "2.0.0"))
            hit = release_cutoff.subject_major(object(), self.project, [2000, 2002], "1.11.7")
        self.assertEqual(hit["major"], 2)
        self.assertEqual(hit["lots"], [2000])

    def test_a_skipped_major_is_refused(self):
        with mock.patch.object(release_cutoff.storage, "of", return_value=FakeStore()):
            with self.assertRaisesRegex(release_cutoff.ReleaseError, "not the next major"):
                release_cutoff.subject_major(object(), self.project, [2000], "0.9.0")

    def test_no_registry_is_refused_only_while_the_major_is_open(self):
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.subject_major(None, self.project, [2000], "1.11.7")
        # after 2.0.0, a preview without registry stays an ordinary cutoff
        self.assertIsNone(release_cutoff.subject_major(None, self.project, [2000], "2.0.0"))

    def test_validate_version_with_go_only_opens_the_next_major(self):
        previous = {"version": "1.11.7", "tag": "v1.11.7"}
        release_cutoff.validate_version(previous, "2.0.0", "major", "level", major_go=True)
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.validate_version(previous, "2.0.1", "major", "level", major_go=True)
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.validate_version(previous, "2.0.0", "major", "level")

    def test_configuration(self):
        parse = release_cutoff._major_subjects
        self.assertEqual(parse("ameesh", {"v2-gestion-projet": {"major": 2, "lot": 9742}}),
                         (("v2-gestion-projet", 2, 9742),))
        self.assertEqual(parse("ameesh", {}), ())
        for bad in ([], {"Bad Slug": {"major": 2, "lot": 1}},
                    {"s": {"major": "2", "lot": 1}}, {"s": {"major": 2}},
                    {"s": {"major": 2, "lot": 1, "extra": 1}}, {"s": {"major": 0, "lot": 1}},
                    {1: {"major": 2, "lot": 1}, "s": {"major": 2, "lot": 1}}):
            with self.assertRaises(release_cutoff.ReleaseError, msg=repr(bad)):
                parse("ameesh", bad)


if __name__ == "__main__":
    unittest.main()

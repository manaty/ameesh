# SPDX-License-Identifier: AGPL-3.0-only
"""#11827 : un composant publiable dont la version de la branche n'est jamais publiée.

Le canon déclare le composant (lecture de la branche, lecture publiée) ; un
composant en retard au-delà de la borne est signalé une seule fois au pilote,
avec l'écart et les projets datés qui en dépendent ; un composant à jour ne
fait rien ; le signal se ferme quand la version publiée rattrape la branche."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import mechanics, publication_watch as pw, work
from .support import PgTestCase
from .test_l1616_mechanics import MECHANICS

DAY = 86400
NOW = 1_800_000_000.0

BLOCK = """  nexlink:
    publishables:
      components:
        mobile:
          kind: mobile-app
          main: {path: mobile/app.json, json: expo.version}
          published: {command: [scripts/published-version, mobile]}
          projects: [nexlink-mobile]
"""


def _with(block: str) -> str:
    return MECHANICS.replace("projects: {}", "projects:\n" + block)


def _component():
    return mechanics.compile_document(_with(BLOCK)).publishables("nexlink").components[0]


class TestReader(unittest.TestCase):
    def test_declared_component_is_compiled_with_default_bound(self):
        declared = mechanics.compile_document(_with(BLOCK)).publishables("nexlink")
        self.assertEqual(declared.max_age_days, mechanics.PUBLISHABLE_MAX_AGE_DAYS)
        (mobile,) = declared.components
        self.assertEqual((mobile.name, mobile.kind, mobile.branch, mobile.product,
                          mobile.projects), ("mobile", "mobile-app", "main", "mobile",
                                             ("nexlink-mobile",)))
        self.assertEqual(mobile.main, mechanics.VersionRead(path="mobile/app.json",
                                                            json="expo.version"))
        self.assertEqual(mobile.published.command, ("scripts/published-version", "mobile"))

    def test_absent_block_means_no_watch(self):
        doc = mechanics.compile_document(_with("  nexlink:\n    timezone: Asia/Manila\n"))
        self.assertIsNone(doc.publishables("nexlink"))
        self.assertIsNone(doc.publishables("ameesh"))

    def test_malformed_declarations_are_refused(self):
        bad = (
            BLOCK.replace("mobile-app", "store-app"),
            BLOCK.replace("{path: mobile/app.json, json: expo.version}",
                          "{command: [x]}"),
            BLOCK.replace("{command: [scripts/published-version, mobile]}",
                          "{path: x.json}"),
            BLOCK.replace("json: expo.version", "json: a, regex: 'v(.*)'"),
            BLOCK.replace("json: expo.version", "regex: 'no group'"),
            BLOCK.replace("      components:", "      max_age_days: 0\n      components:"),
            BLOCK.replace("          kind:", "          unknown: 1\n          kind:"),
            BLOCK.replace("mobile/app.json", "../app.json"),
        )
        for text in bad:
            with self.subTest(text=text):
                with self.assertRaises(mechanics.MechanicsError):
                    mechanics.compile_document(_with(text))


class TestExtract(unittest.TestCase):
    def test_json_regex_and_plain_reads(self):
        self.assertEqual(pw.extract('{"expo": {"version": "1.7.2"}}',
                                    mechanics.VersionRead(json="expo.version")), "1.7.2")
        self.assertEqual(pw.extract("name 1.7.1 (38)\n",
                                    mechanics.VersionRead(regex=r"name (\S+)")), "1.7.1")
        self.assertEqual(pw.extract(" 1.7.1\n", mechanics.VersionRead()), "1.7.1")
        for text, read in (("{}", mechanics.VersionRead(json="expo.version")),
                           ("oops", mechanics.VersionRead(json="expo.version")),
                           ("", mechanics.VersionRead())):
            with self.assertRaises(pw.Unreadable):
                pw.extract(text, read)

    def test_reached_compares_numeric_versions(self):
        self.assertTrue(pw.reached("1.7.2", "1.7.2"))
        self.assertTrue(pw.reached("1.10.0", "1.9.3"))
        self.assertFalse(pw.reached("1.7.1", "1.7.2"))
        self.assertFalse(pw.reached("11fw", "11fx"))


class Repo:
    """Un dépôt dont l'historique du fichier de version est daté."""

    def __init__(self, root):
        self.path = os.path.join(root, "repo")
        os.makedirs(os.path.join(self.path, "mobile"))
        self.git("init", "-q", "-b", "main")

    def git(self, *args, at=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        if at is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = "@%d +0000" % at
        return subprocess.run(["git", "-C", self.path, *args], env=env, check=True,
                              capture_output=True, text=True).stdout

    def commit(self, at, version=None, name="change"):
        if version is not None:
            with open(os.path.join(self.path, "mobile/app.json"), "w") as out:
                json.dump({"expo": {"version": version}}, out)
        else:
            with open(os.path.join(self.path, name), "a") as out:
                out.write("x\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name, at=at)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")


def _history(root):
    """1.7.1 publiée il y a 40 j, deux commits, puis le bump 1.7.2 il y a 24 j."""
    repo = Repo(root)
    repo.commit(NOW - 40 * DAY, "1.7.1", "bump 1.7.1")
    repo.commit(NOW - 30 * DAY, name="feature-a")
    repo.commit(NOW - 28 * DAY, name="feature-b")
    repo.commit(NOW - 24 * DAY, "1.7.2", "bump 1.7.2")
    return repo


class TestMeasure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t11827-")
        self.repo = _history(self.tmp)
        self.mobile = _component()

    def test_gap_is_dated_from_first_unpublished_commit(self):
        m = pw.measure(self.repo.path, "refs/remotes/origin/main", self.mobile, "1.7.1",
                       now=NOW)
        self.assertEqual((m.state, m.main, m.published, m.commits), (pw.BEHIND, "1.7.2",
                                                                      "1.7.1", 3))
        self.assertAlmostEqual(m.age_s, 30 * DAY, delta=1)

    def test_published_version_reaching_main_is_up_to_date(self):
        m = pw.measure(self.repo.path, "refs/remotes/origin/main", self.mobile, "1.7.2",
                       now=NOW)
        self.assertEqual(m.state, pw.UP_TO_DATE)

    def test_published_version_out_of_history_dates_from_the_bump(self):
        m = pw.measure(self.repo.path, "refs/remotes/origin/main", self.mobile, "1.6.0",
                       now=NOW)
        # 1.7.1 n'est pas « atteinte » par 1.6.0 : la base reste introuvable,
        # l'écart court depuis l'introduction de 1.7.2
        self.assertEqual((m.state, m.commits), (pw.BEHIND, 1))
        self.assertAlmostEqual(m.age_s, 24 * DAY, delta=1)


class TestAssess(unittest.TestCase):
    def setUp(self):
        self.mobile = _component()
        self.late = pw.Measure("mobile", pw.BEHIND, main="1.7.2", published="1.7.1",
                               age_s=30 * DAY, commits=3, since="c" * 40)

    def test_late_component_is_signaled_with_gap_and_dated_project(self):
        plan = pw.assess("nexlink", self.mobile, self.late, max_age_days=7, open_lot=None,
                         signaled=None, projects=(pw.Dependent("nexlink-mobile", "Mobile",
                                                               "2027-01-15"),))
        self.assertEqual(plan.action, pw.CREATE)
        self.assertEqual(plan.unique_ref, "publication:nexlink:mobile:1.7.2")
        for text in ("1.7.2", "1.7.1", "30 j", "3 commits"):
            self.assertIn(text, plan.title)
        self.assertIn("nexlink-mobile (Mobile) : 2027-01-15", plan.body)

    def test_signaled_once_and_nothing_under_the_bound(self):
        again = pw.assess("nexlink", self.mobile, self.late, max_age_days=7,
                          open_lot={"id": 5}, signaled=None)
        self.assertEqual((again.action, again.lot), (pw.NONE, 5))
        closed = pw.assess("nexlink", self.mobile, self.late, max_age_days=7,
                           open_lot=None, signaled={"id": 5})
        self.assertEqual(closed.action, pw.NONE)
        young = pw.assess("nexlink", self.mobile, self.late, max_age_days=31,
                          open_lot=None, signaled=None)
        self.assertEqual(young.action, pw.NONE)

    def test_up_to_date_closes_an_open_signal_else_nothing(self):
        fresh = pw.Measure("mobile", pw.UP_TO_DATE, main="1.7.2", published="1.7.2")
        self.assertEqual(pw.assess("nexlink", self.mobile, fresh, max_age_days=7,
                                   open_lot=None, signaled=None).action, pw.NONE)
        plan = pw.assess("nexlink", self.mobile, fresh, max_age_days=7, open_lot={"id": 5},
                         signaled=None)
        self.assertEqual((plan.action, plan.lot), (pw.CLOSE, 5))

    def test_unmeasured_makes_no_gesture(self):
        blind = pw.Measure("mobile", pw.UNMEASURED, reason="commande en échec (1)")
        self.assertEqual(pw.assess("nexlink", self.mobile, blind, max_age_days=7,
                                   open_lot={"id": 5}, signaled=None).action, pw.NONE)


class TestDependents(unittest.TestCase):
    def test_declared_or_targeting_projects_dated_first(self):
        definitions = [{"id": "a", "title": "A"}, {"id": "b", "title": "B"},
                       {"id": "c", "title": "C"}, {"id": "d", "title": "D"}]
        statuses = {
            "a": {"state": "engaged", "versions": {"targeted": [{"product": "other"}]}},
            "b": {"state": "engaged", "delivery_milestone": "m",
                  "milestones": [{"id": "m", "forecast": {"precision": "day",
                                                          "value": "2027-01-20"}}],
                  "versions": {"targeted": [{"product": "mobile", "version": "1.7.2"}]}},
            "c": {"state": "delivered", "versions": {"targeted": [{"product": "mobile"}]}},
            "d": {"state": "proposed", "versions": {}},
        }
        mobile = _component()
        mobile = mechanics.Publishable(**{**mobile.__dict__, "projects": ("d",)})
        with mock.patch("ameesh.roadmap_projects.list_definitions", return_value=definitions), \
                mock.patch("ameesh.roadmap_project_lifecycle.read",
                           side_effect=lambda db, ident: statuses[ident]):
            found = pw.dependents(None, mobile)
        self.assertEqual(found, (pw.Dependent("b", "B", "2027-01-20"), pw.Dependent("d", "D")))


class TestPass(PgTestCase):
    def setUp(self):
        super().setUp()
        self.repo = _history(self.tmp)
        self.doc = mechanics.compile_document(_with(BLOCK))
        self.release = SimpleNamespace(name="nexlink", repo=self.repo.path, remote="origin")
        self.published = "1.7.1"
        proc = self.register("pilote-nxl", "claude")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.pilot = "pilote-nxl"
        for target, value in (
                ("ameesh.release_cutoff.fetch", None),
                ("ameesh.component_drift.pilot_of", None),
                ("ameesh.publication_watch.published_version", None)):
            patcher = mock.patch(target)
            started = patcher.start()
            self.addCleanup(patcher.stop)
            if target.endswith("pilot_of"):
                started.side_effect = lambda *a, **k: self.pilot
            if target.endswith("published_version"):
                started.side_effect = lambda *a, **k: self.published


    def _pass(self, now=NOW, **extra):
        return pw.run_project(None, self.db, self.release, self.doc, now=now, **extra)

    def _signals(self):
        return work.with_source(self.db, pw.source_for("nexlink", "mobile"), limit=0)

    def test_late_component_signaled_once_then_closed_when_published(self):
        (first,) = self._pass()
        self.assertEqual(first["action"], pw.CREATE)
        (lot,) = self._signals()
        self.assertEqual((lot["app"], lot["type"], lot["unique_ref"]),
                         ("nexlink", "bug", "publication:nexlink:mobile:1.7.2"))
        # passages suivants : aucun second signal, ni lot ni courrier
        (again,) = self._pass(now=NOW + 60)
        self.assertEqual((again["action"], again.get("lot")), (pw.NONE, int(lot["id"])))
        self.assertEqual(len(self._signals()), 1)
        # le tic saute un projet passé dans l'heure
        self.assertEqual(self._pass(now=NOW + 120, every_s=pw.TICK_EVERY_S), [])
        # publiée : le signal se ferme
        self.published = "1.7.2"
        (done,) = self._pass(now=NOW + 180)
        self.assertEqual(done["action"], pw.CLOSE)
        self.assertEqual(work.get(self.db, int(lot["id"]))["state"], "closed")
        # fermé, la même version n'est plus jamais signalée
        self.published = "1.7.1"
        (later,) = self._pass(now=NOW + 240)
        self.assertEqual(later["action"], pw.NONE)

    def test_signal_goes_to_the_pilot_with_one_mail(self):
        with mock.patch("ameesh.mail.send") as send:
            (first,) = self._pass()
            self._pass(now=NOW + 60)
        (lot,) = self._signals()
        self.assertEqual((first["pilot"], lot["assignee"]), ("pilote-nxl", "pilote-nxl"))
        key = "publication-gap:%d:pilote-nxl" % int(lot["id"])
        # chaque passage rejoue la même transmission, même corps, même clé :
        # `mail.send` la dédoublonne
        self.assertEqual({c.kwargs["idempotency_key"] for c in send.call_args_list}, {key})
        self.assertEqual(len({c.args[3] for c in send.call_args_list}), 1)
        self.assertEqual(send.call_args.args[2], "pilote-nxl")

    def test_missing_pilot_creates_nothing_and_signals_when_back(self):
        self.pilot = None
        (first,) = self._pass()
        self.assertEqual(first["action"], pw.WAIT_PILOT)
        self.assertEqual(self._signals(), [])
        self.pilot = "pilote-nxl"
        with mock.patch("ameesh.mail.send") as send:
            (later,) = self._pass(now=NOW + 60)
        self.assertEqual(later["action"], pw.CREATE)
        (lot,) = self._signals()
        self.assertEqual(lot["assignee"], "pilote-nxl")
        self.assertEqual(send.call_count, 1)

    def test_lost_mail_is_replayed_on_the_next_pass(self):
        with mock.patch("ameesh.mail.send", side_effect=RuntimeError("relais muet")):
            (first,) = self._pass()
        self.assertEqual(first["action"], "error")
        (lot,) = self._signals()
        with mock.patch("ameesh.mail.send") as send:
            (again,) = self._pass(now=NOW + 60)
        self.assertEqual(again["action"], pw.NONE)
        self.assertEqual(len(self._signals()), 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs["idempotency_key"],
                         "publication-gap:%d:pilote-nxl" % int(lot["id"]))

    def test_open_signal_without_assignee_is_handed_to_the_pilot(self):
        orphan = work.add(self.db, title="ancien signal", body="écart", type="bug",
                          source=pw.source_for("nexlink", "mobile"), app="nexlink",
                          actor=work.SYSTEM_SENDER)
        with mock.patch("ameesh.mail.send") as send:
            (row,) = self._pass()
        self.assertEqual((row["action"], row["lot"]), (pw.NONE, int(orphan["id"])))
        self.assertEqual(work.get(self.db, int(orphan["id"]))["assignee"], "pilote-nxl")
        self.assertEqual(send.call_count, 1)

    def test_up_to_date_component_does_nothing(self):
        self.published = "1.7.2"
        (row,) = self._pass()
        self.assertEqual(row["action"], pw.NONE)
        self.assertEqual(self._signals(), [])

    def test_plan_only_writes_nothing(self):
        (row,) = self._pass(apply_plan=False)
        self.assertEqual((row["action"], row["plan"]), (pw.CREATE, True))
        self.assertEqual(self._signals(), [])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11553 : le miroir rattrape les tickets ouverts dont tous les lots sont livrés.

Un ticket externe repris par `issue_ref` dont le corps contient un terme exclu
n'est plus refusé en bloc : étiquettes et état suivent, son texte reste intact.
Un ticket partagé par plusieurs lots n'est fermé qu'une fois tous ses lots
terminés, avec une seule livraison. La passe de rattrapage est bornée par le
quota d'écritures du passage et reste idempotente.
"""
from __future__ import annotations

import datetime as dt
import shutil
import unittest
from pathlib import Path
from unittest import mock

from ameesh import github_stage_comments as comments
from ameesh import plan_github, work

from .fake_github import FakeGh
from .support import PgTestCase

PUBLIC = "acme/web"
SETTINGS = {"projects": {"web": PUBLIC}, "host": "atelier",
            "exclude_terms": ["Globex"]}


def _ts(year, month, day):
    return dt.datetime(year, month, day, tzinfo=dt.timezone.utc).timestamp()


class TicketsLivresMiroirTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.gh = FakeGh()
        self.gh.repo(PUBLIC)["visibility"] = "public"
        self.settings = plan_github.parse_settings(SETTINGS)
        state = Path(self.db.cfg.state_dir)
        for name in ("github-stage-comments.json", "github-projection-refusals.json"):
            (state / name).unlink(missing_ok=True)
        shutil.rmtree(state / "release", ignore_errors=True)

    def project(self, **kw):
        kw.setdefault("settings", self.settings)
        return plan_github.project_lots(self.db, self.gh, "web", PUBLIC, **kw)

    def external(self, number, body="Merci", title="Demande externe"):
        self.gh.repo(PUBLIC)["issues"].append({
            "id": 9000 + number, "number": number, "title": title,
            "body": body, "labels": ["bug"], "state": "open", "state_reason": None})
        return self.gh.repo(PUBLIC)["issues"][-1]

    def comments(self, number):
        return self.gh.repo(PUBLIC)["comments"].get(str(number), [])

    def delivered(self, number):
        return [body for body in self.comments(number)
                if "Delivered in release" in body]

    def test_ticket_externe_avec_terme_exclu_est_rattrape(self):
        issue = self.external(50, body="Pour le client Globex, merci")
        before = (issue["title"], issue["body"])
        lot = work.add(self.db, title="Corriger", app="web", issue_ref=PUBLIC + "#50")
        work.close_merged(self.db, lot["id"], sha="a" * 40)
        completed = _ts(2026, 12, 14)
        receipts = {lot["id"]: [("2.31.2", "2026-12-14", completed)]}
        with mock.patch.object(comments, "release_receipts", return_value=receipts):
            report = self.project()
            self.assertEqual(report["refused"], [])
            self.assertEqual(report["durable_refusals"], [])
            self.assertEqual(report["counts"]["closed"], 1)
            self.assertEqual([row["event"] for row in report["comments"]],
                             ["delivered-2.31.2"])
            self.assertEqual((issue["state"], issue["state_reason"]),
                             ("closed", "completed"))
            self.assertIn("ameesh:merged", issue["labels"])
            self.assertNotIn("ameesh:intake", issue["labels"])
            self.assertIn("bug", issue["labels"])
            self.assertEqual((issue["title"], issue["body"]), before)
            self.assertEqual(len(self.delivered(50)), 1)
            self.assertIn("Delivered in release 2.31.2 on 2026-12-14.",
                          self.delivered(50)[0])
            # le rattrapage est idempotent : la passe suivante n'écrit rien
            self.gh.reset_calls()
            again = self.project()
            self.assertEqual(again["comments"], [])
            self.assertEqual(self.gh.writes(), [])
            self.assertEqual(len(self.delivered(50)), 1)

    def test_ticket_partage_attend_tous_ses_lots_et_une_seule_livraison(self):
        issue = self.external(60, body="Pour Globex", title="Demande partagée")
        first = work.add(self.db, title="Premier", app="web", issue_ref=PUBLIC + "#60")
        second = work.add(self.db, title="Second", app="web", issue_ref=PUBLIC + "#60")
        work.close_merged(self.db, first["id"], sha="b" * 40)
        work.close_merged(self.db, second["id"], sha="c" * 40)
        receipts = {
            first["id"]: [("2.13.15", "2026-12-10", _ts(2026, 12, 10))],
            second["id"]: [("2.21.0", "2026-12-12", _ts(2026, 12, 12))],
        }
        with mock.patch.object(comments, "release_receipts", return_value=receipts):
            report = self.project()
            actions = {row["work_item"]: row["action"] for row in report["issues"]}
            self.assertEqual(actions[second["id"]], "close")
            self.assertEqual(actions[first["id"]], "unchanged")
            self.assertEqual((issue["state"], issue["state_reason"]),
                             ("closed", "completed"))
            self.assertIn("ameesh:merged", issue["labels"])
            delivered = self.delivered(60)
            self.assertEqual(len(delivered), 1)
            self.assertIn("Delivered in release 2.21.0 on 2026-12-12.", delivered[0])
            self.assertEqual(len(self.comments(60)), 1)
            self.gh.reset_calls()
            self.assertEqual(self.project()["comments"], [])
            self.assertEqual(self.gh.writes(), [])

    def test_ticket_partage_reste_ouvert_tant_qu_un_lot_n_est_pas_livre(self):
        issue = self.external(61, body="Pour Globex")
        done = work.add(self.db, title="Livré", app="web", issue_ref=PUBLIC + "#61")
        work.close_merged(self.db, done["id"], sha="d" * 40)
        later = work.add(self.db, title="Encore ouvert", app="web",
                         issue_ref=PUBLIC + "#61")
        receipts = {done["id"]: [("2.13.15", "2026-12-10", _ts(2026, 12, 10))]}
        with mock.patch.object(comments, "release_receipts", return_value=receipts):
            report = self.project()
            self.assertEqual(issue["state"], "open")
            self.assertNotIn("ameesh:merged", issue["labels"])
            self.assertEqual(self.delivered(61), [])
            self.assertFalse(any(row["event"].startswith("delivered-")
                                 for row in report["comments"]))
            # le second lot livré ferme le ticket, une seule livraison, la sienne
            work.close_merged(self.db, later["id"], sha="e" * 40)
            receipts[later["id"]] = [("2.23.0", "2026-12-14", _ts(2026, 12, 14))]
            report = self.project()
            self.assertEqual((issue["state"], issue["state_reason"]),
                             ("closed", "completed"))
            self.assertIn("ameesh:merged", issue["labels"])
            delivered = self.delivered(61)
            self.assertEqual(len(delivered), 1)
            self.assertIn("Delivered in release 2.23.0 on 2026-12-14.", delivered[0])
            self.gh.reset_calls()
            self.assertEqual(self.project()["comments"], [])
            self.assertEqual(self.gh.writes(), [])

    def test_rattrapage_borne_par_le_quota_et_idempotent(self):
        tickets = []
        receipts = {}
        for offset, number in enumerate((70, 71, 72)):
            issue = self.external(number, body="Pour Globex")
            lot = work.add(self.db, title="Lot %d" % number, app="web",
                           issue_ref=PUBLIC + "#%d" % number)
            work.close_merged(self.db, lot["id"], sha="%040x" % (number + 1))
            receipts[lot["id"]] = [("2.31.2", "2026-12-14",
                                    _ts(2026, 12, 14) + offset)]
            tickets.append((number, issue))

        def bounded_writes(db, gh, reads=None):
            return plan_github._Writes(
                gh, writes_per_pass=2, writes_per_hour=100,
                write_interval=0.0, comments_per_pass=20, comments_per_hour=100,
                comment_interval=0.0)

        with mock.patch.object(comments, "release_receipts", return_value=receipts), \
                mock.patch.object(plan_github, "_writes_for", side_effect=bounded_writes):
            for _ in range(6):
                self.project()
        for number, issue in tickets:
            self.assertEqual((issue["state"], issue["state_reason"]),
                             ("closed", "completed"))
            self.assertIn("ameesh:merged", issue["labels"])
            self.assertEqual(len(self.delivered(number)), 1)
        self.gh.reset_calls()
        with mock.patch.object(comments, "release_receipts", return_value=receipts), \
                mock.patch.object(plan_github, "_writes_for", side_effect=bounded_writes):
            report = self.project()
            self.assertEqual(report["comments"], [])
            self.assertEqual(self.gh.writes(), [])


if __name__ == "__main__":
    unittest.main()

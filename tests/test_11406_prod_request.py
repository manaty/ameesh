# SPDX-License-Identifier: AGPL-3.0-only
"""#11406 : la demande de prod quotidienne, horloge simulée.

Une demande à l'heure dite, aucune en double, remplacement d'une demande
dépassée, rattrapage d'un hôte éteint, chacun des trois motifs d'absence ;
un projet sans réglage ne change rien."""
from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from ameesh import prod_request as pr
from ameesh.mechanics import ProdRequest

SETTING = ProdRequest(time="17:00", timezone="Asia/Manila")
A = pr.Candidate("11fw", "a" * 40, key=(11, "fw"))
B = pr.Candidate("11fx", "b" * 40, key=(11, "fx"))


def manila(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Manila")).timestamp()


class TestSlot(unittest.TestCase):
    def test_slot_is_the_latest_due_local_time(self):
        self.assertEqual(pr.slot(SETTING, manila(29, 17)), (manila(29, 17), "2026-12-29"))
        self.assertEqual(pr.slot(SETTING, manila(29, 23)), (manila(29, 17), "2026-12-29"))
        # avant l'heure : le créneau de la veille, jamais une demande en avance
        self.assertEqual(pr.slot(SETTING, manila(30, 16, 59)), (manila(29, 17), "2026-12-29"))


class TestDecide(unittest.TestCase):
    def test_project_without_setting_changes_nothing(self):
        self.assertEqual(pr.decide(None, manila(29, 17), (), pr.Facts(candidates=(A,))).action,
                         "off")

    def test_one_request_at_due_time_and_no_duplicate(self):
        plan = pr.decide(SETTING, manila(29, 17), (), pr.Facts(candidates=(A,)))
        self.assertEqual((plan.action, plan.day, plan.candidate, plan.supersedes),
                         ("ask", "2026-12-29", A, ()))
        self.assertEqual(plan.line("nexlink"), "nexlink 2026-12-29 : demande de prod 11fw")
        # second passage le même jour : rien
        again = pr.decide(SETTING, manila(29, 18), ("2026-12-29",), pr.Facts(candidates=(A,)))
        self.assertEqual(again.action, "done")
        # le lendemain, la demande encore ouverte pour la même version : rien de nouveau
        next_day = pr.decide(SETTING, manila(30, 17), ("2026-12-29",), pr.Facts(
            candidates=(A,), pending=({"id": 7, "sha": A.sha, "version": "11fw"},)))
        self.assertEqual((next_day.action, next_day.reason), ("skip", pr.NOTHING_NEW))
        self.assertIn("#7", next_day.detail)

    def test_newer_attested_version_supersedes_the_open_request(self):
        plan = pr.decide(SETTING, manila(30, 17), ("2026-12-29",), pr.Facts(
            candidates=(A, B), pending=({"id": 7, "sha": A.sha, "version": "11fw"},)))
        self.assertEqual((plan.action, plan.candidate, plan.supersedes), ("ask", B, (7,)))
        self.assertEqual(plan.line("nexlink"),
                         "nexlink 2026-12-30 : demande de prod 11fx, remplace #7")

    def test_host_off_at_due_time_catches_up_at_first_pass(self):
        # hôte éteint le 29 à 17:00, rallumé le 30 à 09:00 (avant l'heure)
        plan = pr.decide(SETTING, manila(30, 9), ("2026-12-28",), pr.Facts(candidates=(A,)))
        self.assertEqual((plan.action, plan.day), ("ask", "2026-12-29"))
        # avant l'heure du premier jour réglé, la veille fermée : rien
        self.assertEqual(pr.decide(SETTING, manila(30, 9), ("2026-12-29",),
                                   pr.Facts(candidates=(A,))).action, "done")

    def test_each_absence_reason_is_one_line(self):
        cases = (
            (pr.Facts(), pr.NOTHING_NEW),
            (pr.Facts(candidates=(A,), incident="lot #9 : api 5xx"), pr.INCIDENT),
            (pr.Facts(candidates=(A, B), negative={"11fx": "e2e web rouge"}), pr.NEGATIVE),
        )
        for facts, reason in cases:
            with self.subTest(reason=reason):
                plan = pr.decide(SETTING, manila(29, 17), (), facts)
                self.assertEqual((plan.action, plan.reason), ("skip", reason))
                self.assertTrue(plan.line("nexlink").startswith(
                    "nexlink 2026-12-29 : pas de demande de prod, %s" % reason))


if __name__ == "__main__":
    unittest.main()


from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

from ameesh import prod_go  # noqa: E402

RELEASE = SimpleNamespace(name="nexlink", report="orchestrateur", staging_handoff="bureau",
                          remote="origin", repo="/nonexistent", model="nexlink")
ROLLBACK = "rollback=nexlink-api:nexlink-api-00398-tuy,nexlink-web:nexlink-web-00186-j2k"


class Doc:
    def __init__(self, setting=SETTING):
        self.setting = setting

    def prod_request(self, project):
        return self.setting

    def production_branch(self, project):
        return "main"


class TestPass(unittest.TestCase):
    """La passe réelle, ses lectures et écritures remplacées."""

    def setUp(self):
        self.recorded, self.asked, self.withdrawn, self.mails, self.notes = [], [], [], [], []
        self.pending = ()
        self.closed = ()
        self.rollback = ROLLBACK
        self.previous = None
        patches = [
            mock.patch.object(pr, "closed_days", lambda db, p, day: self.closed),
            mock.patch.object(pr, "pending_requests", lambda db, p, now: self.pending),
            mock.patch.object(pr, "open_incident", lambda db, p: None),
            mock.patch.object(pr, "candidates", lambda *a: (A, B)),
            mock.patch.object(pr, "negative_tests", lambda *a: {}),
            mock.patch.object(pr, "go_lot", lambda *a: 42),
            mock.patch.object(pr, "served_revisions", lambda db, lot: self.rollback),
            mock.patch.object(pr, "change_lines", lambda *a: (["- Merge #1 « x »"], 3)),
            mock.patch.object(pr, "migration_lines", lambda *a: []),
            mock.patch.object(pr, "record", lambda db, p, plan, **d: self.recorded.append(
                (plan.line(p), d))),
            mock.patch("ameesh.work.existing_by_unique_ref", lambda db, ref: self.previous),
            mock.patch("ameesh.work.events_noted", lambda db, lot, prefix: [
                {"note": n} for n in self.notes if n.startswith(prefix)]),
            mock.patch("ameesh.work.note", lambda db, lot, text, **k: self.notes.append(text)),
            mock.patch("ameesh.mail.send", lambda db, s, r, body, **k: self.mails.append(
                (r, body))),
            mock.patch("ameesh.decisions.ask", self.fake_ask),
            mock.patch("ameesh.decisions.withdraw", lambda cfg, db, i, **k: self.withdrawn.append(
                (i, k["requester"]))),
            mock.patch("ameesh.prod_go.max_hours", lambda cfg: 24),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def fake_ask(self, cfg, db, **kwargs):
        self.asked.append(kwargs)
        return {"id": 900 + len(self.asked)}

    def run_pass(self, now=None, **kwargs):
        return pr.run_project(None, None, RELEASE, kwargs.pop("doc", Doc()),
                              now=now or manila(29, 17, 1), provider=object(), **kwargs)

    def test_project_without_setting_writes_nothing(self):
        self.assertEqual(self.run_pass(doc=Doc(None))["action"], "off")
        self.assertEqual((self.recorded, self.asked, self.mails), ([], [], []))

    def test_request_is_a_valid_prod_go_on_the_go_lot(self):
        result = self.run_pass()
        self.assertEqual((result["action"], result["lot"], result["decision"]), ("ask", 42, 901))
        ask = self.asked[0]
        self.assertEqual((ask["lot"], ask["requester"], ask["needs_signature"]),
                         ("42", "orchestrateur", True))
        options = [{"key": o.split("=", 1)[0]} for o in ask["options"]]
        with mock.patch("ameesh.prod_go.max_hours", lambda cfg: 24):
            rule = prod_go.validate_request(None, ask["question"], options, "nexlink",
                                            now=manila(29, 17, 1))
        self.assertEqual((rule["sha"], rule["version"]), (B.sha, "release-11fx"))
        self.assertIn(ROLLBACK, ask["question"])
        self.assertEqual(self.recorded[0][0], "nexlink 2026-12-29 : demande de prod 11fx")

    def test_newer_version_withdraws_own_request_and_asks_the_other_requester(self):
        self.pending = ({"id": 7, "sha": A.sha, "version": "11fw", "requester": "orchestrateur"},
                        {"id": 8, "sha": "c" * 40, "version": "11fv", "requester": "pilote"})
        self.run_pass()
        self.assertEqual(self.withdrawn, [(7, "orchestrateur")])
        self.assertEqual([r for r, _ in self.mails], ["pilote"])
        self.assertIn("Remplace la demande #7, #8", self.asked[0]["question"])

    def test_unknown_rollback_is_asked_once_to_the_bureau_never_assumed(self):
        self.rollback = None
        for _ in range(2):
            self.assertEqual(self.run_pass()["action"], "wait-rollback")
        self.assertEqual([r for r, _ in self.mails], ["bureau"])
        self.assertEqual((self.asked, self.recorded), ([], []))
        self.rollback = ROLLBACK
        self.assertEqual(self.run_pass()["action"], "ask")

    def test_closed_day_and_answered_version_deposit_nothing(self):
        self.closed = ("2026-12-29",)
        self.assertEqual(self.run_pass()["action"], "done")
        self.closed = ()
        self.previous = {"id": 11405, "state": "intake"}
        with mock.patch.object(pr, "asked_on", lambda *a: (271483, "answered")):
            result = self.run_pass()
        self.assertEqual(result["action"], "skip")
        self.assertIn("#271483 answered", result["line"])
        self.assertEqual(self.asked, [])

    def test_plan_mode_writes_nothing(self):
        result = self.run_pass(apply=False)
        self.assertEqual((result["action"], result["plan"]), ("ask", True))
        self.assertEqual((self.recorded, self.asked, self.mails, self.notes), ([], [], [], []))

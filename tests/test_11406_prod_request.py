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

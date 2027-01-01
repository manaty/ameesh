"""#11699 : un hold qui attend le retour d'un hôte à l'arrêt normal.

Les lots de ménage propres à un hôte ne se traitent que depuis lui. Quand
cet hôte est `idle-drained` (arrêt normal du burst) ou `returning` prises
fermées, un hold qui le nomme exactement (nom du registre, pas d'alias) est
une fenêtre datée, hors `slow_waits` et hors `--check` ; l'échéance est le
réveil armé du lot, sinon le retour de l'hôte.
"""
from __future__ import annotations

import unittest

from ameesh import debit, work

from .test_3292_debit import H, T, event, item

HOST = "ameesh-agents-1"


def closed(mode="draining", release_state="idle-drained"):
    return {HOST: {"host": HOST, "mode": mode, "since_ts": T - 20 * H,
                   "age_s": 20 * H, "reason": "host gate closed (%s)" % mode,
                   "release_state": release_state}}


def pilot_hold(note, since=T - 5 * H):
    return {1: {"pilote": {"by": "pilote", "since": since, "note": note,
                           "pilot": True}}}


class DrainedHostHoldTest(unittest.TestCase):
    def report(self, **extra):
        values = dict(
            items=[item(1, assignee="dev5")], milestones=[], events=[],
            agents=[{"name": "dev5", "host": "ameesh-agents-2",
                     "status": "idle", "harness": "deepseek"}],
            now=T, hours=6, wait_s=2 * H, host_closed_since=closed())
        values.update(extra)
        return debit.build(**values)

    def slow(self, report):
        return [row for row in report["slow_waits"] if row["lot"] == 1]

    def windows(self, report):
        return [row for row in report["window_waits"] if row["lot"] == 1]

    def test_hold_naming_an_idle_drained_host_is_a_window(self):
        report = self.report(holds=pilot_hold(
            "hold: %s idle-drained, ménage propre à l'hôte" % HOST))
        self.assertEqual(self.slow(report), [])
        (row,) = self.windows(report)
        self.assertEqual(row["kind"], "hold_host_drained")
        self.assertEqual(row["who"], HOST)
        self.assertEqual(row["host_wait"]["mode"], "idle-drained")
        self.assertIsNone(row["due_ts"])
        self.assertEqual(row["due"], "le retour de %s" % HOST)
        self.assertIn("attendre le retour de l'hôte %s" % HOST, row["gesture"])
        self.assertEqual(report["totals"]["slow_waits"], 0)

    def test_armed_wake_is_the_due_date(self):
        report = self.report(
            holds=pilot_hold("hold: %s idle-drained [réveil programmé]" % HOST),
            events=[event(1, 1, T - 5 * H,
                          "wake: reprise (due 2026-10-24 09:20 UTC)",
                          actor="pilote", state="build")])
        (row,) = self.windows(report)
        self.assertEqual(row["due_ts"], T + 6 * H)
        self.assertEqual(row["due"], "2026-10-24T09:20:00Z")
        self.assertEqual(self.slow(report), [])

    def test_returning_with_claims_closed_is_a_window(self):
        report = self.report(
            host_closed_since=closed(mode="returning", release_state="busy"),
            holds=pilot_hold("hold: attend %s" % HOST))
        (row,) = self.windows(report)
        self.assertEqual(row["host_wait"]["mode"], "returning")

    def test_alias_is_not_guessed(self):
        report = self.report(holds=pilot_hold("hold: AG1 idle-drained"))
        self.assertEqual(self.windows(report), [])
        self.assertEqual(len(self.slow(report)), 1)

    def test_longer_host_name_does_not_match(self):
        report = self.report(holds=pilot_hold(
            "hold: attend %s-bis" % HOST))
        self.assertEqual(self.windows(report), [])

    def test_draining_in_progress_keeps_the_ordinary_wait(self):
        report = self.report(
            host_closed_since=closed(release_state="draining"),
            holds=pilot_hold("hold: attend %s" % HOST))
        self.assertEqual(self.windows(report), [])
        self.assertEqual(len(self.slow(report)), 1)

    def test_returned_host_gives_the_wait_back(self):
        report = self.report(host_closed_since={},
                             holds=pilot_hold("hold: attend %s" % HOST))
        self.assertEqual(self.windows(report), [])
        (row,) = self.slow(report)
        self.assertEqual(row["kind"], "hold")

    def test_sorted_after_dated_windows(self):
        report = self.report(
            items=[item(1, assignee="dev5"), item(2, assignee="dev5")],
            holds={1: pilot_hold("hold: attend %s" % HOST)[1],
                   2: {"dev5": {"by": "dev5", "since": T - 1 * H,
                                "note": "hold: reprise", "pilot": False}}},
            events=[event(2, 1, T - 1 * H,
                          "wake: reprise (due 2026-10-24 05:20 UTC)",
                          actor="dev5", state="build")])
        kinds = [row["kind"] for row in report["window_waits"]]
        self.assertEqual(kinds[-1], "hold_host_drained")
        text = debit.format_text(report)
        self.assertIn("échéance le retour de %s" % HOST, text)


class ReleaseStateTest(unittest.TestCase):
    def test_release_state_is_joined_from_the_listing(self):
        listing = [{"host": HOST, "mode": "draining", "requested_ts": T - H,
                    "release_state": "idle-drained"},
                   {"host": "h2", "mode": "lost", "requested_ts": T - H}]
        out = debit._with_release_state(
            work.closed_hosts_since(None, now=T, listing=listing), listing)
        self.assertEqual(out[HOST]["release_state"], "idle-drained")
        self.assertIsNone(out["h2"]["release_state"])


if __name__ == "__main__":
    unittest.main()

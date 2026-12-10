# SPDX-License-Identifier: AGPL-3.0-only
"""#10167 — `debit --check` : une ligne par lot, et le réveil daté de l'assigné.

Constat (auditeur, 10/12) : #6625 et #10137 sortaient deux fois dans les
attentes lentes (un hold par détenteur, #3219, mais un `add_wait` par hold) ;
#10124, tenu par son assigné avec `hold: … --wake-at` au 12/12, comptait comme
attente de plus de 2 h alors que seule la fenêtre d'un pilote était reconnue
(#4235). Une ligne par lot ; le hold de l'assigné couvert par son propre
réveil futur, dans une borne de durée, est rangé parmi les fenêtres datées.
"""
from __future__ import annotations

import unittest

from ameesh import debit, planned_waits, work
from tests.test_9888_hold_assigne import H, T, check, event, item, run

D = 24 * H


def wake_note(text, due_ts):
    """La note écrite par `work note --wake-at` (`work._wake_moment`)."""
    return "%s [réveil programmé: %s]" % (text, work._wake_moment(due_ts))


class DeuxDetenteursTest(unittest.TestCase):
    def test_deux_holds_sur_un_lot_donnent_une_ligne(self):
        report = run(
            items=[item(6625, assignee="claude2")],
            events=[event(6625, 1, T - 5 * H, "hold: rejeu à construire",
                          actor="claude2"),
                    event(6625, 2, T - 3 * H, "hold: attend le rejeu",
                          actor="mty-nxl-rel-01")])
        self.assertEqual(len(report["holds"]), 2)
        rows = [row for row in report["slow_waits"] if row["lot"] == 6625]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["who"], "claude2")     # la plus ancienne
        self.assertEqual([other["who"] for other in rows[0]["other_holds"]],
                         ["mty-nxl-rel-01"])
        self.assertEqual(report["totals"]["slow_waits"], 1)
        self.assertIn("hold aussi de mty-nxl-rel-01", debit.format_text(report))
        self.assertEqual(check(report), 2)


class ReveilDeLAssigneTest(unittest.TestCase):
    def test_hold_couvert_par_son_reveil_a_trois_jours_est_hors_attentes(self):
        due = T + 3 * D
        report = run(
            items=[item(10124, assignee="auditeur")],
            events=[event(10124, 1, T - 8 * H,
                          wake_note("hold: relevé du 12/12 à reprendre", due),
                          actor="auditeur")])
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report["window_waits"]],
                         [(10124, "hold_wake")])
        self.assertEqual(report["window_waits"][0]["due_ts"], due)
        self.assertIn("relevé du 12/12", report["window_waits"][0]["gesture"])
        self.assertEqual(check(report), 0)

    def test_reveil_echu_rend_le_hold_aux_attentes(self):
        due = T - 1 * H
        report = run(
            items=[item(10124, assignee="auditeur")],
            events=[event(10124, 1, T - 8 * H,
                          wake_note("hold: relevé à reprendre", due),
                          actor="auditeur")])
        self.assertEqual(report["window_waits"], [])
        self.assertIn("hold", [row["kind"] for row in report["slow_waits"]])
        self.assertEqual(check(report), 2)

    def test_reveil_au_dela_de_la_borne_ne_couvre_pas(self):
        report = run(
            items=[item(10124, assignee="auditeur")],
            events=[event(10124, 1, T - 8 * H,
                          wake_note("hold: on verra", T + 30 * D),
                          actor="auditeur")])
        self.assertEqual(report["window_waits"], [])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])

    def test_reveil_d_un_autre_auteur_ne_couvre_pas_le_hold(self):
        report = run(
            items=[item(10124, assignee="auditeur")],
            events=[event(10124, 1, T - 8 * H, "hold: relevé à reprendre",
                          actor="auditeur"),
                    event(10124, 2, T - 7 * H,
                          "wake: relance (due %s)" % work._wake_moment(T + D),
                          actor="mesh-design")])
        self.assertEqual(report["window_waits"], [])
        self.assertEqual([row["kind"] for row in report["slow_waits"]], ["hold"])

    def test_le_reveil_de_l_assigne_ne_couvre_pas_le_hold_d_un_autre(self):
        report = run(
            items=[item(10124, assignee="auditeur")],
            events=[event(10124, 1, T - 8 * H,
                          wake_note("hold: relevé à reprendre", T + D),
                          actor="auditeur"),
                    event(10124, 2, T - 6 * H, "hold: attend le relevé",
                          actor="claude2")])
        self.assertEqual([row["kind"] for row in report["window_waits"]],
                         ["hold_wake"])
        self.assertEqual([(row["lot"], row["who"])
                          for row in report["slow_waits"]],
                         [(10124, "claude2")])


class SelfWakeWindowTest(unittest.TestCase):
    def test_reveil_pose_avant_le_hold_ne_le_date_pas(self):
        hold = {"by": "a", "since": T, "note": "hold: x"}
        wake = {"by": "a", "since": T - H, "due_ts": T + D}
        self.assertIsNone(planned_waits.self_wake_window(hold, wake=wake, now=T))
        wake["since"] = T
        self.assertEqual(
            planned_waits.self_wake_window(hold, wake=wake, now=T)["motif"], "x")


if __name__ == "__main__":
    unittest.main()

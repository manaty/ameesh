# SPDX-License-Identifier: AGPL-3.0-only
"""#10602 — un hold de pilote ou un réveil programmé suspend les deux pas
d'avant le départ (`signal_assigned`, `intake_started`).

Constat du 15/12 à 11:00Z : les alertes SLO de niveau 3 (#257313–#257321) sur
les lots nexlink #10530–#10538 partaient en `signal_assigned` dès que le
réveil programmé de 11:00Z était échu, alors que ces lots étaient sous hold
de l'orchestrateur depuis la veille et qu'aucun porteur n'avait encore pu les
prendre. Pendant le hold ou jusqu'au réveil, ces deux étapes ne courent pas ;
elles repartent de la levée ou de l'échéance du réveil, filtrées par la
mesure déjà acquise (attribution ou début). Un hold sans mouvement reste
signalé par le débit au pilote (§4), pas au bureau/auditeur avec consigne de
réassigner.
"""
from __future__ import annotations

import time
import unittest

from ameesh import progress, slo, work

from .test_3498_hold_externe import event as debit_event
from .test_3498_hold_externe import item as debit_item
from .test_3498_hold_externe import run as debit_run
from .test_789_slo_alerts import HEURE as SLO_HEURE
from .test_789_slo_alerts import _Base

T0 = 1_700_000_000.0


def _utc(ts):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def _item(**extra):
    item = {"state": "intake", "assignee": "", "created_ts": T0,
            "updated_ts": T0}
    item.update(extra)
    return item


def _ev(state, at, note="", actor="chef"):
    return {"state": state, "created_ts": at, "note": note, "actor": actor}


def _jalons(item, events):
    return progress._work_item_milestones(item, events, [])


def _steps(rows, *names):
    return [r for r in rows if r["step"] in names]


def _row(rows, key):
    got = [r for r in rows if r["step"] == key]
    assert len(got) == 1, "%s absent de %r" % (key, rows)
    return got[0]


class HoldWakeUnitTest(unittest.TestCase):
    """Lot intake non assigné, hold vivant + réveil futur : rien ne court."""

    def _hold_note(self, due):
        return ("hold: (pilote) attente du paquet : relire les tickets "
                "[réveil programmé: %s]" % _utc(due))

    def test_hold_vivant_et_reveil_futur_suspend_les_deux_pas(self):
        due = T0 + 4 * 3600
        for label, item_extra, events in (
                ("note", {},
                 [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, self._hold_note(due),
                      actor="human:pilote")]),
                ("colonne", {"wake_ts": due},
                 [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, "hold: (pilote) attente du paquet",
                      actor="human:pilote")]),
                ("les deux", {"wake_ts": due},
                 [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, self._hold_note(due),
                      actor="human:pilote")])):
            with self.subTest(label=label):
                item = _item(**item_extra)
                rows = slo.lot_steps(item, _jalons(item, events), events,
                                     now=T0 + 600)
                self.assertEqual(
                    _steps(rows, "signal_assigned", "intake_started"), [])
                self.assertEqual(slo.breaches(rows), [])

    def test_hold_humain_vivant_sans_reveil_puis_leve(self):
        release = T0 + 1800
        events = [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, "hold: attente du pilote",
                      actor="human:pilote")]
        item = _item()
        rows = slo.lot_steps(item, _jalons(item, events), events,
                             now=T0 + 4 * 3600)
        self.assertEqual(
            _steps(rows, "signal_assigned", "intake_started"), [])
        events.append(_ev("intake", release, "unhold: fin",
                          actor="human:pilote"))
        rows = slo.lot_steps(item, _jalons(item, events), events,
                             now=release + 300)
        for key in ("signal_assigned", "intake_started"):
            row = _row(rows, key)
            self.assertEqual((row["started_ts"], row["elapsed_s"]), (release, 300))
            self.assertEqual(row["level"], 0)
        self.assertEqual(slo.breaches(rows), [])

    def test_fenetre_observation_due_future_puis_echue(self):
        due = T0 + 3580  # _utc() écrit à la minute : T0+3600 tombe à :13:20
        events = [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60,
                      "hold: fenêtre : relire les sondes (due %s)" % _utc(due),
                      actor="human:pilote")]
        item = _item()
        before = slo.lot_steps(item, _jalons(item, events), events,
                               now=T0 + 1800)
        self.assertEqual(
            _steps(before, "signal_assigned", "intake_started"), [])
        after = slo.lot_steps(item, _jalons(item, events), events,
                              now=due + 30)
        for key in ("signal_assigned", "intake_started"):
            row = _row(after, key)
            self.assertEqual((row["started_ts"], row["elapsed_s"], row["level"]),
                             (due, 30, 0))
        self.assertEqual(slo.breaches(after), [])

    def test_reveil_echu_fait_repartir_les_deux_pas(self):
        due = T0 + 3600
        events = [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, self._hold_note(due),
                      actor="human:pilote")]
        for offset, expected in ((30, 0), (3660, 1), (10860, 3)):
            with self.subTest(offset=offset):
                item = _item(wake_ts=due)
                rows = slo.lot_steps(item, _jalons(item, events), events,
                                     now=due + offset)
                for key in ("signal_assigned", "intake_started"):
                    row = _row(rows, key)
                    self.assertEqual(row["started_ts"], due)
                    self.assertEqual(row["elapsed_s"], offset)
                    self.assertEqual(row["level"], expected)
                if offset == 30:
                    self.assertEqual(slo.breaches(rows), [])

    def test_hold_leve_repart_de_la_levee_meme_avec_un_reveil_futur_au_journal(self):
        due = T0 + 4 * 3600
        release = T0 + 1800
        events = [_ev("intake", T0, "created"),
                  _ev("intake", T0 + 60, self._hold_note(due),
                      actor="human:pilote"),
                  _ev("intake", release, "unhold: attente finie",
                      actor="human:pilote")]
        for kw in ({"hold_releases": [release]}, {}):
            with self.subTest(kw=kw):
                item = _item(wake_ts=due)
                rows = slo.lot_steps(item, _jalons(item, events), events,
                                     now=release + 300, **kw)
                for key in ("signal_assigned", "intake_started"):
                    row = _row(rows, key)
                    self.assertEqual(row["started_ts"], release)
                    self.assertEqual(row["elapsed_s"], 300)
                    self.assertEqual(row["level"], 0)
                self.assertEqual(slo.breaches(rows), [])

    def test_une_mesure_acquise_n_est_pas_reecrite_par_un_reveil_echu(self):
        due = T0 + 3600
        assigned = T0 + 600
        stats = T0 + 1200
        events = [_ev("intake", T0, "created"),
                  _ev("intake", assigned,
                      "assigned to executant (before: nobody)"),
                  _ev("build", stats),
                  _ev("intake", T0 + 60, self._hold_note(due),
                      actor="human:pilote")]
        item = _item(state="build", assignee="executant", wake_ts=due,
                     updated_ts=stats)
        rows = slo.lot_steps(item, _jalons(item, events), events,
                             now=due + 30
                             + 3 * 3600, hold_releases=[due])
        signal = _row(rows, "signal_assigned")
        self.assertEqual(signal["started_ts"], T0)
        self.assertEqual(signal["done_ts"], assigned)
        self.assertEqual(signal["elapsed_s"], 600)
        intake = _row(rows, "intake_started")
        self.assertEqual(intake["started_ts"], assigned)
        self.assertEqual(intake["done_ts"], stats)
        self.assertEqual(intake["elapsed_s"], 600)

    def test_rejeu_10530_sans_alerte_au_reveil(self):
        creation = 1797269400.0     # 2026-12-14 17:30:00 UTC
        held = 1797279660.0         # 2026-12-14 20:21:00 UTC
        due = 1797332400.0          # 2026-12-15 11:00:00 UTC
        events = [
            _ev("intake", creation, "created"),
            _ev("intake", held,
                "hold: fenêtre : attente du paquet orchestrateur "
                "[réveil programmé: 2026-12-15 11:00 UTC]",
                actor="human:orchestrateur"),
        ]
        item = _item(created_ts=creation, updated_ts=creation, wake_ts=due)
        rows = slo.lot_steps(item, _jalons(item, events), events,
                             now=due + 30, hold_releases=[due])
        for key in ("signal_assigned", "intake_started"):
            row = _row(rows, key)
            self.assertEqual(row["started_ts"], due)
            self.assertEqual(row["elapsed_s"], 30)
            self.assertEqual(row["level"], 0)
        self.assertEqual(slo.breaches(rows), [])


class DebitHoldPersisteTest(unittest.TestCase):
    """§4 : un hold sans mouvement > 2 h reste signalé au pilote, sans
    consigne de réassigner le lot."""

    def test_hold_de_3h_reste_dans_les_attentes_et_ne_demande_pas_de_reassigner(self):
        report = debit_run(
            items=[debit_item(10530)],
            events=[debit_event(10530, 1, T0 - 3 * SLO_HEURE,
                                "hold: (orchestrateur) attente du paquet",
                                actor="human:orchestrateur", state="intake")],
            now=T0)
        holds = [row for row in report["slow_waits"] if row["kind"] == "hold"]
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0]["level"], 2)
        self.assertIn("relancer le détenteur", holds[0]["gesture"])
        self.assertNotIn("réassign", holds[0]["gesture"].lower())

    def test_hold_long_ne_suspend_pas_le_signal_du_debit(self):
        report = debit_run(
            items=[debit_item(10530)],
            events=[debit_event(10530, 1, T0 - 3 * SLO_HEURE,
                                "hold: fenêtre : sondes [réveil programmé: "
                                + _utc(T0 + 4 * 3600) + "]",
                                actor="human:orchestrateur", state="intake")],
            now=T0)
        self.assertIn(10530, [row["lot"] for row in report["window_waits"]])


class SloHoldWakeAlertTest(_Base):
    """Bout en bout : alerte de dépassement éteinte sous hold + réveil."""

    def _new_unassigned_lot(self):
        return work.add(self.db, title="lot #10602 non assigné", actor="test")

    def _age(self, lot, seconds):
        self.db.execute(
            "UPDATE work_items SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (float(seconds), lot["id"]))

    def _slo_for(self, lot):
        return [a for a in self.slo() if a["lot"] == lot["id"]]

    def test_hold_et_reveil_futur_puis_levee(self):
        lot = self._new_unassigned_lot()
        self._age(lot, 10 * SLO_HEURE)
        due = time.time() + SLO_HEURE
        work.note(self.db, lot["id"],
                  "hold: (pilote) attente du paquet orchestrateur",
                  actor="human:pilote", wake_ts=due)
        self.now = time.time()
        self.assertEqual(self._slo_for(lot), [])

        lifted = time.time()
        work.note(self.db, lot["id"], "unhold: reprise",
                  actor="human:pilote")
        self.now = lifted + 300
        self.assertEqual(self._slo_for(lot), [])
        self.now = lifted + 3660
        alerts = self._slo_for(lot)
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["step"], alerts[0]["level"]),
                         ("signal_assigned", 1))
        self.assertEqual(
            [item["step"] for item in alerts[0].get("also_steps") or ()],
            ["intake_started"])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10762 — le journal des alertes couvre toute alerte levée, pas seulement
celles livrées à l'humain par `notify.types`.

Une alerte ameesh notifiée hors `notify.types` (briefée aux agents, ou lisible
dans `ameesh alerts`) produit exactement un `alert.raised` et un
`alert.resolved` dans `ameesh_events`, avec son projet et sa clé de cause.
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from types import MethodType, SimpleNamespace as NS
from unittest import mock

from ameesh import alert_briefs, notify

from .support import PgTestCase


def ameesh_alert(**changes):
    alert = {"schema": "ameesh-alert/1", "type": "stale_lot",
             "project": "ameesh", "lot": 10762, "agent": "mty-amh-impl-03",
             "since": 1797400000.0, "detail": "lot sans mouvement",
             "cause_key": "stale_lot:10762", "observed_version": "abc1234",
             "emitter_host": "ameesh-agents-2"}
    alert.update(changes)
    return alert


class GeneralJournalTest(unittest.TestCase):
    def fake(self, state=None, types=("decision_pending",)):
        fake = NS(dry_run=False, _delivery_open=lambda: True,
                  _effects_open=lambda: True, state=state or notify.empty_state(),
                  delivery_dirty=False, ncfg=NS(types=types),
                  log=lambda *_: None)
        fake._event = MethodType(notify.Notifier._event, fake)
        return fake

    def test_state_document_keeps_the_alert_journal(self):
        self.assertEqual(notify.empty_state()["alert_journal"], {})
        doc = dict(notify.empty_state(),
                   alert_journal={"k": {"type": "stale_lot"}})
        self.assertIn("k", notify._state_from_document(doc)["alert_journal"])

    def test_a_briefed_ameesh_alert_is_journaled_once_then_resolved(self):
        self.assertIn("stale_lot", alert_briefs.BRIEFED_TYPES)
        fake = self.fake()
        alert = ameesh_alert()
        key = notify.key_of(alert)
        with mock.patch("ameesh.events.record") as record:
            notify.Notifier._journal_alerts(fake, object(), [alert])
            self.assertEqual(record.call_count, 1)
            args, kwargs = record.call_args
            self.assertEqual(args[1:3], ("alert.raised", "alert:stale_lot"))
            self.assertEqual(kwargs["project"], "ameesh")
            self.assertEqual(kwargs["alert"], "stale_lot")
            self.assertEqual(kwargs["key"], key)
            self.assertEqual(kwargs["agent"], "mty-amh-impl-03")
            self.assertEqual(kwargs["lot"], 10762)
            self.assertEqual(kwargs["cause_key"], "stale_lot:10762")
            self.assertEqual(kwargs["observed_version"], "abc1234")
            self.assertEqual(kwargs["emitter_host"], "ameesh-agents-2")
            self.assertIn(key, fake.state["alert_journal"])
            self.assertTrue(fake.delivery_dirty)
            # Une nouvelle passe du même épisode ne double pas la levée.
            notify.Notifier._journal_alerts(fake, object(), [alert])
            self.assertEqual(record.call_count, 1)
            # La fin de l'épisode écrit une seule résolution.
            notify.Notifier._journal_alerts(fake, object(), [])
            self.assertEqual(record.call_count, 2)
            args, kwargs = record.call_args
            self.assertEqual(args[1:3], ("alert.resolved", "alert:stale_lot"))
            self.assertEqual(kwargs["project"], "ameesh")
            self.assertEqual(kwargs["key"], key)
            self.assertEqual(fake.state["alert_journal"], {})
            notify.Notifier._journal_alerts(fake, object(), [])
            self.assertEqual(record.call_count, 2)

    def test_an_alert_owned_by_active_is_not_double_journaled(self):
        fake = self.fake()
        alert = ameesh_alert()
        key = notify.key_of(alert)
        fake.state["active"][key] = {"alert": alert, "key": key}
        with mock.patch("ameesh.events.record") as record:
            notify.Notifier._journal_alerts(fake, object(), [alert])
            record.assert_not_called()
        self.assertEqual(fake.state["alert_journal"], {})

    def test_a_failed_write_is_not_marked_and_is_retried(self):
        fake = self.fake()
        alert = ameesh_alert(type="release_progress_unreadable")
        with mock.patch("ameesh.events.record", side_effect=RuntimeError):
            notify.Notifier._journal_alerts(fake, object(), [alert])
        self.assertEqual(fake.state["alert_journal"], {})
        with mock.patch("ameesh.events.record") as record:
            notify.Notifier._journal_alerts(fake, object(), [alert])
            self.assertEqual(record.call_count, 1)
            self.assertIn(notify.key_of(alert), fake.state["alert_journal"])
            # Une résolution qui échoue reste en attente et se retente.
            with mock.patch("ameesh.events.record", side_effect=RuntimeError):
                notify.Notifier._journal_alerts(fake, object(), [])
            self.assertIn(notify.key_of(alert), fake.state["alert_journal"])
            notify.Notifier._journal_alerts(fake, object(), [])
            self.assertEqual(record.call_count, 2)
            self.assertEqual(record.call_args.args[1], "alert.resolved")
            self.assertEqual(fake.state["alert_journal"], {})


class GeneralJournalPassTest(PgTestCase):
    """Passe réelle : une alerte ameesh hors `notify.types` est journalisée
    une fois, et le passage sous `active` ne la double pas."""

    def setUp(self):
        self.now = time.time()

    def notifier(self, types=("decision_pending",)):
        ncfg = notify.parse_config({"types": list(types)})
        notifier = notify.Notifier(self.cfg, ncfg, notify.empty_state(),
                                   log=lambda *_: None, clock=lambda: self.now)
        return notifier

    def events(self, alert):
        key = notify.key_of(alert)
        return self.db.query(
            "SELECT type, project, data FROM ameesh_events"
            " WHERE data->>'key' = %s AND data->>'alert' = %s ORDER BY id",
            (key, alert["type"]))

    def test_project_ameesh_alert_journals_exactly_one_raised_then_resolved(self):
        alert = ameesh_alert(type="release_progress_unreadable",
                             reason="coverage comparison unreadable",
                             cause_key="release_progress_unreadable:ameesh")
        notifier = self.notifier()
        notifier.run_pass(self.db, current=[alert])
        rows = self.events(alert)
        self.assertEqual([(r["type"], r["project"]) for r in rows],
                         [("alert.raised", "ameesh")])
        notifier.run_pass(self.db, current=[alert])
        self.assertEqual(len(self.events(alert)), 1)
        notifier.run_pass(self.db, current=[])
        rows = self.events(alert)
        self.assertEqual([(r["type"], r["project"]) for r in rows],
                         [("alert.raised", "ameesh"),
                          ("alert.resolved", "ameesh")])

    def test_handover_to_active_does_not_add_a_second_raised(self):
        alert = ameesh_alert(type="release_progress_unreadable",
                             reason="handover test",
                             cause_key="release_progress_unreadable:ameesh:handover")
        notifier = self.notifier()
        notifier.run_pass(self.db, current=[alert])
        self.assertEqual([r["type"] for r in self.events(alert)],
                         ["alert.raised"])
        notifier.ncfg = dataclasses.replace(
            notifier.ncfg, types=("release_progress_unreadable",))
        notifier.run_pass(self.db, current=[alert])
        self.assertEqual([r["type"] for r in self.events(alert)],
                         ["alert.raised"])
        notifier.run_pass(self.db, current=[])
        self.assertEqual([r["type"] for r in self.events(alert)],
                         ["alert.raised", "alert.resolved"])


if __name__ == "__main__":
    unittest.main()

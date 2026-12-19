# SPDX-License-Identifier: AGPL-3.0-only
"""#10847 — rattacher chaque épisode `auth_blocked` à un lot de suivi.

Un nouvel épisode `auth_blocked` ouvre un lot de suivi assigné à l'humain
responsable (geste physique de reconnexion, aucun jeton partagé), lié au
`data->>'lot'` de l'événement `alert.raised` ; les réblocages courts de
l'hystérésis #10331 ne créent pas de lot par battement ; la résolution de
l'alerte clôt le lot avec une note explicite ; un épisode suivant ouvre une
récidive qui cite le lot précédent ; les événements historiques sans lot ne
sont jamais réécrits et restent comptés par la synthèse `repair.sweep`.
"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from ameesh import auth_blocked_lots, exploitation, notify, registry, repair_report, repair_sweep, work

from .test_l38_notify import _Base, _desktop_log


def _blocked(agent="impl-11", since=1000.0, account="primaire", host="ag3",
             **extra):
    alert = {
        "schema": "ameesh-alert/1", "type": "auth_blocked", "agent": agent,
        "since": since, "host": host, "harness": "codex", "account": account,
        "responsible": "human:proprio",
        "detail": "authentication failing on codex/%s (host %s): 401 — log in again"
                  % (account, host),
    }
    alert.update(extra)
    return alert


class AuthBlockedLotTest(_Base):
    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "impl-11", harness="codex", host="ag3",
                        cwd=self.tmp, status="blocked")
        self.db.execute(
            "UPDATE agent_registry SET team = 'ameesh',"
            " responsible = 'human:proprio' WHERE name = 'impl-11'")
        self.db.execute("TRUNCATE ameesh_events, ameesh_events_pruned")

    def persisted(self, state):
        """Aller-retour par le vrai fichier d'état (0600, schéma relu)."""
        path = os.path.join(self.tmp, "notify-state-10847.json")
        notify.save_state(path, state)
        loaded = notify.load_state(path)
        self.assertIsNotNone(loaded)
        return loaded

    def lots(self, source=None):
        if source is None:
            rows = self.db.query("SELECT * FROM work_items ORDER BY id")
        else:
            rows = self.db.query(
                "SELECT * FROM work_items WHERE source = %s ORDER BY id",
                (source,))
        return rows

    def events(self, kind=None):
        sql = "SELECT id, type, project, data FROM ameesh_events"
        params = ()
        if kind is not None:
            sql += " WHERE type = %s"
            params = (kind,)
        sql += " ORDER BY id"
        rows = self.db.query(sql, params)
        for row in rows:
            if isinstance(row["data"], str):
                row["data"] = json.loads(row["data"])
        return rows

    def raised(self, alert):
        key = notify.key_of(alert)
        return [row for row in self.events("alert.raised")
                if row["data"].get("key") == key]

    def resolved(self, alert):
        key = notify.key_of(alert)
        return [row for row in self.events("alert.resolved")
                if row["data"].get("key") == key]

    def test_raise_creates_one_human_followup_lot_and_links_the_event(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        lots = self.lots()
        self.assertEqual(len(lots), 1)
        lot = lots[0]
        self.assertEqual(lot["type"], "evolution")
        self.assertEqual(lot["priority"], 2)
        self.assertEqual(lot["assignee"], "human:proprio")
        self.assertEqual(lot["app"], "ameesh")
        self.assertEqual(lot["state"], "intake")
        self.assertIsNone(lot["branch"])
        self.assertEqual(lot["source"], exploitation.alert_cause_key(alert))
        self.assertEqual(lot["source"], auth_blocked_lots.source_for(alert))
        body = lot["body"] or ""
        self.assertIn("Reconnexion physique", body)
        self.assertIn("Aucun jeton n'est lu ni", body)
        self.assertIn("auth_blocked", body)
        raised = self.raised(alert)
        self.assertEqual(len(raised), 1)
        self.assertEqual(raised[0]["data"].get("lot"), int(lot["id"]))
        self.assertEqual(raised[0]["project"], "ameesh")
        self.assertEqual(notifier.state["active"][notify.key_of(alert)]
                         ["alert"].get("lot"), int(lot["id"]))
        # le lot rattaché ne change pas la clé de l'alerte ni de l'accusé
        self.assertEqual(notify.key_of(dict(alert, lot=int(lot["id"]))),
                         notify.key_of(alert))
        # une passe suivante du même épisode ne crée ni lot ni levée en double
        self.now += 30
        self.passe(notifier, [_blocked(since=self.now)])
        self.assertEqual(len(self.lots()), 1)
        self.assertEqual(len(self.raised(alert)), 1)

    def test_short_reblocks_do_not_create_a_lot_per_beat(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        [lot] = self.lots()
        for _cycle in range(4):
            self.now += 60
            self.assertEqual(self.passe(notifier, []), [])
            self.now += 400
            self.assertEqual(self.passe(notifier, [_blocked(since=self.now)]), [])
        self.assertEqual(len(self.lots()), 1)
        self.assertEqual(len(self.raised(alert)), 1)
        self.assertEqual(len(self.resolved(alert)), 0)
        self.assertEqual(work.get(self.db, lot["id"])["state"], "intake")

    def test_durable_absence_closes_the_lot_with_an_explicit_resolution(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        [lot] = self.lots()
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        self.passe(notifier, [])
        closed = work.get(self.db, lot["id"])
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["close_reason"], "done")
        resolved = self.resolved(alert)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["data"].get("lot"), int(lot["id"]))
        notes = self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id", (int(lot["id"]),))
        self.assertTrue(any("alerte auth_blocked résolue" in (row["note"] or "")
                            for row in notes))
        # une seconde passe de résolution est un no-op
        self.now += 60
        self.passe(notifier, [])
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")

    def test_a_later_episode_opens_an_explicit_recurrence_lot(self):
        first_alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [first_alert])
        [first] = self.lots()
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        self.passe(notifier, [])
        self.assertEqual(work.get(self.db, first["id"])["state"], "closed")
        # nouvel épisode après la clôture : même cause, nouveau lot
        self.now += 3600
        second_alert = _blocked(since=self.now)
        self.passe(notifier, [second_alert])
        lots = self.lots()
        self.assertEqual(len(lots), 2)
        second = lots[1]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(second["state"], "intake")
        self.assertEqual(second["source"], first["source"])
        self.assertIn("récidive de #%d" % first["id"], second["title"])
        self.assertIn("Récidive du lot #%d" % first["id"], second["body"])
        raised = self.raised(second_alert)
        self.assertEqual(raised[-1]["data"].get("lot"), int(second["id"]))
        self.assertEqual(work.get(self.db, first["id"])["state"], "closed")
        # résoudre le second lot laisse le premier clos et sa note intacte
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        self.passe(notifier, [])
        self.assertEqual(work.get(self.db, second["id"])["state"], "closed")
        self.assertEqual(work.get(self.db, first["id"])["state"], "closed")

    def test_historical_events_without_lot_are_not_rewritten_or_hidden(self):
        now = time.time()
        self.db.execute(
            "INSERT INTO ameesh_events (type, object, project, data, created_at)"
            " VALUES ('alert.raised', 'alert:auth_blocked', 'ameesh', %s::jsonb,"
            " to_timestamp(%s))",
            (json.dumps({"alert": "auth_blocked", "key": "historical-key",
                         "cause_key": "auth_blocked:old:codex:primaire",
                         "host": "old", "since": 1}), now - 3600))
        before = self.db.query(
            "SELECT id, data FROM ameesh_events WHERE object ="
            " 'alert:auth_blocked' AND data->>'key' = 'historical-key'")[0]
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        after = self.db.query(
            "SELECT id, data FROM ameesh_events WHERE id = %s", (before["id"],))[0]
        self.assertEqual(after["data"], before["data"])
        self.assertNotIn("lot", after["data"])
        [lot] = self.lots()
        raised = self.raised(alert)
        self.assertEqual(raised[-1]["data"].get("lot"), int(lot["id"]))
        # la synthèse repair.sweep ne compte plus le nouvel épisode rattaché,
        # mais l'historique sans lot reste compté et n'a pas de lien inventé
        synthesized = repair_sweep.collect_alerts(
            self.db, project="ameesh", start=now - 7200, end=now + 3600)
        self.assertEqual(synthesized["total"], 1)
        by_key = {entry["cle"]: entry["alertes"]
                  for entry in synthesized["par_cle"]}
        self.assertEqual(by_key, {"auth_blocked:old:codex:primaire": 1})
        # le rapport U1 (A2) applique le même filtre `lot IS NULL`
        report = repair_report.read(
            self.db, project="ameesh", now=now + 3600,
            start=repair_report.iso_z(now - 7200),
            end=repair_report.iso_z(now + 3600))
        a2 = next(cap for cap in report["capabilities"] if cap["id"] == "A2")
        self.assertEqual(a2["counters"]["alertes_levees"], 2)
        self.assertEqual(a2["counters"]["alertes_sans_reference_lot"], 1)
        self.assertEqual(a2["counters"]["alertes_par_type"],
                         {"auth_blocked": 2})

    def test_key_and_durable_source_ignore_the_attached_lot(self):
        for alert in (_blocked(), {"type": "auth_blocked", "agent": "a",
                                   "since": 1.0}):
            with_lot = dict(alert, lot=12)
            self.assertEqual(notify.key_of(with_lot), notify.key_of(alert))
            self.assertEqual(auth_blocked_lots.source_for(with_lot),
                             auth_blocked_lots.source_for(alert))

    def test_historical_journal_entry_resolves_without_inventing_a_lot(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        state = notify.empty_state()
        state["alert_journal"][key] = {
            "type": "auth_blocked", "project": "ameesh", "agent": "impl-11",
            "host": "ag3", "cause_key": exploitation.alert_cause_key(alert)}
        notifier = self.notifier(self.ncfg(), state=state)
        self.passe(notifier, [])
        self.assertEqual(self.lots(), [])
        resolved = self.events("alert.resolved")
        self.assertEqual(len(resolved), 1)
        self.assertNotIn("lot", resolved[0]["data"])
        self.assertEqual(notifier.state["alert_journal"], {})

    def test_active_resolution_close_failure_resumes_from_durable_intent(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        [lot] = self.lots()
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        with mock.patch.object(work, "close",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [])
        # l'alerte est résolue une seule fois ; la clôture en échec reste due
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(work.get(self.db, lot["id"])["state"], "intake")
        self.assertIn(str(lot["id"]), notifier.state["auth_blocked_closures"])
        # l'état survit à un redémarrage (aller-retour JSON) et la passe
        # suivante reprend la clôture sans dupliquer alert.resolved
        persisted = self.persisted(notifier.state)
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(resumed.state["auth_blocked_closures"], {})
        # une nouvelle reprise ne change plus rien (idempotence)
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(len(self.resolved(alert)), 1)

    def test_journal_resolution_close_failure_resumes_without_duplicate_event(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        created = auth_blocked_lots.ensure_lot(self.db, alert, cfg=self.cfg)
        lot_id = int(created["lot"])
        state = notify.empty_state()
        state["alert_journal"][key] = {
            "type": "auth_blocked", "project": "ameesh", "agent": "impl-11",
            "lot": lot_id, "host": "ag3",
            "cause_key": exploitation.alert_cause_key(alert)}
        notifier = self.notifier(self.ncfg(), state=state)
        with mock.patch.object(work, "close",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [])
        # alert.resolved est écrit une fois, l'entrée du journal est partie,
        # mais l'intention de clôture reste dans l'état durable
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(notifier.state["alert_journal"], {})
        self.assertEqual(notifier.state["auth_blocked_closures"][str(lot_id)]
                         ["lot"], lot_id)
        self.assertEqual(work.get(self.db, lot_id)["state"], "intake")
        persisted = self.persisted(notifier.state)
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(work.get(self.db, lot_id)["state"], "closed")
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(resumed.state["auth_blocked_closures"], {})
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(len(self.resolved(alert)), 1)

    def test_pending_closure_does_not_reuse_the_lot_for_a_new_episode(self):
        first = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [first])
        [lot1] = self.lots()
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        with mock.patch.object(work, "close",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [])
            # un nouvel épisode arrive pendant que la clôture reste due :
            # il n'ouvre pas à tort une réutilisation du lot encore ouvert,
            # mais une récidive explicite
            self.now += 3600
            second = _blocked(since=self.now)
            self.passe(notifier, [second])
        lots = self.lots()
        self.assertEqual(len(lots), 2)
        second_lot = lots[1]
        self.assertNotEqual(int(lot1["id"]), int(second_lot["id"]))
        self.assertIn("récidive de #%d" % lot1["id"], second_lot["title"])
        self.assertEqual(work.get(self.db, lot1["id"])["state"], "intake")
        self.assertIn(str(lot1["id"]), notifier.state["auth_blocked_closures"])
        # à la reprise, l'ancien lot se ferme sans toucher au nouveau
        self.now += 60
        self.passe(notifier, [second])
        self.assertEqual(work.get(self.db, lot1["id"])["state"], "closed")
        self.assertEqual(work.get(self.db, second_lot["id"])["state"], "intake")
        self.assertEqual(notifier.state["auth_blocked_closures"], {})

    def test_closure_waits_for_other_active_episode_sharing_the_lot(self):
        alert = _blocked(since=self.now)
        created = auth_blocked_lots.ensure_lot(self.db, alert, cfg=self.cfg)
        lot_id = int(created["lot"])
        notifier = self.notifier(self.ncfg())
        active = {"other-key": {"alert": {"type": "auth_blocked",
                                          "lot": lot_id}}}
        journal = {"other-journal": {"type": "auth_blocked", "lot": lot_id}}
        notifier._close_auth_blocked_lot(
            self.db, dict(alert, lot=lot_id), active, self.now, journal={})
        self.assertEqual(work.get(self.db, lot_id)["state"], "intake")
        self.assertEqual(notifier.state["auth_blocked_closures"], {})
        notifier._close_auth_blocked_lot(
            self.db, dict(alert, lot=lot_id), {}, self.now, journal=journal)
        self.assertEqual(work.get(self.db, lot_id)["state"], "intake")
        self.assertEqual(notifier.state["auth_blocked_closures"], {})
        # une fois le dernier épisode résolu, la clôture est planifiée et faite
        notifier._close_auth_blocked_lot(
            self.db, dict(alert, lot=lot_id), {}, self.now, journal={})
        self.assertEqual(work.get(self.db, lot_id)["state"], "closed")
        self.assertEqual(notifier.state["auth_blocked_closures"], {})

    def test_active_resolution_interrupted_after_event_restarts_from_persisted_state(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        [lot] = self.lots()
        self.now += 60
        self.passe(notifier, [])
        self.now += notify.AUTH_BLOCKED_GAP_S
        # état réellement persisté avant la passe de résolution
        persisted = self.persisted(notifier.state)
        working = self.persisted(persisted)
        interrupted = self.notifier(self.ncfg(), state=working)
        with mock.patch.object(notify.Notifier, "_close_auth_blocked_lot",
                               side_effect=RuntimeError("process killed")):
            with self.assertRaises(RuntimeError):
                self.passe(interrupted, [])
        # l'événement est écrit, mais l'état persisté reste l'ancien
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertIn(notify.key_of(alert), persisted["active"])
        self.assertEqual(work.get(self.db, lot["id"])["state"], "intake")
        # redémarrage depuis l'état persisté : la résolution est reprise sans
        # second alert.resolved et le lot est finalement clos
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(resumed.state["auth_blocked_closures"], {})
        self.assertNotIn(notify.key_of(alert), resumed.state["active"])

    def test_journal_resolution_interrupted_after_event_restarts_from_persisted_state(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        created = auth_blocked_lots.ensure_lot(self.db, alert, cfg=self.cfg)
        lot_id = int(created["lot"])
        state = notify.empty_state()
        state["alert_journal"][key] = {
            "type": "auth_blocked", "project": "ameesh", "agent": "impl-11",
            "lot": lot_id, "host": "ag3",
            "cause_key": exploitation.alert_cause_key(alert)}
        persisted = self.persisted(state)
        working = self.persisted(persisted)
        interrupted = self.notifier(self.ncfg(), state=working)
        with mock.patch.object(notify.Notifier, "_close_auth_blocked_lot",
                               side_effect=RuntimeError("process killed")):
            with self.assertRaises(RuntimeError):
                self.passe(interrupted, [])
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertIn(key, persisted["alert_journal"])
        self.assertEqual(work.get(self.db, lot_id)["state"], "intake")
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(work.get(self.db, lot_id)["state"], "closed")
        self.assertEqual(resumed.state["alert_journal"], {})
        self.assertEqual(resumed.state["auth_blocked_closures"], {})

    def test_raise_resumes_with_lot_after_transient_lot_creation_failure(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        notifier = self.notifier(self.ncfg())
        with mock.patch.object(auth_blocked_lots, "ensure_lot",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [alert])
        # pas de lot : pas d'événement de levée sans référence, mais
        # l'épisode est gardé durablement et l'humain est notifié quand même
        self.assertEqual(self.lots(), [])
        self.assertEqual(self.events("alert.raised"), [])
        self.assertIn(key, notifier.state["auth_blocked_pending"])
        self.assertEqual(notifier.state["auth_blocked_pending"][key]["resolved"],
                         False)
        self.assertIn(key, notifier.state["active"])
        self.assertEqual(len(_desktop_log(self.desk)), 1)
        # reprise : le lot est créé et la levée porte son lot, sans seconde
        # notification
        self.now += 60
        self.passe(notifier, [alert])
        [lot] = self.lots()
        raised = self.raised(alert)
        self.assertEqual(len(raised), 1)
        self.assertEqual(raised[0]["data"].get("lot"), int(lot["id"]))
        self.assertEqual(notifier.state["active"][key]["alert"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(notifier.state["auth_blocked_pending"], {})
        self.assertEqual(len(_desktop_log(self.desk)), 1)

    def test_raise_waits_for_a_responsible_human_before_journaling(self):
        alert = _blocked(since=self.now)
        alert.pop("responsible", None)
        alert["host"] = "hote-sans-humain-10847"
        key = notify.key_of(alert)
        self.db.execute(
            "UPDATE agent_registry SET responsible = NULL,"
            " host = 'hote-sans-humain-10847' WHERE name = 'impl-11'")
        notifier = self.notifier(self.ncfg())
        self.passe(notifier, [alert])
        self.assertEqual(self.lots(), [])
        self.assertEqual(self.events("alert.raised"), [])
        self.assertIn(key, notifier.state["auth_blocked_pending"])
        self.assertNotIn(key, notifier.state["alert_journal"])
        # l'humain redevient joignable : la levée reprend avec son lot et la
        # notification humaine part
        self.db.execute(
            "UPDATE agent_registry SET responsible = 'human:proprio'"
            " WHERE name = 'impl-11'")
        self.now += 60
        self.passe(notifier, [alert])
        [lot] = self.lots()
        self.assertEqual(lot["assignee"], "human:proprio")
        raised = self.raised(alert)
        self.assertEqual(len(raised), 1)
        self.assertEqual(raised[0]["data"].get("lot"), int(lot["id"]))
        self.assertEqual(notifier.state["auth_blocked_pending"], {})
        self.assertEqual(notifier.state["active"][key]["alert"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(len(_desktop_log(self.desk)), 1)

    def test_pending_episode_recovers_after_disappearance_and_notifies_human(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        notifier = self.notifier(self.ncfg())
        with mock.patch.object(auth_blocked_lots, "ensure_lot",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [alert])
            # l'humain est notifié pendant la panne de rattachement
            self.assertEqual(len(_desktop_log(self.desk)), 1)
            self.assertIn(key, notifier.state["active"])
            # l'alerte disparaît et se résout pendant que le lot manque
            self.now += 60
            self.passe(notifier, [])
            self.now += notify.AUTH_BLOCKED_GAP_S
            self.passe(notifier, [])
        self.assertEqual(len(_desktop_log(self.desk)), 2)
        self.assertEqual(self.lots(), [])
        self.assertEqual(self.events("alert.raised"), [])
        self.assertEqual(self.events("alert.resolved"), [])
        self.assertNotIn(key, notifier.state["active"])
        pending = notifier.state["auth_blocked_pending"][key]
        self.assertTrue(pending["resolved"])
        self.assertIsNone(pending["lot"])
        persisted = self.persisted(notifier.state)
        # la reprise après disparition crée le lot, les deux événements avec
        # son lot, et le lot est clos ; aucune notification supplémentaire
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        [lot] = self.lots()
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(work.get(self.db, lot["id"])["close_reason"], "done")
        raised = self.raised(alert)
        resolved = self.resolved(alert)
        self.assertEqual(len(raised), 1)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(raised[0]["data"].get("lot"), int(lot["id"]))
        self.assertEqual(resolved[0]["data"].get("lot"), int(lot["id"]))
        self.assertEqual(resumed.state["auth_blocked_pending"], {})
        self.assertEqual(resumed.state["auth_blocked_closures"], {})
        self.assertEqual(len(_desktop_log(self.desk)), 2)

    def test_pending_recovery_interrupted_before_state_save_reuses_episode_lot(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        notifier = self.notifier(self.ncfg())
        with mock.patch.object(auth_blocked_lots, "ensure_lot",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [alert])
            self.now += 60
            self.passe(notifier, [])
            self.now += notify.AUTH_BLOCKED_GAP_S
            self.passe(notifier, [])
        persisted = self.persisted(notifier.state)
        self.assertTrue(persisted["auth_blocked_pending"][key]["resolved"])
        self.assertIsNone(persisted["auth_blocked_pending"][key]["lot"])
        # première reprise : lot créé, événements écrits, lot clos, mais le
        # processus s'arrête avant la sauvegarde de l'état (`persisted` reste
        # l'état d'avant la reprise)
        first = self.notifier(self.ncfg(), state=self.persisted(persisted))
        self.now += 60
        self.passe(first, [])
        [lot] = self.lots()
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(len(self.raised(alert)), 1)
        self.assertEqual(len(self.resolved(alert)), 1)
        # redémarrage depuis l'état réellement persisté (pending sans lot) :
        # l'identité de l'épisode retrouve le lot déjà créé, sans fausse
        # récidive ni seconde paire d'événements
        second = self.notifier(self.ncfg(), state=self.persisted(persisted))
        self.now += 60
        self.passe(second, [])
        self.assertEqual(len(self.lots()), 1)
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(len(self.raised(alert)), 1)
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(self.raised(alert)[0]["data"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(self.resolved(alert)[0]["data"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(second.state["auth_blocked_pending"], {})
        self.assertEqual(second.state["auth_blocked_closures"], {})
        # une passe suivante depuis le même état persisté ne crée rien de plus
        third = self.notifier(self.ncfg(), state=self.persisted(persisted))
        self.now += 60
        self.passe(third, [])
        self.assertEqual(len(self.lots()), 1)
        self.assertEqual(len(self.raised(alert)), 1)
        self.assertEqual(len(self.resolved(alert)), 1)

    def test_pending_recovery_does_not_reuse_a_newer_open_episode_lot(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        notifier = self.notifier(self.ncfg())
        with mock.patch.object(auth_blocked_lots, "ensure_lot",
                               side_effect=RuntimeError("db down")):
            self.passe(notifier, [alert])
            self.now += 60
            self.passe(notifier, [])
            self.now += notify.AUTH_BLOCKED_GAP_S
            self.passe(notifier, [])
        persisted = self.persisted(notifier.state)
        # première reprise de l'ancien pending : lot A créé, événements
        # écrits et lot clos, puis interruption avant sauvegarde de l'état
        first = self.notifier(self.ncfg(), state=self.persisted(persisted))
        self.now += 60
        self.passe(first, [])
        [lot_a] = self.lots()
        self.assertEqual(work.get(self.db, lot_a["id"])["state"], "closed")
        # entre-temps, un nouvel épisode de même cause ouvre un lot B resté
        # ouvert (récidive du lot A)
        self.now += 3600
        second_alert = _blocked(since=self.now)
        other = self.notifier(self.ncfg())
        self.passe(other, [second_alert])
        lots = self.lots()
        self.assertEqual(len(lots), 2)
        lot_b = lots[1]
        self.assertNotEqual(lot_a["id"], lot_b["id"])
        self.assertEqual(work.get(self.db, lot_b["id"])["state"], "intake")
        body_b = work.get(self.db, lot_b["id"])["body"]
        # reprise de l'ancien état persisté (pending sans lot) : l'épisode
        # retrouve A par sa référence, sans toucher au lot B ouvert
        resumed = self.notifier(self.ncfg(), state=self.persisted(persisted))
        self.now += 60
        self.passe(resumed, [])
        self.assertEqual(len(self.lots()), 2)
        self.assertEqual(work.get(self.db, lot_a["id"])["state"], "closed")
        self.assertEqual(work.get(self.db, lot_b["id"])["state"], "intake")
        self.assertEqual(work.get(self.db, lot_b["id"])["body"], body_b)
        old_raised = [row for row in self.raised(alert)
                      if row["data"].get("lot") == int(lot_a["id"])]
        old_resolved = [row for row in self.resolved(alert)
                        if row["data"].get("lot") == int(lot_a["id"])]
        self.assertEqual(len(old_raised), 1)
        self.assertEqual(len(old_resolved), 1)
        new_raised = [row for row in self.raised(second_alert)
                      if row["data"].get("lot") == int(lot_b["id"])]
        self.assertEqual(len(new_raised), 1)
        self.assertEqual(len(self.events("alert.raised")), 2)
        self.assertEqual(len(self.events("alert.resolved")), 1)
        self.assertEqual(resumed.state["auth_blocked_pending"], {})
        self.assertEqual(resumed.state["auth_blocked_closures"], {})

    def test_pending_journal_episode_recovers_after_disappearance(self):
        alert = _blocked(since=self.now)
        key = notify.key_of(alert)
        state = notify.empty_state()
        state["alert_journal"][key] = {
            "type": "auth_blocked", "project": "ameesh", "agent": "impl-11",
            "host": "ag3", "cause_key": exploitation.alert_cause_key(alert)}
        notifier = self.notifier(self.ncfg(), state=state)
        notifier._queue_auth_blocked_pending(alert, self.now)
        persisted = self.persisted(notifier.state)
        # l'alerte a disparu avant la reprise du rattachement ; seul le
        # journal et l'épisode en attente subsistent
        resumed = self.notifier(self.ncfg(), state=persisted)
        self.now += 60
        self.passe(resumed, [])
        [lot] = self.lots()
        self.assertEqual(work.get(self.db, lot["id"])["state"], "closed")
        self.assertEqual(len(self.raised(alert)), 1)
        self.assertEqual(len(self.resolved(alert)), 1)
        self.assertEqual(self.raised(alert)[0]["data"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(self.resolved(alert)[0]["data"].get("lot"),
                         int(lot["id"]))
        self.assertEqual(resumed.state["auth_blocked_pending"], {})
        self.assertEqual(resumed.state["alert_journal"], {})

    def test_a_dry_run_writes_no_lot_and_no_event(self):
        alert = _blocked(since=self.now)
        notifier = self.notifier(self.ncfg())
        notifier.dry_run = True
        self.passe(notifier, [alert])
        self.assertEqual(self.lots(), [])
        self.assertEqual(self.events("alert.raised"), [])

# SPDX-License-Identifier: AGPL-3.0-only
"""#10177 — `work reopen` : rouvrir un lot fermé, journalisé.

Un lot `closed` revient en `intake` ; son jalon `closed` et, s'il existe, son
jalon `delivered` sont annulés (`annulled = true`, la ligne reste lisible) et
un jalon `reopened` nomme l'acteur et le motif. Le module d'estimation cesse
de compter la livraison annulée ; la mesure reste.

Garde-fous : refus d'un lot `superseded_by` un autre, refus d'un acteur non
humain qui rouvre la fermeture d'un autre (un geste pilote passe outre), refus
d'un lot pinné sur une révision Process (gel d'écriture du registre), et
idempotence d'un lot déjà ouvert (rien n'est écrit). `work show --unique-ref
--json` expose `closed_by`, l'acteur du dernier jalon `closed`.
"""
from __future__ import annotations

import json
import threading
import time
import unittest
from unittest import mock

from ameesh import storage, work

from .support import PgTestCase

KEY = "backlog-watch:manaty/ameesh#7322"


class ReopenTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.lot = work.add(self.db, title="un lot miroité", app="ameesh",
                            actor="human:owner", unique_ref=KEY,
                            estimate=60)
        self.lot_id = int(self.lot["id"])

    def build(self):
        return work.move(self.db, self.lot_id, "build", actor="dev")

    def close(self, **kwargs):
        kwargs.setdefault("actor", "backlog-watch-1")
        if kwargs.get("delivered"):
            kwargs.setdefault("sha", "a" * 40)
        return work.close(self.db, self.lot_id, **kwargs)

    def marks(self):
        return work.milestones(self.db, self.lot_id, limit=None)

    def item(self):
        return work.get(self.db, self.lot_id)

    def event_count(self):
        return len(work.events(self.db, self.lot_id, limit=None))

    def test_a_closed_lot_reopens_to_intake_and_annuls_the_closure(self):
        self.build()
        self.close(delivered=True)
        before = {m["kind"]: m for m in self.marks() if m["kind"] in
                  ("closed", "delivered")}
        result = work.reopen(self.db, self.lot_id, note="the issue was reopened",
                             actor="backlog-watch-1")
        self.assertTrue(result["reopened"])
        self.assertEqual(result["schema"], "ameesh.work.reopen/1")
        self.assertEqual(result["lot"]["state"], "intake")
        self.assertEqual(result["previous"]["close_reason"], "delivered")
        self.assertEqual(result["previous"]["closed_by"], "backlog-watch-1")
        self.assertIsNotNone(result["previous"]["closed_at"])

        item = self.item()
        self.assertEqual(item["state"], "intake")
        self.assertIsNone(item["close_reason"])
        self.assertIsNone(item["closed_ts"])

        marks = self.marks()
        for kind in ("closed", "delivered"):
            matching = [m for m in marks if m["kind"] == kind]
            self.assertTrue(matching, "the old %s milestone stays readable" % kind)
            self.assertTrue(all(m["annulled"] for m in matching),
                            "the %s milestone is annulled" % kind)
            # Nothing is rewritten: the historical closure keeps id/actor/sha.
            old = [m for m in matching if m["id"] == before[kind]["id"]]
            self.assertEqual(len(old), 1)
            self.assertEqual(old[0]["actor"], before[kind]["actor"])
            self.assertEqual(old[0]["sha"], before[kind]["sha"])
            self.assertEqual(old[0]["at_ts"], before[kind]["at_ts"])
        reopened = [m for m in marks if m["kind"] == "reopened"]
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0]["actor"], "backlog-watch-1")
        self.assertIn("the issue was reopened", reopened[0]["note"])
        # The journal names the reopening too.
        latest = work.events(self.db, self.lot_id)[0]
        self.assertEqual(latest["state"], "intake")
        self.assertIn("reopened", latest["note"])
        self.assertEqual(latest["actor"], "backlog-watch-1")

    def test_delivered_is_annulled_and_estimation_stops_counting(self):
        self.build()
        self.close(delivered=True)
        history = storage.of(self.db).work.estimate_history(app=None, limit=100)
        self.assertIn(self.lot_id, [int(row["id"]) for row in history])

        work.reopen(self.db, self.lot_id, note="partial delivery", actor="backlog-watch-1")
        history = storage.of(self.db).work.estimate_history(app=None, limit=100)
        self.assertNotIn(self.lot_id, [int(row["id"]) for row in history])

        # A new closure after the reopening writes a NEW active delivered
        # milestone: the annulled one left the partial unique index.
        self.close(delivered=True, sha="b" * 40)
        history = storage.of(self.db).work.estimate_history(app=None, limit=100)
        self.assertIn(self.lot_id, [int(row["id"]) for row in history])
        delivered = [m for m in self.marks() if m["kind"] == "delivered"]
        active = [m for m in delivered if not m["annulled"]]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["sha"], "b" * 40)
        self.assertEqual(len([m for m in delivered if m["annulled"]]), 1)

    def test_a_superseded_lot_is_refused(self):
        other = work.add(self.db, title="le remplaçant", app="ameesh",
                         actor="human:owner")
        self.close(superseded_by=int(other["id"]))
        with self.assertRaises(work.WorkError) as caught:
            work.reopen(self.db, self.lot_id, note="try", actor="backlog-watch-1")
        self.assertIn("superseded", str(caught.exception))
        self.assertEqual(self.item()["state"], "closed")

    def test_a_non_human_actor_cannot_reopen_another_closure(self):
        self.close(abandoned=True, actor="backlog-watch-1")
        with self.assertRaises(work.WorkError) as caught:
            work.reopen(self.db, self.lot_id, note="try", actor="backlog-watch-2")
        self.assertIn("closed by backlog-watch-1", str(caught.exception))
        self.assertEqual(self.item()["state"], "closed")

        # A human (a pilot) overrides, and the milestone records the override.
        result = work.reopen(self.db, self.lot_id, note="wrong closure",
                             actor="human:owner")
        self.assertTrue(result["reopened"])
        reopened = [m for m in self.marks() if m["kind"] == "reopened"][0]
        self.assertIn("overrides closure by backlog-watch-1", reopened["note"])

    def test_an_agent_pilot_overrides(self):
        self.close(abandoned=True, actor="backlog-watch-1")
        with mock.patch.object(work, "is_pilot", return_value=True):
            result = work.reopen(self.db, self.lot_id, note="pilot decision",
                                 actor="ameesh-pilot")
        self.assertTrue(result["reopened"])
        self.assertEqual(self.item()["state"], "intake")

    def test_the_same_actor_reopens_its_own_closure(self):
        self.close(abandoned=True, actor="backlog-watch-1")
        result = work.reopen(self.db, self.lot_id, note="own closure",
                             actor="backlog-watch-1")
        self.assertTrue(result["reopened"])

    def test_a_pinned_lot_is_refused(self):
        self.close(abandoned=True)
        self.db.execute(
            "UPDATE work_items SET workflow_ref = %s, workflow_version = 1"
            " WHERE id = %s", ("wf@1", self.lot_id))
        with self.assertRaises(work.WorkError) as caught:
            work.reopen(self.db, self.lot_id, note="try", actor="backlog-watch-1")
        self.assertIn("pinned", str(caught.exception))
        self.assertEqual(self.item()["state"], "closed")

    def test_an_open_lot_is_idempotent_and_writes_nothing(self):
        before_marks = [dict(mark) for mark in self.marks()]
        before_events = self.event_count()
        result = work.reopen(self.db, self.lot_id, note="still open",
                             actor="human:owner")
        self.assertFalse(result["reopened"])
        self.assertEqual(result["lot"]["state"], "intake")
        self.assertEqual(self.marks(), before_marks)
        self.assertEqual(self.event_count(), before_events)

    def test_a_second_reopen_after_success_writes_nothing(self):
        self.close(abandoned=True)
        first = work.reopen(self.db, self.lot_id, note="reopened",
                            actor="backlog-watch-1")
        self.assertTrue(first["reopened"])
        marks = len(self.marks())
        events = self.event_count()
        second = work.reopen(self.db, self.lot_id, note="again",
                             actor="backlog-watch-1")
        self.assertFalse(second["reopened"])
        self.assertEqual(len(self.marks()), marks)
        self.assertEqual(self.event_count(), events)

    def _await_reopen_wait(self, timeout=15.0):
        """Attend que la réouverture concurrente attende un verrou PostgreSQL.

        La connexion `psql` ouvre une session par requête : le pid lu avant le
        thread n'est plus celui qui attend. La requête de `_lock_migration_writer`
        (qui précède la lecture de la fermeture) désigne l'attente sans pid."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self.db.query(
                "SELECT count(*)::int AS waiting FROM pg_stat_activity"
                " WHERE wait_event_type = 'Lock'"
                "   AND query LIKE '%%migration_repo FROM work_items%%'"
                "   AND pid <> pg_backend_pid()")[0]
            if int(row["waiting"]):
                return
            time.sleep(0.05)
        self.fail("reopen did not wait on the lot row lock")

    def test_a_reclosure_racing_the_reopen_is_not_annulled(self):
        """B #53781 : la fermeture autorisée est encore celle qui est annulée.

        Un autre acteur rouvre puis referme le lot entre la lecture et
        l'écriture. Sous le verrou, la réouverture relit la nouvelle fermeture
        et refuse son acteur, au lieu d'annuler une fermeture qu'il n'a jamais
        autorisée avec les métadonnées de la précédente."""
        self.close(abandoned=True, actor="backlog-watch-1")
        holder = self.connect()
        reader = self.connect()
        outcome = {}

        def attempt():
            try:
                outcome["value"] = work.reopen(
                    reader, self.lot_id, note="stale closure",
                    actor="backlog-watch-1")
            except Exception as exc:  # noqa: BLE001 - le test inspecte le refus
                outcome["error"] = exc

        thread = threading.Thread(target=attempt)
        try:
            with holder.transaction() as tx:
                # La fermeture que le lecteur autorise est remplacée sous lui :
                # rouverte puis refermée par un humain, pas encore commise.
                storage.of(tx).work.lock(self.lot_id)
                storage.of(tx).work.reopen(self.lot_id, note="owner reopens",
                                           actor="human:owner")
                storage.of(tx).work.close(
                    self.lot_id, current="intake", reason="abandoned",
                    superseded_by=None, actor="human:owner",
                    note="owner closes again")
                thread.start()
                self._await_reopen_wait()
            thread.join(30)
            self.assertFalse(thread.is_alive(), "reopen stayed blocked")
            error = outcome.get("error")
            self.assertIsInstance(
                error, work.WorkError,
                "the stale reopen annulled the new closure: %r" % (outcome,))
            self.assertIn("closed by human:owner", str(error))
            self.assertEqual(self.item()["state"], "closed")
            active = [mark for mark in self.marks()
                      if mark["kind"] == "closed" and not mark["annulled"]]
            self.assertEqual([mark["actor"] for mark in active], ["human:owner"])
        finally:
            if thread.is_alive():
                thread.join(30)
            holder.close()
            reader.close()

    def test_the_note_is_required(self):
        self.close(abandoned=True)
        with self.assertRaises(work.WorkError):
            work.reopen(self.db, self.lot_id, note=" ", actor="backlog-watch-1")


class ReopenCliTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.lot = work.add(self.db, title="lot miroité", app="ameesh",
                            actor="human:owner", unique_ref=KEY, estimate=60)
        self.lot_id = int(self.lot["id"])
        work.move(self.db, self.lot_id, "build", actor="dev")
        work.close(self.db, self.lot_id, delivered=True, sha="c" * 40,
                   actor="backlog-watch-1")

    def test_json_schema_and_previous(self):
        proc = self.mesh("work", "reopen", str(self.lot_id), "--note",
                        "issue reopened", "--actor", "human:owner", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["schema"], "ameesh.work.reopen/1")
        self.assertTrue(out["reopened"])
        self.assertEqual(out["lot"]["id"], self.lot_id)
        self.assertEqual(out["lot"]["state"], "intake")
        self.assertEqual(out["previous"]["close_reason"], "delivered")
        self.assertEqual(out["previous"]["closed_by"], "backlog-watch-1")
        self.assertIsInstance(out["previous"]["closed_at"], float)

    def test_text_output_names_the_previous_closure(self):
        """#11212 : la sortie texte rend le compte rendu après l'écriture."""
        proc = self.mesh("work", "reopen", str(self.lot_id), "--note",
                         "issue reopened", "--actor", "human:owner")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("work item #%d reopened (closed" % self.lot_id, proc.stdout)
        self.assertIn("previous closure: delivered outside the target by "
                      "backlog-watch-1 at ", proc.stdout)
        self.assertEqual(work.get(self.db, self.lot_id)["state"], "intake")

    def test_idempotent_json_on_an_open_lot(self):
        first = self.mesh("work", "reopen", str(self.lot_id), "--note", "why",
                         "--actor", "human:owner", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.mesh("work", "reopen", str(self.lot_id), "--note", "why",
                          "--actor", "human:owner", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        out = json.loads(second.stdout)
        self.assertFalse(out["reopened"])
        self.assertEqual(out["lot"]["state"], "intake")

    def test_show_unique_ref_json_exposes_closed_by(self):
        proc = self.mesh("work", "show", "--unique-ref", KEY, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        lot = out["lots"][0]
        self.assertEqual(int(lot["id"]), self.lot_id)
        self.assertEqual(lot["close_reason"], "delivered")
        self.assertEqual(lot["closed_by"], "backlog-watch-1")

    def test_show_json_exposes_closed_by(self):
        proc = self.mesh("work", "show", str(self.lot_id), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["close_reason"], "delivered")
        self.assertEqual(out["closed_by"], "backlog-watch-1")

    def test_refused_reopen_keeps_the_lot_closed(self):
        proc = self.mesh("work", "reopen", str(self.lot_id), "--note", "try",
                        "--actor", "backlog-watch-2", "--json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("closed by backlog-watch-1", proc.stderr)
        self.assertEqual(work.get(self.db, self.lot_id)["state"], "closed")


if __name__ == "__main__":
    unittest.main()

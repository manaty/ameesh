# SPDX-License-Identifier: AGPL-3.0-only
"""#9954 : `ameesh work set-title` — titre d'un lot, corrigé et journalisé.

Un titre qui expose une information confidentielle (cas #9934) se corrige
sans écriture SQL directe, avec un motif obligatoire. La ligne de journal ne
cite aucun titre ; l'ancien est gardé dans `evidence` (`title-correction/1`),
que `work.events` (donc `work show`) ne rend pas. Correcteurs (humain,
orchestrateur, conception) sur tout lot ; l'assigné sur son lot ouvert, en
son nom. Compare-and-set sur le titre lu ; le droit de l'assigné est relu
sous le verrou de ligne. Le ticket miroir lit le titre du lot (projection).
"""
from __future__ import annotations

import json
import subprocess
import sys
from unittest import mock

from ameesh import storage, work
from .support import scaled
from .test_l118_assignments import _Base


class WorkSetTitleTest(_Base):

    def setUp(self):
        super().setUp()
        for name in ("orch", "dev1", "dev2"):
            self.agent(name)

    def lot(self, **kw):
        kw.setdefault("title", "Client Acme : fuite du contrat")
        kw.setdefault("type", "evolution")
        return work.add(self.db, **kw)

    def evidence(self, item_id):
        return [row["evidence"] for row in self.db.query(
            "SELECT evidence FROM work_item_events WHERE work_item_id = %s"
            " AND note LIKE 'title corrected%%' ORDER BY id", (item_id,))]

    def test_human_change_is_journaled_without_titles_and_idempotent(self):
        item = self.lot()
        proc = self.mesh("work", "set-title", str(item["id"]), "  Contrat   client ",
                         "--reason", "confidentialité", "--actor", "human:owner")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(work.get(self.db, item["id"])["title"], "Contrat client")
        events = work.events(self.db, item["id"])
        self.assertEqual((events[0]["actor"], events[0]["note"]),
                         ("human:owner", "title corrected — confidentialité"))
        self.assertNotIn("Acme", json.dumps(events, ensure_ascii=False, default=str))
        self.assertEqual(self.evidence(item["id"]), [
            {"type": "title-correction/1",
             "previous_title": "Client Acme : fuite du contrat"}])
        proc = self.mesh("work", "show", str(item["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Acme", proc.stdout)
        proc = self.mesh("work", "set-title", str(item["id"]), "Contrat client",
                         "--reason", "confidentialité", "--actor", "human:owner")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(work.events(self.db, item["id"]), events)

    def test_title_from_standard_input(self):
        item = self.lot()
        proc = subprocess.run(
            [sys.executable, "-m", "ameesh.main", "work", "set-title", str(item["id"]),
             "-", "--reason", "x", "--actor", "human:owner"],
            input="Titre `lu` $(sur) l'entrée\n", capture_output=True, text=True,
            timeout=scaled(60.0), env=self.env(), cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(work.get(self.db, item["id"])["title"],
                         "Titre `lu` $(sur) l'entrée")

    def test_reason_and_title_are_required(self):
        item = self.lot()
        events = work.events(self.db, item["id"])
        proc = self.mesh("work", "set-title", str(item["id"]), "Autre",
                         "--actor", "human:owner")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("reason", proc.stderr)
        with self.assertRaises(work.WorkError) as raised:
            work.set_title(self.db, item["id"], "   ", reason="x", actor="human:owner")
        self.assertIn("title required", str(raised.exception))
        self.assertEqual(work.get(self.db, item["id"])["title"], item["title"])
        self.assertEqual(work.events(self.db, item["id"]), events)

    def test_bound_orchestrator_changes_as_itself_even_on_a_closed_lot(self):
        item = self.lot()
        self.db.execute("UPDATE work_items SET state = 'closed',"
                        " close_reason = 'abandoned' WHERE id = %s", (item["id"],))
        env = self.env(AGENT_MAIL_NAME="orch", AMEESH_ALERT_ORCHESTRATORS="orch")
        proc = self.mesh("work", "set-title", str(item["id"]), "Contrat client",
                         "--reason", "confidentialité", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(work.events(self.db, item["id"])[0]["actor"], "orch")
        self.assertEqual(work.get(self.db, item["id"])["title"], "Contrat client")

    def test_assignee_changes_its_open_lot_as_itself(self):
        item = self.lot(assignee="dev1")
        env = self.env(AGENT_MAIL_NAME="dev1")
        proc = self.mesh("work", "set-title", str(item["id"]), "Contrat client",
                         "--reason", "confidentialité", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        event = work.events(self.db, item["id"])[0]
        self.assertEqual((event["actor"], event["note"]),
                         ("dev1", "title corrected — confidentialité"))

    def test_other_worker_and_impersonation_are_refused(self):
        item = self.lot(assignee="dev1")
        events = work.events(self.db, item["id"])
        cases = (("dev2", None), ("dev2", "dev1"), ("dev1", "human:owner"),
                 ("dev1", "orch"))
        for bound, actor in cases:
            with self.subTest(bound=bound, actor=actor):
                args = ("--actor", actor) if actor else ()
                proc = self.mesh("work", "set-title", str(item["id"]), "Autre",
                                 "--reason", "x", *args,
                                 env=self.env(AGENT_MAIL_NAME=bound,
                                              AMEESH_ALERT_ORCHESTRATORS="orch"))
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("refused", proc.stderr)
        self.assertEqual(work.get(self.db, item["id"])["title"], item["title"])
        self.assertEqual(work.events(self.db, item["id"]), events)

    def test_assignee_of_a_finished_lot_is_refused(self):
        item = self.lot(assignee="dev1")
        self.db.execute("UPDATE work_items SET state = 'promoted' WHERE id = %s",
                        (item["id"],))
        proc = self.mesh("work", "set-title", str(item["id"]), "Autre",
                         "--reason", "x", env=self.env(AGENT_MAIL_NAME="dev1"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refused", proc.stderr)
        self.assertEqual(work.get(self.db, item["id"])["title"], item["title"])

    def test_storage_refuses_a_stale_title_and_a_lost_assignee_right(self):
        item = self.lot(assignee="dev1")
        api = storage.of(self.db).work
        self.assertIsNone(api.set_title(item["id"], "Autre", current="Pas lui",
                                        reason="x", actor="orch"))
        self.assertIsNone(api.set_title(item["id"], "Autre", current=item["title"],
                                        reason="x", actor="dev2", assignee="dev2"))
        self.assertEqual(work.get(self.db, item["id"])["title"], item["title"])
        self.assertEqual(self.evidence(item["id"]), [])
        updated = api.set_title(item["id"], "Autre", current=item["title"],
                                reason="x", actor="dev1", assignee="dev1")
        self.assertEqual(updated["title"], "Autre")

    def test_reassignment_interleaved_refuses_the_assignee(self):
        # l'assigné lu par work.py n'est plus celui du lot à l'écriture : la
        # garde relue sous FOR NO KEY UPDATE refuse le titre et le journal.
        item = self.lot(assignee="dev1")
        stale = dict(work.get(self.db, item["id"]))
        self.db.execute("UPDATE work_items SET assignee = 'dev2' WHERE id = %s",
                        (item["id"],))
        real_get = work.get
        calls = []

        def racing_get(db, item_id, *args, **kwargs):
            calls.append(item_id)
            return stale if len(calls) == 1 else real_get(db, item_id, *args, **kwargs)

        with mock.patch.dict("os.environ", {"AGENT_MAIL_NAME": "dev1"}), \
                mock.patch.object(work, "get", side_effect=racing_get):
            with self.assertRaises(work.WorkError) as raised:
                work.set_title(self.db, item["id"], "Autre", reason="x")
        self.assertIn("no longer open and assigned", str(raised.exception))
        self.assertEqual(work.get(self.db, item["id"])["title"], item["title"])
        self.assertEqual(self.evidence(item["id"]), [])

    def test_missing_lot_and_json_output(self):
        proc = self.mesh("work", "set-title", "999999", "Autre",
                         "--reason", "x", "--actor", "human:owner")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not found", proc.stderr)
        item = self.lot()
        proc = self.mesh("work", "set-title", str(item["id"]), "Autre",
                         "--reason", "x", "--actor", "human:owner", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["title"], "Autre")

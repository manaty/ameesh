# SPDX-License-Identifier: AGPL-3.0-only
"""#10589 : un lot dont la décision est ouverte (`waiting_human`) se rend à la
file et se réserve à un exécutant externe ; la décision reste attachée au lot,
pas à l'assigné. Les refus nomment le geste qui les lève, et `work assign
--clear` retire l'assignation (journalisé)."""
from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ameesh import decisions, mesh_cli, registry, storage, work

from .support import PgTestCase


class RetourDecisionOuverteTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("orchestrateur", "dev1"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.lot = work.add(self.db, title="Mise en prod", app="ameesh",
                            assignee="orchestrateur", actor="orchestrateur")
        self.view = decisions.ask(self.cfg, self.db, requester="orchestrateur",
                                  question="Go prod ?", options=["a=go", "b=non"],
                                  lot=str(self.lot["id"]))
        self.assertEqual(work.get(self.db, self.lot["id"])["state"], "waiting_human")

    def journal(self):
        return [r["note"] for r in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (self.lot["id"],))]

    def test_rendu_et_reserve_la_decision_reste_sur_le_lot(self):
        row = work.return_to_queue(self.db, self.lot["id"], actor="human:proprio",
                                   cfg=self.cfg, reason="réservé au bureau")
        self.assertIsNone(row["assignee"])
        self.assertEqual(row["state"], "waiting_human")
        self.assertTrue(any("open decision stays attached" in (n or "")
                            for n in self.journal()))
        # la décision est toujours ouverte, sur le lot
        pending = storage.of(self.db).decisions.pending_for_lot(str(self.lot["id"]))
        self.assertEqual([int(r["id"]) for r in pending], [int(self.view["id"])])
        # sans assigné, la réservation à un exécutant externe passe
        out = work.set_external_executor(self.db, self.lot["id"], "human:bureau",
                                         actor="human:proprio", cfg=self.cfg)
        self.assertEqual(out["executor"], "human:bureau")
        # la réponse ramène le lot à son état d'avant, sans assigné, réservé
        decisions.answer(self.cfg, self.db, self.view["id"], "a",
                         human="human:proprio", channel="cli")
        after = work.get(self.db, self.lot["id"])
        self.assertEqual(after["state"], "intake")
        self.assertIsNone(after["assignee"])
        self.assertEqual(after["external_executor"], "human:bureau")

    def test_reserve_refuse_tant_qu_assigne_nomme_le_geste(self):
        with self.assertRaises(work.WorkError) as cm:
            work.set_external_executor(self.db, self.lot["id"], "human:bureau",
                                       actor="human:proprio", cfg=self.cfg)
        self.assertIn("work assign %d --clear" % self.lot["id"], str(cm.exception))

    def test_un_agent_tiers_ne_rend_pas(self):
        with self.assertRaises(work.WorkError):
            work.return_to_queue(self.db, self.lot["id"], actor="dev1", cfg=self.cfg)
        self.assertEqual(work.get(self.db, self.lot["id"])["assignee"], "orchestrateur")

    def test_refus_en_revue_nomme_le_geste(self):
        lot = work.add(self.db, title="En revue", app="ameesh", assignee="dev1",
                       actor="orchestrateur")
        work.move(self.db, lot["id"], "build", note="go", actor="dev1")
        work.move(self.db, lot["id"], "qa", note="revue", actor="dev1")
        with self.assertRaises(work.WorkError) as cm:
            work.return_to_queue(self.db, lot["id"], actor="dev1", cfg=self.cfg)
        self.assertIn("ameesh work move %d build" % lot["id"], str(cm.exception))

    def test_refus_bloque_nomme_le_geste(self):
        lot = work.add(self.db, title="Bloqué", app="ameesh", assignee="dev1",
                       actor="orchestrateur")
        work.move(self.db, lot["id"], "blocked", note="attente", actor="dev1")
        with self.assertRaises(work.WorkError) as cm:
            work.return_to_queue(self.db, lot["id"], actor="dev1", cfg=self.cfg)
        self.assertIn("ameesh work move %d intake" % lot["id"], str(cm.exception))
        self.assertNotIn("work wait", str(cm.exception))
        with self.assertRaises(work.WorkError) as cm:
            work.set_external_executor(self.db, lot["id"], "human:bureau",
                                       actor="human:proprio", cfg=self.cfg)
        self.assertIn("ameesh work move %d intake" % lot["id"], str(cm.exception))

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("ameesh.config.load", return_value=self.cfg), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = mesh_cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_assign_clear(self):
        code, out, err = self._cli("work", "assign", str(self.lot["id"]), "--clear",
                                   "--actor", "orchestrateur")
        self.assertEqual(code, 0, err)
        self.assertIn("assignment cleared", out)
        self.assertIn("open decision stays attached", out)
        self.assertIsNone(work.get(self.db, self.lot["id"])["assignee"])
        code, _out, err = self._cli("work", "assign", str(self.lot["id"]), "--clear",
                                    "dev1", "--actor", "orchestrateur")
        self.assertNotEqual(code, 0)
        code, _out, err = self._cli("work", "assign", str(self.lot["id"]),
                                    "--actor", "orchestrateur")
        self.assertNotEqual(code, 0)
        self.assertIn("--clear", err)

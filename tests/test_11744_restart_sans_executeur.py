# SPDX-License-Identifier: AGPL-3.0-only
"""#11744 — `ameesh restart` refuse sans exécuteur vivant ; `list` et
l'état de l'agent disent « sans exécuteur » au lieu de « idle ».

Constat (claude-apps-nexlink #276335) : l'unité `ameesh-runner-agent@...`
de mty-amh-impl-18 avait été arrêtée par `redemarrer` ; `ameesh restart` a
annoncé un succès et `ameesh list` l'affichait « idle » pendant 3 h 25.
"""
from __future__ import annotations

import json
import os
import time

from ameesh import exploitation, progress, registry

from .support import PgTestCase


class RestartSansExecuteurTest(PgTestCase):
    def _brief(self, text: str) -> str:
        path = os.path.join(self.tmp, "brief-11744.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        return path

    def test_restart_sans_executeur_erreur_explicite(self):
        self.register("sans-executeur", "claude", cwd=self.tmp)
        registry.set_session(self.db, "sans-executeur", "session-en-cours")
        proc = self.mesh("restart", "sans-executeur",
                         "--brief", self._brief("Brief neuf."))
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("aucun exécuteur vivant sur %s" % self.cfg.host,
                      proc.stderr + proc.stdout)
        row = registry.get(self.db, "sans-executeur")
        self.assertIsNone(row["restart_requested_ts"])
        self.assertEqual(row["session_id"], "session-en-cours")

    def test_restart_refuse_preuve_perimee(self):
        self.register("executeur-perime", "claude", cwd=self.tmp)
        registry.runner_seen(self.db, self.cfg.host, "runner-test@host",
                             ["executeur-perime"])
        self.db.execute(
            "UPDATE agent_registry SET runner_seen_at = now() - interval '1 hour'"
            " WHERE name = 'executeur-perime'")
        proc = self.mesh("restart", "executeur-perime",
                         "--brief", self._brief("Brief neuf."))
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("aucun exécuteur vivant sur %s" % self.cfg.host,
                      proc.stderr + proc.stdout)
        self.assertIsNone(registry.get(self.db, "executeur-perime")["restart_requested_ts"])

    def test_restart_avec_executeur_vivant_annonce_le_succes(self):
        self.register("executeur-vivant", "claude", cwd=self.tmp)
        registry.runner_seen(self.db, self.cfg.host, "runner-test@host",
                             ["executeur-vivant"])
        proc = self.mesh("restart", "executeur-vivant", "--json",
                         "--brief", self._brief("Brief neuf."))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["applied"])
        row = registry.get(self.db, "executeur-vivant")
        self.assertIsNone(row["restart_requested_ts"])
        self.assertTrue((row["pending_prompt"] or "").startswith("Brief neuf."))

    def test_bail_vivant_compte_comme_executeur(self):
        self.register("bail-vivant", "claude", cwd=self.tmp)
        self.assertIsNotNone(registry.claim(self.db, "bail-vivant",
                                            "runner-test@host", 3600))
        out = exploitation.restart(self.cfg, self.db, "bail-vivant", "Brief neuf.")
        self.assertFalse(out["applied"])
        self.assertTrue(out["notified"])
        self.assertIsNotNone(registry.get(self.db, "bail-vivant")["restart_requested_ts"])

    def test_list_et_etat_distinguent_sans_executeur(self):
        self.register("pas-d-executeur", "claude", cwd=self.tmp)
        self.register("avec-executeur", "claude", cwd=self.tmp)
        registry.runner_seen(self.db, self.cfg.host, "runner-test@host",
                             ["avec-executeur"])
        registry.upsert(self.db, "externe-11744", harness="claude",
                        host=self.cfg.host, mode="externe")

        proc = self.mesh("list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = {line.split()[0]: line for line in proc.stdout.splitlines()
                 if line.strip() and not line.startswith(("NAME ", "items", "wip ", "*"))}
        self.assertIn("sans exécuteur", lines["pas-d-executeur"])
        self.assertNotIn("idle", lines["pas-d-executeur"])
        self.assertIn("idle", lines["avec-executeur"])
        self.assertNotIn("sans exécuteur", lines["avec-executeur"])
        self.assertNotIn("sans exécuteur", lines["externe-11744"])

        proc = self.mesh("list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {row["name"]: row for row in json.loads(proc.stdout)}
        self.assertEqual(rows["pas-d-executeur"]["state"], progress.NO_EXECUTOR_STATE)
        self.assertFalse(rows["pas-d-executeur"]["executor_live"])
        self.assertEqual(rows["avec-executeur"]["state"], "idle")
        self.assertTrue(rows["avec-executeur"]["executor_live"])
        self.assertEqual(rows["externe-11744"]["state"], "idle")

        proc = self.mesh("show", "pas-d-executeur")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("sans exécuteur", proc.stdout)
        self.assertNotIn("status: idle", proc.stdout)
        data = json.loads(self.mesh("show", "pas-d-executeur", "--json").stdout)
        self.assertEqual(data["state"], progress.NO_EXECUTOR_STATE)
        self.assertFalse(data["executor_live"])
        data = json.loads(self.mesh("show", "avec-executeur", "--json").stdout)
        self.assertEqual(data["state"], "idle")
        self.assertTrue(data["executor_live"])

    def test_progress_et_projets_distinguent_sans_executeur(self):
        self.register("prog-sans-executeur", "claude", cwd=self.tmp)
        self.register("prog-executeur", "claude", cwd=self.tmp)
        registry.runner_seen(self.db, self.cfg.host, "runner-test@host",
                             ["prog-executeur"])
        proc = self.mesh("progress", "--json", "--no-versions", "--no-gantt")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        agents = {a["name"]: a for a in json.loads(proc.stdout)["agents"]}
        self.assertEqual(agents["prog-sans-executeur"]["state"],
                         progress.NO_EXECUTOR_STATE)
        self.assertEqual(agents["prog-executeur"]["state"], "idle")

    def test_executor_live_bornes(self):
        now = 1_700_000_000.0
        row = {"host": "ag1", "runner_seen_ts": now - 10.0,
               "runner_seen_host": "ag1", "runner_seen_owner": "runner-a@ag1"}
        self.assertTrue(progress.executor_live(row, now=now))
        self.assertTrue(progress.executor_live(
            dict(row, runner_seen_ts=now - 120.0), now=now))
        for changed in ({"runner_seen_ts": now - 120.1},
                        {"runner_seen_ts": None},
                        {"runner_seen_host": "ag2"},
                        {"runner_seen_owner": ""},
                        {"runner_seen_ts": now + 1.0}):
            with self.subTest(changed=changed):
                self.assertFalse(progress.executor_live(dict(row, **changed), now=now))
        # une session attachée ne prouve pas un exécuteur
        self.assertFalse(progress.executor_live(
            {"host": "ag1", "lease_live": True, "lease_owner": "attach:abc"},
            now=now))

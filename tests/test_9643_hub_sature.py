# SPDX-License-Identifier: AGPL-3.0-only
"""#9643 (diagnostic #5764) : au repos, le coût du mesh ne suit plus le nombre
d'exécuteurs.

Deux balayages étaient payés par CHAQUE passe de CHAQUE runner, sans travail :

- `ameesh_operator_pause_expire(NULL)` : 37,8 M appels à 15 ms (558 ks de
  PostgreSQL) ; la levée est un travail de mesh, pas de runner ;
- la liste des agents arrêtés puis l'agrégat `bool_or` de leurs lots :
  25,4 M appels à 11 ms (279 ks) ; 11 agents `manuel` sans lot sur le hub.

Ici : la fenêtre de contrôle et la sonde d'index des pauses, le verrou de mesh
qui n'en laisse qu'un lever, et la fenêtre du balayage d'arrêts (seulement
quand il n'y a rien à dessaisir). Les chiffres avant/après mesurés sont dans
la note du lot.

Le relevé d'hôte (verrou `host-gate:<hôte>`, ligne par exécuteur) et le
`held_by` sans `to_jsonb` restent au lot frère #9644 : la première tentative
de dédoublonnage du relevé perdait les champs par exécuteur (`runner_id`,
`runner_zombies`, `gate_*`) lus par `hosts.runners()` ; elle a été retirée.
"""
from __future__ import annotations

import time
import types
from unittest import mock

from ameesh import agent_pause, db as db_mod, registry, work
from ameesh import runner as runner_mod

from .support import PgTestCase


class _Base(PgTestCase):
    def agent(self, name, *, status="idle"):
        registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = %s, stop_reason = NULL"
            " WHERE name = %s", (status, name))

    def pause_due(self, name="worker"):
        agent_pause.change(self.db, name, paused=True, reason="maintenance",
                           actor="human:alice", until=time.time() + 600)
        self.db.execute(
            "UPDATE agent_registry SET operator_pause_at = clock_timestamp()"
            " - make_interval(mins => 70),"
            " operator_pause_until = clock_timestamp() - make_interval(secs => 1)"
            " WHERE name = %s", (name,))

    def pass_runner(self, **kw):
        base = dict(db=self.db, cfg=self.cfg, dry_run=False, mediated=False)
        base.update(kw)
        return types.SimpleNamespace(**base)


class PauseWindowTest(_Base):
    """La levée des pauses : une fenêtre par exécuteur, et zéro SQL au repos."""

    def setUp(self):
        super().setUp()
        self.agent("worker")

    def test_two_passes_in_the_window_control_once(self):
        fake = self.pass_runner()
        with mock.patch.object(agent_pause, "expire", return_value=[]) as exp:
            runner_mod.Runner.expire_operator_pauses_once(fake)
            runner_mod.Runner.expire_operator_pauses_once(fake)
            self.assertEqual(exp.call_count, 1)
            fake._operator_pause_next = 0.0     # fenêtre écoulée
            runner_mod.Runner.expire_operator_pauses_once(fake)
            self.assertEqual(exp.call_count, 2)

    def test_idle_pass_probes_the_index_and_never_calls_the_sql_function(self):
        db_mod.TRACE.reset()
        fake = self.pass_runner()
        runner_mod.Runner.expire_operator_pauses_once(fake)
        first = list(db_mod.TRACE.statements)
        self.assertTrue(any("SELECT 1 AS due FROM agent_registry" in s
                            for s in first), first)
        self.assertFalse(any("ameesh_operator_pause_expire(" in s
                             for s in first), first)

        # Dans la fenêtre, la passe ne touche plus la table des pauses.
        db_mod.TRACE.reset()
        runner_mod.Runner.expire_operator_pauses_once(fake)
        again = list(db_mod.TRACE.statements)
        self.assertFalse(any("agent_registry" in s for s in again), again)

    def test_a_due_pause_is_lifted_by_the_next_pass_within_the_minute(self):
        self.pause_due()
        fake = self.pass_runner()
        done = runner_mod.Runner.expire_operator_pauses_once(fake)
        self.assertEqual([r["agent"] for r in done], ["worker"])
        self.assertFalse(registry.get(self.db, "worker")["operator_paused"])

    def test_a_peer_holding_the_mesh_lock_lifts_alone(self):
        self.pause_due()
        # Le banc psql ne garde pas de verrou de session d'une instruction à
        # l'autre : le pair tient le verrou dans une transaction ouverte, ce
        # que fait aussi `operator_pause_expire_due` (`pg_try_advisory_xact_lock`).
        holder = self.connect()
        try:
            with holder.transaction() as tx:
                tx.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended("
                    "current_schema() || ':operator-pause-expire', 0))")
                # Un pair lève : celui-ci sonde, échoue au verrou et n'attend pas.
                self.assertEqual(agent_pause.expire(self.db), [])
                self.assertTrue(registry.get(self.db, "worker")["operator_paused"])
        finally:
            holder.close()
        self.assertEqual([r["agent"] for r in agent_pause.expire(self.db)],
                         ["worker"])
        self.assertFalse(registry.get(self.db, "worker")["operator_paused"])


class StoppedSweepWindowTest(_Base):
    """Le balayage des arrêts ne paye la lecture que s'il y a quelque chose à
    dessaisir ; au repos (le cas du hub), une fois par fenêtre seulement."""

    def test_idle_sweep_reads_once_per_window(self):
        self.agent("dev1")
        self.agent("dev2")
        for name in ("dev1", "dev2"):
            registry.set_status(self.db, name, "stopped", status_text="stopped",
                                stop_reason="manuel")
        fake = self.pass_runner(runner_id="runner-test")
        with mock.patch.object(work, "held_lots",
                               return_value={}) as held:
            runner_mod.Runner.release_stopped_lots_once(fake)
            runner_mod.Runner.release_stopped_lots_once(fake)
            self.assertEqual(held.call_count, 1)
            fake._stopped_lots_next = 0.0
            runner_mod.Runner.release_stopped_lots_once(fake)
            self.assertEqual(held.call_count, 2)

    def test_a_held_lot_is_still_swept_each_pass(self):
        """La fenêtre ne retarde pas un dessaisissement réel (#753)."""
        self.agent("dev1")
        item = work.add(self.db, title="A", app="nexlink")
        work.assign(self.db, item["id"], "dev1", cfg=self.cfg,
                    force="test: fixture #9643")
        registry.set_status(self.db, "dev1", "stopped", status_text="stopped",
                            stop_reason="manuel")
        fake = self.pass_runner(runner_id="runner-test")
        out = runner_mod.Runner.release_stopped_lots_once(fake)
        self.assertEqual([row["id"] for row in out if row.get("id")], [item["id"]])
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])

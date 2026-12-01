# SPDX-License-Identifier: AGPL-3.0-only
"""#9643 (diagnostic #5764) : au repos, le coût du mesh ne suit plus le nombre
d'exécuteurs.

Trois balayages étaient payés par CHAQUE passe de CHAQUE runner, sans travail :

- `ameesh_operator_pause_expire(NULL)` : 37,8 M appels à 15 ms (558 ks de
  PostgreSQL) ; la levée est un travail de mesh, pas de runner ;
- la liste des agents arrêtés puis l'agrégat `bool_or` de leurs lots :
  25,4 M appels à 11 ms (279 ks) ; 11 agents `manuel` sans lot sur le hub ;
- le relevé d'hôte : 45 exécuteurs publiaient 45 fois la même lecture et
  sérialisaient sur `host-gate:<hôte>` (jusqu'à 1,9 s d'attente).

Ici : la fenêtre de contrôle et la sonde d'index des pauses, le verrou de mesh
qui n'en laisse qu'un lever, la fenêtre du balayage d'arrêts (seulement quand
il n'y a rien à dessaisir), le relevé frais d'un pair, et la lecture de phase
sans `to_jsonb`. Les chiffres avant/après mesurés sont dans la note du lot.
"""
from __future__ import annotations

import dataclasses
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


class HeldLotsReadTest(_Base):
    """`held_by` lit la colonne de phase, pas la ligne sérialisée en JSON."""

    def test_phase_is_read_from_the_column(self):
        self.agent("dev1")
        item = work.add(self.db, title="A", app="nexlink")
        work.assign(self.db, item["id"], "dev1", cfg=self.cfg,
                    force="test: fixture #9643")
        db_mod.TRACE.reset()
        work.held_lots(self.db, ["dev1"])     # chauffe la sonde de colonne
        work.held_lots(self.db, ["dev1"])
        last = db_mod.TRACE.statements[-1]
        self.assertIn("work_items.legacy_state", last)
        self.assertNotIn("to_jsonb", last)


class FreshHostReadingTest(_Base):
    """Les exécuteurs d'un hôte partagent le relevé ; un pair frais dispense
    de collecter et de reprendre `host-gate`."""

    def reading(self, age_s=0.0):
        self.db.execute("DELETE FROM host_resources")
        self.db.execute(
            "INSERT INTO host_resources (host, sampled_at)"
            " VALUES (%s, clock_timestamp() - make_interval(secs => %s))",
            (self.cfg.host, float(age_s)))

    def helper_runner(self, **kw):
        cfg = dataclasses.replace(self.cfg, resource_interval=60.0)
        base = dict(cfg=cfg, host=self.cfg.host, once=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def test_a_fresh_peer_reading_is_reused(self):
        self.reading(age_s=0)
        reading = runner_mod.Runner._fresh_host_reading(
            self.helper_runner(), self.db)
        self.assertIsNotNone(reading)
        self.assertEqual(reading["host"], self.cfg.host)

    def test_a_stale_reading_is_collected_again(self):
        self.reading(age_s=65.0)      # > 0,75 × 60 s
        self.assertIsNone(runner_mod.Runner._fresh_host_reading(
            self.helper_runner(), self.db))

    def test_once_and_disabled_intervals_always_collect(self):
        self.reading(age_s=0)
        self.assertIsNone(runner_mod.Runner._fresh_host_reading(
            self.helper_runner(once=True), self.db))
        cfg = dataclasses.replace(self.cfg, resource_interval=0.0)
        self.assertIsNone(runner_mod.Runner._fresh_host_reading(
            self.helper_runner(cfg=cfg), self.db))

    def test_resource_once_skips_the_collect_and_the_gate(self):
        fresh = {"host": self.cfg.host, "sampled_ts": time.time()}
        fake = types.SimpleNamespace(
            db=self.db, cfg=self.cfg, dry_run=False, mediated=False,
            host=self.cfg.host, host_gate=None,
            _pod_supervisor=lambda: False,
            _fresh_host_reading=lambda db: fresh,
            housekeeping_policy=lambda: None)
        scoped = types.SimpleNamespace(close=lambda: None)
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=scoped), \
                mock.patch.object(runner_mod.Runner, "host_lifecycle_once") as life, \
                mock.patch("ameesh.resources.collect") as collect:
            out = runner_mod.Runner.resource_once.__wrapped__(fake)
        self.assertIs(out, fresh)
        collect.assert_not_called()
        life.assert_called_once()

    def test_resource_once_collects_when_no_peer_is_fresh(self):
        reading = {"host": self.cfg.host, "sampled_ts": time.time()}
        fake = types.SimpleNamespace(
            db=self.db, cfg=self.cfg, dry_run=False, mediated=False,
            host=self.cfg.host, host_gate=None,
            _pod_supervisor=lambda: False,
            _fresh_host_reading=lambda db: None,
            housekeeping_policy=lambda: None)
        scoped = types.SimpleNamespace(close=lambda: None)
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=scoped), \
                mock.patch.object(runner_mod.Runner, "host_lifecycle_once"), \
                mock.patch("ameesh.resources.collect",
                           return_value=reading) as collect:
            out = runner_mod.Runner.resource_once.__wrapped__(fake)
        self.assertIs(out, reading)
        collect.assert_called_once()

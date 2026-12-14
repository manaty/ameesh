# SPDX-License-Identifier: AGPL-3.0-only
"""#10506 — la désignation automatique ne retient qu'un agent au runner vivant.

Constat : le 14/12 à 11:21Z, la désignation automatique de #10492 a retenu
codex1 alors que son hôte ne servait plus son exécuteur (sa preuve de vie
`runner_seen_at` était vieille de deux jours), d'où un SLO P1 dépassé. L'hôte
servait neuf autres agents : un contrôle « l'hôte a au moins un runner vivant »
n'aurait rien attrapé.

La preuve est portée **sur la ligne de l'agent** : `runner_seen_at` frais
dans la fenêtre `2 × max(60 s, poll, runner_liveness_interval)`,
`runner_seen_host == host` et `runner_seen_owner` non vide. Une preuve
absente, périmée, d'un autre hôte ou illisible rend le candidat indisponible
— et un siège manuel ne couvre plus le gel.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import review_designation as rd
from ameesh import registry
from ameesh import review_designation_activation as act
from ameesh import review_exclusion, work
from ameesh.work_reviewers import designated

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture, register_agent

FAMILIES = ("claude", "codex", "deepseek")
NOW = 1_800_000_000.0


def row(name, *, host="ag1", seen=None, seen_host=None, owner="runner",
        harness="claude", status="idle"):
    return {"name": name, "team": "ameesh", "harness": harness,
            "session_harness": "", "status": status, "mode": "execute",
            "status_text": "", "capabilities": ["read", "report-drift", "propose"],
            "roles": ["implementation"], "host": host,
            "runner_seen_ts": seen, "runner_seen_host": seen_host,
            "runner_seen_owner": owner}


class RunnerLivenessProofTest(unittest.TestCase):
    """La preuve de vie, sans base : les bornes exactes et les refus."""

    def liveness(self, window=120.0, now=NOW):
        return rd.RunnerLiveness(now=now, window_s=window)

    def test_fresh_proof_on_the_agents_host_is_live(self):
        live = self.liveness()
        self.assertTrue(rd.has_live_runner(
            row("r1", seen=NOW - 60.0, seen_host="ag1"), liveness=live))
        # La borne exacte de la fenêtre (deux passages de relevé) passe.
        self.assertTrue(rd.has_live_runner(
            row("r1", seen=NOW - 120.0, seen_host="ag1"), liveness=live))

    def test_stale_missing_mismatched_future_or_ownerless_proof_is_refused(self):
        live = self.liveness()
        cases = {
            "stale": row("r1", seen=NOW - 120.1, seen_host="ag1"),
            "missing_ts": row("r1", seen=None, seen_host="ag1"),
            "missing_host": row("r1", seen=NOW - 10.0, seen_host=None),
            "other_host": row("r1", seen=NOW - 10.0, seen_host="ag2"),
            "missing_owner": row("r1", seen=NOW - 10.0, seen_host="ag1", owner=""),
            "future": row("r1", seen=NOW + 10.0, seen_host="ag1"),
            "unreadable": row("r1", seen="not-a-number", seen_host="ag1"),
            "no_host": row("r1", host="", seen=NOW - 10.0, seen_host=""),
        }
        for label, candidate in cases.items():
            with self.subTest(case=label):
                self.assertFalse(rd.has_live_runner(candidate, liveness=live))

    def test_a_live_runner_elsewhere_does_not_rescue_a_stale_agent(self):
        # Les deux agents sont sur le même hôte : seule la preuve de la ligne
        # compte (cas #10492, neuf autres runners vivants sur AG1).
        live = self.liveness()
        rows = [row("r1", seen=NOW - 3 * 86400.0, seen_host="ag1"),
                row("r2", seen=NOW - 5.0, seen_host="ag1", harness="codex")]
        self.assertFalse(rd.has_live_runner(rows[0], liveness=live))
        self.assertTrue(rd.has_live_runner(rows[1], liveness=live))

    def test_candidates_filtered_by_runner_liveness(self):
        live = self.liveness()
        rows = [row("r1", seen=NOW - 3 * 86400.0, seen_host="ag1"),
                row("r2", seen=NOW - 5.0, seen_host="ag1", harness="codex"),
                row("r3", seen=NOW - 5.0, seen_host="ag1")]
        pool = rd.candidates_from_registry(rows, families=FAMILIES,
                                           project="ameesh", runner_liveness=live)
        self.assertEqual([c.name for c in pool if c.available], ["r2", "r3"])
        picked = rd.select(families=FAMILIES, required=2,
                           authors=[{"name": "a", "family": "deepseek"}],
                           candidates=pool)
        self.assertEqual(picked["state"], rd.DESIGNATED)
        self.assertEqual(sorted(r["name"] for r in picked["reviewers"]), ["r2", "r3"])

    def test_a_family_with_only_a_stale_runner_waits(self):
        live = self.liveness()
        rows = [row("r1", seen=NOW - 3 * 86400.0, seen_host="ag1"),
                row("r2", seen=NOW - 5.0, seen_host="ag1", harness="codex")]
        pool = rd.candidates_from_registry(rows, families=FAMILIES,
                                           project="ameesh", runner_liveness=live)
        picked = rd.select(families=FAMILIES, required=2,
                           authors=[{"name": "a", "family": "deepseek"}],
                           candidates=pool)
        self.assertEqual(picked["state"], rd.WAITING)
        self.assertEqual([r["name"] for r in picked["reviewers"]], ["r2"])

    def test_is_available_applies_the_proof_only_when_supplied(self):
        row_stale = row("r1", seen=NOW - 3 * 86400.0, seen_host="ag1")
        self.assertTrue(rd.is_available(row_stale))
        self.assertFalse(rd.is_available(row_stale, runner_liveness=self.liveness()))

    def test_refresh_under_lock_drops_a_candidate_that_lost_its_runner(self):
        live = self.liveness()
        candidates = [rd.Candidate("r1", "claude"),
                      rd.Candidate("r2", "codex")]
        listing = [row("r1", seen=NOW - 5.0, seen_host="ag1"),
                   row("r2", seen=NOW - 5.0, seen_host="ag2")]
        refreshed = act._refresh_runner_candidates(candidates, listing, live)
        self.assertEqual({c.name: c.available for c in refreshed},
                         {"r1": True, "r2": False})
        # Un candidat disparu du registre relu est écarté par doute.
        gone = act._refresh_runner_candidates(candidates, listing[:1], live)
        self.assertEqual({c.name: c.available for c in gone},
                         {"r1": True, "r2": False})


class RunnerLivenessDesignationTest(_ActivationFixture, PgTestCase):
    """La désignation réelle au gel : le runner de l'hôte est celui de l'agent."""

    def _add_reviewer(self, name, harness="claude"):
        register_agent(self.db, name, harness=harness, host=self.cfg.host,
                       cwd=self.repo.root, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET team = 'ameesh' WHERE name = %s", (name,))

    def _stale(self, name):
        self.db.execute(
            "UPDATE agent_registry SET runner_seen_at = clock_timestamp()"
            " - interval '2 days' WHERE name = %s", (name,))

    def _clear_proof(self, name):
        self.db.execute(
            "UPDATE agent_registry SET runner_seen_at = NULL,"
            " runner_seen_host = NULL, runner_seen_owner = NULL WHERE name = %s",
            (name,))

    def test_stale_runner_on_a_live_host_falls_back_to_the_live_same_family(self):
        # Reproduction de #10492 : r1 est sur l'hôte qui sert toujours r2,
        # mais sa propre preuve de vie est périmée. r3 (même famille) prend
        # le siège ; r1 n'est ni désigné ni relancé.
        self._add_reviewer("r3", "claude")
        self._stale("r1")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r2", "r3"])
        self.assertNotIn("r1", [m["recipient"] for m in self.mailbox()])

    def test_missing_runner_proof_is_not_a_candidate(self):
        self._add_reviewer("r3", "claude")
        self._clear_proof("r1")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r2", "r3"])

    def test_runner_proof_from_another_host_is_not_a_candidate(self):
        self._add_reviewer("r3", "claude")
        self.db.execute(
            "UPDATE agent_registry SET runner_seen_host = 'other-host'"
            " WHERE name = 'r1'")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r2", "r3"])

    def test_a_family_with_only_a_stale_runner_waits_without_designating_it(self):
        self._stale("r1")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual([r["name"] for r in out["reviewers"]], ["r2"])
        self.assertEqual(out["missing"], 1)
        self.assertNotIn("r1", [m["recipient"] for m in self.mailbox()])

    def test_a_stale_manual_seat_does_not_cover_the_freeze(self):
        self._add_reviewer("r3", "claude")
        self._stale("r1")
        listing = [r for r in registry.overview(self.db)
                   if r["name"] in ("r1", "r3")]
        db_now = self.db.query(
            "SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
        live = rd.RunnerLiveness(now=db_now, window_s=120.0)
        seats = act._manual_seats(
            ["r1"], listing,
            [{"name": "author", "family": "deepseek"}], FAMILIES,
            runner_liveness=live)
        self.assertEqual(seats, [])
        fresh = act._manual_seats(
            ["r3"], listing,
            [{"name": "author", "family": "deepseek"}], FAMILIES,
            runner_liveness=live)
        self.assertEqual([seat["name"] for seat in fresh], ["r3"])

    def test_a_local_clock_ahead_by_90s_keeps_a_fresh_proof(self):
        real_time = time.time
        with mock.patch("time.time", side_effect=lambda: real_time() + 90.0):
            live = act._runner_liveness(self.cfg, self.db)
            db_now = self.db.query(
                "SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
            self.assertLess(abs(live.now - db_now), 5.0)
            _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r1", "r2"])

    def test_a_local_clock_late_by_90s_keeps_a_fresh_proof(self):
        real_time = time.time
        with mock.patch("time.time", side_effect=lambda: real_time() - 90.0):
            live = act._runner_liveness(self.cfg, self.db)
            db_now = self.db.query(
                "SELECT extract(epoch from clock_timestamp())::float8 AS ts")[0]["ts"]
            self.assertLess(abs(live.now - db_now), 5.0)
            _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(sorted(r["name"] for r in out["reviewers"]),
                         ["r1", "r2"])

    def test_a_manual_seat_of_an_excluded_family_does_not_cover_the_freeze(self):
        self.four_families()
        work.move(self.db, self.lot, "qa")
        work.designate_reviewer(self.cfg, self.db, self.lot, "r2",
                                actor="human:smichea")
        review_exclusion.set_families(
            self.cfg, self.db, self.lot, ["codex"],
            reason="lot confidentiel", actor="human:smichea")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual([r["name"] for r in out["reviewers"]], ["r1"])
        self.assertEqual(set(designated(work.get(self.db, self.lot))), {"r1", "r2"})

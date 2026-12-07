# SPDX-License-Identifier: AGPL-3.0-only
"""#9770 — profil d'exécutant : modèle + effort de raisonnement par tour.

Le couple modèle/effort d'un agent est le profil qui portera les mesures
d'estimation (latence, taux de blocage) ; un humain garde un profil par
personne, un relecteur un profil distinct. L'effort est écrit sur
`turn_costs.effort` au tour et porté par le marqueur comptable pour qu'une
réparation par un autre worker écrive la même ligne.

Tests purs de `profile_key`, puis sur Postgres réel : migration additive,
écriture et lecture de l'effort, marqueur, compatibilité avec un écrivain
N-1 et avec un serveur médié d'avant le contrat 1.22.
"""
from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import cost as cost_mod, db as db_mod, estimates, registry, storage

from .support import PgTestCase


class ProfileKeyTest(unittest.TestCase):
    """Le profil se lit, il ne se devine pas."""

    def test_agent_model_and_effort(self):
        self.assertEqual(
            estimates.profile_key({"agent": "a", "model": "deepseek-flash",
                                   "effort": "high"}),
            "deepseek-flash/high")

    def test_missing_effort_is_unknown_never_the_registry_current_value(self):
        self.assertEqual(
            estimates.profile_key({"agent": "a", "model": "deepseek-flash"}),
            "deepseek-flash/?")
        # La valeur courante du registre, si elle est présente dans la ligne,
        # ne prouve pas ce que le tour a reçu : elle n'est jamais lue.
        self.assertEqual(
            estimates.profile_key({"agent": "a", "model": "deepseek-flash",
                                   "effort": "", "current_effort": "max"}),
            "deepseek-flash/?")

    def test_missing_model_keeps_the_hole_visible(self):
        self.assertEqual(estimates.profile_key({"agent": "a", "effort": "max"}),
                         "?/max")
        self.assertEqual(estimates.profile_key({}), "?/?")
        self.assertEqual(estimates.profile_key(None), "?/?")

    def test_effective_values_are_the_fallback(self):
        self.assertEqual(
            estimates.profile_key({"model_effective": "opus-5.5",
                                   "effort_effective": "medium"}),
            "opus-5.5/medium")

    def test_requested_values_are_read_for_an_assigned_row(self):
        self.assertEqual(
            estimates.profile_key({"assignee": "a", "model_requested": "gpt-5",
                                   "effort_requested": "max"}),
            "gpt-5/max")

    def test_human_is_one_profile_per_person(self):
        self.assertEqual(estimates.profile_key("human:smichea"), "human:smichea")
        self.assertEqual(
            estimates.profile_key({"agent": "human:smichea", "model": "x"}),
            "human:smichea")
        self.assertEqual(estimates.profile_key({"human_id": 7}), "human:7")
        self.assertEqual(estimates.profile_key({"human": "smichea"}), "human:smichea")

    def test_human_flag_without_identity_never_invents_true(self):
        self.assertEqual(estimates.profile_key({"human": True}), "human:?")
        self.assertEqual(
            estimates.profile_key({"human": True, "human_id": "smichea"}),
            "human:smichea")
        self.assertEqual(
            estimates.profile_key({"human": True, "assignee": "human:smichea"}),
            "human:smichea")
        self.assertEqual(
            estimates.profile_key({"human": False, "model": "m", "effort": "low"}),
            "m/low")

    def test_reviewer_profile_is_distinct(self):
        base = {"assignee": "a", "model": "opus-5.5", "effort": "high"}
        self.assertEqual(estimates.profile_key(dict(base, role="relecture")),
                         "opus-5.5/high#relecture")
        self.assertEqual(estimates.profile_key(dict(base, roles=["reviewer"])),
                         "opus-5.5/high#relecture")
        self.assertEqual(estimates.profile_key(dict(base, reviewer=True)),
                         "opus-5.5/high#relecture")
        self.assertEqual(estimates.profile_key(base), "opus-5.5/high")

    def test_reviewer_aliases_follow_the_canon(self):
        from ameesh import review_designation
        self.assertEqual(estimates._REVIEWER_ROLES,
                         review_designation.REVIEWER_ROLES)

    def test_reviewer_role_is_not_a_prefix_match(self):
        base = {"model": "m", "effort": "low"}
        self.assertEqual(estimates.profile_key(dict(base, roles=["relecture-2"])),
                         "m/low")
        self.assertEqual(estimates.profile_key(dict(base, role="auteur")), "m/low")

    def test_object_rows_are_accepted(self):
        row = SimpleNamespace(agent="a", model="deepseek-flash", effort="max")
        self.assertEqual(estimates.profile_key(row), "deepseek-flash/max")

    def test_plain_agent_name_has_no_invented_profile(self):
        self.assertEqual(estimates.profile_key("mty-amh-qa-01"), "?/?")


class StorageTest(PgTestCase):
    def test_migration_adds_the_turn_effort(self):
        rows = self.db.query(
            "SELECT table_name, data_type FROM information_schema.columns"
            " WHERE table_schema = current_schema()"
            " AND table_name IN ('turn_costs', 'spend_pending')"
            " AND column_name = 'effort' ORDER BY table_name")
        self.assertEqual([(r["table_name"], r["data_type"]) for r in rows],
                         [("spend_pending", "text"), ("turn_costs", "text")])

    def test_migration_adds_the_marker_identity_for_effort(self):
        rows = self.db.query(
            "SELECT data_type FROM information_schema.columns"
            " WHERE table_schema = current_schema()"
            " AND table_name = 'spend_pending' AND column_name = 'effort_at'")
        self.assertEqual([r["data_type"] for r in rows],
                         ["timestamp with time zone"])

    def _insert(self, effort="high", *, agent="profiled", usd=1.25):
        storage.of(self.db).turn_costs.insert(
            agent=agent, harness="deepseek", turn="t1", model="deepseek-flash",
            session="s1", usd=usd, input_tokens=10, cached_input_tokens=0,
            output_tokens=5, cum_usd=None, cum_input_tokens=None,
            cum_cached_input_tokens=None, cum_output_tokens=None,
            effort=effort)

    def test_insert_writes_the_effort_beside_the_model(self):
        self._insert("high")
        row = storage.of(self.db).turn_costs.ledger()[-1]
        self.assertEqual(row["effort"], "high")
        work_item = self.db.query(
            "SELECT work_item_id, effort FROM turn_costs ORDER BY id DESC LIMIT 1")[0]
        self.assertIsNone(work_item["work_item_id"])
        self.assertEqual(work_item["effort"], "high")

    def test_unknown_effort_is_written_null(self):
        self._insert(None)
        self.assertIsNone(storage.of(self.db).turn_costs.ledger()[-1]["effort"])

    def test_ledger_reads_an_old_writer_row(self):
        self.previous_insert(
            "turn_costs",
            {"agent": "old", "harness": "deepseek", "usd": 1.0},
            added=("effort",))
        self.assertIsNone(storage.of(self.db).turn_costs.ledger()[-1]["effort"])

    def test_operations_turns_exposes_effort(self):
        self._insert("max")
        rows = storage.of(self.db).operations.turns(
            agent="profiled", since_s=3600, limit=10)
        self.assertEqual(rows[0]["effort"], "max")

    def test_marker_carries_and_returns_effort(self):
        self.assertTrue(registry.pending_spend_put(
            self.db, "profiled", 0, "tour", "", effort="high"))
        marker = registry.pending_spend_get(self.db, "profiled")
        self.assertEqual(marker["effort"], "high")
        registry.pending_spend_clear(self.db, "profiled")

    def test_marker_reads_an_old_writer_row(self):
        self.previous_insert(
            "spend_pending",
            {"agent": "profiled", "start_index": 0, "turn": "tour", "model": ""},
            added=("effort", "effort_at"))
        marker = registry.pending_spend_get(self.db, "profiled")
        self.assertIsNotNone(marker)
        self.assertIsNone(marker["effort"])
        registry.pending_spend_clear(self.db, "profiled")

    def test_new_writer_replacement_replaces_or_clears_effort(self):
        self.assertTrue(registry.pending_spend_put(
            self.db, "rewritten", 0, "tour-a", "", effort="high"))
        self.assertTrue(registry.pending_spend_put(
            self.db, "rewritten", 1, "tour-b", ""))
        self.assertIsNone(registry.pending_spend_get(
            self.db, "rewritten")["effort"])
        self.assertTrue(registry.pending_spend_put(
            self.db, "rewritten", 2, "tour-c", "", effort="low"))
        self.assertEqual(registry.pending_spend_get(
            self.db, "rewritten")["effort"], "low")
        registry.pending_spend_clear(self.db, "rewritten")

    def test_old_writer_replacement_does_not_lend_its_effort(self):
        """N-1 : l'`ON CONFLICT` d'avant 0638 remplace le marqueur sans
        `effort` ni `effort_at` ; le nouveau lecteur ne doit pas hériter de
        l'effort du tour précédent."""
        self.assertTrue(registry.pending_spend_put(
            self.db, "replaced", 0, "tour-a", "", effort="high"))
        self.previous_write(
            _OLD_PENDING_SPEND_PUT_GET,
            ("replaced", 1, "tour-b", "", None, None, None,
             "replaced", 1),
            added=("effort", "effort_at"))
        marker = registry.pending_spend_get(self.db, "replaced")
        self.assertEqual(marker["start"], 1)
        self.assertEqual(marker["turn"], "tour-b")
        self.assertIsNone(marker["effort"])
        registry.pending_spend_clear(self.db, "replaced")


#: `pending_spend.put_get` d'avant #9770 (contrat 1.21) : le marqueur porte
#: l'attribution, mais ni `effort` ni `effort_at`.
_OLD_PENDING_SPEND_PUT_GET = """
INSERT INTO spend_pending (agent, start_index, turn, model, work_item_id,
                           turn_id, attribution, attribution_at,
                           spend_key, created_at)
VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, now(),
        %s || ':' || %s || ':' ||
        to_char(now() at time zone 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        now())
ON CONFLICT (agent) DO UPDATE SET
    start_index  = excluded.start_index,
    turn         = excluded.turn,
    model        = excluded.model,
    work_item_id = excluded.work_item_id,
    turn_id      = excluded.turn_id,
    attribution  = excluded.attribution,
    attribution_at = excluded.attribution_at,
    spend_key    = excluded.spend_key,
    resident_usage = null,
    created_at   = now()
"""


class OldServerCompatTest(unittest.TestCase):
    """Un serveur 1.21 refuse `effort` : le tour part quand même."""

    def _row(self, name="a"):
        return {"agent": name, "start_index": 0, "turn": "tour", "model": "",
                "created_at": "2026-12-04T00:00:00.000000Z", "created_ts": 0.0,
                "spend_key": None, "ledger_key": None, "ledger_ambiguous": False,
                "work_item_id": None, "turn_id": None, "attribution": None,
                "effort": None, "resident_usage": None}

    def _old_api(self, error, *, rejects=("effort",), put_get=False):
        calls = []

        def write(*args, **kwargs):
            calls.append(dict(kwargs))
            if any(name in kwargs for name in rejects):
                raise error
            return True

        def write_get(*args, **kwargs):
            write(*args, **kwargs)
            return self._row()

        api = SimpleNamespace(put=write, get=lambda name: self._row(name))
        if put_get:
            api.put_get = write_get
        return api, calls

    def _run(self, api, method, effort):
        fake = SimpleNamespace(pending_spend=api)
        with mock.patch.object(registry.storage, "of", return_value=fake), \
                mock.patch("ameesh.agent_names.resolve",
                           side_effect=lambda name, **kw: name):
            if method == "put":
                return registry.pending_spend_put(
                    None, "a", 0, "tour", "", effort=effort)
            return registry.pending_spend_begin(
                None, "a", 0, "tour", "", effort=effort)

    def test_unknown_effort_is_omitted_when_none(self):
        api, calls = self._old_api(TypeError(
            "put() got an unexpected keyword argument 'effort'"))
        self.assertTrue(self._run(api, "put", None))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("effort", calls[0])

    def test_put_with_effort_falls_back(self):
        api, calls = self._old_api(db_mod.DbError(
            "bad_args (400) : pending_spend.put : paramètre inconnu effort"))
        self.assertTrue(self._run(api, "put", "high"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("effort", calls[1])

    def test_begin_with_effort_falls_back(self):
        api, calls = self._old_api(db_mod.DbError(
            "bad_args (400) : pending_spend.put : paramètre inconnu effort"))
        marker = self._run(api, "begin", "high")
        self.assertEqual(marker["agent"], "a")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("effort", calls[1])

    def test_put_get_with_effort_falls_back(self):
        api, calls = self._old_api(db_mod.DbError(
            "bad_args (400) : pending_spend.put_get : paramètre inconnu effort"),
            put_get=True)
        marker = self._run(api, "begin", "high")
        self.assertEqual(marker["agent"], "a")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("effort", calls[1])

    def test_a_server_without_attribution_nor_effort_still_gets_the_marker(self):
        api, calls = self._old_api(db_mod.DbError(
            "bad_args (400) : pending_spend.put : paramètre inconnu"),
            rejects=("effort", "attribution"))
        fake = SimpleNamespace(pending_spend=api)
        with mock.patch.object(registry.storage, "of", return_value=fake), \
                mock.patch("ameesh.agent_names.resolve",
                           side_effect=lambda name, **kw: name):
            self.assertTrue(registry.pending_spend_put(
                None, "a", 0, "tour", "", attribution={"source": "contoso"},
                effort="high"))
        self.assertEqual(len(calls), 3)
        self.assertNotIn("effort", calls[-1])
        self.assertNotIn("attribution", calls[-1])

    def test_a_real_failure_is_not_swallowed(self):
        api, _ = self._old_api(db_mod.DbError("connexion perdue"))
        with self.assertRaises(db_mod.DbError):
            self._run(api, "put", "high")


class TurnCostFallbackTest(unittest.TestCase):
    """Le grand livre perd l'effort, jamais le tour (serveur 1.21)."""

    def _book(self):
        return cost_mod.CostBook(
            state_dir=tempfile.mkdtemp(prefix="ameesh-9770-"), db=object())

    def test_effort_is_omitted_when_none(self):
        calls = []
        fake = SimpleNamespace(turn_costs=SimpleNamespace(
            insert=lambda **kw: calls.append(dict(kw))))
        with mock.patch.object(cost_mod.storage, "of", return_value=fake):
            self._book()._insert_turn_cost(agent="a1", spend_key="k")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("effort", calls[0])

    def test_old_server_bad_args_retries_without_effort(self):
        calls = []

        def insert(**kw):
            calls.append(dict(kw))
            if "effort" in kw:
                raise db_mod.DbError(
                    "bad_args (400) : turn_costs.insert : paramètre inconnu effort")

        fake = SimpleNamespace(turn_costs=SimpleNamespace(insert=insert))
        with mock.patch.object(cost_mod.storage, "of", return_value=fake):
            self._book()._insert_turn_cost(agent="a1", spend_key="k",
                                           effort="high")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("effort", calls[1])

    def test_a_real_failure_is_not_swallowed(self):
        def insert(**kw):
            raise db_mod.DbError("connexion perdue")

        fake = SimpleNamespace(turn_costs=SimpleNamespace(insert=insert))
        with mock.patch.object(cost_mod.storage, "of", return_value=fake):
            with self.assertRaises(db_mod.DbError):
                self._book()._insert_turn_cost(agent="a1", effort="high")


if __name__ == "__main__":
    unittest.main()

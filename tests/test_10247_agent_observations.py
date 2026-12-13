# SPDX-License-Identifier: AGPL-3.0-only
"""#10247 (manaty/ameesh#7347): `team`, the declared session policy and the
batch observation `ameesh-agent-observations/1`.

A consumer reads `team`, `fresh_session` and `failure_wait_min` of several
agents in one call: one repeatable-read read-only transaction, one
`observed_ts`, one document per known agent, one error per unknown name, and
no partial batch after a read failure. The single-agent document only gains
the additive `profile.team` and `policy`.
"""
from __future__ import annotations

import dataclasses
import json
import os
from unittest import mock

from ameesh import agent_observation, serve

from . import test_7670_agent_observation as base
from .support import PgTestCase
from .test_l159a_capacity_guard import errors as schema_errors


class BatchObservationTest(PgTestCase):

    # the E1b fixtures, without inheriting (and re-running) their tests
    agent = base.AgentObservationTest.agent
    observe = base.AgentObservationTest.observe

    def setUp(self):
        super().setUp()
        for table in ("canon_state", "account_reservations", "account_budgets",
                      "turn_costs", "spend_pending", "agent_name_resolutions",
                      "sandbox_turns", "turn_resources"):
            self.db.execute("DELETE FROM " + table)

    def batch(self, *names, **cfg):
        values = {"host": base.HOST}
        values.update(cfg)
        return agent_observation.observe_many(
            self.db, list(names), cfg=dataclasses.replace(self.cfg, **values))

    def policy(self, name, value):
        self.db.execute(
            "UPDATE agent_registry SET declared_policy = %s::jsonb"
            " WHERE name = %s",
            (None if value is None else json.dumps(value), name))

    # -- team ---------------------------------------------------------------

    def test_team_present_or_absent(self):
        self.agent("with-team", team="docs")
        self.agent("no-team", team=None)
        with_team = self.observe("with-team")
        self.assertEqual(with_team["profile"]["team"], "docs")
        self.assertNotIn("team", with_team["missing"])
        without = self.observe("no-team")
        self.assertIsNone(without["profile"]["team"])
        self.assertIn("team", without["missing"])

    # -- policy -------------------------------------------------------------

    def test_fresh_session_true_false_absent(self):
        self.agent("fresh")
        self.policy("fresh", {"fresh_session": True,
                              "session_policy": "jamais"})
        self.agent("stale")
        self.policy("stale", {"fresh_session": False})
        self.agent("none")
        self.policy("none", None)
        self.agent("other")
        self.policy("other", {"session_policy": "auto"})

        fresh = self.observe("fresh")["policy"]
        self.assertIs(fresh["declared"]["fresh_session"], True)
        self.assertEqual(fresh["declared"]["session_policy"], "jamais")
        self.assertIs(fresh["fresh_session"], True)

        stale = self.observe("stale")["policy"]
        self.assertIs(stale["declared"]["fresh_session"], False)
        self.assertIs(stale["fresh_session"], False)

        for name in ("none", "other"):
            with self.subTest(name=name):
                policy = self.observe(name)["policy"]
                # absent stays null, never a declared `false`
                self.assertIsNone(policy["declared"]["fresh_session"])
                self.assertIs(policy["fresh_session"], False)
        self.assertEqual(self.observe("none")["policy"]["declared"], {
            "session_policy": None, "fresh_session": None,
            "context_max_tokens": None, "failure_wait_min": None})

    def test_failure_wait_min_declared_and_effective(self):
        self.agent("waits")
        self.policy("waits", {"failure_wait_min": 120,
                              "context_max_tokens": 80000})
        policy = self.observe("waits", failure_backoff_max=300.0)["policy"]
        self.assertEqual(policy["declared"]["failure_wait_min"], 120)
        self.assertEqual(policy["declared"]["context_max_tokens"], 80000)
        self.assertEqual(policy["failure_wait_min"], 120.0)
        # the declared floor never pierces the executor's ceiling
        capped = self.observe("waits", failure_backoff_max=60.0)["policy"]
        self.assertEqual(capped["declared"]["failure_wait_min"], 120)
        self.assertEqual(capped["failure_wait_min"], 60.0)

        self.agent("plain")
        plain = self.observe("plain")["policy"]
        self.assertIsNone(plain["declared"]["failure_wait_min"])
        self.assertEqual(plain["failure_wait_min"], 0.0)

        # off the agent's host the ceiling is unknown: null, never zero
        off = self.observe("waits", host="elsewhere")
        self.assertEqual(off["policy"]["declared"]["failure_wait_min"], 120)
        self.assertIsNone(off["policy"]["failure_wait_min"])
        self.assertIn("limits", off["missing"])

    def test_malformed_stored_policy_declares_nothing(self):
        self.agent("odd")
        self.policy("odd", {"fresh_session": "yes", "failure_wait_min": True,
                            "context_max_tokens": "big", "pending_prompt": "X"})
        policy = self.observe("odd")["policy"]
        self.assertEqual(policy["declared"], {
            "session_policy": None, "fresh_session": None,
            "context_max_tokens": None, "failure_wait_min": None})
        self.assertIs(policy["fresh_session"], False)
        self.assertEqual(policy["failure_wait_min"], 0.0)

    # -- the single-agent document -------------------------------------------

    def test_single_document_is_only_extended(self):
        self.agent("obs", team="docs")
        document = json.loads(json.dumps(self.observe("obs")))
        self.assertEqual(schema_errors(
            serve.SCHEMAS["ameesh-agent-observation/1"], document), [])
        self.assertEqual(set(document), {
            "schema", "observed_ts", "agent", "profile", "admission", "canon",
            "host", "placement", "lease", "limits", "policy", "budget",
            "native", "missing"})
        self.assertEqual(document["schema"], "ameesh-agent-observation/1")
        self.assertEqual(set(document["profile"]), {
            "responsible", "team", "host", "harness", "model", "provider",
            "credential_mode", "capabilities", "canon", "canon_ref",
            "session"})

    # -- the batch -----------------------------------------------------------

    def test_batch_of_two_agents_with_an_unknown(self):
        self.agent("doc-a", team="docs")
        self.policy("doc-a", {"fresh_session": True, "failure_wait_min": 30})
        self.agent("doc-b", team=None)
        document = self.batch("doc-a", "nobody", "doc-b", "doc-a")
        document = json.loads(json.dumps(document))
        self.assertEqual(schema_errors(
            serve.SCHEMAS["ameesh-agent-observations/1"], document), [])
        self.assertEqual(document["schema"], "ameesh-agent-observations/1")
        self.assertEqual(document["requested"], ["doc-a", "nobody", "doc-b"])
        self.assertEqual([item["agent"]["name"] for item in document["agents"]],
                         ["doc-a", "doc-b"])
        self.assertEqual(document["errors"],
                         [{"agent": "nobody", "code": "unknown_agent"}])
        # one snapshot: every document carries the batch instant
        self.assertEqual({item["observed_ts"] for item in document["agents"]},
                         {document["observed_ts"]})
        first, second = document["agents"]
        self.assertEqual(first["profile"]["team"], "docs")
        self.assertIs(first["policy"]["fresh_session"], True)
        self.assertEqual(first["policy"]["declared"]["failure_wait_min"], 30)
        self.assertIsNone(second["profile"]["team"])
        self.assertIn("team", second["missing"])

    def test_batch_is_bounded_and_never_empty(self):
        with self.assertRaises(agent_observation.TooMany):
            self.batch()
        with self.assertRaises(agent_observation.TooMany):
            self.batch(*("a%d" % i for i in range(
                agent_observation.MAX_AGENTS + 1)))
        self.assertEqual(agent_observation.batch_names(["a,b", " c ", "a"]),
                         ["a", "b", "c"])

    def test_batch_runs_in_one_read_only_transaction(self):
        self.agent("doc-a")
        self.agent("doc-b")
        calls = []
        original = self.db.transaction

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        with mock.patch.object(self.db, "transaction", spy):
            self.batch("doc-a", "doc-b")
        self.assertEqual(calls, [{"isolation": "REPEATABLE READ",
                                  "read_only": True}])

    def test_a_read_failure_gives_no_partial_batch(self):
        self.agent("doc-a")
        self.agent("doc-b")
        original = agent_observation._build

        def failing(tx, name, **kwargs):
            if name == "doc-b":
                raise RuntimeError("read failure")
            return original(tx, name, **kwargs)

        with mock.patch.object(agent_observation, "_build", failing), \
                self.assertRaises(RuntimeError):
            self.batch("doc-a", "doc-b")

    def test_batch_never_exposes_prompts_or_secrets(self):
        self.agent("doc-a", pending_prompt="CANARY-PENDING",
                   current_prompt="CANARY-CURRENT", cwd="/srv/CANARY-CWD",
                   election_brief="CANARY-BRIEF")
        self.policy("doc-a", {"fresh_session": True,
                              "pending_prompt": "CANARY-POLICY"})
        raw = json.dumps(self.batch("doc-a"))
        self.assertNotIn("CANARY", raw)
        self.assertNotIn("pending_prompt", raw)

    def test_cli_and_http_batch_share_the_builder(self):
        self.agent("doc-a", team="docs")
        self.agent("doc-b", team=None)
        route = next(route for route in serve.ROUTES
                     if route.path == "/api/v1/agent-observations")
        self.assertEqual(route.schema, "ameesh-agent-observations/1")
        self.assertEqual([query[0] for query in route.query], ["agents"])
        ctx = serve.Context(cfg=dataclasses.replace(self.cfg, host=base.HOST),
                            human="human:owner")
        served = serve._agent_observations(
            ctx, self.db, {}, {"agents": ["doc-a,nobody", "doc-b"]})
        self.assertEqual(served["requested"], ["doc-a", "nobody", "doc-b"])
        self.assertEqual(served["errors"],
                         [{"agent": "nobody", "code": "unknown_agent"}])
        for query in ({}, {"agents": ["bad name"]},
                      {"agents": [",".join("a%d" % i for i in range(51))]}):
            with self.subTest(query=query), \
                    self.assertRaises(serve.ApiError) as caught:
                serve._agent_observations(ctx, self.db, {}, query)
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (400, "bad_query"))

        conf = os.path.join(self.tmp, "observer.json")
        with open(conf, "w", encoding="utf-8") as fh:
            json.dump({"host": base.HOST}, fh)
        env = self.env(AMEESH_CONFIG=conf)
        for argv in (("doc-a", "nobody", "doc-b"),
                     ("--agents", "doc-a,nobody", "--agents", "doc-b")):
            with self.subTest(argv=argv):
                out = self.mesh("agent", "observe", *argv, "--json", env=env)
                self.assertEqual(out.returncode, 0, out.stderr)
                cli = json.loads(out.stdout)
                self.assertEqual(cli["schema"], "ameesh-agent-observations/1")
                self.assertEqual(cli["requested"], served["requested"])
                self.assertEqual(cli["errors"], served["errors"])
                self.assertEqual([item["profile"]["team"] for item in cli["agents"]],
                                 ["docs", None])
        # `--agents` with one name is still a batch
        out = self.mesh("agent", "observe", "--agents", "doc-a", "--json", env=env)
        self.assertEqual(json.loads(out.stdout)["schema"],
                         "ameesh-agent-observations/1")
        # one positional name keeps the single-agent document
        out = self.mesh("agent", "observe", "doc-a", "--json", env=env)
        self.assertEqual(json.loads(out.stdout)["schema"],
                         "ameesh-agent-observation/1")
        # all unknown: the document is printed, exit 3
        out = self.mesh("agent", "observe", "x1", "x2", "--json", env=env)
        self.assertEqual(out.returncode, 3, out.stderr)
        self.assertEqual(len(json.loads(out.stdout)["errors"]), 2)
        text = self.mesh("agent", "observe", "doc-a", "nobody", env=env)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("nobody: unknown", text.stdout)
        for argv in (("agent", "observe"),
                     ("agent", "observe", "doc-a", "doc-b",
                      "--account-profile", "p1"),
                     ("agent", "observe", "--agents", "bad name")):
            with self.subTest(argv=argv):
                out = self.mesh(*argv, env=env)
                self.assertEqual(out.returncode, 2, (argv, out.stderr))


class PublicObservationTest(PgTestCase):
    """#10428 (manaty/ameesh#7539): `ameesh.public.agents.observe`, the batch
    document in-process, and the canon grammar of the declared policy."""

    agent = base.AgentObservationTest.agent
    observe = base.AgentObservationTest.observe
    policy = BatchObservationTest.policy

    def setUp(self):
        super().setUp()
        for table in ("canon_state", "account_reservations", "account_budgets",
                      "turn_costs", "spend_pending", "agent_name_resolutions",
                      "sandbox_turns", "turn_resources"):
            self.db.execute("DELETE FROM " + table)

    def public(self, *agents, **cfg):
        from ameesh.public import agents as public_agents
        values = {"host": base.HOST}
        values.update(cfg)
        with mock.patch.object(self.db, "cfg",
                               dataclasses.replace(self.cfg, **values),
                               create=True):
            return public_agents.observe(self.db, list(agents))

    @staticmethod
    def instantless(document):
        document = json.loads(json.dumps(document))
        document.pop("observed_ts")
        for item in document["agents"]:
            item.pop("observed_ts")
        return document

    def test_exported_by_the_public_package(self):
        import ameesh.public
        from ameesh.public import agents as public_agents
        from ameesh.public import database as public_database
        self.assertIn("agents", ameesh.public.__all__)
        self.assertIs(ameesh.public.agents, public_agents)
        self.assertEqual(public_agents.SCHEMA, "ameesh-agent-observations/1")
        self.assertEqual(public_agents.MAX_AGENTS, 50)
        errors = (public_agents.InvalidRequest,
                  public_agents.ObservationUnavailable,
                  public_agents.UnsupportedStorage)
        self.assertEqual({error.code for error in errors},
                         {"invalid", "unavailable", "unsupported"})
        for error in errors:
            self.assertTrue(issubclass(error, public_agents.ObservationError))
        # #10429: the documented common base also covers the storage refusal,
        # without losing the class a caller already catches from the database.
        self.assertTrue(issubclass(public_agents.UnsupportedStorage,
                                   public_database.UnsupportedStorage))
        self.assertTrue(issubclass(public_agents.UnsupportedStorage,
                                   NotImplementedError))

    def test_same_document_as_the_cli(self):
        self.agent("doc-a", team="docs")
        self.policy("doc-a", {"fresh_session": True, "session_policy": "jamais",
                              "failure_wait_min": 30})
        self.agent("doc-b", team=None)
        conf = os.path.join(self.tmp, "observer.json")
        with open(conf, "w", encoding="utf-8") as fh:
            json.dump({"host": base.HOST}, fh)
        out = self.mesh("agent", "observe", "--agents", "doc-a,nobody",
                        "--agents", "doc-b", "--json",
                        env=self.env(AMEESH_CONFIG=conf))
        self.assertEqual(out.returncode, 0, out.stderr)
        cli = json.loads(out.stdout)
        document = self.public("doc-a,nobody", "doc-b", "doc-a")
        self.assertEqual(schema_errors(
            serve.SCHEMAS["ameesh-agent-observations/1"],
            json.loads(json.dumps(document))), [])
        self.assertEqual(self.instantless(document), self.instantless(cli))
        # same keys in the same order, not only the same mapping
        self.assertEqual(json.dumps(self.instantless(document)),
                         json.dumps(self.instantless(cli), ensure_ascii=False))
        self.assertEqual(document["errors"],
                         [{"agent": "nobody", "code": "unknown_agent"}])

    def test_one_read_only_transaction(self):
        self.agent("doc-a")
        self.agent("doc-b")
        calls = []
        original = self.db.transaction

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        with mock.patch.object(self.db, "transaction", spy):
            self.public("doc-a", "doc-b")
        self.assertEqual(calls, [{"isolation": "REPEATABLE READ",
                                  "read_only": True}])

    def test_refused_before_any_read(self):
        from ameesh.public import agents as public_agents
        too_many = ["a%d" % i for i in range(public_agents.MAX_AGENTS + 1)]
        with mock.patch.object(agent_observation, "observe_many") as read:
            for agents in ([], [""], too_many, [",".join(too_many)],
                           ["bad name"], ["ok", "../CANARY"], "doc-a",
                           None, [1], ("doc-a", None)):
                with self.subTest(agents=agents), \
                        self.assertRaises(public_agents.InvalidRequest) as caught:
                    public_agents.observe(self.db, agents)
                self.assertEqual(caught.exception.code, "invalid")
                self.assertIsInstance(caught.exception, ValueError)
                self.assertNotIn("CANARY", str(caught.exception))
            read.assert_not_called()

    def test_mediated_connection_is_refused(self):
        from ameesh.public import agents as public_agents
        from ameesh.public import database as public_database
        with mock.patch.object(public_agents.storage, "is_remote",
                               return_value=True), \
                mock.patch.object(agent_observation, "observe_many") as read, \
                self.assertRaises(public_agents.ObservationError) as caught:
            public_agents.observe(self.db, ["doc-a"])
        self.assertIsInstance(caught.exception,
                              public_agents.UnsupportedStorage)
        self.assertIsInstance(caught.exception,
                              public_database.UnsupportedStorage)
        self.assertEqual(caught.exception.code, "unsupported")
        read.assert_not_called()

    def test_read_failure_is_redacted_and_whole(self):
        from ameesh.public import agents as public_agents
        self.agent("doc-a")
        self.agent("doc-b")
        original = agent_observation._build

        def failing(tx, name, **kwargs):
            if name == "doc-b":
                raise RuntimeError("postgresql://u:CANARY@h/db /srv/CANARY")
            return original(tx, name, **kwargs)

        with mock.patch.object(agent_observation, "_build", failing), \
                self.assertRaises(public_agents.ObservationUnavailable) as caught:
            self.public("doc-a", "doc-b")
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertNotIn("CANARY", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_never_exposes_prompts_or_secrets(self):
        self.agent("doc-a", pending_prompt="CANARY-PENDING",
                   current_prompt="CANARY-CURRENT", cwd="/srv/CANARY-CWD",
                   election_brief="CANARY-BRIEF")
        self.policy("doc-a", {"fresh_session": True,
                              "pending_prompt": "CANARY-POLICY"})
        raw = json.dumps(self.public("doc-a"))
        self.assertNotIn("CANARY", raw)
        self.assertNotIn("pending_prompt", raw)

    # -- the declared policy follows the canon grammar ------------------------

    def test_declared_policy_follows_the_canon_grammar(self):
        cases = [
            ({"failure_wait_min": 0}, "failure_wait_min", 0),
            ({"failure_wait_min": 0.0}, "failure_wait_min", 0),
            ({"failure_wait_min": 90.0}, "failure_wait_min", 90),
            ({"failure_wait_min": 1.5}, "failure_wait_min", None),
            ({"failure_wait_min": -1}, "failure_wait_min", None),
            ({"context_max_tokens": 0}, "context_max_tokens", 0),
            ({"context_max_tokens": 2.5}, "context_max_tokens", None),
            ({"context_max_tokens": -5}, "context_max_tokens", None),
            ({"session_policy": ""}, "session_policy", None),
            ({"session_policy": "   "}, "session_policy", None),
            ({"session_policy": "auto"}, "session_policy", None),
            ({"session_policy": " taille "}, "session_policy", None),
            ({"session_policy": "Jamais"}, "session_policy", None),
            ({"session_policy": 3}, "session_policy", None),
        ] + [({"session_policy": value}, "session_policy", value)
             for value in ("par-lot", "taille", "jamais")]
        for index, (stored, key, expected) in enumerate(cases):
            name = "p%d" % index
            self.agent(name)
            self.policy(name, stored)
            with self.subTest(stored=stored):
                declared = self.public(name)["agents"][0]["policy"]["declared"]
                self.assertEqual(declared[key], expected)
                self.assertIs(type(declared[key]),
                              type(expected))  # never a float, never ""
                # the single-agent document reads the same block
                self.assertEqual(self.observe(name)["policy"]["declared"],
                                 declared)

    def test_a_declared_zero_wait_is_not_an_absent_one(self):
        self.agent("zero")
        self.policy("zero", {"failure_wait_min": 0})
        self.agent("absent")
        zero, absent = self.public("zero", "absent")["agents"]
        self.assertEqual(zero["policy"]["declared"]["failure_wait_min"], 0)
        self.assertIsNone(absent["policy"]["declared"]["failure_wait_min"])
        # the effect is the same: no floor
        self.assertEqual(zero["policy"]["failure_wait_min"], 0.0)
        self.assertEqual(absent["policy"]["failure_wait_min"], 0.0)

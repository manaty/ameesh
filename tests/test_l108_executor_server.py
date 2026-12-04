# SPDX-License-Identifier: AGPL-3.0-only
"""L108 : le serveur de l'API d'exécuteur médiée (`/api/exec/v1`).

Sur une base temporaire (schéma jetable de `PgTestCase`) :

* jeux dorés de L107 rejoués contre le serveur réel (statut, code d'erreur,
  forme du résultat, rejeu d'idempotence, bail perdu) ;
* portée : chaque opération à agent refusée hors des agents admis, hôte
  forcé, rendus filtrés, opérations refusées (aucun reçu ni approbation) ;
* fencing : bail perdu, échu, d'un autre exécuteur ou d'un autre hôte →
  valeur de refus et rien d'écrit ; jeton de session mort → 401 ;
* idempotence : rejeu, 409, clé par exécuteur ;
* flux : filtrage par hôte, curseurs, trou de reprise, SSE, LISTEN réel ;
* porte d'hôte : réclamation refusée hors disponibilité ;
* bornes de taille et de débit, audit, serveur HTTP de bout en bout.
"""
from __future__ import annotations

import copy
import glob
import http.client
import json
import os
import threading
import time
import unittest
from unittest import mock

from ameesh import db as db_mod
from ameesh import storage
from ameesh.mediated_executor import contract as C
from ameesh.mediated_executor import events as E
from ameesh.mediated_executor.stub import StaticAuth
from ameesh.mediated_executor.stream import EventHub
from ameesh.mediated_executor.interfaces import AuthError, Principal
from ameesh.mediated_executor.dispatcher import ConnectionPool, PgDispatcher
from ameesh.mediated_executor.server import ExecApp, ExecHTTPServer, RateLimiter

from tests.support import PgTestCase

GOLDEN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden", "mediated_executor")
HOST = "anna-portable"
EXEC = "7f3a9c2e4b1d6058"
OWNER = "exec:7f3a9c2e4b1d6058:anna-portable:4121"
TOKEN = "amx1." + "A" * 43
SESSION = "ams1." + "B" * 43
OTHER_TOKEN = "amx1." + "C" * 43          # autre exécuteur, autre hôte
SAME_HOST_OTHER_EXEC = "amx1." + "D" * 43  # autre exécuteur du même hôte
STALE_SESSION = "ams1." + "E" * 43         # jeton de session d'une epoch passée
FAR = 4e9


def _golden_cases() -> list:
    cases = []
    for path in sorted(glob.glob(os.path.join(GOLDEN_DIR, "*.json"))):
        with open(path, encoding="utf-8") as fh:
            cases.extend(json.load(fh).get("cases") or ())
    return cases


class FakeAuth(StaticAuth):
    """Faux fournisseur d'identité : jetons fixes, plus un mode forcé."""

    force: str | None = None

    def verify(self, token):
        if self.force:
            raise AuthError(self.force)
        return super().verify(token)


class BrokenPool:
    def connection(self, timeout=10.0):
        raise db_mod.Unavailable("base coupée (essai)")


class Deny:
    def allow(self, key):
        return False


class ServeurExecTest(PgTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pool = ConnectionPool(lambda: db_mod.connect(cls.cfg), size=4)
        cls.contract = C.load()

    @classmethod
    def tearDownClass(cls):
        cls.pool.close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.auth = FakeAuth()
        self.auth.add(TOKEN, Principal("executor", EXEC, "mesh-exemple", HOST, expires_ts=FAR))
        self.auth.add(SESSION, Principal("session", EXEC, "mesh-exemple", HOST,
                                         agent="inge-front", epoch=42, expires_ts=FAR))
        self.auth.add(STALE_SESSION, Principal("session", EXEC, "mesh-exemple", HOST,
                                               agent="inge-front", epoch=41, expires_ts=FAR))
        self.auth.add(OTHER_TOKEN, Principal("executor", "0000", "mesh-exemple", "autre-hote",
                                             expires_ts=FAR))
        self.auth.add(SAME_HOST_OTHER_EXEC, Principal("executor", "9b9b", "mesh-exemple", HOST,
                                                      expires_ts=FAR))
        self.dispatcher = PgDispatcher(self.pool)
        self.hub = EventHub(None, stream="k3f9")
        self.app = ExecApp(self.dispatcher, self.auth, self.hub, mesh="mesh-exemple")
        self.reset()

    def tearDown(self):
        self.hub.stop()

    # -- état de la base ----------------------------------------------------
    def reset(self):
        self.db.execute(
            "TRUNCATE agent_registry, agent_mailbox, work_items, work_item_events,"
            " exec_idempotency, exec_host_availability, exec_audit, canon_state,"
            " turn_resources, host_resources, quota_gauge_readings, budget_limits,"
            " turn_costs, thread_index, actions, spend_pending RESTART IDENTITY CASCADE")
        self.db.execute("INSERT INTO canon_state (host, status) VALUES (%s, 'ok'), ('autre-hote', 'ok')",
                        (HOST,))
        self.agent("inge-front", HOST, team="ingénieur")
        self.agent("coord", "serveur", team="coordinateur")
        self.agent("tresorier", "autre-hote")
        self.agent("manuel", HOST, governed=False)
        self.hold("inge-front", OWNER, 42)
        self.db.execute(
            "INSERT INTO agent_mailbox (id, sender, recipient, body, kind, work_item_id)"
            " VALUES (812, 'coord', 'inge-front', 'Lot 812 : relis la PR.', 'request', '812'),"
            "        (900, 'coord', 'tresorier', 'secret', 'request', NULL)")
        self.db.execute(
            "INSERT INTO work_items (id, type, title, state, assignee, app)"
            " VALUES (812, 'evolution', 'Page d''accueil', 'build', 'inge-front', 'site'),"
            "        (900, 'evolution', 'Compta', 'build', 'tresorier', 'compta')")
        self.availability("available", 1)

    def agent(self, name, host, *, team="", governed=True):
        self.db.execute(
            "INSERT INTO agent_registry (name, chantier, harness, host, cwd, status, mode,"
            " canon_ref, team, credential_mode, lease_epoch)"
            " VALUES (%s, 'site', 'dsh', %s, %s, 'idle', 'execute', %s, %s, 'relay', 41)",
            (name, host, "/var/lib/ameesh-exec/work/%s/41" % name,
             "canon@abc" if governed else None, team))
        self.db.execute(
            "UPDATE agent_registry SET placement_ok = true, placement_profile ="
            " ameesh_placement_profile(host, harness, provider, model, credential_mode)"
            " WHERE name = %s", (name,))

    def hold(self, name, owner, epoch, *, seconds=90):
        self.db.execute(
            "UPDATE agent_registry SET lease_owner = %s, lease_epoch = %s,"
            " lease_expires_at = now() + make_interval(secs => %s) WHERE name = %s",
            (owner, epoch, seconds, name))

    def free(self, name, epoch=41):
        self.db.execute("UPDATE agent_registry SET lease_owner = NULL, lease_expires_at = NULL,"
                        " lease_epoch = %s WHERE name = %s", (epoch, name))

    def availability(self, state, seq, *, until_ts=None, token=TOKEN):
        resp = self.request("PUT", "/host/availability", {
            "schema": C.SCHEMA_AVAILABILITY, "available": state == "available",
            "state": state, "seq": seq, "until_ts": until_ts, "caps": {}, "reason": "idle"},
            token=token)
        self.assertEqual(resp.status, 204, resp.body)

    def row(self, name):
        return self.db.query("SELECT * FROM agent_registry WHERE name = %s", (name,))[0]

    # -- requêtes -------------------------------------------------------------
    def request(self, method, sub, body=None, *, token=TOKEN, key=None, headers=None):
        h = {"Authorization": "Bearer %s" % token} if token else {}
        if key:
            h[C.IDEMPOTENCY_HEADER] = key
        h.update(headers or {})
        raw = json.dumps(body).encode() if body is not None else b""
        return self.app.handle(method, C.PREFIX + sub, h, raw, client_ip="127.0.0.1")

    def op(self, name, args=(), kwargs=None, *, fence=None, token=TOKEN, key="auto",
           route=None):
        operation = self.contract.operations.get(name)
        if route is None:
            route = "/session/op" if operation and operation.transport == "session/op" else "/op"
        if key == "auto":
            key = C.new_idempotency_key() if operation and operation.write else None
        body = C.OpRequest(name, tuple(args), kwargs or {},
                           C.Fence(*fence) if fence else None).to_json()
        return self.request("POST", route, body, token=token, key=key)

    def test_runner_seen_without_lease_or_availability_is_scoped(self):
        self.availability("stopped", 2)
        self.db.execute("UPDATE agent_registry SET lease_owner = NULL, lease_expires_at = NULL")
        result = self.op("agents.runner_seen", ["wrong-host", OWNER, ["inge-front", "tresorier"]])
        self.assertEqual(result.status, 200, result.body)
        row = self.row("inge-front")
        self.assertIsNotNone(row["runner_seen_at"])
        self.assertEqual(row["runner_seen_host"], HOST)
        self.assertEqual(row["runner_seen_owner"], OWNER)
        self.assertIsNone(self.row("tresorier")["runner_seen_at"])
        self.assertIsNone(row["lease_owner"])

    def test_runner_seen_rechecks_revoked_admission(self):
        from ameesh.mediated_executor.scope import HostScopeRules
        original = HostScopeRules.admitted_agents

        def revoke_after_read(rules, principal):
            admitted = original(rules, principal)
            rules.db.execute("UPDATE agent_registry SET placement_ok = false"
                             " WHERE name = 'inge-front'")
            return admitted

        with mock.patch.object(HostScopeRules, "admitted_agents", revoke_after_read):
            result = self.op("agents.runner_seen", [HOST, OWNER, None])
        self.assertEqual(result.status, 200, result.body)
        self.assertIsNone(self.row("inge-front")["runner_seen_at"])

    def test_runner_seen_includes_admitted_stopped_agents_without_waking_them(self):
        self.db.execute("UPDATE agent_registry SET status = 'stopped', lease_owner = NULL,"
                        " lease_expires_at = NULL WHERE name IN ('inge-front', 'tresorier')")
        result = self.op("agents.runner_seen", ["wrong-host", OWNER, None])
        self.assertEqual(result.status, 200, result.body)
        row = self.row("inge-front")
        self.assertIsNotNone(row["runner_seen_at"])
        self.assertEqual(row["runner_seen_host"], HOST)
        self.assertEqual(row["runner_seen_owner"], OWNER)
        self.assertEqual(row["status"], "stopped")
        self.assertIsNone(row["lease_owner"])
        self.assertIsNone(self.row("tresorier")["runner_seen_at"])

    def test_runner_seen_refuses_foreign_owner_and_session(self):
        result = self.op("agents.runner_seen", [HOST, "host:123", None])
        self.assertEqual(result.status, 403, result.body)
        result = self.op("agents.runner_seen", [HOST, OWNER, None], token=SESSION)
        self.assertEqual(result.status, 401, result.body)
        self.assertIsNone(self.row("inge-front")["runner_seen_at"])

    def golden(self, case, **overrides):
        req = case["request"]
        sub = req["path"][len(C.PREFIX):]
        headers = {k: v for k, v in req["headers"].items()}
        headers.update(overrides)
        raw = json.dumps(req["body"]).encode()
        return self.app.handle(req["method"], C.PREFIX + sub, headers, raw,
                               client_ip="127.0.0.1")


class DoreTest(ServeurExecTest):
    """Les jeux dorés de L107, rejoués un par un sur une base remise à zéro."""

    def prepare(self, case):
        name = case["name"]
        corps = case["request"]["body"]
        if name.endswith("bail-perdu"):
            self.hold("inge-front", OWNER, 43)
        if name in ("leases.claim/ok", "leases.claim/rejoue", "idempotency_mismatch"):
            self.free("inge-front")
        if name in ("leases.claim/rejoue", "idempotency_mismatch"):
            first = [c for c in _golden_cases() if c["name"] == "leases.claim/ok"][0]
            self.assertEqual(self.golden(first).status, 200)
        if name == "host_unavailable":
            self.availability("draining", 2)
        if name == "executor_revoked":
            self.auth.force = "executor_revoked"
        if name == "token_expired":
            self.auth.force = "token_expired"
        if name == "rate_limited":
            self.app.limiter = Deny()
        if name == "unavailable":
            self.app.pool = self.dispatcher.pool = BrokenPool()
        if name in ("leases.take_pending_prompt/ok", "leases.restore_prompt/ok"):
            self.db.execute("UPDATE agent_registry SET pending_prompt = 'Reprends le lot 812.',"
                            " current_prompt = 'Reprends le lot 812.' WHERE name = 'inge-front'")
        if name in ("pending_spend.set_model/ok", "pending_spend.clear/ok",
                    "pending_spend.get/ok"):
            storage.of(self.db).pending_spend.put("inge-front", 0, "turn-77", "deepseek-chat")
        if name == "turn_resources.close_turn/ok":
            storage.of(self.db).turn_resources.open_turn("turn-77", "inge-front", HOST,
                                                         pgid=1, label="dsh")
        if name == "leases.clear_marked_block/ok":
            self.db.execute("UPDATE agent_registry SET status = 'blocked', status_text ="
                            " 'dossier absent', last_error = 'cwd: /x' WHERE name = 'inge-front'")
        if name == "actions.get/ok":
            self.propose_action(corps["args"][0])

    def propose_action(self, action_id):
        storage.of(self.db).actions.propose(
            action_id=action_id, project="site", work_item=812,
            proposed_by="agent:inge-front", connector="github", operation="merge_pr",
            target="owner/repo#812", args_json="{}", action_class="reversible", amount=None,
            currency=None, policy_version="1", digest="sha256:" + "0" * 64, dedupe="guaranteed",
            requires_receipt=True, approvers_json="[]", note="")

    def test_jeux_dores(self):
        cases = _golden_cases()
        self.assertGreater(len(cases), 70)
        for case in cases:
            with self.subTest(cas=case["name"]):
                self.reset()
                self.auth.force = None
                case = copy.deepcopy(case)
                saved = (self.app.pool, self.dispatcher.pool, self.app.limiter)
                try:
                    self.prepare(case)
                    resp = self.golden(case)
                finally:
                    self.app.pool, self.dispatcher.pool, self.app.limiter = saved
                    self.auth.force = None
                expected = case["response"]
                self.assertEqual(resp.status, expected["status"], resp.body)
                for header, value in expected.get("headers", {}).items():
                    self.assertEqual(resp.headers.get(header), value)
                if expected["status"] != 200:
                    self.assertEqual(resp.body["schema"], C.SCHEMA_ERROR)
                    self.assertEqual(resp.body["error"], expected["body"]["error"])
                    continue
                op = self.contract.operations[case["op"]]
                self.assertEqual(resp.body["schema"], C.SCHEMA_RESULT)
                self.assertTrue(resp.body["ok"])
                self.assertTrue(C.conforms(resp.body["value"], op.result),
                                (case["name"], resp.body["value"]))
                if case["name"].endswith("bail-perdu"):
                    self.assertTrue(resp.body.get("fenced"))
                    self.assertEqual(resp.body["value"], op.refusal)
                    self.assertEqual(resp.body["value"], expected["body"]["value"])
                else:
                    self.assertFalse(resp.body.get("fenced", False), case["name"])

    def test_sante_et_hote(self):
        health = self.request("GET", "/health", token=None)
        self.assertEqual(health.status, 200)
        self.assertEqual(health.body["contract"], self.contract.version)
        host = self.request("GET", "/host")
        self.assertEqual(host.status, 200)
        self.assertEqual(host.body["schema"], C.SCHEMA_HOST)
        # seul l'agent du canon placé sur l'hôte est admis (pas l'agent inscrit à la main)
        self.assertEqual(host.body["agents"], ["inge-front"])
        self.assertTrue(host.body["available"])
        self.assertEqual(host.body["lease_ttl_s"], 90.0)


class PorteeTest(ServeurExecTest):
    def test_roster_session_exposes_presence_only(self):
        result = self.op("hosts.roster", token=SESSION)
        self.assertEqual(result.status, 200, result.body)
        self.assertEqual(set(result.body["value"]),
                         {"sessions", "enrolled", "latest", "minimum_version"})
        for row in result.body["value"]["enrolled"]:
            self.assertEqual(set(row), {"host"})
        for row in result.body["value"]["latest"]:
            self.assertEqual(set(row), {"host", "sampled_ts", "fresh", "ameesh_version", "ameesh_commit"})
        self.assertNotEqual(self.op("hosts.roster", token=TOKEN, route="/op").status, 200)

    def test_background_ownership_read_refuses_empty_admission(self):
        token = "amx1." + "F" * 43
        self.auth.add(token, Principal("executor", EXEC, "m", HOST,
                                      agents_allowlist=(), expires_ts=FAR))
        response = self.op("turn_resources.running_started_before", [HOST, FAR], token=token)
        self.assertEqual(response.status, 403, response.body)
        self.assertEqual(response.body["error"], "forbidden_scope")

    def test_background_ownership_read_scopes_before_pagination(self):
        self.agent("second", HOST, team="ingénieur")
        # Non-governed and wrong-host rows precede every visible row.
        self.db.execute(
            "INSERT INTO turn_resources (turn_id, agent, host, pgid)"
            " SELECT 'hidden-' || i, 'manuel', %s, 9000+i"
            " FROM generate_series(1, 201) i", (HOST,))
        resources = storage.of(self.db).turn_resources
        resources.open_turn("elsewhere", "inge-front", "autre-hote", pgid=9900, label="test")
        resources.open_turn("other-agent", "second", HOST, pgid=9901, label="test")
        for name, status in (("visible", "running"), ("done", "done"), ("orphan", "orphan")):
            resources.open_turn(name, "inge-front", HOST, pgid=9902, label="test")
            self.db.execute("UPDATE turn_resources SET status=%s WHERE turn_id=%s",
                            (status, name))
        token = "amx1." + "F" * 43
        self.auth.add(token, Principal("executor", EXEC, "m", HOST,
                                      agents_allowlist=("inge-front",), expires_ts=FAR))
        response = self.op("turn_resources.running_started_before", ["autre-hote", FAR],
                           {"limit": 1}, token=token)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual([r["turn_id"] for r in response.body["value"]], ["visible"])
        after = response.body["value"][0]["id"]
        response = self.op("turn_resources.running_started_before", [HOST, FAR],
                           {"after_id": after, "limit": 1}, token=token)
        self.assertEqual(response.body["value"], [])
        response = self.op("turn_resources.running_started_before", [HOST, FAR])
        self.assertEqual({r["turn_id"] for r in response.body["value"]},
                         {"visible", "other-agent"})

    def test_background_ownership_read_caps_pages(self):
        self.db.execute(
            "INSERT INTO turn_resources (turn_id, agent, host, pgid)"
            " SELECT 'visible-' || i, 'inge-front', %s, 9000+i"
            " FROM generate_series(1, 201) i", (HOST,))
        response = self.op("turn_resources.running_started_before", [HOST, FAR])
        self.assertEqual(response.status, 200, response.body)
        rows = response.body["value"]
        self.assertEqual(len(rows), 200)
        response = self.op("turn_resources.running_started_before", [HOST, FAR],
                           {"after_id": rows[-1]["id"]})
        self.assertEqual(len(response.body["value"]), 1)

    def test_waiting_human_requires_an_open_decision_even_without_held(self):
        for supplied in ({}, {"held": False}, {"held": True}):
            with self.subTest(supplied=supplied):
                resp = self.op("work.move", [812, "waiting_human"],
                               dict(current="build", loops=0, note="wait", actor="x", **supplied),
                               token=SESSION)
                self.assertEqual(resp.status, 200, resp.body)
                self.assertIsNone(resp.body["value"])
                self.assertEqual(self.db.query("SELECT state FROM work_items WHERE id = 812")[0]["state"],
                                 "build")
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, work_item_id, payload)"
            " VALUES ('inge-front', 'coord', 'question', 'request', '812',"
            " '{\"decision\": {}}'::jsonb)")
        resp = self.op("work.move", [812, "waiting_human"],
                       dict(current="build", loops=0, note="wait", actor="x", held=False),
                       token=SESSION)
        self.assertEqual(resp.status, 200, resp.body)
        self.assertEqual(resp.body["value"]["state"], "waiting_human")


    def _swap(self, value, old, new):
        if isinstance(value, str):
            return value.replace(old, new)
        if isinstance(value, list):
            return [self._swap(v, old, new) for v in value]
        if isinstance(value, dict):
            return {k: self._swap(v, old, new) for k, v in value.items()}
        return value

    def test_chaque_operation_a_agent_refusee_hors_portee(self):
        refused = 0
        for case in _golden_cases():
            op = self.contract.operations.get(case["op"])
            if (op is None or not case["name"].endswith("/ok") or op.transport != "op"
                    or not (("A" in op.scope and op.agent_param) or "B" in op.scope)):
                continue
            with self.subTest(op=op.name):
                corps = self._swap(case["request"]["body"], "inge-front", "tresorier")
                self.hold("tresorier", OWNER.replace(HOST, "autre-hote"), 42)
                resp = self.request("POST", "/op", corps,
                                    key=C.new_idempotency_key() if op.write else None)
                self.assertEqual(resp.status, 403, (op.name, resp.body))
                self.assertEqual(resp.body["error"], "forbidden_scope")
                refused += 1
        self.assertGreaterEqual(refused, 37)

    def test_agent_hors_canon_jamais_admis(self):
        resp = self.op("agents.get", ["manuel"])
        self.assertEqual(resp.body["error"], "forbidden_scope")

    def test_liste_blanche_de_l_invitation(self):
        self.auth.add("amx1." + "F" * 43, Principal("executor", EXEC, "m", HOST,
                                                    agents_allowlist=("coord",), expires_ts=FAR))
        resp = self.op("agents.get", ["inge-front"], token="amx1." + "F" * 43)
        self.assertEqual(resp.body["error"], "forbidden_scope")

    def test_autre_executeur_hors_portee(self):
        resp = self.op("agents.get", ["inge-front"], token=OTHER_TOKEN)
        self.assertEqual(resp.status, 403)

    def test_hote_force(self):
        storage.of(self.db).hosts.record({"host": "autre-hote", "load1": 9.0})
        resp = self.op("hosts.latest", ["autre-hote"])
        self.assertIsNone(resp.body["value"])
        resp = self.op("hosts.record", [{"host": "autre-hote", "load1": 0.5}])
        self.assertEqual(resp.body["value"]["host"], HOST)
        resp = self.op("hosts.current", ["autre-hote"])
        self.assertEqual({r["host"] for r in resp.body["value"]}, {HOST})

    def test_rendus_filtres(self):
        self.assertIsNone(self.op("mailbox.get", [900]).body["value"])
        self.assertEqual(self.op("mailbox.get", [812]).body["value"]["id"], 812)
        self.assertEqual(self.op("agents.harnesses").body["value"], {"inge-front": "dsh"})
        self.assertEqual(self.op("operations.message_lots", [[812, 900]]).body["value"], ["812"])
        claimable = self.op("agents.claimable", ["autre-hote", ["tresorier", "inge-front"]],
                            {"require_responsible": False}).body["value"]
        self.assertEqual([r["name"] for r in claimable], [])  # inge-front a un bail vivant
        self.free("inge-front")
        claimable = self.op("agents.claimable", ["autre-hote", ["tresorier"]],
                            {"require_responsible": False}).body["value"]
        self.assertEqual(claimable, [])
        claimable = self.op("agents.claimable", [HOST, []],
                            {"require_responsible": False}).body["value"]
        self.assertEqual([r["name"] for r in claimable], ["inge-front"])
        overview = self.op("agents.overview", token=SESSION).body["value"]
        self.assertTrue(all(set(r) == {"name", "role", "team", "chantier", "canon_governed",
                                       "status"} and r["role"] == (r["team"] or "")
                            for r in overview))
        budgets = storage.of(self.db).budgets
        budgets.put("", 3600, 5.0, actor="human:x")
        budgets.put("tresorier", 3600, 1.0, actor="human:x")
        self.assertEqual([r["scope"] for r in self.op("budgets.limits").body["value"]], [""])
        self.db.execute("UPDATE agent_registry SET cwd = '/x' WHERE name = 'tresorier'")
        self.assertFalse(self.op("agents.cwd_used", ["/x", "inge-front"]).body["value"])

    def test_review_floor_scope_and_production_result(self):
        from ameesh import review_floor
        with mock.patch.object(review_floor, "production_decision_floor", return_value="decision #7"):
            result = self.op("work.review_floor", [812], token=SESSION)
            self.assertEqual(result.body["value"], {"floor": 2, "codes": ["production"]})
            self.assertIsNone(self.op("work.review_floor", [900], token=SESSION).body["value"])

    def test_regles_de_session(self):
        self.assertEqual(self.op("leases.state", ["coord"], token=SESSION).body["error"],
                         "forbidden_scope")
        self.assertIsNone(self.op("work.get", [900], token=SESSION).body["value"])
        self.assertEqual(self.op("work.get", [812], token=SESSION).body["value"]["id"], 812)
        moved = self.op("work.move", [900, "qa"], {"current": "build", "loops": 0,
                                                       "note": "x", "actor": "x"}, token=SESSION)
        self.assertEqual(moved.body["error"], "forbidden_scope")
        # le jeton d'accès n'ouvre pas /session/op, ni l'inverse
        self.assertEqual(self.op("leases.state", ["inge-front"]).status, 401)
        self.assertEqual(self.op("agents.get", ["inge-front"], token=SESSION).status, 401)
        # expéditeur forcé, destinataire existant seulement
        sent = self.op("mailbox.send", ["tresorier", "coord", "bonjour"],
                       {"host": "x", "kind": "request", "payload": None, "work_item_id": None,
                        "signature": None, "signature_key": None, "signed_payload": None,
                        "nonce": None, "created_us": None, "expires_us": None}, token=SESSION)
        self.assertEqual(sent.status, 200, sent.body)
        row = self.db.query("SELECT sender, host FROM agent_mailbox WHERE id = %s",
                            (sent.body["value"]["id"],))[0]
        self.assertEqual((row["sender"], row["host"]), ("inge-front", HOST))
        absent = self.op("mailbox.send", ["inge-front", "inconnu", "x"],
                         {"host": None, "kind": "request", "payload": None,
                          "work_item_id": None, "signature": None, "signature_key": None,
                          "signed_payload": None, "nonce": None, "created_us": None,
                          "expires_us": None}, token=SESSION)
        self.assertEqual(absent.body["error"], "bad_args")
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM agent_registry"
                                       " WHERE name = 'inconnu'")[0]["n"], 0)
        # marquer remis : seulement les messages de l'agent du jeton
        self.assertEqual(self.op("mailbox.mark_delivered", [[900]], token=SESSION)
                         .body["value"], 0)

    def test_hook_et_inbox_par_la_session(self):
        """Contrat 1.1 : réserver, remettre, relâcher, lire les non-lus et
        indexer le fil avec le jeton de session — pour l'agent et l'epoch du
        jeton seulement."""
        S = "/session/op"
        unread = self.op("mailbox.unread", ["inge-front", 10], token=SESSION, route=S)
        self.assertEqual([m["id"] for m in unread.body["value"]], [812])
        self.assertEqual(self.op("mailbox.unread", ["tresorier", 10], token=SESSION,
                                 route=S).body["error"], "forbidden_scope")
        fence = ("inge-front", OWNER, 42)
        got = self.op("mailbox.reserve", ["inge-front", OWNER, 42, "tok-1"],
                      {"porteur": "hook", "ttl_seconds": 60.0}, fence=fence, token=SESSION,
                      route=S)
        self.assertEqual([m["id"] for m in got.body["value"]], [812], got.body)
        done = self.op("mailbox.deliver", ["inge-front", OWNER, 42, "tok-1", [812]],
                       fence=fence, token=SESSION, route=S)
        self.assertEqual(done.body["value"], [812])
        self.assertEqual(self.op("mailbox.release", ["inge-front", "tok-1", [812]],
                                 fence=fence, token=SESSION, route=S).status, 200)
        # enveloppe d'une autre epoch que celle du jeton : refus
        stale = self.op("mailbox.release", ["inge-front", "tok-1", [812]],
                        fence=("inge-front", OWNER, 41), token=SESSION, route=S)
        self.assertEqual(stale.body["error"], "forbidden_scope")
        # index des fils : l'auteur est le membre `agent:<nom>`
        idx = self.op("threads.index", [], {
            "project": "site", "lot": "812", "transport": "github", "host": "x",
            "location": "owner/repo#812", "entry_id": "c-9", "mailbox_ids": [812],
            "author": "agent:inge-front", "excerpt": "ok", "ts": 1791640000.5,
            "trace": {}}, fence=fence, token=SESSION, route=S)
        self.assertEqual(idx.status, 200, idx.body)
        # une ligne de l'exécuteur seul reste fermée à la session
        self.assertEqual(self.op("agents.get", ["inge-front"], token=SESSION, route=S)
                         .body["error"], "op_not_allowed")

    def test_unread_human_sees_past_the_unread_prefix(self):
        """B13/cx2 : `mailbox.unread` est borné à 200 lignes sans décalage.

        L'humain en position 201 n'est pas dans le préfixe ; la requête
        filtrée `mailbox.unread_human` le rend, côté exécuteur comme côté
        session, sans dépendre de la pagination du client.
        """
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind)"
            " SELECT 'coord', 'inge-front', 'ordinary ' || g, 'request'"
            " FROM generate_series(1, 200) AS g")
        human = int(self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload)"
            " VALUES ('human:alice', 'inge-front', 'from a human', 'request',"
            "         '{\"human\": true}'::jsonb) RETURNING id")[0]["id"])
        prefix = self.op("mailbox.unread", ["inge-front", 200], token=SESSION,
                         route="/session/op")
        self.assertEqual(len(prefix.body["value"]), 200, prefix.body)
        self.assertNotIn(human, [m["id"] for m in prefix.body["value"]])
        for token, route, names in ((TOKEN, "/op", None),
                                    (SESSION, "/session/op", ["alice"])):
            got = self.op("mailbox.unread_human", ["inge-front", 200],
                          {"names": names}, token=token, route=route)
            self.assertEqual(got.status, 200, got.body)
            self.assertEqual([m["id"] for m in got.body["value"]], [human], got.body)

    def test_unread_human_ignores_passive_human_copies(self):
        """B14/cx3 : 200 copies humaines passives ne remplissent pas la fenêtre.

        Une copie `cc` marquée `human: true` reste passive ; la requête du
        serveur doit l'écarter, sinon l'humain actif en position 401 reste
        invisible derrière le préfixe passif.
        """
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload)"
            " SELECT 'human:alice', 'inge-front', 'copy ' || g, 'request',"
            "        '{\"human\": true, \"cc\": \"alice\"}'::jsonb"
            " FROM generate_series(1, 200) AS g")
        human = int(self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload)"
            " VALUES ('human:carol', 'inge-front', 'active human', 'request',"
            "         '{\"human\": true}'::jsonb) RETURNING id")[0]["id"])
        for token, route, names in ((TOKEN, "/op", None),
                                    (SESSION, "/session/op", ["alice"])):
            got = self.op("mailbox.unread_human", ["inge-front", 200],
                          {"names": names}, token=token, route=route)
            self.assertEqual(got.status, 200, got.body)
            self.assertEqual([m["id"] for m in got.body["value"]], [human], got.body)

    def test_unread_human_page_crosses_200_retained_humans(self):
        """B14/cx2 : le curseur franchit un préfixe de 200 humains retenus.

        Le serveur borne `unread_human` à 200 ; l'humain remisable en 201 ne
        se voit qu'avec `after_id`. Les deux routes le servent, sans livrer
        les retenus.
        """
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " work_item_id)"
            " SELECT 'human:alice', 'inge-front', 'retained ' || g, 'request',"
            "        '{\"human\": true}'::jsonb, '812'"
            " FROM generate_series(1, 200) AS g")
        prefix = self.op("mailbox.unread_human", ["inge-front", 200],
                         token=SESSION, route="/session/op")
        self.assertEqual(len(prefix.body["value"]), 200, prefix.body)
        dernier = prefix.body["value"][-1]["id"]
        human = int(self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload)"
            " VALUES ('human:carol', 'inge-front', 'deliverable human', 'request',"
            "         '{\"human\": true}'::jsonb) RETURNING id")[0]["id"])
        for token, route, names in ((TOKEN, "/op", None),
                                    (SESSION, "/session/op", ["alice"])):
            got = self.op("mailbox.unread_human_page", ["inge-front", 200],
                          {"after_id": dernier, "names": names},
                          token=token, route=route)
            self.assertEqual(got.status, 200, got.body)
            self.assertEqual([m["id"] for m in got.body["value"]], [human], got.body)

    def test_unread_priority_sees_the_day_past_a_passive_prefix(self):
        """#8112/cx2 : le courrier du jour lié à un lot franchit 300 passifs.

        `mailbox.unread` est borné à 200 lignes sans décalage : trois cents
        copies passives anciennes remplissent la page et cachent le message du
        jour. La requête prioritaire du serveur le rend, ainsi que l'actif
        déjà présent dans la boîte, sans les passifs, sur les deux routes.
        """
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " created_at)"
            " SELECT 'coord', 'inge-front', 'vieux compte rendu ' || g, 'notify',"
            "        '{\"info\": true}'::jsonb, now() - make_interval(days => 30)"
            " FROM generate_series(1, 300) AS g")
        jour = int(self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " work_item_id, created_at)"
            " VALUES ('coord', 'inge-front', 'avis du jour 8112', 'notify',"
            "         '{\"info\": true}'::jsonb, '8112', now())"
            " RETURNING id")[0]["id"])
        prefix = self.op("mailbox.unread", ["inge-front", 200], token=SESSION,
                         route="/session/op")
        self.assertEqual(len(prefix.body["value"]), 200, prefix.body)
        self.assertNotIn(jour, [m["id"] for m in prefix.body["value"]])
        since = time.time() - 86400
        for token, route in ((TOKEN, "/op"), (SESSION, "/session/op")):
            got = self.op("mailbox.unread_priority", ["inge-front", 200],
                          {"since": since}, token=token, route=route)
            self.assertEqual(got.status, 200, got.body)
            ids = [m["id"] for m in got.body["value"]]
            self.assertIn(jour, ids, got.body)
            self.assertIn(812, ids, got.body)
            self.assertEqual(ids, sorted(ids), got.body)
            self.assertFalse([i for i in ids if i not in (812, jour)], got.body)

    def test_unread_probe_is_exact_bounded_and_refuses_negative(self):
        """#8552/cx2 : le nonce passe 200 actifs, la limite est bornée à 200."""
        nonce = "a8e33c5c" + "0" * 24
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " created_at)"
            " SELECT 'coord', 'inge-front', 'stock ' || g, 'request',"
            "        '{}'::jsonb, now() FROM generate_series(1, 200) AS g")
        probe = int(self.db.query(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " created_at) VALUES ('vm-adapter', 'inge-front', 'probe', 'request',"
            " %s::jsonb, now()) RETURNING id",
            (json.dumps({"vm_probe": {"nonce": nonce}}),))[0]["id"])
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, kind, payload,"
            " created_at)"
            " SELECT 'vm-adapter', 'inge-front', 'probe ' || g, 'request',"
            "        %s::jsonb, now() FROM generate_series(1, 210) AS g",
            (json.dumps({"vm_probe": {"nonce": "autre"}}),))
        since = time.time() - 86400
        for token, route in ((TOKEN, "/op"), (SESSION, "/session/op")):
            got = self.op("mailbox.unread_probe", ["inge-front", 100000],
                          {"since": since}, token=token, route=route)
            self.assertEqual(got.status, 200, got.body)
            ids = [m["id"] for m in got.body["value"]]
            self.assertEqual(len(ids), 200, got.body)
            self.assertIn(probe, ids, got.body)
            # Les 200 actifs ordinaires ne sont pas la lecture de sonde :
            # la borne se vérifie sur le contenu, pas sur des ids supposés
            # repartir de 1 (la séquence de la table ne le garantit pas).
            self.assertFalse([m for m in got.body["value"]
                              if str(m.get("body") or "").startswith("stock ")],
                             got.body)
        bad = self.op("mailbox.unread_probe", ["inge-front", -1],
                      {"since": since})
        self.assertEqual(bad.body["error"], "bad_args", bad.body)

    def test_cout_d_un_appareil_range_device(self):
        """Contrat 1.1 : `turn_costs.insert` d'un appareil est rangé
        `source=device`, avec l'exécuteur et le bail de l'enveloppe, quoi
        que dise le corps ; il ne compte pas au plafond."""
        resp = self.op("turn_costs.insert", [], {
            "agent": "inge-front", "harness": "dsh", "turn": "t-1", "model": "m",
            "session": None, "usd": 1.25, "input_tokens": 1, "cached_input_tokens": 0,
            "output_tokens": 1, "cum_usd": None, "cum_input_tokens": None,
            "cum_cached_input_tokens": None, "cum_output_tokens": None,
            "source": "relay", "executor": "autre", "lease_owner": "x", "lease_epoch": 1},
            fence=("inge-front", OWNER, 42))
        self.assertEqual(resp.status, 200, resp.body)
        row = self.db.query("SELECT source, executor, lease_owner, lease_epoch"
                            " FROM turn_costs WHERE turn = 't-1'")[0]
        self.assertEqual((row["source"], row["executor"], row["lease_owner"],
                          int(row["lease_epoch"])), ("device", EXEC, OWNER, 42))
        self.assertEqual(storage.of(self.db).turn_costs.spent(
            3600, agent="inge-front", harnesses=None), 0.0)

    def test_cout_d_un_appareil_attribue_les_messages(self):
        """Contrat 1.7 (L80b) : `inputs` traverse le serveur et se range sur la
        ligne ; facultatif, il reste NULL quand il est absent."""
        base = {"agent": "inge-front", "harness": "dsh", "turn": "t-2",
                "model": "m", "session": None, "usd": 1.25, "input_tokens": 1,
                "cached_input_tokens": 0, "output_tokens": 1, "cum_usd": None,
                "cum_input_tokens": None, "cum_cached_input_tokens": None,
                "cum_output_tokens": None}
        resp = self.op("turn_costs.insert", [],
                       dict(base, inputs=["12", "human:7"]),
                       fence=("inge-front", OWNER, 42))
        self.assertEqual(resp.status, 200, resp.body)
        row = self.db.query(
            "SELECT inputs FROM turn_costs WHERE turn = 't-2'")[0]
        self.assertEqual(row["inputs"], ["12", "human:7"])
        resp = self.op("turn_costs.insert", [], dict(base, turn="t-3"),
                       fence=("inge-front", OWNER, 42))
        self.assertEqual(resp.status, 200, resp.body)
        row = self.db.query(
            "SELECT inputs FROM turn_costs WHERE turn = 't-3'")[0]
        self.assertIsNone(row["inputs"])

    def test_aucun_recu_ni_approbation(self):
        """Toute opération refusée par la table (approbations, nonces,
        reçus, canon…) : 404 sur les deux routes, rien d'exécuté."""
        names = [d + "." + m for d, ms in self.contract.refused.items() for m in ms]
        self.assertGreater(len(names), 150)
        # This exhaustive scope probe exceeds the production burst budget
        # as the interface grows. Its result must not depend on machine speed.
        self.app.limiter = RateLimiter(2 * len(names))
        self.app.ip_limiter = RateLimiter(2 * len(names))
        for name in names:
            for token, route in ((TOKEN, "/op"), (SESSION, "/session/op")):
                resp = self.request("POST", route, {"schema": C.SCHEMA_OP, "op": name,
                                                    "args": [], "kwargs": {}},
                                    token=token, key=C.new_idempotency_key())
                self.assertEqual((name, resp.status, resp.body["error"]),
                                 (name, 404, "op_not_allowed"))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM mesh_approvals")[0]["n"], 0)

    def test_upsert_ne_cree_rien(self):
        resp = self.op("agents.upsert", ["nouveau"], {
            "chantier": None, "harness": None, "host": None, "cwd": "/x", "session_id": None,
            "status": None, "status_text": None, "model": None, "budget_usd": None},
            fence=("nouveau", OWNER, 1))
        self.assertEqual(resp.body["error"], "forbidden_scope")
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM agent_registry"
                                       " WHERE name = 'nouveau'")[0]["n"], 0)


class RetraitTest(ServeurExecTest):
    """#3460 : un agent retiré n'est ni dans l'annuaire réduit de la session,
    ni destinataire d'un `mailbox.send` (refus serveur, pas seulement client)."""

    def test_retired_agent_is_out_of_the_directory_and_never_a_recipient(self):
        self.db.execute("UPDATE agent_registry SET retired_at = now(),"
                        " retired_by = 'human:x', retired_reason = 'test'"
                        " WHERE name = 'coord'")
        overview = self.op("agents.overview", token=SESSION).body["value"]
        self.assertNotIn("coord", [r["name"] for r in overview])
        self.assertIn("inge-front", [r["name"] for r in overview])
        refused = self.op("mailbox.send", ["inge-front", "coord", "x"],
                          {"host": None, "kind": "request", "payload": None,
                           "work_item_id": None, "signature": None, "signature_key": None,
                           "signed_payload": None, "nonce": None, "created_us": None,
                           "expires_us": None}, token=SESSION)
        self.assertEqual(refused.body["error"], "bad_args")
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM agent_mailbox"
                                       " WHERE recipient = 'coord'")[0]["n"], 0)


class FencingTest(ServeurExecTest):

    FENCE = ("inge-front", OWNER, 42)

    def test_expiry_during_row_lock_wait_uses_the_database_clock_after_lock(self):
        from ameesh.mediated_executor.dispatcher import fence_holds, session_lease_holds
        self.hold("inge-front", OWNER, 42, seconds=10)
        result, errors = [], []
        def contender():
            try:
                with self.pool.connection() as conn:
                    with conn.transaction() as tx:
                        result.append(fence_holds(tx, self.auth.verify(TOKEN), C.Fence(*self.FENCE)))
                        result.append(session_lease_holds(tx, self.auth.verify(SESSION)))
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=contender, daemon=True)
        try:
            with self.db.transaction() as tx:
                tx.query("SELECT name FROM agent_registry WHERE name = 'inge-front' FOR UPDATE")
                pid = tx.query("SELECT pg_backend_pid() AS pid")[0]["pid"]
                thread.start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    # PostgreSQL caches activity snapshots within a transaction.
                    # The psql connection can open after our first observation.
                    tx.query("SELECT pg_stat_clear_snapshot()")
                    blocked = tx.query(
                        "SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,))
                    if blocked:
                        break
                    time.sleep(0.01)
                self.assertTrue(blocked, "contender never waited for the row lock")
                self.assertTrue(tx.query(
                    "SELECT lease_expires_at > clock_timestamp() AS live"
                    " FROM agent_registry WHERE name = 'inge-front'")[0]["live"])
                # Wait through expiry without updating the locked row. An
                # EvalPlanQual row update would hide the stale-target defect.
                tx.query("SELECT pg_sleep(GREATEST(0, extract(epoch from"
                         " lease_expires_at - clock_timestamp())) + 0.05)"
                         " FROM agent_registry WHERE name = 'inge-front'")
        finally:
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(result, [False, False])

    def _writes(self):
        """(opération, args, kwargs) des écritures de portée B, tirées des
        jeux dorés."""
        out = []
        for case in _golden_cases():
            op = self.contract.operations.get(case["op"])
            if op and op.fence and case["name"].endswith("/ok"):
                corps = case["request"]["body"]
                out.append((op, corps["args"], corps["kwargs"]))
        return out

    def test_bail_perdu_rend_le_refus_et_n_ecrit_rien(self):
        writes = self._writes()
        self.assertGreaterEqual(len(writes), 29)
        losses = {
            "epoch": lambda: self.hold("inge-front", OWNER, 43),
            "echu": lambda: self.hold("inge-front", OWNER, 42, seconds=-5),
            "autre-executeur": lambda: self.hold("inge-front", "exec:9b9b:anna-portable:1", 42),
            "autre-hote": lambda: self.db.execute(
                "UPDATE agent_registry SET host = 'ailleurs' WHERE name = 'inge-front'"),
        }
        for loss, apply in losses.items():
            for op, args, kwargs in writes:
                with self.subTest(perte=loss, op=op.name):
                    self.reset()
                    apply()
                    before = self.snapshot()
                    resp = self.op(op.name, args, kwargs, fence=self.FENCE)
                    if loss == "autre-hote":
                        # l'agent n'est plus admis sur l'hôte : refus de portée
                        self.assertEqual(resp.body.get("error"), "forbidden_scope")
                        continue
                    self.assertEqual(resp.status, 200, resp.body)
                    self.assertTrue(resp.body.get("fenced"), op.name)
                    self.assertEqual(resp.body["value"], op.refusal)
                    self.assertEqual(self.snapshot(), before, op.name)

    def test_owner_d_un_autre_executeur_avec_la_bonne_enveloppe(self):
        """Un exécuteur ne peut pas écrire sous le bail d'un autre, même en
        recopiant son (owner, epoch)."""
        resp = self.op("agents.set_status", ["inge-front", "idle", "x", None],
                       fence=self.FENCE, token=SAME_HOST_OTHER_EXEC)
        self.assertTrue(resp.body.get("fenced"))
        self.assertEqual(self.row("inge-front")["status"], "idle")

    def test_ecriture_non_fencee_par_l_interface(self):
        resp = self.op("agents.set_status", ["inge-front", "blocked", "x", None],
                       fence=self.FENCE)
        self.assertFalse(resp.body.get("fenced"))
        self.assertEqual(self.row("inge-front")["status"], "blocked")
        self.hold("inge-front", OWNER, 43)
        resp = self.op("agents.set_status", ["inge-front", "idle", "y", None], fence=self.FENCE)
        self.assertTrue(resp.body.get("fenced"))
        self.assertEqual(self.row("inge-front")["status"], "blocked")

    def test_enveloppe_incoherente(self):
        resp = self.op("leases.begin_turn", ["inge-front", OWNER, 41, "x"], fence=self.FENCE)
        self.assertEqual(resp.body["error"], "bad_args")

    def test_ecriture_de_session_sous_bail_mort(self):
        before = self.snapshot()
        for token in (STALE_SESSION,):
            resp = self.op("work.note", [812, "build", "texte", "x"], token=token)
            self.assertEqual((resp.status, resp.body["error"]), (401, "token_expired"))
        self.hold("inge-front", OWNER, 42, seconds=-1)
        resp = self.op("work.note", [812, "build", "texte", "x"], token=SESSION)
        self.assertEqual(resp.body["error"], "token_expired")
        self.assertEqual(self.snapshot(), before)
        self.hold("inge-front", OWNER, 42)
        resp = self.op("work.note", [812, "build", "texte", "x"], token=SESSION)
        self.assertEqual(resp.status, 200)
        actor = self.db.query("SELECT actor FROM work_item_events ORDER BY id DESC LIMIT 1")
        self.assertEqual(actor[0]["actor"], "inge-front")

    def snapshot(self):
        return json.dumps([
            self.db.query("SELECT name, status, status_text, last_error, session_id,"
                          " session_account, pending_prompt, current_prompt, cwd, lease_owner,"
                          " lease_epoch, session_work_item, last_event_at"
                          " FROM agent_registry ORDER BY name"),
            self.db.query("SELECT id, delivered_at, meta FROM agent_mailbox ORDER BY id"),
            self.db.query("SELECT agent, turn, model FROM spend_pending ORDER BY agent"),
            self.db.query("SELECT count(*) AS n FROM turn_costs"),
            self.db.query("SELECT turn_id, status FROM turn_resources ORDER BY turn_id"),
            self.db.query("SELECT count(*) AS n FROM thread_index"),
            self.db.query("SELECT count(*) AS n FROM work_item_events"),
        ], default=str, sort_keys=True)


class IdempotenceTest(ServeurExecTest):

    SEND = {"host": None, "kind": "request", "payload": None, "work_item_id": None,
            "signature": None, "signature_key": None, "signed_payload": None, "nonce": None,
            "created_us": None, "expires_us": None}

    def count(self):
        return self.db.query("SELECT count(*) AS n FROM agent_mailbox")[0]["n"]

    def test_rejeu_meme_reponse_une_seule_ecriture(self):
        key = C.new_idempotency_key()
        first = self.op("mailbox.send", ["inge-front", "coord", "un"], self.SEND,
                        token=SESSION, key=key)
        n = self.count()
        again = self.op("mailbox.send", ["inge-front", "coord", "un"], self.SEND,
                        token=SESSION, key=key)
        self.assertEqual(again.body, first.body)
        self.assertEqual(again.headers.get(C.IDEMPOTENCY_REPLAYED_HEADER), "true")
        self.assertEqual(self.count(), n)
        other = self.op("mailbox.send", ["inge-front", "coord", "deux"], self.SEND,
                        token=SESSION, key=key)
        self.assertEqual((other.status, other.body["error"]), (409, "idempotency_mismatch"))
        self.assertEqual(self.count(), n)

    def test_rejeu_d_un_bail_perdu(self):
        self.hold("inge-front", OWNER, 43)
        key = C.new_idempotency_key()
        first = self.op("leases.begin_turn", ["inge-front", OWNER, 42, "x"],
                        fence=("inge-front", OWNER, 42), key=key)
        self.hold("inge-front", OWNER, 42)
        again = self.op("leases.begin_turn", ["inge-front", OWNER, 42, "x"],
                        fence=("inge-front", OWNER, 42), key=key)
        self.assertEqual(again.body, first.body)
        self.assertTrue(again.body["fenced"])
        self.assertNotEqual(self.row("inge-front")["status"], "running")

    def test_cle_obligatoire_et_bien_formee(self):
        resp = self.op("leases.renew", ["inge-front", OWNER, 42, 90.0],
                       fence=("inge-front", OWNER, 42), key=None)
        self.assertEqual(resp.body["error"], "idempotency_key_required")
        resp = self.op("leases.renew", ["inge-front", OWNER, 42, 90.0],
                       fence=("inge-front", OWNER, 42), key="x y")
        self.assertEqual(resp.body["error"], "bad_request")

    def test_cle_par_executeur(self):
        key = C.new_idempotency_key()
        self.availability("available", 5, token=OTHER_TOKEN)
        a = self.op("hosts.record", [{"load1": 1.0}], key=key)
        b = self.op("hosts.record", [{"load1": 2.0}], key=key, token=OTHER_TOKEN)
        self.assertEqual((a.status, b.status), (200, 200))
        self.assertEqual(b.body["value"]["host"], "autre-hote")

    def test_echec_non_memorise(self):
        key = C.new_idempotency_key()
        self.availability("draining", 2)
        self.free("inge-front")
        refused = self.op("leases.claim", ["inge-front", OWNER, 90.0],
                          {"require_responsible": False}, key=key)
        self.assertEqual(refused.body["error"], "host_unavailable")
        self.availability("available", 3)
        ok = self.op("leases.claim", ["inge-front", OWNER, 90.0],
                     {"require_responsible": False}, key=key)
        self.assertEqual(ok.status, 200)
        self.assertEqual(ok.body["value"]["lease_epoch"], 42)


class PorteTest(ServeurExecTest):

    def claim(self, ttl=90.0):
        return self.op("leases.claim", ["inge-front", OWNER, ttl], {"require_responsible": False})

    def test_reclamation_refusee_hors_disponibilite(self):
        self.free("inge-front")
        for state in ("draining", "stopped"):
            self.availability(state, 10 if state == "draining" else 11)
            resp = self.claim()
            self.assertEqual((resp.status, resp.body["error"]), (403, "host_unavailable"))
            claimable = self.op("agents.claimable", [HOST, ["inge-front"]],
                                {"require_responsible": False})
            self.assertEqual(claimable.body["value"], [])
        self.assertIsNone(self.row("inge-front")["lease_owner"])
        self.availability("available", 12, until_ts=time.time() - 5)
        self.assertEqual(self.claim().body["error"], "host_unavailable")
        self.availability("available", 13)
        self.assertEqual(self.claim().status, 200)

    def test_sequence_qui_recule_ignoree(self):
        self.availability("draining", 20)
        self.availability("available", 19)
        self.assertFalse(self.request("GET", "/host").body["available"])

    def test_sans_rapport_indisponible(self):
        self.db.execute("TRUNCATE exec_host_availability")
        self.free("inge-front")
        self.assertEqual(self.claim().body["error"], "host_unavailable")

    def test_ttl_borne_et_owner_d_autrui(self):
        self.free("inge-front")
        resp = self.claim(ttl=3600.0)
        self.assertEqual(resp.status, 200)
        self.assertLess(resp.body["value"]["lease_expires_ts"] - time.time(), 120)
        self.free("inge-front")
        resp = self.op("leases.claim", ["inge-front", "exec:9b9b:anna-portable:1", 90.0],
                       {"require_responsible": False})
        self.assertEqual(resp.body["error"], "forbidden_scope")

    def test_corps_de_disponibilite_controle(self):
        resp = self.request("PUT", "/host/availability", {"schema": C.SCHEMA_AVAILABILITY,
                                                          "state": "sleeping", "seq": 1})
        self.assertEqual(resp.body["error"], "bad_request")


class FluxTest(ServeurExecTest):

    def poll(self, after=None, wait=0.0, token=TOKEN):
        q = "?wait=%s" % wait + ("&after=%s" % after if after else "")
        return self.request("GET", "/events" + q, token=token)

    def test_filtrage_par_hote(self):
        start = self.poll().body["last_id"]
        self.hub.publish("agent_mail", {"to": "inge-front", "id": 812, "from": "coord"})
        self.hub.publish("agent_mail", {"to": "tresorier", "id": 900})
        self.hub.publish("agent_lease", {"agent": "inge-front", "epoch": 42})
        self.hub.publish("agent_lease", {"agent": "tresorier"})
        self.hub.publish("ameesh_budget", {"scope": ""})
        body = self.poll(start).body
        self.assertEqual(body["schema"], C.SCHEMA_EVENTS)
        self.assertEqual([e["channel"] for e in body["events"]],
                         ["agent_mail", "agent_lease", "ameesh_budget"])
        self.assertEqual(body["last_id"], "k3f9:5")
        other = self.poll(start, token=OTHER_TOKEN).body
        self.assertEqual([e["data"].get("to", e["data"].get("name")) for e in other["events"]],
                         ["tresorier", "tresorier", None])
        self.assertEqual(self.poll(body["last_id"], wait=0.2).body["events"], [])

    def test_attente_longue_reveillee(self):
        start = self.poll().body["last_id"]
        threading.Timer(0.2, self.hub.publish, ("agent_mail", {"to": "inge-front"})).start()
        t0 = time.monotonic()
        body = self.poll(start, wait=5).body
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual(len(body["events"]), 1)

    def test_trou_de_reprise(self):
        for after in ("a001:5", "k3f9:99", "mal"):
            body = self.poll(after).body
            self.assertEqual([e["channel"] for e in body["events"]], [E.RESET], after)
        hub = EventHub(None, ring_size=3, stream="k3f9")
        for i in range(6):
            hub.publish("ameesh_budget", {"i": i})
        events, last = hub.poll("k3f9:1", lambda: (), 0)
        self.assertEqual([e.channel for e in events], [E.RESET])
        events, last = hub.poll("k3f9:3", lambda: (), 0)
        self.assertEqual(len(events), 3)

    def test_sse(self):
        resp = self.request("GET", "/events", headers={"Accept": "text/event-stream",
                                                       "Last-Event-ID": self.hub.current()})
        self.assertIsNotNone(resp.stream)
        self.assertEqual(next(resp.stream), E.format_retry())
        self.hub.publish("agent_mail", {"to": "inge-front", "id": 812})
        block = next(resp.stream)
        events = list(E.parse_sse(block.splitlines(True)))
        self.assertEqual(events[0].data, {"to": "inge-front", "id": 812})
        self.assertEqual(events[0].id, "k3f9:1")
        resp.stream.close()

    def test_listen_reel(self):
        hub = EventHub(lambda: storage.of(self.connect()).wakeups.subscribe(list(E.CHANNELS)),
                       stream="live")
        hub.start()
        try:
            self.wait_for(lambda: hub.listening, timeout=10)
            start = hub.current()
            storage.of(self.db).mailbox.send(
                "coord", "inge-front", "réveil", host=None, kind="request", payload=None,
                work_item_id=None, signature=None, signature_key=None, signed_payload=None,
                nonce=None, created_us=None, expires_us=None)
            deadline = time.monotonic() + 10
            mail = []
            while not mail and time.monotonic() < deadline:
                events, start = hub.poll(start, lambda: {"inge-front"}, 1.0)
                mail += [e for e in events if e.channel == "agent_mail"]
            self.assertEqual(mail[0].data["to"], "inge-front")
        finally:
            hub.stop()


class BornesEtAuditTest(ServeurExecTest):

    def test_corps_trop_gros(self):
        resp = self.app.handle("POST", C.PREFIX + "/op", {"Authorization": "Bearer " + TOKEN},
                               b"x" * (C.MAX_BODY_BYTES + 1))
        self.assertEqual((resp.status, resp.body["error"]), (413, "too_large"))

    def test_debit_borne(self):
        app = ExecApp(self.dispatcher, self.auth, self.hub, mesh="m", rate_per_minute=3)
        codes = [app.handle("POST", C.PREFIX + "/op", {"Authorization": "Bearer " + TOKEN},
                            json.dumps(C.OpRequest("agents.get", ("inge-front",)).to_json())
                            .encode()).status for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        resp = app.handle("POST", C.PREFIX + "/op", {"Authorization": "Bearer " + TOKEN}, b"{}")
        self.assertEqual(resp.headers.get("Retry-After"), "2")

    def test_bornes_d_arguments(self):
        resp = self.op("mailbox.unread", ["inge-front", 10 ** 6])
        self.assertEqual(resp.status, 200)
        resp = self.op("operations.message_lots", [list(range(2000))])
        self.assertEqual(resp.body["error"], "bad_args")

    def test_jeton(self):
        self.assertEqual(self.request("GET", "/host", token=None).body["error"], "token_invalid")
        self.assertEqual(self.request("GET", "/host", token="amx1.inconnu").status, 401)
        self.auth.revoke(EXEC)
        resp = self.request("GET", "/host")
        self.assertEqual((resp.status, resp.body["error"]), (403, "executor_revoked"))

    def test_routes_non_servies(self):
        for method, sub in (("POST", "/enroll"), ("POST", "/token"),
                            ("POST", "/session-token"), ("GET", "/work/inge-front/bundle"),
                            ("POST", "/llm/deepseek/v1/chat/completions")):
            resp = self.request(method, sub, {})
            self.assertEqual((sub, resp.status), (sub, 404))

    def test_journal_d_audit(self):
        self.op("agents.set_status", ["inge-front", "idle", "x", None],
                fence=("inge-front", OWNER, 42))
        self.op("agents.get", ["tresorier"])
        self.op("agents.get", ["inge-front"])
        rows = self.db.query("SELECT op, status, error, agent, fenced FROM exec_audit"
                             " WHERE op LIKE 'agents.%%' ORDER BY id")
        self.assertEqual([(r["op"], r["status"], r["error"]) for r in rows],
                         [("agents.set_status", 200, None),
                          ("agents.get", 403, "forbidden_scope")])


class HttpTest(ServeurExecTest):
    """Le serveur stdlib de bout en bout (une requête par route utile)."""

    def test_http(self):
        server = ExecHTTPServer(self.app, ("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            conn.request("GET", C.PREFIX + "/health")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read())["schema"], C.SCHEMA_HEALTH)
            body = json.dumps(C.OpRequest("leases.renew", ("inge-front", OWNER, 42, 90.0), {},
                                          C.Fence("inge-front", OWNER, 42)).to_json())
            headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                       C.IDEMPOTENCY_HEADER: C.new_idempotency_key()}
            for replayed in (None, "true"):
                conn.request("POST", C.PREFIX + "/op", body, headers)
                resp = conn.getresponse()
                result = json.loads(resp.read())
                self.assertEqual(resp.status, 200, result)
                self.assertIsInstance(result["value"], float)
                self.assertEqual(resp.getheader(C.IDEMPOTENCY_REPLAYED_HEADER), replayed)
            conn.close()
            sse = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            sse.request("GET", C.PREFIX + "/events", headers={
                "Authorization": "Bearer " + TOKEN, "Accept": "text/event-stream"})
            resp = sse.getresponse()
            self.assertEqual(resp.getheader("Content-Type"), "text/event-stream; charset=utf-8")
            self.assertEqual(resp.readline(), b"retry: 3000\n")
            self.app.closing.set()
            sse.close()
        finally:
            self.app.closing.set()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10071 (manaty/ameesh#7305): journal tail and the exact go line.

Le journal de conversation reste privé : une session d'agent ne lit que le
sien, l'humain responsable que celui de son agent ; la lecture est bornée et
ne republie rien. La ligne `accord_go` ne porte que des références admises par
la grammaire fermée de #7631, et un go trouvé par son `seq` reste accepté par
un reçu à clé fichier.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import time
from unittest import mock

from ameesh import actions, actions_cli, conversation as C, conversation_cli
from ameesh import identity, mcp_actions, receipts, registry, storage
from ameesh.connectors.shell_noop import ShellNoopConnector

from .support import PgTestCase
from .test_7631_accord_cle_fichier import ALICE, AVATAR, POLICY, AccordBase
from .test_9650_action_schemas import GateBase, SEND
from .test_actions import ActionsBase


def add_agent(db, name, responsible="human:alice"):
    registry.upsert(db, name, harness="claude", host="pc")
    db.execute("UPDATE agent_registry SET responsible = %s WHERE name = %s",
               (responsible, name))


class TailStoreTest(PgTestCase):
    """Lecture bornée : bornes, filtres et aucune republication."""

    AGENT = "tail-reader"

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM conversation_log WHERE agent = %s", (self.AGENT,))
        self.db.execute("DELETE FROM conversation_heads WHERE agent = %s", (self.AGENT,))
        self.log = C.Log(self.db, self.cfg, agent=self.AGENT, project=None)
        self.first = self.log.append("human_message", "bonjour", author=ALICE)
        self.db.execute("UPDATE conversation_log SET created_at = now() - interval '3 days'"
                        " WHERE agent = %s AND seq = %s", (self.AGENT, self.first["seq"]))
        self.answer = self.log.append("text", "answer one")
        self.go = self.log.append("human_message", "go act_10071", author=ALICE)
        self.tool = self.log.append("tool", "tool", author="agent:" + self.AGENT)
        self.go_but_not = self.log.append("human_message", "goût de revenir", author=ALICE)
        self.long = self.log.append("human_message", "x" * (C.TAIL_EXCERPT + 50),
                                    author=ALICE)

    def test_tail_returns_newest_limit_in_ascending_order(self):
        view = C.tail(self.db, self.AGENT, limit=2)
        self.assertEqual([e["seq"] for e in view["entries"]],
                         [self.go_but_not["seq"], self.long["seq"]])
        self.assertTrue(view["more"])
        entry = view["entries"][0]
        self.assertEqual(set(entry), {"seq", "ts", "kind", "author", "text", "truncated",
                                      "lot", "project", "go"})

    def test_kind_go_grep_and_since_filters(self):
        humans = [e["text"] for e in C.tail(
            self.db, self.AGENT, kind="human_message", limit=10)["entries"]]
        self.assertEqual(humans, ["bonjour", "go act_10071", "goût de revenir",
                                  self.long["text"][:C.TAIL_EXCERPT]])
        self.assertEqual([e["text"] for e in C.tail(
            self.db, self.AGENT, go=True, limit=10)["entries"]], ["go act_10071"])
        self.assertEqual([e["text"] for e in C.tail(
            self.db, self.AGENT, grep="ANSWER", limit=10)["entries"]], ["answer one"])
        # `since` coupe au plus vieux : le premier message, daté de trois jours,
        # disparaît d'une fenêtre de 24 h.
        self.assertEqual([e["seq"] for e in C.tail(
            self.db, self.AGENT, since=time.time() - 86400, limit=10)["entries"]],
            [self.answer["seq"], self.go["seq"], self.tool["seq"],
             self.go_but_not["seq"], self.long["seq"]])

    def test_text_is_an_excerpt_and_truncation_is_explicit(self):
        view = C.tail(self.db, self.AGENT, kind="human_message", limit=1)
        entry = view["entries"][0]
        self.assertEqual(len(entry["text"]), C.TAIL_EXCERPT)
        self.assertTrue(entry["truncated"])
        self.assertNotIn("thread_text", json.dumps(view))

    def test_bounds_refuse_a_huge_or_invalid_request(self):
        for kwargs in ({"limit": 0}, {"limit": C.TAIL_LIMIT + 1}, {"kind": "bogus"},
                       {"since": float("inf")}, {"since": "now"},
                       {"grep": "x" * 513}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    C.tail(self.db, self.AGENT, **kwargs)

    def test_read_is_private_and_never_republished(self):
        before = self.db.query(
            "SELECT count(*) AS n FROM conversation_log WHERE agent = %s", (self.AGENT,))[0]["n"]
        pending = storage.of(self.db).conversations.pending_threads(self.AGENT)
        view = C.tail(self.db, self.AGENT, limit=10)
        self.assertEqual(len(view["entries"]), 6)
        after = self.db.query(
            "SELECT count(*) AS n FROM conversation_log WHERE agent = %s", (self.AGENT,))[0]["n"]
        self.assertEqual(before, after)
        self.assertEqual(storage.of(self.db).conversations.pending_threads(self.AGENT), pending)
        for entry in view["entries"]:
            self.assertNotIn("thread_text", entry)
            self.assertNotIn("session", entry)
            self.assertNotIn("turn", entry)
            self.assertNotIn("meta", entry)

    def test_a_native_copy_stays_pending_and_is_never_republished(self):
        """Une entrée liée à un projet garde sa copie R12 en attente : la
        lecture ne la draine pas, ne la marque pas livrée et ne la rend pas."""
        project = C.Log(self.db, self.cfg, agent=self.AGENT, project="ameesh")
        entry = project.append("human_message", "go act_thread", author=ALICE)
        before = self.db.query(
            "SELECT thread_text, thread_entry FROM conversation_log"
            " WHERE agent = %s AND seq = %s", (self.AGENT, entry["seq"]))[0]
        self.assertIsNotNone(before["thread_text"])
        view = C.tail(self.db, self.AGENT, kind="human_message", limit=10)
        self.assertNotIn("thread_text", json.dumps(view))
        after = self.db.query(
            "SELECT thread_text, thread_entry FROM conversation_log"
            " WHERE agent = %s AND seq = %s", (self.AGENT, entry["seq"]))[0]
        self.assertEqual(before, after)
        self.assertIsNone(after["thread_entry"])


class IdentityTest(PgTestCase):
    """Un agent ne lit que son journal lié ; l'humain que celui de son agent."""

    def setUp(self):
        super().setUp()
        add_agent(self.db, "mine", "human:alice")
        add_agent(self.db, "other", "human:bob")

    def test_agent_reads_only_its_own_bound_journal(self):
        binding = identity.Binding(name="mine", source="runner", ok=True)

        def reason(*_args, **_kwargs):
            return "this session belongs to agent mine"

        with mock.patch.object(conversation_cli.identity, "resolve_binding",
                               return_value=binding):
            self.assertEqual(conversation_cli.readable_agent(
                self.cfg, self.db, session_reason=reason), "mine")
            self.assertEqual(conversation_cli.readable_agent(
                self.cfg, self.db, "mine", session_reason=reason), "mine")
            with self.assertRaises(PermissionError):
                conversation_cli.readable_agent(
                    self.cfg, self.db, "other", session_reason=reason)

    def test_an_explicit_name_is_not_a_bound_session(self):
        binding = identity.Binding(name="mine", source="explicit", ok=True)
        with mock.patch.object(conversation_cli.identity, "resolve_binding",
                               return_value=binding):
            with self.assertRaises(PermissionError) as caught:
                conversation_cli.readable_agent(
                    self.cfg, self.db, session_reason=lambda *_a, **_k: "AGENT_MAIL_NAME")
        self.assertIn("bound session", str(caught.exception))

    def test_human_reads_only_their_agents_journal(self):
        def reason(*_args, **_kwargs):
            return None

        self.assertEqual(conversation_cli.readable_agent(
            self.cfg, self.db, "mine", session_reason=reason, human="human:alice"), "mine")
        for requested, who in (("mine", "human:bob"), ("other", "human:alice"),
                               ("unknown", "human:alice"), (None, "human:alice")):
            with self.subTest(requested=requested, who=who):
                with self.assertRaises(PermissionError):
                    conversation_cli.readable_agent(
                        self.cfg, self.db, requested, session_reason=reason, human=who)

    def test_human_without_a_responsible_is_refused(self):
        add_agent(self.db, "orphan", "")
        with self.assertRaises(PermissionError):
            conversation_cli.readable_agent(
                self.cfg, self.db, "orphan", session_reason=lambda *_a, **_k: None,
                human="human:alice")


class TailCliTest(PgTestCase):
    """La commande rend le seq et les champs attendus, et n'écrit pas."""

    def setUp(self):
        super().setUp()
        add_agent(self.db, "smichea-avatar", "human:alice")
        add_agent(self.db, "bob-avatar", "human:bob")
        self.db.execute("DELETE FROM conversation_log WHERE agent = 'smichea-avatar'")
        self.db.execute("DELETE FROM conversation_heads WHERE agent = 'smichea-avatar'")
        log = C.Log(self.db, self.cfg, agent="smichea-avatar", project=None)
        log.append("human_message", "go act_abc", author=ALICE)
        log.append("text", "answer")

    def run_cli(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(AGENT_MAIL_NAME="",
                                                  AMEESH_RUNNER_ID="",
                                                  AMEESH_LEASE_EPOCH="")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with mock.patch.object(conversation_cli.decisions, "agent_session_reason",
                                   return_value=None), \
                    mock.patch.object(conversation_cli.decisions, "current_human",
                                      return_value="human:alice"):
                code = conversation_cli.main(list(argv))
        return code, out.getvalue()

    def test_json_tail_of_the_responsible_human(self):
        code, out = self.run_cli("tail", "smichea-avatar", "--kind", "human_message",
                                 "--json")
        self.assertEqual(code, 0, out)
        view = json.loads(out)
        self.assertEqual((view["agent"], len(view["entries"])), ("smichea-avatar", 1))
        entry = view["entries"][0]
        self.assertEqual((entry["kind"], entry["author"], entry["text"]),
                         ("human_message", ALICE, "go act_abc"))
        self.assertTrue(entry["go"])
        self.assertEqual(entry["accord"], "smichea-avatar#%d" % entry["seq"])
        self.assertIsInstance(entry["ts"], float)

    def test_text_tail_shows_the_accord_reference(self):
        code, out = self.run_cli("tail", "smichea-avatar", "--go")
        self.assertEqual(code, 0, out)
        self.assertIn("--accord smichea-avatar#", out)
        self.assertIn("journal of smichea-avatar", out)

    def test_a_foreign_agent_is_refused_by_the_command(self):
        code, out = self.run_cli("tail", "bob-avatar", "--json")
        self.assertEqual(code, 2)
        self.assertIn("not responsible", out)

    def test_the_go_line_is_accepted_by_check_accord_entry(self):
        """Fini quand : le go retrouvé par `seq` est accepté par un reçu clé
        fichier (ici la vérification directe de l'accord)."""
        code, out = self.run_cli("tail", "smichea-avatar", "--go", "--json")
        self.assertEqual(code, 0, out)
        seq = json.loads(out)["entries"][0]["seq"]
        accord = {"agent": "smichea-avatar", "seq": seq}
        gesture = receipts.gesture_of_action(
            {"action_id": "act_abc", "operation": "send", "target": "mailbox:x",
             "work_item": None})
        code, reason = receipts.check_accord_entry(
            self.db, accord, ALICE, int(time.time()) + 5, receipts.Policy(),
            gesture=gesture, ref="test")
        self.assertEqual(code, "", reason)


class AccordGoTest(AccordBase):
    """`accord_go` d'une action et d'un grant : la ligne marche, rien de plus."""

    def setUp(self):
        super().setUp()
        self.noop = ShellNoopConnector(os.path.join(self.tmp, "noop"), timeout=10.0)

    def propose(self):
        return actions.propose(self.db, self.noop, operation="prod-deploy",
                               project="demo", proposed_by="agent:bureau",
                               target="prod:ameesh", args={"version": "1.0"},
                               action_class="irreversible")

    def check(self, text, gesture, *, author=ALICE):
        accord = self.go(text=text, author=author)
        return receipts.check_accord_entry(
            self.db, accord, ALICE, int(time.time()) + 5, receipts.Policy(),
            gesture=gesture)

    def test_action_accord_go_satisfies_check_accord_entry(self):
        action = self.propose()
        line = receipts.accord_go(receipts.gesture_of_action(action))
        self.assertEqual(line, "go %s" % action["action_id"])
        self.assertEqual(self.check(line, receipts.gesture_of_action(action)), ("", ""))
        # un mot hors références reste refusé
        code, reason = self.check(line + " demain",
                                  receipts.gesture_of_action(action))
        self.assertEqual(code, receipts.ACCORD)
        self.assertIn("outside the gesture references", reason)

    def test_grant_accord_go_satisfies_check_accord_entry(self):
        request = receipts.standing_request(
            approver=ALICE, connector="shell-noop", operations=["prod-deploy", "stop"],
            action_class="irreversible", until=int(time.time()) + 3600,
            requested_by="agent:bureau")
        gesture = receipts.gesture_of_standing(request["standing"])
        line = receipts.accord_go(gesture)
        self.assertEqual(line, "go shell-noop prod-deploy stop mandat")
        self.assertEqual(self.check(line, gesture), ("", ""))
        code, _reason = self.check(line + " plus tard", gesture)
        self.assertEqual(code, receipts.ACCORD)

    def test_a_go_found_by_seq_is_accepted_by_a_file_key_receipt(self):
        action = self.propose()
        line = receipts.accord_go(receipts.gesture_of_action(action))
        self.go(text=line)
        view = C.tail(self.db, AVATAR, kind="human_message", go=True, limit=10)
        self.assertEqual(len(view["entries"]), 1)
        seq = view["entries"][0]["seq"]
        request = actions.approval_request(
            action, ALICE, accord={"agent": AVATAR, "seq": seq})
        approved = actions.approve(self.db, action["action_id"],
                                   self.key.receipt(request), policy=POLICY, by="bureau")
        self.assertEqual(approved["state"], "approved")


class ActionCliGoTest(ActionsBase):
    """Les sorties CLI et MCP portent la ligne exacte."""

    def propose_cli(self, operation="send", *extra):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(AGENT_MAIL_NAME="")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = actions_cli.main([
                "action", "propose", "--connector", "shell-noop",
                "--operation", operation, "--project", "demo", "--target", "client:42",
                "--args", "{}", "--by", "agent:bureau", "--json",
                "--noop-dir", self.noop_dir, *extra])
        return code, out.getvalue()

    def test_propose_and_show_expose_accord_go(self):
        code, out = self.propose_cli()
        self.assertEqual(code, 0, out)
        action = json.loads(out)
        self.assertEqual(action["accord_go"], "go %s" % action["action_id"])
        shown = io.StringIO()
        with mock.patch.dict(os.environ, self.env(AGENT_MAIL_NAME="")), \
                contextlib.redirect_stdout(shown):
            code = actions_cli.main(["action", "show", action["action_id"], "--json"])
        self.assertEqual(code, 0, shown.getvalue())
        self.assertEqual(json.loads(shown.getvalue())["accord_go"],
                         "go %s" % action["action_id"])
        text = io.StringIO()
        with mock.patch.dict(os.environ, self.env(AGENT_MAIL_NAME="")), \
                contextlib.redirect_stdout(text):
            actions_cli.main(["action", "show", action["action_id"]])
        self.assertIn("accord_go : go %s" % action["action_id"], text.getvalue())

    def test_a_class_without_receipt_has_no_accord_go(self):
        # `note` est réversible : aucune classe de reçu par défaut, aucune
        # ligne à taper.
        code, out = self.propose_cli("note")
        self.assertEqual(code, 0, out)
        action = json.loads(out)
        self.assertFalse(action["requires_receipt"])
        self.assertNotIn("accord_go", action)


class DescribeGoTest(GateBase):
    def describe(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env()), \
                contextlib.redirect_stdout(out):
            code = actions_cli.main(["action", "describe", *argv])
        return code, out.getvalue()

    def test_describe_json_and_text_show_the_grant_go(self):
        code, out = self.describe("--project", "demo", "--json")
        self.assertEqual(code, 0, out)
        by_tool = {row["tool"]: row for row in json.loads(out)["operations"]}
        self.assertEqual(by_tool["typed_mail__send"]["accord_go"],
                         "go typed-mail send mandat")
        self.assertNotIn("accord_go", by_tool["bench_journal__publish"])
        code, out = self.describe("typed-mail", "send", "--project", "demo")
        self.assertEqual(code, 0, out)
        self.assertIn("accord_go: go typed-mail send mandat", out)

    def test_mcp_needs_ok_carries_the_action_go(self):
        answer = self.call("typed_mail__send", dict(SEND))
        self.assertEqual(answer["status"], "needs_ok")
        self.assertEqual(answer["accord_go"], "go %s" % answer["action_id"])

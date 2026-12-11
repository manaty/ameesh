# SPDX-License-Identifier: AGPL-3.0-only
"""ameesh mcp actions — typed front door to the action gate (#9650, manaty/ameesh#6881).

A stdio MCP server (JSON-RPC 2.0, one message per line). It exposes one tool
per operation admitted for the caller's project (a canon class in
``action_classes``), named ``<connector>__<operation>`` (``example_mail__send``, see
``action_schemas.tool_name``).
A typed operation's input schema is the module's ``ACTION_SCHEMAS`` args
schema; an untyped one takes ``{target, args}`` and says so.

A call never goes around the gate; it does exactly what
``action propose``, ``action approve --standing`` and ``action execute`` do:

1. validate the input (refused before anything is recorded);
2. derive the target from the args (typed) or take it (untyped);
3. ``actions.propose`` as the caller (``agent:$AGENT_MAIL_NAME``);
4. ``actions.approve(standing=True)``: no covering standing approval →
   ``needs_ok`` with the action id and its summary, the action stays
   ``proposed`` for a human receipt;
5. ``actions.execute``: ``confirmed``, ``failed`` or ``unknown``.

Declared in an agent card as ``mcp:ameesh-actions``: a built-in server
(``spawn.BUILTIN_SERVERS``) that runs ``ameesh mcp actions`` without a
project ``.mcp.json`` entry, with the exact tools
(``mcp__ameesh-actions__example_mail__send``) in ``enforce`` mode.

  ameesh mcp actions [--project P]
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import action_schemas, actions, connectors, config as config_mod, db as db_mod, receipts

SERVER = "ameesh-actions"
PROTOCOL = "2025-06-18"


class Gate:
    """The project, caller and database the tools act for."""

    def __init__(self, db, project, proposer, *, connector=None, policy=None, limits=None):
        self.db = db
        #: callable → the canon's standing policy (spend caps), or None
        self.limits = limits
        self.project = project
        self.proposer = proposer
        self.connector = connector or (lambda name: connectors.get(name))
        self.policy = policy

    def operations(self):
        """Admitted operations by tool name (`action_schemas.tool_name`: unique
        by construction; a clash would be a hash collision and stops the call
        rather than hiding an operation)."""
        tools = {}
        for row in action_schemas.admitted(self.db, self.project):
            other = tools.setdefault(row["tool"], row)
            if other is not row:
                raise ValueError("tool name %s serves %s/%s and %s/%s" % (
                    row["tool"], other["connector"], other["operation"],
                    row["connector"], row["operation"]))
        return tools

    def tools(self):
        listed = []
        for name, row in sorted(self.operations().items()):
            schema = row["schema"]
            text = "%s %s (class %s, project %s)." % (row["connector"], row["operation"],
                                                     row["class"], self.project)
            if schema is None:
                text += " UNTYPED: the module declares no schema; give the target and the args."
            else:
                text += " %s Target: %s." % (schema["description"],
                                             action_schemas.target_text(schema["target"]))
            if row["class"] == "costly":
                text += (" Spend: amount in minor units and currency are required%s."
                         % ("; the args go under `args`" if schema is not None else ""))
            listed.append({"name": name, "description": text,
                           "inputSchema": action_schemas.tool_input(row)})
        return listed

    def call(self, name, arguments):
        """The gate's answer for one tool call (a dict with a ``status``)."""
        row = self.operations().get(name)
        if row is None:
            return {"status": "refused", "code": "unknown_tool",
                    "reason": "no admitted operation %r for project %s" % (name, self.project)}
        if arguments is None:
            arguments = {}
        try:
            args, target, amount, currency = action_schemas.parse_input(row, arguments)
        except action_schemas.InvalidArgs as exc:
            return {"status": "refused", "code": actions.INVALID, "errors": exc.errors,
                    "reason": "invalid args, nothing recorded"}
        limits = None
        if isinstance(args, dict) and "spend" in args:
            # #7865: a spend description is checked against the canon's caps,
            # as `action propose` does; without a readable canon it is refused.
            limits = self.limits() if self.limits else None
            if limits is None:
                return {"status": "refused", "code": receipts.CANON,
                        "reason": "no readable canon for a spend description"}
        try:
            connector = self.connector(row["connector"])
            action = actions.propose(self.db, connector, project=self.project,
                                     operation=row["operation"], args=args, target=target,
                                     proposed_by=self.proposer, amount=amount,
                                     currency=currency, limits=limits)
        except actions.ActionError as exc:
            return {"status": "refused", "code": exc.code, "reason": exc.reason}
        except connectors.ConnectorError as exc:
            return {"status": "refused", "code": actions.CONNECTOR, "reason": str(exc)}
        action_id = action["action_id"]
        try:
            actions.approve(self.db, action_id, None, standing=True, policy=self.policy,
                            by=self.proposer)
        except actions.ActionError as exc:
            if exc.code != actions.NO_COVER:
                return {"status": "refused", "code": exc.code, "reason": exc.reason,
                        "action_id": action_id, "state": action["state"]}
            return {"status": "needs_ok", "action_id": action_id, "state": "proposed",
                    "class": action["class"], "target": target,
                    "summary": actions.summary(action),
                    # #10071 : la ligne exacte à taper, références admises
                    "accord_go": receipts.accord_go(receipts.gesture_of_action(action)),
                    "next": "a human approves it: ameesh action request %s "
                            "--approver human:<id>" % action_id}
        try:
            result = actions.execute(self.db, action_id, connector, policy=self.policy,
                                     by=self.proposer)
        except actions.ActionError as exc:
            current = actions.get(self.db, action_id) or action
            return {"status": "refused", "code": exc.code, "reason": exc.reason,
                    "action_id": action_id, "state": current["state"]}
        return {"status": result["state"], "action_id": action_id,
                "state": result["state"], "attempt": result.get("attempt"),
                "external_ref": result.get("external_ref"),
                "detail": result.get("detail") or ""}


def _result(answer):
    return {"content": [{"type": "text",
                         "text": json.dumps(answer, ensure_ascii=False, sort_keys=True)}],
            "structuredContent": answer,
            "isError": answer["status"] not in ("confirmed", "needs_ok")}


def handle(gate, message):
    """One JSON-RPC message → its response (None for a notification)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    method = message.get("method")
    if "id" not in message:
        return None  # notifications (initialized, cancelled): nothing to answer
    ident = message["id"]
    params = message.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        from . import version as ameesh_version
        return ok({"protocolVersion": version if isinstance(version, str) else PROTOCOL,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": getattr(gate, "server_name", SERVER), "version": ameesh_version()}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": gate.tools()})
    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return {"jsonrpc": "2.0", "id": ident,
                    "error": {"code": -32602, "message": "tools/call: name expected"}}
        return ok(_result(gate.call(params["name"], params.get("arguments"))))
    return {"jsonrpc": "2.0", "id": ident,
            "error": {"code": -32601, "message": "method not found: %s" % (method,)}}


def respond(gate, line):
    """The serialized answer to one input line, or None (notification).

    One bad message never stops the server: whatever fails while handling or
    serializing it becomes a JSON-RPC internal error for that message."""
    try:
        message = json.loads(line)
    except ValueError:
        return json.dumps({"jsonrpc": "2.0", "id": None,
                           "error": {"code": -32700, "message": "parse error"}})
    try:
        response = handle(gate, message)
        return None if response is None else json.dumps(response, ensure_ascii=False,
                                                         allow_nan=False)
    except Exception as exc:  # noqa: BLE001
        ident = message.get("id") if isinstance(message, dict) else None
        return json.dumps({"jsonrpc": "2.0", "id": ident,
                           "error": {"code": -32603,
                                     "message": "%s: %s" % (type(exc).__name__, exc)}},
                          ensure_ascii=False, default=str)


def serve(gate, reader, writer):
    for line in reader:
        if not line.strip():
            continue
        text = respond(gate, line)
        if text is not None:
            writer.write(text + "\n")
            writer.flush()


def caller_project(cfg, db, explicit=None):
    """``--project``, else ``AMEESH_PROJECT``, else the caller's primary project."""
    if explicit:
        return explicit
    if cfg.project:
        return cfg.project
    name = os.environ.get("AGENT_MAIL_NAME")
    if name:
        from . import projects
        rows = db.query("SELECT * FROM agent_registry WHERE name = %s", (name,))
        if rows:
            names = projects.agent_projects(rows[0])
            if names:
                return names[0]
    return None


def main(argv):
    parser = argparse.ArgumentParser(prog="ameesh mcp actions",
                                     description="typed MCP front door to the action gate")
    parser.add_argument("--project", default=None,
                        help="project (default AMEESH_PROJECT, else the caller's)")
    args = parser.parse_args(argv)
    name = os.environ.get("AGENT_MAIL_NAME")
    if not name:
        print("ameesh mcp actions: AGENT_MAIL_NAME is required (the proposer)",
              file=sys.stderr)
        return 2
    cfg = config_mod.load()
    db = db_mod.open_db(cfg)
    try:
        project = caller_project(cfg, db, args.project)
        if not project:
            print("ameesh mcp actions: no project (--project or AMEESH_PROJECT)",
                  file=sys.stderr)
            return 2
        def limits():
            from . import actions_cli
            canon = actions_cli._canon(cfg, None)
            return canon.standing_policy() if canon is not None else None

        serve(Gate(db, project, "agent:%s" % name, limits=limits), sys.stdin, sys.stdout)
    finally:
        db.close()
    return 0

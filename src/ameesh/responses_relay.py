# SPDX-License-Identifier: AGPL-3.0-only
"""Experimental Responses transport for a server-selected plan grant.

Admission owns account selection and the ledger marker. The transport never
accepts an upstream, account, token or tier from the caller. Credentials are
resolved on the relay host after authenticating each request.

This transport was prepared for an application-managed OAuth token; it is not
a native Codex auth.json adapter. It must not be wired to native credentials
without an independently supported transport and per-human authorization.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import urllib.parse
from typing import Protocol

from . import relay

PATH = relay.PREFIX + "codex/v1/responses"
CLIENT_TOOLS = frozenset(("function", "custom", "web_search", "web_search_preview"))


def shared_resource(body):
    """Account-scoped stored objects cannot be reached through a turn grant."""
    if body.get("previous_response_id") or body.get("conversation"):
        return True
    tools = body.get("tools") or []
    if not isinstance(tools, list) or any(
            not isinstance(tool, dict) or tool.get("type") not in CLIENT_TOOLS for tool in tools):
        return True
    pending = [body.get("input")]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, dict):
            if value.get("type") == "item_reference" or value.get("file_id"):
                return True
            pending.extend(value.values())
    return False


@dataclasses.dataclass(frozen=True)
class PlanGrant:
    """Private server material; never serialize this object to a client."""
    account: str
    base_url: str
    access_token: str = dataclasses.field(repr=False)

    def __post_init__(self):
        relay.check_upstream(self.base_url)
        if not self.account or not self.access_token or any(
                c in self.access_token for c in "\r\n"):
            raise ValueError("invalid server plan grant")


class Grants(Protocol):
    def resolve(self, identity: relay.Identity, model: str) -> PlanGrant:
        """Recheck the admission and return this turn's pinned plan account."""

    def begin(self, identity: relay.Identity, grant: PlanGrant):
        """Commit a request marker BEFORE forwarding; return its identity."""

    def record(self, marker, identity: relay.Identity, grant: PlanGrant,
               usage: relay.Usage) -> None:
        """Settle that marker on the selected plan account (zero paid USD).

        An interrupted stream remains conservative. Failed settlement must
        leave the durable marker open, so it cannot look like a free request.
        """


class ResponsesRelay:
    def __init__(self, grants: Grants, policy: relay.ModelPolicy):
        self.grants = grants
        self.policy = policy

    def handle(self, parent: relay.Relay, handler) -> None:
        identity = None
        slot = False
        try:
            if handler.command != "POST" or urllib.parse.urlsplit(handler.path).path != PATH:
                raise relay.Refused(404, "not_found_error", "unknown Responses route")
            identity = parent._authenticate(handler, tier="plan")
            if not identity.turn:
                raise relay.Refused(403, "permission_error", "turn-scoped grant required")
            from . import db as db_mod, migrations
            try:
                with parent._db_lock:
                    migrations.require_compatible_writer(parent.db)
            except db_mod.DbError:
                raise relay.Refused(503, "api_error", "relay schema compatibility unavailable") from None
            wait = parent.limiter.take(identity.agent)
            if wait:
                raise relay.Refused(429, "rate_limit_error", "relay rate exceeded", wait)
            raw = parent._read_body(handler)
            body = parent._parse(raw)
            model = body.get("model")
            if not isinstance(model, str) or not model:
                raise relay.Refused(400, "invalid_request_error", "model required")
            try:
                reason = self.policy.refusal(identity, model)
            except Exception:
                raise relay.Refused(503, "api_error", "model policy unavailable") from None
            if reason:
                raise relay.Refused(403, "permission_error", reason)
            if body.get("stream") is not True:
                raise relay.Refused(400, "invalid_request_error", "plan responses require streaming")
            # Stored responses and background tasks outlive the turn bearer.
            if (body.get("store") is True or body.get("background") is True
                    or shared_resource(body)):
                raise relay.Refused(400, "invalid_request_error", "persistent responses unavailable")
            body["store"] = False
            body["background"] = False
            asked = body.get("max_output_tokens")
            cap = parent.config.max_tokens
            if type(asked) is not int or not 0 < asked <= cap:
                body["max_output_tokens"] = cap
            try:
                grant = self.grants.resolve(identity, model)
            except relay.Refused:
                raise
            except Exception:
                raise relay.Refused(503, "api_error", "turn grant unavailable") from None
            if not isinstance(grant, PlanGrant):
                raise relay.Refused(503, "api_error", "plan grant unavailable")
            if not parent.limiter.enter(identity.agent):
                raise relay.Refused(429, "rate_limit_error", "too many relay streams", 1.0)
            slot = True
            self._forward(parent, handler, identity, grant, body, len(raw))
        except relay.Refused as exc:
            parent._error(handler, exc)
        finally:
            if slot:
                parent.limiter.leave(identity.agent)

    def _forward(self, parent, handler, identity, grant, body, request_bytes):
        try:
            marker = self.grants.begin(identity, grant)
        except Exception:
            raise relay.Refused(503, "api_error", "turn accounting unavailable") from None
        if marker is None:
            raise relay.Refused(503, "api_error", "turn accounting unavailable")
        meter = relay.ResponsesUsageMeter(body["model"])
        parts = urllib.parse.urlsplit(grant.base_url)
        path = parts.path.rstrip("/") + "/responses"
        conn = None
        headers_sent = False
        try:
            conn = parent._connection(grant.base_url)
            # Construct a fresh allowlist: never forward client credentials,
            # account overrides, cookies, request URLs or arbitrary headers.
            headers = {"Authorization": "Bearer " + grant.access_token,
                       "Content-Type": "application/json", "Accept": "text/event-stream"}
            conn.request("POST", path, json.dumps(body).encode(), headers)
            response = conn.getresponse()
            if response.status != 200:
                # Provider errors can contain server credential diagnostics.
                raise relay.Refused(503, "api_error", "plan provider unavailable")
            ctype = response.getheader("content-type", "application/json")
            if not ctype.lower().startswith("text/event-stream"):
                raise relay.Refused(502, "api_error", "provider stream unavailable")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.close_connection = True
            handler.end_headers()
            headers_sent = True
            parent._pipe_stream(handler, response, meter)
        except (OSError, http.client.HTTPException):
            if not headers_sent:
                raise relay.Refused(503, "api_error", "plan provider unavailable") from None
            # Headers may already have been sent. Closing the stream preserves
            # the response framing; the durable marker retains uncertainty.
            handler.close_connection = True
        finally:
            try:
                if conn is not None:
                    conn.close()
            finally:
                usage = relay.settle(meter.usage, request_bytes, body["max_output_tokens"])
                try:
                    self.grants.record(marker, identity, grant, usage)
                except Exception:
                    relay.log.error("Responses usage unsettled (agent=%s)", identity.agent)

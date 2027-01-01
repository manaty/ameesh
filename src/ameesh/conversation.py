# SPDX-License-Identifier: AGPL-3.0-only
"""L78: shared conversation detail, R12 outbox and nonblocking harness sink.

`Log` is the synchronous application API (L77 inputs, L79 history).
`Recorder.on_event(raw, parsed)` is safe for L75 reader threads: it only
queues bounded, selected fields. Its writer owns a separate connection.
No tool arguments, output, reasoning or protocol envelope are persisted.
"""
from __future__ import annotations

import json
import math
import queue
import re
import threading
import time
from collections.abc import Mapping

from . import adapters, db as db_mod, fil, storage

SCHEMA = "ameesh-conversation/1"
#: #10071 : lecture bornée du journal de l'agent (recherche d'un « go »).
TAIL_SCHEMA = "ameesh-conversation-tail/1"
TAIL_LIMIT = 500
TAIL_PAGE = 500
TAIL_SCAN = 5000
TAIL_EXCERPT = 500
CHANNEL = "ameesh_chat"
TEXT_LIMIT = 20_000
THREAD_LIMIT = 100_000
DETAIL_DAYS = 90
SLICE_SECONDS = 0.5
KINDS = frozenset(("human_message", "input", "text", "tool", "turn_end", "state"))
_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.:/-]{0,79}")
_ACP_KINDS = frozenset(("read", "edit", "delete", "move", "search", "execute", "think", "fetch", "other"))
_TOOL_STATES = frozenset(("pending", "in_progress", "started", "updated", "completed", "failed"))


def identifier(value, *, optional=False):
    if optional and value in (None, ""):
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or "\0" in value:
        raise ValueError("conversation identifier must contain 1 to 256 characters")
    return value


def bounded(text, limit=TEXT_LIMIT):
    value = str(text or "").replace("\0", "�")
    return value[:limit], len(value) > limit


def metadata(value):
    """Explicit allowlist: no raw protocol dictionaries or tool outputs."""
    value = value or {}
    out = {}
    for key in ("status", "tool", "child", "report_kind"):
        if isinstance(value.get(key), str):
            out[key] = bounded(value[key], 256)[0]
    # #7034 : le lien d'un rapport/copie avec son enfant ; des entiers bornés,
    # jamais le corps ni un secret.
    for key in ("child_seq", "copied_from"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and 0 <= number < 2**63:
            out[key] = number
    for key in ("cost_usd", "duration_s", "dropped"):
        number = value.get(key)
        if isinstance(number, (int, float)) and not isinstance(number, bool) \
                and math.isfinite(number) and number >= 0:
            out[key] = number
    if isinstance(value.get("usage"), Mapping):
        usage = {}
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens", "cached_input_tokens",
                    "context_tokens", "context_window"):
            number = value["usage"].get(key)
            if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                usage[key] = number
        out["usage"] = usage
    return out


class Log:
    def __init__(self, db, cfg, *, agent, project=None, lot=None):
        """One agent's journal; `project` also names its readable R12 thread.

        Without a project there is no project feed: the entries stay in
        `conversation_log` (a lot's thread is chosen by the caller through
        `fil.conversation_project`). The executor's default project is never
        a fallback here — an avatar or an agent without a declared project
        has a private conversation (#7668, vie privée)."""
        self.db, self.cfg = db, cfg
        self.agent = identifier(agent)
        self.project = identifier(project, optional=True)
        self.lot = identifier(str(lot) if lot is not None else None, optional=True)
        self.store = storage.of(db).conversations

    def append(self, kind, text="", *, author=None, session=None, turn=None,
               event_id=None, meta=None, thread_text=None, truncated=False,
               thread=True):
        """One entry; `thread=False` when the caller already wrote the readable
        R12 copy of this message (L83: `mail.send` for a chat message): the
        entry then carries no second outbox, and `thread_text` is refused."""
        if kind not in KINDS:
            raise ValueError("unknown conversation kind: %s" % kind)
        if thread_text is not None and kind not in ("human_message", "turn_end"):
            raise ValueError("only human messages and final answers go to the R12 outbox")
        if not thread:
            if thread_text is not None:
                raise ValueError("thread=False: the readable copy is already written; "
                                 "thread_text is not accepted")
        elif kind == "human_message" and thread_text is None:
            thread_text = text
        short, cut = bounded(text)
        full, thread_cut = bounded(thread_text, THREAD_LIMIT)
        if self.project is None:
            # A private conversation has no R12 copy: nothing is queued, so
            # `drain_threads` cannot later publish it to a project feed.
            full, thread_cut = None, False
        if thread_cut:
            full = full[:THREAD_LIMIT - 40] + "\n[conversation text truncated]"
        return self.store.append(
            agent=self.agent, kind=kind, text=short, truncated=cut or thread_cut or truncated,
            author=identifier(author or "agent:" + self.agent),
            session=identifier(session, optional=True), turn=identifier(turn, optional=True),
            event_id=identifier(event_id, optional=True), meta=metadata(meta),
            project=self.project, lot=self.lot,
            thread_text=full if thread_text is not None else None)

    def drain_threads(self, *, limit=32, transport=None, deadline=None):
        """At-least-once delivery; a failed post remains pending past detail
        retention, until thread retention (`prune`).

        A private log (no project) publishes nothing: pending copies left by
        an earlier, project-bound writer are acknowledged without a post, so
        they are never replayed into a project feed (#7668)."""
        if self.project is None:
            with self.db.transaction() as tx:
                store = storage.of(tx).conversations
                for row in store.pending_threads(self.agent, limit=limit):
                    store.thread_delivered(self.agent, int(row["seq"]), "")
            return 0
        done = 0
        with self.db.transaction() as tx:
            store = storage.of(tx).conversations
            for row in store.pending_threads(self.agent, limit=limit):
                # Make progress on the oldest entry. A hook can leave the
                # remainder pending to deliver its mailbox before host expiry.
                if done and deadline is not None and time.monotonic() >= deadline:
                    break
                entry = fil.record(
                    self.cfg, tx, sender=row["author"],
                    transport=transport,
                    recipients=[self.agent] if row["kind"] == "human_message" else [],
                    text=row["thread_text"], ts=row["ts"], project=row["project"], lot=row["lot"],
                    meta={"conversation": {"agent": self.agent, "seq": row["seq"],
                                            "turn": row["turn"]}})
                if entry is None:
                    break
                store.thread_delivered(self.agent, int(row["seq"]), entry)
                done += 1
        return done

    def prune(self, *, now=None, days=DETAIL_DAYS, thread_days=None):
        """Detail past `days`; an R12 entry never delivered goes only past
        thread retention (L361): its thread entry would expire on arrival.
        `thread_days`: `thread_retention_days` by default, 0 = kept until sent."""
        if not isinstance(days, (int, float)) or not math.isfinite(days) or days <= 0:
            raise ValueError("conversation retention must be positive")
        if thread_days is None:
            thread_days = getattr(self.cfg, "thread_retention_days", fil.THREAD_DAYS)
        if not isinstance(thread_days, (int, float)) or not math.isfinite(thread_days) \
                or thread_days < 0:
            raise ValueError("thread retention must be zero or positive")
        now = time.time() if now is None else now
        return self.store.prune(
            self.agent, before_ts=now - days * 86400,
            thread_before_ts=now - max(days, thread_days) * 86400 if thread_days else None)


def history(db, agent, *, after=0, limit=100):
    identifier(agent)
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        raise ValueError("conversation cursor must be a nonnegative integer")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise ValueError("conversation page limit must be between 1 and 500")
    page = storage.of(db).conversations.read(agent, after=after, limit=limit)
    last = int(page["last_seq"])
    entries = page["entries"]
    cursor, gap = after, False
    for entry in entries:
        seq = int(entry["seq"])
        gap = gap or seq != cursor + 1
        cursor = seq
    # A pending R12 entry may survive pruning ahead of removed detail. The
    # oldest retained row cannot tell us about internal or trailing holes.
    if not page["more"] and cursor < last:
        gap = True
    return dict(page, schema=SCHEMA, agent=agent,
                next_seq=int(entries[-1]["seq"]) if entries else max(after, last),
                gap=gap)


def tail(db, agent, *, limit=20, kind=None, since=None, go=False, grep=None):
    """#10071 : les `limit` dernières entrées du journal de `agent`, bornées.

    Filtres appliqués à la lecture, du plus récent vers le plus ancien :
    `kind`, `since` (epoch ; on s'arrête au plus vieux), `go` (message qui
    commence par le mot « go ») et `grep` (sous-chaîne, casse ignorée). La
    lecture est bornée par `limit`, par `TAIL_PAGE`/`TAIL_SCAN` et par la
    rétention du journal. Aucune écriture, aucune copie dans un fil R12 :
    `project`/`lot` ne sont rendus que pour situer l'entrée (le texte n'est
    pas republié). Les entrées sont rendues du plus ancien au plus récent.
    """
    identifier(agent)
    if not isinstance(limit, int) or isinstance(limit, bool) \
            or not 1 <= limit <= TAIL_LIMIT:
        raise ValueError("tail limit must be between 1 and %d" % TAIL_LIMIT)
    if kind is not None and kind not in KINDS:
        raise ValueError("unknown conversation kind: %s" % (kind,))
    if since is not None:
        if not isinstance(since, (int, float)) or isinstance(since, bool) \
                or not math.isfinite(since):
            raise ValueError("tail since must be a finite epoch")
        since = float(since)
    if grep is not None:
        if not isinstance(grep, str) or len(grep) > 512:
            raise ValueError("tail grep must be text of at most 512 characters")
        grep = grep or None
    from . import receipts  # local : seule la recherche d'un « go » lit la grammaire

    store = storage.of(db).conversations
    picked: list[dict] = []
    before = None
    more = False
    scanned = 0
    stop = False
    while len(picked) < limit and scanned < TAIL_SCAN and not stop:
        page = store.read_before(agent, before=before, limit=TAIL_PAGE)
        rows = page.get("entries") or []
        if not rows:
            more = False
            break
        for index, row in enumerate(reversed(rows)):
            scanned += 1
            if since is not None and float(row.get("ts") or 0) < since:
                # ordre décroissant : tout ce qui reste est encore plus ancien
                more = False
                stop = True
                break
            if kind is not None and row.get("kind") != kind:
                continue
            text = str(row.get("text") or "")
            candidate = receipts.is_go_text(text)
            if go and not candidate:
                continue
            if grep is not None and grep.casefold() not in text.casefold():
                continue
            picked.append(_tail_entry(row, agent=agent, candidate=candidate))
            if len(picked) >= limit:
                break
        before = int(rows[0]["seq"])
        if len(picked) >= limit:
            # des entrées plus anciennes restent dans cette page ou au-delà :
            # le dire sans les lire.
            more = bool(page.get("more")) or index + 1 < len(rows)
            stop = True
        elif scanned >= TAIL_SCAN:
            more = True
            stop = True
        elif not stop:
            more = bool(page.get("more"))
            if not more:
                stop = True
    picked.reverse()
    return {"schema": TAIL_SCHEMA, "agent": agent, "entries": picked,
            "limit": limit, "kind": kind, "since": since, "go": bool(go),
            "grep": grep, "scanned": scanned, "more": more}


def _tail_entry(row, *, agent, candidate):
    """Une entrée de journal bornée : jamais `thread_text`, méta ni session."""
    text = " ".join(str(row.get("text") or "").replace("\0", "\ufffd").split())
    clipped = len(text) > TAIL_EXCERPT
    value = {"seq": int(row["seq"]), "ts": float(row.get("ts") or 0),
             "kind": str(row.get("kind") or ""),
             "author": str(row.get("author") or ""),
             "text": text[:TAIL_EXCERPT],
             "truncated": bool(row.get("truncated")) or clipped,
             "lot": row.get("lot"), "project": row.get("project"),
             "go": bool(candidate)}
    if candidate:
        value["accord"] = "%s#%d" % (agent, int(row["seq"]))
    return value


def attach_progress(db, agents, *, limit=20):
    """One bounded read for all cards; only their requested agents are returned."""
    pages = storage.of(db).conversations.recent([a["name"] for a in agents], limit=limit)
    grouped = {page["agent"]: page for page in pages}
    for agent in agents:
        page = grouped.get(agent["name"], {"entries": [], "last_seq": 0})
        agent["conversation"] = {"schema": SCHEMA, "entries": page["entries"],
                                 "last_seq": int(page["last_seq"]),
                                 "limit": limit}


def safe_tool_name(name, fallback="tool"):
    """A bounded tool identifier, never a title or a shortened command line."""
    if isinstance(name, str) and _TOOL_NAME.fullmatch(name):
        return name
    return fallback if isinstance(fallback, str) and _TOOL_NAME.fullmatch(fallback) else "tool"


def _reader_protocol(reader):
    """Trust the configured reader object, never a field supplied by stdout.

    Exact built-in classes only: TextStream and unknown/custom readers have
    no assistant provenance. A protocol-shaped JSON line is not evidence.
    """
    return {adapters.ClaudeStream: "claude", adapters.CodexStream: "codex",
            adapters.DshStream: "dsh", adapters.AcpStream: "acp"}.get(type(reader))


def agent_text(raw, parsed, *, reader=None):
    """Extract only typed assistant text, never arbitrary adapter display.

    The parsed event must identify displayed/final content too: L75 emits an
    empty parsed event for another thread. The configured reader establishes
    the protocol; display strings can be JSON envelopes with tool output.
    """
    protocol = _reader_protocol(reader)
    if protocol is None:
        return []
    if not isinstance(raw, Mapping) or not isinstance(parsed, Mapping) or raw.get("parent_tool_use_id"):
        return []
    if not parsed.get("display") and "final" not in parsed:
        return []
    kind = raw.get("type")
    text = None
    if protocol == "claude" and kind == "assistant":
        message = raw.get("message")
        if isinstance(message, Mapping) and message.get("role", "assistant") == "assistant":
            return [c["text"] for c in message.get("content") or []
                    if isinstance(c, Mapping) and c.get("type") == "text"
                    and isinstance(c.get("text"), str)]
    elif protocol == "claude" and kind == "result" and not raw.get("is_error"):
        text = raw.get("result")
    elif protocol in ("acp", "dsh") and kind in ("text", "final"):
        # ACP bridge and dsh explicitly distinguish text from thought/tool.
        text = raw.get("text")
    elif protocol == "claude" and kind == "stream_event":
        event = raw.get("event")
        if isinstance(event, Mapping) and event.get("type") == "content_block_delta":
            delta = event.get("delta")
            if isinstance(delta, Mapping) and delta.get("type") == "text_delta":
                text = delta.get("text")
    elif protocol == "codex":
        method = raw.get("method") or kind
        params = raw.get("params") or raw
        if isinstance(params, Mapping):
            if method == "item/agentMessage/delta":
                text = params.get("delta")
            elif method in ("item.completed", "item/completed"):
                item = params.get("item")
                if isinstance(item, Mapping) and item.get("type") in ("agent_message", "agentMessage"):
                    text = item.get("text", "")
    return [text] if isinstance(text, str) else []


def tool_events(raw):
    """Select names/states only, across Claude, Codex and the ACP bridge."""
    if not isinstance(raw, Mapping):
        return []
    if raw.get("type") == "assistant":
        message = raw.get("message") or {}
        if not isinstance(message, Mapping):
            return []
        return [(safe_tool_name(c.get("name")), "started")
                for c in message.get("content") or [] if isinstance(c, Mapping)
                and c.get("type") == "tool_use"]
    if raw.get("type") == "user":
        message = raw.get("message") or {}
        if not isinstance(message, Mapping):
            return []
        return [("tool", "completed") for c in message.get("content") or []
                if isinstance(c, Mapping) and c.get("type") == "tool_result"]
    if raw.get("type") == "tool":
        kind = raw.get("kind")
        fallback = kind if isinstance(kind, str) and kind in _ACP_KINDS else "tool"
        status = raw.get("status")
        return [(safe_tool_name(raw.get("name"), fallback),
                 status if isinstance(status, str) and status in _TOOL_STATES else "updated")]
    method = raw.get("method") or raw.get("type") or ""
    if method in ("item.started", "item.completed", "item/started", "item/completed"):
        container = raw.get("params") or raw
        if not isinstance(container, Mapping):
            return []
        item = container.get("item") or {}
        if not isinstance(item, Mapping):
            return []
        kind = item.get("type") or ""
        if kind and kind not in ("agentMessage", "agent_message", "userMessage",
                                 "reasoning", "plan", "contextCompaction"):
            return [(safe_tool_name(item.get("name"), kind),
                     "completed" if method.endswith("completed") else "started")]
    return []


class Recorder:
    """One turn, one bounded queue and one writer-owned connection.

    On saturation, live detail can be dropped with a counted state entry.
    Inputs/final answers use `append`/`finish` outside the reader callback;
    they wait for queue capacity instead of being dropped as live deltas.
    """
    def __init__(self, cfg, *, agent, turn, session=None, project=None, lot=None,
                 connect=None, capacity=256, warn=None, reader=None):
        if not isinstance(capacity, int) or not 1 <= capacity <= 4096:
            raise ValueError("conversation queue capacity must be between 1 and 4096")
        self.reader = reader
        self.cfg, self.agent, self.turn = cfg, identifier(agent), identifier(turn)
        self.session = identifier(session, optional=True)
        self.project, self.lot = project, lot
        self.connect = connect or (lambda: db_mod.connect(cfg))
        self.warn = warn or fil.warn
        self.queue = queue.Queue(maxsize=capacity)
        self._lock = threading.Lock()
        self.dropped = 0
        self.closed = False
        self.error = None
        self.final_text = None
        self.thread = threading.Thread(target=self._run, name="conversation-" + agent,
                                       daemon=True)
        self.thread.start()

    def _put(self, event, *, reliable=False):
        with self._lock:
            if self.closed or self.error is not None:
                return False
        try:
            if reliable:
                self.queue.put(event, timeout=5)
            else:
                self.queue.put_nowait(event)
            return True
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False

    def on_event(self, raw, parsed):
        if _reader_protocol(self.reader) is None:
            return
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                raw = {}
        # Subagent output is not the principal's conversation.
        if isinstance(raw, Mapping) and raw.get("parent_tool_use_id"):
            return
        session = parsed.get("session")
        if isinstance(session, str):
            self._put(("session", session[:256]))
        tools = tool_events(raw)
        for name, status in tools:
            self._put(("tool", name, {"tool": name, "status": status}))
        # Codex reports `final` on each completed agent message (including
        # commentary). Keep it live; only finish publishes the final to R12.
        texts = agent_text(raw, parsed, reader=self.reader)
        if "final" in parsed:
            self.final_text = "".join(texts) if texts else ""
        for text in texts:
            if text:
                self._put(("text", *bounded(text)))

    def append(self, kind, text, **kwargs):
        short, cut = bounded(text)
        if kind == "human_message":
            full, full_cut = bounded(text, THREAD_LIMIT)
            kwargs["thread_text"] = full
            cut = cut or full_cut
        kwargs["truncated"] = cut
        return self._put(("entry", kind, short, kwargs), reliable=True)

    def finish(self, *, final="", status="completed", cost=None, usage=None, duration_s=None):
        full, cut = bounded(final, THREAD_LIMIT)
        if cut:
            full = full[:THREAD_LIMIT - 40] + "\n[conversation text truncated]"
        meta = metadata({"status": status, "cost_usd": cost, "usage": usage,
                         "duration_s": duration_s})
        accepted = self._put(("finish", full, meta, cut), reliable=True)
        if not accepted:
            self.warn("conversation %s: final answer not queued" % self.agent)
        return accepted

    def close(self, timeout=10):
        # Closing can wait at a turn boundary; on_event never waits.
        with self._lock:
            if self.closed:
                return not self.thread.is_alive()
            self.closed = True
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            self.warn("conversation %s: writer still draining" % self.agent)
        return not self.thread.is_alive()

    def _run(self):
        db = None
        try:
            db = self.connect()
            log = Log(db, self.cfg, agent=self.agent, project=self.project, lot=self.lot)
            log.prune()  # before draining: no R12 entry posted already expired
            log.drain_threads()
            parts, size, deadline, clipped = [], 0, None, False

            def flush():
                nonlocal parts, size, deadline, clipped
                if parts:
                    log.append("text", "".join(parts), session=self.session, turn=self.turn,
                               truncated=clipped)
                parts, size, deadline, clipped = [], 0, None, False

            while True:
                timeout = max(0, deadline - time.monotonic()) if deadline else SLICE_SECONDS
                try:
                    event = self.queue.get(timeout=timeout)
                except queue.Empty:
                    flush()
                    with self._lock:
                        if self.closed and self.queue.empty():
                            break
                    continue
                kind = event[0]
                if kind == "text":
                    text = event[1]
                    if size + len(text) > TEXT_LIMIT:
                        flush()
                    parts.append(text)
                    clipped = clipped or event[2]
                    size += len(text)
                    if deadline is None:
                        deadline = time.monotonic() + SLICE_SECONDS
                    if size >= TEXT_LIMIT or time.monotonic() >= deadline:
                        flush()
                    continue
                flush()
                if kind == "session":
                    self.session = event[1]
                elif kind == "tool":
                    log.append("tool", event[1], meta=event[2],
                               session=self.session, turn=self.turn)
                elif kind == "entry":
                    log.append(event[1], event[2], session=self.session, turn=self.turn,
                               **event[3])
                    log.drain_threads()
                elif kind == "finish":
                    final, meta = event[1:3]
                    log.append("turn_end", final, meta=meta, session=self.session, turn=self.turn,
                               event_id="final:" + self.turn[:250], truncated=event[3],
                               thread_text=final if final.strip() else None)
                    log.drain_threads()
            if self.dropped:
                log.append("state", "%d live events dropped: queue saturated" % self.dropped,
                           meta={"dropped": self.dropped}, session=self.session, turn=self.turn)
        except Exception as exc:
            self.error = str(exc)
            self.warn("conversation %s unavailable: %s" % (self.agent, db_mod.explain(exc, 200)))
        finally:
            if db is not None:
                db.close()

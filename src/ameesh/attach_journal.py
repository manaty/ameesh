# SPDX-License-Identifier: AGPL-3.0-only
"""#7047 (avatar A0, design 5322 §2.2): an interactive attach writes its
exchanges to `conversation_log` through the harness hooks.

`run_attach` launches the harness without the executor's `Recorder`; the
hook `UserPromptSubmit` records the human prompt and the hook `Stop` the
final answer, only when the session is an attach (`AMEESH_ATTACH=1`) whose
live lease is the attach's own (`attach:…` owner, checked by the binding).
A driven turn (runner lease) keeps its `Recorder`: the hook abstains, so
nothing is written twice.

Event ids are `attach:<session>:<turn>:<seq>`: `<turn>` is fixed at the
prompt (its millisecond timestamp, so a lost state file never reuses an id
of an earlier turn), `<seq>` counts the entries of that turn (1 = prompt,
then one per `Stop`: a `Stop` that delivers mail continues the turn).

The hook records the journal entry before trying its readable thread copy.
Contention leaves that copy in the outbox for a later drain. Database,
transcript and state-file exceptions are reported on stderr.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

from . import attach_session, child_reports, conversation, db as db_mod, fil, registry

ENV = "AMEESH_ATTACH"
STATE_FILE = "attach-conversation.json"
#: the tail of a transcript read to find the final answer
TRANSCRIPT_TAIL = 2 * 1024 * 1024
EVENTS = ("UserPromptSubmit", "Stop")
# Leave the rest of the harness hook for mailbox delivery. Check between
# posts; an individual filesystem operation is never interrupted mid-write.
THREAD_CATCHUP_SECONDS = 1.0


def wanted(event: str, binding) -> bool:
    """Only the attach session itself, under its own live lease."""
    return (event in EVENTS and os.environ.get(ENV) == "1"
            and binding.bound_to_lease
            and (binding.runner_id or "").startswith("attach:"))


def _state_path(cfg, name: str) -> str:
    return os.path.join(cfg.agent_dir(name), STATE_FILE)


def _read_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def human_activity(cfg, name: str, session: str, *,
                   since: float | None = None) -> tuple[float, bool] | None:
    """#7291 : dernière preuve d'activité humaine du journal A0.

    Rend `(dernier prompt humain, tour encore ouvert)` en secondes epoch, ou
    None quand l'activité n'est pas observable. Le prompt est explicite :
    `next_ids` n'écrit `prompt_at` que sur `UserPromptSubmit`. Un état créé
    par un `Stop` (session nouvelle, état perdu) ou un ancien état sans
    `prompt_at` ne prouve donc aucune activité — on ne coupe jamais sur une
    supposition. `seq == 1` signifie prompt sans `Stop` : le harnais travaille
    encore pour l'humain, et l'appelant doit garder la session.

    Le signal reste neutre : l'état `attach-conversation.json` écrit par le
    hook, jamais une lecture ou une écriture dans la TUI du harnais
    (#7789/#6001).
    """
    state = _read_state(_state_path(cfg, name))
    if not state:
        return None
    try:
        prompt_ms = int(state.get("prompt_at"))
    except (TypeError, ValueError):
        return None
    if prompt_ms <= 0:
        return None
    stamp = prompt_ms / 1000.0
    now = time.time()
    # Un état d'une autre époque (valeur en secondes, fichier fabriqué) n'est
    # pas une preuve d'activité : jamais de coupe sur une valeur incohérente.
    if stamp < 946684800.0 or stamp > now + 3600.0:
        return None
    recorded = state.get("session")
    if not (isinstance(recorded, str) and recorded and recorded == session):
        # une session neuve n'a pas d'identifiant connu avant son premier
        # prompt : un prompt postérieur au début de CET attach en est un.
        if since is None or stamp < float(since):
            return None
    try:
        seq = int(state.get("seq"))
    except (TypeError, ValueError):
        seq = 0
    return stamp, seq == 1


def next_ids(cfg, name: str, session: str, event: str, *, now=None) -> tuple[str, int]:
    """(turn, seq) of this entry; the state is written before the entry, so
    a replayed hook takes a new seq rather than overwriting an answer."""
    path = _state_path(cfg, name)
    state = _read_state(path)
    stamp = int((time.time() if now is None else now) * 1000)
    prompt_at = state.get("prompt_at") if state.get("session") == session else None
    if event == "UserPromptSubmit":
        prompt_at = stamp
    if event == "UserPromptSubmit" or state.get("session") != session \
            or not isinstance(state.get("seq"), int) or not state.get("turn"):
        turn = "%d" % stamp
        seq = 1 if event == "UserPromptSubmit" else 2
    else:
        turn, seq = str(state["turn"]), state["seq"] + 1
    _write_state(path, {"session": session, "turn": turn, "seq": seq,
                        "prompt_at": prompt_at})
    return turn, seq


def final_from_transcript(path: str, *, tail: int = TRANSCRIPT_TAIL) -> str | None:
    """The text of the last assistant message(s) after the last user entry
    (prompt or tool result) of a Claude Code transcript; sidechains
    (subagents) are skipped. None when nothing typed is found."""
    if not isinstance(path, str) or not path.endswith(".jsonl") or not os.path.isfile(path):
        return None
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - tail))
        data = fh.read()
    lines = data.decode("utf-8", "replace").splitlines()
    if size > tail:
        lines = lines[1:]  # the first line is cut
    parts: list[str] = []
    found = False
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        kind = entry.get("type")
        if kind == "user":
            break
        if kind != "assistant":
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        found = True
        texts = [c["text"] for c in message.get("content") or []
                 if isinstance(c, dict) and c.get("type") == "text"
                 and isinstance(c.get("text"), str)]
        parts[:0] = texts
    return "".join(parts) if found else None


def final_answer(data: dict) -> str | None:
    text = data.get("last_assistant_message")
    if isinstance(text, str):
        return text
    return final_from_transcript(data.get("transcript_path"))


#: `attach:<user>@<host>`, the local lease of `runner.attach_owner`
LOCAL_LEASE = re.compile(r"([A-Za-z0-9._-]{1,64})@([A-Za-z0-9._-]{1,253})")


def strict_canons(cfg) -> list | None:
    """#10070: EVERY configured canon, or None.

    `canon.load_configured` skips an unreadable canon and a duplicate id: fine
    for display, not for an identity proof, since the canon it drops may
    declare the same host with another responsible. Here one canon that does
    not load, or two with the same id, and no owner is proven (fail closed).
    `canon.load` turns a git or OS error into a Canon with `readable=False`
    rather than raising: that canon is refused the same way (B ameesh-cx2).
    """
    try:
        from . import canon as canon_mod
        out = []
        for index, entry in enumerate(canon_mod.configured(cfg)):
            loaded = canon_mod.from_config(cfg) if index == 0 \
                else canon_mod.from_config(cfg, entry=entry)
            if not loaded.readable or any(c.id == loaded.id for c in out):
                return None
            out.append(loaded)
        return out
    except Exception:  # noqa: BLE001 - canon illisible : aucun owner prouvé
        return None


def local_owner(cfg, user: str, host: str) -> str | None:
    """#10070: `human:X` when this local attach is X's own, else None.

    The proof comes from the canon only (fail closed): the lease host is this
    host, every configured canon that declares the Host card resolves its
    `responsible` (`canon.resolve_human`, strict) to the same `human:X`, none
    of them is untrusted, every configured canon loads (`strict_canons`), and
    `user@host` is one of X's `local_accounts` in those canons. Anything else
    (no owner, another user, canons that disagree, an unreadable or duplicate
    canon) keeps the lease suffix, whose go stays refused.
    """
    if cfg is None or not user or not host or host != getattr(cfg, "host", None):
        return None
    canons = strict_canons(cfg)
    if canons is None:
        return None
    owners: set[str | None] = set()
    accounts: set[str] = set()
    for entry in canons:
        cards = [h for h in entry.hosts if h.title == host]
        if not cards:
            continue
        if entry.untrusted or len(cards) != 1:
            return None
        human = entry.resolve_human(cards[0].responsible)
        owners.add(human)
        if human:
            ident = human[len("human:"):]
            for member in entry.members:
                if member.title == ident:
                    accounts.update(str(a).strip()
                                    for a in (member.local_accounts or ()))
    if len(owners) != 1:
        return None
    owner = owners.pop()
    if not owner or "%s@%s" % (user, host) not in accounts:
        return None
    return owner


def human_author(binding, cfg=None) -> str:
    """The verified grant human (D3), else the attach lease's identity (A0).

    A distant attach knows the human from its checked grant
    (`AMEESH_ATTACH_HUMAN`, set by the host after verification); it always
    wins. A local attach `attach:<user>@<host>` is written `human:X` when the
    canon proves the host and the account are X's (#10070, `local_owner`):
    their go is then an accord of X. Otherwise it keeps the lease suffix it
    always had. The grant human is the A0 author: two people never share a
    lease identity.
    """
    verified = attach_session.human_from_env()
    if verified:
        return verified
    suffix = binding.runner_id[len("attach:"):]
    match = LOCAL_LEASE.fullmatch(suffix)
    if match:
        owner = local_owner(cfg, match.group(1), match.group(2))
        if owner:
            return owner
    return "human:" + suffix


def _copy_to_parent(db, cfg, name: str, author: str, text: str, entry: dict) -> None:
    """Design §4.2: a human message written to a child is copied to its parent.

    Only a spawned child has a parent; `copy_human` enforces the same
    `responsible` (never one human's private conversation to another's
    avatar) and makes the copy idempotent by `source_seq`. A non-child is
    left alone, as is an entry without a sequence.
    """
    if not (registry.get(db, name) or {}).get("ephemeral"):
        return
    try:
        source_seq = int(entry.get("seq"))
    except (AttributeError, TypeError, ValueError):
        return
    child_reports.copy_human(db, cfg, name, author=author, body=text,
                             source_seq=source_seq)


def capture(cfg, db, binding, event: str, data: dict) -> dict | None:
    """Record this hook's entry; returns it, or None when nothing is due."""
    if db is None or not wanted(event, binding):
        return None
    session = str(data.get("session_id") or "")[:200]
    if not session:
        return None
    if event == "UserPromptSubmit":
        text = data.get("prompt")
        if not isinstance(text, str) or not text.strip():
            return None
    else:
        text = final_answer(data)
        if text is None:
            return None
    name = binding.name
    turn, seq = next_ids(cfg, name, session, event)
    # B1 (relecture cx2) : le fil de la persona, jamais celui de l'opérateur.
    # #7668 : un avatar (ou une fiche sans projet) garde sa conversation dans
    # le journal ; le projet par défaut n'est plus un repli.
    project = fil.conversation_project(db, cfg, registry.get(db, name))
    log = conversation.Log(db, cfg, agent=name, project=project)
    event_id = "attach:%s:%s:%d" % (session, turn, seq)
    turn_ref = "attach:%s" % turn
    if event == "UserPromptSubmit":
        human = human_author(binding, cfg)
        entry = log.append("human_message", text, author=human, session=session,
                           turn=turn_ref, event_id=event_id)
    else:
        entry = log.append("turn_end", text, session=session, turn=turn_ref,
                           event_id=event_id, meta={"status": "completed"},
                           thread_text=text if text.strip() else None)
    # The journal and its R12 outbox are already durable. A reader or writer
    # holding the thread must not hold up mailbox delivery in the harness hook.
    log.drain_threads(transport=fil.transport_for(cfg, wait_for_lock=False),
                      deadline=time.monotonic() + THREAD_CATCHUP_SECONDS)
    if event == "UserPromptSubmit":
        _copy_to_parent(db, cfg, name, human, text, entry)
    return entry


def capture_quietly(cfg, db, binding, event: str, data: dict) -> None:
    """`capture`, never raising: the turn goes on whatever happens here."""
    try:
        capture(cfg, db, binding, event, data)
    except Exception as exc:  # noqa: BLE001 — journal non bloquant (A0)
        print("agent-mail: attach conversation entry not recorded (%s)"
              % db_mod.explain(exc, 200), file=sys.stderr)

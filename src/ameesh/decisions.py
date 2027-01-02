# SPDX-License-Identifier: AGPL-3.0-only
"""Decision requests to the owner, received and answered in one place (work item L124).

#4256: new requests carry a recipient-local business-day deadline and a
project-owned validation route. Private audit and contradiction links live in
migration 0515; ``decide validation-history`` requires the owner's key.

  ameesh decide ask (--lot <id|ref> | --new-lot "title") --question "…"
                    --option a="…" [--option b="…" …] [--recommend a [--why "…"]]
                    [--urgent] [--by 2h|18:00|"2026-10-12 09:00"] [--needs-signature] [--json]
                    [--external '<json predicate>']
                    [--supersedes <decision id> [--supersedes-option KEY]]
        an agent files a request: attached to the project and the work item, the
        work item moves to `waiting_human` (it returns to its previous state on
        the answer), the target owner is notified;
        `--external` (#9833): a strict read-only GitHub predicate (an admitted
        label, or an approval comment by a configured personal login) that can
        close this request with its evidence URL, on a domain the project has
        configured with a route and owner-controlled GitHub identities; the
        validator need not be enrolled in the mesh; a signature-required
        request refuses it;
        `--from-mail <id>` (L233): the mail in which the agent wrote this
        decision in prose (the lot of the mail by default);
        `--supersedes <id>` (#4991, #11406): for an answered decision, replaces
        it only upon a valid signed answer selecting `--supersedes-option`;
        the exact replaced id and approval option are signed, both links are
        shown, and an additive event in `decision_supersessions` preserves
        both decisions' original answers. A pending decision of the same
        requester is replaced at deposit without an option: it is withdrawn
        in the same transaction, the new request carries `supersedes` and the
        withdrawal records `withdrawn.replaced_by` toward the new decision;
        another requester's pending request uses `withdraw`;
  ameesh decide <id> <option | "free text"> [--key FILE [--as NAME] | --signed] [--json]
        the owner answers (a HUMAN identity only); the answer goes to the
        requester by mail (it wakes them up), to the thread and to the work item;
  ameesh decide <id> <option | "free text"> --key FILE --accord AGENT#SEQ|grant:ID
        #7631: the human's declared avatar (card section `avatar`) signs for
        them with the owner key, on the go in the journal (AGENT#SEQ, at most
        24 h old); `grant:ID` reserves the decision-sign grant of the canon
        (#7684, never for a decision on the owner key or the provenance);
        the proof says `signed_by: avatar` and cites the accord;
  ameesh decide batch --key FILE [--as NAME]
        (--grant ID --message AGENT#SEQ | --accord AGENT#SEQ [--accord …])
        #10681: the avatar executes the human's explicit grouped choices from
        the conversation journal, one signed decision at a time. With
        `--grant` the authenticated message `go batch <id>=<option> …` (in
        the avatar's own journal) states the ordered choices and an existing
        decision-sign mandate covers each unit signature (never created
        here). Without a grant, each `--accord AGENT#SEQ` is an individual
        `go <id> <option>` entry of that journal, in the same order. Each
        answer keeps its unit proof/receipt; the first refusal stops the
        batch; the signed accord binds the ordered list and exact option;
  ameesh decide reclassify <id> key-provenance
        #7631: the request concerns the owner key or a provenance attestation
        (only form a covers it); never the other way round;
  ameesh decide device enroll --public-key B64 --credential-id ID (--lot ID | --new-lot T)
        #11666: opens the signed decision (`decision-device/1` line, exact SHA-256
        fingerprint of the phone's P-256 key) that the owner answers `enroll` with
        the owner key; the canon entry (operations: [decision-sign],
        enrollment_decision: <id>) is applied by canon sync only with that proof;
  ameesh decide device revoke <fingerprint>
        #11666: revokes the device decision key in the registry at once (no device
        key needed), then opens the canon PR removing it from the member's card;
        never re-enrolled meanwhile;
  ameesh decide device answer-key (init|show) --key-file PATH --human human:NAME
        #11667: ameesh's X25519 answer key (0600, never overwritten) and the
        enrollment code the Nexlink app reads; answers signed on the phone are
        sealed to it, fetched by the nexlink channel (`answers: true`), verified
        and applied (`signed_by: device`, key fingerprint in `decide show`);
  ameesh decide delegations [--human human:NAME] [--since 7d] [--json]
        #11711: the signed mandate of the delegated avatar (state, families,
        end, seq; none = the canon alone) and the delegated signatures of the
        period (decision, option, date, motif, signer), the list also
        published sealed to the owner on the nexlink channel (`mandates: true`);
  ameesh decide withdraw <id> [--why "…"] [--json]     the requester withdraws their request;
  ameesh decide mark-delegable <id> [--note "…"] [--json]
        #11513: the project's pilot, under its live lease, marks a free decision
        (lot not sensitive, no owner domain) that the §10 delegate may sign;
  ameesh decide repair-forward <id> [--json]           restore an accidentally forwarded request
        (a copy already withdrawn by its requester is kept: its trace stays);
  ameesh decide show <id> [--json]                     a request, its answer, its proof;
  ameesh decisions [--all] [--for human:ID] [--json]   the queue, across all projects
        (served by `actions_cli`, together with gated actions).

Finding of 2026-10-10: orchestrators were waiting for decisions from the
owner for 2h43 to 4h08; no request was addressed to them, they went into
other agents' mail (sometimes a dead mailbox), and the owner could only be
reached by attaching to an orchestrator's session. Now a request has a human
recipient, a queue, a notification, a reminder at its deadline, and a
traced answer.

**Only the queue counts** (L233, owner feedback of 2026-10-12): a lot
enters `waiting_human` only while a request is open for it (`work.move`
refuses otherwise; alert `waiting_without_question` for older rows), and a
decision written in prose in mail to bureau or to a human is not a request:
`ameesh decisions` lists such mail (`prose_decisions`, cue words
`PROSE_CUES`, last 24 h) with the command that converts it,
`ameesh decide ask --from-mail <id>`, run by its author.

**Recipient** (first found): the responsible of the work item's plan entry
(walking up the parents), the responsible of the requesting agent, that of
the work item's assignee, `notify.default_human`, the only declared human
(`humans`); otherwise any human of the mesh (`human:*`).

**Data**, no migration: a request is an `agent_mailbox` row
(`kind = 'request'`, recipient `human:<id>`, object `payload.decision`),
"undelivered" while it waits; the answer closes it with one conditional
write (a single winner). The work item's transitions are in
`work_item_events`. The answer records the identity, the channel (`cli`,
`chat`, `signed`) and the exact text.

**Identity of who answers**: a human, `human:<Unix user>`. Refused: an
agent session (`AGENT_MAIL_NAME`, runner lease, session bound with
`ameesh mail bind`), and a command whose ANCESTOR process carries an agent
identity (a variable removed by the agent stays visible in the initial
environment of its ancestors). Exception: the owner's `ameesh chat` session
(L123), verified through its recorded ancestor process — channel `chat`.
This is a guard against confusion, not a security boundary (agents and the
human share the Unix user): the boundary, for production or irreversible
actions, is the answer SIGNED (`--needs-signature`) with the owner's key,
using the `ameesh approve` mechanism (`mesh_approvals`, single use).
"""
from __future__ import annotations

import argparse
import dataclasses
from datetime import datetime
import getpass
import hashlib
import json
import os
import re
import sys
import time

from . import config as config_mod
from . import db as db_mod
from . import fil, identity, platform, registry, storage, work, work_lifecycle
from . import validation_deadlines as validations
from .config import NAME_RE, Config

#: schéma du JSON d'une demande (`--json`, clé `requests` de `ameesh decisions`)
SCHEMA = "ameesh-decision/1"
#: clé de l'objet décision dans `agent_mailbox.payload`
PAYLOAD_KEY = "decision"
#: nature de la ligne de demande et du courrier de réponse (`agent_mailbox.kind`)
KIND = "request"
REPLY_KIND = "reply"
STATES = ("pending", "answered", "withdrawn", "closed")
#: canaux d'une réponse (`signed` : signée par la clé du propriétaire)
CHANNELS = ("cli", "chat", "signed")
CHANNEL_LABELS = {"cli": "cli", "chat": "chat", "signed": "signed",
                  "external": "external evidence"}
#: destinataire d'une demande sans responsable connu : tout humain du mesh
OWNER_ANY = "human:*"
#: action et nature des approbations signées qui portent une réponse
APPROVAL_ACTION = "decision"
APPROVAL_KIND = "decision"
#: durée de validité d'une approbation signée par `decide --key`
SIGN_TTL_S = 3600.0
OPTION_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$")
MAX_OPTIONS = 12
MAX_QUESTION = 4000
MAX_LABEL = 600
MAX_ANSWER = 4000
#: bornes de lecture (une file, pas un export)
MAX_PENDING = 500
HISTORY_LIMIT = 50

#: variables posées par `ameesh chat` pour la session du harnais (L123)
CHAT_ENV = "AMEESH_CHAT"
CHAT_PID_ENV = "AMEESH_CHAT_PID"
#: variables d'un exécuteur (bail) : une commande qui les porte, ou dont un
#: ancêtre les porte, est celle d'un agent mené
RUNNER_ENV = ("AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID")
LEASE_ENV = ("AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH")

_TIME_RE = re.compile(r"^\s*(\d{1,2})[:h](\d{2})\s*$")

#: L233: a decision written in prose in mail to the owner's avatar or to a
#: human never counts; `ameesh decisions` (and so `ameesh chat`) shows such
#: mail and offers to convert it (`ameesh decide ask --from-mail <id>`).
#: The recipients watched besides any `human:*` are the avatars declared at
#: the canon (#7634): the core knows no avatar name.
PROSE_RECIPIENTS = ()


def prose_recipients(db=None) -> tuple:
    """Les avatars des canons configurés, destinataires d'une prose L233.

    À défaut d'avatar déclaré, la route humaine d'avant reste l'agent
    `externe` du registre (une session que l'humain lit lui-même), **un
    seul**, le premier dans l'ordre stable du registre : un humain sans
    avatar garde le comportement actuel (#7634, point 4), un desk unique et
    non une copie à chaque session externe. Un canon ou un registre illisible
    ne devine aucun nom : la lecture humaine (`human:*`) reste couverte par
    la requête."""
    from . import avatars, config as config_mod
    names = []
    try:
        names += list(avatars.configured(config_mod.load()).values())
    except Exception:  # noqa: BLE001 — sans canon, la route humaine suffit
        pass
    if db is not None and not names:
        try:
            names += sorted(str(row["name"])
                            for row in storage.of(db).operations.listing()
                            if row.get("name") and row.get("mode") == "externe")[:1]
        except Exception:  # noqa: BLE001 — registre illisible : aucun nom deviné
            pass
    return tuple(dict.fromkeys(names))


def prose_route(human, db=None, cfg=None) -> tuple:
    """Les destinataires de prose que ``human`` peut voir (#7634, cx1 B1).

    Son propre courrier, l'owner, son avatar au canon, puis la route
    explicitement configurée pour lui : le `report` d'un projet de release
    dont le registre le dit `responsible`, ou à défaut un agent `externe` qui
    lui est rattaché. Jamais l'avatar ou la session externe d'un autre humain :
    un mode `externe` seul ne fait pas une autorité."""
    from . import avatars, config as config_mod
    allowed = [human, OWNER_ANY]
    if cfg is None:
        try:
            cfg = config_mod.load()
        except Exception:  # noqa: BLE001 — sans configuration, son courrier seul
            cfg = None
    rows = []
    if db is not None:
        try:
            rows = list(storage.of(db).operations.listing())
        except Exception:  # noqa: BLE001 — registre illisible : rien de deviné
            rows = []
    # #7851 : le registre lu (`rows`) écarte un avatar retiré ou non admis ;
    # la route configurée (`configured_desks`) reprend alors, comme sans
    # avatar déclaré. Le filtre reste dans `avatars`, pas ici.
    name = avatars.name_for(cfg, human, rows) if cfg is not None and human else None
    if name:
        allowed.append(name)
    elif cfg is not None:
        allowed += avatars.configured_desks(cfg, human, rows)
        if len(allowed) == 2:
            allowed += [str(row["name"]) for row in rows
                        if row.get("name") and row.get("mode") == "externe"
                        and row.get("responsible") == str(human)]
    return tuple(dict.fromkeys(n for n in allowed if n))


#: how far back mail is read (seconds)
PROSE_WINDOW_S = 24 * 3600.0
#: at most this many candidate mails, the most recent
PROSE_LIMIT = 500
#: cue words of a decision expected from the owner (French and English)
PROSE_CUES = re.compile(
    r"\bd[ée]cisions?\b|\bgo\s*\?|\bgo\s*/\s*no[\s-]*go\b|[àa]\s+valider\b"
    r"|[àa]\s+trancher\b|\barbitrages?\b|\bto\s+(?:validate|approve|decide)\b"
    r"|\bneeds?\s+(?:your\s+)?(?:approval|sign-?off)\b", re.IGNORECASE)


class DecisionError(RuntimeError):
    """Demande ou réponse refusée — toujours avec ce qu'il faut faire."""


# --------------------------------------------------------------------------
# identité de qui répond
# --------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Answerer:
    """Qui répond : un humain, par la ligne de commande ou par son chat."""

    human: str
    channel: str            # cli | chat
    chat: str | None = None


def unix_user() -> str:
    return os.environ.get("USER") or getpass.getuser()


def current_human() -> str:
    """L'humain d'une commande lancée hors de toute session d'agent :
    `human:<utilisateur Unix>` (même règle que `ameesh budget`)."""
    return "human:%s" % unix_user()


def agent_in_ancestry(*, allow: str | None = None, chain=None, environ_of=None) -> str | None:
    """Le premier processus de l'ascendance (celui-ci compris) dont
    l'environnement INITIAL porte une identité d'agent : bail d'exécuteur
    (`AMEESH_RUNNER_ID`) ou `AGENT_MAIL_NAME` (autre que `allow`, l'identité
    du chat vérifié). Rend une ligne de diagnostic, ou None.

    Un ancêtre illisible (disparu, autre utilisateur) est ignoré ; un OS qui
    ne dit ni l'ascendance ni l'environnement ne trouve rien (garde contre la
    confusion, la frontière est la réponse signée)."""
    try:
        pids = list(platform.ancestry() if chain is None else chain)
    except platform.NotAvailable:
        return None
    read = environ_of or platform.environ
    for pid in pids:
        try:
            env = read(pid)
        except platform.NotAvailable:
            continue
        if not env:
            continue
        name = (env.get("AGENT_MAIL_NAME") or "").strip()
        runner = next((env[key] for key in RUNNER_ENV if env.get(key)), "")
        if runner:
            return "process %s: agent %s run by %s" % (pid, name or "?", runner)
        if name and name != allow:
            return "process %s: agent %s" % (pid, name)
    return None


def agent_session_reason(cfg: Config, db, *, chain=None, environ_of=None) -> str | None:
    """Pourquoi cette session est celle d'un agent ; None si c'est celle d'un humain.

    `AGENT_MAIL_NAME` posée (un agent, ou un chat dont la session n'est pas
    vérifiée), bail d'exécuteur dans l'environnement, session liée à un agent
    (`ameesh mail bind`), ancêtre qui porte une identité d'agent."""
    name = (os.environ.get("AGENT_MAIL_NAME") or "").strip()
    if name:
        return "this session belongs to agent %s (AGENT_MAIL_NAME)" % name
    runner = next((os.environ[key] for key in RUNNER_ENV if os.environ.get(key)), "")
    if runner:
        return "this session is run by runner %s" % runner
    binding = identity.resolve_binding(cfg, db)
    if binding.name:
        return "this session is bound to agent %s (ameesh mail bind)" % binding.name
    found = agent_in_ancestry(chain=chain, environ_of=environ_of)
    if found:
        return "this command was launched from an agent's session (%s)" % found
    return None


def human_session(cfg: Config, db, *, chain=None, environ_of=None) -> str:
    """L'humain de cette session (`human:<utilisateur>`), ou DecisionError si
    c'est celle d'un agent (`agent_session_reason`)."""
    reason = agent_session_reason(cfg, db, chain=chain, environ_of=environ_of)
    if reason:
        raise DecisionError("refused: %s; only a human answers a decision request — "
                            "answer from your own terminal, or in `ameesh chat`" % reason)
    return current_human()


def chat_session(cfg: Config, *, chain=None, environ_of=None) -> Answerer | None:
    """La session `ameesh chat` du propriétaire (L123), vérifiée ; None hors
    chat. DecisionError si la session se dit chat sans l'être."""
    name = (os.environ.get(CHAT_ENV) or "").strip()
    if not name:
        return None
    if (os.environ.get("AGENT_MAIL_NAME") or "").strip() != name \
            or any(os.environ.get(key) for key in RUNNER_ENV + LEASE_ENV):
        raise DecisionError("refused: inconsistent chat session (identity or runner lease) "
                            "— restart `ameesh chat` from your terminal")
    from . import chat as chat_mod
    record = chat_mod.verify_session(cfg, name, os.environ.get(CHAT_PID_ENV), chain=chain)
    found = agent_in_ancestry(allow=name, chain=chain, environ_of=environ_of)
    if found:
        raise DecisionError("refused: this command descends from an agent's session (%s), "
                            "not only from chat %s" % (found, name))
    human = str(record.get("human") or "")
    if human != current_human():
        raise DecisionError("refused: chat %s belongs to %s, not to %s"
                            % (name, human or "?", current_human()))
    return Answerer(human, "chat", name)


def answering_human(cfg: Config, db, *, chain=None, environ_of=None) -> Answerer:
    """Qui répond : le chat vérifié du propriétaire, sinon l'humain du terminal."""
    chat = chat_session(cfg, chain=chain, environ_of=environ_of)
    if chat is not None:
        return chat
    return Answerer(human_session(cfg, db, chain=chain, environ_of=environ_of), "cli")


# --------------------------------------------------------------------------
# lecture
# --------------------------------------------------------------------------

def _payload(row: dict) -> dict:
    """L'objet décision de la ligne, ou {} : un entier n'est pas une décision.

    #9667 : la restauration du lot #2 a recopié la référence de fil
    (`meta.decision`, un id entier) sous `payload.decision`. `dict(237657)`
    lève et faisait tomber toute la lecture ; une référence ne se lit pas
    comme la demande.
    """
    payload = row.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    if not isinstance(payload, dict):
        return {}
    decision = payload.get(PAYLOAD_KEY)
    return dict(decision) if isinstance(decision, dict) else {}


def _proof_reopen_count(row: dict) -> int:
    meta = row.get("meta") or {}
    if not isinstance(meta, dict):
        return 0
    count = meta.get("proof_reopen_count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    return 1 if "proof_sweep" in meta else 0


def view_of(row: dict, now: float | None = None) -> dict:
    """La demande d'une ligne de `agent_mailbox` (schéma `ameesh-decision/1`)."""
    now = time.time() if now is None else float(now)
    d = _payload(row)
    created = float(row.get("created_ts") or 0.0)
    closed = row.get("closed_ts")
    state = d.get("state") or "pending"
    # Mail delivery/old forwards can close the envelope without a decision.
    # A delivery timestamp proves closure, never an owner's answer.
    if closed is not None and state == "pending":
        state = "closed"
    due = d.get("due_ts")
    due = float(due) if due is not None else None
    lot = d.get("lot")
    owner = row.get("recipient") or OWNER_ANY
    return {
        "schema": SCHEMA,
        "proof_reopen_count": _proof_reopen_count(row),
        "id": int(row["id"]),
        "state": state,
        "project": d.get("project"),
        "lot": int(lot) if str(lot if lot is not None else "").isdigit() else lot,
        "lot_title": d.get("lot_title"),
        "requester": row.get("sender"),
        "owner": None if owner == OWNER_ANY else owner,
        "owner_source": d.get("owner_source"),
        "question": d.get("question") or "",
        "options": [dict(o) for o in d.get("options") or []],
        "recommend": d.get("recommend"),
        "why": d.get("why"),
        "urgent": bool(d.get("urgent")),
        "needs_signature": bool(d.get("needs_signature")),
        "category": d.get("category"),
        "historical_followup_of": d.get("historical_followup_of"),
        "historical_evidence": d.get("historical_evidence"),
        "key_provenance": bool(d.get("key_provenance")),
        "supersedes": d.get("supersedes"),
        "supersedes_option": d.get("supersedes_option"),
        "superseded_by": d.get("superseded_by"),
        "due_ts": due,
        "overdue": state == "pending" and due is not None and now >= due,
        "created_ts": round(created, 3),
        "closed_ts": round(float(closed), 3) if closed is not None else None,
        "age_s": int(max(0.0, now - created)),
        "previous_state": d.get("previous_state"),
        "host": row.get("host"),
        "answer": d.get("answer"),
        "withdrawn": d.get("withdrawn"),
        "validation": d.get("validation"),
        "external": d.get("external"),
        "repair_plan": d.get("repair_plan"),
    }


def get(db, decision_id: int, now: float | None = None) -> dict | None:
    row = storage.of(db).decisions.get(int(decision_id))
    return view_of(row, now) if row else None


def get_for_controller(db, decision_id: int) -> dict | None:
    """Read a signature-required request through the enrolled SQL gate (#6372).

    No fallback to direct mailbox access: N-1 controllers retain their old
    grant until the bureau has installed the function and updated the code.
    """
    rows = db.query('SELECT * FROM release_controller_decision(%s)', (int(decision_id),))
    return view_of(rows[0]) if rows else None


def ids_for_controller(db, question: str) -> list[int]:
    """Enumerate only answered signature requests for the exact question."""
    return [row['id'] for row in db.query(
        'SELECT id FROM release_controller_decision_ids(%s)', (question,))]


def supersession_event(db, decision_id: int) -> dict | None:
    """#4995: the append-only replacement event that superseded `decision_id`."""
    return storage.of(db).decisions.supersession(int(decision_id))


def _supersession_timestamp(value) -> float | None:
    """The event time as a float, whether the driver returned a datetime or
    the ISO text psql's JSON report carries."""
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        try:
            return float(value.timestamp())
        except (OSError, OverflowError, ValueError):
            return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def require_current(db, view: dict, *, reader=None, public_only: bool = False) -> None:
    """Refuse authority replaced by a signed decision, proven from the log
    (#4991, #4995).

    `payload.decision.superseded_by` is only a marker: an executor SQL writer
    could clear it. The append-only `decision_supersessions` event is the
    evidence, and the replacement's signed answer is re-verified (digest,
    approval consumed by that decision, Ed25519 signature) against the exact
    replaced id. A marker without an event, an event without a proven signed
    answer, or two records that disagree all refuse the old authority: the
    gate fails closed. The table owner and a superuser can still repair the
    database with DDL/DML; this guard does not pretend to stop them.
    """
    # Controllers must keep replacement reads behind the same bounded gate.
    identifier = int(view["id"])
    try:
        marker = None if view.get("superseded_by") is None else int(view["superseded_by"])
    except (TypeError, ValueError):
        raise DecisionError(
            "decision #%d has an unreadable supersession marker: authority refused"
            % identifier) from None
    event = supersession_event(db, identifier)
    if event is None:
        if marker is not None:
            raise DecisionError(
                "decision #%d has a supersession marker without a logged replacement: "
                "authority refused" % identifier)
        return
    replacement_id = int(event["superseded_by"])
    if marker is not None and marker != replacement_id:
        raise DecisionError(
            "decision #%d has contradictory supersession records (#%d logged, #%s marked): "
            "authority refused" % (identifier, replacement_id, marker))
    replacement = (reader or get)(db, replacement_id)
    if (replacement is None or replacement.get("state") != "answered"
            or replacement.get("needs_signature") is not True
            or replacement.get("supersedes") != identifier
            or not supersession_approved(replacement)):
        raise DecisionError(
            "decision #%d: the logged replacement #%d is not a signed replacement: "
            "authority refused" % (identifier, replacement_id))
    ok, why = verify_proof(db, replacement, public_only=public_only)
    if not ok:
        raise DecisionError(
            "decision #%d: the logged replacement #%d is not proven (%s): authority refused"
            % (identifier, replacement_id, why))
    answer = replacement.get("answer") or {}
    occurred = _supersession_timestamp(event.get("occurred_at"))
    try:
        answered_at = float(answer.get("ts") or 0)
    except (TypeError, ValueError):
        answered_at = -1.0
    if (str(event.get("person") or "") != str(answer.get("by") or "")
            or event.get("proof") != answer.get("proof")
            or occurred is None
            or abs(occurred - answered_at) > 0.001):
        raise DecisionError(
            "decision #%d: the logged replacement #%d does not match its signed answer: "
            "authority refused" % (identifier, replacement_id))
    raise DecisionError("decision #%d superseded by decision #%d"
                        % (identifier, replacement_id))


def supersession_approved(view: dict) -> bool:
    """Only the designated, signed approval option replaces authority."""
    option = view.get("supersedes_option")
    answer = view.get("answer") or {}
    return bool(view.get("supersedes") is not None and option
                and any(o["key"] == option for o in view.get("options") or [])
                and view.get("state") == "answered" and answer.get("channel") == "signed"
                and answer.get("option") == option
                and match_option(view, answer.get("text") or "") == option)


def pending(db, now: float | None = None, *, human: str | None = None) -> list[dict]:
    """Les demandes en attente, les plus anciennes d'abord ; `human` : celles
    qui lui sont adressées, et celles sans destinataire précis."""
    rows = [view_of(r, now) for r in storage.of(db).decisions.pending(limit=MAX_PENDING)]
    if human:
        rows = [r for r in rows if r["owner"] in (None, human)]
    return rows


def impacts(db, rows) -> dict[int, dict]:
    """#10726 : pour chaque demande en attente, le nombre de lots ouverts et
    de jalons du plan qu'elle bloque.

    Un lot bloqué est le lot porteur de la demande (s'il est encore ouvert)
    et tout lot ouvert qui en dépend, directement ou par une chaîne de
    prérequis explicites encore bloquants (`work_item_dependencies`) ; les
    suivis personnels ne comptent pas. Un jalon bloqué est un jalon du plan
    (`work_packages` de kind `milestone`, présent) dont au moins un lot
    bloqué relève, par ses paquets parents. Lecture groupée, une seule fois
    pour toute la file ; si la base ne porte pas ces tables, l'impact est
    vide plutôt que de casser la file."""
    out: dict[int, dict] = {}
    if not rows:
        return out
    try:
        st = storage.of(db)
        open_items = [item for item in st.operations.open_lots_activity(None)
                      if not work_lifecycle.is_follow_up(item)]
        open_ids = {int(item["id"]) for item in open_items}
        edges = st.work_dependencies.for_items(sorted(open_ids))
        dependents: dict[int, set] = {}
        for edge in edges:
            blocker, item = int(edge["blocker_id"]), int(edge["work_item_id"])
            if edge.get("blocking") and blocker in open_ids and item in open_ids:
                dependents.setdefault(blocker, set()).add(item)
        packages = {str(p["id"]): p for p in st.packages.all(include_absent=True)}
        by_id = {int(item["id"]): item for item in open_items}
    except Exception:  # noqa: BLE001 - registre/dépendances/plan illisibles : âge seul
        return out

    def milestones(lots: set) -> set:
        found = set()
        for lot in lots:
            package_id = (by_id.get(lot) or {}).get("package_id")
            seen = set()
            while package_id and package_id not in seen:
                seen.add(package_id)
                package = packages.get(str(package_id))
                if not package or package.get("present") is False:
                    break
                if package.get("kind") == "milestone":
                    found.add(str(package_id))
                package_id = package.get("parent")
        return found

    closures: dict[int, set] = {}
    for view in rows:
        lot = view.get("lot")
        try:
            start = int(lot)
        except (TypeError, ValueError):
            start = None
        if start in closures:
            blocked = closures[start]
        elif start is not None and start in open_ids:
            blocked = closures[start] = {start}
            stack = [start]
            while stack:
                for nxt in dependents.get(stack.pop(), ()):
                    if nxt not in blocked:
                        blocked.add(nxt)
                        stack.append(nxt)
        else:
            blocked = set()
        found = milestones(blocked)
        out[int(view["id"])] = {"lots": len(blocked), "milestones": len(found)}
    return out


def ranked(db, now: float | None = None, *, human: str | None = None) -> list[dict]:
    """#10726 : la file des demandes en attente, les plus bloquantes d'abord :
    lots ouverts bloqués, puis jalons bloqués, puis ancienneté (la plus
    ancienne d'abord) et numéro. Chaque vue porte `impact` `{lots, milestones}`."""
    now = time.time() if now is None else float(now)
    rows = pending(db, now, human=human)
    counts = impacts(db, rows)
    for view in rows:
        view["impact"] = counts.get(int(view["id"]), {"lots": 0, "milestones": 0})
    return sorted(rows, key=lambda v: (
        -int((v.get("impact") or {}).get("lots") or 0),
        -int((v.get("impact") or {}).get("milestones") or 0),
        float(v.get("created_ts") or 0.0), int(v["id"])))


def history(db, now: float | None = None, *, human: str | None = None,
            limit: int = HISTORY_LIMIT) -> list[dict]:
    """Les demandes closes (répondues, retirées ou closes sans réponse), les
    plus récentes d'abord."""
    rows = [view_of(r, now) for r in storage.of(db).decisions.history(limit=limit)]
    if human:
        rows = [r for r in rows if r["owner"] in (None, human)]
    return rows


# --------------------------------------------------------------------------
# destinataire
# --------------------------------------------------------------------------

def _human(value) -> str | None:
    from .notify import normalize_human
    return normalize_human(value)


def resolve_owner(cfg: Config, db, requester_row: dict | None, item: dict
                  ) -> tuple[str | None, str | None]:
    """(humain visé, source) : `lot` (fiche du plan), `agent` (demandeur),
    `assigne` (assigné du lot), `defaut` (`notify.default_human`),
    `humain_unique` (seul humain déclaré) ; (None, None) sinon."""
    packages = storage.of(db).packages
    ident = item.get("package_id") or item.get("package_parent")
    seen: set = set()
    while ident and ident not in seen and len(seen) < 16:
        seen.add(ident)
        package = packages.get(ident) or {}
        human = _human(package.get("responsible"))
        if human:
            return human, "lot"
        ident = package.get("parent")
    human = _human((requester_row or {}).get("responsible"))
    if human:
        return human, "agent"
    assignee = (item.get("assignee") or "").strip()
    if assignee.startswith(work.HUMAN_PREFIX):
        human = _human(assignee)
        if human:
            return human, "assigne"
    elif assignee and assignee != (requester_row or {}).get("name"):
        human = _human((registry.get(db, assignee) or {}).get("responsible"))
        if human:
            return human, "assigne"
    try:
        from .notify import NotifyConfigError, parse_config
        default = parse_config(cfg.notify).default_human
    except (NotifyConfigError, ValueError, TypeError):
        default = None
    if default:
        return default, "defaut"
    names = sorted(cfg.human_names)
    if len(names) == 1:
        human = _human(names[0])
        if human:
            return human, "humain_unique"
    return None, None


def _project(db, item: dict, requester_row: dict | None) -> str | None:
    """Le projet affiché d'une demande : celui du lot (`app`, `workstream`,
    équipe de sa fiche), sinon celui du demandeur (équipe, `workstream`)."""
    def text(value) -> str:
        return " ".join(str(value or "").split())
    name = text(item.get("app")) or text(item.get("workstream"))
    if not name and item.get("package_id"):
        name = text((storage.of(db).packages.get(item["package_id"]) or {}).get("team"))
    if not name:
        row = requester_row or {}
        name = (text(row.get("team")) or text(row.get("workstream"))
                or text(row.get("chantier")))
    return name or None


# --------------------------------------------------------------------------
# demande
# --------------------------------------------------------------------------

def parse_options(values) -> list[dict]:
    """`["a=Fusionner", "b=Attendre"]` → `[{key, label}]` ; DecisionError sinon."""
    out: list[dict] = []
    for value in values or ():
        key, sep, label = str(value).partition("=")
        key, label = key.strip(), " ".join(label.split())
        if not sep or not OPTION_KEY_RE.match(key) or not label:
            raise DecisionError("unreadable option: %r (expected --option a=\"label\", a key of "
                                "letters or digits, 16 characters at most)" % (value,))
        if any(o["key"].lower() == key.lower() for o in out):
            raise DecisionError("duplicate option %s" % key)
        if len(label) > MAX_LABEL:
            raise DecisionError("option %s: label too long (%d characters at most)"
                                % (key, MAX_LABEL))
        reason = fil.unreadable_reason(label)
        if reason:
            raise DecisionError("unreadable option %s — %s" % (key, reason))
        out.append({"key": key, "label": label})
    # #7631 (B1 dev3) : un go ne peut désigner qu'une option ; deux libellés
    # identiques, ou un libellé égal à la clé d'une autre option, rendraient
    # l'accord ambigu — refusés à la demande.
    keys = {o["key"].casefold(): o["key"] for o in out}
    labels: dict[str, str] = {}
    for option in out:
        folded = " ".join(option["label"].split()).casefold()
        if folded in labels:
            raise DecisionError("duplicate option label %r (%s and %s): a go would "
                                "designate either" % (option["label"],
                                                      labels[folded], option["key"]))
        labels[folded] = option["key"]
        other = keys.get(folded)
        if other and other != option["key"]:
            raise DecisionError("option %s: label %r is also the key of option %s; a go "
                                "would be ambiguous" % (option["key"], option["label"],
                                                        other))
    if len(out) > MAX_OPTIONS:
        raise DecisionError("%d options at most" % MAX_OPTIONS)
    return out


def bind_approved_checksums(opts: list[dict], approved, *, recommend: str | None = None,
                            approved_option: str | None = None) -> None:
    """#10946: attach explicit approved SHA-256 sums to one affirmative option.

    The structured field lives on the option the owner selects (`approved_sha256`),
    never on the request as a whole: choosing a refusal option must not approve
    the migration. The target option is `approved_option`, else `recommend`, else
    the sole option; ambiguity is refused."""
    # #11421: a staging signature is a {logical name: sha256} map, kept whole.
    values = dict(approved) if isinstance(approved, dict) else list(approved or ())
    if not values:
        return
    target = str(approved_option or recommend or "").strip()
    if not target:
        if len(opts) == 1:
            target = opts[0]["key"]
        else:
            raise DecisionError(
                "--approved-sha256 requires --recommend or --approved-option KEY "
                "naming the exact approved option")
    match = [option["key"] for option in opts
             if option["key"].lower() == target.lower()]
    if not match:
        raise DecisionError("--approved-option %s: not one of the options (%s)"
                            % (target, ", ".join(o["key"] for o in opts) or "none"))
    for option in opts:
        if option["key"] == match[0]:
            option["approved_sha256"] = (values if isinstance(values, dict) else
                                         values[0] if len(values) == 1 else values)
            return


def parse_due(text: str, now: float | None = None) -> float:
    """`--by` : une durée (« 30m », « 2h », « 1d »), une heure du jour
    (« 18:00 », le lendemain si elle est passée) ou une date (« 2026-10-12
    09:00 », heure locale) → instant epoch."""
    from . import authority, stagnation
    now = time.time() if now is None else float(now)
    value = str(text or "").strip()
    match = _TIME_RE.match(value)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour > 23 or minute > 59:
            raise DecisionError("unreadable deadline: %r" % value)
        local = time.localtime(now)
        moment = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, hour, minute, 0,
                              0, 0, -1))
        return moment if moment > now else moment + 86400.0
    if re.match(r"^\s*\d{4}-\d{2}-\d{2}", value):
        try:
            return authority.parse_expiry(value) / 1_000_000.0
        except authority.AuthorityError as exc:
            raise DecisionError(str(exc)) from exc
    try:
        return now + stagnation.parse_duration(value)
    except stagnation.StaleError as exc:
        raise DecisionError("--by: %s (or a time 18:00, a date 2026-10-12 09:00)"
                            % exc) from exc


def _local(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))


def _owner_label(owner: str | None) -> str:
    return owner or "any human of the mesh"


def request_text(decision: dict, *, requester: str, owner: str | None,
                 decision_id: int | None = None) -> str:
    """Le texte lisible d'une demande (fil, courrier, R12)."""
    lot = decision.get("lot")
    head = "Decision%s requested from %s by %s — work item #%s \"%s\"%s:" % (
        " #%d" % decision_id if decision_id is not None else "", _owner_label(owner), requester,
        lot, decision.get("lot_title") or "",
        " (project %s)" % decision["project"] if decision.get("project") else "")
    lines = [head, decision.get("question") or ""]
    for option in decision.get("options") or ():
        approved = []
        for key, value in option.items():
            if isinstance(key, str) and key.lower() in APPROVED_CHECKSUM_FIELDS:
                values = (["%s=%s" % item for item in value.items()]
                          if isinstance(value, dict) else
                          value if isinstance(value, (list, tuple)) else [value])
                approved.extend(str(item) for item in values if item not in (None, ""))
        suffix = ""
        if approved:
            suffix = "   [approved SHA-256: %s]" % ", ".join(approved)
        lines.append("  %s) %s%s%s" % (option["key"], option["label"],
                                       "   ← recommended" if option["key"] == decision.get("recommend")
                                       else "", suffix))
    if decision.get("recommend"):
        lines.append("Recommendation: %s%s" % (
            decision["recommend"], " — %s" % decision["why"] if decision.get("why") else ""))
    plan = decision.get("repair_plan")
    if isinstance(plan, dict) and plan.get("key"):
        lines.append("Repair plan %s (%s/%s), content sha256:%s." % (
            plan["key"], plan.get("project") or "?", plan.get("environment") or "?",
            str(plan.get("digest") or "")[:12]))
    validation = decision.get("validation") or {}
    due_label = validation.get("due_local") or (_local(decision["due_ts"]) if decision.get("due_ts") else None)
    tail = ["Deadline: %s (%s)." % (due_label, validation.get("timezone", "local"))] if due_label else []
    if validation.get("status") == "escalated":
        # #4542/#9833 : le remplaçant doit savoir pourquoi la demande lui
        # arrive échue, et à quelle étape de la route il se trouve.
        step = int(validation.get("step") or 0)
        steps = int(validation.get("steps") or 0)
        where = ("step %d/%d" % (step, steps)) if steps > 1 else "the first validator"
        tail.insert(0, "ESCALATED: no answer at %s by the deadline; "
                       "you are the next validator." % where)
    if validation.get("status") == "needs_substitute":
        tail.insert(0, "REMINDER: no substitute declared, owner reminded.")
    if validation.get("defaulted"):
        tail.append("Default: one business day.")
    external = decision.get("external")
    if isinstance(external, dict) and external.get("connector") == "github":
        lines.append("External evidence can close this request: %s."
                     % validations.external_text(external))
    lines.extend(validation.get("links") or [])
    if decision.get("urgent"):
        tail.append("URGENT.")
    if decision.get("needs_signature"):
        tail.append("SIGNED answer required (production or irreversible action).")
    if decision.get("supersedes") is not None:
        if decision.get("supersedes_option"):
            tail.append("Replaces decision #%d only upon signed option %s."
                        % (decision["supersedes"], decision.get("supersedes_option")))
        else:
            tail.append("Replaces pending request #%d, withdrawn when this request "
                        "was filed." % decision["supersedes"])
    if tail:
        lines.append(" ".join(tail))
    lines.append("Answer: ameesh decide %s <option | \"text\"> (or in ameesh chat)"
                 % (decision_id if decision_id is not None else "<number>"))
    return "\n".join(lines)


def _hold_lot(db, item: dict, *, note: str, actor: str) -> str:
    """Le lot passe en `waiting_human` (journal) ; rend son état.

    #4957 : au profil nu, le module dev n'existe pas — aucune transition à
    tenter ; la demande reste enregistrée et la note seule est journalisée."""
    state = work_lifecycle.phase(item)
    transitions = work.development_transitions()
    if state != "waiting_human" and "waiting_human" in transitions.get(state, ()):
        try:
            return work.move(db, int(item["id"]), "waiting_human", note=note, actor=actor)["state"]
        except work.WorkError:
            state = (work.get(db, int(item["id"])) or item)["state"]
    work.note(db, int(item["id"]), note, actor=actor)
    return state


def bare_question(question) -> bool:
    """#10321 : question vide ou réduite au marqueur d'entrée standard « - »."""
    return str(question or "").strip() in ("", "-")


def ask(cfg: Config, db, *, requester: str, question: str, options=(), lot: str | None = None,
        new_lot: str | None = None, recommend: str | None = None, why: str | None = None,
        urgent: bool = False, due_ts: float | None = None, needs_signature: bool = False,
        source_mail: int | None = None, parent_lot: str | None = None,
        now: float | None = None, domain: str = "decision", issue_links=(),
        supersedes: int | None = None, supersedes_option: str | None = None,
        repair_plan: dict | None = None, key_provenance: bool = False,
        external: dict | None = None, approved_checksums=(),
        approved_option: str | None = None, category: str | None = None,
        historical_followup_of: int | None = None,
        historical_evidence: str | None = None) -> dict:
    """Dépose une demande de décision de `requester` (un agent) ; rend la
    demande (`ameesh-decision/1`) avec `lot_state`. DecisionError si refusée
    (rien n'est déposé).

    `source_mail` (L233): the mail in which `requester` wrote this decision in
    prose; it must be theirs. Its lot is the default `lot`, and once the
    request names it, the mail is no longer shown as a prose decision.

    `repair_plan` (U13/A9, #6638): bounded structured metadata of a repair
    plan (key, SHA-256 content digest, project/environment, U5 receipt ids).
    It is stored and rendered with the request; it grants no authority and
    never turns an answer into an approval by itself.

    `external` (#9833): a strict read-only GitHub predicate that can close the
    request with its evidence URL. It is refused for a signature-required
    request and when the project has not enabled external evidence; the
    predicate must watch the work item's own `issue_ref`, and only a proof
    created after the request can close it; the predicate is validated by
    ``validation_deadlines.parse_external``.

    `approved_checksums` (#10946): full SHA-256 checksum(s) explicitly
    approved by the answer. They are attached to the affirmative option named
    by `approved_option` (default: the `recommend` option, or the sole option)
    as `approved_sha256`, so the signed field binds the sum to the selected
    option and never to the request as a whole. Free text is not a proof for
    the staging migration gate."""
    now = time.time() if now is None else float(now)
    pending_supersede = False
    if supersedes is not None:
        if type(supersedes) is not int or supersedes <= 0:
            raise DecisionError("supersedes: positive decision id required")
        old = get(db, supersedes, now)
        if not old:
            raise DecisionError("supersedes requires an existing decision")
        if old["state"] == "answered":
            require_current(db, old)
            needs_signature = True
        elif old["state"] == "pending":
            # #11406 : remplacer une demande encore en attente ne révoque
            # aucune autorité : elle est retirée, atomiquement avec le nouveau
            # dépôt, par son propre demandeur, sans option signée.
            pending_supersede = True
            if old["requester"] != requester:
                raise DecisionError(
                    "decision #%d: only its requester (%s) can supersede a pending decision"
                    % (int(old["id"]), old.get("requester")))
            if supersedes_option is not None:
                raise DecisionError(
                    "--supersedes-option only replaces an answered decision; "
                    "a pending target is withdrawn without an option")
        else:
            raise DecisionError(
                "supersedes requires a pending or answered decision; #%d is %s"
                % (int(supersedes), old["state"]))
    mail_lot = None
    if source_mail is not None:
        mail_row = storage.of(db).decisions.source_mail(int(source_mail))
        if mail_row is None:
            raise DecisionError("--from-mail %s: no such mail" % source_mail)
        if mail_row.get("sender") != requester:
            raise DecisionError("--from-mail %s: written by %s, not by you (%s) — only its "
                                "author turns it into a request"
                                % (source_mail, mail_row.get("sender"), requester))
        mail_lot = str(mail_row.get("work_item_id") or "").strip()
        if lot is None and new_lot is None and mail_lot:
            lot = mail_lot
    question = str(question or "").strip()
    if not question:
        raise DecisionError("empty question (--question \"…\")")
    if bare_question(question):
        # #10321 : « - » est le marqueur de l'entrée standard, jamais une question
        raise DecisionError("question is just `-`: write the question itself, or pipe it "
                            "into --question - on standard input")
    if len(question) > MAX_QUESTION:
        raise DecisionError("question too long (%d characters at most): summarize, and "
                            "refer to the thread or the work item for details" % MAX_QUESTION)
    if isinstance(approved_checksums, str):
        approved_checksums = (approved_checksums,)
    approved = []
    for value in approved_checksums or ():
        value = str(value or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise DecisionError("approved checksum: a full 64-hex SHA-256 digest is required")
        if value not in approved:
            approved.append(value)
    reason = fil.unreadable_reason(question)
    if reason:
        raise DecisionError("unreadable question — %s" % reason)
    opts = parse_options(options)
    if supersedes is not None and not pending_supersede:
        if not supersedes_option or not any(o["key"] == supersedes_option for o in opts):
            raise DecisionError("--supersedes requires --supersedes-option naming an exact option key")
    elif supersedes is None and supersedes_option is not None:
        raise DecisionError("--supersedes-option requires --supersedes")
    recommend = (recommend or "").strip() or None
    why = " ".join(str(why or "").split()) or None
    if recommend is not None:
        if not opts:
            raise DecisionError("--recommend without options: offer options (--option a=…)")
        match = [o["key"] for o in opts if o["key"].lower() == recommend.lower()]
        if not match:
            raise DecisionError("--recommend %s: not one of the options (%s)"
                                % (recommend, ", ".join(o["key"] for o in opts)))
        recommend = match[0]
    if why and recommend is None:
        raise DecisionError("--why goes with --recommend")
    bind_approved_checksums(opts, approved, recommend=recommend,
                            approved_option=approved_option)
    if (lot is None) == (new_lot is None):
        raise DecisionError("--lot <id|ref> OR --new-lot \"title\" (exactly one): a "
                            "request is attached to a work item")
    if due_ts is not None and float(due_ts) <= now:
        raise DecisionError("deadline already passed (%s)" % _local(due_ts))
    if repair_plan is not None:
        # U13/A9: a bounded structured receipt, never a raw log or a free text
        # that could be mistaken for the owner's authority.
        if not isinstance(repair_plan, dict):
            raise DecisionError("repair_plan: an object is required")
        key = repair_plan.get("key")
        digest = repair_plan.get("digest")
        if (not isinstance(key, str) or not key or len(key) > 160
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in key)):
            raise DecisionError("repair_plan.key: a bounded token is required")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise DecisionError("repair_plan.digest: a SHA-256 hex digest is required")
        try:
            encoded = json.dumps(repair_plan, ensure_ascii=False, sort_keys=True)
            clean_plan = json.loads(encoded)
        except (TypeError, ValueError) as exc:
            raise DecisionError("repair_plan: JSON-serializable data is required") from exc
        if len(encoded) > 8192:
            raise DecisionError("repair_plan: at most 8192 bytes")
        repair_plan = clean_plan

    def body(db):
        signature_required = needs_signature
        if pending_supersede:
            # Verrou de la demande remplacée : un dépôt concurrent ou une
            # réponse pendant ce dépôt ne laisse jamais une supersession
            # silencieusement acceptée sur une demande close.
            db.query("SELECT id FROM agent_mailbox WHERE id = %s FOR UPDATE",
                     (int(supersedes),))
            current_old = get(db, supersedes, now)
            if current_old is None or current_old["state"] != "pending":
                raise DecisionError(
                    "decision #%d is no longer pending: cannot supersede it"
                    % int(supersedes))
            if current_old["requester"] != requester:
                raise DecisionError(
                    "decision #%d: only its requester (%s) can supersede a pending decision"
                    % (int(supersedes), current_old.get("requester")))
        requester_row = registry.get(db, requester)
        if parent_lot is not None and new_lot is None:
            raise DecisionError("--parent-lot goes with --new-lot")
        if new_lot is not None:
            title = " ".join(new_lot.split())
            if not title:
                raise DecisionError("--new-lot: empty title")
            try:
                from . import assignments, work_projects
                project = work_projects.creation_project(cfg, db, requester)
                if not project:
                    parent_ref = parent_lot or mail_lot
                    parent = None
                    if parent_ref:
                        number = str(parent_ref).strip().lstrip("#")
                        # A follow-up may inherit from a completed lot. It reads
                        # its project; it does not assign or reopen that lot.
                        parent = (work.get(db, int(number)) if number.isdigit()
                                  else assignments.resolve_lot(db, parent_ref))
                        if parent is None:
                            raise DecisionError("parent work item %s not found" % parent_ref)
                    project = work_projects.creation_project(cfg, db, requester, parent=parent)
                # #540 : le lot de sa propre question reste au demandeur, qui
                # attend la réponse (jamais dans la file d'équipe)
                item = work._decision_lot(db, title=title, requester=requester, app=project,
                                          cfg=cfg)
                # #1391 : une question de décision est une demande légitime
                # (humaine) — pas d'avertissement de route ici, même si le titre
                # ressemble à une suite. La route du canon §2 est rendue par les
                # deux points d'entrée de création de travail (`work add`, `mail
                # --new-lot`), où le flux de suites de relecture a été observé.
            except work.WorkError as exc:
                raise DecisionError("work item not created — %s" % exc) from exc
            except assignments.AssignmentError as exc:
                raise DecisionError(str(exc)) from exc
        else:
            from . import assignments
            try:
                item = assignments.resolve_lot(db, lot)
            except assignments.AssignmentError as exc:
                raise DecisionError(str(exc)) from exc
            if item is None:
                raise DecisionError("work item %s not found: an open work item number, a unique "
                                    "reference, or --new-lot \"title\"" % lot)
        owner, source = resolve_owner(cfg, db, requester_row, item)
        project = _project(db, item, requester_row)
        # #11409 : une demande qui cite une migration porte ses sommes au SHA
        # gelé dans le champ signé, remplies ici, ou elle ne part pas.
        from . import migration_signature
        try:
            frozen_sums = migration_signature.ask_for_lot(cfg, db, item, question, approved)
        except migration_signature.SignatureError as exc:
            raise DecisionError("migration signature: %s" % exc) from exc
        if frozen_sums:
            bind_approved_checksums(opts, frozen_sums, recommend=recommend,
                                    approved_option=approved_option)
        from . import prod_go
        try:
            prod_rule = prod_go.validate_request(cfg, question, opts, project, now=now)
            # #11164 : sur un lot de go prod, la déclaration est vérifiée au
            # dépôt, jamais découverte à l'export après la signature
            prod_go.require_for_go_lot(item, prod_rule)
            if prod_rule:
                # #11406 : une seule demande prod-go/1 ouverte par projet, quel
                # que soit le SHA ; une demande en attente du même demandeur
                # est remplacée par `supersedes` (retrait atomique), une autre
                # demande en attente doit être retirée par son titulaire.
                for pending_row in storage.of(db).decisions.lock_and_find_prod_go(project, prod_rule["sha"]):
                    if pending_supersede and int(pending_row["id"]) == int(supersedes):
                        continue
                    existing = (pending_row.get("payload") or {}).get("decision") or {}
                    match = prod_go.LINE.search(str(existing.get("question") or ""))
                    if match and match.group(1) == project:
                        raise DecisionError("prod-go/1 already pending as decision #%s for this project; withdraw it or supersede it with --supersedes before requesting another" % pending_row["id"])
                signature_required = True
            if prod_go.validate_op_request(cfg, question, project, item["id"], now=now):
                signature_required = True
        except (prod_go.ProdGoError, prod_go.mechanics.MechanicsError) as exc:
            raise DecisionError(str(exc)) from exc
        # #10138 : une exception de relecture ne vaut que signée, sur son lot
        from . import review_exception
        try:
            if review_exception.validate_request(question, opts, item["id"], now=now):
                signature_required = True
        except review_exception.ExceptionError as exc:
            raise DecisionError(str(exc)) from exc
        # #10676 : la sortie de provenance d'un lot SQL ou droits ne vaut que signée
        from . import review_provenance_exit
        try:
            if review_provenance_exit.validate_request(question, opts, item["id"]):
                signature_required = True
        except review_provenance_exit.ExitError as exc:
            raise DecisionError(str(exc)) from exc
        # #11408 : suivi de contradiction tardive d'une décision demandée
        # avant la couverture par un programme (sans catégorie). Voie
        # explicite, réservée au suivi généré par late_external/late_response :
        # la question d'origine garde son régime, même si le lot est couvert
        # au moment du suivi. Le suivi est lié à la contradiction consignée
        # (`historical_evidence`, ligne de validation_events) : sa question et
        # ses options sont celles que cette preuve détermine, une seule fois.
        historical = None
        if historical_evidence is not None and historical_followup_of is None:
            raise DecisionError("historical_evidence requires historical_followup_of")
        if historical_followup_of is not None:
            if type(historical_followup_of) is not int or historical_followup_of <= 0:
                raise DecisionError("historical_followup_of: positive decision id required")
            original = get(db, historical_followup_of, now)
            if not original or original["state"] != "answered":
                raise DecisionError("historical_followup_of requires an answered decision")
            if int(original.get("lot") or 0) != int(item["id"]):
                raise DecisionError("historical_followup_of must be on the same work item")
            if original.get("category") is not None:
                raise DecisionError(
                    "historical_followup_of only applies to a decision without category")
            if not isinstance(historical_evidence, str) or not historical_evidence:
                raise DecisionError(
                    "historical_followup_of requires the recorded late contradiction "
                    "(historical_evidence)")
            store = storage.of(db).decisions
            try:
                expected = validations.contradiction_followup(
                    original, store.validation_event_get(
                        original["id"], event_key=historical_evidence),
                    evidence_key=historical_evidence, max_len=MAX_QUESTION)
            except ValueError as exc:
                raise DecisionError("historical_followup_of: %s" % exc) from exc
            if (question != expected["question"]
                    or list(options or ()) != list(validations.FOLLOWUP_OPTIONS)
                    or (original.get("needs_signature") and not needs_signature)):
                raise DecisionError(
                    "historical_followup_of only opens the late contradiction follow-up "
                    "of decision #%d" % original["id"])
            if store.validation_followup_id(
                    original["id"], response_key=expected["response_key"]):
                raise DecisionError(
                    "historical_followup_of: decision #%d already has this follow-up"
                    % original["id"])
            historical = int(original["id"])
        # #11408 : signature de programme (signée) ; sur un lot couvert, une
        # question à l'owner porte sa catégorie, sinon elle revient au pilote
        from . import programme
        try:
            asked_category = programme.check_category(category)
            if historical is not None and asked_category is not None:
                raise programme.ProgrammeError(
                    "historical_followup_of: the original decision has no category")
            if programme.validate_request(cfg, question, opts, project, now=now):
                signature_required = True
            elif programme.enabled(cfg, project):
                if asked_category is None and (prod_rule or prod_go.parse_op(question)):
                    asked_category = "prod"
                if historical is None:
                    programme.require_category(
                        programme.coverage(cfg, db, item, now=now), asked_category,
                        lot=item["id"])
        except programme.ProgrammeError as exc:
            raise DecisionError(str(exc)) from exc
        try:
            route = validations.routing(cfg, project, domain, owner or OWNER_ANY)
        except (ValueError, KeyError) as exc:
            raise DecisionError(str(exc)) from exc
        recipient = route["nodes"][0]
        owner = recipient["human"]
        due = (validations.business_due(now, recipient["timezone"])
               if due_ts is None else float(due_ts))
        links = list(issue_links)
        if item.get("issue_ref"):
            ref = item["issue_ref"]
            if "#" in ref:
                repo, number = ref.rsplit("#", 1)
                links.append("https://github.com/%s/issues/%s" % (repo, number))
        validation = validations.metadata(route, due=due, defaulted=due_ts is None, links=links)
        external_spec = None
        if external is not None:
            if signature_required:
                raise DecisionError("external evidence cannot close a signature-required "
                                    "request (production or irreversible action)")
            try:
                external_spec = validations.parse_external(
                    external, option_keys=[o["key"] for o in opts],
                    policy=validations.external_policy(cfg, project),
                    domain=domain)
            except ValueError as exc:
                raise DecisionError("external evidence refused: %s" % exc) from exc
            # #9833: the proof must be about *this* work item's issue. Letting a
            # requester watch an arbitrary repository would let old or foreign
            # evidence (a label or comment already there) close the decision.
            bound_ref = str(item.get("issue_ref") or "").strip()
            bound = False
            if bound_ref and "#" in bound_ref:
                ref_repo, ref_number = bound_ref.rsplit("#", 1)
                bound = (ref_number.isdigit()
                         and ref_repo.casefold() == external_spec["repo"].casefold()
                         and int(ref_number) == external_spec["issue"])
            if not bound:
                raise DecisionError(
                    "external evidence refused: the predicate must watch this "
                    "work item's own issue (%s), not %s#%d"
                    % (bound_ref or "no issue_ref",
                       external_spec["repo"], external_spec["issue"]))
        lot_id = int(item["id"])
        previous = work_lifecycle.phase(item)
        if previous == "waiting_human":
            # une autre demande tient déjà le lot : son état d'avant est le bon
            inherited = [view_of(r, now).get("previous_state")
                         for r in storage.of(db).decisions.pending_for_lot(str(lot_id))]
            previous = next((p for p in inherited if p), None)
            if previous is None:
                # #10826 : retrait puis réémission, le lot resté en attente
                # (déplacement refusé) : la dernière demande close le tenait
                previous = _last_closed_previous_state(db, lot_id, now)
        decision = {
            "v": 1, "state": "pending", "question": question, "options": opts,
            "recommend": recommend, "why": why, "urgent": bool(urgent),
            "due_ts": round(due, 3), "needs_signature": bool(signature_required),
            "validation": validation,
            "owner_source": source, "project": _project(db, item, requester_row),
            "lot": lot_id, "lot_title": item.get("title") or "", "previous_state": previous,
        }
        if source_mail is not None:
            decision["source_mail"] = int(source_mail)
        if asked_category is not None:
            decision["category"] = asked_category
        if historical is not None:
            decision["historical_followup_of"] = historical
            decision["historical_evidence"] = historical_evidence
        if key_provenance:
            # #7631 : porte sur la clé owner ou une attestation de provenance
            decision["key_provenance"] = True
        if supersedes is not None:
            decision["supersedes"] = supersedes
            if supersedes_option is not None:
                decision["supersedes_option"] = supersedes_option
        if repair_plan is not None:
            decision["repair_plan"] = repair_plan
        if external_spec is not None:
            decision["external"] = external_spec

        def write(tx):
            row = storage.of(tx).decisions.create(
                sender=requester, recipient=owner or OWNER_ANY,
                body=request_text(decision, requester=requester, owner=owner),
                payload={PAYLOAD_KEY: decision}, work_item_id=str(lot_id), host=cfg.host)
            decision_id = int(row["id"])
            if pending_supersede:
                # Retrait de l'ancienne demande dans la même transaction que
                # le nouveau dépôt ; la preuve du lien est écrite des deux
                # côtés : `supersedes` sur la nouvelle, `withdrawn.replaced_by`
                # sur l'ancienne.
                withdraw(cfg, tx, int(supersedes), requester=requester,
                         why="superseded by decision #%d" % decision_id, now=now,
                         replaced_by=decision_id)
            validations.register(tx, decision_id, route, now=now, due=due,
                                 defaulted=due_ts is None, links=validation["links"])
            fil.record(cfg, tx, sender=requester, recipients=[owner or OWNER_ANY],
                       text=request_text(decision, requester=requester, owner=owner,
                                         decision_id=decision_id),
                       ts=row.get("created_ts"),
                       project=fil.project_for(cfg, row.get("sender_project")),
                       lot=lot_id, mailbox_ids=[decision_id],
                       meta={"kind": KIND, "decision": decision_id,
                             "urgent": True if urgent else None,
                             "signature": "exigée" if signature_required else None})
            state = _hold_lot(tx, item, actor=requester,
                              note="decision #%d requested from %s: %s" % (
                                  decision_id, _owner_label(owner),
                                  fil.excerpt(question, 160)))
            return row, decision_id, state

        row, decision_id, lot_state = write(db)
        out = get(db, decision_id, now) or {"id": decision_id}
        out["lot_state"] = lot_state
        return out

    # L165 (EP4) : router une décision vers un humain est un geste du pilote
    # hors base (elle ouvre un tour et déplace le lot). Le bail élu est
    # vérifié et journalisé AVANT la création du lot ou la première écriture ;
    # les deux sont dans la même transaction que le hold.
    from . import pilot_gesture
    ref = ("decision new lot: %s" % " ".join(new_lot.split())
           if new_lot is not None else "decision lot #%s" % str(lot).lstrip("#"))
    try:
        fence = pilot_gesture.gate(cfg, db, "decision", ref)
        if fence is None:
            with db.transaction() as tx:
                return body(tx)
        with db.transaction() as tx:
            fence.hold(tx)
            return body(tx)
    except pilot_gesture.GestureRefused as exc:
        raise DecisionError(str(exc)) from exc


# --------------------------------------------------------------------------
# decisions written in prose (L233)
# --------------------------------------------------------------------------

def prose_cues(text: str) -> list[str]:
    """The cue words of an owner decision found in `text` (lower case, once
    each, in order of appearance)."""
    out: list[str] = []
    for match in PROSE_CUES.finditer(text or ""):
        cue = " ".join(match.group(0).lower().split())
        if cue not in out:
            out.append(cue)
    return out


def prose_decisions(db, now: float | None = None, *, since_s: float = PROSE_WINDOW_S,
                    recipients=None, limit: int = PROSE_LIMIT) -> list[dict]:
    """Mail of the last `since_s` seconds in which an agent wrote to an avatar
    (`recipients`, the canon's avatars by default) or to a human something
    that reads as a decision expected from the owner, and that no request
    names as its source. Oldest first:
    `{id, sender, recipient, lot, created_ts, age_s, cues, excerpt, convert}`
    — `convert`, the command its author runs to file it as a request."""
    now = time.time() if now is None else float(now)
    rows = storage.of(db).decisions.prose_candidates(
        recipients=list(prose_recipients(db) if recipients is None else recipients),
        since_ts=now - float(since_s), limit=int(limit))
    out = []
    for row in rows:
        cues = prose_cues(row.get("body") or "")
        if not cues:
            continue
        lot = str(row.get("work_item_id") or "").strip()
        lot = int(lot) if lot.isdigit() else (lot or None)
        out.append({
            "id": int(row["id"]), "sender": row["sender"], "recipient": row["recipient"],
            "lot": lot, "created_ts": round(float(row["created_ts"]), 3),
            "age_s": int(max(0.0, now - float(row["created_ts"]))), "cues": cues,
            "excerpt": fil.excerpt(row.get("body") or "", 220),
            "convert": "ameesh decide ask --from-mail %d%s --question \"…\" --option a=\"…\""
                       % (int(row["id"]), "" if lot else " --lot <id>"),
        })
    return out


def format_prose(row: dict, now: float | None = None) -> list[str]:
    """Lines of a prose decision for `ameesh decisions`."""
    return [
        "mail #%d %s → %s, %s ago%s — cues: %s" % (
            row["id"], row["sender"], row["recipient"], short_span(row["age_s"]),
            ", lot #%s" % row["lot"] if row.get("lot") else "", ", ".join(row["cues"])),
        "    « %s »" % row["excerpt"],
        "    not a request: %s should file it — %s" % (row["sender"], row["convert"]),
    ]


# --------------------------------------------------------------------------
# réponse
# --------------------------------------------------------------------------

#: Les deux mentions que `signer-owner.sh` (manaty/home, #3443) ajoute à
#: l'option d'une signature au nom de l'owner, décision #135142 b : la première
#: sans source, la seconde avec la session d'origine. Le nom qui les porte est
#: celui de l'avatar, lu au canon (#7634) : le cœur ne fige plus un nom, et
#: `match_option` reconnaît la forme signée, jamais un autre texte (#3454).
AVATAR_SAISI_RE = re.compile(
    r"—\s*saisi par (?P<name>(?:le\s+|la\s+|l')?[A-Za-z0-9][A-Za-z0-9._@-]{0,127}),"
    r"\s*délégation\s+§\s*10(?:,\s*#\d+)?")
AVATAR_RELAY_RE = re.compile(
    r"—\s*réponse de l'owner relayée par "
    r"(?P<name>(?:le\s+|la\s+|l')?[A-Za-z0-9][A-Za-z0-9._@-]{0,127}),"
    r"\s*source\s+(?P<source>.*)")

#: Le contrat de `--source` de `signer-owner.sh` : la session relayée est un mot
#: de [A-Za-z0-9._:@-], sans tiret initial, 200 caractères au plus. Une mention
#: qui ne le respecte pas n'est pas une signature du bureau (#3454, B1 de
#: ameesh-cx3) : `--text` peut y mettre du texte libre, qui reste libre.
RELAY_SOURCE_RE = re.compile(r"[A-Za-z0-9._:@][A-Za-z0-9._:@-]{0,199}")


def match_option(view: dict, text: str) -> str | None:
    """La clé de l'option que `text` désigne (casse de la clé ignorée), sinon None.

    Reconnaît « <clé> » et les deux textes que `signer-owner.sh` signe au nom
    de l'owner : « <clé> — saisi par le bureau, délégation §10 » et
    « <clé> — réponse de l'owner relayée par le bureau, source <session> »
    (#3443, décision #135142 b), <session> devant suivre le contrat de
    `--source` du script ([A-Za-z0-9._:@-], sans tiret initial, 200 au plus).
    Le texte signé reste entier : l'empreinte `answer_digest` couvre le texte
    et l'option, et une preuve déjà enregistrée garde l'option qu'elle a
    signée (#3454)."""
    wanted = str(text or "").strip()
    for option in view.get("options") or ():
        key = str(option.get("key") or "")
        if wanted.lower() == key.lower():
            return option["key"]
        head = key + " "
        if wanted[:len(head)].lower() != head.lower():
            continue
        mention = wanted[len(head):]
        if AVATAR_SAISI_RE.fullmatch(mention):
            return option["key"]
        relay = AVATAR_RELAY_RE.fullmatch(mention)
        if relay and RELAY_SOURCE_RE.fullmatch(relay.group("source")):
            return option["key"]
    return None


def _option_label(view: dict, key: str | None) -> str | None:
    for option in view.get("options") or ():
        if option.get("key") == key:
            return option.get("label")
    return None


#: #10946: structured fields that explicitly bind an owner's signed approval
#: to exact SHA-256 checksum(s). Free text is not proof: the staging migration
#: gate only accepts these approved fields (in the request, the selected option
#: or the answer), which are signed with the answer document.
APPROVED_CHECKSUM_FIELDS = frozenset({
    "approved_checksum", "approved_checksums",
    "approved_sha256", "approved_sha256s",
    "approved_migration_checksum", "approved_migration_checksums",
    "approved_migration_sha256", "approved_migration_sha256s",
    "authorized_checksum", "authorized_checksums",
    "authorized_sha256", "authorized_sha256s",
    "authorised_checksum", "authorised_checksums",
    "authorised_sha256", "authorised_sha256s",
})

#: #10946: optional structured checksum fields carried by a decision request
#: or answer. When present, they are part of the signed answer document;
#: generic checksum fields stay signed for compatibility but do not by
#: themselves prove that the owner approved the migration file.
SIGNED_CHECKSUM_FIELDS = frozenset({
    "checksum", "checksums", "sha256", "sha256s", "sha256_hex",
    "sha256sum", "sha256sums", "artifact_sha256", "artifact_sha256s",
    "migration_checksum", "migration_checksums", "migration_sha256",
    "migration_sha256s", "digest", "digests", "hash", "hashes",
}) | APPROVED_CHECKSUM_FIELDS


def _signed_checksum_fields(view):
    """Structured checksum fields entering the signed answer document."""
    found = {}
    def take(source, prefix):
        if not isinstance(source, dict):
            return
        for key, value in source.items():
            if isinstance(key, str) and key.lower() in SIGNED_CHECKSUM_FIELDS:
                found[prefix + key] = value
    take(view, "request.")
    answer = view.get("answer")
    take(answer, "answer.")
    options = view.get("options")
    if isinstance(options, list):
        for index, option in enumerate(options):
            take(option, "options.%d." % index)
    return found


def answer_document(view: dict, text: str, option: str | None, human: str,
                    signer: dict | None = None) -> dict:
    """L'empreinte que signe une réponse (sha256 hex) : la demande (numéro,
    demandeur, lot, question, options, heure), le plan de réparation (clé et
    empreinte de contenu) quand il y en a un, la réponse exacte, son auteur —
    et (#7631) qui a tenu la clé, `signer`, quand la réponse le dit. Les
    champs structurés de somme éventuels (#10946), dont le champ d'approbation
    explicite `approved_checksums`, entrent aussi dans le document signé
    (`request.checksum_fields`)."""
    document = {
        "v": 1, "kind": "ameesh-decision-answer", "decision": int(view["id"]),
        "request": {"requester": view.get("requester"), "lot": view.get("lot"),
                    "question": view.get("question"), "options": view.get("options") or [],
                    "created": int(float(view.get("created_ts") or 0))},
        "answer": text, "option": option, "by": human,
    }
    checksums = _signed_checksum_fields(view)
    if checksums:
        document["request"]["checksum_fields"] = checksums
    # Preserve every pre-existing signature; only new replacement requests
    # extend the signed document with the exact authority they replace.
    if view.get("supersedes") is not None:
        document["request"]["supersedes"] = view["supersedes"]
        document["request"]["supersedes_option"] = view.get("supersedes_option")
    # #6638 : a repair plan's identity and content digest are part of what the
    # owner signs, so replacing the plan metadata breaks the signature. Absent
    # for historical requests: their signed document is unchanged.
    plan = view.get("repair_plan")
    if isinstance(plan, dict) and plan.get("key") and plan.get("digest"):
        document["request"]["repair_plan"] = {"key": plan["key"],
                                              "digest": plan["digest"]}
    # #7631 : seule une signature d'avatar entre dans le document (agent et
    # accord) ; une réponse de l'owner, ou d'avant, garde son document
    if signer and signer.get("by") == SIGNED_BY_AVATAR:
        document["signer"] = signer
    return document


def answer_digest(view: dict, text: str, option: str | None, human: str,
                  signer: dict | None = None) -> str:
    from . import authority
    return authority.hash_artifact(json.dumps(
        answer_document(view, text, option, human, signer),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False))


#: #11290: the signed answer document includes `request.checksum_fields`
#: since #10946 (v2.43.29). A client older than this signs a document without
#: those fields; its digest must never close a checksum-bearing request.
SIGNED_CHECKSUM_MIN_VERSION = "2.43.29"


def legacy_answer_digest(view: dict, text: str, option: str | None, human: str,
                         signer: dict | None = None) -> str:
    """Empreinte du document signé par un client d'avant #10946, sans
    `request.checksum_fields` (les options restent telles quelles) : sert à
    reconnaître une signature d'ancien client sans la consommer."""
    from . import authority
    document = answer_document(view, text, option, human, signer)
    request = document.get("request")
    if isinstance(request, dict):
        request.pop("checksum_fields", None)
    return authority.hash_artifact(json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _signed_answer_refusal(view: dict, legacy: bool = False) -> str:
    if legacy:
        return (
            "signed answer refused: not a valid signed answer — the signed document "
            "lacks request.checksum_fields although decision #%d carries checksum "
            "fields (#10946); minimum client version >= %s is required. The decision "
            "remains pending."
            % (int(view["id"]), SIGNED_CHECKSUM_MIN_VERSION))
    if _signed_checksum_fields(view):
        return (
            "signed answer refused: not a valid signed answer — the signed digest does "
            "not match the recorded answer (minimum client version >= %s is required "
            "for a request carrying checksum fields, #10946); decision #%d remains "
            "pending."
            % (SIGNED_CHECKSUM_MIN_VERSION, int(view["id"])))
    return (
        "signed answer refused: not a valid signed answer — the signed digest does "
        "not match the recorded answer; decision #%d remains pending." % int(view["id"]))


def validate_signed_deposit(view: dict, record: dict | None) -> None:
    """#11290: refuse, avant toute écriture, un dépôt de réponse signée dont
    l'empreinte ne correspond pas au document recalculé côté serveur (un
    client antérieur à #10946 omet `request.checksum_fields`). La décision
    reste en attente, sans ligne « answered » ni approbation consommée.

    Le contrôle porte sur la vue **finale** (la demande avec la réponse du
    dépôt) : `_signed_checksum_fields` lit aussi les champs de somme portés
    par `answer`, que `verify_proof` recalcule sur la vue enregistrée."""
    if not isinstance(record, dict):
        return
    answer = record.get("answer")
    if not isinstance(answer, dict):
        return
    channel = answer.get("channel")
    proof = answer.get("proof")
    if proof is None and channel != "signed":
        return
    if not isinstance(proof, dict):
        raise DecisionError(_signed_answer_refusal(view))
    final_view = dict(view)
    final_view["state"] = record.get("state") or view.get("state")
    final_view["answer"] = answer
    text = answer.get("text") or ""
    option = answer.get("option")
    human = answer.get("by") or ""
    signer = answer.get("signer")
    if not isinstance(signer, dict):
        signer = None
    expected = answer_digest(final_view, text, option, human, signer)
    recorded = proof.get("digest")
    if isinstance(recorded, str) and recorded == expected:
        return
    legacy = legacy_answer_digest(final_view, text, option, human, signer)
    is_legacy = legacy != expected and isinstance(recorded, str) and recorded == legacy
    raise DecisionError(_signed_answer_refusal(final_view, legacy=is_legacy))


#: #7631 : qui a tenu la clé owner pour une réponse signée
SIGNED_BY_OWNER = "owner"
SIGNED_BY_AVATAR = "avatar"
SIGNED_BY_DELEGATED = "delegated"
#: #11667 (A3 de #11664) : réponse signée sur le téléphone par la clé
#: d'appareil de l'owner (reçu `ameesh-receipt/1` de nature `decision`)
SIGNED_BY_DEVICE = "device"
#: opérations du mode journal (#7631) : une décision qui porte sur la clé
#: owner ou une attestation de provenance n'est jamais couverte par un grant
OP_DECISION_SIGN = "decision-sign"
OP_DECISION_SIGN_KEY = "decision-sign-key"
#: refus au doute : une question qui cite la clé owner ou la provenance
_KEY_PROVENANCE_RE = re.compile(
    r"(cl[ée]s?|keys?)\W+(de\W+l'?\W*)?(owner|propri[ée]taire)|(owner|owner's)\W+keys?"
    r"|provenance", re.IGNORECASE)


def decision_operation(view: dict) -> str:
    """#7631 : `decision-sign-key` si la demande porte sur la clé owner ou une
    attestation de provenance (drapeau du demandeur, reclassement, ou au
    doute le texte), sinon `decision-sign`."""
    if view.get("key_provenance"):
        return OP_DECISION_SIGN_KEY
    text = " ".join([view.get("question") or ""] + [
        str(o.get("label") or "") for o in view.get("options") or ()])
    return OP_DECISION_SIGN_KEY if _KEY_PROVENANCE_RE.search(text) else OP_DECISION_SIGN


def parse_accord(text: str | None) -> dict | None:
    """`AGENT#SEQ` (forme a) ou `grant:ID` (forme b) ; DecisionError sinon."""
    if not text:
        return None
    if text.startswith("grant:"):
        grant = text[len("grant:"):]
        if grant.isdigit() and int(grant) > 0:
            return {"grant": int(grant)}
    else:
        agent, sep, seq = text.rpartition("#")
        if sep and agent and seq.isdigit() and int(seq) > 0:
            return {"agent": agent, "seq": int(seq)}
    raise DecisionError("--accord AGENT#SEQ (the human's go in the journal) or grant:ID "
                        "(a standing approval) expected, not %r" % text)


def check_accord(db, view: dict, human: str, accord: dict, *, now: float,
                 option: str | None = None, ref: str | None = None) -> str:
    """#7631 : l'accord d'une signature d'avatar ; rend une ligne lisible, ou
    DecisionError. Forme (a) : message de `human` au journal L78, au plus
    24 h avant ; il nomme la décision ET l'option signée (`option`), et ne
    cite qu'une réponse (`ref`, l'empreinte de la réponse quand l'appelant la
    connaît). Elle couvre aussi une décision sur la clé owner ou la
    provenance.

    Forme (b) (`grant:ID`, #7684) : la réservation sur le grant est faite
    dans la transaction de la signature (`_sign`), avec une clé liée à
    l'empreinte de la réponse ; un grant échu, révoqué, épuisé, d'un autre
    bénéficiaire ou d'une autre cible est refusé par la porte. Une décision
    sur la clé owner ou la provenance (`decision-sign-key`) n'est JAMAIS
    couverte par un grant, même si le canon nomme l'opération."""
    if not option:
        # B2 auditeur : un texte libre ne nomme aucune option, donc rien ne
        # rattache le go à la réponse ; c'est l'owner qui la signe.
        raise DecisionError("a free-text answer cannot be signed by an avatar (the go "
                            "names no option): the owner signs it, or answer with an "
                            "option key")
    if "grant" in accord:
        if decision_operation(view) == OP_DECISION_SIGN_KEY:
            raise DecisionError("accord grant #%d refused: a decision on the owner key or "
                                "a provenance attestation is never covered by a standing "
                                "approval; cite the human's go: --accord AGENT#SEQ"
                                % accord["grant"])
        return "grant #%d (reserved at signature)" % accord["grant"]
    from . import receipts
    gesture = {
        "kind": "decision",
        "decision_id": str(view.get("id") or ""),
        "option": option,
        "option_label": _option_label(view, option) or "",
        "options": [{"key": str(o.get("key") or ""), "label": str(o.get("label") or "")}
                    for o in view.get("options") or ()],
        "lot": view.get("lot"),
    }
    claim_ref = ref or "decision:%s:%s" % (view.get("id"), option)
    code, reason = receipts.check_accord_entry(
        db, accord, human, int(now), receipts.Policy(), gesture=gesture,
        kind="decision", ref=claim_ref)
    if code:
        raise DecisionError(reason)
    if not receipts.claim_accord(db, accord, kind="decision", ref=claim_ref):
        raise DecisionError("accord %s#%d already cited by another answer: a go "
                            "authorizes one receipt"
                            % (accord["agent"], accord["seq"]))
    return "%s#%d" % (accord["agent"], accord["seq"])


def avatar_human(cfg: Config, agent_name: str) -> str | None:
    """#7631 : l'humain dont `agent_name` est l'avatar déclaré (section
    `avatar` de sa fiche, `responsible` résolu dans son canon), ou None."""
    from . import canon as canon_mod
    for canon in canon_mod.load_configured(cfg):
        agent = canon.agent(agent_name)
        if agent is None:
            continue
        if not isinstance((agent.fiche.data or {}).get("avatar"), dict):
            continue
        human = canon.resolve_human(agent.responsible)
        if human:
            return human
    return None


def session_agent(cfg: Config, db) -> str:
    """Le nom de l'agent de cette session (`AGENT_MAIL_NAME`, sinon la
    session liée), '' si aucun."""
    name = (os.environ.get("AGENT_MAIL_NAME") or "").strip()
    if name:
        return name
    return identity.resolve_binding(cfg, db).name or ""


def avatar_answerer(cfg: Config, db, accord: dict) -> tuple[Answerer, dict]:
    """#7631 : la session d'un agent déclaré avatar d'un humain répond pour
    lui, clé owner en main et sur son accord ; DecisionError sinon. Une
    session humaine signe sans `--accord`."""
    if agent_session_reason(cfg, db) is None:
        raise DecisionError("--accord is for the human's avatar; in your own terminal, "
                            "sign without it")
    name = session_agent(cfg, db)
    human = avatar_human(cfg, name) if name else None
    if not human:
        raise DecisionError("refused: agent %s is not declared as a human's avatar "
                            "(section `avatar` of its card); only a human answers a "
                            "decision request" % (name or "?"))
    return Answerer(human, "cli"), {"by": SIGNED_BY_AVATAR, "agent": name, "accord": accord}


def delegated_signer_policy(cfg: Config) -> tuple[str, int]:
    """Read the delegated identity from one unambiguous, readable canon."""
    section = delegated_signer_section(cfg)
    role, decision = section.get("role"), section.get("decision")
    if not isinstance(role, str) or not role.strip() or type(decision) is not int or decision <= 0:
        raise DecisionError("invalid canon delegated decision signer")
    return role, decision


def delegated_signer_section(cfg: Config) -> dict:
    """The one `extensions.ameesh.delegated_decision_signer` block of the
    configured canons (#11711: also read for its `families`)."""
    from . import canon as canon_mod
    policies = []
    for canon in canon_mod.load_configured(cfg):
        if not canon.readable:
            raise DecisionError("configured canon is unreadable")
        federation = canon.federation or {}
        extensions = federation.get("extensions", {})
        if not isinstance(extensions, dict):
            raise DecisionError("invalid canon extensions")
        section = extensions.get("ameesh", {})
        if not isinstance(section, dict):
            raise DecisionError("invalid canon ameesh extension")
        policy = section.get("delegated_decision_signer")
        if policy is not None:
            policies.append(policy)
    if len(policies) != 1 or not isinstance(policies[0], dict):
        raise DecisionError("one canon delegated decision signer is required")
    return policies[0]


def delegated_answerer(cfg: Config, db) -> tuple[Answerer, dict]:
    """Explicit section 10 delegation: only a bound bureau session."""
    try:
        binding = identity.require_bound(cfg, db, what="delegation")
    except ValueError as exc:
        raise DecisionError(str(exc)) from exc
    if not binding.bound_to_lease or not binding.runner_id or binding.epoch is None:
        raise DecisionError("delegation requires a live runner lease")
    role, decision = delegated_signer_policy(cfg)
    if binding.name != role:
        raise DecisionError("delegation is reserved for the canon-declared signer")
    human = avatar_human(cfg, binding.name)
    if not human:
        raise DecisionError("delegated signer has no declared human avatar")
    return Answerer(human, "cli"), {"by": SIGNED_BY_DELEGATED, "agent": binding.name,
                                    "delegation": "§10", "decision": decision}


def check_delegation(view: dict, signer: dict, text: str, key_path: str | None,
                            *, cfg=None, db=None, item=None, option=None) -> dict | None:
    """Only a re-derived, staging-only additive migration request is eligible,
    or (#11513) a free decision the project's pilot marked delegable; returns
    that mark, None for a migration request."""
    from . import freeze_gate, migration_signature
    mark = (delegable_mark(db, view) if db is not None and view.get("id") is not None
            and not migration_signature.cited(view.get("question") or "") else None)
    if mark is not None:
        check_free_delegation(cfg, db, view, signer, text, key_path, item=item,
                              option=option, mark=mark)
        return mark
    mention = "a — saisi par le %s, délégation §10, #%s" % (signer.get("agent"), signer.get("decision"))
    if not key_path or text != mention or option != "a" or not item or db is None:
        raise DecisionError("delegation requires a signed staging migration request")
    if (view.get("project") != item.get("app") or not view.get("needs_signature")
            or view.get("category") not in (None, "courante")
            or any(view.get(k) for k in ("key_provenance", "repair_plan", "external",
                                          "supersedes", "historical_followup_of"))):
        raise DecisionError("delegation refuses unrelated decision authority")
    sha = freeze_gate.frozen_head(db, int(item["id"]))
    repo = migration_signature.lot_repository(cfg, str(item.get("app") or ""), sha)
    if not sha or not repo:
        raise DecisionError("delegation requires a readable frozen migration tree")
    try:
        migration_signature.verify_delegable_request(view, repo, sha, option)
    except migration_signature.SignatureError as exc:
        raise DecisionError(str(exc)) from exc
    return None


def check_delegation_conflict(view: dict, agent: str, item: dict | None) -> None:
    """The delegated signer cannot answer their own request or assigned work."""
    if not agent or not item or not view.get("requester"):
        raise DecisionError("delegation requires a requester and work item")
    if agent in (view.get("requester"), item.get("assignee")):
        raise DecisionError("delegation refuses the requester's or executor's own decision")


#: #11513 : the pilot's trace marking one free decision delegable (§10),
#: append-only in `ameesh_events`, read back when the delegate signs
DELEGABLE_EVENT = "decision.delegable"
#: request fields that keep a decision with the owner whatever its category
_OWNER_FIELDS = ("key_provenance", "repair_plan", "external", "supersedes",
                 "historical_followup_of")
#: structured owner declarations a question may carry (`programme/1`,
#: `review-exception/1`, `provenance-exit/1`, `prod-go/1`, `prod-op/1`): their
#: readers grant authority on the signed answer wherever the marker appears, so
#: any version, anywhere, keeps the decision with the owner (#11513 B)
_OWNER_DECLARATIONS = ("programme/", "review-exception/", "provenance-exit/",
                       "prod-go/", "prod-op/")
#: and any other `name/N` declaration line: doubt keeps it with the owner
_DECLARATION_LINE_RE = re.compile(r"(?m)^\s*[A-Za-z][A-Za-z0-9_-]*/\d+\b")
#: #11513 B (options) : owner scopes also ride on options — a key
#: (`confirm-spend-N`, `publish`, `go`), a label scope (`stable-channel:`,
#: `release-major:`, `roadmap-verify:`, `roadmap-date:`) or an extra field
#: (`approved_sha256`). A free delegable decision is therefore an allowlist:
#: single-letter keys, `{key, label}` only, and no `name-name:` scope marker in
#: a label or the question
_FREE_OPTION_KEY_RE = re.compile(r"[a-z]\Z")
_SCOPE_MARKER_RE = re.compile(r"(?<![\w/-])[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+:\S")


def _free_options(view: dict) -> bool:
    """The options of a free decision: plain choices, no scope (#11513)."""
    options = view.get("options") or ()
    return bool(options) and all(
        isinstance(o, dict) and set(o) == {"key", "label"}
        and _FREE_OPTION_KEY_RE.match(str(o.get("key") or ""))
        and not _SCOPE_MARKER_RE.search(str(o.get("label") or ""))
        for o in options)


def delegable_digest(view: dict) -> str:
    """What the pilot marks: the request as asked. Any change voids the mark."""
    document = {"decision": int(view["id"]), "requester": view.get("requester"),
                "project": view.get("project"), "lot": view.get("lot"),
                "question": view.get("question"), "options": view.get("options") or [],
                "recommend": view.get("recommend"),
                "created": int(float(view.get("created_ts") or 0))}
    return hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def check_free_delegable(cfg, db, view: dict, item: dict | None) -> None:
    """#11513 : a free decision a delegate may sign — pending, on a lot of its
    project, with a recommended option, outside the owner's domains (category,
    production, migration, key, repair, replacement, structured declarations
    such as programme/1, option scopes: only plain single-letter options),
    on a lot that
    review-class does not class sensitive or release. Read at the mark and
    again at the signature: the lot's class may change in between."""
    from . import lot_class, migration_signature, prod_go
    if view.get("state") != "pending":
        raise DecisionError("delegation covers a pending decision only")
    if not view.get("lot") or not item:
        raise DecisionError("delegation requires a decision on a work item")
    if view.get("project") != item.get("app"):
        raise DecisionError("delegation refuses unrelated decision authority")
    keys = [str(o.get("key")) for o in view.get("options") or ()]
    if not view.get("recommend") or view.get("recommend") not in keys:
        raise DecisionError("delegation requires a recommended option")
    question = view.get("question") or ""
    if (view.get("category") not in (None, "courante")
            or any(view.get(k) for k in _OWNER_FIELDS)
            or any(marker in question for marker in _OWNER_DECLARATIONS)
            or _DECLARATION_LINE_RE.search(question)
            or _SCOPE_MARKER_RE.search(question) or not _free_options(view)
            or migration_signature.cited(question)
            or prod_go.parse(question, view.get("options") or ()) or prod_go.parse_op(question)):
        raise DecisionError("delegation refuses unrelated decision authority "
                            "(an owner-reserved domain)")
    reading = lot_class.of_lot(db, int(item["id"]), cfg=cfg, item=item)
    if reading.get("doubt") or reading.get("class") not in (lot_class.LIGHT, lot_class.NORMAL):
        raise DecisionError("delegation refuses lot #%s classed %s by review-class%s"
                            % (item["id"], reading.get("class") or "?",
                               " (doubt: %s)" % reading.get("why") if reading.get("doubt") else ""))


def require_canonical_pilot(cfg, db, name: str, project: str) -> None:
    """#11513 : `name` is the project's declared pilot (orchestrator role of
    its canon, never the history of assigned lots), under its canonical name
    and member of the decision's project. Read at the mark and again at the
    signature (#272788): a mark does not survive a change of pilot."""
    from . import assignments, projects
    try:
        # Canonical role only: the alert override (`AMEESH_ALERT_ORCHESTRATORS`)
        # never makes an agent the project's pilot, and a withdrawn canonical
        # role is not kept alive by it (#11513).
        declared = bool(name) and assignments.is_orchestrator(
            cfg, db, name, history=False, strict=True, declared=())
        row = registry.get(db, name) or {}
    except Exception as exc:  # noqa: BLE001 - an unreadable authority refuses
        raise DecisionError("pilot authority unreadable: %s"
                            % " ".join(str(exc).split())[:160]) from exc
    if (not declared or row.get("name") != name or not project
            or project not in projects.agent_projects(row)):
        raise DecisionError("only the canonical pilot of project %s marks a decision "
                            "delegable" % (project or "?"))


def delegable_mark(db, view: dict) -> dict | None:
    """The pilot's latest mark on this exact request, or None."""
    digest = delegable_digest(view)
    rows = storage.of(db).events.recent_type(DELEGABLE_EVENT, None, 20,
                                             object="decision:%d" % int(view["id"]))
    for row in rows:
        data = row.get("data")
        data = json.loads(data) if isinstance(data, str) else (data or {})
        if data.get("digest") == digest:
            return dict(data, event=row.get("id"))
    return None


def mark_delegable(cfg: Config, db, decision_id: int, *, note: str | None = None) -> dict:
    """#11513 : the project's pilot marks one free decision delegable (§10).

    The session is bound to a live runner lease, is the canonical pilot of
    the decision's project, is neither the requester nor the delegated
    signer, and an elected pilot is fenced by its lease epoch. The mark is an
    append-only event bound to the request's digest, noted on the lot; it is
    no answer: the delegate still signs, under the same checks again.
    """
    from . import pilot_gesture
    if storage.is_remote(db):
        raise DecisionError("delegation requires a direct transactional session")
    binding = identity.resolve_binding(cfg, db)
    if not binding.bound_to_lease or not binding.runner_id or not binding.name:
        raise DecisionError("marking a decision delegable requires a live runner lease (%s)"
                            % (binding.reason or binding.describe()))
    view = get(db, decision_id)
    if view is None:
        raise DecisionError("decision #%s not found (ameesh decisions)" % decision_id)
    project = str(view.get("project") or "")
    require_canonical_pilot(cfg, db, binding.name, project)
    role, delegation = delegated_signer_policy(cfg)
    if binding.name in (view.get("requester"), role):
        raise DecisionError("the requester or the delegated signer cannot mark their "
                            "own delegation")
    item = work.get(db, view["lot"]) if view.get("lot") else None
    check_free_delegable(cfg, db, view, item)
    try:
        fence = pilot_gesture.gate(cfg, db, "decision", "delegable #%d" % view["id"],
                                   project=project)
    except pilot_gesture.GestureRefused as exc:
        raise DecisionError(str(exc)) from exc
    data = {"agent": binding.name, "decision": int(view["id"]), "lot": view["lot"],
            "digest": delegable_digest(view), "runner": binding.runner_id,
            "epoch": binding.epoch, "signer": role, "delegation": delegation,
            "note": (note or "").strip()[:500] or None}
    with db.transaction() as tx:
        if fence is not None:
            fence.hold(tx)
        event = storage.of(tx).events.record(DELEGABLE_EVENT, "decision:%d" % view["id"],
                                             project, data)
        work.note(tx, int(view["lot"]),
                  "decision #%d marked delegable to %s (§10, #%s) by pilot %s at epoch %s"
                  "%s" % (view["id"], role, delegation, binding.name, binding.epoch,
                          ": %s" % data["note"] if data["note"] else ""),
                  actor=binding.name)
    return dict(data, event=event)


def check_free_delegation(cfg, db, view: dict, signer: dict, text: str,
                          key_path: str | None, *, item=None, option=None,
                          mark: dict) -> None:
    """#11513 : the delegate signs a marked free decision: the recommended
    option only, with the owner key, the mark's signer, neither the requester
    nor the delegate as its author, who is still the project's canonical
    pilot."""
    agent = signer.get("agent")
    mention = "%s — saisi par le %s, délégation §10, #%s" % (option, agent, signer.get("decision"))
    if not key_path or not option or option != view.get("recommend") or text != mention:
        raise DecisionError("delegation signs the recommended option with the owner key")
    if (mark.get("signer") != agent or mark.get("delegation") != signer.get("decision")
            or mark.get("agent") in (None, "", agent, view.get("requester"))):
        raise DecisionError("delegation mark does not cover this signer")
    require_canonical_pilot(cfg, db, mark["agent"], str(view.get("project") or ""))
    check_free_delegable(cfg, db, view, item)


def batch_avatar(cfg: Config, db) -> tuple[str, str]:
    """#10681 : (humain, avatar) pour `decide batch`. Mêmes gardes de session
    que `avatar_answerer` : une session d'agent liée, dont l'agent est
    déclaré avatar d'un humain (section `avatar` de sa fiche) ; une session
    humaine ou un autre agent est refusé."""
    if agent_session_reason(cfg, db) is None:
        raise DecisionError("decide batch is for the human's avatar: answer your own "
                            "decisions with `ameesh decide <id> <option>`")
    name = session_agent(cfg, db)
    human = avatar_human(cfg, name) if name else None
    if not name or not human:
        raise DecisionError("refused: agent %s is not declared as a human's avatar "
                            "(section `avatar` of its card); only an avatar executes a "
                            "batch of explicit choices" % (name or "?"))
    return human, name


def reclassify_key_provenance(cfg: Config, db, decision_id: int, *, actor: str) -> dict:
    """#7631 : un humain ou un avatar déclaré reclasse une demande en attente
    « clé owner / provenance » ; jamais l'inverse (seul le demandeur, à la
    demande, pose l'autre classe)."""
    view = get(db, decision_id)
    if view is None:
        raise DecisionError("decision #%s not found" % decision_id)
    if view["state"] != "pending":
        raise DecisionError(_closed_reason(view))
    row = storage.of(db).decisions.mark_key_provenance(int(decision_id))
    if row is None:
        raise DecisionError(_closed_reason(get(db, decision_id) or view))
    if str(view.get("lot") or "").isdigit():
        work.note(db, int(view["lot"]), "decision #%d reclassified by %s: owner key or "
                  "provenance (only the human's go in the journal covers its signature)"
                  % (int(decision_id), actor), actor=actor)
    return view_of(row)


def _approver_of(human: str, approver: str | None) -> str:
    name = (approver or human.split(":", 1)[-1]).strip()
    if not NAME_RE.match(name):
        raise DecisionError("owner key: give its name in the registry (--as NAME)")
    return name


def signature_hint(view: dict, text: str, option: str | None, human: str) -> str:
    digest = answer_digest(view, text, option, human)
    answer = text if " " not in text else '"%s"' % text.replace('"', '\\"')
    return ("decision #%d: SIGNED answer required (production or irreversible action). "
            "Sign it yourself, in your terminal:\n"
            "  ameesh decide %d %s --key <owner private key> [--as <key name>]\n"
            "or first sign its digest, then answer with --signed:\n"
            "  ameesh approve --key <key> --as <key name> --action %s --kind %s --hash %s\n"
            "  ameesh decide %d %s --signed"
            % (view["id"], view["id"], answer, APPROVAL_ACTION, APPROVAL_KIND, digest,
               view["id"], answer))


def _decision_grant_action(db, view: dict, human: str, signer: dict,
                           digest: str) -> dict:
    """#7684 : la description de l'action de porte d'une signature de décision.

    La signature passe par le connecteur `journal`, opération
    `decision-sign` (jamais `decision-sign-key`) ; la classe vient du canon
    du projet, comme pour toute action de module. La cible est l'humain
    destinataire, le bénéficiaire l'avatar qui signe : un grant d'un autre
    bénéficiaire ou d'une autre cible n'est pas couvert (#7629). La `class`
    et le `canon` de l'action sont relus par la porte ; la réservation est
    liée à l'action, dans la transaction de la signature (`_sign`).
    """
    from . import actions as actions_mod, connectors, module_actions
    operation = decision_operation(view)
    if operation == OP_DECISION_SIGN_KEY:
        raise DecisionError("a decision on the owner key or a provenance attestation "
                            "is never covered by a standing approval")
    agent = str((signer or {}).get("agent") or "")
    if not agent:
        raise DecisionError("accord grant: the avatar's agent is required")
    project = str(view.get("project") or "")
    if not project:
        raise DecisionError("accord grant refused: decision #%d has no project, so no "
                            "canon declares the journal classes" % int(view["id"]))
    try:
        connector = connectors.get("journal")
        action_class = module_actions.policy_class(db, connector, project, operation)
    except (connectors.ConnectorError, actions_mod.ActionError) as exc:
        raise DecisionError("accord grant refused: the journal connector's %s class is "
                            "not declared by the canon for project %s (%s)"
                            % (operation, project, exc)) from exc
    lot = view.get("lot")
    return {
        "project": project, "operation": operation, "class": action_class,
        "proposed_by": "agent:%s" % agent,
        "target": view.get("owner") or human,
        "work_item": int(lot) if str(lot if lot is not None else "").isdigit() else None,
        "args": {"decision": int(view["id"]), "answer": digest},
    }


def _abandon_decision_grant(db, standing: dict | None, reason: str) -> None:
    """Rend le plafond d'une réservation dont la signature n'a pas eu lieu.

    Un échec CERTAIN seulement (la signature est refusée ou la décision a
    été close ailleurs) ; une erreur de libération ne masque pas l'erreur
    d'origine. L'action de porte qui a porté la réservation est annulée hors
    transaction (exécuteur médié), où elle serait restée approuvée ; en
    transaction, l'annulation est le retour arrière lui-même.
    """
    if not standing:
        return
    from . import actions as actions_mod, receipts
    if standing.get("reservation") is not None:
        try:
            receipts.standing_release(db, int(standing["reservation"]), outcome="failed",
                                      reason=reason)
        except Exception:  # noqa: BLE001 - l'erreur d'origine reste la bonne
            pass
    if storage.is_remote(db) and standing.get("key"):
        try:
            actions_mod.cancel(db, str(standing["key"]), by="", note=reason)
        except Exception:  # noqa: BLE001 - l'erreur d'origine reste la bonne
            pass


def _sign(db, view: dict, text: str, option: str | None, human: str, *,
          key_path: str | None, approver: str | None, signer: dict | None = None,
          standing: bool = False) -> dict:
    """La preuve d'une réponse signée : approbation `mesh_approvals` (clé de
    rôle `owner`) sur l'empreinte de la réponse, CONSOMMÉE par la décision.
    #7631 : `meta.signed_by` (owner | avatar | delegated) et les métadonnées associées disent qui a
    tenu la clé et sur quel accord. #7684 : avec `standing`, la signature
    passe d'abord la porte (`journal decision-sign`, action liée à la
    décision et à l'empreinte de la réponse) et y réserve le grant ; la
    réservation et la signature sont dans la même transaction, et un échec
    certain la libère."""
    from . import authority, connectors, receipts, signing
    digest = answer_digest(view, text, option, human, signer)
    signer = signer or {"by": SIGNED_BY_OWNER}
    reservation = None
    if standing:
        if signer.get("by") != SIGNED_BY_AVATAR or "grant" not in (
                signer.get("accord") or {}):
            raise DecisionError("accord grant: only the avatar's signature can reserve "
                                "a standing approval")
        if not key_path:
            raise DecisionError("accord grant: the avatar signs with the owner key")
        description = _decision_grant_action(db, view, human, signer, digest)
        cited = int(signer["accord"]["grant"])
        from . import actions as actions_mod
        proposal = None
        try:
            proposal = actions_mod.propose(
                db, connectors.get("journal"), project=description["project"],
                operation=description["operation"], target=description["target"],
                args=description["args"], proposed_by=description["proposed_by"],
                action_class=description["class"],
                work_item=description["work_item"])
            # #7684 (B, relecture) : le grant CITE couvre l'action et le
            # finance ; aucun autre grant ne peut s'y substituer.
            actions_mod.approve(db, proposal["action_id"], standing=True,
                                by=description["proposed_by"].split(":", 1)[-1],
                                grant_id=cited)
            reserved = receipts.standing_cover(db, proposal, only_grant=cited)
        except (actions_mod.ActionError, receipts.ReceiptError) as exc:
            _abandon_decision_grant(
                db, {"key": proposal["action_id"]} if proposal else None,
                "decision signature refused: %s" % exc)
            raise DecisionError("accord grant refused: %s" % exc) from exc
        if reserved is None:
            _abandon_decision_grant(db, {"key": proposal["action_id"]},
                                    "decision signature: no covering grant")
            raise DecisionError(
                "accord grant refused: no active standing approval covers decision #%d "
                "for %s on %s (grant %s) — exhausted, revoked, expired, or for another "
                "beneficiary or target"
                % (int(view["id"]), description["operation"],
                   description["target"] or "?", signer["accord"]["grant"]))
        reservation = {"grant": int(reserved["standing_id"]),
                       "reservation": int(reserved["reservation_id"]),
                       "key": proposal["action_id"]}
    from . import prod_go
    production = (prod_go.parse(view.get("question"), view.get("options") or ())
                  or prod_go.parse_op(view.get("question")))
    ttl = max(SIGN_TTL_S, production["until"] - time.time() + 1) if production else SIGN_TTL_S
    meta = dict({"decision": int(view["id"]), "by": human,
                 "signed_by": signer["by"],
                 "operation": decision_operation(view)},
                **({"agent": signer["agent"], "accord": signer["accord"]}
                   if signer["by"] == SIGNED_BY_AVATAR else {}),
                **({"agent": signer["agent"], "delegation": signer["delegation"],
                    "delegation_decision": signer["decision"]}
                   if signer["by"] == SIGNED_BY_DELEGATED else {}),
                **({"standing": reservation} if reservation else {}))
    if key_path:
        try:
            seed = signing.read_private(os.path.expanduser(key_path))
        except (OSError, ValueError) as exc:
            _abandon_decision_grant(db, reservation, "unreadable private key")
            raise DecisionError("unreadable private key: %s" % exc) from exc
        try:
            authority.create_approval(
                db, seed, approver=_approver_of(human, approver), action=APPROVAL_ACTION,
                artifact_kind=APPROVAL_KIND, artifact_hash=digest, ttl=ttl, meta=meta)
        except authority.AuthorityError as exc:
            _abandon_decision_grant(db, reservation, "signature rejected")
            raise DecisionError("signature rejected: %s" % exc) from exc
    row, verdict = authority.find_approval(db, APPROVAL_ACTION, digest,
                                           consume_by="decision:%d" % int(view["id"]))
    if row is None or not verdict.ok:
        legacy = legacy_answer_digest(view, text, option, human, signer)
        legacy_row, legacy_verdict = ((None, None) if legacy == digest else
                                      authority.find_approval(db, APPROVAL_ACTION, legacy))
        _abandon_decision_grant(db, reservation, "signed answer rejected")
        if legacy_row is not None and legacy_verdict is not None and legacy_verdict.ok:
            raise DecisionError("%s\n%s" % (
                _signed_answer_refusal(view, legacy=True),
                signature_hint(view, text, option, human)))
        raise DecisionError("signed answer rejected: %s\n%s" % (
            verdict.reason, signature_hint(view, text, option, human)))
    if production:
        signed = json.loads(row["signed_payload"].split("|", 2)[2])
        if type(signed.get("expires")) is not int or production["until"] * 1e6 > signed["expires"]:
            _abandon_decision_grant(db, reservation, "production expiry refused")
            raise DecisionError("production until exceeds signed approval expiry")
    return {"approval_id": int(row["id"]), "approver": row.get("approver"),
            "signature_key": row.get("signature_key"), "digest": digest,
            "signed_by": signer["by"],
            **({"standing": reservation} if reservation else {})}


def requested_by(view: dict) -> str:
    """#11667 : le demandeur tel que le reçu de décision le signe — le nom de
    la vue préfixé `agent:` s'il est nu (contrat N2↔A3, mesh-design)."""
    requester = str(view.get("requester") or "")
    return requester if ":" in requester else "agent:" + requester


def receipt_binding(view: dict, text: str, option: str | None, human: str) -> dict:
    """#11667 : ce qu'un reçu de décision doit signer, recalculé depuis la vue
    COURANTE (`receipts.DECISION_BINDING_FIELDS`) : le numéro, l'empreinte de
    la réponse (numéro, demandeur, lot, texte exact de la question, toutes les
    options, le choix, la réponse libre, l'humain), l'option et le demandeur."""
    return {"decision_id": int(view["id"]),
            "digest": "sha256:" + answer_digest(view, text, option, human),
            "option": option, "requested_by": requested_by(view)}


def device_refusal(view: dict) -> str | None:
    """#11667 : raison pour laquelle cette décision ne se signe pas avec la clé
    d'appareil (elle se signe sur le PC, `ameesh decide <id> … --key`), sinon
    None."""
    from . import decision_device, prod_go
    ident = int(view["id"])
    # la voie qui reste (note mesh-design 11:22, point d)
    remedy = ("answer it with the owner key on the PC: ameesh decide %d <option> --key "
              "<owner key>" % ident)
    if decision_operation(view) == OP_DECISION_SIGN_KEY:
        return ("decision #%d concerns the owner key or a provenance attestation "
                "(decision-sign-key): %s" % (ident, remedy))
    try:
        enrollment = decision_device.parse_declaration(view.get("question"))
    except decision_device.DeviceError:
        enrollment = True
    if enrollment is not None:
        return "decision #%d enrolls a device key: %s" % (ident, remedy)
    try:
        production = (prod_go.parse(view.get("question"), view.get("options") or ())
                      or prod_go.parse_op(view.get("question")))
    except prod_go.ProdGoError:
        # revue mty-amh-docs-01 : une déclaration prod-go/prod-op malformée
        # est une décision de production au doute, jamais une exception
        production = True
    if production:
        return ("decision #%d is a production go (prod-go/1, prod-op/1): %s"
                % (ident, remedy))
    if view.get("supersedes") is not None:
        return ("decision #%d replaces decision #%s (a live owner approval is required): "
                "%s" % (ident, view["supersedes"], remedy))
    return None


def _device_gate(db, view: dict) -> None:
    """#11667 : DeviceAnswerRefused si la décision `view` ne peut plus être
    répondue depuis l'appareil : close, échue, remplacée, ou réservée au PC.
    Appelée avant la transaction, puis sous verrou sur la vue relue."""
    if view["state"] != "pending":
        raise DeviceAnswerRefused("closed", "device-signed answer refused: %s"
                                  % _closed_reason(view))
    if view.get("overdue"):
        raise DeviceAnswerRefused("overdue", "device-signed answer refused: decision "
                                  "#%d is past due" % view["id"])
    try:
        require_current(db, view)
    except DecisionError as exc:
        raise DeviceAnswerRefused("superseded", "device-signed answer refused: %s"
                                  % exc) from exc
    refusal = device_refusal(view)
    if refusal:
        # note mesh-design #275527 : une décision de remplacement rend
        # `superseded`, les autres décisions réservées au PC `operation`
        code = "superseded" if view.get("supersedes") is not None else "operation"
        raise DeviceAnswerRefused(code, "device-signed answer refused: %s" % refusal)


def _sign_receipt(db, view: dict, text: str, option: str | None, human: str,
                  receipt, *, now: float) -> dict:
    """#11667 : la preuve d'une réponse signée par la clé d'appareil — le reçu
    vérifié contre la vue courante et CONSOMMÉ par la décision
    (`decision:<id>`, nonce unique), dans la transaction de la clôture."""
    from . import receipts
    binding = receipt_binding(view, text, option, human)
    policy = receipts.Policy(allow_facades=frozenset({receipts.DECISION_FACADE}),
                             max_ttl=receipts.DECISION_MAX_TTL)
    verdict = receipts.verify_receipt(
        db, receipt, policy, kind="decision", expect_decision="approve",
        expected_decision=binding, expected_operation=decision_operation(view),
        consume_by="decision:%d" % int(view["id"]), now=now)
    if not verdict.ok:
        raise DeviceAnswerRefused(verdict.code, "device-signed answer refused (%s): %s"
                                  % (verdict.code, verdict.reason))
    if verdict.approver != human:
        raise DeviceAnswerRefused(receipts.DECISION_MISMATCH,
                                  "device-signed answer refused: signed by %s, not %s"
                                  % (verdict.approver, human))
    row, _code, reason = receipts.active_authenticator(
        db, verdict.approver, verdict.facade, verdict.credential_id)
    if row is None:
        raise DeviceAnswerRefused(receipts.REVOKED, "device-signed answer refused: %s"
                                  % reason)
    return {"digest": binding["digest"].split(":", 1)[1], "signed_by": SIGNED_BY_DEVICE,
            "receipt": receipts.parse_receipt(receipt).document,
            "authenticator_id": int(verdict.authenticator_id),
            "credential_id": verdict.credential_id,
            "fingerprint": "sha256:" + str(row.get("key_fingerprint") or "")}


def _verify_device_proof(db, view: dict, answer: dict, proof: dict, digest: str,
                         live: bool) -> tuple[bool, str]:
    """#11667 : revérifie une réponse signée par la clé d'appareil."""
    from . import receipts
    if live:
        return False, ("a device-signed answer carries no live owner approval (owner key "
                       "of the PC required here)")
    by = answer.get("by") or ""
    receipt = proof.get("receipt")
    if not isinstance(receipt, dict) or (receipt.get("request") or {}).get("approver") != by:
        return False, "the device receipt is not the answerer's"
    binding = {"decision_id": int(view["id"]), "digest": "sha256:" + digest,
               "option": answer.get("option"), "requested_by": requested_by(view)}
    ok, why, row = receipts.recheck_decision_receipt(
        db, receipt, expected_decision=binding, consumed_by="decision:%d" % int(view["id"]))
    if not ok:
        return False, "device signature: %s" % why
    fingerprint = "sha256:" + str((row or {}).get("key_fingerprint") or "")
    if proof.get("fingerprint") != fingerprint or int(
            proof.get("authenticator_id") or 0) != int(row["id"]):
        return False, "device key changed since the signature"
    return True, "signed on the device of %s, key %s (%s)" % (
        by, fingerprint[:23] + "…", receipt.get("credential_id"))


class DeviceAnswerRefused(DecisionError):
    """#11667 : une réponse signée par l'appareil est refusée ; `code` est le
    code court rendu au transport (`receipts` ou `closed`, `superseded`…)."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def verify_proof(db, view: dict, *, live: bool = False, public_only: bool = False) -> tuple[bool, str]:
    """Revérifie la preuve d'une réponse signée : approbation consommée par
    CETTE décision, empreinte recalculée, clé `owner` toujours valide,
    signature Ed25519."""
    from . import authority, signing
    answer = view.get("answer") or {}
    proof = answer.get("proof") or {}
    if not proof:
        return False, "unsigned answer"
    digest = answer_digest(view, answer.get("text") or "", answer.get("option"),
                           answer.get("by") or "", answer.get("signer"))
    if digest != proof.get("digest"):
        return False, "the digest no longer matches the recorded answer"
    if proof.get("signed_by") == SIGNED_BY_DEVICE:
        return _verify_device_proof(db, view, answer, proof, digest, live)
    rows = storage.of(db).approvals.recent(
        action=APPROVAL_ACTION, artifact_hash=digest, limit=20, proof_only=public_only)
    row = next((r for r in rows if int(r["id"]) == int(proof.get("approval_id") or 0)), None)
    if row is None:
        return False, "approval #%s not found" % proof.get("approval_id")
    if row.get("consumed_by") != "decision:%d" % int(view["id"]):
        return False, "approval #%s not consumed by this decision" % row["id"]
    info = authority.key_info(db, row.get("approver") or "") or {}
    if (info.get("key_role") or "") != "owner" or not info.get("public_key"):
        return False, "the key of %s is not (or no longer) an owner key" % row.get(
            "approver")
    if info.get("key_revoked_ts"):
        return False, "key of %s revoked since" % row.get("approver")
    if info.get("public_key_fingerprint") != row.get("signature_key"):
        return False, "key of %s changed since the signature" % row.get("approver")
    try:
        parts = str(row.get("signed_payload") or "").split("|", 2)
        signed = json.loads(parts[2]) if len(parts) == 3 else {}
        ok = (signed.get("artifact_hash") == digest and signed.get("action") == APPROVAL_ACTION
              and signing.verify(authority.unb64(info["public_key"]),
                                 str(row["signed_payload"]).encode("utf-8"),
                                 authority.unb64(row.get("signature") or "")))
    except (ValueError, authority.AuthorityError):
        ok = False
    if not ok:
        return False, "invalid Ed25519 signature"
    # #7684 (B, relecture cx2) : le grant cité est DANS la réponse signée
    # (`answer.signer.accord`, couvert par l'empreinte) ; `proof.standing` ne
    # l'est pas. Retirer ce champ laissait donc passer la preuve sans
    # contrôler le grant ni la réservation vivante. Si l'accord signé cite un
    # grant, la preuve doit porter la réservation de CE grant ; inversement,
    # une réservation sans grant cité est incohérente.
    answer_signer = answer.get("signer")
    signed_cited = 0
    if (isinstance(answer_signer, dict)
            and answer_signer.get("by") == SIGNED_BY_AVATAR):
        signed_accord = answer_signer.get("accord")
        if isinstance(signed_accord, dict) and "grant" in signed_accord:
            try:
                signed_cited = int(signed_accord["grant"])
            except (TypeError, ValueError):
                return False, "unreadable grant in the signed answer's accord"
            if signed_cited <= 0:
                return False, "unreadable grant in the signed answer's accord"
    standing = proof.get("standing")
    if signed_cited and not isinstance(standing, dict):
        return False, ("the signed answer cites grant #%d but the proof carries no "
                       "standing reservation" % signed_cited)
    if not signed_cited and standing is not None:
        return False, ("a standing reservation without a grant cited in the signed "
                       "answer")
    # #7684 : une signature sous grant porte la réservation qui l'a financée ;
    # l'action de porte doit décrire CETTE décision et CETTE réponse, le grant
    # de la preuve doit être celui de l'accord signé, et la réservation vivante
    # doit être exactement celle de la preuve.
    if standing is not None:
        try:
            grant = int(standing["grant"])
            reservation = int(standing["reservation"])
            key = str(standing["key"])
        except (KeyError, TypeError, ValueError):
            return False, "unreadable standing reservation"
        if grant != signed_cited:
            return False, ("the standing grant is not the grant cited in the signed "
                           "answer")
        action = storage.of(db).actions.get(key, with_receipts=False)
        if action is None:
            return False, "standing action not found"
        args = action.get("args") or {}
        try:
            action_decision = int(args.get("decision") or 0)
        except (TypeError, ValueError):
            return False, "the standing reservation is not tied to this answer"
        if (action.get("operation") != OP_DECISION_SIGN
                or action_decision != int(view["id"])
                or args.get("answer") != digest):
            return False, "the standing reservation is not tied to this answer"
        if int(action.get("auth_grant_id") or 0) != grant:
            return False, "the standing reservation is not on the cited grant"
        approval = storage.of(db).approvals.get(int(row["id"]))
        meta = (approval or {}).get("meta") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        accord = meta.get("accord") if isinstance(meta, dict) else None
        try:
            cited = int((accord or {}).get("grant") or 0)
        except (TypeError, ValueError):
            cited = 0
        if cited != grant:
            return False, "the standing grant is not the cited accord"
        live_rows = storage.of(db).grants.live_reservations(key)
        if not any(int(r["id"]) == reservation and int(r["grant_id"]) == grant
                   for r in live_rows):
            return False, ("standing reservation #%d on grant #%d not found"
                           % (reservation, grant))
    if live:
        # A replacement takes effect now, so a historical valid signature is
        # insufficient: require its exact, still-live approval and nonce.
        try:
            nonce = storage.of(db).nonces.state(row["approver"], row["nonce"])
            fields = ("approver", "action", "artifact_kind", "artifact_hash", "decision", "nonce")
            ok = (parts[:2] == [authority.DOMAIN, "approval"]
                  and all(signed.get(k) == row.get(k) for k in fields)
                  and signed.get("decision") == "approved"
                  and signed.get("artifact_kind") == APPROVAL_KIND
                  and type(signed.get("expires")) is int and type(signed.get("ts")) is int
                  and signed["expires"] > time.time() * 1_000_000
                  and signed["ts"] <= (time.time() + 120) * 1_000_000
                  and signed["expires"] > signed["ts"]
                  and int(round(float(row["expires_ts"]) * 1_000_000)) == signed["expires"]
                  and int(round(float(row["created_ts"]) * 1_000_000)) == signed["ts"]
                  and nonce and nonce.get("consumed_by") == "decision:%d" % view["id"])
        except (KeyError, TypeError, ValueError, OverflowError):
            ok = False
        if not ok:
            return False, "supersession requires a live approved signature and consumed nonce"
    return True, "signed with the owner key %s (%s…), approval #%s" % (
        row.get("approver"), str(row.get("signature_key") or "")[:12], row["id"])


#: #11290 : taille d'un balayage serveur des réponses signées récentes.
PROOF_SWEEP_LIMIT = 200


def _proof_sweep_recipients(cfg, db, view: dict, item: dict | None) -> list[str]:
    """#11290 : le demandeur puis le bureau (avatar déclaré, sinon route
    configurée de l'humain visé). Aucun nom n'est deviné hors de ces sources."""
    from . import avatars
    names: list[str] = []

    def add(name) -> None:
        name = str(name or "").strip()
        if name and name != work.SYSTEM_SENDER and name not in names:
            names.append(name)

    add(view.get("requester"))
    owner = view.get("owner")
    if not owner:
        try:
            from .notify import parse_config
            owner = parse_config(cfg.notify).default_human
        except Exception:  # noqa: BLE001 - sans route humaine, pas de bureau
            owner = None
    if owner:
        try:
            rows = storage.of(db).operations.listing()
        except Exception:  # noqa: BLE001 - registre illisible : pas de route
            rows = []
        try:
            avatar = avatars.name_for(cfg, owner, rows)
        except Exception:  # noqa: BLE001
            avatar = None
        if avatar:
            add(avatar)
        else:
            try:
                for name in avatars.configured_desks(
                        cfg, owner, rows, view.get("project")):
                    add(name)
            except Exception:  # noqa: BLE001
                pass
    return names


def _proof_sweep_body(view: dict, reason: str, recipients: list[str],
                      answer: dict) -> str:
    client_version = answer.get("client_version")
    lines = [
        "Decision #%d — signed answer rejected by the server proof sweep (#11290): "
        "the proof is invalid, so the decision was reopened and is pending again."
        % int(view["id"]),
        "Work item #%s \"%s\"." % (view.get("lot"), view.get("lot_title") or ""),
        "Server verification: %s." % reason,
        ("Recorded client marker: %s." % client_version if client_version else
         "No client version marker was recorded by the old client."),
        "The answer must be signed by a client version >= %s (#10946); older clients "
        "omit request.checksum_fields and their digest is refused. The invalid answer "
        "was NOT accepted." % SIGNED_CHECKSUM_MIN_VERSION,
        "Question: \"%s\"" % fil.excerpt(view.get("question") or "", 300),
        "Alert recipients: %s." % (", ".join(recipients) or "(none)"),
        "Verifiable: `ameesh decide show %d`." % int(view["id"]),
    ]
    return "\n".join(lines)


def sweep_signed_answers(cfg: Config, db, *, now: float | None = None) -> list[dict]:
    """#11290 : balayage serveur des réponses signées fermées depuis la
    migration. Une preuve invalide (client antérieur à #10946, écriture
    directe) est rouverte EN ATTENTE sous verrou de ligne, le lot est remis
    en attente, et le demandeur + le bureau sont alertés par courrier système.
    Les preuves valides sont retenues dans `decision_proof_checks` pour ne pas
    être revérifiées ; l'historique antérieur à la migration n'est jamais
    rouvert. Le balayage est sérialisé par un verrou consultatif."""
    if storage.is_remote(db):
        return []
    now = time.time() if now is None else float(now)
    from . import mail
    reopened: list[dict] = []
    after: list = []
    try:
        with db.transaction() as tx:
            store = storage.of(tx).decisions
            store.proof_sweep_lock()
            candidates = store.proof_sweep_candidates(limit=PROOF_SWEEP_LIMIT)
            for row in candidates:
                view = view_of(row, now)
                answer = view.get("answer") or {}
                proof = answer.get("proof") if isinstance(answer.get("proof"), dict) else {}
                digest = str(proof.get("digest") or "")
                ok, reason = verify_proof(tx, view)
                if ok:
                    store.proof_sweep_record(int(view["id"]), digest)
                    continue
                reopened_row = store.proof_reopen(
                    int(view["id"]), expected_digest=digest,
                    marker={"at": round(now, 3), "reason": reason,
                            "digest": digest})
                if reopened_row is None:
                    continue
                invalidated_replies = store.proof_invalidate_replies(
                    int(view["id"]),
                    marker={"at": round(now, 3), "reason": reason,
                            "digest": digest})
                reopened_view = view_of(reopened_row, now)
                item = None
                lot = reopened_view.get("lot")
                if str(lot if lot is not None else "").isdigit():
                    item = work.get(tx, int(lot))
                note = ("decision #%d: signed answer with an invalid proof reopened "
                        "pending (proof sweep: %s); minimum client version >= %s (#10946)"
                        % (int(reopened_view["id"]), reason, SIGNED_CHECKSUM_MIN_VERSION))
                if item is not None:
                    _hold_lot(tx, item, actor=work.SYSTEM_SENDER, note=note)
                recipients = _proof_sweep_recipients(cfg, tx, reopened_view, item)
                body = _proof_sweep_body(reopened_view, reason, recipients, answer)
                payload = {
                    "human": False, "urgent": True,
                    "decision_proof_reopened": {
                        "decision": int(reopened_view["id"]),
                        "lot": reopened_view.get("lot"),
                        "reason": reason,
                        "digest": digest,
                        "client_version": answer.get("client_version"),
                    },
                }
                sent, warnings = [], []
                for recipient in recipients:
                    try:
                        message_id = mail.send(
                            tx, work.SYSTEM_SENDER, recipient, body, host=cfg.host,
                            kind="event",
                            work_item_id=(str(reopened_view["lot"])
                                          if reopened_view.get("lot") is not None else None),
                            payload=payload,
                            thread_meta={"decision": reopened_view["id"],
                                         "channel": "proof_sweep"},
                            idempotency_key="decision:%d:proof-sweep:%s:%d" % (
                                int(reopened_view["id"]), digest[:16] or "none",
                                int(now * 1000)),
                            after_commit=after)
                        sent.append({"recipient": recipient, "message_id": int(message_id)})
                    except (fil.UnreadableBody, storage.MailboxRefused) as exc:
                        warnings.append("%s: %s" % (recipient, exc))
                    except Exception as exc:  # noqa: BLE001 - la réouverture est gardée
                        if isinstance(exc, db_mod.DbError):
                            raise
                        warnings.append("%s: %s" % (recipient, exc))
                reopened.append({"id": int(reopened_view["id"]), "outcome": "reopened",
                                 "reason": reason, "recipients": recipients,
                                 "messages": sent, "warnings": warnings,
                                 "invalidated_replies": invalidated_replies})
            store.proof_sweep_mark(now)
    except db_mod.DbError as exc:
        if getattr(exc, "sqlstate", None) == "42P01":
            # Migration pas encore appliquée : le balayage attend.
            return []
        raise
    for record in after:
        record(cfg, db)
    return reopened


def _closed_reason(view: dict) -> str:
    if view["state"] == "closed":
        return "decision #%d closed without an answer or withdrawal" % view["id"]
    if view["state"] == "withdrawn":
        who = (view.get("withdrawn") or {}).get("by") or view.get("requester")
        return "decision #%d withdrawn by %s" % (view["id"], who)
    answer = view.get("answer") or {}
    return "decision #%d already answered by %s (%s): \"%s\"" % (
        view["id"], answer.get("by") or "?", CHANNEL_LABELS.get(answer.get("channel"), "?"),
        fil.excerpt(answer.get("text") or "", 120))


def _waiting_entry(db, lot_id: int) -> dict | None:
    """L'événement par lequel le lot est entré dans son attente
    `waiting_human` en cours (journal), ou None s'il n'y est pas."""
    entry = None
    for event in storage.of(db).work.events(int(lot_id), None):   # du plus récent
        if event.get("state") != "waiting_human":
            break
        entry = event
    return entry


def _last_closed_previous_state(db, lot_id: int, now: float) -> str | None:
    """#10826 : l'état d'avant de la plus récente demande close du lot, si
    elle en porte un et que l'attente en cours est celle qu'elle a laissée :
    le lot est en `waiting_human` sans interruption depuis cette demande
    (entré avant sa création, ou par elle). Sinon None : une attente née
    d'autre chose n'est jamais levée par une réponse étrangère."""
    for row in storage.of(db).decisions.for_work_item(str(lot_id)):
        view = view_of(row, now)
        if view.get("state") == "pending":
            continue
        previous = view.get("previous_state")
        if not previous or previous == "waiting_human":
            return None
        entry = _waiting_entry(db, lot_id)
        if entry is None:
            return None
        by_it = str(entry.get("note") or "").startswith(
            "decision #%d requested " % int(view["id"]))
        if not by_it and float(entry.get("created_ts") or 0.0) > float(
                view.get("created_ts") or 0.0):
            return None
        return previous
    return None


def _refresh_return_gate(db, view: dict, *, signed_answer: bool = False) -> None:
    """Rafraîchit la cible de revue **hors** de la transaction qui rend le lot
    (#11291).

    La réponse, son rejeu, le retrait et la clôture sur preuve externe
    s'écrivent dans une transaction qui contient aussi le retour du lot
    (#3892). `work.move` n'effectue jamais de fetch dans une transaction
    (#7677) : la porte relisait donc le `origin/<cible>` local du clone. Une
    cible en retard (develop avancé depuis le dernier fetch du clone) faisait
    entrer dans le diff des commits déjà fusionnés, classait le lot plus
    lourdement et refusait le retour en `validated` (ou la restauration en
    `qa` d'un lot actif relu pendant l'attente) — le lot restait en
    `waiting_human` sans question ouverte. On fetche ici, avant le `BEGIN` ;
    la garde de quorum reste relue dans la transaction. Un fetch raté garde la
    cible locale, plus stricte (#7677)."""
    if storage.is_remote(db) or db_mod.in_transaction(db):
        return
    target = str(view.get("previous_state") or "")
    question = str(view.get("question") or "")
    production = "prod-go/" in question or "prod-op/" in question
    needs_gate = target == "validated" or production or (
        target in work_lifecycle.ACTIVE
        and ((signed_answer and bool(view.get("needs_signature")))
             or (view.get("state") == "answered" and view.get("needs_signature")
                 and (view.get("answer") or {}).get("proof"))))
    if not needs_gate:
        return
    lot = view.get("lot")
    if lot is None or not str(lot).isdigit():
        return
    try:
        item = work.get(db, int(lot))
        if not item or item.get("state") != "waiting_human":
            return
        from . import merge_queue
        merge_queue.review_gate_for_item(
            db, getattr(db, "cfg", None), item, work.milestones(db, int(lot)),
            refresh_target=True)
    except Exception:  # noqa: BLE001 - un rafraîchissement raté garde la cible locale
        return


def _release_lot(db, view: dict, *, actor: str, note: str, replay: bool = False) -> dict:
    """Après la réponse (ou le retrait) : le lot revient à son état d'avant la
    demande s'il attend encore et qu'aucune autre demande ne le tient ; sinon
    une note. Rend `{lot, state, moved, others}`.

    `replay` (#3892) : une réponse identique est rejouée ; un lot déjà sorti
    de `waiting_human`, ou retenu par une autre demande, ne reçoit pas une
    seconde note."""
    lot = view.get("lot")
    if lot is None or not str(lot).isdigit():
        return {"lot": lot, "state": None, "moved": False, "others": 0}
    item = work.get(db, int(lot))
    if item is None:
        return {"lot": lot, "state": None, "moved": False, "others": 0}
    others = [r for r in storage.of(db).decisions.pending_for_lot(str(lot))
              if int(r["id"]) != int(view["id"])]
    if replay and (item["state"] != "waiting_human" or others):
        return {"lot": int(lot), "state": item["state"], "moved": False, "others": len(others)}
    target = view.get("previous_state")
    # A decision may have been requested while active before work was frozen
    # and reviewed during the wait. Restore that ready work to QA only when
    # the actual review gate proves it; an inconclusive gate keeps the usual
    # return to the recorded state.
    if (target in work_lifecycle.ACTIVE and item["state"] == "waiting_human" and not others
            and view.get("state") == "answered" and view.get("needs_signature")
            and (view.get("answer") or {}).get("proof")):
        from . import merge_queue
        try:
            gate = merge_queue.review_gate_for_item(
                db, getattr(db, "cfg", None), item, work.milestones(db, int(lot)),
                refresh_target=False)
        except Exception:  # noqa: BLE001 - inconclusive review preserves the original state
            gate = None
        if gate and gate.get("ok"):
            target = "qa"
    if target == "validated":
        from . import review_floor, merge_queue
        if review_floor.production_decision_floor(db, int(lot)):
            gate = merge_queue.review_gate_for_item(
                db, getattr(db, "cfg", None), item, work.milestones(db, int(lot)),
                refresh_target=False)
            if not gate or not gate.get("ok"):
                target = "qa"
    # #4957 : au profil nu, aucune transition n'est connue ; le lot reste en
    # `waiting_human` et la note le dit (même repli qu'un déplacement refusé).
    allowed = work.development_transitions().get("waiting_human", ())
    refused = None
    qa_refusal = None
    if item["state"] == "waiting_human" and not others and target \
            and target in allowed:
        try:
            work.move(db, int(lot), target, note="%s — the work item returns to %s" % (note, target),
                      actor=actor)
            return {"lot": int(lot), "state": target, "moved": True, "others": 0}
        except work.WorkError as exc:
            # #10826 : le refus réel est écrit dans la note, jamais tu
            refused = str(exc) or exc.__class__.__name__
            item = work.get(db, int(lot)) or item
            # #11291 : un retour en `validated` refusé par la porte (quorum
            # perdu ou illisible sur la cible fraîche, gel/avis concurrent) ne
            # laisse pas le lot en `waiting_human` sans question ouverte. Il
            # revient à `qa`, où la porte se relit et repromeut au quorum
            # revenu (`sync_validations`) ; le refus réel reste dans la note.
            if (target == "validated" and "qa" in allowed
                    and item["state"] == "waiting_human"):
                try:
                    work.move(
                        db, int(lot), "qa",
                        note="%s — the work item returns to qa: the return to "
                             "validated was refused (%s); the review gate will be "
                             "read again" % (note, fil.excerpt(refused, 300)),
                        actor=actor)
                    return {"lot": int(lot), "state": "qa", "moved": True, "others": 0}
                except work.WorkError as qa_exc:
                    qa_refusal = str(qa_exc) or qa_exc.__class__.__name__
                    item = work.get(db, int(lot)) or item
    if replay:
        # une réponse identique ne laisse jamais de seconde note sur le lot
        return {"lot": int(lot), "state": item["state"], "moved": False,
                "others": len(others)}
    suffix = ""
    if item["state"] == "waiting_human":
        if others:
            suffix = " — the work item stays waiting: %d other decision(s) pending" % len(others)
        elif refused is not None:
            suffix = (" — the work item stays in waiting_human: the move to %s was refused (%s)"
                      % (target, fil.excerpt(refused, 300)))
            if qa_refusal is not None:
                suffix += "; the move to qa was refused (%s)" % fil.excerpt(qa_refusal, 300)
        elif target and target != "waiting_human":
            suffix = (" — the work item stays in waiting_human: no transition to %s from it"
                      % target)
        elif not target:
            suffix = " — the work item stays in waiting_human (no state recorded before the request)"
        else:
            suffix = " — the work item stays in waiting_human (it was before the request)"
    work.note(db, int(lot), note + suffix, actor=actor)
    return {"lot": int(lot), "state": item["state"], "moved": False, "others": len(others)}


def answer_text(view: dict) -> str:
    """Le courrier de réponse au demandeur (lisible, R12)."""
    answer = view.get("answer") or {}
    channel = answer.get("channel")
    if channel == "external":
        evidence = answer.get("evidence") or {}
        what = ("option %s \"%s\"" % (answer["option"], answer.get("option_label") or "")
                if answer.get("option") else "free closure")
        lines = ["Decision #%d — closed by external evidence on work item #%s \"%s\": %s." % (
            view["id"], view.get("lot"), view.get("lot_title") or "", what),
            "Proof: %s" % (evidence.get("url") or "(no URL)"),
            "Evidence author: %s%s." % (
                answer.get("by") or "?",
                " (configured validator %s)" % evidence["human"]
                if evidence.get("human") else ""),
            "Exact text: \"%s\"" % (answer.get("text") or ""),
            "Your question: \"%s\"" % fil.excerpt(view.get("question") or "", 300),
            "The proof was read from GitHub by the connector and recorded once with "
            "its URL. This closure is not a silent replacement: a contradictory "
            "late proof opens a new typed decision "
            "(verifiable: ameesh decide show %d)." % view["id"]]
        return "\n".join(lines)
    if answer.get("option"):
        what = "option %s \"%s\"" % (answer["option"], answer.get("option_label") or "")
    else:
        what = "free answer"
    lines = ["Decision #%d — answer from owner %s (%s) on work item #%s \"%s\": %s." % (
        view["id"], answer.get("by"), CHANNEL_LABELS.get(channel, channel), view.get("lot"),
        view.get("lot_title") or "", what),
        "Exact text: \"%s\"" % (answer.get("text") or ""),
        "Your question: \"%s\"" % fil.excerpt(view.get("question") or "", 300)]
    if channel == "signed" and (answer.get("proof") or {}).get("signed_by") == SIGNED_BY_DEVICE:
        # #11667 (revue mty-amh-docs-01) : signée sur le téléphone, jamais
        # présentée comme une signature de la clé owner
        proof = answer["proof"]
        lines.append("Answer SIGNED on the device of %s, key %s (%s), verified and "
                     "consumed: `ameesh decide show %d`."
                     % (answer.get("by"), proof.get("fingerprint") or "?",
                        proof.get("credential_id") or "?", view["id"]))
    elif channel == "signed":
        proof = answer.get("proof") or {}
        lines.append("Answer SIGNED with the owner key (approval #%s, key %s…), "
                     "verified and consumed: `ameesh decide show %d`."
                     % (proof.get("approval_id"), str(proof.get("signature_key") or "")[:12],
                        view["id"]))
    if supersession_approved(view):
        lines.append("Decision #%d supersedes decision #%d; the former authority is refused."
                     % (view["id"], view["supersedes"]))
    elif view.get("supersedes") is not None and view.get("supersedes_option") is not None:
        lines.append("Decision #%d was not replaced: approval option %s was not selected."
                     % (view["supersedes"], view.get("supersedes_option")))
    elif view.get("supersedes") is not None:
        lines.append("Decision #%d replaces pending request #%d, withdrawn when it was filed."
                     % (view["id"], view["supersedes"]))
    lines.append("This answer, recorded in the decision queue, is the owner's "
                 "decision: resume the work item accordingly (verifiable: ameesh decide "
                 "show %d)." % view["id"])
    return "\n".join(lines)


def external_mail(cfg: Config, db, view: dict, *, after: list | None = None):
    """#9833: tell the requester that external evidence closed its request.

    Sent by the system (`ameesh`), never under the owner's or the validator's
    identity. The proof URL is in the body and in the structured payload."""
    from . import mail
    answer = view.get("answer") or {}
    payload = {"human": False, "urgent": True,
               "decision_answer": {"decision": view["id"], "lot": view.get("lot"),
                                   "by": answer.get("by"),
                                   "channel": "external",
                                   "option": answer.get("option"),
                                   "text": answer.get("text")}}
    try:
        message_id = mail.send(
            db, "ameesh", view["requester"], answer_text(view), host=cfg.host,
            kind=REPLY_KIND,
            work_item_id=str(view["lot"]) if view.get("lot") is not None else None,
            payload=payload,
            thread_meta={"decision": view["id"], "channel": "external"},
            idempotency_key="decision:%d:external" % int(view["id"]),
            after_commit=after)
    except (fil.UnreadableBody, storage.MailboxRefused) as exc:
        return None, ("closed by external evidence, but the mail to %s was not delivered "
                      "(%s): let them know" % (view["requester"], exc))
    except Exception as exc:  # noqa: BLE001 - the closure is kept: say it
        if isinstance(exc, db_mod.DbError):
            raise
        return None, ("closed by external evidence, but the mail to %s was not delivered "
                      "(%s): let them know" % (view["requester"], exc))
    return int(message_id), None


class _DecisionRace(Exception):
    """La clôture conditionnelle a perdu la course : rien n'est écrit, on relit."""


def _same_answer(view: dict, text: str, option: str | None, human: str) -> bool:
    """La réponse close est-elle exactement celle que l'humain re-saisit ?"""
    answer = view.get("answer") or {}
    return (view.get("state") == "answered"
            and answer.get("by") == human
            and (answer.get("text") or "").strip() == text
            and (answer.get("option") or None) == (option or None))


def _reply_for(db, view: dict, human: str) -> dict | None:
    """Le courrier déjà déposé pour cette réponse, ou None (lecture locale)."""
    try:
        return storage.of(db).decisions.reply_for(int(view["id"]), sender=human)
    except NotImplementedError:
        return None


def human_account_proof(cfg: Config, db) -> str:
    """L77 : la preuve `user@host` d'une entrée humaine interactive, ou ''.

    Même preuve que le courrier humain (`payload.human_account`, #286) : le
    couple **compte Unix réel + hôte** de CE processus, lu seulement quand
    aucune liaison (exécuteur, session, identité annoncée) ne porte le
    processus. Un bureau ou un avatar qui répond sous `human:<id>` est lié à
    son agent : il ne produit donc aucune preuve, et son activité ne se
    confond pas avec celle de l'humain (#7866, B1 de l'auditeur)."""
    try:
        from . import identity, resident_queue
        binding = identity.resolve_binding(cfg, db)
        if binding.source != "none":
            return ""
        user, host = resident_queue.local_account(cfg)
        return "%s@%s" % (user or "?", host or "?")
    except Exception:  # noqa: BLE001 — l'absence de preuve n'empêche pas de répondre
        return ""


def _reply_key(view: dict) -> str:
    """#11290 : clé d'idempotence propre à CETTE réponse enregistrée. Un
    courrier invalidé après réouverture (même ancienne clé `decision:N:reply`)
    ne bloque plus le courrier de la réponse corrigée du même humain ; un rejeu
    de la même réponse retrouve la même clé."""
    answer = view.get("answer") or {}
    proof = answer.get("proof") if isinstance(answer.get("proof"), dict) else {}
    digest = str(proof.get("digest") or "")
    if not digest:
        from . import authority
        digest = authority.hash_artifact(json.dumps(
            {key: answer.get(key) for key in ("by", "channel", "text", "option", "ts")},
            sort_keys=True, ensure_ascii=False))
    return "decision:%d:reply:%s" % (int(view["id"]), digest[:24])


def _answer_mail(cfg: Config, db, view: dict, *, human: str,
                 after: list | None = None) -> tuple[int | None, str | None, bool]:
    """Dépose le courrier de la réponse gardée, ou rend celui déjà déposé.

    Rejouable : le courrier se recompose depuis `payload.decision.answer`. Un
    courrier manquant (panne entre la réponse et lui) est renvoyé, un courrier
    déjà déposé n'est jamais doublé. Une panne de base lève : la transaction
    de la réponse est annulée et la re-saisie la refait."""
    from . import mail
    existing = _reply_for(db, view, human)
    if existing is not None:
        return int(existing["id"]), None, False
    human_account = human_account_proof(cfg, db)
    answer = view.get("answer") or {}
    payload = {"human": True, "urgent": True,
               **({"human_account": human_account} if human_account else {}),
               "decision_answer": {"decision": view["id"], "lot": view.get("lot"),
                                   "by": human, "channel": answer.get("channel"),
                                   "option": answer.get("option"),
                                   "text": answer.get("text")}}
    try:
        message_id = mail.send(
            db, human, view["requester"], answer_text(view), host=cfg.host, kind=REPLY_KIND,
            work_item_id=str(view["lot"]) if view.get("lot") is not None else None,
            # L125 : le courrier d'un humain réveille tout de suite (jamais
            # retenu par la fenêtre de regroupement, jamais passif). #795 : la
            # réponse de l'owner est prioritaire (0018 §2) — elle préempte le
            # tour du demandeur, qui repart avec elle en tête.
            payload=payload,
            thread_meta={"decision": view["id"], "channel": answer.get("channel")},
            idempotency_key=_reply_key(view),
            after_commit=after)
    except (fil.UnreadableBody, storage.MailboxRefused) as exc:
        return None, ("answer recorded, but the mail to %s was not delivered (%s): "
                      "let them know" % (view["requester"], exc)), False
    except Exception as exc:  # noqa: BLE001 - la réponse est gardée : le dire
        if isinstance(exc, db_mod.DbError):
            raise
        return None, ("answer recorded, but the mail to %s was not delivered (%s): "
                      "let them know" % (view["requester"], exc)), False
    return int(message_id), None, True


def _delegation_mail(cfg: Config, db, view: dict, *, human: str, signer=None, after=None) -> None:
    """Record an idempotent, passive notice to the owner with the answer."""
    from . import mail
    answer = view.get("answer") or {}
    signer = signer or {}
    if signer.get("by") != SIGNED_BY_DELEGATED:
        return
    mail.send(db, signer["agent"], human,
              "Decision #%s, lot #%s: %s (%s). Signed under delegation #%s."
              % (view["id"], view.get("lot"), answer.get("text"),
                 answer.get("option"), signer.get("decision")),
              host=cfg.host, kind="notify", payload={"info": True},
              work_item_id=str(view["lot"]) if view.get("lot") is not None else None,
              idempotency_key="delegation-notice:%s" % view["id"], after_commit=after)


def _replay_answer(cfg: Config, db, view: dict, *, text: str, option: str | None,
                   human: str, now: float) -> dict:
    """Rejoue une réponse identique : libère le lot s'il attend encore et
    renvoie le courrier s'il manque, sans second effet."""
    note = ("decision #%d: identical answer replayed by %s (already recorded)"
            % (view["id"], human))
    if storage.is_remote(db):
        lot = _release_lot(db, view, actor=human, note=note, replay=True)
        message_id, warning, sent = _answer_mail(cfg, db, view, human=human)
        return {"decision": view, "lot": lot, "message_id": message_id,
                "warning": warning, "replayed": True, "mail_sent": sent}
    after: list = []
    _refresh_return_gate(db, view)
    with db.transaction() as tx:
        latest = get(tx, view["id"], now) or view
        if not _same_answer(latest, text, option, human):
            raise DecisionError(_closed_reason(latest))
        view = latest
        lot = _release_lot(tx, view, actor=human, note=note, replay=True)
        message_id, warning, sent = _answer_mail(cfg, tx, view, human=human, after=after)
        _delegation_mail(cfg, tx, view, human=human, after=after)
    for record in after:
        record(cfg, db)
    return {"decision": view, "lot": lot, "message_id": message_id,
            "warning": warning, "replayed": True, "mail_sent": sent}


def _recheck_production_review(db, cfg, lot: int) -> None:
    """Recheck under the lot lock in the transaction that signs the decision."""
    from . import merge_queue
    item = work.get(db, lot)
    if not item or item.get("state") not in work.OPEN_STATES:
        return
    gate = merge_queue.review_gate_for_item(
        db, cfg, item, work.milestones(db, lot), refresh_target=False)
    if gate and gate.get("ok"):
        return
    # Withdrawal shares the signing transaction and lot lock. The removed
    # receipt also invalidates a landing pass that captured the old entry.
    storage.of(db).work.queue_remove(
        lot, note="merge queue: withdrawn (production review quorum missing #8101)",
        actor=work.SYSTEM_SENDER)
    if item.get("state") != "validated":
        return
    rows = db.query("UPDATE work_items SET state = 'qa', updated_at = now() "
                    "WHERE id = %s AND state = 'validated' RETURNING id", (lot,))
    if rows:
        db.execute("INSERT INTO work_item_events (work_item_id, state, note, actor) "
                   "VALUES (%s, 'qa', %s, %s)",
                   (lot, "validated → qa — signed production decision requires two families (#8101)",
                    work.SYSTEM_SENDER))


def answer(cfg: Config, db, decision_id: int, text: str, *, human: str, channel: str,
           key_path: str | None = None, approver: str | None = None, signed: bool = False,
           now: float | None = None, signer: dict | None = None,
           receipt=None, ledger: dict | None = None) -> dict:
    """Enregistre la réponse de `human` (déjà identifié : `answering_human`).

    #3892 : la réponse et la libération du lot sont UNE transaction ; le
    courrier se recompose depuis la réponse gardée (`_answer_mail`). Une
    re-saisie identique est un rejeu sans double effet : ni seconde clôture,
    ni seconde note, ni second courrier.

    Rend `{decision, lot, message_id, warning}` (+ `replayed`). DecisionError :
    demande inconnue ou close, humain non visé, texte illisible, signature
    exigée absente ou refusée.

    `signer` (#7631) : la signature d'un avatar ({by: avatar, agent,
    accord}, `avatar_answerer`) ; exige `key_path`, et l'accord est vérifié
    (`check_accord`) avant de signer. Sans lui, une réponse signée est celle
    de l'owner.

    `receipt` (#11667) : la réponse est signée sur le téléphone par la clé
    d'appareil de `human` (reçu de nature `decision`, façade device-es256,
    opération decision-sign) au lieu de la clé owner ; le reçu est vérifié
    contre la vue courante et consommé dans la transaction de la clôture.
    Une décision close, remplacée ou échue est refusée (DeviceAnswerRefused,
    jamais rejouée comme une re-saisie). `ledger` ({answer_id, fingerprint} du
    pli relevé chez Nexlink) : answer_id est écrit dans la preuve et inscrit
    au registre `decision_device_answers` dans la même transaction que la
    clôture ; s'il y est déjà, tout est annulé (nonce compris) : `replay`."""
    now = time.time() if now is None else float(now)
    if channel not in CHANNELS:
        raise DecisionError("unknown channel: %r" % channel)
    view = get(db, decision_id, now)
    if view is None:
        raise DecisionError("decision #%s not found (ameesh decisions)" % decision_id)
    if receipt is not None:
        if key_path or signed or signer is not None:
            raise DecisionError("a device-signed answer carries its own proof (no --key, "
                                "--signed, avatar nor delegation)")
        if storage.is_remote(db):
            raise DecisionError("a device-signed answer requires a direct transactional "
                                "session")
        # contrôle précoce ; refait sous verrou dans la transaction (revue cx2)
        _device_gate(db, view)
    if view["owner"] and view["owner"] != human and not validations.can_answer(db, decision_id, human):
        raise DecisionError("decision #%d is addressed to %s: %s does not answer it"
                            % (view["id"], view["owner"], human))
    text = str(text or "").strip()
    if not text:
        raise DecisionError("empty answer: an option (%s) or a text"
                            % (", ".join(o["key"] for o in view["options"]) or "none"))
    if len(text) > MAX_ANSWER:
        raise DecisionError("answer too long (%d characters at most)" % MAX_ANSWER)
    reason = fil.unreadable_reason(text)
    if reason:
        raise DecisionError("unreadable answer — %s" % reason)
    option = match_option(view, text)
    from . import prod_go
    try:
        if prod_go.validate_request(cfg, view["question"], view["options"], view["project"], now=now):
            if not (key_path or signed):
                raise DecisionError("prod-go/1 requires the owner's signed answer")
        if prod_go.validate_op_request(cfg, view["question"], view["project"], view["lot"], now=now):
            if not (key_path or signed):
                raise DecisionError("prod-op/1 requires the owner's signed answer")
    except (prod_go.ProdGoError, prod_go.mechanics.MechanicsError) as exc:
        raise DecisionError(str(exc)) from exc
    if view["state"] != "pending":
        if signer and signer.get("by") == SIGNED_BY_DELEGATED:
            raise DecisionError("delegation cannot answer a closed decision")
        if validations.can_answer(db, decision_id, human):
            followup = validations.late_response(cfg, db, view, human=human,
                                                  text=text, option=option, now=now)
            if followup is not None:
                return followup
        if _same_answer(view, text, option, human):
            return _replay_answer(cfg, db, view, text=text, option=option,
                                  human=human, now=now)
        raise DecisionError(_closed_reason(view))
    signed_requested = bool(key_path or signed or receipt is not None)
    if (signed_requested or view["needs_signature"]) and bare_question(view.get("question")):
        # #10321 : le document signé doit porter une question ; « - » ou vide
        # (décisions d'avant le refus à la demande) n'est pas signable
        raise DecisionError("decision #%d has no question (%r): it cannot be signed — "
                            "withdraw it and ask again with the question itself"
                            % (view["id"], view.get("question") or ""))
    standing_signature = False
    mark = None
    if signer is not None and signer.get("by") == SIGNED_BY_DELEGATED:
        who, expected_signer = delegated_answerer(cfg, db)
        if signer != expected_signer or human != who.human:
            raise DecisionError("delegation identity mismatch")
        item = work.get(db, view["lot"]) if view.get("lot") else None
        check_delegation_conflict(view, signer.get("agent") or "", item)
        mark = check_delegation(view, signer, text, key_path, cfg=cfg, db=db,
                                item=item, option=option)
        # #11711 (A1 de #11706) : le mandat signé de l'humain de l'avatar
        # délégué (suspendu, échu, famille retirée ou état illisible : refus).
        # Contrôle précoce ; la relecture qui fait foi est sous le verrou du
        # mandat, dans la transaction qui signe (plus bas).
        from . import mandates
        family = (mandates.FAMILY_COURANTE if mark is not None
                  else mandates.FAMILY_STAGING)
        refusal = mandates.delegation_refusal(cfg, db, who.human, family, now=now)
        if refusal:
            raise DecisionError(refusal)
    elif signer is not None:
        if not key_path:
            raise DecisionError("an avatar signs with the owner key (--key), on an accord "
                                "(--accord)")
        accord = signer.get("accord") or {}
        if accord.get("agent") not in (None, signer.get("agent")):
            # relecture impl-06 : le go d'une session ne sert qu'à son avatar
            raise DecisionError("accord %s#%s: the go was given in the session of %s, not "
                                "of %s" % (accord.get("agent"), accord.get("seq"),
                                           accord.get("agent"), signer.get("agent")))
        check_accord(db, view, human, accord, now=now, option=option,
                     ref="decision:%s:%s" % (
                         view["id"], answer_digest(view, text, option, human, signer)))
        standing_signature = "grant" in accord
    if signed_requested:
        if channel == "chat":
            raise DecisionError("a signed answer is given in your terminal, not in the "
                                "chat:\n" + signature_hint(view, text, option, human))
    elif view["needs_signature"]:
        raise DecisionError(signature_hint(view, text, option, human))
    if signed_requested:
        channel = "signed"
    # #7866 (B1) : la preuve du poste humain est écrite avec la réponse, comme
    # pour le courrier. Un bureau/avatar lié n'en produit pas ; le résolveur
    # d'incident ne compte donc pas sa réponse comme une activité de l'owner.
    human_account = human_account_proof(cfg, db)

    def record_for(proof) -> dict:
        if proof and proof.get("signed_by") == SIGNED_BY_DEVICE:
            # #11667 : le journal dit que l'appareil a signé, et avec quelle clé
            record_signer = {"by": SIGNED_BY_DEVICE, "fingerprint": proof["fingerprint"],
                             "credential_id": proof["credential_id"]}
        else:
            record_signer = (signer if signer and signer.get("by") != SIGNED_BY_DELEGATED
                             else {"by": SIGNED_BY_OWNER})
        answer = {
            "by": human, "channel": channel, "text": text, "option": option,
            "option_label": _option_label(view, option), "ts": round(now, 3),
            "host": cfg.host, "proof": proof,
            **({"human_account": human_account} if human_account else {}),
            **({"signer": record_signer} if proof else {})}
        if proof:
            # #11290 : marqueur de version du client qui a contrôlé le
            # document signé ; le balayage serveur relève les preuves
            # invalides (client antérieur à 2.43.29 / #10946).
            from . import version
            answer["client_version"] = str(version())
        return {"state": "answered", "answer": answer}

    def said(view: dict) -> str:
        if option:
            return "option %s \"%s\"" % (option, _option_label(view, option) or "")
        return "\"%s\"" % fil.excerpt(text, 160)

    if storage.is_remote(db):
        if signer and signer.get("by") == SIGNED_BY_DELEGATED:
            raise DecisionError("delegation requires a direct transactional session")
        if prod_go.parse(view["question"], view["options"]) or prod_go.parse_op(view["question"]):
            raise DecisionError("production decision signing requires a direct transactional session")
        # Pas de transaction sur un exécuteur médié : la clôture est déjà UNE
        # écriture conditionnelle ; le courrier garde sa clé d'idempotence et
        # la re-saisie identique est un rejeu.
        proof = _sign(db, view, text, option, human, key_path=key_path,
                      approver=approver, signer=signer,
                      standing=standing_signature) if signed_requested else None
        closed = storage.of(db).decisions.close(int(view["id"]), status="answered",
                                                record=record_for(proof))
        if closed is None:
            _abandon_decision_grant(db, (proof or {}).get("standing"),
                                    "decision closed elsewhere")
            latest = get(db, decision_id, now)
            if latest is not None and _same_answer(latest, text, option, human):
                return _replay_answer(cfg, db, latest, text=text, option=option,
                                      human=human, now=now)
            raise DecisionError(_closed_reason(latest) if latest else
                                "decision #%s not found" % decision_id)
        view = view_of(closed, now)
        lot = _release_lot(db, view, actor=human, note="decision #%d answered by %s (%s): %s"
                           % (view["id"], human, CHANNEL_LABELS[channel], said(view)))
        message_id, warning, _sent = _answer_mail(cfg, db, view, human=human)
        warning = _lift_typed_holds(cfg, db, view, warning)
        return {"decision": view, "lot": lot, "message_id": message_id,
                "warning": warning, "replayed": False}

    after: list = []
    # #11291 : la cible de revue est rafraîchie hors de la transaction du
    # retour d'état (la porte ne fetche jamais sous transaction, #7677).
    _refresh_return_gate(db, view, signed_answer=signed_requested)
    try:
        with db.transaction() as tx:
            production = (prod_go.parse(view["question"], view["options"])
                          or prod_go.parse_op(view["question"]))
            if production:
                storage.of(tx).work.lock(int(view["lot"]))
            if receipt is not None:
                # #11667 (revue ameesh-cx2) : la décision est verrouillée et
                # relue ICI, à l'heure réelle ; validité, échéance et
                # remplacement sont recontrôlés sur cette vue, le reçu est
                # vérifié contre elle, puis la clôture reste conditionnelle.
                tx.query("SELECT id FROM agent_mailbox WHERE id = %s FOR UPDATE",
                         (int(view["id"]),))
                locked = get(tx, int(view["id"]), max(now, time.time()))
                if locked is None:
                    raise DecisionError("decision #%s not found" % decision_id)
                _device_gate(tx, locked)
                if (locked["owner"] and locked["owner"] != human
                        and not validations.can_answer(tx, decision_id, human)):
                    raise DecisionError("decision #%d is addressed to %s: %s does not "
                                        "answer it" % (locked["id"], locked["owner"], human))
                view = locked
                proof = _sign_receipt(tx, view, text, option, human, receipt, now=now)
                if ledger is not None:
                    proof["answer_id"] = str(ledger["answer_id"])
            else:
                if signer is not None and signer.get("by") == SIGNED_BY_DELEGATED:
                    # #11711 (relecture, B de concurrence) : relu sous le
                    # verrou partagé du mandat, dans la transaction qui signe
                    # et clôture. Le verrou sérialise avec mandates.apply
                    # (verrou exclusif) : une suspension appliquée avant la
                    # signature est toujours vue, jamais manquée entre le
                    # contrôle précoce et ici.
                    from . import mandates
                    refusal = mandates.delegation_refusal(
                        cfg, tx, who.human, family, lock=True)
                    if refusal:
                        raise DecisionError(refusal)
                proof = _sign(tx, view, text, option, human, key_path=key_path,
                              approver=approver, signer=signer,
                              standing=standing_signature) if signed_requested else None
            closed = storage.of(tx).decisions.close(int(view["id"]), status="answered",
                                                    record=record_for(proof))
            if closed is None:
                # Une autre réponse a gagné : la transaction est annulée (y
                # compris une approbation consommée), puis on relit.
                raise _DecisionRace()
            if ledger is not None and not storage.of(tx).decisions.record_device_answer(
                    ledger["answer_id"], fingerprint=ledger["fingerprint"],
                    decision_id=int(view["id"]), approver=human, result="applied",
                    code="applied"):
                # #11667 (revue ameesh-cx2) : answer_id déjà inscrit (autre
                # pli, autre décision ou autre approbateur) : rien n'est gardé
                raise DeviceAnswerRefused("replay", "device-signed answer refused: answer "
                                          "%s already processed" % ledger["answer_id"])
            view = view_of(closed, now)
            if production:
                _recheck_production_review(tx, cfg, int(view["lot"]))
            validations.response(tx, view, human=human, text=text, now=now)
            lot = _release_lot(
                tx, view, actor=human,
                note="decision #%d answered by %s (%s): %s%s"
                     % (view["id"], human, CHANNEL_LABELS[channel], said(view),
                        " — %s delegated to %s (§10, #%s)%s" % (
                            "signature" if mark else "staging migration signature",
                            signer["agent"], signer["decision"],
                            ", marked by pilot %s (event #%s)" % (mark["agent"], mark["event"])
                            if mark else "")
                        if signer and signer.get("by") == SIGNED_BY_DELEGATED else ""))
            message_id, warning, _sent = _answer_mail(
                cfg, tx, view, human=human, after=after)
            _delegation_mail(cfg, tx, view, human=human, signer=signer, after=after)
    except _DecisionRace:
        if signer and signer.get("by") == SIGNED_BY_DELEGATED:
            raise DecisionError("delegation cannot answer a closed decision")
        if receipt is not None:
            # #11667 : la transaction est annulée, nonce compris ; une autre
            # réponse a gagné, jamais un rejeu du reçu
            raise DeviceAnswerRefused("closed", "device-signed answer refused: decision "
                                      "#%s answered meanwhile" % decision_id)
        latest = get(db, decision_id, now)
        if latest is not None and validations.can_answer(db, decision_id, human):
            followup = validations.late_response(cfg, db, latest, human=human,
                                                  text=text, option=option, now=now)
            if followup is not None:
                return followup
        if latest is not None and _same_answer(latest, text, option, human):
            return _replay_answer(cfg, db, latest, text=text, option=option,
                                  human=human, now=now)
        raise DecisionError(_closed_reason(latest) if latest else
                            "decision #%s not found" % decision_id)
    for record in after:
        record(cfg, db)
    if production:
        from . import review_floor
        try:
            review_floor._complete_designation(cfg, db, int(view["lot"]), 2)
        except Exception as exc:  # noqa: BLE001 - the signed answer is already committed
            warning = (warning + "; " if warning else "") + (
                "production review designation needs retry: %s" % exc)
    warning = _lift_typed_holds(cfg, db, view, warning)
    return {"decision": view, "lot": lot, "message_id": message_id,
            "warning": warning, "replayed": False}


def _lift_typed_holds(cfg: Config, db, view: dict, warning):
    """#11411 : la réponse lève les holds typés qui citent la décision.

    Une suite de la réponse, jamais sa condition : un échec laisse un
    avertissement, et le balayage du livreur (`programme_holds.sweep`) relève
    la levée au passage suivant. Une session médiée n'écrit rien ici."""
    from . import programme_holds
    try:
        programme_holds.lift_answered(cfg, db, decisions_ids=[int(view["id"])])
    except Exception as exc:  # noqa: BLE001 - the answer is already committed
        return (warning + "; " if warning else "") + (
            "typed hold lift needs the next sweep: %s" % type(exc).__name__)
    return warning


# --------------------------------------------------------------------------
# #10681 : choix groupés explicites depuis la conversation, par décision
# --------------------------------------------------------------------------

BATCH_SCHEMA = "ameesh-decision-batch/1"
MAX_BATCH = 20
_BATCH_GO_RE = re.compile(r"^\s*go\s+batch(?!\w)(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_BATCH_PAIR_RE = re.compile(r"^#?(\d+)=([A-Za-z0-9][A-Za-z0-9_-]{0,15})$")


def parse_batch_choices(text: str) -> list[tuple[int, str]]:
    """Les choix groupés explicites d'un message humain du journal.

    Grammaire fermée : `go batch` puis, séparées par des espaces, virgules ou
    points-virgules, uniquement des paires `DECISION=OPTION` (identifiant
    numérique, clé d'option). Aucun autre mot, aucune question, aucune
    décision répétée ; l'ordre est conservé. DecisionError sinon.
    """
    if not isinstance(text, str) or not text.strip():
        raise DecisionError("empty grouped choices message")
    if "?" in text:
        raise DecisionError("a question cannot authorize a decision batch: "
                            "write the explicit choices \"go batch <id>=<option> …\"")
    match = _BATCH_GO_RE.match(text)
    if not match:
        raise DecisionError("the grouped choices message must start with \"go batch\", "
                            "followed only by DECISION=OPTION pairs in order")
    raw = match.group("rest").strip()
    if not raw:
        raise DecisionError("go batch: at least one DECISION=OPTION pair is expected")
    choices: list[tuple[int, str]] = []
    seen: set[int] = set()
    for token in (part for part in re.split(r"[\s,;]+", raw) if part):
        pair = _BATCH_PAIR_RE.fullmatch(token)
        if not pair:
            raise DecisionError("go batch: expected only DECISION=OPTION pairs, not %r "
                                "(option labels and other words are refused)"
                                % token[:80])
        decision_id = int(pair.group(1))
        if decision_id <= 0:
            raise DecisionError("go batch: decision id must be positive, not #%s" % token)
        if decision_id in seen:
            raise DecisionError("go batch: decision #%d appears twice; a batch answers "
                                "each decision once" % decision_id)
        if len(choices) >= MAX_BATCH:
            raise DecisionError("go batch: at most %d decisions per batch" % MAX_BATCH)
        seen.add(decision_id)
        choices.append((decision_id, pair.group(2)))
    return choices


def _batch_journal_entry(db, ref: dict, human: str, agent: str, now: float, *,
                         role: str) -> dict:
    """Une entrée de conversation authentifiée de l'avatar, de son humain."""
    from . import receipts
    if not isinstance(ref, dict) or not ref.get("agent") or not isinstance(
            ref.get("seq"), int) or isinstance(ref.get("seq"), bool) or ref["seq"] <= 0:
        raise DecisionError("%s: a conversation reference AGENT#SEQ is required" % role)
    if ref["agent"] != agent:
        raise DecisionError("%s %s#%d: given in the session of %s, not of avatar %s"
                            % (role, ref["agent"], ref["seq"], ref["agent"], agent))
    seq = int(ref["seq"])
    entry = storage.of(db).conversations.entry(agent, seq)
    if entry is None:
        raise DecisionError("%s %s#%d: no trusted journal entry"
                            % (role, agent, seq))
    if entry.get("kind") != "human_message" or entry.get("author") != human:
        raise DecisionError("%s %s#%d: not a message from %s (%s by %s)"
                            % (role, agent, seq, human, entry.get("kind"),
                               entry.get("author")))
    policy = receipts.Policy()
    ts = float(entry.get("ts") or 0)
    if ts > now + policy.clock_skew:
        raise DecisionError("%s %s#%d: written after the signature"
                            % (role, agent, seq))
    if ts < now - policy.max_ttl:
        raise DecisionError("%s %s#%d: older than %d s before the signature "
                            "(a lasting go is a standing approval)"
                            % (role, agent, seq, policy.max_ttl))
    return entry


def _batch_lot_matches(entry: dict, view: dict, where: str) -> None:
    lot = view.get("lot")
    if (lot not in (None, "") and entry.get("lot") not in (None, "")
            and str(entry["lot"]) != str(lot)):
        raise DecisionError("%s: written for lot %s, not %s (#%s)"
                            % (where, entry["lot"], lot, view.get("id")))


def _batch_decision_option(db, decision_id: int, raw_option: str, human: str,
                           now: float) -> tuple[dict, str]:
    view = get(db, int(decision_id), now)
    if view is None:
        raise DecisionError("decision #%s not found (ameesh decisions)" % decision_id)
    key = match_option(view, raw_option)
    if not key or key.lower() != str(raw_option).lower():
        raise DecisionError("decision #%d: %r is not an exact option key (options: %s)"
                            % (decision_id, str(raw_option)[:80],
                               ", ".join(str(o.get("key") or "")
                                         for o in view.get("options") or ()) or "none"))
    if (view.get("owner") and view["owner"] != human
            and not validations.can_answer(db, int(decision_id), human)):
        raise DecisionError("decision #%d is addressed to %s: %s does not answer it"
                            % (view["id"], view["owner"], human))
    return view, key


def _batch_choice_from_go(db, entry: dict, human: str, now: float) -> tuple[dict, str]:
    """Le couple (demande, option) qu'un accord individuel nomme."""
    from . import receipts
    where = "accord %s#%d" % (entry.get("agent"), entry.get("seq"))
    text = str(entry.get("text") or "")
    if "?" in text:
        raise DecisionError("%s: a question cannot be an accord" % where)
    match = receipts._GO_RE.match(text)
    if not match:
        raise DecisionError("%s: not an explicit go (write \"go <decision_id> <option>\")"
                            % where)
    words = receipts._go_words(match.group("rest"))
    if not words or not words[0].isdigit():
        raise DecisionError("%s: the go must name the decision id first "
                            "(\"go <decision_id> <option>\")" % where)
    view = get(db, int(words[0]), now)
    if view is None:
        raise DecisionError("%s: decision #%s not found (ameesh decisions)"
                            % (where, words[0]))
    if (view.get("owner") and view["owner"] != human
            and not validations.can_answer(db, int(view["id"]), human)):
        raise DecisionError("decision #%d is addressed to %s: %s does not answer it"
                            % (view["id"], view["owner"], human))
    key = receipts.decision_go_choice(view, text)
    if not key:
        raise DecisionError("%s: the go must name decision #%d and exactly one of its "
                            "options (%s)" % (where, int(view["id"]),
                                              ", ".join(str(o.get("key") or "")
                                                        for o in view.get("options") or ())
                                              or "none"))
    return view, key


def _batch_grant(db, grant_id: int, human: str, now: float) -> dict:
    """Le mandat decision-sign EXISTANT cité ; jamais créé ni implicite."""
    from . import receipts
    row = receipts.get_standing(db, int(grant_id))
    if row is None:
        raise DecisionError("refused: no grant #%d exists; decide batch never creates "
                            "a mandate (have the owner register a decision-sign grant)"
                            % int(grant_id))
    if row.get("revoked_ts"):
        raise DecisionError("refused: grant #%d is revoked" % int(grant_id))
    if float(row.get("until_ts") or 0) <= now:
        raise DecisionError("refused: grant #%d is expired" % int(grant_id))
    if row.get("approver") != human:
        raise DecisionError("refused: grant #%d belongs to %s, not %s"
                            % (int(grant_id), row.get("approver"), human))
    if (row.get("connector") != "journal"
            or OP_DECISION_SIGN not in list(row.get("operations") or ())):
        raise DecisionError("refused: grant #%d is not a decision-sign mandate on the "
                            "journal connector" % int(grant_id))
    return row


def _batch_digest(ordered: list[dict]) -> str:
    payload = json.dumps(ordered, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def batch(cfg: Config, db, *, human: str, agent: str, key_path: str | None,
          grant: int | None = None, message: dict | None = None,
          accords=(),
          approver: str | None = None, now: float | None = None) -> dict:
    """Exécute les choix groupés explicites de l'humain, reçus par décision.

    L'avatar (`agent`, déjà vérifié déclaré pour `human` par `batch_avatar`)
    signe avec la clé owner (`key_path`) et un accord lié à la conversation :

    * mode mandat (`grant` + `message`) : le message humain authentifié du
      journal de l'avatar porte `go batch <id>=<option> …` (ordre et options
      exacts) ; chaque réponse unitaire consomme une réservation du grant
      `decision-sign` existant (jamais créé ici) ;
    * mode accords individuels (`accords`) : chaque `--accord AGENT#SEQ`, dans
      l'ordre, vise une entrée `go <id> <option>` du journal de l'avatar ; un
      accord ne couvre qu'un geste (`accord_claims`).

    Chaque décision est répondue par `answer()` (preuve et reçu unitaires,
    même contrôle de session/gravité) ; le premier refus arrête la suite. Le
    signer signé porte `accord.batch` (position, nombre, empreinte de la liste
    ordonnée) : la preuve unitaire est liée à la liste et aux options exactes.
    `--accord`/`--grant` ne modifient ni les demandes ni les droits existants.
    """
    from . import receipts
    now = time.time() if now is None else float(now)
    if not key_path:
        raise DecisionError("an avatar signs with the owner key (--key), on an accord "
                            "or an existing decision-sign grant")
    grant_id = None if grant in (None, "") else int(grant)
    if grant_id is not None:
        if int(grant_id) <= 0:
            raise DecisionError("--grant: positive grant id expected")
        if accords:
            raise DecisionError("--grant and --accord are exclusive: cite the mandate "
                                "or individual accord entries, not both")
        if not isinstance(message, dict):
            raise DecisionError("--grant requires --message AGENT#SEQ: the human's "
                                "explicit grouped choices message in the avatar's "
                                "conversation journal")
        _batch_grant(db, grant_id, human, now)
        entry = _batch_journal_entry(db, message, human, agent, now,
                                     role="grouped choices message")
        raw_choices = parse_batch_choices(str(entry.get("text") or ""))
        items: list[dict] = []
        seen: set[int] = set()
        for index, (decision_id, raw_option) in enumerate(raw_choices):
            view, key = _batch_decision_option(db, decision_id, raw_option, human, now)
            if int(view["id"]) in seen:
                raise DecisionError("decision #%d appears twice in the batch" % view["id"])
            seen.add(int(view["id"]))
            _batch_lot_matches(entry, view, "grouped choices message %s#%d"
                               % (agent, int(message["seq"])))
            if decision_operation(view) == OP_DECISION_SIGN_KEY:
                raise DecisionError("refused: decision #%d concerns the owner key or a "
                                    "provenance attestation; a standing approval never "
                                    "covers it (cite the human's go)" % view["id"])
            items.append({"view": view, "option": key, "index": index})
        mode = "grant"
        authorization = {"grant": grant_id,
                         "message": {"agent": agent, "seq": int(message["seq"])}}
    else:
        if message is not None:
            raise DecisionError("--message accompanies --grant only; without a grant, "
                                "cite each individual go with --accord AGENT#SEQ")
        accord_list = list(accords or ())
        if not accord_list:
            raise DecisionError("give either --grant ID --message AGENT#SEQ or at least "
                                "one --accord AGENT#SEQ")
        if len(accord_list) > MAX_BATCH:
            raise DecisionError("at most %d decisions per batch" % MAX_BATCH)
        items = []
        seen_ids: set[int] = set()
        seen_claims: set[tuple[str, int]] = set()
        for index, accord in enumerate(accord_list):
            if not isinstance(accord, dict) or "grant" in accord:
                raise DecisionError("--accord expects AGENT#SEQ (an individual go); a "
                                    "grant goes through --grant with --message")
            ref = {"agent": accord.get("agent"), "seq": accord.get("seq")}
            claim_key = (str(ref["agent"]), int(ref["seq"] or 0))
            if claim_key in seen_claims:
                raise DecisionError("accord %s#%d is cited twice in the batch"
                                    % claim_key)
            seen_claims.add(claim_key)
            entry = _batch_journal_entry(db, ref, human, agent, now,
                                         role="accord")
            view, key = _batch_choice_from_go(db, entry, human, now)
            if int(view["id"]) in seen_ids:
                raise DecisionError("decision #%d appears twice in the batch" % view["id"])
            seen_ids.add(int(view["id"]))
            _batch_lot_matches(entry, view, "accord %s#%d"
                               % (ref["agent"], int(ref["seq"])))
            items.append({"view": view, "option": key, "index": index,
                          "accord": {"agent": agent, "seq": int(ref["seq"])}})
        mode = "accords"
        authorization = {"accords": [{"agent": agent, "seq": int(a["seq"])}
                                     for a in accord_list]}
    ordered = [{"decision": int(item["view"]["id"]), "option": item["option"]}
               for item in items]
    digest = _batch_digest(ordered)
    count = len(ordered)
    results: list[dict] = []
    stopped = None
    for item in items:
        view, key, index = item["view"], item["option"], int(item["index"])
        if mode == "grant":
            accord = {
                "grant": grant_id,
                "batch": {
                    "message": {"agent": agent, "seq": int(message["seq"])},
                    "position": index, "count": count, "digest": digest,
                },
            }
        else:
            accord = {
                "agent": agent, "seq": int(item["accord"]["seq"]),
                "batch": {"position": index, "count": count, "digest": digest},
            }
        signer = {"by": SIGNED_BY_AVATAR, "agent": agent, "accord": accord}
        try:
            outcome = answer(cfg, db, int(view["id"]), key, human=human,
                             channel="cli", key_path=key_path, approver=approver,
                             signer=signer)
        except DecisionError as exc:
            stopped = {"position": index, "decision": int(view["id"]),
                       "option": key, "error": str(exc)}
            break
        answered = outcome.get("decision") or {}
        proof = ((answered.get("answer") or {}).get("proof") or {})
        results.append({
            "position": index, "decision": int(view["id"]), "option": key,
            "state": answered.get("state"), "replayed": bool(outcome.get("replayed")),
            "approval_id": proof.get("approval_id"),
            "digest": proof.get("digest"),
            "signer": (answered.get("answer") or {}).get("signer"),
            "lot": outcome.get("lot"), "message_id": outcome.get("message_id"),
            "warning": outcome.get("warning"),
        })
    return {
        "schema": BATCH_SCHEMA, "agent": agent, "human": human, "mode": mode,
        "authorization": authorization, "ordered": ordered,
        "list_digest": digest, "results": results, "answered": len(results),
        "stopped": stopped, "ok": stopped is None,
    }


def withdraw(cfg: Config, db, decision_id: int, *, requester: str, why: str | None = None,
             now: float | None = None, replaced_by: int | None = None) -> dict:
    """Le demandeur retire sa demande ; le lot revient à son état d'avant.

    `replaced_by` (#11406) : le retrait fait partie d'un remplacement atomique
    par cette nouvelle décision ; le lien structuré est conservé dans
    `withdrawn.replaced_by`."""
    now = time.time() if now is None else float(now)
    if replaced_by is not None and (type(replaced_by) is not int or replaced_by <= 0):
        raise DecisionError("replaced_by: positive decision id required")
    view = get(db, decision_id, now)
    if view is None:
        raise DecisionError("decision #%s not found" % decision_id)
    from . import prod_go
    try:
        prod_go.require_unlocked(view, now=now)
    except prod_go.ProdGoError as exc:
        raise DecisionError(str(exc)) from exc
    if view["state"] != "pending":
        raise DecisionError(_closed_reason(view))
    if view["requester"] != requester:
        raise DecisionError("decision #%d: only its requester (%s) can withdraw it"
                            % (view["id"], view["requester"]))
    why = " ".join(str(why or "").split()) or None
    withdrawn = {"by": requester, "why": why, "ts": round(now, 3)}
    if replaced_by is not None:
        withdrawn["replaced_by"] = int(replaced_by)
    record = {"state": "withdrawn", "withdrawn": withdrawn}

    def close_and_release(conn) -> tuple[dict, dict, dict]:
        closed = storage.of(conn).decisions.close(int(view["id"]), status="delivered",
                                                  record=record)
        if closed is None:
            raise _DecisionRace()
        closed_view = view_of(closed, now)
        text = "decision #%d withdrawn by %s%s" % (
            closed_view["id"], requester, ": %s" % why if why else "")
        lot = _release_lot(conn, closed_view, actor=requester, note=text)
        return closed_view, lot, closed

    if storage.is_remote(db):
        view, lot, closed = close_and_release(db)
    else:
        # #3892 : le retrait et la libération du lot sont UNE transaction,
        # comme la réponse ; une panne entre les deux ne laisse plus le lot
        # en waiting_human sans sa demande.
        _refresh_return_gate(db, view)
        try:
            with db.transaction() as tx:
                view, lot, closed = close_and_release(tx)
                validations.withdrawn(tx, view, by=requester, now=now)
        except _DecisionRace:
            latest = get(db, decision_id, now)
            raise DecisionError(_closed_reason(latest) if latest else
                                "decision #%s not found" % decision_id)
    fil.record(cfg, db, sender=requester, recipients=[view["owner"] or OWNER_ANY],
               text="Decision #%d withdrawn by %s%s — question: \"%s\"" % (
                   view["id"], requester, " (%s)" % why if why else "",
                   fil.excerpt(view["question"], 300)),
               project=fil.project_for(cfg, closed.get("sender_project")), lot=view.get("lot"),
               meta={"kind": KIND, "decision": view["id"], "state": "withdrawn"})
    return {"decision": view, "lot": lot}


# --------------------------------------------------------------------------
# vues : alertes, en-tête de `ameesh projects`, file de `ameesh decisions`
# --------------------------------------------------------------------------

def escalated(view: dict) -> bool:
    """#4542 : la demande a été escaladée au remplaçant après son échéance."""
    return (view.get("validation") or {}).get("status") == "escalated"


def describe(view: dict, limit: int = 220) -> str:
    """Une ligne : numéro, demandeur, question, options, recommandation."""
    options = " ; ".join("%s) %s" % (o["key"], fil.excerpt(o["label"], 40))
                         for o in view.get("options") or ())
    return "decision #%d from %s for %s%s: \"%s\"%s%s — answer: ameesh decide %d <option> " \
           "(or ameesh chat)" % (
               view["id"], view.get("requester"), _owner_label(view.get("owner")),
               " (escalated)" if escalated(view) else
               " (no substitute declared, owner reminded)"
               if (view.get("validation") or {}).get("status") == "needs_substitute" else "",
               fil.excerpt(view.get("question") or "", limit),
               " — %s" % options if options else "",
               "; recommended: %s" % view["recommend"] if view.get("recommend") else "",
               view["id"])


def board_summary(rows, *, viewer: str | None = None, now: float | None = None) -> dict:
    """L'en-tête de `ameesh projects` (clé `decisions` de `ameesh-projects/1`) :
    demandes en attente, celles qui attendent `viewer` (et celles sans
    destinataire précis), la plus ancienne, urgentes, échues."""
    now = time.time() if now is None else float(now)
    rows = list(rows or ())
    mine = [r for r in rows if viewer is None or r.get("owner") in (viewer, OWNER_ANY, None)]
    oldest = min((float(r["created_ts"]) for r in mine if r.get("created_ts") is not None),
                 default=None)
    return {
        "viewer": viewer,
        "pending": len(rows),
        "mine": len(mine),
        "oldest_ts": round(oldest, 3) if oldest is not None else None,
        "urgent": sum(1 for r in mine if r.get("urgent")),
        "overdue": sum(1 for r in mine if r.get("due_ts") is not None
                       and now >= float(r["due_ts"])),
    }


def short_span(seconds) -> str:
    """Une durée courte : 42s, 12m, 2h05, 1d03h."""
    seconds = int(max(0, seconds or 0))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh%02d" % (seconds // 3600, (seconds % 3600) // 60)
    return "%dd%02dh" % (seconds // 86400, (seconds % 86400) // 3600)


def headline(summary: dict | None, now: float) -> str | None:
    """« 3 décisions t'attendent, la plus ancienne depuis 2h05 … » ; None sans objet."""
    if not summary:
        return None
    count = summary["mine"] if summary.get("viewer") else summary["pending"]
    if not count or summary.get("oldest_ts") is None:
        return None
    extra = []
    if summary.get("urgent"):
        extra.append("%d urgent" % summary["urgent"])
    if summary.get("overdue"):
        extra.append("%d overdue" % summary["overdue"])
    plural = count > 1
    if summary.get("viewer"):
        head = "%d decision%s waiting for you" % (count, "s" if plural else "")
        hint = "ameesh decisions, or ameesh chat"
    else:
        head = "%d decision%s waiting for a human" % (count, "s" if plural else "")
        hint = "ameesh decisions"
    return "%s, the oldest for %s%s — %s" % (
        head, short_span(now - float(summary["oldest_ts"])),
        " (of which %s)" % ", ".join(extra) if extra else "", hint)


def format_view(view: dict, now: float | None = None) -> list[str]:
    """Les lignes d'une demande dans `ameesh decisions` et `decide show`."""
    now = time.time() if now is None else float(now)
    flags = []
    if view.get("urgent"):
        flags.append("URGENT")
    if view.get("overdue"):
        flags.append("OVERDUE")
    if escalated(view):
        flags.append("ESCALATED")
    if (view.get("validation") or {}).get("status") == "needs_substitute":
        flags.append("no substitute declared, owner reminded")
    if view.get("needs_signature"):
        flags.append("signature required")
    head = "#%d  %s ago · %s · work item #%s \"%s\" · from %s → %s%s" % (
        view["id"], short_span(now - float(view["created_ts"])),
        view.get("project") or "(no project)",
        view.get("lot"), fil.excerpt(view.get("lot_title") or "", 60), view.get("requester"),
        _owner_label(view.get("owner")), "  [%s]" % "] [".join(flags) if flags else "")
    lines = [head]
    impact = view.get("impact")
    if view.get("state") == "pending" and isinstance(impact, dict):
        lines.append("      impact: %d open lot(s), %d milestone(s) blocked"
                     % (int(impact.get("lots") or 0), int(impact.get("milestones") or 0)))
    if view.get("supersedes") is not None:
        if view.get("supersedes_option") is None:
            lines.append("      replaces withdrawn request #%d" % view["supersedes"])
        else:
            lines.append("      supersedes decision #%d%s" % (
                view["supersedes"], "" if supersession_approved(view) else
                " upon signed option %s" % view.get("supersedes_option")
                if view["state"] == "pending" else " (not effective)"))
    if view.get("superseded_by") is not None:
        lines.append("      superseded by decision #%d; authority refused" % view["superseded_by"])
    plan = view.get("repair_plan")
    if isinstance(plan, dict) and plan.get("key"):
        lines.append("      repair plan %s (%s/%s), content sha256:%s" % (
            plan["key"], plan.get("project") or "?", plan.get("environment") or "?",
            str(plan.get("digest") or "")[:12]))
    for line in (view.get("question") or "").splitlines() or [""]:
        lines.append("      %s" % line)
    for option in view.get("options") or ():
        lines.append("        %s) %s%s" % (option["key"], option["label"],
                                           "   ← recommended"
                                           if option["key"] == view.get("recommend") else ""))
    if view.get("recommend"):
        lines.append("      recommendation: %s%s" % (
            view["recommend"], " — %s" % view["why"] if view.get("why") else ""))
    external = view.get("external")
    if isinstance(external, dict) and external.get("connector") == "github":
        lines.append("      external evidence: %s" % validations.external_text(external))
    if view["state"] == "pending":
        due = view.get("due_ts")
        lines.append("      deadline %s%s · answer: ameesh decide %d <option | \"text\">%s" % (
            _local(due) if due else "—",
            (" (overdue by %s)" % short_span(now - due) if now >= due else
             " (in %s)" % short_span(due - now)) if due else "",
            view["id"], " --key <key>" if view.get("needs_signature") else ""))
    elif view["state"] == "answered":
        answer = view.get("answer") or {}
        lines.append("      answered by %s (%s) on %s: \"%s\"" % (
            answer.get("by"), CHANNEL_LABELS.get(answer.get("channel"), "?"),
            _local(answer.get("ts") or view.get("closed_ts") or now),
            fil.excerpt(answer.get("text") or "", 200)))
        signer = answer.get("signer") or {}
        if signer.get("by") == SIGNED_BY_DEVICE:
            # #11667 : signée sur le téléphone, avec l'empreinte de la clé
            lines.append("      signed_by: device, key %s (%s)" % (
                signer.get("fingerprint") or "?", signer.get("credential_id") or "?"))
        evidence = answer.get("evidence") or {}
        if answer.get("channel") == "external" and evidence.get("url"):
            lines.append("      proof: %s" % evidence["url"])
    elif view["state"] == "closed":
        lines.append("      closed on %s without an answer or withdrawal" %
                     _local(view["closed_ts"]))
    else:
        withdrawn = view.get("withdrawn") or {}
        lines.append("      withdrawn by %s on %s%s" % (
            withdrawn.get("by") or view.get("requester"),
            _local(withdrawn.get("ts") or view.get("closed_ts") or now),
            ": %s" % withdrawn["why"] if withdrawn.get("why") else ""))
        if withdrawn.get("replaced_by") is not None:
            lines.append("      replaced by decision #%d" % int(withdrawn["replaced_by"]))
    return lines


def queue(db, *, human: str | None = None, include_closed: bool = False,
          now: float | None = None) -> dict:
    """Les demandes pour `ameesh decisions` : `pending` (les plus bloquantes
    d'abord, #10726) et, avec `include_closed`, `closed` (les plus récentes
    d'abord : réponses, retraits et demandes closes sans réponse)."""
    now = time.time() if now is None else float(now)
    return {"pending": ranked(db, now, human=human),
            "closed": history(db, now, human=human) if include_closed else []}


# --------------------------------------------------------------------------
# entrée : ameesh decide
# --------------------------------------------------------------------------

USAGE = ("usage: ameesh decide ask (--lot <id|ref> | --new-lot \"title\") --question (\"…\" | -) "
         "--option a=\"…\" [--option b=\"…\"] [--recommend a [--why \"…\"]] "
         "[--approved-sha256 SHA256 [--approved-option KEY]] [--urgent] "
         "[--by 2h] [--needs-signature] [--from-mail <id>] [--json]\n"
         "        ameesh decide <id> <option | \"free text\"> "
         "[--key FILE [--as NAME] [--accord AGENT#SEQ|grant:ID] | --signed] [--json]\n"
         "        ameesh decide batch --key FILE [--as NAME] "
         "(--grant ID --message AGENT#SEQ | --accord AGENT#SEQ [--accord …]) [--json]\n"
         "        ameesh decide reclassify <id> key-provenance\n"
         "        ameesh decide device enroll --public-key B64 --credential-id ID "
         "(--lot ID | --new-lot TITLE)\n"
         "        ameesh decide device revoke <sha256 fingerprint>\n"
         "        ameesh decide device answer-key (init|show) --key-file PATH "
         "--human human:NAME\n"
         "        ameesh decide delegations [--human human:NAME] [--since 7d] [--json]\n"
         "        ameesh decide withdraw <id> [--why \"…\"] [--json]\n"
         "        ameesh decide mark-delegable <id> [--note \"…\"] [--json]\n"
         "        ameesh decide repair-forward <id> [--json]\n"
         "        ameesh decide show <id> [--json]\n"
         "        ameesh decide export <id> [--json]")


def _decision_id(text) -> int | None:
    value = str(text or "").strip()
    value = value[1:] if value.startswith("#") else value
    return int(value) if value.isdigit() else None


def _dump(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _open(cfg: Config):
    return db_mod.open_db(cfg)


def _parser(prog: str) -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog=prog, description=__doc__,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)


def cmd_ask(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide ask")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--lot", default=None, help="open work item: number or unique reference")
    target.add_argument("--new-lot", default=None, help="create the work item (assigned to the requester)")
    parser.add_argument("--parent-lot", default=None,
                        help="project fallback for --new-lot; default: the source mail's lot")
    parser.add_argument("--from-mail", type=int, default=None, metavar="ID",
                        help="L233: the mail in which you wrote this decision in prose "
                             "(its lot is the default --lot)")
    parser.add_argument("--question", required=True,
                        help="the question; `-` reads it from standard input")
    parser.add_argument("--option", action="append", default=[], metavar="KEY=LABEL")
    parser.add_argument("--approved-sha256", "--approved-checksum",
                        dest="approved_sha256", action="append", default=[],
                        metavar="SHA256",
                        help="#10946: full SHA-256 checksum explicitly approved by the "
                             "owner's answer. Attached to the affirmative option named by "
                             "--approved-option (default: --recommend, or the sole option) "
                             "as signed approved_sha256, never to the request as a whole")
    parser.add_argument("--approved-option", default=None, metavar="KEY",
                        help="#10946: option that carries --approved-sha256 (default: "
                             "--recommend, or the sole option)")
    parser.add_argument("--recommend", default=None, metavar="KEY")
    parser.add_argument("--why", default=None, help="why this recommendation")
    parser.add_argument("--urgent", action="store_true")
    parser.add_argument("--by", default=None,
                        help="deadline: 30m, 2h, 1d, 18:00 or \"2026-10-12 09:00\" "
                             "(default: one business day in recipient timezone)")
    parser.add_argument("--domain", default="decision", help="configured validation authority domain")
    parser.add_argument("--category", default=None,
                        help="#11408: on a lot covered by a signed programme, the owner "
                             "category (courante, prod, depense, publication, donnees, securite, "
                             "vie-privee); any other question goes to the pilot")
    parser.add_argument("--issue", action="append", default=[], help="related issue URL (repeatable)")
    parser.add_argument("--key-provenance", action="store_true",
                        help="#7631: the decision concerns the owner key or a provenance "
                             "attestation (never covered by a standing approval)")
    parser.add_argument("--needs-signature", action="store_true",
                        help="production or irreversible action: signed answer required")
    parser.add_argument("--supersedes", type=int, metavar="ID",
                        help="replace an answered decision upon this signed answer, or "
                             "withdraw a pending decision of the same requester atomically "
                             "with this new request (no option)")
    parser.add_argument("--supersedes-option", metavar="KEY",
                        help="exact approval option that effects the replacement of an "
                             "answered decision")
    parser.add_argument("--external", default=None, metavar="JSON",
                        help="#9833: strict read-only GitHub predicate that can close this "
                             "request with its evidence URL, e.g. "
                             "'{\"connector\":\"github\",\"kind\":\"label\","
                             "\"repo\":\"acme/web\",\"issue\":42,\"label\":\"ready\","
                             "\"option\":\"a\"}' (the project must configure "
                             "validations.external_evidence with a route, admitted "
                             "labels and personal GitHub identities)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if os.environ.get(CHAT_ENV):
        raise DecisionError("the chat relays the owner's requests to orchestrators; "
                            "it does not file decision requests")
    external = None
    if args.external:
        try:
            external = json.loads(args.external)
        except ValueError as exc:
            raise DecisionError("--external: invalid JSON (%s)" % exc) from exc
    if args.question.strip() == "-":
        # #10321 : même convention que `work add --body -` et `send <dest> -`
        from . import cli
        args.question, error = cli._stdin_body("question")
        if error:
            raise DecisionError(error)
    due = parse_due(args.by) if args.by else None
    db = _open(cfg)
    try:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok:
            raise DecisionError(
                "unbound requester (%s): a decision request is filed by an agent, "
                "whose identity is set by the runner (AGENT_MAIL_NAME)"
                % (binding.reason or "no identity"))
        view = ask(cfg, db, requester=binding.name, question=args.question,
                   options=args.option, lot=args.lot, new_lot=args.new_lot,
                   recommend=args.recommend, why=args.why, urgent=args.urgent, due_ts=due,
                   needs_signature=args.needs_signature, source_mail=args.from_mail,
                   key_provenance=args.key_provenance, external=external,
                   parent_lot=args.parent_lot, domain=args.domain, issue_links=args.issue,
                   category=args.category,
                   supersedes=args.supersedes, supersedes_option=args.supersedes_option,
                   approved_checksums=args.approved_sha256,
                   approved_option=args.approved_option)
    finally:
        db.close()
    if args.json:
        _dump(view)
        return 0
    print("decision #%d requested from %s%s — work item #%s \"%s\": %s" % (
        view["id"], _owner_label(view["owner"]),
        " (%s)" % {"lot": "responsible of the work item's plan entry", "agent": "your responsible",
                   "assigne": "responsible of the work item's assignee",
                   "defaut": "default human for alerts",
                   "humain_unique": "only declared human"}.get(view["owner_source"], "")
        if view["owner_source"] else "",
        view["lot"], view.get("lot_title") or "", view.get("lot_state")))
    print("deadline %s%s%s; the owner is notified, and reminded at the deadline." % (
        (view.get("validation") or {}).get("due_local") or _local(view["due_ts"]), " · URGENT" if view["urgent"] else "",
        " · SIGNED answer required" if view["needs_signature"] else ""))
    if view.get("external"):
        print("external evidence can close it: %s"
              % validations.external_text(view["external"]))
    print("The answer will be delivered to you by mail (it wakes you up): do not wait in "
          "a loop, end your turn. Withdraw the request: ameesh decide withdraw %d"
          % view["id"])
    print("Requests are grouped for the owner's next presence session: one filed outside "
          "their presence waits until then — split your work around that wait.")
    return 0


def cmd_answer(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide")
    parser.add_argument("id")
    parser.add_argument("answer", nargs="+", help="an option, or free text")
    proof = parser.add_mutually_exclusive_group()
    proof.add_argument("--key", default=None,
                       help="owner private key: signs the answer (ameesh approve)")
    proof.add_argument("--signed", action="store_true",
                       help="the answer is already signed (ameesh approve --action decision "
                            "--hash …): find and consume it")
    parser.add_argument("--as", dest="as_name", default=None,
                        help="name of the owner key in the registry (default: your name)")
    parser.add_argument("--accord", default=None, metavar="AGENT#SEQ|grant:ID",
                        help="#7631: the human's avatar signs with --key on this accord "
                             "(the go in the journal, or grant:ID for a standing "
                             "approval of decision-sign; #7684)")
    parser.add_argument("--delegation", action="store_true",
                        help="sign an eligible staging migration, or a free decision the "
                             "pilot marked delegable (#11513), under delegation")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    decision_id = _decision_id(args.id)
    if decision_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    if args.as_name and not args.key:
        print("--as only makes sense with --key", file=sys.stderr)
        return 2
    db = _open(cfg)
    try:
        accord = parse_accord(args.accord)
        signer = None
        if args.delegation:
            if accord is not None or not args.key:
                raise DecisionError("--delegation requires --key and excludes --accord")
            who, signer = delegated_answerer(cfg, db)
        elif accord is not None:
            who, signer = avatar_answerer(cfg, db, accord)
        else:
            who = answering_human(cfg, db)
        result = answer(cfg, db, decision_id, " ".join(args.answer), human=who.human,
                        channel=who.channel, key_path=args.key, approver=args.as_name,
                        signed=args.signed, signer=signer)
    finally:
        db.close()
    if args.json:
        _dump(result)
        return 0
    if result.get("followup"):
        print("late response recorded; decision #%d remains unchanged; "
              "new decision #%d (contradicts)" % (decision_id, result["followup"]))
        return 0
    if result.get("followup_pending"):
        print("late response recorded; decision #%d remains unchanged; "
              "contradictory follow-up pending" % decision_id)
        return 0
    if result.get("late_recorded"):
        print("late response recorded; decision #%d remains unchanged" % decision_id)
        return 0
    view, answer_ = result["decision"], result["decision"]["answer"]
    replayed = bool(result.get("replayed"))
    print("decision #%d: %s from %s (%s): %s\"%s\"" % (
        view["id"], "identical answer replayed (already recorded)" if replayed
        else "answer recorded", answer_["by"], CHANNEL_LABELS[answer_["channel"]],
        "option %s — " % answer_["option"] if answer_.get("option") else "", answer_["text"]))
    signer = answer_.get("signer") or {}
    if signer.get("by") == SIGNED_BY_AVATAR:
        accord = signer.get("accord") or {}
        print("signed by avatar %s for %s, accord %s" % (
            signer.get("agent"), answer_["by"], "grant #%s" % accord["grant"]
            if "grant" in accord else "%s#%s" % (accord.get("agent"), accord.get("seq"))))
    lot = result["lot"]
    if lot.get("moved"):
        print("work item #%s: returns to %s" % (lot["lot"], lot["state"]))
    elif lot.get("lot") is not None and lot.get("state"):
        print("work item #%s: stays in %s%s" % (lot["lot"], lot["state"],
                                           " (%d other decision(s) pending)"
                                           % lot["others"] if lot.get("others") else ""))
    if result.get("message_id"):
        if replayed and result.get("mail_sent"):
            print("answer mail sent now (message #%d): the missing reply is delivered"
                  % result["message_id"])
        elif replayed:
            print("answer mail already present (message #%d): nothing sent twice"
                  % result["message_id"])
        else:
            print("answer delivered to %s (message #%d): it wakes them up"
                  % (view["requester"], result["message_id"]))
    if result.get("warning"):
        print("warning: %s" % result["warning"], file=sys.stderr)
    return 0


def _grant_id(text) -> int:
    value = str(text or "").strip()
    if value.startswith("grant:"):
        value = value[len("grant:"):]
    value = value.lstrip("#")
    if not value.isdigit() or int(value) <= 0:
        raise DecisionError("--grant: a positive grant id expected, not %r" % text)
    return int(value)


def cmd_batch(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide batch")
    parser.add_argument("--key", default=None,
                        help="owner private key: signs each answer (ameesh approve); "
                             "never printed or copied")
    parser.add_argument("--as", dest="as_name", default=None,
                        help="name of the owner key in the registry (default: your name)")
    parser.add_argument("--grant", default=None, metavar="ID",
                        help="#10681: existing decision-sign grant covering the batch "
                             "(never created here); requires --message")
    parser.add_argument("--message", default=None, metavar="AGENT#SEQ",
                        help="the human's authenticated grouped choices message "
                             "(`go batch <id>=<option> …`) in the avatar's own journal")
    parser.add_argument("--accord", action="append", default=[],
                        metavar="AGENT#SEQ|grant:ID",
                        help="individual go of the human in the avatar's journal, one "
                             "per decision in order (`--accord A#12 --accord A#13`), "
                             "or `grant:ID` with --message")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.as_name and not args.key:
        print("--as only makes sense with --key", file=sys.stderr)
        return 2
    grant = None
    individual: list[dict] = []
    for text in args.accord:
        parsed = parse_accord(text)
        if "grant" in parsed:
            if grant is not None or individual:
                raise DecisionError("--accord: give either one grant or individual "
                                    "accords, not both")
            grant = int(parsed["grant"])
        else:
            if grant is not None:
                raise DecisionError("--accord: give either one grant or individual "
                                    "accords, not both")
            individual.append(parsed)
    if args.grant is not None:
        if grant is not None or individual:
            raise DecisionError("--grant and --accord are exclusive: cite the existing "
                                "mandate or individual accord entries, not both")
        grant = _grant_id(args.grant)
    message = None
    if args.message is not None:
        parsed = parse_accord(args.message)
        if "grant" in parsed:
            raise DecisionError("--message expects a conversation reference AGENT#SEQ, "
                                "not a grant")
        message = parsed
    if grant is not None:
        if message is None:
            raise DecisionError("--grant requires --message AGENT#SEQ: the human's "
                                "explicit grouped choices message in the avatar's own "
                                "conversation journal")
    else:
        if not individual:
            raise DecisionError("give either --grant ID --message AGENT#SEQ or at least "
                                "one --accord AGENT#SEQ")
        if message is not None:
            raise DecisionError("--message accompanies --grant only; without a grant, "
                                "cite each individual go with --accord AGENT#SEQ")
    db = _open(cfg)
    try:
        human, agent = batch_avatar(cfg, db)
        result = batch(cfg, db, human=human, agent=agent, key_path=args.key,
                       grant=grant, message=message, accords=individual,
                       approver=args.as_name)
    finally:
        db.close()
    if args.json:
        _dump(result)
        return 0 if result.get("ok") else 1
    auth = ("grant #%d" % grant if grant is not None
            else "individual accords (%d)" % len(individual))
    print("decision batch: %d choice(s), avatar %s for %s, %s" % (
        len(result["ordered"]), agent, human, auth))
    for row in result.get("results") or ():
        print("  decision #%d: option %s%s — approval #%s, signed by avatar" % (
            row["decision"], row["option"],
            " (identical answer replayed)" if row.get("replayed") else "",
            row.get("approval_id") or "?"))
    if result.get("stopped"):
        stop = result["stopped"]
        print("stopped at position %d: decision #%d option %s: %s" % (
            stop["position"], stop["decision"], stop["option"], stop["error"]),
            file=sys.stderr)
        return 1
    print("ordered list and exact options bound in each proof: %s"
          % str(result["list_digest"])[:16])
    return 0


def cmd_mark_delegable(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide mark-delegable")
    parser.add_argument("id")
    parser.add_argument("--note", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    decision_id = _decision_id(args.id)
    if decision_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    db = _open(cfg)
    try:
        result = mark_delegable(cfg, db, decision_id, note=args.note)
    finally:
        db.close()
    if args.json:
        _dump(result)
        return 0
    print("decision #%d marked delegable to %s (§10, #%s), event #%s; the delegate signs "
          "the recommended option" % (decision_id, result["signer"], result["delegation"],
                                      result["event"]))
    return 0


def cmd_withdraw(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide withdraw")
    parser.add_argument("id")
    parser.add_argument("--why", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    decision_id = _decision_id(args.id)
    if decision_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    db = _open(cfg)
    try:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok or os.environ.get(CHAT_ENV):
            raise DecisionError("only the agent that requested the decision can withdraw it (agent "
                                "identity required)")
        result = withdraw(cfg, db, decision_id, requester=binding.name, why=args.why)
    finally:
        db.close()
    if args.json:
        _dump(result)
        return 0
    lot = result["lot"]
    print("decision #%d withdrawn%s" % (
        result["decision"]["id"],
        "; work item #%s %s %s" % (lot["lot"], "returns to" if lot.get("moved") else "stays in",
                              lot["state"]) if lot.get("state") else ""))
    return 0


def cmd_repair_forward(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide repair-forward")
    parser.add_argument("id", type=int)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    db = _open(cfg)
    try:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok:
            raise DecisionError("repair-forward requires an agent identity")
        try:
            result = storage.of(db).decisions.repair_forward(args.id, actor=binding.name)
        except ValueError as exc:
            raise DecisionError(str(exc)) from None
    finally:
        db.close()
    if args.json:
        _dump(result)
    elif result.get("copy_already_withdrawn"):
        print("decision #%d restored to pending; copy #%d was already withdrawn (kept)" %
              (result["decision"], result["withdrawn_copy"]))
    else:
        print("decision #%d restored to pending; copy #%d withdrawn" %
              (result["decision"], result["withdrawn_copy"]))
    return 0


def cmd_export(cfg: Config, argv: list[str]) -> int:
    from . import prod_go
    parser = _parser("ameesh decide export")
    parser.add_argument("id", type=int)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    db = _open(cfg)
    try:
        result = prod_go.export_proof(cfg, db, args.id)
    except (prod_go.ProdGoError, prod_go.mechanics.MechanicsError) as exc:
        raise DecisionError(str(exc)) from exc
    finally:
        db.close()
    _dump(result)
    return 0


def cmd_delegations(cfg: Config, argv: list[str]) -> int:
    """#11711 : le mandat de l'avatar délégué et les signatures déléguées."""
    from . import mandates, stagnation
    parser = _parser("ameesh decide delegations")
    parser.add_argument("--human", default=None,
                        help="the approver (default: the delegated signer's human)")
    parser.add_argument("--since", default="7d")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        since = time.time() - stagnation.parse_duration(args.since)
    except stagnation.StaleError as exc:
        raise DecisionError("--since: %s" % exc) from exc
    human = args.human
    if human is None:
        role, _decision = delegated_signer_policy(cfg)
        human = avatar_human(cfg, role)
    elif not human.startswith("human:"):
        human = "human:" + human
    db = _open(cfg)
    try:
        try:
            state = mandates.effective(cfg, db, human) if human else None
            unreadable = None
        except mandates.MandateError as exc:
            state, unreadable = None, str(exc)
        listed = mandates.delegated_signatures(db, since_ts=since)
    finally:
        db.close()
    if args.json:
        _dump({"approver": human, "mandate": state, "mandate_error": unreadable,
               "delegations": listed})
        return 0
    if state is None:
        print("mandate of %s: %s (delegation refused)" % (human or "?", unreadable
                                                          or "no approver"))
    else:
        end = ("until %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(
            float(state["not_after"]))) if state["not_after"] is not None else "no end")
        print("mandate of %s: %s, families %s, %s, seq %d%s" % (
            human, state["state"], ", ".join(state["families"]) or "none", end,
            state["seq"], " (canon alone)" if state["seq"] == 0 else ""))
    if not listed:
        print("no delegated signature since %s" % args.since)
    for entry in listed:
        print("  #%s %s  option %s  %s  by %s — %s" % (
            entry["decision"], time.strftime("%Y-%m-%d %H:%M", time.localtime(
                float(entry["date"] or 0))), entry["option"] or "-", entry["family"],
            entry["signer"] or "?", entry["motif"]))
    return 0


def cmd_show(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide show")
    parser.add_argument("id")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    decision_id = _decision_id(args.id)
    if decision_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    db = _open(cfg)
    try:
        view = get(db, decision_id)
        if view is None:
            raise DecisionError("decision #%s not found" % args.id)
        proof = verify_proof(db, view) if (view.get("answer") or {}).get("proof") else None
    finally:
        db.close()
    if proof is not None:
        view["proof_check"] = {"ok": proof[0], "detail": proof[1]}
    if args.json:
        _dump(view)
        return 0
    now = time.time()
    for line in format_view(view, now):
        print(line)
    if view["state"] == "answered":
        answer_ = view.get("answer") or {}
        print("      exact text: \"%s\"" % (answer_.get("text") or ""))
    if proof is not None:
        print("      proof: %s — %s" % ("VALID" if proof[0] else "INVALID", proof[1]))
    return 0


def cmd_reclassify(cfg: Config, argv: list[str]) -> int:
    parser = _parser("ameesh decide reclassify")
    parser.add_argument("id")
    parser.add_argument("cls", choices=["key-provenance"])
    args = parser.parse_args(argv)
    decision_id = _decision_id(args.id)
    if decision_id is None:
        print(USAGE, file=sys.stderr)
        return 2
    db = _open(cfg)
    try:
        if agent_session_reason(cfg, db) is None:
            actor = current_human()
        else:
            name = session_agent(cfg, db)
            if not (name and avatar_human(cfg, name)):
                raise DecisionError("refused: only a human or a human's declared avatar "
                                    "reclassifies a decision request")
            actor = name
        reclassify_key_provenance(cfg, db, decision_id, actor=actor)
    finally:
        db.close()
    print("decision #%d: owner key or provenance — only the human's go in the journal "
          "covers its signature" % decision_id)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    command, rest = argv[0], argv[1:]
    cfg = config_mod.load()
    try:
        if command == "validation-history":
            return validations.main(cfg, rest)
        if command == "ask":
            return cmd_ask(cfg, rest)
        if command == "withdraw":
            return cmd_withdraw(cfg, rest)
        if command == "mark-delegable":
            return cmd_mark_delegable(cfg, rest)
        if command == "repair-forward":
            return cmd_repair_forward(cfg, rest)
        if command == "export":
            return cmd_export(cfg, rest)
        if command == "show":
            return cmd_show(cfg, rest)
        if command == "delegations":
            return cmd_delegations(cfg, rest)
        if command == "batch":
            return cmd_batch(cfg, rest)
        if command == "reclassify":
            return cmd_reclassify(cfg, rest)
        if command == "device":
            # #11666 : clé d'appareil de décision (enroll, revoke)
            from . import decision_device
            return decision_device.main(cfg, rest)
        if _decision_id(command) is not None:
            return cmd_answer(cfg, argv)
        print(USAGE, file=sys.stderr)
        return 2
    except DecisionError as exc:
        print(str(exc) if str(exc).startswith("refus") else "refused: %s" % exc,
              file=sys.stderr)
        return 1
    except db_mod.SchemaMissing as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.Unavailable as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

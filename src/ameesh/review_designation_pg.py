# SPDX-License-Identifier: AGPL-3.0-only
"""#1617 — the Postgres port of the reviewer designation at freeze.

`review_designation` does the **selection** without any I/O; this module is the
real `Port`: it reads the lot's milestones, re-reads the idempotent mark of the
freeze and writes the designation in **one** transaction (lock of the lot row,
mark in the journal, mails in the mailbox). A reviewer mail is a `request`
linked to the lot (#2478): the reviewer's runner opens a turn on it, once
per head (#2495: a reviewer already holding a request for this head, or an
unread one naming none, gets no second mail); the capacity notification to the
pilot stays a `notify`. The readable thread is
written only after the commit (`mail.send(..., after_commit=…)`, pattern #315
of `deep_analysis`): a cancelled send leaves no trace in the external thread.

Two uses, depending on who holds the transaction:

- **at freeze** (narrow hook of #1467): the port is built on the milestone's
  open transaction — `PgPort(tx, after_commit=threads)`; `commit` opens no
  transaction, writes into the milestone's one, and the caller drains `threads`
  after its commit;
- **outside the hook** (recovery, CLI): `PgPort(db)` — `commit` opens its own
  transaction, locks the lot, then drains the thread itself after the commit.

The mark is a row of the lot journal, prefixed by the lot and the milestone:
`review-designation:<lot>:<freeze>: {json}`. It carries the state, the required
number, the reviewers, the exact SHA, the authors of the frozen content and the
mails it deposited (`sent`); `recorded` re-reads it as-is, so the same freeze
replayed returns the recorded
designation without a second mail. A new freeze is another mark: the old one no
longer counts, and the port refuses to write for a freeze that is no longer the
latest (`StaleFreeze`) — no return to an old head. A **forced** replay (#2487)
writes a newer mark over a reported one, but still checks what already left for
the same freeze: a review request or waiting notice already deposited is not
sent again (#2541). That evidence is durable: the mark records the mails it
deposited, the journal is not purged with the mailbox, and recipients are
compared as primary names, so an alias matches the resolved name the mailbox
holds (#2557).

#7891: a re-freeze updates the current designation (freeze, head and delta)
without another mail to a seat still awaiting its first opinion. This is read
under the lot lock, independently of whether its first request was displayed.
A verdict not carried to the new head needs one delta request, and a new seat
always needs its initial request. The append-only journal keeps the history.

#6641: when a new head needs a request, the mailbox atomically replaces its
earlier automatic request only while unread and never reserved for display.
The message keeps its queue age; a lot event records both heads. Read requests
remain untouched. Manual requests share this lock and refuse pending requests
or a verdict already recorded by that reviewer on the requested head.

#6661 (M2 of study #6650): the mark may carry a `risk_trace`, the class the
policy reader computed at this freeze, where the required count came from
(policy, canon lowering, pilot floor), the exact policy commit and source, and
the exact freeze and base. It is an observation for the model evaluation: no
gate reads it, it changes neither the count nor the families. A mark without
it (N-1 writer) or a carried mark reads as an unknown class, never a guess.
"""
from __future__ import annotations

import json
from typing import Mapping, Optional, Sequence

from . import mail, plan_git, registry, storage
from .review_designation import (DESIGNATED, REQUEST_KIND, WAITING,
                                 DesignationError, StaleFreeze, covering_request)

#: prefix of the journal marks: `<prefix><lot>:<milestone>: <json>`
MARK_PREFIX = "review-designation:"
#: the sender of automatic mails: the registry's machine identity
SENDER = "ameesh"
#: milestones re-read to find the latest freeze (wide: the lot's whole timeline)
MILESTONES = 200


def mark_prefix(lot: int, freeze_id: int) -> str:
    """The exact prefix of a freeze's mark: the lot and the milestone, together.

    Both are in the prefix so that `events_noted` returns only the marks of
    **this** freeze: `review-designation:3:12:` confuses neither lot 3 freeze 1
    with freeze 12, nor two lots."""
    return "%s%d:%d:" % (MARK_PREFIX, int(lot), int(freeze_id))


#: #8118 : la marque d'un regel à relecteurs inchangés. Elle n'est **pas** une
#: désignation : les sièges sont gardés, une seule demande de delta part par
#: relecteur, et la marque dit qu'aucune sélection n'a été rejouée.
CONTINUED_PREFIX = "review-designation-continued:"
#: schéma de la charge de cette marque
CONTINUED_SCHEMA = "ameesh-review-designation-continued/1"


def continued_mark_prefix(lot: int, freeze_id: Optional[int] = None) -> str:
    """Le préfixe des marques de continuation, pour un gel ou pour le lot."""
    if freeze_id is None:
        return "%s%d:" % (CONTINUED_PREFIX, int(lot))
    return "%s%d:%d:" % (CONTINUED_PREFIX, int(lot), int(freeze_id))


def frozen_target_tip(db, lot: int, freeze_id: int) -> str:
    """#10413 (R4) : la pointe de la cible figée pour le gel `freeze_id`, ou "".

    La **première** marque du gel (désignation ou continuation) qui porte
    `target_tip` la fige : une redésignation, une continuation ou un reseat
    ultérieurs la réutilisent, même si la cible a avancé depuis (avis cx2 et
    dev3 sur 81fcb831152c). Une marque illisible ne fournit rien."""
    patterns = ["%s%d:%d:%%" % (prefix, int(lot), int(freeze_id))
                for prefix in (MARK_PREFIX, CONTINUED_PREFIX)]
    rows = db.query(
        "SELECT note FROM work_item_events WHERE work_item_id = %s"
        " AND (note LIKE %s OR note LIKE %s) ORDER BY id",
        (int(lot), patterns[0], patterns[1]))
    for row in rows or ():
        _, separator, payload = str(row.get("note") or "").partition(": ")
        if not separator:
            continue
        try:
            mark = json.loads(payload)
        except ValueError:
            continue
        if isinstance(mark, Mapping):
            tip = plan_git.full_commit_id(mark.get("target_tip"))
            if tip:
                return tip
    return ""


def continued_mark_note(lot: int, freeze: Mapping, *, reviewers,
                        required: int, sent=(), previous: Optional[Mapping] = None,
                        why: str = "", authors=(), policy_ref: str = "",
                        base: str = "", unknown_authors=(),
                        canon_lowering: Optional[int] = None,
                        canon_lowering_lowered: Optional[bool] = None,
                        target_tip: str = "") -> str:
    """La ligne de journal d'un regel sans nouvelle désignation (#8118).

    Elle nomme le gel, les sièges gardés, la tête précédente et les demandes
    réellement déposées : un rejeu la relit au lieu de remailler.
    `canon_lowering` (#10343) : le plancher de baisse du canon compté à ce
    regel, relu par la porte (`canon_lowering.designated_floor`)."""
    freeze = dict(freeze or {})
    payload = {
        "schema": CONTINUED_SCHEMA,
        "state": DESIGNATED,
        "lot": int(lot),
        "freeze": {"id": int(freeze.get("id") or 0),
                   "sha": str(freeze.get("sha") or "").strip().lower()},
        "previous": {"id": int((previous or {}).get("id") or 0),
                     "sha": str((previous or {}).get("sha") or "").strip().lower()},
        "required": int(required),
        "reviewers": [{"name": str((row or {}).get("name") or ""),
                       "family": str((row or {}).get("family") or "")}
                      for row in reviewers or ()],
        "sent": [dict(entry or {}) for entry in sent or ()],
        "missing": 0,
        "continued": True,
        "why": str(why or ""),
        "authors": [dict(row) for row in authors or ()],
        "policy_ref": str(policy_ref or ""),
        "base": str(base or ""),
        "unknown_authors": [str(name) for name in unknown_authors or ()],
    }
    tip = plan_git.full_commit_id(target_tip)
    if tip:
        # #10413 (R4) : la pointe figée du gel, comme la marque de désignation
        payload["target_tip"] = tip
    if canon_lowering is not None:
        payload["canon_lowering"] = int(canon_lowering)
    if canon_lowering_lowered is not None:
        payload["canon_lowering_lowered"] = bool(canon_lowering_lowered)
    return "%s%d:%d: %s" % (CONTINUED_PREFIX, int(lot),
                            int(freeze.get("id") or 0),
                            json.dumps(payload, ensure_ascii=False, sort_keys=True))


def continued_mark_of(note: str) -> Optional[dict]:
    """La continuation portée par une ligne de journal, ou None.

    Une marque illisible est refusée, jamais interprétée."""
    text = str(note or "")
    if not text.startswith(CONTINUED_PREFIX):
        return None
    _head, separator, payload = text.partition(": ")
    if not separator:
        raise DesignationError("unreadable review continuation mark: %r" % text[:120])
    try:
        found = json.loads(payload)
    except ValueError as exc:
        raise DesignationError(
            "unreadable review continuation mark: %s" % exc) from exc
    if (not isinstance(found, dict)
            or not isinstance(found.get("freeze"), dict)
            or not isinstance(found.get("reviewers"), list)):
        raise DesignationError("incomplete review continuation mark: %r" % text[:120])
    return found


#: #6365 : la preuve structurée de la base d'une marque, écrite par le port
#: dans `work_item_events.evidence` ; aucune écriture à texte libre ne la pose
#: (`work note --actor ameesh` copie le texte, jamais la preuve).
BASE_EVIDENCE_SCHEMA = "ameesh-review-designation-base/1"


def base_evidence(lot: int, freeze_id: int, sha: str, base: str) -> dict:
    """La preuve de la base du delta désigné pour ce gel (#6365)."""
    return {"schema": BASE_EVIDENCE_SCHEMA, "lot": int(lot),
            "freeze": int(freeze_id), "sha": str(sha or "").strip().lower(),
            "base": str(base or "").strip().lower(), "actor": SENDER}


#: #6661 : le schéma de la trace du risque au gel (`risk_trace` de la marque)
RISK_TRACE_SCHEMA = "ameesh-review-designation-risk/1"
#: la valeur d'une classe, d'un compte ou d'une source qu'aucune trace ne prouve
UNKNOWN = "unknown"


def _count(value) -> Optional[int]:
    """Un compte d'avis lu tel quel (0, 1, 2…), ou None s'il n'est pas prouvé."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _risk_trace(trace: Optional[Mapping], *, freeze_id: int, sha: str,
                base: str) -> Optional[dict]:
    """La trace normalisée écrite dans la marque (#6661), ou None sans trace.

    Le gel et la base viennent du port, pas de l'appelant : la trace nomme la
    tête et la base que la marque désigne réellement, complètes ou vides. Un
    compte absent reste absent (`None`), jamais 0."""
    if not isinstance(trace, Mapping):
        return None
    policy = trace.get("policy") if isinstance(trace.get("policy"), Mapping) else {}
    sources = (trace.get("required_from")
               if isinstance(trace.get("required_from"), Mapping) else {})
    return {
        "schema": RISK_TRACE_SCHEMA,
        "risk": str(trace.get("risk") or "").strip().lower(),
        "required_from": {key: _count(sources.get(key))
                          for key in ("policy", "canon_lowering", "floor")},
        "policy": {key: str(policy.get(key) or "").strip()
                   for key in ("ref", "commit", "source")},
        "freeze": {"id": int(freeze_id), "sha": plan_git.full_commit_id(sha)},
        "base": plan_git.full_commit_id(base),
        # #10343 : None (absent) quand l'écrivain ne le disait pas
        "canon_lowering_lowered": (trace.get("canon_lowering_lowered")
                                   if isinstance(trace.get("canon_lowering_lowered"),
                                                 bool) else None),
    }


def risk_trace_of(mark: Optional[Mapping]) -> Optional[dict]:
    """La trace du risque d'une marque de gel lue, pour le rapport (#6661).

    Rend None sans marque. Sinon `quality` dit d'où vient la classe :
    `recorded` (trace écrite au gel), `absent` (marque d'un écrivain N-1) ou
    `carried` (verdicts reportés : aucune politique relue à ce gel). Les deux
    derniers donnent `risk: unknown` ; un quorum n'est jamais retraduit en
    classe (un plancher explicite donne 2 avis à un lot léger)."""
    if not isinstance(mark, Mapping):
        return None
    freeze = mark.get("freeze") if isinstance(mark.get("freeze"), Mapping) else {}
    try:
        freeze_id = int(freeze.get("id") or 0)
    except (TypeError, ValueError):
        freeze_id = 0
    trace = mark.get("risk_trace")
    if mark.get("state") == "carried" or not isinstance(trace, Mapping) \
            or trace.get("schema") != RISK_TRACE_SCHEMA:
        return {"quality": "carried" if mark.get("state") == "carried" else "absent",
                "risk": UNKNOWN, "required": _count(mark.get("required")),
                "required_from": {}, "policy": {"ref": str(mark.get("policy_ref") or "")},
                "freeze": {"id": freeze_id,
                           "sha": plan_git.full_commit_id(freeze.get("sha"))},
                "base": plan_git.full_commit_id(mark.get("base"))}
    found = trace.get("freeze") if isinstance(trace.get("freeze"), Mapping) else {}
    out = _risk_trace(trace, freeze_id=freeze_id, sha=found.get("sha"),
                      base=trace.get("base"))
    out.pop("schema")
    out["risk"] = out["risk"] or UNKNOWN
    return dict(out, quality="recorded", required=_count(mark.get("required")))


def designation_of(note: str) -> Optional[dict]:
    """The designation carried by a journal row, or None if it is not a mark.
    An unreadable mark is refused, never interpreted: we do not send a second
    mail on a doubt."""
    text = str(note or "")
    if not text.startswith(MARK_PREFIX):
        return None
    _, separator, payload = text.partition(": ")
    if not separator:
        raise DesignationError("unreadable review designation mark: %r" % text[:120])
    try:
        found = json.loads(payload)
    except ValueError as exc:
        raise DesignationError(
            "unreadable review designation mark: %s" % exc) from exc
    if not isinstance(found, dict) or found.get("state") not in (DESIGNATED, WAITING) \
            or not isinstance(found.get("freeze"), dict):
        raise DesignationError("incomplete review designation mark: %r" % text[:120])
    return found


def _mark_author(author) -> dict:
    """One author of the frozen content, with its proof trace when it has one.

    `proof: turn-journal` and `fallback_commits` are written only for an author
    admitted by the #2721 fallback (a rewritten or pre-hook commit): the mark
    keeps which commits relied on the commit's turn journal, so the decision is
    auditable without pretending they carry an exact receipt."""
    row = {"name": str((author or {}).get("name") or ""),
           "family": str((author or {}).get("family") or "")}
    families = (author or {}).get("families")
    if isinstance(families, (list, tuple, set, frozenset)):
        values = [str(value).strip() for value in families if str(value or "").strip()]
        if values:
            # #3584 : la marque garde tout l'ensemble prouvé, pas la seule
            # réduction ambiguë à "".
            row["families"] = values
    proof = str((author or {}).get("proof") or "").strip()
    if proof:
        row["proof"] = proof
        commits = (author or {}).get("fallback_commits")
        if isinstance(commits, (list, tuple)):
            row["fallback_commits"] = [str(commit) for commit in commits]
    return row


def _mark_note(lot: int, freeze_id: int, *, state: str, required: int, reviewers,
               missing: int, why: str, authors, policy_ref: str, sha: str,
               sent=(), unknown=(), base: str = "", continued=(),
               previous_freeze: Optional[Mapping] = None,
               risk_trace: Optional[Mapping] = None,
               manual=(), target_tip: str = "") -> str:
    payload = {
        "state": state,
        "required": int(required),
        "reviewers": [{"name": str((r or {}).get("name") or ""),
                       "family": str((r or {}).get("family") or "")}
                      for r in reviewers or ()],
        # #10283 : les sièges désignés à la main qui couvrent un avis de ce
        # gel, gardés à part des sièges automatiques. Le regel suivant les
        # reconduit (`_previous_designees`) et ne les retire jamais comme des
        # noms automatiques.
        "manual": [{"name": str((r or {}).get("name") or ""),
                    "family": str((r or {}).get("family") or "")}
                   for r in manual or ()],
        "missing": int(missing),
        "why": str(why or ""),
        "freeze": {"id": int(freeze_id), "sha": sha},
        "authors": [_mark_author(a) for a in authors or ()],
        # #2864 : la lecture de provenance n'est complète que si elle nomme les
        # commits qu'elle n'a pas pu attribuer. La marque le garde pour que la
        # proposition de relecture échoue fermé sur une lecture partielle.
        "unknown_authors": [str(value) for value in unknown or () if str(value).strip()],
        "policy_ref": str(policy_ref or ""),
        # #2557 : les courriels réellement déposés pour ce gel, en noms
        # primaires. La marque est écrite dans la même transaction qu'eux et
        # survit à une purge de la boîte ; c'est la preuve durable du rejeu.
        "sent": [{"to": str((s or {}).get("to") or ""),
                  "kind": str((s or {}).get("kind") or "notify"),
                  "capacity": bool((s or {}).get("capacity"))}
                 for s in sent or ()],
    }
    if previous_freeze:
        # #7891: the current designation advances even without another mail.
        payload["previous_freeze"] = dict(previous_freeze)
        payload["changes_since_freeze"] = {
            "base": str(previous_freeze.get("sha") or ""), "head": sha}
        payload["review_range"] = {"base": base, "head": sha}
        payload["continued"] = list(continued)
    if base:
        # #6365 : le début du delta désigné ; la porte relit la même plage.
        payload["base"] = base
    tip = plan_git.full_commit_id(target_tip)
    if tip:
        # #10413 (R4) : la pointe de la cible au gel ; la preuve A8 la lit
        # avant `base` (une cible déjà corrigée n'est jamais « rouge avant »).
        payload["target_tip"] = tip
    trace = _risk_trace(risk_trace, freeze_id=freeze_id, sha=sha, base=base)
    if trace is not None:
        # #6661 : observation, sauf `required_from.canon_lowering` que la
        # porte relit quand la conclusion de la désignation manque au journal
        # (#10343, `canon_lowering.designated_floor`).
        payload["risk_trace"] = trace
    return "%s %s" % (mark_prefix(lot, freeze_id),
                      json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _designation(lot: int, freeze_id: int, *, state: str, required: int, reviewers,
                 missing: int, why: str, authors, policy_ref: str, sha: str,
                 unknown_authors=(), manual=()) -> dict:
    """The shape returned by `commit`, the one `apply` passes to its caller."""
    return {
        "state": state,
        "required": int(required),
        "reviewers": [dict(r) for r in reviewers or ()],
        # #10283 : les sièges manuels du gel, distincts des automatiques.
        "manual": [dict(r) for r in manual or ()],
        "missing": int(missing),
        "why": str(why or ""),
        "freeze": {"id": int(freeze_id), "sha": sha},
        "authors": [dict(a) for a in authors or ()],
        "unknown_authors": [str(value) for value in unknown_authors or ()
                            if str(value).strip()],
        "policy_ref": str(policy_ref or ""),
    }


def _primary_name(db, name: str, cache: Optional[dict] = None) -> str:
    """Le nom primaire d'un destinataire, alias résolu (#2557).

    `mail.send` range déjà le nom primaire dans la boîte ; la lecture du rejeu
    doit donc comparer des noms primaires, pas des orthographes. Un nom inconnu
    reste inchangé, comme dans `agent_names.resolve`."""
    text = str(name or "").strip()
    if not text:
        return ""
    if cache is not None and text in cache:
        return cache[text]
    from .agent_names import resolve as resolve_agent_name
    primary = str(resolve_agent_name(
        text, db=db, operation="review_designation.mailbox") or text)
    if cache is not None:
        cache[text] = primary
    return primary


def _designation_payload(payload) -> dict:
    """La charge `review_designation` d'un courrier (objet JSON ou texte)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    found = (payload or {}).get("review_designation") if isinstance(payload, dict) else None
    return found if isinstance(found, dict) else {}


def _sent_review_mails(db, lot: int, freeze_id: int, *, since_ts: float,
                       cache: Optional[dict] = None) -> tuple:
    """Les courriels de désignation déjà partis pour CE gel (#2541, #2557).

    Rend `(destinataires des demandes de relecture, destinataires de l'avis
    d'attente)`, en noms **primaires**. Deux preuves sont lues :

    - la **marque du gel** au journal (`review-designation:…`) : elle est écrite
      dans la même transaction que les courriels et le journal n'est pas purgé
      avec la boîte. Les marques récentes portent la liste `sent` des courriels
      réellement déposés ; une marque `designated` plus ancienne prouve à elle
      seule que les demandes de ses relecteurs sont parties (un destinataire
      inconnu la transformerait en `waiting`, et un envoi en échec annule la
      transaction avec elle) ;
    - la **boîte** (`agent_mailbox`) pour les marques antérieures à #2557 et
      pour l'avis d'attente d'une ancienne marque `waiting`, qui ne nomme pas
      son destinataire.

    Le rejeu forcé écrit une marque plus récente, mais un second réveil du même
    relecteur ou une seconde alerte de capacité ne sont pas des faits nouveaux.
    """
    cache = {} if cache is None else cache
    requests: set = set()
    waiting: set = set()

    def add(recipient, *, request: bool = False, capacity: bool = False) -> None:
        primary = _primary_name(db, recipient, cache)
        if not primary:
            return
        if request:
            requests.add(primary)
        elif capacity:
            waiting.add(primary)

    # 1. les marques du gel : preuve durable, indépendante de la boîte.
    marks = storage.of(db).work.events_noted(
        mark_prefix(lot, freeze_id), float(since_ts), ids=[int(lot)])
    for row in marks or ():
        noted = designation_of((row or {}).get("note"))
        if noted is None:
            continue
        if int((noted.get("freeze") or {}).get("id") or 0) != int(freeze_id):
            continue
        for entry in noted.get("sent") or ():
            if not isinstance(entry, Mapping):
                continue
            add(entry.get("to"),
                request=str(entry.get("kind") or "") == "request",
                capacity=bool(entry.get("capacity")))
        if noted.get("state") == DESIGNATED:
            # Une marque `designated` n'est écrite qu'une fois toutes les
            # demandes déposées : elle prouve leurs destinataires même sans
            # liste `sent` (marques d'avant #2557).
            for reviewer in noted.get("reviewers") or ():
                add((reviewer or {}).get("name"), request=True)

    # 2. la boîte : preuve des marques antérieures à #2557, et de l'avis
    # d'attente d'une marque `waiting` qui ne nomme pas son destinataire.
    rows = db.query(
        "SELECT recipient, kind, payload FROM agent_mailbox"
        " WHERE work_item_id = %s"
        "   AND payload->'review_designation'->>'freeze' = %s"
        " ORDER BY id",
        (str(int(lot)), str(int(freeze_id))))
    for row in rows or ():
        designation = _designation_payload((row or {}).get("payload"))
        if str(designation.get("freeze")) != str(int(freeze_id)):
            continue
        if str((row or {}).get("kind") or "") == "request":
            add((row or {}).get("recipient"), request=True)
        elif str(designation.get("state") or "") == WAITING:
            add((row or {}).get("recipient"), capacity=True)
    return requests, waiting


def _canonical_messages(db, messages, cache: Optional[dict] = None) -> list:
    """Les courriels du port avec leur destinataire en nom primaire (#2557)."""
    cache = {} if cache is None else cache
    out = []
    for message in messages or ():
        row = dict(message or {})
        row["to"] = _primary_name(db, row.get("to"), cache)
        out.append(row)
    return out


def _already_sent(message: Mapping, sent: tuple) -> bool:
    """Ce courrier du rejeu est-il déjà parti pour le même gel (#2541) ?

    `message["to"]` est déjà un nom primaire (`_canonical_messages`)."""
    recipient = str((message or {}).get("to") or "").strip()
    if not recipient:
        return False
    requests, waiting = sent
    if str((message or {}).get("kind") or "") == "request":
        return recipient in requests
    return bool((message or {}).get("capacity")) and recipient in waiting


def _nested_transaction(db) -> bool:
    """True if the `transaction()` block just opened is nested.

    A nested `with` does not commit, psql as well as psycopg: writing there and
    draining the thread would publish traces before the caller's commit (#1775,
    N2 — class B2 of review cx2 on #1617). psql counts **nested** levels
    (`_PsqlTransaction._depth`), psycopg the **total** level
    (`PsycopgDriver._tx_depth`, held with `_tx_lock`: inside our block, it
    counts only our own nesting).
    """
    depth = getattr(db, "_depth", None)
    if depth is not None:
        return bool(depth)
    return int(getattr(db, "_tx_depth", 1) or 0) > 1


class PgPort:
    """The `Port` of `review_designation` on Postgres.

    `db` is a connection (`PgPort(db)`) or an open transaction
    (`PgPort(tx, after_commit=threads)`). In the second case, the caller
    **must** provide `after_commit`: its entries are the thread writes to
    execute after its transaction's commit; the port then opens no transaction
    (no nesting in the `frozen` milestone's one). Built without `after_commit`
    on an open transaction, the port refuses to write (`DesignationError`,
    nothing written): a nested `with` does not commit, so draining the thread
    there would publish it before the caller's commit (#1775, N2).

    `at_freeze` says whether the write happens inside the `frozen` milestone:
    an unknown recipient is then a waiting designation instead of a refusal
    (#1634), because raising would cancel the acquired freeze. It defaults to
    True when `after_commit` is given (the hook's transaction), False when the
    port owns the transaction (a recovery outside the hook keeps the refusal).
    """

    def __init__(self, db, *, sender: str = SENDER, after_commit: Optional[list] = None,
                 at_freeze: Optional[bool] = None, retired: Sequence[str] = ()):
        self.db = db
        self.sender = sender or SENDER
        self.after_commit = after_commit
        self.at_freeze = ((after_commit is not None) if at_freeze is None
                          else bool(at_freeze))
        # #3661 : les sièges de ce gel que le pilote a retirés de la colonne.
        # Une marque `waiting` qui les nomme encore est lue sans eux : ils ne
        # comptent plus comme sièges acquis et ne sont jamais réécrits.
        self.retired = frozenset(str(name or "").strip()
                                 for name in retired or ()) - {""}

    # -- reads ------------------------------------------------------------
    def latest_freeze(self, lot: int) -> Optional[dict]:
        """The latest `frozen` milestone: `{id, sha}`, or None. It alone is
        authoritative — a branch name is not a freeze."""
        row = plan_git.latest_freeze(
            storage.of(self.db).work.milestones(int(lot), MILESTONES))
        if not row:
            return None
        return {"id": int(row["id"]), "sha": str(row.get("sha") or "")}

    def recorded(self, lot: int, freeze_id: int) -> Optional[dict]:
        """The designation already written for **this** freeze, or None.

        Reads the journal mark (the last one of this freeze if several, the
        journal order decides); this is what makes the freeze replayable without
        a second mail. A waiting mark is read without the `retired` seats."""
        return self._unretired(self._recorded_in(self.db, int(lot), int(freeze_id)))

    def previous_review(self, lot: int, freeze_id: int) -> dict:
        """#7442 : previous automatic seats and the author's current freeze note.

        The effective mark (selection or carry, last in journal order) is the
        source. A seat removed from the lot's column is not resurrected. Live
        availability and independence are checked by the pure selection on the
        current candidates, never inferred from this historical family.
        """
        from . import review_designation_activation as activation
        ops = storage.of(self.db).work
        rows = ops.milestones(int(lot), MILESTONES) or []
        current = next((row for row in rows if int(row.get("id") or 0) == freeze_id), {})
        item = ops.get(int(lot)) or {}
        prior = activation._previous_freeze(self.db, lot, freeze_id)
        marked = (activation._effective_mark(
            self.db, lot, int(prior["id"]), since_ts=float(prior.get("at_ts") or 0.0))
            if prior else None)
        return {
            "freeze": dict(prior or {}) if marked else {},
            "reviewers": activation._previous_designees(
                self.db, lot, freeze_id, item.get("reviewers") or ()),
            "reviewed": [str(row.get("actor") or "") for row in rows
                         if prior and row.get("kind") == "verdict"
                         and int(row.get("id") or 0) < freeze_id
                         and activation.rd._same_freeze(row.get("sha"), prior.get("sha"))],
            "blocked": [dict(row) for row in reversed(rows)
                        if prior and row.get("kind") == "verdict"
                        and row.get("verdict") == "blocked"
                        and int(row.get("id") or 0) < freeze_id
                        and activation.rd._same_freeze(row.get("sha"), prior.get("sha"))],
            "note": str(current.get("note") or ""),
        }

    def _unretired(self, shape: Optional[dict]) -> Optional[dict]:
        """A waiting designation without the seats the pilot removed (#3661).

        A final designation is returned as is: only a waiting state is
        retried, and only its seats are counted again as acquired."""
        if not shape or not self.retired or shape.get("state") != WAITING:
            return shape
        rows = shape.get("reviewers") or ()
        kept = [dict(row) for row in rows
                if str((row or {}).get("name") or "").strip() not in self.retired]
        if len(kept) == len(rows):
            return shape
        out = dict(shape)
        out["reviewers"] = kept
        out["missing"] = int(shape.get("missing") or 0) + len(rows) - len(kept)
        return out

    def _freeze_since(self, db, lot: int, freeze_id: int) -> Optional[float]:
        """The `at_ts` of the `frozen` milestone, if it is within the read window.

        A designation mark cannot precede its freeze: bounding the journal read
        to that instant avoids a `LIKE` over the whole journal (#1775, N3)."""
        for row in storage.of(db).work.milestones(int(lot), MILESTONES):
            if int(row["id"]) == int(freeze_id):
                return float(row.get("at_ts") or 0.0)
        return None

    def _recorded_in(self, db, lot: int, freeze_id: int, *,
                     since_ts: Optional[float] = None) -> Optional[dict]:
        if since_ts is None:
            since_ts = self._freeze_since(db, lot, freeze_id)
            if since_ts is None:
                # Milestone outside the read window: bounding it would require
                # re-reading the whole journal, and no write can target a
                # freeze that is no longer the latest (`commit` refuses it).
                return None
        found = None
        found_id = -1
        for row in storage.of(db).work.events_noted(mark_prefix(lot, freeze_id), since_ts):
            noted = designation_of(row.get("note"))
            if noted is None:
                continue
            if int(noted["freeze"].get("id") or 0) != freeze_id:
                raise DesignationError(
                    "review designation mark of lot #%d names freeze %r, not %d"
                    % (lot, noted["freeze"].get("id"), freeze_id))
            found = noted  # journal order (increasing id): the last one wins
            found_id = int(row.get("id") or 0)
        # #8118 : une marque de continuation est un gel déjà pourvu, pas une
        # désignation à rejouer. La plus récente des deux marques décide, comme
        # `_effective_mark`.
        for row in storage.of(db).work.events_noted(
                continued_mark_prefix(lot, freeze_id), since_ts):
            noted = continued_mark_of(row.get("note"))
            if noted is None:
                continue
            if int(noted["freeze"].get("id") or 0) != freeze_id:
                raise DesignationError(
                    "review continuation mark of lot #%d names freeze %r, not %d"
                    % (lot, noted["freeze"].get("id"), freeze_id))
            if int(row.get("id") or 0) > found_id:
                found = {
                    "state": DESIGNATED,
                    "required": int(noted.get("required") or 0),
                    "reviewers": [dict(reviewer) for reviewer in
                                  noted.get("reviewers") or ()],
                    "missing": int(noted.get("missing") or 0),
                    "why": str(noted.get("why") or ""),
                    "freeze": dict(noted.get("freeze") or {}),
                    "sent": [dict(entry) for entry in noted.get("sent") or ()],
                    "continued": True,
                }
                found_id = int(row.get("id") or 0)
        return found

    # -- writes -----------------------------------------------------------
    def commit(self, lot: int, *, freeze: Mapping, required: int, state: str,
               reviewers: Sequence[Mapping], missing: int, why: str,
               authors: Sequence[Mapping] = (), policy_ref: str = "",
               notify: str = "", messages: Sequence[Mapping] = (),
               unknown_authors: Sequence[str] = (), force: bool = False,
               risk_trace: Optional[Mapping] = None,
               manual: Sequence[Mapping] = ()) -> dict:
        """Writes the freeze's designation in one transaction and returns its shape.

        `manual` (#10283) are the manual seats that cover a required opinion on
        this freeze; the mark keeps them apart from `reviewers`, so the next
        freeze reconducts them without treating them as automatic seats.

        Under the lock of the lot row: rechecks that `freeze` is still the
        latest freeze (otherwise `StaleFreeze`, **nothing** is written),
        rechecks the idempotent mark (a concurrent call returns the winner's
        designation, without a second mail), deposits the mails then the mark —
        all in the same transaction. A designation is final for its freeze; a
        waiting state is retryable and its notification leaves only once per
        freeze. `force` (#2487) writes a new mark even when the freeze already
        has one (a forced selection after a refused carry must supersede the
        reported mark); the caller uses it only for an explicit replay. That
        replay does not send a request or a waiting notice already deposited
        for the same freeze (#2541): the port filters them on the freeze's
        marks and the mailbox, with primary names, so a purge or an alias does
        not make a mail leave twice (#2557).

        `risk_trace` (#6661) is written into the mark as is (normalized, with
        the port's own freeze and base); it never changes what is written
        otherwise nor the returned shape."""
        lot = int(lot)
        if self.after_commit is not None:
            return self._write(self.db, lot, freeze=freeze, required=required,
                               state=state, reviewers=reviewers, missing=missing,
                               why=why, authors=authors, policy_ref=policy_ref,
                               notify=notify, messages=messages,
                               unknown_authors=unknown_authors,
                               hook=self.at_freeze, force=force,
                               risk_trace=risk_trace, manual=manual)
        threads: list = []
        inner = PgPort(self.db, sender=self.sender, after_commit=threads,
                       retired=self.retired)
        with self.db.transaction() as tx:
            if _nested_transaction(tx):
                # The transaction belongs to the caller: it will not commit
                # here. Draining the thread now would publish traces before its
                # commit (and an external rollback would leave them behind):
                # nothing is written, the caller must pass `after_commit` and
                # drain it itself after its commit (N2).
                raise DesignationError(
                    "commit on an open transaction requires after_commit: no commit "
                    "happens here, so the thread must be drained by the caller that "
                    "owns the commit (nothing written)")
            out = inner._write(tx, lot, freeze=freeze, required=required, state=state,
                               reviewers=reviewers, missing=missing, why=why,
                               authors=authors, policy_ref=policy_ref, notify=notify,
                               messages=messages, unknown_authors=unknown_authors,
                               hook=False, force=force, risk_trace=risk_trace,
                               manual=manual)
        # the external thread only after the commit: a cancelled send leaves nothing
        for record in threads:
            record(self.db.cfg, self.db)
        return out

    def _write(self, db, lot: int, *, freeze: Mapping, required: int, state: str,
               reviewers: Sequence[Mapping], missing: int, why: str, authors,
               policy_ref: str, notify: str, messages, hook: bool,
               unknown_authors: Sequence[str] = (), force: bool = False,
               risk_trace: Optional[Mapping] = None,
               manual: Sequence[Mapping] = ()) -> dict:
        freeze = dict(freeze or {})
        sha = str(freeze.get("sha") or "").strip().lower()
        try:
            freeze_id = int(freeze.get("id"))
        except (TypeError, ValueError):
            raise DesignationError("freeze without milestone id: %r" % (freeze,)) from None
        ops = storage.of(db).work
        rows = db.query("SELECT id, state FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                        (lot,))
        if not rows:
            raise DesignationError("lot #%d not found: no designation" % lot)
        last = plan_git.latest_freeze(ops.milestones(lot, MILESTONES))
        if not last or int(last["id"]) != freeze_id \
                or str(last.get("sha") or "").strip().lower() != sha:
            raise StaleFreeze(
                "freeze #%d (%s) of lot #%d is no longer the last: nothing written"
                % (freeze_id, sha[:12] or "?", lot))
        if state not in (DESIGNATED, WAITING):
            raise DesignationError("a designation is %s or %s, not %r"
                                   % (DESIGNATED, WAITING, state))
        reviewers = [dict(r) for r in reviewers or ()]
        manual = [dict(r) for r in manual or ()
                  if str((r or {}).get("name") or "").strip()]
        # #4582 : une couverture entièrement manuelle n'a aucun relecteur
        # automatique à nommer ; ses demandes exactes (marquées `manual`)
        # restent la raison d'écrire la marque et sa liste `sent`.
        manual_requests = [row for row in messages or ()
                           if isinstance(row, Mapping) and row.get("manual")]
        if state == DESIGNATED and not reviewers and not manual_requests:
            raise DesignationError("a designated review names its reviewers")
        names: dict = {}
        messages = _canonical_messages(
            db, [dict(message or {}) for message in messages or ()], names)
        if force:
            # #2541/#2557 : le rejeu forcé écrit une marque plus récente, mais
            # ne renvoie pas les demandes de relecture ni l'avis d'attente déjà
            # partis pour ce gel. Le filtre lit la marque du gel (preuve
            # durable, survit à une purge de la boîte) et la boîte, avec des
            # noms primaires (un alias ne fait pas repartir un doublon). Il
            # précède le contrôle des destinataires : un courrier déjà déposé
            # n'a plus à être validé.
            sent = _sent_review_mails(
                db, lot, freeze_id, since_ts=float(last.get("at_ts") or 0.0),
                cache=names)
            messages = [message for message in messages
                        if not _already_sent(message, sent)]
        undelivered = []
        deliverable = []
        for row in messages:
            recipient = str(row.get("to") or "").strip()
            known = bool(recipient) and registry.get(db, recipient) is not None
            if row.get("manual") and not known:
                # #4582 : le siège manuel reste acquis ; seule sa relance est
                # perdue, jamais le gel ni la couverture manuelle.
                continue
            deliverable.append(row)
            if not recipient:
                undelivered.append({"to": "", "reason": "no recipient"})
            elif not known:
                undelivered.append({"to": recipient, "reason": "not in the registry"})
        messages = deliverable
        if undelivered:
            if not hook:
                # outside the hook: the refusal is better than a designation
                # that never arrives (a mail to an unknown name wakes nobody),
                # and nothing is written
                first = undelivered[0]
                if not first["to"]:
                    raise DesignationError(
                        "no recipient for the %s of lot #%d: name the pilot (notify)"
                        % (state, lot))
                raise DesignationError(
                    "unknown recipient %r for the %s of lot #%d: nothing written"
                    % (first["to"], state, lot))
            # #1634 — at the freeze (hook), raising would cancel the acquired
            # `frozen` milestone. The freeze stays; no mail leaves, the mark is
            # a waiting one (retryable: a recovery outside the hook designates
            # when it can) and the lot journal says which recipient was missing.
            what = ", ".join("%s (%s)" % (u["to"] or "—", u["reason"]) for u in undelivered)
            why = "%snotification undeliverable at freeze: %s" % (
                (why + "; ") if why else "", what)
            if state == DESIGNATED:
                state, reviewers, missing = WAITING, [], int(required)
                messages = []
            else:
                # #3596: a partial waiting designation records only the seats
                # whose request actually leaves. The undeliverable capacity
                # notice must not drop a reviewer whose request is valid, and
                # a prior seat (no new request) is never removed.
                bad = {str(entry.get("to") or "") for entry in undelivered}
                requested = {str((message or {}).get("to") or "").strip()
                             for message in messages
                             if str((message or {}).get("kind") or "") == REQUEST_KIND}
                before = len(reviewers)
                reviewers = [
                    row for row in reviewers
                    if not (str((row or {}).get("name") or "").strip() in bad
                            and str((row or {}).get("name") or "").strip()
                            in requested)]
                messages = [message for message in messages
                            if str((message or {}).get("to") or "").strip() not in bad]
                missing = int(missing) + (before - len(reviewers))
        existing = None if force else self._unretired(self._recorded_in(
            db, lot, freeze_id, since_ts=float(last.get("at_ts") or 0.0)))
        # A designation is final. A waiting state is retryable: it yields to
        # the designation when capacity comes back, and a partial waiting
        # designation (#3596) is rewritten when it gains a seat — but a replay
        # that brings no new seat, or would remove one, returns the recorded
        # state untouched. A forced replay writes a newer mark even over a
        # final one: the caller is an explicit recovery after a refused carry
        # (#2487).
        if existing is not None:
            if existing.get("state") == DESIGNATED:
                return existing
            old_names = {str((row or {}).get("name") or "").strip()
                         for row in existing.get("reviewers") or ()}
            old_names.discard("")
            if state == WAITING:
                new_names = {str((row or {}).get("name") or "").strip()
                             for row in reviewers or ()}
                new_names.discard("")
                if new_names <= old_names:
                    return existing
        if undelivered:
            ops.note(lot, str(rows[0].get("state") or ""),
                     "désignation au gel #%d : notification non remise — %s. Gel conservé, "
                     "aucun relecteur prévenu ; relancer la désignation hors hook avec un "
                     "destinataire du registre." % (freeze_id, what), self.sender)
        # #7891: re-read under the lot lock. A pending opinion belongs to
        # the seat, not to its old mail's head. Keep the current mark up to
        # date without waking that reviewer again. A verdict not carried to
        # this freeze still needs one delta request (same-freeze replay is
        # handled above). Canonical names also cover aliases in old marks.
        context = PgPort(db, retired=self.retired).previous_review(lot, freeze_id)
        previous_names = {_primary_name(db, row.get("name"), names)
                          for row in context.get("reviewers") or ()}
        reviewed_names = {_primary_name(db, name, names)
                          for name in context.get("reviewed") or ()}
        current_names = {_primary_name(db, row.get("name"), names)
                         for row in reviewers or ()}
        current_names.update(row.get("to") for row in messages if row.get("manual"))
        continued = sorted((previous_names & current_names) - reviewed_names - {""})
        threads = self.after_commit if self.after_commit is not None else []
        deposited = []
        for row in messages:
            recipient = str(row.get("to") or "").strip()
            if str(row.get("kind") or "") == REQUEST_KIND:
                if recipient in continued:
                    # B/P2 #228297: an unseen request must advance to this
                    # head via #6641's in-place replacement. Hold the same
                    # recipient/message locks as delivery until mail.send
                    # replaces it, so a concurrent reservation cannot turn
                    # that replacement into a second request.
                    requests = storage.of(db).mailbox.review_requests(
                        recipient, str(lot), for_update=True)
                    replaceable = any(
                        not request.get("delivered_ts")
                        and not request.get("deja_consigne")
                        and not request.get("signature")
                        and ((request.get("sender") == self.sender
                              and "review_designation" in (request.get("payload") or {}))
                             or "review_request" in (request.get("payload") or {}))
                        for request in requests)
                    # A purged request needs a fresh deposit for this head.
                    if requests and not replaceable:
                        continue
                else:
                    requests = mail.review_requests(db, recipient, lot)
            if (str(row.get("kind") or "") == REQUEST_KIND
                    and covering_request(requests, lot=lot, reviewer=recipient, sha=sha)):
                # #2495/#2504 : this reviewer already holds a request for this
                # head (or an unread one naming none): the designation is
                # written, no second mail. The requests are selected per lot in
                # storage, so an old one cannot fall out of a history window.
                continue
            payload = {"review_designation": {
                "lot": lot, "freeze": freeze_id, "sha": sha,
                "required": int(required), "state": state,
                "reviewer": str(row.get("family") or "")}}
            if row.get("capacity"):
                # #10611 : l'avis d'attente de capacité (désignation
                # impossible ou incomplète) ne demande aucun geste immédiat ;
                # le pilote le lit au tour suivant, sans réveil.
                payload["info"] = True
            mail.send(db, self.sender, recipient, str(row.get("body") or ""),
                      kind=str(row.get("kind") or "notify"),
                      work_item_id=str(lot), payload=payload,
                      after_commit=threads)
            # #2557 : la marque porte les courriels réellement déposés ; le
            # rejeu forcé les relit même si la boîte a été purgée.
            deposited.append({"to": recipient,
                              "kind": str(row.get("kind") or "notify"),
                              "capacity": bool(row.get("capacity"))})
        if state == DESIGNATED and not reviewers and not deposited:
            # #4582 : la couverture manuelle est acquise, et ses demandes
            # nomment déjà cette tête (ou le siège est introuvable) : rien
            # n'est déposé, aucune marque n'est écrite. Le journal de la
            # couverture manuelle reste l'issue du gel.
            return {"state": "manual", "required": int(required), "reviewers": [],
                    "missing": 0, "why": why, "freeze": freeze}
        base = plan_git.full_commit_id(freeze.get("base"))
        text = _mark_note(lot, freeze_id, state=state, required=required,
                          reviewers=reviewers, missing=missing, why=why,
                          authors=authors, policy_ref=policy_ref, sha=sha,
                          sent=deposited, unknown=unknown_authors, base=base,
                          risk_trace=risk_trace, continued=continued,
                          previous_freeze=context.get("freeze"), manual=manual,
                          # #10413 : la pointe figée par la première marque
                          # du gel l'emporte sur celle relue à ce passage
                          target_tip=(frozen_target_tip(db, lot, freeze_id)
                                      or str(freeze.get("target_tip") or "")))
        if base:
            # #6365 : la preuve passe par l'écrivain système, hors contrat L107.
            ops.record_designation_mark(lot, str(rows[0].get("state") or ""), text,
                                        self.sender, base_evidence(lot, freeze_id, sha, base))
        else:
            ops.note(lot, str(rows[0].get("state") or ""), text, self.sender)
        return _designation(lot, freeze_id, state=state, required=required,
                            reviewers=reviewers, missing=missing, why=why,
                            authors=authors, policy_ref=policy_ref, sha=sha,
                            unknown_authors=unknown_authors, manual=manual)

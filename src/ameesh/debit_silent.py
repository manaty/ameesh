# SPDX-License-Identifier: AGPL-3.0-only
"""#11512 : trois arrêts silencieux que `ameesh debit --check` signale.

Constat du 30/12 : #11084 est resté 2 h `validated` sans ligne `merge_queue`,
sa branche ayant dépassé le gel ; #11458 est resté 1 h 30 sous le hold de son
porteur alors que la réponse attendue était arrivée. Aucun contrôle ne l'a
dit, et l'auditeur les cherchait à la main (canon §7 : ce qui ne demande pas
de jugement est du code déterministe). Chaque ligne nomme le geste dû et
celui qui le doit ; une ligne fait sortir `--check` 2.

(a) `validated_stalled` — un lot `validated` :
    * `head_moved` : la branche a été vue (`branch_head`, après le gel) sur
      un autre commit que la tête gelée — l'assigné regèle ou ramène sa
      branche ;
    * `no_queue` : sa cible est à file (une cible où `merge_queue` porte des
      lignes du projet, `develop` Nexlink) et aucune ligne vivante (`queued`,
      `landing`, `landed`) ne porte sa tête gelée depuis `QUEUE_GRACE_S` —
      le pilote le met en file ;
    * `no_packet` : sa cible est à paquet (§11 bis) et aucun porteur ouvert
      (paquet ou train) ne le porte à sa tête gelée depuis `PACKET_WAIT_S` —
      le pilote le range dans le paquet.
(b) `hold_answered` — un lot `build` sous le hold de son porteur (l'assigné)
    dont la réponse est arrivée après la pose : courrier sur le lot d'un agent
    que le hold nomme, adressé au porteur, décision owner citée (`décision #N`) close, ou lot
    prérequis cité (`#N`) fusionné/livré ; hold non levé `HOLD_ANSWER_S` après
    la réponse — le porteur lève le hold.
(c) `qa_no_verdict` — un lot `qa` sans aucun verdict sur son dernier gel
    depuis `QA_VERDICT_S` — ses relecteurs dus rendent l'avis (sans relecteur
    nommé, le pilote désigne). Un lot sous hold n'est pas silencieux : le hold
    porte sa cause et a son attente propre.

`detect` est pur (témoins sans base) ; `read` fait les lectures bornées aux
lots du rapport. Une lecture en échec est nommée dans `unreadable` et ne
produit aucune ligne : le débit ne devine pas un arrêt qu'il ne peut lire.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from ameesh import work_lifecycle as lifecycle

#: (a) délai laissé au feu pour mettre en file un lot qui vient d'être validé
QUEUE_GRACE_S = 15 * 60
#: (a) attente d'un paquet au-delà de laquelle la validation est un arrêt (§11 bis)
PACKET_WAIT_S = 2 * 3600
#: (b) hold non levé après l'arrivée de la réponse
HOLD_ANSWER_S = 15 * 60
#: (c) lot qa sans verdict sur son dernier gel
QA_VERDICT_S = 75 * 60

#: lignes `merge_queue` qui portent encore le lot vers sa cible
_QUEUE_ALIVE = ("queued", "landing", "landed")
#: jalons qui disent un prérequis livré
_DELIVERED_KINDS = ("merged", "delivered", "promoted")
#: jalons qui finissent un lot : après le dernier gel, le lot n'attend plus
_TERMINAL_KINDS = (*_DELIVERED_KINDS, "closed")
#: attentes du débit qui nomment déjà la voie d'un lot relu hors file/paquet
#: (fusion de canon, critère d'acceptation, lot bloquant, empilement)
OTHER_ROUTES = ("canon_merge", "criterion", "blocked_by", "stacked_undeclared")

_DECISION_RE = re.compile(r"d[ée]cision(?:\s+owner)?\s*(?:#|n[°o]\s*)?(\d+)\b", re.I)
_LOT_RE = re.compile(r"(?<![\w/#])#(\d+)\b")

GESTURES = {
    "head_moved": "la branche a avancé au-delà du gel ({frozen} → {head}) : "
                  "{who} regèle la tête (`ameesh work milestone {lot} frozen "
                  "--sha <tête>`, nouvel avis dû) ou ramène la branche au gel",
    "no_queue": "lot validé hors de la file de {target} : {who} le met en file "
                "(`ameesh work queue add {lot}`) ou dit pourquoi il n'y entre pas",
    "no_packet": "lot validé sans paquet depuis plus de 2 h : {who} le range "
                 "dans le paquet suivant (canon §11 bis) ou dit pourquoi il "
                 "n'y entre pas",
    "hold_answered": "réponse arrivée ({answer}) : {who} lève son hold "
                     "(`ameesh work note {lot} \"unhold: <raison>\"`) ou en "
                     "redit la cause",
    "qa_no_verdict": "aucun verdict sur le gel {frozen} : {who} rend l'avis "
                     "(`ameesh work milestone {lot} verdict …`)",
    "qa_no_reviewer": "aucun verdict sur le gel {frozen} ni relecteur dû : "
                      "{who} désigne un relecteur (`ameesh work reviewer {lot} "
                      "<agent>`)",
}


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


def _same_sha(left: Any, right: Any) -> bool:
    a, b = str(left or "").strip().lower(), str(right or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


def _target(value: Any) -> str:
    text = str(value or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _ts(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _state(events: Iterable[Mapping[str, Any]]) -> str | None:
    state = None
    for event in events:
        if event.get("state"):
            state = str(event["state"])
    return state


def _entered(events: list[Mapping[str, Any]], state: str) -> float | None:
    """L'entrée dans l'état courant `state` (début de la dernière série)."""
    since = None
    previous = None
    for event in events:
        current = event.get("state")
        if not current:
            continue
        if current == state and previous != state:
            since = _ts(event.get("at_ts"))
        previous = current
    return since if previous == state else None


def _latest_freeze(milestones: Iterable[Mapping[str, Any]]) -> dict | None:
    freezes = [dict(m) for m in milestones if m.get("kind") == "frozen"]
    if not freezes:
        return None
    return max(freezes, key=lambda m: (float(m.get("at_ts") or 0.0),
                                       int(m.get("id") or 0)))


def _finished(milestones: Iterable[Mapping[str, Any]], freeze: Mapping) -> bool:
    """Un jalon terminal après le dernier gel : le journal peut encore finir sur
    une note `validated` (rafraîchissement de relecture), le lot est fini."""
    at = float(freeze.get("at_ts") or 0.0)
    return any(m.get("kind") in _TERMINAL_KINDS and float(m.get("at_ts") or 0.0) >= at
               for m in milestones)


def _has_verdict(milestones: Iterable[Mapping[str, Any]], freeze: Mapping) -> bool:
    sha = str(freeze.get("sha") or "")
    at = float(freeze.get("at_ts") or 0.0)
    for mark in milestones:
        if mark.get("kind") != "verdict":
            continue
        if sha and str(mark.get("sha") or ""):
            if _same_sha(mark.get("sha"), sha):
                return True
        elif float(mark.get("at_ts") or 0.0) >= at:
            return True
    return False


def _carried(lot: int, sha: str, members: Mapping[int, Iterable[Mapping]]) -> bool:
    """Un porteur ouvert (paquet ou train) porte le lot à sa tête gelée."""
    for member in members.get(lot, ()):
        state = str(member.get("package_state") or "")
        if not state or state in lifecycle.COMPLETED:
            continue
        if _same_sha(member.get("frozen_sha"), sha):
            return True
    return False


def _group(rows: Iterable[Mapping[str, Any]], key: str) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for row in rows or ():
        try:
            out.setdefault(int(row[key]), []).append(dict(row))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def detect(*, items: Iterable[Mapping[str, Any]],
           milestones: Iterable[Mapping[str, Any]],
           events: Iterable[Mapping[str, Any]],
           holds: Iterable[Mapping[str, Any]] = (),
           qa_rows: Iterable[Mapping[str, Any]] = (),
           packets: Iterable[Mapping[str, Any]] = (),
           train_packets: Iterable[Mapping[str, Any]] = (),
           queue_rows: Iterable[Mapping[str, Any]] = (),
           queue_targets: Iterable[tuple[str, str]] | None = None,
           branch_heads: Mapping[int, Mapping[str, Any]] | None = None,
           mails: Iterable[Mapping[str, Any]] = (),
           decisions: Mapping[int, Mapping[str, Any]] | None = None,
           delivered: Mapping[int, float] | None = None,
           agent_names: Iterable[str] = (),
           pilots: Mapping[str, Iterable[str]] | None = None,
           routed: Iterable[int] = (),
           now: float) -> list[dict]:
    """Les arrêts silencieux, un par lot et par cas, du plus ancien au plus récent.

    `holds` sont les holds actifs du rapport (`report["holds"]`, levées et
    rendus déjà retirés) ; `qa_rows` ses lignes `qa` (relecteurs dus).
    `queue_targets` : les `(projet, cible)` à file ; `None` (lecture en échec)
    ne conclut ni file ni paquet pour la partie (a) correspondante.
    `branch_heads` : `{lot: {"sha", "at_ts"}}` du relevé des branches.
    `decisions` : `{id: {"state", "closed_ts"}}` des décisions citées ;
    `delivered` : `{lot: instant de la première fusion/livraison}` des lots
    cités. Une lecture absente (`None`) ne produit aucune ligne de son cas.
    `routed` : les lots dont le débit nomme déjà une autre voie
    (`OTHER_ROUTES`). Un lot sous hold, en attente d'un prérequis ou fini
    après son gel n'est pas silencieux pour (a) et (c) : sa cause est dite."""
    now = float(now)
    by_id = {int(row["id"]): dict(row) for row in items or ()}
    milestones_by_lot = _group(milestones, "work_item_id")
    events_by_lot = _group(events, "work_item_id")
    for values in events_by_lot.values():
        values.sort(key=lambda r: (float(r.get("at_ts") or 0.0), int(r.get("id") or 0)))
    holds_by_lot = _group(holds, "lot")
    qa_by_lot = {int(row["lot"]): dict(row) for row in qa_rows or ()
                 if row.get("lot") is not None}
    members: dict[int, list[dict]] = {}
    for source in (packets, train_packets):
        for lot, rows in _group(source, "work_item_id").items():
            members.setdefault(lot, []).extend(rows)
    queue_by_lot = _group(queue_rows, "work_item_id")
    targets_by_app: dict[str, set[str]] = {}
    if queue_targets is not None:
        for app, target in queue_targets:
            targets_by_app.setdefault(str(app or ""), set()).add(_target(target))
    names = {_norm(name): str(name) for name in agent_names or () if str(name or "").strip()}
    mails_by_lot = _group(mails, "work_item_id")
    routed = {int(lot) for lot in routed or ()}

    def pilot(app: str) -> str:
        chosen = [str(name) for name in (pilots or {}).get(app) or () if str(name or "").strip()]
        return ", ".join(chosen) if chosen else "le pilote"

    out: list[dict] = []

    def add(kind, ident, item, since, who, gesture, **extra):
        out.append(dict({
            "kind": kind, "lot": ident, "title": item.get("title") or "",
            "app": item.get("app") or None, "since_ts": since,
            "age_s": max(0.0, now - since), "who": who, "gesture": gesture,
        }, **extra))

    for ident, item in sorted(by_id.items()):
        lot_events = events_by_lot.get(ident, [])
        state = _state(lot_events)
        lot_milestones = milestones_by_lot.get(ident, [])
        freeze = _latest_freeze(lot_milestones)
        app = str(item.get("app") or "")
        assignee = str(item.get("assignee") or "").strip()

        qa_row = qa_by_lot.get(ident) or {}
        covered = bool(freeze is None or _finished(lot_milestones, freeze)
                       or holds_by_lot.get(ident) or qa_row.get("held")
                       or qa_row.get("depends_on")
                       or qa_row.get("blocking_dependencies"))

        # (a) validé sans file ni paquet, ou tête déplacée ------------------
        if state == lifecycle.VALIDATED and not covered:
            sha = str(freeze.get("sha") or "")
            frozen_ts = float(freeze.get("at_ts") or 0.0)
            since = max(frozen_ts, _entered(lot_events, state) or 0.0)
            head = (branch_heads or {}).get(ident) or {}
            head_sha, head_ts = str(head.get("sha") or ""), _ts(head.get("at_ts"))
            if (sha and head_sha and head_ts is not None and head_ts > frozen_ts
                    and not _same_sha(head_sha, sha)):
                who = assignee or pilot(app)
                add("head_moved", ident, item, head_ts, who,
                    GESTURES["head_moved"].format(frozen=sha[:12], head=head_sha[:12],
                                                  who=who, lot=ident),
                    case="a", frozen_sha=sha, branch_head=head_sha)
            elif queue_targets is not None and sha and ident not in routed:
                declared = targets_by_app.get(app) or set()
                target = _target(item.get("branch_target"))
                if not target and len(declared) == 1:
                    # cible par défaut : la seule cible à file du projet
                    target = next(iter(declared))
                if target and target in declared:
                    alive = [row for row in queue_by_lot.get(ident, ())
                             if str(row.get("state") or "") in _QUEUE_ALIVE
                             and _same_sha(row.get("frozen_sha"), sha)]
                    if not alive and now - since >= QUEUE_GRACE_S:
                        add("no_queue", ident, item, since, pilot(app),
                            GESTURES["no_queue"].format(target=target, who=pilot(app),
                                                        lot=ident),
                            case="a", target=target, frozen_sha=sha,
                            queue_states=sorted({str(row.get("state") or "")
                                                 for row in queue_by_lot.get(ident, ())}))
                elif not _carried(ident, sha, members) and now - since >= PACKET_WAIT_S:
                    add("no_packet", ident, item, since, pilot(app),
                        GESTURES["no_packet"].format(who=pilot(app), lot=ident),
                        case="a", target=target or None, frozen_sha=sha)

        # (b) hold du porteur dont la réponse est arrivée --------------------
        if state == lifecycle.IN_PROGRESS and assignee:
            for hold in holds_by_lot.get(ident, ()):
                if _norm(hold.get("by")) != _norm(assignee):
                    continue
                posed = _ts(hold.get("posed_ts")) or _ts(hold.get("since_ts"))
                if posed is None:
                    continue
                answer = _answer(hold, ident=ident, posed=posed, holder=assignee,
                                 names=names, mails=mails_by_lot.get(ident, ()),
                                 decisions=decisions, delivered=delivered)
                if answer is None or now - answer["at_ts"] < HOLD_ANSWER_S:
                    continue
                add("hold_answered", ident, item, answer["at_ts"], assignee,
                    GESTURES["hold_answered"].format(answer=answer["label"],
                                                     who=assignee, lot=ident),
                    case="b", hold=str(hold.get("cause") or "")[:240],
                    hold_posed_ts=posed, answer=answer)
                break

        # (c) qa sans verdict sur le dernier gel -----------------------------
        if (state == lifecycle.QA and not covered
                and not _has_verdict(lot_milestones, freeze)):
            since = max(float(freeze.get("at_ts") or 0.0),
                        _entered(lot_events, state) or 0.0)
            if now - since >= QA_VERDICT_S:
                reviewers = [str(name) for name in qa_row.get("pending_reviewers") or ()]
                frozen = str(freeze.get("sha") or "?")[:12]
                if reviewers:
                    who = ", ".join(reviewers)
                    gesture = GESTURES["qa_no_verdict"].format(frozen=frozen, who=who,
                                                               lot=ident)
                else:
                    who = pilot(app)
                    gesture = GESTURES["qa_no_reviewer"].format(frozen=frozen, who=who,
                                                                lot=ident)
                add("qa_no_verdict", ident, item, since, who, gesture, case="c",
                    frozen_sha=str(freeze.get("sha") or "") or None,
                    reviewers=reviewers)
    return sorted(out, key=lambda row: (float(row["since_ts"]), row["lot"], row["kind"]))


def _answer(hold: Mapping[str, Any], *, ident: int, posed: float, holder: str,
            names: Mapping[str, str], mails: Iterable[Mapping[str, Any]],
            decisions: Mapping[int, Mapping[str, Any]] | None,
            delivered: Mapping[int, float] | None) -> dict | None:
    """La première réponse arrivée après la pose du hold, ou None."""
    cause = str(hold.get("cause") or "")
    found: list[dict] = []
    # courrier sur le lot d'un agent que le hold nomme (pas le porteur),
    # adressé au porteur : un message à un autre intervenant ne répond pas
    # à sa demande (B ameesh-cx2)
    lowered = cause.lower()
    named = {key: name for key, name in names.items()
             if key != _norm(holder)
             and re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(key), lowered)}
    for mail in mails:
        sender = _norm(mail.get("sender"))
        at = _ts(mail.get("at_ts"))
        if (sender in named and _norm(mail.get("recipient")) == _norm(holder)
                and at is not None and at > posed):
            found.append({"at_ts": at, "source": "mail",
                          "ref": mail.get("id"), "from": named[sender],
                          "label": "courrier #%s de %s" % (mail.get("id"), named[sender])})
    decision_ids = {int(m.group(1)) for m in _DECISION_RE.finditer(cause)}
    decision_ids = {n for n in decision_ids if not 1900 <= n <= 2100}
    if decisions is not None:
        for number in decision_ids:
            view = decisions.get(number) or {}
            closed = _ts(view.get("closed_ts"))
            if (str(view.get("state") or "pending") != "pending"
                    and closed is not None and closed > posed):
                found.append({"at_ts": closed, "source": "decision", "ref": number,
                              "label": "décision #%d close" % number})
    if delivered is not None:
        decision_spans = [m.span(1) for m in _DECISION_RE.finditer(cause)]
        for match in _LOT_RE.finditer(cause):
            if any(start <= match.start(1) < end for start, end in decision_spans):
                continue
            number = int(match.group(1))
            at = _ts(delivered.get(number))
            if number != ident and at is not None and at > posed:
                found.append({"at_ts": at, "source": "lot", "ref": number,
                              "label": "lot prérequis #%d livré" % number})
    return min(found, key=lambda row: row["at_ts"]) if found else None


# -- lecture -----------------------------------------------------------------

_QUEUE_SQL = """
    SELECT work_item_id, target, frozen_sha, state
      FROM merge_queue
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
"""

#: les cibles à file : celles où la file partagée a porté un lot du projet
#: depuis 30 jours (aucun nom de projet en dur, canon §7)
_QUEUE_TARGETS_SQL = """
    SELECT DISTINCT w.app, q.target
      FROM merge_queue q JOIN work_items w ON w.id = q.work_item_id
     WHERE q.queued_at > now() - interval '30 days'
"""

_HEADS_SQL = """
    SELECT id, branch_head, extract(epoch FROM branch_head_at)::float8 AS at_ts
      FROM work_items
     WHERE id = ANY(string_to_array(%s, ',')::bigint[])
       AND branch_head IS NOT NULL AND branch_head_at IS NOT NULL
"""

_MAILS_SQL = """
    SELECT id, sender, recipient, work_item_id,
           extract(epoch FROM created_at)::float8 AS at_ts
      FROM agent_mailbox
     WHERE work_item_id = ANY(string_to_array(%s, ','))
       AND created_at > to_timestamp(%s)
"""

_DELIVERED_SQL = """
    SELECT work_item_id, extract(epoch FROM min(at))::float8 AS at_ts
      FROM work_item_milestones
     WHERE work_item_id = ANY(string_to_array(%s, ',')::bigint[])
       AND kind IN ('merged', 'delivered', 'promoted')
     GROUP BY work_item_id
"""


def _rows(db, sql: str, params=()) -> list[dict]:
    return [dict(row) for row in db.query(sql, params) or ()]


def _why(exc: Exception) -> str:
    return " ".join(str(exc).split())[:160]


def read(db, *, cfg, report: Mapping[str, Any], items, milestones, events,
         packets=(), train_packets=(), now: float,
         unreadable: list[str]) -> list[dict]:
    """Les lectures de `detect`, bornées aux lots du rapport ; chaque lecture
    en échec est nommée et retire seulement le cas qu'elle nourrit."""
    items = [dict(row) for row in items or ()]
    states: dict[int, str | None] = {}
    for lot, rows in _group(events, "work_item_id").items():
        rows.sort(key=lambda r: (float(r.get("at_ts") or 0.0), int(r.get("id") or 0)))
        states[lot] = _state(rows)
    validated = [int(row["id"]) for row in items
                 if states.get(int(row["id"])) == lifecycle.VALIDATED]
    holds = list(report.get("holds") or ())
    held = [row for row in holds
            if states.get(int(row["lot"])) == lifecycle.IN_PROGRESS]
    routed = {int(row["lot"]) for key in ("slow_waits", "human_waits")
              for row in report.get(key) or ()
              if row.get("kind") in OTHER_ROUTES and row.get("lot") is not None}

    queue_rows, queue_targets, heads = [], None, None
    if validated:
        ids = ",".join(str(n) for n in validated)
        try:
            queue_rows = _rows(db, _QUEUE_SQL, (ids,))
            queue_targets = [(row.get("app"), row.get("target"))
                             for row in _rows(db, _QUEUE_TARGETS_SQL)]
        except Exception as exc:  # noqa: BLE001 - lecture nommée, jamais devinée
            unreadable.append("silent stops: merge queue unreadable: %s" % _why(exc))
        try:
            heads = {int(row["id"]): {"sha": row.get("branch_head"),
                                      "at_ts": row.get("at_ts")}
                     for row in _rows(db, _HEADS_SQL, (ids,))}
        except Exception as exc:  # noqa: BLE001
            unreadable.append("silent stops: branch heads unreadable: %s" % _why(exc))
            heads = {}

    mails, decisions, delivered, agent_names = [], {}, {}, []
    if held:
        posed = min(float(row.get("posed_ts") or row.get("since_ts") or now)
                    for row in held)
        try:
            from . import storage
            agent_names = [str(row.get("name") or "")
                           for row in storage.of(db).operations.listing()]
            mails = _rows(db, _MAILS_SQL, (",".join(str(int(row["lot"])) for row in held),
                                           posed))
        except Exception as exc:  # noqa: BLE001
            unreadable.append("silent stops: hold mails unreadable: %s" % _why(exc))
            mails = []
        cited_decisions: set[int] = set()
        cited_lots: set[int] = set()
        for row in held:
            cause = str(row.get("cause") or "")
            cited_decisions.update(int(m.group(1)) for m in _DECISION_RE.finditer(cause))
            cited_lots.update(int(m.group(1)) for m in _LOT_RE.finditer(cause))
        try:
            from . import decisions as decisions_mod
            for number in sorted(n for n in cited_decisions if not 1900 <= n <= 2100):
                view = decisions_mod.get(db, number, now=now)
                if view is not None:
                    decisions[number] = view
        except Exception as exc:  # noqa: BLE001
            unreadable.append("silent stops: decisions unreadable: %s" % _why(exc))
            decisions = None
        if cited_lots:
            try:
                delivered = {int(row["work_item_id"]): float(row["at_ts"])
                             for row in _rows(db, _DELIVERED_SQL,
                                              (",".join(str(n) for n in sorted(cited_lots)),))}
            except Exception as exc:  # noqa: BLE001
                unreadable.append("silent stops: prerequisite lots unreadable: %s"
                                  % _why(exc))
                delivered = None
    for mail in mails:
        try:
            mail["work_item_id"] = int(str(mail.get("work_item_id") or "").strip())
        except ValueError:
            mail["work_item_id"] = None
    pilots: dict[str, list[str]] = {}
    from . import freeze_packet
    for app in sorted({str(row.get("app") or "") for row in items if row.get("app")}):
        pilots[app] = freeze_packet.pilot_names(cfg, db, app)
    return detect(items=items, milestones=milestones, events=events, holds=holds,
                  qa_rows=report.get("qa") or (), packets=packets,
                  train_packets=train_packets, queue_rows=queue_rows,
                  queue_targets=queue_targets, branch_heads=heads, mails=mails,
                  decisions=decisions, delivered=delivered,
                  agent_names=agent_names, pilots=pilots, routed=routed, now=now)


def format_lines(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    rows = list(rows or ())
    if not rows:
        return []
    lines = ["", "Arrêts silencieux (#11512, --check sort 2) :"]
    for row in rows:
        minutes = int(float(row.get("age_s") or 0.0) // 60)
        lines.append("  #%s %s (%d min) · %s : %s" % (
            row.get("lot"), row.get("kind"), minutes, row.get("who"), row.get("gesture")))
    return lines

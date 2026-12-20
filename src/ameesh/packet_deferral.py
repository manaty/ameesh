# SPDX-License-Identifier: AGPL-3.0-only
"""#10723 : reconnaître un report déterministe d'un lot relu au paquet.

Un train peut différer un membre à la composition parce qu'un numéro de
migration qu'il porte est déjà réservé par un autre lot
(`migration N of <dépôt> already reserved by lot #X`). Le pilote consigne
aussi ce report par une note motivée `Hors paquet …` qui nomme le lot
bloquant. Ce n'est pas un lot « prêt, en attente du paquet » : le débit et
l'alerte `packet_ready_waiting` doivent l'exclure de leurs attentes de
paquet et le dire « bloqué par #X », le geste restant porté par le lot
bloquant.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

#: le motif déterministe du train (`MemberDeferred` des migrations).
_RESERVED = re.compile(r"already reserved by lot #([1-9][0-9]*)\b", re.I)
#: préfixe de la note de pilote qui consigne un hors-paquet.
_HORS_PAQUET = re.compile(r"^\s*hors[\s-]+paquet\b", re.I)
#: un numéro de lot cité par une note (`#123`), jamais un `/123` ou `a#123`.
_LOT_REF = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b")
#: un `#N` qui suit un gel, une décision, une PR, un ticket… n'est pas un lot.
_NOT_A_LOT_BEFORE = re.compile(
    r"\b(?:gel|freeze|d[ée]cision|decision|pr|pull\s+request|ticket|issue|"
    r"commit|migration|version|release)\b[^#]{0,40}$", re.I)
#: les formules qui désignent le lot bloquant plutôt qu'une autre référence.
_BLOCKER_HINT = re.compile(
    r"\b(?:bloqu[ée]e?s?\s+par|derri[èe]re|attend(?:s|re|ent)?|suit|suivent|"
    r"d[ée]pendance\s+vers|apr[èe]s|r[ée]serv[ée]e?s?\s+par)\b"
    r"([^.;]{0,100}?#([1-9][0-9]*)\b)", re.I)
#: jalons qui disent le lot bloquant terminé (la note est alors sans objet).
_TERMINAL_MILESTONES = frozenset({"merged", "delivered", "closed", "promoted"})


def _norm(name: Any) -> str:
    return str(name or "").strip().casefold()


def reserved_blocker(reason: Any) -> int | None:
    """Le lot #N d'un motif « already reserved by lot #N », ou None."""
    match = _RESERVED.search(str(reason or ""))
    return int(match.group(1)) if match else None


def _excluded_ref(note: str, start: int) -> bool:
    before = note[max(0, start - 40):start]
    return bool(_NOT_A_LOT_BEFORE.search(before))


def note_blocker(text: Any, *, own_lot: int | None = None,
                 known_lots: Iterable[int] | None = None) -> int | None:
    """Le lot bloquant cité par une note `Hors paquet` motivée, ou None.

    La note doit commencer par `Hors paquet` et porter une motivation qui
    nomme un lot (`#N`). Quand les lots ouverts sont connus, un numéro qui
    en fait partie est préféré : les gels, décisions et autres identifiants
    cités dans la même phrase ne sont pas des lots bloquants.
    """
    note = str(text or "")
    head = _HORS_PAQUET.match(note)
    if head is None:
        return None
    rest = note[head.end():].strip(" \t\r\n:,-—()[]")
    if len(rest) < 3:
        return None
    known = set()
    for number in known_lots or ():
        try:
            known.add(int(number))
        except (TypeError, ValueError):
            continue
    candidates: list[int] = []
    hints: list[int] = []
    for match in _BLOCKER_HINT.finditer(note):
        number = int(match.group(2))
        if number == own_lot or _excluded_ref(note, match.start(2)):
            continue
        if number not in hints:
            hints.append(number)
    for match in _LOT_REF.finditer(note):
        number = int(match.group(1))
        if number == own_lot or _excluded_ref(note, match.start()):
            continue
        if number not in candidates:
            candidates.append(number)
    if known:
        for number in hints:
            if number in known:
                return number
        for number in candidates:
            if number in known:
                return number
    if hints:
        return hints[0]
    return candidates[0] if candidates else None


def _resolved_blocker(blocker: int, stamp: float | None, *,
                      milestones_by_lot: Mapping[int, Iterable[Mapping[str, Any]]]
                      | None) -> bool:
    if not stamp or not milestones_by_lot:
        return False
    for milestone in milestones_by_lot.get(int(blocker), ()) or ():
        if str(milestone.get("kind") or "") not in _TERMINAL_MILESTONES:
            continue
        at = milestone.get("at_ts", milestone.get("at"))
        try:
            if at is None or float(at) >= float(stamp):
                return True
        except (TypeError, ValueError):
            continue
    return False


def pilot_note_blocker(events: Iterable[Mapping[str, Any]], *, own_lot: int,
                       assignee: Any = None,
                       known_lots: Iterable[int] | None = None,
                       pilots: Iterable[Any] | None = None,
                       milestones_by_lot: Mapping[int, Iterable[Mapping[str, Any]]]
                       | None = None) -> dict | None:
    """La dernière note `Hors paquet` motivée d'un pilote, ou None.

    `pilots` est la liste des pilotes résolus par l'appelant (rôle lu au
    canon). Sans liste lisible (calcul sans base), une note d'un acteur
    autre que l'assigné et des acteurs mécaniques reste considérée : le
    calcul pur ne connaît pas les rôles et ne doit pas inventer une autorité
    absente, mais une note `Hors paquet` motivée d'un tiers nomme bien un
    report.
    """
    allowed = {_norm(name) for name in (pilots or ()) if _norm(name)}
    own_assignee = _norm(assignee)
    found: list[tuple[float, int, str]] = []
    for event in events or ():
        text = str(event.get("note") or "")
        if not _HORS_PAQUET.match(text):
            continue
        actor = str(event.get("actor") or "").strip()
        if allowed:
            if _norm(actor) not in allowed:
                continue
        else:
            if not actor or _norm(actor) == own_assignee:
                continue
            if actor.startswith("ameesh") or actor.startswith("train:"):
                continue
            if actor.startswith("runner"):
                continue
        blocker = note_blocker(text, own_lot=own_lot, known_lots=known_lots)
        if blocker is None:
            continue
        stamp = event.get("created_ts", event.get("at_ts"))
        try:
            stamp = float(stamp) if stamp is not None else 0.0
        except (TypeError, ValueError):
            stamp = 0.0
        if _resolved_blocker(blocker, stamp or None,
                             milestones_by_lot=milestones_by_lot):
            continue
        found.append((stamp, blocker, text))
    if not found:
        return None
    found.sort(key=lambda row: row[0])
    stamp, blocker, text = found[-1]
    return {"blocker": blocker, "reason": text,
            "checked_ts": stamp or None, "source": "note"}


def _document_pairs(documents: Iterable[Any]) -> Iterable[tuple[str, Mapping]]:
    """Normalise `(target_key|row, document)` et les états bruts de train."""
    for item in documents or ():
        if isinstance(item, (tuple, list)):
            if len(item) != 2:
                continue
            key, document = item
        elif isinstance(item, Mapping) and "document" in item:
            key, document = item.get("target_key"), item.get("document")
        else:
            continue
        if isinstance(key, Mapping):
            key = key.get("target_key")
        project = str(key or "").partition(":")[0]
        if not project:
            continue
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except ValueError:
                continue
        if isinstance(document, Mapping):
            yield project, document


def train_blockers(documents: Iterable[Any], *,
                   milestones_by_lot: Mapping[int, Iterable[Mapping[str, Any]]]
                   | None = None) -> dict[tuple[str, int], dict]:
    """Les reports de composition déterministes des documents de train.

    `documents` est une suite de `(target_key|row, document)` comme
    `_train_documents(db)` ; le document peut être un objet ou son JSON.
    Rend `{(projet, lot): {app, lot, blocker, reason, checked_ts}}` pour le
    dernier report de chaque lot quand son motif nomme un lot bloquant.
    """
    latest: dict[tuple[str, int], dict] = {}
    for project, document in _document_pairs(documents):
        for entry in document.get("enrollment_deferred") or ():
            if not isinstance(entry, Mapping):
                continue
            try:
                lot = int(entry["lot"])
            except (KeyError, TypeError, ValueError):
                continue
            reason = str(entry.get("reason") or "")
            blocker = reserved_blocker(reason)
            if blocker is None or blocker == lot:
                continue
            checked = entry.get("checked_ts")
            if checked is None:
                checked = document.get("enrollment_checked_ts")
            try:
                checked = float(checked) if checked is not None else 0.0
            except (TypeError, ValueError):
                checked = 0.0
            key = (project, lot)
            previous = latest.get(key)
            if previous is not None and checked < previous["checked_ts"]:
                continue
            latest[key] = {
                "app": project, "lot": lot,
                "blocker": blocker,
                "reason": reason, "checked_ts": checked,
            }
    return {key: row for key, row in latest.items()
            if not _resolved_blocker(row["blocker"], row["checked_ts"],
                                     milestones_by_lot=milestones_by_lot)}

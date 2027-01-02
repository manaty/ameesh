# SPDX-License-Identifier: AGPL-3.0-only
"""#10138 — une exception de relecture signée par l'owner, appliquée par la porte.

Cas d'origine : décision #249585 (option a), lot nexlink #10135. L'owner admet
un lot sur **un** avis indépendant plus la CI complète, l'avis de la seconde
famille venant **après** la fusion. Aucun geste codé ne l'appliquait : la
dispense de pilote (`-none`, #1979) lève toute la relecture sans source, et le
repli « famille en pause » (#6990) ne vaut que pour les règles qui l'accordent.

La déclaration est une ligne exacte de la **question** de la décision, donc
dans le document que l'owner signe (`decisions.answer_document`) :

    review-exception/1 lot=<id> sha=<tête gelée, 40 hex> reviews=1 after=<famille> grant=<options> until=<AAAA-MM-JJTHH:MM:SSZ>

La porte (`merge_queue.review_gate`) n'abaisse le compte de 2 à 1 que si la
décision est attachée à ce lot, répondue, **signée** (preuve revérifiée), non
remplacée (`require_current`), l'option choisie figure dans `grant`, la tête
gelée est exactement `sha` et `until` n'est pas passé. Elle ne lève jamais un
verdict bloquant, ni un plancher de production, ni l'exigence d'indépendance de
l'avis restant ; elle reste, comme le repli #6990, réservée à une admission
couverte par la CI complète d'un paquet. Une déclaration illisible ou une
preuve invalide ne donne rien : la porte garde ses deux avis.

Après fusion, la marque écrite au journal par la porte (`PREFIX`) ouvre la
relecture de la famille `after` sur la fusion, par le même chemin que le repli
#6990 (`review_lot`).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re

from . import storage

DECLARATION = "review-exception/1"
#: la marque du journal du lot, lue par la relecture après fusion
PREFIX = "review-exception:#10138:"
SCHEMA = "ameesh-review-exception/1"
#: durée maximale d'une exception : elle vise un lot précis, pas une politique
MAX_HOURS = 72

LINE = re.compile(
    r"(?m)^\s*review-exception/1 lot=(\d+) sha=([0-9a-f]{40}) reviews=(\d+) "
    r"after=([a-z0-9][a-z0-9-]*) grant=([A-Za-z0-9_,-]+) "
    r"until=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s*$")


class ExceptionError(ValueError):
    pass


def parse(question, options=()) -> dict | None:
    """La déclaration de la question, `None` sans déclaration ; lève si elle
    est présente mais inexacte (une seule ligne, options connues)."""
    text = str(question or "")
    if DECLARATION not in text:
        return None
    matches = list(LINE.finditer(text))
    if len(matches) != 1 or text.count(DECLARATION) != 1:
        raise ExceptionError("one exact %s declaration required" % DECLARATION)
    lot, sha, reviews, after, grant, until = matches[0].groups()
    if int(reviews) != 1:
        raise ExceptionError("%s admits exactly reviews=1" % DECLARATION)
    try:
        expiry = datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError as exc:
        raise ExceptionError("%s until is not a UTC date" % DECLARATION) from exc
    keys = {str(o.get("key")) for o in options or ()}
    granted = grant.split(",")
    if len(set(granted)) != len(granted) or any(k not in keys for k in granted):
        raise ExceptionError("%s grant names an unknown or repeated option" % DECLARATION)
    return {"lot": int(lot), "sha": sha, "reviews": 1, "after": after,
            "grant": tuple(granted), "until": expiry}


def validate_request(question, options, lot, *, now: float) -> dict | None:
    """À la demande (`decide ask`) : déclaration exacte, même lot, échéance
    future et bornée. Rend la déclaration (la signature est alors exigée)."""
    rule = parse(question, options)
    if rule is None:
        return None
    if rule["lot"] != int(lot):
        raise ExceptionError("%s lot differs from the decision's lot" % DECLARATION)
    if not now < rule["until"] <= now + MAX_HOURS * 3600:
        raise ExceptionError("%s until is expired or exceeds %d h"
                             % (DECLARATION, MAX_HOURS))
    return rule


def _reports_on_head(db, lot: int, frozen: str, *, freeze=None) -> list:
    """#11818 : les reports machine portés par le gel de la tête `frozen`."""
    from . import review_provenance_exit
    if isinstance(freeze, dict):
        payloads = review_provenance_exit.reports_in_note(freeze.get("note"))
    else:
        try:
            from . import work
            rows = work.milestones(db, int(lot)) or []
        except Exception:  # noqa: BLE001 - lecture impossible : aucun report
            return []
        matches = []
        for row in rows:
            row = row or {}
            if row.get("kind") != "frozen" or row.get("annulled"):
                continue
            sha = str(row.get("sha") or "").strip().lower()
            if sha == frozen or (len(sha) >= 12 and frozen.startswith(sha)):
                try:
                    order = (int(row.get("id") or 0),
                             float(row.get("at_ts") or 0.0))
                except (TypeError, ValueError):
                    order = (0, 0.0)
                matches.append((order, row))
        if not matches:
            return []
        payloads = review_provenance_exit.reports_in_note(
            max(matches, key=lambda item: item[0])[1].get("note"))
    return [payload for payload in payloads
            if payload.get("kind") == review_provenance_exit.KIND_EXCEPTION
            and payload.get("to") == frozen]


def _evidence(db, lot: int, view: dict, frozen: str, *, now: float,
              check_until: bool, reports=()) -> dict | None:
    """La preuve d'une décision `view` pour la tête `frozen`, ou `None`.

    Décision du lot, répondue, signée (preuve revérifiée), non remplacée,
    option accordée, tête exacte (ou report #11818 d'une décision d'une tête
    antérieure prouvée de contenu inchangé) ; `check_until` ajoute l'échéance
    (à la porte). Après fusion, l'échéance ne retire pas la relecture due."""
    from . import decisions, review_provenance_exit
    try:
        rule = parse(view.get("question"), view.get("options") or ())
    except ExceptionError:
        return None
    if rule is None or rule["lot"] != int(lot):
        return None
    if str(view.get("lot") or "") != str(int(lot)):
        return None
    if view.get("state") != "answered" or not view.get("needs_signature"):
        return None
    carried = False
    if rule["sha"] != frozen:
        carried = any(
            payload.get("kind") == review_provenance_exit.KIND_EXCEPTION
            and int(payload.get("decision") or 0) == int(view["id"])
            and payload.get("from") == rule["sha"]
            and payload.get("to") == frozen
            for payload in reports or ())
        if not carried:
            return None
    if check_until and rule["until"] <= now:
        return None
    option = (view.get("answer") or {}).get("option")
    if option not in rule["grant"]:
        return None
    try:
        decisions.require_current(db, view)
    except decisions.DecisionError:
        return None
    valid, _why = decisions.verify_proof(db, view)
    if not valid:
        return None
    out = {"schema": SCHEMA, "decision": int(view["id"]), "option": option,
           "family": rule["after"], "until": rule["until"], "required": 2,
           "admitted": 1}
    if carried:
        out["reported_from"] = rule["sha"]
    return out


def of_lot(db, lot: int, frozen: str, *, now: float, freeze=None,
           reports=None) -> dict | None:
    """La preuve d'exception qui couvre la tête gelée `frozen`, ou `None`.

    Toute décision du lot portant une déclaration est relue ; une seule
    preuve valide suffit. Une déclaration illisible ou une preuve invalide est
    écartée (jamais une exception), sans masquer une autre décision valide.
    #11818 : une décision signée sur une tête antérieure est reportée par la
    note machine du gel courant quand le range-diff prouve le contenu inchangé."""
    from . import decisions, review_provenance_exit
    frozen = str(frozen or "").strip().lower()
    if len(frozen) != 40:
        return None
    if reports is None:
        reports = _reports_on_head(db, lot, frozen, freeze=freeze)
    for row in storage.of(db).decisions.for_work_item(str(int(lot))):
        evidence = _evidence(db, lot, decisions.view_of(row, now), frozen,
                             now=now, check_until=True, reports=reports)
        if evidence is not None:
            return evidence
    return None


def verified(db, lot: int, payload: dict, *, now: float, freeze=None,
             reports=None) -> dict | None:
    """B1 rel-01 : une marque du journal ne vaut que revérifiée.

    La marque est une note libre : n'importe quel agent peut en écrire une. Elle
    n'est qu'un index (décision, gel) ; la relecture après fusion relit la
    décision signée qu'elle nomme et rend la marque reconstruite depuis cette
    décision (famille `after` comprise), jamais depuis la note. Sans base, ou
    si la décision ne couvre pas ce gel de ce lot, la marque ne vaut rien.
    #11818 : la décision d'une tête antérieure reste valable si le gel de la
    tête nommée porte un report valide qui la lie."""
    from . import decisions
    if db is None or not isinstance(payload, dict):
        return None
    frozen = str(payload.get("freeze") or "").strip().lower()
    try:
        decision = int(payload.get("decision"))
    except (TypeError, ValueError):
        return None
    if len(frozen) != 40:
        return None
    if reports is None:
        reports = _reports_on_head(db, lot, frozen, freeze=freeze)
    for row in storage.of(db).decisions.for_work_item(str(int(lot))):
        view = decisions.view_of(row, now)
        if int(view.get("id") or 0) != decision:
            continue
        evidence = _evidence(db, lot, view, frozen, now=now, check_until=False,
                             reports=reports)
        if evidence is None:
            return None
        return {"schema": SCHEMA, "freeze": frozen, "decision": decision,
                "option": evidence["option"], "family": evidence["family"],
                "required": 2, "admitted": 1}
    return None


def note(evidence, frozen: str) -> str:
    """La marque stable du journal (écrite `once=True` par la porte)."""
    payload = {"schema": SCHEMA, "freeze": str(frozen or "").strip().lower(),
               "decision": int(evidence["decision"]),
               "option": str(evidence.get("option") or ""),
               "family": str(evidence.get("family") or ""),
               "required": 2, "admitted": 1}
    return PREFIX + json.dumps(payload, ensure_ascii=False, sort_keys=True)


def recorded(notes) -> list:
    """Les marques d'exception lisibles, dans l'ordre reçu ; une illisible
    est ignorée."""
    out = []
    for item in notes or ():
        text = item if isinstance(item, str) else str((item or {}).get("note") or "")
        at = text.find(PREFIX)
        if at < 0:
            continue
        try:
            payload = json.loads(text[at + len(PREFIX):].strip())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("schema") == SCHEMA:
            out.append(payload)
    return out

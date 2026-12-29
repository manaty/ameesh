# SPDX-License-Identifier: AGPL-3.0-only
"""#11411 — programme : tout le périmètre ouvert en une fois, holds typés.

Constat du 29/12 (90 lots d'un programme Nexlink) : 897 des 1 139 h de hold
venaient de l'ouverture par vagues (A, B, C). Canon §17 : « programme créé en
une fois, hold de vague refusé ». Sur un projet qui active la signature de
programme (`project_planning.<projet>.programme: true`, #11408), et seulement
là :

1. `open` crée en une commande tous les lots d'une signature `programme/1`
   valide, un par fonctionnalité listée, rattachés au sujet de même slug,
   `part_of` le lot de la décision, avec les dépendances déclarées et sans
   hold. Clé d'idempotence par fonctionnalité (`unique_ref`, #6090) : un
   second passage ne crée rien.
2. Sur un lot de programme, un hold de pilote porte une cause typée en tête
   (`hold: décision #N …` ou `hold: dépense #N …`, demande `ameesh decide`
   encore en attente) ; `hold: STOP` (#7775) reste permis. Une formulation de
   vague (« vague », « tranche suivante », « après le lot N », « dépend de
   #N ») est refusée à tout auteur, avec le bon geste : une dépendance, ou
   une branche empilée sur un lot jumeau (une fonctionnalité, un agent). La
   retenue ordinaire de l'assigné (règle 1, réveil) reste permise.
3. Le hold typé se lève seul quand la décision citée n'est plus en attente :
   l'outillage écrit `unhold: décision #N …` sous son nom, et cette levée ne
   retire que les holds qui citent la même décision (`planned_waits`).
4. `holds` : bilan des heures de hold par cause et par projet.

Garde-fou : écrire une tranche n'est pas l'activer ; rien ici ne touche
l'ordre d'activation en prod (§5), ni un drapeau, ni un déploiement.
"""
from __future__ import annotations

import re
import time
from typing import Mapping, Optional

from . import storage, work
from . import work_lifecycle as lifecycle

#: préfixe des clés d'idempotence des lots ouverts par `open`
UNIQUE_PREFIX = "programme/1:"
REPORT_SCHEMA = "ameesh-programme-holds/1"

_H = r"[\s  ]"
#: la cause typée, en tête du motif : `hold: décision #N`, `hold: décision
#: owner #N`, `hold: dépense #N` (graphies sans accent et anglaises admises)
_CAUSE = re.compile(
    r"^hold:%s*(d[ée]cision|decision|d[ée]pense|depense|expense|spend)"
    r"(?:%s+owner)?%s*#%s*([1-9][0-9]{0,17})\b" % (_H, _H, _H, _H), re.I)
_DECISION_WORDS = ("decision", "décision", "dècision")

#: les formulations de vague, lues dans tout le motif (les vrais holds du
#: programme Nexlink du 14 au 29/12 : « vague B/C », « après la vague B »,
#: « reprise après livraison d'A8 #10497 », « dépend de #10137 »)
_WAVE = (
    ("wave", re.compile(r"\b(?:vagues?|waves?)\b", re.I)),
    ("next-slice", re.compile(
        r"\b(?:(?:tranches?|phases?)%s+(?:suivantes?|prochaines?|d['’]après|next)"
        r"|(?:prochaines?|next)%s+(?:tranches?|phases?|slices?|waves?))\b" % (_H, _H), re.I)),
    ("after-lot", re.compile(
        r"\b(?:apr[èe]s|after)%s+(?:(?:la|le|les|l['’]|the)%s*)?"
        r"(?:(?:fusion|livraison|int[ée]gration|merge|delivery)%s+"
        r"(?:(?:de|des|du|d['’]|of)%s*)?(?:(?:la|le|les|l['’])%s*)?"
        r"(?:lots?%s+)?(?:#%s*[0-9]+|[A-H][0-9]+[a-z]?\b)"
        r"|lots?%s+#?%s*[0-9]+|[A-H][0-9]+[a-z]?\b)" % ((_H,) * 9), re.I)),
    ("after-lot", re.compile(
        r"\b(?:d[ée]pend(?:s|ent)?%s+(?:de|du|des)|depends?%s+on|empil[ée]e?%s+sur"
        r"|stacked%s+on)%s+(?:(?:la|le|l['’])%s*)?(?:lot%s+)?(?:[A-H][0-9]+[a-z]?%s+)?#?%s*[0-9]+"
        % ((_H,) * 9), re.I)),
)

GESTURE = (
    "open the whole programme at once and express order as links, not holds: a "
    "dependency (`ameesh work dependencies <lot> --add <prerequisite>`), or a "
    "branch stacked on the prerequisite's branch, in a twin lot (one feature, "
    "one agent: `ameesh work add --parent-lot <prerequisite> --branch "
    "<stacked branch>`); activation order in prod is unchanged (§5)")


def cause_of(text) -> Optional[dict]:
    """La cause typée en tête d'un hold : `{kind, decision}`, sinon None."""
    match = _CAUSE.match(" ".join(str(text or "").split()))
    if not match:
        return None
    word = match.group(1).lower()
    kind = "decision" if word in _DECISION_WORDS else "depense"
    return {"kind": kind, "decision": int(match.group(2))}


def wave_of(text) -> Optional[str]:
    """La formulation de vague d'un texte (`wave`, `next-slice`,
    `after-lot`), sinon None."""
    value = " ".join(str(text or "").split())
    for name, pattern in _WAVE:
        if pattern.search(value):
            return name
    return None


def classify(text) -> str:
    """La cause d'un hold pour le bilan : decision, depense, stop, wave,
    next-slice, after-lot ou other."""
    from . import planned_waits
    cause = cause_of(text)
    if cause:
        return cause["kind"]
    if planned_waits.is_stop_hold(text):
        return "stop"
    return wave_of(text) or "other"


def is_programme_lot(cfg, db, item: Optional[Mapping], *, now: float) -> bool:
    """Lot d'un projet qui active la signature de programme, ouvert par
    `open` (clé `programme/1:`) ou couvert par une signature valide."""
    from . import programme, work_subjects
    if not isinstance(item, Mapping) or item.get("id") is None:
        return False
    if not programme.enabled(cfg, work_subjects.lot_project(dict(item))):
        return False
    if str(item.get("unique_ref") or "").startswith(UNIQUE_PREFIX):
        return True
    return bool(programme.coverage(cfg, db, item, now=now).get("covered"))


def check_hold(cfg, db, item_id, text, *, pilot: bool,
               now: Optional[float] = None) -> None:
    """La garde du chemin d'écriture d'un `hold:` (WorkError si refusé).

    Hors lot de programme (projet sans réglage compris) : rien ne change."""
    from . import decisions, planned_waits
    if item_id is None or not planned_waits.is_hold_note(text):
        return
    planning = getattr(cfg, "project_planning", None)
    if not isinstance(planning, Mapping) or not any(
            isinstance(entry, Mapping) and entry.get("programme") is True
            for entry in planning.values()):
        return                     # aucun projet activé : pas même une lecture
    now = time.time() if now is None else now
    item = work.get(db, int(item_id))
    if not is_programme_lot(cfg, db, item, now=now):
        return
    if planned_waits.is_stop_hold(text):
        return                     # #7775 : l'arrêt d'urgence reste permis
    # une cause typée ne couvre pas une formulation de vague dans le même motif
    wave = wave_of(text)
    if wave is not None:
        raise work.WorkError(
            "lot #%s is part of a programme: a %s hold is refused, even after a typed "
            "cause (canon §17, #11411); %s" % (item_id, wave, GESTURE))
    cause = cause_of(text)
    if cause is None:
        if not pilot:
            return                 # règle 1 : la retenue du réveil de l'assigné
        raise work.WorkError(
            "lot #%s is part of a programme: a pilot hold needs a typed cause at its "
            "start, \"hold: décision #<id> …\" or \"hold: dépense #<id> …\" (a pending "
            "`ameesh decide` request), or \"hold: STOP …\"; anything else is an "
            "order between lots: %s" % (item_id, GESTURE))
    view = decisions.get(db, cause["decision"], now)
    if view is None:
        raise work.WorkError("hold refused: decision #%d not found (a typed hold cites "
                             "a pending `ameesh decide` request)" % cause["decision"])
    if view.get("state") != "pending":
        raise work.WorkError("hold refused: decision #%d is %s, nothing left to wait "
                             "for" % (cause["decision"], view.get("state")))


# --- levée automatique ----------------------------------------------------------

def lift_text(decision: int, state: str) -> str:
    return ("unhold: décision #%d %s — levée automatique du hold typé (#11411)"
            % (int(decision), state or "closed"))


def system_lift_cites(event) -> Optional[int]:
    """La décision qu'une levée de l'outillage nomme, sinon None : seule une
    levée `unhold: décision #N` écrite sous `SYSTEM_SENDER` compte."""
    if str(event.get("actor") or "") != work.SYSTEM_SENDER:
        return None
    match = re.match(r"^unhold:%s*d[ée]cision%s*#([0-9]+)\b" % (_H, _H),
                     str(event.get("note") or "").strip(), re.I)
    return int(match.group(1)) if match else None


def lift_answered(cfg, db, *, decisions_ids=None, since_ts: Optional[float] = None,
                  now: Optional[float] = None) -> list[dict]:
    """Lève les holds typés actifs dont la décision n'est plus en attente.

    `decisions_ids` borne aux décisions nommées (la réponse qui vient d'être
    donnée) ; sans lui, toutes les causes typées. La lecture ne borne pas
    l'âge par défaut : un hold actif ancien de plus de 30 jours doit être
    levé quand sa décision reçoit sa réponse, par la réponse comme par le
    balayage périodique ; `since_ts` permet de restreindre explicitement la
    lecture. Rend `[{lot, decision, state}]` des levées écrites. Une session
    médiée n'écrit rien : le balayage serveur s'en charge."""
    from . import decisions, planned_waits
    if storage.is_remote(db):
        return []
    now = time.time() if now is None else now
    since_ts = 0.0 if since_ts is None else since_ts
    wanted = None if decisions_ids is None else {int(d) for d in decisions_ids}
    cited: dict[int, set[int]] = {}
    for event in storage.of(db).work.events_noted("hold:", since_ts) or ():
        cause = cause_of(event.get("note"))
        if cause and (wanted is None or cause["decision"] in wanted):
            cited.setdefault(int(event["work_item_id"]), set()).add(cause["decision"])
    if not cited:
        return []
    states: dict[int, str] = {}
    for ids in cited.values():
        for ident in ids:
            if ident not in states:
                view = decisions.get(db, ident, now)
                states[ident] = (view or {}).get("state") or "pending"
    out = []
    for lot, ids in sorted(cited.items()):
        closed = sorted(d for d in ids if states.get(d) != "pending")
        if not closed:
            continue
        with db.transaction() as tx:
            row = storage.of(tx).work.lock(lot)
            if row is None or row["state"] in lifecycle.COMPLETED:
                continue
            events = storage.of(tx).progress.lot_hold_events(
                [lot], planned_waits.HOLD_NOTE_PATTERNS)
            holds = planned_waits.active_holds(tx, events, cfg=cfg).get(lot) or {}
            active = {(cause_of(h.get("note")) or {}).get("decision")
                      for h in holds.values()}
            for decision in closed:
                if decision not in active:
                    continue
                storage.of(tx).work.note(lot, row["state"],
                                         lift_text(decision, states[decision]),
                                         work.SYSTEM_SENDER)
                out.append({"lot": lot, "decision": decision, "state": states[decision]})
    return out


#: le balayage du livreur (`notify`) passe au plus une fois par intervalle
SWEEP_INTERVAL_S = 600.0
_last_sweep = [0.0]


def sweep(cfg, db, *, now: Optional[float] = None) -> list[dict]:
    """Le balayage périodique : relève les réponses données hors de ce
    processus (session médiée, réponse rejouée), au plus une fois par
    `SWEEP_INTERVAL_S`."""
    now = time.time() if now is None else now
    if now - _last_sweep[0] < SWEEP_INTERVAL_S:
        return []
    _last_sweep[0] = now
    return lift_answered(cfg, db, now=now)


# --- bilan -----------------------------------------------------------------------

def hold_intervals(events, *, allowed, now: float) -> list[dict]:
    """Les intervalles de hold d'un journal (un lot), selon les règles de
    `planned_waits.active_holds` : un hold tient jusqu'à sa levée (l'auteur
    la sienne, un pilote toutes, l'outillage celles de la décision citée) ou
    jusqu'à un changement d'état (une transition automatique ne lève qu'une
    retenue ordinaire). Rend `[{lot, by, note, since, until}]`."""
    from . import planned_waits
    out = []
    held: dict[str, dict] = {}

    def end(holds, at):
        for hold in holds:
            out.append(dict(hold, until=at))

    previous = None
    for event in sorted(events or (), key=lambda e: (float(e.get("created_ts") or 0.0),
                                                     int(e.get("id") or 0))):
        at = float(event.get("created_ts") or 0.0)
        state = event.get("state")
        if previous is not None and state != previous:
            if planned_waits.is_automatic_transition(event):
                gone = [w for w, h in held.items() if not h["pilot"]]
            else:
                gone = list(held)
            end([held.pop(w) for w in gone], at)
        previous = state
        text = str(event.get("note") or "").strip()
        who = str(event.get("actor") or "")
        if planned_waits.is_hold_note(text):
            if who in held:
                end([held.pop(who)], at)
            held[who] = {"lot": int(event["work_item_id"]), "by": who, "note": text,
                         "since": at, "pilot": bool(allowed(who))}
        elif planned_waits.is_lift_note(text):
            cited = system_lift_cites(event)
            if cited is not None:
                gone = [w for w, h in held.items()
                        if (cause_of(h["note"]) or {}).get("decision") == cited]
            elif allowed(who):
                gone = list(held)
            else:
                gone = [who] if who in held else []
            end([held.pop(w) for w in gone], at)
    end(held.values(), now)
    return out


def report(cfg, db, *, project: Optional[str] = None, since_ts: float,
           now: float) -> dict:
    """Heures de hold par projet et par cause, pour les holds posés depuis
    `since_ts` (`ameesh-programme-holds/1`). Les intervalles chevauchants de
    deux auteurs comptent chacun : c'est le temps de chaque retenue."""
    from . import planned_waits, work_subjects
    ids = sorted({int(e["work_item_id"])
                  for e in storage.of(db).work.events_noted("hold:", since_ts) or ()})
    projects: dict[str, dict] = {}
    if not ids:
        return {"schema": REPORT_SCHEMA, "project": project, "since_ts": since_ts,
                "projects": projects}
    items = {i: work.get(db, i) or {} for i in ids}
    if project:
        ids = [i for i in ids if work_subjects.lot_project(items[i]) == project]
    events = list(storage.of(db).progress.lot_hold_events(
        ids, planned_waits.HOLD_NOTE_PATTERNS) or ()) if ids else []
    actors = sorted({str(e.get("actor") or "") for e in events if e.get("actor")})
    allowed = planned_waits.lift_authority(db, cfg, names=actors)
    by_lot: dict[int, list] = {}
    for event in events:
        by_lot.setdefault(int(event["work_item_id"]), []).append(event)
    for lot, lot_events in by_lot.items():
        name = work_subjects.lot_project(items.get(lot) or {}) or "-"
        row = projects.setdefault(name, {"hours": 0.0, "causes": {}})
        for interval in hold_intervals(lot_events, allowed=allowed, now=now):
            if interval["since"] < since_ts:
                continue
            hours = max(0.0, interval["until"] - interval["since"]) / 3600.0
            cause = row["causes"].setdefault(classify(interval["note"]),
                                             {"hours": 0.0, "holds": 0, "lots": []})
            cause["hours"] += hours
            cause["holds"] += 1
            if lot not in cause["lots"]:
                cause["lots"].append(lot)
            row["hours"] += hours
    for row in projects.values():
        row["hours"] = round(row["hours"], 1)
        for cause in row["causes"].values():
            cause["hours"] = round(cause["hours"], 1)
            cause["lots"].sort()
    return {"schema": REPORT_SCHEMA, "project": project, "since_ts": since_ts,
            "projects": dict(sorted(projects.items()))}


# --- ouverture du programme en une fois --------------------------------------------

def parse_depends(values, features) -> dict[str, list[str]]:
    """`--depends <fonctionnalité>=<prérequis>[,<prérequis>…]`, fonctionnalités
    de la signature seulement."""
    listed = set(features)
    out: dict[str, list[str]] = {}
    for value in values or ():
        feature, sep, rest = str(value).partition("=")
        feature = feature.strip()
        needs = [n.strip() for n in rest.split(",") if n.strip()]
        if not sep or not feature or not needs:
            raise work.WorkError("--depends %r: <feature>=<prerequisite>[,…]" % value)
        for name in [feature] + needs:
            if name not in listed:
                raise work.WorkError("--depends: %s is not a feature of the programme "
                                     "(%s)" % (name, ", ".join(features)))
        if feature in needs:
            raise work.WorkError("--depends: %s cannot depend on itself" % feature)
        out.setdefault(feature, [])
        out[feature].extend(n for n in needs if n not in out[feature])
    return out


def open_programme(cfg, db, decision_id: int, *, depends=(), actor: str,
                   now: float) -> dict:
    """Crée (ou retrouve) tous les lots de la signature `decision_id`.

    Rend `{decision, programme, project, carrier, lots: [{feature, lot,
    created, subject_created, depends}]}`. Refuse une signature invalide
    (non signée, échue, option refusée…) : seule une signature que
    `programme.signatures` retient ouvre le programme."""
    from . import decisions, programme, work_dependencies, work_subjects
    view = decisions.get(db, int(decision_id), now)
    if view is None:
        raise work.WorkError("decision #%s not found" % decision_id)
    project = str(view.get("project") or "")
    if not programme.enabled(cfg, project):
        raise work.WorkError("project %s does not enable programme signatures "
                             "(project_planning.%s.programme: true)" % (project or "-",
                                                                        project or "<p>"))
    sign = next((s for s in programme.signatures(db, project, now=now)
                 if s["decision"] == int(decision_id)), None)
    if sign is None:
        raise work.WorkError("decision #%s is not a valid signed programme/1 of %s "
                             "(answered with a granted option, signed, current, not "
                             "expired)" % (decision_id, project))
    carrier = view.get("lot")
    if carrier is None or not str(carrier).isdigit() or work.get(db, int(carrier)) is None:
        raise work.WorkError("decision #%s has no lot: its lot carries the programme "
                             "(part_of)" % decision_id)
    carrier = int(carrier)
    features = list(sign["features"])
    needs = parse_depends(depends, features)
    lots: dict[str, dict] = {}
    for slug in features:
        subject = work_subjects.find(db, slug, project=project)
        subject_created = False
        if subject is None:
            subject, subject_created = work_subjects.add(
                db, slug, slug, project=project, actor=actor)
        title = str(subject.get("title") or slug)
        body = ("Fonctionnalité %s du programme %s (décision #%d, canon §17) : "
                "ouverte avec tout le périmètre, sans hold de vague. L'ordre entre "
                "fonctionnalités est une dépendance ou une branche empilée ; écrire "
                "cette tranche ne l'active pas en prod (§5)."
                % (slug, sign["programme"], int(decision_id)))
        item = work.add(db, title="%s — %s" % (sign["programme"], title),
                        type="evolution", source="programme:%s" % sign["programme"],
                        app=project, body=body, actor=actor, cfg=cfg,
                        unique_ref="%s%s:%s:%s" % (UNIQUE_PREFIX, project,
                                                   sign["programme"], slug))
        lot = int(item["id"])
        created = not item.get("existing")
        attached = {int(r.get("id") or 0) for r in
                    storage.of(db).work.subject_items(subject_id=int(subject["id"])) or ()}
        if lot not in attached:
            work_subjects.attach(db, lot, slug, actor=actor)
        work_dependencies.add_link(db, lot, carrier, "part_of", actor=actor)
        lots[slug] = {"feature": slug, "lot": lot, "created": created,
                      "subject_created": subject_created, "depends": needs.get(slug, [])}
    for slug, entry in lots.items():
        for need in entry["depends"]:
            work_dependencies.add(db, entry["lot"], lots[need]["lot"], actor=actor)
    return {"decision": int(decision_id), "programme": sign["programme"],
            "project": project, "carrier": carrier,
            "lots": [lots[s] for s in features]}

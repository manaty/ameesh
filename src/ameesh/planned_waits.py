# SPDX-License-Identifier: AGPL-3.0-only
"""Explicit planned waits for lots (L368); never infer dependencies from prose.

A wait is declared, never guessed: a future planned start, an open commitment,
an explicit blocking dependency — or an explicit **hold** (#1664), the note a
pilot writes when the lot is parked on a gate no open lot carries (operator
window, human decision). The hold stops the stale reminders and the SLO
breaches, like any other planned wait, until the lot changes state or the hold
is explicitly lifted. #5758: an automatic transition of the tooling (review
quorum, freeze, designation, sync) is not a gesture — it does not lift a
pilot's hold; only a transition by an agent or a human does, the same as an
`unhold:` note. An ordinary hold (the assignee's, rule 1) keeps following any
state change. Only a pilot's hold counts here (`pilot_holds`), and the write
path authenticates that claim (`work.check_wait_note`); the runner wake keeps
its own, older convention (`LotSessions.HOLD_PREFIX`).

#2378: a lot in `waiting_human` with an open decision request (`ameesh decide
ask`) waits for its decider until the request's deadline; past the deadline,
the ordinary alerts come back.

#3498: a pilot's hold may declare its external executor and the gesture
expected (`hold: attente avatar : <geste>`, `hold: attente owner : <geste>`,
optionally dated `(due 2026-10-25 12:00 UTC)` or `[réveil programmé: …]`).
`external_hold` reads that declaration; the debit keeps the lot out of the
agent waits and reports the reminder to the avatar or owner.

#4235: a pilot hold may declare an **observation window** — a wanted, dated
wait (`hold: fenêtre : <motif>`, with its deadline armed by `--wake-at`) —
read by `observation_hold`; the debit lists it apart until the deadline.
"""
from __future__ import annotations

import contextlib
import datetime
import math
import os
import re
import threading
import time

from . import plan, storage, work_lifecycle as lifecycle
from .storage.interface import HOLD_NOTE_WHITESPACE, LotSessions

_LOT = re.compile(r"^(?:(?:task|lot)\s*#?\s*|#)?([0-9]{1,18})$", re.I)
_PACKAGE = re.compile(r"^(?:lot|package|workpackage)\s+(\S+)$", re.I)

#: external hold: the commitment names the gate it waits for (`gate:<name>`,
#: or `external:<name>`), and holds the lot until the end of its due day.
_GATE = re.compile(r"^(?:gate|external):(\S+)$", re.I)

#: #2335 : une PR de paquet est une branche `integration/**` ; son manifeste
#: (corps du lot porteur) nomme les unités avec leur tête gelée — `#1234 @
#: abcdef0`, `#1234 abcdef0`, `#1234@abcdef0`, la forme des manifestes réels
#: (#1342, #2085, #2270, #2277, #2347). Un `#N` cité en prose (« #2203
#: exclu », « garder #1024 », « admis mais exclu ») n'est **pas** une unité :
#: le taire masquerait justement l'alerte d'un lot qui attend son auteur.
#: Une référence collée à un mot ou à un chemin (`manaty/ameesh#1697`) est
#: écartée de même.
_PACKET_BRANCH = "integration/"
_UNIT = re.compile(r"(?<![\w/])#([0-9]{1,18})\s*@?\s*([0-9a-fA-F]{7,40})\b")


def hold_end(due_on):
    """End of the due day (the day counts in full), or None without a date.

    A hold always ends: past this instant the ordinary inactivity rule
    applies again, like `engagement_overdue`, which also counts the due day
    in full and only fires the next day.
    """
    try:
        day = datetime.date.fromisoformat(str(due_on)[:10])
        return plan.day_start_ts((day + datetime.timedelta(days=1)).isoformat())
    except (TypeError, ValueError, OverflowError):
        return None

#: #1664 : le préfixe de la note de retenue — le même que celui du réveil
#: (règle 1, `LotSessions.HOLD_PREFIX`).
_HOLD = re.compile("^" + re.escape(LotSessions.HOLD_PREFIX), re.I)
#: les notes de levée explicite ; un changement d'état lève les holds
#: ordinaires. Un hold de pilote attend un geste : une transition automatique de
#: l'outillage ne le lève pas (`is_automatic_transition`, #5758).
_SPACE = "[" + HOLD_NOTE_WHITESPACE + "]"
# Expliciter aussi les variantes Unicode de IGNORECASE absentes d'ARE.
_LIFT = re.compile(
    f"^(?:unhold|hold{_SPACE}+(?:l[iİı]fted|relea[sſ]ed|cleared)){_SPACE}*:", re.I)
#: #1664 : motifs donnés au stockage pour la lecture groupée ciblée
#: (`Progress.lot_hold_events`) — exactement `_HOLD` et `_LIFT` (syntaxe `re`
#: côté repli, ARE côté pilote PostgreSQL) : toutes les notes hold/levée,
#: aucune note ordinaire. Le filtre exact reste ici.
HOLD_NOTE_PATTERNS = (_HOLD.pattern, _LIFT.pattern)
#: #3373 : le mot « hold » suivi d'un séparateur (`hold :`, `hold (pilote) :`,
#: `Hold —`) — une retenue apparente qui n'en est pas une : le préfixe exact
#: est `hold:` sans blanc. Un trait d'union collé (`hold-up:`) reste une note
#: ordinaire, comme le veut le motif exact.
_HOLD_LIKE = re.compile(r"^hold(?=[\s:(])", re.I)

#: #7775 : les mots d'arrêt d'un hold. La forme **structurée** d'un hold
#: d'arrêt est `hold: STOP …` : le motif s'ouvre sur l'un de ces mots. Le même
#: vocabulaire reconnaît un mot d'arrêt dans un texte libre (note ou courrier),
#: où il compte n'importe où dans le texte (#7761).
_STOP_WORD = re.compile(
    r"\b(?:stop|arr[êe]t|suspend(?:re|u|ue|us|ues|ez|ons)?|"
    r"annul(?:er|e|é|ée|ez)|halt)\b", re.I)
#: #7775 : le hold d'arrêt structuré. Un hold ordinaire (« hold: aucun geste
#: avant le go owner ») ne bloque pas un acte, même si son texte cite un arrêt
#: plus loin : le garde ne lit que la tête du motif.
_STOP_HOLD = re.compile(
    "^" + re.escape(LotSessions.HOLD_PREFIX) + "[" + HOLD_NOTE_WHITESPACE + "]*"
    r"(?:" + _STOP_WORD.pattern + ")", re.I)

#: #5484 : une note qui annonce en **prose** la levée d'un hold (« le hold du
#: staging est levé », « holds lifted ») ne lève rien : le journal ne lit que
#: la forme exacte `_LIFT`. Le chemin d'écriture prévient quand un hold est
#: actif sur le lot et que la note annonce pourtant sa levée. Le mot de levée
#: et le hold sont lus dans la même phrase ; les mots autour disent si la
#: levée est acquise — `pas`, `peut être`, `sera`, `une fois`, `jusqu'à`,
#: `demandée`… ne l'annoncent pas.
_HOLD_WORD = re.compile(r"\bholds?\b", re.I)
_LIFT_WORD = re.compile(r"\b(?:lev[ée]e?s?|lifted|released|cleared)\b", re.I)
_WORD = re.compile(r"\w+(?:['’\-]\w+)*", re.UNICODE)
_NOT_ANNOUNCED = frozenset((
    # négation
    "pas", "jamais", "plus", "guère", "aucun", "aucune", "ni", "not", "never",
    # modal, futur, condition, conservation
    "peut", "peuvent", "pourrait", "pourraient", "doit", "doivent",
    "devrait", "devraient", "devra", "devront", "sera", "seront",
    "serait", "seraient", "être", "va", "vont", "aller", "bientôt",
    "prochainement", "avant", "quand", "lorsque", "si", "fois", "après",
    "dès", "reste", "rester", "resterait", "resteront", "encore",
    "toujours", "train", "point", "soit", "soient", "jusqu'à",
    "maintenu", "maintenue", "maintenus", "maintenues", "garde", "gardé",
    "gardée", "gardés", "gardées",
    # anglais
    "will", "would", "should", "must", "may", "might", "can", "could",
    "be", "being", "yet", "still", "until",
))
#: une levée **demandée** n'est pas une levée faite (le débit conseille
#: justement de la demander) ; le mot suit souvent le hold.
_NOT_CLAIMED_AFTER = frozenset((
    "demande", "demandé", "demandée", "demandés", "demandées", "demander",
    "requis", "requise", "requises", "requested", "asked", "ask",
))


def announces_lift(text) -> bool:
    """#5484 : la note annonce en prose la levée d'un hold.

    Une telle note ne lève rien (`is_lift_note` ne lit que `unhold:`/`hold
    lifted:`…). Le chemin d'écriture s'en sert pour prévenir, quand un hold est
    actif, au lieu de laisser le débit garder l'attente. Une forme exacte n'est
    jamais une annonce en prose ; une négation, un modal, un futur, une
    condition, une demande ou une question n'en sont pas une non plus."""
    value = str(text or "").strip()
    if not value or is_hold_note(value) or is_lift_note(value):
        return False
    if not _HOLD_WORD.search(value) or not _LIFT_WORD.search(value):
        return False
    for sentence in re.finditer(r"[^.!?;\n]+[.!?;]?", value):
        chunk = sentence.group()
        if chunk.rstrip().endswith("?"):
            continue                    # question, pas une annonce
        words = [match.group().lower() for match in _WORD.finditer(chunk)]
        for index, word in enumerate(words):
            if not _LIFT_WORD.fullmatch(word):
                continue
            hold = _nearest_hold(words, index)
            if hold is None:
                continue
            first, last = min(index, hold), max(index, hold)
            span = words[first + 1:last]
            before = words[max(0, first - 2):first]
            after = words[last + 1:last + 3]
            around = span + before
            if any(token in _NOT_ANNOUNCED for token in around):
                continue
            if any(token in _NOT_CLAIMED_AFTER for token in after):
                continue
            if any(re.search(r"-(?:il|elle|on|ils|elles|ce)$", token)
                   for token in around):
                continue                # inversion : une question
            return True
    return False


def _nearest_hold(words, lift: int) -> int | None:
    """L'indice du hold le plus proche de `lift`, avant (une phrase courte) ou
    juste après pour la forme nominale (`levée du hold`)."""
    for back in range(lift - 1, max(-1, lift - 13), -1):
        if _HOLD_WORD.fullmatch(words[back]):
            return back
    for ahead in range(lift + 1, min(len(words), lift + 5)):
        if _HOLD_WORD.fullmatch(words[ahead]):
            return ahead
    return None


def is_hold_note(text) -> bool:
    """#1664 : la note qui pose une retenue (`hold: <raison>`). Le préfixe est
    celui du réveil (règle 1) ; seule la retenue d'un pilote compte pour la
    stagnation (`pilot_holds`)."""
    return bool(_HOLD.match(str(text or "").strip()))


def is_stop_hold(text) -> bool:
    """#7775 : la forme structurée d'un hold d'arrêt (`hold: STOP …`).

    Un hold ne vaut arrêt que si son motif s'ouvre sur un mot d'arrêt. Un hold
    ordinaire (« hold: aucun geste avant le go owner ») ne bloque pas un acte,
    même si le texte cite un arrêt plus loin ; la graphie `hold: STOP` est la
    forme écrite et testée du hold d'arrêt."""
    return bool(_STOP_HOLD.match(str(text or "").strip()))


def contains_stop(text) -> bool:
    """#7761/#7775 : un mot d'arrêt dans un texte libre (note ou courrier)."""
    return bool(_STOP_WORD.search(str(text or "")))


def ready_hold_warning(db, item_id: int, text: str) -> str:
    """#7205 : l'avertissement d'un `hold: …` posé sur un lot validé.

    Le lot est relu et n'attend que son paquet. Écrite par un pilote, la note
    est une retenue que `scripts/paquet-candidats.py` lit (`pilot-hold`) : le
    lot sort du paquet suivant jusqu'à `unhold: <raison>`. Le 13/11, les
    accusés d'alertes SLO ainsi écrits ont écarté cinq lots validés de h-06.
    La note est écrite ; la CLI dit l'effet. Chaîne vide sinon."""
    if not is_hold_note(text):
        return ""
    from . import work
    item = work.get(db, item_id) or {}
    if item.get("state") != "validated":
        return ""
    return ("lot %s is validated: a pilot's \"hold: …\" is read by "
            "scripts/paquet-candidats.py as `pilot-hold` and drops the lot from the "
            "next package until \"unhold: <reason>\". To acknowledge an alert, "
            "write a plain note (#7205)" % item_id)


def is_lift_note(text) -> bool:
    """#1664 : la note qui lève explicitement une retenue (`unhold:`,
    `hold lifted:`/`released:`/`cleared:`)."""
    return bool(_LIFT.match(str(text or "").strip()))


def is_hold_lookalike(text) -> bool:
    """#3373 : une graphie de retenue qui n'en est pas une.

    `hold :`, `hold (pilote) :`, `Hold —` ne portent pas le préfixe exact
    `hold:` : rien ne s'arrête, et l'auteur croit pourtant le lot retenu. Le
    chemin d'écriture refuse ces variantes avec la forme exacte ; les vraies
    notes de retenue et de levée, et les notes ordinaires (`hold-up:`,
    `holding pattern`), ne sont pas visées."""
    value = str(text or "").strip()
    return bool(_HOLD_LIKE.match(value)) and not is_hold_note(value) \
        and not is_lift_note(value)


#: #5735 : une marque de retenue ou de levée **enfouie** — en tête d'une ligne
#: suivante, ou après une fin de phrase (`.`, `;`, `!`, `?`) — n'est lue par
#: personne : le journal ne lit que la tête de la note. Le 03/11 22:49, la note
#: « Correction: … (not #3269). hold: attente externe : … » de #5684 n'a rien
#: retenu, et le lot a crié en retard au matin. Une citation reste possible
#: entre guillemets ou accents graves (« hold: », `hold:`), ou au fil d'une
#: phrase (« le préfixe hold: »), qui ne sont pas des débuts de phrase.
_BURIED_START = re.compile(r"(?:\n|[.;!?])[" + HOLD_NOTE_WHITESPACE + r"]*")


def buried_hold_marker(text) -> str | None:
    """#5735 : la marque `hold:`/`unhold:` enfouie dans la note, ou None.

    Rend le fragment qui commence par la marque (pour le message de refus).
    Une note qui commence déjà par une marque n'est pas visée : sa tête est
    lue, la suite est son motif. Les graphies voisines (#3373) ne sont pas
    cherchées au milieu d'un texte : « Hold on » y reste de la prose."""
    note = str(text or "").strip()
    if not note or is_hold_note(note) or is_lift_note(note):
        return None
    for match in _BURIED_START.finditer(note):
        if match.end() == 0:
            continue
        tail = note[match.end():]
        if is_hold_note(tail) or is_lift_note(tail):
            return tail.split("\n", 1)[0][:80]
    return None


#: #3498 : un hold peut nommer son exécutant externe (avatar ou owner) et le
#: geste attendu — `hold: attente avatar : <geste>`, `hold: attente owner :
#: <geste>`, `hold: attente externe (avatar) : <geste>`. #3773 : il peut aussi
#: déclarer un tiers extérieur sans nommer l'avatar ou l'owner — `hold:
#: attente externe : revue Apple`. Le tiers est alors dans le geste et
#: l'exécutant rendu est `externe`. Une échéance facultative `(due
#: 2026-10-25 12:00 UTC)` ou `(échéance …)`, avant ou après le geste, borne la
#: relance ; sans elle, le débit relance après son seuil.
#: #7634 : un exécutant nommé hors vocabulaire n'est une route humaine que si
#: l'appelant fournit son nom au runtime (avatar du canon, `report` configure
#: dont le registre dit l'agent `responsible`, agent externe rattaché à un
#: humain). Le cœur ne connaît aucun nom d'avatar, et un nom ordinaire
#: (`pilote`, `relecture`, `CI`, `mesh-design`) reste une attente d'agent.
_EXECUTOR_NAME = r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ0-9._@-]*"
_EXTERNAL_HEAD = re.compile(
    r"(?<![\w])attente\s+"
    r"(?:externe\s*[\(\[]?\s*)?"
    r"(?:de\s+la\s+|du\s+|de\s+l'|de\s+)?"
    r"(?P<who>%s)" % _EXECUTOR_NAME + r"\s*(?:[\)\]]\s*)?"
    r"(?P<tail>.*)", re.I | re.S)
_EXTERNAL_COMMA_HEAD = re.compile(
    r"^hold:\s*attente\s+(?P<who>%s)\s*," % _EXECUTOR_NAME, re.I)
_EXTERNAL_WRITE_HEAD = re.compile(
    r"^hold:\s*attente\s+(?:owner|avatar)\b", re.I)
_EXTERNAL_COMMA = re.compile(r"^\s*,\s*(?P<gesture>.+)$", re.S)
_EXTERNAL_DUE = re.compile(
    r"\s*[\(\[]\s*(?:échéance|echeance|due|au\s+plus\s+tard|jusqu'au|avant\s+le)"
    r"\s*:?\s*(?P<date>[^\)\]]+?)\s*[\)\]]", re.I)
_EXTERNAL_SEP = re.compile(r"^\s*:\s*(?P<gesture>.+)$", re.S)
_EXTERNAL_DASH = re.compile(r"^\s*[—–-]\s*(?P<gesture>.+)$", re.S)
_EXTERNAL_WAKE = re.compile(r"\[\s*réveil programmé\s*:\s*(?P<date>[^\]]+)\]",
                            re.I)
_EXTERNAL_TOKEN = re.compile(r"(?:^|\s)wake_at=\S+", re.I)
_EXTERNAL_EXECUTORS = {"avatar": "avatar", "owner": "owner",
                       "propriétaire": "owner", "proprietaire": "owner",
                       "externe": "externe"}


def external_hold(text, *, executors=()) -> dict | None:
    """#3498 : la déclaration d'attente externe portée par un hold, ou None.

    Rend `{executor, gesture, due}` : `executor` est `avatar`, `owner`
    (`propriétaire` est normalisé) ou `externe` pour un tiers non nommé
    (#3773, `hold: attente externe : revue Apple`), `gesture` le texte attendu
    après le séparateur, `due` la date déclarée (texte brut, pour
    `debit.parse_wake_due`) ou None. Une déclaration sans geste n'est pas une
    déclaration : le hold reste une attente ordinaire, et rien n'est deviné
    depuis la prose (« attente de l'avatar depuis 3 h » ne déclare pas).
    #7309 : la virgule est acceptée seulement dans l’en-tête ancré
    `hold: attente <exécutant>, <geste>`.

    `executors` sont les noms de route humaine connus au runtime (#7634) :
    un nom hors vocabulaire n'est accepté que s'il y figure, et il est alors
    normalisé `avatar`. Sans ce set, un nom ordinaire (`pilote`, `relecture`,
    `CI`, `mesh-design`) n'est pas une attente externe."""
    note = str(text or "").strip()
    match = _EXTERNAL_HEAD.search(note)
    if not match:
        return None
    # #7634 : un nom propre n'est une route que si l'appelant l'a résolu au
    # runtime (canon, configuration, registre) ; le cœur ne le connaît pas.
    raw = match.group("who").strip()
    who = _EXTERNAL_EXECUTORS.get(raw.casefold())
    if who is None:
        known = {str(name).strip().casefold() for name in executors or () if name}
        if raw.casefold() not in known:
            return None
        who = "avatar"
    tail = match.group("tail")
    head_due = _EXTERNAL_DUE.match(tail)
    if head_due:
        tail = tail[head_due.end():]
    separator = _EXTERNAL_SEP.match(tail) or _EXTERNAL_DASH.match(tail)
    # #7309: a comma declares a wait only directly after the hold header.
    if not separator and _EXTERNAL_COMMA_HEAD.match(note):
        separator = _EXTERNAL_COMMA.match(tail)
    if not separator:
        return None
    gesture = _EXTERNAL_DUE.sub("", separator.group("gesture"))
    gesture = _EXTERNAL_WAKE.sub("", gesture)
    gesture = _EXTERNAL_TOKEN.sub("", gesture).strip(" ;,.")
    if not gesture:
        return None
    due = _EXTERNAL_DUE.search(note) or _EXTERNAL_WAKE.search(note)
    return {"executor": who, "gesture": gesture,
            "due": due.group("date").strip() if due else None}


def external_hold_warning(text) -> str:
    """#7309: warn when a leading external wait cannot be classified."""
    note = str(text or "").strip()
    if _EXTERNAL_WRITE_HEAD.match(note) and external_hold(note) is None:
        return ('external wait not recognized; write "hold: attente owner : '
                '<gesture>" (or avatar); use a colon, dash or comma followed '
                'by the expected gesture')
    return ""


#: #4235 : une **fenêtre d'observation** est une attente voulue et **datée**,
#: déclarée dans le hold du pilote : `hold: fenêtre : <motif>` (ou `hold:
#: fenêtre d'observation : …`, `hold: observation : …`, et depuis #6888
#: `hold: window : …` ou `hold: observation window : …`), avec le préambule du
#: journal (`hold: (pilote …) Fenêtre d'observation voulue : …`). Son échéance
#: est celle que `--wake-at` écrit (`[réveil programmé: …]`), ou une date
#: déclarée `(due …)`/`(échéance …)`. Sans échéance écrite, ce n'est pas une
#: fenêtre : le débit ne devine pas quand l'attente finit, et le hold reste
#: une attente ordinaire.
_OBSERVATION_HOLD = re.compile(
    r"^hold:\s*(?:\([^)\n]*\)\s*)?"
    # #6888 : la CLI parle anglais depuis L156c ; « window » et
    # « observation window » déclarent la même fenêtre que « fenêtre ».
    r"(?P<head>fen[êe]tre(?:\s+d['’]observation)?|observation\s+window"
    r"|observation|window)\b"
    r"(?P<tail>.*)$", re.I | re.S)


def observation_hold(text, *, due: str | None = None,
                     require_due: bool = True) -> dict | None:
    """#4235 : la déclaration d'une fenêtre d'observation, ou None.

    Rend `{motif, due}` : `motif` est ce qui est attendu à l'échéance (le
    texte déclaré, sans la date), `due` la date écrite (texte brut, pour
    `debit.parse_wake_due`). Une note sans motif ou sans échéance ne déclare
    rien (le sens sûr : elle reste une attente d'agent), et une graphie de
    hold (`hold :`) n'est pas un hold. `due` peut porter le réveil armé à
    part par le même pilote après ce hold (contrôlé par l'appelant, #7510).
    `require_due=False` conserve une déclaration sans date pour le diagnostic."""
    note = str(text or "").strip()
    match = _OBSERVATION_HOLD.match(note)
    if not match:
        return None
    # Le réveil programmé date la fenêtre ; une parenthèse peut dater une
    # décision citée dans le motif (#6675), même avec une date illisible.
    found = (_EXTERNAL_WAKE.search(match.group("tail"))
             or _EXTERNAL_DUE.search(match.group("tail")))
    if require_due and due is None and not found:
        return None
    motif = _EXTERNAL_DUE.sub("", match.group("tail"))
    motif = _EXTERNAL_WAKE.sub("", motif)
    motif = _EXTERNAL_TOKEN.sub("", motif).strip(" \t:;,.—–-")
    if not motif:
        return None
    if due is None and found:
        due = found.group("date").strip()
    return {"motif": motif, "due": due}


def observation_due(text, *, due: str | None = None) -> tuple[dict | None, float | None]:
    """#4235/#5735 : la fenêtre déclarée par la note et son échéance lue.

    Rend `(fenêtre, échéance)` : `(None, None)` hors fenêtre, `(fenêtre,
    None)` quand l'échéance manque ou est illisible (le débit le signale, le sens
    sûr est alors une attente ordinaire). La lecture de l'échéance est celle
    du réveil (`debit.parse_wake_due`), partagée par le débit et le SLO."""
    window = observation_hold(text, due=due, require_due=False)
    if window is None:
        return None, None
    from .debit import parse_wake_due       # import tardif : pas de cycle
    return window, (parse_wake_due("(due %s)" % window["due"])
                    if window["due"] else None)


def observation_for_hold(hold: dict, *, wake: dict | None = None
                         ) -> tuple[dict | None, float | None]:
    """#7511: même échéance pour le débit et le SLO, y compris réveil séparé.

    Le réveil encore armé doit venir du même auteur, au plus tôt avec le hold.
    Le contrôle de l'autorité du pilote reste chez l'appelant.
    """
    due = None
    if (wake and wake.get("by") and wake.get("due_ts") is not None
            and " ".join(str(wake["by"]).split()).casefold()
            == " ".join(str(hold.get("by") or "").split()).casefold()
            and float(wake.get("since") or 0.0)
            >= float(hold.get("since") or 0.0)):
        due = datetime.datetime.fromtimestamp(
            wake["due_ts"], tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
    return observation_due(hold.get("note"), due=due)


#: #10167 : au-delà de cette durée entre la pose du réveil et son échéance, le
#: réveil daté de l'assigné ne range plus son hold parmi les fenêtres : un
#: rendez-vous lointain n'excuse pas une attente d'agent.
SELF_WAKE_MAX_S = 7 * 86400.0


def self_wake_window(hold: dict, *, wake: dict | None, now: float,
                     max_s: float = SELF_WAKE_MAX_S) -> dict | None:
    """#10167 : le hold de l'assigné couvert par son propre réveil daté.

    Les consignes des agents (`adapters.SCHEDULED_WAKE_PROMPT`) disent
    d'écrire `hold: … --wake-at` : le réveil armé du **même auteur**, posé
    avec le hold ou après, à échéance future et à moins de `max_s` de sa
    pose, date l'attente comme une fenêtre. Rend `{motif, due, due_ts}` ou
    None (réveil absent, d'un autre, échu, illisible ou trop lointain).
    L'appelant vérifie que le hold est celui de l'assigné."""
    if not wake or wake.get("due_ts") is None or not hold.get("by"):
        return None
    if (" ".join(str(wake.get("by") or "").split()).casefold()
            != " ".join(str(hold["by"]).split()).casefold()):
        return None
    posed = float(wake.get("since") or 0.0)
    due_ts = float(wake["due_ts"])
    if posed < float(hold.get("since") or 0.0):
        return None
    if due_ts <= float(now) or due_ts - posed > float(max_s):
        return None
    motif = re.sub(r"^hold\s*:\s*", "", str(hold.get("note") or "").strip(),
                   flags=re.I)
    motif = _EXTERNAL_WAKE.sub("", motif)
    motif = _EXTERNAL_TOKEN.sub("", motif).strip(" \t:;,.—–-")
    return {"motif": motif or "reprendre le lot",
            "due": datetime.datetime.fromtimestamp(
                due_ts, tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "due_ts": due_ts}


def expired_window(holds: dict | None, now: float, *, events=()) -> float | None:
    """#5735 : l'échéance passée de la fenêtre qui retient seule le lot.

    `holds` est l'entrée d'un lot dans `active_holds` (`{auteur: hold}`). Rend
    la dernière échéance quand **toutes** les retenues de pilote actives sont
    des fenêtres (#4235) échues ; sinon None : une fenêtre non échue, un hold
    de pilote ordinaire ou une échéance illisible tiennent encore le lot. À
    l'échéance, le débit rend le hold à l'attente ordinaire ; le SLO reprend
    alors son horloge à cette échéance, pas à la pose de la fenêtre."""
    pilots = [hold for hold in (holds or {}).values() if hold.get("pilot")]
    if not pilots:
        return None
    from .debit import wake_state
    # Le journal du SLO nomme son horodatage `created_ts`, celui du débit
    # `at_ts`. Le réveil consommé/annulé est écarté par le même lecteur.
    wake = wake_state({**event, "at_ts": event.get("at_ts", event.get("created_ts"))}
                      for event in events)
    dues = []
    for hold in pilots:
        window, due_ts = observation_for_hold(hold, wake=wake)
        if window is None or due_ts is None or float(due_ts) > float(now):
            return None
        dues.append(float(due_ts))
    return max(dues)


def open_window(holds: dict | None, now: float, *, events=()) -> float | None:
    """#8199 : l'échéance d'une fenêtre d'observation **non échue** du lot.

    `holds` est l'entrée d'un lot dans `active_holds` (`{auteur: hold}`).
    Rend la plus proche échéance encore à venir d'une fenêtre de pilote, ou
    None. Le repli du découpage s'en sert (débit et remplissage de file) :
    une fenêtre déclarée veut dire « aucune relance avant l'échéance », même
    si la file reste vide. Une échéance illisible ne tient rien (le sens sûr
    est le repli, comme `expired_window`).
    """
    pilots = [hold for hold in (holds or {}).values() if hold.get("pilot")]
    if not pilots:
        return None
    from .debit import wake_state
    wake = wake_state({**event, "at_ts": event.get("at_ts", event.get("created_ts"))}
                      for event in events)
    dues = []
    for hold in pilots:
        window, due_ts = observation_for_hold(hold, wake=wake)
        if window is None or due_ts is None or float(due_ts) <= float(now):
            continue
        dues.append(float(due_ts))
    return min(dues) if dues else None


#: #5758 : une transition **automatique** de l'outillage — quorum d'avis,
#: gel, désignation, sync — n'est pas un geste : elle ne lève pas un hold de
#: pilote. L'outil signe ces écritures sous son nom (`work.SYSTEM_SENDER` =
#: « ameesh », ou une de ses passes `ameesh:…`), sous celui de ses portes
#: (`device-gates (runner …)`) ou de ses relevés de fusion (`git:<cible>`,
#: `composition:<paquet>`) ; une transition d'agent ou d'humain, elle, est un
#: geste. Le journal ciblé (`lot_hold_events`) ne transfère pas le texte des
#: transitions : l'acteur est la seule marque lisible, d'où la signature de
#: l'outil au chemin d'écriture.
_AUTOMATIC_ACTOR = re.compile(
    r"^(?:ameesh(?::|$)|device-gates(?: |$)|git:|composition:)")


def is_automatic_transition(event) -> bool:
    """#5758 : cette transition d'état est-elle une écriture de l'outillage ?

    Le quorum d'avis, le gel, la désignation et la sync changent l'état sans
    geste d'agent : ils ne lèvent pas un hold de pilote. L'outil écrit ces
    transitions sous son nom (`SYSTEM_SENDER`, ses passes, ses portes et ses
    relevés de fusion) ; toute autre transition est un geste d'agent ou
    d'humain et lève le hold."""
    actor = str(event.get("actor") or "").strip()
    return bool(actor) and bool(_AUTOMATIC_ACTOR.match(actor))


def explicit_holds(events, *, allowed=None) -> dict[int, dict]:
    """Les holds lus dans le journal d'un lot (#1664) — la **dernière** retenue.

    Un hold tient tant que le lot ne change pas d'état et qu'aucune note de
    levée (`unhold:`, `hold lifted:`…) ne suit ; les notes ordinaires (triage,
    relevé) ne l'effacent pas. `allowed` restreint qui peut poser ou lever le
    hold : un prédicat (nom → bool) ou un ensemble de noms ; None = lecture
    brute, sans contrôle d'auteur. Les transitions d'état sont lues dans
    l'ordre d'écriture `(created_ts, id)` du journal. Le dernier hold posé
    porte l'auteur et la date affichés.

    #3219 : c'est une lecture d'affichage, pas l'ensemble des retenues actives
    — un hold couvert par celui d'un autre auteur reste actif et continue de
    retenir. La lecture d'autorité (levée, fermeture par le contenu) est
    `active_holds`, seule à distinguer le hold d'un pilote de celui d'un agent
    devant une transition automatique (#5758)."""
    ordered: dict[int, list[dict]] = {}
    for event in events or ():
        ordered.setdefault(int(event["work_item_id"]), []).append(event)
    out: dict[int, dict] = {}
    for ident, lot_events in ordered.items():
        held = None
        previous = None
        for event in sorted(lot_events, key=lambda e: (float(e.get("created_ts") or 0.0),
                                                       int(e.get("id") or 0))):
            state = event.get("state")
            if previous is not None and state != previous:
                held = None                 # le lot a repris : ce qui le tenait est fini
            previous = state
            text = str(event.get("note") or "").strip()
            if not text:
                continue
            who = event.get("actor") or ""
            if allowed is not None and not (allowed(who) if callable(allowed)
                                            else who in allowed):
                continue
            if is_hold_note(text):
                held = {"what": "hold", "by": who or None,
                        "since": event.get("created_ts")}
            elif is_lift_note(text):
                held = None
        if held:
            out[ident] = held
    return out


def _latest_freeze_at(milestones, lot: int) -> float | None:
    """#10725 : l'instant du dernier gel déclaré du lot, ou None.

    Les jalons d'un autre lot sont ignorés quand `work_item_id` est porté ;
    un jalon illisible ne date rien.
    """
    latest = None
    for mark in milestones or ():
        if str(mark.get("kind") or "") != "frozen":
            continue
        value = mark.get("work_item_id")
        if value is not None:
            try:
                if int(value) != lot:
                    continue
            except (TypeError, ValueError):
                continue
        try:
            at = float(mark.get("at_ts"))
        except (TypeError, ValueError):
            continue
        if latest is None or at > latest:
            latest = at
    return latest


def hold_series_since(events, lot: int, by, *, allowed=None,
                      milestones=()) -> float | None:
    """#9888/#10725 : le début de la série courante de `by`, ou None.

    Un hold posé par l'assigné sur son propre travail ne doit pas remettre à
    zéro le compteur de son attente : reposer le hold, ou alterner
    `hold:`/`unhold:`, ne change pas la condition. La série est donc la suite
    des notes de **cet auteur** depuis le dernier changement d'état du lot ;
    une levée du même auteur ne la finit pas, une levée d'une autre autorité
    (pilote : `allowed`) la finit. Les notes ordinaires d'un tiers ne la
    coupent pas : elles ne lèvent pas la retenue de `by` (#3219).

    #10725 : un nouveau gel du lot (`milestones`, jalon `frozen`, même quand
    l'état ne change pas) coupe la série ; l'âge repart du dernier gel, pas
    du premier hold (#10649).

    `events` : le journal du lot (ou le flux ciblé `lot_hold_events`) ; les
    lignes d'un autre lot sont ignorées quand `work_item_id` est porté.
    `milestones` : les jalons de gel (`work_item_milestones`, `at_ts`) ; ceux
    d'un autre lot sont ignorés de même quand `work_item_id` est porté. Sans
    `allowed` (lecture brute), un acteur `human:` est tenu pour pilote. Rend
    l'horodatage du début de la série courante, jamais une date devinée.
    """
    if not by:
        return None
    try:
        ident = int(lot)
    except (TypeError, ValueError):
        return None
    start = None
    previous = None
    for event in sorted(events or (),
                        key=lambda e: (float(e.get("created_ts")
                                             if e.get("created_ts") is not None
                                             else e.get("at_ts") or 0.0),
                                       int(e.get("id") or 0))):
        value = event.get("work_item_id")
        if value is not None:
            try:
                if int(value) != ident:
                    continue
            except (TypeError, ValueError):
                continue
        at = float(event.get("created_ts")
                   if event.get("created_ts") is not None
                   else event.get("at_ts") or 0.0)
        state = event.get("state")
        if previous is not None and state != previous:
            start = None            # le lot a repris : la série est finie
        previous = state
        text = str(event.get("note") or "").strip()
        if not text:
            continue
        who = str(event.get("actor") or "")
        if is_hold_note(text):
            if who == str(by) and start is None:
                start = at
        elif is_lift_note(text) and who != str(by):
            # Une levée d'une autre autorité (pilote) finit toute la retenue ;
            # celle d'un tiers ordinaire ne lève que la sienne (#3219).
            try:
                if allowed is None:      # lecture brute : un humain est pilote
                    pilot = who.startswith("human:")
                elif callable(allowed):
                    pilot = bool(allowed(who))
                else:
                    pilot = who in allowed
            except Exception:       # noqa: BLE001 - autorité illisible : non
                pilot = False
            if pilot:
                start = None
    if start is None:
        return None
    freeze = _latest_freeze_at(milestones, ident)
    if freeze is not None and freeze > start:
        return freeze
    return start


def _pilot_allowed(db, cfg, *, strict: bool = False, agents=None,
                   names=None):
    """Le prédicat d'autorisation d'un hold de pilote (#1664, #2916).

    Même autorisation que la correction d'état et la désignation du relecteur
    (`work.corrector`, rôles `work.CORRECTOR_ROLES`) : un humain, ou un agent
    orchestrateur/conception déclaré (`AMEESH_ALERT_ORCHESTRATORS`, fiche Agent
    du canon), sans l'historique des lots confiés. Un hold d'un autre acteur
    garde son effet sur le réveil (règle 1) mais ne supprime pas l'alerte.

    #3375 : `strict=True` distingue un acteur **non pilote** d'une **autorité
    illisible**. Le défaut (`False`) garde la tolérance des alertes et de la
    stagnation ; la porte du paquet lit en strict, car ignorer un hold de
    pilote y ferait composer un lot réservé. En strict, une panne du registre,
    du canon ou de la résolution d'alias lève, au lieu de conclure « non ».

    `agents` est le listing déjà lu par l'appelant (57 lignes, une requête,
    #8051). L'autorité de chaque auteur est alors jugée sur cette ligne —
    résolution d'alias et canon compris — au lieu d'une résolution et d'une
    fiche complète du registre par auteur (34 requêtes mesurées par
    `human_waits`, appelé plusieurs fois par seconde par la prise). Sans
    listing, la lecture d'origine par nom reste le repli."""
    from . import assignments, work            # imports tardifs : pas de cycle
    verdict: dict[str, bool] = {}
    rows_by_name = None
    if agents is not None:
        rows_by_name = {str(row.get("name") or ""): row for row in agents}
    # #8051 : résoudre en UNE requête les auteurs absents du listing (alias) ;
    # la résolution par nom reste le repli quand l'appelant n'a pas fourni la
    # liste des noms.
    resolved_map: dict[str, str] = {}
    if rows_by_name is not None:
        missing = sorted({str(name) for name in (names or ())
                          if name and str(name) not in rows_by_name
                          and not str(name).startswith(work.HUMAN_PREFIX)})
        if missing:
            try:
                resolved_map = storage.of(db).agents.resolve_names(
                    missing, operation="assignments.is_orchestrator")
            except Exception:
                if strict:
                    raise        # autorité indéterminée : le doute refuse
                resolved_map = {}
    declared = None
    declared_env = os.environ.get(assignments.ORCHESTRATORS_ENV) or ""
    if declared_env:
        from . import sous_utilisation as su
        from .agent_names import resolve as resolve_agent_name
        try:
            declared = {resolve_agent_name(su._bare(n), db=db,
                                           operation="authority.orchestrator")
                        for n in declared_env.split(",") if n.strip()}
        except Exception:
            if strict:
                raise            # autorité indéterminée : le doute refuse
            declared = set()
    canons = None

    def canon_list():
        nonlocal canons
        if canons is None:
            from . import canon as canon_mod
            canons = canon_mod.load_configured(cfg) if cfg is not None else []
        return canons

    def allowed(who: str) -> bool:
        if who not in verdict:
            try:
                if not who:
                    verdict[who] = False
                elif who.startswith(work.HUMAN_PREFIX):
                    verdict[who] = True
                else:
                    resolved = None
                    row = None
                    if rows_by_name is not None:
                        row = rows_by_name.get(who)
                        resolved = who
                        if row is None:
                            resolved = resolved_map.get(who)
                            if resolved is None:
                                resolved = storage.of(db).agents.resolve_name(
                                    who, operation="assignments.is_orchestrator")
                            row = rows_by_name.get(resolved)
                    verdict[who] = bool(assignments.is_orchestrator(
                        cfg, db, who, roles=work.CORRECTOR_ROLES,
                        history=False, strict=strict, row=row,
                        resolved=resolved,
                        canons=canon_list() if rows_by_name is not None else None,
                        declared=declared))
            except Exception:
                if strict:
                    raise                # autorité indéterminée : le doute refuse
                verdict[who] = False     # autorisation illisible : pas de hold
        return verdict[who]

    return allowed


def lift_authority(db, cfg=None, *, strict: bool = False, agents=None,
                   names=None):
    """Le prédicat d'autorisation d'une levée de hold (#3219), partagé.

    `active_holds` et la reconstruction des retenues de fermeture du débit
    (#3497) doivent lire la **même** autorité : un auteur ne lève que sa
    retenue, un pilote (humain, orchestrateur ou conception) lève celle du lot.
    `cfg` par défaut : celui de `db`."""
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    return _pilot_allowed(db, cfg, strict=strict, agents=agents,
                          names=names)


def active_holds(db, events, *, cfg=None,
                 strict: bool = False, preserve_on_transition=None,
                 agents=None) -> dict[int, dict[str, dict]]:
    """#3219 : les retenues actives de chaque lot, par auteur.

    Les holds d'un lot forment un **ensemble**, pas une pile dont on ne lirait
    que le dernier : chaque hold actif retient de lui-même. Un hold tient
    jusqu'à une levée ou un changement d'état ; une levée ne retire que le
    hold de son propre auteur — sauf celle d'un pilote (humain, orchestrateur
    ou conception), qui lève toute la retenue du lot (#1664). Un hold posé
    avant ou après celui d'un autre auteur continue donc de retenir, même
    après la levée du sien. #5758 : une transition automatique de l'outillage
    (quorum, gel, désignation, sync) lève les seuls holds ordinaires ; un hold
    de pilote attend un geste d'agent ou d'humain (`is_automatic_transition`).

    `pilot` dit si l'auteur est un pilote **à la lecture** (`_pilot_allowed`,
    la même autorisation que la stagnation). `note` est le texte de la pose
    (motif), pour citer la retenue sans relire le journal.

    Rend `{lot: {auteur: {what, by, since, note, pilot}}}`."""
    ordered: dict[int, list[dict]] = {}
    for event in events or ():
        ordered.setdefault(int(event["work_item_id"]), []).append(event)
    if not ordered or not any(is_hold_note(event.get("note"))
                              for event in events or ()):
        return {}
    actors = sorted({str(event.get("actor") or "") for event in events or ()
                     if event.get("actor")
                     and (is_hold_note(event.get("note"))
                          or is_lift_note(event.get("note")))})
    allowed = lift_authority(db, cfg, strict=strict, agents=agents,
                             names=actors)
    out: dict[int, dict[str, dict]] = {}
    for ident, lot_events in ordered.items():
        held: dict[str, dict] = {}
        previous = None
        for event in sorted(lot_events, key=lambda e: (float(e.get("created_ts") or 0.0),
                                                       int(e.get("id") or 0))):
            state = event.get("state")
            if previous is not None and state != previous:
                preserved = {who: hold for who, hold in held.items()
                             if preserve_on_transition and preserve_on_transition(event, hold)}
                if is_automatic_transition(event):
                    # #5758 : l'outillage n'a pas repris le lot. Une retenue
                    # ordinaire suit tout changement d'état (règle 1), celle
                    # d'un pilote attend un geste explicite.
                    held = {who: hold for who, hold in held.items()
                            if hold.get("pilot")}
                else:
                    held = {}               # le lot a repris : tout est fini
                held.update(preserved)
            previous = state
            text = str(event.get("note") or "").strip()
            if not text:
                continue
            who = event.get("actor") or ""
            if is_hold_note(text):
                held[who] = {"what": "hold", "by": who or None,
                             "since": event.get("created_ts"), "note": text,
                             "pilot": bool(allowed(who))}
            elif is_lift_note(text):
                from . import programme_holds
                cited = programme_holds.system_lift_cites(event)
                if cited is not None:
                    # #11411 : la levée de l'outillage, à la réponse de la
                    # décision citée, ne retire que les holds qui la citent
                    held = {w: h for w, h in held.items()
                            if (programme_holds.cause_of(h.get("note")) or {}
                                ).get("decision") != cited}
                elif allowed(who):
                    held = {}               # un pilote lève toute la retenue
                else:
                    held.pop(who, None)     # l'auteur ne lève que la sienne
        if held:
            out[ident] = held
    return out


def pilot_holds(db, events, *, cfg=None,
                strict: bool = False,
                agents=None) -> dict[int, dict]:
    """Les holds posés par un pilote (#1664) — les seuls comptés par la
    stagnation.

    `events` est le flux ciblé lu par le stockage
    (`Progress.lot_hold_events` : transitions d'état + notes hold/levée), ou
    un journal complet ; les deux donnent le même hold. La lecture
    d'autorisation est celle de `_pilot_allowed`. #3219 : un hold de pilote
    reste actif même recouvert par le hold ordinaire d'un autre auteur ; le
    dernier hold de pilote actif porte l'auteur et la date affichés.
    #3375 : `strict=True` propage une autorité illisible au lieu de conclure
    « non pilote » (la porte du paquet lit ainsi)."""
    events = list(events or ())
    if not any(is_hold_note(event.get("note")) for event in events):
        return {}
    out: dict[int, dict] = {}
    holds_by_lot = active_holds(db, events, cfg=cfg, strict=strict,
                                agents=agents)
    for lot, holds in holds_by_lot.items():
        pilots = [hold for hold in holds.values() if hold.get("pilot")]
        if not pilots:
            continue
        chosen = max(pilots, key=lambda hold: float(hold.get("since") or 0.0))
        out[lot] = {"what": "hold", "by": chosen.get("by"),
                    "since": chosen.get("since"),
                    # #10764 : le motif porte la déclaration d'attente
                    # (`hold: attente owner|avatar|<route> : <geste>`), lue par
                    # `annotate_human_waits` sans relire le journal.
                    "note": chosen.get("note") or ""}
    return out


def human_wait(hold: dict | None, *, executors=()) -> dict | None:
    """#10764 : l'attente humaine (`owner`/`avatar`/route du runtime) portée par
    un hold, ou None.

    Même lecture que `human_gate` (#8285) : un hold qui déclare une attente
    externe (#3498) dont l'exécutant est une route humaine — `owner`,
    `avatar`/`propriétaire`, ou un nom résolu au runtime (`bureau` déclaré
    au canon ou au registre, #7634). Une attente `externe` n'en est pas une.
    Rend `{executor, gesture}`."""
    declared = external_hold((hold or {}).get("note"), executors=executors)
    if declared is None or declared["executor"] not in ("owner", "avatar"):
        return None
    return {"executor": declared["executor"], "gesture": declared["gesture"]}


def annotate_human_waits(db, holds, *, cfg=None, human_routes=None,
                         agents=None) -> dict[int, dict]:
    """#10764 : ajoute `human_wait` aux holds de pilote qui déclarent une
    attente humaine (`human_wait`).

    Les routes humaines du runtime sont lues une fois pour tous les holds, avec
    la même lecture que `human_waits`/`lot_human_gate` (`_runtime_human_routes`,
    #7634) ; un appelant qui les a déjà lues (fenêtre `human_routes_cache` ou
    canons et registre du relevé) les passe par `human_routes`. Une lecture
    illisible ne devine aucun nom : seules les routes du cœur restent
    reconnues (le sens sûr de #7634)."""
    if not holds:
        return {}
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    if human_routes is None:
        human_routes = _runtime_human_routes(db, cfg, agents=agents)
    out: dict[int, dict] = {}
    for lot, hold in holds.items():
        copied = dict(hold or {})
        declared = human_wait(copied, executors=human_routes)
        if declared is not None:
            copied["human_wait"] = declared
        out[int(lot)] = copied
    return out


#: #7940 : au-delà de ce seuil, une attente humaine explicite ne retient plus
#: le démarrage d'un lot voisin qui chevauche son empreinte. L'âge court
#: depuis la note de hold elle-même, jamais depuis le dernier événement du lot.
HUMAN_WAIT_BLOCK_HOURS = 24

#: #7940 N2 : les routes humaines lues pendant une passe de prise automatique.
#: La fenêtre est explicite et de courte durée (`human_routes_cache`) : un
#: exécuteur au long cours relit le canon et le registre à la passe suivante.
_HUMAN_ROUTES = threading.local()


@contextlib.contextmanager
def human_routes_cache():
    """#7940 N2 : lire les routes humaines une fois par passe de planification.

    `human_waits` était appelé par chaque plan et par chaque sélection, et
    rechargeait à chaque fois les canons (`load_configured`) et les routes
    humaines (`debit.human_route_names`). Dans cette fenêtre, la première
    lecture est gardée pour la durée du bloc ; elle ne survit jamais à la
    passe, pour qu'un changement de canon ou de registre soit vu à la
    suivante. Hors fenêtre, chaque appel relit comme avant.

    Une route illisible rend un ensemble vide (aucun nom deviné, #7634) ; il
    est gardé pour la passe comme une lecture réussie — le sens sûr reste
    « aucune route connue », donc aucune exemption."""
    previous = getattr(_HUMAN_ROUTES, "window", None)
    _HUMAN_ROUTES.window = {"routes": None}
    try:
        yield
    finally:
        _HUMAN_ROUTES.window = previous


def _human_agent_rows(db):
    """#8051 : le registre lu une fois par passe pour les routes humaines et
    pour l'autorité des holds. Dans la fenêtre `human_routes_cache`, la même
    liste sert à tous les appels de la passe (la lecture coûtait 78 ms et
    était refaite par chaque `human_waits`) ; hors fenêtre, chaque passe
    relit, comme avant."""
    window = getattr(_HUMAN_ROUTES, "window", None)
    if window is not None and window.get("agents") is not None:
        return window["agents"]
    rows = list(storage.of(db).progress.agents(None))
    if window is not None:
        window["agents"] = rows
    return rows


def _runtime_human_routes(db, cfg, *, agents=None):
    """#7634 : les routes humaines du runtime, lues une fois par passe."""
    window = getattr(_HUMAN_ROUTES, "window", None)
    if window is not None and window["routes"] is not None:
        return window["routes"]
    routes = set()
    try:
        from . import canon as canon_mod
        from . import debit
        canons = canon_mod.load_configured(cfg) if cfg is not None else []
        routes = debit.human_route_names(
            cfg, agents if agents is not None else _human_agent_rows(db), canons)
    except Exception:  # route illisible : aucun nom deviné (#7634)
        routes = set()
    if window is not None:
        window["routes"] = routes
    return routes


def human_waits(db, item_ids=None, *, cfg=None, now=None,
                human_routes=None) -> dict[int, dict]:
    """#7940 : les attentes humaines actives de plus de 24 h, par lot.

    Une attente humaine est un **hold de pilote** (#1664) dont la note déclare
    une attente externe (#3498) vers une route humaine : `owner`, `avatar`,
    `propriétaire`, ou un nom que le runtime résout comme route humaine
    (#7634, `debit.human_route_names`). Un hold d'agent ordinaire n'en est pas
    une, et un nom non configuré (`bureau` sans route au canon ou au registre)
    n'en devient pas une : la lecture est celle du débit, jamais une liste de
    noms écrite dans le cœur.

    La retenue est lue par `active_holds` : dernière retenue **par auteur**,
    levée par son auteur ou par un pilote, transitions automatiques de
    l'outillage sans effet (#5758). L'âge est celui de la note de hold, pas du
    dernier événement du lot : les notes automatiques du runner ne remettent
    pas l'horloge à zéro (pilote, #7940).

    #7943 N1 : **toutes** les retenues actives du lot doivent être cette
    attente humaine. Une retenue ordinaire d'un autre auteur (« hold: attente
    CI », par exemple) garde le chevauchement bloquant : le lot peut repartir
    bientôt, le voisin ne doit pas démarrer sur son empreinte.

    Rend `{lot: {note, since, by, executor, gesture}}`, l'attente humaine
    active la plus récente par lot. Une route humaine illisible ne devine rien
    (`human_routes` vide : seules les routes du cœur restent reconnues)."""
    from . import canon as canon_mod
    st = storage.of(db)
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    if item_ids is None:
        # Préfiltre bon marché : seuls les lots qui portent une note `hold:`
        # d'au moins 24 h peuvent être en attente humaine. La décision reste
        # celle d'`active_holds` ci-dessous ; le préfiltre ne fait que borner
        # la lecture du journal sur la voie d'attribution.
        rows = db.query(
            "SELECT DISTINCT e.work_item_id FROM work_item_events e"
            "  JOIN work_items w ON w.id = e.work_item_id"
            " WHERE w.state <> ALL(%s::text[])"
            # #9644 : même clause que le prédicat de
            # `work_item_events_hold_idx` (plus large que `hold:`, qui filtre
            # toujours) : la lecture part des seules notes hold/levée.
            "   AND e.note ~* '^[^[:alnum:]]*(?:un)?hold'"
            "   AND e.note ~* '^[[:space:]]*hold:'"
            "   AND e.created_at <= now() - make_interval(hours => %s)",
            (list(lifecycle.COMPLETED), HUMAN_WAIT_BLOCK_HOURS))
        item_ids = [int(row["work_item_id"]) for row in rows]
    ids = sorted({int(i) for i in item_ids})
    if not ids:
        return {}
    events = list(st.progress.lot_hold_events(ids, HOLD_NOTE_PATTERNS))
    if not events:
        return {}
    # #8051 : la même liste d'agents sert aux routes et à l'autorité des
    # auteurs de hold — une lecture au lieu d'une par auteur. La fenêtre de
    # canons couvre les routes ET l'autorité : `load_configured` était appelé
    # deux fois par `human_waits` (600 ms de fichiers YAML mesurés).
    out: dict[int, dict] = {}
    with canon_mod.configured_cache():
        agents = _human_agent_rows(db)
        if human_routes is None:
            human_routes = _runtime_human_routes(db, cfg, agents=agents)
        cutoff = (time.time() if now is None else float(now)) \
            - HUMAN_WAIT_BLOCK_HOURS * 3600
        holds = active_holds(db, events, cfg=cfg, agents=agents)
        for ident, by_actor in holds.items():
            chosen = None
            for who, hold in by_actor.items():
                since = float(hold.get("since") or 0.0)
                declared = None
                if hold.get("pilot"):
                    declared = external_hold(str(hold.get("note") or ""),
                                             executors=human_routes)
                # #7943 N1 : une retenue ordinaire, récente, ou d'un auteur
                # non pilote n'est pas une attente humaine : elle garde le
                # blocage.
                if declared is None or since > cutoff:
                    chosen = None
                    break
                if chosen is None or since > chosen["since"]:
                    chosen = {"note": str(hold.get("note") or ""),
                              "since": since, "by": who or None,
                              "executor": declared["executor"],
                              "gesture": declared["gesture"]}
            if chosen is not None:
                out[ident] = chosen
    return out


def pilot_hold_releases(db, events, *, cfg=None) -> dict[int, list]:
    """#2916 : les instants où un hold de pilote a été levé, par lot.

    Même journal et même autorisation que `pilot_holds` (`hold:` d'un pilote,
    levé par `unhold:`/`hold lifted:`/`cleared:` ou par un changement d'état
    qui est un geste ; une transition automatique de l'outillage ne le lève
    pas, #5758).
    Le délai intake repart de la dernière levée antérieure au début du lot
    (#2921) : le temps parqué sous un hold de pilote n'est pas un retard
    imputable au porteur. Un `hold:` d'un acteur ordinaire ne compte pas — il
    ne suspend pas la stagnation non plus. Toutes les levées sont rendues :
    l'appelant les filtre par `started` avant de choisir la dernière.
    """
    events = list(events or ())
    if not any(is_hold_note(event.get("note")) for event in events):
        return {}
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    allowed = _pilot_allowed(db, cfg)
    ordered: dict[int, list[dict]] = {}
    for event in events:
        ordered.setdefault(int(event["work_item_id"]), []).append(event)
    out: dict[int, list] = {}
    for ident, lot_events in ordered.items():
        try:
            held = False
            previous = None
            released: list = []
            for event in sorted(lot_events,
                                key=lambda e: (float(e.get("created_ts") or 0.0),
                                               int(e.get("id") or 0))):
                state = event.get("state")
                at = event.get("created_ts")
                if previous is not None and state != previous:
                    # #5758 : une transition automatique de l'outillage ne
                    # lève pas le hold de pilote (ni ne date sa levée).
                    if not is_automatic_transition(event):
                        if held and at is not None:
                            released.append(float(at))
                        held = False
                previous = state
                text = str(event.get("note") or "").strip()
                if not text:
                    continue
                if is_hold_note(text):
                    if allowed(event.get("actor") or ""):
                        held = True
                elif is_lift_note(text) and held:
                    if not allowed(event.get("actor") or ""):
                        continue
                    held = False
                    if at is not None:
                        released.append(float(at))
        except (TypeError, ValueError):
            # #1107 : un journal illisible est isolé par lot ; le calcul SLO
            # du lot portera lui-même l'alerte `lot_unreadable`.
            continue
        if released:
            out[ident] = released
    return out


def ancestors(package_id, packages):
    """The package and its parents, cycle-safe; absent cards are not a plan."""
    seen = set()
    while package_id and package_id not in seen:
        package = packages.get(package_id)
        if not package or not package.get("present", True):
            break
        seen.add(package_id)
        yield package_id
        package_id = package.get("parent")


def decision_waits(requests, *, now) -> dict[int, dict]:
    """#2378 : les lots qui attendent une décision ouverte et non échue.

    `requests` : les demandes en attente (`decisions.pending`). Le lot attend
    son décideur jusqu'à l'échéance la plus proche de ses demandes ouvertes ;
    une seule demande échue (ou sans échéance) rend le signal : l'humain est
    en retard, ce n'est plus une attente prévue."""
    by_lot: dict[int, list] = {}
    for request in requests or ():
        lot = request.get("lot")
        if isinstance(lot, int) and not isinstance(lot, bool):
            by_lot.setdefault(lot, []).append(request)
    out = {}
    for lot, pending in by_lot.items():
        dues = [request.get("due_ts") for request in pending]
        if any(due is None or now >= float(due) for due in dues):
            continue
        first = min(pending, key=lambda r: (float(r["due_ts"]), int(r["id"])))
        out[lot] = {"what": "decision", "decision": int(first["id"]),
                    "owner": first.get("owner"),
                    "due_ts": round(float(first["due_ts"]), 3),
                    "until": time.strftime("%Y-%m-%d %H:%M",
                                           time.localtime(float(first["due_ts"])))}
    return out


def human_gate(lot: int, holds, requests, *, executors=()) -> dict | None:
    """#8285 : la demande owner ou avatar encore ouverte qui fige le lot.

    `holds` : les retenues actives du lot par auteur (`active_holds`) ;
    `requests` : les demandes de décision en attente (`decisions.pending`) ;
    `executors` : les routes humaines du runtime (`_runtime_human_routes`,
    #7634 — `bureau` y figure quand le canon le déclare avatar). Rend la
    première porte trouvée — une décision du lot encore en attente, ou une
    retenue `hold: attente owner|avatar|<route> : <geste>` (#3498) — ou None.
    L'échéance déclarée ne lève pas la porte : la demande reste ouverte
    jusqu'à la réponse ou la levée (B2 de la relecture) ; c'est l'appelant qui
    borne le report. Une attente `externe` ne fige rien."""
    for request in requests or ():
        if request.get("lot") == int(lot):
            return {"what": "decision",
                    "executor": request.get("owner") or "owner",
                    "gesture": "decision #%s" % request.get("id")}
    for hold in (holds or {}).values():
        declared = human_wait(hold, executors=executors)
        if declared:
            return {"what": "hold", "executor": declared["executor"],
                    "gesture": declared["gesture"], "by": hold.get("by")}
    return None


#: #6134 : ce qui, dans le journal d'un lot, dit qu'une note a armé le réveil
#: courant — `--wake-at` ajoute `[réveil programmé: …]` à sa note et
#: `ameesh work wake` écrit `wake: … (due …)`. Une délivrance ou une annulation
#: n'arme rien.
_WAKE_ARM_MARK = "[réveil programmé:"
_WAKE_ARM_PREFIX = "wake: "
_WAKE_DONE_PREFIXES = ("wake: scheduled wake delivered", "wake: cancelled")


def _wake_arming_event(events) -> dict | None:
    """#6134 : le dernier événement qui a armé le réveil du lot, ou None."""
    for event in events or ():
        note = str(event.get("note") or "").strip()
        if note.startswith(_WAKE_DONE_PREFIXES):
            continue
        if _WAKE_ARM_MARK in note.lower() or (
                note.startswith(_WAKE_ARM_PREFIX) and "(due " in note):
            return event
    return None


def abandoned_wake_hold(db, lot, *, cfg):
    """#6134: did the hold which armed this wake get lifted before delivery?"""
    arm = _wake_arming_event(storage.of(db).work.events(int(lot), 200))
    if arm is None or not is_hold_note(arm.get("note")):
        return "", None
    holds = active_holds(db, storage.of(db).progress.lot_hold_events(
        [int(lot)], HOLD_NOTE_PATTERNS), cfg=cfg)
    if (holds.get(int(lot)) or {}).get(str(arm.get("actor") or "")):
        return "", None
    return ("the hold note that armed it (%s) was lifted before delivery"
            % (arm.get("actor") or "unknown author"), arm.get("id"))


FROZEN_WAKE_RECHECK_S = 60.0
FROZEN_WAKE_MAX_DEFER_S = 24 * 3600.0


def lot_human_gate(db, lot: int, requests, *, cfg=None) -> dict | None:
    """#8285 : `human_gate` lu en base pour un lot — retenues actives
    (`active_holds`) et routes humaines du runtime, une lecture du registre et
    une fenêtre de canons pour les deux, comme `human_waits` (#8051).

    `cfg` par défaut : celui de `db` (#8287) — omis, les routes humaines et
    l'autorité des holds se liraient sans configuration, et un nom de route
    déclaré au canon (`bureau`) ne figerait plus le lot."""
    return lots_human_gates(db, [int(lot)], requests, cfg=cfg).get(int(lot))


def lots_human_gates(db, lots, requests, *, cfg=None) -> dict[int, dict]:
    """#10820 : `lot_human_gate` pour plusieurs lots, en une lecture du
    journal, du registre et des canons. Rend `{lot: porte}` pour les seuls
    lots figés."""
    from . import canon as canon_mod
    ids = sorted({int(lot) for lot in lots or ()})
    if not ids:
        return {}
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    events = storage.of(db).progress.lot_hold_events(ids, HOLD_NOTE_PATTERNS)
    with canon_mod.configured_cache():
        agents = _human_agent_rows(db)
        routes = _runtime_human_routes(db, cfg, agents=agents)
        holds = active_holds(db, events, cfg=cfg, agents=agents)
    out = {}
    for lot in ids:
        gate = human_gate(lot, holds.get(lot) or {}, requests, executors=routes)
        if gate:
            out[lot] = gate
    return out


#: #10759 : au-delà de ce délai après son échéance, un réveil reporté par
#: une porte humaine (#8285) n'est plus différé : l'exécuteur le délivre
#: (filet d'un tour par jour) et l'hôte redevient tenu par #9961.
FROZEN_WAKE_MAX_DEFER_S = 24 * 3600.0

#: #10759 : durée de vie du bail de livraison d'un réveil (`wake_claim_at`),
#: miroir de `runner.AgentWorker.WAKE_CLAIM_TTL` (120 s, renouvelé par
#: l'exécuteur tant qu'il tient le claim). Un claim vivant est une
#: revendication en cours : le réveil n'est pas « différé », #9961 tient.
WAKE_CLAIM_LIVE_S = 120.0

_MEDIATED_UNSET = object()


def _finite_ts(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def mediated_mode(db, cfg=None) -> bool:
    """Chemin médié (#10759) : jamais de report #8285 gelé, la retenue #9961
    reste. Couvre le lecteur lui-même (`driver` médié) et la configuration
    (`host_mediated`, `backend: mediated`, DSN http(s))."""
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    if getattr(db, "driver", None) == "mediated":
        return True
    if cfg is None:
        return False
    if bool(getattr(cfg, "host_mediated", False)):
        return True
    if str(getattr(cfg, "backend", "") or "") == "mediated":
        return True
    return str(getattr(cfg, "dsn", "") or "").startswith(("http://", "https://"))


def mediated_executor_hosts(db):
    """Les hôtes à exécuteur enrôlé médié, ou None si la lecture échoue.

    #10759 : sur ces hôtes, l'exécuteur ne diffère pas les réveils #8285 ;
    # aucun repos n'est autorisé par un gel, et une lecture incertaine garde
    # la retenue #9961."""
    try:
        rows = storage.of(db).hosts.enrolled_hosts()
        return {str(row["host"]) for row in rows or () if row.get("host")}
    except Exception:  # noqa: BLE001 - doute : traité comme médié
        return None


def _wake_claimed(lot, *, now):
    """#10759 : le lot porte-t-il une revendication qui interdit le gel ?

    Deux revendications gardent la retenue #9961 : un bail de livraison de
    réveil **vivant** (`wake_claim_ts` dans `WAKE_CLAIM_LIVE_S` — l'exécuteur
    a réclamé l'échéance et prépare ou tient le tour ; un claim expiré est une
    livraison abandonnée, pas un détenteur) et une prise externe
    (`external_claim_session` — un geste hôte réservé est en cours). Une
    valeur illisible est un doute : revendication retenue."""
    claim = lot.get("external_claim_session")
    if claim is not None and claim != "":
        return True
    raw = lot.get("wake_claim_ts")
    if raw is None:
        return False
    if isinstance(raw, bool):
        return True
    ts = _finite_ts(raw)
    if ts is None:
        return True
    return float(now) - ts <= WAKE_CLAIM_LIVE_S


def frozen_until(lot):
    """#10759 : plafond du report #8285 du réveil de `lot` (`wake_ts` + 24 h),
    ou None si l'échéance n'est pas lisible."""
    wake = _finite_ts((lot or {}).get("wake_ts"))
    return None if wake is None else wake + FROZEN_WAKE_MAX_DEFER_S


def frozen_beyond(lot, horizon):
    """#10759 : le report gelé du réveil de `lot` survit-il à `horizon` ?

    Règle unique pour la projection (`now + idle_after_s`), `release_check`
    (`wake_until`) et le rappel central (`now + horizon`) : le plafond 24 h ne
    doit pas tomber dans l'horizon considéré, sinon le réveil (son plafond)
    retient ou rallume encore l'hôte (#9961). Un plafond illisible n'est
    jamais exempté."""
    until = frozen_until(lot)
    return until is not None and until > float(horizon)


def actionable_contribution(lot, *, now, today=None):
    """#10759 : ce lot compte-t-il pour 1 dans `actionable_lots` (#1677) ?

    Même lecture que le latéral `ac` d'`operations.listing` : un lot actif
    (`intake`/`build`), non suivi (`follow-up`, #8194), déjà commencé (date
    planifiée absente ou non future) et sans réveil futur. Conservateur : tout
    cas incertain (état hors actif, `qa` qui peut devoir un gel/correctif ou
    être compté par `review_due`, date planifiée future dont l'exception P1
    planificateur n'est pas lisible ici, échéance illisible, champ requis
    absent de la projection — `type`, `planned_start` ou `wake_ts`, #56207)
    rend False — on ne soustrait jamais une contribution non prouvée, et le
    `review_due` (relecture due) reste donc dans le compteur. Une échéance
    explicitement absente (`None`) ne diffère pas le lot (`wake_defers` SQL),
    elle contribue ; une clé manquante est un doute, pas une échéance absente."""
    if not lot or lot.get("state") not in lifecycle.ACTIVE:
        return False
    # #56207 : la projection réduite `work.activity` peut avoir omis ces
    # champs ; leur absence ne prouve ni suivi, ni date passée, ni échéance.
    if "type" not in lot or "planned_start" not in lot or "wake_ts" not in lot:
        return False
    if lifecycle.is_follow_up(lot):
        return False
    planned = lot.get("planned_start")
    if planned not in (None, ""):
        try:
            planned_day = datetime.date.fromisoformat(str(planned)[:10])
            if isinstance(today, str):
                today_day = datetime.date.fromisoformat(today[:10])
            elif today is None:
                today_day = datetime.date.fromtimestamp(float(now))
            else:
                today_day = today
        except (TypeError, ValueError):
            return False                    # date illisible : doute
        if planned_day > today_day:
            return False
    raw = lot.get("wake_ts")
    if raw is not None:
        wake = None if isinstance(raw, bool) else _finite_ts(raw)
        if wake is None or wake > float(now):
            return False
    return True


def wake_frozen_gate(lot, holds, requests, *, now, executors=(), mediated=False):
    """#10759 : la porte humaine qui diffère le réveil échu de `lot`, ou None.

    Même règle que `runner._wake_frozen_on_human` : seul un réveil **échu**
    (`wake_ts <= now`) d'un lot ouvert, encore dans `FROZEN_WAKE_MAX_DEFER_S`
    après son échéance, sur un chemin non médié, est différé. Un réveil futur
    reste régi par #9961, et un réveil revendiqué (bail de livraison vivant ou
    prise externe, `_wake_claimed`) aussi. `holds` sont les retenues actives
    du lot par auteur (`active_holds`), `requests` les demandes en attente
    (`decisions.pending`), `executors` les routes humaines runtime."""
    if mediated or lot.get("state") in lifecycle.COMPLETED:
        return None
    ident = lot.get("id")
    if ident is None or isinstance(ident, bool):
        return None
    wake = _finite_ts(lot.get("wake_ts"))
    if wake is None or wake > float(now):
        return None
    if float(now) - wake >= FROZEN_WAKE_MAX_DEFER_S:
        return None
    if _wake_claimed(lot, now=now):
        return None
    return human_gate(int(ident), holds or {}, requests or (),
                      executors=executors)


def frozen_wake_gates(lots, active, requests, *, now, executors=(),
                      mediated=False):
    """#10759 : `{lot: porte}` des réveils échus différés par une porte
    humaine (#8285), pour une lecture déjà faite des retenues et demandes.

    Fonction pure : `active` est `{lot: {auteur: retenue}}` (`active_holds`).
    Un chemin médié ne gèle rien."""
    out: dict[int, dict] = {}
    if mediated:
        return out
    for lot in lots or ():
        ident = lot.get("id")
        if ident is None or isinstance(ident, bool):
            continue
        gate = wake_frozen_gate(lot, (active or {}).get(int(ident)) or {},
                                requests, now=now, executors=executors)
        if gate:
            out[int(ident)] = gate
    return out


def frozen_wakes(db, lots, *, host=None, cfg=None, now=None, agents=None,
                 requests=None, active=None, executors=None,
                 enrolled=_MEDIATED_UNSET):
    """#10759 : les lots ouverts dont le réveil échu est différé (#8285).

    Lecture groupée et sûre : rend `{lot: porte}`. Rien n'est lu s'il n'y a
    aucun réveil échu ouvert dans `lots`. Un hôte médié (config, `driver` ou
    exécuteur enrôlé), un chemin médié ou une lecture incertaine rendent `{}` :
    le doute garde la retenue #9961 (l'hôte reste retenu, la vidange refusée).
    Les arguments `requests`, `active`, `executors`, `enrolled` permettent à
    l'appelant qui les a déjà lus de partager la même lecture."""
    now = time.time() if now is None else float(now)
    candidates = {}
    for lot in lots or ():
        ident = lot.get("id")
        if ident is None or isinstance(ident, bool) or lot.get("state") in lifecycle.COMPLETED:
            continue
        wake = _finite_ts(lot.get("wake_ts"))
        if wake is None or wake > now or now - wake >= FROZEN_WAKE_MAX_DEFER_S:
            continue
        candidates[int(ident)] = lot
    if not candidates:
        return {}
    cfg = getattr(db, "cfg", None) if cfg is None else cfg
    if mediated_mode(db, cfg):
        return {}
    if host is not None:
        if enrolled is _MEDIATED_UNSET:
            enrolled = mediated_executor_hosts(db)
        if enrolled is None or host in enrolled:
            return {}
    try:
        from . import canon as canon_mod
        if requests is None:
            from . import decisions as decisions_mod
            requests = decisions_mod.pending(db, now)
        with canon_mod.configured_cache():
            agent_rows = (list(agents) if agents is not None
                          else _human_agent_rows(db))
            if active is None:
                events = storage.of(db).progress.lot_hold_events(
                    sorted(candidates), HOLD_NOTE_PATTERNS)
                active = active_holds(db, events, cfg=cfg, agents=agent_rows)
            if executors is None:
                executors = _runtime_human_routes(db, cfg, agents=agent_rows)
            return frozen_wake_gates(candidates.values(), active, requests,
                                     now=now, executors=executors)
    except Exception:  # noqa: BLE001 - lecture incertaine : garder #9961
        return {}


def packet_carriers(rows):
    """#2335 : les porteurs de paquet ouverts, indexés par lot.

    Un porteur est un lot ouvert dont la branche est `integration/**` : c'est
    la PR que le composeur pousse et que le pilote fusionne. Le porteur ne
    porte pas de code ; son corps est le manifeste des unités qu'il transporte.
    """
    out = {}
    for row in rows or ():
        if row.get("state") in lifecycle.COMPLETED:
            continue
        branch = str(row.get("branch") or "").strip()
        if not branch.startswith(_PACKET_BRANCH):
            continue
        try:
            out[int(row["id"])] = row
        except (KeyError, TypeError, ValueError):
            continue
    return out


#: #2599 : commits lus au plus sur la branche d'un porteur (borne de coût)
MAX_PACKET_COMMITS = 500


def _dry_pass(db) -> bool:
    """La connexion est-elle une passe à blanc de `db.batched` ?

    Une passe à blanc n'envoie aucune requête : la lecture des trailers
    (git) attend la vraie passe, sinon elle est refaite à chaque niveau de
    préchargement (#2599). La classe `_Recorder` de `db.batched` est la seule
    marque d'une passe à blanc."""
    from . import db as db_mod

    return isinstance(db, db_mod._Recorder)


def _carrier_ref(repo, carrier):
    """La ref lisible de la branche du porteur, sans fetch.

    La branche publiée d'abord, puis la branche locale, puis la tête observée
    (`branch_head`) : un clone qui n'a pas la branche peut quand même avoir
    le commit du dernier relevé. Aucune ref : None."""
    from . import plan_git

    branch = str(carrier.get("branch") or "").strip()
    refs = []
    if branch:
        refs += [plan_git.published_target(repo, branch), branch,
                 "refs/remotes/origin/" + branch, "refs/heads/" + branch]
    head = str(carrier.get("branch_head") or "").strip()
    if head:
        refs.append(head)
    for ref in refs:
        if plan_git._commit(repo, ref):
            return ref
    return None


def packet_trailers(repo, carrier, target=None, *, head=None):
    """#2599 : les lots liés par les trailers `ameesh-work:` de la branche.

    Le corps du lot porteur peut manquer la liste « #N <tête> » (paquets
    h-2300 et h-0100) ; les commits de composition `vehicule …` portent, eux,
    leur `ameesh-work: <lot>`. On ne lit que les commits **au-dessus de la
    cible** (`<merge-base>..<branche>`) : les trailers hérités de `main` ne
    désignent pas les unités de ce paquet. `head` (#2837) lit un commit exact
    — la tête observée du porteur quand le dépôt a été retrouvé par elle — au
    lieu d'une ref de clone qui peut être en retard. Rend un ensemble, ou None
    quand la branche n'est pas lisible — un doute ne tait aucune alerte."""
    from . import plan_git

    ref = head or _carrier_ref(repo, carrier)
    if ref is None:
        return None
    rev = ref
    if target:
        target = plan_git.published_target(repo, target)
        base = plan_git._out(repo, "merge-base", ref, target)
        if not base:
            return None
        rev = "%s..%s" % (base, ref)
    text = plan_git._out(repo, "log", "--max-count=%d" % MAX_PACKET_COMMITS,
                         "--format=%B%x00", rev)
    if text is None:
        return None
    found: set[int] = set()
    for message in text.split("\x00"):
        found.update(plan_git.cited_lots(message))
    return found


def _carrier_repo(db, cfg, carrier, *, overview=None):
    """Le dépôt local et la tête exacte où lire la composition (#2599, #2837).

    `radar.projects` d'abord : l'hôte opérateur connaît le dépôt du projet, et
    la ref publiée qu'il y lit est la plus fraîche (tête rendue vide : c'est
    `packet_trailers` qui choisit la ref). Un hôte d'agents ne l'a pas
    forcément ; on y retrouve alors un clone qui résout la tête observée
    (`branch_head`), la ref publiée de la branche ou la branche locale — la
    même découverte que `lot_class.repo_for_freeze` (#2564), sans quoi un
    porteur composé sur cet hôte restait invisible et ses unités levaient un
    faux retard `verdict_merge`. La tête résolue est rendue avec le dépôt :
    lire ce commit exact plutôt qu'une ref de clone en retard garantit qu'un
    lot retiré du véhicule ne reste pas attaché. Sans dépôt, aucun
    attachement : le doute ne tait aucune alerte."""
    from . import lot_class

    repo = lot_class.repository(cfg, carrier)
    if repo:
        return repo, ""
    if db is None:
        return None, ""
    branch = str(carrier.get("branch") or "").strip()
    refs = [str(carrier.get("branch_head") or "").strip()]
    if branch:
        refs += ["refs/remotes/origin/" + branch, branch]
    for ref in refs:
        if not ref:
            continue
        try:
            repo, commit = lot_class.repo_for_freeze(
                db, cfg, carrier, ref, overview=overview)
        except Exception:  # noqa: BLE001 - registre ou clone illisible : doute
            continue
        if repo:
            return repo, str(commit or "")
    return None, ""


def packet_attachments(cfg, open_items, rows=(), *, db=None):
    """#2599 : `{porteur: lots}` lus dans les trailers de sa branche.

    `cfg` est la configuration de l'hôte qui lit : le dépôt vient de
    `radar.projects.<app>.repo` (`lot_class.repository`). `db` (#2837) sert
    de repli quand cet hôte n'a pas les réglages radar : un clone du registre
    qui résout la tête du porteur suffit à lire ses commits de composition.
    Le census est `open_items` plus `rows` (même univers que `packet_waits`).
    Sans dépôt, sans cible ou sans branche lisible, le porteur n'a pas
    d'attachement — sa liste de corps reste la seule preuve, et aucune alerte
    n'est tue par un doute (le sens sûr)."""
    from . import lot_class, plan_git

    universe: dict[int, dict] = {}
    for row in open_items or ():
        universe[int(row["id"])] = row
    for row in rows or ():
        universe.setdefault(int(row["id"]), row)
    carriers = packet_carriers(universe.values())
    if not carriers:
        return {}
    repos = {cid: lot_class.repository(cfg, carrier) if cfg is not None else None
             for cid, carrier in carriers.items()}
    overview = None
    if db is not None and any(repo is None for repo in repos.values()):
        try:
            from . import registry
            overview = registry.overview(db)
        except Exception:  # noqa: BLE001 - registre illisible : pistes locales seules
            overview = []
    out: dict[int, set[int]] = {}
    for cid, carrier in carriers.items():
        try:
            repo, head = ((repos[cid], "") if repos[cid]
                          else _carrier_repo(db, cfg, carrier, overview=overview))
            if not repo:
                continue
            target = lot_class.default_base(cfg, carrier, repo)
            if not target:
                target = plan_git.default_target(repo)
            if not target:
                continue
            members = packet_trailers(repo, carrier, target, head=head or None)
        except Exception:  # noqa: BLE001 - dépôt illisible : aucune conclusion
            continue
        if members:
            out[cid] = members
    return out


def _packet_wait(carrier):
    """L'attente d'un lot inclus dans un paquet ouvert (forme `planned_wait`)."""
    out = {"what": "packet", "vehicle": int(carrier["id"])}
    branch = str(carrier.get("branch") or "").strip()
    if branch:
        out["branch"] = branch
    head = str(carrier.get("branch_head") or "").strip()
    if head:
        out["head"] = head
    return out


#: #5206 : une composition enregistrée APRÈS le dernier relevé de la tête du
#: porteur vaut appartenance pendant au plus ce délai, le temps que la
#: poussée et le balayage suivant la rattrapent. Au-delà (composition jamais
#: poussée), la tête observée reprend la main.
RECORD_AHEAD_GRACE_S = 15 * 60.0


def _record_ahead(member, carrier, now: float) -> bool:
    """#5206 : la composition de `member` est-elle plus récente que la tête
    observée du porteur ? Une recomposition enregistre ses unités une à une
    (`paquet-compose --record-package`), chaque fois sur une tête que le
    balayage n'a pas encore vue : l'ancienne tête observée ne l'invalide pas.
    Un relevé non daté, postérieur ou trop ancien garde la règle de #4111.

    #5470 : sans tête observée, la référence est le dernier gel du porteur
    (`package_frozen_ts`) : la recomposition enregistrée avant son regel
    (45 s pour le paquet nexlink 352) ne détache plus ses membres."""
    stamp = (carrier.get("branch_head_ts") if carrier.get("branch_head")
             else member.get("package_frozen_ts"))
    try:
        recorded = float(member.get("recorded_ts"))
        observed = float(stamp)
    except (TypeError, ValueError):
        return False
    return observed < recorded and now - recorded <= RECORD_AHEAD_GRACE_S


def _head_outside_source(db, unit, current, source):
    """Preserve the notice unless local Git proves the head is in the source."""
    if db is None:
        return True
    from . import lot_class, plan_git
    try:
        repo, _ = lot_class.repo_for_freeze(db, getattr(db, "cfg", None), unit, source)
        if not repo:
            return True
        return plan_git._git(repo, "merge-base", "--is-ancestor", current, source).returncode != 0
    except Exception:  # unreadable Git must not suppress a potentially new head
        return True


def recorded_packet_attachments(st, open_items, rows, *, now=None, moved=None, db=None):
    """#4082: read current packet membership without a local Git clone.

    Membership is replaced by record_packet on recomposition. Bind it to the
    observed carrier head and unit head, so stale records cannot hide work
    excluded from the current packet or added since its composition. #5206:
    a composition recorded after the observed head, for a bounded time, is the
    newer evidence (a recomposition the branch sweep has not seen yet).

    #6608 : une unité composée depuis son **dernier gel** reste membre quand
    sa tête a bougé après : le paquet porte le contenu gelé, la fusion est la
    sienne (nexlink #6511, faux `freeze-not-head`). Le commit d'après n'est
    pas dans le paquet ; `moved`, s'il est donné, reçoit
    `{lot: {"vehicle", "frozen", "head"}}` pour l'avis à l'auteur. Un regel
    après la composition détache toujours l'unité.
    """
    from . import plan_git

    now = time.time() if now is None else float(now)

    carriers = packet_carriers(open_items)
    if not carriers:
        return {}
    try:
        members = st.work.packet_members(package_ids=list(carriers),
                                         item_ids=[int(r["id"]) for r in rows])
        if not members:
            return {}
        marks = {}
        for mark in st.progress.lot_milestones(
                sorted({int(m["work_item_id"]) for m in members})):
            marks.setdefault(int(mark["work_item_id"]), []).append(mark)
    except Exception:  # unreadable membership never suppresses an alert
        return {}
    units = {int(r["id"]): r for r in rows}
    out = {}
    for member in members:
        cid, uid = int(member["package_id"]), int(member["work_item_id"])
        carrier, unit = carriers.get(cid), units.get(uid)
        if carrier is None or unit is None or unit.get("state") not in lifecycle.TO_VALIDATE:
            continue
        # #4111: composition precedes the branch sweep. Until a head is
        # observed, use the last freeze, then the recorded composition itself.
        # An observed head always wins: a later adaptation invalidates the record.
        carrier_head = (carrier.get("branch_head")
                        or member.get("package_frozen_sha")
                        or member.get("head_sha"))
        if not plan_git.same_commit(member.get("head_sha"), carrier_head) \
                and not _record_ahead(member, carrier, now):
            continue
        frozen = latest_freeze(marks.get(uid, ())) or {}
        current = unit.get("branch_head") or frozen.get("sha")
        source = member.get("source_sha") or member.get("frozen_sha")
        if not current or not source:
            continue
        if frozen and not plan_git.same_commit(frozen["sha"], source):
            continue
        if not plan_git.same_commit(current, source):
            if not frozen:
                continue
            if moved is not None and _head_outside_source(db, unit, current, source):
                moved[uid] = {"vehicle": cid, "frozen": str(frozen["sha"]),
                              "head": str(current)}
        out.setdefault(cid, set()).add(uid)
    return out


def packet_waits(rows, open_items=None, attachments=None):
    """#2335 : `{lot: wait}` pour tout lot ouvert nommé par un paquet.

    Deux preuves : le manifeste du porteur — une unité nommée avec sa tête
    gelée (`#<lot> <hex>` / `#<lot> @ <hex>`) — et, depuis #2599, les
    `attachments` lues dans les trailers `ameesh-work:` des commits de sa
    branche (`packet_attachments`), qui complètent un corps sans liste. Un
    simple `#N` en prose est ignoré (B1 de la relecture dev7) : un lot exclu
    du paquet doit continuer d'alerter, sinon son attente serait tue par un
    porteur qui ne le transporte pas.

    Un lot inclus attend la **fusion du paquet**, pas un exécuteur : cette
    attente est planifiée et tait la stagnation comme le SLO (#2335/A1).
    """
    universe: dict[int, dict] = {}
    for row in open_items or ():
        universe[int(row["id"])] = row
    for row in rows or ():
        universe.setdefault(int(row["id"]), row)
    carriers = packet_carriers(universe.values())
    if not carriers:
        return {}
    open_ids = {int(r["id"]) for r in universe.values()
                if r.get("state") not in lifecycle.COMPLETED}
    declared: dict[int, dict] = {}
    for cid, carrier in carriers.items():
        text = "%s\n%s" % (carrier.get("title") or "", carrier.get("body") or "")
        for match in _UNIT.finditer(text):
            ident = int(match.group(1))
            if ident in open_ids and ident != cid:
                declared.setdefault(ident, carrier)
        for ident in (attachments or {}).get(cid, ()):
            try:
                ident = int(ident)
            except (TypeError, ValueError):
                continue
            if ident in open_ids and ident != cid:
                declared.setdefault(ident, carrier)
    out: dict[int, dict] = {}
    for row in rows or ():
        ident = int(row["id"])
        if row.get("state") in lifecycle.COMPLETED:
            continue
        carrier = declared.get(ident)
        if carrier is not None:
            out[ident] = _packet_wait(carrier)
    return out


def scheduled_p1(row, plan) -> bool:
    """#5151 : la date de ce lot est-elle une projection du planificateur sur
    un lot de priorité 1 ? `work schedule` (source « reference p80 … ») date
    un lot à son tour de file ; pour un P1, cette date ne vaut pas attente
    (un P1 ne dort pas derrière sa propre projection). Une date posée par une
    personne reste une attente, même en P1 ; sans priorité lue, la date vaut
    (le sens prudent des appelants qui ne la lisent pas)."""
    from .lot_schedule import SOURCE  # lot_schedule imports work, not this module
    try:
        priority = int((row or {}).get("priority") or 0)
    except (TypeError, ValueError):
        return False
    source = str((plan or {}).get("planned_source")
                 or (row or {}).get("planned_source") or "")
    return priority == 1 and source.startswith(SOURCE)


def resolve(rows, dates, commitments, packages, open_items, *, now, dependencies=(),
            landings=(), holds=None, decisions=(), packets=None):
    """Pure resolver. Only an open execution lot can block another lot.

    #5151: a future planned start written by `work schedule` on a P1 lot
    (`scheduled_p1`) is not a wait; one set by a person still is.

    Commitments apply to their explicit work item or to their plan package
    (including descendants). Dependencies are an anchored numeric lot
    reference or an exact WorkPackage identifier. Unknown and self references
    cannot suppress an alert. Proposed/cancelled/done commitments are ignored.

    An open commitment whose `depends_on` names an external gate
    (`gate:<name>` or `external:<name>`) *holds* its lot until the end of the
    commitment's due day: the gate is not a lot, so nothing else can release
    it, and the date is what makes the hold end by itself.

    #1945: a declared landing (`landings`, rows of `work_landings` enriched
    with the vehicle's state and last freeze) is an admission PINNED to one
    freeze. It waits only while the vehicle is open, not `blocked`, its last
    freeze is exactly `pinned_sha`, and the finite day `until_on` is not past
    (its day counts in full, like a hold). A new freeze, a missing freeze or a
    blocked vehicle gives the signal back until the pilot renews the
    declaration explicitly. A scheduled start, a dependency or a gate stays
    ahead: the more explicit wait wins. Nothing is inferred from prose or git.

    #5028/#5037: a future scheduled wake (`wake_ts`) is a planned wait even
    without a hold, in `build` too; it is only the **fallback**, read after
    the explicit waits (pilot hold, decision, packet, dependency, gate) and
    after the declared landing, so it never displays "scheduled wake" over a
    hold's holder or gate (N1 of #5028's review).

    `holds` (#1664, `pilot_holds`) est un hold déclaré, prioritaire sur une
    dépendance : le lot est parqué, pas en attente d'un lot.

    `decisions` (#2378) : les demandes de décision en attente
    (`decisions.pending`). Un lot `waiting_human` dont les demandes ouvertes
    ne sont pas échues attend son décideur (`decision_waits`), après un hold
    du pilote et avant une dépendance ; échue, la demande ne tait plus rien.

    `packets` (#2335, `packet_waits`) est l'appartenance à un paquet ouvert :
    le lot attend la fusion du porteur, pas un exécuteur ; cette attente passe
    avant une dépendance (le paquet est le véhicule réel).
    """
    open_ids = {int(r["id"]) for r in open_items
                if r.get("state") not in lifecycle.COMPLETED}
    landing_by_item = {int(l["work_item_id"]): l for l in landings}
    package_lots = {}
    for row in open_items:
        if int(row["id"]) not in open_ids:
            continue
        for package_id in ancestors(row.get("package_id"), packages):
            package_lots.setdefault(package_id, set()).add(int(row["id"]))
    direct, by_package = {}, {}
    gate_item, gate_package = {}, {}
    for edge in dependencies:
        if edge.get("blocking"):
            direct.setdefault(int(edge["work_item_id"]), set()).add(int(edge["blocker_id"]))
    for commitment in commitments:
        if commitment.get("status") != "open":
            continue
        blockers = set()
        gate = None
        for reference in commitment.get("depends_on") or []:
            if not isinstance(reference, str):
                continue
            reference = reference.strip()
            match = _GATE.fullmatch(reference)
            if match:
                gate = gate or match[1]
                continue
            match = _LOT.fullmatch(reference)
            if match:
                blockers.update({int(match[1])} & open_ids)
            else:
                package_ref = _PACKAGE.fullmatch(reference)
                blockers.update(package_lots.get(package_ref[1] if package_ref else reference, ()))
        if commitment.get("work_item_id") is not None:
            direct.setdefault(int(commitment["work_item_id"]), set()).update(blockers)
        elif commitment.get("package_id"):
            by_package.setdefault(commitment["package_id"], set()).update(blockers)
        end = hold_end(commitment.get("due_on")) if gate else None
        if end is not None and now < end:
            held = {"gate": gate, "until": str(commitment.get("due_on"))[:10]}
            if commitment.get("id") is not None:
                held["commitment"] = commitment["id"]
            if commitment.get("work_item_id") is not None:
                gate_item.setdefault(int(commitment["work_item_id"]), held)
            elif commitment.get("package_id"):
                gate_package.setdefault(commitment["package_id"], held)
    waits = {}
    # #1664 : les holds du pilote (dict lot -> hold), distincts du `held` de
    # porte par lot utilisé plus bas (collision de noms à l'union avec main).
    pilot = holds or {}
    asked = decision_waits(decisions, now=now)
    packet = packets or {}
    for row in rows:
        ident = int(row["id"])
        if row.get("state") in lifecycle.COMPLETED:
            continue
        start = dates.get(ident, {}).get("planned_start")
        start_package = None
        if start and scheduled_p1(row, dates.get(ident)):
            start = None
        if not start:
            for package_id in ancestors(row.get("package_id"), packages):
                start = plan.planned_dates(packages[package_id])["start"]
                if start:
                    start_package = package_id
                    break
        start_ts = plan.day_start_ts(start)
        if start_ts is not None and start_ts > now:
            waits[ident] = {"what": "scheduled", "start": start}
            if start_package:
                waits[ident]["package"] = start_package
            continue
        if ident in pilot:
            waits[ident] = dict(pilot[ident])
            continue
        if row.get("state") == "waiting_human" and ident in asked:
            waits[ident] = dict(asked[ident])
            continue
        if ident in packet:
            waits[ident] = dict(packet[ident])
            continue
        blockers = set(direct.get(ident, ()))
        for package_id in ancestors(row.get("package_id"), packages):
            blockers.update(by_package.get(package_id, ()))
        blockers.discard(ident)
        if blockers:
            waits[ident] = {"what": "dependency", "lots": sorted(blockers)}
            continue
        held = gate_item.get(ident)
        if held is None:
            for package_id in ancestors(row.get("package_id"), packages):
                held = gate_package.get(package_id)
                if held:
                    break
        if held:
            waits[ident] = dict(held, what="hold")
            continue
        # #1945 (revue B) : l'admission est épinglée au gel du véhicule. Elle
        # n'éteint que si le véhicule est ouvert, non bloqué, et si son dernier
        # gel est EXACTEMENT la tête épinglée ; l'échéance (journée finie,
        # comptée en entier) doit être future. Nouveau gel, gel absent, véhicule
        # bloqué, retrait ou échéance dépassée : le signal stale revient, et le
        # pilote renouvelle explicitement la déclaration sur la nouvelle tête.
        # #2171 N3 : le lot parké doit être EN REVUE (qa) — un atterrissage ne
        # remplace que l'attente de fusion ; sorti de qa (build, blocked,
        # waiting_human), le signal revient.
        landing = landing_by_item.get(ident)
        if (landing and row.get("state") in lifecycle.TO_VALIDATE
                and landing.get("admitted") is not False):
            vehicle = int(landing["vehicle_id"])
            open_vehicle = landing.get("open")
            if open_vehicle is None:
                open_vehicle = vehicle in open_ids
            etat = landing.get("vehicle_state")
            pinned = (landing.get("pinned_sha") or "").strip()
            tete = (landing.get("head") or "").strip()
            end = hold_end(landing.get("until_on"))
            if not (vehicle == ident or not open_vehicle or etat == "blocked"
                    or not pinned or not tete or pinned != tete
                    or end is None or now >= end):
                wait = {"what": "landing", "vehicle": vehicle,
                        "until": str(landing.get("until_on"))[:10], "head": pinned}
                if etat:
                    wait["step"] = etat
                waits[ident] = wait
                continue
        # #5028/#5037 : un réveil futur est une attente, même sans hold et en
        # build — mais une attente de **repli**, après les attentes explicites
        # (hold du pilote, décision, paquet, dépendance, porte) et
        # l'atterrissage déclaré. Il ne remplace donc plus « hold by X » ou
        # « external hold until … (gate) » (N1 de la revue de #5028).
        wake = row.get("wake_ts")
        if wake is not None and float(wake) > now:
            start = datetime.datetime.fromtimestamp(
                float(wake), datetime.timezone.utc).isoformat()
            waits[ident] = {"what": "scheduled", "start": start,
                            "wake_ts": float(wake)}
    return waits


def latest_freeze(rows):
    """Le dernier gel d'un lot : `(at, id)` maximal, jamais l'ordre de lecture.

    #2171 N2 : `set_landing` épingle avec `ORDER BY at DESC, id DESC` ; tous les
    lecteurs doivent départager un ex aequo de la même façon, sinon la tête
    comparée à `pinned_sha` peut différer à tort (sens sûr : l'alerte revient).
    Les jalons non `frozen` ou sans sha ne comptent pas."""
    freezes = [r for r in rows if r.get("kind") == "frozen"
               and (r.get("sha") or "").strip()]
    if not freezes:
        return None
    return max(freezes, key=lambda r: (float(r.get("at_ts") or 0),
                                       int(r.get("id") or 0)))


def _admitted(st, rows, landings):
    """#2171 N3 (revue) : l'admission se relit sur le LOT, pas seulement au geste.

    Le chemin groupé ne doit pas parquer un lot qui a perdu son gel ou son
    verdict acquis depuis la déclaration (nouveau gel sans verdict, retour en
    `qa` après un build) : même vérité que `progress._jalons_de_lot`, donc le
    signal stale revient comme dans `progress`. Trois lectures groupées, pour
    les seuls lots déclarés."""
    if not landings:
        return []
    from . import progress
    ids = sorted({int(l["work_item_id"]) for l in landings})
    by_id = {int(r["id"]): r for r in rows}
    transitions, actions, declared = {}, {}, {}
    for row in st.progress.lot_transitions(ids):
        transitions.setdefault(int(row["work_item_id"]), []).append(row)
    for row in st.progress.lot_actions(ids):
        actions.setdefault(int(row["work_item_id"]), []).append(row)
    for row in st.progress.lot_milestones(ids):
        declared.setdefault(int(row["work_item_id"]), []).append(row)
    out = []
    for landing in landings:
        ident = int(landing["work_item_id"])
        item = by_id.get(ident)
        if item is None:
            out.append(landing)
            continue
        jalons = progress._jalons_de_lot(
            item, transitions.get(ident, []), actions.get(ident, []),
            declared.get(ident, []))
        admitted = (jalons.get("last_frozen") is not None
                    and jalons.get("verdict_kind") == "ok"
                    and bool(jalons.get("verdict_current")))
        out.append(dict(landing, admitted=admitted))
    return out


def _with_heads(st, landings):
    """#1945 : la tête exacte du véhicule est son dernier gel, lu en base.

    Une lecture groupée pour tous les véhicules déclarés, comparée à chaque
    passe à la tête épinglée dans `work_landings` (`pinned_sha`) : un nouveau
    gel ne prolonge donc rien sans renouvellement explicite. Le départage à
    égalité d'instant est celui de `latest_freeze` (#2171 N2)."""
    rows = list(landings)
    vehicles = sorted({int(l["vehicle_id"]) for l in rows})
    by_vehicle: dict[int, list] = {}
    if vehicles:
        for mark in st.progress.lot_milestones(vehicles):
            by_vehicle.setdefault(int(mark["work_item_id"]), []).append(mark)
    heads = {vid: latest_freeze(marks) for vid, marks in by_vehicle.items()}
    out = []
    for landing in rows:
        head = heads.get(int(landing["vehicle_id"]))
        out.append(dict(landing, head=head["sha"].strip()) if head else landing)
    return out


def read(db, rows, *, now=None, packages=None, open_items=None, dependencies=None,
         holds=None, decisions=None, packets=None):
    """Grouped, unbounded truth reads; no query per candidate or dependency.

    `decisions` (#2378) : les demandes en attente, lues ici en une lecture
    groupée seulement quand un lot est en `waiting_human` ; `()` les ignore.

    `holds` peut être fourni par un appelant qui a déjà lu le flux ciblé
    (`pilot_holds`) : sinon il est lu ici, en une lecture groupée (#1664) qui
    ne transfère que les transitions et les notes hold/levée — jamais le
    journal entier ni le texte des notes ordinaires.

    `packets` (#2335) : marquer les unités d'un porteur `integration/**`
    ouvert comme attente de paquet. `None` (défaut) réutilise le census déjà
    fourni (`open_items`) ou déjà lu pour les engagements ; `True` le force ;
    `False` l'interdit. Un appelant qui n'a pas le census ne paie donc pas une
    lecture `open_lots_activity(None)` en plus (N1 de la relecture dev7).

    #2599 : quand un porteur est lu, les `ameesh-work:` de sa branche
    (`packet_attachments`) complètent le corps, qui peut manquer la liste
    « #N <tête> ». Dépôt ou branche illisibles : aucun attachement, l'alerte
    reste due (le sens sûr).

    #4082 : la composition enregistrée en base complète ces preuves sans
    clone local ; elle n'est valable qu'aux têtes composées encore courantes.
    Sa suppression par recomposition ou la fermeture du porteur la lève.
    #5214 : la grâce de recomposition (#5206) se juge à `now`, la date du
    rejeu, comme le reste de la lecture — jamais à l'horloge du processus.
    """
    if not rows:
        return {}
    now = time.time() if now is None else float(now)
    st = storage.of(db)
    ids = [int(r["id"]) for r in rows]
    if dependencies is None:
        dependencies = st.work_dependencies.for_items(ids)
    if holds is None:
        holds = pilot_holds(db, st.progress.lot_hold_events(ids, HOLD_NOTE_PATTERNS))
    dates = {int(r["id"]): r for r in st.roadmap.item_plans(ids)}
    commitments = st.roadmap.commitments(statuses=["open"])
    packages = (packages if packages is not None else
                {p["id"]: p for p in st.packages.all(include_absent=True)})
    supplied = open_items is not None
    if open_items is None:
        if packets is True or any(c.get("depends_on") for c in commitments):
            open_items = st.operations.open_lots_activity(None)
        else:
            open_items = []
    elif packets is True and not open_items:
        open_items = st.operations.open_lots_activity(None)
    want_packets = bool(packets) if packets is not None else (supplied or bool(open_items))
    attached = (packet_attachments(getattr(db, "cfg", None), open_items, rows,
                                   db=db)
                if want_packets and not _dry_pass(db) else {})
    attached = {cid: set(members) for cid, members in attached.items()}
    moved: dict[int, dict] = {}
    if want_packets and not _dry_pass(db):
        for cid, members in recorded_packet_attachments(st, open_items, rows,
                                                        now=now, moved=moved, db=db).items():
            attached.setdefault(cid, set()).update(members)
    packet = packet_waits(rows, open_items, attachments=attached) if want_packets else {}
    for ident, shift in moved.items():
        # #6608 : la tête a bougé après la composition depuis le gel ; seul le
        # véhicule qui l'a enregistrée le dit (un autre porteur n'en sait rien).
        if (packet.get(ident) or {}).get("vehicle") == shift["vehicle"]:
            packet[ident] = dict(packet[ident], head_moved_after_composition={
                "frozen": shift["frozen"], "head": shift["head"]})
    landings = _with_heads(st, _admitted(
        st, rows, st.work_dependencies.landings_for([int(r["id"]) for r in rows])))
    if decisions is None:
        decisions = ()
        if any(r.get("state") == "waiting_human" for r in rows):
            from . import decisions as decisions_mod  # import tardif : decisions importe work
            decisions = decisions_mod.pending(db, now)
    return resolve(rows, dates, commitments, packages, open_items, now=now,
                   dependencies=dependencies, landings=landings, holds=holds,
                   decisions=decisions, packets=packet)

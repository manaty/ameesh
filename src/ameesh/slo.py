# SPDX-License-Identifier: AGPL-3.0-only
"""SLO internes et escalades automatiques (canon §9, home#40, lot #789).

Source : `processus/lots.md` §9 « Délais internes (SLO) et escalades »
(home#40, fusionné le 2026-10-13), demande de l'owner du 13/10/2026. ameesh
mesure ces délais **à partir des événements des lots**, jamais sur déclaration
d'un agent.

Ce module est le moteur : la table des étapes, le délai applicable (cible, ou
délai court pour un lot P1/bloquant), le niveau d'escalade atteint (1×, 2×, 3×)
et les destinataires de chaque niveau. Les signaux qui ne vivent pas dans les
événements du lot (PR verte, déploiement, vérification du signaleur, file de
CI, pause d'un agent) sont dans la table avec leur source, mais ne sont pas
encore mesurés : `measured` le dit, et la tranche suivante les branchera.

Escalade (§9), à chaque dépassement :

1. au premier dépassement, alerte à l'assigné ;
2. au double du délai, alerte au pilote du projet (orchestrateur), qui
   réassigne ;
3. au triple — ou si le pilote est lui-même en retard — l'avatar de l'humain ou
   l'auditeur réassigne directement à un agent libre ;
4. pour un P1, l'avatar de l'humain traite, avec l'auditeur en copie. **Aucun
   dépassement de délai n'est notifié à l'owner** (décision de l'owner du
   18/10/2026 vers 08:00 : « rien sur les SLO ») : le niveau 4 vise l'avatar
   et l'auditeur, jamais l'owner.

Un lot P1 (priorité 1, « high ») porte le délai court de la colonne
« P1 / bloquant » et vise l'avatar et l'auditeur dès le premier dépassement ;
aucun dépassement n'est notifié à l'owner.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle
from .roles import AUDITOR_ROLES

import re
import time
from typing import Iterable, NamedTuple

#: provenance de la table (preuve : canon §9, home#40)
SOURCE = "canon §9 (processus/lots.md, home#40, 2026-10-13)"
#: la source d'une étape : les événements du lot, ou un signal externe
LOT_EVENTS = "lot_events"
EXTERNAL = "external"
#: #2217 : une prise en charge (assignation, réassignation, prise `--claim`)
#: ouvre une grâce de ce délai. Un dépassement déjà couru avant la prise n'est
#: pas imputé au nouveau porteur : son escalade est suspendue le temps qu'il
#: prenne la main, sinon une réassignation pour porteur indisponible déclenche
#: aussitôt une nouvelle demande de réassignation, en boucle. Le retard reste
#: mesuré (`elapsed_s`), seule l'escalade est suspendue.
HANDOVER_GRACE_S = 30 * 60.0


class Step(NamedTuple):
    """Une étape du §9 : délai cible, délai P1 (None : pas de colonne P1)."""
    key: str
    label: str
    target_s: float
    critical_s: float | None
    source: str
    measured: bool


#: La table du §9, dans l'ordre du canon. `measured` : ameesh sait la mesurer
#: aujourd'hui depuis les événements du lot ; une étape non mesurée est
#: déclarée ici pour que le trou soit visible, pas silencieux.
#:
#: #2919 : `verdict_merge` porte la ligne « hors paquet » du canon (incident ou
#: déblocage de la CI, §11 bis : 30 min, 15 min en P1). Le chemin normal a une
#: cible dynamique, le p80 réel de la CI du paquet (`lot_steps(..., p80_s=...)`,
#: canon §9, décision owner #103509 option a, home#147) ; une unité d'un paquet
#: ouvert n'a en plus aucune cible d'escalade propre (`packet=True`).
#: #3487 : une exception déclarée pour un lot réellement porté par un paquet
#: suit la cadence de ce paquet (créneau #2335 + p80), pas sa CI propre : le
#: lot se fusionne avec le paquet, et le geste nomme le paquet et sa CI.
STEPS: tuple = (
    Step("signal_assigned",
         "request or incident reported → lot assigned to an executor",
         3600, 900, LOT_EVENTS, True),
    Step("intake_started",
         "lot ready (intake) → started (build), if a capable agent is free",
         3600, 900, LOT_EVENTS, True),
    Step("build_quiet",
         "lot started with no new event (commit, milestone, note)",
         7200, 3600, LOT_EVENTS, True),
    # #3033 : mesurée depuis le journal du lot. Le canon (§3, §11 bis) place la
    # relecture AVANT la CI : la tête « verte » d'ameesh est la tête gelée, et
    # l'horloge de chaque relecteur part de sa désignation sur elle
    # (`review_designation_activation.pending_reviews`), jusqu'à son verdict.
    Step("green_verdict",
         "frozen head designated → reviewer's verdict delivered",
         7200, 1800, LOT_EVENTS, True),
    # #3288 : la correction d'un avis bloquant. Mesurée depuis le premier avis
    # `blocked` encore en vigueur sur le dernier gel, jusqu'au nouveau gel
    # (`review_designation_activation.due_fixes`, le même calcul que les avis
    # dus de #3033) : un lot en qa avec un avis bloquant n'attend plus un
    # relecteur, il attend la correction de son assigné. 2 h, 1 h en P1 ;
    # escalade §9 : ×1 assigné, ×2 pilote, ×3 avatar/auditeur. #3487 : la même
    # étape mesure le correctif d'un lot revenu en build après son GO ; le
    # porteur porte le correctif, et le niveau 3 ne prescrit pas de le
    # réassigner (la réassignation perdrait son contexte).
    Step("blocked_freeze",
         "fix owed after a review → new freeze",
         7200, 3600, LOT_EVENTS, True),
    Step("verdict_merge",
         "review GO → merge",
         1800, 900, LOT_EVENTS, True),
    Step("merge_prod",
         "fix merged → active in prod (deployed)",
         86400, 14400, EXTERNAL, False),
    Step("prod_verified",
         "fix deployed → verified by the reporter",
         7200, 3600, EXTERNAL, False),
    Step("ci_queue",
         "CI job queued",
         900, None, EXTERNAL, False),
    Step("agent_paused",
         "critical agent paused (budget, error)",
         600, None, EXTERNAL, False),
)
BY_KEY = {step.key: step for step in STEPS}

#: Ce que chaque niveau d'escalade vise (rôles ; les noms se résolvent dans
#: l'alerte, comme pour `stale_lot`).
LEVEL_TARGETS = {
    1: ("assignee",),
    2: ("pilot",),
    3: ("avatar", AUDITOR_ROLES[0]),
}
#: #2395 : le niveau 4 n'a pas de seuil propre — un P1 le déclenche. Il vise le
#: l'avatar et l'auditeur, jamais l'owner (canon §9, décision owner 18/10).
CRITICAL_TARGETS = ("avatar", AUDITOR_ROLES[0])


def step_of(key: str) -> Step:
    try:
        return BY_KEY[key]
    except KeyError:
        raise ValueError("unknown SLO step: %r" % key)


def target_s(step: Step, *, critical: bool = False) -> float:
    """Le délai applicable : la colonne P1 quand le lot est P1 et qu'elle existe."""
    if critical and step.critical_s is not None:
        return float(step.critical_s)
    return float(step.target_s)


def level(elapsed_s: float, target: float) -> int:
    """Niveau d'escalade atteint : 0 (tenu), 1 (1×), 2 (2×), 3 (3×)."""
    if target <= 0 or elapsed_s < target:
        return 0
    if elapsed_s >= 3 * target:
        return 3
    if elapsed_s >= 2 * target:
        return 2
    return 1


def targets(level_: int, *, critical: bool = False) -> tuple:
    """Les destinataires du niveau atteint ; un P1 y ajoute l'avatar et
    l'auditeur (niveau 4, canon §9) — jamais l'owner."""
    out = list(LEVEL_TARGETS.get(int(level_), ()))
    if critical:
        for role in CRITICAL_TARGETS:
            if role not in out:
                out.append(role)
    return tuple(out)


def assignee_unreplaceable(agent: str | None, by_name: dict) -> bool:
    """Seul un avatar externe représente une session humaine irremplaçable."""
    name = str(agent or "").strip()
    row = by_name.get(name) or {} if name else {}
    return row.get("mode") == "externe"


# --------------------------------------------------------------------------
# mesure depuis les événements du lot
# --------------------------------------------------------------------------

#: #4002 : la note que `packet_link.record` écrit sur le porteur à chaque
#: composition enregistrée (test de concordance dans test_789_slo).
PACKET_COMPOSITION_NOTE = "packet composition recorded: "
#: #11234 : lot d'attestation staging ouvert par une coupure Nexlink
#: (`modules/nexlink/release.handoff_source`), suivi de `<projet>:<version>`.
HANDOFF_SOURCE_PREFIX = "release-handoff:"


def handoff_note_start(item: dict, events: Iterable[dict]) -> float | None:
    """#11234 : début daté par la première note de l'assigné d'un lot
    `release-handoff:*`.

    Le lot d'attestation est créé assigné au bureau à la coupure ; ses tours
    de préparation (inventaire post-remise, déploiements lancés) écrivent des
    notes sur ce lot — souvent des `hold:` — sans qu'un tour ne porte le lot
    ni qu'un début mesuré ne soit posé. La première note de l'assigné est la
    preuve datée que le travail a commencé : le pas `intake_started` s'arrête
    là au lieu d'alerter pendant les déploiements. `None` hors de ce cas,
    sans assigné, ou sans note de l'assigné."""
    source = str(item.get("source") or "")
    assignee = str(item.get("assignee") or "").strip()
    if not source.startswith(HANDOFF_SOURCE_PREFIX) or not assignee:
        return None
    stamps = []
    for ev in events or ():
        if str(ev.get("actor") or "").strip() != assignee:
            continue
        if not str(ev.get("note") or "").strip():
            continue
        at = ev.get("created_ts")
        if at is not None:
            stamps.append(float(at))
    return min(stamps) if stamps else None


def start_ts(events: Iterable[dict], *, item: dict | None = None) -> float | None:
    """L'instant mesuré du début du lot : le premier passage en `build`, ou le
    début mesuré (premier tour du porteur, `estimates.START_NOTE`) s'il est
    antérieur (#3162). Un lot dont le porteur travaille déjà reste parfois en
    intake : le début mesuré conclut alors `intake_started`. #4002 : un
    porteur de paquet reste en intake jusqu'au gel, la composition en cours ;
    sa première composition enregistrée (`PACKET_COMPOSITION_NOTE`) est
    son début. #11234 : sur un lot `release-handoff:*`, la première note de
    l'assigné est ce début (voir `handoff_note_start`). Sans aucun de ces
    faits, l'alerte de démarrage reste due. `None` sans aucun de ces faits."""
    from . import estimates

    starts = (estimates.START_NOTE, PACKET_COMPOSITION_NOTE)
    stamps = [float(ev["created_ts"]) for ev in events
              if ev.get("created_ts") is not None
              and (ev.get("state") == lifecycle.IN_PROGRESS
                   or (ev.get("note") or "").startswith(starts))]
    if item is not None:
        note_start = handoff_note_start(item, events)
        if note_start is not None:
            stamps.append(note_start)
    return min(stamps) if stamps else None


def begun(events: Iterable[dict], jalons: dict | None = None) -> bool:
    """Le lot porte une preuve de début sans date de début (#3162) : une
    branche associée (`work.set_branch`, `attach_implicit_branch` : note
    `branch … (before: …)`, hors détachement) ou un gel (`jalons["frozen"]`).
    Il n'est plus « prêt, pas démarré » — aucune alerte —, mais l'instant de
    son début reste inconnu : aucune durée n'est inventée (#1982)."""
    from . import work

    if (jalons or {}).get("frozen") is not None:
        return True
    for ev in events:
        note = ev.get("note") or ""
        if (note.startswith("branch ") and " (before: " in note
                and not note.startswith(work.DETACH_NOTE)):
            return True
    return False


#: #6255 A3 : une branche `review/**` porte un dossier d'acte (acte de prod,
#: preuve) et non un lot de code à fusionner : le canon §11 bis refuse son
#: entrée directe dans la cible d'intégration hors exception. Sa livraison est
#: l'acte, jamais une fusion.
ACT_BRANCH_PREFIX = "review/"


def is_act_branch(branch) -> bool:
    """#6255 : la branche porte-t-elle un dossier d'acte (`review/**`) ?

    Accepte la ref complète (`refs/heads/review/…`) comme la branche courte
    stockée par `work.set_branch`. Une branche illisible ou vide n'est pas un
    dossier d'acte : le doute mesure la fusion, il ne la tait pas."""
    name = str(branch or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name.startswith(ACT_BRANCH_PREFIX)


#: #4704 : la mention de la note de création d'un lot né réservé à un
#: exécutant externe (`work add --external-executor`), distincte de la note de
#: déclaration tardive (`storage.interface.EXTERNAL_EXECUTOR_NOTE`).
RESERVED_AT_CREATION = "reserved to external executor "


def _external_executor_ts(item: dict, events: Iterable[dict]) -> float | None:
    """#4704 : l'instant où un lot a un exécutant externe (avatar, owner), ou
    None s'il n'en a jamais porté.

    Un lot réservé n'a pas d'`assignee` : sans cette lecture,
    `signal_assigned` (« signalé → assigné ») courait depuis sa création et
    escaladait indéfiniment, même en build (#4696, alerte SLO #166099). La
    date est celle de la déclaration (`work.external-executor`, note
    `EXTERNAL_EXECUTOR_NOTE`) ; un lot né réservé porte la mention dans sa note
    de création, donc la création le date. Une réservation lue seulement sur le
    champ courant, sans trace datée au journal, est bornée par le passage en
    build ou le début mesuré : un lot que son exécutant a commencé a un
    exécutant. La création reste le dernier repli."""
    from .storage.interface import EXTERNAL_EXECUTOR_NOTE

    events = list(events)
    reserved = None
    created_reserved = False
    for ev in events:
        note = ev.get("note") or ""
        if note.startswith(EXTERNAL_EXECUTOR_NOTE):
            at = ev.get("created_ts")
            stamp = None if at is None else float(at)
            if stamp is not None and (reserved is None or stamp < reserved):
                reserved = stamp
        elif note.startswith("created") and RESERVED_AT_CREATION in note:
            created_reserved = True
    current = bool(str(item.get("external_executor") or "").strip())
    if not (current or created_reserved or reserved is not None):
        return None
    started = start_ts(events)
    if created_reserved:
        base = item.get("created_ts")
    elif reserved is not None:
        base = reserved
    else:
        base = started if started is not None else item.get("created_ts")
    if base is None:
        return None
    base = float(base)
    # « au plus tard » : le passage en build ou le début mesuré borne une
    # réservation déclarée après coup (l'exécutant travaillait déjà).
    if started is not None and float(started) < base:
        return float(started)
    return base


#: #8163 : mots d'une note qui attestent le travail fait par l'exécutant
#: externe — relevé de vérification, commentaire de livraison. « FAIT » n'est
#: reconnu qu'en majuscules (la forme du bureau) : « faites sous #8054 », un
#: rappel de migrations antérieures, n'est pas une preuve de fin. Une note qui
#: porte aussi une attente, un échec ou une négation (« pas fait », « smoke
#: failed », « vérification en cours ») n'est pas une preuve, et une note
#: négative postérieure annule une preuve antérieure (`external_done_evidence`).
_EXTERNAL_DONE_WORDS = re.compile(
    r"(?:\btermin[ée]e?s?\b|\blivr[ée]e?s?\b|\bd[ée]ploy[ée]e?s?\b|"
    r"\bdelivered\b|\bdeployed\b|\bverified\b|\bverification\b|"
    r"\bv[ée]rification\b|\bdelivery\s+comment\b|"
    r"\bcommentaire\s+de\s+livraison\b|"
    r"\bwork\s+done\b|\bdone\b|\bcomplete[ds]?\b)", re.I)
_EXTERNAL_DONE_UPPER = re.compile(r"\bFAIT\b")
#: #8163 B (mty-amh-impl-11) : une note qui porte un marqueur d'attente,
#: d'échec ou de négation ne prouve pas la fin, même si elle cite « deployed »
#: ou « vérification » — « smoke failed » après « deployed », « vérification
#: en cours ». Le doute ne clôt pas.
_EXTERNAL_UNDONE = re.compile(
    r"(?:\bnot\s+(?:done|delivered|deployed|verified|complete|green|successful|ready)\b|"
    r"\bpas\s+(?:fait|livr[ée]e?s?|d[ée]ploy[ée]e?s?|v[ée]rifi[ée]e?s?|termin[ée]e?s?)\b|"
    r"\bnon\s+(?:fait|livr[ée]e?s?|v[ée]rifi[ée]e?s?|termin[ée]e?s?)\b|"
    r"\breste\s+[àa]\s+faire\b|\bstill\s+to\s+do\b|\bto\s+do\b|"
    r"\ben\s+cours\b|\bin\s+progress\b|\bongoing\b|\bpending\b|"
    r"\bnot\s+yet\b|\bto\s+verify\b|\bto\s+be\s+verified\b|"
    r"\b[àa]\s+v[ée]rifier\b|\bfail(?:ed|ure)?\b|\b[ée]chec\b|"
    r"\bred\b|\brouge\b|\bblocked\b|\bretry\b|\brelance\b)", re.I)


def _external_done_signal(note: str) -> int:
    """#8163 : +1 preuve de fin, -1 attente/échec/négation, 0 note neutre.

    Une note qui porte les deux est une non-preuve : c'est le cas « deployed ;
    smoke failed » relevé par la relecture. Le signe seul ne suffit pas : il
    est daté et une note négative postérieure annule une preuve antérieure
    (`external_done_evidence`)."""
    text = str(note or "")
    if _EXTERNAL_UNDONE.search(text):
        return -1
    if _EXTERNAL_DONE_WORDS.search(text) or _EXTERNAL_DONE_UPPER.search(text):
        return 1
    return 0


def _external_name(note: str, prefix: str) -> str | None:
    """#8163 : le nom de l'exécutant porté par une note du journal, ou None."""
    text = str(note or "").strip()
    if prefix not in text:
        return None
    rest = text.split(prefix, 1)[1].strip()
    for stop in (" (session", ";"):
        rest = rest.split(stop, 1)[0].strip()
    return rest or None


def external_reservation_periods(item: dict,
                                 events: Iterable[dict]) -> list[dict]:
    """#8163 : les périodes de réservation à un exécutant externe, datées.

    Le journal les écrit : un lot né réservé (`RESERVED_AT_CREATION` dans sa
    note de création) ou une déclaration tardive (`EXTERNAL_EXECUTOR_NOTE`)
    ouvre une période ; la levée (`EXTERNAL_EXECUTOR_CLEARED_NOTE`) la ferme.
    Une nouvelle déclaration pendant la période (changement d'exécutant) ne la
    ferme pas. `closed_ts` vaut None tant que la réservation tient ; un champ
    courant sans note datée ouvre la période à `_external_executor_ts`.

    Rend une liste de dicts `{executor, opened_ts, closed_ts}`, dans l'ordre
    du journal. Aucune période inventée sans trace : un lot qui n'a jamais été
    réservé rend `[]`.
    """
    from .storage.interface import (EXTERNAL_EXECUTOR_CLEARED_NOTE,
                                    EXTERNAL_EXECUTOR_NOTE)

    ordered = sorted(events or (),
                     key=lambda ev: (float(ev.get("created_ts") or 0.0),
                                     int(ev.get("id") or 0)))
    out: list[dict] = []
    opened = None
    executor = None

    def _open(stamp, name):
        nonlocal opened, executor
        if opened is None and stamp is not None:
            opened = float(stamp)
        if name:
            executor = name

    for event in ordered:
        note = str(event.get("note") or "")
        at = event.get("created_ts")
        stamp = None if at is None else float(at)
        if note.startswith(EXTERNAL_EXECUTOR_NOTE):
            _open(stamp, _external_name(note, EXTERNAL_EXECUTOR_NOTE))
        elif note.startswith(EXTERNAL_EXECUTOR_CLEARED_NOTE):
            start = opened
            if start is None and item.get("created_ts") is not None:
                start = float(item["created_ts"])
            if start is not None:
                out.append({"executor": executor, "opened_ts": start,
                            "closed_ts": stamp})
            opened, executor = None, None
        elif (opened is None and note.startswith("created")
              and RESERVED_AT_CREATION in note):
            _open(stamp if stamp is not None else item.get("created_ts"),
                  _external_name(note, RESERVED_AT_CREATION))
    if opened is not None:
        out.append({"executor": executor, "opened_ts": opened,
                    "closed_ts": None})
    elif str(item.get("external_executor") or "").strip():
        # Le champ courant est la seule trace (journal tronqué ou réservation
        # antérieure à l'écriture des notes) : la période reste ouverte.
        base = _external_executor_ts(item, events)
        if base is not None:
            out.append({"executor": str(item["external_executor"]).strip(),
                        "opened_ts": float(base), "closed_ts": None})
    return out


def external_reservation_pause(periods: Iterable[dict], ready: float,
                               end: float) -> float:
    """#8163 : secondes de réservation externe DÉJÀ LEVÉES dans `[ready, end]`.

    Le temps passé sous une réservation n'est pas un retard du lot : son
    horloge s'arrête à la déclaration et repart à la levée, comme sous une
    retenue (#2916) ou une fenêtre (#5735). La période encore ouverte n'est
    pas comptée : la ligne reste mesurée mais sans escalade (#6255 A2), et
    elle entrera dans le compte à sa levée.
    """
    low_edge, high_edge = float(ready), float(end)
    if high_edge <= low_edge:
        return 0.0
    paused = 0.0
    for period in periods or ():
        closed = period.get("closed_ts")
        if closed is None:
            continue
        low = max(float(period["opened_ts"]), low_edge)
        high = min(float(closed), high_edge)
        if high > low:
            paused += high - low
    return paused


def external_done_evidence(periods: Iterable[dict],
                           events: Iterable[dict], *,
                           now: float | None = None) -> dict | None:
    """#8163 : la preuve de travail fait, dans la dernière réservation levée.

    Rend `{done_ts, executor, released_ts}` ou None. Seules les périodes
    fermées comptent : une réservation qui tient encore n'escalade déjà pas.
    La note peut venir de l'exécutant (son compte rendu) comme d'un
    vérificateur (relevé, livraison).

    #8163 B (mty-amh-impl-11) : la preuve est CHRONOLOGIQUE. Une note négative
    postérieure (« smoke failed, not delivered ») annule une note de fin
    antérieure ; une note positive postérieure rétablit la preuve. Les notes
    postérieures à la levée comptent aussi, jusqu'à `now` : la levée ne fige
    pas un fait que le journal dément ensuite. Il faut en revanche au moins
    une preuve positive PENDANT la réservation levée, sinon un simple
    « delivered » d'après coup ne dit pas que l'exécutant avait fini.
    """
    closed = [period for period in periods or ()
              if period.get("closed_ts") is not None]
    if not closed:
        return None
    # La DERNIÈRE réservation levée fait foi : une preuve de fin antérieure ne
    # vaut pas pour une nouvelle réservation (un second geste aurait sa note).
    period = max(closed, key=lambda candidate: float(candidate["closed_ts"]))
    opened = float(period["opened_ts"])
    released = float(period["closed_ts"])
    horizon = released if now is None else max(released, float(now))
    signals = []
    for order, event in enumerate(sorted(events or (),
                                         key=lambda ev: (
                                             float(ev.get("created_ts") or 0.0),
                                             int(ev.get("id") or 0)))):
        note = str(event.get("note") or "")
        at = event.get("created_ts")
        if not note or at is None:
            continue
        stamp = float(at)
        if stamp < opened or stamp > horizon:
            continue
        signal = _external_done_signal(note)
        if signal:
            signals.append((stamp, order, signal))
    if not signals:
        return None
    # Le dernier signe tranche : « FAIT » puis « smoke failed » n'est pas une
    # fin, « smoke failed » puis « redeployed, green » en est une.
    if max(signals, key=lambda item: (item[0], item[1]))[2] < 0:
        return None
    # Une preuve positive doit exister pendant la réservation levée.
    in_period = [item for item in signals
                 if item[2] > 0 and item[0] <= released]
    if not in_period:
        return None
    return {"done_ts": max(item[0] for item in in_period),
            "executor": period.get("executor"),
            "released_ts": released}


def assigned_ts(item: dict, events: Iterable[dict], *,
                frozen: float | None = None) -> float | None:
    """L'instant où le lot a un exécutant.

    L'attribution gardée (`assigned to X (before: nobody)`) est un événement ;
    un lot créé déjà assigné (`work add --assignee`, `--new-lot` d'un
    orchestrateur) l'est dès sa création, sans événement. #2217 : une prise
    automatique de la file (`backlog.AUTO_TAKE_NOTE`) ou de l'équipe
    (`backlog.LOT_TAKE_NOTE`) est aussi une première attribution — elle ne
    s'applique qu'à un lot sans preneur. Sans elle, un lot pris par la file
    restait « jamais assigné » : `signal_assigned` courait depuis sa création
    et l'alerte demandait de le réassigner juste après sa prise (#660).

    #4704 : une réservation à un exécutant externe (`external_executor`, #3447)
    est une attribution elle aussi — le lot n'aura jamais d'`assignee`.
    `_external_executor_ts` en donne la date (déclaration, création, à défaut
    build/début mesuré) ; la plus ancienne preuve gagne, comme pour une
    réassignation.

    #3424 : la première attribution reste acquise quand le lot est rendu à la
    file. Le retour (`work.RETURN_NOTE`, `handoff.RETURN_NOTE`) et le début
    mesuré (`estimates.START_NOTE`) ne sont écrits que pour un lot qui a eu un
    porteur ; une réassignation qui nomme le porteur remplacé (`before: Y`
    avec Y non vide) le prouve aussi. Une attribution datée qui suit une de
    ces preuves est une reprise, pas la première : la création reste la date
    de l'étape. Le journal garde donc le fait que le lot a été attribué, même
    si `assignee` est vide aujourd'hui : un lot créé déjà assigné puis rendu
    ne redevient plus « jamais assigné » et `signal_assigned`, déjà conclu,
    ne rouvre pas l'alerte de niveau 3 « reassign it now » (#3223).

    #6255 A4 : sans aucune note d'attribution, un lot qui a commencé
    (`start_ts` : passage en build, début mesuré, composition d'un porteur de
    paquet) a un exécutant à cet instant. C'est la première preuve datable ;
    la création ne la précède pas en tant qu'attribution.

    #11102 : un lot gelé (ou entré en `qa`) sans note d'attribution ni
    `assignee` a forcément eu un exécutant : le gel, lu par l'appelant dans
    les jalons (`jalons["frozen"]`, premier gel ou première entrée en `qa`),
    date l'attribution quand aucune preuve plus ancienne n'existe. Sans ce
    repli, `signal_assigned` courait depuis la création et alertait
    « unassigned, reassign it » sur un lot gelé, relu et validé (#11094).
    La plus ancienne preuve gagne : un gel postérieur à une attribution, un
    début ou une réservation ne réécrit pas la date."""
    from . import backlog, estimates, handoff, work

    events = list(events)
    #: notes qu'un lot sans porteur ne peut pas avoir au journal : elles
    #: prouvent qu'un exécutant a tenu le lot, sans dater sa première
    #: attribution.
    held_notes = (work.RETURN_NOTE, handoff.RETURN_NOTE, estimates.START_NOTE)
    first = None
    held = False
    held_at = None
    for ev in events:
        note = ev.get("note") or ""
        at = ev.get("created_ts")
        stamp = None if at is None else float(at)
        if note.startswith(held_notes):
            held = True
            if stamp is not None and (held_at is None or stamp < held_at):
                held_at = stamp
            continue
        if note.startswith(("assigned to ", "assigné à ")):
            previous = ""
            if "(before: " in note:
                previous = note.split("(before: ", 1)[1].split(")", 1)[0].strip()
            if previous and previous != "nobody":
                # #3424 : la réassignation nomme le porteur qu'elle remplace.
                held = True
                if stamp is not None and (held_at is None or stamp < held_at):
                    held_at = stamp
            if previous != "nobody":
                # un marqueur absent ou une réassignation ne datent pas le
                # début de l'étape : seule `(before: nobody)` est une première
                # attribution
                continue
        elif not note.startswith((backlog.LOT_TAKE_NOTE, backlog.AUTO_TAKE_NOTE)):
            continue
        if stamp is not None and (first is None or stamp < first):
            first = stamp
    # #3424 : une reprise datée APRÈS un rendu (ou un début mesuré) n'est pas
    # la première attribution — le lot avait déjà un porteur à sa création.
    stamps = []
    if first is not None and not (held_at is not None and held_at < first):
        stamps.append(first)
    # #4704 : la réservation externe date l'exécutant ; si le lot a ensuite
    # été assigné à un agent (réservation levée), la plus ancienne preuve
    # garde la première attribution (#3424).
    external = _external_executor_ts(item, events)
    if external is not None:
        stamps.append(external)
    # #11102 : le premier gel (ou la première entrée en qa) prouve lui aussi
    # un exécutant ; il ne date l'attribution que s'il est la preuve la plus
    # ancienne.
    if stamps:
        if frozen is not None:
            stamps.append(float(frozen))
        return min(stamps)
    if item.get("assignee") or held:
        if item.get("created_ts") is not None:
            return float(item["created_ts"])
        return None if frozen is None else float(frozen)
    # #6255 A4 : un porteur de paquet `integration/**` n'a pas d'`assignee` ;
    # sa composition enregistrée est son début (`start_ts`), donc la preuve
    # d'un exécutant. Sans ce repli, `signal_assigned` courait après la fusion
    # d'un véhicule composé et alertait à tort (#6156). Un lot passé en build
    # sans note d'attribution a de même un exécutant : le début mesuré date la
    # première prise, jamais la création (le temps d'avant n'est pas mesuré).
    started = start_ts(events)
    candidates = [float(stamp) for stamp in (started, frozen)
                  if stamp is not None]
    return min(candidates) if candidates else None


def handover_prefixes() -> tuple:
    """Les débuts de note qui confient le lot à un porteur (#2217).

    Une seule source pour les attributions : `handoff.assign_prefixes`
    (assignation, prise automatique de la file ou de l'équipe, reprise d'un
    lot en pause budget), moins le rendu à la file (`RETURN_NOTE` : le lot
    n'a plus de porteur, il n'y a pas de prise à dater) ; la délégation
    (`delegated to …`) transfère aussi le porteur."""
    from . import handoff

    return tuple(p for p in handoff.assign_prefixes()
                 if p != handoff.RETURN_NOTE) + ("delegated to ",)


def handover_ts(item: dict, events: Iterable[dict]) -> float | None:
    """L'instant de la dernière prise en charge du lot (#2217).

    Toutes les notes d'attribution comptent (`handover_prefixes`) :
    `work assign`/`--claim`, prise automatique de la file ou de l'équipe,
    reprise après une pause budget, délégation. `None` quand le lot n'a pas
    de porteur courant (rendu à la file) ou quand le journal n'en porte
    aucune (lot créé déjà assigné par `work add --assignee`) : il n'y a alors
    pas de prise à dater, donc pas de grâce à ouvrir."""
    if not str(item.get("assignee") or "").strip():
        return None
    prefixes = handover_prefixes()
    last = None
    for ev in events:
        note = ev.get("note") or ""
        if not note.startswith(prefixes):
            continue
        at = ev.get("created_ts")
        if at is not None and (last is None or float(at) > last):
            last = float(at)
    return last


#: #2916 : les états de retenue (`work.WAITING`), où le lot n'attend pas un
#: exécutant mais la levée de la retenue. Le délai intake ne court pas
#: pendant une retenue.
HOLDS = ("blocked", "waiting_human")


def hold_release_ts(events: Iterable[dict], *,
                    started: float | None = None) -> float | None:
    """Le dernier instant où le lot est sorti d'une retenue (#2916).

    Un lot `blocked` ou `waiting_human` n'attend pas un preneur : il attend la
    levée de sa retenue (déblocage, décision de l'owner). Le temps passé sous
    retenue n'est donc pas un retard intake ; au retour en intake, l'horloge
    repart de ce retour, comme de la levée d'une dépendance (#2551).

    Les transitions sont lues dans l'ordre d'écriture `(created_ts, id)` : une
    note qui répète l'état n'est pas une transition. `None` sans retenue. Un
    lot déjà démarré garde sa mesure : seules les levées antérieures au début
    comptent, une retenue ajoutée après le début ne réécrit pas le passé.
    """
    ordered = sorted(events or (),
                     key=lambda ev: (float(ev.get("created_ts") or 0.0),
                                     int(ev.get("id") or 0)))
    released = None
    previous = None
    for event in ordered:
        state = event.get("state")
        at = event.get("created_ts")
        if previous in HOLDS and state not in HOLDS and at is not None:
            stamp = float(at)
            # #2921 : une levée postérieure au premier build ne réécrit pas la
            # mesure acquise — on garde la dernière levée antérieure au début.
            if started is None or stamp <= float(started):
                released = stamp
        previous = state
    return released


#: #4369 : marque ajoutée à la note de composition du porteur
#: (`PACKET_COMPOSITION_NOTE`) quand la recomposition retire des unités
#: (`WorkItems.record_packet`) : « ; removed: #12, #34 ».
VEHICLE_EXIT_MARK = "; removed: "
#: #10902 : `merge queue: withdrawn` = retrait par la revue de production
#: (`decisions._recheck_production_review`), une sortie comme les autres.
VEHICLE_EXIT_PREFIXES = ("merge queue: taken out", "merge queue: withdrawn",
                         "train: deferred", "integration train: ")


def vehicle_exits(events: Iterable[dict]) -> dict[int, float]:
    """`{lot: dernier instant de sortie d'un véhicule}` (#4369).

    Membre d'une composition enregistrée et ouverte, le lot est à l'étape
    « véhicule » : son retard est celui du paquet, l'unité n'alerte pas
    (#2919). Retiré par une recomposition, il revient à `verdict_merge` ; le
    temps passé dans le véhicule n'est pas le sien, l'horloge repart de la
    sortie. `events` comprend les notes de composition des porteurs et les
    notes de retrait, éjection ou report écrites sur les lots."""
    out: dict[int, float] = {}
    for ev in events or ():
        note = str(ev.get("note") or "")
        at = ev.get("created_ts")
        if at is None:
            continue
        if (note.startswith(VEHICLE_EXIT_PREFIXES)
                or (note.startswith("merge queue of ") and ": ejected, " in note)):
            lot = int(ev["work_item_id"])
            out[lot] = max(out.get(lot, float("-inf")), float(at))
            continue
        if not note.startswith(PACKET_COMPOSITION_NOTE):
            continue
        _, mark, tail = note.partition(VEHICLE_EXIT_MARK)
        if not mark:
            continue
        for word in tail.replace(",", " ").split():
            if word.startswith("#") and word[1:].isdigit():
                lot = int(word[1:])
                out[lot] = max(out.get(lot, float("-inf")), float(at))
    return out


def last_hold_release(events: Iterable[dict],
                      hold_releases: Iterable[float] = ()) -> float | None:
    """La dernière levée d'une retenue, d'état ou de pilote (#3555).

    Une retenue d'état (`blocked`, `waiting_human`) est datée par
    `hold_release_ts` (#2916) ; un hold explicite de pilote (#1664) par les
    levées autorisées que l'appelant passe (`planned_waits.pilot_hold_releases`).
    Les deux suspendent les étapes d'après le gel : le temps parqué n'est pas
    un retard du porteur, l'horloge repart de la dernière levée. `None` sans
    retenue levée."""
    lifted = hold_release_ts(events)
    for stamp in hold_releases or ():
        value = float(stamp)
        if lifted is None or value > lifted:
            lifted = value
    return lifted


def _intake_wake_pause(item: dict, events: Iterable[dict], now: float,
                       hold_releases: Iterable[float] = ()) -> tuple[bool, float | None]:
    """#10602 : le réveil programmé qui suspend les deux pas d'avant le départ.

    Rend `(suspendu, reprise_ts)`. `suspendu` est vrai quand un réveil encore
    armé et futur retient le lot : la colonne `wake_ts` ou une note du journal
    (`[réveil programmé: …]`, `wake: … (due …)`), lue par le même lecteur que
    le débit (`debit.wake_state`). Un hold humain vivant, sans échéance
    encore levée, suspend aussi ; il repart de sa levée. Une levée de hold
    postérieure à la pose du réveil l'abandonne (fenêtre close avant
    l'échéance) : le lot ne reste pas suspendu jusqu'à cette échéance.
    `reprise_ts` est la dernière borne déjà échue — échéance d'un réveil échu
    ou livré, levée passée par l'appelant
    (`hold_releases`) ou note de levée explicite (`unhold:`, …) : l'horloge
    repart de là, jamais de la création. Les bornes futures n'en datent
    aucune.
    """
    from . import debit, planned_waits  # imports tardifs : pas de cycle

    now = float(now)
    releases = []
    for stamp in hold_releases or ():
        try:
            releases.append(float(stamp))
        except (TypeError, ValueError):
            continue
    event_list = list(events or ())
    if not releases and item.get("wake_ts") is None:
        relevant = False
        for ev in event_list:
            text = str(ev.get("note") or "").strip().lower()
            if text and ("réveil programmé" in text
                         or text.startswith(("wake:", "hold:", "unhold:",
                                             "unhold ", "hold lifted",
                                             "hold released", "hold cleared"))):
                relevant = True
                break
        if not relevant:
            return False, None
    ordered = []
    lifts = []
    for ev in event_list:
        row = dict(ev)
        if row.get("at_ts") is None and row.get("created_ts") is not None:
            row["at_ts"] = row.get("created_ts")
        ordered.append(row)
    ordered.sort(key=lambda e: (float(e.get("at_ts") or 0.0),
                                int(e.get("id") or 0)))
    for ev in ordered:
        text = str(ev.get("note") or "").strip()
        at = ev.get("at_ts")
        if text and planned_waits.is_lift_note(text) and at is not None:
            lifts.append(float(at))
    releases = sorted({*releases, *lifts})
    past_releases = [value for value in releases if value <= now]

    wakes = []  # (échéance, pose, peut être abandonnée par une levée)
    armed = debit.wake_state(ordered)
    if armed and armed.get("due_ts") is not None:
        wakes.append((float(armed["due_ts"]), armed.get("since"), True))
    active_hold_since = None
    previous_state = None
    for ev in ordered:
        state = ev.get("state")
        if previous_state is not None and state != previous_state:
            active_hold_since = None
        previous_state = state
        text = str(ev.get("note") or "").strip()
        if not text:
            continue
        low = text.lower()
        at = ev.get("at_ts")
        if planned_waits.is_hold_note(text):
            # #1664 : seul un pilote retient le lot. Sans base ni rôles, le
            # préfixe humain est la seule autorité lisible ici ; les holds
            # d'agents sont lus par l'appelant (`planned_waits.pilot_holds`).
            if (str(ev.get("actor") or "").startswith("human:")
                    and at is not None):
                active_hold_since = float(at)
        elif planned_waits.is_lift_note(text):
            active_hold_since = None
        if low.startswith("wake:"):
            if "scheduled wake delivered" in low:
                due = debit.parse_wake_due(text)
                if due is not None:
                    wakes.append((float(due), None, False))
            continue
        # Une fenêtre d'observation peut porter son échéance en clair
        # (`(due …)`) sans note de réveil séparée (#4235, #10602).
        if planned_waits.is_hold_note(text):
            _, due = planned_waits.observation_due(text)
            if due is not None:
                wakes.append((float(due), at, True))
    if (active_hold_since is not None
            and any(value > active_hold_since for value in past_releases)):
        active_hold_since = None
    column = item.get("wake_ts")
    if column is not None:
        try:
            column = float(column)
        except (TypeError, ValueError):
            column = None
    if column is not None and not any(abs(due - column) < 0.001
                                      for due, _, _ in wakes):
        arm = item.get("updated_ts")
        if arm is None:
            arm = item.get("created_ts")
        wakes.append((column, arm, True))

    suspended = False
    candidates = []
    hold_wake = False
    for due, arm, abandonable in wakes:
        superseded = False
        if abandonable and arm is not None:
            superseded = any(value > float(arm) for value in past_releases)
        if superseded:
            continue
        if (active_hold_since is None or abandonable
                or due > active_hold_since):
            hold_wake = True
        if due > now:
            suspended = True
        else:
            candidates.append(due)
    if active_hold_since is not None and not hold_wake:
        suspended = True
    candidates.extend(past_releases)
    return suspended, (max(candidates) if candidates else None)


def current_hold_start(events: Iterable[dict], state: str | None) -> float | None:
    """L'instant où la retenue courante a commencé (`None` hors retenue).

    Un lot `blocked` ou `waiting_human` est retenu depuis la dernière
    transition d'un état hors retenue vers un état de retenue ; une transition
    entre deux états de retenue (`blocked` → `waiting_human`) ne rouvre pas
    l'horloge, comme `hold_release_ts` lit la même continuité. Le temps couru
    avant cette entrée reste acquis : les étapes d'après le gel s'arrêtent à
    cet instant, elles ne s'effacent pas (#3555). `None` sans retenue
    courante."""
    if state not in HOLDS:
        return None
    ordered = sorted(events or (),
                     key=lambda ev: (float(ev.get("created_ts") or 0.0),
                                     int(ev.get("id") or 0)))
    started = None
    previous = None
    for event in ordered:
        seen = event.get("state")
        at = event.get("created_ts")
        if seen in HOLDS and previous not in HOLDS and at is not None:
            started = float(at)
        previous = seen
    return started


#: #4561 : les notes qui datent une attente de la garde d'empreinte (#3185)
#: sur le lot retenu. Une attente est un ÉPISODE : une note d'ouverture (les
#: bloqueurs), d'éventuelles notes de changement d'ensemble, une note de
#: clôture datée. L'épisode est la mémoire de la levée : un blocage suivant en
#: ouvre un autre, et une note de clôture ne se confond jamais avec la
#: précédente (son horodatage fait partie du texte).
FOOTPRINT_WAIT_NOTE = "en attente d'empreinte : "
FOOTPRINT_RELEASE_NOTE = "empreinte libérée : "
_LOT_REF_RE = re.compile(r"#(\d+)")


def _footprint_ids(blockers: Iterable) -> list[int]:
    """Les ids des bloqueurs, en acceptant les lignes (`{"id": …}`) et les
    ids nus (l'épisode rend déjà des entiers)."""
    out = set()
    for lot in blockers or ():
        ident = lot.get("id") if hasattr(lot, "get") else lot
        if ident is not None:
            out.add(int(ident))
    return sorted(out)


def _footprint_stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(at)))


def footprint_wait_note(blockers: Iterable[dict], *,
                        at: float | None = None) -> str:
    """La note d'ouverture (ou de changement) d'une attente d'empreinte :
    « en attente d'empreinte : #12, #34 ». `at` y ajoute son horodatage, pour
    qu'un ensemble de bloqueurs qui revient ouvre un épisode neuf au journal
    (une note de texte identique serait dédoublonnée)."""
    text = FOOTPRINT_WAIT_NOTE + ", ".join("#%d" % ident
                                           for ident in _footprint_ids(blockers))
    if at is not None:
        text += " (%s)" % _footprint_stamp(at)
    return text


def footprint_release_note(blockers: Iterable[dict], *, at: float) -> str:
    """La note de clôture datée d'une attente : « empreinte libérée : #… »."""
    return (FOOTPRINT_RELEASE_NOTE
            + ", ".join("#%d" % ident for ident in _footprint_ids(blockers))
            + " (%s)" % _footprint_stamp(at))


def footprint_episode(events: Iterable[dict]) -> dict:
    """L'épisode d'attente d'empreinte porté par le journal du lot (#4561).

    Rend `{open, ids, last_ids, released_ts}` : `open` (le dernier fait est une
    ouverture ou un changement, aucune clôture depuis), `ids` l'UNION des
    bloqueurs nommés dans l'épisode, `last_ids` ceux de sa dernière note et
    `released_ts` l'instant de clôture du dernier épisode.

    La levée se date sur l'union, jamais sur la seule dernière note : après
    `{A, B}` puis `{B}`, garder la dernière note perdrait A, et la levée serait
    datée sur B, avant la vraie libération (B1 de cx2 sur 1f182041f). Le
    changement d'ensemble se compare à `last_ids`, jamais à l'union : dès qu'un
    bloqueur sort, l'union ne redevient plus égale à l'ensemble courant et
    chaque passe réécrirait la note (#5115). La clôture, elle, est datée une
    seule fois et ne bouge plus (P1 de cx1 sur b8d7a9901)."""
    opened = False
    ids: set = set()
    last_ids: set = set()
    released = None
    ordered = sorted(events or (),
                     key=lambda ev: (float(ev.get("created_ts") or 0.0),
                                     int(ev.get("id") or 0)))
    for event in ordered:
        note = str(event.get("note") or "")
        at = event.get("created_ts")
        if at is None:
            continue
        if note.startswith(FOOTPRINT_WAIT_NOTE):
            found = {int(match) for match in _LOT_REF_RE.findall(note)}
            if not found:
                continue
            if not opened:
                ids = set()
                opened = True
            ids.update(found)
            last_ids = found
        elif note.startswith(FOOTPRINT_RELEASE_NOTE) and opened:
            opened = False
            released = float(at)
    return {"open": opened, "ids": sorted(ids), "last_ids": sorted(last_ids),
            "released_ts": released}


def _footprint_exact_release(named: Iterable[int],
                             satisfied: dict | None) -> float | None:
    """La levée exacte, si TOUS les bloqueurs nommés ont un jalon datable."""
    satisfied = satisfied or {}
    stamps = []
    for ident in named:
        stamp = satisfied.get(ident, satisfied.get(str(ident)))
        if stamp is None:
            return None
        stamps.append(float(stamp))
    return max(stamps) if stamps else None


def depends_transitively(edges: dict | None, item_id: int,
                         target_id: int) -> bool:
    """#8524 : `item_id` dépend-il de `target_id`, directement ou par une
    chaîne de prérequis encore bloquants ?

    `edges` est le graphe groupé de `work_dependencies.grouped` :
    `{lot: [{blocker_id, blocking, …}]}`. Une arête dont le bloqueur est
    fusionné (`blocking` faux) est satisfaite : elle ne transmet plus la
    dépendance, et la chaîne s'arrête là (un prérequis fusionné ne fait plus
    attendre son dépendant d'un prérequis à lui)."""
    target = int(target_id)
    if int(item_id) == target:
        return False
    seen = {int(item_id)}
    stack = [int(item_id)]
    while stack:
        current = stack.pop()
        for edge in (edges or {}).get(current, ()) or ():
            if not edge.get("blocking", True):
                continue
            blocker = int(edge["blocker_id"])
            if blocker == target:
                return True
            if blocker not in seen:
                seen.add(blocker)
                stack.append(blocker)
    return False


def footprint_blockers(item: dict, lots: Iterable[dict],
                       paths_by_lot: dict, policies: dict | None = None,
                       declared: Iterable[int] = (),
                       dependencies: dict | None = None,
                       chained: Iterable[int] = (),
                       released: Iterable[int] = ()) -> list[dict]:
    """Les lots qui retiennent `item` par la garde d'empreinte (#3185, #4561).

    Même règle que la garde d'attribution : un lot du même dépôt (`app`), qui
    OCCUPE son empreinte (confié ou démarré, non fusionné) et dont un chemin
    chevauche celui du lot retenu. Seul un lot `intake` SANS porteur est
    retenu : la garde ne refuse pas la réassignation d'un lot en cours. Rend
    `[{id, state, assignee, updated_ts, last_activity_ts}]`, triés par id.

    #4818 : `policies` (`{app: politique}`) porte les chemins partagés du
    dépôt (ignorés) et son plafond de lots en vol : sans chevauchement, un
    dépôt au plafond retient le lot par tous ses occupants (`reason: cap`).
    Un lot exempté (`work_footprints.is_exempt`) n'occupe rien, ni plafond ni
    chevauchement (#7758). Le marqueur `.` chevauche tout.

    #7760 : `declared` nomme les bloquants dont `item` a déclaré la dépendance.
    Un occupant `validated` déclaré ne retient plus le DÉMARRAGE (il démarre
    sur sa tête gelée) ; il compte toujours dans le plafond de lots en vol,
    et la fusion, elle, attend toujours sa fusion.

    #8524 : `dependencies` (`{lot: [arêtes]}`) tranche le cycle
    dépendance–empreinte. Un occupant qui dépend, même transitivement, du lot
    retenu ne peut pas avancer avant lui : son empreinte ne retient donc pas
    le démarrage (sinon A attend l'empreinte de B pendant que B attend A).
    Il reste compté dans le plafond de lots en vol, qui est une limite de
    dépôt et non un chevauchement de fichiers.

    #11407 : `chained` nomme les prérequis gelés sur lesquels `item`, sous-lot
    enchaîné, démarre pour son agent (`qa` compris) ; même effet que
    `declared` pour un validé : ni le démarrage, ni la fusion ne changent.

    #11743 : `released` nomme les occupants dont l'empreinte ne retient plus
    (`work_footprints.occupant_release_reason` : hold, réveil daté non échu,
    build dormant, attente humaine de plus de 24 h). Un occupant `validated`
    est empilé d'office par la prise/assign : il ne retient pas non plus le
    DÉMARRAGE. Les uns et les autres restent comptés dans le plafond de lots
    en vol. Même décision que la garde SQL et l'attribution."""
    if str(item.get("state") or "") != lifecycle.REQUESTED:
        return []
    if str(item.get("assignee") or "").strip():
        return []
    mine = paths_by_lot.get(int(item["id"])) or ()
    app = str(item.get("app") or "").strip()
    if not app:
        return []
    from . import work_footprints

    starts_on = {int(ident) for ident in declared or ()}
    chain_on = {int(ident) for ident in chained or ()}
    released_ids = {int(ident) for ident in released or ()}
    own_id = int(item["id"])

    policy = (policies or {}).get(app) or {}
    shared = policy.get("shared_paths") or ()
    out = []
    occupants = []
    for other in lots or ():
        other_id = int(other["id"])
        if other_id == own_id:
            continue
        if str(other.get("app") or "").strip() != app:
            continue
        state = str(other.get("state") or "")
        if not state or state in lifecycle.COMPLETED:
            continue
        if not (str(other.get("assignee") or "").strip()
                or state != lifecycle.REQUESTED):
            continue
        row = {"id": other_id, "state": state,
               "assignee": other.get("assignee") or None,
               "updated_ts": other.get("updated_ts"),
               "last_activity_ts": other.get("last_activity_ts")}
        if work_footprints.is_exempt(other):
            # #7758 : un véhicule de paquet n'a pas de delta propre (ses
            # membres sont comptés chacun) ; un lot exempté n'occupe rien.
            continue
        occupants.append(row)
        if other_id in released_ids:
            # #11743 : l'occupant ne retient plus le démarrage (hold, réveil
            # daté non échu, build dormant, attente humaine) ; il reste
            # compté dans le plafond de lots en vol.
            continue
        if dependencies and depends_transitively(dependencies, other_id, own_id):
            # #8524 : le détenteur attend le lot retenu — son empreinte ne
            # peut pas être libérée avant lui, elle ne le retient pas. Il
            # reste dans `occupants` pour le plafond de lots en vol.
            continue
        if state == lifecycle.VALIDATED and other_id in starts_on:
            # #7760 : la paire démarre sur la tête gelée du validé ; seule la
            # fusion l'attend encore.
            continue
        if state == lifecycle.VALIDATED:
            # #11743 (mesh-design 02/01) : la prise/assign empile d'office la
            # dépendance sur un occupant validé ; il ne retient plus le
            # démarrage, mais compte toujours dans le plafond.
            continue
        if other_id in chain_on:
            # #11407 : sous-lot enchaîné sur la tête gelée de son prérequis
            continue
        theirs = paths_by_lot.get(other_id) or ()
        if not mine or not theirs:
            continue
        if work_footprints.held_pairs(mine, theirs, shared):
            out.append(row)
    cap = policy.get("max_in_flight")
    if (not out and cap and len(occupants) >= int(cap)
            and not work_footprints.is_exempt(item)):
        out = [dict(row, reason="cap") for row in occupants]
    return sorted(out, key=lambda blocker: blocker["id"])


def footprint_wait(events: Iterable[dict], blockers: Iterable[dict], *,
                   satisfied: dict | None = None) -> dict | None:
    """L'attente d'empreinte d'un lot, pour `lot_steps` (#4561).

    `blockers` : les lots occupants qui le retiennent maintenant
    (`footprint_blockers`) — l'attente est en cours, aucun pas SLO ne court.
    Sans bloqueur courant, l'épisode (`footprint_episode`) nomme ceux qui
    l'ont retenu ; sa clôture date le redémarrage de l'horloge. Elle est lue
    des jalons `merged`/`closed` des bloqueurs quand TOUS en ont un, mais
    jamais au-delà de la clôture déjà écrite : un bloqueur sorti de
    l'empreinte puis fusionné plus tard ne déplace pas la levée (P1 de cx2
    sur 1b7e58d00).

    Si la clôture n'est pas encore datable, la levée est **inconnue**
    (`undated`) : l'attente reste suspendue, sans durée inventée (#1982) et
    sans repartir de l'instant de chaque passe (B2 de cx2 sur 1f182041f).

    Rend `{lots, released_ts, named, undated, open}` ; `None` sans attente."""
    blockers = list(blockers or ())
    if blockers:
        return {"lots": blockers, "released_ts": None, "undated": False,
                "named": _footprint_ids(blockers), "open": True}
    episode = footprint_episode(events)
    named = episode["ids"]
    if not named:
        return None
    exact = _footprint_exact_release(named, satisfied)
    if not episode["open"]:
        # La clôture déjà écrite est la borne : un bloqueur sorti de
        # l'empreinte PUIS fusionné plus tard ne déplace plus la levée. La
        # fusion, quand elle précède la passe de clôture, reste la date
        # exacte (la plus tôt) : min(clôture, jalons).
        release = episode["released_ts"]
        if release is None:
            release = exact
        elif exact is not None:
            release = min(float(release), exact)
        if release is None:
            return {"lots": [], "released_ts": None, "named": named,
                    "undated": True, "open": False}
        return {"lots": [], "released_ts": release, "named": named,
                "undated": False, "open": False}
    # L'épisode est ouvert et plus aucun bloqueur ne chevauche : la clôture
    # est observée maintenant. Une date exacte (jalons) suffit ; sinon
    # l'appelant écrit la note de clôture et passe son instant.
    if exact is not None:
        return {"lots": [], "released_ts": exact, "named": named,
                "undated": False, "open": True}
    return {"lots": [], "released_ts": None, "named": named,
            "undated": True, "open": True}


def intake_ready_ts(assigned: float | None, requested: float | None,
                    dependencies: Iterable[dict] = (), *,
                    started: float | None = None) -> float | None:
    """L'instant où le lot est prêt pour `intake_started` (#2551).

    Une dépendance bloquante ouverte retient le lot : son porteur ne peut rien
    faire avant sa levée, donc le lot n'est pas « prêt, pas démarré » et aucun
    délai ne court (`None`). Toutes les dépendances satisfaites, le départ est
    le plus tardif de l'attribution (ou de la demande) et de la levée du
    dernier bloqueur — les jalons `merged` ou `closed` du bloqueur, portés par
    `satisfied_ts`. Le délai mesure alors l'attente d'un preneur, pas le temps
    où le travail dépendait d'un autre lot.

    Un lot déjà démarré (`started`) garde sa mesure : seules les levées
    antérieures au début comptent, et une dépendance ajoutée après le début ne
    réécrit pas le passé.
    """
    base = assigned if assigned is not None else requested
    if base is None:
        return None
    edges = list(dependencies or ())
    if started is None and any(edge.get("blocking") for edge in edges):
        return None
    stamps = [float(edge["satisfied_ts"]) for edge in edges
              if edge.get("satisfied_ts") is not None]
    if started is not None:
        stamps = [stamp for stamp in stamps if stamp <= float(started)]
    return max([float(base)] + stamps)


def last_event_ts(item: dict, events: Iterable[dict]) -> float | None:
    """Dernière activité écrite (ligne du lot ou événement)."""
    stamps = [item.get("updated_ts"), item.get("created_ts")]
    stamps += [ev.get("created_ts") for ev in events]
    stamps = [float(s) for s in stamps if s is not None]
    return max(stamps) if stamps else None


def _row(step: Step, start, *, now: float, critical: bool, done_ts=None,
         target: float | None = None, escalate: bool = True, **extra) -> dict:
    """Une ligne de mesure ; `target` remplace la cible de la table (p80 d'un
    paquet) et `escalate=False` laisse la ligne mesurée mais sans escalade
    propre (l'unité d'un paquet ouvert, #2919)."""
    start = float(start)
    # une étape terminée ne court plus : son délai est acquis, quel qu'il soit
    end = float(done_ts) if done_ts is not None else float(now)
    elapsed = max(0.0, end - start)
    target = target_s(step, critical=critical) if target is None else float(target)
    lvl = 0 if (done_ts is not None or not escalate) else level(elapsed, target)
    row = {
        "step": step.key,
        "label": step.label,
        "source": step.source,
        "measured": step.measured,
        "started_ts": round(start, 3),
        "elapsed_s": int(elapsed),
        "target_s": int(target),
        "critical": bool(critical),
        "level": lvl,
        "overdue_s": int(elapsed - target) if lvl else 0,
        "targets": targets(lvl, critical=critical) if lvl else (),
    }
    if done_ts is not None:
        row["done_ts"] = round(float(done_ts), 3)
    if not escalate:
        row["escalation"] = False
    row.update(extra)
    return row


def _after_vehicle(start: float, exited: float | None, extra: dict) -> float:
    """#4369 : `verdict_merge` repart de la sortie du véhicule, si elle suit."""
    if exited is None or exited <= start:
        return start
    extra["vehicle_exit_ts"] = round(exited, 3)
    return exited


def _after_dependency(start: float, ready: float | None, extra: dict) -> float:
    """#5214 : `verdict_merge` repart de la fusion de la dépendance bloquante."""
    if ready is None or ready <= start:
        return start
    extra["dependency_merged_ts"] = round(ready, 3)
    return ready


def lot_steps(item: dict, jalons: dict, events: Iterable[dict], *,
              now: float | None = None, packet_slot: float | None = None,
              dependencies: Iterable[dict] = (), packet: bool = False,
              p80_s: float | None = None, outside_packet: bool = False,
              ci_green_ts: float | None = None,
              hold_releases: Iterable[float] = (),
              reviews: Iterable[dict] = (),
              fixes: Iterable[dict] = (),
              vehicle_exit_ts: float | None = None,
              packet_pause: dict | None = None,
              packet_missed: dict | None = None,
              external_retired: bool = False,
              footprint: dict | None = None) -> list:
    """Les étapes mesurables d'un lot, une ligne par étape applicable.

    `jalons` vient de `progress._work_item_milestones` — le SEUL lecteur des
    jalons de lot (gel, verdict, fusion) ; `events` du journal du lot. Une
    étape terminée est rendue avec `done_ts` et `level` 0 ; une étape en cours
    court jusqu'à `now`. Une étape non mesurable n'est pas inventée : elle est
    absente (la table la déclare, `STEPS`).

    #2335/A2 : `packet_slot` (premier créneau de paquet après le GO) décale le
    départ de `verdict_merge` en cours de route. Le canon §11 bis ne permet pas
    de fusionner un lot hors paquet : les 30 premières minutes après le GO ne
    sont pas un retard. La ligne porte `packet_slot` pour que l'alerte dise
    d'où part la mesure ; une fusion déjà faite garde sa durée réelle.

    #3341 : hors paquet (exception `incident|unblock` déclarée), la fusion
    attend aussi la CI verte sur la tête gelée exacte. `ci_green_ts` est
    l'instant où cette CI est devenue verte (lu par l'appelant dans `ci_runs`,
    jamais supposé ici) ; le départ est `max(GO, ci_green_ts)`. Une CI rouge,
    encore en cours, annulée ou absente (pas de vert) ne fait pas partir
    l'horloge : aucune ligne `verdict_merge`, donc aucune alerte — la mesure
    ne pointe une attente que le porteur peut faire avancer. Une fusion déjà
    faite garde sa durée réelle. Le chemin paquet garde son départ
    (`packet_slot`/p80) : `ci_green_ts` ne le change pas.

    #2562 : le délai intake part au plus tôt du début planifié (minuit
    local). Avant cette date, aucune ligne intake en cours ne court.

    #4369 : `vehicle_exit_ts` (sortie du véhicule, `vehicle_exits`) décale
    de même le départ de `verdict_merge` en cours : retiré d'un paquet, le lot
    ne paie pas le temps passé dedans.

    #5214 : une dépendance bloquante encore ouverte retient la fusion : aucune
    ligne `verdict_merge` ne court (l'attente est celle du bloqueur). Levée,
    elle décale le départ à sa fusion (jalon `merged`/`closed`, `satisfied_ts`)
    si elle suit le GO ; une fusion déjà faite garde sa durée réelle.

    #4444 : `packet_pause` (la pause déclarée du paquet horaire que
    `packet_slot` a déjà franchie) est seulement nommée sur la ligne.

    #5860 : `packet_missed` (créneaux franchis sans que le paquet porte le
    lot, `exploitation._missed_packet_slots`) : `packet_slot` est alors le
    dernier créneau passé, d'où l'horloge repart. La ligne nomme le manque et
    monte au moins au niveau 1 — le créneau manqué est un fait à expliquer
    (cause du composeur), pas un retard compté depuis le premier créneau. Un
    départ que la retenue, le véhicule ou la dépendance repousse après ce
    créneau garde sa propre cause : le manque n'y est pas nommé.

    #2217 : quand le lot vient d'être pris en charge (dernière ligne
    `assigned to … (before: …)` il y a moins de `HANDOVER_GRACE_S`), les
    dépassements déjà courus ne sont pas imputés au nouveau porteur : leur
    escalade est suspendue (`level` 0, `targets` vides, `overdue_s` 0) et la
    ligne porte `handover_grace_s` (secondes restantes). La mesure reste
    visible (`elapsed_s`, `target_s`) ; après la grâce, l'escalade reprend au
    niveau que le retard justifie.

    #2919 : `p80_s`, quand il est mesuré, remplace la cible de la table pour
    « GO → fusion » sur le **chemin normal** (tout lot à GO courant sans
    exception). C'est le p80 réel de la CI du paquet (`progress.ci_suite`,
    fenêtre de 7 jours). Sans mesure, le repli est la cible de la ligne
    paquet du canon (30 min, colonne P1 « — »), que le lot soit dans un
    paquet ouvert ou non. `p80_s=None` ne distingue donc pas une exception
    déclarée : l'appelant passe `outside_packet=True` pour elle, et la cible
    de la table reprend sa colonne P1 (15 min) et son escalade depuis le GO.
    Les seuils ×2/×3 s'appliquent à la cible retenue. `packet=True` marque en
    plus une unité d'un paquet **ouvert** (attente `packet` de
    `planned_waits`) : elle n'a **aucune cible d'escalade propre** — `level`
    0, `targets` vides, `overdue_s` 0 —, le composeur du paquet ou le pilote
    porte la fusion (canon §9, décision owner #103509 option a, home#147). La
    mesure reste lisible (`elapsed_s`, `target_s`, `packet`, `target_source`)
    pour le taux de respect.

    #3487 : un lot qui a déclaré une exception (`outside_packet=True`) mais
    que le paquet porte réellement suit la cadence du paquet, pas sa CI
    propre : l'appelant lui passe `packet_slot` (#2335) et `p80_s`, et garde
    `outside_packet=False` ; seule son escalade reste due (l'exception est le
    signal d'un lot à suivre). Le geste qui en sort nomme le paquet et sa CI
    (`alert_briefs`), jamais une réassignation du porteur.

    #2551 : `dependencies` sont les arêtes de prérequis du lot
    (`work_dependencies.grouped`, enrichies de `satisfied_ts` — fusion ou
    clôture du bloqueur — par l'appelant). Une dépendance bloquante ouverte ne
    produit pas de ligne `intake_started` ; toutes satisfaites, le départ est
    la levée du dernier bloqueur (`intake_ready_ts`).

    #2916 : une retenue (`blocked`, `waiting_human`) suspend le délai intake,
    comme une dépendance ouverte : au retour en intake, l'horloge repart de
    la dernière sortie de retenue (`hold_release_ts`), pas de l'attribution
    d'origine. Sinon une décision de l'owner rendue après deux jours faisait
    crier « réattribuer maintenant » sur un lot que son porteur reprenait.
    #2916/#1225 : `hold_releases` porte les levées des holds explicites de
    pilote (`hold:`/`unhold:`, #1664), autorisées par l'appelant
    (`planned_waits.pilot_hold_releases`) — un cas réel nexlink. Le temps
    parqué sous un hold de pilote n'est pas un retard du porteur.

    #3033 : `reviews` sont les avis encore dus sur ce lot
    (`review_designation_activation.pending_reviews` : `name`,
    `designated_ts`). Chacun donne une ligne `green_verdict` en cours, au nom
    de son relecteur (`reviewer`) : l'escalade vise le relecteur au premier
    dépassement, puis le pilote, qui le relance ou en désigne un autre. Un
    verdict rendu sur la tête gelée retire l'avis de la lecture, donc la
    ligne ; un nouveau gel le remet, depuis la nouvelle désignation. La grâce
    de prise en charge (#2217) ne s'y applique pas : elle protège le porteur
    du lot, pas un relecteur.

    #3288 : `fixes` sont les corrections dues après un avis bloquant
    (`review_designation_activation.due_fixes` : `name` (le débiteur,
    l'assigné), `blocked_ts`, `blocked_by`, `sha`). Chacune donne une ligne
    `blocked_freeze` en cours, depuis le **premier** avis bloquant encore en
    vigueur sur le dernier gel : l'escalade §9 vise l'assigné, puis le pilote
    qui réassigne, puis l'avatar/l'auditeur. La grâce de prise en charge
    s'applique ici en revanche : le débiteur est bien le porteur du lot, et
    une réassignation ne doit pas déclencher une nouvelle demande de
    réassignation dans la minute. Une correction livrée (nouveau gel) ou
    annulée par un verdict inverse du même relecteur retire la ligne.

    #3333 : une retenue suspend `blocked_freeze` comme le délai intake
    (#2916). Tant que le lot est `blocked` ou `waiting_human`, son assigné
    n'a pas de correction à livrer : il attend la levée, aucune ligne ne
    court. Une fois la retenue levée (`hold_release_ts`, ou un hold de pilote
    levé et passé par `hold_releases`), l'horloge repart de la levée si elle
    suit le blocage. Le temps passé sous retenue n'est donc pas un retard du
    porteur, et un lot parqué volontairement ne fait plus crier « réassigner
    maintenant » vers l'avatar à la levée.

    #3487 : un lot revenu en `build` après un GO courant porte un correctif
    dû. Le GO → fusion ne court plus — la tête relue n'est plus le travail
    courant — et l'étape du correctif (`blocked_freeze`) repart de ce retour
    en `build` ; `build_quiet` ne double plus cette mesure. L'alerte dit que
    le porteur porte le correctif : au niveau 3, elle ne prescrit jamais de le
    réassigner (la réassignation perd son contexte).

    #3555 : une retenue (`blocked`, `waiting_human`) ou un hold explicite de
    pilote levé (#1664) suspend aussi les étapes d'après le gel
    (`green_verdict`, `verdict_merge` ; `blocked_freeze` l'était déjà par
    #3333). Sous retenue d'état, l'horloge s'arrête à l'entrée en retenue :
    le temps déjà couru reste acquis, ce qui laisse au pilote l'alerte d'un
    lot déjà en retard qu'il doit débloquer, mais le temps du parcage ne
    compte pas. À la levée, l'horloge repart de la levée ; un lot sans
    retenue garde son alerte. Une étape déjà terminée garde sa durée réelle,
    moins la retenue qui a suivi son départ.

    #4561 : `footprint` (`footprint_wait`) est l'attente de la garde
    d'empreinte (#3185) d'un lot `intake` sans porteur. Tant qu'un lot
    occupant chevauche le sien, aucun pas « signalé → assigné » ni « prêt →
    démarré » ne court : `work assign` le refuserait. Après la levée, les deux
    horloges repartent de la fusion (ou clôture) du dernier bloqueur, jamais de
    la création : le temps où le lot n'était pas attribuable n'est pas un
    retard de son porteur. Une levée qu'aucun jalon ne date laisse les deux
    pas suspendus (`undated`), sans durée inventée. `footprint["named"]`
    nomme les bloqueurs retenus.

    #6255 : quatre faux positifs. A1 : une arête bloquante ouverte retient
    aussi `signal_assigned` (#6140) ; levée, elle date son départ, comme pour
    `intake_started` (#2551). A2 : un lot réservé à un exécutant externe
    (`external_executor`, #3447) garde ses étapes mesurées mais sans escalade
    — aucun rôle du §9 ne peut faire avancer le geste de l'avatar ou de l'owner
    (#6241). `external_retired` lève cette règle quand le système déclaré a été
    retiré : le pilote doit alors lever la réservation, et l'alerte le dit
    (#6105). A3 : un dossier d'acte sur branche `review/**` n'a pas d'horloge
    GO → fusion, sa livraison est l'acte (#6209). A4 : `assigned_ts` retient
    le début mesuré d'un porteur de paquet (#6156).

    #8163 : une réservation à un exécutant externe est une attente comme une
    retenue : le temps qu'elle a couvert ne compte pas dans « prêt →
    démarré » (#5735), et l'horloge repart de sa levée
    (`external_reservation_pause`). Quand l'exécutant a noté le travail fait
    avant de lever (compte rendu, vérification, livraison), la ligne porte
    `external_done` : le lot est **à clore**, pas « unassigned », et le brief
    ne prescrit pas de le réassigner. La preuve est chronologique : une note
    négative postérieure (« smoke failed ») l'annule.

    #10602 : un hold de pilote vivant ou un réveil programmé futur suspend les
    deux pas d'avant le départ (`signal_assigned`, `intake_started`) : aucune
    ligne tant qu'ils courent, comme une dépendance ouverte. Échus ou levés,
    les deux pas repartent du réveil ou de la levée (`_intake_wake_pause`,
    `hold_releases`), jamais de la création ; une mesure déjà acquise
    (`done_ts`) n'est pas réécrite.
    """
    events = list(events)
    fixes = list(fixes or ())
    now = time.time() if now is None else float(now)
    critical = int(item.get("priority") or 0) == 1
    state = item.get("state")
    # #6255 : la classe du lot, lue une fois. Un dossier d'acte (`review/**`)
    # ne se fusionne pas ; une réservation externe valide n'a pas d'agent à
    # escalader. Une déclaration retirée n'est plus un exécutant (#6105).
    act_branch = is_act_branch(item.get("branch"))
    external = (bool(str(item.get("external_executor") or "").strip())
                and not external_retired)
    # #8163 : les périodes de réservation sont lues une fois ; seules les
    # périodes déjà levées suspendent la mesure et peuvent porter une preuve
    # de travail fait.
    reservations = external_reservation_periods(item, events)
    out = []

    # #4561 : l'attente de la garde d'empreinte suspend les deux pas d'avant
    # le départ ; leur horloge repart de la levée, jamais de la création. Une
    # levée non datée reste suspendue (aucune durée inventée, #1982).
    footprint = dict(footprint or {})
    blocked = bool(footprint.get("lots")) or bool(footprint.get("undated"))
    fp_released = footprint.get("released_ts")
    fp_named = [int(i) for i in (footprint.get("named") or ())]

    def _fp_start(start: float, end: float | None = None) -> tuple[float, dict]:
        if fp_released is None:
            return start, {}
        value = float(fp_released)
        if value <= start or (end is not None and value > end):
            return start, {}
        extra = {"footprint_released_ts": round(value, 3)}
        if fp_named:
            extra["footprint_lots"] = fp_named
        return value, extra

    requested = jalons.get("requested") or item.get("created_ts")
    # #11102 : le premier gel (ou la première entrée en qa) est une preuve
    # d'exécutant, lue dans les jalons comme `begun`.
    assigned = assigned_ts(item, events, frozen=jalons.get("frozen"))
    wake_suspended, wake_resume = _intake_wake_pause(
        item, events, now, hold_releases)
    if requested is not None:
        step = step_of("signal_assigned")
        if assigned is not None:
            # #6255 A1 : une dépendance bloquante levée avant l'attribution
            # décale le départ de sa levée : l'attente d'un autre lot n'est
            # pas un retard d'attribution (#6140). Déjà attribué, une arête
            # encore ouverte ne réécrit pas le fait accompli.
            ready = intake_ready_ts(None, requested, dependencies,
                                    started=float(assigned))
            start = float(ready) if ready is not None else float(requested)
            start, extra = _fp_start(start, assigned)
            if (wake_resume is not None and start < wake_resume
                    <= float(assigned)):
                start = wake_resume
            out.append(_row(step, start, now=now, critical=critical,
                            done_ts=round(assigned, 3),
                            elapsed_s=int(max(0.0, assigned - start)), **extra))
        elif not blocked and not wake_suspended:
            # #6255 A1 : aucune horloge tant qu'une arête bloquante est
            # ouverte — le lot n'est pas attribuable dans l'intervalle, et
            # `work assign` le refuserait. Levée, le départ est sa levée.
            # #10602 : sous un hold vivant ou un réveil futur, le pas est
            # suspendu ; échu/levé, il repart de cette borne.
            ready = intake_ready_ts(None, requested, dependencies)
            if ready is not None:
                start, extra = _fp_start(float(ready))
                if wake_resume is not None and wake_resume > start:
                    start = wake_resume
                out.append(_row(step, start, now=now, critical=critical,
                                **extra))

    # #3162 : le début mesuré conclut l'étape comme le passage en build, même
    # quand le lot est resté en intake.
    started = start_ts(events, item=item)
    if (requested is not None and state not in lifecycle.COMPLETED and not blocked
            and not (item.get("source") or "").startswith("release-preflight:")):
        step = step_of("intake_started")
        ready = intake_ready_ts(assigned, requested, dependencies, started=started)
        # #2916 : le temps passé sous retenue n'est pas un retard intake ; au
        # retour, l'horloge repart de la levée (dernière sortie de retenue).
        # #1225 : les holds explicites de pilote (#1664) comptent aussi ; leurs
        # levées sont autorisées par l'appelant et filtrées par `started` ici.
        released = hold_release_ts(events, started=started)
        for stamp in hold_releases or ():
            value = float(stamp)
            if started is not None and value > float(started):
                continue
            if released is None or value > float(released):
                released = value
        if (wake_resume is not None
                and (started is None or wake_resume <= float(started))):
            if released is None or wake_resume > float(released):
                released = wake_resume
        if ready is not None and released is not None:
            ready = max(float(ready), released)
        # #2562 : un report planifié ne constitue pas un retard intake.
        from .plan import day_start_ts
        planned = day_start_ts(item.get("planned_start"))
        if ready is not None and planned is not None:
            ready = max(float(ready), planned)
        # #4561 : l'empreinte libérée repousse aussi le « prêt » de l'intake.
        if ready is not None:
            ready, fp_extra = _fp_start(float(ready), started)
        else:
            fp_extra = {}
        # #8163 : le temps passé sous une réservation externe DÉJÀ LEVÉE ne
        # compte pas dans « prêt → démarré » ; l'horloge repart de la levée,
        # comme pour une retenue (#2916) ou une fenêtre (#5735). Une période
        # encore ouverte n'est pas comptée (la ligne reste mesurée, sans
        # escalade, #6255 A2) et entrera dans le compte à sa levée.
        intake_extra = dict(fp_extra)
        if ready is not None:
            end = float(started) if started is not None else float(now)
            paused = external_reservation_pause(reservations, float(ready), end)
            if paused > 0:
                ready = float(ready) + paused
                intake_extra["external_reservation_paused_s"] = int(paused)
        # #8163 (b) : une réservation levée après une note de travail fait
        # (compte rendu, vérification, livraison) laisse un lot à clore, pas
        # un lot sans preneur : la ligne le dit, sans le présenter comme
        # « unassigned » ni prescrire une réassignation.
        external_done = None
        if (not str(item.get("external_executor") or "").strip()
                and started is None and state == lifecycle.REQUESTED
                and not str(item.get("assignee") or "").strip()):
            external_done = external_done_evidence(reservations, events,
                                                   now=now)
        if external_done is not None:
            intake_extra["external_done"] = True
            if external_done.get("executor"):
                intake_extra["external_was"] = external_done["executor"]
            intake_extra["external_done_ts"] = round(
                float(external_done["done_ts"]), 3)
            intake_extra["external_released_ts"] = round(
                float(external_done["released_ts"]), 3)
        if ready is None:
            # #2551 : dépendance bloquante ouverte — le lot n'est pas prêt,
            # aucun délai ne court : son porteur ne peut rien faire avant la
            # levée du prérequis. La mesure repart de cette levée.
            pass
        elif wake_suspended and started is None:
            # #10602 : hold vivant ou réveil programmé futur — rien ne court
            # avant la levée ou l'échéance.
            pass
        elif started is not None:
            out.append(_row(step, ready, now=now, critical=critical,
                            done_ts=round(started, 3),
                            elapsed_s=int(max(0.0, started - float(ready))),
                            **intake_extra))
        elif begun(events, jalons):
            # #3162 : branche associée ou gel — le lot est commencé, mais son
            # début n'est pas daté : ni retard ni durée inventés (#1982).
            pass
        elif state == lifecycle.REQUESTED and now >= float(ready):
            # prêt, pas encore démarré : le délai court depuis que le lot est
            # prêt. Passé intake sans événement `build` (#1982), la phase est
            # franchie mais non mesurable : aucune ligne, donc aucun retard
            # inventé — seules l'origine réelle et les durées mesurées restent.
            # #6255 A2 : un lot tenu par un exécutant externe (avatar, owner,
            # système) reste mesuré, sans escalade — le §9 ne vise que des
            # agents, et l'exécutant agit sans changer l'état du lot (#6241).
            out.append(_row(step, ready, now=now, critical=critical,
                            escalate=not external, **intake_extra))

    # #5214 : un lot validé dont une dépendance bloquante n'est pas levée ne
    # peut pas fusionner : son attente est celle du bloqueur, pas la sienne, et
    # aucune ligne GO → fusion ne court (comme le délai intake, #2551). Une
    # arête levée reste dans le graphe avec `blocking` faux et sa date
    # (`satisfied_ts`) : si elle suit le GO, l'horloge part de là, le porteur
    # ne paie pas l'attente d'un autre lot. Une arête non bloquante sans date
    # ne retient ni ne décale rien. `blocking`, lu sur l'état courant, reste la
    # vérité de l'attente : un bloqueur `merged` à tort, revenu en `build`,
    # garde son ancien jalon sans être levé.
    dep_open = any(edge.get("blocking") for edge in dependencies or ())
    dep_ready = max((float(edge["satisfied_ts"])
                     for edge in dependencies or ()
                     if edge.get("satisfied_ts") is not None), default=None)

    verdict, kind = jalons.get("verdict"), jalons.get("verdict_kind")
    merged = jalons.get("merged")
    # #3487 : un lot revenu en build après son GO courant porte un correctif
    # dû. Le retour en build (transition, pas une note) date l'épisode ;
    # l'étape du correctif le mesure et le GO → fusion ne court plus.
    returned = None
    if (state == lifecycle.IN_PROGRESS and kind == "ok" and verdict is not None
            and jalons.get("verdict_current", True)):
        latest_build = None
        previous = None
        for ev in sorted(events, key=lambda e: (float(e.get("created_ts") or 0.0),
                                                int(e.get("id") or 0))):
            seen = ev.get("state")
            if (seen == lifecycle.IN_PROGRESS and previous != lifecycle.IN_PROGRESS
                    and ev.get("created_ts") is not None):
                latest_build = float(ev["created_ts"])
            previous = seen
        if latest_build is not None and latest_build >= float(verdict):
            returned = latest_build

    # #3936 : un lot release (tête ou cible `release/**`, type release) ne
    # gèle plus après un retour en build ou un avis bloquant : la porte des
    # familles refuse son gel (plage des lots déjà relus, trois familles) et
    # sa fusion est le geste du pilote sur la tête verte (canon §2). Aucun
    # nouveau gel n'est donc dû ; seul `build_quiet` mesure son silence.
    from . import lot_class
    if lot_class.release_vehicle(item):
        returned = None
        fixes = []

    if state == lifecycle.IN_PROGRESS and returned is None and not fixes:
        # #3487 : le correctif dû (avis bloquant ou retour en build) a sa
        # propre horloge ; `build_quiet` ne la double pas.
        step = step_of("build_quiet")
        last = last_event_ts(item, events) or item.get("created_ts")
        if last is not None:
            out.append(_row(step, last, now=now, critical=critical))

    # #3555 : une retenue (état ou hold de pilote) suspend les étapes d'après
    # le gel ; la dernière levée, lue une fois, repousse leur départ. Sous
    # retenue d'état, l'horloge s'arrête à l'entrée en retenue : le temps déjà
    # couru reste acquis (un lot déjà en retard alerte le pilote pour qu'il le
    # débloque), le temps du parcage ne compte pas.
    lifted = last_hold_release(events, hold_releases)
    exited = vehicle_exit_ts
    stopped = current_hold_start(events, state)
    running_now = now if stopped is None else min(now, stopped)

    # #6255 A3 : un dossier d'acte sur `review/**` ne se fusionne pas (canon
    # §11 bis) ; sa livraison est l'acte. Aucune horloge GO → fusion, donc
    # aucune escalade de fusion (#6209).
    if (not act_branch and kind == "ok" and verdict is not None
            and jalons.get("verdict_current", True)):
        step = step_of("verdict_merge")
        # #2919 : le p80 mesuré remplace la cible de la table sur le chemin
        # normal (escalade ×2/×3 relative à lui). Sans mesure, le repli est la
        # cible de la ligne paquet (30 min, colonne P1 « — ») ; une exception
        # déclarée (`outside_packet`) garde la cible de la table, colonne P1
        # comprise (15 min pour un P1), depuis le GO.
        p80 = None
        if not outside_packet and p80_s is not None:
            try:
                candidate = float(p80_s)
            except (TypeError, ValueError):
                candidate = 0.0
            if candidate > 0:
                p80 = candidate
        target = p80
        if target is None and not outside_packet:
            target = float(step.target_s)
        extra = {}
        if p80 is not None:
            extra["target_source"] = "p80"
        elif outside_packet:
            extra["target_source"] = "table"
        else:
            extra["target_source"] = "fallback"
        if packet:
            extra["packet"] = True
        if merged is not None:
            # #3555 : le temps parqué avant la fusion ne compte pas ; une
            # fusion déjà faite garde sa durée réelle, moins la retenue.
            start = float(verdict)
            parked = {}
            if lifted is not None and start < lifted <= float(merged):
                start = lifted
                parked["hold_released_ts"] = round(lifted, 3)
            out.append(_row(step, start, now=now, critical=critical,
                            done_ts=round(float(merged), 3),
                            elapsed_s=int(max(0.0, float(merged) - start)),
                            target=target, escalate=not packet, **extra,
                            **parked))
        elif state not in (
            *lifecycle.DELIVERED,
            lifecycle.CLOSED,
            lifecycle.IN_PROGRESS,
        ):
            # #3487 : revenu en build, le GO ne court plus (cf. plus haut).
            # #3555 : sous retenue, `running_now` arrête l'horloge à l'entrée.
            start = float(verdict)
            if outside_packet:
                # #3341 : hors paquet, la CI de la tête gelée doit être verte
                # avant que la fusion puisse avancer. Sans vert (absente,
                # encore en cours, annulée ou rouge), l'horloge ne part pas et
                # aucune ligne n'est produite : l'attente n'est pas imputable
                # au porteur. Avec un vert, le départ est max(GO, vert).
                if ci_green_ts is None:
                    pass
                else:
                    green = float(ci_green_ts)
                    start = max(start, green)
                    extra["ci_green_ts"] = round(green, 3)
                    if lifted is not None and lifted > start:
                        start = lifted
                        extra["hold_released_ts"] = round(lifted, 3)
                    start = _after_vehicle(start, exited, extra)
                    start = _after_dependency(start, dep_ready, extra)
                    if not dep_open:
                        out.append(_row(step, start, now=running_now,
                                        critical=critical, target=target,
                                        escalate=not packet, **extra))
            else:
                if packet_slot is not None and float(packet_slot) > start:
                    # #2335/A2 : la fusion ne peut entrer qu'au prochain paquet ;
                    # l'horloge GO → fusion part de ce créneau, pas du GO.
                    start = float(packet_slot)
                    extra["packet_slot"] = round(start, 3)
                    if packet_pause:
                        # #4444 : le créneau suit une pause déclarée du
                        # paquet horaire ; la cause est nommée sur la ligne.
                        extra["packet_pause"] = dict(packet_pause)
                if lifted is not None and lifted > start:
                    # #3555 : la levée de retenue suit le créneau ; l'horloge
                    # repart d'elle, le parcage n'est pas un retard.
                    start = lifted
                    extra["hold_released_ts"] = round(lifted, 3)
                start = _after_vehicle(start, exited, extra)
                start = _after_dependency(start, dep_ready, extra)
                missed = (packet_missed if packet_missed and not packet
                          and packet_slot is not None
                          and start == float(packet_slot) else None)
                if missed:
                    extra["packet_missed"] = dict(missed)
                if not dep_open:
                    row = _row(step, start, now=running_now, critical=critical,
                               target=target, escalate=not packet, **extra)
                    if missed and not row["level"] and running_now == now:
                        # #5860 : le créneau manqué se signale dès qu'il est
                        # passé, au premier palier, avec sa cause.
                        row["level"] = 1
                        row["targets"] = targets(1, critical=critical)
                    out.append(row)

    if state not in lifecycle.COMPLETED:
        step = step_of("green_verdict")
        for review in reviews or ():
            name = str(review.get("name") or "").strip()
            since = review.get("designated_ts")
            if not name or since is None:
                continue
            extra = {}
            if lifted is not None and lifted > float(since):
                # #3555 : le relecteur n'est pas relancé pour du temps parqué.
                extra["hold_released_ts"] = round(lifted, 3)
                since = lifted
            out.append(_row(step, since, now=running_now, critical=critical,
                            reviewer=name, **extra))

    if state not in lifecycle.COMPLETED and state not in HOLDS:
        step = step_of("blocked_freeze")
        # #3333 : la dernière levée de retenue (état ou hold de pilote), lue
        # une fois pour les trois étapes d'après le gel (#3555).
        for fix in fixes or ():
            since = fix.get("blocked_ts")
            if since is None:
                continue
            extra = {}
            if lifted is not None and lifted > float(since):
                # #3333 : le temps parqué n'est pas un retard de la correction.
                extra["hold_released_ts"] = round(lifted, 3)
                since = lifted
            # #3288 : le débiteur est l'assigné ; `blocked_by` et `sha` servent
            # le texte de l'alerte, pas la cible de l'escalade.
            out.append(_row(step, since, now=now, critical=critical,
                            blocked_by=str(fix.get("blocked_by") or ""),
                            sha=str(fix.get("sha") or ""), **extra))
        if returned is not None and not fixes:
            # #3487 : le correctif est dû depuis le retour en build (ou depuis
            # la levée d'une retenue qui l'a suivi). La ligne dit que c'est le
            # porteur qui porte le correctif, pas un avis bloquant.
            since = returned
            extra = {}
            if lifted is not None and lifted > float(since):
                extra["hold_released_ts"] = round(lifted, 3)
                since = lifted
            out.append(_row(step, since, now=now, critical=critical,
                            returned=True, **extra))

    handover = handover_ts(item, events)
    if handover is not None and state not in lifecycle.COMPLETED:
        remaining = HANDOVER_GRACE_S - (now - handover)
        if 0 < remaining <= HANDOVER_GRACE_S:
            for row in out:
                if int(row.get("level") or 0) < 1 or row.get("reviewer"):
                    continue
                # #2217 : le retard a couru avant la prise en charge ; le
                # nouveau porteur n'a pas à recevoir une demande de
                # réassignation aussitôt. La mesure (elapsed_s, target_s)
                # reste lisible, l'escalade reprend après la grâce.
                row["handover_grace_s"] = int(remaining)
                row["level"] = 0
                row["targets"] = ()
                row["overdue_s"] = 0

    return out


def breaches(rows: Iterable[dict]) -> list:
    """Les lignes en dépassement (niveau ≥ 1), les plus graves d'abord."""
    out = [r for r in rows if int(r.get("level") or 0) >= 1]
    out.sort(key=lambda r: (-int(r["level"]), -int(r["overdue_s"])))
    return out

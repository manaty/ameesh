# SPDX-License-Identifier: AGPL-3.0-only
"""#11700 : réveiller les lots au retour de leur hôte drainé.

#11699 range en fenêtre datée (`hold_host_drained`) un hold qui nomme
exactement un hôte du registre aux prises fermées ; l'échéance est le réveil
armé du lot, sinon « le retour de l'hôte ». Ce module tient cette échéance :
quand l'hôte rouvre ses prises, le lot reçoit un réveil programmé échu
(`work.schedule_wake`), que l'exécuteur de l'assigné délivre comme tout
rendez-vous (#2466 : bail, report sur geste humain #8285).

Un lot est réveillé pour un retour seulement si :

* l'hôte a rouvert ses prises (`returning` prises ouvertes, ou `available`)
  depuis moins de `RETURN_WAKE_WINDOW_S` (`updated_ts` de la ligne) ;
* l'un de ses holds actifs (#3219) nomme l'hôte par son nom exact du registre
  (pas d'alias : `AG1` ne vaut pas `ameesh-agents-1`, même lecture que
  #11699) ;
* ce hold a été posé pendant la fermeture : après la demande de drain de la
  vague (`requested_ts`) et avant la réouverture. Un hold posé hôte ouvert,
  ou après le retour, ne concerne pas ce retour ;
* le lot a un assigné et n'est pas livré (#10410) ;
* aucun réveil n'a déjà été posé pour ce retour : la ligne `wake:` porte
  `host <hôte> returned (generation <g>)`, marqueur relu à chaque passe.

La passe s'exécute dans `host_release.once`, sous le verrou par hôte du
balayage : un hôte `returning` est balayé par tous les exécuteurs, un hôte
`available` par le sien (revenu, il tourne). Elle ne lit les holds que si un
retour récent existe ; un hôte fermé, perdu ou jamais drainé ne lit rien.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable, Mapping

from . import storage
from . import work_lifecycle as lifecycle

#: au-delà, un retour n'est plus relu (le marqueur garde l'idempotence dedans)
RETURN_WAKE_WINDOW_S = 3600.0
#: texte du réveil, aussi marqueur d'idempotence (une fois par vague)
MARK = "host %s returned (generation %s)"


def names_host(text: Any, host: str) -> bool:
    """Le texte nomme-t-il `host` par son nom exact ? Même bornes que #11699 :
    `ameesh-agents-1` ne se lit ni dans `ameesh-agents-10` ni dans
    `ameesh-agents-1.example`, mais se lit avant une ponctuation finale."""
    if not host:
        return False
    return re.search(r"(?<![\w.-])%s(?![\w-]|\.\w)" % re.escape(host),
                     str(text or "")) is not None


def returned(control: Mapping[str, Any] | None, *, now: float) -> dict | None:
    """La vague close d'un hôte revenu récemment, ou None.

    Rend `{host, generation, closed_ts, reopened_ts}` : la fermeture court de
    `requested_ts` (posé à chaque drain) à la réouverture (`updated_ts`, la
    dernière écriture du cycle de vie, qui suit l'ouverture des prises)."""
    if not control:
        return None
    mode = str(control.get("mode") or "")
    if not (mode == "available"
            or (mode == "returning" and control.get("claims_open"))):
        return None
    closed_ts, reopened_ts = control.get("requested_ts"), control.get("updated_ts")
    if closed_ts is None or reopened_ts is None:
        return None
    if now - float(reopened_ts) > RETURN_WAKE_WINDOW_S:
        return None
    return {"host": str(control.get("host") or ""),
            "generation": control.get("generation"),
            "closed_ts": float(closed_ts), "reopened_ts": float(reopened_ts)}


def concerned(episode: Mapping[str, Any], lots: Iterable[Mapping[str, Any]],
              holds: Mapping[int, Mapping[str, Mapping[str, Any]]]) -> list[dict]:
    """Les lots à réveiller pour ce retour (fonction pure).

    `lots` : lignes ouvertes `{id, state, assignee}` ; `holds` : la lecture
    `planned_waits.active_holds`. Un lot sort une fois, avec le hold le plus
    ancien qui le qualifie (l'auteur cité dans le réveil)."""
    host = episode["host"]
    out = []
    for lot in lots:
        ident = int(lot["id"])
        if not lot.get("assignee") or lot.get("state") in lifecycle.COMPLETED \
                or lot.get("legacy_state") in lifecycle.COMPLETED:
            continue
        matching = [
            hold for hold in (holds.get(ident) or {}).values()
            if names_host(hold.get("note"), host)
            and hold.get("since") is not None
            and episode["closed_ts"] <= float(hold["since"])
            <= episode["reopened_ts"]]
        if matching:
            first = min(matching, key=lambda hold: float(hold["since"]))
            out.append({"lot": ident, "assignee": lot["assignee"],
                        "hold_by": first.get("by"), "note": first.get("note")})
    return out


def _already_woken(db, lot: int, marker: str) -> bool:
    return any(marker in str(event.get("note") or "")
               for event in storage.of(db).work.events(int(lot), 200))


def wake_for_host(db, host: str, *, now: float | None = None,
                  actor: str = "ameesh", cfg=None) -> list[dict]:
    """Arme le réveil échu des lots qui attendaient le retour de `host`.

    Rend les réveils posés (`{lot, assignee, hold_by, note}`). L'appelant
    tient le verrou de balayage de l'hôte ; le marqueur couvre une passe
    concurrente hors verrou (au pire une ligne en double, jamais un réveil
    perdu)."""
    from . import planned_waits, work as work_mod
    now = time.time() if now is None else float(now)
    store = storage.of(db)
    episode = returned(store.host_lifecycle.get(host), now=now)
    if episode is None:
        return []
    lots = [row for row in store.operations.open_lots_activity(None) or ()
            if row.get("assignee")]
    if not lots:
        return []
    events = store.progress.lot_hold_events(
        [int(row["id"]) for row in lots], planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    marker = MARK % (episode["host"], episode["generation"])
    woken = []
    for row in concerned(episode, lots, holds):
        if _already_woken(db, row["lot"], marker):
            continue
        try:
            work_mod.schedule_wake(
                db, row["lot"], now, actor=actor,
                text="%s; hold of %s was waiting for it" % (
                    marker, row["hold_by"] or "unknown author"))
        except work_mod.WorkError:
            continue  # lot fermé ou changé entre-temps : rien à réveiller
        woken.append(row)
    return woken

# SPDX-License-Identifier: AGPL-3.0-only
"""#11700 : réveiller les lots au retour de leur hôte drainé.

#11699 range en fenêtre datée (`hold_host_drained`) un hold qui nomme
exactement un hôte du registre aux prises fermées ; l'échéance est le réveil
armé du lot, sinon « le retour de l'hôte ». Ce module tient cette échéance :
quand l'hôte rouvre ses prises, l'assigné du lot reçoit un courrier `event`
lié au lot, qui ouvre un tour selon sa politique de réveil (#7632).

Le réveil programmé du lot (`wake_at`, #2466) n'est jamais touché : un
rendez-vous futur armé par le pilote ou l'assigné reste dû à son échéance, le
retour de l'hôte ajoute son propre réveil (revue B de #11700). Le courrier
porte une clé d'idempotence par (hôte, génération, lot) : deux passes
concurrentes ne déposent qu'un message.

Un lot est réveillé pour un retour seulement si :

* l'hôte a rouvert ses prises (`returning` prises ouvertes, ou `available`)
  et l'événement `host.claims_reopened` de sa génération, écrit dans la
  transaction même de la réouverture, date de moins de
  `RETURN_WAKE_WINDOW_S`. `updated_ts` n'en est pas une preuve : d'autres
  écritures du cycle de vie le déplacent après la réouverture ;
* l'un de ses holds actifs (#3219) nomme l'hôte par son nom exact du registre
  (pas d'alias : `AG1` ne vaut pas `ameesh-agents-1`, même lecture que
  #11699) ;
* ce hold a été posé pendant la fermeture : après la demande de drain de la
  vague (`requested_ts`) et avant la réouverture. Un hold posé hôte ouvert,
  ou après le retour, ne concerne pas ce retour ;
* le lot a un assigné et n'est pas livré (#10410) ;
* la note `host return: host <hôte> returned (generation <g>)` n'est pas
  déjà au journal du lot (marqueur relu à chaque passe).

La passe s'exécute dans `host_release.once`, sous le verrou par hôte du
balayage : un hôte `returning` est balayé par tous les exécuteurs, un hôte
`available` par le sien (revenu, il tourne). Elle ne lit les holds que si un
retour récent existe, une fois par vague (`host.return_woken`) ; un hôte
fermé, perdu ou jamais drainé ne lit rien. #11700 (revue B) : un hôte rouvert
directement en `available` (`reconcile_loss`, hôte médié sans exécuteur
propre) est servi après la boucle de `once`, hors verrou.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable, Mapping

from . import storage
from . import work_lifecycle as lifecycle

#: au-delà, un retour n'est plus relu (le marqueur garde l'idempotence dedans)
RETURN_WAKE_WINDOW_S = 3600.0
#: événement écrit par le stockage à chaque réouverture des prises
REOPENED_EVENT = "host.claims_reopened"
#: une vague servie : ses holds qualifiants, posés avant la réouverture, ont
#: tous été lus ; les passes suivantes ne relisent plus les lots ouverts
DONE_EVENT = "host.return_woken"
#: marqueur d'idempotence au journal du lot (une fois par vague)
MARK = "host %s returned (generation %s)"


def names_host(text: Any, host: str) -> bool:
    """Le texte nomme-t-il `host` par son nom exact ? Même bornes que #11699 :
    `ameesh-agents-1` ne se lit ni dans `ameesh-agents-10` ni dans
    `ameesh-agents-1.example`, mais se lit avant une ponctuation finale."""
    if not host:
        return False
    return re.search(r"(?<![\w.-])%s(?![\w-]|\.\w)" % re.escape(host),
                     str(text or "")) is not None


def returned(control: Mapping[str, Any] | None,
             reopened: Iterable[Mapping[str, Any]], *, now: float) -> dict | None:
    """La vague close d'un hôte revenu récemment, ou None.

    `reopened` : les événements `host.claims_reopened` de l'hôte. Rend
    `{host, generation, closed_ts, reopened_ts}` : la fermeture court de
    `requested_ts` (posé à chaque drain) à la première réouverture de la
    génération courante."""
    if not control:
        return None
    mode = str(control.get("mode") or "")
    if not (mode == "available"
            or (mode == "returning" and control.get("claims_open"))):
        return None
    closed_ts, generation = control.get("requested_ts"), control.get("generation")
    if closed_ts is None or generation is None:
        return None
    stamps = [float(event["ts"]) for event in reopened or ()
              if event.get("ts") is not None
              and (event.get("data") or {}).get("generation") == generation
              and float(event["ts"]) >= float(closed_ts)]
    if not stamps:
        return None
    reopened_ts = min(stamps)
    if now - reopened_ts > RETURN_WAKE_WINDOW_S:
        return None
    return {"host": str(control.get("host") or ""), "generation": generation,
            "closed_ts": float(closed_ts), "reopened_ts": reopened_ts}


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
                        "title": lot.get("title") or "",
                        "hold_by": first.get("by"), "note": first.get("note")})
    return out


def _already_woken(db, lot: int, marker: str) -> bool:
    return any(marker in str(event.get("note") or "")
               for event in storage.of(db).work.events(int(lot), 200))


def wake_for_host(db, host: str, *, now: float | None = None,
                  actor: str = "ameesh", cfg=None) -> list[dict]:
    """Réveille les assignés des lots qui attendaient le retour de `host`.

    Rend les réveils envoyés (`{lot, assignee, hold_by, note, message_id}`).
    L'appelant tient le verrou de balayage de l'hôte ; hors verrou, la clé
    d'idempotence du courrier garde un seul message par lot et par vague."""
    from . import mail, planned_waits, work as work_mod
    now = time.time() if now is None else float(now)
    store = storage.of(db)
    control = store.host_lifecycle.get(host)
    if not control or control.get("requested_ts") is None:
        return []
    episode = returned(
        control, store.events.recent_type(REOPENED_EVENT, 2, 20,
                                          object="host:" + host),
        now=now)
    if episode is None:
        return []
    done = store.events.recent_type(DONE_EVENT, 2, 20, object="host:" + host)
    if any((event.get("data") or {}).get("generation") == episode["generation"]
           and float(event.get("ts") or 0.0) >= episode["reopened_ts"]
           for event in done):
        return []
    # Revue B : un hold qualifiant (posé avant la réouverture) a pour date le
    # début de sa transaction (`created_at` = now()). Tant qu'une transaction
    # commencée avant la réouverture reste ouverte, un tel hold peut encore
    # être commité après nos lectures : la vague n'est pas close, la passe
    # suivante relit (reprises idempotentes). Lu AVANT les lots et holds :
    # les lectures qui suivent voient tout ce qui l'a précédé.
    settled = store.host_lifecycle.transactions_open_since(
        episode["reopened_ts"]) is False
    lots = [row for row in store.operations.open_lots_activity(None) or ()
            if row.get("assignee")]
    if not lots:
        if settled:
            _served(store, episode, 0)
        return []
    events = store.progress.lot_hold_events(
        [int(row["id"]) for row in lots], planned_waits.HOLD_NOTE_PATTERNS)
    holds = planned_waits.active_holds(db, events, cfg=cfg)
    marker = MARK % (episode["host"], episode["generation"])
    woken = []
    for row in concerned(episode, lots, holds):
        if _already_woken(db, row["lot"], marker):
            continue
        by = row["hold_by"] or "unknown author"
        body = ("Lot #%d \"%s\": %s has reopened its claims; the hold of %s "
                "was waiting for it. Resume the lot or lift the hold. Any "
                "scheduled wake of the lot is kept."
                % (row["lot"], row["title"], episode["host"], by))
        try:
            row["message_id"] = mail.send(
                db, work_mod.SYSTEM_SENDER, row["assignee"], body, kind="event",
                work_item_id=str(row["lot"]),
                idempotency_key="host-return-wake:%s:%s:%d" % (
                    episode["host"], episode["generation"], row["lot"]),
                payload={"host_return_wake": {
                    "lot": row["lot"], "host": episode["host"],
                    "generation": episode["generation"], "hold_by": by,
                    "reopened_ts": episode["reopened_ts"]}})
            work_mod.note(db, row["lot"],
                          "host return: %s; hold of %s was waiting for it, "
                          "%s woken" % (marker, by, row["assignee"]),
                          actor=actor)
        except (work_mod.WorkError, ValueError):
            # lot fermé ou changé entre-temps ; la vague reste ouverte, la
            # passe suivante réessaie (revue B : jamais clos sur un saut)
            settled = False
            continue
        woken.append(row)
    # Close seulement si la lecture était complète et que chaque lot
    # qualifiant vu a son courrier : une erreur inattendue lève avant, et une
    # passe concurrente ne clôt que ce qu'elle a elle-même assuré (le courrier
    # idempotent précède la note-marqueur).
    if settled:
        _served(store, episode, len(woken))
    return woken


def _served(store, episode, woken: int) -> None:
    """La vague est servie : un hold posé après la réouverture ne la concerne
    pas, et aucune transaction antérieure ne restait ouverte à la lecture ;
    aucune passe suivante n'a donc de lot à lire pour elle."""
    store.events.record(DONE_EVENT, "host:" + episode["host"], None, {
        "generation": episode["generation"],
        "reopened_ts": episode["reopened_ts"], "woken": woken})

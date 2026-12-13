# SPDX-License-Identifier: AGPL-3.0-only
"""#10172 : la relecture d'une famille en pénurie dépasse le plafond d'allure.

Décision owner #249994 option a (signée le 2026-12-10) : « Quand au moins 3
lots attendent un avis d'une famille dont tous les comptes sont retenus par
l'allure seule, les tours de relecture de cette famille (désignés au gel,
aucun tour d'auteur) peuvent dépasser le plafond d'allure, jamais le plafond
dur ni l'overage. Compteur journalisé ; l'auditeur le revoit dans 7 jours.
Aucune dépense nouvelle : le quota du forfait est seulement consommé plus
tôt. »

Trois pièces, toutes déterministes :

* **la marque** (`PACE_ONLY_MARK`) : `accounts.choose` l'ajoute à la raison
  de pause quand TOUS les comptes du harnais de l'agent sont retenus par leur
  seul plafond d'allure (ni plafond fixe, ni organisation, ni overage, ni
  relevé douteux, ni compte malade). Le registre la porte dans
  `status_text` ; un autre hôte la lit sans voir les comptes ;
* **la pénurie** (`starved`) : une famille est en pénurie quand aucun de ses
  relecteurs n'est disponible, que chacun de ceux qui la retiennent porte la
  marque, et qu'au moins `MIN_LOTS` lots à valider attendent son avis —
  siège manquant (`review_family_paused.blocked`) ou avis dû par un relecteur
  de cette famille en pause d'allure seule ;
* **le tour** : l'exécuteur d'un relecteur ainsi retenu ne sert, sous un
  compte choisi sans le rythme (`accounts.choose(paced=False)`, les règles
  absolues de L226b tiennent), QUE les demandes de relecture des lots où il
  est désigné ; chaque tour est journalisé (`JOURNAL_ACTION`) : le compteur
  que l'auditeur revoit au plus tard le `REVIEW_BY`.
"""
from __future__ import annotations

import time
from typing import Iterable, Mapping, Optional

from . import budget, review_designation as rd

#: la décision owner qui fonde l'exception
DECISION = "#249994"
#: marque finale d'une raison de pause « allure seule » (`accounts.choose`)
PACE_ONLY_MARK = "[pace only]"
#: « au moins 3 lots attendent un avis »
MIN_LOTS = 3
#: l'action du journal d'activité qui compte chaque tour en dépassement
JOURNAL_ACTION = "review_pace_relief"
#: revue de l'auditeur : 7 jours après la décision (10/12)
REVIEW_BY = "2026-12-17"
#: la pénurie est relue au plus toutes les `CACHE_S` secondes par processus :
#: elle lit le journal des lots à valider, pas à chaque sondage de l'exécuteur
CACHE_S = 120.0

_cache: dict = {}


def is_pace_only(text: str) -> bool:
    """`status_text` d'une pause budget dont la raison porte la marque.

    La fenêtre courte (#3876) n'en est pas une : elle reste disponible
    d'elle-même. Une pause sans la marque (plafond fixe, overage, compte
    malade, relevé incomplet) ne l'est jamais."""
    text = str(text or "").strip()
    if not text.lower().startswith(budget.PAUSE_PREFIX.strip().lower()):
        return False
    if rd.is_short_window_pause(text):
        return False
    return text.endswith(PACE_ONLY_MARK)


def pace_only_row(row: Mapping) -> bool:
    """Une ligne du registre retenue par l'allure seule, et rien d'autre.

    Hors l'état de pause budget lui-même, la ligne doit être un relecteur
    disponible : ni arrêtée, ni en pause opérateur, ni sur un hôte fermé
    (`rd.is_available` sur la ligne « reprise »)."""
    row = dict(row or {})
    if str(row.get("status") or "").strip().lower() != "blocked":
        return False
    if not is_pace_only(row.get("status_text")):
        return False
    return rd.is_available(dict(row, status="idle", status_text=""))


def _reviewer(row: Mapping) -> bool:
    """Un relecteur possible (fiche), quel que soit son état : un agent
    éphémère, retiré ou sans capacité de relecture ne pèse pas sur la
    pénurie de sa famille."""
    if rd.is_ephemeral(row) or rd.is_retired(row):
        return False
    return bool(rd.reviewer_eligibility(row)[0])


def _awaited(designation: Mapping, listing, *, project: str, families, now: float,
             pilot: str, closed_hosts, by_name: Mapping, family_of: Mapping) -> set:
    """Les familles dont ce lot attend un avis, retenues par l'allure seule."""
    from . import review_family_paused
    out = set()
    for pause in review_family_paused.blocked(
            designation, listing, project=project, families=families, now=now,
            pilot=pilot, closed_hosts=closed_hosts):
        names = [p.get("name") for p in pause.get("pauses") or ()]
        if names and all(pace_only_row(by_name.get(name) or {}) for name in names):
            out.add(pause["family"])
    for pending in designation.get("pending") or ():
        name = str((pending.get("name") if isinstance(pending, Mapping)
                    else pending) or "").strip()
        row = by_name.get(name)
        if row is not None and pace_only_row(row) and family_of.get(name):
            out.add(family_of[name])
    return out


def compute(items, milestones, events, listing, *, families, now: float,
            pilots: Optional[Mapping] = None, closed_hosts: Iterable[str] = ()) -> dict:
    """`{famille: [lots]}` des familles en pénurie (calcul pur).

    `items` : lots ouverts (seuls ceux à valider comptent) ; `milestones` et
    `events` : leurs jalons et journal. Une famille dont un relecteur est
    disponible n'est jamais en pénurie (il sera désigné) ; une famille dont
    un relecteur est retenu par autre chose que l'allure non plus : le doute
    garde le rythme."""
    from . import debit, work_lifecycle as lifecycle
    closed = {str(h).strip() for h in closed_hosts or () if str(h).strip()}
    by_name = {str(row.get("name") or "").strip(): row for row in listing}
    family_of = {name: rd.live_family(row, families=families)
                 for name, row in by_name.items() if name}
    agent_families = {name.casefold(): family for name, family in family_of.items()}
    ms: dict = {}
    ev: dict = {}
    for row in milestones:
        ms.setdefault(int(row["work_item_id"]), []).append(row)
    for row in events:
        event = dict(row)
        event.setdefault("at_ts", event.get("created_ts"))
        ev.setdefault(int(row["work_item_id"]), []).append(event)
    lots: dict = {}
    for item in items:
        if item.get("state") and item["state"] not in lifecycle.TO_VALIDATE:
            continue
        ident = int(item["id"])
        designation = debit.designations(ms.get(ident, []), ev.get(ident, []),
                                          agent_families=agent_families)
        if not designation.get("freeze"):
            continue
        project = item.get("app") or ""
        for family in _awaited(designation, listing, project=project,
                               families=families, now=now,
                               pilot=(pilots or {}).get(project) or "",
                               closed_hosts=closed, by_name=by_name,
                               family_of=family_of):
            lots.setdefault(family, []).append(ident)
    out = {}
    for family, held in lots.items():
        rows = [row for name, row in by_name.items()
                if family_of.get(name) == family and _reviewer(row)
                and str(row.get("host") or "").strip() not in closed]
        if any(rd.is_available(row, closed_hosts=closed) for row in rows):
            continue
        # B ameesh-dev3 (gel #53039) : toute ligne indisponible de la famille
        # doit l'être par l'allure seule — pause budget non marquée, blocage
        # d'authentification, de comptes ou d'hôte, arrêt : le doute garde le
        # rythme (comme `review_family_paused.blocked` pour un arrêt)
        if not rows or not all(pace_only_row(row) for row in rows):
            continue
        if len(set(held)) >= MIN_LOTS:
            out[family] = sorted(set(held))
    return out


def starved(cfg, db, *, now: Optional[float] = None, fresh: bool = False) -> dict:
    """`{famille: [lots]}` lu en base, mis en cache `CACHE_S` secondes.

    Le cache ne vaut que pour le choix et la désignation : au moment d'ouvrir
    un tour d'exception, l'exécuteur relit avec `fresh=True` — une pénurie
    terminée depuis moins de `CACHE_S` ne prolonge pas la dérogation d'allure
    (#10231). Une lecture impossible ne prouve aucune pénurie : `{}` (le
    rythme tient)."""
    from . import mechanics, review_family_paused, storage
    now = time.time() if now is None else float(now)
    key = id(db)
    hit = _cache.get(key)
    if not fresh and hit is not None and now - hit[0] < CACHE_S:
        return hit[1]
    try:
        families = mechanics.configured(cfg).families
        st = storage.of(db)
        listing = st.operations.listing()
        items = [row for row in st.operations.open_lots_activity(None)]
        from . import work_lifecycle as lifecycle
        ids = [int(row["id"]) for row in items
               if row.get("state") in lifecycle.TO_VALIDATE]
        if not ids:
            result: dict = {}
        else:
            pilots, closed = review_family_paused.exclusions(
                cfg, db, [row.get("app") or "" for row in items], listing)
            result = compute(items, st.progress.lot_milestones(ids),
                             st.progress.lot_events(ids), listing,
                             families=families, now=now, pilots=pilots,
                             closed_hosts=closed)
    except Exception:  # noqa: BLE001 - doute : aucune exception au rythme
        result = {}
    _cache[key] = (now, result)
    return result


def review_lots(db, agent: str) -> set:
    """Les lots où `agent` doit encore un avis sur la tête gelée."""
    from . import review_designation_activation as activation
    try:
        return {int(row["lot"]) for row in activation.pending_reviews(db, agent)}
    except Exception:  # noqa: BLE001 - illisible : aucun tour d'exception
        return set()


def is_review_request(row: Mapping) -> bool:
    """Une demande de relecture (désignation au gel), jamais un autre courrier."""
    from . import mail
    if str((row or {}).get("kind") or "") != "request":
        return False
    payload = mail.message_payload(row)
    return isinstance(payload, dict) and (
        "review_designation" in payload or "review_request" in payload)


def message_lot(row: Mapping) -> Optional[int]:
    for key in ("work_item_id", "lot"):
        value = (row or {}).get(key)
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    from . import mail
    payload = mail.message_payload(row)
    for key in ("lot", "work_item_id"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def eligible_messages(messages, lots: set) -> list:
    """Les demandes de relecture des lots où l'agent est désigné, seules."""
    return [m for m in messages or ()
            if is_review_request(m) and message_lot(m) in lots]


def journal_meta(*, agent: str, family: str, account: str, lots, reason: str) -> dict:
    """La ligne du compteur (une par tour en dépassement)."""
    return {"action": JOURNAL_ACTION, "decision": DECISION, "agent": agent,
            "family": family, "account": account or "",
            "lots": sorted(int(lot) for lot in lots), "held": reason,
            "review_by": REVIEW_BY}

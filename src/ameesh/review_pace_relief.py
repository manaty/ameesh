# SPDX-License-Identifier: AGPL-3.0-only
"""#10172 : la relecture d'une famille en pénurie dépasse le plafond d'allure.

Décision owner #249994 option a (signée le 2026-12-10) : « Quand au moins 3
lots attendent un avis d'une famille dont tous les comptes sont retenus par
l'allure seule, les tours de relecture de cette famille (désignés au gel,
aucun tour d'auteur) peuvent dépasser le plafond d'allure, jamais le plafond
dur ni l'overage. Compteur journalisé ; l'auditeur le revoit dans 7 jours.
Aucune dépense nouvelle : le quota du forfait est seulement consommé plus
tôt. »

Quatre pièces, toutes déterministes :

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
  que l'auditeur revoit au plus tard le `REVIEW_BY` ;
* **les refus** (#10749) : une pénurie évaluée puis refusée pour un autre
  motif que l'allure (plafond dur, crédits fournisseur épuisés, blocage
  d'authentification, arrêt, hôte fermé...) ou parce qu'elle n'atteint pas
  `MIN_LOTS` est journalisée sous `REFUSED_ACTION`, une fois par
  `(famille, motif)` et par fenêtre (`REFUSED_WINDOW_S`). Le compteur dit
  ainsi combien de fois la règle a été évaluée et pourquoi elle n'a pas joué,
  pour la prochaine revue de la décision (`NEXT_REVIEW_BY`).
"""
from __future__ import annotations

import json
import os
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
#: la revue suivante de la décision (#10749), au plus tard le 17/01/2027
NEXT_REVIEW_BY = "2027-01-17"
#: l'action du journal d'activité qui compte chaque pénurie évaluée et refusée
REFUSED_ACTION = "review_pace_relief_refused"
#: une note de refus au plus par `(famille, motif)` et par fenêtre de 6 h
REFUSED_WINDOW_S = 6 * 3600.0
#: la pénurie est relue au plus toutes les `CACHE_S` secondes par processus :
#: elle lit le journal des lots à valider, pas à chaque sondage de l'exécuteur
CACHE_S = 120.0

_cache: dict = {}
#: repli mémoire du dédoublonnage des refus quand `state_dir` est absent/illisible
_refused_seen: dict = {}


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


def _shortage_families(designation: Mapping, listing, *, project: str, families,
                       now: float, pilot: str, closed_hosts, by_name: Mapping,
                       family_of: Mapping) -> set:
    """Les familles dont ce lot attend un avis sans relecteur disponible, quel
    que soit le motif de la retenue (allure, plafond dur, crédits épuisés,
    authentification, arrêt, hôte fermé...).

    Sert seulement au compteur des refus (#10749) : la pénurie qui ouvre le
    tour d'exception reste celle, stricte, de `_awaited`."""
    if not designation.get("freeze"):
        return set()
    try:
        shortfall = int(designation.get("shortfall") or 0)
    except (TypeError, ValueError):
        shortfall = 0
    if shortfall <= 0:
        return set()
    from . import review_family_paused
    out = set()
    for pause in review_family_paused.blocked(
            designation, listing, project=project, families=families, now=now,
            pilot=pilot, closed_hosts=closed_hosts, credits=True):
        out.add(pause["family"])
    seated = set()
    for pending in designation.get("pending") or ():
        name = str((pending.get("name") if isinstance(pending, Mapping)
                    else pending) or "").strip()
        if not name:
            continue
        family = family_of.get(name)
        if family:
            seated.add(family)
            row = by_name.get(name)
            if row is not None and not rd.is_available(row, closed_hosts=closed_hosts):
                out.add(family)
    authors = {str(value).strip().lower()
               for value in designation.get("author_families") or () if str(value).strip()}
    acquired = {str(value).strip().lower()
                for value in designation.get("acquired_families") or () if str(value).strip()}
    excluded = authors | acquired | seated
    wanted = {str(value).strip().lower() for value in families or () if str(value).strip()}
    grouped: dict = {}
    for candidate in rd.candidates_from_registry(
            listing, project=project, families=families, closed_hosts=closed_hosts):
        name = str(candidate.name or "").strip()
        family = str(candidate.family or "").strip().lower()
        if (not name or not family or name == pilot or family in excluded
                or family not in wanted):
            continue
        grouped.setdefault(family, []).append(candidate)
    for family, rows in grouped.items():
        if not any(candidate.available for candidate in rows):
            out.add(family)
    return out


def hold_reason(row: Mapping, *, closed_hosts: Iterable[str] = ()) -> str:
    """Le motif court d'une ligne indisponible, `pace_only` si seule l'allure
    la retient ; '' si la ligne est disponible."""
    row = dict(row or {})
    closed = {str(host).strip() for host in closed_hosts or () if str(host).strip()}
    if str(row.get("host") or "").strip() in closed:
        return "host_closed"
    if row.get("operator_paused"):
        return "operator_paused"
    if row.get("review_hold"):
        return "review_hold"
    if pace_only_row(row):
        return "pace_only"
    status = str(row.get("status") or "").strip().lower()
    if status in ("dead", "stopped", "paused", "external"):
        return status
    text = str(row.get("status_text") or "").strip()
    lowered = text.lower()
    from . import provider_credits
    if provider_credits.is_held(text):
        return provider_credits.REASON
    if lowered.startswith(rd.AUTH_BLOCKED_PREFIX):
        return "auth_blocked"
    if lowered.startswith(budget.PAUSE_PREFIX.strip().lower()):
        if rd.is_short_window_pause(text):
            return "short_window"
        if any(marker in lowered for marker in (
                "overage cap", "account cap", "organization cap",
                "in overage", "hard cap")):
            return "hard_cap"
        if "summary margin" in lowered:
            return "summary_margin"
        return "budget_pause"
    if lowered.startswith("accounts :"):
        return "accounts_blocked"
    if lowered.startswith("paused"):
        return "operator_paused"
    if lowered.startswith("hôte non prêt") or lowered.startswith("host "):
        return "host_not_ready"
    if not rd.is_available(row, closed_hosts=closed):
        return "unavailable"
    return ""


def compute_report(items, milestones, events, listing, *, families, now: float,
                   pilots: Optional[Mapping] = None,
                   closed_hosts: Iterable[str] = ()) -> dict:
    """`{"starved": {famille: [lots]}, "refused": {famille: {reason, lots}}}`.

    `starved` est la pénurie qui ouvre le tour d'exception (inchangée) ;
    `refused` nomme les pénuries évaluées puis refusées et leur motif :
    `below_min_lots` quand seule l'allure retient mais trop peu de lots,
    sinon le ou les motifs non-allure des relecteurs retenus. Une famille dont
    un relecteur est disponible n'est jamais comptée."""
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
    shortages: dict = {}
    for item in items:
        if item.get("state") and item["state"] not in lifecycle.TO_VALIDATE:
            continue
        ident = int(item["id"])
        designation = debit.designations(ms.get(ident, []), ev.get(ident, []),
                                          agent_families=agent_families)
        if not designation.get("freeze"):
            continue
        project = item.get("app") or ""
        pilot = (pilots or {}).get(project) or ""
        for family in _awaited(designation, listing, project=project,
                               families=families, now=now, pilot=pilot,
                               closed_hosts=closed, by_name=by_name,
                               family_of=family_of):
            lots.setdefault(family, []).append(ident)
        for family in _shortage_families(
                designation, listing, project=project, families=families,
                now=now, pilot=pilot, closed_hosts=closed,
                by_name=by_name, family_of=family_of):
            shortages.setdefault(family, []).append(ident)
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
    refused = {}
    for family in sorted(set(shortages) | set(lots)):
        if family in out:
            continue
        held = sorted(set(shortages.get(family) or ()) | set(lots.get(family) or ()))
        if not held:
            continue
        open_rows = [row for name, row in by_name.items()
                     if family_of.get(name) == family and _reviewer(row)
                     and str(row.get("host") or "").strip() not in closed]
        if any(rd.is_available(row, closed_hosts=closed) for row in open_rows):
            continue
        all_rows = [row for name, row in by_name.items()
                    if family_of.get(name) == family and _reviewer(row)]
        if not all_rows:
            continue
        if not open_rows:
            reason = "host_closed"
        else:
            reasons = sorted({
                hold_reason(row, closed_hosts=closed) for row in open_rows
                if not pace_only_row(row)} - {""})
            if reasons:
                reason = "+".join(reasons)
            elif len(held) < MIN_LOTS:
                reason = "below_min_lots"
            else:
                continue
        refused[family] = {"reason": reason, "lots": held}
    return {"starved": out, "refused": refused}


def compute(items, milestones, events, listing, *, families, now: float,
            pilots: Optional[Mapping] = None, closed_hosts: Iterable[str] = ()) -> dict:
    """`{famille: [lots]}` des familles en pénurie (calcul pur).

    `items` : lots ouverts (seuls ceux à valider comptent) ; `milestones` et
    `events` : leurs jalons et journal. Une famille dont un relecteur est
    disponible n'est jamais en pénurie (il sera désigné) ; une famille dont
    un relecteur est retenu par autre chose que l'allure non plus : le doute
    garde le rythme. Les refus évalués sont dans `compute_report`."""
    return compute_report(items, milestones, events, listing, families=families,
                          now=now, pilots=pilots,
                          closed_hosts=closed_hosts)["starved"]


def refusal_window(now: float) -> float:
    """Le début de la fenêtre de dédoublonnage du compteur des refus."""
    return int(float(now) // REFUSED_WINDOW_S) * REFUSED_WINDOW_S


def _claim_window(cfg, key: str, window: float) -> bool:
    """Réserve `(famille, motif)` pour cette fenêtre ; faux si déjà réservé.

    L'état vit sous `cfg.state_dir` (verrou de fichier) pour que plusieurs
    processus du même hôte n'écrivent qu'une note par fenêtre ; sans état
    local, un repli mémoire suffit à la même garantie dans le processus."""
    state_dir = str(getattr(cfg, "state_dir", "") or "")
    if state_dir:
        path = os.path.join(state_dir, "review-pace-relief-refused.json")
        try:
            os.makedirs(state_dir, exist_ok=True)
            import fcntl
            with open(path + ".lock", "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    with open(path, encoding="utf-8") as fh:
                        state = json.load(fh)
                    if not isinstance(state, dict):
                        state = {}
                except (OSError, ValueError):
                    state = {}
                if state.get(key) == window:
                    return False
                horizon = 7 * 86400.0
                state = {name: value for name, value in state.items()
                         if isinstance(value, (int, float))
                         and window - float(value) < horizon}
                state[key] = window
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                return True
        except Exception:  # noqa: BLE001 - repli mémoire, le fil reste écrit
            pass
    seen = _refused_seen.setdefault(state_dir, {})
    if seen.get(key) == window:
        return False
    seen[key] = window
    return True


def refusal_meta(*, family: str, reason: str, lots, window_start: float) -> dict:
    """La ligne du compteur des refus (famille, motif, nombre de lots)."""
    ordered = sorted({int(lot) for lot in lots})
    return {"action": REFUSED_ACTION, "decision": DECISION,
            "family": family, "reason": reason, "motif": reason,
            "lots": ordered, "count": len(ordered),
            "window_start": int(window_start), "window_s": int(REFUSED_WINDOW_S),
            "review_by": NEXT_REVIEW_BY}


def record_refusals(cfg, db, refused: Mapping, *, now: float) -> list:
    """Journalise les pénuries évaluées puis refusées, une fois par
    `(famille, motif)` et par fenêtre. Ne lève jamais : le rythme tient."""
    from . import fil
    written: list = []
    window = refusal_window(now)
    for family in sorted(refused or ()):
        entry = dict((refused or {}).get(family) or {})
        reason = str(entry.get("reason") or "").strip()
        lots = sorted({int(lot) for lot in entry.get("lots") or ()})
        if not reason or not lots:
            continue
        if not _claim_window(cfg, "%s|%s" % (family, reason), window):
            continue
        meta = refusal_meta(family=family, reason=reason, lots=lots,
                            window_start=window)
        text = ("Review pace relief refused (owner decision %s a): family %s "
                "short of reviewers on %d lot(s) %s; reason: %s; the pace "
                "rhythm holds. Counter deduplicated per (family, reason) and "
                "%d h window from %s; next review by %s."
                % (DECISION, family, len(lots),
                   ", ".join("#%d" % lot for lot in lots), reason,
                   int(REFUSED_WINDOW_S // 3600),
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(window)),
                   NEXT_REVIEW_BY))
        try:
            fil.record(cfg, db, sender="ameesh", recipients=[], text=text,
                       meta=meta)
            written.append(family)
        except Exception:  # noqa: BLE001 - un compteur ne casse pas le rythme
            pass
    return written


def starved(cfg, db, *, now: Optional[float] = None, fresh: bool = False) -> dict:
    """`{famille: [lots]}` lu en base, mis en cache `CACHE_S` secondes.

    Le cache ne vaut que pour le choix et la désignation : au moment d'ouvrir
    un tour d'exception, l'exécuteur relit avec `fresh=True` — une pénurie
    terminée depuis moins de `CACHE_S` ne prolonge pas la dérogation d'allure
    (#10231). Une lecture impossible ne prouve aucune pénurie : `{}` (le
    rythme tient). Les pénuries évaluées puis refusées sont journalisées
    (`REFUSED_ACTION`) au moment de la lecture, sans changer le résultat."""
    from . import mechanics, review_family_paused, storage
    now = time.time() if now is None else float(now)
    key = id(db)
    hit = _cache.get(key)
    if not fresh and hit is not None and now - hit[0] < CACHE_S:
        return hit[1]
    refused: dict = {}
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
            report = compute_report(items, st.progress.lot_milestones(ids),
                                    st.progress.lot_events(ids), listing,
                                    families=families, now=now, pilots=pilots,
                                    closed_hosts=closed)
            result = report["starved"]
            refused = report["refused"]
    except Exception:  # noqa: BLE001 - doute : aucune exception au rythme
        result = {}
        refused = {}
    _cache[key] = (now, result)
    if refused:
        try:
            record_refusals(cfg, db, refused, now=now)
        except Exception:  # noqa: BLE001 - un compteur ne casse pas le rythme
            pass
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

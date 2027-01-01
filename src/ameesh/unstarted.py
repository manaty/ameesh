# SPDX-License-Identifier: AGPL-3.0-only
"""#11709 — rendre à la file un lot d'intake attribué mais jamais démarré.

Un lot `intake` attribué à un agent au repos qui n'a, pendant deux heures,
reçu ni début de son assigné courant (un début postérieur à la dernière
attribution), ni attribution, ni note de son assigné, ni tour de sa session
sur lui n'est plus du travail : il retient son porteur (et l'hôte qui le
porte) sans avancer. Un début antérieur à une réattribution ne protège pas le
nouvel assigné ; un début postérieur à l'attribution courante écarte le lot
définitivement (il est commencé, §4 ne rend que le « non commencé »). La
passe le rend à la file d'équipe avec une note
`returned to the queue by ameesh (before: …)` et un courrier passif à
l'agent ; `host_idle` ne le compte plus comme travail de l'hôte.

Ne sont jamais rendus : un lot en pause (hold actif), une attente déclarée
(prérequis bloquant, date planifiée ou réveil à venir, paquet, décision), une
branche déjà posée, un suivi, un humain, ou un agent en cours de tour. Le
prédicat est le même pour le balayage et pour la projection de l'hôte
(`dormant` / `marks`) : une seule règle, deux lectures.
"""
from __future__ import annotations

import datetime
import math
import time

from . import storage, work_lifecycle as lifecycle
from .storage import interface

#: durée sans preuve de travail avant de rendre un lot d'intake attribué
DORMANT_AFTER_S = 2 * 3600.0
#: acteur du geste mécanique (comme les autres notes de l'outillage)
ACTOR = "ameesh"
#: préfixe des humains (`work.HUMAN_PREFIX`) : un humain n'est pas un agent
HUMAN_PREFIX = "human:"
#: lots rendus au plus par passage (borne les écritures et le courrier)
DEFAULT_MAX_RETURNS = 50

#: clés de la projection `work.activity` que le prédicat exige
_EVIDENCE_KEYS = ("branch", "started_ts", "assigned_ts", "holder_ts")


def _finite(value):
    """Un instant epoch fini, ou None (un booléen ou un texte n'en est pas un)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _held_ids(holds) -> set[int]:
    if isinstance(holds, dict):
        values = holds.keys()
    else:
        values = holds or ()
    out: set[int] = set()
    for value in values:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


def dormant(lot, agent, *, now: float, holds=None, waits=None,
            threshold_s: float = DORMANT_AFTER_S) -> bool:
    """Ce lot est-il dormant au sens de #11709 ?

    `lot` porte la projection de `work.activity` (ou la lecture dédiée
    `unstarted_lots`) : `state`, `assignee`, `type`, `branch`, `planned_start`,
    `wake_ts`, `started_ts`, `assigned_ts`, `holder_ts`, `updated_ts`.
    `agent` est sa ligne de registre (`status`, `turn_started_ts`,
    `has_pending_prompt`). `holds` : holds actifs (dictionnaire ou ensemble,
    tous auteurs) ; `waits` : attentes déclarées `{lot: wait}`. Tout champ
    manquant ou illisible est un doute : le lot n'est pas déclaré dormant.
    """
    if not isinstance(lot, dict) or not isinstance(agent, dict):
        return False
    if lot.get("state") != lifecycle.REQUESTED:
        return False
    assignee_raw = lot.get("assignee")
    if not isinstance(assignee_raw, str):
        return False
    assignee = assignee_raw.strip()
    if not assignee or assignee.startswith(HUMAN_PREFIX):
        return False
    if lifecycle.is_follow_up(lot):
        return False
    if str(lot.get("external_executor") or "").strip():
        return False
    # Sans la projection attendue, on ne prouve rien (lignes anciennes ou
    # simulées) : le doute ne rend jamais un lot.
    if any(key not in lot for key in _EVIDENCE_KEYS):
        return False
    if str(lot.get("branch") or "").strip():
        return False

    planned = lot.get("planned_start")
    if planned not in (None, ""):
        try:
            day = datetime.date.fromisoformat(str(planned)[:10])
            today = datetime.date.fromtimestamp(float(now))
        except (TypeError, ValueError, OverflowError, OSError):
            return False
        if day > today:
            return False

    raw_wake = lot.get("wake_ts")
    if raw_wake is not None:
        wake = _finite(raw_wake)
        if wake is None or wake > float(now):
            return False

    raw_id = lot.get("id")
    try:
        ident = int(raw_id) if raw_id is not None and not isinstance(raw_id, bool) else None
    except (TypeError, ValueError):
        ident = None
    if ident is not None:
        if ident in _held_ids(holds):
            return False
        if waits:
            try:
                if waits.get(ident) or waits.get(str(ident)):
                    return False
            except AttributeError:
                return False

    # L'agent doit être au repos : pas de tour ouvert ni de prompt en attente.
    status = agent.get("status")
    if status is None:
        return False
    if str(status).strip().lower() in ("running", "working"):
        return False
    if agent.get("turn_started_ts") is not None:
        return False
    if agent.get("has_pending_prompt"):
        return False

    stamps: list[float] = []
    parsed: dict[str, float | None] = {}
    for key in ("started_ts", "assigned_ts", "holder_ts"):
        raw = lot.get(key)
        if raw is None:
            parsed[key] = None
            continue
        value = _finite(raw)
        if value is None:
            return False
        parsed[key] = value
        stamps.append(value)
    started = parsed["started_ts"]
    assigned = parsed["assigned_ts"]
    if started is not None and (assigned is None or started >= assigned):
        # #11709 B impl-11 : un début postérieur à la dernière attribution
        # (ou dont l'attribution n'est pas datée : doute) est celui de
        # l'assigné courant ; le lot est commencé, pas « non commencé » (§4).
        return False
    if not stamps:
        # Aucune preuve datée : repli conservateur sur la mise à jour du lot.
        updated = _finite(lot.get("updated_ts"))
        if updated is None:
            return False
        stamps.append(updated)
    latest = max(stamps)
    return (float(now) - latest) >= float(threshold_s)


def marks(lots, agents, *, now: float, holds=None, waits=None,
          threshold_s: float = DORMANT_AFTER_S) -> set[int]:
    """Les lots dormants parmi `lots`, pour la projection `host_idle`.

    `agents` est la liste du registre (ou un dictionnaire `{nom: ligne}`).
    Lecture pure, sans base : le même prédicat que le balayage."""
    if isinstance(agents, dict):
        by_name = agents
    else:
        by_name = {str(row.get("name")): row for row in (agents or ())
                   if isinstance(row, dict) and row.get("name")}
    out: set[int] = set()
    held = _held_ids(holds)
    for lot in lots or ():
        if not isinstance(lot, dict):
            continue
        ident = lot.get("id")
        if ident is None or isinstance(ident, bool):
            continue
        try:
            ident = int(ident)
        except (TypeError, ValueError):
            continue
        name = str(lot.get("assignee") or "").strip()
        if dormant(lot, by_name.get(name), now=now, holds=held, waits=waits,
                   threshold_s=threshold_s):
            out.add(ident)
    return out


def return_note(current: str, *, actor: str = ACTOR) -> str:
    """La note de journal d'un retour #11709 (préfixe `RETURNED_NOTE`)."""
    note = ("%s by %s (#11709: assigned intake lot without start, note or "
            "turn for 2 h)" % (interface.RETURNED_NOTE, actor))
    return interface.returned_from(note, current)


def sweep(cfg, db, *, now: float | None = None, dry_run: bool = False,
          limit: int | None = DEFAULT_MAX_RETURNS,
          actor: str = ACTOR) -> list[dict]:
    """Rend à la file les lots dormants (ou les liste en `dry_run`).

    Rend `[{item, agent, message_id, dry_run}]`. Chaque retour est revalidé
    sous le verrou du lot par `unassign_unstarted` : un lot réattribué, sorti
    d'`intake`, doté d'une branche ou d'une preuve récente entre la lecture et
    l'écriture n'est pas rendu. Un hold actif, une attente déclarée ou un
    agent en tour l'écartent avant l'écriture. Idempotent : un second passage
    ne trouve plus les lots déjà rendus.
    """
    from . import canon as canon_mod
    from . import planned_waits, work

    now = time.time() if now is None else float(now)
    if limit is not None and int(limit) <= 0:
        return []
    st = storage.of(db)
    try:
        rows = st.work.unstarted_lots(now=now, threshold_s=DORMANT_AFTER_S,
                                      limit=1000)
        if not rows:
            return []
        listing = st.operations.listing()
        agents = {str(row.get("name")): row for row in (listing or ())
                  if isinstance(row, dict) and row.get("name")}
        pre = [row for row in rows
               if dormant(row, agents.get(str(row.get("assignee") or "").strip()),
                          now=now)]
        if not pre:
            return []

        ids = sorted({int(row["id"]) for row in pre})
        events = st.progress.lot_hold_events(ids, planned_waits.HOLD_NOTE_PATTERNS)
        with canon_mod.configured_cache(cfg):
            active = planned_waits.active_holds(db, events, cfg=cfg, strict=True)
        waits = planned_waits.read(db, pre, now=now, holds={})
    except Exception:  # noqa: BLE001 - une lecture en échec ne rend rien
        return []
    held: set[int] = set()
    for ident in (active or {}):
        try:
            held.add(int(ident))
        except (TypeError, ValueError):
            continue
    final = [row for row in pre
             if dormant(row, agents.get(str(row.get("assignee") or "").strip()),
                        now=now, holds=held, waits=waits)]
    out: list[dict] = []
    for row in final:
        if limit is not None and len(out) >= int(limit):
            break
        ident = int(row["id"])
        current = str(row.get("assignee") or "").strip()
        item = work.get(db, ident)
        if item is None:
            continue
        if str(item.get("assignee") or "").strip() != current:
            continue
        if dry_run:
            out.append({"item": item, "agent": current, "message_id": None,
                        "dry_run": True})
            continue
        note = return_note(current, actor=actor)
        done = st.work.unassign_unstarted(
            ident, current=current, note=note, actor=actor, now=now,
            threshold_s=DORMANT_AFTER_S)
        if done is None:
            continue
        notified, warning = work._notify_reassigned(db, item, current, "", actor)
        entry = {"item": done, "agent": current, "message_id": notified,
                 "dry_run": False}
        if warning:
            entry["warning"] = warning
        out.append(entry)
    return out

# SPDX-License-Identifier: AGPL-3.0-only
"""#10418 : un panier tout juste ouvert va à un agent réveillable au repos.

Depuis #10379, le débit nomme « assigner les paniers : #… (le pilote) » : un
panier (`improvement`, hors prise spontanée L165) attendait jusqu'à une heure
le geste du pilote pendant que des agents dormaient. À l'ouverture du panier
(`backlog.add`, `basket_opened`), ameesh l'assigne lui-même :

* candidats : les agents réveillables (`file_decoupage.wakeable` : ni pause,
  ni `auth_blocked`, ni rôle critique — pilote, auditeur —, ni relecteur), au
  repos (`sous_utilisation.idle_agents`, mêmes options que la capacité du
  débit), ni retirés, ni tenus par leur budget (`account_turn.turn_hold`), ni
  sur un hôte fermé, du projet du panier (`backlog.fits`), sous le plafond §4 ;
  ni orchestrateur, ni porteur d'une fiche d'auditeur ;
* préférence : le harnais dont un compte au forfait perd le plus au reset
  (`debit.plan_losses`, la `plan_loss_at_reset` du débit), puis le moins chargé
  (lots en build), puis le repos le plus long ;
* l'écriture est celle de `ameesh work assign --claim` (`work.assign`) : la
  garde d'empreinte, la file #540 et la prise concurrente refusent comme pour
  le pilote ; un refus laisse le panier tel quel (le débit nomme le geste).

Sans candidat, rien ne change. Le journal du lot dit « assigné à la création
(#…) ». Une panne de lecture n'empêche jamais la création du panier."""
from __future__ import annotations

import time
from typing import Any, Iterable, Mapping

#: la ligne de journal posée au panier (le numéro est celui du panier)
NOTE = "assigné à la création (#%d) : %s, au repos%s (#10418)"


def harness_losses(losses: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """`{harnais: perte}` : la plus forte perte au reset lisible parmi les
    comptes au forfait du harnais (un relevé périmé ne compte pas)."""
    out: dict[str, float] = {}
    for row in losses or ():
        lost = row.get("lost")
        if row.get("stale") or lost is None:
            continue
        harness = str(row.get("harness") or "").strip().lower()
        if harness:
            out[harness] = max(out.get(harness, 0.0), float(lost))
    return out


def rank(rows: Iterable[Mapping[str, Any]], *, losses: Mapping[str, float],
         builds: Mapping[str, int]) -> list[dict]:
    """Les candidats dans l'ordre de préférence : perte au reset de leur
    harnais décroissante, puis le moins de lots en build, puis le repos le
    plus long, puis le nom."""
    from . import sous_utilisation

    def key(row):
        harness = str(row.get("harness") or "").strip().lower()
        return (-float(losses.get(harness, 0.0)), int(builds.get(row["name"], 0)),
                sous_utilisation.idle_since(row) or 0.0, row["name"])

    return sorted((dict(row) for row in rows), key=key)


def candidates(cfg, db, item: Mapping[str, Any], *, listing: list, now: float,
               canons=None) -> list[dict]:
    """Les agents qui peuvent recevoir ce panier, sans ordre."""
    from . import (account_turn, auditor as auditor_mod, backlog, file_decoupage,
                   host_lifecycle, projects as projects_mod, registry,
                   sous_utilisation)
    if canons is None:
        canons = auditor_mod.load_all(cfg, strict=False) if cfg is not None else []
    closed = host_lifecycle.closed_hosts(db)
    # même lecture que la capacité du débit (`debit.build`)
    awake = file_decoupage.wakeable(listing, list(canons or ()),
                                    configured=bool(canons) or cfg is not None,
                                    closed_hosts=closed)
    idle = sous_utilisation.idle_agents(awake, now, 0.0, waiting_free=True,
                                        actionable_idle=True, closed_hosts=closed)
    try:
        orchestras = set(sous_utilisation.orchestrators(cfg, db, listing, canons=canons))
    except Exception:  # noqa: BLE001 - doute : aucun orchestrateur exclu de plus
        orchestras = set()
    auditors = auditor_mod.cards(listing, canons) if canons else {}
    project = projects_mod.lot_project(dict(item)) or ""
    out = []
    for row in idle:
        name = row["name"]
        if row.get("ephemeral") or row.get("retired_ts"):
            continue
        if name in orchestras or name in auditors:
            continue
        if project and project not in projects_mod.agent_projects(row):
            continue
        agent = registry.get(db, name)
        if agent is None:
            continue
        agent = dict(row, **agent)
        if not backlog.fits(dict(item), agent, others=listing):
            continue
        if cfg is not None and account_turn.turn_hold(cfg, db, name, row, now=now):
            continue
        out.append(agent)
    return out


def assign_at_creation(cfg, db, item: Mapping[str, Any], *, actor: str = "",
                       now: float | None = None, listing: list | None = None,
                       canons=None, losses=None) -> dict | None:
    """Assigne le panier `item` tout juste ouvert ; rend `{agent, previous}`
    ou `None` (aucun candidat, tous refusés, panier déjà pris)."""
    from . import debit, sous_utilisation, storage, work
    if not item or not item.get("id") or (item.get("assignee") or "").strip():
        return None
    now = time.time() if now is None else float(now)
    st = storage.of(db)
    listing = st.operations.listing() if listing is None else listing
    pool = candidates(cfg, db, item, listing=listing, now=now, canons=canons)
    if not pool:
        return None
    if losses is None:
        try:
            losses = debit.plan_losses(sous_utilisation.latest_account_gauges(db, now), now)
        except Exception:  # noqa: BLE001 - sans jauges : le moins chargé d'abord
            losses = []
    try:
        cap = work.build_limit(cfg)
    except Exception:  # noqa: BLE001 - plafond illisible : on n'assigne pas
        return None
    builds = {row["name"]: st.work.count_builds(row["name"]) for row in pool}
    by_harness = harness_losses(losses)
    for agent in rank(pool, losses=by_harness, builds=builds):
        name = agent["name"]
        if builds.get(name, 0) >= cap:
            continue
        try:
            done = work.assign(db, int(item["id"]), name, actor=actor or "ameesh",
                               cfg=cfg, claim=True)
        except work.WorkError as exc:
            text = str(exc)
            # la garde d'empreinte ou le plafond du dépôt (`work_footprints.
            # refusal`), ou un panier pris entre-temps : le refus vaut pour
            # tous les candidats
            if "claim refused" in text or "not assigned: its" in text:
                return None
            continue                    # refus propre à cet agent : au suivant
        if done.get("queue_warning"):
            continue                    # #540 : l'agent a déjà un lot non démarré
        loss = by_harness.get(str(agent.get("harness") or "").strip().lower())
        work.note(db, int(item["id"]), NOTE % (
            int(item["id"]), name,
            " ; forfait %s perdu au reset %d %%" % (agent.get("harness"), round(loss * 100))
            if loss else ""), actor=actor or "ameesh")
        return {"agent": name, "previous": done.get("previous")}
    return None

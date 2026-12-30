# SPDX-License-Identifier: AGPL-3.0-only
"""Limite d'en-cours (§4 du canon, owner 14/10/2026) : au plus
`work.build_limit(cfg)` lots en `build` par agent — `build.max_in_build` du
canon compilé (#2451) ; sans lui, le balayage refuse au lieu de supposer.

  ameesh work wip [--apply] [--limit N] [--json] [--actor A]
  ameesh work return <id> [--reason T] [--actor A]

**Le balayage** (`sweep`, servi par `ameesh work wip`) rend à la file
d'équipe les lots d'un agent au-delà du plafond, en commençant par les MOINS
RÉCEMMENT ACTIFS (`last_activity_ts` : ligne du lot, journal, jalons, actions,
courrier lié). Il lit les lots en `build` par une requête dédiée
(`build_lots_activity`), sans plafond global de lots ouverts. Chaque retour est
revalidé sous le verrou de l'agent (`unassign_surplus`) : lot encore en
`build`, encore assigné, sans exception pilote, et surplus encore réel — deux
balayages concurrents ne rendent donc jamais plus que le surplus. Il est
**idempotent** : un second passage ne trouve plus rien, n'écrit rien et
n'envoie pas de courrier. `--apply` écrit ; sans lui, c'est un `--dry-run` qui
montre ce qui serait rendu, sans mutation.

Le balayage est branché sur `ameesh notify` (`--wip-max-returns N`, ou
`AMEESH_WIP_MAX_RETURNS`) mais **coupé par défaut** (0) : l'activation du
balayage MUTATEUR (`--wip-apply`) vient après les portes et le déploiement
(mandat du 14/10, lot #1359), et aucun balayage du mesh actif n'a lieu à ce
stade. Sans `--wip-apply`, un passage de notify est un `--dry-run` (il ne rend
rien) ; le `--dry-run` global de notify le force aussi. Le geste explicite
`ameesh work wip --apply` reste le seul balayage mutant disponible ici.

Le retour est une **restitution CAS** (`work.unassign`, `states=RETURN_STATES`
pour le geste manuel ; `unassign_surplus` pour le balayage) : le lot doit encore
porter l'assigné lu, sinon rien n'est écrit ; le journal du lot dit qui rend,
pourquoi et l'état de l'agent. Branche, tête de branche, gels et avis
(jalons) restent : le lot garde son état `build`, donc un agent libre le
reprend avec sa branche (`unassigned_lots` le sert avant les `intake` de même
priorité). Le courrier part à l'agent ; les lots d'un humain (`human:…`) ne
sont pas touchés, un humain n'est pas un agent.

**L'exception pilote** est explicite et par lot : `ameesh work assign <id>
<agent> --wip-exception "raison"` (humain ou orchestrateur/agent de
conception, `work.is_pilot`) écrit le marqueur `work.WIP_EXCEPTION_MARK` dans
la dernière attribution ; le balayage laisse alors ce lot en place. Une
attribution postérieure sans marqueur l'efface — toutes en font partie
(attribution, délégation, prises automatiques, reprise budget,
`storage.interface.ASSIGN_NOTE_PREFIXES`). Jamais d'exemption silencieuse de
qui a assigné le lot. `work assign` sur le MÊME assigné avec une branche ne
réattribue pas : seule la branche est posée, la délégation en cours et
l'exception restent.
"""
from __future__ import annotations

import json
import sys
import time

from . import storage, work
from .db import Db

SENDER = "ameesh"
#: lots rendus au plus par passage (borne le courrier et les écritures)
DEFAULT_MAX_RETURNS = 10
#: début de la note de journal d'une restitution (un lot `build` ainsi rendu
#: redevient prenable : `storage.interface.RETURNED_NOTE`)
RETURN_NOTE = work.RETURN_NOTE


def return_message(item: dict, held: int, cap: int) -> str:
    """Le courrier à l'agent dont un lot retourne à la file."""
    branch = (item.get("branch") or "").strip()
    head = (item.get("branch_head") or "").strip()
    kept = ""
    if branch:
        kept = ("It keeps its branch %s%s and its reviews: a free agent of your team "
                "can take it as it is (ameesh work list --state build).\n"
                % (branch, " (%s)" % head[:12] if head else ""))
    return ("WIP limit (§4): lot #%d returned to your team queue — you held %d lots in "
            "build, at most %d are kept (the least recently active go back first).\n"
            "%s"
            "You can hand a lot back yourself: ameesh work return <id>.\n"
            "If the pilot wants you to keep it, the exception is explicit: ameesh work "
            "assign %d %s --wip-exception \"why\"." % (
                int(item["id"]), int(held), int(cap), kept,
                int(item["id"]), item.get("assignee") or "you"))


def _activity(row: dict) -> float:
    return float(row.get("last_activity_ts") or row.get("updated_ts") or 0.0)


def sweep(cfg, db: Db, *, dry_run: bool = False, limit: int = DEFAULT_MAX_RETURNS,
          actor: str = SENDER) -> list[dict]:
    """Un passage du balayage ; rend les lots rendus (ou prévus en `dry_run`) :
    `[{item, agent, message_id, dry_run, activity_ts}]`.

    Les agents sont parcourus dans l'ordre des noms, leurs lots en surplus du
    moins récemment actif au plus récent ; `limit` borne les retours d'un
    passage (0 : aucun). La lecture est dédiée aux lots en `build`
    (`build_lots_activity`) : aucun plafond global de lots ouverts ne peut
    masquer le surplus d'un agent.

    Chaque retour est REVALIDÉ sous le verrou de l'agent (`unassign_surplus`) :
    état `build`, assigné inchangé, aucune exception pilote, et l'agent dépasse
    encore le plafond en unités sans exception — sous `chained_sublots`, seuls
    les lots dont le retrait retire une unité sont rendables, en `dry_run`
    comme en `apply`. Un lot qui a bougé, une exception posée entre la lecture
    et l'écriture ou un agent redescendu au plafond par un balayage concurrent
    ne rendent donc rien ; un lot déjà rendu (ou repris entre-temps) ne compte
    pas.

    Le plafond vient du canon compilé (`work.build_limit`) ; sans document
    lisible, `mechanics.MechanicsError` remonte avant toute lecture ou
    écriture."""
    from . import mail

    out: list = []
    if limit is not None and int(limit) <= 0:
        return out
    from . import feature_chain

    cap = work.build_limit(cfg)
    # #11503 : sous `chained_sublots`, le plafond se compte en unités (les
    # sous-lots d'une fonctionnalité pour un), comme à la prise (#11418)
    chain_kw = feature_chain.kwargs(cfg)
    chain = feature_chain.of_apps(chain_kw.get("chain_apps"))

    def units(ids) -> int:
        """Les unités §4 parmi les lots `ids` (même SQL que la revalidation)."""
        if not ids:
            return 0
        rows = db.query("SELECT " + feature_chain.units_sql(
            feature_chain.ids_sql(ids), chain) + "::int AS n")
        return int(rows[0]["n"]) if rows else 0

    st = storage.of(db)
    builds: dict = {}
    for row in st.operations.build_lots_activity(None):
        assignee = (row.get("assignee") or "").strip()
        if not assignee or assignee.startswith(work.HUMAN_PREFIX):
            continue                    # un humain n'est pas un agent
        builds.setdefault(assignee, []).append(row)
    for agent in sorted(builds):
        lots = builds[agent]
        if len(lots) <= cap:
            continue
        excepted = set(st.work.wip_exceptions([int(l["id"]) for l in lots],
                                              work.WIP_EXCEPTION_MARK, work.ASSIGN_NOTES))
        free = [l for l in lots if int(l["id"]) not in excepted]
        if len(free) <= cap:
            continue
        free.sort(key=lambda l: (_activity(l), int(l["id"])))
        if chain is None:
            excess = len(free) - cap
            candidates = free
        else:
            ids = [int(l["id"]) for l in free]
            total = units(ids)
            if total <= cap:
                continue                # les sous-lots d'une unité ne dépassent pas
            excess = total - cap
            # #11503 : seuls les lots dont le retrait retire une unité sont
            # rendables ; le dry-run partage cette sélection par unités avec la
            # revalidation (`unassign_surplus`), sans mutation
            candidates = [
                row for row in free
                if units([i for i in ids if i != int(row["id"])]) < total]
        rendus = 0
        for row in candidates:
            if limit is not None and len(out) >= int(limit):
                break
            if rendus >= excess:        # le surplus lu est rendu pour ce passage
                break
            item = work.get(db, int(row["id"]))
            if item is None:            # fermé entre la lecture et le retour
                continue
            if dry_run:
                rendus += 1
                out.append({"item": item, "agent": agent, "message_id": None,
                            "dry_run": True, "activity_ts": _activity(row)})
                continue
            note = ("%s by %s (§4: %d lots in build, at most %d kept) — least recently "
                    "active" % (RETURN_NOTE, actor, len(lots), cap))
            done = st.work.unassign_surplus(int(item["id"]), current=agent,
                                            marker=work.WIP_EXCEPTION_MARK,
                                            prefixes=work.ASSIGN_NOTES,
                                            max_build=cap,
                                            note=note, actor=actor, **chain_kw)
            if done is None:            # lot bougé, exception, ou plus de surplus
                continue
            rendus += 1
            message_id = mail.send(
                db, SENDER, agent, return_message(done, len(lots), cap), kind="event",
                work_item_id=str(done["id"]),
                payload={"wip_return": {"lot": int(done["id"]), "agent": agent,
                                        "limit": cap,
                                        "activity_ts": _activity(row)},
                         # #5025 N3 : la restitution EST l'avis de
                         # réassignation à la file ; la clé le fait remettre
                         # en cours de tour, comme `_notify_reassigned`.
                         "reassigned": {"lot": int(done["id"]), "to": "",
                                        "by": actor}})
            out.append({"item": done, "agent": agent, "message_id": message_id,
                        "dry_run": False, "activity_ts": _activity(row)})
    return out


# --------------------------------------------------------------------------
# CLI (`ameesh work wip`, `ameesh work return`, branchée par mesh_cli)
# --------------------------------------------------------------------------

def notify_settings(args) -> dict | None:
    """§4 : réglages du balayage branché sur `ameesh notify` ; None si le
    balayage est coupé (`--wip-max-returns 0`, le défaut : pas de balayage du
    mesh actif à ce stade). `--wip-apply` seul le rend mutant ; sans lui, le
    passage de notify est un dry-run."""
    most = int(getattr(args, "wip_max_returns", 0) or 0)
    if most <= 0:
        return None
    return {"limit": most, "apply": bool(getattr(args, "wip_apply", False))}


def add_parsers(work_sub, func) -> None:
    p = work_sub.add_parser(
        "wip", help="WIP limit (§4 canon): lots in build per agent capped by the "
                    "compiled canon (build.max_in_build), surplus returned to the "
                    "team queue")
    p.add_argument("--apply", action="store_true",
                   help="return the lots (default: dry run, nothing written)")
    p.add_argument("--limit", type=int, default=DEFAULT_MAX_RETURNS,
                   help="at most N lots returned per pass (default %d; 0: none)"
                        % DEFAULT_MAX_RETURNS)
    p.add_argument("--json", action="store_true")
    p.add_argument("--actor", default="",
                   help="default: the session's bound identity (AGENT_MAIL_NAME)")
    p.set_defaults(func=func)
    p_ret = work_sub.add_parser(
        "return", help="return an intake, build or waiting_human lot to the team "
                       "queue (§4; #10589: an open decision stays on the lot): "
                       "assignment removed, branch/SHA/reviews kept, a free agent "
                       "can take it again")
    p_ret.add_argument("id", type=int)
    p_ret.add_argument("--reason", default="",
                       help="why it is handed back (journaled)")
    p_ret.add_argument("--actor", default="",
                       help="default: the session's bound identity; the assignee "
                            "itself, a human, or a pilot (orchestrator/design)")
    p_ret.set_defaults(func=func)


def run(db: Db, args, cfg=None) -> int:
    if getattr(args, "work_command", None) == "return":
        try:
            item = work.return_to_queue(db, args.id, actor=args.actor, cfg=cfg,
                                        reason=args.reason)
        except work.WorkError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 1
        print("lot #%d returned to the team queue (state %s, branch %s)" % (
            item["id"], item["state"], item.get("branch") or "—"))
        if item["state"] == "waiting_human":
            # #10589 : la décision reste attachée au lot, pas à l'assigné.
            print("its open decision stays attached to the lot: on the answer, it returns "
                  "to its previous state unassigned (reserve it with ameesh work "
                  "external-executor %d <executor> if needed)" % item["id"])
        else:
            print("branch, head and reviews kept; a free agent of the team can take it "
                  "(ameesh work list --state build)")
        if item.get("reassignment_warning"):
            # #5025 N7 : le retour est écrit, l'avis peut manquer ; le dire.
            print("warning: %s" % item["reassignment_warning"], file=sys.stderr)
        return 0
    limit = int(getattr(args, "limit", DEFAULT_MAX_RETURNS) or 0)
    from . import mechanics
    try:
        rows = sweep(cfg, db, dry_run=not args.apply, limit=limit,
                     actor=args.actor or SENDER)
    except mechanics.MechanicsError as exc:
        print("error: WIP cap unavailable (§4, build.max_in_build): %s" % exc,
              file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    if not rows:
        print("WIP: no lot beyond the canon cap in build")
        return 0
    now = time.time()
    for row in rows:
        item = row["item"]
        age = ""
        if row.get("activity_ts"):
            age = " — last activity %s ago" % work.span(now - float(row["activity_ts"]))
        print("%slot #%d returned to the queue by %s%s" % (
            "[dry-run] " if row["dry_run"] else "", item["id"], row["agent"], age))
    if not args.apply:
        print("dry run: nothing written (--apply returns these lots)")
    return 0

# SPDX-License-Identifier: AGPL-3.0-only
"""Per-project view: which projects are active, which agent works on what (L62).

  ameesh projects [--json] [--project P] [--all]

For each project (the agent's `team`, otherwise its `workstream`):

* its agents, with their state (working, paused, idle, stopped) and the
  reason for a pause or a stop, the current lot (the last open lot the
  agent cited in its mail, otherwise its session's lot, otherwise the most
  recent open lot assigned to it; never a merged or closed lot), unread
  messages, spend over the last 24 hours and the payment mode (plan or
  per token);
* its open lots WITHOUT an agent to move them forward (unassigned, or
  assigned to a stopped agent or one unknown to the registry);
* a warning when the project has open work but no active agent;
* its undeliverable mail: messages waiting for a stopped agent of the
  project, or sent by an agent of the project to a name missing from the
  registry (`ameesh mail forward <old> <new>` redelivers them).

A lot's project is its `app`, otherwise its `workstream`, the team of its
plan card, or its assignee's project. A project with no active agent and no
open lot is shown only with `--all` (the JSON always includes it, with
`active: false`).

The payment mode comes from the canon's `credential_mode` (`subscription` =
plan, `api-key` = per token); otherwise from the harness descriptors
(`paid_per_token`). The 24 h spend comes from the `turn_costs` ledger:
actual for tokens, ESTIMATED for a plan.

Header (L124): the decision requests waiting for the human reading
("3 decisions are waiting for you, the oldest for 2h05"); for an agent,
those waiting for a human. The owner's chat (L123) is not a project agent:
it does not appear in the groups.

A single database read (`storage.of(db).projects.board`, one query).
The JSON follows the `ameesh-projects/1` schema (docs/EXPLOITATION.md); the
same view heads `ameesh progress` (key `projects`).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import shutil
import sys
import textwrap
import time

from . import work_lifecycle as lifecycle
from . import config as config_mod
from . import db as db_mod
from . import storage

SCHEMA = "ameesh-projects/1"
#: borne de lecture des lots ouverts (une vue, pas un export)
MAX_LOTS = 500
#: longueur d'un titre de lot affiché
TITLE_CHARS = 48
#: longueur de la dernière avancée affichée (une ligne, L96)
LAST_UPDATE_CHARS = 120
#: libellé du projet d'un agent ou d'un lot qui n'en déclare aucun
NO_PROJECT = "(no project)"

#: états d'agent (mêmes valeurs que `ameesh progress`)
_FR_STATE = {"working": "working", "paused": "paused", "idle": "idle",
             "stopped": "stopped", "sans_executeur": "sans exécuteur"}
_STATE_ORDER = {"working": 0, "paused": 1, "idle": 2, "sans_executeur": 3,
                "stopped": 4}
#: modes de paiement
_FR_PAYMENT = {"plan": "plan", "token": "token", None: "?"}
#: pourquoi un lot ouvert n'a pas d'agent
_FR_WHY = {"unassigned": "unassigned", "stopped": "assigned to %s, stopped",
           "unknown": "assigned to %s, unknown to the registry",
           "external": "assigned to %s, external session"}
#: pourquoi un message est en souffrance : destinataire arrêté, ou inconnu
_FR_DEAD = {"stopped": "stopped", "unknown": "unknown"}


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _short(text, limit: int = TITLE_CHARS) -> str:
    text = _text(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def agent_project(row: dict) -> str | None:
    """Le projet d'un agent : son équipe, à défaut son `workstream` (ancien
    `chantier`, encore lu tant que des lecteurs ne sont pas renommés)."""
    return (_text(row.get("team")) or _text(row.get("workstream"))
            or _text(row.get("chantier")) or None)


def agent_projects(row: dict) -> list[str]:
    """L243 : les projets d'un agent. `projects` déclaré fait foi, même vide
    (« la fiche n'en déclare aucun ») ; sinon son équipe, sinon son
    `workstream` (0388) — le projet primaire reste le premier de la liste."""
    declared = row.get("projects")
    if declared is not None:
        if isinstance(declared, str):      # un lecteur qui rend `{a,b}`
            declared = [p for p in declared.strip("{}").split(",")]
        return [p for p in (_text(value) for value in declared) if p]
    for key in ("team", "workstream", "chantier"):
        value = _text(row.get(key))
        if value:
            return [value]
    return []


def agent_project_label(row: dict) -> str | None:
    """La colonne projet d'un agent : le projet primaire, puis `+N` quand il
    en a d'autres (« ameesh+1 », L243, `mesh list`)."""
    names = agent_projects(row)
    if not names:
        return None
    return names[0] if len(names) == 1 else "%s+%d" % (names[0], len(names) - 1)


def lot_project(lot: dict, primary_of: dict[str, str | None] | None = None,
                package_team: str | None = None) -> str | None:
    """Le projet d'un lot : `app`, `workstream`, équipe de la fiche, projet de l'assigné.

    `primary_of` (jamais `agent_projects` : la fonction du même nom serait
    masquée par le paramètre) : nom d'agent → projet primaire.

    `package_team` (#705) : l'équipe de la fiche WorkPackage lue à part, quand
    l'appelant ne l'a pas recopiée dans `lot`."""
    return (_text(lot.get("app")) or _text(lot.get("workstream"))
            or _text(lot.get("package_team")) or _text(package_team)
            or (primary_of or {}).get(lot.get("assignee") or "") or None)


def payment(row: dict, paid_harnesses=None) -> str | None:
    """`plan` (forfait), `token` (payé au token) ou None (inconnu)."""
    mode = _text(row.get("credential_mode"))
    if mode == "subscription":
        return "plan"
    if mode == "api-key":
        return "token"
    harness = _text(row.get("harness"))
    if not harness or paid_harnesses is None:
        return None
    return "token" if harness in paid_harnesses else "plan"


def _paid_harnesses():
    from . import cost
    try:
        return cost.paid_harnesses_of()
    except (cost.CostError, OSError, ValueError):
        return None


#: candidats au lot en cours, du plus parlant au moins parlant : le dernier lot
#: cité par l'agent dans son courrier, celui de sa session, son lot assigné le
#: plus récent (correctif du 2026-10-11)
_LOT_SOURCES = (("mail_lot", "mail"), ("session_lot", "session"), ("assigned_lot", "assigned"))
#: un lot dans ces états n'est jamais « en cours »
_DONE = lifecycle.COMPLETED


def _lot_of(row: dict) -> dict | None:
    """Le lot en cours d'un agent : le premier candidat OUVERT de `_LOT_SOURCES`
    (la lecture ne rend que des lots ouverts ; l'état est revérifié ici)."""
    for prefix, source in _LOT_SOURCES:
        if row.get(prefix + "_id") is not None and row.get(prefix + "_state") not in _DONE:
            return {"id": int(row[prefix + "_id"]), "title": row.get(prefix + "_title") or "",
                    "state": row.get(prefix + "_state"), "source": source}
    return None


def build_agent(row: dict, now: float, paid_harnesses=None, cfg=None) -> dict:
    from . import progress

    state = progress.agent_state(row, now=now, cfg=cfg)
    if state == "working":
        since = row.get("turn_started_ts") or row.get("status_since_ts")
    else:
        since = row.get("status_since_ts") or row.get("updated_ts")
    reason = None
    pause = progress.operator_pause_of(row)
    if state == "stopped":
        parts = [p for p in (_text(row.get("stop_reason")), _text(row.get("status_text"))) if p]
        reason = " — ".join(parts) or None
    elif state == "paused" and pause is not None:
        # #2200 : la pause opérateur se nomme (auteur, principal, raison) ;
        # sans elle, `reason` restait nul alors que l'agent ne reprendra pas.
        if pause.get("after_turn"):
            head = "operator pause after this turn"
        else:
            head = "operator pause"
        if pause.get("by"):
            head += " by %s" % pause["by"]
        if pause.get("for") and pause["for"] != pause.get("by"):
            head += " for %s" % pause["for"]
        reason = "%s — %s" % (head, _text(pause.get("reason"))) if pause.get("reason") else head
    elif state == "paused":
        reason = _text(row.get("status_text")) or None
    lot = _lot_of(row)
    lot_estimate = None
    if lot is not None:
        # L157 : durée estimée du lot en cours et temps écoulé depuis son début
        from . import estimates
        lot_estimate = estimates.view(
            {"estimate_minutes": row.get("lot_estimate_minutes"),
             "started_ts": row.get("lot_started_ts"), "state": lot.get("state")}, now=now)
    # L96 : la dernière avancée lue dans le fil (première ligne non vide de son
    # dernier message) et depuis quand il est sur sa tâche
    last_update = None
    if row.get("last_update_ts") is not None:
        first = next((l for l in str(row.get("last_update_body") or "").splitlines()
                      if l.strip()), "")
        last_update = {"ts": round(float(row["last_update_ts"]), 3),
                       "text": _short(first, LAST_UPDATE_CHARS),
                       "lot": int(row["last_update_lot"])
                       if str(row.get("last_update_lot") or "").isdigit() else None}
    on_task = row.get("on_task_since_ts") if lot else None
    task = None
    if state == "working" and lot is None:
        task = _short(row.get("status_text"), 80) or None
    return {
        "name": row["name"],
        "project": agent_project(row),
        # L243 : l'agent apparaît dans le groupe de chaque projet ; `primary`
        # dit lequel porte sa dépense (jamais comptée deux fois)
        "projects": agent_projects(row),
        "primary": True,
        "state": state,
        # #1070 : the budget pause, distinct from the `state` "paused" of a
        # `blocked` for another cause
        "paused_on_budget": progress.paused_on_budget(row),
        # #2200 : la même projection que `progress`/`ameesh show` ; `reason`
        # au-dessus en dérive, pour que la vue ne perde pas la pause.
        "operator_pause": pause,
        "reason": reason,
        "since_ts": round(float(since), 3) if since else None,
        "mode": row.get("mode") or "execute",
        "harness": row.get("harness") or None,
        "host": row.get("host") or None,
        "payment": payment(row, paid_harnesses),
        "lot": lot,
        # L157 (champ ajouté) : estimation et écoulé du lot en cours
        "lot_estimate": lot_estimate,
        "task": task,
        "open_lots": int(row.get("open_lots") or 0),
        "unread": int(row.get("unread") or 0),
        "last_update": last_update,
        "on_task_since_ts": round(float(on_task), 3) if on_task else None,
        "usd_24h": round(float(row.get("usd_24h") or 0.0), 6),
        "turns_24h": int(row.get("turns_24h") or 0),
        "active": state not in ("stopped", "sans_executeur"),
    }


def build(board: dict, *, now: float | None = None, project: str | None = None,
          paid_harnesses=None, max_lots: int = MAX_LOTS, viewer: str | None = None,
          cfg=None) -> dict:
    """La vue `ameesh-projects/1` depuis la lecture `projects.board`.

    `viewer` (L124) : l'humain qui lit (`human:<id>`), pour l'en-tête des
    décisions qui l'attendent ; None : celles qui attendent un humain."""
    from . import decisions as decisions_mod
    from .chat import is_chat_agent

    now = time.time() if now is None else float(now)
    # L123 : le chat du propriétaire n'est l'agent d'aucun projet
    rows = [r for r in board.get("agents") or [] if not is_chat_agent(r)]
    lot_rows = list(board.get("lots") or [])
    agents = [build_agent(r, now, paid_harnesses, cfg=cfg) for r in rows]
    # L121 (added key): the agent's watch, None when it has none
    watches = {w["agent"]: w for w in board.get("watches") or []}
    for a in agents:
        w = watches.get(a["name"])
        a["watch"] = None if w is None else {
            "every_s": int(w["every_s"]), "host": w["host"],
            "last_sent_ts": round(float(w["last_sent_ts"]), 3)
            if w.get("last_sent_ts") is not None else None}
    by_name = {a["name"]: a for a in agents}
    primary_of = {a["name"]: a["project"] for a in agents}

    groups: dict = {}

    def group(name):
        if name not in groups:
            groups[name] = {"name": name, "agents": [], "lots_open": 0,
                            "lots_without_agent": []}
        return groups[name]

    # L243 : un agent multi-projets apparaît dans le groupe de chacun de ses
    # projets, marqué `(+)` hors de son projet primaire — le seul qui porte sa
    # dépense, pour ne pas la compter deux fois.
    for agent in agents:
        names = agent["projects"] or [agent["project"]]
        for rank, name in enumerate(names):
            group(name)["agents"].append(
                agent if rank == 0 else dict(agent, primary=False))
    for lot in lot_rows:
        g = group(lot_project(lot, primary_of))
        g["lots_open"] += 1
        who = lot.get("assignee") or None
        agent = by_name.get(who) if who else None
        if not who:
            why = "unassigned"
        elif agent is None:
            why = "unknown"
        elif agent["state"] == "stopped":
            why = "stopped"
        elif agent["mode"] == "externe" and agent["state"] != "working":
            why = "external"
        else:
            continue
        g["lots_without_agent"].append({
            "id": int(lot["id"]), "title": lot.get("title") or "", "state": lot.get("state"),
            "assignee": who, "why": why,
            "updated_ts": round(float(lot["updated_ts"]), 3) if lot.get("updated_ts") else None,
        })

    # courrier en souffrance : au projet de l'agent arrêté, ou, pour un nom
    # absent du registre, au projet de l'expéditeur
    dead: dict = {}
    for row in board.get("dead_letters") or []:
        recipient = row.get("recipient")
        agent = by_name.get(recipient)
        sender = row.get("sender") or ""
        where = agent["project"] if agent is not None else primary_of.get(sender)
        group(where)
        entry = dead.setdefault(where, {}).setdefault(recipient, {
            "recipient": recipient,
            "why": "unknown" if agent is None or row.get("unknown") else "stopped",
            "count": 0, "oldest_ts": None, "senders": []})
        entry["count"] += int(row.get("n") or 0)
        if row.get("oldest_ts") is not None:
            oldest = round(float(row["oldest_ts"]), 3)
            entry["oldest_ts"] = oldest if entry["oldest_ts"] is None \
                else min(entry["oldest_ts"], oldest)
        if sender and sender not in entry["senders"]:
            entry["senders"].append(sender)

    projects = []
    for g in groups.values():
        letters = sorted(dead.get(g["name"], {}).values(), key=lambda e: e["recipient"])
        for entry in letters:
            entry["senders"].sort()
        undeliverable = sum(e["count"] for e in letters)
        g["agents"].sort(key=lambda a: (_STATE_ORDER.get(a["state"], 9), a["name"]))
        counts = {s: 0 for s in _STATE_ORDER}
        for a in g["agents"]:
            counts[a["state"]] = counts.get(a["state"], 0) + 1
        active_agents = sum(1 for a in g["agents"] if a["active"])
        warnings = []
        if g["lots_open"] and not active_agents:
            warnings.append("no active agent for %d open lot(s)" % g["lots_open"])
        elif g["agents"] and not active_agents:
            warnings.append("no active agent")
        if g["lots_without_agent"]:
            warnings.append("%d open lot(s) without an agent" % len(g["lots_without_agent"]))
        if letters:
            warnings.append("%d undeliverable message(s): %s — to redeliver: ameesh mail "
                            "forward <old> <new>" % (undeliverable, ", ".join(
                                "%s (%s) %d" % (e["recipient"], _FR_DEAD[e["why"]], e["count"])
                                for e in letters)))
        g.update({
            "active": bool(active_agents or g["lots_open"] or undeliverable),
            "counts": counts,
            "agents_active": active_agents,
            "unread": sum(a["unread"] for a in g["agents"]),
            "undeliverable": undeliverable,
            "undeliverable_mail": letters,
            # L243 : la dépense n'est portée que par le projet primaire
            "usd_24h": round(sum(a["usd_24h"] for a in g["agents"]
                                 if a.get("primary", True)), 6),
            "usd_24h_token": round(sum(a["usd_24h"] for a in g["agents"]
                                       if a.get("primary", True)
                                       and a["payment"] == "token"), 6),
            "warnings": warnings,
        })
        projects.append(g)
    if project:
        projects = [p for p in projects if p["name"] == project]
    # les projets actifs d'abord, puis ceux qui travaillent le plus
    projects.sort(key=lambda p: (not p["active"], -p["counts"]["working"],
                                 -p["agents_active"], p["name"] is None, p["name"] or ""))
    total = int(lot_rows[0].get("total") or len(lot_rows)) if lot_rows else 0
    return {
        "schema": SCHEMA,
        "generated_ts": round(now, 3),
        "generated_at": _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
                           .isoformat(timespec="seconds").replace("+00:00", "Z"),
        "project": project or None,
        "projects": projects,
        # messages en souffrance des projets montrés (destinataire arrêté ou inconnu)
        "undeliverable": sum(p["undeliverable"] for p in projects),
        "truncated": ({"lots": {"shown": len(lot_rows), "total": total, "limit": int(max_lots)}}
                      if total > len(lot_rows) else {}),
        # L124 : demandes de décision en attente (en-tête)
        "decisions": decisions_mod.board_summary(board.get("decisions") or [], viewer=viewer,
                                                 now=now),
    }


def snapshot(db, *, project: str | None = None, now: float | None = None,
             paid_harnesses=None, max_lots: int = MAX_LOTS, viewer: str | None = None) -> dict:
    """Lit la base (UNE requête) et rend la vue `ameesh-projects/1`. Le
    courrier d'un humain déclaré n'est pas « non distribuable » (#4519) : il
    se lit par `ameesh decide` et par le fil."""
    board = storage.of(db).projects.board(max_lots=max_lots)
    for key in ("agents", "lots", "dead_letters", "decisions", "watches"):
        if isinstance(board.get(key), str):      # pilote qui rend le json brut
            board[key] = json.loads(board[key])
    if board.get("dead_letters"):
        from . import undeliverable
        board["dead_letters"] = undeliverable.without_human_boxes(
            getattr(db, "cfg", None), db, board["dead_letters"])
    if paid_harnesses is None:
        paid_harnesses = _paid_harnesses()
    return build(board, now=now, project=project, paid_harnesses=paid_harnesses,
                 max_lots=max_lots, viewer=viewer, cfg=getattr(db, "cfg", None))


def viewer_of_session() -> str | None:
    """L124 : l'humain qui lit la vue — `human:<utilisateur>` hors session
    d'agent ; None dans la session d'un agent (l'en-tête dit alors les
    décisions qui attendent un humain). Le chat du propriétaire lit pour lui."""
    import os
    from . import decisions as decisions_mod
    chat = os.environ.get(decisions_mod.CHAT_ENV)
    if os.environ.get("AGENT_MAIL_NAME") and not chat:
        return None
    if any(os.environ.get(key) for key in decisions_mod.RUNNER_ENV):
        return None
    return decisions_mod.current_human()


# --------------------------------------------------------------------------
# rendu texte
# --------------------------------------------------------------------------

def _span(seconds) -> str:
    if seconds is None:
        return ""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh%02d" % (seconds // 3600, (seconds % 3600) // 60)
    return "%dd" % (seconds // 86400)


def project_label(name: str | None) -> str:
    return name or NO_PROJECT


def _display_name(agent: dict) -> str:
    """« nom (+) » : l'agent est aussi listé dans le groupe d'un autre projet
    (L243) ; sa dépense n'est comptée que dans son projet primaire."""
    return agent["name"] + " (+)" if agent.get("primary") is False else agent["name"]


def state_label(agent: dict, now: float) -> str:
    label = _FR_STATE.get(agent["state"], agent["state"])
    if agent["mode"] == "externe":
        label += " (ext)"
    if agent.get("since_ts"):
        label += " " + _span(now - agent["since_ts"])
    return label


def _headline(p: dict) -> str:
    c = p["counts"]
    parts = ["%d %s" % (c[s], _FR_STATE[s])
             for s in ("working", "paused", "idle", "stopped", "sans_executeur")
             if c.get(s)]
    head = "%s — %d agent(s)%s" % (project_label(p["name"]), len(p["agents"]),
                                   " : " + ", ".join(parts) if parts else "")
    extra = []
    if p["lots_open"]:
        extra.append("%d open lot(s)" % p["lots_open"])
    if p["unread"]:
        extra.append("%d unread" % p["unread"])
    if p.get("undeliverable"):
        extra.append("%d undeliverable" % p["undeliverable"])
    if p["usd_24h"]:
        extra.append("24 h %.2f\u00a0$ (token %.2f\u00a0$)" % (p["usd_24h"], p["usd_24h_token"]))
    return head + (" · " + " · ".join(extra) if extra else "")


#: en dessous de cette largeur, un agent s'écrit sur deux lignes (pas de tableau)
NARROW_WIDTH = 90


def _last_update(a: dict, now: float) -> str:
    """« dernière avancée il y a 12m : … » (L96)."""
    last = a["last_update"]
    return "progress %s ago: %s" % (_span(now - last["ts"]), last["text"])


def _duration_cell(a: dict) -> str:
    """L157 : la colonne courte DURÉE — écoulé/estimé du lot en cours
    (« 1h10/2h », « 2h » pas commencé, « 2h40/2h! » dépassé, « — »)."""
    from . import estimates
    return estimates.cell(a.get("lot_estimate")) if a.get("lot") else "—"


def _doing(a: dict, now: float | None = None) -> str:
    if a["lot"]:
        doing = "#%s %s" % (a["lot"]["id"], a["lot"]["title"])
        if a["open_lots"] > 1:
            doing += " (+%d)" % (a["open_lots"] - 1)
        if a.get("on_task_since_ts") and now is not None:
            doing += " (for %s)" % _span(now - a["on_task_since_ts"])
        return doing
    if a["task"]:
        return "turn: " + a["task"]
    return "—"


def _watch(a: dict, now: float) -> str:
    """L121: « watch: every 30m on laptop, last sent 12 min ago »."""
    from .notify import duration
    from .watch import every_text
    w = a["watch"]
    last = ("last sent %s ago" % duration(now - w["last_sent_ts"])
            if w.get("last_sent_ts") is not None else "never sent")
    return "watch: every %s on %s, %s" % (every_text(w["every_s"]), w["host"], last)


def format_lines(view: dict, width: int | None = None, *, show_inactive: bool = False,
                 indent: str = "") -> list[str]:
    """Les lignes de la vue (sans titre) : un bloc par projet, coupé à `width`.

    Large : un tableau par projet. Étroit (< `NARROW_WIDTH`) : deux lignes par
    agent (état, paiement, dépense, non-lus ; puis le lot en cours)."""
    if width is None:
        width = shutil.get_terminal_size((100, 24)).columns
    width = max(36, min(int(width), 160))
    narrow = width < NARROW_WIDTH
    now = view["generated_ts"]
    out: list[str] = []

    def wrap(text: str, first: str, rest: str | None = None) -> None:
        out.extend(textwrap.wrap(text, width, initial_indent=first,
                                 subsequent_indent=rest if rest is not None else first + "  ")
                   or [first])

    shown = [p for p in view["projects"] if p["active"] or show_inactive]
    hidden = [p for p in view["projects"] if not (p["active"] or show_inactive)]
    if not shown:
        out.append(indent + "no active project")
    name_w = min(max([len(_display_name(a)) for p in shown for a in p["agents"]] + [6]), 20)
    for p in shown:
        if out:
            out.append("")
        wrap(_headline(p), indent)
        for warning in p["warnings"]:
            wrap("! " + warning, indent + "  ")
        if p["agents"] and not narrow:
            out.append(indent + "  %-*s %-19s %-7s %8s %4s %-9s %s" % (
                name_w, "AGENT", "STATE", "PAY", "24H $", "UNRD", "DURATION", "CURRENT LOT"))
        for a in p["agents"]:
            pay = _FR_PAYMENT.get(a["payment"], "?")
            if narrow:
                # espace insécable avant « $ » : la coupure ne l'isole jamais
                wrap("%s — %s · %s · %.2f\u00a0$ · %d unread" % (
                    _display_name(a), state_label(a, now), pay, a["usd_24h"], a["unread"]),
                    indent + "  ")
                if _doing(a) != "—":
                    cell = _duration_cell(a)
                    wrap(_doing(a, now) + (" · duration %s" % cell if cell != "—" else ""),
                         indent + "    ")
                if a.get("last_update"):
                    wrap(_last_update(a, now), indent + "    ")
                if a["reason"]:
                    wrap("reason: " + a["reason"], indent + "    ")
                if a.get("watch"):
                    wrap(_watch(a, now), indent + "    ")
                continue
            head = indent + "  %-*s %-19s %-7s %8.2f %4d %-9s " % (
                name_w, _display_name(a)[:name_w], state_label(a, now)[:19], pay,
                a["usd_24h"], a["unread"], _duration_cell(a)[:9])
            out.append(head + _short(_doing(a, now), max(12, width - len(head))))
            if a.get("last_update"):
                pad = indent + "  " + " " * (name_w + 1)
                out.append(pad + _short(_last_update(a, now), max(20, width - len(pad))))
            if a["reason"]:
                pad = indent + "  " + " " * (name_w + 1)
                out.append(pad + _short("reason: " + a["reason"], max(20, width - len(pad))))
            if a.get("watch"):
                pad = indent + "  " + " " * (name_w + 1)
                out.append(pad + _short(_watch(a, now), max(20, width - len(pad))))
        for lot in p["lots_without_agent"]:
            why = _FR_WHY.get(lot["why"], lot["why"])
            if "%s" in why:
                why = why % lot["assignee"]
            wrap("no agent: #%s %s — %s (%s)" % (
                lot["id"], lot["state"], _short(lot["title"], 40), why), indent + "  ")
    if hidden:
        out.append("")
        wrap("dormant (no active agent, no open lot): " + ", ".join(
            "%s (%s)" % (project_label(p["name"]), ", ".join(a["name"] for a in p["agents"]))
            for p in hidden), indent)
    cut = (view.get("truncated") or {}).get("lots")
    if cut:
        wrap("TRUNCATED: read %d of %d open lots (limit %d)" % (
            cut["shown"], cut["total"], cut["limit"]), indent)
    return out


def format_text(view: dict, width: int | None = None, *, show_inactive: bool = False) -> str:
    projects = [p for p in view["projects"] if p["active"]]
    # L243 : un agent multi-projets est listé dans plusieurs groupes mais
    # compté une fois dans le total
    agents = len({a["name"] for p in view["projects"] for a in p["agents"]})
    lots = sum(p["lots_open"] for p in view["projects"])
    title = "projects — %s (%d active, %d agent(s), %d open lot(s))" % (
        time.strftime("%H:%M", time.localtime(view["generated_ts"])), len(projects),
        agents, lots)
    if width is None:
        width = shutil.get_terminal_size((100, 24)).columns
    width = max(36, min(int(width), 160))
    from . import decisions as decisions_mod
    head = decisions_mod.headline(view.get("decisions"), view["generated_ts"])
    lines = textwrap.wrap(head, width, subsequent_indent="  ") if head else []
    lines += textwrap.wrap(title, width, subsequent_indent="  ")
    return "\n".join(lines + [""] + format_lines(view, width, show_inactive=show_inactive))


# --------------------------------------------------------------------------
# entrée
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh projects", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="ameesh-projects/1 schema")
    parser.add_argument("--project", default=None, help="a single project (team)")
    parser.add_argument("--all", action="store_true",
                        help="also show dormant projects (no active agent, no lot)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    cfg = config_mod.load()
    try:
        db = db_mod.connect(cfg)
        try:
            db_mod.require_schema(db)
            view = snapshot(db, project=args.project, viewer=viewer_of_session())
        finally:
            db.close()
    except db_mod.SchemaMissing as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.Unavailable as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(view, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(format_text(view, show_inactive=args.all or bool(args.project)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

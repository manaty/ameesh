# SPDX-License-Identifier: AGPL-3.0-only
"""Lots stagnants et « en attente de quoi, de qui » — module UNIQUE (L26 + L29).

Appelé par l'alerte `stale_lot` (`ameesh alerts`, L26), par `ameesh progress`
et par `ameesh work list/show` (L29) : les trois vues disent la même chose.

**Activité** d'un lot : modification de sa ligne, transition ou note,
jalon, action liée, message lié (`agent_mailbox.work_item_id`). Un lot
**stagnant** est un lot ni fusionné (`merged`, `promoted`) ni fermé
(`closed`, L29) sans activité depuis un seuil (défaut 6 h ; `--stale-after`,
`AMEESH_STALE_AFTER`).

L368: a future planned start, an explicit open commitment/plan dependency on
another open lot, or a dated external hold (`gate:<name>` in a commitment's
`depends_on`, ended by its due day) defers stagnation; `planned_waits` resolves
those sources for all three views, without interpreting notes or changing
activity.

**Attente** (`waiting`) : `{what, who, label}`, déduite de l'état, des jalons
(L10, lus par `progress._jalons_de_lot`) et des actions, jamais inventée
(`who` est None quand ameesh ne sait pas qui). Ordre :

1. une action du lot qui attend un humain — approbation (`proposed`) ou
   réconciliation (`unknown`) — passe avant tout (`merge-approval`,
   `merge-outcome` pour la fusion `git-merge`, `decision` sinon) ;
2. `waiting_human` → `decision` (du responsable de la fiche du lot) ;
3. un verdict `blocked` portant sur le dernier gel (même SHA, même quand le
   gel a été renouvelé après l'avis) → `fix` (l'auteur) ;
4. puis selon l'état : `start`, `build`, `unblock`, `freeze`, `verdict`, `merge`.
   #4028 : un lot revenu en `build` avec un GO courant (retiré d'un paquet)
   attend `fix` de son assigné, pas `build`.

#2511 : une fusion d'un lot du canon (branche `canon/…`, dépôt `manaty/home`)
attend son **avatar**, qui fusionne ce dépôt ; aucun paquet ameesh ne le porte.

`waiting_for` (forme d'origine de L26, champ du même nom de `ameesh-alert/1`)
en est le résumé en un mot : `verdict`, `correction`, `fusion`,
`decision_humaine`, ou None.
"""
from __future__ import annotations

import os
import re
import time
from typing import Iterable

from . import work_lifecycle as lifecycle
from .modules import registry
from . import storage

#: seuil par défaut d'un lot stagnant (secondes)
DEFAULT_THRESHOLD_S = 6 * 3600.0
STALE_ENV = "AMEESH_STALE_AFTER"
#: ce qu'un lot peut attendre, forme résumée de L26 (valeurs de `waiting_for`)
WAITING_FOR = ("verdict", "correction", "fusion", "decision_humaine")
#: ce qu'un lot peut attendre, forme détaillée (`waiting.what`)
WHATS = ("start", "build", "freeze", "verdict", "fix", "merge-approval", "merge", "merge-outcome",
         "decision", "unblock", "packet", "footprint", "criterion")
_LEGACY = {"freeze": "correction", "verdict": "verdict", "fix": "correction", "merge": "fusion",
           "decision": "decision_humaine", "merge-approval": "decision_humaine",
           "merge-outcome": "decision_humaine", "packet": "fusion", "footprint": "fusion"}
#: états d'un lot qui n'attend plus rien
DONE_STATES = lifecycle.COMPLETED
#: états d'action qui attendent un humain
_HUMAN_ACTION_STATES = ("proposed", "unknown")
MERGE_CONNECTOR = registry.merge_connector()

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdj]?)\s*$", re.I)
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "j": 86400}


class StaleError(ValueError):
    """Seuil illisible."""


def parse_duration(text: str) -> float:
    """« 90m », « 6h », « 2d »/« 2j », « 3600 » → secondes (strictement positif)."""
    match = _DURATION_RE.match(text or "")
    if not match or float(match.group(1)) <= 0:
        raise StaleError("unreadable duration: %r (90m, 6h, 2d...)" % text)
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


def stale_after(text: str | None = None, env: dict | None = None) -> float:
    """Le seuil : option, sinon `AMEESH_STALE_AFTER`, sinon 6 h."""
    env = os.environ if env is None else env
    value = text or env.get(STALE_ENV)
    return parse_duration(value) if value else DEFAULT_THRESHOLD_S


# --------------------------------------------------------------------------
# activité
# --------------------------------------------------------------------------

def last_activity(item: dict, events: Iterable[dict] = (), milestones: Iterable[dict] = (),
                  actions: Iterable[dict] = (), messages_ts: float | None = None,
                  events_ts: float | None = None) -> float | None:
    """Dernière activité : ligne du lot, transition ou note, jalon, action, message.

    `events_ts` porte le dernier instant du journal quand `events` ne contient
    que les transitions (`lot_transitions`) : une note récente ne doit pas
    disparaître de l'activité (#1647)."""
    stamps = [item.get("updated_ts"), item.get("created_ts"), messages_ts, events_ts]
    stamps += [e.get("created_ts") for e in events]
    stamps += [m.get("at_ts") for m in milestones]
    stamps += [a.get("updated_ts") or a.get("created_ts") for a in actions]
    stamps = [float(s) for s in stamps if s is not None]
    return max(stamps) if stamps else None


def stale(state: str, last_ts: float | None, now: float, threshold: float) -> dict | None:
    """`{since_ts, idle_s, threshold_s}` si le lot ouvert n'a rien fait depuis le seuil."""
    if state in DONE_STATES or last_ts is None:
        return None
    idle = now - float(last_ts)
    if idle < threshold:
        return None
    return {"since_ts": round(float(last_ts), 3), "idle_s": int(idle),
            "threshold_s": int(threshold)}


# --------------------------------------------------------------------------
# attente
# --------------------------------------------------------------------------

_LABELS = {
    "start": ("start by %s", "assignment (lot unassigned)"),
    "build": ("work by %s", "work (lot unassigned)"),
    "freeze": ("freeze by %s", "freeze (lot unassigned)"),
    "verdict": ("verdict by %s", "verdict from a reviewer (none designated)"),
    "fix": ("fix by %s", "fix (author not designated)"),
    "merge-approval": ("merge approval by %s", "merge approval"),
    "merge": ("merge by %s", "merge (executor not designated)"),
    "merge-outcome": ("merge outcome unknown: reconciliation by %s",
                      "merge outcome unknown: reconciliation"),
    "decision": ("human decision by %s", "human decision"),
    "unblock": ("unblocking by %s", "unblocking"),
    # #2335 : le lot est déclaré dans un paquet ouvert ; il attend sa fusion,
    # pas un exécuteur de lot (le composeur/pilote porte le paquet).
    "packet": ("packet merge of %s", "packet merge"),
    # #11743 : lot démarrable retenu par l'empreinte d'un ou plusieurs
    # occupants (validé non empilé, en cours, etc.) — la vraie raison.
    "footprint": ("footprint of %s (#3185)", "footprint (#3185)"),
    # #10366 : fusionné, fermeture retenue pour critère d'acceptation non
    # vérifié : la mesure de l'assigné est due, pas une fusion.
    "criterion": ("acceptance criterion check by %s (merged, closing withheld)",
                  "acceptance criterion check (merged, closing withheld; no assignee)"),
}
#: display labels of the `who_state` values (the values stay as stored/emitted)
_STATE_LABELS = {"inconnu": "unknown", "arrêté": "stopped", "externe": "external session"}


def _waiting(what: str, who) -> dict:
    if isinstance(who, (list, tuple)):
        who = ", ".join(str(w) for w in who if w) or None
    who = who or None
    with_who, without = _LABELS[what]
    return {"what": what, "who": who, "label": with_who % who if who else without}


#: #2511 : les lots du canon (dépôt `manaty/home`) nomment leur branche
#: `canon/<lot>-…` ; leur fusion est celle de l'avatar, hors des paquets ameesh.
CANON_BRANCH_PREFIX = "canon/"


def canon_target(item: dict) -> bool:
    """#2511 : ce lot cible-t-il le dépôt du canon (manaty/home) ?

    Sa branche (ou sa cible) est alors `canon/<lot>-…` : aucun paquet ameesh
    ne la porte, la fusion revient à l'avatar et non au pilote/composeur."""
    return any(str(item.get(key) or "").startswith(CANON_BRANCH_PREFIX)
               for key in ("branch", "branch_target"))


def _merge_wait(actions: list[dict], responsible, assignee, *,
                canon: bool = False) -> dict:
    """L'attente d'une fusion : la dernière action `git-merge` tranche (L26).

    #2511 : un lot du canon (manaty/home) attend l'avatar, qui fusionne son
    dépôt ; une approbation d'action ne change pas ce porteur."""
    merges = [a for a in actions if a.get("connector") == MERGE_CONNECTOR]
    last = merges[-1] if merges else None
    if last is not None:
        if last.get("state") == "failed":
            return _waiting("fix", assignee)
        if last.get("state") == "approved" and not canon:
            return _waiting("merge", last.get("proposed_by"))
    if canon:
        return dict(_waiting("merge", "avatar"), canon=True)
    return _waiting("merge", responsible)


def outside_train(item: dict, milestones, cfg, *, memo: dict | None = None) -> str:
    """#9813 : le dépôt `owner/repo` du lot quand sa cible est **déclarée** hors
    train (`radar.projects.<p>.packets = false`, `packet_guard.without_packet`),
    sinon "".

    Le dépôt est celui que nomme la marque machine du gel courant
    (`ameesh-freeze-repo`, #6735 : un lot nexlink dont la PR vit dans
    manaty-its), sinon celui du lot (`work.lot_repository`). Sans configuration,
    cible ou dépôt lisibles : "" (le doute garde l'attente générique)."""
    if cfg is None:
        return ""
    from . import packet_guard, plan_git, review_authors, work
    repo = review_authors.freeze_repository(plan_git.latest_freeze(list(milestones or ())))
    if not repo:
        try:
            repo = work.lot_repository(item, cfg)
        except Exception:  # noqa: BLE001 - dépôt illisible : aucune preuve
            return ""
    target = str(item.get("branch_target") or "").strip()
    if not repo or not target:
        return ""
    key = (repo, target)
    if memo is not None and key in memo:
        return memo[key]
    try:
        found = repo if packet_guard.without_packet(repo, target, cfg) else ""
    except Exception:  # noqa: BLE001 - une vue ne tombe pas sur la déclaration
        found = ""
    if memo is not None:
        memo[key] = found
    return found


def outside_train_merge(detail: dict | None, item: dict, repo: str) -> dict | None:
    """#9813 : l'attente « merge » sans exécutant d'un lot dont le dépôt est
    hors train nomme son exécutant : l'auteur (l'assigné), au feu du pilote
    (§2 sensible). Sans assigné, l'attente le dit au lieu de rester muette.
    Une autre attente, ou un exécutant déjà nommé, est rendue telle quelle."""
    if not repo or not detail or detail.get("what") != "merge" \
            or detail.get("who") or detail.get("canon"):
        return detail
    assignee = item.get("assignee") or None
    if assignee:
        label = ("merge by %s (repository %s outside the train: "
                 "the author merges at the pilot's fire)" % (assignee, repo))
    else:
        label = ("merge (repository %s outside the train: merged by the lot's "
                 "author at the pilot's fire; no author assigned)" % repo)
    return dict(detail, who=assignee, label=label, outside_train=repo)


def waiting(item: dict, jalons: dict, actions: Iterable[dict] = (), *,
            responsible: str | None = None,
            review_class: str | None = None,
            criterion_withheld: float | None = None) -> dict | None:
    """Ce qu'attend un lot ouvert, et de qui : `{what, who, label}` (voir le module).

    `jalons` : la forme de `progress._jalons_de_lot` ; `responsible` : le
    responsable humain de la fiche WorkPackage du lot, s'il en a une.
    `review_class` : la classe de revue du lot (`lot_class.LIGHT`, ...) quand
    l'appelant l'a résolue ; la relecture d'un lot **léger** suit la fusion
    (§2), donc un lot léger sans verdict courant attend la fusion, pas un
    verdict (#1822). `None` (classe inconnue) garde l'attente prudente d'un
    verdict ou gel manquant, sans deviner aucune classe.
    `criterion_withheld` (#10366) : l'instant de la retenue « critère » encore
    ouverte (`criterion_wait`) ; un lot `validated` ainsi retenu attend la
    mesure de son assigné, pas la fusion."""
    state = item.get("state") or ""
    assignee = item.get("assignee") or None
    canon = canon_target(item)
    if state in DONE_STATES:
        return None
    actions = list(actions)
    # 1. une action qui attend un humain passe avant tout (L26)
    for act in reversed(actions):
        if act.get("state") not in _HUMAN_ACTION_STATES:
            continue
        approvers = list(act.get("approvers") or []) or responsible
        if act.get("connector") == MERGE_CONNECTOR:
            if act["state"] == "proposed":
                return _waiting("merge-approval", approvers)
            return _waiting("merge-outcome", responsible)
        return _waiting("decision", approvers if act["state"] == "proposed" else responsible)
    if state == lifecycle.WAITING_HUMAN:
        return _waiting("decision", responsible)
    # 3. un verdict bloquant ne compte que s'il suit le dernier gel (L26)
    if jalons.get("verdict_kind") == "blocked" and jalons.get("verdict_current"):
        return _waiting("fix", assignee)
    if state == lifecycle.BLOCKED:
        return _waiting("unblock", responsible or assignee)
    if state == lifecycle.REQUESTED:
        # #3447 : un lot réservé à un exécutant externe n'est pas « sans
        # assigné » ; l'attente le nomme (et `with_availability` dit « session
        # externe, <responsable> »).
        return _waiting("start", assignee or (item.get("external_executor") or None))
    if state == lifecycle.IN_PROGRESS:
        if jalons.get("verdict_kind") == "ok" and jalons.get("verdict_current"):
            # #4028 : revenu en build après son GO courant (retiré d'un paquet
            # pour un test négatif, #3487) : le correctif de l'assigné est dû,
            # jusqu'au regel qui rend ce GO caduc.
            return _waiting("fix", assignee)
        return _waiting("build", assignee or (item.get("external_executor") or None))
    if state == lifecycle.VALIDATED:
        if criterion_withheld is not None:
            return _waiting("criterion", assignee)
        return _merge_wait(actions, responsible, assignee, canon=canon)
    # qa : en revue — approuvé par un verdict `ok` courant, ou dispensé de
    # re-verdict par le pilote (#1979 : résolution de composition mécanique,
    # canon §11 bis/#87), ou lot léger dont la relecture suit la fusion
    # (#1822, §2) ; dans tous les cas la suite est la fusion, et aucun rappel
    # ne part à un relecteur.
    freeze_declared = jalons.get("freeze_declared", jalons.get("frozen") is not None)
    if (freeze_declared and jalons.get("verdict_kind") == "ok"
            and jalons.get("verdict_current")) \
            or jalons.get("verdict_required", True) is False:
        return _merge_wait(actions, responsible, assignee, canon=canon)
    from . import lot_class  # import tardif : lot_class lit work et canon
    if review_class == lot_class.LIGHT:
        # §2 : la relecture d'un lot léger suit la fusion ; aucun verdict
        # n'est dû avant, même si un relecteur est désigné (#1822).
        return _merge_wait(actions, responsible, assignee, canon=canon)
    if state in lifecycle.TO_VALIDATE and not freeze_declared:
        return _waiting("freeze", assignee)
    if jalons.get("pending_reviewers"):
        return _waiting("verdict", jalons["pending_reviewers"])
    return _waiting("verdict", jalons.get("reviewer"))


def class_value(reading: dict | None) -> str | None:
    """La classe d'une lecture `lot_class.of_lot`, ou None au moindre doute.

    Un doute (dépôt, gel ou politique illisibles) ne devine aucune classe :
    l'appelant garde l'attente prudente (#1822)."""
    if not isinstance(reading, dict) or reading.get("doubt"):
        return None
    return str(reading.get("class") or "") or None


def review_class_of(db, row: dict, *, cfg=None, memo: dict | None = None,
                    milestones: list | None = None) -> str | None:
    """La classe de revue du lot `row`, lue une fois par passage (`memo`).

    Les jalons préchargés et le canon partagé dans `memo` évitent une lecture
    unitaire des jalons et un chargement du canon pour chaque lot.
    `lot_class.of_lot` ne lève jamais ; la lecture reste donc sûre dans une vue
    groupée, et tout doute rend None (attente prudente, #1822)."""
    from . import lot_class, work

    def read_canons():
        if memo is None:
            return work.configured_canons(cfg)
        if "canons" not in memo:
            memo["canons"] = work.configured_canons(cfg)
        return memo["canons"]

    rid = int(row["id"])
    if memo is not None and rid in memo:
        return memo[rid]
    try:
        value = class_value(lot_class.of_lot(db, rid, cfg=cfg, item=row,
                                            milestones=milestones, canons=read_canons))
    except Exception:  # noqa: BLE001 - une vue ne tombe pas sur la classe
        value = None
    if memo is not None:
        memo[rid] = value
    return value


#: attentes dont le `who` est un agent qui doit travailler (L36)
_AGENT_WAITS = ("start", "build", "freeze", "fix", "verdict")


def agent_states(db) -> dict[str, str]:
    """`{nom: état}` de tous les agents du registre (`progress.agent_state`)."""
    return agent_availability(db)[0]


def agent_availability(db) -> tuple[dict[str, str], dict[str, str | None]]:
    """`({nom: état}, {nom externe: responsable ou None})` en une lecture (L37)."""
    return availability_of(storage.of(db).progress.agents(None))


def availability_of(rows: Iterable[dict]) -> tuple[dict[str, str], dict[str, str | None]]:
    """Les deux tables de `with_availability` depuis des lignes d'agents."""
    from . import progress  # import tardif : progress importe ce module

    rows = list(rows)
    states = {r["name"]: progress.agent_state(r) for r in rows}
    externals = {r["name"]: (r.get("responsible") or None) for r in rows
                 if r.get("mode") == "externe"}
    return states, externals


def with_availability(detail: dict | None, states: dict[str, str] | None,
                      externals: dict[str, str | None] | None = None) -> dict | None:
    """Dit quand celui qu'attend un lot ne peut pas travailler (L36, décision 0030).

    Un agent absent du registre est « inconnu », un agent arrêté (ou mort) est
    « arrêté » : l'étiquette le dit, et `who_state` le porte pour les outils.
    L37 : un agent EXTERNE (`externals`, nom → responsable) est une session
    humaine qu'ameesh ne réveille pas : « (session externe, <responsable>) »,
    `who_state` = `externe` et `responsible` = l'humain qui porte le lot.
    Les humains (`human:…`) et les attentes sans agent ne sont pas touchés."""
    if not detail or states is None or detail.get("what") not in _AGENT_WAITS:
        return detail
    if not detail.get("who"):
        return detail
    externals = externals or {}
    notes: dict[str, str] = {}
    responsible: str | None = None
    for name in (n.strip() for n in str(detail["who"]).split(",")):
        if not name or name.startswith("human:"):
            continue
        state = states.get(name)
        if state is None:
            notes[name] = "inconnu"
        elif name in externals:
            notes[name] = "externe"
            responsible = responsible or externals[name]
        elif state == "stopped":
            notes[name] = "arrêté"
    if not notes:
        return detail
    single = len(notes) == 1 and "," not in str(detail["who"])
    if single and next(iter(notes.values())) == "externe":
        suffix = " (external session, %s)" % (responsible or "no responsible")
    elif single:
        suffix = " (agent %s)" % _STATE_LABELS[next(iter(notes.values()))]
    else:
        suffix = " (%s)" % ", ".join(
            "%s %s" % (n, _STATE_LABELS[st]) for n, st in notes.items())
    out = dict(detail, label=detail["label"] + suffix,
               who_state=notes if len(notes) > 1 else next(iter(notes.values())))
    if "externe" in notes.values():
        out["responsible"] = responsible
    return out


def legacy(detail: dict | None) -> str | None:
    """Le résumé en un mot (forme L26, `ameesh-alert/1`)."""
    return _LEGACY.get((detail or {}).get("what"))


def waiting_for(item: dict, events: Iterable[dict], milestones: Iterable[dict],
                actions: Iterable[dict], *, responsible: str | None = None) -> str | None:
    """Forme d'origine de L26 : un mot de `WAITING_FOR`, ou None."""
    from . import progress  # import tardif : progress importe ce module

    actions = list(actions)
    jalons = progress._jalons_de_lot(item, list(events), actions, list(milestones))
    return legacy(waiting(item, jalons, actions, responsible=responsible))


# --------------------------------------------------------------------------
# lecture groupée (alerte stale_lot, work list, progress)
# --------------------------------------------------------------------------

def criterion_notes(store, rows: Iterable[dict]) -> dict[int, list]:
    """#10366 : les notes de critère (retenue, « critère vérifié ») des seuls
    lots `validated` de `rows`, par lot — une lecture ciblée
    (`lot_hold_events`), jamais le texte des notes ordinaires."""
    ids = [int(r["id"]) for r in rows if r.get("state") == lifecycle.VALIDATED]
    if not ids:
        return {}
    from . import work
    out: dict[int, list] = {}
    for ev in store.lot_hold_events(ids, work.CRITERION_NOTE_PATTERNS):
        if ev.get("note"):
            out.setdefault(int(ev["work_item_id"]), []).append(ev)
    return out


def criterion_wait(notes: Iterable[dict] | None, jalons: dict) -> float | None:
    """#10366 : l'instant de la retenue « critère » ouverte depuis le dernier
    gel (même règle que le débit, `work.criterion_withheld_at`), ou None. Sans
    gel, aucune retenue : elle n'existe qu'après la fusion d'une tête gelée."""
    since = jalons.get("last_frozen")
    if since is None or not notes:
        return None
    from . import work
    return work.criterion_withheld_at(notes, since)


def _grouped(st, ids: list[int]) -> tuple[dict, dict, dict, dict, dict, list]:
    events: dict = {}
    milestones: dict = {}
    actions: dict = {}
    messages: dict = {}
    last_events: dict = {}
    hold_events: list = []
    if ids:
        # #1647 : les vues groupées ne lisent que les transitions ; le texte
        # des notes (des mégaoctets) n'est ni transféré ni recopié, et le
        # dernier instant du journal vient d'une agrégation.
        for ev in st.progress.lot_transitions(ids):
            events.setdefault(int(ev["work_item_id"]), []).append(ev)
        for row in st.progress.lot_event_last(ids):
            last_events[int(row["work_item_id"])] = float(row["last_ts"])
        # #1664 : le flux ciblé des retenues (transitions + notes hold/levée),
        # lu une fois pour toute la vue.
        from . import planned_waits
        hold_events = list(st.progress.lot_hold_events(
            ids, planned_waits.HOLD_NOTE_PATTERNS))
        for ms in st.progress.lot_milestones(ids):
            milestones.setdefault(int(ms["work_item_id"]), []).append(ms)
        for act in st.progress.lot_actions(ids):
            actions.setdefault(int(act["work_item"]), []).append(act)
        for row in st.progress.lot_messages(ids):
            messages[int(row["work_item_id"])] = row.get("last_ts")
    return events, milestones, actions, messages, last_events, hold_events


def describe(db, rows: list[dict], *, now: float | None = None,
             threshold: float = DEFAULT_THRESHOLD_S,
             open_items: list[dict] | None = None,
             cfg=None, review_class: dict | None = None) -> dict[int, dict]:
    """Pour chaque lot (lignes de `work_items`) : `{waiting, waiting_for,
    last_activity_ts, project, stale}`. `project` (#705, lu par
    `projects.lot_project`) : le projet du lot, dont l'orchestrateur est
    prévenu quand un lot en qa n'a pas de relecteur désigné. Une lecture
    groupée, aucune requête par lot.

    `cfg` et `review_class` (#1822) : le contexte de résolution de la classe de
    revue. La classe n'est lue — une fois par passage — que pour les lots dont
    l'attente serait un verdict : un lot léger attend la fusion, pas un verdict
    (§2). `review_class` porte les classes déjà résolues par l'appelant
    (`{id: classe ou None}`) ; une classe absente ou douteuse garde l'attente
    prudente d'un verdict, sans deviner.

    `unreadable` (#1107) : un lot dont la ligne ne se lit pas (horodatage
    textuel…) est isolé — l'erreur y est rendue, ses autres champs restent
    vides (aucun instant ni attente inventés) et les autres lots sont décrits
    normalement."""
    from . import progress  # import tardif : progress importe ce module
    from . import projects

    now = time.time() if now is None else float(now)
    st = storage.of(db)
    ids = [int(r["id"]) for r in rows]
    packages = {p["id"]: p for p in st.packages.all(include_absent=True)}
    agents = st.progress.agents(None)
    states, externals = availability_of(agents)
    agent_projects = {r["name"]: projects.agent_project(r) for r in agents}
    # #2346 : un nom nu du registre reste un agent ; `human:<nom>` est l'autre
    # acteur (voir progress._same_actor).
    agent_names = {r["name"] for r in agents if r.get("name")}
    events, milestones, actions, messages, last_events, hold_events = _grouped(st, ids)
    criteria = criterion_notes(st.progress, rows)
    from . import planned_waits
    from . import work_dependencies
    dependencies = work_dependencies.grouped(db, ids)
    # #1664 : le flux ciblé est déjà lu ici (transitions + notes hold/levée) ;
    # les holds explicites en viennent, sans deuxième lecture.
    waits = planned_waits.read(
        db, rows, now=now, packages=packages, open_items=open_items,
        dependencies=[e for edges in dependencies.values() for e in edges],
        holds=planned_waits.pilot_holds(db, hold_events))
    # #11743 : un lot intake sans porteur retenu par l'empreinte attend son
    # occupant, pas un exécuteur — la file dit la vraie raison
    # « footprint of #… (#3185) » (même décision que la garde et le SLO).
    start_candidates = [
        row for row in rows
        if str(row.get("state") or "") == lifecycle.REQUESTED
        and not str(row.get("assignee") or "").strip()
        and not str(row.get("external_executor") or "").strip()]
    footprint: dict = {}
    if start_candidates:
        from . import sous_utilisation
        try:
            lots = open_items
            occupants = None
            if lots is None:
                # #11743 : mêmes lignes que la décision d'occupation
                # (`occupant_rows`) — une seule lecture groupée, sans sonde de
                # colonnes optionnelles, et la file ne paie pas un tour de plus.
                occupants = st.work_footprints.occupant_rows()
                lots = occupants
            footprint = sous_utilisation.footprint_blockers(
                db, start_candidates, lots, store=st,
                occupant_rows=occupants)
        except Exception:  # noqa: BLE001 — une vue ne tombe pas sur l'empreinte
            footprint = {}
    out: dict[int, dict] = {}
    classes: dict = {}
    outside: dict = {}
    known = review_class or {}
    for row in rows:
        rid = int(row["id"])
        acts = actions.get(rid, [])
        package = packages.get(row.get("package_id")) or {}
        try:
            jalons = progress._jalons_de_lot(row, events.get(rid, []), acts,
                                             milestones.get(rid),
                                             agents=agent_names)
            withheld = criterion_wait(criteria.get(rid), jalons)
            detail = waiting(row, jalons, acts,
                             responsible=package.get("responsible"),
                             criterion_withheld=withheld)
            # #1822 : la classe n'est lue que pour un lot qui attendrait un
            # verdict ; déjà résolue par l'appelant, elle ne l'est pas relue.
            if detail is not None and detail.get("what") in ("verdict", "freeze"):
                cls = known[rid] if rid in known else review_class_of(
                    db, row, cfg=cfg, memo=classes, milestones=milestones.get(rid, []))
                if cls:
                    detail = waiting(row, jalons, acts,
                                     responsible=package.get("responsible"),
                                     review_class=cls)
            if detail is not None and detail.get("what") == "merge" and not detail.get("who"):
                # #9813 : un dépôt compagnon hors train (packets = false) a un
                # exécutant déclaré ; « executor not designated » était muet.
                detail = outside_train_merge(detail, row, outside_train(
                    row, milestones.get(rid), cfg, memo=outside))
            detail = with_availability(detail, states, externals)
            wait = waits.get(rid)
            if wait is not None and wait.get("what") == "packet":
                # #2335/A1 : le lot est transporté par un paquet ouvert ; il
                # n'attend pas un exécuteur de lot. Le libellé « merge
                # (executor not designated) » était faux et l'escalade sans
                # objet.
                detail = _waiting("packet", "#%s" % wait.get("vehicle"))
            elif (wait and wait.get("what") == "landing"
                  and detail and detail.get("what") == "merge"):
                # #1945 : un atterrissage déclaré est plus précis que le libellé
                # générique « merge (executor not designated) » ; le registre
                # nomme le véhicule, son étape, sa tête et l'échéance.
                detail = dict(detail, who=None, label=work_dependencies.wait_label(wait))
            elif (detail is not None and detail.get("what") == "start"
                  and wait is None and rid in footprint):
                # #11743 : la garde d'empreinte retient le lot — la file
                # nomme les occupants au lieu de « assignment (lot unassigned) ».
                detail = _waiting("footprint", [
                    "#%d" % int(blocker["id"]) for blocker in footprint[rid]])
            last = last_activity(row, events.get(rid, []), milestones.get(rid, []), acts,
                                 messages.get(rid), events_ts=last_events.get(rid))
            project = projects.lot_project(row, agent_projects,
                                           package_team=package.get("team"))
        except Exception as exc:  # noqa: BLE001 — un lot ne fait pas tomber la lecture
            # #1107 : une ligne illisible (horodatage textuel…) est isolée ;
            # aucun instant ni attente inventés, le consommateur la signale
            out[rid] = {"waiting": None, "waiting_for": None, "last_activity_ts": None,
                        "project": None, "planned_wait": waits.get(rid),
                        "dependencies": dependencies.get(rid, []), "stale": None,
                        "unreadable": unreadable(exc)}
            continue
        out[rid] = {"waiting": detail, "waiting_for": legacy(detail),
                    "last_activity_ts": round(last, 3) if last is not None else None,
                    "project": project,
                    "planned_wait": waits.get(rid),
                    "dependencies": dependencies.get(rid, []),
                    # #8194 : un suivi n'est jamais inerte (même règle que
                    # `stagnant_lots`, lue par `plan.annotate`, work list/show, l'API)
                    "stale": None if rid in waits or lifecycle.is_follow_up(row) else
                             stale(row.get("state") or "", last, now, threshold),
                    "unreadable": None}
    return out


def unreadable(exc: BaseException) -> str:
    """L'erreur d'un lot illisible, telle que l'alerte `lot_unreadable` la cite."""
    return "%s: %s" % (type(exc).__name__, exc)


def stagnant_lots(db, *, threshold_s: float = DEFAULT_THRESHOLD_S,
                  now: float | None = None, limit: int = 500,
                  cfg=None, review_class: dict | None = None) -> list[dict]:
    """Les lots ouverts inactifs depuis au moins `threshold_s` secondes.

    Une ligne : id, title, state, assignee, `lot_team` (équipe du lot, L917),
    `last_activity_ts`, `idle_s`, `waiting_for` (un mot de `WAITING_FOR` ou
    None, forme L26), `waiting` (`{what, who, label}`, L29) et `project`
    (#705 : le projet du lot, dont l'orchestrateur est prévenu quand aucun
    relecteur n'est désigné). `cfg`/`review_class` : le contexte de classe de
    revue (#1822), transmis à `describe`.

    `unreadable` (#1107) : l'erreur d'un lot illisible, rendu sans instant
    ni inactivité (`last_activity_ts`, `idle_s` à None) ; None sinon."""
    from . import sous_utilisation
    now = time.time() if now is None else float(now)
    st = storage.of(db)
    # L119 (0037) : un élément de la file d'amélioration qui attend son
    # preneur n'est pas stagnant, il est en file
    # Read all open lots before filtering: deferred lots must not occupy the
    # render limit and hide an actionable stale lot or a dependency beyond it.
    open_items = st.operations.open_lots_activity(None)
    rows = []
    out = []
    for r in open_items:
        # #8194 : un suivi n'a pas de mouvement de lot à attendre : jamais inerte
        if (r.get("last_activity_ts") is None or sous_utilisation.is_backlog_item(r)
                or lifecycle.is_follow_up(r)):
            continue
        try:
            idle = now - float(r["last_activity_ts"])
        except (TypeError, ValueError) as exc:
            # #1107 : instant illisible, le lot est signalé sans durée inventée
            out.append(_unreadable_line(r, unreadable(exc)))
            continue
        if idle >= float(threshold_s):
            rows.append(r)
    described = describe(db, rows, now=now, threshold=threshold_s, open_items=open_items,
                         cfg=cfg, review_class=review_class)
    for row in rows:
        lot = int(row["id"])
        info = described[lot]
        if info["unreadable"]:
            out.append(_unreadable_line(row, info["unreadable"]))
            continue
        if info["stale"] is None:
            continue
        out.append({
            "id": lot,
            "title": row.get("title"),
            "state": row.get("state"),
            "assignee": row.get("assignee") or None,
            # #3447 : la réservation se lit sur le lot, pour que l'alerte
            # `stale_lot` nomme l'exécutant externe au lieu de « unassigned ».
            "external_executor": row.get("external_executor") or None,
            "lot_team": row.get("lot_team") or None,
            "last_activity_ts": float(row["last_activity_ts"]),
            "idle_s": int(now - float(row["last_activity_ts"])),
            "waiting_for": info["waiting_for"],
            "waiting": info["waiting"],
            "project": info.get("project"),
            "unreadable": None,
        })
    return out[:max(0, int(limit))]


def _unreadable_line(row: dict, error: str) -> dict:
    """Une ligne de `stagnant_lots` pour un lot illisible (#1107) : signalée,
    sans instant ni inactivité inventés."""
    return {"id": int(row["id"]), "title": row.get("title"), "state": row.get("state"),
            "assignee": row.get("assignee") or None, "last_activity_ts": None,
            "idle_s": None, "waiting_for": None, "waiting": None, "project": None,
            "unreadable": error}

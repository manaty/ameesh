# SPDX-License-Identifier: AGPL-3.0-only
"""#11407 — une fonctionnalité, un agent : les sous-lots s'enchaînent.

Constat (Nexlink, 14 → 29/12) : la plupart des attentes de prise disaient
« prérequis bloquant ouvert » alors que personne n'écrivait ni ne relisait ce
prérequis. Derrière un réglage de projet, un prérequis GELÉ (`qa` ou
`validated`) ne retient plus le démarrage du lot qui en dépend, pour le SEUL
agent qui porte ce prérequis : il enchaîne sur une branche empilée sur la tête
gelée, sans attendre avis ni fusion. Le sous-lot lui est réservé ; aucun autre
agent ne le prend tant que la base n'est pas fusionnée.

La règle de fusion ne bouge pas : chaque sous-lot garde ses avis sur son seul
delta, et rien ne fusionne avant sa base (`not_blocking`).

Réglage : `projects.<projet>.chained_sublots: true` dans le document du canon
(`processus/mecanique.yaml`), lu par le lecteur strict `mechanics` (revue B de
ameesh-dev3 : `release.projects` est la configuration d'hôte, refusée par
`ProjectRelease.from_config`). Un projet sans ce réglage, ou un canon
illisible, garde le comportement d'avant (#2252 : seule une base fusionnée
libère) — le doute n'enchaîne pas.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

#: la clé du réglage, dans `projects.<projet>` du document du canon
SETTING = "chained_sublots"
#: un nom sûr à écrire en littéral SQL (projet, agent)
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


@dataclass(frozen=True)
class Chain:
    """Les projets où l'enchaînement est actif, et le preneur examiné.

    `taker` None : lecture de la file (le sous-lot est listé avec son
    `chain_owner`) ; un nom : la garde de prise, qui n'exempte que les
    prérequis portés par ce preneur."""
    apps: tuple[str, ...]
    taker: str | None = None
    branch_prefixes: tuple[tuple[str, str], ...] = ()

    def prefix_for(self, app: str) -> str:
        return dict(self.branch_prefixes).get(str(app or "").casefold(), "lot/")

    def for_taker(self, name: str | None) -> "Chain":
        return replace(self, taker=(str(name).strip() or None) if name else None)


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def from_config(cfg) -> Chain | None:
    """Le réglage lu au canon appliqué (`mechanics.configured`), ou None.

    Aucun projet réglé, pas de configuration, ou un canon illisible : None —
    la règle d'avant, plus stricte, jamais un enchaînement supposé."""
    if cfg is None:
        return None
    from . import mechanics
    try:
        document = mechanics.configured(cfg)
    except mechanics.MechanicsError:  # canon illisible : on n'enchaîne pas
        return None
    return of_document(document)


def of_document(document) -> Chain | None:
    """Les projets du document compilé qui portent `chained_sublots`."""
    apps = sorted({str(item.name).strip().casefold()
                   for item in getattr(document, "overrides", ()) or ()
                   if getattr(item, SETTING, False) is True
                   and _SAFE.match(str(item.name).strip())})
    get_conventions = getattr(document, "conventions_for", None)
    prefixes = tuple((app, get_conventions(app).lot_branch_prefix)
                     for app in apps) if get_conventions else ()
    return Chain(tuple(apps), branch_prefixes=prefixes) if apps else None


def of_apps(apps) -> Chain | None:
    """La règle reçue à la frontière du stockage : une liste de projets
    (JSON, transport médié compris), ou None."""
    names = sorted({str(app).strip().casefold() for app in apps or ()
                    if _SAFE.match(str(app).strip())})
    return Chain(tuple(names)) if names else None


def apps_of(cfg) -> list[str] | None:
    """`from_config` pour la frontière du stockage : la liste, ou None."""
    chain = from_config(cfg)
    return list(chain.apps) if chain is not None else None


def kwargs(cfg) -> dict:
    """Les mots-clés de stockage du réglage : `{"chain_apps": [...]}` quand un
    projet le porte, `{}` sinon — l'appel sans réglage reste celui d'avant."""
    apps = apps_of(cfg)
    return {"chain_apps": apps} if apps else {}


def kwargs_of(document) -> dict:
    """`kwargs` sur un document déjà lu (la prise le lit une fois, #5005)."""
    chain = of_document(document)
    return {"chain_apps": list(chain.apps)} if chain is not None else {}


def resolve(cfg, chain_kw: dict | None) -> dict:
    """Les mots-clés déjà lus par l'appelant (`{}` : sans réglage), ou, à
    défaut (None), relus au canon de `cfg`."""
    return kwargs(cfg) if chain_kw is None else dict(chain_kw)


def exempt_sql(dependent: str, blocker: str, chain: Chain | None) -> str:
    """Prédicat SQL : le prérequis `blocker` du lot `dependent` ne retient pas
    son démarrage au titre de l'enchaînement. `false` sans réglage.

    Le dépendant déclare la dépendance, son projet porte le réglage, le
    prérequis est gelé (`qa`/`validated`) et porté par un agent ; sous une
    garde de prise, cet agent est le preneur. `dependent` et `blocker` sont
    des alias de `work_items`.

    Revue B de mty-amh-impl-11 (4ffa95ef7) : la dépendance doit relier deux
    sous-lots de la MÊME fonctionnalité — même projet, et un même lot parent
    `part_of` (#4167, `work links --kind part_of`) pour les deux. Une
    dépendance entre fonctionnalités distinctes, ou vers un autre projet,
    attend la fusion comme avant."""
    from . import work_lifecycle as lifecycle
    if chain is None or not chain.apps:
        return "false"
    taker = ""
    if chain.taker is not None:
        if not _SAFE.match(chain.taker):
            return "false"
        taker = " AND btrim(" + blocker + ".assignee) = " + _literal(chain.taker)
    # #11418 : un prérequis gelé RENDU à la file (agent arrêté ou retiré, lots
    # rendus ensemble) ne réserve plus la fonctionnalité ; le premier preneur
    # d'un sous-lot la reprend entière (`handover_sql`).
    held = ("((coalesce(btrim(" + blocker + ".assignee), '') <> ''"
            " AND left(btrim(" + blocker + ".assignee), 6) <> 'human:'" + taker + ")"
            " OR (" + blocker + ".assignee IS NULL AND " + returned_sql(blocker) + "))")
    return ("(lower(btrim(" + dependent + ".app)) IN ("
            + ", ".join(_literal(app) for app in chain.apps) + ")"
            " AND " + blocker + ".state IN ('" + lifecycle.QA + "', '" + lifecycle.VALIDATED + "')"
            " AND " + held +
            " AND " + frozen_sql(blocker) +
            " AND lower(btrim(" + blocker + ".app)) = lower(btrim(" + dependent + ".app))"
            " AND EXISTS (SELECT 1 FROM work_item_dependencies cd"
            "  WHERE cd.work_item_id = " + dependent + ".id"
            "    AND cd.blocker_id = " + blocker + ".id)"
            " AND " + same_feature_sql(dependent, blocker) + ")")


def returned_sql(alias: str) -> str:
    """Prédicat SQL : le lot `alias` a été RENDU à la file — une note
    `interface.RETURNED_NOTE` après sa dernière attribution. Même règle que
    `requeued_sql` du stockage, écrite en littéraux : ce fragment entre dans
    des requêtes qui ont leurs propres paramètres."""
    from .storage import interface
    starts = " OR ".join("starts_with(rd.note, " + _literal(prefix) + ")"
                         for prefix in interface.ASSIGN_NOTE_PREFIXES)
    return ("EXISTS (SELECT 1 FROM work_item_events rr"
            " WHERE rr.work_item_id = " + alias + ".id"
            "   AND starts_with(rr.note, " + _literal(interface.RETURNED_NOTE) + ")"
            "   AND rr.id > coalesce((SELECT max(rd.id) FROM work_item_events rd"
            "                        WHERE rd.work_item_id = " + alias + ".id"
            "                          AND (" + starts + ")), 0))")


def same_unit_sql(left: str, right: str, chain: "Chain | None") -> str:
    """Prédicat SQL : `left` et `right` sont une même unité aux plafonds du §4
    (#11418) — deux sous-lots d'une même fonctionnalité au sens du contrat de
    l'enchaînement (`same_feature_sql`, celui d'`exempt_sql` et de la relève),
    dans un projet au réglage. `false` sans réglage : chaque lot est son
    unité, le compte d'avant.

    Revues B de mty-amh-impl-11 et mty-amh-docs-01 (a8a26237f75a) : une clé
    `part_of` à un niveau divergeait du contrat (hiérarchie imbriquée,
    plusieurs parents) ; la relation elle-même est lue."""
    if chain is None or not chain.apps:
        return "false"
    apps = ", ".join(_literal(app) for app in chain.apps)
    return ("(lower(btrim(" + left + ".app)) IN (" + apps + ")"
            " AND lower(btrim(" + right + ".app)) = lower(btrim(" + left + ".app))"
            " AND " + same_feature_sql(left, right) + ")")


def _closure_sql(members: str, chain: "Chain") -> str:
    """CTE `ur(root, id)` : `id` est atteint depuis `root` par une suite de
    `same_unit_sql` entre lots de `members` (sous-requête d'identifiants).
    La relation est symétrique ; la clôture en fait une partition."""
    return ("WITH RECURSIVE um AS (SELECT w.* FROM work_items w WHERE w.id IN (" + members + ")),"
            " ur(root, id) AS (SELECT um.id, um.id FROM um"
            "  UNION SELECT ur.root, m2.id FROM ur"
            "   JOIN um m1 ON m1.id = ur.id"
            "   JOIN um m2 ON m2.id <> m1.id AND " + same_unit_sql("m1", "m2", chain) + ")")


def ids_sql(ids) -> str:
    """Sous-requête d'identifiants littéraux (entiers) pour `units_sql`
    (#11503) ; vide si `ids` l'est."""
    return ("SELECT unnest(ARRAY[" + ", ".join(str(int(i)) for i in ids)
            + "]::bigint[])")


def units_sql(members: str, chain: "Chain | None") -> str:
    """Expression SQL : le nombre d'unités §4 parmi les lots `members`
    (sous-requête d'identifiants). Sans réglage : le nombre de lots.

    Revues B de mty-amh-impl-11 et mty-amh-docs-01 (35d8f2101153) :
    `same_unit_sql` n'est pas transitive (A et B d'un parent P, B et C d'un
    parent Q) ; « pas de lot plus ancien de même unité » comptait une ou deux
    unités selon l'ordre des identifiants. Une unité est une composante
    connexe : chaque lot qu'aucun lot de plus petit identifiant n'atteint
    par la clôture la représente, quel que soit l'ordre."""
    if chain is None or not chain.apps:
        return "(SELECT count(*) FROM work_items um WHERE um.id IN (" + members + "))"
    return ("(" + _closure_sql(members, chain) +
            " SELECT count(*) FROM um WHERE NOT EXISTS"
            " (SELECT 1 FROM ur WHERE ur.id = um.id AND ur.root < um.id))")


def same_component_sql(left: str, right: str, members: str, chain: "Chain | None") -> str:
    """Prédicat SQL : les lots d'identifiants `left` et `right` (expressions)
    sont de la même unité — reliés par la clôture de `same_unit_sql` à
    travers les lots de `members`, qui doit les contenir. `false` sans
    réglage."""
    if chain is None or not chain.apps:
        return "false"
    return ("EXISTS (" + _closure_sql(members, chain) +
            " SELECT 1 FROM ur WHERE ur.root = " + left + " AND ur.id = " + right +
            " AND ur.root <> ur.id)")


def builds_sql(assignee_param: str) -> str:
    """Sous-requête : les identifiants des lots en `build` de l'agent."""
    from . import work_lifecycle as lifecycle
    return ("SELECT ub.id FROM work_items ub WHERE btrim(ub.assignee) = btrim("
            + assignee_param + ") AND ub.state = '" + lifecycle.IN_PROGRESS + "'")


def build_units_sql(assignee_param: str, chain: "Chain | None") -> str:
    """Expression SQL : le nombre d'unités §4 des lots en `build` de l'agent
    `assignee_param` (un paramètre `%s`, ou une expression), composantes de
    `units_sql`. Sans réglage : le nombre de lots."""
    return units_sql(builds_sql(assignee_param), chain)


def frozen_sql(alias: str) -> str:
    """Prédicat SQL : le lot `alias` porte un jalon `frozen` à tête non vide.

    Revue B de mty-amh-impl-11 et mty-amh-docs-01 (bb539100171a) : l'état
    `qa`/`validated` n'est pas une preuve de gel (#6066 : `work move` admet un
    `qa` sans gel) ; sans tête gelée, il n'y a rien sur quoi empiler."""
    return ("EXISTS (SELECT 1 FROM work_item_milestones fm"
            " WHERE fm.work_item_id = " + alias + ".id AND fm.kind = 'frozen'"
            "   AND coalesce(btrim(fm.sha), '') <> '')")


def same_feature_sql(left: str, right: str) -> str:
    """Prédicat SQL : la preuve commune de fonctionnalité — `left` et `right`
    sont des parties (`part_of`) d'un même lot parent, ou l'un est une partie
    de l'autre (le lot découpé en reste le premier sous-lot : ses suites,
    `--parent-lot`, sont `part_of` de lui)."""
    return ("(EXISTS (SELECT 1 FROM work_item_links pl"
            "  JOIN work_item_links pr ON pr.kind = 'part_of'"
            "   AND pr.other_id = pl.other_id"
            " WHERE pl.kind = 'part_of'"
            "   AND pl.work_item_id = " + left + ".id"
            "   AND pr.work_item_id = " + right + ".id)"
            " OR EXISTS (SELECT 1 FROM work_item_links pd"
            " WHERE pd.kind = 'part_of'"
            "   AND ((pd.work_item_id = " + left + ".id AND pd.other_id = " + right + ".id)"
            "     OR (pd.work_item_id = " + right + ".id AND pd.other_id = " + left + ".id))))")


def owner_sql(dependent: str, chain: Chain | None, not_blocking) -> str:
    """Expression SQL : l'agent auquel le lot `dependent` est réservé — le
    porteur de ses prérequis non fusionnés exemptés par l'enchaînement —, ou
    NULL. `not_blocking(alias)` : le prédicat « fusionné » du noyau."""
    if chain is None or not chain.apps:
        return "NULL::text"
    listing = chain.for_taker(None)
    return ("(SELECT min(btrim(ob.assignee)) FROM work_item_dependencies od"
            "  JOIN work_items ob ON ob.id = od.blocker_id"
            " WHERE od.work_item_id = " + dependent + ".id"
            "   AND NOT " + not_blocking("ob") +
            "   AND " + exempt_sql(dependent, "ob", listing) + ")")


def owners_count_sql(dependent: str, chain: Chain | None, not_blocking) -> str:
    """Le nombre de porteurs distincts de ces prérequis : au-delà d'un, la
    fonctionnalité n'a pas UN agent, et le lot attend comme avant."""
    if chain is None or not chain.apps:
        return "0"
    listing = chain.for_taker(None)
    return ("(SELECT count(DISTINCT btrim(ob.assignee)) FROM work_item_dependencies od"
            "  JOIN work_items ob ON ob.id = od.blocker_id"
            " WHERE od.work_item_id = " + dependent + ".id"
            "   AND NOT " + not_blocking("ob") +
            "   AND " + exempt_sql(dependent, "ob", listing) + ")")


def may_take(item: dict, agent_name: str) -> bool:
    """Un sous-lot réservé (`chain_owner`) n'est pris que par son agent."""
    owner = (item.get("chain_owner") or "").strip()
    return not owner or owner == str(agent_name or "").strip()


def stacked_branch(lot: dict, blocker: int, *, prefix: str = "lot/") -> str:
    """La branche du sous-lot : la sienne si elle est déjà déclarée, sinon
    `lot/<id>-sur-<prérequis>` (le motif `lot/<id>-…` du relevé des
    branches)."""
    branch = str(lot.get("branch") or "").strip()
    return branch or "%s%d-sur-%d" % (prefix, int(lot["id"]), int(blocker))


#: les gels antérieurs du prérequis essayés comme ancienne base, au plus
MAX_PREVIOUS = 5
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
#: un nom de branche sûr à écrire dans la commande du courrier
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$")


def branch_commands(lot: dict, blocker: int, head: str,
                    previous: list[str] | tuple = (), *, prefix: str = "lot/") -> list[str]:
    """Les commandes Git qui posent le sous-lot sur la tête gelée `head`.

    Revues B de mty-amh-impl-11 et mty-amh-docs-01 (29965a6688f1) : un regel
    peut réécrire la base (A amendé en B, B ne descend pas de A) ; un simple
    `git rebase B` rejouerait A. Seul le delta du sous-lot est transplanté,
    depuis l'ancienne base connue : `previous`, les têtes gelées antérieures
    du prérequis, la plus récente d'abord. Branche absente : créée sur la
    tête ; déjà sur la tête : reprise ; empilée sur un gel antérieur :
    `git rebase --onto <tête> <ce gel>` ; sinon arrêt explicite, sans rien
    toucher — la base est inconnue."""
    branch = stacked_branch(lot, blocker, prefix=prefix)
    olds = [sha for sha in (str(s or "").strip() for s in previous or ())
            if _SHA.match(sha) and sha != head][:MAX_PREVIOUS]
    if (not _SHA.match(str(head or "")) or not _BRANCH.match(branch)
            or ".." in branch or branch.endswith((".", "/", ".lock"))):
        return []
    ref = "refs/heads/" + branch
    script = ("if ! git rev-parse --verify -q %s >/dev/null; then git switch -c %s %s;"
              " elif git merge-base --is-ancestor %s %s; then git switch %s;"
              % (ref, branch, head, head, ref, branch))
    for old in olds:
        script += (" elif git merge-base --is-ancestor %s %s; then git switch %s"
                   " && git rebase --onto %s %s;" % (old, ref, branch, head, old))
    script += (" else echo 'stop: %s is not stacked on a frozen head of lot #%d;"
               " move only its own commits onto %s by hand (git rebase --onto)' >&2;"
               " false; fi" % (branch, int(blocker), head))
    return [script]


def previous_heads(db, blocker: int, head: str) -> list[str]:
    """Les têtes gelées antérieures du prérequis (jalons `frozen`), la plus
    récente d'abord, sans la tête courante."""
    from . import storage
    rows = storage.of(db).progress.lot_milestones([int(blocker)])
    out: list[str] = []
    for row in reversed(rows):
        sha = str(row.get("sha") or "").strip()
        if row.get("kind") == "frozen" and sha and sha != head and sha not in out:
            out.append(sha)
    return out


def wake_body(blocker: int, head: str, lot: dict, *, reserved: bool = False,
              previous: list[str] | tuple = (), prefix: str = "lot/") -> str:
    """Le corps court du réveil : la tête gelée et les commandes à jouer.

    Revue B de mty-amh-docs-01 (#272378) : aucune commande de prise n'est
    prescrite — `work assign` n'a pas l'exemption d'enchaînement. Le sous-lot
    est déjà pris par le réveil (`reserved` faux), ou, prise refusée sous
    verrou (plafond §4, hold), réservé à l'agent : la passe de prise le lui
    offrira, rien n'est à jouer avant."""
    ident = int(lot["id"])
    title = str(lot.get("title") or "").strip()[:60]
    title = " \"%s\"" % title if title else ""
    branch = stacked_branch(lot, blocker, prefix=prefix)
    git = ", then ".join(branch_commands(lot, blocker, head, previous, prefix=prefix))
    if not git:
        git = ("place branch %s on that head by hand (no safe command could be "
               "built)" % branch)
    if reserved:
        start = ("is reserved to you; the take pass assigns it when you have room "
                 "(§4). Once it is yours, start it on top of that head:")
    else:
        start = ("is yours and can start now on top of that head, without waiting "
                 "for review or merge:")
    return ("Chained sub-lot (#11407): lot #%d is frozen at %s; lot #%d%s, same "
            "feature, %s %s, then ameesh work branch %d %s. "
            "Its own review covers its delta only; it merges after lot #%d."
            % (int(blocker), head, ident, title, start, git, ident, branch,
               int(blocker)))


def _take(db, row: dict, agent: str, chain: Chain) -> dict | None:
    """La prise gardée de la passe (`backlog._assign_ready` : `assign_capped`
    sous `ready_only`, plafond §4, holds relus sous verrou, exemption
    d'enchaînement) ; None quand elle refuse ou que l'agent n'est pas
    réveillable."""
    from . import backlog, work
    cfg = getattr(db, "cfg", None)
    try:
        check = work.check_assignee(db, agent, cfg=cfg)
        item = work.get(db, int(row["id"]))
        if item is None:
            return None
        return backlog._assign_ready(
            db, item, check["assignee"], "chained sub-lot taken at freeze (#11417)",
            work.takes_rule(check), work.build_limit(cfg), cfg=cfg,
            hold_guard=True, chain_kw={"chain_apps": list(chain.apps)})
    except Exception:  # noqa: BLE001 - prise refusée : le sous-lot reste réservé
        return None


def wake_at_freeze(db, item: dict, head: str) -> list[dict]:
    """#11417 : au gel de `item`, réveille son agent sur chaque sous-lot de la
    même fonctionnalité que ce gel rend prenable pour lui ; un sous-lot non
    assigné lui est pris d'abord, par la prise gardée de la passe.

    Sous réglage seulement (`chained_sublots` du projet) ; un assigné humain
    ou absent n'est pas réveillé. Un courrier `event` par (sous-lot, tête) —
    `idempotency_key` : un regel de la même tête ne redépose rien, une tête
    nouvelle redonne la commande à jour. Au mieux : l'appelant n'en fait
    jamais un échec du gel. Rend une ligne par courrier (`lot`, `to`,
    `message_id`)."""
    from . import mail, storage, work
    lot = int((item or {}).get("id") or 0)
    head = str(head or "").strip()
    agent = str((item or {}).get("assignee") or "").strip()
    if not lot or not head or not agent or agent.startswith(work.HUMAN_PREFIX) \
            or agent == work.SYSTEM_SENDER or not _SAFE.match(agent):
        return []
    chain = from_config(getattr(db, "cfg", None))
    app = str((item or {}).get("app") or "").strip().casefold()
    if chain is None or app not in chain.apps:
        return []
    deps = storage.of(db).work_dependencies
    rows = deps.chained_after_freeze(lot, chain_apps=list(chain.apps), taker=agent)
    out: list[dict] = []
    previous = previous_heads(db, lot, head)
    for row in rows:
        dependent = int(row["id"])
        prefix = chain.prefix_for(row.get("app"))
        reserved = False
        if not str(row.get("assignee") or "").strip():
            reserved = _take(db, row, agent, chain) is None
        message_id = mail.send(
            db, work.SYSTEM_SENDER, agent, wake_body(lot, head, row, reserved=reserved,
                                            previous=previous, prefix=prefix),
            kind="event", work_item_id=str(dependent),
            payload={"chained_sublot": {
                "dependent": dependent, "blocker": lot, "head": head,
                "branch": stacked_branch(row, lot, prefix=prefix), "reserved": reserved}},
            idempotency_key="chained-sublot:%d:%d:%s" % (dependent, lot, head))
        out.append({"lot": dependent, "to": agent, "message_id": message_id})
    # #11420 : un regel sur une tête NOUVELLE (la base corrigée après un
    # bloquant) replace chaque sous-lot déjà démarré sur cette base.
    if previous:
        for row in deps.chained_followers(lot, chain_apps=list(chain.apps), taker=agent):
            prefix = chain.prefix_for(row.get("app"))
            commands = rebase_commands(row, lot, head, previous, prefix=prefix)
            if not commands:
                continue
            dependent = int(row["id"])
            message_id = mail.send(
                db, work.SYSTEM_SENDER, agent, rebase_body(lot, head, row, commands, prefix=prefix),
                kind="event", work_item_id=str(dependent),
                payload={"chained_rebase": {
                    "dependent": dependent, "blocker": lot, "head": head,
                    "previous": previous[0], "branch": stacked_branch(row, lot, prefix=prefix)}},
                idempotency_key="chained-rebase:%d:%d:%s" % (dependent, lot, head))
            out.append({"lot": dependent, "to": agent, "message_id": message_id})
    return out


def rebase_commands(lot: dict, blocker: int, head: str,
                    previous: list[str] | tuple, *, prefix: str = "lot/") -> list[str]:
    """#11420 : les commandes qui replacent un sous-lot DÉMARRÉ sur la
    nouvelle tête gelée `head` de sa base : `git rebase --onto <head>
    <ancienne tête gelée> <branche>`, l'ancienne tête étant le gel antérieur
    (`previous`, le plus récent d'abord) dont la branche descend ; déjà sur
    `head` : rien à rejouer ; aucun : arrêt explicite, sans rien toucher.
    Puis la poussée et le regel du sous-lot, qui replace à son tour le
    suivant de la chaîne. Vide sur une valeur douteuse."""
    branch = stacked_branch(lot, blocker, prefix=prefix)
    olds = [sha for sha in (str(s or "").strip() for s in previous or ())
            if _SHA.match(sha) and sha != head][:MAX_PREVIOUS]
    if (not olds or not _SHA.match(str(head or "")) or not _BRANCH.match(branch)
            or ".." in branch or branch.endswith((".", "/", ".lock"))):
        return []
    ref = "refs/heads/" + branch
    script = ("if git merge-base --is-ancestor %s %s; then echo '%s is already on %s';"
              % (head, ref, branch, head))
    for old in olds:
        script += (" elif git merge-base --is-ancestor %s %s; then"
                   " git rebase --onto %s %s %s;" % (old, ref, head, old, branch))
    script += (" else echo 'stop: %s is not stacked on a frozen head of lot #%d;"
               " move only its own commits onto %s by hand (git rebase --onto)' >&2;"
               " false; fi" % (branch, int(blocker), head))
    return [script, "git push --force-with-lease origin %s" % branch,
            "ameesh work milestone %d frozen --sha <its new head>" % int(lot["id"])]


def rebase_body(blocker: int, head: str, lot: dict, commands: list[str], *,
                prefix: str = "lot/") -> str:
    """Le corps du courrier de replacement d'un sous-lot démarré (#11420)."""
    title = str(lot.get("title") or "").strip()[:60]
    title = " \"%s\"" % title if title else ""
    return ("Chained sub-lot (#11407): base lot #%d is frozen again at a new head %s;"
            " lot #%d%s (branch %s) is stacked on its previous frozen head. Move only"
            " its own commits onto the new head: %s. Its review still covers its own"
            " delta; it merges after lot #%d."
            % (int(blocker), head, int(lot["id"]), title,
               stacked_branch(lot, blocker, prefix=prefix), ", then ".join(commands),
               int(blocker)))


def wake_on_blocking(db, item: dict, sha: str) -> list[dict]:
    """#11420 : un verdict bloquant sur une base dont des sous-lots de la même
    fonctionnalité sont déjà démarrés réveille son agent sur la BASE d'abord
    (courrier `event` urgent, lié au lot de la base) : le défaut passe avant
    la suite. Au regel de la base, chaque suivant reçoit sa commande
    `git rebase --onto` (`wake_at_freeze`).

    Sous réglage seulement ; assigné humain ou absent, ou aucun suivant
    démarré : rien. Un courrier par (base, tête relue). Au mieux : l'appelant
    n'en fait jamais un échec du verdict."""
    from . import mail, storage, work
    lot = int((item or {}).get("id") or 0)
    sha = str(sha or "").strip()
    agent = str((item or {}).get("assignee") or "").strip()
    if not lot or not sha or not agent or agent.startswith(work.HUMAN_PREFIX) \
            or agent == work.SYSTEM_SENDER or not _SAFE.match(agent):
        return []
    chain = from_config(getattr(db, "cfg", None))
    app = str((item or {}).get("app") or "").strip().casefold()
    if chain is None or app not in chain.apps:
        return []
    rows = storage.of(db).work_dependencies.chained_followers(
        lot, chain_apps=list(chain.apps), taker=agent)
    if not rows:
        return []
    followers = ", ".join("#%d" % int(row["id"]) for row in rows)
    body = ("Chained sub-lot (#11407): blocking verdict on base lot #%d at %s. Fix it"
            " first, before going on with %s, stacked on it: same feature, same agent."
            " Once lot #%d is frozen again at its corrected head, each of them receives"
            " its git rebase --onto command (new frozen head, previous frozen head,"
            " branch)." % (lot, sha[:12], followers, lot))
    message_id = mail.send(
        db, work.SYSTEM_SENDER, agent, body, kind="event", work_item_id=str(lot),
        payload={"urgent": True, "chained_blocking": {
            "lot": lot, "sha": sha, "followers": [int(row["id"]) for row in rows]}},
        idempotency_key="chained-blocking:%d:%s" % (lot, sha))
    return [{"lot": lot, "to": agent, "message_id": message_id}]


#: #11407 (garde-fou de coût) : la référence Nexlink du 14 au 29/12, par lot
REFERENCE_USD = 7.88
REFERENCE_TURNS = 18.6
#: les premiers lots enchaînés relevés
COST_SAMPLE = 10


def cost_report(db, limit: int = COST_SAMPLE) -> dict:
    """#11420 : le relevé de coût des premiers sous-lots enchaînés livrés
    (`chained_lots`), contre la référence de #11407 (7,88 $ et 18,6 tours
    par lot). Tours du grand livre attribués au lot (`turn_costs`), tours
    écartés (`void_reason`) exclus. `complete` : l'échantillon atteint
    `limit` ; avant, le relevé est partiel et ne conclut pas."""
    from . import storage
    st = storage.of(db)
    ids = st.work_dependencies.chained_lots(int(limit))
    per: dict[int, dict] = {i: {"lot": i, "usd": 0.0, "turns": 0} for i in ids}
    for line in st.turn_costs.work_item_lines(ids) if ids else ():
        row = per.get(int(line.get("work_item_id") or 0))
        if row is None or line.get("void_reason"):
            continue
        row["usd"] += float(line.get("usd") or 0.0)
        row["turns"] += 1
    lots = [dict(row, usd=round(row["usd"], 2)) for row in per.values()]
    n = len(lots)
    usd = round(sum(r["usd"] for r in lots) / n, 2) if n else None
    turns = round(sum(r["turns"] for r in lots) / n, 1) if n else None
    complete = n >= int(limit)
    return {"schema": "ameesh-chain-cost/1", "sample": n, "limit": int(limit),
            "complete": complete, "usd_per_lot": usd, "turns_per_lot": turns,
            "reference": {"usd_per_lot": REFERENCE_USD, "turns_per_lot": REFERENCE_TURNS},
            "within_reference": (usd <= REFERENCE_USD and turns <= REFERENCE_TURNS)
            if complete else None,
            "lots": lots}

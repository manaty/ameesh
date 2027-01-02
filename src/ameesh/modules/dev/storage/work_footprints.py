# SPDX-License-Identifier: AGPL-3.0-only
"""#4173 : empreintes de lot, écrites et journalisées dans une transaction."""
from __future__ import annotations

from .... import work_lifecycle as lifecycle

from ....storage.work_footprints import WorkFootprints as Contract
from .schema import DevDomain

#: Le préfixe de `source` d'un panier (`backlog.BASKET_PREFIX`).
BASKET_PREFIX = "backlog-basket:"

#: Les états terminaux d'un porteur (`lifecycle.COMPLETED`), en SQL.
_COMPLETED_SQL = ("('" + "', '".join(lifecycle.COMPLETED) + "')")

#: Deux chemins se chevauchent : égaux, ou l'un est un dossier parent de
#: l'autre ; le marqueur `.` (empreinte inconnue, dépôt entier, #4818)
#: chevauche tout. Même règle que `ameesh.work_footprints.overlaps`.
_PATHS_OVERLAP = ("({a}.path = {b}.path OR starts_with({a}.path, {b}.path || '/')"
                  " OR starts_with({b}.path, {a}.path || '/')"
                  " OR {a}.path = '.' OR {b}.path = '.')")

#: #4818 : un chemin partagé du dépôt (fusion triviale, `shared_paths` de sa
#: politique) ou un chemin sous un dossier partagé ne compte pas pour le
#: chevauchement. Même règle que `ameesh.work_footprints.is_shared`.
_SHARED = ("EXISTS (SELECT 1 FROM repository_footprint_policies sp,"
           " unnest(sp.shared_paths) s(path)"
           " WHERE sp.app = btrim({app}) AND ({p}.path = s.path"
           " OR starts_with({p}.path, s.path || '/')))")


#: #10366 : le début de la note du relevé qui constate le contenu dans la
#: cible et retient la fermeture (`plan_git._retention_text`).
CONTENT_MERGED_NOTE = "contenu fusionné, fermeture retenue :"


def content_merged_sql(alias: str) -> str:
    """#10366 : vrai si le lot `alias` est `validated` et que le relevé a
    constaté son contenu dans la cible depuis son dernier gel (fermeture
    retenue : critère non vérifié, hold, porte prod…). Sa branche est fusionnée :
    elle n'entre plus en conflit avec rien. Un regel (travail repris) rend
    l'occupation. Le `CASE` borne la lecture du journal aux lots `validated` ;
    le premier mot de la note sert l'index `work_item_events_item_note_first_idx`."""
    first = CONTENT_MERGED_NOTE.split(" ", 1)[0]
    return ("(CASE WHEN " + alias + ".state = '" + lifecycle.VALIDATED + "'"
            " THEN EXISTS (SELECT 1 FROM work_item_events ce"
            "  WHERE ce.work_item_id = " + alias + ".id"
            "    AND split_part(ce.note, ' ', 1) = '" + first + "'"
            "    AND starts_with(ce.note, '" + CONTENT_MERGED_NOTE + "')"
            "    AND ce.created_at >= coalesce((SELECT max(cm.at)"
            "          FROM work_item_milestones cm WHERE cm.work_item_id = "
            + alias + ".id AND cm.kind = 'frozen'), '-infinity'::timestamptz))"
            " ELSE false END)")


def occupying_sql(alias: str) -> str:
    """Un lot OCCUPE son empreinte dès qu'il est confié ou démarré, jusqu'à sa
    fusion (ou sa fermeture) : sa branche peut encore entrer en conflit. Un lot
    `intake` sans assigné n'occupe rien. #10366 : un lot `validated` dont le
    contenu est constaté dans la cible (fermeture retenue) est fusionné ; il
    n'occupe plus rien (`content_merged_sql`).

    Import paresseux : `storage.postgres.work_dependencies` charge le paquet
    `storage.postgres`, dont les alias datés importent ce module (#7808)."""
    return ("(" + alias + ".state NOT IN " + _done_sql() +
            " AND (" + alias + ".assignee IS NOT NULL OR " + alias
            + ".state <> '" + lifecycle.REQUESTED + "')"
            " AND NOT " + content_merged_sql(alias) + ")")


def _done_sql() -> str:
    """Les états terminaux du noyau, importés à l'usage (#7808)."""
    from ....storage.postgres.work_dependencies import _DONE_SQL

    return _DONE_SQL


def _graph_lock_sql() -> str:
    """Le verrou du graphe des dépendances, importé à l'usage (#7808)."""
    from ....storage.postgres.work_dependencies import _LOCK

    return _LOCK


def footprints_overlap_sql(left: str, right: str) -> str:
    """Vrai si les empreintes de deux lots se chevauchent, dans un même dépôt
    et hors chemins partagés (mêmes règles que `_PATHS_OVERLAP`/`_SHARED`).

    Les deux alias doivent porter `id` et `app` (`work_items`)."""
    return ("(btrim(" + left + ".app) = btrim(" + right + ".app)"
            " AND NOT coalesce(btrim(" + left + ".app), '') = ''"
            " AND EXISTS (SELECT 1 FROM work_item_footprints fa"
            "  JOIN work_item_footprints fb ON " + _PATHS_OVERLAP.format(a="fa", b="fb") +
            "  WHERE fa.work_item_id = " + left + ".id"
            "    AND fb.work_item_id = " + right + ".id"
            "    AND NOT " + _SHARED.format(app=left + ".app", p="fa") +
            "    AND NOT " + _SHARED.format(app=left + ".app", p="fb") + "))")


def start_on_sql(dependent: str, occupant: str = "o", chain=None) -> str:
    """#7760 : le couple (dépendant, occupant) est un « démarrage sur » —
    l'occupant est `validated` (gelé, relu, sans bloquant) et le dépendant
    déclare la dépendance. Un tel chevauchement ne retient plus le démarrage ;
    la fusion reste retenue (`not_blocking`), le composeur les prend ensemble.

    #11407 : `chain` (`feature_chain.Chain`) ajoute l'enchaînement des
    sous-lots — un prérequis gelé porté par le preneur ne retient pas non
    plus, empreinte chevauchée ou non. None : la règle d'avant.

    `dependent` et `occupant` sont des alias de `work_items`."""
    from .... import feature_chain
    rule = ("(" + occupant + ".state = '" + lifecycle.VALIDATED + "' AND EXISTS ("
            "SELECT 1 FROM work_item_dependencies sd"
            " WHERE sd.work_item_id = " + dependent + ".id"
            "   AND sd.blocker_id = " + occupant + ".id) AND "
            + footprints_overlap_sql(dependent, occupant) + ")")
    if chain is None:
        return rule
    return "(" + rule + " OR " + feature_chain.exempt_sql(dependent, occupant, chain) + ")"


def start_blocking(dependent: str, blocker: str = "b", chain=None) -> str:
    """#7760 : prédicat SQL « ce prérequis retient le DÉMARRAGE du dépendant ».

    La règle de fusion ne bouge pas (`not_blocking` : fusionné seulement).
    Au démarrage, un prérequis `validated` dont le dépendant chevauche
    l'empreinte et dont il déclare la dépendance ne retient plus : il démarre
    sur sa tête gelée, et le composeur les prend ensemble. Tout autre
    prérequis non fusionné retient, comme avant (#2252).

    Le SQL des empreintes doit être exécuté par la connexion du module
    (`ModuleDb`), qui le qualifie ; un appel noyau sur la connexion brute
    casserait après P2 (revue B1 de #7650).

    `dependent` et `blocker` sont des alias de `work_items`."""
    # import paresseux : `work_dependencies` (noyau) importe les contrats de
    # ce module, l'importer au chargement ferait un cycle.
    from ....storage.postgres.work_dependencies import not_blocking
    return ("(NOT " + not_blocking(blocker) + " AND NOT "
            + start_on_sql(dependent, blocker, chain) + ")")


def human_wait_expr(alias: str, ids=()) -> str:
    """#7940 : le lot `alias` porte une attente humaine qui ne bloque plus.

    `ids` sont les lots rendus par `planned_waits.human_waits` — la lecture
    canonique (`active_holds`, routes humaines du runtime #7634) — jamais une
    liste écrite ici. Vrai pour un de ces lots qui n'est pas gelé dans un
    paquet ouvert : la cible d'un paquet en CI est réservée (§12), et sa tête
    gelée ne doit pas recevoir un voisin. Le lot en attente garde son
    empreinte : ce prédicat ne retire aucune ligne, il écarte seulement le
    chevauchement de la garde.
    """
    wanted = sorted({int(i) for i in ids or ()})
    if not wanted:
        return "false"
    return ("(" + alias + ".id IN (" + ", ".join(str(i) for i in wanted) + ")"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM work_packet_members pm"
            "     JOIN work_items pk ON pk.id = pm.package_id"
            "    WHERE pm.work_item_id = " + alias + ".id"
            "      AND pk.state NOT IN " + _COMPLETED_SQL + "))")


def released_expr(alias: str, ids=()) -> str:
    """#11743 : le lot `alias` fait partie des occupants dont l'empreinte ne
    retient plus (dormant en build, retenu, réveil daté non échu — la décision
    est celle de `work_footprints.occupant_holds`, calculée en Python)."""
    wanted = sorted({int(i) for i in ids or ()})
    if not wanted:
        return "false"
    return "(" + alias + ".id IN (" + ", ".join(str(i) for i in wanted) + "))"


def open_packet_members(db, ids) -> set[int]:
    """#7940 : les lots `ids` gelés dans un paquet ouvert (cible réservée, §12).

    Même condition que `human_wait_expr` ; l'appelant qui attache le hold
    lisible après coup (lecture canonique de `planned_waits.human_waits`) doit
    écarter ces lots : un membre d'un paquet en CI garde sa retenue."""
    wanted = sorted({int(i) for i in ids or ()})
    if not wanted:
        return set()
    rows = db.query(
        "SELECT DISTINCT pm.work_item_id FROM work_packet_members pm"
        "  JOIN work_items pk ON pk.id = pm.package_id"
        " WHERE pm.work_item_id = ANY(%s) AND pk.state NOT IN " + _COMPLETED_SQL,
        (wanted,))
    return {int(row["work_item_id"]) for row in rows}


# `items` is a trusted SQL relation name, like `alias`, never user input.
# A snapshot may supply a CTE containing all non-terminal lots; the canonical
# predicates below still decide which of those lots occupy an individual app.
def _depends_on_sql(item: str, target: str, *, items: str = "work_items") -> str:
    """#8524 : « `item` dépend de `target` », directement ou par une chaîne de
    prérequis encore bloquants (import paresseux, #7808)."""
    from ....storage.postgres.work_dependencies import depends_on_sql
    return depends_on_sql(item, target, items=items)


def overlap_rows_sql(alias: str, *, items: str = "work_items",
                     start_on: bool = False,
                     blocking_only: bool = False,
                     human_wait_ids=(),
                     released_ids=(),
                     auto_stack: bool = False,
                     ignore_dependents: bool = True,
                     chain=None) -> str:
    """Les paires (chemin du lot `alias`, chemin d'un lot occupant du même
    dépôt) qui se chevauchent — corps de `overlapping` et de la garde.

    `start_on=True` (: #7760) écarte les paires « démarrage sur » (#7760) :
    reste ce qui retient vraiment le démarrage. Sans lui, chaque paire porte
    `start_on` et `other_frozen_sha` pour l'affichage.

    `human_wait_ids` sont les lots rendus par `planned_waits.human_waits`
    (#7940, lecture canonique). `blocking_only=True` écarte ces occupants : le
    chevauchement ne retient plus, il devient un avertissement journalisé
    (`human_wait`). Sans lui, la paire reste visible et porte `human_wait` :
    le lot en attente garde son empreinte pour l'information. Le texte du hold
    et sa date sont attachés par l'appelant (`human_hold_note`,
    `human_hold_ts`), depuis la même lecture.

    #7758 : un occupant exempté (`exempt_sql` : véhicule de paquet, décision,
    découpage) n'occupe rien ; un véhicule n'a pas de delta propre, ses
    membres sont comptés chacun.

    #8524 : `ignore_dependents` (défaut de la garde) écarte un occupant qui
    dépend du lot `alias` : il ne peut pas libérer son empreinte avant que le
    lot ne démarre (cycle dépendance–empreinte). L'affichage
    (`overlapping`) le garde visible et passe False."""
    rows = ("SELECT o.id, o.state, o.assignee, mine.path, theirs.path AS other_path,"
            "       " + start_on_sql(alias, "o", chain) + " AS start_on,"
            "       (SELECT m.sha FROM work_item_milestones m"
            "         WHERE m.work_item_id = o.id AND m.kind = 'frozen'"
            "         ORDER BY m.at DESC, m.id DESC LIMIT 1) AS other_frozen_sha,"
            "       " + human_wait_expr("o", human_wait_ids) + " AS human_wait,"
            # #11743 : faits datés de l'occupant, pour la décision unique
            # `occupant_holds` (même règle que le SLO et la prise)
            "       extract(epoch from o.wake_at)::float8 AS wake_ts,"
            "       extract(epoch from o.branch_head_at)::float8 AS branch_head_ts,"
            "       extract(epoch from o.started_at)::float8 AS started_ts,"
            "       extract(epoch from o.updated_at)::float8 AS updated_ts,"
            "       o.app AS app, o.type AS type, o.branch AS branch,"
            "       coalesce(o.source, '') AS source"
            # #8051 : partir des lots occupants (`o`), puis de leurs seules
            # empreintes par la clé primaire `(work_item_id, source, path)`.
            # L'ancien ordre partait des empreintes (`theirs`) sans borne :
            # chaque évaluation parcourait les ~33 000 lignes de la table et
            # les comparait deux à deux (plan mesuré : 193 ms par candidat,
            # 41 000 tampons), sur une requête appelée plusieurs fois par
            # seconde par la prise automatique.
            "  FROM " + items + " o"
            "  CROSS JOIN LATERAL ("
            "    SELECT theirs.path FROM work_item_footprints theirs"
            "     WHERE theirs.work_item_id = o.id OFFSET 0) theirs"
            "  CROSS JOIN LATERAL ("
            "    SELECT mine.path FROM work_item_footprints mine"
            "     WHERE mine.work_item_id = " + alias + ".id OFFSET 0) mine"
            " WHERE o.id <> " + alias + ".id"
            "   AND " + _PATHS_OVERLAP.format(a="theirs", b="mine") +
            "   AND coalesce(btrim(" + alias + ".app), '') <> ''"
            "   AND btrim(o.app) = btrim(" + alias + ".app)"
            "   AND " + occupying_sql("o") +
            "   AND NOT " + exempt_sql("o") +
            "   AND NOT " + _SHARED.format(app=alias + ".app", p="mine") +
            "   AND NOT " + _SHARED.format(app=alias + ".app", p="theirs"))
    if ignore_dependents:
        # #8524 : le détenteur qui attend le lot ne le retient pas.
        rows += "   AND NOT " + _depends_on_sql("o.id", alias + ".id", items=items)
    if start_on:
        rows += "   AND NOT " + start_on_sql(alias, "o", chain)
    if blocking_only:
        # #7940 : la garde ne retient plus sur une attente humaine de plus de
        # 24 h ; l'affichage (`overlapping`) garde la ligne et son hold.
        rows += "   AND NOT " + human_wait_expr("o", human_wait_ids)
        # #11743 : la même décision unique que le SLO et la prise libère les
        # occupants dormants, retenus ou en réveil daté non échu.
        rows += "   AND NOT " + released_expr("o", released_ids)
        if auto_stack:
            # #11743 (mesh-design 02/01) : un lot validé qui chevauche est
            # empilé d'office par la prise/assign ; seul un occupant qa, build
            # ou intake retient encore le démarrage.
            rows += "   AND o.state <> '" + lifecycle.VALIDATED + "'"
    return rows


def overlap_exists_sql(alias: str, *, items: str = "work_items",
                       start_on: bool = False,
                       blocking_only: bool = False,
                       human_wait_ids=(),
                       released_ids=(),
                       auto_stack: bool = False,
                       ignore_dependents: bool = True,
                       chain=None) -> str:
    """Vrai si le lot `alias` chevauche un lot occupant de son dépôt.

    `unassigned_lots` (sélection) et `_assign_locked` (sous le verrou du
    graphe) appliquent ce même prédicat : une seule règle. `start_on=True`
    ignore les occupants validés dont le lot déclare la dépendance (#7760).
    `blocking_only=True` (: #7940) applique la garde de démarrage : une
    attente humaine de plus de 24 h (`human_wait_ids`, lue par
    `planned_waits.human_waits`) ne retient plus. `ignore_dependents=False`
    garde la paire visible pour l'affichage (#8524)."""
    return "EXISTS (" + overlap_rows_sql(
        alias, items=items, start_on=start_on, blocking_only=blocking_only,
        human_wait_ids=human_wait_ids, released_ids=released_ids,
        auto_stack=auto_stack,
        ignore_dependents=ignore_dependents, chain=chain) + ")"


#: #4667 : un véhicule de paquet (`integration/**`) n'a pas de delta propre ;
#: il n'entre pas dans le plafond de lots en vol, ni comme compté ni comme
#: retenu (même lecture que `packet_guard.is_packet_branch`).
_VEHICLE = ("(coalesce(btrim({o}.branch), '')"
            " ~ '^(refs/heads/|refs/remotes/origin/|origin/)?integration/')")


#: #4818 (relectures qa-01, dev3) : les lots qui ne sont pas du code — un
#: véhicule de paquet, une question au pilote (`decision`), un lot de
#: découpage (`file-decoupage:`) — n'entrent ni dans le plafond (comptés ou
#: retenus), ni dans le marqueur d'empreinte inconnue, ni dans le refresh au
#: push. Un lot de la file d'amélioration (`improvement`) est du code, pris
#: par `auto_take` comme un autre (B de cx1 sur 176dc95) : il suit la règle
#: commune. Même règle que `ameesh.work_footprints.is_exempt`.
_EXEMPT = ("(" + _VEHICLE + " OR {o}.type = 'follow-up'"
           " OR coalesce({o}.source, '') = 'decision'"
           " OR coalesce({o}.source, '') ~ '^file-decoupage:[A-Za-z0-9][A-Za-z0-9_.-]*$')")


def exempt_sql(alias: str) -> str:
    return _EXEMPT.format(o=alias)


def in_flight_sql(alias: str, *, items: str = "work_items") -> str:
    """Le nombre de lots qui OCCUPENT leur empreinte dans le dépôt du lot
    `alias`, lui et les véhicules de paquet exceptés (#4818, plafond de lots
    en vol)."""
    return ("(SELECT count(*) FROM " + items + " o"
            "  WHERE coalesce(btrim(" + alias + ".app), '') <> ''"
            "    AND btrim(o.app) = btrim(" + alias + ".app)"
            "    AND o.id <> " + alias + ".id AND " + occupying_sql("o") +
            "    AND NOT " + exempt_sql("o") + ")")


def cap_rows_sql(alias: str, *, items: str = "work_items") -> str:
    """#4818 : `(cap, in_flight)` quand le dépôt du lot `alias` a atteint son
    plafond de lots en vol (`max_in_flight` de sa politique) ; aucune ligne
    sans plafond ou en dessous."""
    return ("SELECT cp.max_in_flight AS cap, " + in_flight_sql(alias, items=items) + " AS in_flight"
            "  FROM repository_footprint_policies cp"
            " WHERE cp.app = btrim(" + alias + ".app)"
            "   AND cp.max_in_flight IS NOT NULL"
            "   AND NOT " + exempt_sql(alias) +
            "   AND " + in_flight_sql(alias, items=items) + " >= cp.max_in_flight")


def cap_reached_sql(alias: str, *, items: str = "work_items") -> str:
    return "EXISTS (" + cap_rows_sql(alias, items=items) + ")"


def held_sql(alias: str, *, start_on: bool = False,
             human_wait_ids=(), released_ids=(),
             auto_stack: bool = True,
             items: str = "work_items", chain=None) -> str:
    """Vrai si la garde retient le lot `alias` : son empreinte chevauche celle
    d'un lot occupant de son dépôt, ou le dépôt a atteint son plafond de lots
    en vol (#4818). Le prédicat commun de la prise, de l'attribution et du
    plan de dispatch. `start_on=True` : garde de DÉMARRAGE, qui laisse passer
    un lot sur les lots validés dont il déclare la dépendance (#7760).
    #7940 : un occupant en attente humaine depuis plus de 24 h
    (`human_wait_ids`, lu par `planned_waits.human_waits`) ne retient plus
    (le chevauchement devient un avertissement journalisé).
    #11743 : `released_ids` (décision unique `occupant_holds`) retire les
    occupants dormants, en hold ou en réveil daté ; `auto_stack=True` retire
    aussi les `validated`, que la prise/assign empile d'office par dépendance.

    `items` : la relation des lots candidats à l'occupation. Un appelant qui
    matérialise déjà les lots ouverts (`open_items`, `plan_open_items`) la
    passe ici : les occupants sont lus une fois, plus une fois par candidat
    (#8051, plan mesuré à 193 ms par candidat)."""
    return ("(" + overlap_exists_sql(alias, items=items, start_on=start_on,
                                     blocking_only=True,
                                     human_wait_ids=human_wait_ids,
                                     released_ids=released_ids,
                                     auto_stack=auto_stack,
                                     chain=chain) + " OR "
            + cap_reached_sql(alias, items=items) + ")")


def unknown_policy_sql(tx, item_id) -> str:
    """La politique d'empreinte inconnue APPLICABLE au lot, lue dans la
    transaction de l'appelant, qui tient le verrou de la garde : celle de son
    dépôt (`open` sans ligne), mais `open` pour un lot exempté (`_EXEMPT`) et
    pour un lot dont le diff réel est connu — le diff prime sur toute
    estimation (B1 de dev3) — ou qui porte une empreinte manuelle : le
    `--set` prime aussi, une ligne vague de panier n'y ajoute pas le marqueur
    (B de docs-01)."""
    rows = tx.query("SELECT p.unknown_policy FROM work_items w"
                    " JOIN repository_footprint_policies p ON p.app = btrim(w.app)"
                    " WHERE w.id = %s AND NOT " + exempt_sql("w") +
                    "   AND NOT EXISTS (SELECT 1 FROM work_item_footprints d"
                    "                    WHERE d.work_item_id = w.id"
                    "                      AND d.source IN ('manual', 'diff'))",
                    (int(item_id),))
    return str(rows[0]["unknown_policy"]) if rows else "open"


class WorkFootprints(DevDomain, Contract):
    def __init__(self, db):
        super().__init__(db)

    def replace(self, item_id, source, paths, *, actor, head=None, replaces=(),
                unknown=False, unless_manual=False):
        sources = sorted({str(source)} | {str(s) for s in replaces})
        wanted = sorted({str(p) for p in paths})
        with self.db.transaction() as tx:
            # Le verrou de la garde (prise, attribution, création attribuée),
            # pris avant la ligne du lot comme elles : une empreinte ne change
            # pas entre leur contrôle et leur écriture (B2 de la relecture).
            tx.execute(_graph_lock_sql())
            rows = tx.query("SELECT id, CASE WHEN state = 'delivered' THEN coalesce(to_jsonb(work_items)->>'legacy_state', state) ELSE state END AS state FROM work_items WHERE id = %s"
                            " FOR NO KEY UPDATE", (int(item_id),))
            if not rows:
                return None
            if unless_manual and tx.query(
                    "SELECT 1 FROM work_item_footprints WHERE work_item_id = %s"
                    " AND source = 'manual' LIMIT 1", (int(item_id),)):
                # B4 de cx1 : un `--set` posé pendant le calcul prime ; la
                # réestimation devenue caduque n'écrit rien
                return {"paths": self._paths(tx, item_id), "changed": False,
                        "policy": None, "skipped": "manual"}
            policy = None
            if unknown:
                # B3 de cx1 : la politique du dépôt est relue SOUS le verrou de
                # `set_policy` — une bascule entre le calcul et l'écriture
                # n'est jamais perdue, dans un sens comme dans l'autre.
                policy = unknown_policy_sql(tx, item_id)
                if not wanted and policy == "repository":
                    wanted = ["."]
            before = self._paths(tx, item_id)
            tx.execute("DELETE FROM work_item_footprints WHERE work_item_id = %s"
                       " AND source IN (" + ", ".join(["%s"] * len(sources)) + ")",
                       (int(item_id),) + tuple(sources))
            if str(source) == "diff" and wanted:
                # #4818 : le diff réel connaît l'empreinte ; le marqueur
                # d'empreinte inconnue de l'analyse (`.`, dépôt entier)
                # tombe. Un `.` posé à la main (`--set .`) reste.
                tx.execute("DELETE FROM work_item_footprints WHERE work_item_id = %s"
                           " AND source = 'intake' AND path = '.'", (int(item_id),))
                # l'analyse inconnue est résolue par le diff : plus de reprise
                tx.execute("UPDATE work_item_impact_analyses SET status = 'known',"
                           " reason = 'superseded by the branch diff'"
                           " WHERE work_item_id = %s AND status = 'unknown'",
                           (int(item_id),))
            for path in wanted:
                tx.execute("INSERT INTO work_item_footprints"
                           "(work_item_id, source, path, head, created_by)"
                           " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                           (int(item_id), str(source), path, head, actor))
            after = self._paths(tx, item_id)
            changed = after != before
            if changed:
                tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor,"
                           " created_at) VALUES (%s, %s, %s, %s, clock_timestamp())",
                           (int(item_id), rows[0]["state"],
                            "Footprint (%s%s): %s" % (
                                source, " @%s" % head[:12] if head else "",
                                ", ".join(after) or "none"), actor))
                tx.execute("UPDATE work_items SET updated_at = clock_timestamp()"
                           " WHERE id = %s", (int(item_id),))
            return {"paths": after, "changed": changed, "policy": policy}

    @staticmethod
    def _paths(tx, item_id):
        return [r["path"] for r in tx.query(
            "SELECT DISTINCT path FROM work_item_footprints WHERE work_item_id = %s"
            " ORDER BY path", (int(item_id),))]

    def for_items(self, item_ids):
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return []
        return self.db.query(
            "SELECT work_item_id, source, path, head, created_by,"
            "       extract(epoch FROM created_at)::float8 AS created_ts"
            "  FROM work_item_footprints"
            " WHERE work_item_id IN (" + ", ".join(["%s"] * len(ids)) + ")"
            " ORDER BY work_item_id, path, source", tuple(ids))

    def overlapping(self, item_id):
        from .... import work_footprints as footprint_core
        rows = self.db.query(
            "SELECT DISTINCT x.* FROM work_items c, LATERAL ("
            # #8524 : l'affichage garde la paire visible même quand le
            # détenteur dépend du lot ; seule la garde l'écarte.
            + overlap_rows_sql("c", ignore_dependents=False)
            + ") x WHERE c.id = %s ORDER BY x.id, x.path",
            (int(item_id),))
        # #7940/#11743 : même décision unique que la prise, le plan et le SLO.
        return footprint_core.annotate_occupants(self.db, rows)

    def cap_reached(self, item_id):
        rows = self.db.query(
            "SELECT x.* FROM work_items c, LATERAL (" + cap_rows_sql("c") + ") x"
            " WHERE c.id = %s", (int(item_id),))
        return dict(rows[0]) if rows else None

    def policies(self, apps=None):
        if apps is None:
            rows = self.db.query(
                "SELECT app, unknown_policy, max_in_flight, shared_paths, updated_by,"
                "       extract(epoch FROM updated_at)::float8 AS updated_ts"
                "  FROM repository_footprint_policies ORDER BY app")
        else:
            wanted = sorted({str(a).strip() for a in apps if str(a or "").strip()})
            if not wanted:
                return {}
            rows = self.db.query(
                "SELECT app, unknown_policy, max_in_flight, shared_paths, updated_by,"
                "       extract(epoch FROM updated_at)::float8 AS updated_ts"
                "  FROM repository_footprint_policies WHERE app IN ("
                + ", ".join(["%s"] * len(wanted)) + ") ORDER BY app", tuple(wanted))
        return {r["app"]: dict(r, shared_paths=list(r.get("shared_paths") or ()))
                for r in rows}

    def set_policy(self, app, *, actor, unknown_policy=None, max_in_flight=None,
                   clear_cap=False, shared_paths=None):
        # import paresseux (#7808) : charger `storage.postgres` au chargement
        # de ce module refermerait le cycle `dev.storage` → `storage.postgres`.
        from ....storage.postgres.catalog import _text_array

        with self.db.transaction() as tx:
            # le verrou de la garde : une politique ne change pas entre le
            # contrôle d'une attribution et son écriture
            tx.execute(_graph_lock_sql())
            rows = tx.query("SELECT unknown_policy, max_in_flight, shared_paths"
                            "  FROM repository_footprint_policies WHERE app = %s"
                            " FOR UPDATE", (str(app),))
            before = dict(rows[0]) if rows else {"unknown_policy": "open",
                                                 "max_in_flight": None,
                                                 "shared_paths": []}
            after = {"unknown_policy": unknown_policy or before["unknown_policy"],
                     "max_in_flight": (None if clear_cap else
                                       max_in_flight if max_in_flight is not None
                                       else before["max_in_flight"]),
                     "shared_paths": sorted(set(shared_paths)) if shared_paths is not None
                     else sorted(before.get("shared_paths") or ())}
            tx.execute("INSERT INTO repository_footprint_policies"
                       "(app, unknown_policy, max_in_flight, shared_paths, updated_by)"
                       " VALUES (%s, %s, %s, %s::text[], %s)"
                       " ON CONFLICT (app) DO UPDATE SET unknown_policy = EXCLUDED.unknown_policy,"
                       " max_in_flight = EXCLUDED.max_in_flight,"
                       " shared_paths = EXCLUDED.shared_paths,"
                       " updated_by = EXCLUDED.updated_by, updated_at = clock_timestamp()",
                       (str(app), after["unknown_policy"], after["max_in_flight"],
                        _text_array(after["shared_paths"]), actor))
            before["shared_paths"] = sorted(before.get("shared_paths") or ())
            marked = []
            if after["unknown_policy"] != before["unknown_policy"]:
                marked = self._apply_unknown(tx, str(app), after["unknown_policy"], actor)
            return {"app": str(app), "before": before, "after": after,
                    "changed": before != after, "lots": marked}

    @staticmethod
    def _apply_unknown(tx, app, policy, actor):
        """B3 de cx1 : la politique s'applique à l'état inconnu EFFECTIF, dans
        la transaction et sous le verrou de la garde. `repository` pose le
        marqueur `.` (source `intake`) sur chaque lot ouvert du dépôt sans
        aucune ligne d'empreinte (analyse inconnue sous `open`, ou lot d'avant
        #4818) ou dont l'analyse est inconnue sans empreinte manuelle ni diff
        (panier dont une ligne seule est inconnue, B de dev3), véhicules
        exceptés, et leur ouvre une analyse inconnue que l'exécuteur retente ;
        `open` retire les marqueurs `intake` (un `.`
        posé à la main reste). Une ligne de journal par lot. Rend les lots."""
        if policy == "repository":
            rows = tx.query(
                "SELECT w.id, w.state FROM work_items w"
                " WHERE btrim(w.app) = %s AND w.state NOT IN " + _done_sql() +
                "   AND NOT " + exempt_sql("w") +
                "   AND (NOT EXISTS (SELECT 1 FROM work_item_footprints f"
                "                     WHERE f.work_item_id = w.id)"
                "        OR (EXISTS (SELECT 1 FROM work_item_impact_analyses a"
                "                     WHERE a.work_item_id = w.id AND a.status = 'unknown')"
                "            AND NOT EXISTS (SELECT 1 FROM work_item_footprints f"
                "                             WHERE f.work_item_id = w.id"
                "                               AND f.source IN ('manual', 'diff'))))"
                " ORDER BY w.id FOR NO KEY UPDATE OF w", (app,))
            note = ("Footprint (intake): . — unknown footprint held as the whole "
                    "repository (policy repository)")
            for row in rows:
                tx.execute("INSERT INTO work_item_footprints(work_item_id, source, path,"
                           " created_by) VALUES (%s, 'intake', '.', %s)"
                           " ON CONFLICT DO NOTHING", (int(row["id"]), actor))
                # une analyse inconnue datée d'hier : la reprise de l'exécuteur
                # la prend à sa prochaine passe
                tx.execute("INSERT INTO work_item_impact_analyses(work_item_id, status,"
                           " reason, policy, analyzed_by, analyzed_at, attempts)"
                           " VALUES (%s, 'unknown', 'no footprint when the repository"
                           " policy became repository', 'repository', %s,"
                           " clock_timestamp() - interval '1 day', 0)"
                           " ON CONFLICT (work_item_id) DO UPDATE SET status = 'unknown',"
                           " policy = 'repository',"
                           " analyzed_at = clock_timestamp() - interval '1 day'",
                           (int(row["id"]), actor))
        else:
            rows = tx.query(
                "SELECT w.id, w.state FROM work_items w"
                " WHERE btrim(w.app) = %s AND EXISTS (SELECT 1 FROM work_item_footprints f"
                "   WHERE f.work_item_id = w.id AND f.source = 'intake' AND f.path = '.')"
                " ORDER BY w.id FOR NO KEY UPDATE OF w", (app,))
            note = "Footprint (intake): unknown footprint released (policy open)"
            for row in rows:
                tx.execute("DELETE FROM work_item_footprints WHERE work_item_id = %s"
                           " AND source = 'intake' AND path = '.'", (int(row["id"]),))
        for row in rows:
            tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor,"
                       " created_at) VALUES (%s, %s, %s, %s, clock_timestamp())",
                       (int(row["id"]), row["state"], note, actor))
        return [int(row["id"]) for row in rows]

    def record_analysis(self, item_id, analysis, *, actor):
        import json as _json
        with self.db.transaction() as tx:
            rows = tx.query("SELECT state FROM work_items WHERE id = %s", (int(item_id),))
            if not rows:
                return None
            paths = _json.dumps(analysis.get("paths") or [])
            weak = _json.dumps(analysis.get("weak") or [])
            # #5063 : une reprise au même résultat n'écrit pas de ligne de
            # journal, sinon l'activité du lot repart à chaque essai et un
            # occupant inconnu qui échoue en boucle n'est jamais stagnant
            same = tx.query(
                "SELECT 1 FROM work_item_impact_analyses WHERE work_item_id = %s"
                " AND status = %s AND reason IS NOT DISTINCT FROM %s"
                " AND paths = %s::jsonb AND weak = %s::jsonb"
                " AND policy IS NOT DISTINCT FROM %s FOR UPDATE",
                (int(item_id), analysis["status"], analysis.get("reason"), paths, weak,
                 analysis.get("policy")))
            tx.execute(
                "INSERT INTO work_item_impact_analyses(work_item_id, status, reason,"
                " paths, weak, policy, elapsed_ms, git_calls, analyzed_by)"
                " VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s)"
                " ON CONFLICT (work_item_id) DO UPDATE SET status = EXCLUDED.status,"
                " reason = EXCLUDED.reason, paths = EXCLUDED.paths, weak = EXCLUDED.weak,"
                " policy = EXCLUDED.policy, elapsed_ms = EXCLUDED.elapsed_ms,"
                " git_calls = EXCLUDED.git_calls, analyzed_by = EXCLUDED.analyzed_by,"
                " attempts = work_item_impact_analyses.attempts + 1,"
                " analyzed_at = clock_timestamp()",
                (int(item_id), analysis["status"], analysis.get("reason"), paths, weak,
                 analysis.get("policy"), analysis.get("elapsed_ms"),
                 analysis.get("git_calls"), actor))
            if not same:
                tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor,"
                           " created_at) VALUES (%s, %s, %s, %s, clock_timestamp())",
                           (int(item_id), rows[0]["state"], analysis["note"], actor))
            return {"id": int(item_id), "status": analysis["status"], "logged": not same}

    def analyses(self, item_ids):
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return {}
        rows = self.db.query(
            "SELECT work_item_id, status, reason, paths, weak, policy, elapsed_ms,"
            "       git_calls, attempts, analyzed_by,"
            "       extract(epoch FROM analyzed_at)::float8 AS analyzed_ts"
            "  FROM work_item_impact_analyses WHERE work_item_id IN ("
            + ", ".join(["%s"] * len(ids)) + ")", tuple(ids))
        return {int(r["work_item_id"]): dict(r) for r in rows}

    def claim_unknown(self, *, retry_after_s, limit, apps=None):
        app_filter = ""
        params: tuple = (float(retry_after_s), BASKET_PREFIX)
        if apps is not None:
            wanted = sorted({str(a).strip() for a in apps if str(a or "").strip()})
            if not wanted:
                return []
            app_filter = (" AND btrim(w.app) IN (" + ", ".join(["%s"] * len(wanted)) + ")")
            params += tuple(wanted)
        # la prise est l'écriture de `analyzed_at` : deux exécuteurs ne
        # réanalysent pas le même lot dans la même fenêtre
        return self.db.query(
            "UPDATE work_item_impact_analyses a SET analyzed_at = clock_timestamp()"
            "  FROM (SELECT a2.work_item_id FROM work_item_impact_analyses a2"
            "          JOIN work_items w ON w.id = a2.work_item_id"
            f"        WHERE a2.status = 'unknown' AND w.state = '{lifecycle.REQUESTED}'"
            "           AND a2.analyzed_at < clock_timestamp() - make_interval(secs => %s)"
            # une empreinte manuelle remplace l'estimation, un diff la prime,
            # un lot exempté n'en porte pas : rien à retenter
            "           AND NOT EXISTS (SELECT 1 FROM work_item_footprints m"
            "                            WHERE m.work_item_id = w.id"
            "                              AND m.source IN ('manual', 'diff'))"
            "           AND NOT " + exempt_sql("w") +
            # un panier inconnu : son corps unit ses lignes, le réanalyser
            # perdrait l'inconnue d'une ligne (B de dev3 sur 055b48b)
            "           AND NOT (w.type = 'improvement'"
            "                    AND starts_with(coalesce(w.source, ''), %s))"
            + app_filter +
            "         ORDER BY a2.analyzed_at LIMIT %s"
            "           FOR UPDATE OF a2 SKIP LOCKED) pick"
            " WHERE a.work_item_id = pick.work_item_id"
            " RETURNING a.work_item_id", params + (int(limit),))

    def unknown_apps(self):
        return sorted({str(r["app"]) for r in self.db.query(
            "SELECT DISTINCT btrim(w.app) AS app FROM work_item_impact_analyses a"
            "  JOIN work_items w ON w.id = a.work_item_id"
            f" WHERE a.status = 'unknown' AND w.state = '{lifecycle.REQUESTED}'"
            "   AND coalesce(btrim(w.app), '') <> ''")})

    def refresh_candidates(self, *, limit, assignees=None, after_id=0):
        app_filter = " AND w.id > %s"
        params: tuple = (int(after_id or 0),)
        if assignees is not None:
            wanted = sorted({str(a).strip() for a in assignees if str(a or "").strip()})
            if not wanted:
                return []
            app_filter += (" AND w.assignee IN (" + ", ".join(["%s"] * len(wanted)) + ")")
            params += tuple(wanted)
        return self.db.query(
            "SELECT w.id, w.app, w.branch, w.branch_target, w.assignee, w.state,"
            "       (SELECT f.head FROM work_item_footprints f"
            "         WHERE f.work_item_id = w.id AND f.source = 'diff'"
            "         ORDER BY f.created_at DESC LIMIT 1) AS diff_head,"
            "       EXISTS (SELECT 1 FROM work_item_footprints f"
            "                WHERE f.work_item_id = w.id AND f.source = 'diff') AS has_diff"
            "  FROM work_items w"
            " WHERE coalesce(btrim(w.branch), '') <> ''"
            "   AND coalesce(btrim(w.app), '') <> ''"
            "   AND NOT " + exempt_sql("w") +
            "   AND " + occupying_sql("w") + app_filter +
            " ORDER BY w.id LIMIT %s", params + (int(limit),))

    def occupies(self, item_id):
        rows = self.db.query("SELECT " + occupying_sql("w") + " AS occupies"
                             "  FROM work_items w WHERE w.id = %s", (int(item_id),))
        return bool(rows and rows[0]["occupies"])

    def occupant_rows(self):
        """#11743 : les lots ouverts et leurs faits datés (une lecture)."""
        return self.db.query(
            "SELECT w.id, w.state, w.assignee, w.app, w.type, w.branch,"
            "       coalesce(w.source, '') AS source,"
            "       extract(epoch from w.wake_at)::float8 AS wake_ts,"
            "       extract(epoch from w.branch_head_at)::float8 AS branch_head_ts,"
            "       extract(epoch from w.started_at)::float8 AS started_ts,"
            "       extract(epoch from w.updated_at)::float8 AS updated_ts"
            "  FROM work_items w WHERE w.state NOT IN " + _done_sql())

    def hold_candidates(self, item_ids):
        """#11743 : les lots porteurs d'une note hold (index partiel #9644)."""
        ids = sorted({int(i) for i in item_ids or ()})
        if not ids:
            return []
        rows = self.db.query(
            "SELECT DISTINCT e.work_item_id FROM work_item_events e"
            " WHERE e.work_item_id = ANY(%s::bigint[])"
            "   AND e.note IS NOT NULL"
            "   AND e.note ~* '^[^[:alnum:]]*(?:un)?hold'"
            "   AND e.note ~* '^[[:space:]]*hold:'", (ids,))
        return sorted({int(row["work_item_id"]) for row in rows})

    def last_turns(self, item_ids):
        """#11743 : dernier tour par lot (`greatest(started_at, recorded_at)`)."""
        ids = sorted({int(i) for i in item_ids or ()})
        if not ids:
            return []
        return self.db.query(
            "SELECT t.work_item_id,"
            "       extract(epoch from max(greatest(t.started_at, t.recorded_at)))"
            "         ::float8 AS last_turn_ts"
            "  FROM turn_costs t WHERE t.work_item_id = ANY(%s::bigint[])"
            " GROUP BY t.work_item_id", (ids,))

    def packet_members(self, item_ids):
        """#11743 : les lots gelés dans un paquet ouvert (cible réservée)."""
        return sorted(open_packet_members(self.db, item_ids))

    def release(self, item_id, *, state, assignee, executor, note, actor):
        # import paresseux (#7808) : charger `storage.postgres` au chargement
        # de ce module refermerait le cycle `dev.storage` → `storage.postgres`.
        from ....storage.postgres.work_dependencies import _UNPINNED

        # #6092 : sous le verrou de la garde, comme la prise et l'attribution :
        # une prise qui lit l'occupation ne croise jamais une libération à
        # moitié écrite. CAS sur l'état, l'assigné et la réservation
        # d'exécutant externe lus par l'appelant (B2 de cx1).
        with self.db.transaction() as tx:
            tx.execute(_graph_lock_sql())
            rows = tx.query(
                "UPDATE work_items SET state = %s, assignee = NULL, updated_at = now(),"
                "       delegated_by = NULL, delegated_at = NULL, due_at = NULL"
                " WHERE id = %s AND state = %s AND assignee IS NOT DISTINCT FROM %s"
                "   AND coalesce(btrim(to_jsonb(work_items)->>'external_executor'), '') = %s"
                "   AND " + _UNPINNED +
                " RETURNING id, state, assignee",
                (lifecycle.REQUESTED, int(item_id), str(state), assignee,
                 (executor or "").strip()))
            if not rows:
                return None
            tx.execute("UPDATE work_item_delegations SET outcome = 'annulee',"
                       " resolved_at = now(), resolved_by = %s"
                       " WHERE work_item_id = %s AND outcome IS NULL",
                       (actor or "", int(item_id)))
            tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor,"
                       " created_at) VALUES (%s, %s, %s, %s, clock_timestamp())",
                       (int(item_id), lifecycle.REQUESTED, note, actor))
            return dict(rows[0])

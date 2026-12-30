# SPDX-License-Identifier: AGPL-3.0-only
"""L385: graph edits and audit records on the same Postgres transaction."""
from __future__ import annotations

from ..work_dependencies import WorkDependencies as Contract
from .landings import Landings
from ... import work_lifecycle as lifecycle
from ...db import DbError

_DONE = lifecycle.COMPLETED
_DONE_SQL = f"('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':work_dependencies', 0))"
#: SQLSTATE `insufficient_privilege` (rôle sans SELECT sur une table lue).
_INSUFFICIENT_PRIVILEGE = "42501"

#: #1922 : un lot pinné sur une révision Process ne bouge que par le registre
#: (`process_registry`), qui vérifie la garde serveur avant d'écrire. Les
#: écritures historiques d'état filtrent donc la colonne DANS le SQL : une
#: adoption concurrente (qui garde l'état) ne laisse plus passer un move
#: legacy entre la lecture et l'UPDATE (N8 de la relecture Claude). La lecture
#: par `to_jsonb` rend `''` sur une base d'avant 0452, sans casser.
_UNPINNED = "coalesce(to_jsonb(work_items)->>'workflow_ref', '') = ''"


def _last_milestone(alias: str, kind: str, column: str) -> str:
    """La `column` du dernier jalon `kind` de ce lot (NULL s'il n'y en a pas)."""
    return ("(SELECT m.%s FROM work_item_milestones m"
            "  WHERE m.work_item_id = %s.id AND m.kind = '%s'"
            "  ORDER BY m.at DESC, m.id DESC LIMIT 1)" % (column, alias, kind))


def last_freeze_sha(alias: str) -> str:
    """Le sha nommé par le dernier gel (`''` quand il n'en nomme aucun)."""
    return _last_milestone(alias, "frozen", "sha")


#: #1677 B1 : le verdict n'est retenu que s'il NOMME le dernier gel — la règle
#: de `progress._verdict_applies` et de `merge_queue` (un ok d'une tête
#: jamais regelée ne vaut plus). Le préfixe est admis (`progress._same_commit`,
#: casse ignorée) ; quand un sha manque d'un côté, on retombe sur les instants.
def current_verdict(alias: str) -> str:
    """SQL : le verdict RETENU d'un lot (`ok`/`blocked`/NULL), c'est-à-dire le
    dernier verdict s'il porte sur le dernier gel — un lot regelé après un `ok`
    repasse en relecture, un lot regelé après un `blocked` n'attend plus de
    correction. NULL quand le verdict ne porte pas sur le dernier gel (ou
    qu'il n'y en a pas).

    Seul point de lecture de cette règle : les lots actionnables du relevé et
    les propositions de relecture s'y appuient, pour qu'un lot ne soit jamais
    relu sur un verdict périmé (#1677 B1). La prise (L165) ne s'en sert plus :
    depuis #2252, seule une fusion satisfait une dépendance."""
    return (
        "(SELECT CASE"
        "   WHEN v.verdict IS NULL THEN NULL"
        "   WHEN f.sha IS NULL THEN v.verdict"
        "   WHEN btrim(v.sha) <> '' AND btrim(f.sha) <> '' THEN"
        "        CASE WHEN lower(btrim(v.sha)) = lower(btrim(f.sha))"
        "               OR starts_with(lower(btrim(v.sha)), lower(btrim(f.sha)))"
        "               OR starts_with(lower(btrim(f.sha)), lower(btrim(v.sha)))"
        "             THEN v.verdict END"
        "   WHEN v.at >= f.at THEN v.verdict END"
        "   FROM (SELECT m.verdict, m.sha, m.at FROM work_item_milestones m"
        "          WHERE m.work_item_id = %s.id AND m.kind = 'verdict'"
        "          ORDER BY m.at DESC, m.id DESC LIMIT 1) v"
        "   LEFT JOIN LATERAL (SELECT m.sha, m.at FROM work_item_milestones m"
        "          WHERE m.work_item_id = %s.id AND m.kind = 'frozen'"
        "          ORDER BY m.at DESC, m.id DESC LIMIT 1) f ON true)"
        % (alias, alias))


def freeze_due(alias: str) -> str:
    """#3986: author owes a declared freeze unless review is explicitly waived.

    A QA transition alone is not a declared freeze. Without a freeze the
    class resolver cannot certify a light lot, so this keeps its cautious
    default. The pilot's explicit review waiver still takes precedence.
    """
    return ("(NOT EXISTS (SELECT 1 FROM work_item_milestones m"
            " WHERE m.work_item_id = {a}.id AND m.kind = 'frozen')"
            " AND coalesce({a}.reviewer, '') <> '-none')").format(a=alias)


def fix_owed(alias: str) -> str:
    """#5151 (B1 de ameesh-cx3) : SQL « l'assigné doit une correction », la
    règle de `review_designation_activation._owed_read` (#3288, #2231).

    Avec des sièges désignés (`reviewers`), le DERNIER verdict de chaque
    relecteur désigné sur le dernier gel tranche : un `blocked` de A n'est pas
    levé par un `ok` de B rendu après. Sans siège, le dernier verdict du gel
    décide (`current_verdict`). Un verdict s'applique au gel par son sha
    (préfixe admis), à défaut par son instant, comme `current_verdict`."""
    seats = ("(SELECT lower(btrim(s)) FROM unnest({a}.reviewers) s"
             " WHERE btrim(s) NOT IN ('', '-none'))")
    return ("(CASE WHEN EXISTS " + seats + " THEN EXISTS ("
            "SELECT 1 FROM (SELECT DISTINCT ON (lower(btrim(m.actor))) m.verdict"
            "   FROM work_item_milestones m"
            "   LEFT JOIN LATERAL (SELECT fz.sha, fz.at FROM work_item_milestones fz"
            "          WHERE fz.work_item_id = {a}.id AND fz.kind = 'frozen'"
            "          ORDER BY fz.at DESC, fz.id DESC LIMIT 1) f ON true"
            "  WHERE m.work_item_id = {a}.id AND m.kind = 'verdict'"
            "    AND lower(btrim(m.actor)) IN " + seats +
            "    AND (f.sha IS NULL"
            "         OR (btrim(coalesce(m.sha, '')) <> '' AND btrim(f.sha) <> ''"
            "             AND (lower(btrim(m.sha)) = lower(btrim(f.sha))"
            "                  OR starts_with(lower(btrim(m.sha)), lower(btrim(f.sha)))"
            "                  OR starts_with(lower(btrim(f.sha)), lower(btrim(m.sha)))))"
            "         OR (btrim(coalesce(m.sha, '')) = '' AND m.at >= f.at))"
            "  ORDER BY lower(btrim(m.actor)), m.at DESC, m.id DESC) last"
            " WHERE last.verdict = 'blocked')"
            " ELSE coalesce(" + current_verdict(alias) + " = 'blocked', false) END)"
            ).format(a=alias)


def wake_defers(alias: str) -> str:
    """#5037 : ce réveil programmé futur écarte-t-il encore ce lot ?

    Un réveil futur vaut attente (#5028), sauf quand une correction est due :
    un lot en `qa` sans gel déclaré (`freeze_due`) ou à verdict courant
    bloquant attend un geste de son auteur, pas l'échéance. Le réveil ne le
    sort donc ni des lots actionnables ni de ceux qui occupent l'agent (N2 de
    la revue de #5028). `False` (aucune attente par réveil) sans réveil
    futur ; l'appelant écrit `AND NOT ` + ce prédicat.
    """
    return ("({a}.wake_at IS NOT NULL AND {a}.wake_at > clock_timestamp()"
            " AND NOT " + owed_by_assignee(alias).replace("{", "{{").replace("}", "}}")
            + ")").format(a=alias)


#: #5151 : `planned_source` des dates écrites par `work schedule`
#: (`lot_schedule.SOURCE`, recopié ici : le stockage n'importe pas le planificateur)
SCHEDULE_SOURCE = "reference p80"


def start_defers(alias: str, today: str) -> str:
    """#5151 : ce début planifié futur écarte-t-il encore ce lot ?

    Un début après `today` (expression SQL du jour local) vaut attente, sauf
    pour un lot de priorité 1 daté par le planificateur (`SCHEDULE_SOURCE`) :
    cette date n'est qu'une projection de file, pas une attente déclarée. Une
    date posée à la main reste une attente, même en P1. #5161 : comme pour
    `wake_defers`, un lot en qa dont l'assigné doit le geste (gel manquant ou
    correction due) n'est jamais écarté par sa date. L'appelant écrit
    `AND NOT ` + ce prédicat (sans `%`, sûr dans une requête paramétrée).
    """
    return ("({a}.planned_start IS NOT NULL AND {a}.planned_start > {t}"
            " AND NOT (coalesce({a}.priority, 2) = 1"
            " AND left(coalesce({a}.planned_source, ''), {n}) = '{src}')"
            " AND NOT " + owed_by_assignee(alias).replace("{", "{{").replace("}", "}}")
            + ")").format(a=alias, t=today, n=len(SCHEDULE_SOURCE), src=SCHEDULE_SOURCE)


def owed_by_assignee(alias: str) -> str:
    """#5161 : SQL « ce lot en qa attend un geste de son assigné » — gel
    manquant (`freeze_due`) ou correction due (`fix_owed`). Un tel lot occupe
    son auteur et reste actionnable (#1677, #5151), malgré son état « en
    attente d'autrui »."""
    return ("({a}.state = '{qa}' AND (".format(a=alias, qa=lifecycle.QA)
            + freeze_due(alias) + " OR " + fix_owed(alias) + "))")


def not_blocking(alias: str) -> str:
    """#2252 : prédicat SQL « ce lot ne bloque plus » — il est FUSIONNÉ
    (`merged`/`promoted`/`closed`). Un lot en `qa`, même à verdict courant
    favorable et à tête relue, ne libère plus ses dépendants.

    #1677 avait admis le `qa` à verdict courant favorable comme satisfait, le
    dépendant s'empilant sur la tête gelée. Le 17/10, #661 a reçu un `ok` à
    13:45:52, #667 a été pris à 13:45:57, puis #661 a reçu un `blocked` à
    13:46:07 : l'agent s'est retrouvé sur une base qui venait de changer. La
    règle voulue par #2252 est celle de `work show` et de « planned: waiting
    on lots » — une dépendance n'est satisfaite que fusionnée —, pour qu'aucun
    lot ne soit pris sur une base instable. L'inverse exact du `blocking` rendu
    par `for_items` et lu par la prise (`unassigned_lots`, `assign ready_only`).
    """
    return "(%s.state IN %s)" % (alias, _DONE_SQL)


def depends_on_sql(item: str, target: str, *,
                   items: str = "work_items") -> str:
    """#8524 : prédicat SQL « `item` dépend de `target` », directement ou par
    une chaîne de prérequis encore bloquants.

    Même règle que `slo.depends_transitively` : une arête dont le bloqueur est
    fusionné (`not_blocking`) est satisfaite et ne transmet plus la
    dépendance. `item`, `target` et `items` sont des expressions/relations SQL
    de confiance (alias de `work_items`, CTE des lots ouverts), jamais des
    entrées utilisateur. Le parcours est borné par le graphe (UNION déduplique
    les cycles, que l'édition refuse par ailleurs)."""
    return ("EXISTS (WITH RECURSIVE reach(id) AS ("
            "  SELECT d.blocker_id FROM work_item_dependencies d"
            "   JOIN " + items + " b ON b.id = d.blocker_id"
            "  WHERE d.work_item_id = " + item + " AND NOT " + not_blocking("b") +
            "  UNION"
            "  SELECT d.blocker_id FROM work_item_dependencies d"
            "   JOIN reach r ON d.work_item_id = r.id"
            "   JOIN " + items + " b ON b.id = d.blocker_id"
            "  WHERE NOT " + not_blocking("b") + ")"
            " SELECT 1 FROM reach WHERE reach.id = " + target + ")")


class WorkDependencies(Contract):

    def __init__(self, db):
        self.db = db
        # P1b #7650 : les landings sont une table du module `dev`.
        self._landings = Landings(db)

    def lock(self):
        # Les fermetures de lot appellent ce verrou avec la TRANSACTION
        # (`work_dependencies.lock(tx)`, work.py) : il tient jusqu'au commit.
        # #2171 N1 : les gestes d'atterrissage ci-dessous, eux, tenaient `db`
        # (le pilote) et non `tx` — ils utilisent donc `tx.execute(_LOCK)`.
        self.db.execute(_LOCK)

    @staticmethod
    def _journal(tx, item_id, blocker_id, action, actor):
        tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor, created_at)"
                   " SELECT id, CASE WHEN state = 'delivered' THEN coalesce(to_jsonb(work_items)->>'legacy_state', state) ELSE state END, %s, %s, clock_timestamp() FROM work_items WHERE id = %s",
                   ("Dependency %s: lot #%d" % (action, blocker_id), actor, item_id))
        tx.execute("UPDATE work_items SET updated_at = clock_timestamp() WHERE id = %s", (item_id,))

    def add(self, item_id, blocker_id, *, actor):
        if item_id == blocker_id:
            return {"error": "self_dependency"}
        with self.db.transaction() as tx:
            # One graph lock per schema, including removals: two concurrent
            # edits cannot independently pass their cycle checks then cycle.
            tx.execute(_LOCK)
            rows = tx.query("SELECT id, state FROM work_items WHERE id IN (%s, %s)"
                            " ORDER BY id FOR UPDATE", (item_id, blocker_id))
            states = {int(row["id"]): row["state"] for row in rows}
            if item_id not in states or blocker_id not in states:
                return {"error": "unknown_lot"}
            if tx.query("SELECT 1 FROM work_item_dependencies WHERE work_item_id = %s"
                        " AND blocker_id = %s", (item_id, blocker_id)):
                return {"added": False}
            if states[item_id] in _DONE or states[blocker_id] in _DONE:
                return {"error": "finished_lot"}
            cycle = tx.query("""
                WITH RECURSIVE reach(id) AS (
                    SELECT blocker_id FROM work_item_dependencies WHERE work_item_id = %s
                    UNION
                    SELECT d.blocker_id FROM work_item_dependencies d JOIN reach r
                        ON d.work_item_id = r.id
                ) SELECT 1 FROM reach WHERE id = %s LIMIT 1
                """, (blocker_id, item_id))
            if cycle:
                return {"error": "dependency_cycle"}
            tx.execute("INSERT INTO work_item_dependencies(work_item_id, blocker_id, created_by)"
                       " VALUES (%s, %s, %s)", (item_id, blocker_id, actor))
            self._journal(tx, item_id, blocker_id, "added", actor)
            return {"added": True}

    def remove(self, item_id, blocker_id, *, actor):
        with self.db.transaction() as tx:
            tx.execute(_LOCK)
            tx.query("SELECT id FROM work_items WHERE id = %s FOR UPDATE", (item_id,))
            removed = tx.query("DELETE FROM work_item_dependencies WHERE work_item_id = %s"
                               " AND blocker_id = %s RETURNING work_item_id", (item_id, blocker_id))
            if not removed:
                return False
            self._journal(tx, item_id, blocker_id, "removed", actor)
            return True

    def for_items(self, item_ids):
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return []
        # #4621 : la cause dependency-blocking nomme la phase de livraison
        # (`merged`/`promoted`), comme les états de policy, pas le core
        # `delivered`. Le prédicat `blocking` garde sa définition (lifecycle
        # DELIVERED) : seul l'affichage change.
        # #7760 : `start_on` dit qu'un prérequis `validated` que le dépendant
        # chevauche ne retient plus le démarrage (la fusion, elle, attend).
        # #6881 : la connexion limitée du bureau n'a pas SELECT sur
        # `work_item_footprints` (liste exacte de `_bureau-droits.sql`) ; or
        # `work show` lit ces arêtes pour l'affichage. On dégrade alors en
        # `false` — l'attente « blocking » est la lecture prudente, et les
        # gardes qui décident du démarrage lisent les empreintes avec un rôle
        # qui y a droit. Pas de GRANT : ce lot reste hors classe droits SQL.
        # Le prédicat vit dans le module `dev` : `_start_on_pairs` l'exécute
        # sur sa connexion qualifiée (revue B1 de #7650).
        rows = self.db.query("""
            SELECT d.work_item_id, d.blocker_id, d.created_by,
                   extract(epoch FROM d.created_at)::float8 AS created_ts,
                   coalesce(to_jsonb(w)->>'legacy_state', w.state) AS blocker_state,
                   w.branch AS blocker_branch,
                   (SELECT m.sha FROM work_item_milestones m
                     WHERE m.work_item_id = w.id AND m.kind = 'frozen'
                     ORDER BY m.at DESC, m.id DESC LIMIT 1) AS blocker_frozen_sha,
                   NOT """ + not_blocking("w") + """ AS blocking,
                   false AS start_on
            FROM work_item_dependencies d JOIN work_items w ON w.id = d.blocker_id
            WHERE d.work_item_id IN (""" + ", ".join(["%s"] * len(ids)) + ")"
            " ORDER BY d.work_item_id, d.blocker_id", tuple(ids))
        starts = self._start_on_pairs(ids)
        if starts:
            for row in rows:
                row["start_on"] = ((int(row["work_item_id"]),
                                    int(row["blocker_id"])) in starts)
        return rows

    def _start_on_pairs(self, ids):
        """#7760 : les couples « démarrage sur », lus par le module `dev`.

        Le prédicat nomme `work_item_footprints`, une table du module : il ne
        doit pas être exécuté sur la connexion brute du noyau, qui ne le
        résoudrait plus après P2 (revue B1 de #7650).
        """
        from .work_dev import DevWork
        try:
            return DevWork(self.db).start_on_pairs(ids)
        except DbError as exc:
            if exc.sqlstate != _INSUFFICIENT_PRIVILEGE:
                raise
            return set()

    # ------------------------------------------------------------------
    # #4167 : liens typés (duplicates, supersedes, part_of, conflicts_with)
    # ------------------------------------------------------------------

    @staticmethod
    def _link_ends(item_id, other_id, kind):
        """`conflicts_with` est symétrique : rangé plus petit id d'abord."""
        if kind == "conflicts_with" and item_id > other_id:
            return other_id, item_id
        return item_id, other_id

    def add_link(self, item_id, other_id, kind, *, actor):
        if item_id == other_id:
            return {"error": "self_link"}
        with self.db.transaction() as tx:
            # même verrou que le graphe des prérequis : une passe qui lit les
            # deux graphes ne voit jamais une édition à moitié faite
            tx.execute(_LOCK)
            rows = tx.query("SELECT id, state FROM work_items WHERE id IN (%s, %s)"
                            " ORDER BY id FOR UPDATE", (item_id, other_id))
            states = {int(row["id"]): row["state"] for row in rows}
            if item_id not in states or other_id not in states:
                return {"error": "unknown_lot"}
            a, b = self._link_ends(item_id, other_id, kind)
            if tx.query("SELECT 1 FROM work_item_links WHERE work_item_id = %s"
                        " AND other_id = %s AND kind = %s", (a, b, kind)):
                return {"added": False}
            if kind == "conflicts_with":
                # un conflit avec un lot fini n'a plus rien à trancher
                if states[item_id] in _DONE or states[other_id] in _DONE:
                    return {"error": "finished_lot"}
            elif tx.query("""
                    WITH RECURSIVE reach(id) AS (
                        SELECT other_id FROM work_item_links
                         WHERE work_item_id = %s AND kind = %s
                        UNION
                        SELECT l.other_id FROM work_item_links l JOIN reach r
                            ON l.work_item_id = r.id AND l.kind = %s
                    ) SELECT 1 FROM reach WHERE id = %s LIMIT 1
                    """, (other_id, kind, kind, item_id)):
                return {"error": "link_cycle"}
            tx.execute("INSERT INTO work_item_links(work_item_id, other_id, kind, created_by)"
                       " VALUES (%s, %s, %s, %s)", (a, b, kind, actor))
            self._landing_journal(tx, item_id, "Link added: %s lot #%d" % (kind, other_id),
                                  actor)
            return {"added": True}

    def remove_link(self, item_id, other_id, kind, *, actor):
        a, b = self._link_ends(item_id, other_id, kind)
        with self.db.transaction() as tx:
            tx.execute(_LOCK)
            tx.query("SELECT id FROM work_items WHERE id = %s FOR UPDATE", (item_id,))
            removed = tx.query("DELETE FROM work_item_links WHERE work_item_id = %s"
                               " AND other_id = %s AND kind = %s RETURNING kind",
                               (a, b, kind))
            if not removed:
                return False
            self._landing_journal(tx, item_id, "Link removed: %s lot #%d" % (kind, other_id),
                                  actor)
            return True

    def decide_link(self, item_id, other_id, *, decision, actor):
        a, b = self._link_ends(item_id, other_id, "conflicts_with")
        with self.db.transaction() as tx:
            tx.execute(_LOCK)
            tx.query("SELECT id FROM work_items WHERE id IN (%s, %s) ORDER BY id FOR UPDATE",
                     (a, b))
            rows = tx.query("SELECT decision FROM work_item_links WHERE work_item_id = %s"
                            " AND other_id = %s AND kind = 'conflicts_with' FOR UPDATE",
                            (a, b))
            if not rows:
                return {"error": "no_link"}
            if rows[0].get("decision") == decision:
                return {"decided": False}
            tx.execute("UPDATE work_item_links SET decision = %s, decided_by = %s,"
                       " decided_at = clock_timestamp() WHERE work_item_id = %s"
                       " AND other_id = %s AND kind = 'conflicts_with'",
                       (decision, actor, a, b))
            for lot, peer in ((a, b), (b, a)):
                self._landing_journal(tx, lot, "Conflict with lot #%d decided: %s"
                                      % (peer, decision), actor)
            return {"decided": True}

    _LINK_COLUMNS = """
            l.work_item_id, l.other_id, l.kind, l.created_by,
            extract(epoch FROM l.created_at)::float8 AS created_ts,
            l.decision, l.decided_by,
            extract(epoch FROM l.decided_at)::float8 AS decided_ts,
            a.state AS item_state, b.state AS other_state,
            (a.state NOT IN """ + _DONE_SQL + " AND b.state NOT IN " + _DONE_SQL + """) AS open
            """

    def links_for(self, item_ids):
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return []
        marks = ", ".join(["%s"] * len(ids))
        return self.db.query(
            "SELECT" + self._LINK_COLUMNS +
            " FROM work_item_links l JOIN work_items a ON a.id = l.work_item_id"
            " JOIN work_items b ON b.id = l.other_id"
            " WHERE l.work_item_id IN (" + marks + ") OR l.other_id IN (" + marks + ")"
            " ORDER BY l.work_item_id, l.other_id, l.kind", tuple(ids) * 2)

    def link_lots(self, *, project=None, closed_since_ts=None, ids=()):
        if project is None:
            wanted = sorted({int(i) for i in ids})
            if not wanted:
                return []
            return self.db.query(
                "SELECT id, state FROM work_items WHERE id IN ("
                + ", ".join(["%s"] * len(wanted)) + ") ORDER BY id", tuple(wanted))
        # #4174 : la correspondance de projet du plan ouvert
        # (`project_plan_rows`), sans ses colonnes de planification.
        closed = (" OR (w.state IN " + _DONE_SQL + " AND w.updated_at >= to_timestamp(%s))"
                  if closed_since_ts is not None else "")
        return self.db.query(
            "SELECT w.id, w.state FROM work_items w"
            " LEFT JOIN work_packages k ON k.id = w.package_id"
            " LEFT JOIN work_packages kp ON kp.id = w.package_parent"
            " WHERE coalesce(nullif(btrim(w.app), ''), nullif(btrim(w.team), ''),"
            "                nullif(btrim(k.team), ''), nullif(btrim(kp.team), ''), '') = %s"
            " AND w.type <> 'improvement'"
            " AND (w.state NOT IN " + _DONE_SQL + closed + ")"
            " ORDER BY w.id",
            (str(project),) + ((float(closed_since_ts),) if closed_since_ts is not None else ()))

    def undecided_conflicts(self):
        return self.db.query(
            "SELECT" + self._LINK_COLUMNS + ","
            " a.assignee AS item_assignee, b.assignee AS other_assignee,"
            " a.app AS item_app, a.title AS item_title, b.title AS other_title"
            " FROM work_item_links l JOIN work_items a ON a.id = l.work_item_id"
            " JOIN work_items b ON b.id = l.other_id"
            " WHERE l.kind = 'conflicts_with' AND l.decision IS NULL"
            " AND a.state NOT IN " + _DONE_SQL + " AND b.state NOT IN " + _DONE_SQL +
            " ORDER BY l.work_item_id, l.other_id")

    @staticmethod
    def _landing_journal(tx, item_id, note, actor):
        tx.execute("INSERT INTO work_item_events(work_item_id, state, note, actor, created_at)"
                   " SELECT id, CASE WHEN state = 'delivered' THEN coalesce(to_jsonb(work_items)->>'legacy_state', state) ELSE state END, %s, %s, clock_timestamp() FROM work_items WHERE id = %s",
                   (note, actor, item_id))
        tx.execute("UPDATE work_items SET updated_at = clock_timestamp() WHERE id = %s", (item_id,))

    def set_landing(self, item_id, vehicle_id, *, until_on, actor):
        if item_id == vehicle_id:
            return {"error": "self_landing"}
        with self.db.transaction() as tx:
            # #2171 N1 : le verrou est celui de la TRANSACTION. `self.db.execute`
            # le posait dans une autre session (pilote psql, autocommit) : il
            # était relâché aussitôt, et le « même verrou que le graphe » était
            # faux.
            tx.execute(_LOCK)
            rows = tx.query("SELECT id, state FROM work_items WHERE id IN (%s, %s)"
                            " ORDER BY id FOR UPDATE", (item_id, vehicle_id))
            states = {int(row["id"]): row["state"] for row in rows}
            if item_id not in states or vehicle_id not in states:
                return {"error": "unknown_lot"}
            if states[item_id] in _DONE:
                return {"error": "finished_lot"}
            # #2171 N3 : seul un lot en revue peut être parqué ; un lot en
            # build, bloqué ou en attente d'un humain garde son signal.
            if states[item_id] not in lifecycle.TO_VALIDATE:
                return {"error": "not_in_review"}
            if states[vehicle_id] in _DONE:
                return {"error": "finished_vehicle"}
            if states[vehicle_id] == lifecycle.BLOCKED:
                return {"error": "blocked_vehicle"}
            # #1945, revue B : l'admission est ÉPINGLÉE au gel du véhicule. La
            # tête est lue dans la même transaction que l'écriture ; sans gel,
            # rien ne peut être épinglé et la déclaration est refusée.
            # #2171 N2 : à instants égaux, le dernier gel est le (at, id) le plus
            # grand — même règle que planned_waits.latest_freeze.
            freezes = tx.query("""
                SELECT sha FROM work_item_milestones
                 WHERE work_item_id = %s AND kind = 'frozen'
                   AND btrim(coalesce(sha, '')) <> ''
                 ORDER BY at DESC, id DESC LIMIT 1""", (vehicle_id,))
            if not freezes:
                return {"error": "no_freeze"}
            pinned = freezes[0]["sha"].strip()
            self._landings.set(tx, item_id, vehicle_id, pinned_sha=pinned,
                               until_on=until_on, actor=actor)
            self._landing_journal(
                tx, item_id,
                "Landing declared: vehicle #%d until %s (frozen %s)"
                % (vehicle_id, until_on, pinned[:12]), actor)
            return {"landed": True}

    def clear_landing(self, item_id, *, actor):
        with self.db.transaction() as tx:
            tx.execute(_LOCK)                 # #2171 N1 : même verrou, dans la transaction
            vehicle_id = self._landings.clear(tx, item_id)
            if vehicle_id is None:
                return False
            self._landing_journal(
                tx, item_id, "Landing cleared: vehicle #%d" % int(vehicle_id), actor)
            return True

    def landings_on_vehicle(self, vehicle_id):
        """#3641 : les déclarations épinglées à ce véhicule (lecture groupée)."""
        return self._landings.on_vehicle(vehicle_id)

    @staticmethod
    def _current_freeze(tx, vehicle_id):
        """#3641 : le gel courant du véhicule, sous le verrou des landings.

        Même règle que `set_landing` et `planned_waits.latest_freeze` : le
        dernier jalon `frozen` non vide, départagé par `(at, id)`. Rend `''`
        sans gel."""
        rows = tx.query("""
            SELECT sha FROM work_item_milestones
             WHERE work_item_id = %s AND kind = 'frozen'
               AND btrim(coalesce(sha, '')) <> ''
             ORDER BY at DESC, id DESC LIMIT 1""", (int(vehicle_id),))
        return (rows[0]["sha"] or "").strip() if rows else ""

    def landing_matches(self, item_id, vehicle_id, pinned_sha, *, frozen_sha):
        """#3641 : la déclaration est-elle encore celle du gel `frozen_sha` ?

        Revalidation sous le verrou des landings, avant de prévenir le
        déclarant : une déclaration renouvelée depuis, ou un gel plus récent,
        ne reçoit pas d'avis pour un gel retardé."""
        with self.db.transaction() as tx:
            tx.execute(_LOCK)
            tx.execute("SELECT id FROM work_items WHERE id = %s FOR NO KEY UPDATE",
                       (int(vehicle_id),))
            if self._current_freeze(tx, vehicle_id) != frozen_sha:
                return False
            return self._landings.pinned(item_id, vehicle_id) == pinned_sha

    def landings_for(self, item_ids):
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return []
        return self._landings.for_items(ids)

    def chained_after_freeze(self, blocker_id, *, chain_apps, taker):
        """#11417 : voir le contrat. Même prédicat que la prise (`exempt_sql`
        sous le preneur) : le réveil n'annonce que ce que la garde laissera
        prendre."""
        from ... import feature_chain
        chain = feature_chain.of_apps(chain_apps)
        if chain is None:
            return []
        chain = chain.for_taker(taker)
        if chain.taker is None:
            return []
        exempt = feature_chain.exempt_sql
        return self.db.query(
            "SELECT w.id, w.title, w.app, w.assignee, w.branch FROM work_items w"
            " JOIN work_item_dependencies d ON d.work_item_id = w.id"
            " JOIN work_items b ON b.id = d.blocker_id"
            " WHERE d.blocker_id = %s"
            f"   AND w.state = '{lifecycle.REQUESTED}'"
            "   AND (w.assignee IS NULL OR btrim(w.assignee) = %s)"
            "   AND to_jsonb(w)->>'external_executor' IS NULL"
            "   AND " + exempt("w", "b", chain) +
            "   AND NOT EXISTS (SELECT 1 FROM work_item_dependencies od"
            "                     JOIN work_items ob ON ob.id = od.blocker_id"
            "                    WHERE od.work_item_id = w.id"
            "                      AND NOT " + not_blocking("ob") +
            "                      AND NOT " + exempt("w", "ob", chain) + ")"
            " ORDER BY w.id", (int(blocker_id), chain.taker))

    def chained_followers(self, blocker_id, *, chain_apps, taker):
        """#11420 : voir le contrat. Même preuve de fonctionnalité que le
        reciblage (`same_unit_sql`), plus l'arête de dépendance."""
        from ... import feature_chain
        chain = feature_chain.of_apps(chain_apps)
        taker = str(taker or "").strip()
        if chain is None or not taker:
            return []
        started = (lifecycle.IN_PROGRESS, lifecycle.QA, lifecycle.VALIDATED,
                   lifecycle.BLOCKED, lifecycle.WAITING_HUMAN)
        return self.db.query(
            "SELECT w.id, w.title, w.app, w.assignee, w.branch, w.state FROM work_items w"
            " JOIN work_item_dependencies d ON d.work_item_id = w.id"
            " JOIN work_items b ON b.id = d.blocker_id"
            " WHERE d.blocker_id = %s AND w.state = ANY(%s::text[])"
            "   AND btrim(w.assignee) = %s"
            "   AND " + feature_chain.same_unit_sql("w", "b", chain) +
            " ORDER BY w.id", (int(blocker_id), list(started), taker))

    def chained_lots(self, limit):
        """#11420 : voir le contrat."""
        rows = self.db.query(
            "SELECT w.id FROM work_items w"
            " JOIN (SELECT btrim(m.work_item_id) AS lot, min(m.id) AS first"
            "         FROM agent_mailbox m WHERE m.payload ? 'chained_sublot'"
            "        GROUP BY btrim(m.work_item_id)) c ON c.lot = w.id::text"
            " WHERE w.state = ANY(%s::text[])"
            " ORDER BY c.first LIMIT %s",
            (list(lifecycle.DELIVERED), max(int(limit), 0)))
        return [int(row["id"]) for row in rows]

    def chained_on_base(self, blocker_id, item_ids, *, chain_apps):
        """#11419 : voir le contrat. Même preuve de fonctionnalité que la
        prise et les plafonds (`same_unit_sql`), plus l'arête de dépendance."""
        from ... import feature_chain
        chain = feature_chain.of_apps(chain_apps)
        ids = sorted({int(i) for i in item_ids or ()})
        if chain is None or not ids:
            return []
        rows = self.db.query(
            "SELECT w.id FROM work_items w"
            " JOIN work_item_dependencies d ON d.work_item_id = w.id"
            " JOIN work_items b ON b.id = d.blocker_id"
            " WHERE d.blocker_id = %s AND w.id = ANY(%s::bigint[])"
            "   AND " + feature_chain.same_unit_sql("w", "b", chain) +
            " ORDER BY w.id", (int(blocker_id), ids))
        return [int(row["id"]) for row in rows]

    def release_unassigned(self, item_ids, *, actor):
        """#1668 : un dépendant NON ASSIGNÉ dont la dernière attente vient de
        tomber repasse `blocked` → `intake` dans la transaction de fermeture.

        Sans ce geste, `lot_sessions.actionable` (qui ne lit que `intake` et
        `build`) ne le voit pas : il reste invisible au self-service jusqu'à ce
        qu'une alerte stale le fasse rouvrir à la main, jusqu'à 14 h plus tard.
        Les lots assignés ne bougent pas : le courrier de réveil (L385) porte
        le geste à leur agent, qui peut juger la suite. Appelé dans la
        transaction qui ferme le bloqueur, sous son verrou de graphe : la
        réouverture est committée avec la fermeture, ou pas du tout.
        Un lot retenu par le registre Process (`workflow_ref` non nul) n'est
        jamais rouvert ici : sa retenue (`blocked`) ne tombe que par une
        commande `release` du registre, vérifiée par C (#1922/B4).
        Rend les identifiants rouverts."""
        ids = sorted({int(i) for i in item_ids})
        if not ids:
            return []
        rows = self.db.query(
            f"UPDATE work_items SET state = '{lifecycle.REQUESTED}', updated_at = clock_timestamp()"
            " WHERE id IN (" + ", ".join(["%s"] * len(ids)) + ")"
            f" AND state = '{lifecycle.BLOCKED}' AND assignee IS NULL"
            " AND " + _UNPINNED + " RETURNING id", tuple(ids))
        for row in rows:
            self.db.execute(
                "INSERT INTO work_item_events(work_item_id, state, note, actor, created_at)"
                " VALUES (%s, 'intake', %s, %s, clock_timestamp())",
                (int(row["id"]),
                 "Dependency released: back to intake (no assignee, #1668)", actor or ""))
        return [int(row["id"]) for row in rows]

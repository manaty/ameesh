# SPDX-License-Identifier: AGPL-3.0-only
"""Pilote Postgres : lectures de la vue d'avancement (`ameesh progress`, L24).

Lectures seules sur les tables existantes (`work_items`, `work_item_events`,
`work_item_milestones` (L10),
`actions`, `agent_registry`, `spend_pending`, `agent_mailbox`, `turn_costs`) :
le lot L24 n'a pas de migration. Les listes de noms restent développées en
marqueurs `%s` (même SQL pour psql et psycopg) ; les listes d'ids des lectures
groupées lient UN tableau (`= ANY(%s::bigint[])`, #5585) et sont découpées en
pages de `GROUPED_IDS_MAX` : au-delà, le SQL de 18 Ko et les 4 500 paramètres
faisaient abandonner l'index du lot au planificateur. Un filtre absent n'est
jamais un paramètre NULL typé par le serveur.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

from .. import interface
from .work import item_columns

#: états d'action qui attendent encore quelque chose (non terminaux)
_OPEN_ACTION_STATES = ("proposed", "approved", "launched", "unknown")

#: #5585 : au plus 1 000 lots par lecture groupée. Les ids d'un lot restent
#: dans une seule page : la fenêtre `lag` des transitions garde son sens.
GROUPED_IDS_MAX = 1000


_ACTION_COLUMNS = """
    action_id, project, work_item, proposed_by, connector, operation, target, class,
    state, attempts, last_actor, auth_kind, auth_approver, approvers,
    extract(epoch from created_at)::float8  AS created_ts,
    extract(epoch from updated_at)::float8  AS updated_ts,
    extract(epoch from approved_at)::float8 AS approved_ts,
    extract(epoch from launched_at)::float8 AS launched_ts,
    extract(epoch from finished_at)::float8 AS finished_ts
"""


def _marks(values) -> str:
    return ", ".join(["%s"] * len(values))


def _id_pages(item_ids):
    """Ids entiers, sans doublon, par pages de `GROUPED_IDS_MAX` (#5585).

    Dédupliquer garde le contrat de `IN`/`ANY` : un id répété ne rend pas
    deux fois la même ligne, même quand il tombe dans deux pages.
    """
    ids = list(dict.fromkeys(int(i) for i in item_ids))
    for start in range(0, len(ids), GROUPED_IDS_MAX):
        yield ids[start:start + GROUPED_IDS_MAX]


class Progress(interface.Progress):

    def lots(self, *, since_ts, project, limit) -> list[dict]:
        # L61 : lecture de `reviewer` sans sonde, cette commande est bornée
        sql = (("SELECT %s, count(*) OVER ()::bigint AS total FROM work_items"
                f" WHERE (state NOT IN ('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')"
                "        OR updated_at >= to_timestamp(%%s))"
                % item_columns(self.db, "work_items"))
               # #8194 : un suivi n'est ni du travail en cours ni du débit
               + " AND " + lifecycle.not_follow_up_sql())
        params: list = [float(since_ts)]
        if project:
            sql += " AND (app = %s OR workstream = %s)"
            params += [project, project]
        # borne de rendu : les ouverts d'abord, puis les plus récents
        sql += (f" ORDER BY (state IN ('{lifecycle.DELIVERY_RECORDED}', '{lifecycle.PROMOTED}', '{lifecycle.CLOSED}')), updated_at DESC, id DESC"
                " LIMIT %s")
        params.append(int(limit))
        return self.db.query(sql, tuple(params))

    def lot_events(self, item_ids) -> list[dict]:
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(
                "SELECT id, work_item_id, state, note, actor,"
                "       extract(epoch from created_at)::float8 AS created_ts"
                "  FROM work_item_events WHERE work_item_id = ANY(%s::bigint[])"
                " ORDER BY id", (page,))
        return sorted(rows, key=lambda row: int(row["id"]))

    def lot_transitions(self, item_ids) -> list[dict]:
        # Seules les lignes où l'état change sortent : le texte des notes
        # (des mégaoctets sur une liste de lots) n'est ni lu ni transféré.
        # #9631 : une ligne `delivered` est une note (depuis #9625 elle porte
        # l'état réel de la colonne) ; la transition de livraison s'écrit sous
        # son étape `merged`/`promoted`. Ignorée AVANT le lag : une note n'est
        # jamais l'état précédent d'une transition. L'état est une constante du
        # cycle de vie, inlinée pour garder UN tableau lié par page (#5585).
        sql = ("SELECT id, work_item_id, state, actor,"
               "       extract(epoch from created_at)::float8 AS created_ts"
               "  FROM (SELECT id, work_item_id, state, actor, created_at,"
               "               lag(state) OVER (PARTITION BY work_item_id"
               "                               ORDER BY id) AS prev"
               "          FROM work_item_events"
               "         WHERE work_item_id = ANY(%%s::bigint[])"
               "           AND state <> '%s') marked"
               " WHERE prev IS DISTINCT FROM state"
               " ORDER BY id" % lifecycle.DELIVERY_RECORDED)
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(sql, (page,))
        return sorted(rows, key=lambda row: int(row["id"]))

    def lot_event_last(self, item_ids) -> list[dict]:
        last: dict[int, dict] = {}
        for page in _id_pages(item_ids):
            for row in self.db.query(
                    "SELECT work_item_id,"
                    "       extract(epoch from max(created_at))::float8 AS last_ts"
                    "  FROM work_item_events WHERE work_item_id = ANY(%s::bigint[])"
                    " GROUP BY work_item_id", (page,)):
                last[int(row["work_item_id"])] = row
        return [last[lot] for lot in sorted(last)]

    def packet_exits(self, *, since_ts) -> list[dict]:
        from ...slo import PACKET_COMPOSITION_NOTE, VEHICLE_EXIT_MARK, VEHICLE_EXIT_PREFIXES

        return self.db.query(
            "SELECT id, work_item_id, note,"
            "       extract(epoch from created_at)::float8 AS created_ts"
            "  FROM work_item_events"
            " WHERE created_at >= to_timestamp(%s) AND (note LIKE %s"
            " OR note LIKE ANY(%s) OR (note LIKE %s AND note LIKE %s))"
            " ORDER BY id",
            (float(since_ts), PACKET_COMPOSITION_NOTE + "%" + VEHICLE_EXIT_MARK + "%",
             [prefix + "%" for prefix in VEHICLE_EXIT_PREFIXES],
             "merge queue of %", "%: ejected, %"))

    def lot_delivery_notes(self, item_ids) -> list[dict]:
        # #7893 : seules les notes de l'étape de livraison sortent (état du
        # journal `merged`, `promoted` ou `delivered`) ; le texte des notes
        # ordinaires des étapes antérieures n'est ni lu ni transféré.
        states = ", ".join("'%s'" % state for state in lifecycle.DELIVERED)
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(
                "SELECT id, work_item_id, state, note, actor,"
                "       extract(epoch from created_at)::float8 AS created_ts"
                "  FROM work_item_events"
                " WHERE work_item_id = ANY(%%s::bigint[])"
                "   AND state IN (%s)"
                "   AND note IS NOT NULL AND btrim(note, %%s) <> ''"
                " ORDER BY id" % states,
                (page, interface.HOLD_NOTE_WHITESPACE))
        return sorted(rows, key=lambda row: int(row["id"]))

    def lot_hold_events(self, item_ids, patterns) -> list[dict]:
        wanted = [str(pattern) for pattern in patterns]
        if any(not pattern for pattern in wanted):
            raise ValueError("empty hold pattern")
        merged: dict[tuple[int, int], dict] = {}
        for ev in self.lot_transitions(item_ids):
            merged[(int(ev["work_item_id"]), int(ev["id"]))] = ev
        if wanted:
            # #1664 : seules les notes hold/levée sortent (motifs de
            # planned_waits, ARE) : le texte des notes ordinaires (des
            # mégaoctets sur une liste de lots) n'est ni lu ni transféré. La
            # ligne à note l'emporte sur la transition de même id.
            # #9644 : la même clause que le prédicat de
            # `work_item_events_hold_idx` rend l'index partiel utilisable ;
            # elle est plus large que les motifs exacts (toute ponctuation
            # initiale), qui filtrent toujours, et ne peut donc pas manquer
            # une note retenue. Elle ne vaut QUE pour la famille hold : les
            # autres appelants (porte prod, exceptions de paquet, unit-red)
            # passent d'autres motifs, que ce préfiltre masquerait (B #49740).
            from ...planned_waits import HOLD_NOTE_PATTERNS
            hold_only = all(pattern in HOLD_NOTE_PATTERNS for pattern in wanted)
            prefilter = ("   AND note ~* '^[^[:alnum:]]*(?:un)?hold'\n"
                         if hold_only else "")
            where = " OR ".join(["btrim(note, %s) ~* %s"] * len(wanted))
            note_params = tuple(value for pattern in wanted
                                for value in (interface.HOLD_NOTE_WHITESPACE, pattern))
            sql = ("SELECT id, work_item_id, state, note, actor,"
                   "       extract(epoch from created_at)::float8 AS created_ts"
                   "  FROM work_item_events"
                   " WHERE work_item_id = ANY(%%s::bigint[])"
                   "   AND note IS NOT NULL"
                   + prefilter +
                   "   AND (%s)"
                   " ORDER BY id") % where
            for page in _id_pages(item_ids):
                for ev in self.db.query(sql, (page,) + note_params):
                    merged[(int(ev["work_item_id"]), int(ev["id"]))] = ev
        return sorted(merged.values(), key=lambda e: int(e["id"]))

    def lot_milestones(self, item_ids) -> list[dict]:
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(
                "SELECT id, work_item_id, kind, actor, verdict, sha, note,"
                "       extract(epoch from at)::float8 AS at_ts,"
                "       (kind = 'merged' AND agent_mesh_merged_annulled(work_item_id, at)) AS annulled"
                "  FROM work_item_milestones WHERE work_item_id = ANY(%s::bigint[])"
                " ORDER BY at, id", (page,))
        return sorted(rows, key=lambda row: (float(row.get("at_ts") or 0),
                                             int(row["id"])))

    def packages(self) -> list[dict]:
        return self.db.query(
            "SELECT id, kind, title, parent, responsible, team, status, canon_ref,"
            # L96 : dates du canon et dates posées dans ameesh (jours ISO)
            "       to_char(start_on, 'YYYY-MM-DD') AS start_on,"
            "       to_char(end_on, 'YYYY-MM-DD') AS end_on,"
            "       to_char(delivery_on, 'YYYY-MM-DD') AS delivery_on,"
            "       to_char(planned_start, 'YYYY-MM-DD') AS planned_start,"
            "       to_char(planned_end, 'YYYY-MM-DD') AS planned_end,"
            "       to_char(planned_delivery, 'YYYY-MM-DD') AS planned_delivery,"
            "       planned_source, planned_by"
            "  FROM work_packages WHERE present ORDER BY id")

    def package_items(self) -> list[dict]:
        return self.db.query(
            "SELECT id, package_id, state, close_reason, app, workstream, external_executor,"
            "       extract(epoch from updated_at)::float8 AS updated_ts"
            "  FROM work_items WHERE package_id IS NOT NULL ORDER BY id")

    def lot_messages(self, item_ids) -> list[dict]:
        # `agent_mailbox.work_item_id` est un texte : la page garde des
        # marqueurs (1 000 au plus), l'index texte de 0413 reste utilisable.
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(
                "SELECT work_item_id::bigint AS work_item_id,"
                "       extract(epoch from max(created_at))::float8 AS last_ts"
                "  FROM agent_mailbox WHERE work_item_id IN (%s)"
                " GROUP BY work_item_id" % _marks(page),
                tuple(str(i) for i in page))
        return sorted(rows, key=lambda row: int(row["work_item_id"]))

    def lot_actions(self, item_ids) -> list[dict]:
        rows: list[dict] = []
        for page in _id_pages(item_ids):
            rows += self.db.query(
                "SELECT %s FROM actions WHERE work_item = ANY(%%s::bigint[])"
                " ORDER BY created_at, action_id" % _ACTION_COLUMNS, (page,))
        return sorted(rows, key=lambda row: (float(row.get("created_ts") or 0),
                                             str(row["action_id"])))

    def actions(self, *, since_ts, project, limit) -> list[dict]:
        open_marks = _marks(_OPEN_ACTION_STATES)
        scope = "(updated_at >= to_timestamp(%%s) OR state IN (%s))" % open_marks
        params: list = [float(since_ts), *_OPEN_ACTION_STATES]
        if project:
            scope += " AND project = %s"
            params.append(project)
        params += [*_OPEN_ACTION_STATES, int(limit)]
        return self.db.query(
            "SELECT %s, count(*) OVER ()::bigint AS total FROM actions WHERE %s"
            " ORDER BY (state NOT IN (%s)), updated_at DESC, action_id DESC LIMIT %%s"
            % (_ACTION_COLUMNS, scope, open_marks), tuple(params))

    def agents(self, project) -> list[dict]:
        sql = f"""
            SELECT r.name, r.workstream, r.workstream AS chantier,
                   r.team, r.harness, r.host, r.model, r.provider,
                   r.credential_mode, r.status, r.status_text, r.current_prompt,
                   r.operator_paused, r.operator_pause_reason, r.operator_pause_by,
                   r.operator_pause_for,
                   extract(epoch from r.operator_pause_at)::float8 AS operator_pause_ts,
                   extract(epoch from r.operator_pause_until)::float8 AS operator_pause_until_ts,
                   (r.pending_prompt IS NOT NULL) AS has_pending_prompt,
                   r.turns, r.lease_owner, r.mode, r.stop_reason, r.responsible,
                   -- #8051 : le canon propriétaire, lu par l'autorité de hold
                   -- (`sous_utilisation.card_role`) sans une seconde requête
                   -- complète du registre par auteur.
                   r.canon,
                   (r.lease_owner IS NOT NULL AND r.lease_expires_at > now()) AS lease_live,
                   -- #11744 : preuve de vie de l'exécuteur sur l'hôte de l'agent
                   extract(epoch from r.runner_seen_at)::float8 AS runner_seen_ts,
                   r.runner_seen_host, r.runner_seen_owner,
                   extract(epoch from r.last_turn_at)::float8 AS last_turn_ts,
                   extract(epoch from r.last_seen)::float8    AS last_seen_ts,
                   extract(epoch from r.updated_at)::float8   AS updated_ts,
                   extract(epoch from p.created_at)::float8   AS turn_started_ts,
                   p.turn  AS turn_label,
                   p.model AS turn_model,
                   -- #6424 : une boîte `externe` (session humaine hors
                   -- exécuteur) n'a pas de non-lus à décompter ; le prédicat
                   -- porte sur `r` déjà joint, la sous-requête ne parcourt
                   -- donc pas ses 7 380 messages à chaque lecture.
                   (SELECT count(*) FROM agent_mailbox m
                     WHERE m.recipient = r.name AND m.delivered_at IS NULL
                       AND coalesce(r.mode, 'execute') <> 'externe')::bigint AS unread,
                   -- §4 (owner 14/10/2026) : l'en-cours de l'agent, tous
                   -- projets confondus (le plafond est global)
                   (SELECT count(*) FROM work_items w
                     WHERE w.assignee = r.name AND w.state = '{lifecycle.IN_PROGRESS}')::int AS builds
              FROM agent_registry r
              LEFT JOIN spend_pending p ON p.agent = r.name
        """
        params: tuple = ()
        if project:
            # L243 : l'agent appartient à tous ses projets — `projects` déclaré
            # (0388), sinon son équipe, sinon son `workstream`
            sql += (" WHERE %s = any(coalesce(r.projects,"
                    " case when coalesce(btrim(r.team), '') <> '' then array[btrim(r.team)]"
                    "      when coalesce(btrim(r.workstream), '') <> ''"
                    "           then array[btrim(r.workstream)]"
                    "      else array[]::text[] end))")
            params = (project,)
        sql += " ORDER BY r.name"
        return self.db.query(sql, params)

    def costs(self, *, since_ts, agents) -> list[dict]:
        # L95 (0043) : les lignes écartées par `cost correct` ne comptent pas
        clauses = ["recorded_at >= least(to_timestamp(%s), now() - interval '24 hours')",
                   "void_reason IS NULL"]
        params: list = [float(since_ts)]
        if agents is not None:
            names = list(agents)
            if not names:
                return []
            clauses.append("agent IN (%s)" % _marks(names))
            params += names
        win = "recorded_at >= to_timestamp(%s)"
        return self.db.query(
            """
            SELECT agent, harness, coalesce(model, '') AS model,
                   coalesce(sum(usd) FILTER (WHERE %s), 0)::float8 AS usd_window,
                   coalesce(sum(usd) FILTER (WHERE recorded_at >= now() - interval '1 hour'),
                            0)::float8 AS usd_1h,
                   coalesce(sum(usd) FILTER (WHERE recorded_at >= now() - interval '24 hours'),
                            0)::float8 AS usd_24h,
                   count(*) FILTER (WHERE %s)::bigint AS turns,
                   count(*) FILTER (WHERE %s AND usd = 0 AND input_tokens = 0
                                     AND cached_input_tokens = 0
                                     AND output_tokens = 0)::bigint AS failed_turns,
                   coalesce(sum(input_tokens) FILTER (WHERE %s), 0)::bigint AS input_tokens,
                   coalesce(sum(cached_input_tokens) FILTER (WHERE %s), 0)::bigint
                       AS cached_input_tokens,
                   coalesce(sum(output_tokens) FILTER (WHERE %s), 0)::bigint AS output_tokens,
                   extract(epoch from max(recorded_at))::float8 AS last_ts
              FROM turn_costs
             WHERE %s
             GROUP BY agent, harness, coalesce(model, '')
             ORDER BY agent, harness, 3
            """ % (win, win, win, win, win, win, " AND ".join(clauses)),
            tuple([float(since_ts)] * 6 + params))

    def ci_suite(self, *, since_ts, limit) -> list[dict]:
        # #1476 : le SQL de `ci_runs` vit avec le module `dev` (#7650) ;
        # la vue d'avancement ne fait que déléguer au port du stockage.
        from ... import storage
        return storage.of(self.db).ci.suite(since_ts=since_ts, limit=limit)

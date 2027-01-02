# SPDX-License-Identifier: AGPL-3.0-only
"""Classes abstraites du stockage : ce qu'un pilote doit fournir.

Un pilote (`storage.postgres` en v1) implémente chaque domaine ; `Storage`
les regroupe pour une connexion (ou une transaction ouverte). Les garanties
de chaque opération (atomicité, verrous, recontrôle des échéances, fencing
par `lease_epoch`) sont documentées ici et dans le pilote : un autre pilote
doit les tenir à l'identique.

Hors de l'interface : le schéma et la connexion, propres au pilote
------------------------------------------------------------------

Ni les migrations ni le contrôle du schéma ne sont des opérations de
l'interface (spec §10 : « les migrations restent des fichiers SQL versionnés
propres au pilote »). Les points d'entrée (CLI, exécuteur, ameesh-approve,
tests) les appellent sur la connexion, avant `storage.of(db)` :

* `ameesh.migrations` — pilote Postgres : fichiers `migrations/NNNN_nom.sql`
  immuables (empreinte SHA-256 dans `schema_migrations`), chacun appliqué en
  UNE transaction sous verrou consultatif (`pg_advisory_xact_lock`), délai
  de requête levé le temps de la transaction, schéma nommé créé au besoin.
  Ces fichiers définissent tout le schéma dans le dialecte du pilote :
  tables et index, vues (`agent_mesh_overview`, `mesh_approvals_status`),
  triggers (réveil `agent_mail` / `agent_lease` / `work_item`, journal et
  gardes de `actions`) et fonctions PL/pgSQL (`ameesh_action_*`,
  `ameesh_receipt_*`, `ameesh_standing_*`, `ameesh_placement_profile`). Un
  autre pilote a SA suite de migrations, sur le même principe (versions
  immuables, application atomique et exclusive).
* `ameesh.db.require_schema` (schéma migré, sinon `SchemaMissing` qui dit
  de lancer `agent-mesh migrate`), avec `ameesh.db.connect` (psycopg | psql,
  `search_path`, `statement_timeout`), `transaction()` et les erreurs
  `DbError` / `Unavailable` / `SchemaMissing` que les modules métier
  attrapent : c'est la connexion du pilote.

Ce qu'un pilote SQLite devra fournir (profil local, décision 0016)
------------------------------------------------------------------

Non implémenté ; liste de contrôle pour qui l'écrira.

1. `SqliteStorage(Storage)`, `driver = "sqlite"`, choisi par `storage.of(db)`
   selon la connexion. La connexion offre `query` / `execute` / `script` /
   `transaction()` (rappelable dans une transaction déjà ouverte, comme les
   deux pilotes Postgres) et lève les erreurs de `ameesh.db` (`DbError`,
   `Unavailable`, `SchemaMissing`).

2. Tous les domaines de `Storage`, chaque opération avec la MÊME signature,
   les mêmes clés dans les lignes rendues (instants en secondes epoch
   flottantes `*_ts`, JSON rendu en dict / list, comptes en int) et les
   mêmes refus (None, faux, liste vide : jamais une exception pour un refus
   métier) :

   agents          upsert get overview claimable mark_event_wake set_session
                   set_session_account cwd_used set_status set_mode wake_check set_pending_prompt
                   clear_model count
   leases          claim attach_claim state renew release turn_in_progress
                   reap clear_session take_pending_prompt begin_turn
                   restore_prompt end_turn adopt_session_origin
   pending_spend   put set_model set_resident_usage get clear
                   (Postgres optional: put_get clear_if)
   turn_costs      last_reading insert spent ledger correct last_before first_after
                   work_item_of_turn work_item_lines last_profile
   mailbox         send unread unread_active unread_priority unread_probe unread_urgent get
                   mark_delivered reserve deliver release unread_counts history
                   pending_recipients pending_recipients_sorted unread_total
                   dead_letters forward
   host_lifecycle  get listing claims_open return_probe drain undrain
                   begin_transition finish_transition wait_transition
                   open_claims close_claims note_return_request reopen_return
                   transition_journal claim_release_scan
   wakeups         subscribe notify
   keys            info register revoke registered
   approvals       create get recent candidates consume
   nonces          state consume
   work            add get items move note assign events milestones add_milestone
                   delays timeline link_package by_package close_merged close
                   refresh_package_parents delegate current_delegation
                   mark_delegate_turn due_delegations resolve_delegation
                   overdue_delegations returned_delegations follow_up_watch backlog_add
                   backlog_basket_add backlog auto_takes_since unassigned_lots issue_feed set_issue_ref set_estimate
                   estimates mark_started estimate_history measures
                   (Postgres optional: issue_refs)
   packages       all get upsert retire lock_sync
   actions         get recent attempts events log_event last_event_note
                   decision_queues covering_grants launched propose bind
                   launch settle replace cancel
   action_source   columns rows
   canon           record_state state record_auth_state host_rows
                   confirm_fresh
                   write_declared clear_responsible set_placement
                   lineage_rows revive clear_pending_stop move_host
                   stop_removed
   ephemerals      creator create exists
   authenticators  lock_registry registry_lock_held under_registry_lock
                   canon_refs last_sync journal_head append_sync rebase_default
                   registered for_approver active_holders update_meta revoke insert
   threads         index indexed
   grants          register reserve release live_reservations candidates
                   revoke get
   placements      recorded
   progress        lots lot_events lot_transitions lot_event_last lot_hold_events
                   lot_delivery_notes packet_exits
                   lot_milestones lot_actions actions agents costs packages
                   package_items lot_messages
   projects        board
   decisions       create get pending history pending_for_lot for_work_item close register_chat
   roadmap         plan_item item_plans plan_package items commitments
                   add_commitment record_proposal set_commitment
   operations      set_settings set_session_work_item listing request_restart
                   apply_restart adopt resume message_lots assigned_open_lots
                   open_lots_activity state_lots_activity turns record_gauges
                   gauge_history latest_gauges gauge_latest gauge_latest_window
                   assigners
                   record_balance balances
   session_bindings active bind set_pid revoke listing with_pids
   lot_sessions    switch listing actionable note_wake purge
   budgets         limits put events
   api_requests    reserve complete release
   alert_acknowledgements live acknowledge invalidate clock
   watches         put delete list deliver
   events          record after readable waiting bounds count_before prune
   turn_resources  open_turn close_turn mark_orphan settle get open_by_agent orphans
                   stale_running churn
   turn_observation read
   housekeeping    log recent summary last_measure register_worktree worktrees
                   set_worktree_status set_worktree_attribution

3. Atomicité et verrous. Postgres tient les garanties par des écritures
   conditionnelles en une instruction (`UPDATE … WHERE`, `INSERT … ON
   CONFLICT`, `INSERT … SELECT`), des verrous de ligne (`FOR UPDATE`,
   `FOR SHARE`), un verrou consultatif transactionnel (registre des
   authentificateurs) et des fonctions PL/pgSQL qui sont chacune UNE
   transaction (`actions.launch` / `settle` / `replace`, `nonces.consume`,
   `grants.register` / `reserve` / `release`). SQLite n'a qu'un écrivain :
   une opération documentée « UNE transaction », ou qui lit puis écrit sous
   condition, s'exécute en `BEGIN IMMEDIATE` (verrou d'écriture pris AVANT
   la première lecture) et garde le motif verrou → recontrôle des échéances
   à l'heure réelle → écriture ; le fencing par `lease_epoch` et le
   « un seul gagnant » des réclamations, consommations et réservations
   restent dans la condition de l'écriture. `lock_registry` /
   `registry_lock_held` : vrais seulement dans la transaction qui a pris le
   verrou ; le jeton `RegistryLock` ne se forge toujours pas hors d'un
   pilote. Le code PL/pgSQL devient du code du pilote, dans la transaction,
   même ordre de contrôles, mêmes issues ; une échéance dépassée lève une
   `DbError` dont le texte commence par
   `ameesh_echeance [expired|iat_future] : ` (lu par `ameesh.receipts`).
   `busy_timeout` tient le rôle de `statement_timeout`.

4. Heure. Postgres distingue `now()` (début de la transaction) et
   `clock_timestamp()` (heure réelle, celle des recontrôles après verrou) ;
   SQLite lit son horloge au moment de chaque contrôle, après le verrou.

5. Réveil. Sans LISTEN/NOTIFY, `wakeups.subscribe` rend un abonnement LOCAL
   au même contrat (`wait(timeout)` : signal, None au délai, `down` ;
   `close()` depuis un autre fil), signalé par le pilote APRÈS le commit des
   écritures qui, en Postgres, déclenchent `agent_mail` (dépôt d'un
   message), `agent_lease` (bail, epoch ou statut d'un agent) et
   `work_item` (lots) ; `notify` émet sur ce même abonnement. Il peut aussi
   rendre None : l'exécuteur se replie alors sur le sondage (`poll`),
   chemin déjà en place.

6. Schéma. Sa propre suite de migrations (voir ci-dessus) : tables, index,
   vues, journal et gardes de `actions` (triggers SQLite), profil de
   placement (`ameesh_placement_profile` en fonction enregistrée sur la
   connexion ou calculé par le pilote) ; son `require_schema` ;
   `PRAGMA table_info` à la place de `pg_attribute` (`action_source`).

7. Tests. La suite doit passer sur les deux pilotes (0016). Ses montages
   appellent encore `db.query` / `db.execute` en SQL Postgres (schéma
   jetable par classe, TRUNCATE) : à rendre propres au pilote.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

from .attach_grants import AttachGrants
from .conversations import Conversations
from .conversation_moves import ConversationMoves
from .human_effort import HumanEffort
from .external_executors import SYSTEM_PREFIX, ExternalExecutors
from .provenance import Provenance
from .work_dependencies import WorkDependencies
from .work_footprints import WorkFootprints
from .migration_reservations import MigrationReservations

import abc
import re
from datetime import datetime
from typing import Any, Callable, Protocol, Sequence, TypedDict

#: #1654 : observation NON fournie au CAS `set_issue_ref` — le contrôle de la
#: réservation (`migration_repo`) n'est alors pas appliqué, les appelants qui
#: ne lisent pas la réservation gardent le CAS d'origine.
UNCHECKED = object()

#: Acteur d'un geste dont l'auteur n'est pas connu : `work.UNKNOWN_ACTOR`
#: l'écrit au journal quand aucune identité n'est liée à la session. #9968 :
#: un auteur vide ou « inconnu » ne prouve pas que la ligne n'est pas celle du
#: titulaire ; le doute ne permet jamais de conclure au repos.
UNKNOWN_ACTOR = "inconnu"
#: §4 (owner 14/10/2026) : début de la note de journal d'un lot RENDU à la file
#: d'équipe (`work.return_to_queue`, balayage `ameesh work wip`, restitution
#: d'un agent arrêté ou d'un hôte fermé par `work.release_lots`). Un lot
#: `build` sans assigné n'est prenable QUE s'il a été rendu ainsi : un lot en
#: cours (prérequis, travail confié par courrier) garde son état sans passer à
#: la file (le pilote lit ce marqueur dans le journal, `requeued_sql`).
RETURNED_NOTE = "returned to the queue"


def returned_from(note: str, holder: str) -> str:
    """#11222 : la note d'un rendu à la file nomme le détenteur rendu,
    `(before: X)` comme une attribution, juste après « … by Y », avant la
    raison (texte libre)."""
    note, holder = str(note or ""), str(holder or "").strip()
    if not holder or "(before: " in note:
        return note
    mark = " (before: %s)" % holder
    # un nom peut porter `:` (`human:<id>`) ; « by ameesh: raison » le termine
    head = re.match(re.escape(RETURNED_NOTE)
                    + r"(?: by [^\s(),;]+?(?=:?(?:\s|$)))?", note)
    cut = head.end() if head else len(note)
    return note[:cut] + mark + note[cut:]


#: Débuts des notes par lesquelles un lot est CONFIÉ : attribution et création
#: (`work.assign`, `work.add`), délégation à échéance (`work.delegate`), prises
#: automatiques (`backlog.LOT_TAKE_NOTE`, `backlog.AUTO_TAKE_NOTE`), reprise
#: sur pause budget (`handoff.HANDOFF_NOTE`). La DERNIÈRE de ces notes porte
#: l'exception pilote à la limite d'en-cours (`work.WIP_EXCEPTION_MARK`) : une
#: note postérieure sans le marqueur l'efface, et un retour §4 doit être
#: POSTÉRIEUR à la dernière attribution pour rendre le lot prenable.
#: Les textes sont définis ici, seuls : `wip_exceptions`, `requeued_sql`,
#: `handoff.last_assigner` et les prises y lisent les mêmes constantes.
DELEGATED_NOTE = "delegated to "
LOT_TAKE_NOTE = "lot de l'équipe pris de lui-même"
AUTO_TAKE_NOTE = "prise automatique"
HANDOFF_NOTE = "pause budget (reprise) : lot repris"
ASSIGN_NOTE_PREFIXES = ("assigned to ", "assigné à ", "created and assigned to ",
                        DELEGATED_NOTE, LOT_TAKE_NOTE, AUTO_TAKE_NOTE, HANDOFF_NOTE)
#: #2584 : début de la note de journal d'une ligne de panier (`backlog_basket_add`)
#: — le compte des lignes d'un panier se lit sur ce préfixe
BASKET_LINE_NOTE = "basket line"
#: #3447 : début de la note qui déclare (ou efface) l'exécutant externe d'un
#: lot. `debit` lit la date de la déclaration sur ce préfixe ; le texte est
#: défini ici, seul.
EXTERNAL_EXECUTOR_NOTE = "external executor:"
EXTERNAL_EXECUTOR_CLEARED_NOTE = "external executor cleared"
#: #3560 : la cause d'éjection de la file quand le projet exige une CI sur le
#: commit gelé (`ci_required`) et qu'aucun run ne s'y lit (`merge_queue._required_ci`).
#: Sur une ligne d'inscription au paquet, ce n'est pas un échec du lot : le §11 bis
#: ne lance aucune CI de lot, la CI complète du paquet en tient lieu. Le texte est
#: défini ici, seul : la file l'écrit, `queue_add` et le train le relisent.
CI_REQUIRED_EJECTION = "requires CI on the frozen commit (ci_required)"


def ci_required_ejection(row) -> bool:
    """#3560 : une ligne de file `ejected` pour la seule absence de CI de lot."""
    return bool(row) and row.get("state") == "ejected" \
        and CI_REQUIRED_EJECTION in str(row.get("reason") or "")


class Domain(abc.ABC):
    """Opérations d'un domaine, liées à une connexion ou une transaction."""

    __slots__ = ("db",)

    def __init__(self, db: Any):
        self.db = db


# --------------------------------------------------------------------------
# registre des agents (`agent_registry`) : lignes et baux
# --------------------------------------------------------------------------

#: profondeur maximale d'une lignée suivie (comme `postgres.registry.LINEAGE_MAX`)
LINEAGE_MAX = 32


def _lineage_groups(rows: Sequence[dict], roots: Sequence[str] = ()) -> list[dict]:
    """Groupes de lignée calculés en Python depuis des lignes de registre.

    Repli des opérations `Agents.lineages`/`lineage` pour un pilote qui ne
    sait pas faire la récursion en SQL. `rows` portent au moins `name`,
    `ephemeral`, `created_by`, `status` et `ephemeral_expires_ts`. Une racine
    est un agent non éphémère ; un plafond posé sur un éphémère reste son
    plafond propre et ne crée donc pas de groupe (`roots` l'ignore)."""
    by_name = {r.get("name"): r for r in rows if r.get("name")}
    children: dict = {}
    for row in rows:
        parent = row.get("created_by")
        if row.get("ephemeral") and parent:
            children.setdefault(parent, []).append(row)
    wanted = {str(r) for r in roots if str(r)}
    seeds = wanted | {row.get("name") for row in rows
                      if row.get("ephemeral") and row.get("created_by")}
    groups = []
    for root in sorted(seeds):
        row = by_name.get(root)
        if row is None or row.get("ephemeral"):
            if root in wanted:
                groups.append({"root": root, "members": [], "broken": True,
                               "error": "unknown or ephemeral root %s" % root})
            continue
        if root not in wanted and root not in children:
            continue
        members = []
        seen = set()
        stack = [(root, 0)]
        while stack:
            name, depth = stack.pop()
            if name in seen or depth > LINEAGE_MAX:
                continue
            seen.add(name)
            member = by_name.get(name)
            if member is None:
                continue
            members.append({
                "agent": name,
                "ephemeral": bool(member.get("ephemeral")),
                "status": member.get("status"),
                "expires_ts": member.get("ephemeral_expires_ts"),
                "depth": depth,
            })
            for child in children.get(name, ()):
                stack.append((child.get("name"), depth + 1))
        members.sort(key=lambda m: (m["depth"], m["agent"]))
        groups.append({"root": root, "members": members, "broken": False})
    return groups


class Agents(Domain):
    """Lignes du registre hors bail : inscription, lecture, statut."""

    def review_hold(self, name: str, *, reason: str, actor: str,
                    clear: bool = False) -> dict | None:
        """#5087: native operator hold on new reviews, journaled atomically."""
        raise NotImplementedError("native operator operation")

    @abc.abstractmethod
    def upsert(self, name: str, *, chantier: str | None, harness: str | None,
               host: str | None, cwd: str | None, session_id: str | None,
               status: str | None, status_text: str | None, model: str | None,
               budget_usd: float | None, mode: str | None = None) -> dict:
        """Crée l'agent ou met à jour les champs fournis ; rend la ligne.

        `mode` (L37, 0030) n'est écrit qu'à la création (défaut `execute`)."""

    @abc.abstractmethod
    def human_known(self, human: str) -> bool:
        """L46 : `human:<id>` est-il déjà résolu en base (responsable d'un
        agent ou d'un paquet du canon) ?"""

    @abc.abstractmethod
    def upsert_unleased(self, name: str, *, chantier: str | None, harness: str | None,
                        host: str | None, cwd: str | None,
                        session_id: str | None) -> dict:
        """L46 : inscription par un hook SANS bail, en une instruction.

        Ligne neuve : agent `externe`. Ligne d'un agent `execute` : seul
        `last_seen` avance. Ligne `externe` : hôte/harnais/chantier suivis ;
        session et dossier écrits seulement s'il n'y en avait pas."""

    @abc.abstractmethod
    def get(self, name: str) -> dict | None:
        """Agent by primary or alias; alias resolutions are durably audited.

        #3729 : la ligne porte aussi `last_mail_ts` et `last_mail_host`, le
        dernier message déposé et l'hôte qui l'a déposé — le signe de vie que
        `ameesh show` affiche comme `ameesh list` depuis #3337."""

    def get_exact(self, name: str) -> dict | None:
        """#8168 : lecture d'un nom DÉJÀ confirmé primaire, sans résolveur.

        Le pilote Postgres la sert sans `ameesh_resolve_agent_name` (cache de
        passe de `agent_names`) ; les autres, dont l'exécuteur médié dont le
        contrat ne connaît que `name`, retombent sur `get`, qui résout."""
        return self.get(name)

    @abc.abstractmethod
    def resolve_name(self, name: str, *, operation: str = "lookup") -> str:
        """Resolve a spelling and audit aliases; unknown names stay unchanged."""

    def resolve_names(self, names, *, operation: str = "lookup") -> dict[str, str]:
        """#8051 : résoudre plusieurs orthographes, `{reçu: primaire}`.

        Le pilote Postgres le fait en UNE requête (même fonction, même audit
        des alias) : l'autorité d'un hold jugeait 15 auteurs avec 15 requêtes
        de résolution par appel de `human_waits`. Le repli par nom garde le
        contrat pour les autres pilotes."""
        wanted = sorted({str(name) for name in (names or ()) if str(name)})
        return {name: self.resolve_name(name, operation=operation)
                for name in wanted}

    @abc.abstractmethod
    def operator_pause(self, name: str, *, paused: bool, reason: str,
                       actor: str, principal: str,
                       expect_reason: str | None = None,
                       not_after: float | None = None,
                       until: float | None = None,
                       indefinite: bool = False) -> dict | None:
        """Native human hold: row lock, state and audit in one atomic statement.

        No status/prompt/lease changes; repeated state has no new event.
        External agents are returned unchanged. Not exposed to executors.

        `expect_reason` (#2152) : ne lève que la pause dont la raison est
        exactement celle-là. La comparaison et la levée restent dans la même
        instruction, sous le verrou de ligne : une pause étrangère posée entre
        la lecture et la reprise n'est jamais levée. Refusé pour POSER une
        pause (`paused=True`).

        `not_after` (#2184/R3) : échéance absolue (epoch) pour une POSE ; la
        base la compare à son horloge sous le verrou de ligne et refuse la
        pose au-delà (`changed=false`, `refusal='not_after'`). Une pose
        distante retardée ne peut donc pas committer après le nettoyage.

        `until` (#3961) : échéance (epoch) de la pause posée, levée ensuite
        par `operator_pause_expire` ; une échéance déjà passée est refusée
        (`refusal='until_past'`). `indefinite` : pose sans échéance, choix
        explicite (sans lui, une pose exige `until`).
        """

    @abc.abstractmethod
    def operator_pause_expire(self, name: str | None = None) -> list[dict]:
        """#3961 : lève les pauses opérateur échues (toutes, ou celle de
        `name`), une fois chacune, avec un événement d'audit au nom de
        l'humain qui les avait posées ; rend les pauses levées."""

    @abc.abstractmethod
    def operator_pause_expire_due(self) -> list[dict]:
        """#9643 : lève les pauses échues sans payer le balayage quand aucune
        ne l'est.

        Le mesh compte beaucoup d'exécuteurs sans travail : chacun appelait
        `operator_pause_expire(None)` à chaque passe (37,8 M appels, diagnostic
        #5764). Une sonde sur l'index partiel
        `agent_registry_operator_pause_until_idx` sort avant l'appel quand rien
        n'est échu ; quand une échéance est due, un verrou consultatif de mesh
        n'en laisse qu'un exécuteur lever à la fois (les autres n'attendent
        pas). Rend les pauses levées, comme `operator_pause_expire(None)`."""

    @abc.abstractmethod
    def retire(self, name: str, *, actor: str, reason: str) -> dict | None:
        """#3460 : retire l'agent sous le verrou de sa ligne ; None s'il est inconnu.

        Rend `{name, changed, blockers}`. Un bail vivant, un lot assigné non
        clos, une veille `ameesh watch` vers l'agent ou un lot ouvert dont il
        est l'exécutant externe déclaré sont des `blockers`
        (`{kind: lease|lot|external_executor|watch, …}`) : rien n'est écrit tant qu'il en reste.
        Seules `retired_at`, `retired_by` et `retired_reason` changent ; ni
        statut, ni mode, ni bail. Déjà retiré : `changed` faux. Not exposed to
        executors."""

    @abc.abstractmethod
    def restore(self, name: str, *, actor: str) -> dict | None:
        """#3460 : l'inverse de `retire` ; None si l'agent est inconnu.

        Efface les trois colonnes du retrait et rend `{name, changed}` ; un
        agent qui n'était pas retiré rend `changed` faux. Not exposed to
        executors."""

    @abc.abstractmethod
    def same_identity(self, first: str, second: str) -> bool:
        """#4299 : vrai si les deux graphies désignent la même fiche du
        registre (nom ou alias). Lecture seule : rien n'est audité."""

    @abc.abstractmethod
    def harnesses(self) -> dict[str, str]:
        """L71 : `{agent: harnais}` pour tout le registre (comptabilité, jauges)."""

    @abc.abstractmethod
    def overview(self) -> list[dict]:
        """Vue d'observabilité (`mesh list --json`), colonnes du canon comprises."""

    def lineages(self, roots: Sequence[str] = ()) -> list[dict]:
        """#8347 : les lignées d'éphémères, une par agent **racine**.

        Une lignée est la racine (agent non éphémère) et tous les agents dont
        la chaîne `created_by` y remonte, échus et arrêtés compris ; les noms
        de `roots` sont rendus même sans descendant (une racine à plafond
        reste visible). Rend `[{root, members, broken}]`, `members` étant
        `[{agent, ephemeral, status, expires_ts, depth}]` trié par profondeur
        puis nom ; `broken` est faux ici (le repli ne fabrique pas de lignée
        partielle).

        Le repli lit `overview()` et calcule les groupes en Python : correct
        pour tout pilote, plus lourd qu'une récursion SQL (le pilote Postgres
        la fait en une requête). Lecture seule, aucune décision."""
        return _lineage_groups(self.overview(), roots)

    def lineage(self, name: str) -> dict:
        """#8347 : la lignée de `name` — `{root, members, broken, error}`.

        `root` est l'ancêtre non éphémère, `members` la même forme que
        `lineages()` (racine incluse). Une chaîne rompue (créateur absent,
        cycle, profondeur au-delà de `LINEAGE_MAX`) rend `broken: true`,
        `root: null` et un `error` lisible : l'appelant décide de refuser,
        jamais de replier sur un maillon trouvé. Le repli marche la chaîne
        avec `get()` puis groupe depuis `overview()`."""
        rows = self.overview()
        by_name = {r.get("name"): r for r in rows if r.get("name")}
        seen: list[str] = []
        current: str | None = name
        while current:
            if current in seen:
                return {"root": None, "members": [], "broken": True,
                        "error": "cycle in created_by lineage at %s" % current}
            if len(seen) >= LINEAGE_MAX:
                return {"root": None, "members": [], "broken": True,
                        "error": "lineage of more than %d creators" % LINEAGE_MAX}
            seen.append(current)
            row = by_name.get(current)
            if row is None:
                if len(seen) == 1:
                    # Nom absent du registre : sa propre racine, sans
                    # descendant (coût d'un agent retiré, banc).
                    return {"root": name, "members": [{
                        "agent": name, "ephemeral": False, "status": None,
                        "expires_ts": None, "depth": 0}],
                        "broken": False, "known": False}
                return {"root": None, "members": [], "broken": True,
                        "error": "creator %s is unknown to the registry" % current}
            if not row.get("ephemeral"):
                groups = _lineage_groups(rows, (current,))
                # `_lineage_groups` rend aussi les autres racines semées par
                # leurs enfants : prendre CELLE de la racine trouvée, jamais
                # la première venue.
                group = next((g for g in groups if g.get("root") == current), None) \
                    or {"root": current, "members": [], "broken": False}
                group["broken"] = False
                return group
            current = row.get("created_by") or None
            if current is None:
                return {"root": None, "members": [], "broken": True,
                        "error": "ephemeral %s has no created_by" % row.get("name")}
        return {"root": None, "members": [], "broken": True,
                "error": "empty lineage for %s" % name}

    @abc.abstractmethod
    def reachability(self) -> list[dict]:
        """#3631 : les seules colonnes qui disent si un relecteur désigné lira
        son courrier — `name`, `aliases`, `retired_ts`, `mode`, `status`,
        `status_text` (#4491, préfixe `auth_blocked`), `host`.

        La passe de redésignation lit ce fait à chaque synchronisation de
        canon sur chaque exécuteur : `overview()` y joignait le canon, les
        baux et des colonnes larges, et expirait sous la pression de la base
        commune (639 passes perdues en 24 h). Aucune décision de sélection
        n'est prise ici, seulement la preuve de joignabilité."""

    @abc.abstractmethod
    def critical_rows(self) -> list[dict]:
        """#5982 : `name` et `canon` seuls, pour le verdict critique d'un hôte.

        `host_lifecycle.critical_names` calcule ce verdict hors SQL (rôles des
        fiches du canon) et lisait `overview()` — la vue complète, 1 à 3 s
        sous charge — toutes les 60 s par exécuteur pour n'en garder que ces
        deux colonnes."""

    @abc.abstractmethod
    def served_agents(self, host: str) -> list[dict]:
        """#5982 : `name`, `harness`, `mode` des agents que `host` mène :
        `execute`, non arrêtés, dans l'ordre de `last_seen` décroissant.

        `Runner.served_rows` s'en sert au démarrage et à chaque relevé de
        versions ; `overview()` y joignait le courrier, le canon et les baux
        de tout le registre."""

    @abc.abstractmethod
    def routing_rows(self) -> list[dict]:
        """#5982 : les champs de routage du pilote au repos — `name`, `canon`,
        `mode`, `projects`, `team`, `chantier` (pas `workstream` : la vue
        complète ne le rendait pas, `agent_projects` retombait sur `chantier`).

        `_idle_pilot` ne lit que ces colonnes pour choisir le pilote d'un
        projet, et `overview()` y joignait la vue complète (courrier, baux,
        état du canon)."""

    @abc.abstractmethod
    def stopped_with(self, reasons: Sequence[str]) -> list[str]:
        """#3907 : les noms des agents `stopped` dont `stop_reason` est dans
        `reasons`, triés ; aucune raison, aucune lecture.

        Le balayage des agents arrêtés (#753) tourne à chaque passe de chaque
        exécuteur, et une passe suit chaque NOTIFY du mesh : `overview()` y
        coûtait 0,4 à 1,2 s et saturait la base commune (27/10, charge 44 sur
        4 vCPU). Le filtre ne lit que deux colonnes du registre."""

    @abc.abstractmethod
    def claimable(self, host: str, names: Sequence[str] | None, *,
                  require_responsible: bool) -> list[dict]:
        """Agents de l'hôte sans bail vivant, réclamables (mêmes règles que `claim`).

        L165 (EP3) : pour un agent `releve: election` rendu sur un hôte
        candidat, `host` est l'hôte qui réclame et `previous_host` l'hôte de la
        ligne (l'ancien détenteur, ou l'hôte de la dernière synchronisation) ;
        `session_id` est encore la session de cet ancien détenteur."""

    @abc.abstractmethod
    def runner_seen(self, host: str, owner: str, names: Sequence[str] | None) -> None:
        """Une écriture groupée, à l'heure de la base, pour les personas execute
        placées sur host, limitées par names si fourni. Aucun test de bail ou
        d'éligibilité. Ne modifie ni placement, ni statut, ni last_seen."""

    @abc.abstractmethod
    def note_unleased(self, name: str, host: str, error: str) -> bool:
        """Native runner's lease_not_taken diagnostic, only on its host and
        without a live lease, after taking the row lock. Keeps agent status.
        Cleared by a successful claim; refused to mediated executors."""

    @abc.abstractmethod
    def mark_event_wake(self, name: str) -> None:
        """Note l'instant du dernier réveil d'événements."""

    @abc.abstractmethod
    def set_session(self, name: str, session_id: str, account: str | None = None, *,
                    harness: str | None = None, cwd: str | None = None) -> None:
        """Enregistre la session du harnais et le compte sous lequel elle tourne
        (`session_account`, L39 ; None : compte inconnu ou aucun compte déclaré).
        #408 : `harness`/`cwd` donnés, ceux de son ouverture (`session_origin`
        = la session) ; sinon son origine est inconnue."""

    @abc.abstractmethod
    def set_session_account(self, name: str, account: str | None) -> bool:
        """Change le compte de la session courante (reprise portable sous un
        autre compte, L39) ; faux si l'agent est inconnu ou sans session."""

    @abc.abstractmethod
    def cwd_used(self, cwd: str, exclude: str) -> bool:
        """Ce dossier est-il celui d'un autre agent que `exclude` ?"""

    @abc.abstractmethod
    def set_status(self, name: str, status: str, status_text: str | None,
                   error: str | None, stop_reason: str | None = None) -> None:
        """Pose le statut (et l'erreur) de l'agent ; `stop_reason` (L37) n'est
        gardé que pour `stopped` / `dead`."""

    def set_status_text(self, name: str, text: str) -> bool:
        """#2789 : le texte libre de `agent-mail status`, en une instruction,
        SANS toucher au statut : `status`, `last_error` et `stop_reason`
        restent ceux de l'exécuteur (un tour en cours reste `running`). Écrit
        seulement sur un agent `idle`, `queued` ou `running` : le texte d'un
        agent `blocked`, `stopped` ou `dead` est un marqueur (retenue, arrêt)
        que sa levée relit à l'identique. Faux si rien n'est écrit.

        Pas une opération du contrat médié : un statut libre n'est pas admis
        depuis une session médiée (`MediatedBackend.set_status`)."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_mode(self, name: str, mode: str) -> bool:
        """Pose le mode (`execute` | `externe`, L37) ; faux si l'agent est inconnu."""

    @abc.abstractmethod
    def wake_check(self, name: str) -> dict | None:
        """Ce qui dit si l'agent est réveillable (L37) : `mode`, `status`,
        `responsible`, `alive` (éphémère non échu), `canon_claim_ok` (condition
        de réclamation du canon), `placement_admitted` (L46 : admission seule,
        sans l'état du canon), `canon_status`, `placement_diagnostic` ; None si
        inconnu."""

    @abc.abstractmethod
    def set_pending_prompt(self, name: str, prompt: str | None) -> None:
        """Pose la consigne en attente (statut `queued` si elle n'est pas nulle).

        Chaque mise en attente non nulle ouvre une nouvelle **occurrence**
        (`pending_prompt_id`) : deux demandes successives de texte identique
        restent deux demandes distinctes pour le journal A11 (#6487)."""

    @abc.abstractmethod
    def clear_model(self, name: str) -> None:
        """Efface le modèle de l'agent (retour au défaut du harnais, `ameesh set`)."""

    @abc.abstractmethod
    def count(self) -> int:
        """Nombre d'agents inscrits (`doctor`)."""


class Leases(Domain):
    """Baux : réclamation atomique, fencing par `lease_epoch`.

    Toute opération qui écrit sous un bail prend le verrou de la ligne
    D'ABORD, puis recontrôle l'échéance avec l'heure réelle de la base
    (`clock_timestamp()`) dans l'instruction qui écrit, hors du WHERE
    verrouillant : un verrou attendu au-delà de l'échéance refuse l'écriture.
    """

    @abc.abstractmethod
    def claim(self, name: str, owner: str, ttl_seconds: float, *,
              require_responsible: bool, host: str | None = None,
              election_brief: str | None = None) -> dict | None:
        """Prend le bail s'il est libre ou expiré ; rend la ligne, sinon None.

        `host` (L165, EP1) : l'hôte qui réclame, pour un agent
        `releve: election`. None : l'hôte de la ligne (comportement d'un agent
        épinglé). Le serveur médié force cet argument à l'hôte de l'exécuteur.

        `election_brief` (L165, EP3) : appliqué seulement sur une relève
        croisée d'un agent élu (la ligne était chez un autre hôte) — la même
        instruction oublie la session de l'ancien hôte, laisse son compte au
        choix de cet hôte et écrit le brief comme résumé de la session neuve.
        Ignoré sur le même hôte et pour un agent `hote`. Une relève croisée
        SANS brief est **refusée** (le CAS ne déplace pas la ligne), cas d'un
        exécuteur médié (contrat 1.9 : valeur forcée à null côté appareil)."""

    @abc.abstractmethod
    def attach_claim(self, name: str, owner: str, ttl_seconds: float, *,
                     require_responsible: bool) -> dict | None:
        """Prend le bail pour une session interactive (`ameesh attach`) ; la
        ligne rendue porte `harness` et `created_ts` (L719), l'identité de
        l'enregistrement revendiqué."""

    @abc.abstractmethod
    def state(self, name: str) -> dict | None:
        """Nom primaire résolu, détenteur, epoch, statut et vie du bail
        (`live`), ou None."""

    @abc.abstractmethod
    def fence(self, name: str, owner: str, epoch: int, *,
              peer: str | None = None) -> tuple[bool, str, dict | None]:
        """#7672 : le bail, verrouillé (`FOR UPDATE`) puis recontrôlé.

        #7778 : `peer`, le correspondant dont l'écriture prendra ensuite la
        ligne en partage (`FOR SHARE` du dépôt) ; quand son nom précède
        `name`, sa ligne est prise d'abord. Les deux lignes suivent ainsi
        l'ordre des noms : deux agents qui se répondent ne s'interbloquent
        pas.

        Même verdict que `registry.lease_agent`, mais la ligne du registre est
        tenue jusqu'au commit : un changement de détenteur, d'epoch ou une
        expiration ne peut pas glisser entre le contrôle et l'écriture de
        l'appelant. Rend (ok, raison, ligne) ; une ligne absente rend
        (False, raison, None)."""

    @abc.abstractmethod
    def renew(self, name: str, owner: str, epoch: int, ttl_seconds: float) -> float | None:
        """Prolonge le bail sans raccourcir son échéance ; rend la nouvelle
        échéance, None si on ne le détient plus."""

    def renew_many(self, owner: str,
                   leases: list[tuple[str, int, float]]) -> dict[str, float] | None:
        """#8166 : `renew` pour plusieurs baux (nom, époque, ttl) du même
        détenteur, en une requête ; rend {nom: nouvelle échéance} des seuls
        baux renouvelés. None : pas de renouvellement groupé ici (chaque
        worker garde le sien)."""
        return None

    def idle_signatures(self, names: list[str]) -> dict | None:
        """#8166 : la passe de repos de l'exécuteur, en une requête.

        Rend {"host": empreinte du cycle de vie des hôtes, "agents": {nom:
        {"sig": empreinte, "pending": travail en attente, "wake_ts":
        prochain réveil programmé ou None, "wake_pending": dette de réveil de
        lot (#8458)}}}. L'empreinte d'un agent change avec sa ligne du
        registre (hors horodatages de bail et de présence), son courrier actif
        non remis, ses réveils programmés et sa dette de réveil de lot. None :
        pas de passe groupée ici (chaque worker garde son pas)."""
        return None

    @abc.abstractmethod
    def release(self, name: str, owner: str, epoch: int) -> bool:
        """Rend le bail ; l'epoch avance."""

    @abc.abstractmethod
    def turn_in_progress(self, name: str) -> bool:
        """`status = 'running'` avec un bail vivant ?"""

    @abc.abstractmethod
    def reap(self, host: str | None) -> list[dict]:
        """Marque morts les agents dont le bail a expiré en plein tour, et
        retire le bail échu d'un agent déjà arrêté (#5722)."""

    @abc.abstractmethod
    def clear_session(self, name: str, owner: str, epoch: int) -> bool:
        """Oublie la session, fencé par un bail valide ; l'oubli est durable
        (`session_reset_at` posé dans la même écriture), pour qu'un fichier
        local non retiré ne ressuscite pas la session (#794)."""

    @abc.abstractmethod
    def adopt_session_origin(self, name: str, owner: str, epoch: int, session: str,
                             lot: str, *, harness: str | None, cwd: str | None) -> bool:
        """#1900 B1 : note l'origine d'une session sans origine, sous un bail
        VIVANT (owner, epoch, échéance recontrôlée après l'attente du verrou)
        et seulement si la ligne porte encore `session` et `lot` : une session
        remplacée entre-temps (rotation, remplaçant, autre lot) n'est jamais
        réécrite. N'écrit que l'origine, le dossier et le harnais — la session
        et son compte restent ceux de la ligne. Faux sinon."""

    @abc.abstractmethod
    def hold_note(self, name: str, owner: str, epoch: int, status_text: str) -> bool:
        """Dit pourquoi un tour attend (L31b), sans changer le statut : le
        texte de statut est posé sous un bail VIVANT détenu par `owner`/`epoch`,
        seulement si l'agent est `idle` ou `queued`. Faux sinon."""

    @abc.abstractmethod
    def release_hold(self, name: str, owner: str, epoch: int, status_text: str,
                     restore: str = "") -> bool:
        """Lève une attente ou une pause de pression (L31b) : seulement si le
        texte de statut est toujours `status_text` (personne ne l'a remplacé),
        sous un bail vivant. Une pause (`blocked`) repasse `queued` ou `idle`
        selon la consigne en attente ; le texte redevient `restore`."""

    @abc.abstractmethod
    def pause(self, name: str, owner: str, epoch: int, status_text: str) -> bool:
        """Met l'agent en pause (`blocked`) sous un bail VIVANT détenu par
        `owner`/`epoch` (L31, 0028), et refuse un tour en cours ou un agent
        arrêté. Verrou de ligne d'abord, conditions recontrôlées dans
        l'écriture. Faux si le bail n'est plus le nôtre ou l'état incompatible.
        """

    @abc.abstractmethod
    def set_marked_block(self, name: str, owner: str, epoch: int, status_text: str,
                         error: str, error_prefix: str) -> str:
        """Pose un blocage MARQUÉ (L35 : « dossier absent ») sous un bail vivant.

        Verrou de ligne d'abord, puis, dans l'écriture : bail détenu par
        `owner`/`epoch` et non échu (`clock_timestamp()`), agent ni arrêté ni
        déjà bloqué pour une AUTRE raison (budget, pression… : un blocage
        marqué `status_text` + `error_prefix` est le seul remplaçable). Rend `"done"`
        (posé), `"kept"` (bail vivant, statut concurrent préservé) ou
        `"lease"` (bail perdu, remplacé ou échu : rien n'est écrit)."""

    @abc.abstractmethod
    def clear_marked_block(self, name: str, owner: str, epoch: int, status_text: str,
                           error_prefix: str) -> str:
        """Lève le blocage marqué (`blocked` + `status_text` exact + `last_error`
        commençant par `error_prefix`) sous un bail vivant (L35) : `queued`
        s'il reste une consigne, sinon `idle`. Rend `"done"`, `"kept"` (bail
        vivant mais ce blocage n'est plus là : arrêt, autre blocage, déjà
        levé — rien n'est écrasé) ou `"lease"` (rien n'est écrit)."""

    @abc.abstractmethod
    def take_pending_prompt(self, name: str, owner: str, epoch: int) -> str | None:
        """Consomme la consigne en attente et passe l'agent en `running` ;
        refusé (None) sur un agent `stopped` (L35).

        L'occurrence de la demande consommée est transportée atomiquement de
        `pending_prompt_id` vers `current_prompt_id`, que le runner relit avec
        la consigne (#6487) ; la signature du contrat médié reste inchangée."""

    @abc.abstractmethod
    def begin_turn(self, name: str, owner: str, epoch: int, status_text: str) -> bool:
        """Passe l'agent en `running` sous un bail vivant ; refusé sur un agent
        `stopped` (L35)."""

    @abc.abstractmethod
    def begin_turn_diagnosed(self, name: str, owner: str, epoch: int, status_text: str) -> str:
        """Admit a turn or return its refusal reason from the locked row."""

    @abc.abstractmethod
    def restore_prompt(self, name: str, owner: str, epoch: int) -> bool:
        """Remet en attente la consigne d'un tour qui n'a pas abouti, avec son
        occurrence (`current_prompt_id`) ; la même demande garde ainsi la même
        identité pour le journal A11 (#6487)."""

    @abc.abstractmethod
    def end_turn(self, name: str, owner: str, epoch: int, *, status: str,
                 status_text: str | None, error: str | None,
                 cost_usd: float | None, turn_id: str | None = None) -> bool:
        """Clôt un tour seulement si le bail est encore détenu.

        ``turn_id`` est l'identité du tour local fermé : elle fend la clôture
        générique d'un tour sandbox (#4881). Absente, seul un tour sandbox
        vivant sur le même bail refuse.
        """


class Catalog(Domain):
    """Le catalogue des modèles (L14) : deux tables, quatre opérations.

    `reconcile` vit dans `ameesh.catalog` — c'est une décision, pas du SQL. Ici,
    seulement les opérations : ce qu'on voit, ce qui est actif, ce qu'on retire.
    """

    @abc.abstractmethod
    def upsert_models(self, models: Sequence[dict]) -> int:
        """Enregistre des modèles vus : `last_seen` avance, un retrait est effacé."""

    @abc.abstractmethod
    def upsert_harnesses(self, harnesses: Sequence[dict]) -> int:
        """Enregistre des couples modèle × harnais, même règle de réapparition."""

    @abc.abstractmethod
    def update_prices(self, models: Sequence[dict]) -> int:
        """Met à jour prix et fenêtre de contexte SEULEMENT.

        Ni la source, ni `retired_at` : un barème rafraîchi n'est pas une
        réapparition, et il ne doit pas voler la propriété d'une ligne à son
        fournisseur (revue B2).
        """

    @abc.abstractmethod
    def known(self, keys: Sequence[tuple[str, str]]) -> list[dict]:
        """L'état antérieur de ces (fournisseur, modèle), TOUTES sources et états.

        C'est ce que la comparaison de prix demande : un barème qui change le prix
        d'une ligne détenue par un fournisseur doit la comparer à ce qu'elle était,
        pas à ce que la source `prices` possédait (revue, cas croisé).
        """

    @abc.abstractmethod
    def active(self, source: str) -> list[dict]:
        """Les lignes actives d'une source : propriété, prix et contexte."""

    @abc.abstractmethod
    def retire(self, models: Sequence[dict]) -> int:
        """Marque des modèles comme retirés (jamais une suppression)."""

    @abc.abstractmethod
    def listing(self, *, harness: str | None = None) -> list[dict]:
        """Ce que la CLI `models list` montre : catalogue et harnais joints."""

    @abc.abstractmethod
    def show(self, needle: str) -> list[dict]:
        """Les lignes qui portent ce modèle, tous fournisseurs confondus."""


class Veille(Domain):
    """Le relevé précédent de la veille des versions (#4291, migration 0512).

    La présence au catalogue partagé n'en est pas un : `models discover` y
    écrit avant la veille. Ce domaine est la référence durable propre à la
    veille, par harnais et fournisseur.
    """

    @abc.abstractmethod
    def readings(self, harness: str, provider: str) -> list[str]:
        """Les modèles déjà vus par la veille pour ce harnais et fournisseur."""

    @abc.abstractmethod
    def record_readings(self, harness: str, provider: str,
                        model_ids: Sequence[str]) -> int:
        """Enregistre le relevé courant : une ligne par modèle, `last_seen` avance."""


class PendingSpend(Domain):
    """Marqueur comptable d'un tour (`spend_pending`) : une ligne par agent.

    Le marqueur porte son identité **exacte** (#2166) : `created_at`, texte
    UTC à la microseconde, et `spend_key`, la clé du grand livre
    (`turn_costs.spend_key`, L60) et de la réservation #1469. Une écriture
    conditionnelle s'y compare, jamais à un `extract(epoch)::float8` relu —
    une connexion à précision réduite (`extra_float_digits=0`) en perd les
    derniers chiffres. `spend_key` est NULL sur les marqueurs d'avant 0471 :
    leur réparation retrouve la clé déjà écrite par leur tour (ligne ou
    réservation) par l'identité du tour, jamais par un float8 recalculé ni
    par l'ordre des écritures ; plusieurs candidats incohérents suspendent
    (`ledger_ambiguous`).

    #2905 : la colonne `spend_key` n'est crue que si elle est l'identité
    exacte du marqueur. Après un retour arrière de version (§14), l'ancien
    `put` réécrit cette identité sans la clé : la colonne garde alors celle du
    tour précédent, que `get` traite comme NULL (repli par l'identité du tour)
    — l'écrire ferait perdre le coût du tour au conflit de
    `turn_costs.spend_key`.

    Extensions PostgreSQL optionnelles (#1469), détectées par `hasattr` :
    `put_get(name, start_index, turn, model)` écrit et rend le marqueur comme
    `get`, dans une transaction qui verrouille d'abord la ligne de l'agent au
    registre (`FOR UPDATE`), commune avec `WorkItems.unassign_unstarted`
    (`FOR SHARE`) : la pose du marqueur et la relecture de son absence ne se
    chevauchent pas (#11709) ; `clear_if(name, created_at, spend_key)`
    ne retire que ce marqueur. Absentes de l'interface distante : elle garde
    les opérations de base, avec le contrôle du bail côté serveur.

    #5561 : `report_ambiguous(name, marker)` réclame un incident durable
    unique ; `reconcile(name, spend_key=..., abandon=..., actor=..., reason=...)`
    lie une identité ambiguë ou abandonne un marqueur dont les coûts réels
    sont déjà durables. Ces extensions PostgreSQL sont locales : la CLI
    vérifie l'autorisation humaine, le stockage journalise et modifie dans
    la même transaction. Une résolution ne vaut que pour le marqueur exact.

    #5565 : sans `report_ambiguous` (exécuteur médié), le runner tient un
    signal local unique par marqueur au lieu de taire l'incident ; sans
    `reconcile`, la CLI refuse par une erreur claire, jamais une traceback.
    """

    @abc.abstractmethod
    def put(self, name: str, start_index: int, turn: str | None, model: str | None,
            work_item_id: int | None = None, turn_id: str | None = None,
            attribution: dict | None = None,
            effort: str | None = None) -> bool:
        """Pose (atomiquement) le marqueur du tour, en remplaçant le précédent.
        `work_item_id` (#796, migration 0423) : le lot du tour, pour que la
        ligne écrite à la réparation — par le même exécuteur ou un autre —
        garde l'attribution ; None = lot inconnu.
        `turn_id` (#796) : l'identifiant du tour (`turn_resources.turn_id`),
        pour la même raison ; None = tour inconnu.
        `attribution` (#6005, migration 0551) : l'attribution d'appelant du
        tour hors lot, pour la même raison — la réparation écrit la même
        ligne ; None = pas d'attribution. Donnée seule, jamais autorité.
        `effort` (#9770, migration 0638) : l'effort de raisonnement du
        lancement, pour que la réparation écrive le même profil ; None =
        inconnu. La colonne `effort_at` borne cette lecture à ce marqueur :
        un écrivain N-1 qui remplace le marqueur ne lègue pas son effort."""

    @abc.abstractmethod
    def set_model(self, name: str, model: str | None) -> bool:
        """Remplace le modèle du marqueur ; faux s'il n'y a pas de marqueur."""

    @abc.abstractmethod
    def set_resident_usage(self, name: str, usage: dict | None,
                           created_at: str | None = None,
                           spend_key: str | None = None) -> bool:
        """Pose (ou efface avec None) l'événement `resident.turn` du marqueur
        (L80a) ; faux s'il n'y a pas de marqueur, ou si `created_at`/`spend_key`
        désignent un autre marqueur. `created_at` est le texte exact rendu par
        `get`/`put_get` (#2166), jamais un float8 relu. Cet état durable permet
        à un worker de remplacement de réparer un tour résident dont
        l'événement n'a pas été écrit."""

    @abc.abstractmethod
    def get(self, name: str) -> dict | None:
        """Le marqueur (agent, start_index, turn, model, effort, created_at,
        created_ts, spend_key, ledger_key, ledger_ambiguous, work_item_id,
        turn_id, attribution, resident_usage), ou None. `created_at` est
        l'identité exacte (#2166) ; `spend_key` est l'identité brute portée par
        la colonne (NULL avant 0471 ; elle borne `clear_if`/`set_resident_usage`
        et peut être périmée après un retour arrière, #2905) ; `ledger_key` est
        la clé fiable déjà écrite par ce tour — celle du marqueur seulement si
        la colonne EST son identité (`agent:index:created_at`, le format de
        `put`), ou celle l'identité du tour (`turn_id`, instant de pose, époque
        de la clé égale à un arrondi historique exact du marqueur, jamais une
        fenêtre), et la ligne/réservation doit suivre le marqueur — jamais par
        le seul index de début ni par ordre temporel ;
        `ledger_ambiguous` vrai interdit de deviner et suspend la comptabilité
        (B1, notamment une réservation étrangère au même index) ;
        `created_ts` reste l'epoch float8 pour le début du tour
        (`turn_costs.started_at`). `attribution` (#6005, migration 0551) :
        l'attribution d'appelant du tour hors lot, telle que la ligne du grand
        livre la portera ; NULL si aucune, ou si un écrivain N-1 a remplacé le
        marqueur sans réécrire l'attribution (sa pose n'est lue que sur
        l'identité du marqueur). `effort` (#9770, migration 0638) : l'effort
        de raisonnement du lancement de ce tour ; NULL si inconnu, ou si un
        écrivain N-1 a remplacé le marqueur sans réécrire l'effort (même
        borne `effort_at`)."""

    @abc.abstractmethod
    def clear(self, name: str) -> bool:
        """Retire le marqueur ; faux s'il n'y en avait pas."""


# --------------------------------------------------------------------------
# grand livre des coûts (`turn_costs`, L12/L13)
# --------------------------------------------------------------------------

class TurnCosts(Domain):
    """Une ligne par tour compté : son coût ET le cumul brut du harnais, qui
    sert de repère au tour suivant. Insertion et repère sont la même écriture
    (une seule instruction) : un tour rejoué après une insertion en échec
    retrouve le même repère. L'état de pause comptable vit ailleurs
    (`PendingSpend`) ; ce domaine n'ouvre aucune transaction."""

    @abc.abstractmethod
    def last_reading(self, agent: str | None, harness: str,
                     session: str | None = None) -> dict | None:
        """Dernier relevé CONNU (cumul en dollars ou en jetons non nul) de
        l'agent pour ce harnais — de cette session seulement si `session` est
        donnée : session, cum_usd, cum_input_tokens, cum_cached_input_tokens,
        cum_output_tokens ; ou None. `agent=None` (L71) : tout agent."""

    @abc.abstractmethod
    def last_turns(self, agents: Sequence[str], count: int = 2) -> list[dict]:
        """#10283 : les derniers tours **non écartés** de chaque agent (borné).

        Jusqu'à `count` lignes par agent de `agents`, du plus récent au plus
        ancien puis par nom : `agent`, `harness`, `session`, `turn_id`,
        `input_tokens`, `cached_input_tokens`, `output_tokens`,
        `recorded_ts` (epoch) et `outcome_status`. Lecture seule, bornée par
        la liste et par `count` ; liste vide sans agent ou sans tour. Les
        appels fournisseur relayés (`turn = 'provider-response'`) ne sont pas
        des tours et sont ignorés : un exécuteur médié garde son issue
        (#10256). Les accusés de sonde soldés sans modèle
        (`turn = 'sonde-executeur'`, #10647) ne sont pas des tours de modèle
        et sont ignorés de même. `outcome_status` est la fin durable du tour
        dans la conversation (`turn_end` : `completed`, `failed`,
        `interrupted`), ou None sans preuve. Sert à la désignation : seuls
        des tours dont les trois compteurs sont **lus** à zéro **et** dont la
        fin prouve qu'ils
        n'ont rien produit (`failed`/`interrupted`) forment une série non
        productive ; un tour `completed` à 0/0 a répondu (#10256), un compteur
        illisible, une fin inconnue ou aucun tour ne prouvent rien et
        n'excluent personne."""
        raise NotImplementedError

    @abc.abstractmethod
    def last_before(self, agent: str, ts: float) -> dict | None:
        """#1777 : la dernière ligne écrite de `agent` à `ts` (epoch) ou avant :
        `harness`, `session`, `recorded_ts` (epoch) ; ou None. Lecture seule,
        pour relire le harnais qui tournait avant un instant donné (le gel d'un
        lot). Les accusés de sonde sans modèle (`sonde-executeur`, #10647) ne
        prouvent pas un tour de harnais et sont ignorés."""

    @abc.abstractmethod
    def session_total(self, agent: str, session: str) -> dict | None:
        """#4448 : la mesure de rotation d'une session — somme des jetons
        (`input_tokens + output_tokens`, cache compris quand le harnais le
        compte dans l'entrée) des tours de `agent` pour `session`, leur
        nombre, le harnais du dernier tour et son instant : `tokens`, `turns`,
        `harness`, `last_ts` (epoch) ; ou None si aucun tour. `turns` compte
        **tous** les tours inscrits au grand livre, réussis ou non — la
        définition du compteur vivant de l'exécuteur (#4448 B), et non les
        seuls succès. C'est la même mesure que ce compteur, relue pour
        l'alerte `session_too_big`."""

    @abc.abstractmethod
    def session_reread(self, agent: str, session: str) -> dict | None:
        """CTX-02b : le cumul des entrées relues des tours d'une session —
        `tokens` (entrée + cache **lu**, cache écrit exclu ; Codex compte déjà
        le cache dans son entrée), `turns` (tous les tours inscrits),
        `last_ts` (instant du dernier tour inscrit, epoch ; pour vérifier
        qu'aucun tour n'a été écrit depuis une qualité publiée) ; ou None si
        aucun tour. Lecture seule, base de `R_session` pour la publication
        `ameesh-context/1` : elle ne change aucune décision ni la ligne du
        grand livre. Plusieurs harnais dans une session (anomalie) : chaque
        ligne suit sa propre convention de cache."""

    @abc.abstractmethod
    def count_since(self, agent: str, since_ts: float) -> int:
        """#5250 : les lignes du grand livre de l'agent depuis cet instant.
        Les accusés de sonde sans modèle (`sonde-executeur`, #10647), qui ne
        produisent pas de `turn.context`, n'y comptent pas."""

    @abc.abstractmethod
    def session_rows(self, agent: str, session: str) -> list[dict]:
        """#5134 (CTX-05a) : toutes les lignes du grand livre d'une session.

        Lecture seule, pour reconstruire ``S_hist`` tour par tour : les lignes
        ``turn_costs`` de ``(agent, session)`` dans l'ordre du grand livre
        (``recorded_at``, ``id``), avec ``id``, ``turn_id``, ``harness``,
        ``input_tokens``, ``cached_input_tokens``, ``output_tokens``,
        ``cache_write_tokens``, ``void_reason`` et ``recorded_ts`` (epoch).
        Aucun tour : liste vide. Les lignes sont comptées quels que soient
        leur coût ou leur ``void_reason`` : leur usage a eu lieu. Plusieurs
        harnais dans la session suivent chacun leur convention de cache, comme
        :meth:`session_reread`."""
        raise NotImplementedError

    @abc.abstractmethod
    def first_after(self, agent: str, ts: float) -> dict | None:
        """#1777 : la première ligne écrite de `agent` à `ts` (epoch) ou après :
        `harness`, `session`, `recorded_ts` (epoch) ; ou None. `cost.record`
        écrit la ligne d'un tour à sa fin : le tour qui a posé un gel est le
        premier écrit APRÈS l'instant du gel. Lecture seule. Les accusés de
        sonde sans modèle (`sonde-executeur`, #10647) sont ignorés."""

    @abc.abstractmethod
    def work_item_of_turn(self, turn_id: str) -> int | None:
        """#4679 : le lot que le grand livre attribue au tour `turn_id`, ou None.

        Un reçu de commit du hook post-commit ne connaît pas son lot
        (`work_item_id` NULL), mais la ligne `turn_costs` du tour le porte. La
        lecture de provenance s'en sert pour ne pas exclure un relecteur sur un
        reçu d'un autre lot. Aucune ligne, identifiant vide, ou plusieurs lots
        distincts pour le même tour : None — un doute, jamais une attribution
        devinée."""
        raise NotImplementedError

    @abc.abstractmethod
    def work_item_lines(self, work_item_ids: Sequence[int]) -> list[dict]:
        """#9773 : les lignes du grand livre attribuées à ces lots, pour le
        corpus du moteur d'estimation : `{id, work_item_id, agent, harness,
        model, effort, usd, void_reason, at_ts, last_ts}` (`at_ts` =
        `started_at`, sinon l'écriture de la ligne ; `last_ts` = le plus récent
        des deux, #11746), dans l'ordre du début. Lecture seule, bornée
        par la liste ; liste vide sans identifiant."""
        raise NotImplementedError

    @abc.abstractmethod
    def last_profile(self, agent: str) -> dict | None:
        """#9773 : le profil du dernier tour non écarté de `agent` qui porte un
        modèle ou un effort : `{model, effort, recorded_ts}`, ou None. Lecture
        seule ; sert à compléter le couple courant du registre quand un des
        deux manque, jamais à reconstituer un tour ancien."""
        raise NotImplementedError

    @abc.abstractmethod
    def provider_usage(self, agent: str, turn_id: str) -> dict:
        """#7534: tokens of this turn's durable dsh provider-response rows.

        Returns input_tokens (uncached), cached_input_tokens and output_tokens.
        The zero-cost native turn row carries these totals into its session;
        provider-response rows stay outside session aggregates to avoid
        counting responses as additional agent turns.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def insert(self, *, agent: str, harness: str, turn: str | None, model: str | None,
               session: str | None, usd: float, input_tokens: int,
               cached_input_tokens: int, output_tokens: int, cum_usd: float | None,
               cum_input_tokens: int | None, cum_cached_input_tokens: int | None,
               cum_output_tokens: int | None, account: str | None = None,
               spend_key: str | None = None, source: str | None = None,
               executor: str | None = None, lease_owner: str | None = None,
               lease_epoch: int | None = None, void_reason: str | None = None,
               price_fallback: str | None = None,
               cache_write_tokens: int | None = None,
               work_item_id: int | None = None,
               started_at: float | None = None,
               turn_id: str | None = None,
               inputs: Sequence[str] | None = None,
               attribution: dict | None = None,
               service_tier: str | None = None,
               effort: str | None = None) -> bool:
        """Écrit la ligne du tour (une instruction) ; une erreur de base remonte
        telle quelle et n'a rien écrit. `account` (L30, migration 0028) : le
        compte qui a porté le tour ; None = colonne non écrite. `spend_key`
        (L60, migration 0041) : clé du marqueur comptable ; une ligne portant
        déjà cette clé n'est pas réécrite (faux). `void_reason` (L225,
        migration 0043) : la ligne naît écartée des sommes ; `price_fallback`
        (L225, migration 0059) : tour facturé au repli prudent ;
        `cache_write_tokens` (L225, 0059) : écritures de cache Claude du tour ;
        None = colonne non écrite. Vrai si la ligne est écrite.
        `source`, `executor`, `lease_owner`, `lease_epoch` (L111, migration
        0064) : `relay` pour la mesure du relais de modèle, `device` pour la
        déclaration d'un appareil médié (hors plafond) ; None = colonnes non
        écrites (`source` vaut alors `harness`).
        `work_item_id` et `started_at` (#796, migration 0423) : le lot servi par
        le tour et son instant de début (epoch, horloge de la base) ; None =
        inconnu, colonne non écrite. `turn_id` (#796) : l'identifiant du tour
        (`turn_resources.turn_id`), pour relier la ligne à ses ressources ;
        None = inconnu. `inputs` (L80b, migration 0472) : les identifiants des
        messages servis par le tour (JSON array) ; None = colonne non écrite.
        `attribution` (#6005, migration 0551) : l'attribution d'appelant du
        tour hors lot — un objet JSON à clés allow-listées, borné — écrite à
        côté de `work_item_id` ; None = pas d'attribution. Donnée seule :
        jamais une admission, un budget ou une autorisation.
        `service_tier` (#8296, migration 0609) : le palier de service effectif
        du tour (`fast`, `default`, …), pour les vues budget ; None = aucun
        palier connu, colonne non écrite.
        `effort` (#9770, migration 0638) : l'effort de raisonnement du
        lancement de ce tour (`high`, `max`, …), pour le profil d'exécutant ;
        None = inconnu, colonne non écrite — jamais la valeur courante du
        registre, qui ne dit pas le tour passé."""

    @abc.abstractmethod
    def spent(self, seconds: float, *, agent: str,
              harnesses: Sequence[str] | None, account: str | None = None) -> float:
        """Somme des coûts des `seconds` dernières secondes (horloge de la
        base), de l'agent (`"all"` : tout le compte, comme `cost spent`), de
        ces harnais seulement si donnés, de ce compte seulement si donné (L30).
        Les lignes `source = 'device'` (L111) ne comptent jamais : la dépense
        d'un appareil médié est celle que le relais a mesurée."""

    def spent_agents(self, seconds: float, *, agents: Sequence[str],
                     harnesses: Sequence[str] | None) -> dict[str, float]:
        """#8347 : la dépense de plusieurs agents dans la même fenêtre.

        Rend `{agent: usd}` pour chaque agent demandé (0 compris), avec les
        mêmes exclusions que `spent()` : lignes écartées (`void_reason`) et
        appareils médiés (`source = 'device'`) hors somme. La garde de lignée
        et la vue budget s'en servent pour sommer racine et clones sans une
        requête par enfant (le pilote Postgres la fait en un `GROUP BY`).

        Le repli appelle `spent()` agent par agent : correct sur tout pilote,
        un aller-retour par agent."""
        return {str(agent): self.spent(seconds, agent=str(agent),
                                       harnesses=harnesses)
                for agent in agents}

    def by_agent(self, from_ts: float, to_ts: float, *,
                 harnesses: Sequence[str] | None = None) -> list[dict]:
        """#8347 : `turn_costs` groupé par agent sur ]from_ts, to_ts].

        Rend `[{agent, usd, turns}]` (agents ayant au moins un tour compté),
        hors lignes écartées et hors appareils médiés. Lecture seule pour
        `ameesh cost lineage` : le regroupement par racine se fait ensuite en
        Python depuis `Agents.lineages()`, sans une requête par agent."""
        raise NotImplementedError("turn_costs.by_agent: not supported by this storage")

    @abc.abstractmethod
    def spent_between(self, from_ts: float, to_ts: float, *,
                      harnesses: Sequence[str]) -> float:
        """L95 : somme des coûts de ces harnais dont la ligne est écrite dans
        ]from_ts, to_ts] (epoch) ; les lignes écartées (0043) ne comptent pas.
        Sert à comparer l'estimation à la baisse réelle d'un solde sur le même
        intervalle."""

    @abc.abstractmethod
    def paid_lines(self, from_ts: float, *, harnesses: Sequence[str]) -> list[dict]:
        """L242b : les lignes de ces harnais écrites après `from_ts` (epoch),
        hors lignes écartées : `{agent, harness, account, ts, usd}`. Sert à
        rapprocher l'estimation des baisses de solde compte par compte et
        intervalle par intervalle (`CostBook.paid_spent`)."""

    @abc.abstractmethod
    def models_used(self, harness: str, from_ts: float, *, limit: int = 50) -> list[dict]:
        """#4291 : les modèles distincts réellement facturés pour ce harnais
        depuis `from_ts` (epoch), hors lignes écartées et hors appareils
        médiés : `{model, turns, first_ts, last_ts}`, du plus récent au plus
        ancien. Lecture seule, bornée par `limit`."""

    @abc.abstractmethod
    def unpriced(self, since_ts: float, prefix: str) -> list[dict]:
        """L225 : tours écrits depuis `since_ts` (epoch) facturés au repli
        prudent (`price_fallback`) ou écartés faute de barème (`void_reason`
        commençant par `prefix`), regroupés par agent, harnais et modèle :
        agent, harness, model, turns, voided (tours écartés), usd (des tours
        gardés), input_tokens, cached_input_tokens, output_tokens, first_ts,
        last_ts. Lecture seule."""

    @abc.abstractmethod
    def ledger(self, *, since_ts: float | None = None) -> list[dict]:
        """L95 : les lignes du grand livre (depuis `since_ts` si donné), dans
        l'ordre d'écriture (`recorded_ts`, `id`) : id, agent, harness, turn,
        model, session, account, usd, input_tokens, cached_input_tokens,
        output_tokens, cum_*, recorded_ts, `void_reason` (None si la
        migration 0043 n'est pas passée), `source` et `attribution` (#6005 :
        None si la migration 0551 n'est pas passée ou si le tour n'en a pas),
        `service_tier` (#8296 : None avant la migration 0609 ou si le palier
        n'est pas connu), `effort` (#9770 : None avant la migration 0638 ou
        quand l'effort du lancement est inconnu). Lecture seule."""

    @abc.abstractmethod
    def correct(self, *, run_id: str, actor: str, corrections: Sequence[dict]) -> int:
        """L95 (migration 0043) : applique des corrections en UNE transaction.
        Chacune `{id, kind, reason, set}` ; `set` ne nomme que `usd`, `model`,
        `input_tokens`, `cached_input_tokens`, `output_tokens` ou
        `void_reason`. La copie complète de la ligne d'avant va d'abord au
        journal `turn_cost_corrections`, puis la ligne est mise à jour ; une
        ligne déjà écartée n'est pas touchée. Rien n'est supprimé. Rend le
        nombre de lignes corrigées."""


# --------------------------------------------------------------------------
# plafonds de budget du mesh (L70, décision 0019 §2, migration 0042)
# --------------------------------------------------------------------------

class Budgets(Domain):
    """Plafonds de budget réglés en base, pour tout le mesh, et leur journal.

    Une ligne par (portée, fenêtre) : portée `''` = tout le mesh, sinon un
    agent ; fenêtre 3600 ou 86400 s. Les changements sont journalisés dans
    la même transaction (acteur, ancienne et nouvelle valeur) ; un
    déclencheur réveille les exécuteurs (canal `ameesh_budget`)."""

    @abc.abstractmethod
    def limits(self) -> list[dict]:
        """Toutes les lignes : scope, window_s, usd, set_by, updated_ts."""

    @abc.abstractmethod
    def put(self, scope: str, window_s: int, usd: float | None, *,
            actor: str, lower_only: bool = False,
            ceiling: float | None = None) -> tuple[bool, float | None]:
        """Pose (`usd` > 0) ou retire (`usd` None) un plafond, et journalise,
        en UNE transaction (verrou de la ligne). Rend (changé, ancienne
        valeur) ; rien n'est écrit ni journalisé si la valeur est la même.

        `lower_only` (L87, `POST /api/v1/budget/caps`) : ValueError, rien
        d'écrit, sauf si `usd` est strictement sous le plafond en vigueur,
        lu sous le verrou — la ligne en place, sinon `ceiling` (celui de la
        configuration ; None : aucun plafond)."""

    @abc.abstractmethod
    def events(self, limit: int, scope: str | None = None) -> list[dict]:
        """Les derniers changements, récents d'abord : scope, window_s,
        old_usd, new_usd, actor, at_ts."""

    # -- #8347 : réservations du plafond d'une lignée (migration 0611) -----
    # Ces opérations sont CONCRÈTES : le contrat de l'exécuteur médié ne
    # change pas. Le repli ne réserve rien (l'exécuteur médié compte la
    # dépense au relais) ; un pilote qui sait réserver les surcharge.
    def lineage_reserved(self, root: str) -> dict[int, float]:
        """#8347 : la part du plafond de `root` réservée par des tours en vol.

        Rend `{window_s: usd}` (3600, 86400), lignes expirées exclues. Repli :
        aucune réservation — la garde lit alors la seule dépense écrite."""
        return {}

    def lineage_reserve_get(self, spend_key: str) -> dict | None:
        """#8347 : la réservation du tour `spend_key`, ou None.

        Rend `spend_key, root, agent, hour_usd, day_usd, expires_ts`. Repli :
        None (aucune réservation connue)."""
        return None

    def lineage_reserve_put(self, *, root: str, agent: str, spend_key: str,
                            hour_usd: float, day_usd: float,
                            expires_s: float) -> bool:
        """#8347 : écrit la réservation d'un tour admis, en une écriture.

        Idempotent : la clé `spend_key` déjà présente n'est pas réécrite
        (False). Repli : False, le pilote ne réserve pas."""
        return False

    def lineage_release(self, spend_key: str) -> bool:
        """#8347 : efface la réservation d'un tour réglé ou annulé.

        False quand elle n'existait pas (ou pilote sans réservation)."""
        return False


# --------------------------------------------------------------------------
# API idempotency (L87, migration 0440)
# --------------------------------------------------------------------------

class AlertAcknowledgements(Domain):
    """L87c: native operator acknowledgements; expired rows retain the audit."""

    @abc.abstractmethod
    def live(self) -> list[dict]:
        """Active rows: id, alert_key, severity, observation_host, perimeter,
        actor, principal, acknowledged_ts."""

    @abc.abstractmethod
    def acknowledge(self, key: str, severity: str, actor: str, principal: str, *,
                    observation_host: str | None = None,
                    perimeter: str | None = None) -> dict:
        """Atomically acknowledge once per key/principal/severity; row + changed.

        `perimeter` (#1473): canonical thresholds of the observation that
        raised the alert; NULL when unknown (row predating the column)."""

    @abc.abstractmethod
    def invalidate(self, id: int, *, reason: str, observed_ts: float) -> bool:
        """Expire a row predating the observation, retaining actor/principal."""

    @abc.abstractmethod
    def clock(self) -> float:
        """Database clock before collecting the snapshot, epoch seconds."""


class ApiRequests(Domain):
    """The `Idempotency-Key` of the API's actions (`ameesh serve`): one row
    per (human, key), reserved before the action runs, completed with its
    response once it has answered."""

    @abc.abstractmethod
    def reserve(self, human: str, key: str, fingerprint: str, *,
                retention_s: int) -> dict | None:
        """Reserves (human, key) for the request `fingerprint`, in ONE
        transaction, after purging the rows older than `retention_s` (a purge
        that never waits on a locked row, #1497 N3). None when
        the key is new (the caller acts); otherwise the row in place:
        fingerprint, status, response (status and response None while the
        first request is still running)."""

    @abc.abstractmethod
    def complete(self, human: str, key: str, status: int, response: dict) -> bool:
        """Stores the response of a reserved key; False if the reservation is
        gone or already completed (nothing written)."""

    @abc.abstractmethod
    def release(self, human: str, key: str) -> bool:
        """Drops a reservation that was never completed (transient failure:
        the client may retry with the same key); False if there was none."""

    @abc.abstractmethod
    def retake(self, human: str, key: str, older_than_s: float) -> bool:
        """Takes over a reservation left unanswered for `older_than_s`: its
        reservation instant becomes now, in one statement, so one caller only
        wins (§16, #3889: an outcome left unknown is reconciled); False if
        the row is answered, more recent, absent or taken by another."""


# --------------------------------------------------------------------------
# watches managed by ameesh (L121, migration 0362)
# --------------------------------------------------------------------------

class Watches(Domain):
    """The periodic watches of agents (`ameesh watch`): one row per watched
    agent, with the host that holds its timer."""

    @abc.abstractmethod
    def put(self, agent: str, every_s: int, host: str, *, actor: str) -> dict:
        """Records (or moves) the watch of `agent`; the row written: agent,
        every_s, host, enabled_by, enabled_ts, last_sent_ts, last_reading."""

    @abc.abstractmethod
    def delete(self, agent: str, host: str | None = None) -> dict | None:
        """Removes the watch of `agent` (only if it is on `host`, when
        given: a watch moved meanwhile stays); the row removed, None if none."""

    @abc.abstractmethod
    def list(self, agent: str | None = None) -> list[dict]:
        """The watches (of `agent` only if given), by agent name."""

    @abc.abstractmethod
    def deliver(self, agent: str, host: str, send: Callable[[Any], None] | None,
                *, reading: str | None = None, takeover: bool = False,
                epoch: int | None = None, fired: str | None = None,
                attempt: bool = False) -> dict | None:
        """One firing, in one transaction: the watch row of `agent` is locked;
        if it is on `host`, `send(tx)` drops the message in that transaction
        and `last_sent_ts` is set. A move or
        a disable from another host waits for the end of the firing. The row
        read (with `sent` true or false), None if there is no watch; `send`
        raising rolls the transaction back.

        #5698 : `send=None` sends nothing and only records `reading` as the
        watch's last reading fingerprint (a caller that must record a reading
        without depositing a message). `reading` is stored in the same
        transaction as the message, so a failed firing leaves neither the
        message nor the fingerprint.

        #7933 : `epoch` fences the firing on the agent's elected-role lease,
        read in the same transaction (holder `host`, this `epoch`, not
        stopped): a lease that moved refuses the send. The registry row is
        locked **before** the watch row, the order every lease mutation uses
        (`claim` and friends lock `agent_registry` first): a handover either
        commits before the firing and its epoch is refused, or waits for the
        message and cannot interleave between the check and the deposit.
        `takeover` lets the host that holds the lease take the watch row over
        from the host recorded at enable time; only the fenced holder may. A
        refused firing carries ``refused`` on the row (``stale-lease``,
        ``other-host``).

        #7933 (B1): every firing that deliberately sends nothing records
        `last_fired_ts` and its reason (``fired``), under the same fence: a
        healthy watch that skips because the agent just had a turn, because
        its passive note is still unread or because the next period is not
        due must not look mute to `watch_silent`. `attempt` also advances
        `last_attempt_at`, the cadence base of the fast role tick; a bare
        heartbeat of a not-due tick does not. A sent firing records
        `last_sent_ts`, `last_fired_ts` and `last_attempt_at` (reason
        ``sent``)."""


# --------------------------------------------------------------------------
# event log of the mesh (L85, migration 0396)
# --------------------------------------------------------------------------

class Events(Domain):
    """The append-only `ameesh_events` log, source of `GET /api/v1/events`.

    The rows are written by triggers on the tables they describe (same
    transaction as the change); `record` is for what has no table (an alert
    raised or resolved). A row: id, type, object, project, data, ts."""

    @abc.abstractmethod
    def record(self, type: str, object: str, project: str | None, data: dict) -> int:
        """Appends one event; its id. Without `project`, the project of
        `data["agent"]` if any."""

    @abc.abstractmethod
    def after(self, after_id: int, limit: int) -> list[dict]:
        """The events of id greater than `after_id`, by increasing id, at
        most `limit` (a listing for humans: ids are not in commit order)."""

    @abc.abstractmethod
    def recent_type(self, type: str, days: int | None, limit: int,
                    object: str | None = None) -> list[dict]:
        """The most recent events of `type` (optionally about `object`) written
        in the last `days`, newest first, at most `limit` (#3981: the shared
        staging attestation). `days=None` requires an exact object and reads
        its latest durable state without an age cutoff (#5045).
        The `created_at` bound keeps the read on the
        retention index; `days` is the durability the caller needs, never a
        substitute for an absent event."""

    @abc.abstractmethod
    def context_events(self, since_ts: float, until_ts: float | None, limit: int,
                       *, after_id: int = 0,
                       harness: str | None = None) -> list[dict]:
        """#5134 (CTX-05a) : les événements ``turn.context`` d'une fenêtre.

        Lecture seule, pour reconstruire le corpus de rejeu : les lignes dont
        l'insertion est dans ``[since_ts, until_ts]`` (epoch ; ``until_ts``
        exclusif), d'identifiant supérieur à ``after_id``, dans l'ordre
        croissant de l'identifiant, au plus ``limit``. ``harness`` filtre sur
        le harnais **publié** dans la charge (``data->>'harness'``), jamais sur
        une valeur supposée. La fenêtre porte sur l'instant d'insertion de
        l'événement, pas sur un horodatage de la charge : c'est la seule borne
        que le journal garantit. Aucun texte libre n'est lu par cette
        opération."""
        raise NotImplementedError

    def context_type(self, type: str, days: int, limit: int, *,
                     object_prefix: str) -> list[dict]:
        """Recent events plus the pre-window state per matching object.

        Each group is bounded by `limit`; the preceding state has no age
        cutoff, for durable states whose validity exceeds the history window.
        #5057: it is the last state plus the renewed `paused` states chained
        before it (back to a non-`paused` state, or to an ordinary pause whose
        deadline passed before the next event).
        """
        raise NotImplementedError("event history with preceding state is unavailable")

    def latest_type(self, type: str, days: int, limit: int) -> list[dict]:
        """Newest snapshot per object, newest first, bounded by objects.

        Unlike recent_type, a chatty object cannot hide an interrupted one.
        A driver without this capability must refuse instead of truncating.
        """
        raise NotImplementedError("latest event per object is unavailable")

    @abc.abstractmethod
    def readable(self, position: tuple, limit: int) -> tuple[list[dict], str | None, tuple]:
        """The reader's order: (the events after `position` = (tx, id) whose
        transaction is over for good (`tx` below the snapshot's xmin), by
        (tx, id), at most `limit`, each row also carrying `tx`; why events
        after `position` wait, None if none does: "xmin" for an older open
        transaction, "restore" for rows of another cluster above the counter;
        the retention's watermark `(tx, id)`, `(0, 0)` when it never deleted).
        All from ONE snapshot. Such a transaction can no longer add an event
        before the last one read; a `position` below the watermark returned
        with it may have lost events (reset)."""

    @abc.abstractmethod
    def bounds(self) -> dict:
        """`first`, `last`: the smallest and largest ids kept (None and 0 when
        empty); `head`: the position (tx, id) of the last readable event,
        `top`: of the last event written, `oldest`: of the first one kept
        ((0, 0) when none); `pruned`: the greatest position the retention
        deleted ((0, 0) when none); `cluster`: the identity of the journal
        (cluster, timeline and the log's own random identifier), outside which
        a position means nothing (None when its functions are refused)."""

    @abc.abstractmethod
    def count_before(self, days: int) -> int:
        """The number of events older than `days`, on the database's clock."""

    @abc.abstractmethod
    def prune(self, days: int, limit: int, timeout_s: float | None = None) -> int:
        """Deletes at most `limit` events older than `days` (the oldest first,
        on the database's clock) and raises the watermark
        `bounds()["pruned"]` in the same statement; the number deleted.
        `timeout_s`: lock and statement timeout of the deletion (DbError past
        it). The table refuses an event younger than 30 days."""


# --------------------------------------------------------------------------
# comptes multiples par fournisseur (L30, décision 0027, migration 0028)
# --------------------------------------------------------------------------

class Accounts(Domain):
    """Compte actif par (hôte, harnais), retenues et journal des bascules.

    Les profils (dossiers de configuration, clés) sont des secrets d'hôte : ils
    ne passent jamais par ce domaine, qui ne voit que des NOMS de comptes."""

    @abc.abstractmethod
    def register_exception(self, decision_id: int, agent: str, harness: str, account: str) -> str:
        """Index a signed token once; a consumed token cannot be re-armed.

        Returns `registered` when this call indexed the token,
        `already-registered` when it was already indexed and still armed, and
        `already-consumed` when the turn it authorizes had already started.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def pending_exceptions(self, agent: str, harness: str) -> list:
        """Read unconsumed decision ids indexed for this named agent."""
        raise NotImplementedError

    @abc.abstractmethod
    def lock_exception(self, decision_id: int) -> bool:
        """Lock an unconsumed token in the caller's turn-start transaction."""
        raise NotImplementedError

    @abc.abstractmethod
    def consume_exception(self, decision_id: int, host: str):
        """Record consumption in the same transaction as turn start."""
        raise NotImplementedError

    @abc.abstractmethod
    def active(self, host: str, harness: str) -> dict | None:
        """La ligne `account_active` (account, forced, forced_until,
        updated_at), ou None. `forced_until` (epoch, #3755) est l'échéance du
        forçage manuel ; None = pas de forçage, ou ligne forcée posée hors
        `ameesh accounts use` sans échéance. `updated_ts` (epoch) date la
        dernière écriture."""

    @abc.abstractmethod
    def init_active(self, host: str, harness: str, account: str) -> dict:
        """Pose le compte actif s'il n'y en a pas encore ; rend la ligne en place."""

    @abc.abstractmethod
    def switch(self, host: str, harness: str, *, expected: str | None, to: str,
               kind: str, reason: str, agent: str | None, forced: bool = False,
               forced_until: float | None = None) -> bool:
        """Change le compte actif ET journalise la bascule, en UNE instruction.

        Comparer-et-changer : `expected` est le compte que l'appelant a vu
        actif (None = n'importe lequel, forçage manuel). Une bascule
        automatique (`forced` faux) ne touche jamais un compte forcé. Faux si
        un autre worker a déjà basculé : rien n'est écrit.

        #3755 : `forced_until` (epoch) pose l'échéance d'un forçage manuel ;
        toute bascule non forcée efface l'échéance."""

    @abc.abstractmethod
    def force_switch(self, host: str, harness: str, *, initial: str, to: str,
                     reason: str, agent: str | None, forced_until: float,
                     now: float, allow: bool = False) -> dict:
        """#3755 : bascule forcée sous le **verrou de placement**.

        Une seule transaction qui, sous `_verrou_placement` (le verrou de
        `hold`, `switch_guarded` et `placement_state`) :

        * relit la retenue de `to` (`account_holds`) ; une retenue **valide**
          (`until_ts > now`) refuse la bascule sans `allow` — rend
          `{"changed": False, "held": raison}`, rien n'est écrit (pas même la
          levée de la retenue). C'est la course fermée : une retenue publiée
          entre la lecture des jauges et la bascule est vue ici, jamais
          ignorée puis effacée ;
        * avec `allow` (`--force "raison"`), la bascule passe et la retenue
          de `to` est levée dans la même transaction (geste explicite) ;
        * sans retenue valide, la bascule passe et une retenue échue de `to`
          est nettoyée.

        `initial` est le compte à journaliser comme quitté quand
        `account_active` n'a pas encore de ligne (premier choix de l'hôte).
        Rend `{"changed": bool, "held": str | None}` ; `held` n'est renseigné
        que si la bascule a été refusée pour une retenue valide."""

    @abc.abstractmethod
    def switch_guarded(self, host: str, harness: str, *, expected: str | None, to: str,
                       kind: str, reason: str, agent: str | None, now: float,
                       hold_reason: str | None = None,
                       hold_until: float | None = None) -> bool:
        """#1883 : bascule validée contre les retenues, en UNE transaction.

        Même contrat que `switch` (compare-and-changer `expected`, un forçage
        manuel n'est pas défait par l'automate), PLUS, sous le **même verrou**
        de la ligne `account_active` :

        * une retenue **valide** de `to` (`until_ts > now`) refuse la bascule :
          rien n'est écrit, l'appelant relit l'actif — c'est ce qui ferme la
          course « classement sur un instantané, retenue publiée entre-temps »
          (R1 auditeur, B2) ;
        * quand `hold_reason` est donné, pose (ou rafraîchit) la retenue du
          compte **quitté** dans la même transaction — le compte qu'on quitte
          en dépassement devient indisponible pour les autres workers au même
          instant où la bascule est visible ;
        * les retenues **échues** de `to` sont nettoyées dans la même
          transaction (R2 auditeur, B2) : un nettoyage APRÈS le commit
          effacerait une retenue publiée entre-temps par la bascule d'un autre
          runner, qui attend le même verrou.

        Faux sans rien écrire : compte vu changé, forçage manuel en place,
        aucun changement, ou retenue valide sur `to`."""

    @abc.abstractmethod
    def set_auto(self, host: str, harness: str, *, reason: str,
                 expected: str | None = None,
                 expected_until: float | None = None) -> bool:
        """Lève le forçage manuel (journalisé `auto`) ; faux si rien n'était forcé.

        #295 : `expected` (None = n'importe lequel) est le compte forcé que
        l'appelant a lu ; faux sans rien écrire si la ligne a changé de compte
        entre-temps (un forçage humain concurrent n'est pas défait).

        #3755 : `expected_until` (epoch) est l'échéance du forçage que
        l'appelant a vue échue. Comparée sous le verrou de la ligne, elle
        refuse la levée si un geste a renouvelé le forçage du MÊME compte avec
        une autre échéance entre-temps ; None = ne pas comparer (levée
        manuelle par `ameesh accounts auto`)."""

    @abc.abstractmethod
    def holds(self, host: str, harness: str) -> dict[str, dict]:
        """Retenues en cours, par compte : {account: {until_ts, reason}}."""

    @abc.abstractmethod
    def hold(self, host: str, harness: str, account: str, until_ts: float | None,
             reason: str) -> None:
        """Pose (ou remplace) la retenue d'un compte quitté au seuil."""

    @abc.abstractmethod
    def release(self, host: str, harness: str, account: str) -> None:
        """Retire la retenue d'un compte (il redevient éligible)."""

    @abc.abstractmethod
    def identities(self, host: str, harness: str, since: float) -> dict[str, list[dict]]:
        """#1883 : les empreintes de dossier publiées pour ce couple (hôte,
        harnais), encore vivantes depuis `since` (epoch) :
        {account: [{identity, last_ts}]}. Deux empreintes sous le même nom
        sont deux dossiers résolus : le compte est refusé au placement. Jamais
        un chemin, seulement une empreinte (secret d'hôte)."""

    @abc.abstractmethod
    def declared(self) -> list[dict]:
        """#5568 : toutes les déclarations de comptes publiées par les hôtes du
        mesh, une ligne par (host, harness, account) avec `last_ts` (epoch) de
        la dernière publication, toutes empreintes confondues. Lecture seule,
        sans fenêtre : un hôte éteint garde sa dernière déclaration."""

    @abc.abstractmethod
    def publish_identity(self, host: str, harness: str, account: str,
                         identity: str) -> None:
        """#1883 : publie (ou rafraîchit) l'empreinte du dossier résolu
        `identity` du compte, pour que les autres processus de l'hôte
        détectent un même nom déclaré vers deux dossiers différents."""

    @abc.abstractmethod
    def publish_provider_identity(self, host: str, harness: str, account: str,
                                  identity: str | None) -> None:
        """Publish the provider fingerprint, or clear it when unavailable."""

    @abc.abstractmethod
    def provider_identities(self, since: float) -> list:
        """Read recent provider fingerprints across hosts."""

    @abc.abstractmethod
    def placement_state(self, host: str, harness: str, since: float) -> dict:
        """#1883 (R3 auditeur, B1) : retenues ET identités d'un couple (hôte,
        harnais), lues en UNE transaction sous le verrou de placement.

        Rend `{"holds": {account: {until_ts, reason}}, "identities":
        {account: [{identity, last_ts}]}}`, les identités encore vivantes
        depuis `since` (epoch). Toute publication de retenue
        (`switch_guarded`, `hold`) prend le même verrou : aucune retenue ne
        peut être publiée entre la lecture des retenues et celle des
        identités — c'est l'état cohérent sur lequel `accounts.choose` valide
        son choix (R3 auditeur, B1). `holds` et `identities` seuls restent des
        lectures d'un jeu, sans cohérence entre eux."""

    @abc.abstractmethod
    def switches(self, host: str, harness: str | None, limit: int) -> list[dict]:
        """Les dernières bascules de l'hôte (toutes ou d'un harnais), récentes d'abord."""

    def record_agent_switch(self, host: str, harness: str, *,
                            from_account: str | None, to_account: str,
                            reason: str, agent: str | None) -> None:
        """#7439 : journalise la bascule propre d'un agent critique.

        Une seule ligne `account_switches` (type `agent`) ; le choix partagé
        `account_active` n'est jamais touché (L242b). Méthode NON abstraite,
        comme la pause partagée : le contrat de l'exécuteur médié ne change
        pas, et un stockage qui ne la porte pas garde la trace du fil.
        """
        return None

    def last_agent_switch(self, harness: str, agent: str) -> dict | None:
        """#7441: last effective account change for this persona, across hosts."""
        return None

    def pending_agent_plan(self, harness: str, agent: str) -> dict | None:
        """#7441: a wave proposal newer than the persona's effective switch."""
        return None

    def plan_agent_wave(self, harness: str, proposals: list[dict], *, wave: str) -> list:
        """#7441: publish a whole wave atomically, without changing sessions."""
        return []

    def apply_agent_plan(self, host: str, harness: str, *, agent: str,
                         from_account: str, to_account: str, reason: str, epoch: int) -> bool:
        """Apply only the latest wave epoch at a turn boundary; stale = false."""
        self.record_agent_switch(host, harness, agent=agent, from_account=from_account,
                                 to_account=to_account, reason=reason)
        return True

    def record_hysteresis(self, host: str, harness: str, *, agent: str,
                          account: str, target: str, switch_id: int, reason: str) -> None:
        """#7441: journal a withheld switch once per switch/target pair."""
        return None

    # -- #6961 : pause partagée par compte --------------------------------
    # Méthodes NON abstraites : le contrat de l'exécuteur médié (L107) ne
    # change pas, et un stockage qui ne les porte pas (doublure de test,
    # domaine refusé) garde la garde locale — la pause partagée est une
    # défense en plus, jamais la seule décision.

    def account_pauses(self, harness: str) -> dict[str, dict]:
        """#6961 : pauses de compte encore publiées pour ce harnais.

        {account: {until_ts, observed_at, reason, source}} ; une pause échue
        (`until_ts <= now`) est ignorée par l'appelant, pas effacée ici. Le
        compte est l'identité logique, le même sur tous les hôtes.
        Défaut : aucune (stockage sans la table, doublure)."""
        return {}

    def publish_account_pause(self, harness: str, account: str, until_ts: float,
                              observed_at: float, reason: str,
                              source: str = "") -> None:
        """#6961 : publie (ou rafraîchit) la pause du compte.

        `observed_at` date le relevé qui la fonde : une publication plus
        ancienne n'écrase pas une plus récente. Sans effet par défaut."""
        return None

    def release_account_pause(self, harness: str, account: str,
                              observed_at: float) -> bool:
        """#6961 : lève la pause SI elle porte encore l'observation lue.

        `observed_at` est l'observation de la pause sur laquelle la décision
        de levée s'est fondée ; la suppression compare cette valeur dans la
        même instruction, donc une publication concurrente plus récente
        survit (B codex : sinon la relecture finale, vide, placerait le
        compte au plafond). Rend True si la ligne a été supprimée. Sans effet
        par défaut : False (la pause n'est pas levée)."""
        return False


# --------------------------------------------------------------------------
# crédits du compte fournisseur, par compte logique (#4164)
# --------------------------------------------------------------------------

class ProviderCredits(Domain):
    """État réel des crédits d'un compte fournisseur (`ok|low|exhausted`).

    Clé : le compte **logique** (`harness`, `account`), le même sur tous les
    hôtes — le solde prépayé est celui du fournisseur. Les lignes ne portent
    que des noms, une raison courte et le texte d'erreur borné du
    fournisseur : jamais de secret ni d'invite. Instants de la base (`now()`).

    #4166 : `low` s'évalue sur un **montant de référence** — le prépayé
    déclaré par un humain, sinon le dernier sommet de la série de soldes — et
    un solde projeté (dépense réglée) ou réel (API du fournisseur). L'état et
    son instant (`since`) sont la clé d'alerte ; `balance_usd`, `ratio` et
    `runway_ts` sont le dernier relevé, pour l'affichage et les alertes.
    """

    @abc.abstractmethod
    def get(self, harness: str, account: str) -> dict | None:
        """La ligne du compte (`state`, `since_ts`, `checked_ts`,
        `next_probe_ts`, `reason`, `detail`, `source`, `agent`, `host`, et
        #4166 `prepaid_usd`, `prepaid_ts`, `prepaid_by`, `balance_usd`,
        `ratio`, `runway_ts`), None si le compte n'a jamais été vu."""

    @abc.abstractmethod
    def listing(self) -> list[dict]:
        """Toutes les lignes, par harnais puis compte."""

    @abc.abstractmethod
    def mark_exhausted(self, harness: str, account: str, *, reason: str,
                       detail: str | None, source: str, agent: str | None,
                       host: str | None, probe_after_s: float,
                       balance_usd: float | None = None,
                       ratio: float | None = None,
                       runway_ts: float | None = None) -> bool:
        """Pose `exhausted` (prochaine sonde dans `probe_after_s`). Vrai si
        c'est une **transition** (le compte n'était pas déjà épuisé) ; sinon
        seuls l'heure du contrôle et le détail sont actualisés — l'échéance de
        sonde n'avance que par `claim_probe`. Le relevé (#4166) est facultatif
        et n'écrase pas l'ancien quand il est absent."""

    @abc.abstractmethod
    def mark_low(self, harness: str, account: str, *, reason: str,
                 detail: str | None, source: str, agent: str | None,
                 host: str | None, balance_usd: float | None,
                 ratio: float | None, runway_ts: float | None,
                 allow_from_exhausted: bool = True) -> bool:
        """Pose `low` avec le relevé qui l'a décidé. Vrai si c'est une
        **transition** (depuis `ok` ou, si `allow_from_exhausted`, depuis
        `exhausted` : des crédits sont revenus, mais bas) ; un compte déjà
        `low` garde son `since` (une seule alerte par épisode) et ne voit que
        son relevé actualisé. Avec `allow_from_exhausted=False`, un compte
        `exhausted` n'est jamais modifié : les écritures de l'évaluation
        périodique ne rouvrent pas un compte que seule la sonde rouvre
        (#4164, B1 cx2/auditeur)."""

    @abc.abstractmethod
    def mark_ok(self, harness: str, account: str, *, source: str,
                agent: str | None = None, host: str | None = None,
                balance_usd: float | None = None, ratio: float | None = None,
                runway_ts: float | None = None,
                allow_from_exhausted: bool = True) -> bool:
        """Pose `ok` et le relevé éventuel. Vrai si c'est une transition
        depuis `low`/`exhausted` (une seule des écritures concurrentes
        l'obtient). Avec `allow_from_exhausted=False`, un compte `exhausted`
        n'est jamais rouvert par cette écriture (seule la sonde ou un relevé
        de solde réel le rouvre)."""

    @abc.abstractmethod
    def declare_prepaid(self, harness: str, account: str, *, usd: float,
                        actor: str) -> tuple[bool, float | None]:
        """Déclare le montant prépayé disponible **maintenant** (un humain) :
        `prepaid_usd`, `prepaid_at = now()`, `prepaid_by = actor`, et le
        relevé repart de ce montant. Rend `(changé, ancien montant)`. N'écrit
        jamais `state` : l'évaluation qui suit décide (et un compte `exhausted`
        ne repasse `ok` qu'à la sonde, #4164)."""

    @abc.abstractmethod
    def clear_prepaid(self, harness: str, account: str, *, actor: str
                      ) -> tuple[bool, float | None]:
        """Retire la déclaration prépayée (l'état repasse par l'évaluation).
        Rend `(changé, ancien montant)`."""

    @abc.abstractmethod
    def claim_probe(self, harness: str, account: str, interval_s: float) -> bool:
        """Réserve atomiquement la sonde d'un compte épuisé dont l'échéance
        est passée, et repousse la suivante de `interval_s`. Vrai pour un
        seul appelant par échéance."""


# --------------------------------------------------------------------------
# fenêtre courte du fournisseur, par compte logique (#3779)
# --------------------------------------------------------------------------

class AccountWindows(Domain):
    """Refus 429 du fournisseur, partagés par les exécuteurs d'un même compte.

    Les lignes de `account_rate_events` ne portent que des noms de comptes,
    des noms d'agents, l'hôte et le texte d'erreur du fournisseur (borné) :
    jamais de secret, d'invite ni de jeton. La clé est le compte **logique**
    (`harness`, `account`), le même nom sur tous les hôtes du réservoir (Codex :
    `primaire`) — le bucket de rafale est celui du fournisseur, pas celui d'un
    hôte.
    """

    @abc.abstractmethod
    def record(self, harness: str, account: str, host: str, agent: str,
               kind: str, detail: str | None) -> None:
        """Ajoute un refus fournisseur (`kind` = `rate_limited`)."""

    @abc.abstractmethod
    def recent(self, harness: str, account: str, since_s: float) -> dict:
        """Les refus des `since_s` dernières secondes : `count`, `last_at_ts`
        (epoch), `last_agent`, `last_host`, `last_detail`. Zéros et None sans
        refus ; l'instant est celui de la base (`now()`), commun aux hôtes."""

    @abc.abstractmethod
    def active(self, harness: str, account: str) -> list[dict]:
        """Les tours actifs du compte, **bail vivant seulement** (`lease_owner`
        posé et `lease_expires_at` futur) : un hôte tombé ne bloque pas le
        plafond de son compte pour toujours. La place porte le harnais et le
        compte **effectifs** du tour (`account_turn_slots`, écrit avec
        `begin_turn`) : un agent d'un autre harnais qui emprunte ce compte
        compte dans son plafond. Rend `name`, `host`, `status_since_ts`
        (epoch). Un agent sans place (tour commencé avant le déploiement) n'est
        pas compté : la garde s'ouvre un tour, jamais ne bloque à tort."""

    @abc.abstractmethod
    def start(self, harness: str, account: str, host: str, agent: str,
              *, slot_only: bool = False) -> None:
        """Journalise le début d'un tour du compte (écart entre deux débuts) et
        pose/actualise sa place active avec le harnais et le compte effectifs
        (`harness`, `account`) — appelé dans la transaction d'admission, avec
        `begin_turn`.

        `slot_only` : ne journalise pas le début (harnais non suivi, qui n'a
        pas d'écart à tenir) et ne fait que remplacer la place de l'agent.
        Un agent qui revient d'un emprunt Codex sous son harnais propre efface
        ainsi son ancienne place Codex (#3779, avis cx2)."""

    @abc.abstractmethod
    def last_start(self, harness: str, account: str) -> dict:
        """Le dernier début de tour du compte : `last_at_ts` (epoch, None sans
        début) et `last_agent`, `last_host`. Instant de la base, commun aux
        hôtes."""


# --------------------------------------------------------------------------
# credential health (L226a/L226b, migrations 0060 and 0068)
# --------------------------------------------------------------------------

class Credentials(Domain):
    """Last known health of each harness credential, per (host, harness,
    account); `account` '' is the harness's default credential. Names only,
    never a secret."""

    @abc.abstractmethod
    def report(self, host: str, harness: str, account: str, state: str, *,
               reason: str = "", source: str, expires_at: float | None = None,
               fingerprint: str | None = None,
               expect_failures: int | None = None) -> dict:
        """Records `state` (healthy | failing | unknown) from `source`
        (sentinel | turn | manual | relay); `failing_since` is kept while failing and
        cleared otherwise; `expires_at` (epoch, None = unknown) is the
        credential's forecast expiry, overwritten on each report. A `failing`
        report stamps `last_failure_at`, stores `fingerprint` (of the
        credential that failed, never the credential) and counts one more
        failure. Any other report with `expect_failures` lands only if the
        failure count is still that one (0 for a missing row). A sentinel
        report clears `probe_skipped`, a `turn`/`manual`/`relay` report
        preserves it (#10831). Returns {state, previous} (previous: None if
        new), or {skipped: True}."""

    @abc.abstractmethod
    def annotate(self, host: str, harness: str, account: str, reason: str, *,
                 expect_failures: int) -> bool:
        """#210 r4: replaces the `reason` of a `failing` row (adds the fix
        command to a failure a turn detected), nothing else, and only if the
        failure count is still `expect_failures`. True if written."""

    @abc.abstractmethod
    def touch(self, host: str, harness: str, account: str, *,
              expect_failures: int | None = None) -> bool:
        """#8062: the sentinel read the credential again without changing its
        verdict (`kept_failure`): stamps `probed_at` (the probe's own
        heartbeat) and `checked_at`, nothing else, and only while the failure
        count is still `expect_failures` (None: no condition). Clears
        `probe_skipped` (#10831). True if written."""

    @abc.abstractmethod
    def probe_streak(self, host: str, harness: str, account: str, *, healthy: bool,
                     interval: float, expect_failures: int | None = None) -> int | None:
        """#8200: one kept probe on a `failing` row whose verdict does not
        prove a new credential. A `healthy` probe counts toward the recovery
        series when at least `interval` seconds have passed since the last
        counted one, and restarts it when a failure newer than that anchor
        was recorded; any other verdict breaks the series. Stamps the probe
        heartbeat (`checked_at`, `probed_at`) and clears `probe_skipped`
        (#10831). Returns the new series length (0 included), or None when
        the row moved (the failure count is no longer `expect_failures`) and
        nothing was written."""

    @abc.abstractmethod
    def mark_probe_skipped(self, host: str, harness: str, account: str) -> bool:
        """#10831: marks the row `probe_skipped`: this harness/profile is not
        probed on this host, so its old date is not a stopped probe. Any probe
        write clears it, including an N-1 update that does not name the column
        (0670 trigger, `probed_at` or sentinel `checked_at` advancing). True
        if the mark landed (False: absent row or already marked)."""

    @abc.abstractmethod
    def health(self, host: str, harness: str) -> dict[str, dict]:
        """{account: row} for a harness on a host: state, reason, source,
        checked_ts, probed_ts, probe_missing_ts, failing_since_ts, expires_ts,
        last_failure_ts, failing_fingerprint, failures, probe_skipped."""

    @abc.abstractmethod
    def listing(self, host: str | None = None) -> list[dict]:
        """Every row (of a host, or of all hosts), without
        `failing_fingerprint`: only columns the supervisor role reads
        (`probe_skipped` included, #10831)."""

    @abc.abstractmethod
    def probe_transition(self) -> float | None:
        """#8062: epoch at which migration 0604 landed, or None when the
        ledger does not record it. The alert reads it to bound the N-1
        heartbeat transition: a failing row kept by an old sentinel writes
        nothing, and its silence is a transition only for a fixed window
        after this instant."""


# --------------------------------------------------------------------------
# boîte aux lettres (`agent_mailbox`)
# --------------------------------------------------------------------------

#: #9918 : fenêtre où un message cité est encore une question en attente de
#: réponse (`Mailbox.questions_answered`) ; au-delà, une citation est un rappel.
QUESTION_WINDOW_S = 7 * 24 * 3600

class MailboxRefused(RuntimeError):
    """L976 : le renvoi d'une boîte morte est refusé par l'état du registre,
    relu SOUS VERROU dans la transaction qui copie — un destinataire relancé
    entre la lecture et l'écriture, un successeur arrêté ou un nom absent.
    L'appelant (`ameesh.undeliverable`) la rend en `Refused` lisible."""


class RecipientRetired(MailboxRefused):
    """#3460 : dépôt refusé, le destinataire est retiré (`ameesh agent retire`).

    Le retrait est relu dans l'instruction même qui dépose, sous un verrou
    partagé de la ligne du registre que `retire` prend en exclusif : un
    retrait committé entre un précontrôle et le dépôt gagne, aucun message
    n'est écrit. Une diffusion (« all », copies) saute le retiré ; un envoi à
    un seul destinataire remonte le refus."""


class Mailbox(Domain):
    """Messages durables ; le dépôt réveille le destinataire (NOTIFY en Postgres)."""

    @abc.abstractmethod
    def by_idempotency_key(self, sender: str, recipient: str, key: str) -> int | None:
        """L'id du message de `sender` à `recipient` déposé sous cette
        Idempotency-Key (`payload.idempotency_key`, §16 #3889), ou None."""

    def canon_process_last_fingerprint(self, recipient: str, canon: str,
                                       path: str) -> str | None:
        """#8515 : empreinte du DERNIER bloc de règles servi à ce destinataire.

        Relit le courrier `canon-process` le plus récent de la fiche (`canon`,
        `path`) déposé à ce destinataire ; None s'il n'y en a aucun, ou si ce
        courrier ne porte pas d'empreinte (format antérieur). C'est le seul
        contenu qui compte : après A → B, un retour à A est un changement pour
        le destinataire et doit repartir. Le pilote Postgres lit `payload`
        seul (jamais le corps) ; un stockage qui ne sert pas cette lecture
        rend None : l'absence de preuve ne supprime jamais un envoi.
        """
        return None

    @abc.abstractmethod
    def lock_recipient(self, recipient: str) -> dict | None:
        """Lock the registry recipient against reassignment/deletion until commit.

        Call within a transaction, recheck authorization, then deposit there.
        Returns name and chantier; missing recipients are not authorized.
        """

    @abc.abstractmethod
    def send(self, sender: str, recipient: str, body: str, *, host: str | None,
             kind: str, payload: dict | None, work_item_id: str | None,
             signature: str | None, signature_key: str | None,
             signed_payload: str | None, nonce: str | None, created_us: int | None,
             expires_us: int | None) -> dict:
        """Dépose un message ; rend id, created_ts et les projets du fil
        (`sender_project`, `recipient_project`) des deux agents."""

    def send_passive_notice(self, sender: str, recipient: str, body: str, *,
                            passive_head: str, host: str | None, kind: str,
                            payload: dict | None, work_item_id: str | None,
                            signature: str | None, signature_key: str | None,
                            signed_payload: str | None, nonce: str | None,
                            created_us: int | None,
                            expires_us: int | None) -> dict:
        """#8118/#9887 : dépose un avis qui peut rester passif sans perdre son réveil.

        `passive_head` est la tête gelée que `body` annonce et que l'appelant
        a déjà reconnue. Le pilote Postgres relit le siège de relecture sous
        le verrou du destinataire : un verdict rendu ou un nouveau gel gagné
        entre la lecture et le dépôt laisse l'avis actif (B #231419, #9887).
        Le dépôt par défaut reste **actif** : un stockage qui ne sert pas ce
        couplage ne retire jamais un réveil."""
        return self.send(sender, recipient, body, host=host, kind=kind,
                         payload=payload, work_item_id=work_item_id,
                         signature=signature, signature_key=signature_key,
                         signed_payload=signed_payload, nonce=nonce,
                         created_us=created_us, expires_us=expires_us)

    @abc.abstractmethod
    def send_reply(self, sender: str, recipient: str, body: str, *, host: str | None,
                   kind: str, payload: dict | None, work_item_id: str | None,
                   signature: str | None, signature_key: str | None,
                   signed_payload: str | None, nonce: str | None,
                   created_us: int | None, expires_us: int | None,
                   in_reply_to: int) -> dict:
        """#7672 : dépose une réponse corrélée à la demande `in_reply_to`.

        Même dépôt que `send`, plus la corrélation que l'index unique partiel
        0594 rend unique : une seconde réponse à la même demande est refusée.
        Réservé au chemin public de réponse (bail et tour vérifiés) ; jamais
        servi à l'exécuteur médié, qui ne peut donc pas marquer une demande
        répondue sans tenir le bail."""

    @abc.abstractmethod
    def unread(self, recipient: str, limit: int) -> list[dict]:
        """Messages non remis, du plus ancien au plus récent, avec leur lot
        (`work_item_id`, #794 : le brief d'un lot ne montre que son fil)."""

    @abc.abstractmethod
    def unread_active(self, recipient: str, limit: int, *,
                      after_id: int | None = None,
                      since: float | None = None) -> list[dict]:
        """L125 : messages non remis qui ouvriront un tour — ni accusé, ni
        copie, ni diffusion non urgents (`mail.passive_reason`) —, du plus
        ancien au plus récent.

        #7861 : `after_id` est le curseur de la page précédente (`id`) et
        `since` une borne de création (epoch) ; les deux sont appliquées
        AVANT la limite, pour qu'un préfixe de plus de `limit` non-lus ne
        masque pas les messages suivants. None = pas de borne."""

    @abc.abstractmethod
    def unread_priority(self, recipient: str, limit: int, *,
                        since: float) -> list[dict]:
        """#8112 : les non-lus à servir avant le stock FIFO — le courrier du
        jour (`created_at >= since`, epoch) lié à un lot (`work_item_id` non
        vide) et le courrier actif (non passif, même règle que
        `mail.passive_reason`) —, du plus ancien au plus récent.

        La page de `unread` (les plus anciens) peut être saturée par un
        stock de passifs : cette lecture rend le courrier du jour et les
        actifs qu'elle masquerait. `since` est calculé une fois par l'appelant
        (`mail.day_start`, minuit UTC) pour que les pages d'un même tour
        partagent la même borne."""

    @abc.abstractmethod
    def unread_urgent(self, recipient: str, limit: int) -> list[dict]:
        """Messages non remis marqués `payload.urgent`."""

    @abc.abstractmethod
    def unread_probe(self, recipient: str, limit: int, *,
                     since: float) -> list[dict]:
        """#8552 : les non-lus du courrier de sonde d'un retour prises fermées.

        Le courrier de santé du retour porte `payload.vm_probe` (#6298) ;
        pendant un retour `returning` prises fermées, c'est la seule nature
        que la sonde nommée peut encore remettre, les autres messages
        restant en attente jusqu'à la réouverture des prises.

        Lecture EXACTE (`payload.vm_probe`), sans borne de page : un stock de
        courriers actifs antérieurs ne peut pas masquer le nonce. Le pilote
        Postgres la sert ainsi ; un exécuteur médié la lit par le contrat
        1.19 (`mailbox.unread_probe`). Un serveur d'avant cette version la
        refuse (`NotSupportedRemotely`) : l'appelant (`mail.unread_probe`)
        retombe sur la page active admise, filtrée sur la même marque.

        `since` (requis par le contrat, comme `unread_priority`) ne sert
        qu'au repli de l'interface sur la page active : la lecture exacte
        ne s'y borne délibérément pas, pour qu'un nonce plus ancien que le
        début du jour ne puisse pas être masqué."""

    def review_notice_head(self, sender: str, recipient: str, lot: int) -> str:
        """#8118/#9887 : tête gelée dont le siège de relecture est encore dû.

        Rend le SHA de la dernière tête gelée quand l'avis de `sender` peut
        doubler un réveil déjà obtenu : `sender` est l'auteur du contenu gelé
        (acteur du jalon `frozen` ou assigné du lot), le lot est en `qa`,
        `recipient` est un relecteur désigné sans verdict sur cette tête, et
        une demande de relecture de cette tête lui a été déposée. La demande
        peut être livrée ou réservée pour un tour : le siège reste dû tant
        qu'aucun verdict n'est rendu (#9887). Un verdict déjà rendu sur cette
        tête rend le dialogue actif (B #231383). Un message du relecteur à
        l'auteur sur ce lot **après** cette demande ouvre aussi le dialogue :
        l'avis de l'auteur reste actif (B impl-12 #51342), y compris quand le
        courrier n'est rattaché à aucun lot (B impl-12 #51353).

        Lecture locale au pilote Postgres : un stockage qui ne la sert pas
        (exécuteur médié) rend "", et l'avis reste actif."""
        return ""

    def questions_answered(self, sender: str, recipient: str,
                           ids: Sequence[int]) -> list[int]:
        """#9918 : parmi `ids` (numéros cités par le corps), les messages
        actifs que `recipient` a adressés à `sender` depuis
        `QUESTION_WINDOW_S` — le message de `sender` y répond.

        Une réponse est attendue : elle ne part jamais `--info`, sinon l'agent
        qui attend (hold) dort jusqu'à un autre réveil.
        Lecture locale au pilote Postgres : un stockage qui ne la sert pas
        rend [], et le marquage de l'expéditeur est gardé."""
        return []

    @abc.abstractmethod
    def unread_human(self, recipient: str, limit: int, *,
                     names: Sequence[str] | None = None) -> list[dict]:
        """L77/B13 : messages non remis d'un humain ACTIF, filtrés DANS la requête.

        Un humain (`payload.human`, ancien expéditeur `human:*`, ou nom
        déclaré de l'hôte dans `names`, None = aucun) ne doit pas rester
        invisible derrière plus de `UNREAD_LIMIT` non-lus ordinaires : le rang 2
        le sert avant la suite et la consigne en attente. Du plus ancien au
        plus récent.

        L77/B14 : les passifs (copie `cc`, accusé…) sont écartés par la
        requête, comme par `mail.passive_reason` — une copie humaine ne
        remplit pas la fenêtre devant un humain actif.
        """

    @abc.abstractmethod
    def unread_human_page(self, recipient: str, limit: int, *,
                          after_id: int | None = None,
                          names: Sequence[str] | None = None) -> list[dict]:
        """L77/B14 : les humains actifs d'APRÈS `after_id`, du plus ancien au
        plus récent.

        Le serveur médié borne chaque page à 200 et `unread_human` n'a pas de
        décalage : un préfixe de plus de 200 humains retenus (lots retenus)
        ne se franchit qu'avec un curseur. `after_id` est l'id du dernier
        message de la page précédente ; None lit depuis le début. Les passifs
        sont écartés comme dans `unread_human`.
        """

    @abc.abstractmethod
    def unread_mid_turn(self, recipient: str, limit: int, *,
                        include_human: bool = True) -> list[dict]:
        """L514/#885 : les messages non remis qu'une remise mi-tour peut
        livrer — verdict, arbitrage, message d'un humain, urgent
        (`mail.mid_turn`) —, du plus ancien au plus récent, sans s'arrêter
        aux `UNREAD_LIMIT` premiers non-lus : un verdict derrière plus de 200
        non-lus est vu au prochain point sûr, pas à la fin du tour.
        `include_human=False` (L77/B11) : les messages humains sont laissés à
        la file du tour résident."""

    @abc.abstractmethod
    def get(self, message_id: int) -> dict | None:
        """Un message par son id."""

    @abc.abstractmethod
    def mark_delivered(self, ids: Sequence[int]) -> int:
        """Marque remis ; rend le nombre de messages passés remis."""

    @abc.abstractmethod
    def withdraw(self, ids: Sequence[int], note: dict) -> list[int]:
        """L161c : retire des messages NON REMIS et sans réservation active
        (marqués remis sans être montrés, `note` dans `meta.retire`) ; rend
        les ids retirés. Un message déjà remis ou en cours de remise reste ;
        seuls les messages de CI d'`ameesh` (`payload.ci`) peuvent l'être."""

    @abc.abstractmethod
    def reserve(self, recipient: str, owner: str | None, epoch: int | None,
                token: str, *, ids: Sequence[int] | None = None, porteur: str,
                ttl_seconds: float, limit: int = 200,
                turn_id: str | None = None) -> list[dict]:
        """Réserve atomiquement des non-lus sans réservation active (le
        destinataire est verrouillé dans le registre, le bail (owner, epoch)
        contrôlé s'il est donné) ; rend les messages réservés sous `token`.

        `turn_id` (#2894) : le tour de l'exécuteur qui réserve sa consigne,
        écrit dans `meta.consigne.turn` (additif) pour relier la remise au
        document `ameesh-turn-context/1` ; absent pour une réservation de hook.

        #8552 : tant que le destinataire est la sonde nommée d'un retour
        `returning` prises fermées (`host_lifecycle.return_probe`, mode
        `returning`, `claims_open` faux), seuls les messages porteurs de
        `payload.vm_probe` sont réservables. Le courrier ordinaire reste non
        lu jusqu'à la réouverture des prises : la sonde ne tient aucun autre
        tour avant l'accusé `VM-PROBE-ACK` de son retour. Le prédicat se
        relit dans l'instruction même ; il disparaît dès que les prises
        rouvrent.
        """

    @abc.abstractmethod
    def deliver(self, recipient: str, owner: str | None, epoch: int | None,
                token: str, ids: Sequence[int]) -> list[int]:
        """Solde la réservation `token` (et elle seule), bail vivant exigé s'il
        est donné ; rend les ids passés remis."""

    @abc.abstractmethod
    def release(self, recipient: str, token: str, ids: Sequence[int]) -> int:
        """Annule la réservation `token` (rien n'a été montré)."""

    @abc.abstractmethod
    def requeue_interrupted(self, recipient: str, owner: str, epoch: int,
                            token: str, turn_id: str | None,
                            ids: Sequence[int], any_kind: bool = False) -> dict:
        """#7673 (contrat 1.4, E2c) : remet en attente les demandes d'un tour
        interrompu par le cœur.

        Garde de bail : la ligne du registre est verrouillée d'abord ; rien
        n'est écrit si un autre détenteur a pris le bail depuis l'epoch
        capturé (bail toujours `(owner, epoch)`, même échu, ou rendu par lui
        sans reprise : propriétaire nul et epoch suivant). Ensuite, dans une
        AUTRE instruction (instantané pris après le verrou), seules les
        demandes (`kind = 'request'`) de `ids` dont la consigne porte encore
        exactement `owner`/`epoch`/`token` (et `turn_id` s'il est donné), non
        retirées et sans réponse corrélée (`in_reply_to`), redeviennent non
        lues : remise effacée, consigne retirée, `deja_consigne` posé. Les
        autres natures, `pending_prompt` et le marqueur comptable ne sont
        jamais touchés. #10256 : `any_kind` vrai (tour achevé sans aucun
        jeton) étend la remise en attente à toutes les natures de `ids` ; à
        l'appelant de n'y mettre que les messages non passifs. Rend
        `{"guard": "held"|"released"|"refused"|"missing",
        "requeued": [...], "replied": [...]}`."""

    @abc.abstractmethod
    def unread_counts(self) -> dict[str, int]:
        """Nombre de messages non remis par destinataire."""

    @abc.abstractmethod
    def history(self, recipient: str, limit: int) -> list[dict]:
        """Derniers messages du destinataire, du plus récent au plus ancien."""

    @abc.abstractmethod
    def history_page(self, actor: str, *, peer: str | None = None,
                     after_id: int | None = None, limit: int = 100,
                     since_ts: float | None = None, until_ts: float | None = None,
                     kind: str | None = None) -> list[dict]:
        """Contrat public 1.2 (E2a) : page d'historique du périmètre de `actor`.

        Messages où `actor` est expéditeur OU destinataire, du plus ancien au
        plus récent par id, strictement après `after_id`. `peer` restreint à la
        conversation entre `actor` et cet agent (dans les deux sens). Les
        bornes `since_ts`/`until_ts` s'appliquent à la création ; `kind`
        filtre la nature. Rend au plus `limit + 1` lignes : la ligne
        surnuméraire prouve qu'une page suivante existe, l'appelant la retire.
        `limit` est borné à 200 par le pilote. Lecture seule, sans remise.
        """

    @abc.abstractmethod
    def pending_requests(self, recipient: str, owner: str, epoch: int, *,
                         sender: str | None = None, limit: int = 50) -> list[dict]:
        """Contrat public 1.3 (E2b) : demandes tenues par ce bail et ce tour.

        Demandes (`kind = 'request'`) encore sans réponse corrélée
        (`in_reply_to`), réservées comme consigne du tour courant
        (`meta.consigne.runner`/`epoch`/`turn`), avec un marqueur comptable
        (`spend_pending`) de ce destinataire portant le MÊME `turn_id`, et
        remises dans la fenêtre du marqueur (`delivered_at` nul ou postérieur
        à `spend_pending.created_at`). Le bail est revérifié dans la même
        requête (détenteur, epoch, échéance avec `clock_timestamp()`), et le
        marqueur reste l'autorité du tour. `sender` restreint à un expéditeur.
        Rend au plus `limit + 1` lignes, du plus ancien au plus récent par id :
        la ligne surnuméraire prouve une page suivante. Lecture seule."""

    @abc.abstractmethod
    def reply_target(self, request_id: int) -> dict | None:
        """#7672 : la demande à répondre et ses réponses corrélées, verrouillées.

        La ligne de la demande est lue `FOR SHARE` (un retrait attend la
        réponse) ; son marqueur comptable `spend_pending` est lu `FOR SHARE`
        dans la même transaction, donc il ne peut être ni effacé ni remplacé
        avant le commit de la réponse (B #7672 : le tour qui a autorisé la
        remise reste vivant jusqu'à l'écriture). Les réponses déjà corrélées
        sont lues sous le même verrou. Rend
        `{request: {...}, replies: [...]}` ou None si la demande n'existe pas ;
        `request.marker_present` et les champs `marker_*` décrivent le
        marqueur verrouillé. Aucune règle d'autorisation ici : l'appelant
        contrôle le bail, le destinataire et le tour, puis écrit la réponse
        dans la transaction."""

    @abc.abstractmethod
    def staging_emission(self, recipient: str, sender: str, key: str) -> int | None:
        """#4180 : id du signal staging de cette clé, sans fenêtre historique.

        Le destinataire, l'expéditeur et la clé sont filtrés avant la borne.
        None prouve l'absence ; une erreur de lecture doit se propager.
        """

    @abc.abstractmethod
    def review_requests(self, recipient: str, lot: str, *,
                        for_update: bool = False) -> list[dict]:
        """#2504 : les demandes de relecture (`kind = 'request'`) du
        destinataire liées à ce lot, du plus récent au plus ancien.

        Le filtre (destinataire, nature, lot) est fait DANS la requête : un
        `history` borne avant de filtrer, donc une demande ancienne du même lot
        sortait de la fenêtre et une re-désignation renvoyait un doublon.

        `for_update` (#7891) exige une transaction ouverte et verrouille le
        destinataire puis ses messages, comme leur réservation/remise. Le
        regel peut décider atomiquement de remplacer une demande non lue ;
        les messages sont alors verrouillés et rendus par id croissant."""

    @abc.abstractmethod
    def delivered_for_lot(self, recipient: str, lot: str, limit: int) -> list[dict]:
        """Messages déjà remis d'un lot, du plus récent au plus ancien, bornés
        par `limit`. Filtre destinataire ET lot dans la requête, sans fenêtre
        de temps : un verdict ancien reste lisible dans le brief de son lot.
        Non admis en mode médié (contrat fermé) : l'appelant garde les non-lus."""

    @abc.abstractmethod
    def pending_recipients(self) -> list[str]:
        """Destinataires qui ont du courrier non remis, hors boîtes d'agents en
        mode `externe` (#6424 : aucune session d'exécuteur ne les solde)."""

    @abc.abstractmethod
    def pending_recipients_sorted(self) -> list[str]:
        """Destinataires qui ont du courrier non remis, par ordre de nom
        (`export-v0` : retour arrière, toutes les boîtes — ce n'est pas un
        décompte, #6424)."""

    @abc.abstractmethod
    def unread_total(self) -> int:
        """Nombre de messages non remis, hors boîtes d'agents en mode `externe`
        (#6424 ; `doctor`)."""

    def close_for_retired(self, recipient: str, note: dict) -> list[dict]:
        """#8113 : ferme le courrier EN ATTENTE de `recipient` au moment de son
        retrait, dans la transaction qui pose `retired_at`.

        Les messages non remis (hors demande de décision, qui attend un
        humain, et hors boîte `externe`, qui est une session humaine) passent
        remis, `status = 'delivered'`, avec `note` sous `meta.retired`.
        L'appelant fait le retrait sous le verrou de la ligne du registre : un
        dépôt concurrent attend puis voit `retired_at` et refuse, donc rien ne
        se glisse après la fermeture. Rend une ligne par message fermé : `id`,
        `sender`, `kind`, `work_item_id`, `created_ts`, `excerpt`.

        Lecture locale au pilote Postgres : un stockage qui ne la sert pas
        (exécuteur médié) rend `[]` ; le retrait n'y ferme pas le courrier.

        Le `note` reçu fixe l'instant du lot (`at`, l'heure de la transaction) :
        toutes les lignes d'une même fermeture le partagent, et c'est lui qui
        groupe le retour."""
        return []

    def returns_pending(self, agent: str | None = None,
                        limit: int = 500) -> list[dict]:
        """#8113 : le courrier clos au retrait dont le retour n'est pas encore
        remis — la file durable du retour, écrite dans la transaction du
        retrait (`meta.retired`), soldée par `meta.retired.notified`.

        Rend une ligne par message non encore rendu (`id`, `recipient`,
        `sender`, `kind`, `work_item_id`, `created_ts`, `excerpt`,
        `closed_ts` = instant du lot de fermeture, `retired_by`,
        `retired_reason`), du plus ancien lot au plus récent. `agent`
        restreint la lecture au retiré nommé ; `limit` borne la passe. Un
        stockage médié qui ne la sert pas rend `[]`."""
        return []

    def mark_returned(self, ids: Sequence[int], note: dict) -> int:
        """#8113 : marque des messages d'un lot de retour comme rendus
        (`meta.retired.notified = note`) ; rend le nombre de lignes marquées.

        Le retour est dit rendu quand chaque expéditeur vivant a son avis et
        que les injoignables ont leur relais au pilote. Appelée seulement
        après un envoi réussi : une erreur laisse la ligne en file, et un
        rejeu la reprend sous la même clé d'idempotence (jamais de doublon)."""
        return 0

    @abc.abstractmethod
    def dead_letters(self) -> list[dict]:
        """Courrier en souffrance : non remis, dont le destinataire est absent du
        registre ou arrêté, jamais un agent en mode `externe` (#6424). Une ligne
        par (destinataire, expéditeur) : `recipient`, `sender`, `n`, `oldest_ts`,
        `newest_ts`, `unknown`."""

    @abc.abstractmethod
    def forward(self, old: str, new: str, by: str) -> list[dict]:
        """Re-livre à `new`, en UNE transaction, les messages non remis de `old`
        (hors réservation active) : une copie garde expéditeur, corps, nature,
        charge, lot, hôte et date d'origine (`meta.forwarded_from` : agent,
        message, auteur du renvoi ; la signature, qui couvre le destinataire,
        ne suit pas) ; l'original passe remis, renvoi noté (`meta.forwarded`).
        Rend une ligne par message renvoyé : `original_id`, `new_id`,
        `sender`, `kind`, `work_item_id`, `created_ts`.

        L976 : la décision est prise DANS cette transaction, sous le verrou
        advisory par nom (`registry.NAME_LOCK_*`, partagé avec tous les chemins
        de création d'une ligne du registre) puis sous les lignes du registre
        de `old` et `new` (`FOR UPDATE`, par ordre de nom), leur statut relu
        après l'attente éventuelle : `old` relancé, `new` absent ou arrêté
        lèvent `MailboxRefused`. Une relance, un arrêt ou une INSCRIPTION
        concurrente de `old` (nom absent : aucune ligne à verrouiller) ne peut
        plus se glisser entre la lecture et la copie (relectures codex3, B1
        puis B1 résiduel)."""

    @abc.abstractmethod
    def expire_dead_letters(self, recipient: str, note: dict, before_ts: float,
                            dry_run: bool = False) -> list[dict]:
        """L976 : expire le courrier en souffrance de `recipient` — non remis,
        reçu avant `before_ts`, sans réservation active, hors demande de
        décision (L124) — à condition qu'il soit TOUJOURS une boîte morte
        (absent du registre ou arrêté) : marqué remis, `note` dans
        `meta.expired`. Un destinataire relancé entre la lecture et l'écriture
        garde son courrier. Rend une ligne par message expiré : `id`, `sender`,
        `kind`, `created_ts` ; `dry_run` : ceux qui le seraient, rien n'est
        écrit.

        L976 : le statut est relu SOUS LE VERROU — verrou advisory par nom
        (`registry.NAME_LOCK_*`, partagé avec tous les chemins de création)
        pris dans une instruction à part AVANT la décision, puis verrou de la
        ligne du registre (`FOR SHARE`) quand elle existe — donc après
        l'attente éventuelle sur une relance en cours : le courrier d'un vivant
        n'est jamais expiré. L'inscription concurrente d'un nom ABSENT (aucune
        ligne à verrouiller) prend le même verrou advisory : elle attend, ou sa
        ligne est vue par la lecture suivante (relectures codex3, B1 puis B1
        résiduel). `dry_run` : lecture seule, sans verrou."""

    @abc.abstractmethod
    def human_messages(self, *, since_ts: float, humans: Sequence[str],
                       limit: int) -> list[dict]:
        """L130 : les messages d'humains déposés depuis `since_ts`, du plus
        ancien au plus récent (les `limit` plus récents) : expéditeur
        `human:<id>`, marqué humain à l'envoi (`payload.human`), nommé dans
        `humans` (humains déclarés), ou chat du propriétaire (`chat-…` inscrit
        `externe`). Sans les accusés (`payload.ack`), les copies
        (`payload.cc`) ni les demandes de décision. Colonnes : `id`, `sender`,
        `recipient`, `body`, `kind`, `payload`, `work_item_id`, `lot_id` (le
        lot existant que désigne `work_item_id`, sinon NULL), `created_ts`.
        Lecture seule."""


# --------------------------------------------------------------------------
# réveil des exécuteurs (LISTEN/NOTIFY en Postgres)
# --------------------------------------------------------------------------

class Subscription(Protocol):
    """Abonnement ouvert par `Wakeups.subscribe` (une connexion dédiée en
    Postgres). `wait` et `close` peuvent être appelés depuis deux fils
    différents : `close` interrompt l'abonnement d'un exécuteur qui s'arrête."""

    def wait(self, timeout: float) -> dict | None:
        """Attend un signal au plus `timeout` secondes. Rend
        `{"channel", "payload"}` pour un signal, None si le délai s'écoule
        (l'appelant sonde alors l'état), ou `{"event": "down", "error"}` si
        l'abonnement est rompu (l'appelant le ferme et se réabonne)."""

    def close(self) -> None:
        """Ferme l'abonnement (idempotent, ne lève pas)."""


class Wakeups(Domain):
    """Signaux de réveil, par canal : le dépôt d'un message (`agent_mail`) et
    les changements de bail ou de statut (`agent_lease`) en émettent (en
    Postgres : des triggers, migration 0001). Un signal n'est qu'un réveil :
    l'état fait foi dans les tables, relu après chaque réveil ou délai. Sans
    réveil (`subscribe` rend None), l'exécuteur se replie sur le sondage."""

    @abc.abstractmethod
    def subscribe(self, channels: Sequence[str]) -> Subscription | None:
        """Ouvre un abonnement à ces canaux ; None si le pilote ne sait pas
        réveiller (ou si l'abonnement n'a pas pu s'ouvrir)."""

    @abc.abstractmethod
    def notify(self, channel: str, payload: str) -> None:
        """Émet un signal sur `channel` (diagnostic de bout en bout, `doctor`)."""


# --------------------------------------------------------------------------
# autorité : clés des agents, approbations signées, nonces consommés
# --------------------------------------------------------------------------

class Keys(Domain):
    """Clés publiques Ed25519 des agents (colonnes de `agent_registry`) et
    des humains (`key_holders`, #330), lues ensemble dans la vue `mesh_keys`."""

    @abc.abstractmethod
    def info(self, agent: str) -> dict | None:
        """Clé, empreinte, rôle et dates de l'agent, ou None."""

    @abc.abstractmethod
    def register(self, agent: str, public_key: str, fingerprint: str, role: str,
                 note: str | None) -> bool:
        """Enregistre la clé publique (base64) ; faux si l'agent est inconnu."""

    @abc.abstractmethod
    def register_human(self, name: str, human: str, public_key: str, fingerprint: str,
                       role: str, *, replace: bool = False) -> str:
        """Enregistre la clé d'un humain sous `name`, hors du registre des
        agents (`key_holders`, #330) : `created` ; `exists` si le détenteur
        existe déjà (sans `replace`) ; `agent` si un agent porte ce nom.
        `replace` (geste du propriétaire, #326 r1) remplace la clé, même
        révoquée : `replaced` ; la base le refuse hors du rôle propriétaire.
        Les règles sont celles de la base (0364) : une erreur de la base
        remonte telle quelle. La ligne de contournement du 12/10 (`smichea`)
        quitte le registre."""

    @abc.abstractmethod
    def revoke(self, agent: str) -> bool:
        """Révoque la clé active ; faux s'il n'y en avait pas."""

    @abc.abstractmethod
    def owner_registrations(self, since: float) -> list[dict]:
        """Clés owner enregistrées ou remplacées (#326 r2-r3), lues dans le
        journal `key_events`, qu'aucune révocation n'efface : par le geste du
        propriétaire, depuis `since` ; sans ce geste, tant que le propriétaire
        ne les a pas confirmées (`confirm`). id, name, holder, event,
        fingerprint, db_user, owner_gesture, at_ts."""

    @abc.abstractmethod
    def confirm(self, name: str) -> int:
        """Le propriétaire confirme les enregistrements de la clé de `name`
        (#326 r3) : un événement `confirmed`, que la base refuse hors de son
        geste (rôle propriétaire) ; rend son id, 0 sans clé de ce nom."""

    @abc.abstractmethod
    def registered(self) -> list[dict]:
        """Détenteurs d'une clé publique (révoquée comprise), par nom : name,
        holder (`human` ou `agent`), public_key_fingerprint, key_role,
        key_updated_ts, key_revoked_ts."""


class Approvals(Domain):
    """Approbations Ed25519 (`mesh_approvals`) et leur consommation unique."""

    @abc.abstractmethod
    def create(self, *, approver: str, action: str, artifact_kind: str,
               artifact_hash: str, decision: str, nonce: str, signed_payload: str,
               signature: str, signature_key: str, created_us: int, expires_us: int,
               meta: dict | None) -> int:
        """Enregistre une approbation signée ; rend son id."""

    @abc.abstractmethod
    def recent(self, *, action: str | None, artifact_hash: str | None,
               limit: int, proof_only: bool = False) -> list[dict]:
        """Approvals newest first; proof_only exposes consumed decision proofs only."""

    def decision_signatures(self, *, since_ts: float, until_ts: float) -> list[dict]:
        """#7631 : approbations de décision consommées par une décision dans
        [since, until[ (meta comprise, `key_is_owner`)."""
        raise NotImplementedError

    @abc.abstractmethod
    def get(self, approval_id: int) -> dict | None:
        """L'approbation `approval_id`, meta compris, ou None."""

    @abc.abstractmethod
    def candidates(self, action: str, artifact_hash: str, decision: str) -> list[dict]:
        """Les 20 dernières approbations pour (action, empreinte, décision)."""

    @abc.abstractmethod
    def consume(self, approval_id: int, by: str) -> bool:
        """Consomme l'approbation une seule fois, par (approver, nonce) :
        faux si ce nonce était déjà consommé."""

    @abc.abstractmethod
    def merge_meta(self, approval_id: int, values: dict) -> dict | None:
        """Fusionne `values` dans le meta de l'approbation et rend le meta
        résultant ; None si elle n'existe plus.

        Le meta n'est pas couvert par `signed_payload` : cette écriture ne
        change ni la preuve ni sa validité, elle garde un contexte de lecture
        (par exemple le harnais courant divergent, #5759)."""


class Nonces(Domain):
    """Registre des nonces consommés (`mesh_consumed_nonces`)."""

    @abc.abstractmethod
    def state(self, approver: str, nonce: str) -> dict | None:
        """La consommation de (approver, nonce) — consumed_by, consumed_ts — ou None."""

    @abc.abstractmethod
    def consume(self, approver: str, nonce: str, *, by: str, challenge: str,
                authenticator_id: int | None, exp: int, iat: int, clock_skew: int) -> bool:
        """Consomme (approver, nonce) une seule fois, en UNE transaction :
        authentificateur (s'il est donné) lu sous verrou partagé, puis
        échéances signées recontrôlées à l'heure réelle de la base APRÈS ce
        dernier verrou, décision par insertion sur la clé (approver, nonce),
        échéances recontrôlées après elle. Faux si déjà consommé ou
        authentificateur révoqué ; échéance dépassée : erreur de base
        (`ameesh_echeance [expired|iat_future]`), rien n'est consommé."""


# --------------------------------------------------------------------------
# lots (`work_items`, `work_item_events`)
# --------------------------------------------------------------------------

class PendingLot(RuntimeError):
    """#540 : `assign(…, take=True)` refusé : l'agent a déjà le lot non
    démarré `lot` (lu sous son verrou) ; rien n'est écrit."""

    def __init__(self, lot: int):
        super().__init__("lot #%d not started" % lot)
        self.lot = lot


class FootprintOverlap(RuntimeError):
    """#4173 : l'attribution d'un lot qui n'occupait pas encore son empreinte
    est refusée — elle chevauche celle d'un lot occupant du même dépôt
    (`overlaps` : lignes de `work_footprints.overlapping`) ; rien n'est écrit."""

    def __init__(self, overlaps: list):
        self.overlaps = list(overlaps)
        super().__init__("footprint overlaps lot(s) %s" % ", ".join(
            "#%d" % int(i) for i in sorted({int(r["id"]) for r in self.overlaps})))


class RepositoryCapReached(FootprintOverlap):
    """#4818 : l'attribution d'un lot libre est refusée — son dépôt a atteint
    son plafond de lots en vol (`max_in_flight` de sa politique) ; rien n'est
    écrit. Sous-classe de `FootprintOverlap` : les chemins qui la rattrapent
    rendent le lot à la file au lieu d'échouer, sans liste de chemins."""

    def __init__(self, cap: int, in_flight: int):
        self.cap, self.in_flight = int(cap), int(in_flight)
        self.overlaps = []
        RuntimeError.__init__(self, "repository in-flight cap reached (%d/%d)"
                              % (self.in_flight, self.cap))


class ExternalExecutorUnavailable(RuntimeError):
    """#6091 : la déclaration `system:…` a été retirée (ou a disparu) entre la
    lecture et l'écriture de la réservation. Le contrôle actif et l'écriture
    sont sérialisés avec `retire` par un verrou de ligne ; ce refus dit que le
    retrait a gagné la course et que **rien n'a été écrit**."""

    def __init__(self, name: str):
        self.name = str(name)
        super().__init__("external executor %s is retired or unknown" % self.name)


class BasketEstimateRequired(RuntimeError):
    """#4117 : `backlog_basket_add` allait OUVRIR un panier pour un agent sans
    estimation ni référence publiée ; `backlog.add` le traduit en
    `estimates.EstimateError` (L157). Rien n'est écrit (la transaction du
    panier est annulée). Levée seulement à l'ouverture : une ligne ajoutée à
    un panier déjà ouvert ne crée aucun lot et n'exige pas d'estimation."""


class ReservationContention(RuntimeError):
    """L122, #478 : le budget de réessais d'une réservation automatique est
    épuisé — le prochain numéro libre n'a pas pu être réservé à temps sous la
    contention. L'appelant (`ameesh.work`) la rend en `WorkError` lisible
    (« reservation contention, retry »), jamais en DbError brute. Levée
    seulement quand `number` est absent : un numéro explicite déjà pris garde
    la DbError de l'index."""


class GuestDrainDeferred(Exception):
    """#8553 : un job invité (offload) tient encore un bail vivant sur l'hôte ;
    le drain est différé et le marqueur « drain en attente » refuse toute
    nouvelle admission. Ni une `DbError` ni une `RuntimeError` : une panne de
    base reste une panne, un retrait différé est un refus temporaire."""


class WorkItems(Domain):
    """Lots et journal de leurs transitions (ledger de reprise)."""

    @abc.abstractmethod
    def sync_validations(self) -> list[dict]:
        """#6257: retry qa gates after committed verdicts; report per-lot failures."""

    @abc.abstractmethod
    def set_app(self, item_id: int, app: str, *, actor: str,
                if_empty: bool = False, assignee: str | None = None) -> dict | None:
        """L118c: journaled project correction, atomically with its old value."""

    @abc.abstractmethod
    def set_type(self, item_id: int, type: str, *, current: str, actor: str) -> dict | None:
        """#2954: journaled lot type correction, if the lot still carries
        `current` (compare-and-set, no lost concurrent correction)."""

    @abc.abstractmethod
    def set_priority(self, item_id: int, priority: int, *, current: int | None,
                     reason: str, actor: str) -> dict | None:
        """#3370: journaled priority correction, if the lot still carries
        `current` (compare-and-set, NULL included, no lost concurrent
        correction)."""

    @abc.abstractmethod
    def set_title(self, item_id: int, title: str, *, current: str, reason: str,
                  actor: str, assignee: str | None = None) -> dict | None:
        """#9954: journaled title correction, if the lot still carries
        `current` (compare-and-set). The journal note never names a title;
        the previous one is kept in the event's `evidence`
        (`title-correction/1`), which the journal readers do not return.
        `assignee`: the write also requires the lot to be still open and
        assigned to it (the assignee's right, re-read under the row lock)."""

    @abc.abstractmethod
    def without_project(self) -> list[dict]:
        """L118c: open lots with empty app, once per id, including waiting_human."""

    @abc.abstractmethod
    def creator(self, item_id: int) -> str:
        """Actor of the first journal entry, without truncating long journals."""

    @abc.abstractmethod
    def add(self, *, type: str, source: str, app: str, title: str, body: str,  # noqa: A002
            issue_ref: str | None, workstream: str | None, assignee: str | None,
            budget_usd: float | None, note: str, actor: str,
            package_id: str | None = None, package_parent: str | None = None,
            branch: str | None = None, branch_target: str | None = None,
            priority: int | None = None, estimate_minutes: int | None = None,
            estimate_source: str | None = None, change_size: str | None = None,
            estimate_kind: str | None = None, estimate_p80: int | None = None,
            estimate_metric: str | None = None,
            estimate_delay: int | None = None,
            estimate_delay_p80: int | None = None,
            module_estimate: dict | None = None,
            queued_note: str | None = None, forced_note: str | None = None,
            mark_item_id: int | None = None, mark_note: str = "",
            parent_lot: int | None = None, unique_execution: bool = False,
            unique_ref: str | None = None,
            external_executor: str | None = None,
            footprint: list | None = None, footprint_unknown: bool = False,
            open_cap: dict | None = None) -> dict:
        """#11708 : `open_cap` (`open_lots_cap.resolve`) est la garde du plafond
        de lots ouverts du projet, relue sous son verrou dans la transaction de
        l'INSERT (`OpenLotsCapExceeded`, rien n'est écrit) ; son exception est
        journalisée sur le lot créé.

        #4173 : `footprint`, l'empreinte d'intake écrite avec le lot ; un lot
        créé attribué dont elle chevauche celle d'un lot en cours du même dépôt
        lève `FootprintOverlap` (rien n'est écrit). #4818 : avec
        `footprint_unknown` (analyse d'impact inconnue), la politique du dépôt
        est lue sous le verrou de la garde et le marqueur `.` posé si elle vaut
        `repository` ; le lot rendu porte `footprint_policy`.

        Crée le lot en `intake` (rattaché à une fiche WorkPackage si
        `package_id`, L29 ; avec sa branche si `branch`, L118 ; sa priorité
        si `priority`, L130 ; avec sa durée estimée et sa ligne d'historique
        si `estimate_minutes`, L157 ; avec la taille déclarée du changement
        si `change_size`, L157b) et sa première ligne de journal ; rend le
        lot. #540 : avec `queued_note`, un `assignee` qui a déjà un lot
        ouvert qui l'occupe (L165b : non démarré, ni en attente d'un autre,
        ni prévu après aujourd'hui) ne le reçoit pas : le lot va
        dans la file d'équipe (sans assigné), journalisé par `queued_note`
        (`{lot}` : le lot déjà en attente), rendu avec `queued_behind`.
        Avec `forced_note` aussi (`--force` motivé) : l'agent le reçoit quand
        même, journalisé par `forced_note`, rendu avec `forced_behind`.
        Contrôle et écriture sous le verrou de transaction de l'agent.

        `mark_note`, si non vide, est écrit au journal de `mark_item_id` dans
        la **même** transaction (L539 : la marque d'idempotence du lot de
        relecture ne peut pas survivre seule à l'échec de l'autre écriture) ;
        `{lot}` y est remplacé par l'identifiant du lot créé. La ligne
        `mark_item_id` est verrouillée avant l'insertion et `issue_ref` y est
        relue sous ce verrou : deux créations concurrentes de la même
        référence ne peuvent pas aboutir toutes les deux (revue #544 r2).

        `parent_lot` (#1193): the explicit parent of a suite lot, linked in the
        **same** transaction — a blocking edge if the parent is still open, a
        journal trace if it is already finished, everything rolled back if it
        is unknown.

        `unique_execution` (#2954): with an `issue_ref`, take a transaction
        advisory lock on the reference and refuse the creation (`DbError`) when
        any lot, whatever its state, already carries it. Two hosts creating the
        incident of the same run serialize: the second sees the first and the
        caller re-reads the winner. #3607 : the re-read covers the exact
        `source` too, not only `issue_ref` — the identity of an execution is
        also carried there (`ci-incident:<repo>:<run>`), and the ticket sync may
        have moved the winner's `issue_ref` to its mirror ticket between the
        lock wait and the re-read. Off by default: several lots may legitimately
        share a reference except where the identity is one per execution.

        `unique_ref` (#6090) : clé d'idempotence durable fournie par
        l'appelant. Sous un verrou consultatif propre à la clé, le lot qui la
        porte déjà est relu **quel que soit son état** et rendu marqué
        `existing` : la seconde création ne lève pas et n'écrit rien. Le
        premier créateur gagne ; la clé est globale au mesh et comparée
        exactement (opaque, à la casse près).

        `external_executor` (#3447) : le lot est créé réservé à un exécutant
        externe déclaré (agent `externe` avec responsable humain, ou humain),
        **sans** `assignee` ; la prise automatique L165 ne le prend pas. Le
        champ ne se propage pas au sous-lot (`parent_lot`) : la part d'un
        agent reste assignable.

        L'ordre des verrous est commun avec `assign` (#540, revue R1 delta) :
        les lignes de lots d'abord (`mark_item_id` et `parent_lot`, par
        identifiant croissant), le verrou d'agent ensuite."""

    @abc.abstractmethod
    def set_estimate(self, item_id: int, minutes: int, *, source: str | None,
                     actor: str) -> dict | None:
        """L157 : pose l'estimation en vigueur d'un lot non terminé, avec sa
        ligne d'historique (sans journal ni `updated_at`, comme une date
        prévue) ; None si introuvable ou terminé."""

    @abc.abstractmethod
    def clear_estimate(self, item_id: int, *, source: str, actor: str) -> dict:
        """#9899 : efface l'estimation en vigueur d'un lot non terminé quand sa
        source correspond exactement et que son auteur n'est pas humain (ni
        vide) ; écrit la ligne d'historique `kind = 'clear'` avec l'ancienne
        estimation. Rend un dict `status` : `cleared`, `missing`, `finished`,
        `none`, `human`, `module` ou `source` ; seul `cleared` écrit."""

    @abc.abstractmethod
    def estimates(self, item_id: int) -> list[dict]:
        """L157 : l'historique des estimations d'un lot (`minutes`, `source`,
        `estimated_by`, `kind`, `p80_minutes`, `metric`, `level`, `group_key`,
        `samples`, `at_ts`), de la plus ancienne à la plus récente. #9775 :
        `kind` distingue l'estimation humaine de celle du module, qui porte en
        plus son p80 et sa grandeur ; #10181 : et son groupe du repli (nul sur
        les lignes d'avant).
        #9899 : une ligne `kind = 'clear'` a `minutes` NULL et garde
        `previous_minutes`, `previous_source`, `previous_by`,
        `previous_at_ts`. #10185 : une ligne du module porte aussi son délai
        (`delay_minutes`, `delay_p80_minutes`), distinct de son effort ; une
        ligne écrite sans délai laisse le lot non daté."""

    @abc.abstractmethod
    def module_estimates(self, item_ids) -> list[dict]:
        """#10185 : la dernière estimation `kind = 'module'` de chaque lot
        demandé — `work_item_id`, `minutes`, `p80_minutes`, `metric` — et le
        délai qu'elle porte (`delay_minutes`, `delay_p80_minutes`), en une
        lecture. Seule cette dernière ligne fait foi : un délai absent n'est
        jamais repris d'une ligne antérieure (après une réassignation, c'était
        celui de l'ancien assigné). Les lots sans ligne du module sont
        absents. Sert aux dates (`lot_schedule`, `versions`) : le délai du
        module, jamais son effort, date un lot."""

    @abc.abstractmethod
    def record_module_estimate(self, item_id: int, *, minutes: int, p80: int | None,
                               metric: str | None, delay: int | None = None,
                               delay_p80: int | None = None, level: str | None = None,
                               group_key: str | None = None,
                               samples: int | None = None) -> dict | None:
        """#9775 : écrit l'estimation du module et, si le lot n'a aucune
        estimation en vigueur, la pose comme telle. Une estimation humaine
        n'est jamais écrasée ; None si le lot est terminé. #10185 : `delay` /
        `delay_p80` portent le délai (demande → livraison), distinct de
        l'effort `minutes`. #10181 : `level`, `group_key` et `samples` gardent
        le groupe du repli retenu pour l'effort (nuls pour un appelant
        d'avant)."""

    @abc.abstractmethod
    def mark_started(self, agent: str, item_ids, note: str) -> list[int]:
        """L157 : premier tour de `agent` sur ces lots — ceux qui lui sont
        assignés, ouverts et sans début mesuré, reçoivent `started_at`
        (journalisé) ; rend leurs ids."""

    @abc.abstractmethod
    def estimate_history(self, *, app: str | None, limit: int) -> list[dict]:
        """L157 : les lots livrés, les plus récents d'abord, avec début mesuré,
        fusion, estimation en vigueur au début (`late` si posée après),
        auteur, source et nombre d'estimations ; `title`/`body` pour les lots
        similaires (#9772)."""

    @abc.abstractmethod
    def publish_reference(self, body: dict, *, actor: str) -> dict:
        """L157b : publie une table de référence des durées (schéma
        `ameesh-estimate-reference/1`, `/2` depuis #9774) ; rend `{id,
        published_by, published_ts}`."""

    @abc.abstractmethod
    def reference(self) -> dict | None:
        """L157b : la table de référence en vigueur, la dernière publiée
        (`{id, published_by, published_ts, body}`), ou None."""

    @abc.abstractmethod
    def measure_candidates(self, *, ids: Sequence[int] | None, retry_diff_s: float,
                           since_s: float | None, limit: int) -> list[dict]:
        """L157c: delivered lots with a measured start and no measure yet, or
        measured without a diff (or without CI though the lot has a branch)
        and merged less than `retry_diff_s` ago (a repository holding the
        merge commit may show up, `gh` may answer); `since_s`: merged
        less than this ago only (None: any age). `ids`: only these lots,
        measured or not, of any age. Rows: `{id, state, assignee, branch,
        branch_target, change_size, started_ts, merged_ts, merge_sha, measured,
        has_diff, has_ci}`."""

    @abc.abstractmethod
    def save_measure(self, item_id: int, measure: dict) -> dict:
        """L157c: writes (or replaces) the measure of a delivered lot; a
        measure without diff keeps the diff already stored, one without CI
        keeps the phases already stored with a known CI. Returns it.
        `agent_source` (#796) says where `agent_minutes` comes from: 'turns'
        (the attributed turns) or 'states' (the state timeline)."""

    @abc.abstractmethod
    def measure(self, item_id: int) -> dict | None:
        """L157c: the measure of a lot (phases, diff), or None."""

    @abc.abstractmethod
    def measures(self, item_ids: Sequence[int]) -> list[dict]:
        """#9773 : les mesures de ces lots en une lecture (mêmes colonnes que
        `measure`), pour le corpus du moteur d'estimation. Les lots sans mesure
        sont absents ; liste vide sans identifiant."""
        raise NotImplementedError

    @abc.abstractmethod
    def turn_spans(self, item_id: int) -> list[dict]:
        """#796 : les tours du grand livre attribués à ce lot, dans l'ordre du
        début : `{start_ts, end_ts, turn_id}` (epoch ; `end_ts` = écriture de la
        ligne). `start_ts` = `turn_resources.started_at` quand le tour y est
        relié (le tour a pris la main), sinon `turn_costs.started_at` (le
        marqueur, posé avant le lancement) ; None si aucun des deux n'est connu
        (ligne d'avant 0423), et le tour est alors omis. Liste vide = aucun tour
        attribué, donc temps d'agent inconnu par les tours."""

    @abc.abstractmethod
    def set_branch(self, item_id: int, branch: str | None, target: str | None, *,
                   note: str, actor: str) -> dict | None:
        """L118 : pose la branche et la cible d'un lot ouvert (journalisé) ;
        None si le lot n'est plus ouvert."""

    @abc.abstractmethod
    def attach_implicit_branch(self, item_id: int, branch: str, *, detached_prefix: str,
                               note: str, actor: str) -> dict | None:
        """#2102 : pose la branche implicite (L118b) d'un lot ouvert, sans
        cible, avec une ligne de journal, seulement s'il n'a pas de branche et
        qu'aucune ligne de son journal ne commence par `detached_prefix`
        (détachement), vérifiés sous le verrou de la ligne du lot ; None sinon."""

    @abc.abstractmethod
    def detach_branch(self, item_id: int, expected: str | None, *, note: str,
                      actor: str) -> dict | None:
        """#2102 : retire la branche (et la cible, le dernier commit vu) d'un
        lot ouvert, avec une ligne de journal, seulement si sa branche est
        encore `expected` (None : aucune), vérifié sous le verrou de la ligne
        du lot ; None sinon (lot fermé, ou branche changée entre-temps)."""

    @abc.abstractmethod
    def reserve_migration(self, item_id: int, repo: str | None, number: int | None,
                          floor: int, *, note: str, actor: str, issue_ref: str | None,
                          release: bool = False,
                          release_number: int | None = None,
                          target_branch: str | None = None) -> dict | None:
        """L122, #443, #2481 : réserve un numéro de migration du dépôt `repo`
        au lot ouvert (journalisé) : `number` s'il est donné, sinon le prochain
        libre de ce dépôt, au moins `floor`. Avec `target_branch` (#10900), le
        prochain libre est le plus petit numéro libre au-dessus de `floor`
        parmi les réservations actives de cette cible (même source que la
        porte `migration-gap`), `floor` étant la tête de cible + 1 ; sans lui,
        l'ancien calcul global du dépôt est conservé. Un lot garde ses réservations
        précédentes : `number` s'ajoute à la liste (`migrations`), il ne
        remplace plus le numéro courant. L'unicité (dépôt, numéro) est celle
        des index uniques : deux réservations simultanées ne prennent jamais
        le même numéro ; la perdante réessaie avec une attente aléatoire
        croissante, dans un budget de temps (#478). `note` peut citer
        `%(number)04d` pour une réservation ou une libération d'UN numéro ; une
        libération totale nomme elle-même l'ensemble des numéros (un gabarit
        y rend la liste, jamais le sentinelle 0). None si le lot n'est plus
        ouvert, ou si `issue_ref` —
        la référence lue par l'appelant — a changé entre-temps (#1830 : NULL
        et chaîne vide confondus) ; DbError si `number` est pris par un autre
        lot ; `ReservationContention` si le budget du prochain libre est
        épuisé. `release` libère toutes les réservations du lot, ou seulement
        `release_number` s'il est donné, sans condition sur la référence.
        Les colonnes scalaires (`migration`, `migration_repo`) restent la
        réservation principale et `migrations` porte la liste complète."""

    @abc.abstractmethod
    def transfer_migration(self, item_id: int, repo: str, number: int, *, note: str,
                           actor: str, issue_ref: str | None,
                           on_transfer=None, context: str = "", wave=(),
                           dry_run: bool = False) -> dict:
        """#10724, #10865 : transfère au lot validé `item_id` le numéro legacy
        `number` de `repo` tenu par un lot non prêt (absent de la file de
        fusion), quelle que soit sa priorité (#10854 : ou par un lot de `wave`,
        en file du même train, renuméroté à sa propre composition), sous le
        verrou du dépôt et dans une transaction (journal des deux lots,
        `on_transfer(tx, holder, member)` dans la transaction). `dry_run=True`
        (#10879) : mêmes validations et refus, aucune écriture ; un transfert
        possible rend `{"would_transfer": True, "holder": holder}`. Rend
        `{"row", "holder"}`, ou `{"refused", "holder"}` sans écriture."""

    @abc.abstractmethod
    def migration_holder(self, number: int, repo: str) -> dict | None:
        """L122 : le lot (id, titre, état) qui a réservé ce numéro du dépôt."""

    @abc.abstractmethod
    def record_landed_migration(self, item_id: int, number: int, repo: str, *,
                                note: str, actor: str) -> dict | None:
        """#1567 : enregistre (ou corrige) le numéro atterri d'un lot déjà
        fusionné ou promu, journalisé dans la même transaction ; None si le lot
        n'est pas dans un état terminal. La réservation n'est pas touchée."""

    @abc.abstractmethod
    def landed_slot(self, item_id: int) -> dict | None:
        """#4100 : le créneau `default` atterri du lot (`number`, `repo`), ou None."""

    @abc.abstractmethod
    def release_landed_slot(self, item_id: int, number: int, repo: str, *,
                            note: str, actor: str) -> dict | None:
        """#4100 : relâche le créneau atterri `number` d'un lot fusionné ou
        promu (numéro absent de la cible, aucun numéro posé sûr), journalisé
        dans la même transaction ; None si le lot n'est pas terminal."""

    @abc.abstractmethod
    def migration_landed_holder(self, number: int, repo: str) -> dict | None:
        """#1567 : le lot (id, titre, état) qui nomme déjà ce numéro atterri."""

    @abc.abstractmethod
    def record_resolution(self, item_id: int, other_id: int, *, commit: str, lot_tip: str,
                          other_tip: str, ref: str | None, files: list[str], note: str,
                          actor: str) -> dict | None:
        """L160d (0057): records (or replaces) the resolution prepared by lot
        `item_id` for its conflict with lot `other_id`, with a journal line on
        `item_id`. None if either lot is unknown."""

    @abc.abstractmethod
    def resolutions(self, item_ids: list[int]) -> list[dict]:
        """L160d (0057): the recorded resolutions where either side is one of
        `item_ids`, newest first."""

    @abc.abstractmethod
    def queue_add(self, item_id: int, *, target: str, frozen_sha: str, note: str,
                  actor: str, source: str = "", frozen_id: int | None = None,
                  packet: dict | None = None, packet_initial: bool = False,
                  lease: tuple | None = None,
                  withdrawn_after: float | None = None) -> dict | None:
        """L160e (0058): puts (or puts back) the lot in the merge queue of
        `target`, state `queued`, with a journal line; `source`: the
        repository it was queued from (`merge_queue.source_of`). None if the
        lot is no longer open. `packet` (#1467) is the expected QA item
        snapshot (app, branch, branch_target, type, resolved_target): create only, with a real
        expected freeze. A replay returns its same queued generation; an
        existing different entry, withdrawal, or changed snapshot refuses.
        Packet allocation/withdrawal receipts survive in typed train storage,
        separate from free-text work notes (including legacy receipt notes);
        they never certify historical reviews or CI. These adapter write
        paths do not isolate receipts from a trusted role's arbitrary SQL.
        A first insertion also needs `packet_initial=True` from the caller's qualified history
        provider: absence of a queue row cannot prove never-withdrawn for
        historical lots. It cannot override a recorded withdrawal.
        `lease` (#1467): optional `(target key, owner, epoch)`, locked after
        the lot and checked live before allocation/replay, in this transaction.
        `withdrawn_after` (#3532): an epoch instant; refuses (None) when a
        typed `removed` receipt of the lot was written at or after it, read
        under the lot row lock that `queue_remove` takes first. #3550: the
        receipt only binds the entry it removed — `target` and `frozen_id`
        (the expected freeze) scope it."""

    @abc.abstractmethod
    def queue_update(self, item_id: int, *, state: str | None = None,
                     rank: int | None = None, reason: str | None = None,
                     landing_sha: str | None = None, note: str = "",
                     actor: str = "", clear_rank: bool = False,
                     lease: tuple | None = None,
                     freeze: tuple | None = None, entry: tuple | None = None) -> dict | None:
        """L160e (0058): changes the state, rank, reason or landing commit of
        a queued lot (`queued` and `ejected` clear the landing commit;
        `ejected` or `clear_rank` clear the rank); a journal line when
        `note` is given. None if the lot is not queued. `lease` (#194 r5):
        `(target key, owner, epoch)` — the write happens only while that
        lease holds (`merge_locks`, not expired), in the same statement.
        `freeze` (#194 r8): `(frozen_sha, landing_sha)` — the write happens
        only while the lot is still `landing` on that freeze and that
        landing commit (a merge that happened, recorded without its lease).
        `entry` (#517): `(generation, target, frozen_id, frozen_sha)` compares
        the admission identity and current latest freeze, with or without a
        lease. Freeze insertion and this comparison share the lot row lock."""

    @abc.abstractmethod
    def queue_remove(self, item_id: int, *, note: str, actor: str) -> bool:
        """L160e (0058): takes the lot out of the queue, with a journal line.
        Locks the lot before its queue row and records a typed `removed`
        receipt for the deleted row's freeze and target in the same
        transaction. A free-text journal note cannot write this receipt."""

    @abc.abstractmethod
    def queue_withdrawn_since(self, item_id: int, since_ts: float, *,
                              target: str | None = None,
                              frozen_id: int | None = None) -> float | None:
        """#3532: the epoch instant of the lot's latest typed `removed`
        receipt written at or after `since_ts`, None without one. #3550:
        `target` and `frozen_id` restrict the read to the queue entry the
        caller is about to replace; a removal of another target or of an
        older freeze is not a take-out of that entry. Legacy receipts without
        a target still match (they cannot be told apart); a receipt without a
        freeze never matches a named freeze."""

    @abc.abstractmethod
    def land_lock(self, key: str, owner: str, ttl_s: float, *,
                  epoch: int | None = None) -> int | None:
        """L160e2 (0058): takes (or, with its `epoch`, renews) the merge lease
        of `key` (project and target) for `owner`; returns its epoch, None if
        another owner holds a lease that has not expired. Its own owner takes it
        again at a new epoch (an executor restarted mid-landing). Renewal with
        an epoch never revives an expired lease (#1680)."""

    @abc.abstractmethod
    def land_unlock(self, key: str, owner: str, epoch: int) -> bool:
        """L160e2 (0058): frees the lease, if still held at that epoch."""

    @abc.abstractmethod
    def land_holder(self, key: str) -> dict | None:
        """#3598: the live holder of the merge lease of `key`, for a refusal
        message: `{owner, epoch, expires_at, left_s}`, or None (#6563: the
        epoch also proves a holder is still current). A diagnostic read,
        never a guard; server-only, like `land_lock`/`land_unlock`."""

    @abc.abstractmethod
    def land_holder_locked(self, key: str) -> dict | None:
        """#9689: the live holder of the lease of `key`, `{owner, epoch}` or
        None, read FOR SHARE inside the caller's transaction: unlike
        `land_holder`, a guard — the lease cannot change hands before the
        transaction ends (`packet record` under its composer's lease)."""

    @abc.abstractmethod
    def train_read(self, key: str) -> dict | None:
        """#1467: durable train document and its revision, or None."""

    @abc.abstractmethod
    def train_save(self, key: str, document: dict, *, revision: int,
                   owner: str, epoch: int) -> dict | None:
        """#1467: compare-and-swap train state under the existing land lease.

        revision=0 creates it. Every write locks and then rechecks the lease
        against wall time, and compares the previous document revision.
        A stale holder cannot overwrite a newer train. No remote API grant.
        """

    @abc.abstractmethod
    def train_abandon(self, key: str, plan_id: str, document: dict, *, revision: int,
                      owner: str, epoch: int) -> dict | None:
        """#3138: terminal write of one exact never-fired train plan.

        Same lease/epoch and revision checks as `train_save`, plus in the same
        transaction: the persisted plan id is still `plan_id`, its phase is
        neither `promoting` nor a terminal phase other than `paused` (#6853: a
        paused train has no other exit, while `landed`, `empty` and
        `invalidated` stay refused), and no active/promoting/landed fire
        receipt exists for it. A concurrent fire grant is serialized on the
        target lease, so a plan cannot be abandoned between the grant's check
        and its insertion. Returns the new document, None on any mismatch.
        """

    @abc.abstractmethod
    def train_abandon_request(self, key: str, plan_id: str,
                              request: dict) -> dict | None:
        """#6978: a pilot's abandon request for a plan whose target lease a
        live train service holds; that holder applies it at its next step.

        No lease is taken. Under the same target-row lock as `train_save` and
        `train_fire_give`, in one transaction: the persisted plan id is still
        `plan_id`, its phase is neither terminal (except `paused`) nor
        `promoting`, and no active/promoting/landed fire exists for it. The
        request is set on the document without changing its revision, so the
        holder's compare-and-swap is not refused; `train_save` keeps a stored
        request for the same plan when the incoming document carries no
        request object (a holder clears it by writing one, e.g. `refused`).
        Returns the document, None on any mismatch.
        """

    @abc.abstractmethod
    def train_requalify_request(self, project: str, pin: str, gate: str,
                                reviews: list[str], lot: int,
                                requester: str) -> dict | None:
        """#7751: durably ask the live train service holder to apply a reviewed
        canon requalification with exactly the cited milestone opinions.

        No lease is taken and no configuration is written: the request only
        records the exact reading (``project``, ``pin``, ``gate``), the review
        references and the trace lot, together with the bound requester. It is
        idempotent for the same pending reading and evidence set: a repeated
        call returns the existing row instead of stacking duplicates. #7806: a
        new deposit emits a project-scoped train wake-up in the same
        transaction; a retry that finds the existing row emits nothing.
        Returns the pending row, or None when the request cannot be stored.
        """

    @abc.abstractmethod
    def train_requalify_requests(self, project: str) -> list[dict]:
        """#7751: pending requalification requests of ``project``, oldest
        first. The live train service holder reads them at each pass."""

    @abc.abstractmethod
    def train_requalify_resolve(self, request_id: int, state: str, *,
                                actor: str, error: str = "") -> dict | None:
        """#7751: compare-and-set one pending requalification request to
        ``applied`` or ``refused``, naming the resolving host and the refusal.

        Only a request still in ``state = 'requested'`` moves. Returns the
        resolved row, or None when another pass already resolved it.
        """

    @abc.abstractmethod
    def train_adopt(self, key: str, owner: str, *, revision: int,
                    previous: tuple | None, service: tuple, ttl_s: float) -> dict | None:
        """#3142: the train service's current holder takes over the target
        reservation another `train:*` owner left behind.

        In one transaction: ``service`` (key, owner, epoch) must be the live
        service lease; a key bound to a role
        (``train-service:<role>:<epoch>``) also requires that role's live
        lease at that exact epoch, so an old election's still-live service
        key cannot adopt the reservation back from the new holder; the target
        row must be held by another `train:*` owner (at ``previous``
        (owner, epoch) when given, expired or not); the train document must
        still be at ``revision``. The row passes to ``owner`` at the next
        epoch, so every write of the old epoch is refused afterwards. A
        reservation ticket of the document naming the held (owner, epoch) is
        rewritten to the new ones; with ``previous``, it must exist.
        Never takes an ordinary (non-`train:*`) reservation. Returns
        {epoch, previous_owner, previous_epoch}, or None.
        """

    @abc.abstractmethod
    def train_fire_read(self, key: str, plan_id: str) -> dict | None:
        """#1467: latest persisted fire receipt, including withdrawn history."""

    @abc.abstractmethod
    def train_fire_give(self, key: str, document: dict) -> dict | None:
        """#1467: append a fire for the current exact persisted plan.

        Locks the target; refuses replacement of an active/claimed fire.
        Caller authenticates the pilot on a declared role, never history.
        """

    @abc.abstractmethod
    def train_fire_change(self, key: str, fire_id: int, state: str, *, actor: str,
                          owner: str | None = None, epoch: int | None = None) -> dict | None:
        """#1467: serialized revoke, promotion claim, or completion.

        Claim requires the live train lease and persisted promotion intent.
        It commits BEFORE any external effect; an uncertain claim never
        becomes revocable or active again automatically. Completion requires
        a live holder; a restarted holder first observes the exact remote
        head in business code. A failed transition returns None.
        No mediated operation or authority is granted by this interface.
        """

    @abc.abstractmethod
    def queue(self, target: str | None = None) -> list[dict]:
        """L160e (0058): the queue rows (of `target`, else every target),
        ranked first, then by arrival.

        #3560: `packet_allocated` is true when the row's current generation
        carries the train's `packet` receipt: the train enrolled it and lands
        it itself; the radar queue never lands it."""

    @abc.abstractmethod
    def set_branch_head(self, item_id: int, branch: str, head: str | None) -> bool:
        """L118 : retient le dernier commit de la branche vu en avance sur sa
        cible, si la branche du lot est toujours `branch` (et quand, L118d) ;
        #6626 : l'inscrit aussi à l'historique des têtes du lot."""

    @abc.abstractmethod
    def branch_heads(self, item_ids) -> list[dict]:
        """#6626 : l'historique des têtes relevées (`work_item_id`, `branch`,
        `sha`) des lots `item_ids`, toutes branches confondues."""

    @abc.abstractmethod
    def set_partial_seen(self, item_id: int, sha: str) -> bool:
        """#346 r2 : retient la dernière fusion partielle `sha` du lot et
        l'instant où le relevé l'a vue la première fois."""

    @abc.abstractmethod
    def stacked_on(self, app: str, targets: Sequence[str]) -> list[dict]:
        """#7535: open lots of this project targeting one of these branches."""

    @abc.abstractmethod
    def open_for_sweep(self, limit: int) -> list[dict]:
        """L118 : les lots ouverts que le relevé des fusions examine (avec une
        branche ou un assigné), du plus ancien au plus récent."""

    @abc.abstractmethod
    def open_for_ci(self) -> list[dict]:
        """#9819 : tous les lots ouverts du veilleur CI (branche ou assigné),
        sans limite et sans le corps : une page bornée perdait le lot d'un gel
        au-delà, donc son run et le courrier de fin de CI."""

    @abc.abstractmethod
    def open_for(self, assignee: str) -> list[dict]:
        """L118 : les lots ouverts d'un assigné."""

    @abc.abstractmethod
    def held_by(self, agents: Sequence[str]) -> dict[str, dict]:
        """#2877 : ce que ces agents tiennent encore, en une lecture sans
        verrou : par assigné, ``open`` (un lot ni fusionné, ni promu, ni fermé)
        et ``promoted`` (un lot promu) ; un agent qui ne tient rien est absent.
        Sert à ne verrouiller (``release_agent``) que s'il y a un lot à rendre."""

    @abc.abstractmethod
    def release_agent(self, agent: str, *, reason: str, actor: str,
                      measure_actor: str = "", measure_reason: str = "",
                      dry_run: bool = False,
                      stopped_with: tuple[str, ...] = (),
                      states: Sequence[str] = (),
                      item_ids: Sequence[int] = (),
                      require_closed_host_s: float | None = None) -> list[dict]:
        """#753 : à l'arrêt d'un agent, ses lots ouverts retournent à la file
        d'équipe (assigné effacé, journal au lot avec la raison, précédée du
        marqueur ``RETURNED_NOTE`` s'il n'y est pas), et ses lots
        promus dont la mesure reste à refaire allaient à ``measure_actor``
        (l'auditeur, ``measure_reason`` au journal), en une transaction. Rend
        les lots touchés. Idempotent : un lot dont l'assigné a changé
        entre-temps n'est pas touché. ``dry_run`` : ce qui serait fait, rien
        n'est écrit. ``stopped_with`` : si non vide, la transaction revérifie
        que l'agent est encore ``stopped`` pour l'une de ces raisons avant de
        rendre un lot (course fermée entre le relevé du registre et le geste).

        ``states``/``item_ids`` (#10392) : restriction optionnelle du geste
        aux états et lots nommés — un lot en ``qa``/``validated`` reste à son
        auteur. ``require_closed_host_s`` (#10392) : la transaction prend le
        verrou de porte de l'hôte (celui d'``open_claims``), reverrouve l'agent,
        relit son hôte et n'écrit que si les claims y sont encore fermés depuis
        au moins ce délai — une réouverture ne peut pas se valider entre le
        contrôle et le geste (B codex #54251)."""

    @abc.abstractmethod
    def open_by_ref(self, ref: str) -> list[dict]:
        """L118 : les lots ouverts désignés par une référence (issue, fiche,
        branche, premier mot du titre)."""

    @abc.abstractmethod
    def by_issue_ref(self, ref: str) -> list[dict]:
        """L539 : les lots portant exactement cette `issue_ref`, **quel que
        soit leur état** — l'identité d'un lot de relecture après fusion
        survit à sa fermeture, sinon un second lot serait ouvert."""

    @abc.abstractmethod
    def by_source(self, source: str) -> list[dict]:
        """#3607 : les lots dont la `source` vaut exactement cette référence,
        **quel que soit leur état**, la comparaison étant à la casse près
        (comme `by_issue_ref` : la casse d'un dépôt GitHub ne fait pas une
        autre exécution). L'identité d'un incident de CI vit aussi dans
        `source` (`ci-incident:<repo>:<run>`) : un lot ouvert à la main la
        porte quand la synchro des tickets a remplacé son `issue_ref` par le
        ticket miroir. Sans cette lecture, l'ouverture automatique doublerait
        l'incident. Aucun motif : préfixe et suffixe ne matchent pas, et une
        `source` vide ne désigne rien (sans la garde, elle rendrait tous les
        lots sans source)."""

    @abc.abstractmethod
    def by_unique_ref(self, key: str) -> dict | None:
        """#6090 : le lot qui porte exactement cette clé d'idempotence
        durable, **quel que soit son état**, ou None. La comparaison est à la
        casse près : la clé est opaque, fournie par l'appelant. Une clé vide ne
        désigne rien."""

    @abc.abstractmethod
    def by_unique_refs(self, keys: Sequence[str]) -> list[dict]:
        """#9790 : les lots qui portent exactement l'une de ces clés durables,
        tous projets et états confondus, par id ; une clé sans lot est absente
        du résultat. UNE lecture."""

    @abc.abstractmethod
    def lock(self, item_id: int) -> dict | None:
        """Le lot, verrouillé `FOR UPDATE` jusqu'à la fin de la transaction
        courante ; None s'il n'existe pas. #2744 : c'est le verrou commun des
        écritures de retenue (les notes `hold:`/`unhold:` le prennent avant
        `note`, les transitions par leur UPDATE) et de la fermeture par
        contenu — une retenue ne se glisse pas entre la lecture du journal et
        la fermeture."""

    @abc.abstractmethod
    def lock_workflow_activation(self, project: str) -> None:
        """Share the project policy lock through the adoption transaction."""

    @abc.abstractmethod
    def adopt_workflow(self, item_id: int, *, ref: str, version: int,
                       stage: str, state: str, actor: str) -> None:
        """Set the first workflow pin and journal it under the caller's lot lock."""

    @abc.abstractmethod
    def review_floor(self, item_id: int) -> dict | None:
        """Read the effective review floor without exposing decision contents."""

    @abc.abstractmethod
    def get(self, item_id: int) -> dict | None:
        """Un lot, ou None. #1922/B5 : le lot porte `workflow_ref` (la
        révision Process pinnée, '' quand il n'y en a pas — y compris sur une
        base d'avant la migration 0452). Les commandes historiques
        (`work.move`/`close`/`close_merged`) lisent la garde par cette
        interface, jamais par un SELECT brut : celui-ci est refusé sur une
        connexion d'exécuteur médié. #5993 : `frozen_sha`, `frozen_at` (la
        tête du dernier gel et son instant) et `build_at` (le dernier passage
        en build) sont portés par la même lecture — la commande
        `work move ... qa` exige un gel de la tête courante sans second
        aller-retour (le contrat médié n'a pas d'op `work.milestones`).
        Cette lecture exige donc `SELECT` sur les jalons et le journal du lot.

        Un lecteur restreint qui n'a que `work_items` (les écrivains isolés
        des modules, #420) lit le lot par `get_brief`, qui ne porte pas ces
        trois champs."""

    def get_brief(self, item_id: int) -> dict | None:
        """Un lot sans `frozen_sha`/`frozen_at`/`build_at` (#5993).

        `ameesh_it_qa` et `ameesh_it_proof` n'ont que `SELECT` sur
        `work_items` (et les objets du module) : `it.item` lit le lot par
        cette projection, comme avant la garde du move vers qa. Le défaut
        rend `get` : un pilote qui ne restreint pas la lecture n'a rien à
        en faire, et la connexion médiée continue de servir `work.get` avec
        les champs."""
        return self.get(item_id)

    @abc.abstractmethod
    def items(self, *, state: str | None, assignee: str | None, limit: int | None) -> list[dict]:
        """Lots, du plus récemment modifié au plus ancien ; None sans limite."""

    @abc.abstractmethod
    def activity(self, assignees: Sequence[str], *, limit: int = 1000) -> dict[str, dict]:
        """L'activité des lots de plusieurs assignés, en une lecture bornée.

        Rend, par assigné : ``latest_updated_ts`` (le plus récent instant
        d'activité de l'hôte en epoch, ou None) et ``open`` (les lots non
        terminaux — même prédicat que ``work_lifecycle.COMPLETED`` sur
        ``state`` — réduits aux seuls champs utiles : ``id``, ``state``,
        ``assignee``, ``type``, ``planned_start``, ``wake_ts``, ``wake_claim_ts``,
        ``external_claim_session`` (#10759 : revendications du réveil),
        ``updated_ts``, ``activity_ts``, ``started_ts``, ``assigned_ts``,
        ``holder_ts``, ``branch`` — #11709 : la preuve de travail de
        `dormant`), ou None quand la lecture est
        tronquée : une liste
        peut alors l'être, et une lecture partielle ne prouve jamais qu'un
        hôte est au repos. La borne porte sur les lots non terminaux pour la
        projection complète PostgreSQL (#10755) : un historique fermé, même
        au-delà de ``limit``, ne rend jamais ``open`` inconnu et ne nourrit que
        ``latest_updated_ts``. Le repli par défaut lit ``items`` avec la même
        borne sur TOUS les lots, fermés compris : un historique fermé assez
        long y consomme la borne et rend ``open`` None alors que moins de
        ``limit`` lots restent ouverts — lecture réellement tronquée,
        volontairement inconnue, jamais vide. L'appelant ne confond pas les
        deux : None signifie « lecture partielle », ``[]`` « aucun lot non
        terminal ».

        #56207 : ``type`` et ``planned_start`` sont projetés (le suivi et la
        date planifiée future sont exclus du compteur ``ac`` d'``operations``).
        ``items`` ne projette pas ``planned_start`` : le repli le lit par
        ``planned_starts``, et si le pilote ne sait pas le rendre (None), la
        clé est omise — ``planned_waits.actionable_contribution`` traite un
        champ absent comme incertain et ne soustrait jamais sa contribution.

        #9968 : ``activity_ts`` est le dernier instant de mise à jour du lot
        qui est du travail de l'hôte (``lot_activity_ts``), None quand il n'y
        en a pas. Une mise à jour en ``intake`` ou ``build`` demande du
        travail au titulaire et compte toujours ; sur un lot qui attend un
        autre acteur (``qa``, ``validated``, ``blocked``, ``waiting_human``),
        seules comptent une ligne de journal dont l'auteur est le titulaire,
        une ligne d'auteur vide ou inconnu (elle peut être la sienne : le
        doute ne prouve jamais le repos), ou une mise à jour faite dans un
        état actif. Une note tierce plus récente ne fait donc pas disparaître
        la dernière activité qualifiante : le repos ne recule jamais.
        ``latest_updated_ts`` est le maximum de ces instants sur tous les
        lots, fermés compris.

        Un assigné sans lot a une entrée à zéro (``open`` vide, pas None).
        Le corps par défaut lit ``items`` une fois par assigné (même résultat,
        un aller-retour par agent) et ``lot_activity_ts`` pour les instants ;
        le pilote PostgreSQL l'agrège en une requête pour tous les agents
        (#7327), sans charger leur historique.

        Lecture pure, sans verrou. Destination : les vues d'occupation des
        hôtes (``host_idle.snapshot``), jamais une décision d'écriture."""
        out = {}
        for name in dict.fromkeys(str(name) for name in assignees if name):
            rows = self.items(state=None, assignee=name, limit=limit)
            times = self.lot_activity_ts(rows)
            truncated = len(rows) >= limit
            open_rows = ([] if truncated else [
                row for row in rows
                if row.get("state") not in lifecycle.COMPLETED])
            planned = (self.planned_starts([
                row.get("id") for row in open_rows
                if row.get("id") is not None and not isinstance(row.get("id"), bool)
            ]) if open_rows else {})
            evidence = self.dormancy_evidence(open_rows) if open_rows else {}

            def activity_ts(row, times=times):
                ident = row.get("id")
                if ident is None:
                    return None
                # Un lot non calculé par un pilote reste un doute : sa
                # dernière mise à jour compte, jamais le repos.
                return times.get(int(ident), row.get("updated_ts"))

            def reduced(row, planned=planned, evidence=evidence):
                ident = row.get("id")
                entry = {key: row.get(key) for key in
                         ("id", "state", "assignee", "type", "wake_ts",
                          "wake_claim_ts", "external_claim_session",
                          "updated_ts")}
                if planned is not None and ident is not None \
                        and not isinstance(ident, bool):
                    try:
                        key = int(ident)
                    except (TypeError, ValueError):
                        key = None
                    if key is not None and key in planned:
                        entry["planned_start"] = planned[key]
                entry["activity_ts"] = activity_ts(row)
                # #11709 : la preuve de travail lue dans le journal et le
                # grand livre, comme la projection PostgreSQL agrégée.
                key = None
                if ident is not None and not isinstance(ident, bool):
                    try:
                        key = int(ident)
                    except (TypeError, ValueError):
                        key = None
                proof = evidence.get(key) or {}
                for name in ("started_ts", "assigned_ts", "holder_ts", "branch"):
                    entry[name] = proof.get(name)
                return entry

            out[name] = {
                "latest_updated_ts": max(
                    (float(ts) for ts in (activity_ts(row) for row in rows)
                     if ts is not None), default=None),
                "open": (None if truncated else [reduced(row) for row in open_rows]),
            }
        return out

    def dormancy_evidence(self, rows: Sequence[dict]) -> dict[int, dict]:
        """#11709 : la preuve de travail de `unstarted.dormant`, par lot.

        ``rows`` porte au moins ``id``, ``assignee``, ``started_ts`` et
        ``branch`` (les lignes ouvertes de ``items``). Rend ``{id:
        {started_ts, assigned_ts, holder_ts, branch}}`` : ``assigned_ts`` est
        la plus récente ligne de journal commençant par un préfixe
        d'attribution (`ASSIGN_NOTE_PREFIXES`), ``holder_ts`` la plus récente
        ligne dont l'auteur est l'assigné, vide ou ``UNKNOWN_ACTOR``, ou le
        dernier tour de l'assigné sur ce lot dans le grand livre
        (`turn_costs.work_item_lines`, `last_ts` : le plus récent du début
        et de l'écriture, #11746). Même règle que la projection
        agrégée PostgreSQL.

        Lecture DÉRIVÉE (pas une opération du contrat médié) : le repli lit
        ``events`` une fois par lot et ``turn_costs.work_item_lines`` une fois
        pour tous les lots."""
        from . import of as storage_of
        wanted: list[int] = []
        by_id: dict[int, dict] = {}
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            ident = row.get("id")
            if ident is None or isinstance(ident, bool):
                continue
            try:
                ident = int(ident)
            except (TypeError, ValueError):
                continue
            wanted.append(ident)
            by_id[ident] = row
        if not wanted:
            return {}
        ids = sorted(set(wanted))
        assignees = {ident: str(by_id[ident].get("assignee") or "").strip()
                     for ident in ids}
        turns: dict[int, list[float]] = {}
        for line in storage_of(self.db).turn_costs.work_item_lines(ids) or ():
            try:
                ident = int(line.get("work_item_id"))
            except (TypeError, ValueError):
                continue
            if ident not in assignees:
                continue
            if str(line.get("agent") or "").strip() != assignees[ident]:
                continue
            at = line.get("last_ts", line.get("at_ts"))
            if at is None or isinstance(at, bool):
                continue
            try:
                turns.setdefault(ident, []).append(float(at))
            except (TypeError, ValueError):
                continue
        out: dict[int, dict] = {}
        for ident in ids:
            row = by_id[ident]
            assignee = assignees[ident]
            assigned = None
            holder: list[float] = []
            for event in self.events(ident, None) or ():
                stamp = event.get("created_ts")
                if stamp is None or isinstance(stamp, bool):
                    continue
                try:
                    stamp = float(stamp)
                except (TypeError, ValueError):
                    continue
                if str(event.get("note") or "").startswith(ASSIGN_NOTE_PREFIXES):
                    assigned = stamp if assigned is None else max(assigned, stamp)
                author = str(event.get("actor") or "").strip()
                if not author or author == UNKNOWN_ACTOR or author == assignee:
                    holder.append(stamp)
            holder.extend(turns.get(ident, ()))
            out[ident] = {
                "started_ts": row.get("started_ts"),
                "assigned_ts": assigned,
                "holder_ts": max(holder) if holder else None,
                "branch": row.get("branch"),
            }
        return out

    def planned_starts(self, ids) -> dict[int, str | None] | None:
        """#56207 : la date planifiée (jour ISO ou None) de ces lots, pour le
        repli ``activity``.

        Lecture DÉRIVÉE (pas une opération du contrat médié) : ``items`` ne
        projette pas ``planned_start``. Le défaut rend None — inconnu ; la clé
        ``planned_start`` est alors omise de la réduction et son absence est un
        doute pour ``planned_waits.actionable_contribution`` (jamais soustrait
        de ``actionable_lots``). Le pilote PostgreSQL agrège cette lecture en
        une requête, sans changer le résultat."""
        return None

    def lot_activity_ts(self, rows: Sequence[dict]) -> dict[int, float | None]:
        """#9968 : le dernier instant d'activité de l'hôte, par lot.

        ``rows`` porte au moins ``id``, ``state``, ``assignee`` et
        ``updated_ts``. Un lot en ``intake``/``build`` demande du travail à
        son titulaire : sa dernière mise à jour compte. Sur un lot qui attend
        un autre acteur, compte une ligne de journal dont l'auteur est le
        titulaire, une ligne d'auteur vide ou ``UNKNOWN_ACTOR`` (elle peut
        être celle du titulaire : le doute ne prouve jamais le repos), ou
        écrite dans un état ``intake``/``build`` ; la plus récente de ces
        lignes est gardée même si une note tierce lui succède (le repos ne
        recule pas). Un lot sans aucune ligne de journal garde ``updated_ts``.
        Rend ``{id: epoch ou None}``, une entrée par lot.

        Lecture DÉRIVÉE (pas une opération du contrat médié) : le repli lit
        ``events`` une fois par lot ; un pilote peut l'agréger sans changer le
        résultat."""
        out = {}
        for row in rows:
            ident = row.get("id")
            if ident is None:
                continue
            ident = int(ident)
            updated = row.get("updated_ts")
            updated = None if updated is None else float(updated)
            if row.get("state") in lifecycle.ACTIVE:
                out[ident] = updated
                continue
            events = self.events(ident, None)
            if not events:
                out[ident] = updated
                continue
            assignee = str(row.get("assignee") or "").strip()
            qualifying = []
            for event in events:
                stamp = event.get("created_ts")
                if stamp is None:
                    continue
                author = str(event.get("actor") or "").strip()
                # Un auteur vide ou `inconnu` peut être le titulaire : la
                # ligne compte, sinon son activité récente disparaîtrait et
                # l'hôte pourrait s'arrêter à tort.
                if (not author or author == UNKNOWN_ACTOR
                        or author == assignee) \
                        or str(event.get("state") or "") in lifecycle.ACTIVE:
                    qualifying.append(float(stamp))
            out[ident] = max(qualifying, default=None)
        return out

    @abc.abstractmethod
    def items_missing_ref(self, *, states: Sequence[str], ref_prefix: str,
                          limit: int, attempt_prefix: str = "",
                          retry_s: float = 0, terminal_prefix: str = "",
                          max_attempts: int = 0, since: datetime | None = None) -> list[dict]:
        """L539 (#1104) : les lots de `states` dont **aucun** lot ne porte la
        référence `ref_prefix + <id>` (celui qui leur correspond), du plus
        récemment modifié au plus ancien, `limit` au plus.

        La borne porte sur les lots **manquants rendus**, jamais sur un
        balayage préalable : un lot ancien encore manquant n'est pas caché par
        `limit` lots plus récents déjà pourvus (R2 #1104 P2-2). `states` est un
        seul ensemble ordonné, donc un `promoted` n'est pas affamé par des
        `merged` plus récents. Lecture pure : ni verrou ni écriture.

        `attempt_prefix`/`retry_s` (binôme mesh-design, 14/10) : excluent aussi
        **avant** la borne les lots dont le journal porte une tentative
        `attempt_prefix<id>` plus récente que `retry_s` secondes (voir
        `log_review_attempt`) — sinon les mêmes candidats sans ouverture
        affameraient les plus anciens. Le délai écoulé, ils redeviennent
        sélectionnables (délai, pas suppression).

        `since` (arbitrage pilote du 15/10 sur le P2 de la R2 #1104) : ne rend
        que les lots dont le jalon `merged` est à `since` ou après — la borne
        d'activation (`review_catch_up_bound`), jamais un balayage historique.
        Un lot sans jalon `merged` lisible est exclu (jamais deviné).

        `terminal_prefix`/`max_attempts` (même arbitrage) : un lot dont le
        journal porte une marque terminale `terminal_prefix<id>` est exclu
        **toujours** (non-light confirmé, doute épuisé) ; un lot dont le
        journal porte `max_attempts` tentatives `attempt_prefix<id>` ou plus
        est exclu de même (le traitement d'un doute est borné, jamais horaire
        à perpétuité)."""

    @abc.abstractmethod
    def review_catch_up_bound(self) -> str | None:
        """L539 (#1104) : la borne d'activation du rattrapage des relectures
        après fusion — la ligne unique écrite par la migration 0438 au moment
        de l'activation du lot. Commune aux exécuteurs (base partagée),
        conservée après redémarrage ; `None` si elle manque, et le rattrapage
        est alors fail-closed (aucun balayage historique). Rendue en ISO-8601
        (identique quel que soit le pilote), utilisable en paramètre SQL.
        Lecture pure : ni verrou ni écriture."""

    @abc.abstractmethod
    def move(self, item_id: int, state: str, *, current: str, loops: int, note: str,
             actor: str, held: bool = False) -> dict | None:
        """Passe le lot de `current` à `state` (boucle QA : `loops` ajouté) et
        journalise ; None (rien d'écrit) s'il n'est plus en `current`.

        `held` (L233): also require an open decision request for the lot, in
        the same statement, the request row locked: an answer closing it
        concurrently waits for this move (then releases the lot) or makes it
        fail (None) — the lot never ends waiting with no request."""

    @abc.abstractmethod
    def designate_reviewer(self, item_id: int, reviewer: str, *, actor: str,
                           event: str | None = None, remove: bool = False) -> dict | None:
        """#2076 : ajoute un relecteur désigné (ou le retire explicitement),
        et journalise ; None (rien d'écrit) si le lot n'est plus en `qa` ou si
        son assigné est devenu le relecteur à ajouter (la règle est relue dans
        l'écriture, pas seulement avant : #705 r2, B1).

        #1979 : `reviewer` vide efface toutes les désignations et `event` remplace la
        ligne de journal par défaut (« reviewer X designated ») — il porte
        alors le retrait, ou la marque « verdict non requis » de
        `work.waive_review` (`work.REVIEWER_NONE`).

        Les colonnes viennent des migrations 0421 et 0456 : avant elles, la lecture s'en
        passe (`item_columns`) et l'écriture est refusée avec la marche à
        suivre. Un exécuteur médié ne désigne jamais de relecteur (opération
        refusée au contrat L107/L109) : la désignation est un geste
        d'orchestrateur ou d'humain (`work.designate_reviewer`)."""

    @abc.abstractmethod
    def waiting_episodes(self, item_ids: Sequence[int]) -> dict[int, dict]:
        """L233: for each lot, its current waiting episode, stable across
        notes: `{id: {episode, start_ts, first_ts}}` — `episode`, the id of
        the lot's last journal line in another state than `waiting_human`
        (0 if none), `start_ts`, its time (the lot's creation if none),
        `first_ts`, the first `waiting_human` line after it (None if the
        state was set without a journal line)."""

    @abc.abstractmethod
    def note(self, item_id: int, state: str, text: str, actor: str, *, once: bool = False) -> None:
        """Journalise une note et rafraîchit `updated_at`.

        `once` sérialise sur le lot et n'insère pas un texte déjà présent.
        """

    @abc.abstractmethod
    def note_evidence(self, item_id: int, state: str, text: str, actor: str,
                      evidence: dict, *, once: bool = False) -> None:
        """#10147 : une note de mécanique et sa preuve structurée.

        La ligne porte `work_item_events.evidence` (la preuve du repli de
        famille en pause) ; aucune écriture à texte libre du journal ne
        remplit cette colonne, la note seule ne prouve donc rien. Écrivain
        système seul (l'exécuteur médié ne l'a pas : opération refusée au
        contrat L107), `once` sérialise et n'insère pas un texte déjà présent.
        """

    @abc.abstractmethod
    def record_designation_mark(self, item_id: int, state: str, text: str, actor: str,
                                evidence: dict) -> None:
        """#6365 : journalise la marque de désignation — ou, #8118, de
        continuation à relecteurs inchangés — avec sa preuve structurée
        (`work_item_events.evidence`) et rafraîchit `updated_at`.

        Écrivain système du port de désignation seul : hors du contrat de
        l'exécuteur médié (L107), aucune voie à texte libre (`note`,
        `work note --actor`) ne pose cette preuve.
        """

    @abc.abstractmethod
    def update_generated(self, item_id: int, *, title: str, body: str,
                         priority: int | None, note: str, actor: str) -> dict | None:
        """#4291 : rafraîchit le titre et le corps **générés** d'un lot ouvert
        (veille des versions), et ne fait que **monter** la priorité (1 est la
        plus haute) : une priorité choisie par un humain n'est jamais
        abaissée par une détection automatique. Écriture et ligne de journal
        `note` dans la même transaction, sous le verrou de ligne du lot ; une
        valeur inchangée n'écrit rien. Rend le lot relu, ou None s'il n'existe
        pas ou n'est plus ouvert.
        """

    @abc.abstractmethod
    def note_with_wake(self, item_id: int, state: str, text: str, actor: str,
                       wake_ts: float, *, once: bool = False) -> None:
        """#2466 : journalise une note et pose, dans la même transaction, le
        réveil programmé du lot (epoch) : une note `hold: …` ne laisse jamais
        la retenue sans son échéance si l'écriture s'interrompt."""

    @abc.abstractmethod
    def schedule_wake(self, item_id: int, wake_ts: float | None, *, text: str,
                      actor: str, expect: float | None = None,
                      arm_id: int | None = None,
                      claim_ttl: float | None = None) -> dict | None:
        """#2466 : pose (ou efface avec `wake_ts=None`) le réveil programmé du
        lot et journalise le geste, en une transaction ; rend le lot relu, ou
        None s'il n'existe pas ou n'est plus ouvert. Un seul réveil par lot :
        le dernier posé remplace le précédent.

        #6134 : avec `expect`, l'effacement est conditionnel — le réveil doit
        encore porter cette échéance, le même événement d'armement (si
        `arm_id`) et aucun claim **vivant** (plus jeune que `claim_ttl` ; un
        claim expiré est une livraison abandonnée). Sinon rien n'est écrit et
        la méthode rend None : un réarmement concurrent n'est jamais écrasé,
        mais le réveil dû dont le claim a expiré reste annulable."""

    @abc.abstractmethod
    def log_review_attempt(self, item_id: int, state: str, text: str, actor: str) -> None:
        """L539 (#1104) : journalise une tentative de rattrapage sans création.

        Le texte commence par le marqueur `<attempt_prefix><id>` (premier mot),
        que `items_missing_ref` reconnaît ; le journal seul est écrit,
        `updated_at` reste intact (une tentative de fond ne réordonne pas la
        sélection et ne rend pas le lot actif)."""

    @abc.abstractmethod
    def lock_deep_analysis(self, item_id: int) -> None:
        """L317c : verrou consultatif de transaction propre au lot, pris avant
        de relire puis d'écrire une demande d'analyse profonde (deux demandes
        simultanées ne voient pas toutes deux « rien de demandé »). À appeler
        dans `db.transaction()`."""

    @abc.abstractmethod
    def assign(self, item_id: int, assignee: str, *, current: str | None, note: str,
               actor: str, queued_note: str | None = None,
               forced_note: str | None = None, take: bool = False,
               ready_only: bool = False) -> dict | None:
        """Réassigne le lot (L37) s'il a encore l'assigné `current` et n'est ni
        fusionné ni fermé, et journalise, en UNE transaction ; None sinon.
        L40 : efface la délégation en cours (issue `annulee`). #540 : avec
        `queued_note`, un lot non démarré ne va pas à un `assignee` qui a déjà
        un autre lot ouvert qui l'occupe (L165b, comme `add`) : il passe dans
        la file d'équipe (sans assigné) (`forced_note` de même). `take=True`
        (la prise automatique, `backlog.auto_take`) : même contrôle sous le
        même verrou, mais le lot reste où il est et `PendingLot` est levée.
        `ready_only` (L165) exige un lot intake sans assigné dont toutes les
        dépendances sont FUSIONNÉES (`merged`/`promoted`/`closed`, #2252) ;
        vérifié sous verrou dans la même transaction que l'attribution.
        `current` doit alors être NULL : toute autre valeur est une erreur
        d'appel (`ValueError` immédiate, avant le verrou) et non un None
        silencieux (#1696). La réservation manuelle garde son comportement par
        défaut. #705 : si le nouvel assigné est le relecteur désigné, la
        désignation tombe dans la même écriture (le journal la nomme) — un
        relecteur ne relit pas son propre travail. #3447 : un lot réservé à un
        exécutant externe (`external_executor`) n'est pas assignable : refusé
        sous le même verrou, tant que la réservation n'est pas levée."""

    @abc.abstractmethod
    def set_external_executor(self, item_id: int, executor: str | None, *,
                              session: str | None = None, note: str,
                              actor: str, expect_executor: str | None = None,
                              expect_session: str | None = None) -> dict | None:
        """#3447 : pose (ou efface, `executor=None`) l'exécutant externe d'un
        lot ouvert, avec sa ligne de journal, en UNE transaction ; None si le
        lot est fermé, ou si la pose perd la course contre une attribution.
        Un lot assigné ne reçoit pas d'exécutant externe (deux porteurs).
        #6839 : `session` nomme la session exécutante du feu ; une levée efface
        aussi la prise exclusive et son instant.

        #7870 : une levée par l'exécutant réservé passe la réservation lue
        avant son verrou (`expect_executor`, `expect_session`). Sous le verrou,
        une réservation différente n'écrit RIEN et rend None : la preuve ne
        vaut que pour la réservation qu'elle a vérifiée (B2 de la relecture)."""

    @abc.abstractmethod
    def claim_external(self, item_id: int, session: str, *, note: str,
                       actor: str, host: str | None = None,
                       proof: str | None = None) -> dict:
        """#6839 : prendre de façon EXCLUSIVE le geste d'un lot réservé à un
        exécutant externe, sous le verrou de la ligne, avant l'effet externe.

        Rend `{"item": …}` si la prise est écrite, ou un refus nommé :
        `unknown_lot`, `closed` (avec l'état), `not_external` (lot ordinaire),
        `taken` (avec la session porteuse et l'instant de sa prise),
        `reserved_session` (le feu nomme une autre session), `no_proof`
        (aucune liaison de session vérifiée) ou `not_proved` (le libellé
        n'est pas la session vérifiée). Deux prises concurrentes se
        sérialisent : une seule écrit, l'autre voit la porteuse. `host` et
        `proof` sont écrits avec la prise et contrôlés à la levée."""

    @abc.abstractmethod
    def release_external(self, item_id: int, session: str, *, note: str,
                         actor: str, host: str | None = None,
                         proof: str | None = None, force: bool = False) -> dict:
        """#6839 : lever la prise exclusive d'un geste externe. Seule la
        session porteuse la lève, depuis le même acteur, le même hôte et la
        même liaison L41 vérifiée, sauf `force` (geste de pilote vérifié par le
        métier). Rend `{"item": …}`, `unknown_lot`, `no_claim`, `not_holder`,
        `not_holder_identity`, `not_holder_host` ou `not_proved`."""

    @abc.abstractmethod
    def count_builds(self, assignee: str, *,
                     chain_apps: list[str] | None = None) -> int:
        """§4 (owner 14/10/2026) : les lots en `build` de l'agent, tous projets
        confondus. #11418 : `chain_apps` (réglage `chained_sublots`) compte les
        unités — les sous-lots d'une fonctionnalité pour un."""

    @abc.abstractmethod
    def assign_capped(self, item_id: int, assignee: str, *, current: str | None,
                      note: str, actor: str, max_build: int,
                      queued_note: str | None = None,
                      forced_note: str | None = None, take: bool = False,
                      ready_only: bool = False,
                      chain_apps: list[str] | None = None) -> dict | None:
        """`assign` sous la limite d'en-cours (§4), en UNE transaction : le
        verrou consultatif de l'agent est pris AVANT le compte de ses lots en
        `build`, si bien que deux prises simultanées du même agent ne peuvent
        pas franchir `max_build`. None si le plafond est atteint ou si le lot a
        bougé.

        Reprend les options de `assign` (#540 `queued_note`/`forced_note`/
        `take`, L165 `ready_only`) : la prise automatique vérifie donc le lot
        non démarré, les dépendances et le plafond §4 sous le même verrou.
        `ready_only` accepte un lot `intake` ou un lot `build` RENDU à la file
        (§4) dont toutes les dépendances sont satisfaites.

        #11407 : `chain_apps`, les projets au réglage `chained_sublots` —
        un prérequis gelé que porte `assignee` y est satisfait pour lui.
        #11418 : les sous-lots d'une fonctionnalité y comptent pour UN lot
        (plafond `build`, lot non démarré), et la prise reprend les autres
        sous-lots de la fonctionnalité rendus à la file (relève entière)."""

    @abc.abstractmethod
    def unassign(self, item_id: int, *, current: str | None, note: str,
                 actor: str, states: Sequence[str] | None = None) -> dict | None:
        """§4 : rend le lot à la file — assignation retirée si le lot a encore
        l'assigné `current` et n'est ni fusionné ni fermé, journal dans la même
        transaction ; None sinon. `states` borne en plus les états rendus (le
        retour manuel §4 : `intake` ou `build`), relu dans la transaction qui
        écrit. Branche, tête de branche et jalons ne sont pas touchés ; L40 :
        la délégation en cours est annulée."""

    @abc.abstractmethod
    def unstarted_lots(self, *, now: float, threshold_s: float,
                       limit: int = 1000) -> list[dict]:
        """#11709 : les lots `intake` attribués à un agent (non humain) et
        jamais démarrés depuis `threshold_s` — candidats au retour à la file
        par le balayage (`unstarted.sweep`).

        Rend, du plus ancien au plus récent : `id`, `state`, `assignee`,
        `type`, `branch`, `planned_start` (jour ISO), `wake_ts`, `title`,
        `package_id`, `created_ts`, `updated_ts`, et la preuve de travail
        `started_ts` (début mesuré du lot), `assigned_ts` (dernière note
        d'attribution), `holder_ts` (dernière ligne de l'assigné, d'un auteur
        vide/`inconnu`, ou dernier tour de son grand livre). La borne âge et
        les filtres bon marché (état, assigné, type, branche, exécutant
        externe, date planifiée, réveil) sont la même règle que `dormant` ;
        les holds, attentes déclarées et l'état de l'agent sont relus par
        l'appelant. Un lot déjà démarré par son assigné courant (début
        postérieur à la dernière attribution, ou attribution non datée) ou
        dont la branche est posée n'est jamais candidat. Lecture pure, sans
        verrou."""
        raise NotImplementedError

    @abc.abstractmethod
    def unassign_unstarted(self, item_id: int, *, current: str, note: str,
                           actor: str, now: float,
                           threshold_s: float) -> dict | None:
        """#11709 : rend à la file un lot d'intake dormant, sous les verrous de
        l'agent puis de la ligne du lot (ordre invariant agent -> lots) :
        l'état de l'agent (au repos, sans tour ouvert, sans prompt en attente
        ni marqueur comptable, sous `FOR SHARE` sur `agent_registry` — le
        verrou commun avec `PendingSpend.put_get`, qui prend `FOR UPDATE` sur
        cette ligne avant de poser son marqueur, protège aussi l'absence de
        marqueur), les holds actifs, les attentes déclarées
        (dépendances, date, réveil, engagements, décision, paquet, lus comme
        le préfiltre du balayage), l'état du lot,
        l'assigné `current`, le type, la branche, la date planifiée, le réveil
        et l'âge de la preuve de travail sont relus dans la transaction qui
        écrit ; aucun début postérieur à la dernière attribution (le lot est
        alors commencé), aucune attribution, aucune note de l'assigné et aucun
        tour de sa session ne doit être plus récent que `threshold_s` ; un
        début antérieur à une réattribution ne protège pas le nouvel assigné.
        None si l'une des conditions ne tient plus (agent actif, hold ou
        dépendance apparu, lot réattribué ou déjà commencé par son assigné
        courant, sorti d'`intake`, branche posée, preuve récente) : rien
        n'est écrit. L'assignation est retirée, la délégation en cours annulée
        et `note` (préfixée de `RETURNED_NOTE`, avec `(before: …)` par
        l'appelant) part dans la même transaction — comme `unassign` borné à
        `intake`."""
        raise NotImplementedError

    @abc.abstractmethod
    def unassign_surplus(self, item_id: int, *, current: str, marker: str,
                         prefixes: Sequence[str], max_build: int, note: str,
                         actor: str,
                         chain_apps: list[str] | None = None) -> dict | None:
        """§4 : restitution du SURPLUS d'un agent, sous les gardes
        transactionnelles — le verrou consultatif de l'agent (`assign_capped`)
        est pris AVANT toute relecture, puis TOUTES les lignes `build` de
        l'agent sont verrouillées (`FOR NO KEY UPDATE`, id croissant : ordre
        stable) AVANT de lire la moindre exception. Le candidat doit faire
        partie de ces lignes : encore en `build`, encore assigné à `current`,
        sans exception pilote (`marker` dans la note de sa dernière
        attribution, `prefixes`) ; l'agent doit encore dépasser `max_build`
        lots en `build` SANS exception, recensés sous ces verrous. None sinon,
        rien n'est écrit : deux balayages concurrents ne peuvent donc pas
        rendre plus que le surplus, aucun geste sur un AUTRE lot compté
        (réattribution ou exception, qui passent par un UPDATE de sa ligne) ne
        peut se glisser dans le compte, et un lot passé en `qa`, repris ou doté
        d'une exception avant la lecture n'est pas rendu. Journal et annulation
        de la délégation en cours dans la même transaction (comme
        `unassign`).

        #11503 : `chain_apps` (réglage `chained_sublots`) compte le surplus en
        unités (comme `count_builds`/`assign_capped`) : plus de `max_build`
        unités sans exception, et le lot rendu doit en retirer une (un
        sous-lot dont la fonctionnalité garde un autre lot en `build` reste)."""

    @abc.abstractmethod
    def wip_exceptions(self, item_ids: Sequence[int], marker: str,
                       prefixes: Sequence[str]) -> list[int]:
        """§4 : parmi `item_ids`, ceux dont la DERNIÈRE attribution (note
        commençant par l'un des `prefixes`) porte `marker` — l'exception pilote
        explicite à la limite d'en-cours. Une réassignation postérieure sans le
        marqueur l'a retirée."""

    @abc.abstractmethod
    def handoff(self, item_id: int, assignee: str | None, *, current: str, state: str,
                paused_prefix: str, note_prefix: str, window_s: float,
                max_per_window: int, note: str, actor: str,
                still_paused=None) -> dict | None:
        """L233b : `current`, en pause budget, cède le lot à `assignee`, en UNE
        transaction sous verrou consultatif (une reprise à la fois pour tout
        le mesh), journalisée comme `assign` ; None si l'une des conditions
        ne tient plus au moment d'écrire : le lot a encore l'assigné `current`
        et l'état `state` (celui contrôlé) ; `current` est encore en pause
        (`blocked`, `status_text` commençant par `paused_prefix`, ligne
        verrouillée jusqu'à la fin) ; `assignee` n'a aucun lot ouvert ; moins
        de `max_per_window` notes commençant par `note_prefix` dans les
        `window_s` dernières secondes.

        `assignee` None rend le lot à la file d'équipe (assigné NULL, L165) :
        aucun contrôle du preneur n'a lieu, les autres tiennent.

        #4066 : `still_paused(status_text)`, s'il est donné, juge aussi la
        pause relue sous le verrou (une pause devenue la seule fenêtre courte
        du compte ne cède plus rien)."""

    @abc.abstractmethod
    def delegate(self, item_id: int, delegate: str, *, current: str | None,
                 delegated_by: str, within_s: float, note: str, actor: str) -> dict | None:
        """Délègue le lot (assigné encore `current`, lot ouvert) en UNE
        transaction : délégation en cours remplacée, lot au délégué avec
        délégant, début et échéance (`now + within_s`), ligne au registre des
        délégations, journal. Rend `{item, delegation, replaced}` ; None si
        le lot a bougé. #705 : déléguer à son relecteur désigné retire la
        désignation dans la même écriture (le journal la nomme)."""

    @abc.abstractmethod
    def current_delegation(self, item_id: int) -> dict | None:
        """La délégation en cours du lot (registre), avec `worked` (preuve de
        travail du délégué depuis son début), ou None."""

    @abc.abstractmethod
    def mark_delegate_turn(self, agent: str, item_ids, note: str) -> list[int]:
        """Premier tour de `agent` sur ces lots qui lui sont délégués : noté
        une fois au registre (`first_turn_at`) et au journal (acteur : le
        délégué). Rend les lots marqués."""

    @abc.abstractmethod
    def due_delegations(self, now_ts: float) -> list[dict]:
        """Délégations en cours échues à `now_ts`, avec le lot et `worked`."""

    @abc.abstractmethod
    def resolve_delegation(self, delegation_id: int, *, now_ts: float, actor: str,
                           describe) -> dict | None:
        """Traite une délégation échue en UNE transaction, sous le verrou de la
        ligne du lot (recontrôle après verrou) : `annulee` (lot fermé ou
        assigné changé), `soldee` (travail du délégué) ou `rendue` (retour au
        délégant). None si déjà traitée : un seul gagnant entre exécuteurs."""

    @abc.abstractmethod
    def overdue_delegations(self, now_ts: float) -> list[dict]:
        """Délégations en cours échues, non traitées, sur des lots ouverts."""

    @abc.abstractmethod
    def returned_delegations(self, since_ts: float) -> list[dict]:
        """Délégations rendues au délégant depuis `since_ts`."""

    @abc.abstractmethod
    def follow_up_watch(self) -> list[dict]:
        """#8196 : les suivis ouverts (`type = follow-up`) avec leur réveil
        (`wake_ts`), la dernière délivrance (`delivered_ts`), le dernier
        désarmement — délivrance ou annulation — (`disarmed_ts`) et la
        première ligne de l'assigné après la délivrance (`noted_ts`)."""

    @abc.abstractmethod
    def events(self, item_id: int, limit: int | None) -> list[dict]:
        """Journal du lot, du plus récent au plus ancien."""

    @abc.abstractmethod
    def events_noted(self, prefix: str, since_ts: float, *,
                     ids: Sequence[int] | None = None) -> list[dict]:
        """L317c : les lignes de journal dont la note commence par `prefix`,
        écrites depuis `since_ts` (les plus anciennes d'abord).

        `ids` borne la lecture à ces éléments (#2162, `backlog._DirNotes`) :
        sans lui, tous les lots ; avec lui, l'historique des lots clos n'est
        pas lu. Le filtre porte sur les ids, jamais sur une fenêtre
        temporelle : une note ancienne d'un élément candidat reste lue, donc
        dédupliquée exactement."""

    @abc.abstractmethod
    def corrections(self, ids: Sequence[int] | None = None) -> dict[int, float]:
        """#2317 (N2/N4) : instant de la dernière correction `merged → build`
        par lot, `{}` sans correction.

        Une correction se reconnaît à la **transition** du journal (un
        événement `build` dont l'état précédent est `merged`), jamais au texte
        de sa note — une note libre du même préfixe n'annule rien. `ids` borne
        la lecture aux lots candidats au lieu de relire tout le journal à
        chaque relevé."""

    @abc.abstractmethod
    def milestones(self, item_id: int, limit: int | None) -> list[dict]:
        """Les jalons d'un lot (0013), du plus récent au plus ancien.
        `None` lit tout l'historique, notamment les anciens blocages du train.
        Chaque ligne porte `annulled` : vrai pour un jalon `merged` qu'une
        correction `merged → build` postérieure a annulé (#2317)."""

    @abc.abstractmethod
    def verdicts_for_commit(self, commit: str) -> list[dict]:
        """All verdicts naming this exact commit, across lots, including hex
        abbreviations. Provenance and current opposition remain caller checks.
        No history limit: a block must not disappear behind newer rows.
        """

    @abc.abstractmethod
    def earlier_freezes(self, app: str, lot: int, before_ts: float) -> list[dict]:
        """Up to 256 earlier freezes of other lots in this project.

        A bounded provenance lookup: missing candidates retain unknown authors.
        """

    @abc.abstractmethod
    def add_milestone(self, item_id: int, kind: str, *, sha: str, actor: str,
                      verdict: str | None, note: str, on_frozen=None,
                      after_commit: list | None = None,
                      proof: dict | None = None) -> dict:
        """Écrit un jalon déclaré (`frozen`, `verdict`) et le rend.

        Un gel depuis `intake`, `build` ou `validated` entre en `qa` avant
        son callback (#3467/#4351), dans la même transaction. Un verdict
        retire la validation précédente. Cette tranche de compatibilité ne
        crée pas de lot `validated` : l’écrivain suivra le staging des lecteurs.
        Un lot épinglé à un Process conserve son état (#3489).
        Un état bloqué ou terminal n'est pas levé par ce geste.

        `on_frozen` (facultatif, #1617) : callback du gel, appelé dans la
        transaction du jalon `frozen` avec `(tx, milestone, after_commit)` ;
        `after_commit` reçoit les écritures de fil différées, que **l'appelant**
        vide après le commit qu'il tient (un `with` imbriqué ne commite pas).
        Absents, rien ne change.

        `proof` (facultatif, #1465) : l'identité exacte du tour qui déclare
        (`actor`, `session`, `turn`, `harness`, `sha` complet), écrite DANS LA
        MÊME TRANSACTION que le jalon sous le sujet `milestone:<id>`. Absent,
        le jalon s'écrit sans preuve : l'origine reste inconnue, jamais
        devinée. Les deux options sont indépendantes et se composent."""

    @abc.abstractmethod
    def delays(self, limit: int, *, ids: Sequence[int] | None = None) -> list[dict]:
        """Les délais par lot (R19), du plus récemment modifié au plus ancien.

        `ids` restreint le balayage à ces lots : `work list` s'en sert pour que
        les délais d'une ligne filtrée ne dépendent pas de la fenêtre globale
        des `limit` lots les plus récents (revue codex2, B3).

        Forme **stable** (L24 et Nexlink la consomment) : `work_item_id`,
        `state`, `assignee`, `title`, `created_ts`, `updated_ts`,
        `requested_ts`, `frozen_ts`, `reviewed_ts`, `reviewed_verdict`,
        `merged_ts`, `request_to_freeze_s`, `freeze_to_review_s`,
        `freeze_to_merge_s`, `review_to_merge_s`, `total_s`, `verdicts`,
        `blocked_verdicts`. Une étape absente est NULL, jamais zéro.
        `delivered_ts` (#988) s'y ajoute : la fin d'un lot livré hors cible,
        quand `merged_ts` reste NULL (`total_s` compte alors jusqu'à elle).
        """

    @abc.abstractmethod
    def timeline(self, item_id: int) -> dict | None:
        """Les délais d'un lot (même forme que [`delays`]), ou None."""

    @abc.abstractmethod
    def link_package(self, item_id: int, package_id: str | None, parent: str | None, *,
                     note: str, actor: str) -> dict | None:
        """Rattache le lot à une fiche WorkPackage (et à son parent), journalise ;
        None si le lot n'existe pas. UNE instruction."""

    @abc.abstractmethod
    def by_package(self, package_id: str) -> list[dict]:
        """Les lots rattachés à cette fiche, tous états confondus, par id."""

    # -- sujets (#8193, 0608) -------------------------------------------------
    @abc.abstractmethod
    def subject_add(self, project: str, slug: str, title: str, *,
                    author: str, position: int | None = None) -> tuple[dict, bool]:
        """Crée le sujet `slug` du projet ; idempotent sur (projet, slug) :
        rend (ligne, True) à la création, (ligne existante, False) sinon.
        #9790 : `position` est le rang posé à la création seulement."""

    @abc.abstractmethod
    def subjects(self, *, project: str | None = None, slug: str | None = None,
                 open_only: bool = False) -> list[dict]:
        """Les sujets, filtrés par projet, slug et état ouvert ; par projet,
        rang (#9790, sans rang en dernier) et slug."""

    @abc.abstractmethod
    def subject_set_position(self, subject_id: int, position: int) -> dict | None:
        """#9790 : pose le rang du sujet dans son projet ; None s'il n'existe pas."""

    @abc.abstractmethod
    def subject_set_major(self, subject_id: int, major: int, lot: int) -> dict | None:
        """#9836 : pose le plancher majeur du sujet (`major`, `major_lot`) ;
        None s'il n'existe pas ou porte déjà un autre plancher."""

    @abc.abstractmethod
    def subject_settle_no_major(self, subject_id: int) -> dict | None:
        """#9836 : tranche le sujet sans plancher majeur (`--none`) ; None s'il
        n'existe pas ou porte un plancher."""

    @abc.abstractmethod
    def major_subjects(self, *, project: str) -> list[dict]:
        """#9836 : les sujets du projet qui portent un plancher majeur, par slug,
        ouverts ou clos."""

    @abc.abstractmethod
    def major_unsettled(self, *, project: str) -> list[dict]:
        """#9836 : les sujets du projet créés avant 0646, sans plancher ni
        `--none` : la coupure qui porte un de leurs lots refuse, par slug."""

    @abc.abstractmethod
    def subject_close(self, subject_id: int, *, actor: str) -> dict | None:
        """Clôt le sujet (idempotent : un sujet clos garde sa date) ; None s'il
        n'existe pas."""

    @abc.abstractmethod
    def subject_attach(self, item_id: int, subject_id: int | None, *,
                       note: str, actor: str) -> dict | None:
        """Rattache le lot au sujet (None : le détache), journalise ; None si
        le lot n'existe pas. UNE transaction."""

    @abc.abstractmethod
    def subject_set_github(self, subject_id: int, ref: str) -> dict | None:
        """#8195 : pose l'épique GitHub `ref` (`owner/repo#N`) du sujet, si
        le sujet n'en a pas d'autre et qu'aucun autre sujet ne porte cette
        référence (casse ignorée) ; rend la ligne, None en cas de refus."""

    @abc.abstractmethod
    def subjects_by_github(self, ref: str) -> list[dict]:
        """#8195 : les sujets dont l'épique est `ref` (casse ignorée)."""

    @abc.abstractmethod
    def subject_items(self, *, subject_id: int | None = None,
                      package_id: str | None = None) -> list[dict]:
        """Les lots du sujet, ou de la fiche WorkPackage (`package_id` ou son
        parent), tous états confondus, par id."""

    @abc.abstractmethod
    def follow_ups(self, assignee: str, *, waiting_prefix: str) -> list[dict]:
        """#8197 : les suivis (`follow-up`) non clos de l'assigné, par id, avec
        `subject_id`, `subject_slug`, `subject_title`, `subject_github_ref`, et
        pour un suivi en attente (`blocked`) la dernière note d'attente
        (`waiting_note`, préfixée par `waiting_prefix`) et l'instant d'entrée
        dans l'attente courante (`waiting_since_ts`). UNE requête."""

    @abc.abstractmethod
    def record_packet(self, package_id: int, *, branch: str, base_sha: str,
                      head_sha: str, units: Sequence[dict], note: str,
                      actor: str,
                      expect_pushed: str | None = None) -> list[dict]:
        """#2443 : enregistre la composition d'un paquet (lot porteur
        `package_id`, branche `branch`), en remplaçant l'ensemble de ses
        unités, en UNE transaction.

        `units` : des dicts `work_item_id`, `unit_sha`, `source_sha`,
        `frozen_sha`. Un lot porteur ou une unité inconnue annule tout
        (l'intégrité référentielle tranche) ; l'événement `note` est écrit au
        journal du porteur dans la même transaction. Rend les lignes relues
        par `packet_members` (ordre de `recorded_at` décroissant).

        #4501 : le porteur est verrouillé (`FOR NO KEY UPDATE`) avant toute
        lecture de sa tête poussée ; le dernier gel et `branch_head` sont relus
        **dans cette transaction**, et l'écriture est refusée si la tête
        poussée n'est ni `head_sha` ni `expect_pushed`. Un gel, un relevé ou un
        autre enregistrement concurrent est ainsi sérialisé avec l'écriture.
        """

    @abc.abstractmethod
    def record_packet_snapshot(self, *, repository: str, target: str,
                               package_id: int, branch: str, head_sha: str,
                               base_sha: str, payload: dict, actor: str,
                               lease_key: str, lease_owner: str,
                               lease_epoch: int) -> dict:
        """#7477: append an immutable receipt under the live composer lease.

        An identical replay returns the original receipt; conflicting content
        for the same repository/target/carrier/exact head is refused.
        """

    @abc.abstractmethod
    def packet_snapshots(self, *, repository: str, target: str | None = None,
                         package_id: int | None = None, branch: str | None = None,
                         head_sha: str | None = None) -> list[dict]:
        """#7477: exact filters, never substitute another head's receipt."""

    @abc.abstractmethod
    def packet_members(self, *, item_ids: Sequence[int] | None = None,
                       package_ids: Sequence[int] | None = None) -> list[dict]:
        """#2443 : les appartenances de paquet, filtrées par unités
        (`item_ids`) ou par porteur (`package_ids`), les plus récentes
        d'abord. Chaque ligne porte `package_id`, `work_item_id`,
        `package_branch`, `base_sha`, `head_sha`, `unit_sha`, `source_sha`,
        `frozen_sha`, `recorded_by`, `recorded_ts`, l'état du porteur
        (`package_state`), son jalon de fusion (`package_merged_sha`) et sa
        tête gelée (`package_frozen_sha`, #3634) avec l'instant de ce gel
        (`package_frozen_ts`, #5470)."""

    @abc.abstractmethod
    def close_merged(self, item_id: int, *, current: str, sha: str, actor: str, note: str,
                     pr_ref: str | None, frozen_id: int | None = None,
                     landed: tuple[int, str] | None = None,
                     unfrozen: bool = False,
                     release_landed: tuple[int, str] | None = None) -> dict | None:
        """Fusion constatée (L29) : `current` → `merged` si le lot y est encore
        et, si `frozen_id` est donné, si ce jalon `frozen` est toujours le
        dernier gel du lot — `unfrozen` (#2444) : si le lot n'a toujours aucun
        gel (sinon None, rien d'écrit) ; journal et jalon
        `merged` (commit, auteur de la fusion) dans la même transaction.
        `landed` (#1567) : `(numéro, dépôt)` du numéro réellement atterri,
        écrit dans la même transaction."""

    @abc.abstractmethod
    def close(self, item_id: int, *, current: str, reason: str, superseded_by: int | None,
              sha: str = "", actor: str, note: str) -> dict | None:
        """Fermeture explicite (L29, #988) : `current` → `closed` (`abandoned` |
        `superseded` | `delivered` | `done`) si le lot y est encore, journal et
        jalon `closed` dans la même transaction ; `delivered` écrit en plus le
        jalon `delivered` (le `sha` de la tête relue, l'auteur) ; None sinon."""

    @abc.abstractmethod
    def reopen(self, item_id: int, *, note: str, actor: str) -> dict | None:
        """#10177 : `closed` → `intake` si le lot y est encore (et qu'aucun
        `superseded_by` ne le remplace), dans la même transaction : la
        fermeture est annulée (`close_reason` et `closed_at` effacés), les
        jalons `closed` et `delivered` actifs reçoivent `annulled = true`,
        un jalon `reopened` (acteur, motif) et l'événement de journal sont
        écrits. None si le lot n'est plus `closed` (course perdue) ; les
        jalons annulés restent lisibles, aucun n'est réécrit ni supprimé."""

    @abc.abstractmethod
    def rectify_close(self, item_id: int, *, current_reason: str, reason: str,
                      actor: str, note: str) -> dict | None:
        """Rectifie la raison d'une fermeture déjà écrite (#1280) : le lot reste
        `closed` — `closed_at` et le jalon `closed` sont conservés, la fermeture
        a bien eu lieu — seule la raison change (`superseded_by` est effacé) et
        l'événement est journalisé. None si le lot n'est plus `closed` avec
        `current_reason` (course perdue)."""

    @abc.abstractmethod
    def refresh_package_parents(self) -> int:
        """Recopie dans les lots le parent courant de leur fiche ; rend le nombre
        de lots changés."""

    # -- file d'amélioration (L119, décision 0037) ------------------------------
    @abc.abstractmethod
    def backlog_add(self, *, title: str, body: str, source: str, expected_value: str,
                    value_score: int, priority: int, team: str | None,
                    required_capabilities: list | None, package_id: str | None,
                    package_parent: str | None, note: str, actor: str,
                    app: str = "", estimate_minutes: int | None = None,
                    estimate_source: str | None = None, estimate_by: str | None = None,
                    change_size: str | None = None, footprint: list | None = None,
                    footprint_unknown: bool = False, open_cap: dict | None = None) -> dict:
        """Crée un élément de la file : un lot `improvement` en `intake`, sans
        assigné, et sa première ligne de journal ; rend le lot.

        `app`: its project (L118c), empty when unknown. #4117 : `estimate_minutes`
        (avec sa source et son auteur) et `change_size` sont posés en même temps
        que le lot et sa ligne d'historique (`work_item_estimates`), comme
        `work.add` (L157) ; `estimate_by` vaut `actor` quand il est omis.
        #4186 : `footprint` (chemins normalisés) est l'empreinte d'intake,
        écrite avec la création. #4818 : `footprint_unknown` (analyse
        inconnue) fait lire la politique du dépôt dans la même transaction,
        sous le verrou de la garde : le lot rendu porte `footprint_policy`,
        et le marqueur `.` sous `repository`."""

    @abc.abstractmethod
    def backlog_basket_add(self, *, key: str, title: str, expected_value: str, line: str,
                           value_score: int, priority: int, team: str | None,
                           required_capabilities: list | None, package_id: str | None,
                           package_parent: str | None, note: str, actor: str,
                           app: str = "", estimate_minutes: int | None = None,
                           estimate_source: str | None = None,
                           estimate_by: str | None = None,
                           change_size: str | None = None,
                           estimate_required: bool = False,
                           footprint: list | None = None,
                           footprint_unknown: bool = False,
                           open_cap: dict | None = None) -> dict:
        """#2584 (canon §2 l.129) : ajoute une ligne au panier ouvert `key`
        d'un chantier, ou ouvre ce panier ; rend le panier.

        Le panier est un lot `improvement` en `intake`, sans assigné, dont la
        `source` vaut `key` : la clé seule le désigne, l'équipe d'une ligne
        n'ouvre pas un second panier. La ligne s'ajoute au corps ; la valeur
        du panier est la plus haute de ses lignes, sa priorité la plus haute
        (le plus petit nombre), ses capacités exigées l'union des leurs, son
        équipe la première donnée (`team` de la ligne qui l'ouvre, sinon
        d'une suivante) ;
        `note` (qui commence par `BASKET_LINE_NOTE`) va au journal. Un panier
        déjà pris (assigné, ou sorti d'`intake`) est fermé aux lignes : la
        suivante ouvre un nouveau panier. Deux ajouts simultanés sur la même
        clé n'ouvrent jamais deux paniers (un écrivain par clé). Le lot rendu
        porte `basket_lines` (lignes au journal du panier) et `basket_opened`
        (vrai si cet ajout l'a ouvert).

        #4117 : l'estimation et la taille ne s'appliquent qu'au panier OUVERT
        par cet ajout ; une ligne ajoutée à un panier existant ne le réestime
        pas (aucun rétro-remplissage). `estimate_required` : un agent ne peut
        pas OUVRIR un panier sans estimation ni référence (L157) ; la garde
        est lue sous le verrou du panier, au point `opened`, pour qu'une ligne
        ajoutée à un panier déjà ouvert ne soit jamais refusée. Le refus lève
        `BasketEstimateRequired`, que `backlog.add` traduit.

        #4186 : `footprint` est l'union des chemins cités par cette ligne avec
        ceux déjà connus du panier (jamais un remplacement) ; l'empreinte est
        écrite avec la création de la ligne. #4818 : `footprint_unknown`,
        comme `backlog_add` — sous `repository`, le marqueur `.` s'unionne
        aux chemins des lignes précédentes, dans la transaction de la ligne."""

    @abc.abstractmethod
    def backlog(self, *, open_only: bool, limit: int,
                ready_only: bool = False) -> list[dict]:
        """Les éléments de la file dans l'ordre de prise (priorité, puis valeur
        décroissante, puis ancienneté). `open_only` : seulement ceux qu'on peut
        encore prendre (`intake`, ou `build` RENDU à la file par la limite
        d'en-cours §4 — `RETURNED_NOTE` postérieur à la dernière attribution —
        sans assigné) ; sinon tous les éléments non terminés. `ready_only`
        exclut les dépendances ouvertes avant la borne pour la prise
        automatique ; la liste ordinaire les conserve."""

    @abc.abstractmethod
    def auto_takes_since(self, seconds: float, note_prefix: str) -> int:
        """Nombre de prises automatiques (lignes de journal dont la note
        commence par `note_prefix`) sur les `seconds` dernières secondes, tous
        hôtes confondus."""

    @abc.abstractmethod
    def project_plan_rows(self, project: str, *, assignment_id: int | None = None,
                          chain_apps: list[str] | None = None) -> list[dict]:
        """#4174: open dispatch readiness (bugs and evolutions, not the L119
        improvement queue), with `footprint_overlap` (#4173); assignment_id
        limits to target and unassigned bugs. #11407: `chain_apps` reads
        chained sub-lots (`chain_owner`)."""
        raise NotImplementedError

    @abc.abstractmethod
    def unassigned_lots(self, limit: int | None,
                        chain_apps: list[str] | None = None) -> list[dict]:
        """L165 : les lots du projet encore à confier (`intake`, ou `build`
        RENDU à la file par la limite d'en-cours §4 : `RETURNED_NOTE` postérieur
        à la dernière attribution, il garde son état et sa branche —, sans
        assigné, hors file d'amélioration, sans dépendance non fusionnée), dans
        l'ordre de prise : priorité, puis les `build` avant les `intake` à
        priorité égale, puis dates prévues (début, fin, livraison ; sans date en
        dernier), puis ancienneté. Chaque ligne ajoute `lot_team` (équipe du lot,
        sinon de sa fiche ou de la fiche parente, sinon son application),
        `pending_decision` (une demande de décision attend sur le lot),
        `decision_milestone` (un jalon de décision ouvert y est rattaché) et
        `returned_to_queue` (§4, le lot `build` a été rendu ; `false` pour un
        `intake`). #3447 : un lot réservé à un exécutant externe
        (`external_executor`) n'est pas offert — le filtre précède le LIMIT,
        comme les dépendances.
        `limit=None` reads the full queue for project phase selection (#4174).
        #1193: a lot whose explicit prerequisite is not finished is excluded —
        the ready intake never offers a lot that cannot be started.
        #2252 : « finished » veut dire fusionné (`merged`/`promoted`/`closed`) :
        un bloqueur en `qa`, même à verdict favorable, garde une tête qui peut
        encore changer ; la règle est celle de `work show` et de
        « planned: waiting on lots ».
        #11407 : `chain_apps` (projets au réglage `chained_sublots`) rend aussi
        le sous-lot dont les prérequis non fusionnés sont gelés et portés par
        UN agent, avec `chain_owner` : lui seul peut le prendre. Sans réglage,
        `chain_owner` est NULL et rien ne change."""

    @abc.abstractmethod
    def review_proposals(self, limit: int, *, proposal_prefix: str,
                         window_s: float = 21600.0) -> list[dict]:
        """#1677 (c) : les lots en `qa` qui attendent un geste de relecture —
        sans verdict COURANT (une relecture est due) ou à verdict courant
        bloquant (une correction est due) — avec leur auteur, leur branche,
        leur tête gelée, leur équipe résolue (`lot_team`) et les colonnes du
        lot dont la prise a besoin.

        Un lot déjà muni d'un relecteur désigné, ou sans tête gelée, est
        écarté ; un lot dont une proposition (`proposal_prefix` au journal) a
        moins de `window_s` n'est pas reproposé. Le verdict retenu est celui
        qui nomme le dernier gel (#1677 B1) : un `ok` périmé par un regel ne
        dispense pas de la relecture."""

    @abc.abstractmethod
    def claim_review_proposal(self, item_id: int, *, agent: str, kind: str,
                              proposal_prefix: str, window_s: float,
                              actor: str) -> bool:
        """#1738 (N5/N7) : enregistre la proposition d'un lot en `qa` sous un
        verrou consultatif par lot — le contrôle (fenêtre `window_s`,
        `proposal_prefix` au journal, lot encore en `qa`, agent différent de
        l'assigné), la désignation du relecteur (#705, pour `kind='review'`)
        et la note tiennent ensemble. Rend False sans rien écrire si un autre
        passage a déjà proposé le lot, si le lot n'est plus en `qa`, ou si
        l'agent en est l'assigné — deux passages (hôtes distincts) ne
        proposent jamais le même lot deux fois. #1738 R1 (B1) : sous le
        verrou, le lot est revalidé avec le prédicat de `review_proposals`
        (relecteur vide, verdict courant, gel) et `kind` doit y correspondre ;
        le relecteur n'est posé que s'il est encore vide (compare-and-set)."""

    @abc.abstractmethod
    def assignment_events(self, item_id: int, prefixes: Sequence[str]) -> list[dict]:
        """L233b : la dernière ligne de journal du lot dont la note commence
        par l'un des `prefixes` (une attribution), puis sa ligne la plus
        ancienne (la création), du plus récent au plus ancien — quelle que
        soit la longueur du journal."""

    @abc.abstractmethod
    def handoff_lots(self, assignee: str, limit: int) -> list[dict]:
        """L233b : les lots `intake` et `build` de `assignee`, hors file
        d'amélioration, dans l'ordre de `unassigned_lots`. Chaque ligne ajoute
        `lot_team`, `pending_decision`, `decision_milestone` (comme
        `unassigned_lots`), `package_team` (équipe de la fiche, pour
        `projects.lot_project`) et `frozen_ts` (dernier jalon de gel, None
        sans gel)."""

    # -- issues GitHub des lots (L126) ------------------------------------------
    @abc.abstractmethod
    def issue_feed(self, limit: int) -> list[dict]:
        """Les lots que la projection en issues examine : ouverts, porteurs
        d'une `issue_ref`, ou pinnés sur une révision Process (#2130/D : un
        cœur `merged` reste projeté ouvert), les `limit` plus récents, par id
        croissant. Chaque ligne ajoute l'équipe de la fiche du plan
        (`package_team`), l'équipe, le chantier et l'hôte de l'assigné au
        registre (`assignee_team`, `assignee_chantier`, `assignee_host`), et
        la révision Process du lot (`workflow_ref`, `workflow_stage`,
        `workflow_version` ; `''`, NULL, 0 sur une base pré-0452). Une
        instruction."""

    @abc.abstractmethod
    def set_issue_ref(self, item_id: int, issue_ref: str | None, *,
                      current: str | None,
                      migration_repo: object = UNCHECKED) -> bool:
        """Pose `issue_ref` si le lot porte encore `current` (NULL et chaîne
        vide confondus) : faux si la valeur a changé entre-temps (un autre
        projecteur l'a posée). Ni journal ni `updated_at` : une projection
        n'est pas une activité du lot.

        #1654 : `migration_repo` est l'observation de l'appelant ; fournie,
        elle resserre le CAS sur la réservation (`IS NOT DISTINCT FROM`, NULL
        compris), pour qu'une réservation prise entre la lecture et l'écriture
        ne passe pas en silence. `UNCHECKED` (défaut) garde le CAS d'origine."""

    @abc.abstractmethod
    def recent_or_cited(self, *, since_ts: float, ids: Sequence[int]) -> list[dict]:
        """L130 : les lots créés depuis `since_ts`, et ceux dont le numéro est
        dans `ids` (cités par un message), quel que soit leur âge : `id`,
        `title`, `source`, `body`, `created_ts`. Lecture seule."""


# --------------------------------------------------------------------------
# plan de travail (`work_packages`, L29) : copie des fiches WorkPackage
# --------------------------------------------------------------------------

class WorkPackages(Domain):
    """Fiches WorkPackage du canon, recopiées par `canon sync` (déclaratif)."""

    @abc.abstractmethod
    def all(self, *, include_absent: bool = False) -> list[dict]:
        """Les fiches (présentes au canon seulement, sauf `include_absent`), par id :
        id, kind, title, parent, responsible, team, scope (liste ou None),
        status, canon_ref, canon (L42 ; NULL = canon par défaut), present, synced_ts ;
        L96 : dates du canon `start_on`, `end_on`, `delivery_on` et dates posées
        dans ameesh `planned_start`, `planned_end`, `planned_delivery`,
        `planned_source`, `planned_by` (jours ISO ou None)."""

    @abc.abstractmethod
    def get(self, ident: str) -> dict | None:
        """Une fiche (présente ou retirée), ou None."""

    @abc.abstractmethod
    def upsert(self, row: dict) -> None:
        """Écrit une fiche (présente)."""

    @abc.abstractmethod
    def retire(self, idents: Sequence[str]) -> int:
        """Marque ces fiches retirées du canon (`present` faux, jamais effacées)."""

    @abc.abstractmethod
    def lock_sync(self) -> None:
        """Verrou transactionnel des fiches, pris AVANT leur lecture (L42/0031) :
        un par SCHÉMA, tous canons confondus — les identifiants de paquets sont
        globaux, le premier canon qui en déclare un le garde — et le même pour
        toute écriture de `canon` (`canon.rebase_default`). À appeler dans une
        transaction ouverte : il tient jusqu'au COMMIT, comme
        `authenticators.lock_registry`. L'attente du verrou ne compte pas dans
        le `statement_timeout` de la session (un premier sync long ne fait pas
        échouer les suivants), mais elle reste BORNÉE (#1747) : par le
        `lock_timeout` que le pilote Postgres pose le temps de la prise, et,
        sous psql, par le délai client de chaque instruction
        (`statement_timeout` + 5 s) — la plus courte des deux s'applique."""


# --------------------------------------------------------------------------
# actions et porte (`actions`, `action_attempts`, `action_events`)
# --------------------------------------------------------------------------

class Actions(Domain):
    """Actions, tentatives et journal.

    `launch`, `settle` et `replace` sont chacune UNE transaction qui prend ses
    verrous puis recontrôle les échéances (reçu : exp, iat ; grant : until) à
    l'heure réelle de la base, après le dernier verrou et avant d'écrire ;
    elles rendent une ligne `result` / `detail` (et les champs propres à la
    transition), jamais une exception pour un refus.
    """

    @abc.abstractmethod
    def get(self, action_id: str, *, with_receipts: bool) -> dict | None:
        """Une action (avec ses reçus si demandé), ou None."""

    @abc.abstractmethod
    def recent(self, *, state: str | None, project: str | None, limit: int) -> list[dict]:
        """Actions, de la plus récente à la plus ancienne."""

    def reserved(self, operations, *, since_ts: float, until_ts: float) -> list[dict]:
        """#7631 : actions des `operations` proposées dans [since, until[, de
        la plus ancienne à la plus récente, avec `auth_receipt`."""
        raise NotImplementedError

    @abc.abstractmethod
    def attempts(self, action_id: str) -> list[dict]:
        """Tentatives de l'action, dans l'ordre."""

    @abc.abstractmethod
    def events(self, action_id: str) -> list[dict]:
        """Journal de l'action, dans l'ordre."""

    @abc.abstractmethod
    def log_event(self, action_id: str, attempt_no: int, event: str, from_state: str | None,
                  to_state: str | None, actor: str, note: str) -> None:
        """Événement informatif du journal (sans transition)."""

    @abc.abstractmethod
    def last_event_note(self, action_id: str, event: str) -> str | None:
        """Note du dernier événement `event` de l'action, ou None."""

    @abc.abstractmethod
    def decision_queues(self) -> tuple[list[dict], list[dict], list[dict]]:
        """(à approuver avec reçu, issue inconnue non remplacée, lancées échues)."""

    @abc.abstractmethod
    def covering_grants(self, action_id: str, amount: int, connector: str, operation: str,
                        action_class: str, currency: str | None,
                        canon: str = "", proposed_by: str = "",
                        target: str = "") -> list[dict]:
        """Grants vivants qui couvrent l'action (pré-filtre sans verrou), avec
        `live` : une réservation vivante de l'action existe déjà. L44 : seuls
        ceux dont l'authentificateur est déclaré par `canon`. #7629 : seuls
        ceux dont le bénéficiaire couvre `proposed_by` et dont une cible couvre
        `target` ; #10068 : seuls ceux dont la contrainte de destinataires
        couvre une cible `email:` ; la réservation recontrôle tout sous
        verrou."""

    @abc.abstractmethod
    def recap(self, proposed_by: str, since_ts: float, until_ts: float,
              project: str | None = None) -> list[dict]:
        """Actions proposées par `proposed_by` dans la fenêtre (#7629).

        Chaque ligne porte sa nature (`auth_kind`, `auth_grant_id`,
        `policy_version`) et `refused` : une décision `deny` a annulé l'action
        (événement `cancelled` avec la note du refus). Le classement par issue
        de charte est fait par `actions.recap`."""

    @abc.abstractmethod
    def launched(self, *, action_id: str | None, grace: float, force: bool) -> list[dict]:
        """Actions `launched` dont l'échéance + `grace` est passée (toutes si `force`)."""

    @abc.abstractmethod
    def propose(self, *, action_id: str, project: str, work_item: int | None,
                proposed_by: str, connector: str, operation: str, target: str,
                args_json: str, action_class: str, amount: int | None,
                currency: str | None, policy_version: str, digest: str, dedupe: str,
                requires_receipt: bool, approvers_json: str, note: str) -> None:
        """Enregistre une action `proposed`. #7865 : les colonnes de dépense
        (`recurrence`, fournisseur, objet) sont dérivées de `args.spend`, le
        JSON signé, par le pilote de stockage."""

    @abc.abstractmethod
    def bind(self, action_id: str, *, from_states: tuple, digest: str, auth: dict,
             by: str, policy_version: str | None = None,
             new_digest: str | None = None) -> bool:
        """Lie une autorisation (`→ approved`) si l'action est encore dans
        `from_states`, non remplacée, d'empreinte `digest`.

        #7629 : `policy_version` / `new_digest` recopient la version de charte
        du grant permanent et l'empreinte recalculée, dans la même écriture."""

    @abc.abstractmethod
    def launch(self, action_id: str, *, digest: str, auth_kind: str, auth_nonce: str | None,
               auth_grant_id: int | None, by: str, timeout: float,
               clock_skew: int) -> dict | None:
        """approved → launched + consommation du nonce ou réservation + tentative."""

    @abc.abstractmethod
    def settle(self, action_id: str, attempt: int, *, from_state: str, state: str,
               external_ref: str | None, error: str | None, by: str, note: str,
               settled_by: str, stale_after: float | None) -> dict | None:
        """Issue d'une tentative, par transition conditionnelle depuis `from_state`."""

    @abc.abstractmethod
    def replace(self, action_id: str, *, digest: str, new_id: str, new_digest: str,
                receipt_json: str, approver: str, nonce: str, challenge: str,
                authenticator_id: int, by: str, clock_skew: int) -> dict | None:
        """Consomme la décision « assumer le doublon » et crée l'action qui remplace."""

    @abc.abstractmethod
    def cancel(self, action_id: str, *, by: str, note: str) -> bool:
        """`proposed | approved | failed → cancelled` ; faux sinon."""


class ActionSource(Domain):
    """Lecture SEULE, par ameesh-approve, de la table d'actions configurée
    (`action_table`, `actions` par défaut ; nom d'identifiant SQL simple,
    refusé sinon) : le service relit l'action lui-même, jamais un texte
    d'agent, et vérifie d'abord que la table a les colonnes de l'empreinte."""

    @abc.abstractmethod
    def columns(self, table: str) -> set:
        """Noms des colonnes vivantes de `table` ; vide si elle n'existe pas."""

    @abc.abstractmethod
    def rows(self, table: str, action_id: str, columns) -> list[dict]:
        """Lignes de `table` pour cet `action_id`, réduites aux `columns`
        nommées (jamais `*` : le rôle d'approve n'a de droits que sur elles)."""


# --------------------------------------------------------------------------
# canon : état par hôte, colonnes déclaratives, retrait, éphémères
# --------------------------------------------------------------------------

class Canon(Domain):
    """Ce que `canon sync` écrit au registre (§4.4) : état du canon de l'hôte
    (`canon_state`), colonnes DÉCLARATIVES des agents, arrêt d'un agent
    retiré du canon. Jamais les colonnes d'état (bail, session, dépense,
    consigne), sauf `status` / `status_text` d'un agent retiré ou réintégré."""

    @abc.abstractmethod
    def record_state(self, host: str, status: str, *, root: str, source: str,
                     commit: str | None, good: bool, diagnostic: str,
                     canon: str = "", canon_id: str | None = None,
                     expected: str | None = None,
                     refused_commit: str | None = None) -> str | None:
        """Écrit l'état du canon de l'hôte ; le dernier commit valide ne suit que
        `good`. L42 (0031) : clé (host, canon), '' = canon par défaut ;
        `canon_id` : identifiant réel du canon (gardé s'il n'est pas fourni).

        #3955 : `expected` (None : sans condition) rend l'avance du dernier
        commit valide CONDITIONNELLE — la valeur enregistrée doit encore valoir
        `expected` ('' : aucune) pour que `last_good_commit` / `last_good_at`
        suivent `commit` ; une synchronisation concurrente qui a avancé la
        ligne entre la lecture et l'écriture est donc détectée. #3964 : la
        provenance (statut, racine, source, diagnostic, horodatage) suit le
        même CAS — une écriture au CAS perdu laisse celle du gagnant. Rend la
        valeur EFFECTIVE de `last_good_commit` après l'écriture (None :
        aucune) : l'appelant qui attend `commit` sait que son écriture a été
        retenue, sinon il relit et rejoue (cas d'usage
        `canon_sync.record_state`).

        #8340 : `refused_commit` est le commit complet qu'un module a refusé
        (`canon refuse`), gardé à part de `last_good_commit`. Un état `ok`
        l'efface, un état non-`ok` le remplace (None l'efface aussi)."""

    @abc.abstractmethod
    def state(self, host: str, canon: str = "") -> dict | None:
        """Dernier état enregistré du canon `canon` ('' : par défaut) de l'hôte, ou None."""

    @abc.abstractmethod
    def states(self, host: str) -> list[dict]:
        """Tous les états enregistrés pour l'hôte, un par canon (L42)."""

    @abc.abstractmethod
    def status_rows(self, host: str | None = None) -> list[dict]:
        """#9660 : statut, diagnostic, commits et `status_since_ts` (0628) de
        chaque canon de chaque hôte (ou de `host`) ; lève si le schéma n'a
        pas encore la colonne."""

    @abc.abstractmethod
    def claim_commit(self, host: str, old: str, new: str, canon: str = "") -> bool:
        """#793 : avance le repère d'envoi `process_commit` de `old` à `new`,
        si aucune autre synchronisation ne l'a fait ; False sinon. NULL :
        initialiser depuis `last_good_commit`. `record_state` ne touche jamais
        ce repère. Dans la transaction de l'appelant, la ligne reste verrouillée
        jusqu'à son commit."""

    @abc.abstractmethod
    def key_for_root(self, host: str, root: str) -> str | None:
        """Clé (non vide) d'un canon non par défaut déjà enregistré pour l'hôte
        avec cette racine, ou None (L42 : identité d'un canon illisible)."""

    @abc.abstractmethod
    def record_auth_state(self, host: str, status: str, diagnostic: str,
                          canon: str = "", *, quiet_prefix: str = "") -> dict | None:
        """Atomic transition; returns the previous state under its row lock.

        quiet_prefix marks only a first transient error (previous status not
        error); a repeated error stores the unmarked diagnostic atomically.
        """

    @abc.abstractmethod
    def close_others(self, host: str, keep: Sequence[str], diagnostic: str) -> list[str]:
        """Passe `invalid` les états `ok` de l'hôte dont la clé n'est pas dans
        `keep` (canons retirés de la configuration, L42) ; rend leurs clés."""

    @abc.abstractmethod
    def claim_sync(self, host: str, canon: str, token: str, interval_s: float,
                   takeover: str | None = None) -> bool:
        """Claim one periodic sync per host/canon/interval in a short statement.
        #5493: `takeover` (a signature) also claims before the interval when
        no claim is pending and the completed one has another signature."""

    @abc.abstractmethod
    def complete_sync(self, host: str, canon: str, token: str, signature: str) -> None:
        """Publish completion only if this claim is still current. #5653: the
        completion time is published with it (`shared_sync.completed_age_s`)."""

    @abc.abstractmethod
    def renew_sync(self, host: str, canon: str, token: str) -> bool:
        """#5854: keep this pending claim fresh while its live holder syncs.

        Returns False (and writes nothing) once the claim was replaced,
        completed, or released: a late beat must not revive a claim that
        `fail_sync` freed or extend one that `complete_sync` published.
        """

    @abc.abstractmethod
    def fail_sync(self, host: str, canon: str, token: str) -> None:
        """#5493/#5649: a claimed sync that raised releases its claim, only if
        this claim is still current. The last completed result is kept while
        the canon state is still `ok` (the caller compares signatures); it is
        withdrawn when the failure recorded a non-ok state."""

    @abc.abstractmethod
    def confirm_fresh(self, host: str, canon: str, *, commit: str, root: str,
                      max_span_s: float) -> dict | None:
        """#8354 : rafraîchit SEULEMENT `checked_at` d'un canon inchangé.

        Une seule instruction conditionnelle : la ligne (host, canon) doit
        être encore `ok`, au `last_good_commit` `commit`, à la racine `root`,
        et sa dernière application complète (`last_good_at`) dater de moins
        de `max_span_s` secondes (horloge de la base). Une invalidation
        concurrente au même commit, un commit avancé ou une application trop
        ancienne ne sont jamais recouverts : None, rien d'écrit. Rend
        `checked_ts` et `last_good_ts` (époque) sinon."""

    @abc.abstractmethod
    def shared_sync(self, host: str, canon: str) -> dict | None:
        """Last completed state, kept while a newer claim is pending (#5493)
        and after a claim that failed on an `ok` state (#5649); None if no
        sync ever completed, or the last completed one was withdrawn. #5653:
        `completed_age_s` carries its age in seconds on the database clock
        (None when no usable completion time is known: not reusable). #5688:
        migration 0542 keeps the claim that produced the result in
        `sync_completed_claim_at` for every writer, so a runner still on the
        pre-0541 code dates its completion even after a following claim; a
        newer pending claim never dates the previous result."""

    @abc.abstractmethod
    def lock_default_state(self, host: str) -> dict | None:
        """L46 : la ligne '' (canon par défaut) de l'hôte, lue `FOR UPDATE`
        (dans la transaction de l'appelant), ou None."""

    @abc.abstractmethod
    def set_default_id(self, host: str, canon_id: str) -> None:
        """L46 : inscrit l'identifiant du canon par défaut sur la ligne '' de
        l'hôte (dans la transaction du rebase)."""

    @abc.abstractmethod
    def flag_default(self, host: str, status: str, diagnostic: str) -> None:
        """L46 : statut et diagnostic de la ligne '' seulement (ni racine, ni
        source, ni identifiant)."""

    @abc.abstractmethod
    def rebase_default(self, host: str, previous: str, new_default: str = "") -> dict:
        """Changement de canon par défaut (L42) : les lignes sans canon de
        l'hôte (et les paquets sans canon) reçoivent l'identifiant `previous`.
        L44 : les actions aussi ('' → `previous`, puis `new_default` → '').
        L46 : les lignes (agents, éphémères compris, et paquets) du nouveau
        canon par défaut `new_default` repassent à NULL.
        #1464 (N2 #793) : l'état recopié sous la clé `previous` emporte le
        repère d'envoi `process_commit` — sans lui, les règles déjà poussées
        repartent une fois (repli sur `last_good_commit`)."""

    @abc.abstractmethod
    def host_rows(self, host: str, names: Sequence[str]) -> list[dict]:
        """Agents de l'hôte (et ceux nommés) avec colonnes déclaratives, statut,
        `lease_epoch`, `profile_fresh` et `in_turn`."""

    @abc.abstractmethod
    def lot_projects(self) -> list[str]:
        """L243 : les projets des lots (`app`), distincts."""

    @abc.abstractmethod
    def write_declared(self, name: str, values: dict) -> bool:
        """Écrit les colonnes déclaratives (crée l'agent au besoin) et le profil
        évalué des valeurs écrites, dans la même instruction. Retourne False
        si le CAS refuse une lecture périmée : la politique n'est pas appliquée."""

    @abc.abstractmethod
    def set_election(self, name: str, releve: str, candidats: Sequence[str] | None,
                     *, canon: str) -> None:
        """L165 (EP1) : écrit `releve` / `candidats` de la ligne du canon et
        retire les verdicts de candidats qui ne sont plus des candidats (ou
        tous si le rôle redevient `hote`). Ne déplace jamais l'agent."""

    @abc.abstractmethod
    def write_candidate(self, name: str, host: str, *, canon: str, cwd: str | None,
                        ok: bool | None, diagnostic: str, ref: str | None,
                        harness: str | None, provider: str | None,
                        model: str | None, credential_mode: str | None,
                        preference_rank: int | None = None) -> None:
        """L165 (EP1) : inscrit le verdict de placement de `name` sur l'hôte
        candidat `host` (profil évalué calculé dans la même instruction), pour
        que la réclamation depuis cet hôte soit jugée sur SA politique."""

    @abc.abstractmethod
    def candidate_names(self, host: str, canon: str = "") -> list[str]:
        """L165 (EP1) : noms des agents qui ont un verdict de candidat sur
        `host`, pour que le sync de CET hôte voie aussi les fiches retirées
        dont la ligne est encore chez un autre détenteur."""

    @abc.abstractmethod
    def close_candidates(self, name: str, *, canon: str, diagnostic: str) -> None:
        """L165 (EP1) : ferme TOUS les verdicts candidats d'un agent dont la
        fiche est en erreur (responsable non résolu, candidat non admis…),
        quel que soit l'hôte qui l'a constaté. Laisse `releve` intact ; une
        synchronisation ultérieure rouvrira les hôtes valides."""

    @abc.abstractmethod
    def clear_candidate(self, name: str, host: str, *, canon: str) -> None:
        """L165 (EP1) : retire le verdict candidat de `name` sur `host` (hôte
        qui n'est plus admis), sans toucher aux autres candidats."""

    @abc.abstractmethod
    def sync_external_responsible(self, name: str, responsible: str | None,
                                  owner) -> None:
        """Update only the responsible of an existing external session."""

    @abc.abstractmethod
    def clear_responsible(self, name: str, host: str,
                          owner: tuple[str, bool] | None = None) -> None:
        """Vide le responsable d'un agent non éphémère de l'hôte ; `owner`
        (L42) : (id, défaut) du canon auquel la ligne doit appartenir."""

    @abc.abstractmethod
    def set_placement(self, name: str, host: str, *, ok: bool | None, diagnostic: str,
                      ref: str | None, profile: str | None) -> None:
        """Écrit un verdict de placement s'il change ; profil None : le profil
        courant de la ligne, calculé dans la même instruction."""

    @abc.abstractmethod
    def lineage_rows(self) -> list[dict]:
        """Éphémères et leurs créateurs, avec verdicts et profil courant."""

    @abc.abstractmethod
    def revive(self, name: str, text: str, stop_mark: str) -> bool:
        """Un agent arrêté par sync (`status_text` commençant par `stop_mark`)
        repart `idle` ; faux s'il n'est pas dans ce cas."""

    @abc.abstractmethod
    def clear_pending_stop(self, name: str, pending_mark: str) -> None:
        """Efface la marque d'arrêt demandé en fin de tour."""

    @abc.abstractmethod
    def move_host(self, name: str, host: str, *, target: str, canon_ref: str,
                  diagnostic: str, ref: str | None) -> None:
        """Suit un déplacement décidé au canon : placement à réévaluer sur `target`."""

    @abc.abstractmethod
    def relocate(self, name: str, host: str, *, target: str, canon_ref: str,
                 diagnostic: str, ref: str | None, keep_session: bool,
                 owner: str, epoch: int, summary: str = "") -> dict | None:
        """Déplace l'exécution vers un autre hôte ADMIS (L31, 0028), entre deux
        tours : `host` devient `target`, le verdict de placement est effacé (le
        sync de l'hôte d'arrivée le réévalue). `keep_session` conserve la
        session native (stockage partagé) ; sinon elle est oubliée et `summary`
        ouvre la consigne en attente (rotation avec résumé).

        Fencé par le bail : verrou de ligne d'abord, puis recontrôle DANS
        l'écriture que `owner`/`epoch` détiennent toujours un bail VIVANT, que
        l'agent n'est pas en tour, et que `target` figure encore dans les
        hôtes admis. Rend la ligne (`name`, `host`), ou None (worker périmé,
        tour en cours, destination plus admise)."""

    @abc.abstractmethod
    def relocate_operator(self, name: str, host: str, *, target: str, canon_ref: str,
                          diagnostic: str, ref: str | None, keep_session: bool,
                          runner_stale_s: float, summary: str = "",
                          source_stopped: bool = False) -> dict | None:
        """Déplacement MANUEL d'un agent `releve: hote` entre deux hôtes admis
        (lot #3299), sans bail vivant de l'appelant.

        Mêmes gardes que `relocate` (hôte d'arrivée dans `admitted_hosts`,
        aucun tour en cours, aucun handoff ouvert, aucun `host_hold` sur
        l'arrivée), sauf le bail : il n'est pas exigé quand l'exécuteur de
        départ est arrêté — `runner_seen_at` plus vieux que `runner_stale_s`
        (horloge de la base), `runner_seen_host` d'un autre hôte, ou
        `source_stopped` (preuve locale : l'unité de l'exécuteur est
        inactive, et le dernier relevé vient bien de l'unité DE CET agent,
        `runner_seen_owner` = `runner-<nom>@…` ; le gabarit systemd répond
        `inactive` pour tout nom jamais instancié). Un bail VIVANT n'est
        accepté que dans ce cas : un exécuteur qui sert encore l'agent n'est
        jamais dépossédé en silence. Un agent `releve: election` est refusé
        (son élection déplace son bail).

        `host` est l'hôte attendu (recontrôlé sous le verrou). `keep_session`
        garde la session native et la consigne ; sinon la session est oubliée,
        `session_reset_at` posé, le statut remis à `queued` (sauf `stopped`,
        conservé) et `summary` ouvre la consigne en attente.

        Le bail de la source est **révoqué dans la même écriture**, même avec
        `keep_session` : `lease_owner` et `lease_expires_at` vidés,
        `lease_epoch` incrémenté. `renew` et `begin_turn` ne contrôlent que
        owner/epoch, pas l'hôte ; sans cette révocation, un exécuteur de départ
        encore vivant garderait l'agent et l'arrivée ne pourrait pas le
        réclamer (B1 des deux relectures, #3299). Rend la ligne (`name`,
        `host`, et le bail révoqué `previous_lease_owner` /
        `previous_lease_epoch`), ou None si une garde a changé depuis la
        lecture."""

    @abc.abstractmethod
    def stop_removed(self, name: str, host: str, *, pending_text: str,
                     stop_text: str, owner: tuple[str, bool] | None = None,
                     expected_lease_epoch: int | None = None) -> dict | None:
        """Arrête un agent retiré du canon (sauf en plein tour : arrêt demandé) ;
        rend name et status, ou None s'il n'y avait rien à faire. `owner` (L42) :
        (id, défaut) du canon auquel la ligne doit appartenir — jamais celle
        d'un autre canon. `expected_lease_epoch` (L165) : le retrait constaté
        sur un AUTRE hôte que celui de la ligne ne s'applique que si le bail
        n'a pas changé depuis la lecture (aucune réclamation concurrente
        n'est tuée)."""


class Ephemerals(Domain):
    """Agents éphémères (R14) : créés depuis la ligne de leur créateur."""

    @abc.abstractmethod
    def creator(self, name: str) -> dict | None:
        """Le créateur : responsable, éphémère, statut, capacités, `alive`."""

    @abc.abstractmethod
    def create(self, name: str, creator: str, *, cwd: str | None,
               ttl_seconds: float, host: str | None = None,
               admitted_hosts: Sequence[str] | None = None,
               credential_mode: str | None = None,
               placement: dict | None = None,
               evaluated_profile: dict | None = None,
               evaluated_identity: dict | None = None,
               profile: dict | None = None,
               context: dict | None = None,
               pod_request: dict | None = None) -> dict | None:
        """Crée l'éphémère atomiquement (INSERT … SELECT sur la ligne du
        créateur) ; None si le nom est pris ou si le créateur a changé.

        Sans `host` : comportement R14, l'enfant hérite de l'hôte, du dossier
        et du verdict de placement du créateur (un verdict admis n'est hérité
        que si le profil est encore celui évalué).

        Avec `host` (#7107, avatar B5) : l'enfant est placé sur cet hôte, avec
        `admitted_hosts` (le sien seulement), `credential_mode` et le verdict
        `placement` (`{ok, diagnostic, ref}`) évalué pour cet hôte. Son
        `placement_profile` est calculé sur la ligne écrite (hôte, harnais,
        fournisseur, modèle, mode), jamais recopié du créateur. Le dossier
        `cwd` est celui de l'enfant ; None n'hérite pas de celui du créateur.
        `evaluated_profile` (`{harness, provider, model}`) est le profil que le
        verdict a jugé : l'INSERT refuse de copier du créateur des valeurs
        différentes (profil jamais évalué). `evaluated_identity`
        (`{host, responsible, created_by, lineage}`) est l'identité de lignée
        au moment du choix : l'INSERT refuse un parent déplacé, un responsable
        changé, un `created_by` modifié ou un ancêtre revenu sur l'hôte
        d'arrivée.

        `pod_request` (#7697) : la demande enfant pod (`pod_requests`) est
        écrite dans la MÊME transaction que l'enfant. Un enfant porté par un
        pod n'existe jamais sans sa demande, et une demande ne survit pas à
        un refus d'insertion.

        #7034 : `profile` (outils/MCP, écrit dans `spawn_profiles`) et
        `context` (extrait borné, écrit dans `spawn_contexts`) sont posés dans
        la MÊME transaction que l'enfant : un enfant restreint n'existe jamais
        sans sa liste, et un contexte ne survit pas à un refus."""

    @abc.abstractmethod
    def discard(self, name: str) -> str:
        """Nettoie un enfant dont le démarrage pod a échoué : supprime la
        ligne si aucun bail n'est vivant, sinon l'arrête et l'expire.
        Rend `deleted`, `stopped` ou `missing`."""

    @abc.abstractmethod
    def exists(self, name: str) -> bool:
        """Un agent de ce nom existe-t-il ?"""

    @abc.abstractmethod
    def profile(self, child: str) -> dict | None:
        """Le profil effectif d'un enfant restreint, ou None."""

    @abc.abstractmethod
    def context(self, child: str) -> dict | None:
        """L'extrait de contexte confié au démarrage, ou None."""

    @abc.abstractmethod
    def next_report_seq(self, child: str) -> int:
        """Compteur monotone des rapports progress/question de cet enfant."""

    @abc.abstractmethod
    def set_report(self, child: str, *, started: bool = False,
                   final: str | None = None) -> dict | None:
        """Pose `started_at`/`final_at` (idempotent), rend l'état du rapport."""

    @abc.abstractmethod
    def report(self, child: str) -> dict | None:
        """L'état des rapports started/final de l'enfant."""

    @abc.abstractmethod
    def expired_children(self, parent: str, *, limit: int = 16) -> list[dict]:
        """Enfants échus du parent qui n'ont pas encore de rapport final."""

    @abc.abstractmethod
    def purge_context(self, child: str) -> None:
        """Supprime l'extrait de contexte d'un enfant clos (le profil reste,
        sans secret, pour l'audit de la liste appliquée)."""


# --------------------------------------------------------------------------
# registre des authentificateurs (§8.2) : verrou, journal des synchronisations
# --------------------------------------------------------------------------

class RegistryLockError(RuntimeError):
    """Écriture du registre des authentificateurs hors du chemin autorisé."""


#: preuve réservée aux pilotes : seul `Authenticators.lock_registry` d'un
#: pilote rend un jeton (jamais un module métier)
_LOCK_PROOF = object()


class RegistryLock:
    """Jeton : le verrou du registre est pris dans la transaction de `db`.

    Rendu par `lock_registry` seulement (le constructeur refuse tout autre
    appelant) ; l'écriture du registre revérifie de toute façon, auprès de la
    base, que la session de `db` détient le verrou avant d'écrire."""

    __slots__ = ("db",)

    def __init__(self, db: Any, proof: object = None):
        if proof is not _LOCK_PROOF:
            raise RegistryLockError("RegistryLock: only issued by receipts.lock_registry")
        self.db = db


class Authenticators(Domain):
    """Registre de confiance des authentificateurs (`authenticators`), son
    verrou et le journal des synchronisations (`authenticator_syncs`).

    L44 (0031) : registre et journal PAR CANON (`canon` : '' = canon par
    défaut, l'identifiant du canon sinon) ; le verrou reste unique."""

    @abc.abstractmethod
    def lock_registry(self) -> RegistryLock:
        """Prend le verrou TRANSACTIONNEL du registre (clé du seul registre du
        schéma) dans la transaction courante ; rend son jeton. Réentrant."""

    @abc.abstractmethod
    def registry_lock_held(self) -> bool:
        """La session courante détient-elle le verrou du registre ?"""

    @abc.abstractmethod
    def under_registry_lock(self, work: Callable[[RegistryLock], Any]) -> Any:
        """UNE transaction : verrou du registre pris AVANT tout contrôle, puis
        `work(jeton)` (contrôles, lectures et écritures par `jeton.db`), puis
        COMMIT ; toute exception annule la transaction entière."""

    @abc.abstractmethod
    def canon_refs(self, revocations: Sequence[str], canon: str = "") -> list[dict]:
        """`canon_ref` distincts des lignes du canon, actives ou révoquées par sync."""

    @abc.abstractmethod
    def last_sync(self, canon: str = "") -> dict | None:
        """Dernière synchronisation appliquée du canon (son journal), ou None."""

    @abc.abstractmethod
    def journal_head(self, canon: str = "") -> int | None:
        """Id de la dernière ligne du journal du canon, ou None s'il est vide."""

    @abc.abstractmethod
    def append_sync(self, *, root_member: str, root_commit: str, commits_json: str,
                    branch: str, trust: str, host: str, summary_json: str,
                    expected: int | None, canon: str = "") -> bool:
        """Journalise une synchronisation du canon SI la dernière ligne de son
        journal est encore `expected` (sinon rien, faux)."""

    @abc.abstractmethod
    def rebase_default(self, previous: str, new_default: str) -> dict:
        """Changement de canon par défaut : '' → `previous`, puis
        `new_default` → '' (registre et journal), sous le verrou du registre."""

    @abc.abstractmethod
    def registered(self, *, approver: str | None, include_revoked: bool,
                   canon: str | None = None) -> list[dict]:
        """Authentificateurs (actifs seulement, sauf `include_revoked`) ; d'un
        seul canon si `canon` n'est pas None."""

    @abc.abstractmethod
    def for_approver(self, approver: str) -> list[dict]:
        """Tous les authentificateurs de l'approbateur, révoqués compris."""

    @abc.abstractmethod
    def active_holders(self, facade: str, credential_id: str, canon: str = "") -> list[dict]:
        """Approbateurs qui détiennent ce credential actif dans ce canon."""

    @abc.abstractmethod
    def update_meta(self, authenticator_id: int, *, level: str, aaguid: str | None,
                    canon_ref: str, accord_operations=()) -> bool:
        """Niveau, aaguid, provenance et opérations sous accord (#7631) d'une
        ligne active (même clé)."""

    # -- #7631 : un « go » du journal ne cite qu'un geste -------------------
    @abc.abstractmethod
    def accord_claim(self, agent: str, seq: int) -> dict | None:
        """Le geste qui a déjà cité l'accord (agent, seq), ou None : `kind`,
        `ref`."""

    @abc.abstractmethod
    def claim_accord(self, agent: str, seq: int, kind: str, ref: str) -> bool:
        """Réclame l'accord (agent, seq) pour le geste (`kind`, `ref`) — vrai
        s'il est libre ou déjà réclamé par CE geste, faux s'il est cité par un
        autre. La clé primaire tranche la course entre deux reçus."""

    @abc.abstractmethod
    def revoke(self, authenticator_id: int, *, reason: str, canon_ref: str | None) -> bool:
        """Révoque une ligne active, en notant le commit qui le constate."""

    @abc.abstractmethod
    def insert(self, record: dict) -> bool:
        """Ajoute une ligne active ; faux si une ligne active a déjà ce credential."""


# --------------------------------------------------------------------------
# approbations permanentes bornées (`standing_approvals`, §8.3)
# --------------------------------------------------------------------------

class Grants(Domain):
    """Grants et réservations. `register`, `reserve` et `release` sont chacune
    UNE transaction (verrous, puis échéances recontrôlées à l'heure réelle de
    la base après le dernier verrou) ; une échéance dépassée lève une erreur
    de base `ameesh_echeance [expired|iat_future]`, un plafond de dépense une
    erreur `ameesh_spend [code]`."""

    @abc.abstractmethod
    def register(self, *, approver: str, nonce: str, challenge: str, authenticator_id: int,
                 receipt_json: str, connector: str, operations_json: str, action_class: str,
                 max_amount: int, currency: str | None, exp: int, iat: int, until: int,
                 clock_skew: int, registered_by: str,
                 beneficiary_kind: str = "none", beneficiary: str = "",
                 beneficiary_clones: bool = False, targets_json: str = "[]",
                 recipient_domains_json: str = "[]",
                 charter_line: str = "", charter_version: str = "",
                 max_per_month: int = 0, max_per_day: int = 0,
                 spend_providers_json: str = "[]", spend_purposes_json: str = "[]",
                 review_horizon_hours: int = 24) -> int | None:
        """Consomme le nonce du reçu `standing` et crée le grant ; rend son id,
        ou None (nonce déjà consommé, authentificateur révoqué).

        #7629 : `beneficiary_kind` (`none|any|agent|avatar`), le bénéficiaire
        nommé, la lignée de clones, les motifs de cible (`targets_json`) et la
        référence de charte sont écrits dans la même transaction. Les défauts
        (`none`, aucun bénéficiaire, aucune cible) ne couvrent RIEN : un
        écrivain qui ne les nomme pas n'élargit jamais un grant.

        #7865 : `max_per_month` / `max_per_day` (unités mineures de
        `currency`), le périmètre fermé des fournisseurs et des objets et
        l'horizon de la prochaine revue humaine. Les défauts 0 / 0 / [] / []
        ne couvrent aucune dépense : un écrivain qui ne les nomme pas
        n'élargit jamais un grant à l'argent.

        #10068 : `recipient_domains_json` borne les destinataires d'une cible
        `email:` (domaines exacts, liste vide = aucune borne). Un grant qui
        porte cette contrainte ne couvre jamais une cible non e-mail ; le
        défaut `[]` garde le comportement d'avant."""

    @abc.abstractmethod
    def reserve(self, grant_id: int, action_id: str, amount: int, *, reserved_by: str | None,
                connector: str, operation: str, action_class: str,
                currency: str | None) -> dict | None:
        """Réserve `amount` pour la tentative ; None = pas de couverture.

        #7865 : sur un grant de dépense, recontrôle les plafonds jour / mois /
        total et la portée fournisseur + objet SOUS le verrou du grant, et
        écrit le ledger dans la même transaction ; un dépassement lève
        `ameesh_spend [code]` (rien n'est réservé)."""

    @abc.abstractmethod
    def release(self, reservation_id: int, reason: str | None) -> dict | None:
        """Libère une réservation (une seule fois) ; None si déjà libérée ou inconnue."""

    @abc.abstractmethod
    def live_reservations(self, action_id: str) -> list[dict]:
        """`grant_id` des réservations vivantes de l'action, dans l'ordre."""

    @abc.abstractmethod
    def candidates(self, connector: str, operation: str, action_class: str, amount: int,
                   currency: str | None, canon: str = "", proposed_by: str = "",
                   target: str = "", action_id: str = "") -> list[dict]:
        """Grants qui pourraient couvrir l'action (pré-filtre sans verrou) ;
        L44 : seuls ceux dont l'authentificateur est déclaré par `canon`.
        #7629 : le bénéficiaire (`proposed_by`) et la cible sont pré-filtrés
        ici aussi ; #10068 : un grant borné par des domaines de destinataires
        n'est pré-filtré que pour une cible `email:` couverte ; #7865 : un
        grant de dépense exige une action de dépense
        dont le fournisseur et l'objet sont dans son périmètre. La décision
        finale reste `ameesh_standing_reserve`."""

    @abc.abstractmethod
    def revoke(self, grant_id: int, by: str) -> bool:
        """Révoque un grant actif."""

    @abc.abstractmethod
    def get(self, grant_id: int) -> dict | None:
        """Un grant, ou None (avec sa portée, ses domaines de destinataires,
        sa charte et sa dépense, #7629/#7865/#10068)."""

    @abc.abstractmethod
    def listed(self, *, include_inactive: bool = False) -> list[dict]:
        """#7631 : les grants (actifs : ni révoqués ni échus, à l'heure de la
        base), avec `receipt_json` et la façade de leur authentificateur."""

    @abc.abstractmethod
    def spend_state(self, grant_id: int) -> dict | None:
        """#7865 : l'état de projection d'un grant — `day_spent`,
        `month_spent`, `total_accrued`, `ongoing_daily`, `projected`,
        `horizon`, `max_per_day`, `max_per_month`, `max_amount`, `currency`.
        Calculé par `ameesh_spend_state` à l'heure réelle de la base sur le
        ledger, seule source du déjà-dépensé."""

    @abc.abstractmethod
    def spend_totals_at(self, grant_id: int, day) -> dict | None:
        """#7865 : `day_spent`, `month_spent`, `total_accrued` d'un grant à
        une date UTC donnée (balayage et simulation de jours)."""

    @abc.abstractmethod
    def spend_ongoing(self, *, decided_by: str | None = None) -> list[dict]:
        """#7865 : les ressources récurrentes en cours (ou toutes les lignes
        du ledger d'un décideur si `decided_by` est donné), avec leur ligne
        d'action (`connector`, `target`, `project`, `work_item`), l'horizon de
        revue de leur grant et la demande d'arrêt éventuelle (#7865 B1/B2)."""

    @abc.abstractmethod
    def spend_get(self, ledger_id: int) -> dict | None:
        """#7865 : une ligne du ledger (tout état), avec sa ligne d'action."""

    @abc.abstractmethod
    def spend_for_action(self, action_id: str) -> dict | None:
        """#7865 : la ligne du ledger d'une action, ou None."""

    @abc.abstractmethod
    def spend_request_stop(self, ledger_id: int, action_id: str, *, by: str,
                           on=None, reason: str | None = None) -> dict | None:
        """#7865 (B1) : lie une action `operation = 'stop'` à une ressource
        récurrente ; la ligne ne passe `stopped` qu'à la confirmation de
        l'action (déclencheur). None si la ligne n'est pas une ressource
        quotidienne en cours ou si une demande est déjà liée."""

    @abc.abstractmethod
    def spend_confirmation(self, decision_id: int) -> dict | None:
        """#7865 (B4) : l'usage durable d'une décision signée déjà consommée
        (`decision_id`, `ledger_id`, `signed_at`, `confirmed_at`), ou None."""

    @abc.abstractmethod
    def spend_confirm(self, ledger_id: int, *, by: str, decision: int,
                      signed_at: float) -> dict | None:
        """#7865 (B2/B4) : confirmation d'une ressource récurrente par une
        décision signée de l'owner ; ouvre une nouvelle fenêtre à partir de
        l'heure réelle de la base et recopie l'acteur `human:`, la décision et
        son heure signée. Une décision ne sert qu'une fois ; rejouer la même
        est idempotent et ne rafraîchit pas la date. None si l'acteur n'est pas
        `human:`, si un arrêt est demandé, si la signature n'est pas
        postérieure à la dernière confirmation, ou si la ligne n'est pas une
        ressource quotidienne en cours."""


# --------------------------------------------------------------------------
# index des fils lisibles (`thread_index`)
# --------------------------------------------------------------------------

class ThreadCensus(TypedDict):
    """Census d'un fil d'hôte médié, porté par `threads.recount` (L361b) :
    la plus récente entrée gardée, telle que l'index la cite.

    `mailbox_id` est la dernière boîte citée par l'entrée, None si elle n'en
    cite aucune. L'ordre des champs est celui du schéma du contrat."""

    entry_id: str
    author: str
    excerpt: str
    ts: float
    mailbox_id: int | None


class Threads(Domain):
    """Index des fils (le fil lui-même vit chez son transport, hors base)."""

    @abc.abstractmethod
    def index(self, *, project: str, lot: str, transport: str, host: str, location: str,
              entry_id: str, mailbox_ids: Sequence[int], author: str, excerpt: str,
              ts: float, trace: dict, count: bool = True) -> None:
        """Compte l'entrée (sauf `count` faux) dans l'index du fil et, si elle porte des messages
        de la boîte, y note `trace` (id externe) — en une seule écriture.

        `count` faux (L361c) : la trace seule — la boîte est marquée et
        `location` rafraîchie, jamais `entries` ni `last_*`. Le census du
        fichier (`recount`) est alors le seul à écrire l'index : la trace d'une
        entrée expirée entre-temps ne peut pas la ressusciter."""

    @abc.abstractmethod
    def indexed(self) -> list[dict]:
        """Fils indexés, du plus récemment écrit au plus ancien."""

    @abc.abstractmethod
    def lock(self, *, project: str, lot: str, transport: str, host: str,
             location: str) -> int | None:
        """Verrouille la ligne du fil jusqu'à la fin de la transaction (créée
        vide au besoin) : expiration et indexation d'un même fil passent l'une
        après l'autre (L361). Rend `counted_until` : la fin logique du fil au
        dernier recomptage (`expired`), None s'il n'a jamais été recompté."""

    @abc.abstractmethod
    def recount(self, *, project: str, lot: str, transport: str, host: str, location: str,
                kept: int, last: ThreadCensus | None, end: int) -> int:
        """L361b : verrou, recomptage et expiration de l'index en UNE
        transaction serveur, pour un fil dont le fichier vit sur l'hôte médié.

        Le census vient de l'hôte (`kept` entrées gardées, `last` la plus
        récente, `end` la fin logique du fil) : sous le verrou de la ligne
        (`lock`), l'index reprend ce census (`expired`) si son `counted_until`
        n'est pas déjà AU-DELÀ de `end` — un recomptage plus récent fait foi.
        Un `counted_until` égal à `end` n'est repris que si le census ne
        rallonge pas la ligne (`kept <= entries`) : à fin logique constante,
        seule une expiration change le fil (moins d'entrées gardées), donc un
        census plus long a été lu avant elle et est périmé (L361c). Rend le
        `counted_until` retenu."""

    @abc.abstractmethod
    def expired(self, *, project: str, lot: str, transport: str, host: str,
                kept: int, last: dict | None, end: int) -> None:
        """Après une expiration (L361), sous `lock` : `kept` entrées restent ;
        `last` (entry_id, mailbox_id, author, excerpt, ts) est la plus récente
        gardée, None si le fil est vide (aucune entrée expirée n'est citée) ;
        `end`, la fin logique du fil recompté, devient `counted_until`."""


# --------------------------------------------------------------------------
# placement gouverné (colonnes de `agent_registry`, 0022)
# --------------------------------------------------------------------------

class Placements(Domain):
    """Verdicts de placement écrits au registre (lecture seule)."""

    @abc.abstractmethod
    def recorded(self, host: str | None) -> list[dict]:
        """Verdict, profil évalué et profil COURANT de chaque agent (de `host`
        seulement si donné)."""


# --------------------------------------------------------------------------
# vue d'avancement (`ameesh progress`, L24) : lectures seules
# --------------------------------------------------------------------------

# Blancs de `str.strip`/`re` Unicode, explicites pour le lecteur ARE : sa
# classe `\s` dépend de la locale et omet notamment l'espace insécable.
HOLD_NOTE_WHITESPACE = ("\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
                        "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
                        "\u2028\u2029\u202f\u205f\u3000")


def _transitions(events) -> list[dict]:
    """Lignes où l'état d'un lot change (la première de chaque lot en fait
    partie), texte des notes écarté : la règle de `lot_transitions`, partagée
    avec le repli de `lot_hold_events` (#1647, #1664).

    #9631 : une ligne `delivered` est une note, jamais une transition. Depuis
    #9625 `work.note` écrit l'état réel de la colonne ; sur un lot livré
    celle-ci vaut `delivered` (cœur générique), alors que la transition de
    livraison s'écrit au journal sous son étape `merged`/`promoted`. La ligne
    est donc ignorée AVANT de servir d'état précédent, comme le fait le pilote
    PostgreSQL : une note ne déguise ni ne masque un changement d'état."""
    out: list[dict] = []
    previous: dict[int, str] = {}
    for ev in events or ():
        state = ev.get("state")
        if state == lifecycle.DELIVERY_RECORDED:
            continue
        lot = int(ev["work_item_id"])
        if lot not in previous or previous[lot] != state:
            out.append({key: value for key, value in ev.items() if key != "note"})
        previous[lot] = state
    return out


class Progress(Domain):
    """Lectures de la vue d'avancement (décision 0024) : lots et leur
    journal, actions, état des agents et grand livre des coûts. Aucune
    écriture, aucune transaction ; instants en secondes epoch (`*_ts`).

    `since_ts` borne la fenêtre ; `project` (None = tout) filtre comme le
    dit chaque opération ; une liste vide de noms ou d'ids rend une liste
    vide (jamais une erreur)."""

    @abc.abstractmethod
    def lots(self, *, since_ts: float, project: str | None, limit: int) -> list[dict]:
        """Lots (colonnes de `work.get`) encore ouverts (ni `merged` ni
        `promoted`) ou modifiés depuis `since_ts` ; projet = `app` ou
        `workstream`. Borne de RENDU : les ouverts d'abord, puis les plus
        récemment modifiés ; chaque ligne porte `total`, le nombre de lots
        qui répondaient au filtre avant la borne."""

    @abc.abstractmethod
    def lot_events(self, item_ids: Sequence[int]) -> list[dict]:
        """Journal COMPLET des transitions de ces lots (id, work_item_id,
        state, note, actor, created_ts), dans l'ordre d'écriture."""

    def lot_transitions(self, item_ids: Sequence[int]) -> list[dict]:
        """Transitions SEULES de ces lots (id, work_item_id, state, actor,
        created_ts), dans l'ordre d'écriture : les lignes qui répètent l'état
        précédent (notes) sont écartées, et leur texte n'est jamais lu. Une
        ligne `delivered` est une note (#9625, #9631) : la transition de
        livraison s'écrit sous son étape `merged`/`promoted`, jamais sous le
        cœur générique, donc elle ne compte ni comme transition ni comme état
        précédent. C'est ce que demandent les vues groupées (`work list`,
        `progress`, `roadmap`) : le journal complet ne sert qu'au détail d'un
        lot.

        Lecture DÉRIVÉE (pas une opération du contrat médié) : le stockage
        peut l'optimiser — agrégation SQL — sans changer ce que reçoit
        l'appelant ; le repli ci-dessous lit `lot_events`."""
        return _transitions(self.lot_events(item_ids))

    def lot_event_last(self, item_ids: Sequence[int]) -> list[dict]:
        """Dernier instant d'événement de chacun de ces lots (work_item_id,
        last_ts) : l'activité du journal sans en lire les lignes — la borne
        que `stagnation.last_activity` ajoute aux transitions. Lecture
        DÉRIVÉE, repli sur `lot_events`."""
        last: dict[int, float] = {}
        for ev in self.lot_events(item_ids):
            lot = int(ev["work_item_id"])
            ts = ev.get("created_ts")
            if ts is not None:
                last[lot] = max(last.get(lot, float("-inf")), float(ts))
        return [{"work_item_id": lot, "last_ts": last[lot]} for lot in sorted(last)]

    def packet_exits(self, *, since_ts: float) -> list[dict]:
        """Notes de composition et retraits, éjections ou reports de lots, écrits depuis
        `since_ts` (id, work_item_id, note, created_ts). La sortie d'une unité
        doit survivre à la fusion ou à la clôture de son porteur. Repli : aucune
        sortie connue — l'horloge part alors du GO, le sens qui n'éteint
        aucune alerte."""
        return []

    def lot_delivery_notes(self, item_ids: Sequence[int]) -> list[dict]:
        """#7893 : notes écrites dans l'étape de livraison de ces lots — état
        du journal `merged`, `promoted` ou `delivered` — c'est-à-dire la note
        de livraison que lit `staging_pending` pour un lot livré mais non
        clos. Une attente de déploiement s'y lit avec les mêmes règles de
        phrase que les holds (#3297) ; le texte des notes des étapes
        antérieures n'en fait pas partie et n'est pas rendu. Rendu dans
        l'ordre d'écriture (`id`), comme `lot_events`.

        Lecture DÉRIVÉE (pas une opération du contrat médié) : le pilote
        PostgreSQL ne transfère que ces lignes ; le repli ci-dessous lit
        `lot_events` une fois."""
        return [ev for ev in self.lot_events(item_ids)
                if str(ev.get("state") or "") in lifecycle.DELIVERED
                and str(ev.get("note") or "").strip()]

    def lot_hold_events(self, item_ids: Sequence[int],
                        patterns: Sequence[str]) -> list[dict]:
        """Événements utiles à la lecture des retenues (#1664) : les
        transitions d'état (une retenue tombe au changement d'état) et les
        lignes dont la note correspond à l'un des motifs `patterns` (notes
        hold/levée ; mêmes motifs que `planned_waits`), fusionnées par
        identifiant — la ligne à note l'emporte, elle seule porte le texte —
        et rendues dans l'ordre d'écriture (`id`), comme `lot_transitions`.
        Une note portée par une transition est donc rendue avec elle, et le
        texte des notes ordinaires n'est jamais lu ni transmis. Un motif vide
        est refusé (`ValueError`) : il ferait sortir toutes les notes.

        Les motifs suivent la syntaxe des deux lecteurs (repli Python `re`,
        pilote PostgreSQL ARE : `^`, `\\s`, `(?:…)`) et s'appliquent à la note
        débarrassée de ses blancs de bord. Lecture DÉRIVÉE (pas une opération
        du contrat médié) : le pilote PostgreSQL ne transfère que ces lignes ;
        le repli ci-dessous lit `lot_events` une fois. Un appelant qui a déjà
        lu `lot_transitions` paie une seconde lecture bornée des transitions
        (`max_lots`) — le contrat reste inchangé."""
        ids = [int(i) for i in item_ids]
        if not ids:
            return []
        wanted = tuple(str(pattern) for pattern in patterns)
        if any(not pattern for pattern in wanted):
            raise ValueError("empty hold pattern")
        compiled = tuple(re.compile(pattern, re.I) for pattern in wanted)
        events = list(self.lot_events(ids))
        merged: dict[tuple[int, int], dict] = {}
        for ev in _transitions(events):
            merged[(int(ev["work_item_id"]), int(ev["id"]))] = ev
        if compiled:
            for ev in events:
                note = str(ev.get("note") or "").strip()
                if note and any(rx.match(note) for rx in compiled):
                    merged[(int(ev["work_item_id"]), int(ev["id"]))] = dict(ev)
        return sorted(merged.values(), key=lambda e: int(e["id"]))

    @abc.abstractmethod
    def lot_milestones(self, item_ids: Sequence[int]) -> list[dict]:
        """TOUS les jalons de ces lots (`work_item_milestones`, L10) :
        work_item_id, kind, at_ts, actor, verdict, sha, dans l'ordre
        chronologique (lecture de vérité, sans borne)."""

    @abc.abstractmethod
    def lot_messages(self, item_ids: Sequence[int]) -> list[dict]:
        """Dernier message lié à chacun de ces lots (`agent_mailbox.work_item_id`) :
        work_item_id (int), last_ts — activité du lot (module `stagnation`)."""

    @abc.abstractmethod
    def packages(self) -> list[dict]:
        """Les fiches WorkPackage présentes (L29) : id, kind, title, parent,
        responsible, team, status, canon_ref ; L96 : `start_on`, `end_on`,
        `delivery_on` (canon), `planned_start`, `planned_end`,
        `planned_delivery`, `planned_source`, `planned_by` (ameesh)."""

    @abc.abstractmethod
    def package_items(self) -> list[dict]:
        """TOUS les lots rattachés à une fiche (id, package_id, state,
        close_reason, app, updated_ts) : la progression d'un epic ne dépend
        pas de la fenêtre ; `app` (L304) rattache un jalon à ses projets."""

    @abc.abstractmethod
    def lot_actions(self, item_ids: Sequence[int]) -> list[dict]:
        """TOUTES les actions liées à ces lots (lecture de vérité, sans
        borne : les jalons et l'état d'un lot affiché en dépendent)."""

    @abc.abstractmethod
    def actions(self, *, since_ts: float, project: str | None, limit: int) -> list[dict]:
        """Actions modifiées depuis `since_ts` ou non terminales (du projet
        `project` si donné) : identité, état, approbateur et instants.
        Borne de RENDU : les non terminales d'abord, puis les plus récentes ;
        chaque ligne porte `total` (avant la borne)."""

    @abc.abstractmethod
    def agents(self, project: str | None) -> list[dict]:
        """État d'exécution de chaque agent (L243 : `project` est membre de ses
        `projects`, sinon son `team`, sinon son `workstream`) : statut, bail
        vivant (`lease_live`), consigne en cours, marqueur du tour
        (`turn_started_ts`, `turn_label`), non-lus."""

    @abc.abstractmethod
    def costs(self, *, since_ts: float, agents: Sequence[str] | None) -> list[dict]:
        """Grand livre agrégé par (agent, harnais, modèle) sur la fenêtre la
        plus large de `since_ts` et des 24 dernières heures (horloge de la
        base) : `usd_window`, `usd_1h`, `usd_24h`, tours et jetons de la
        fenêtre. `agents` restreint aux agents nommés (None = tous)."""

    @abc.abstractmethod
    def ci_suite(self, *, since_ts: float, limit: int) -> list[dict]:
        """Exécutions CONCLUES de la suite complète des tests depuis
        `since_ts` (#1476), de la plus récente à la plus ancienne, au plus
        `limit` **par dépôt**, dans les contextes qui la garantissent :
        poussée ou pull request `release/**`|`integration/**` (source ou
        cible), ou exécution manuelle (`workflow_dispatch`) ; une poussée sur
        `main` est écartée (la voie documentation seule L161a y saute les
        parts, et `ci_runs` ne garde pas le mode du plan). Chaque ligne :
        repo, run_id, branch, base, event, `duration_s` (premier relevé du
        veilleur → conclusion, l'unité de la vue) et `concluded_ts`. Les
        exécutions annulées ou remplacées ne comptent pas (pas de durée de
        suite)."""


# --------------------------------------------------------------------------
# vue par projet (lot L62) : qui travaille sur quoi
# --------------------------------------------------------------------------

class Projects(Domain):
    """Lecture de la vue par projet (`ameesh projects`, L62). Aucune écriture.

    UNE requête, UN aller-retour : la vue se rafraîchit souvent et sert aussi
    d'en-tête à `ameesh progress`."""

    @abc.abstractmethod
    def board(self, *, max_lots: int) -> dict:
        """`{"agents": [...], "lots": [...], "dead_letters": [...], "decisions": [...],
        "watches": [...]}` (`watches`, L121: agent, every_s, host, last_sent_ts).

        `agents` : un élément par agent du registre — name, chantier, team,
        harness, host, provider, credential_mode, status, status_text, mode,
        stop_reason, responsible, lease_live, turn_started_ts,
        status_since_ts, last_turn_ts, updated_ts, last_seen_ts, unread,
        lot de session (`session_lot_id` / `_title` / `_state`), dernier lot
        cité par l'agent dans son courrier (`mail_lot_id` / `_title` /
        `_state`), lot assigné ouvert le plus récent (`assigned_lot_id` /
        `_title` / `_state`) — trois lots OUVERTS, ou nuls,
        `open_lots` (lots ouverts assignés), `usd_24h` et `turns_24h`
        (grand livre, horloge de la base).

        `lots` : les lots OUVERTS (ni `merged`, ni `promoted`, ni `closed`),
        au plus `max_lots`, les plus récemment modifiés d'abord — id, title,
        state, app, workstream, package_team, assignee, updated_ts ; chaque
        élément porte `total` (avant la borne).

        `dead_letters` : le courrier en souffrance, comme
        `mailbox.dead_letters` (une ligne par destinataire et expéditeur).

        `decisions` (L124) : les demandes de décision EN ATTENTE, les plus
        anciennes d'abord (au plus 500) — id, owner (destinataire
        `human:<id>`, ou `human:*`), requester, created_ts, urgent, due_ts ;
        dans la même instruction (la vue reste à un aller-retour)."""


# --------------------------------------------------------------------------
# demandes de décision au propriétaire (lot L124) : sans migration, dans
# `agent_mailbox` (kind `request`, `payload.decision`)
# --------------------------------------------------------------------------

class Decisions(Domain):
    """Demandes de décision déposées par les agents pour un humain (L124).

    Une demande est une ligne de `agent_mailbox` : `kind = 'request'`,
    destinataire `human:<id>` (ou `human:*` sans responsable connu), objet
    `payload.decision` (question, options, recommandation, échéance, état,
    réponse). En attente tant que `delivered_at` est NULL ; répondue ou
    retirée, elle est close (`delivered_at` posé) en UNE écriture
    conditionnelle : deux réponses simultanées, un seul gagnant. Les lignes
    rendues portent id, sender, recipient, body, payload (dict), work_item_id,
    status, host, created_ts et closed_ts (`delivered_at`).

    `register_chat` inscrit l'agent de conversation du propriétaire (L123) :
    mode `externe` (jamais réclamé par un exécuteur), responsable humain."""

    @abc.abstractmethod
    def create(self, *, sender: str, recipient: str, body: str, payload: dict,
               work_item_id: str | None, host: str | None) -> dict:
        """Dépose la demande (le dépôt réveille, comme tout courrier) ; rend
        id, created_ts et `sender_project` (projet du fil de l'expéditeur)."""

    @abc.abstractmethod
    def get(self, decision_id: int) -> dict | None:
        """La demande `decision_id` (en attente ou close), ou None."""

    def supersession(self, decision_id: int) -> dict | None:
        """#4995: l'événement de remplacement signé qui a remplacé
        `decision_id` (`supersedes`, `superseded_by`, `person`,
        `occurred_at`, `proof`), ou None.

        Journal append-only : la lecture d'autorité (`decisions.require_current`)
        revérifie la réponse signée de la remplaçante au lieu de croire le
        marqueur `payload.decision.superseded_by`. Pas une opération du contrat
        médié (les décisions sont réservées au serveur du mesh) : un pilote qui
        ne l'implémente pas lève NotImplementedError."""
        raise NotImplementedError

    def repair_forward(self, decision_id: int, *, actor: str) -> dict:
        """Restore a human decision accidentally forwarded by mail. Atomically
        lock the original and its copy and restore the unchanged original to
        pending. A pending copy is withdrawn; a copy its requester already
        withdrew keeps its withdrawal trace (#4576). Refuses an original
        answered or withdrawn at its origin, an answered copy, a changed copy
        and a forwarding chain. Raise ValueError when there is no unambiguous
        repair."""
        raise NotImplementedError

    def lock_and_find_prod_go(self, project: str, sha: str | None = None) -> list[dict]:
        """Lock the project (not only the SHA, #11406: one open prod-go/1 per
        project) until transaction end and return its pending decision rows."""
        raise NotImplementedError

    @abc.abstractmethod
    def pending(self, *, limit: int) -> list[dict]:
        """Les demandes en attente, les plus anciennes d'abord."""

    @abc.abstractmethod
    def history(self, *, limit: int) -> list[dict]:
        """Les demandes closes (répondues, retirées), les plus récentes d'abord."""

    @abc.abstractmethod
    def pending_for_lot(self, lot: str) -> list[dict]:
        """Les demandes en attente rattachées au lot `lot` (`work_item_id`)."""

    def for_work_item(self, lot: str) -> list[dict]:
        """Toutes les demandes rattachées au lot `lot`, en attente ou closes,
        les plus récentes d'abord (#6638 : une demande par plan de réparation).

        Lecture serveur seule, hors du contrat médié ; un pilote qui ne
        l'implémente pas lève NotImplementedError."""
        raise NotImplementedError

    # #11408 : les demandes répondues d'un projet dont la question porte une
    # déclaration (signature de programme), les plus récentes d'abord.
    # Lecture serveur seule, hors contrat médié.
    def answered_with_marker(self, project: str, marker: str) -> list[dict]:
        raise NotImplementedError

    # #11290 : balayage serveur des réponses signées récentes (prouvé par
    # `verify_proof`) ; rouvre en attente une preuve invalide d'un client
    # antérieur à #10946. Opérations serveur seules, hors contrat médié.
    def proof_sweep_candidates(self, *, limit: int) -> list[dict]:
        raise NotImplementedError

    def proof_sweep_record(self, decision_id: int, digest: str) -> None:
        raise NotImplementedError

    def proof_reopen(self, decision_id: int, *, expected_digest: str,
                     marker: dict) -> dict | None:
        raise NotImplementedError

    def proof_invalidate_replies(self, decision_id: int, *, marker: dict) -> list[int]:
        """#11290 : neutralise les courriers de réponse (`kind = 'reply'`,
        `payload.decision_answer.decision`) d'une décision rouverte ; rend les
        ids touchés. Un courrier non remis ne partira plus (delivered_at posé) ;
        tous portent `payload.decision_answer_invalidated` et sont ignorés par
        `reply_for`, pour qu'une réponse corrigée produise un nouveau courrier."""
        raise NotImplementedError

    def proof_sweep_mark(self, now: float) -> None:
        raise NotImplementedError

    # #11667 : registre des réponses signées sur l'appareil, relevées chez
    # Nexlink (`decision_device_answers`, 0675) : answer_id lié pour toujours
    # à l'empreinte du pli et à son résultat. Opérations serveur seules, hors
    # contrat médié (une réponse d'appareil exige une session directe).
    def device_answer(self, answer_id: str) -> dict | None:
        raise NotImplementedError

    def record_device_answer(self, answer_id: str, *, fingerprint: str, decision_id: int,
                             approver: str, result: str, code: str,
                             reason: str = "") -> bool:
        """Inscrit le pli s'il ne l'est pas ; faux si answer_id l'est déjà."""
        raise NotImplementedError

    def proof_sweep_lock(self) -> None:
        raise NotImplementedError

    # #11711 : journal des mandats signés de l'avatar délégué
    # (`avatar_mandates`, 0679). Opérations serveur seules (domaine refusé au
    # contrat médié) ; l'état courant d'un approbateur = la ligne de plus
    # grand seq.
    def mandate_lock(self, approver: str) -> None:
        """Sérialise, dans la transaction courante, l'application des mandats
        de `approver` (verrou consultatif transactionnel)."""
        raise NotImplementedError

    def mandate_lock_shared(self, approver: str) -> None:
        """Le même verrou, partagé : une signature déléguée relit le mandat
        sous lui, si bien qu'une application en cours est attendue puis vue
        (et qu'une application attend les signatures en cours)."""
        raise NotImplementedError

    def mandate_current(self, approver: str) -> dict | None:
        raise NotImplementedError

    def mandate_by_id(self, mandate_id: str) -> dict | None:
        raise NotImplementedError

    def mandate_record(self, *, approver: str, seq: int, state: str, families: list,
                       not_after: float | None, nonce: str, fingerprint: str,
                       credential_id: str, mandate_id: str | None,
                       applied_by: str) -> bool:
        """Inscrit le mandat ; faux si (approver, seq) ou mandate_id l'est déjà."""
        raise NotImplementedError

    @abc.abstractmethod
    def close(self, decision_id: int, *, status: str, record: dict) -> dict | None:
        """Clôt la demande si elle est encore en attente : `status`
        (`answered` | `delivered`), `record` fusionné dans `payload.decision`
        (état, réponse ou retrait). Rend la ligne close, ou None (déjà close,
        inconnue) — rien n'est écrit. A request carrying `supersedes` closes
        only with a valid signed answer. Selecting its signed
        `supersedes_option` atomically marks the earlier answered authority
        `superseded_by`, with append-only audit events on both decisions;
        another option or free text leaves that authority unchanged.
        Existing answers are never rewritten."""

    def validation_register(self, decision_id: int, *, routing: dict):
        """#4256: immutable authority snapshot, outside the mediated contract."""
        raise NotImplementedError

    def validation_route(self, decision_id: int):
        """Private routing snapshot, or None for a legacy request."""
        raise NotImplementedError

    def validation_due(self, *, now: float):
        """All due, pending validations with a following step; no queue truncation.

        #9833: a route is due at each step's own deadline, so a row can be
        escalated more than once; legacy one-step snapshots keep their single
        escalation.
        """
        raise NotImplementedError

    def validation_lock(self, decision_id: int):
        """Lock the decision mailbox row before escalation or a late reply."""
        raise NotImplementedError

    def validation_escalate(self, decision_id: int, *, recipient: str,
                            decision: dict, body: str, now: float,
                            routing_update: dict | None = None):
        """Update a locked, pending decision and record its next step.

        #9833: ``routing_update`` carries ``step``/``total``/``solicited`` and
        the new recipient; without it the historical single escalation is
        kept.
        """
        raise NotImplementedError

    def validation_event(self, decision_id: int, *, person: str, kind: str,
                         now: float, facts: dict, event_key: str) -> bool:
        """Append idempotent private facts; never a work note or thread entry.

        Returns True when this call inserted the row, False when an identical
        event key already existed (a concurrent host or a retried pass).
        """
        raise NotImplementedError

    def validation_event_get(self, decision_id: int, *, event_key: str):
        """#11408: one private audit row (``kind``, ``person``, ``facts``) by
        its idempotency key, or None. Read under the decision row lock to
        bind a historical contradiction follow-up to its recorded evidence."""
        raise NotImplementedError

    def validation_external_pending(self) -> list[dict]:
        """#9833: pending decisions carrying an external evidence predicate."""
        raise NotImplementedError

    def validation_external_contradictions(self) -> list[dict]:
        """#9833: human-closed decisions whose configured external option
        differs from the recorded answer and that have no typed follow-up yet.

        Watched without an end date; the sweep bounds the provider cost with a
        daily probe."""
        raise NotImplementedError

    def validation_last_event_at(self, decision_id: int, *, kind: str) -> float | None:
        """#9833: epoch of the latest private audit row of ``kind``, if any.

        Used to keep the late-proof probe to one GitHub read per day."""
        raise NotImplementedError

    def validation_history(self, *, person: str):
        """Private audit rows; caller must verify owner key and human session."""
        raise NotImplementedError

    def validation_followup(self, decision_id: int, *, followup_id: int, response_key: str):
        """Record the typed contradiction link under the decision row lock."""
        raise NotImplementedError

    def validation_followup_id(self, decision_id: int, *, response_key: str):
        """Existing contradiction follow-up, or None."""
        raise NotImplementedError

    def reply_for(self, decision_id: int, *, sender: str | None = None) -> dict | None:
        """#3892 : le courrier de réponse déjà déposé pour `decision_id`
        (`kind = 'reply'`, `payload.decision_answer.decision`), ou None.

        Il rend le même rejeu possible après une panne entre la réponse
        gardée et son courrier : le courrier manquant est renvoyé, le courrier
        déjà déposé n'est jamais doublé. `sender` borne la lecture au
        répondeur. Pas une opération du contrat médié : un pilote qui ne
        l'implémente pas lève NotImplementedError et l'appelant envoie le
        courrier sous une clé d'idempotence."""
        raise NotImplementedError

    @abc.abstractmethod
    def source_mail(self, message_id: int) -> dict | None:
        """L233: mail `message_id` (id, sender, recipient, body, kind,
        work_item_id, created_ts), or None — the source of a request filed
        with `ameesh decide ask --from-mail`."""

    @abc.abstractmethod
    def prose_candidates(self, *, recipients: Sequence[str], since_ts: float,
                         limit: int) -> list[dict]:
        """L233: mail sent since `since_ts` by an agent (not `ameesh`, not a
        human, not a chat) to one of `recipients` or to any `human:*`, that is
        neither a request, a reply, an alert (`event`) nor a receipt, and that
        no request names as its source (`payload.decision.source_mail`): the
        `limit` most recent, oldest first, same columns as `source_mail`."""

    @abc.abstractmethod
    def mark_key_provenance(self, decision_id: int) -> dict | None:
        """#7631 : marque une demande EN ATTENTE comme portant sur la clé owner
        ou la provenance (jamais l'inverse) ; rend la ligne, ou None."""
        raise NotImplementedError

    @abc.abstractmethod
    def register_chat(self, name: str, *, human: str, host: str, harness: str,
                      cwd: str | None, status_text: str) -> dict | None:
        """Inscrit (ou rafraîchit) l'agent de conversation `name` : mode
        `externe`, responsable `human`, session oubliée (le hook inscrit la
        nouvelle). None si `name` est un agent `execute` ou détient un bail
        vivant : rien n'est écrit."""


# --------------------------------------------------------------------------
# feuille de route (lot L96, migration 0044) : dates prévues, engagements
# --------------------------------------------------------------------------

class Roadmap(Domain):
    """Dates prévues des tâches et des fiches du plan, engagements datés.

    Les dates sont des jours calendaires, échangées en texte ISO
    (`AAAA-MM-JJ`) ; None = pas de date. Aucun état ni jalon de métier ici :
    les dates réelles se lisent dans le journal (`progress`)."""

    @abc.abstractmethod
    def plan_item(self, item_id: int, dates: dict, *, source: str | None,
                  actor: str, expect: dict | None = None) -> dict | None:
        """Pose les dates prévues d'une tâche (`dates` : clés parmi `start`,
        `end`, `delivery` ; valeur None = date effacée ; clé absente =
        inchangée), avec qui et quand (`planned_by`, `planned_at`). Ce n'est
        PAS une activité de la tâche : ni `updated_at` ni le journal ne
        bougent (une replanification ne masque pas une stagnation). Rend
        `{id, planned_start, planned_end, planned_delivery, planned_source,
        planned_by, planned_ts}`, ou None si la tâche est inconnue.

        #740 : avec `expect` (`planned_start`, `planned_end`,
        `planned_source` lus avant), rien n'est écrit si l'un d'eux a changé
        depuis la lecture ; None alors aussi."""

    @abc.abstractmethod
    def item_plans(self, ids: Sequence[int]) -> list[dict]:
        """Les dates prévues de ces tâches (même forme que `plan_item`)."""

    @abc.abstractmethod
    def plan_package(self, ident: str, dates: dict, *, source: str | None,
                     actor: str) -> dict | None:
        """Pose les dates prévues (côté ameesh) d'une fiche WorkPackage ; None
        si elle est inconnue. Les dates du canon (`start_on`…) ne sont pas
        touchées."""

    @abc.abstractmethod
    def items(self, *, since_ts: float, limit: int,
              done_states: Sequence[str], project: str | None = None) -> list[dict]:
        """Les tâches de la feuille de route : ouvertes (état hors de
        `done_states`, fourni par l'appelant), ou datées, ou portant un
        engagement en cours, ou modifiées depuis `since_ts` — colonnes de `work_items` utiles à la
        frise (id, title, state, app, workstream, assignee, package_id,
        created_ts, updated_ts, closed_ts) et dates prévues ; `total` avant
        la borne. Le filtre projet est appliqué avant la borne et le total."""

    @abc.abstractmethod
    def commitments(self, *, statuses: Sequence[str] | None = None,
                    ids: Sequence[int] | None = None) -> list[dict]:
        """Les engagements (tous, ou de ces statuts, ou ces ids), par
        échéance puis id. Instants en `*_ts`, `due_on` en texte ISO,
        `depends_on` en liste."""

    @abc.abstractmethod
    def add_commitment(self, row: dict) -> dict:
        """Écrit un engagement (clés de la table) et le rend."""

    @abc.abstractmethod
    def record_proposal(self, row: dict) -> dict | None:
        """Écrit une proposition (`status = 'proposed'`) sauf si sa
        `proposal_key` existe déjà : None dans ce cas."""

    @abc.abstractmethod
    def set_commitment(self, ident: int, *, current: Sequence[str],
                       values: dict, expect: dict | None = None) -> dict | None:
        """Change un engagement (`status`, `due_on`, `note`…) s'il est dans
        l'un des statuts `current` ; None sinon (inconnu ou déjà changé).
        Un statut `done` ou `cancelled` pose `closed_at`. Avec `expect`, les
        champs éditables doivent être inchangés depuis leur lecture."""


# --------------------------------------------------------------------------
# exploitation (lot L26, migration 0027) : réglages, redémarrage, historiques
# --------------------------------------------------------------------------

class Operations(Domain):
    """Ce que l'orchestrateur lit et règle pour exploiter les agents (L26).

    Réglages d'agent (`session_policy`, `effort`, `tier`,
    `context_max_tokens`, `turn_max_seconds`, `turn_mail_max`,
    `turn_grace_seconds`), lot de la session
    courante, demande de redémarrage, lectures enrichies pour `ameesh list
    --json` et `ameesh alerts`, usage par tour, historique des jauges de
    forfait et soldes d'un fournisseur payé au token. Instants en secondes
    epoch (`*_ts`) ; une liste vide d'ids rend une liste vide."""

    #: colonnes réglables par `set_settings` (liste fermée)
    SETTINGS = ("session_policy", "effort", "tier", "context_max_tokens",
                "turn_max_seconds", "turn_mail_max", "turn_grace_seconds", "lot_wake",
                "harness_bin", "session_max_tokens", "turn_reread_budget",
                "session_reread_budget", "compact_tokens")
    #: réglages entiers (colonne `bigint`) : la valeur texte est convertie
    INTEGER_SETTINGS = ("context_max_tokens", "turn_max_seconds", "turn_mail_max",
                        "turn_grace_seconds", "session_max_tokens",
                        "turn_reread_budget", "session_reread_budget",
                        "compact_tokens")

    @abc.abstractmethod
    def publish_peek(self, name: str, owner: str, epoch: int, payload: dict) -> bool:
        """Replace a sanitised observation under the live agent lease; false if fenced."""

    @abc.abstractmethod
    def read_peek(self, name: str, human: str) -> dict | None:
        """Responsible human only; no snapshot data selected on a refused read."""

    @abc.abstractmethod
    def set_settings(self, name: str, values: dict) -> bool:
        """Pose les réglages nommés (clés de `SETTINGS` ; `''` ou None =
        défaut, colonne effacée). Faux si l'agent est inconnu."""

    @abc.abstractmethod
    def open_context_pilot(self, name: str, settings: dict, state: dict,
                           captured: tuple) -> dict | None:
        """#5250 : pose le pilote en UNE instruction, seulement sans pilote ouvert ;
        `state.initial` reçoit les colonnes `captured` d'avant la pose. Rend l'état
        écrit, ou None."""

    @abc.abstractmethod
    def write_context_pilot(self, name: str, settings: dict, state: dict,
                            *, expected: str) -> bool:
        """#5250 : réglages et état du pilote ouvert en UNE instruction, seulement
        si sa révision est encore `expected` ; faux sinon."""

    @abc.abstractmethod
    def set_session_work_item(self, name: str, owner: str, epoch: int,
                              work_item: str | None) -> bool:
        """Note le lot de la session courante, **fencé par le bail** (owner,
        epoch, échéance recontrôlée). Faux si le bail n'est plus le nôtre."""

    @abc.abstractmethod
    def set_dormant(self, name: str, owner: str, epoch: int, status_text: str) -> bool:
        """L76 T2 : le texte de statut d'un résident endormi, en une écriture
        conditionnelle — seulement si l'agent est `idle` et que le bail
        (owner, epoch, échéance) est encore le nôtre. Faux sinon."""

    @abc.abstractmethod
    def listing(self, *, today: str | None = None) -> list[dict]:
        """Une ligne par agent : réglages, dossier de travail (`cwd`), statut et
        `status_since_ts`, début du motif affiché (`status_reason_since_ts`), bail
        (`lease_live`, `lease_expires_ts`), tour en cours (`turn_started_ts`,
        `turn_label` du marqueur comptable), non-lus qui ouvriront un tour
        (`unread`, `oldest_unread_ts` ; L125 : hors courrier passif, compté à
        part dans `passive_unread`), orthographes connues (`aliases`, #9620 :
        une unité d'exécuteur peut garder le nom d'avant un renommage),
        lot de session (`session_work_item`,
        `session_lot_title`, `session_lot_state`, `session_lot_later` : son
        début prévu est après aujourd'hui ou son réveil est futur), lot assigné ouvert le plus
        récent (`assigned_lot_id`, `assigned_lot_title`, `assigned_lot_state`),
        lots qui l'occupent (`active_lots`, L165b : assignés, ouverts, ni en
        `qa`/`waiting_human`/`blocked`, ni prévus après aujourd'hui,
        ni en attente d'un réveil futur ;
        « aujourd'hui » : `today`, jour ISO, par défaut le jour local de
        l'hôte, jamais celui du fuseau de la base),
        dernier tour du grand livre (`last_turn_reread_tokens` = entrée +
        entrée en cache, `last_turn_session`, `last_turn_recorded_ts`),
        demande de redémarrage (`restart_requested_ts`) et `ephemeral`
        (#3411 : un agent éphémère ne prend jamais de travail
        automatiquement)."""

    @abc.abstractmethod
    def request_restart(self, name: str, brief: str) -> dict | None:
        """Enregistre une demande de redémarrage (brief compris). None si
        l'agent est inconnu ou arrêté (`stopped`)."""

    @abc.abstractmethod
    def apply_restart(self, name: str, owner: str | None = None,
                      epoch: int | None = None) -> dict | None:
        """Applique la demande en attente, en UNE instruction : session et lot
        de session oubliés, `session_reset_at` posé, consigne en attente =
        brief EN TÊTE, puis la consigne courante (tour inachevé, bail expiré
        ou rendu), puis l'ancienne attente ; `current_prompt` effacé (un claim
        ultérieur ne la remet donc pas devant le brief), statut `queued`,
        demande effacée.

        Sans `owner` : seulement si aucun bail n'est vivant (verrou d'abord,
        échéance recontrôlée à l'heure réelle). Avec `owner`/`epoch` : fencé
        par ce bail. Rend la ligne (`brief`, `session_id` oubliée), ou None."""

    @abc.abstractmethod
    def adopt(self, name: str, *, harness: str, host: str, cwd: str | None,
              session_id: str, session_account: str | None, prompt: str,
              status_text: str) -> dict | None:
        """`ameesh adopt` (L39, 0030) en UNE instruction, seulement si aucun
        bail n'est vivant (verrou d'abord, échéance recontrôlée à l'heure
        réelle) : mode `execute`, harnais, hôte, dossier (s'il est donné),
        session et son compte d'origine, lot de session oublié,
        `session_reset_at` posé, consigne en attente = `prompt` EN TÊTE puis
        la consigne courante d'un tour inachevé puis l'ancienne attente,
        `current_prompt` effacé, demande de redémarrage effacée, statut
        `queued`. Rend `{name, previous_session, previous_mode,
        previous_harness}`, ou None (bail vivant, agent inconnu)."""

    @abc.abstractmethod
    def resume(self, name: str, *, prompt: str, forget: bool,
               status_text: str) -> dict | None:
        """`ameesh resume` (L39, 0030) en UNE instruction (verrou d'abord).

        Sans bail vivant : `forget` oublie la session (et son compte, son lot,
        `session_reset_at` posé) ; consigne en attente = `prompt` EN TÊTE puis
        la consigne courante d'un tour inachevé puis l'ancienne attente ;
        demande de redémarrage effacée ; statut `queued`. Avec un bail vivant
        (agent au repos sous un exécuteur) : seulement sans `forget`, ni tour
        en cours ni arrêt, et la consigne est ajoutée APRÈS l'attente (le tour
        de l'exécuteur n'est pas touché). Rend `{name, previous_session,
        previous_status, live}`, ou None (refus : réessayer)."""

    @abc.abstractmethod
    def message_lots(self, ids: Sequence[int]) -> list[str]:
        """Lots (`work_item_id`, non vides, distincts) de ces messages."""

    @abc.abstractmethod
    def assigned_open_lots(self, name: str) -> list[dict]:
        """Lots ouverts (ni `merged` ni `promoted`) assignés à l'agent : id,
        title, state, updated_ts, du plus récemment modifié au plus ancien."""

    @abc.abstractmethod
    def open_lots_activity(self, limit: int | None) -> list[dict]:
        """Lots ouverts avec leur DERNIÈRE activité (`last_activity_ts`) :
        maximum de la ligne du lot, de ses transitions, jalons, actions et
        messages liés (`agent_mailbox.work_item_id`) ; plus id, title, state,
        assignee, `package_id`, type, `planned_start` (jour ISO ou None,
        origine du délai intake #2562) et `priority` (le délai court du canon §9
        pour un P1, #789), app, workstream, reviewer (#705 : le projet du lot et
        son relecteur désigné), `lot_team` (équipe du lot : la sienne, sinon
        celle de son paquet ou du parent, sinon son `app`), `workflow_ref`
        (#1922/N13 : la révision Process qui pinne le lot, '' sur une base
        d'avant la 0452), `issue_ref` (#5424 N2). Les plus
        anciennement actifs d'abord. `limit=None` lit toute la vérité avant le
        filtrage des attentes planifiées (L368)."""

    @abc.abstractmethod
    def state_lots_activity(self, state: str, limit: int | None) -> list[dict]:
        """Lots d'un état donné (`promoted`, …), même forme que
        `open_lots_activity` — qui exclut `merged`, `promoted` et `closed` :
        un lot promu qu'un agent arrêté garde doit rester visible (#753, R1
        auditeur). `limit=None` : toute la vérité."""

    @abc.abstractmethod
    def build_lots_activity(self, limit: int | None) -> list[dict]:
        """§4 : les lots en `build` assignés à un agent, avec leur dernière
        activité (`last_activity_ts`, même calcul que `open_lots_activity`),
        les plus anciennement actifs d'abord. Lecture DÉDIÉE du balayage de la
        limite d'en-cours : le plafond global de `open_lots_activity` peut
        tronquer les lots d'un agent sur un mesh chargé, jamais ici (les lots
        en `build` sont bornés par le plafond par agent)."""

    @abc.abstractmethod
    def turns(self, *, agent: str | None, since_s: float, limit: int,
              message: str | None = None,
              min_reread: int | None = None) -> list[dict]:
        """Lignes du grand livre `turn_costs` des `since_s` dernières
        secondes (de l'agent si donné), les plus récentes d'abord : id,
        agent, harness, turn, model, session, usd, input_tokens,
        cached_input_tokens, output_tokens, work_item_id, started_ts,
        recorded_ts, inputs. `work_item_id` et `started_ts` (#796) valent None
        pour une ligne d'avant la migration 0423 ou un tour sans lot.
        `attribution` (#6005) est l'attribution d'appelant du tour hors lot
        (None sans attribution, ou avant la migration 0551). `turn_id`
        (#6045) relie la ligne à son événement `turn.context` (None avant la
        migration 0423). `service_tier` (#8296) est le palier de service
        effectif du tour (None avant la migration 0609, ou pour un harnais
        sans palier). `effort` (#9770) est l'effort de raisonnement du
        lancement (None avant la migration 0638, ou quand il est inconnu).
        `min_reread` (#6045) ne garde que les tours dont
        l'entrée relue (entrée + cache lu ; Codex : le plus grand des deux)
        dépasse strictement ce nombre, avant la limite.
        `message` (L80b) restreint aux tours qui ont servi ce message
        (`inputs` contient son identifiant)."""

    @abc.abstractmethod
    def record_gauges(self, readings: Sequence[dict]) -> int:
        """Ajoute les relevés de jauge (harness, key, used, resets_at,
        window_s, `account` facultatif — L30, 0028, `produced_at` et `source`
        facultatifs — #1132, 0434, `overage_capable` et `overage_in_use`
        facultatifs — #3755) qui CHANGENT le dernier relevé de leur jauge
        (du même compte), ou dont le dernier relevé a plus de dix minutes. Rend
        le nombre de lignes. `produced_at` (epoch) est l'instant de PRODUCTION
        du relevé, NULL quand le flux ne le date pas ; `source` nomme le
        journal d'origine. Les drapeaux d'overage font partie de la comparaison
        (#3755) : un relevé identique dont les drapeaux changent est écrit."""

    @abc.abstractmethod
    def gauge_history(self, *, since_s: float, harness: str | None,
                      account: str | None = None) -> list[dict]:
        """Relevés des `since_s` dernières secondes, dans l'ordre
        chronologique d'insertion : harness, key, used, resets_at_ts, window_s,
        observed_ts, produced_ts (#1132 ; None si non daté), source (#1132),
        account (L30 ; None sans comptes) et les drapeaux d'overage
        (`overage_capable`, `overage_in_use`, #3755). `account` filtre."""

    @abc.abstractmethod
    def latest_gauges(self, *, since_s: float, by_source: bool = False) -> list[dict]:
        """L94 : le DERNIER relevé de chaque jauge (harness, account, key)
        observé dans les `since_s` dernières secondes, choisi par instant de
        PRODUCTION (#1132 : `produced_at` d'abord, NULL en dernier, puis
        `observed_at`) : harness, key, used, resets_at_ts, window_s,
        observed_ts, produced_ts, source, account (None sans comptes) et les
        drapeaux d'overage (#3755).

        `by_source` (défaut faux) : une ligne par SOURCE de publication
        (l'agent qui a produit le relevé) au lieu d'une par compte/jauge. Deux
        hôtes peuvent déclarer un compte homonyme (`codex/secondaire`) ; la
        vue unifiée garde le dernier relevé, la vue par source permet à
        l'alerte d'overage de ne pas laisser le relevé d'un hôte effacer
        celui d'un autre. Les autres lecteurs gardent la vue unifiée."""

    @abc.abstractmethod
    def gauge_latest(self, *, harness: str, account: str) -> list[dict]:
        """#1132 : le dernier relevé CONNU de chaque jauge d'un compte nommé,
        sans limite d'âge : le plus récent par instant de production
        (`produced_at` d'abord, NULL en dernier), puis par insertion — harness,
        key, used, resets_at_ts, window_s, observed_ts, produced_ts, source,
        account, drapeaux d'overage (#3755). Aucune ligne pour un compte
        inconnu."""

    @abc.abstractmethod
    def gauge_latest_window(self, *, harness: str, account: str) -> list[dict]:
        """#5466 : le dernier relevé CONNU de chaque jauge d'un compte nommé,
        la FENÊTRE d'abord : pour un même compte et une même jauge, une
        échéance `resets_at` plus tardive prouve que la fenêtre plus ancienne
        est close, si bien que le relevé de l'ancienne échéance est écarté
        même s'il a été inséré plus récemment. Dans la même fenêtre
        (échéances à `GAUGE_WINDOW_JITTER_S` près de la plus tardive, #5952),
        le plus récent par production puis insertion ; la ligne rendue porte
        alors l'échéance de ce relevé, pas forcément la plus tardive. Mêmes
        colonnes que `gauge_latest` ; aucune ligne pour un compte inconnu."""

    @abc.abstractmethod
    def assigners(self, *, since_s: float) -> list[str]:
        """L94 : les acteurs qui ont confié des lots dans les `since_s`
        dernières secondes — délégants (`work_item_delegations.delegated_by`)
        et auteurs d'une réassignation (`work assign`, note « assigné à … »)
        autres que le nouvel assigné. Noms tels qu'écrits (préfixe `agent:`
        compris), triés, sans doublon."""

    @abc.abstractmethod
    def record_balance(self, *, provider: str, currency: str, total: float,
                       granted: float | None, topped_up: float | None,
                       available: bool | None, account: str | None = None,
                       unless_within_s: float | None = None) -> dict | None:
        """Ajoute un solde horodaté (heure de la base) ; rend la ligne.
        `account` (L30) : le compte (clé d'API) dont c'est le solde.
        `unless_within_s` (L71) : rien n'est écrit (None) si un relevé de ce
        fournisseur, compte et devise a moins de `unless_within_s` secondes."""

    @abc.abstractmethod
    def recent_balance(self, *, provider: str, account: str | None,
                       within_s: float) -> bool:
        """L71 : un relevé de ce fournisseur (et compte) a-t-il moins de
        `within_s` secondes ? (plusieurs exécuteurs sur la même clé)"""

    @abc.abstractmethod
    def balances(self, *, provider: str | None, since_s: float,
                 account: str | None = None) -> list[dict]:
        """Soldes des `since_s` dernières secondes, plus le dernier relevé
        ANTÉRIEUR de chaque (fournisseur, devise, compte) — la base de la
        première différence —, dans l'ordre chronologique : provider, currency,
        total, granted, topped_up, available, account, observed_ts."""

    @abc.abstractmethod
    def balance_series(self, *, provider: str, account: str | None,
                       since_s: float) -> list[dict]:
        """#5411 : l'état d'une série de soldes (fournisseur + compte) en une
        lecture bornée, une ligne par devise : readings, first_ts, last_ts,
        spent (somme des baisses entre relevés), peak (sommet depuis la
        dernière hausse), total et available du dernier relevé. Remplace la
        lecture des 30 jours de lignes brutes pour les gardes de solde."""


# --------------------------------------------------------------------------
# hôte partagé multi-tenant (#7106, migration 0575)
# --------------------------------------------------------------------------

class Tenancy(Domain):
    """#7106 (avatar B3) : politique d'hôte partagé, liaisons des tenants et
    présence de leurs runners.

    La politique (`host_tenancy`) est écrite par `canon sync` ; la liaison
    tenant → utilisateur système, UID et runner (`host_tenants`) par le
    superviseur d'hôte ; la présence (`runner_presence`) par le runner du
    tenant, seulement sous une liaison existante.
    """

    @abc.abstractmethod
    def write_policy(self, host: str, canon: str, *, shared: bool,
                     tenants: Sequence[str], canon_ref: str | None) -> None:
        """Écrit la politique de partage d'un canon pour `host` ; un hôte non
        partagé et sans tenant efface la ligne."""

    @abc.abstractmethod
    def policy(self, host: str) -> dict:
        """`{shared, tenants}` de l'hôte, tous canons réunis (partagé si un
        canon le dit)."""

    @abc.abstractmethod
    def bind(self, host: str, tenant: str, *, unix_user: str, uid: int,
             runner_id: str, actor: str) -> dict:
        """Lie un tenant à son utilisateur système, son UID et son runner ;
        rend la ligne. Une liaison existante est remplacée."""

    @abc.abstractmethod
    def unbind(self, host: str, tenant: str) -> dict:
        """Retire la liaison si aucun agent du tenant n'est encore sur l'hôte
        (bail, tour ou ligne non déplacée) : `{removed, blocking}`."""

    @abc.abstractmethod
    def bindings(self, host: str | None = None) -> list[dict]:
        """Liaisons (avec la présence de leur runner : `seen_ts`, `version`,
        `profiles`, `state`) et, #7911, la fenêtre `login` ouverte
        (`login_until_ts`, `login_terms`, `login_opened_by`, `login_pod`,
        `login_pod_ended_ts`)."""

    @abc.abstractmethod
    def login_active(self, host: str, tenant: str) -> bool:
        """#7911 : la garde de connexion du siège est active pour ce tenant
        (la fonction SQL `ameesh_tenant_login_active`) : fenêtre ouverte et
        fin du pod de connexion non observée. Une fenêtre sans pod reste
        bornée par son échéance ; une fenêtre avec pod ne se rouvre pas à
        l'expiration seule, la fin observée du pod est requise."""

    @abc.abstractmethod
    def login_window(self, host: str, tenant: str) -> dict | None:
        """#7911 : la fenêtre `login` ouverte du tenant, ou None : `pod_name`,
        `expires_ts`, `pod_ended_ts`, `pod_ended_by`, `opened_ts`, `opened_by`.
        Le runner s'en sert pour observer la fin du pod sur le volume avant de
        reprendre (B/P2 #46731)."""

    @abc.abstractmethod
    def login_open(self, host: str, tenant: str, *, terms_ref: str,
                   actor: str, ttl_s: float, pod_name: str | None = None) -> dict:
        """#7911 : ouvre la fenêtre `login` d'un tenant (geste humain/avatar,
        `terms_ref` = preuve citable des conditions du fournisseur, D2).

        `pod_name` est le pod de connexion désigné, rendu au bureau AVANT sa
        création (défaut : nom unique dérivé du tenant). Une fenêtre dont la
        fin du pod a été observée, ou une fenêtre expirée sans pod, est fermée
        au passage ; une fenêtre encore ouverte et non terminée est refusée
        (`tenant-login-already-open`). Rend la ligne (id, host, tenant,
        pod_name, terms_ref, opened_by, opened_at, expires_at).
        """

    @abc.abstractmethod
    def login_pod_ended(self, host: str, tenant: str, *, pod_name: str,
                        by: str) -> bool:
        """#7911 : enregistre la fin observée du pod de connexion de la
        fenêtre ouverte (battement silencieux du volume, ou suppression
        constatée). Idempotent ; vrai si cette passe a écrit la fin."""

    @abc.abstractmethod
    def login_close(self, host: str, tenant: str, *, actor: str) -> dict:
        """#7911 : ferme la fenêtre `login` ouverte du tenant ; rend
        `{closed: bool, ...}` (idempotent si aucune fenêtre ouverte)."""

    @abc.abstractmethod
    def beat(self, host: str, tenant: str, runner_id: str, *, uid: int | None,
             version: str | None, profiles: Sequence[str] = (),
             pod_uid: str | None = None, login_ack: bool = False) -> bool:
        """Battement du runner d'un tenant ; faux sans liaison qui le nomme.

        #7108 : `profiles` publie les profils de compte `harnais/compte` que
        ce runner peut offrir (noms seulement, jamais un chemin ni un secret).
        #7697 : `pod_uid` est le UID Kubernetes observé par un runner d'enfant
        porté par un pod ; la garde de réclamation l'exige égal à
        `pod_hosts.pod_uid` (les hôtes non pod l'ignorent).
        #7911 : `login_ack` est l'acquittement du runner — baux rendus et
        tours arrêtés. L'état `state` ne vaut `login` que si la fenêtre
        `tenant_logins` est encore ouverte **et** que cet acquittement est
        vrai : un simple battement pendant la fenêtre ne suffit pas à dire au
        bureau que le PVC peut être monté par le pod de connexion."""

    @abc.abstractmethod
    def presence(self, host: str, tenant: str) -> dict | None:
        """Dernier battement du tenant sur l'hôte (`seen_ts`, `now_ts`,
        `runner_id`, `profiles`, `pod_uid`, `uid` observé, `binding_uid` de
        `host_tenants` et #7911 `state`), ou None. #7698 : le lecteur compare
        l'UID observé à celui de la liaison ; sur un hôte enfant, `pod_uid`
        doit encore être celui de `pod_hosts`."""


class PodProvisioning(Domain):
    """#7697 (design 7633 §8.2, §8.4) : demandes et templates d'enfants pod.

    Le parent écrit une ligne `pod_requests` (dans la transaction de
    `Ephemerals.create`) ; le pourvoyeur `system:ameesh-pod-provisioner`
    enregistre son template, réclame une demande, crée le pod, puis écrit
    `pod_hosts`/`host_tenancy`/`host_tenants` dans une transaction. À
    l'échéance, il supprime le pod et les lignes. Aucun secret ici : le nom
    du Secret enfant et des noms/digests d'outils seulement.
    """

    @abc.abstractmethod
    def register_template(self, name: str, *, namespace: str, image: str,
                          fingerprint: str, spec: dict, actor: str,
                          active: bool = True) -> dict:
        """Enregistre (ou met à jour) le template figé et son battement."""

    @abc.abstractmethod
    def ready(self, *, max_age_s: float = 120.0) -> dict | None:
        """Template actif vu récemment, ou None : sans lui, `children: pod`
        refuse (`spawn-pod-unsupported`)."""

    @abc.abstractmethod
    def get(self, child: str) -> dict | None:
        """Demande d'un enfant, ou None."""

    @abc.abstractmethod
    def get_by_id(self, request_id: str) -> dict | None:
        """Demande par son UUID, ou None.

        Lecteur de l'autorité d'admission (#7697, B du gel #44541) : le
        webhook ne fait pas confiance au label `ameesh.dev/child` du pod, il
        recoupe la demande écrite par le `spawn`."""

    @abc.abstractmethod
    def claim(self, worker: str) -> dict | None:
        """Réclame atomiquement la plus ancienne demande `requested` ; None
        s'il n'y en a pas (deux pourvoyeurs ne prennent pas la même)."""

    @abc.abstractmethod
    def running(self, request_id: str, *, pod_uid: str, pod_name: str,
                actor: str) -> dict | None:
        """Après création du pod : écrit dans UNE transaction `pod_hosts`,
        `host_tenancy`, `host_tenants`, et passe la demande à `running`.
        None si la demande n'est plus réclamable ou si l'enfant a disparu
        (le pourvoyeur supprime alors le pod)."""

    @abc.abstractmethod
    def fail(self, request_id: str, error: str) -> bool:
        """Marque la demande `failed` (message borné)."""

    @abc.abstractmethod
    def cancel(self, child: str, reason: str) -> bool:
        """Annule une demande encore vivante (délai de démarrage dépassé)."""

    @abc.abstractmethod
    def reclaim_stale(self, *, older_than_s: float = 300.0) -> int:
        """Remet en file les demandes `claimed` dont le pourvoyeur est mort."""

    @abc.abstractmethod
    def cleanup_candidates(self, *, limit: int = 32) -> list[dict]:
        """Demandes à supprimer (annulées, échues, expirées), avec l'hôte."""

    @abc.abstractmethod
    def cleanup(self, host: str) -> bool:
        """Supprime les liaisons d'un hôte enfant et marque la demande
        `deleted` ; le pod est supprimé par l'appelant avant cet appel."""

    @abc.abstractmethod
    def finish(self, request_id: str, state: str) -> bool:
        """Pose l'état terminal d'une demande (`deleted`/`expired`)."""


class PodHosts(Domain):
    """#7694 (design 7633 §8.3) : identité d'un hôte enfant porté par un pod.

    Le pourvoyeur d'enfants (P4) écrit la ligne dans la même transaction que
    `host_tenancy` et `host_tenants` ; la réclamation d'un enfant est fermée
    (`pod-host-unknown`) quand la ligne manque, a expiré ou ne porte pas le
    `pod_uid` observé. Cette tranche ne livre que la table et cet accès
    minimal : aucun enfant n'est créé ici.
    """

    @abc.abstractmethod
    def record(self, host: str, *, namespace: str, template: str, parent: str,
               tenant: str, uid: int, runner_id: str, pod_uid: str,
               expires_ts: float, state: str = "running") -> dict:
        """Écrit (ou remplace) l'identité de l'hôte enfant `host`."""

    @abc.abstractmethod
    def get(self, host: str) -> dict | None:
        """Ligne de l'hôte enfant, ou None (fail closed côté appelant)."""

    @abc.abstractmethod
    def active(self, host: str, pod_uid: str) -> bool:
        """Vrai seulement si `host` est `running`, non expiré, et que le
        `pod_uid` est celui de la ligne."""

    @abc.abstractmethod
    def remove(self, host: str, *, state: str = "deleted") -> bool:
        """Marque la ligne supprimée (`deleted`/`failed`) ; faux sans ligne."""


class PodSupervisor(Domain):
    """#7695 (design 7633 §3.3) : bail d'UN superviseur par hôte pod.

    Le superviseur d'un hôte pod est le seul écrivain de `host_resources`
    (donc de la porte), de `host_lifecycle` et du canon de l'hôte. Le bail
    est pris à la première passe de ressources, renouvelé à chaque passe et
    remis à l'arrêt propre ; une époque incrémentée à chaque prise empêche
    un ancien détenteur de renouveler ou de remettre le bail du suivant.
    Les hôtes non pod n'ont aucune ligne : leur comportement est inchangé.
    """

    @abc.abstractmethod
    def acquire(self, host: str, runner_id: str, ttl_s: float) -> int | None:
        """Prend le bail ; rend l'époque, ou None tant qu'un autre le tient."""

    @abc.abstractmethod
    def renew(self, host: str, runner_id: str, epoch: int, ttl_s: float) -> bool:
        """Renouvelle le bail du détenteur courant ; faux sinon."""

    @abc.abstractmethod
    def release(self, host: str, runner_id: str, epoch: int) -> bool:
        """Remet le bail à l'arrêt propre ; faux si l'époque a changé."""

    @abc.abstractmethod
    def holder(self, host: str) -> str | None:
        """`runner_id` du détenteur vivant, ou None (bail libre/expiré/remis)."""

    @abc.abstractmethod
    def lease(self, host: str) -> dict | None:
        """Ligne de bail (diagnostic/tests), ou None sans ligne."""


# --------------------------------------------------------------------------
# ressources des hôtes (lot L31, décision 0028, migration 0029)
# --------------------------------------------------------------------------

class HostLifecycle(Domain):
    """Durable withdrawal and return intent for admitted hosts (L232e).

    #4148 (B): `release_state` is what ameesh decided, `hook_state` the last
    state the external adapter acknowledged, `claims_open` the durable claim
    gate of a return. `begin_transition`/`finish_transition` journal a
    successful hook call per (host, generation, state), so a replay never
    calls it twice. #5932: `wait_transition` records an adapter that queued
    the transition asynchronously (`hook_wait_*`) without acknowledging it.
    `claim_release_scan` serialises the release scanner of
    one host across its runners; `next_scan_ts` spaces the expensive idle
    projection without slowing the cheap transitions.
    """

    @abc.abstractmethod
    def get(self, host: str) -> dict | None:
        """Current host mode/generation, scheduled return and release state."""

    @abc.abstractmethod
    def listing(self) -> list[dict]:
        """Persistent host controls, release/hook states included."""

    @abc.abstractmethod
    def claims_open(self, host: str, agent: str) -> bool:
        """#7799: may this agent open a turn on `host` right now?

        Same predicate as `begin_turn`'s `host_closed`
        (`ameesh_agent_claims_open`): false on a `draining` or `lost` host, on
        a `returning` whose claims stay closed, and under a live release
        fence, except for the fence's own probe agent. The runner worker reads
        it between turns to release its lease on a withdrawn host."""

    @abc.abstractmethod
    def guest_admit(self, host: str, token: str, *, ttl_s: float) -> str:
        """#8553: lease one guest (offload) job on `host`, "" when admitted.

        Under the shared `host-guest:<host>` lock, refuses with the word that
        refuses: `drain pending` while a drain waits, else
        `host_lifecycle.guest_refusal` of the host row; otherwise records a
        lease expiring after `ttl_s`."""

    @abc.abstractmethod
    def guest_renew(self, host: str, token: str, *, ttl_s: float) -> str:
        """#8553: extend a live lease, "" when renewed; `lease lost` when it
        expired or was revoked (forced drain), else the host row's refusal."""

    @abc.abstractmethod
    def guest_release(self, host: str, token: str) -> bool:
        """#8553: hand a lease back at the end of the job."""

    @abc.abstractmethod
    def return_probe(self, host: str) -> str | None:
        """#8552: the identity a closed return admits alone on `host`.

        The VM adapter names its wake probe (`return_probe`, 0552) once the
        host is `returning` with claims closed. The value is returned only
        while that window is live (`mode='returning' AND NOT claims_open`);
        an open or draining host returns None, so a stale name can never
        restrict a runner. The probe's runner reads it to serve the health
        mail alone until `VM-PROBE-ACK` (#8552). Served to a mediated runner
        by contract 1.18 (`host_lifecycle.return_probe`, scope H, forced
        host); an older executor server refuses it (`NotSupportedRemotely`),
        and the server side reservation guard (`mailbox.reserve`) still holds
        the ordinary mail there."""

    @abc.abstractmethod
    def guest_drain(self, host: str) -> dict | None:
        """#9585: the live pending-drain marker of `host`, None when none.

        `host`, `actor`, `reason`, `requested_ts`, `expires_ts`; only an
        unexpired marker is returned. `ameesh host status` shows it beside
        the lifecycle row, so a deferred return names its cause."""

    @abc.abstractmethod
    def drain(self, host: str, *, actor: str, duration: int | None = None,
              critical: Sequence[str] = (), automatic: bool = False,
              close_claims: bool = False, force_short_reason: str | None = None,
              force_reason: str | None = None, guest_lending: bool = False,
              guest_evidence_age_s: float | None = None) -> dict:
        """Close claims/enable atomically and retain agents' original host.

        #8384: `force_reason` is the operator's explicit override of the
        release-check guard, journaled with the drain (`host.drain_forced`);
        `None` means the guard refused nothing.

        #3029: an elected role holding its lease on this host is returned in
        the same transaction, with its epoch bumped, so another candidate can
        claim at once instead of waiting for the TTL. It stays out of the
        L232e handoff journal (there is no local work to publish).

        #4148: `automatic=True` records that ameesh drained a burst host by
        itself; `release_state` becomes `draining`. `close_claims` is true
        only when an external adapter must answer `busy` before a return; with
        no adapter the durable gate stays open, and the `draining` mode alone
        closes claims (an old binary needs that to bring agents back).

        #8553 (B de cx2): a live guest lease defers the drain. When the host
        may receive offloaded jobs, the lender's own fresh reading must also
        prove that its installed guest shell enforces the lease and that no
        guest job runs (old clients and old shells included): `guest_lending`
        requires that proof even from a reading that predates the measure;
        otherwise it is required only when the latest reading carries the
        measure. `guest_evidence_age_s` bounds the reading's age (default: the
        host staleness window). `force_reason` is the explicit override.

        #9585: the proof of the shell is its exact digest or, from a
        neighbouring release, a `SHELL_PROTOCOL` at least `LEASE_PROTOCOL`;
        a deferred drain stores its reason in the pending marker and journals
        `host.drain_deferred` when that reason changes."""

    @abc.abstractmethod
    def undrain(self, host: str, *, actor: str, claims_open: bool = True,
                generation: int | None = None,
                release_epoch: int | None = None,
                attempt_stale_after: float | None = None) -> dict | None:
        """Request agents' return; retained origin rows survive this request.

        #4148: `claims_open=False` leaves the claim gate closed for the
        `busy` hook; only the hook's success (or the explicit default) opens
        it. `release_state` returns to `busy` only when claims are opened.
        `generation`/`release_epoch` are the CAS of a return decided from a
        snapshot: a new withdrawal or another return makes it stale.
        `attempt_stale_after` refuses to reopen while an external adapter call
        is still in flight (younger than the bound), even from an older wave.
        """

    @abc.abstractmethod
    def begin_transition(self, host: str, generation: int, state: str, *,
                         release_epoch: int, actor: str, stale_after: float,
                         retry_after: float) -> dict | None:
        """Claim the right to call the adapter for one generation and state.

        None when the transition already succeeded (journal), when it is not
        due yet, when another live attempt holds it (younger than
        `stale_after`), when a failure is younger than `retry_after`, when an
        accepted asynchronous wait of the SAME state is younger than
        `retry_after` (#5932: the worker owns its completion), or when
        `release_epoch` moved (a return or a new withdrawal happened): no
        stale release decision is ever accepted. The state must also be legal
        for the current row (`busy` only while draining/returning,
        `draining` only while claims are closed, `idle-drained` only after
        the `draining` acknowledgement).
        """

    @abc.abstractmethod
    def finish_transition(self, host: str, generation: int, state: str, *,
                          release_epoch: int, actor: str, detail: dict,
                          error: str | None = None) -> dict | None:
        """Record one adapter transition, success or failure.

        Success journals `(host, generation, state)` (idempotent), clears the
        attempt and the error, and advances `hook_state`; `busy` also sets the
        release state to busy, `idle-drained` stamps the release. #7913: a
        `busy` that resyncs a `draining` acknowledged by an earlier generation
        (a withdrawal still `draining`, no return requested) keeps the release
        state: the withdrawal goes on with `draining`; it advances
        `release_epoch`, so a later return can still call `busy`. Claims stay
        closed until `open_claims` (a `busy` acknowledgement only means the
        adapter is ready, not that ameesh may already take a lease). Failure
        keeps the acknowledged state and the closed claims, and stores the
        bounded error for the alert. Returns the updated row.
        """

    @abc.abstractmethod
    def wait_transition(self, host: str, generation: int, state: str, *,
                        release_epoch: int, actor: str,
                        detail: dict | None = None) -> dict | None:
        """Record an adapter that accepted an asynchronous request (#5932).

        The queued request is a normal wait, never an acknowledgement: the
        acknowledged `hook_state`/`release_state` do not move, claims stay
        closed and no `release_error` is stored. `hook_wait_*` keeps the
        awaited state and the first instant of this wait (a retry of the same
        state keeps the first instant) so the scanner and the alert pass can
        tell a live wait from a stalled worker. None when the generation or
        the `release_epoch` moved, or when the transition attempt is no
        longer the current one.
        """

    @abc.abstractmethod
    def open_claims(self, host: str, generation: int, *,
                    require_busy: bool = True,
                    release_epoch: int | None = None,
                    attempt_stale_after: float | None = None) -> bool:
        """Reopen claims after a `busy` acknowledgement and a fresh reading.

        The release state becomes `busy` with the open gate (#7913).
        Only a host whose acknowledged hook state is `busy` can reopen; a
        replay, a stale generation or a moved `release_epoch` opens nothing.
        `require_busy=False` is the explicit operator path of a host whose
        adapter was removed. `attempt_stale_after` also refuses while an
        adapter call is in flight.
        """

    @abc.abstractmethod
    def close_claims(self, host: str, generation: int,
                     release_epoch: int) -> bool:
        """Close the durable claim gate of a current withdrawal (CAS).

        #4148: a hook configured after a drain (or a canon read late) must
        close claims before `draining`; the mode already closes them, so this
        only lets the adapter transition be accepted.
        """

    @abc.abstractmethod
    def note_return_request(self, host: str, *, actor: str,
                            reason: str | None = None,
                            automatic: bool = False,
                            expect_generation: int | None = None,
                            expect_release_epoch: int | None = None,
                            expect_automatic: bool | None = None,
                            adapter_cause: bool = False) -> dict | None:
        """Persist an explicit return intent without opening any claim.

        #4148: an `undrain` issued while an `idle-drained` hook is in flight
        must survive the hook's completion; the scanner then calls `busy` even
        if no work arrived. #9718: the first intent journals
        `host.return_requested` (actor, reason, generation, release epoch,
        mode, automatic); later notes keep the first instant and write no
        second event.

        #10174: the expected generation, release epoch and `automatic` flag
        are an optional compare-and-set against the row read by the caller.
        A scanner's decision computed on an automatic drain must not be
        written after an operator converted that drain to a manual window:
        the note returns None and the caller rereads the row.

        The row keeps the provenance of the last intent
        (`return_requested_automatic`): the conversion of an automatic drain
        drops a scanner intent (recomputable at the next pass) but keeps an
        operator's return (`automatic=False`), which no reading replaces.
        #10765: `adapter_cause` marks a VM-adapter note as carrying its own
        cause (elected role, announced return deadline, CI transition); a
        scanner note preserves that provenance, and an adapter repeat without
        cause restores the origin so the scanner may withdraw an automatic
        intent whose causes are gone.
        """

    @abc.abstractmethod
    def reopen_return(self, host: str, *, generation: int, release_epoch: int,
                      actor: str,
                      attempt_stale_after: float | None = None) -> dict | None:
        """Atomically reopen a return after a valid `busy` proof.

        The CAS is the generation and the release epoch of the snapshot, and
        the row must still carry `hook_state='busy'`; a released host also
        needs a `busy` journal entry newer than its last `idle-drained`
        (across generations and epochs). A new withdrawal, another return, or
        any in-flight adapter call younger than `attempt_stale_after` leaves
        the claims closed. Returns the updated row, or None.
        """

    @abc.abstractmethod
    def transition_journal(self, host: str) -> list[dict]:
        """Successful adapter transitions of a host, oldest first."""

    @abc.abstractmethod
    def transactions_open_since(self, ts: float) -> bool | None:
        """#11700: is another session of this database still in a transaction
        begun at or before `ts`? None when a session is hidden (no privilege
        to read its start): unknown, never read as settled."""

    @abc.abstractmethod
    def claim_release_scan(self, host: str, *, owner: str, lock_seconds: float,
                           scan_interval: float) -> dict | None:
        """Take or renew the per-host release scanner lock.

        None while another owner holds a live lock. The first claim schedules
        a scan now; `scan_due` says whether `next_scan_at` is due. A later
        claim by the same owner renews it.
        """

    @abc.abstractmethod
    def finish_release_scan(self, host: str, *, owner: str,
                            next_scan_at: float | None = None) -> bool:
        """Release the scanner lock, optionally scheduling the next scan."""

    @abc.abstractmethod
    def note_release_blocked(self, host: str, *, owner: str,
                             reason: str | None = None,
                             source: str | None = None) -> bool:
        """Record why the last automatic release scan did not drain a host.

        #4148: mainly the unknown run source of A's measurement, so the alert
        pass does not have to recompute the idle projection. `reason=None`
        clears the block; only the owner of the scanner lock writes.
        """

    @abc.abstractmethod
    def release_locks(self) -> list[dict]:
        """Scanner locks with their last block (`blocked_reason`, source, since)."""

    @abc.abstractmethod
    def agents(self, host: str, generation: int) -> list[dict]:
        """Agent origins ordered critical first, with progress/refusals."""

    @abc.abstractmethod
    def demand(self, agent: str, current_host: str) -> dict | None:
        """Current withdrawal or return request applicable to this agent."""

    @abc.abstractmethod
    def progress(self, host: str, generation: int, agent: str, *, operation: str | None,
                 missing: Sequence[str]) -> bool:
        """CAS progress against the current host generation."""

    @abc.abstractmethod
    def expire_returns(self, *, open_claims: bool = True,
                       hosts: Sequence[str] | None = None) -> list[dict]:
        """Convert elapsed planned withdrawals to durable return requests.

        #4148: `open_claims=False` keeps the claim gate closed so the `busy`
        hook answers first (the runner's path); the default preserves the
        historical direct call, where no adapter is involved.

        #4435: `hosts` restricts the conversion to those hosts (the mediated
        server expires only the hosts it scans); None keeps every one.
        #9718: each conversion journals `host.return_requested`
        (actor `scheduler`, reason `return_at reached`).
        """

    @abc.abstractmethod
    def complete_return(self, host: str, generation: int) -> bool:
        """Finish a return only when all remaining origins are home and unfenced."""

    @abc.abstractmethod
    def detect_losses(self, *, actor: str, older_than: int,
                      critical: Sequence[str] = (),
                      released_grace: float = 900.0) -> list[dict]:
        """Close stale known hosts atomically; loss is not a quiescence proof.

        #4148: a host that was released and whose `busy` hook answered is
        booting with stale readings on purpose; it is not lost for
        `released_grace` seconds (or until a post-ack reading reopens claims).
        """

    @abc.abstractmethod
    def reattach(self, host: str, agent: str, target: str, *, actor: str) -> dict:
        """Accept an already moved agent's permanent home and journal its origin.

        The source must be lost, the registry must name target, and no fence
        or active handoff may remain. Retires only this generation's return
        obligation; never moves a process or changes the agent's host.
        """

    @abc.abstractmethod
    def reconcile_loss(self, host: str, *, actor: str, fresh_within: int) -> dict:
        """Reopen a lost host only on a verified proof.

        Readings in database time must cover at least `fresh_within` without a
        hole that large, with no reading dated in the future; every origin
        agent not explicitly reattached must still be home and unfenced, with no active handoff and no
        `recover_source` attempt since the loss. A live lease of an agent that
        is home is the returning host's own runner and does not block the
        proof (#3180). The transition `lost -> returning -> available` is
        atomic and leaves its actor and evidence in `ameesh_events`. Returns
        `{"host", "mode", "reconciled", "missing", ...}`; a refusal names the
        missing proof.
        """


class HostResources(Domain):
    """Relevés des ressources d'un hôte (état d'exécution, jamais canon).

    #254 : la pause d'un hôte voulue par le propriétaire (`host_holds`, 0392).

    Un relevé porte : hôte, instant, mémoire disponible, swap utilisé, charge
    1 minute, nombre de CPU, disque libre (et le dossier mesuré), nombre de
    tours en cours ; L159d: PSI, application and guest shares, lendable
    capacity. Les mesures illisibles sont NULL : on ne devine pas.
    Instants rendus en secondes epoch (`sampled_ts`).
    """

    @abc.abstractmethod
    def roster(self) -> dict:
        """Read host presence and enrollment metadata, without resource contents."""

    @abc.abstractmethod
    def holds(self) -> list[dict]:
        """#254 : les pauses en cours (`until` pas encore passé, heure de la
        base) : host, reason, author, created_ts, until_ts, work_id."""

    @abc.abstractmethod
    def linked_holds(self) -> list[dict]:
        """#10012 : les pauses qui nomment un lot (`work_id` non NULL), en
        cours ou échues, avec l'état et le titre du lot (`work_state`,
        `work_title`, `project` = `work_items.app`) ; une ligne par hôte."""

    @abc.abstractmethod
    def hold(self, host: str, *, reason: str, author: str, seconds: float | None = None,
             until_ts: float | None = None, work_id: int | None = None) -> dict | None:
        """#254 : pose (ou remplace) la pause de `host`, pour `seconds` ou
        jusqu'à `until_ts`, bornée à l'heure de la base (après maintenant,
        24 h au plus) ; None hors de ces bornes. L'historique
        (`host_hold_events`) est écrit dans la même transaction.

        #10012 : `work_id` lie la pause au lot qu'elle attend (NULL : aucune
        liaison, comportement d'avant)."""

    @abc.abstractmethod
    def release(self, host: str, *, author: str) -> bool:
        """#254 : lève la pause de `host` (historique compris) ; faux s'il
        n'y en avait pas."""

    @abc.abstractmethod
    def hold_events(self, host: str | None = None) -> list[dict]:
        """#254 : l'historique des pauses et levées, dans l'ordre."""

    @abc.abstractmethod
    def gate_guard(self, host: str):
        """Context manager yielding host storage under a gate publication lock.
        All record() calls for this host share the lock. Read latest() inside
        the context and complete synchronous enable before releasing it."""

    @abc.abstractmethod
    def record(self, reading: dict) -> dict:
        """Ajoute un relevé (heure de la base) et élague les plus anciens que
        l'horizon de conservation ; rend la ligne écrite."""

    @abc.abstractmethod
    def latest(self, host: str) -> dict | None:
        """Le dernier relevé de l'hôte, ou None s'il n'y en a jamais eu."""

    def key_consumers(self, since_s: float) -> list[dict]:
        """#11660 : la dernière lecture des porteurs de clé de chaque hôte
        (`resources.key_consumers`) des `since_s` dernières secondes : host,
        sampled_ts, scanned_ts, providers, unreadable. Jamais de valeur."""
        raise NotImplementedError("key holders per host are unavailable")

    @abc.abstractmethod
    def history(self, host: str, limit: int) -> list[dict]:
        """Les `limit` derniers relevés de l'hôte, du plus ancien au plus récent."""

    @abc.abstractmethod
    def current(self, host: str | None, *, now: float | None = None) -> list[dict]:
        """Le dernier relevé de CHAQUE hôte connu (celui de `host` seulement
        s'il est donné), trié par nom d'hôte. #9712 : à ou avant `now` (epoch ;
        l'heure de la base par défaut) — un relevé postérieur à l'instant jugé
        n'est jamais courant, et un hôte sans relevé avant `now` est absent."""

    @abc.abstractmethod
    def runners(self, host: str, since_s: float) -> list[dict]:
        """#2022: the last reading of each runner of `host` (`runner_id`)
        within `since_s` seconds, the most zombies first."""

    @abc.abstractmethod
    def turns_in_progress(self, host: str) -> int:
        """Nombre d'agents de l'hôte en tour (statut `running`, bail vivant)."""

    @abc.abstractmethod
    def since(self, host: str, since_s: float) -> list[dict]:
        """L159g: the readings of the host over the last `since_s` seconds,
        oldest first (the pilot report)."""

    @abc.abstractmethod
    def disk_history(self, host: str, since_s: float, step_s: float) -> list[dict]:
        """#2879: the disk fields of the host's readings over the last
        `since_s` seconds, one reading per `step_s` bucket at most, oldest
        first (`id`, `sampled_ts`, `volumes`, `disk_path`, `disk_free_bytes`
        only) — the disk trend does not pay for the ~50 columns of `since`,
        nor for every reading of a dense history. Each `volumes` entry is
        reduced to its trend fields (`path`, `paths`, `disk_free_bytes`,
        `disk_total_bytes`, #9914)."""

    @abc.abstractmethod
    def record_harness_version(self, host: str, harness: str, *, path: str | None,
                               version: str | None, raw: str | None) -> None:
        """L120: the last version read of `harness` on `host` (one row per
        pair, replaced)."""

    @abc.abstractmethod
    def harness_versions(self, host: str | None = None) -> list[dict]:
        """L120: the versions read, by harness then host: `host`, `harness`,
        `path`, `version`, `raw`, `observed_ts` (epoch seconds)."""

    @abc.abstractmethod
    def lend_basis(self, host: str, since_s: float, slot_s: float,
                   percentile: float) -> dict:
        """L159d: history behind the lendable capacity, over the last
        `since_s` seconds: `samples`, `span_s` (time covered by readings
        with `app_cpu`), `min_free_mem_bytes` (lowest `mem_available +
        guest_mem`, over readings where both are known) and
        `app_cpu_p95` (the `percentile` of the application's CPU averaged
        per `slot_s` slot); None when not measured."""

    @abc.abstractmethod
    def usage(self, host: str, since_s: float, *, now: float | None = None) -> dict:
        """L94 : l'utilisation de l'hôte sur les `since_s` dernières secondes
        qui finissent à `now` (epoch ; l'heure de la base par défaut), bornes
        incluses — un relevé postérieur à `now` n'entre ni dans `samples` ni
        dans les agrégats : `samples`, `first_ts`, `last_ts`,
        `max_load_per_cpu`, `avg_load_per_cpu` (charge 1 min / CPU ; None sans
        mesure), `max_turns`, `avg_turns` (tours en cours)."""


class TurnResources(Domain):
    """Ressources rattachées à un tour (lot L31, décision 0028).

    L'exécuteur ouvre une ligne au lancement du harnais (groupe de processus,
    étiquette de conteneur) et la ferme au retour du tour. Une ressource qui
    survit à son tour est marquée `orphan` — **jamais supprimée** — et
    `ameesh alerts` la signale (`orphan_resource`).

    Délai de grâce (travail de fond d'un tour fini normalement) : la ligne
    reste `running`, son `ended_at` marque la fin du tour ; elle est fermée
    à la fin du travail de fond ou à l'échéance de la grâce.
    """

    @abc.abstractmethod
    def open_turn(self, turn_id: str, agent: str, host: str, *,
                  pgid: int | None, label: str | None,
                  containers: Sequence[str] | None = None) -> None:
        """Ouvre la ligne d'un tour (idempotent sur `turn_id`)."""

    @abc.abstractmethod
    def attach_cgroup(self, turn_id: str, cgroup: str) -> None:
        """L498 : rattache le cgroup délégué du tour (chemin relatif à la
        monture cgroup v2). Appelée juste après `open_turn` par l'exécuteur
        qui a un cgroup ; un exécuteur médié ne l'a pas (opération refusée au
        contrat, la ligne reste sans cgroup)."""

    @abc.abstractmethod
    def record_usage(self, turn_id: str, *, memory_peak_bytes: int | None,
                     cpu_usage_usec: int | None) -> None:
        """#5921: local cgroup counters, unavailable on mediated executors."""
        raise NotImplementedError

    @abc.abstractmethod
    def close_turn(self, turn_id: str, *, orphan: bool,
                   containers: Sequence[str] | None = None) -> None:
        """Ferme la ligne : `done` si la ressource est rendue, `orphan` sinon."""

    @abc.abstractmethod
    def begin_grace(self, turn_id: str,
                    containers: Sequence[str] | None = None) -> None:
        """Le tour est fini mais son travail de fond tourne encore (délai de
        grâce) : `ended_at` posé, la ligne reste `running` (ses conteneurs ne
        sont pas supprimés par le ménage tant qu'elle l'est)."""

    @abc.abstractmethod
    def mark_orphan(self, turn_id: str,
                    containers: Sequence[str] | None = None) -> None:
        """Marque `orphan` une ressource qui survit à son tour."""

    @abc.abstractmethod
    def settle(self, turn_id: str) -> None:
        """L147 : solde (`done`) la ligne d'un tour dont plus rien ne survit
        (groupe disparu au redémarrage de l'hôte, aucun conteneur en cours)."""

    @abc.abstractmethod
    def settle_many(self, turn_ids: Sequence[str]) -> int:
        """#220 r3 : `settle` de plusieurs lignes en une écriture ; le nombre
        de lignes soldées."""

    @abc.abstractmethod
    def settle_unchanged(self, rows: Sequence[dict]) -> list[str]:
        """#339 r2 : `settle` des lignes lues (`to_review`) qui n'ont pas
        changé depuis — même statut, fin, groupe et conteneurs ; une ligne
        qu'un tour a fermée, marquée ou prolongée entre-temps reste. Les
        `turn_id` soldés."""

    @abc.abstractmethod
    def mark_orphan_many(self, turn_ids: Sequence[str]) -> int:
        """#220 r3 : `mark_orphan` (sans conteneurs) de plusieurs lignes en une
        écriture ; seules celles qui n'étaient pas encore `orphan` changent."""

    @abc.abstractmethod
    def get(self, turn_id: str) -> dict | None:
        """La ligne d'un tour (L73 : un conteneur étiqueté par ce tour), ou None."""

    @abc.abstractmethod
    def open_by_agent(self, agent: str) -> list[dict]:
        """Les lignes encore `running` d'un agent, la plus récente d'abord."""

    @abc.abstractmethod
    def orphans(self, host: str | None = None, limit: int = 50) -> list[dict]:
        """Les lignes `orphan` (de l'hôte si donné), les plus récentes d'abord."""

    @abc.abstractmethod
    def to_review(self, host: str, idle_s: float, after_id: int = 0,
                  limit: int = 500) -> list[dict]:
        """#339: the rows of `host` that may have outlived their resources:
        `orphan` ones, and `running` ones whose turn (or grace period) ended
        or started more than `idle_s` ago, of `id` above `after_id`, by
        increasing `id`: a page of `limit` rows at most."""

    @abc.abstractmethod
    def orphans_started_before(self, host: str, before_ts: float, after_id: int = 0,
                               limit: int = 500) -> list[dict]:
        """L147 : les lignes `orphan` de l'hôte ouvertes avant `before_ts`
        (epoch), d'`id` supérieur à `after_id`, par `id` croissant : une page
        de `limit` lignes au plus (pagination par `id`)."""

    @abc.abstractmethod
    def running_started_before(self, host: str, before_ts: float, after_id: int = 0,
                               limit: int = 500) -> list[dict]:
        """L147b : les lignes `running` de `host` dont le tour a commencé (ou
        fini, délai de grâce) avant `before_ts`, par id croissant au-delà de
        `after_id` — la revue d'après démarrage les lit page par page."""

    @abc.abstractmethod
    def stale_running(self, older_than_s: float, host: str | None = None) -> list[dict]:
        """Les lignes encore `running` ouvertes il y a plus de `older_than_s`
        secondes (fin du tour, pour une ligne en délai de grâce) : un
        exécuteur mort les a laissées derrière lui."""

    @abc.abstractmethod
    def churn(self, since_ts: float, short_s: float) -> list[dict]:
        """L125 : par agent (ordre du nom), les tours FINIS lancés depuis
        `since_ts` : `agent`, `turns`, `short_turns` (durée sous `short_s`
        secondes), `first_short_ts` (début du premier tour court, ou None)."""


class Housekeeping(Domain):
    """Ménage de ce que les agents créent (lot L73, migration 0045).

    Deux tables d'état d'exécution : le journal du ménage
    (`housekeeping_log` : supprimé, évincé, retiré, gardé, signalé, avec la
    taille) et les worktrees apparus pendant un tour (`managed_worktrees`),
    rattachés à l'agent, au tour et au lot. Les décisions (quoi supprimer,
    quand, à quelles conditions) sont dans `ameesh.menage`.
    """

    @abc.abstractmethod
    def log(self, host: str, entries: Sequence[dict], *, actor: str) -> int:
        """Ajoute des lignes au journal (clés : kind, action, path, bytes,
        agent, lot, detail, data) ; rend le nombre de lignes écrites."""

    @abc.abstractmethod
    def purge_retention(self) -> None:
        """Élague les lignes de plus de 30 jours, une fois par passage
        effectif de ménage (jamais lors de chaque écriture du journal)."""

    @abc.abstractmethod
    def recent(self, host: str | None, since_s: float, limit: int = 50,
               kind: str | None = None) -> list[dict]:
        """Les lignes des `since_s` dernières secondes (de l'hôte si donné, de
        ce `kind` si donné — L162 : les signalements de /tmp ne se noient pas
        dans les bilans), les plus récentes d'abord ; instant en `at_ts`."""

    @abc.abstractmethod
    def latest_by_path(self, host: str | None, kind: str,
                       *, since_s: float | None = None,
                       only_paths_with: Sequence[str] | None = None,
                       path: str | None = None) -> list[dict]:
        """#222: the last line of each (host, path) of this `kind` (of the host
        if given). Without `since_s`, no time window nor limit: only the
        retention of the log bounds it; with it (#2851), the lines older than
        `since_s` seconds are left out — a caller that ignores them anyway
        does not sort the whole journal.

        `path` (#5587) restricts the read to this exact path (including an
        empty string); with a host, only one latest row is read.

        `only_paths_with` (#2851) restricts the result to the paths that have
        at least one line whose `action` is in this set. The line returned is
        still the **latest of that path, whatever its action and whatever its
        age**: a path last seen `unowned` then `deleted` comes back with
        `deleted`, so the caller never keeps a closed alert alive. The
        candidate filter runs in SQL, which keeps the sort on a handful of
        paths instead of the whole journal."""

    @abc.abstractmethod
    def summary(self, host: str | None, since_s: float) -> list[dict]:
        """Par (hôte, kind, action) : nombre de lignes et octets, sur les
        `since_s` dernières secondes (les bilans `mesure` exclus).

        #2617 : un signalement `orphan` (ré-écrit toutes les 12 h pour une
        entrée non attribuée) compte une fois par chemin, avec sa dernière
        taille ; #3728 : un relevé `unremovable` aussi (réécrit à chaque
        passage tant que l'épisode dure) ; les autres actions comptent leurs
        lignes."""

    @abc.abstractmethod
    def last_measure(self, host: str | None) -> list[dict]:
        """Le dernier bilan (`kind = mesure`) de chaque hôte (ou de `host`)."""

    @abc.abstractmethod
    def register_worktree(self, *, host: str, path: str, repo: str, agent: str,
                          lot: str | None, turn_id: str | None, branch: str,
                          head: str) -> dict | None:
        """Enregistre un worktree apparu pendant un tour ou découvert dans un
        dépôt local ; None s'il est déjà suivi (vivant ou gardé). Un chemin
        auparavant removed/gone reçoit un nouveau cycle, sans ancien lot."""

    @abc.abstractmethod
    def worktrees(self, host: str | None, statuses: Sequence[str] | None = None,
                  limit: int | None = 500) -> list[dict]:
        """Worktrees suivis (de l'hôte, des statuts donnés), les plus anciens
        d'abord ; instants en `created_ts`, `checked_ts`, `ended_ts`.
        `limit=None` : tous (#2174, le ménage de l'hôte)."""

    @abc.abstractmethod
    def set_worktree_status(self, worktree_id: int, status: str, detail: str) -> dict | None:
        """Change le statut d'un worktree suivi (`ended_at` posé pour
        `removed` et `gone`) ; rend la ligne, ou None."""

    @abc.abstractmethod
    def set_worktree_attribution(self, worktree_id: int, agent: str, lot: str,
                                 detail: str) -> dict | None:
        """Rattache un worktree suivi à l'agent et au lot que son nom prouve
        (#3266) : agent, lot et détail changent, le statut reste ; rend la
        ligne, ou None."""


class TurnObservation(Domain):
    """Les faits d'un tour ou d'une requête remise (#2167, lot #4831).

    Une seule lecture, sans écriture : le domaine métier
    (`ameesh.turn_observation`) en déduit l'état du tour, la comptabilité et
    la quiescence. Aucun contenu de message n'est rendu : la lecture ne
    sélectionne ni corps ni `payload`."""

    @abc.abstractmethod
    def read(self, *, turn: str | None = None, request: int | None = None) -> dict | None:
        """Les faits d'un tour (`turn`) ou d'un message de la boîte (`request`).

        Rend `{"request": ligne|None, "turn": {"id", "resource", "marker",
        "ledger"}, "open_reservation": ligne|None, "agent": ligne}` ;
        `request` est la ligne de la boîte (destinataire, état, `created_ts`,
        `delivered_ts`, `delivered_turn_id`, `withdrawn`), `resource`/`marker`/
        `ledger` les lignes `turn_resources`, `spend_pending` et `turn_costs`
        du tour (ou None), `open_reservation` la réservation ouverte de
        l'agent quand le tour n'a ni marqueur ni grand livre (#2166 : la clé
        du tour a disparu avec le marqueur), `agent` la ligne du registre.
        None si la cible n'existe pas (message inconnu, tour sans aucun fait,
        ou agent absent du registre).

        Une requête n'est pas un tour : un message non remis rend
        `"turn": {"id": None, ...}` et reste observable (l'agent est son
        destinataire)."""
        raise NotImplementedError


class Visibility(Domain):
    """Cache court de la règle de visibilité (0029) : le responsable et les
    administrateurs d'un hôte doivent avoir accès au dépôt de mémoire de la
    persona. Fail closed : l'absence de verdict frais n'admet pas."""

    @abc.abstractmethod
    def cached(self, persona: str, host: str, now_ts: float,
               context: str) -> dict | None:
        """Le verdict NON EXPIRÉ pour (persona, hôte) **et ce contexte**
        (empreinte du dépôt+forge, des humains requis et de leurs comptes) ;
        None si l'empreinte diffère, même si un ancien verdict vit encore."""

    @abc.abstractmethod
    def put(self, persona: str, host: str, *, ok: bool, diagnostic: str,
            repository: str | None, context: str, ttl_s: float) -> dict:
        """Écrit (ou remplace) le verdict, son contexte et son échéance ; rend
        la ligne."""

    @abc.abstractmethod
    def purge(self, now_ts: float) -> int:
        """Efface les verdicts expirés ; rend le nombre de lignes."""


# --------------------------------------------------------------------------
# liaisons de session (L41, décision 0030, migration 0034)
# --------------------------------------------------------------------------

class SessionBindings(Domain):
    """Liaison explicite (hôte, harnais, identifiant de session) → agent.

    Au plus UNE liaison active par (hôte, harnais, session) ; une liaison
    n'est jamais effacée : la révoquer pose `revoked_at`."""

    @abc.abstractmethod
    def active(self, host: str, harness: str, session_id: str) -> dict | None:
        """La liaison active de cette session sur cet hôte, ou None."""

    @abc.abstractmethod
    def bind(self, *, host: str, harness: str, session_id: str, agent: str,
             pid: int | None, created_by: str,
             pid_started_at: float | None = None) -> dict | None:
        """Crée la liaison si la session n'en a pas d'active ; rend la ligne
        créée, ou None si une liaison active existe déjà (rien n'est écrit).
        L46, L63 : `pid_started_at`, heure de démarrage du PID en secondes
        epoch (NULL : non contrôlée). L'ancienne `pid_start` (tops d'horloge
        Linux, 0036) n'est plus écrite ; elle reste lue."""

    @abc.abstractmethod
    def set_pid(self, binding_id: int, pid: int | None,
                pid_started_at: float | None = None) -> dict | None:
        """Change le PID ancêtre exigé (et son heure de démarrage, L46) d'une
        liaison ACTIVE ; None sinon."""

    @abc.abstractmethod
    def revoke(self, host: str, harness: str, session_id: str) -> dict | None:
        """Révoque la liaison active de cette session ; rend la ligne, ou None."""

    @abc.abstractmethod
    def listing(self, *, host: str | None = None, agent: str | None = None,
                include_revoked: bool = False) -> list[dict]:
        """Les liaisons (actives seulement par défaut), récentes d'abord."""

    @abc.abstractmethod
    def with_pids(self, host: str, pids: Sequence[int]) -> list[dict]:
        """Les liaisons actives de cet hôte dont le PID est dans `pids`."""


# --------------------------------------------------------------------------
# sessions mises de côté par lot et réveils sur lot actionnable (L165b, #408)
# --------------------------------------------------------------------------

class LotSessions(Domain):
    """Une ligne par (agent, lot) : la session mise de côté pour ce lot
    (`session_id` et le harnais, le compte et le dossier sous lesquels seuls
    elle se reprend), et les réveils de l'exécuteur sur ce lot (règle 1).
    La session ACTIVE reste au registre (`session_id`, `session_work_item`).
    #8458 : la ligne porte aussi la dette d'un réveil compté dont le tour n'a
    pas lancé son harnais (`wake_pending_at`, `wake_retries`,
    `wake_retry_reason`), effacée au lancement ou abandonnée après les
    rejeux — par lot, et sans perdre l'état à un redémarrage. La dette porte
    l'instant du réveil : un écrivain N-1 qui avance `last_wake_at` sans les
    colonnes neuves la rend caduque (il a pris ce réveil en charge)."""

    #: lots que la règle 1 reprend
    ACTIONABLE_STATES = lifecycle.ACTIVE
    #: note de lot qui retient le réveil (`ameesh work note N "hold: …"`)
    HOLD_PREFIX = "hold:"
    #: notes du réveil programmé (#2466 : pose, annulation, déclenchement) :
    #: elles ne changent pas la retenue d'un lot tenu par une note `hold:`
    WAKE_PREFIX = "wake:"

    @abc.abstractmethod
    def switch(self, name: str, owner: str, epoch: int, *, to_lot: str | None,
               harness: str | None, account: str | None, cwd: str | None,
               current: str | None = None, max_tokens: float | None = None) -> dict | None:
        """Change le lot de la session active, **fencé par le bail**, en une
        transaction : la session active `current` est mise de côté pour le lot
        de session noté au registre (s'il est un lot encore ouvert et porté
        par l'agent — assigné à lui, ou relecteur désigné de ce lot, #6012),
        avec l'origine notée à son OUVERTURE (`session_harness`,
        `session_cwd`, `session_account` si `session_origin` est `current` ;
        inconnue sinon, elle ne sera pas reprise) ; puis celle mise de côté
        pour `to_lot` devient active si ce lot est encore ouvert et porté par
        l'agent (assigné ou relecteur désigné) et qu'elle a été ouverte sous
        les harnais `harness`, compte `account` (celui du prochain tour) et
        dossier `cwd` (sinon elle est écartée et la session active est vide :
        une session neuve s'ouvrira). Un siège de relecture retiré ne porte
        plus le lot : sa session n'est pas reprise (relecteur exclu, §2).
        `max_tokens` : une session au cumul input+output atteignant ce seuil
        est écartée avant reprise (cache séparé exclu).
        `to_lot=None` : la session active est mise de côté pour son lot et
        AUCUNE ne devient active (`session_work_item` remis à NULL) — le tour
        part dans une session sans lot (#2055).
        Rend `{resumed, parked, discarded, discard_reason}` (identifiants ou
        None ; raison `origin`, `lot` ou `size`), ou None si le bail n'est plus le
        nôtre (rien n'est écrit)."""

    @abc.abstractmethod
    def park_role(self, name: str, owner: str, epoch: int, *,
                  current: str | None) -> dict | None:
        """#9822 : met de côté la session de RÔLE (active, sans lot noté) de
        l'agent avant un tour de lot, **fencé par le bail**, au lieu de
        l'oublier (#794). Une seule par agent, au registre
        (`role_session_*`), avec l'origine notée à son OUVERTURE (inconnue si
        `session_origin` n'est pas `current` : elle ne sera pas reprise) ; une
        session de rôle déjà de côté est remplacée. La session active est
        oubliée comme par `leases.clear_session` (`session_reset_at` posé).
        Une session active portant un lot n'est jamais mise de côté comme
        session de rôle (#794) : elle est seulement oubliée.
        Rend `{parked, replaced}` (identifiants ou None), ou None si le bail
        n'est plus le nôtre (rien n'est écrit)."""

    @abc.abstractmethod
    def resume_role(self, name: str, owner: str, epoch: int, *,
                    harness: str | None, account: str | None, cwd: str | None,
                    max_tokens: float | None = None) -> dict | None:
        """#9822 : rend active la session de rôle mise de côté, **fencé par le
        bail**, si aucune session n'est active et qu'elle a été ouverte sous
        `harness`, `account` et `cwd` (ceux du prochain tour) et que son
        cumul input+output reste sous `max_tokens` ; sinon elle est écartée.
        Dans les deux cas la place de rôle est vidée. Rend
        `{resumed, discarded, discard_reason}` (raison `origin` ou `size`),
        ou None si le bail n'est plus le nôtre (rien n'est écrit)."""

    @abc.abstractmethod
    def listing(self, name: str | None = None) -> list[dict]:
        """Les lignes (d'un agent), avec `parked_ts`, `last_wake_ts`,
        `wake_activity_ts`."""

    @abc.abstractmethod
    def actionable(self, name: str, *, today: str | None = None) -> list[dict]:
        """Les lots de l'agent que la règle 1 peut reprendre, par priorité
        puis ancienneté : assignés à lui, en `intake`/`build`, ou en `qa`
        quand un geste de l'auteur est dû (gel manquant, #3986, ou verdict
        courant bloquant, #5037) ; ni prévus après `today`, ni en attente
        d'une décision (demande non lue, jalon de
        décision ouvert), d'un lot bloquant ouvert, d'une note `hold:`
        (la dernière posée par un agent du registre ou un humain) ni d'un
        réveil programmé futur (#5028 ; sauf quand ce geste est dû, #5037).
        La retenue tient jusqu'à une note de l'assigné ou d'un humain
        (`human:…`), une levée explicite (`unhold:`, `hold lifted:`…) ou un
        changement d'état ;
        ne la lèvent pas une note `wake:` (#2466 : pose ou déclenchement d'un
        réveil programmé), une note de l'outillage (#3992 : composition de
        paquet, runner, git…) ni la note ordinaire d'un autre agent (#4162,
        comme `planned_waits.active_holds`). #10453 : ni un porteur de
        paquet que le composeur sans agent tient (bail de composition
        vivant, ou porteur créé il y a moins de deux minutes). Chaque
        ligne : `id`, `title`, `state`, `priority`, `activity_ts` (dernier
        signe de vie du lot : lot, journal, pointe de branche, courrier sur
        le lot), `wakes`, `last_wake_ts`, `wake_activity_ts`, `wake_pending`,
        `wake_retries`, `wake_retry_reason` (#8458 : dette d'un réveil non
        lancé, rejeu dû sans attendre le délai doublé)."""

    @abc.abstractmethod
    def note_wake(self, name: str, lot: int, activity_ts: float | None) -> dict:
        """Note un réveil de l'agent sur le lot, horloge de la base : le
        compte repart à 1 si le lot a vécu depuis le réveil précédent
        (`activity_ts` plus récent que `wake_activity_at`), sinon il croît.
        La ligne devient une dette (#8458, `wake_pending_at` au même instant
        que `last_wake_at`) : elle reste tant qu'un tour de ce lot n'a pas
        lancé son harnais, et `settle_lot_wake` l'efface ou l'abandonne après
        les rejeux. Une écriture N-1 qui avance ensuite `last_wake_at` sans
        les colonnes neuves rend la dette caduque (aucun rejeu). Rend la
        ligne."""

    @abc.abstractmethod
    def pending_lot_wakes(self, name: str) -> list[dict]:
        """#8458 : les réveils de lot comptés dont aucun tour n'a lancé son
        harnais (`wake_pending_at` non dépassé par `last_wake_at`), un par
        lot : `id` du lot, `wake_retries`, `wake_retry_reason`. La dette vit
        en base : un redémarrage de l'exécuteur la relit, et chaque lot a la
        sienne — le rejeu d'un lot n'est ni effacé ni compté par un autre.
        Une dette rendue caduque par un écrivain N-1 n'est pas rejouée."""

    @abc.abstractmethod
    def bump_lot_wake_replay(self, name: str, lot: int) -> int | None:
        """#8458 : réclame un rejeu de la dette du lot (écriture atomique) et
        rend le nombre de rejeux déjà réclamés (`wake_retries` incrémenté), ou
        None si le lot n'a plus de dette (lancé, abandonné ou jamais compté)."""

    @abc.abstractmethod
    def settle_lot_wake(self, name: str, lot: int, *, launched: bool,
                        reason: str | None = None,
                        max_retries: int = 5) -> dict:
        """#8458 : clôt la dette d'un réveil de lot, au lancement d'un tour sur
        le lot ou après un tour de réveil qui n'a pas démarré son harnais.

        `launched=True` : le harnais est parti — la dette est effacée
        (`wake_pending` faux, compteur et raison remis à zéro). #8465 : tout
        tour sur le lot (réveil, courrier, suite, consigne) solde sa dette,
        pas seulement celui choisi par `_lot_wake_spec`. Sinon : la
        raison du tour non lancé est notée ; quand les rejeux réclamés
        atteignent `max_retries`, la dette est abandonnée (compteur remis à
        zéro) et le délai doublé reprend. Rend `{found, pending, retries,
        reason}` tel qu'écrit."""

    @abc.abstractmethod
    def forget_lot_wake(self, name: str, lot: int) -> bool:
        """#8458 : efface la dette d'un réveil de lot devenue sans objet (lot
        fini, réassigné, tenu, plus actionnable). Rend vrai si une ligne en
        dette a été effacée."""

    @abc.abstractmethod
    def due_wakes(self, name: str, now: float, claim_ttl_s: float = 120.0) -> list[dict]:
        """#2466 : les réveils programmés échus des lots encore ouverts de
        `name`, par échéance puis priorité : `id`, `title`, `state`,
        `priority`, `wake_ts`. Un réveil programmé est un rendez-vous
        explicite : il ne dépend ni de l'état `intake`/`build`, ni d'une note
        `hold:`, ni d'une décision ouverte — seulement de l'assignation et de
        l'échéance. Un claim plus récent que `claim_ttl_s` écarte le lot : sa
        livraison est en cours. Une base d'avant 0466 rend une liste vide."""

    @abc.abstractmethod
    def claim_wake(self, name: str, lot: int, now: float,
                   claim_ttl_s: float = 120.0) -> dict | None:
        """#2466 : réclame le réveil programmé échu du lot (bail de livraison),
        en une écriture atomique : `wake_claim_at` est posé, rien n'est écrit
        au journal (#2614). Rend `{id, state, title, wake_ts}` ou None si le
        lot n'a plus de réveil échu, est déjà réclamé depuis moins de
        `claim_ttl_s`, n'est plus assigné à `name` ou est fini. L'échéance
        n'est pas effacée : `consume_wake` le fera au lancement du tour, un
        claim non consommé expirant après `claim_ttl_s`. Le détenteur renouvelle
        son bail avec `claim_ttl_s=0` tant que le lancement se prépare (#2614)."""

    @abc.abstractmethod
    def consume_wake(self, name: str, lot: int, wake_ts: float,
                     served_at: float | None = None) -> bool:
        """#2466 : consomme le réveil programmé délivré : efface `wake_at` et
        `wake_claim_at` (une seule fois), **seulement** si l'échéance est
        encore celle qui a été réclamée (`wake_ts`) et sous claim — une
        nouvelle échéance posée entre-temps est conservée. Rend False sinon.
        #2614 : la consommation écrit au journal, dans la même transaction, la
        ligne `wake: … delivered …` — un témoin par réveil réellement délivré.
        #8235 : `served_at` est l'instant mural de la remise (après l'écriture
        dans le pty) ; la ligne de délivrance en est datée, jamais du bail
        `wake_claim_at` qui la précède et peut être renouvelé entre-temps. Sans
        `served_at` (exécuteur), elle est datée de la consommation."""

    @abc.abstractmethod
    def purge(self, name: str | None = None) -> list[dict]:
        """Supprime les lignes des lots fusionnés, livrés ou fermés, ou qui ne
        sont plus portés par leur agent (ni assigné ni relecteur désigné,
        #6012) ; rend les lignes supprimées. Ne touche
        pas au registre : la session ACTIVE d'un lot fini est fermée par
        l'agent qui la détient, à son tour suivant, sous son bail (#794,
        revue Claude B1 : ce balayage n'a pas le bail et peut tomber en plein
        tour)."""


# --------------------------------------------------------------------------
# résultats de CI relevés en direct (`ci_runs`, `ci_test_failures`, L161c)
# --------------------------------------------------------------------------

class CiResults(Domain):
    """Exécutions de CI suivies et leurs tests en échec (jamais les réussites)."""

    @abc.abstractmethod
    def run(self, repo: str, run_id: int) -> dict | None:
        """L'exécution suivie, ou None."""

    @abc.abstractmethod
    def suite(self, *, since_ts: float, limit: int) -> list[dict]:
        """Exécutions CONCLUES de la suite complète des tests depuis
        `since_ts` (#1476), de la plus récente à la plus ancienne, au plus
        `limit` **par dépôt**, dans les contextes qui la garantissent :
        poussée ou pull request `release/**`|`integration/**` (source ou
        cible), ou exécution manuelle (`workflow_dispatch`) ; une poussée sur
        `main` est écartée (la voie documentation seule L161a y saute les
        parts, et `ci_runs` ne garde pas le mode du plan). Chaque ligne :
        repo, run_id, branch, base, event, `duration_s` (premier relevé du
        veilleur → conclusion, l'unité de la vue) et `concluded_ts`. Les
        exécutions annulées ou remplacées ne comptent pas (pas de durée de
        suite)."""

    @abc.abstractmethod
    def open_run(self, repo: str, run_id: int, *, head_sha: str, branch: str, event: str,
                 base: str, work_item_id: int | None, url: str | None,
                 workflow: str = "", created_at: str | None = None,
                 run_attempt: int = 1) -> dict:
        """Enregistre l'exécution (`running`) si elle est nouvelle ; la rend.
        `workflow` : le fichier de workflow qui l'a produite (#1110).
        `created_at` : la création de l'exécution chez GitHub (0422).
        `run_attempt` : l'essai GitHub de l'exécution (#901)."""

    @abc.abstractmethod
    def mark_started(self, repo: str, run_ids: Sequence[int]) -> None:
        """#747 : ces exécutions sont vues `in_progress` ; la première fois,
        `started_at` prend l'heure du relevé (la fin de l'attente d'un runner)."""

    @abc.abstractmethod
    def reopen_run(self, repo: str, run_id: int, *, run_attempt: int) -> dict | None:
        """Une exécution conclue que GitHub dit de nouveau en cours (relance,
        #901 : même `run_id`, `run_attempt` strictement supérieur) repasse
        `running`, note l'attempt et efface les messages de l'attempt
        précédent. None si rien ne change : attempt non supérieur (une liste
        en retard, #828, ne rouvre pas une exécution conclue au même attempt)
        ou tête plus récente de la branche (la relance d'une exécution périmée
        ne la ressuscite pas)."""

    @abc.abstractmethod
    def running(self, repo: str) -> list[dict]:
        """Les exécutions encore `running` du dépôt."""

    @abc.abstractmethod
    def running_on(self, branches: Sequence[str]) -> list[dict]:
        """Les exécutions encore `running` d'une branche de base, tous dépôts
        confondus (#846) : un main rouge est lu sans attendre la conclusion de
        ses jobs agrégateurs, qui peut rester des heures en file."""

    @abc.abstractmethod
    def conclude(self, repo: str, run_id: int, status: str) -> bool:
        """`running` → `status` ; False si elle était déjà conclue."""

    @abc.abstractmethod
    def supersede(self, repo: str, branch: str, head_sha: str, run_id: int) -> list[dict]:
        """Les exécutions `running` ou `cancelled` de la branche, plus
        anciennes que `run_id` et sur une autre tête, passent `superseded` ;
        rend celles qui ont changé."""

    @abc.abstractmethod
    def set_message(self, repo: str, run_id: int, which: str, message_id: int) -> None:
        """Note le message `urgent` ou `verdict` envoyé pour l'exécution."""

    @abc.abstractmethod
    def failures(self, repo: str, run_id: int) -> list[dict]:
        """Les tests en échec de l'attempt courant de l'exécution, dans
        l'ordre où ils ont échoué."""

    @abc.abstractmethod
    def add_failure(self, repo: str, run_id: int, *, run_attempt: int, part: str, test: str,
                    module: str, status: str, inherited: bool, excerpt: str, replay: str,
                    duration_s: float | None, failed_at: str | None) -> bool:
        """Enregistre un échec de l'attempt `run_attempt` ; False s'il l'était
        déjà (même part, même test, même attempt). Un échec de l'attempt
        précédent re-vu à la relance reprend la ligne et compte comme nouveau ;
        un événement d'un attempt antérieur ne réécrit jamais la ligne d'un
        attempt postérieur (#901)."""

    @abc.abstractmethod
    def set_failure_message(self, repo: str, run_id: int, run_attempt: int,
                            tests: Sequence[tuple], message_id: int) -> None:
        """Note le message qui a signalé ces échecs (`(part, test)`) de l'attempt."""

    @abc.abstractmethod
    def base_failures(self, repo: str, branch: str, *, workflow: str = "") -> dict:
        """Dernière exécution conclue (verte ou rouge) de la **tête la plus récemment
        poussée** de `branch`, pour ce workflow (#1683 : la conclusion la plus
        récente peut être celle d'une tête plus ancienne) : `{run_id, head_sha,
        tests}` (tests en échec de son attempt courant), ou {} sans exécution.
        Le workflow évite de comparer deux suites étrangères ; les lignes
        antérieures à la migration 0433, toutes de l'ancien filtre global
        `tests.yml`, y sont nommées."""

    @abc.abstractmethod
    def message_ids(self, repo: str, run_ids: Sequence[int]) -> list[int]:
        """Les messages envoyés pour ces exécutions (urgent et échecs)."""

    @abc.abstractmethod
    def for_lot(self, work_item_id: int, limit: int) -> list[dict]:
        """Les exécutions d'un lot, de la plus récente à la plus ancienne."""

    @abc.abstractmethod
    def at_heads(self, work_item_ids: Sequence[int]) -> list[dict]:
        """#9982 : par lot, dépôt et workflow, l'exécution non remplacée la
        plus récente sur la tête de branche enregistrée du lot
        (`work_item_id`, `workflow`, `status`)."""

    @abc.abstractmethod
    def latest_concluded(self, branches: Sequence[str]) -> list[dict]:
        """Par dépôt, branche et workflow, sur la dernière tête conclue de la
        branche, l'exécution conclue verte ou rouge la plus récente. #3686 :
        un `workflow_dispatch` d'un workflow qui ne tourne jamais autrement
        sur la branche n'y compte pas (geste d'opérateur, pas l'état fusionné)."""

    @abc.abstractmethod
    def green_since(self, repo: str, branch: str, since_ts: float,
                    expected: Sequence[str] = ()) -> dict | None:
        """#11345 : la première tête de `branch` (dépôt `repo`) entièrement
        verte après `since_ts`, ou None. L'exigence est figée par tête : sur
        cette tête, la dernière exécution de chacun de ses workflows est
        conclue `success` (aucune en cours, annulée ou rouge), la dernière de
        ces conclusions est postérieure à `since_ts`, et tout workflow relevé
        sur la branche avant sa première exécution (relu jusqu'à
        `GREEN_WINDOW_D` jours avant `since_ts`) y a aussi tourné vert, comme
        chaque workflow de `expected` (la suite attendue, exigée même sans
        aucun run relevé) : une absence n'est jamais une preuve. Un workflow apparu après cette tête
        ne la disqualifie pas. Les exécutions de pull
        request et les dispatchs d'une suite qui ne suit pas la base ne
        comptent pas. Rend `{head_sha, run_id, workflow, concluded_ts}` : un
        vert acquis reste acquis, une tête rouge ultérieure ne l'efface pas."""

    @abc.abstractmethod
    def head_replaced(self, repo: str, branch: str, head_sha: str, run_id: int) -> bool:
        """Vrai si une autre tête de cette branche a été vue après cette
        exécution (une exécution de `run_id` supérieur) : son verdict serait
        périmé."""

    # -- #845 : garde de la CI (runners et file), relevée par l'API ---------
    @abc.abstractmethod
    def observe_runners(self, repo: str, runners: Sequence[dict]) -> None:
        """Enregistre l'état des runners du dépôt (relevé `ci.Watcher`) :
        `[{id, name, busy, job, stuck, labels, online}]`. `stuck_since` garde le
        début de l'épisode « busy sans job in_progress » et redevient NULL dès
        qu'il finit ; `busy_since` suit l'état busy, pour le diagnostic. #8031 :
        `labels` porte les étiquettes du runner, en ligne ou hors ligne (NULL :
        non relevé), pour la correspondance hôte → file servie. #8422 :
        `online` dit si le runner est connecté (un runner hors ligne n'est
        jamais busy) ; `last_busy_at` garde le dernier relevé où il était
        occupé, que la fin du job efface de `busy_since`. `state_seen_at` date
        ces deux faits dans la même écriture que `seen_at` : un veilleur N-1
        qui ne nomme pas ces colonnes laisse un écart, lu comme un doute. Les
        runners absents du relevé (retirés du dépôt) sont supprimés : pas
        d'alerte fantôme. Un relevé partiel n'est jamais écrit (l'appelant le
        saute)."""

    @abc.abstractmethod
    def stuck_runners(self) -> list[dict]:
        """Les runners dont l'épisode « busy sans job in_progress » est encore
        ouvert : `{repo, runner_id, name, job, since_ts, busy_ts, seen_ts}`
        (`since_ts` : début de l'épisode)."""

    @abc.abstractmethod
    def all_runners(self) -> list[dict]:
        """#8031 : tous les runners relevés du dépôt, avec `labels` (liste ou
        NULL) et `seen_ts` : une VM CI arrêtée reste enregistrée hors ligne,
        et ses étiquettes nomment la file qu'elle peut servir au réveil.
        #8422 : `online` (connecté ?) et `last_busy_ts` (dernier relevé busy,
        NULL si jamais vu busy) fondent la preuve de retour et celle de repos
        de l'adaptateur VM ; `state_seen_ts` date leur écriture et doit valoir
        `seen_ts` (NULL ou différent : relevé N-1, donc doute)."""

    @abc.abstractmethod
    def observe_queue(self, repo: str, *, oldest_id: int | None, oldest_at: str | None,
                      queued: int, wait_published: bool = False) -> None:
        """Enregistre la file **de capacité** vue du dépôt : le plus vieux
        **job** `queued` qu'aucun runner libre ne peut prendre (`oldest_id` :
        identifiant GitHub du job ; `oldest_at` : son `created_at`) et le
        nombre de jobs dans ce cas, toutes exécutions non conclues. Un run
        peut être ancien (reprise) ou `in_progress` et porter un job en file :
        la date du run ne date pas ses jobs. #7015 : un job retenu par sa
        propre exécution (matrice `max-parallel` au plafond, `needs`) pendant
        qu'un runner libre porte ses labels n'est pas une attente de capacité
        et n'est pas compté (`ci.Watcher`). `queued=0` efface le relevé
        précédent.

        #8031 : `wait_published` estampille `wait_seen_at` dans la même
        écriture que `seen_at`, preuve que `ci_queue_wait` vient de cette
        passe. Un veilleur N-1 rafraîchit la file sans publier les groupes :
        le champ reste NULL ou antérieur, et le lecteur doute."""

    @abc.abstractmethod
    def queued_oldest(self) -> list[dict]:
        """Le dernier relevé de file de capacité par dépôt : `{repo,
        oldest_id, oldest_ts, queued, seen_ts, wait_seen_ts, scan_seen_ts}`
        (les dépôts sans job en attente de runner ont `oldest_ts` NULL ;
        #8031 : `wait_seen_ts` date la publication de `queue_wait`, NULL si
        elle n'a pas eu lieu dans cette passe ; `scan_seen_ts` date le stamp
        atomique des groupes, NULL s'il n'a jamais été publié)."""

    @abc.abstractmethod
    def queue_wait(self) -> list[dict]:
        """#8031 : la file du réveil, groupée par jeu d'étiquettes demandées :
        `{repo, labels, oldest_id, oldest_ts, queued, seen_ts}`. Un groupe
        n'existe que pour un job qu'**aucun runner en ligne** ne peut servir
        (plus étroit que la file de capacité `queued_oldest`, qui compte aussi
        l'attente d'un créneau) ; `labels` est le jeu trié et replié en
        minuscules. Les lignes d'un dépôt sont remplacées à chaque relevé
        complet ; `seen_at` date ce relevé."""

    @abc.abstractmethod
    def wake_queue(self) -> list[dict]:
        """#8031 : la preuve de réveil lue en UNE requête (même instantané) :
        `{repo, oldest_ts, queue_queued, seen_ts, wait_seen_ts, scan_seen_ts,
        labels, wait_oldest_ts, wait_queued, group_seen_ts}`. La file de
        capacité, le stamp `ci_queue_wait_scan` et les groupes sont joints :
        un `observe_queue_wait` concurrent ne peut pas mélanger les timestamps
        d'une génération avec les groupes d'une autre. Une ligne par groupe ;
        une file vide rend une ligne au `labels` NULL, avec son stamp. Sans
        ligne de capacité, le dépôt est absent (le lecteur doute)."""

    @abc.abstractmethod
    def observe_queue_wait(self, repo: str, groups: Sequence[dict]) -> None:
        """#8031 : remplace la file du réveil du dépôt par `groups`
        (`[{labels, oldest_id, oldest_at, queued}]`, `oldest_at` : date ISO du
        plus vieux job). Le veilleur l'écrit AVANT `observe_queue`, dont
        `wait_published=True` estampille `wait_seen_at`. Les groupes et leur
        stamp `ci_queue_wait_scan` sont écrits atomiquement, même quand la
        liste est vide : une écriture interrompue laisse un stamp antérieur ou
        NULL (donc « doute »), jamais une file fraîche aux groupes disparus.
        Les groupes présents sont mis à jour, les disparus retirés ; une liste
        vide efface le relevé des groupes mais publie le stamp."""

    @abc.abstractmethod
    def prune_queue(self, repos: Sequence[str]) -> None:
        """Retire les relevés de file des dépôts hors du périmètre actif
        `repos`. Un dépôt sorti de `github.projects` ne doit pas laisser une
        ligne qui fonderait une alerte de silence perpétuelle sur les autres
        hôtes (#2957), ni un réveil de VM (#8031). Un périmètre vide ne purge
        rien : il ne prouve pas que des dépôts ont été retirés."""

    # -- #3344 : âge de la carte de mesure ----------------------------------
    @abc.abstractmethod
    def observe_map(self, repo: str, *, branch: str, run_id: int | None,
                    head_sha: str | None, published_at: str | None) -> None:
        """Enregistre la dernière exécution réussie de `carte.yml` vue sur la
        branche de base `branch` du dépôt (`published_at` : son `updated_at`
        GitHub ; tout à None si aucune n'a été trouvée). La date du relevé est
        celle de la base."""

    @abc.abstractmethod
    def maps(self) -> list[dict]:
        """Le dernier relevé de carte par dépôt : `{repo, branch, run_id,
        head_sha, published_ts, seen_ts}` (`published_ts` NULL : aucune
        exécution réussie trouvée)."""

    @abc.abstractmethod
    def forget_map(self, repo: str) -> None:
        """Retire le relevé de carte d'un dépôt qui ne porte plus `carte.yml`."""

    @abc.abstractmethod
    def prune_maps(self, repos: Sequence[str]) -> None:
        """Retire les relevés de carte des dépôts hors du périmètre actif
        `repos` (comme `prune_queue`) ; un périmètre vide ne purge rien."""

    @abc.abstractmethod
    def expect_disk(self, repo: str, *, host: str, volume: str) -> None:
        """#5630 : attend une sonde ; ne remplace aucune mesure acquise.
        #5633 : repousse `seen_at` (dernière apparition dans les jobs) ; la
        première apparition `first_seen_at` reste stable."""

    def ci_boot_evidence(self, host: str, repo: str) -> dict | None:
        """Optional CI boot evidence; unsupported stores remain conservative."""
        return None

    @abc.abstractmethod
    def observe_disk(self, repo: str, *, host: str, volume: str, run_id: int | None,
                     sampled_ts: float, free_bytes: int, total_bytes: int,
                     boot_id: str | None = None, boot_time: int | None = None) -> None:
        """#5630 : garde la mesure la plus récente de chaque volume de VM CI."""

    @abc.abstractmethod
    def disks(self) -> list[dict]:
        """#5630 : mesures physiques CI (sampled_ts NULL si jamais reçue).
        #5633 : `first_seen_ts` date la première apparition (grâce initiale),
        `seen_ts` la dernière (oubli)."""

    @abc.abstractmethod
    def forget_disks(self, repo: str, hosts: Sequence[str], *, older_than_s: float) -> None:
        """#5633 : oublie les volumes des VM de `repo` absentes des jobs `hosts`
        depuis `older_than_s` ; une VM encore vue (`seen_at` récent) est gardée
        même sans mesure fraîche (sonde cassée, lecture ratée)."""

    @abc.abstractmethod
    def prune_disks(self, repos: Sequence[str]) -> None:
        """#5630 : retire les disques des dépôts sortis du périmètre actif."""

    @abc.abstractmethod
    def observe_disk_refusal(self, repo: str, *, host: str, event_id: str, payload: dict) -> None:
        """#5751 : insère une fois un refus natif ; ne modifie aucun verdict."""

    @abc.abstractmethod
    def disk_refusals(self, repo: str) -> list[dict]:
        """#5751 : au plus 100 refus sans courrier, verrouillés SKIP LOCKED.
        À appeler dans la transaction d'envoi, sur le veilleur direct seul."""

    @abc.abstractmethod
    def set_disk_refusal_message(self, repo: str, *, host: str, event_id: str, message_id: int) -> None:
        """#5751 : acquittement durable dans la transaction du courrier."""

    @abc.abstractmethod
    def dismiss_disk_refusal(self, repo: str, *, host: str, event_id: str) -> None:
        """#5754 : acquitte sans courrier une ligne illisible (message_id 0),
        pour qu'elle ne retienne pas la fenêtre des 100 refus dus."""

    @abc.abstractmethod
    def claim_disk_dispatch(self, repo: str, *, now: float, interval_s: float) -> bool:
        """#5751 : consomme atomiquement une intention de sonde dédiée."""

    @abc.abstractmethod
    def claim_disk_read(self, repo: str, *, now: float, interval_s: float) -> bool:
        """#11312 : revendique atomiquement le relevé des sondes disque de
        `repo` : vrai si aucun processus ne l'a fait depuis `interval_s`."""

    @abc.abstractmethod
    def disk_signals(self) -> list[dict]:
        """#5751 : signaux non fiables, uniquement levants, distincts des mesures."""

    # -- #845 (revue N/P2 2328) : fenêtre et cache du relevé ----------------
    @abc.abstractmethod
    def claim_guard_scan(self, repo: str, *, now: float, window_s: float) -> bool:
        """Revendique la fenêtre du relevé de `repo`, atomiquement, à
        l'horloge `now` : vrai si aucun relevé ne l'a prise depuis `window_s`.
        L'écriture précède tout appel HTTP, donc deux relevés concurrents ne
        peuvent pas doubler le coût et un relevé tué en vol expire."""

    @abc.abstractmethod
    def finish_guard_scan(self, repo: str, *, now: float, calls: int, runs: int,
                          covered: int, complete: bool, reason: str | None = None) -> None:
        """Clôt le relevé : appels réellement consommés, exécutions listées et
        couvertes, et raison d'un relevé incomplet (qui n'a rien publié)."""

    @abc.abstractmethod
    def observe_guard_run(self, repo: str, *, run_id: int, attempt: int, status: str,
                          queued: int, oldest_id: int | None, oldest_at: str | None,
                          runners: dict) -> None:
        """Écrit le relevé d'une exécution : jobs `queued` (compte et plus
        vieux) et runners tenant un job `in_progress` (`{nom: job}`)."""

    @abc.abstractmethod
    def prune_guard_runs(self, repo: str, keep) -> None:
        """Retire du cache les exécutions absentes de `keep`
        (`(run_id, attempt)`), qui ne sont plus non conclues."""


class Handoffs(Domain):
    """L232a: destination reservations and durable lot-boundary handoffs."""

    @abc.abstractmethod
    def controller(self, operation: str, *, reconcile: bool = False):
        """Lock context yielding the journal DB, or None if another controller owns it.

        Serialize bounded, idempotent adapter steps with cancel/retry. Journal
        changes commit independently of this lock so the destination can claim
        after activation. Adapters must impose timeouts; no agent-row lock
        spans an external call.
        """

    @abc.abstractmethod
    def begin_effect(self, operation: str, expected: str, effect: str) -> dict | None:
        """Commit effect intent under the controller epoch before invoking a host."""

    @abc.abstractmethod
    def finish_effect(self, operation: str, epoch: int) -> dict:
        """Clear a completed or explicitly quiesced intent under the current controller."""

    @abc.abstractmethod
    def prepare_reconcile(self, operation: str, epoch: int) -> dict:
        """CAS the unfinished intent under the current epoch before host reconciliation."""

    @abc.abstractmethod
    def get(self, operation: str) -> dict | None: ...

    @abc.abstractmethod
    def active(self, agent: str) -> dict | None: ...

    @abc.abstractmethod
    def cooling(self, agent: str, seconds: int) -> bool: ...

    @abc.abstractmethod
    def occupancy(self, host: str) -> int: ...

    @abc.abstractmethod
    def hold(self, operation: str, expected: str) -> dict | None: ...

    @abc.abstractmethod
    def events(self, operation: str) -> list[dict]: ...

    @abc.abstractmethod
    def reserve(self, operation: str, plan: dict, *, ttl: int) -> dict | None: ...

    @abc.abstractmethod
    def renew(self, operation: str, *, ttl: int) -> dict | None:
        """Renew a held reservation after explicit adapter reconciliation and fresh readings."""

    @abc.abstractmethod
    def transition(self, operation: str, expected: str, state: str,
                   *, evidence: dict | None = None, detail: str = "") -> dict | None: ...

    @abc.abstractmethod
    def drain(self, operation: str) -> dict | None: ...

    @abc.abstractmethod
    def recover_source(self, operation: str, *, proof: dict) -> dict | None:
        """Fence the expired source epoch after scoped quiescence and publication proof."""

    @abc.abstractmethod
    def promote_loss(self, operation: str) -> dict | None:
        """Convert a pre-switch handoff after loss, preserving its capacity reservation."""

    @abc.abstractmethod
    def cancellation_guard(self, operation: str):
        """Yield a journal API whose completion/fence writes share the source gate transaction."""

    @abc.abstractmethod
    def cancel_unused(self, operation: str) -> dict | None:
        """#5864: cancel an expired, never-fenced plan without host effect; None otherwise."""

    @abc.abstractmethod
    def switch(self, operation: str, *, cwd: str, brief: str) -> dict | None: ...

    @abc.abstractmethod
    def unfence(self, operation: str, expected: str, state: str) -> dict | None: ...


class PrevalidationReports(Domain):
    """Rapports de prévalidation au gel (#1770, 0450) : une ligne par (lot, tête).

    Le rapport `ameesh-prevalidation/1` est une preuve, pas un verdict : il ne
    remplace ni la désignation au gel (#1617) ni le gel dérivé (#1756)."""

    @abc.abstractmethod
    def record(self, report: dict) -> None:
        """Écrit le rapport de sa clé (lot, tête), après le run distant ;
        réécrire la même clé remplace le rapport courant."""

    @abc.abstractmethod
    def report(self, work_item_id: int, head_sha: str) -> dict | None:
        """Le rapport enregistré pour cette tête exacte, ou None."""

    @abc.abstractmethod
    def latest(self, work_item_id: int) -> dict | None:
        """Le rapport le plus récent du lot (toute tête), ou None."""

    @abc.abstractmethod
    def open_demand(self, work_item_id: int, head_sha: str, *, waiting_until: float,
                    hosts: Sequence[str] = ()) -> None:
        """#8537 : arme la demande de prévalidation d'une tête gelée.

        La ligne `(lot, tête)` porte `outcome='waiting-host'` et, dans
        `report`, la borne absolue (`waiting_until`, epoch) et les hôtes
        déclarés. Le gel l'arme juste avant d'attendre son hôte et la lève à
        la sortie de l'appel, quelle que soit l'issue : aucune demande ne
        survit à son appelant. Une demande dont le processus meurt sans la
        lever expire à `waiting_until` et ne réveille plus. Le vrai rapport ou
        un non concluant la remplace."""

    @abc.abstractmethod
    def close_demand(self, work_item_id: int, head_sha: str) -> None:
        """#8537 : lève la demande de cette tête (une ligne `waiting-host` seulement).

        Un rapport final déjà écrit (`record`) n'est jamais effacé : la levée
        ne touche que l'état d'attente."""

    @abc.abstractmethod
    def due_demands(self, now: float, limit: int = 100) -> list[dict]:
        """#8537 : les demandes vivantes, pour l'hôte qui doit les servir.

        Rend ``work_item_id``, ``app``, ``head_sha`` et ``waiting_until`` des
        lignes `waiting-host` d'un lot encore en `qa`, dont la tête est toujours la
        tête gelée et dont la borne n'est pas passée. Une tête regelée depuis,
        un lot sorti de la validation ou une demande expirée ne réveillent
        plus. La borne vient de l'échéance réelle de l'appelant, jamais d'une
        durée en dur."""

    @abc.abstractmethod
    def failures_since(self, work_item_id: int, seconds: float,
                       limit: int = 500) -> list[dict]:
        """#7988 : les rapports non verts **des autres lots** écrits depuis
        `seconds` secondes et qui nomment des tests en échec
        (`work_item_id`, `head_sha`, `report`), du plus récent au plus
        ancien, au plus `limit`."""


# --------------------------------------------------------------------------
# le stockage d'une connexion
# --------------------------------------------------------------------------

class GithubWatch(Domain):
    """#2845: transactional GitHub intake; notifier host only."""

    @abc.abstractmethod
    def audit_activate(self, project, repo, workflow, now):
        """Persist initial activation once and return the audit cursor."""

    @abc.abstractmethod
    def audit_lock(self):
        """Serialize receipt consumption across workflows and repositories."""

    @abc.abstractmethod
    def audit_receipts(self, ids):
        """Structured pre-act evidence for exact candidate identifiers."""

    @abc.abstractmethod
    def audit_known(self, repo, runs):
        """Already processed (run ID, attempt) pairs."""

    @abc.abstractmethod
    def audit_consumed(self, ids):
        """Candidate receipts already matched to a production attempt."""

    @abc.abstractmethod
    def audit_record(self, repo, workflow, run, pregeste_id, reason):
        """Persist one attempt and its correlation outcome."""

    @abc.abstractmethod
    def audit_advance(self, project, repo, workflow, until):
        """Advance only after audit outcomes and alerts have committed."""


    @abc.abstractmethod
    def cursor(self, project: str, repo: str) -> float | None:
        """Last completed scan, absent before bootstrap."""

    @abc.abstractmethod
    def lock(self, project: str, repo: str, initial: float) -> float:
        """Create and lock the cursor until commit; return its timestamp."""

    @abc.abstractmethod
    def remember(self, project: str, repo: str, kind: str, object_id: int,
                 digest: str) -> bool:
        """True only for a new object version. Caller holds the cursor lock."""

    @abc.abstractmethod
    def advance(self, project: str, repo: str, until: float) -> None:
        """Advance after every mailbox deposit succeeded, never backwards."""

    @abc.abstractmethod
    def scan(self, project: str, repo: str) -> dict | None:
        """Incomplete scan window and next page, absent when the scan is complete."""

    @abc.abstractmethod
    def checkpoint(self, project: str, repo: str, progress: dict | None) -> None:
        """Persist or clear partial progress atomically with mailbox delivery."""

    @abc.abstractmethod
    def track(self, project: str, repo: str, agent: str, entries: list,
              now: float) -> None:
        """#5506: open one follow-up per delivered input (a new version reopens it)."""

    @abc.abstractmethod
    def open_entries(self, limit: int, *, checked_before: float | None = None
                     ) -> list[dict]:
        """#5506: inputs delivered and not yet proven handled, oldest first.

        ``checked_before``: only those never checked or checked at or before
        that instant, least recently checked first (round robin)."""

    @abc.abstractmethod
    def local_proof(self, entry: dict) -> str | None:
        """#5506: a lot carrying the issue_ref, or a later lot note citing the URL."""

    @abc.abstractmethod
    def resolve(self, entry: dict, proof: str, now: float) -> None:
        """#5506: close a follow-up on its proof."""

    @abc.abstractmethod
    def mark(self, entries: list, column: str, now: float) -> None:
        """#5506: stamp ``reminded_at``, ``escalated_at`` or ``checked_at``."""


class RepairSignals(Domain):
    """#6320: private A1 journal, with atomic per-stream receive/cursor CAS.

    Scope is (project, environment, source), never an implicit environment.
    Readers project repair-signal/1 fields, ignoring additive storage fields.
    No remote API is enabled by this interface. Summary exposes counts only.
    """

    @abc.abstractmethod
    def state(self, project, environment, source):
        """Return {cursor, position}; absent stream = {None, 0}."""

    @abc.abstractmethod
    def receive(self, project, environment, source, entries, *,
                expected_cursor, next_cursor):
        """Commit <=1000 validated pending receipts and cursor together.

        False on stale cursor, no receipt writes. Duplicate delivery retains
        the first envelope and settled outcome; occurrence is max(source
        count). Invalid batch raises ValueError without moving the cursor.
        A crash rolls back both; after commit replay is harmless. Calls on
        an open transaction belong to that outer transaction.
        """

    @abc.abstractmethod
    def page(self, project, environment, source, *, after=0, limit=100):
        """Explicit private read, ordered by transaction-safe stream position.

        Rows: {signal: repair-signal/1, position, outcome_ref}. Resume with
        the last position, not offsets; a duplicate never gets a new slot.
        """

    @abc.abstractmethod
    def settle(self, signal_id, outcome, *, reference='', expected='pending'):
        """CAS a triage outcome, True iff changed. No lot/decision created.

        lot/basket/decision require a matching typed positive numeric ref
        (e.g. lot:6320); other outcomes have no ref. No free text accepted.
        """

    @abc.abstractmethod
    def refuse(self, project, environment, source, rejection_key, reason):
        """Idempotent bounded refusal, NEVER advances cursor.

        Key: SHA256 of source identity metadata, never of raw text. Reason:
        invalid_envelope | unsupported_schema | source_error. No payload.
        """

    @abc.abstractmethod
    def summary(self, *, project=None, environment=None, since=None, until=None):
        """Aggregate counts only, UTC epoch [since,until), for the U1 report."""

    # -- A11 retry journal (#6475) ------------------------------------------
    @abc.abstractmethod
    def retry_request(self, idempotency_key, *, project, environment, origin,
                      intent, cause, episode, requested_at=None):
        """Record one retry intent and atomically consume a durable attempt.

        Replaying the same 64-hex key returns the existing attempt without a
        second increment.  ``requested_at`` is not the effect: only
        ``retry_engage``/``retry_settle`` record what happened.
        """

    @abc.abstractmethod
    def retry_engage(self, idempotency_key, *, engaged_at=None):
        """Mark the effect as started; False when already engaged/terminal."""

    @abc.abstractmethod
    def retry_begin(self, idempotency_key, *, project, environment, origin,
                    intent, cause, episode, engaged_at=None):
        """Request then engage, replay-safe (a crash leaves ``requested``)."""

    @abc.abstractmethod
    def retry_settle(self, idempotency_key, outcome, *, settled_at=None):
        """Record completed/failed/unknown once.

        ``completed`` resets the counter of the current series only: a late
        completion of an older attempt never erases a newer one.
        """

    @abc.abstractmethod
    def retry_avoid(self, idempotency_key, *, project, environment, origin,
                    intent, cause, episode, avoided_at=None):
        """Record an idempotence-avoided retry; consumes no attempt."""

    @abc.abstractmethod
    def retry_get(self, idempotency_key):
        """The strict ``repair-retry/1`` record, or None."""

    @abc.abstractmethod
    def retry_attempts(self, project, environment, episode, cause):
        """The durable consecutive-attempt counter for one cause/episode."""

    @abc.abstractmethod
    def retry_summary(self, *, project=None, environment=None, since=None,
                      until=None):
        """Aggregated A11 counters only (no key, episode or free text)."""


class FingerprintWatch(Domain):
    """#3885: the resume cursor of the failure-fingerprint pass, per source.

    A project may declare several sources (production, staging, …); each
    source is identified by its URL and keeps its own cursor.  The source is
    read with a read-only token; the cursor is opaque and only advances after
    a complete, strictly validated page. A failed read keeps the previous
    cursor so the next pass replays the same window.
    """

    @abc.abstractmethod
    def state(self, project: str, environment: str = "production") -> dict | None:
        """`{cursor, environment, url, last_read_ts, last_error, updated_ts}`
        (`updated_ts`: the last attempt, read or failure), or None before the
        first read of that source.  A production source with no row in the new
        table falls back to the historical `fingerprint_watch_state` row, so an
        N-1 process's cursor is never lost during a deployment (#5946)."""

    @abc.abstractmethod
    def failing(self) -> list[dict]:
        """#5695/#5968: the sources whose last attempt failed
        (`project, environment, url, last_error, last_read_ts, updated_ts`);
        the historical production row is included while the new pass has not
        written that source yet."""

    @abc.abstractmethod
    def advance(self, project: str, url: str, cursor: str | None, *,
                environment: str = "production",
                now: float | None = None) -> None:
        """Record a complete read: move that source's cursor, clear its error."""

    @abc.abstractmethod
    def fail(self, project: str, url: str, error: str, *,
             environment: str = "production",
             now: float | None = None) -> None:
        """Record an explicit refusal/read failure; never move the cursor."""


class NotifyLiveness(Domain):
    """#3007 : preuve partagée que le notificateur joint un humain.

    Le seul notificateur à canaux peut tomber avec son poste ; les autres
    hôtes lisent ces battements dans la base au lieu de conclure de leur
    propre configuration. `human = '*'` dit que `notify.default` couvre tout
    humain. Un battement est un fait d'hôte, jamais un secret : hôte,
    `human:<id>` et instant.
    """

    @abc.abstractmethod
    def beat(self, host: str, humans: Sequence[str], *,
             now: float | None = None) -> int:
        """Écrit (ou rafraîchit) un battement par humain couvert ; rend le
        nombre de lignes. Une liste vide n'écrit rien."""

    @abc.abstractmethod
    def latest(self) -> list[dict]:
        """Tous les battements connus — les périmés compris : l'appelant juge
        la fraîcheur (`host`, `human`, `seen_ts`)."""

    @abc.abstractmethod
    def claim_brief(self, recipient: str, human: str, *, since: float,
                    now: float | None = None) -> dict:
        """Réclame atomiquement le brief de `(recipient, human)` si son dernier
        envoi est plus ancien que `since` (epoch) ; rend
        `{"claimed": bool, "previous_ts": float | None}`. `previous_ts` est
        l'envoi précédent quand la réclamation est prise (None au premier), ce
        qui permet d'écrire la relance. La transaction est terminée au retour :
        l'appelant envoie ensuite le courrier, et `release_brief` le rend en
        cas d'échec."""

    @abc.abstractmethod
    def release_brief(self, recipient: str, human: str) -> None:
        """Rend une réclamation dont le courrier n'a pas pu être déposé."""

    # -- #3576 : état de livraison partagé de la passe alerts ----------------
    @abc.abstractmethod
    def acquire_state(self, scope: str, owner: str, ttl_seconds: float) -> int | None:
        """Prend le bail d'exécution de l'état `scope` ; rend son epoch.

        La ligne d'état est créée au premier appel (`body` vide, à amorcer).
        Un bail non expiré d'un AUTRE owner refuse la prise (`None`) ; le même
        owner le reprend à une epoch neuve. `expires_at` est lu avec l'heure
        réelle de la base, jamais avec l'horloge de l'hôte.
        """

    @abc.abstractmethod
    def read_state(self, scope: str) -> dict | None:
        """Le document de livraison partagé, ou None tant qu'il n'est pas
        amorcé (ligne absente, `body` vide ou schéma inconnu).

        Lecture sans verrou : un écrivain doit avoir pris le bail, l'appelant
        ne livre que sous ce bail.
        """

    @abc.abstractmethod
    def save_state(self, scope: str, body: dict, *, owner: str, epoch: int) -> bool:
        """Écrit le document sous le bail `(owner, epoch)`, s'il est encore
        vivant ; False si le bail a été perdu ou a expiré (rien n'est écrit :
        un détenteur périmé ne remplace jamais l'état du nouveau)."""

    @abc.abstractmethod
    def renew_state(self, scope: str, owner: str, epoch: int,
                    ttl_seconds: float) -> bool:
        """Renouvelle le bail vivant `(owner, epoch)` sans changer son epoch.

        #3913 : une passe d'alertes dure plus que la TTL courte du bail ; le
        renouvellement la maintient sans rouvrir la course à l'écriture.
        False si le bail n'est plus celui-là ou s'il est déjà expiré (un bail
        expiré ne ressuscite jamais).
        """

    @abc.abstractmethod
    def state_lease(self, scope: str) -> dict | None:
        """Le bail courant de l'état : `owner`, `epoch`, `expires_ts` et
        `now_ts` (heure de la base). None si la ligne ou l'owner manque.

        Sert à reprendre le bail d'un processus mort du MÊME hôte (#3913),
        jamais à décider d'un autre hôte : son PID n'est pas visible ici.
        """

    @abc.abstractmethod
    def release_state(self, scope: str, owner: str, epoch: int) -> bool:
        """Rend le bail d'exécution de l'état, à son epoch."""


class Storage(abc.ABC):
    """Les domaines du stockage, liés à une connexion ou une transaction."""

    catalog: Catalog
    veille: Veille

    #: nom du pilote de stockage (`postgres`)
    driver: str
    #: la connexion (ou la transaction) sous-jacente
    db: Any

    agents: Agents
    leases: Leases
    pending_spend: PendingSpend
    turn_costs: TurnCosts
    accounts: Accounts
    account_windows: AccountWindows
    provider_credits: ProviderCredits
    credentials: Credentials
    budgets: Budgets
    api_requests: ApiRequests
    alert_acknowledgements: AlertAcknowledgements
    watches: Watches
    events: Events
    mailbox: Mailbox
    github_watch: GithubWatch
    fingerprints: FingerprintWatch
    repair_signals: RepairSignals
    notify_liveness: NotifyLiveness
    wakeups: Wakeups
    keys: Keys
    approvals: Approvals
    nonces: Nonces
    work: WorkItems
    external_executors: ExternalExecutors
    work_dependencies: WorkDependencies
    work_footprints: WorkFootprints
    provenance: Provenance
    attach_grants: AttachGrants
    human_effort: HumanEffort
    migration_reservations: MigrationReservations
    lot_sessions: LotSessions
    packages: WorkPackages
    actions: Actions
    action_source: ActionSource
    canon: Canon
    ephemerals: Ephemerals
    authenticators: Authenticators
    threads: Threads
    grants: Grants
    placements: Placements
    progress: Progress
    projects: Projects
    decisions: Decisions
    roadmap: Roadmap
    operations: Operations
    hosts: HostResources
    host_lifecycle: HostLifecycle
    tenancy: Tenancy
    pod_hosts: PodHosts
    pod_provisioning: PodProvisioning
    pod_supervisor: PodSupervisor
    turn_resources: TurnResources
    turn_observation: TurnObservation
    visibility: Visibility
    housekeeping: Housekeeping
    session_bindings: SessionBindings
    ci: CiResults
    conversations: Conversations
    conversation_moves: ConversationMoves
    handoffs: Handoffs
    prevalidation: PrevalidationReports

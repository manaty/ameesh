# SPDX-License-Identifier: AGPL-3.0-only
"""Pilote Postgres : comptes multiples par fournisseur (L30, migration 0028).

Seuls des NOMS de comptes passent ici : les profils (dossiers de
configuration, clés d'API) sont des secrets d'hôte, lus dans la configuration
de l'hôte par `ameesh.accounts`.

`switch` est UNE transaction : verrou de la ligne `account_active`,
comparaison avec le compte vu par l'appelant, changement, puis écriture du
journal. Deux workers qui voient le même compte au seuil n'écrivent qu'une
bascule ; le second relit le compte en place.
"""
from __future__ import annotations

from .. import interface

_ACTIVE = ("select account, forced,"
           " extract(epoch from forced_until)::float8 as forced_until,"
           " extract(epoch from updated_at)::float8 as updated_ts"
           " from account_active where host = %s and harness = %s")


def _verrou_placement(tx, host, harness) -> None:
    """#1883 (R3 auditeur, B1) : LE verrou de placement d'un couple (hôte,
    harnais).

    Toute publication de retenue (`switch_guarded`, `hold`) et toute lecture
    d'état de placement (`placement_state`) le prennent en tête de
    transaction : les deux jeux (retenues, identités) sont alors cohérents
    entre eux, et une publication concurrente est soit antérieure à la lecture
    — visible —, soit postérieure — elle attend la fin de la lecture.
    L'advisory couvre le cas d'une ligne `account_active` absente (premier
    placement), là où un `FOR UPDATE` ne verrouille rien. La clé porte le
    schéma courant, comme `canon_sync` : une base de test porte plusieurs
    schémas, deux schémas ne doivent pas s'attendre."""
    tx.query("select pg_advisory_xact_lock(hashtextextended("
             "current_schema() || ':ameesh-placement:' || %s, 0))",
             ("%s/%s" % (host, harness),))


class Accounts(interface.Accounts):
    def register_exception(self, decision_id, agent, harness, account):
        # #7234: the INSERT alone cannot say whether it indexed anything; a
        # replay on a consumed token stays a no-op, so the caller must be able
        # to tell "armed" from "already registered" / "already consumed".
        # A direct INSERT ... RETURNING keeps the data-modifying statement at
        # the top level, which the psql driver's JSON wrapper requires.
        rows = self.db.query(
            "insert into account_turn_exceptions(decision_id, agent, harness, account)"
            " values (%s, %s, %s, %s) on conflict (decision_id) do nothing"
            " returning 'registered' as status,"
            " pg_notify('ameesh_budget',"
            " json_build_object('scope', 'agent:' || agent)::text) as notified",
            (int(decision_id), agent, harness, account))
        if rows:
            return rows[0]["status"]
        rows = self.db.query(
            "select case when consumed_at is not null then 'already-consumed'"
            " else 'already-registered' end as status"
            " from account_turn_exceptions where decision_id = %s",
            (int(decision_id),))
        return rows[0]["status"] if rows else "already-registered"

    def pending_exceptions(self, agent, harness):
        return self.db.query(
            "select decision_id from account_turn_exceptions"
            " where agent = %s and harness = %s and consumed_at is null"
            " order by decision_id", (agent, harness))

    def lock_exception(self, decision_id):
        return bool(self.db.query(
            "select decision_id from account_turn_exceptions"
            " where decision_id = %s and consumed_at is null for update",
            (int(decision_id),)))

    def consume_exception(self, decision_id, host):
        self.db.execute(
            "update account_turn_exceptions set consumed_at = clock_timestamp(),"
            " consumed_host = %s where decision_id = %s and consumed_at is null",
            (host, int(decision_id)))

    def active(self, host, harness) -> dict | None:
        rows = self.db.query(_ACTIVE, (host, harness))
        return rows[0] if rows else None

    def init_active(self, host, harness, account) -> dict:
        self.db.execute(
            "insert into account_active (host, harness, account) values (%s, %s, %s)"
            " on conflict (host, harness) do nothing", (host, harness, account))
        return self.active(host, harness) or {"account": account, "forced": False}

    def switch(self, host, harness, *, expected, to, kind, reason, agent,
               forced=False, forced_until=None) -> bool:
        with self.db.transaction() as tx:
            rows = tx.query(
                "select account, forced,"
                " extract(epoch from forced_until)::float8 as forced_until"
                " from account_active"
                " where host = %s and harness = %s for update", (host, harness))
            if rows:
                ligne = rows[0]
                if expected is not None and ligne["account"] != expected:
                    return False
                if not forced and kind != "config" and ligne["forced"]:
                    return False  # un forçage manuel n'est jamais défait par l'automate
                if ligne["account"] == to and not forced and not ligne["forced"]:
                    return False
                # #3755 : un forçage se repose (nouvelle échéance, journalisée) ;
                # toute bascule non forcée efface l'échéance.
                tx.execute(
                    "update account_active set account = %s, forced = %s,"
                    " forced_until = case when %s then to_timestamp(%s) else null end,"
                    " updated_at = now()"
                    " where host = %s and harness = %s",
                    (to, bool(forced), bool(forced), forced_until if forced else None,
                     host, harness))
                depart = ligne["account"]
            else:
                if expected is not None:
                    return False
                tx.execute(
                    "insert into account_active (host, harness, account, forced,"
                    " forced_until) values (%s, %s, %s, %s,"
                    " case when %s then to_timestamp(%s) else null end)",
                    (host, harness, to, bool(forced), bool(forced),
                     forced_until if forced else None))
                depart = None
            tx.execute(
                "insert into account_switches (host, harness, from_account, to_account,"
                " kind, reason, agent) values (%s, %s, %s, %s, %s, %s, %s)",
                (host, harness, depart, to, kind, reason, agent))
        return True

    def force_switch(self, host, harness, *, initial, to, reason, agent,
                     forced_until, now, allow=False) -> dict:
        """#3755 : bascule forcée, retenue relue sous le verrou de placement."""
        with self.db.transaction() as tx:
            _verrou_placement(tx, host, harness)
            rows = tx.query(
                "select account, forced,"
                " extract(epoch from forced_until)::float8 as forced_until"
                " from account_active"
                " where host = %s and harness = %s for update", (host, harness))
            holds = tx.query(
                "select until_ts, reason from account_holds"
                " where host = %s and harness = %s and account = %s",
                (host, harness, to))
            hold = holds[0] if holds else None
            held = None
            if hold is not None and hold.get("until_ts") is not None \
                    and float(hold["until_ts"]) > now:
                held = hold.get("reason") or "overage hold"
                if not allow:
                    # rien n'est écrit : ni bascule, ni levée de la retenue
                    return {"changed": False, "held": held}
            if rows:
                depart = rows[0]["account"]
                tx.execute(
                    "update account_active set account = %s, forced = true,"
                    " forced_until = to_timestamp(%s), updated_at = now()"
                    " where host = %s and harness = %s",
                    (to, forced_until, host, harness))
            else:
                depart = initial
                tx.execute(
                    "insert into account_active (host, harness, account, forced,"
                    " forced_until) values (%s, %s, %s, true, to_timestamp(%s))",
                    (host, harness, to, forced_until))
            tx.execute(
                "insert into account_switches (host, harness, from_account, to_account,"
                " kind, reason, agent) values (%s, %s, %s, %s, 'manuel', %s, %s)",
                (host, harness, depart, to, reason, agent))
            # le geste explicite lève la retenue de la cible ; une retenue
            # échue est nettoyée au passage.
            tx.execute(
                "delete from account_holds where host = %s and harness = %s"
                " and account = %s", (host, harness, to))
        return {"changed": True, "held": None}

    def switch_guarded(self, host, harness, *, expected, to, kind, reason, agent,
                       now, hold_reason=None, hold_until=None) -> bool:
        """#1883 : la bascule ET la retenue du compte quitté, sous le verrou."""
        with self.db.transaction() as tx:
            # #1883 (R3 auditeur, B1) : le verrou de placement, pris par TOUTE
            # publication de retenue et par `placement_state`. L'advisory
            # sérialise même sans ligne `account_active` (premier placement) ;
            # le FOR UPDATE qui suit garde le compare-and-changer.
            _verrou_placement(tx, host, harness)
            rows = tx.query(
                "select account, forced from account_active"
                " where host = %s and harness = %s for update", (host, harness))
            # une retenue VALIDE sur la cible refuse la bascule (lue sous le
            # verrou : une publication concurrente est visible ou l'est après
            # nous, jamais entre les deux)
            garde = tx.query(
                "select 1 from account_holds where host = %s and harness = %s"
                " and account = %s and until_ts is not null and until_ts > %s",
                (host, harness, to, now))
            if garde:
                return False
            if rows:
                ligne = rows[0]
                if expected is not None and ligne["account"] != expected:
                    return False
                if kind != "config" and ligne["forced"]:
                    return False  # un forçage manuel n'est jamais défait par l'automate
                if ligne["account"] == to:
                    return False
                tx.execute(
                    "update account_active set account = %s, forced = false,"
                    " forced_until = null, updated_at = now()"
                    " where host = %s and harness = %s",
                    (to, host, harness))
                depart = ligne["account"]
            else:
                if expected is not None:
                    return False
                tx.execute(
                    "insert into account_active (host, harness, account, forced)"
                    " values (%s, %s, %s, false)", (host, harness, to))
                depart = None
            tx.execute(
                "insert into account_switches (host, harness, from_account, to_account,"
                " kind, reason, agent) values (%s, %s, %s, %s, %s, %s, %s)",
                (host, harness, depart, to, kind, reason, agent))
            if hold_reason is not None and depart is not None:
                tx.execute(
                    "insert into account_holds (host, harness, account, until_ts, reason)"
                    " values (%s, %s, %s, %s, %s)"
                    " on conflict (host, harness, account) do update"
                    " set until_ts = excluded.until_ts, reason = excluded.reason,"
                    " created_at = now()",
                    (host, harness, depart, hold_until, hold_reason))
            # #1883 (R2 auditeur, B2) : les retenues ÉCHUES de la cible sont
            # nettoyées DANS la transaction, sous le même verrou. Un DELETE
            # après le commit effacerait une retenue publiée entre-temps par un
            # autre runner (sa bascule attend le verrou, donc passe après) ;
            # une retenue VALIDE, elle, a déjà refusé la bascule plus haut.
            tx.execute(
                "delete from account_holds where host = %s and harness = %s"
                " and account = %s and (until_ts is null or until_ts <= %s)",
                (host, harness, to, now))
        return True

    def record_agent_switch(self, host, harness, *, from_account, to_account,
                            reason, agent) -> None:
        """#7439 : la bascule propre d'un agent critique (L242b), au journal.

        Écriture NARROW : `account_active` ne bouge pas — le choix partagé
        reste celui des autres agents ; seule la ligne `account_switches`
        (type `agent`) porte le changement et son auteur.
        """
        self.db.execute(
            "insert into account_switches (host, harness, from_account, to_account,"
            " kind, reason, agent) values (%s, %s, %s, %s, 'agent', %s, %s)",
            (host, harness, from_account, to_account, reason, agent))

    def last_agent_switch(self, harness, agent):
        rows = self.db.query(
            "select id, from_account, to_account, extract(epoch from at)::float8 as at_ts"
            " from account_switches where harness = %s and agent = %s"
            " and kind in ('agent', 'bascule', 'retour', 'manuel', 'config')"
            " and from_account is distinct from to_account order by id desc limit 1",
            (harness, agent))
        return rows[0] if rows else None

    def pending_agent_plan(self, harness, agent):
        rows = self.db.query(
            "select p.id, p.from_account, p.to_account, p.reason, p.wave_id, p.wave_epoch"
            " from account_switches p"
            " where p.harness = %s and p.agent = %s and p.kind = 'planned'"
            " and not exists (select 1 from account_switches s where s.harness = p.harness"
            " and s.agent = p.agent and s.id > p.id"
            " and s.kind in ('agent', 'bascule', 'retour', 'manuel', 'config'))"
            " order by p.id desc limit 1", (harness, agent))
        return rows[0] if rows else None

    def plan_agent_wave(self, harness, proposals, *, wave):
        with self.db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtextextended("
                     "current_schema() || ':account-wave:' || %s, 0))", (harness,))
            store = Accounts(tx)
            ordered = sorted(proposals, key=lambda p: p['agent'])
            pending_by_agent = {p['agent']: store.pending_agent_plan(harness, p['agent'])
                                for p in ordered}
            if any(int((pending_by_agent[p['agent']] or {}).get('id') or 0)
                   != p.get('expected_plan', 0) for p in ordered):
                return []
            effective = {p['agent']: store.last_agent_switch(harness, p['agent'])
                         for p in ordered}
            if any(int((effective[p['agent']] or {}).get('id') or 0)
                   != p.get('expected_switch', 0)
                   or (effective[p['agent']]
                       and effective[p['agent']]['to_account'] != p['from']) for p in ordered):
                return []  # an effective switch invalidated the planning snapshot
            if all(pending_by_agent[p['agent']]
                   and pending_by_agent[p['agent']]['from_account'] == p['from']
                   and pending_by_agent[p['agent']]['to_account'] == p['to'] for p in ordered):
                return list(pending_by_agent.values())
            result = []
            epoch = None
            for proposal in ordered:
                rows = tx.query(
                    "insert into account_switches (host, harness, agent, from_account,"
                    " to_account, kind, reason, wave_id)"
                    " values (%s, %s, %s, %s, %s, 'planned', %s, %s)"
                    " returning id, from_account, to_account, reason, wave_id",
                    (proposal['host'], harness, proposal['agent'], proposal['from'],
                     proposal['to'], 'wave ' + wave + ': ' + proposal['reason'], wave))
                epoch = epoch or rows[0]['id']
                tx.execute('update account_switches set wave_epoch = %s where id = %s',
                           (epoch, rows[0]['id']))
                rows[0]['wave_epoch'] = epoch
                result.extend(rows)
            return result

    def apply_agent_plan(self, host, harness, *, agent, from_account, to_account,
                         reason, epoch):
        with self.db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtextextended("
                     "current_schema() || ':account-wave:' || %s, 0))", (harness,))
            if epoch:
                pending = Accounts(tx).pending_agent_plan(harness, agent)
                if (not pending or pending['wave_epoch'] != epoch
                        or pending['from_account'] != from_account
                        or pending['to_account'] != to_account):
                    return False
                tx.execute(
                    "insert into account_switches (host, harness, agent, from_account,"
                    " to_account, kind, reason, wave_id, wave_epoch)"
                    " values (%s, %s, %s, %s, %s, 'agent', %s, %s, %s)",
                    (host, harness, agent, from_account, to_account, reason,
                     pending['wave_id'], epoch))
            else:
                Accounts(tx).record_agent_switch(host, harness, agent=agent,
                                                 from_account=from_account,
                                                 to_account=to_account, reason=reason)
            return True

    def record_hysteresis(self, host, harness, *, agent, account, target, switch_id, reason):
        with self.db.transaction() as tx:
            tx.query("select pg_advisory_xact_lock(hashtextextended("
                     "current_schema() || ':account-dwell:' || %s, 0))",
                     (harness + '/' + agent,))
            tx.execute(
                "insert into account_switches (host, harness, agent, from_account,"
                " to_account, kind, reason) select %s, %s, %s, %s, %s, 'hysteresis', %s"
                " where not exists (select 1 from account_switches where harness = %s"
                " and agent = %s and kind = 'hysteresis' and id > %s"
                " and from_account = %s and to_account = %s)",
                (host, harness, agent, account, target, reason, harness, agent,
                 int(switch_id), account, target))

    def set_auto(self, host, harness, *, reason, expected=None,
                 expected_until=None) -> bool:
        with self.db.transaction() as tx:
            rows = tx.query(
                "select account, forced,"
                " extract(epoch from forced_until)::float8 as forced_until"
                " from account_active"
                " where host = %s and harness = %s for update", (host, harness))
            if not rows or not rows[0]["forced"]:
                return False
            if expected is not None and rows[0]["account"] != expected:
                return False  # #295: a concurrent human force is kept
            if expected_until is not None:
                # #3755 : une levée pour échéance ne doit pas effacer le
                # renouvellement du MÊME compte lu entre-temps — l'échéance
                # est comparée sous le verrou de la ligne.
                stored = rows[0].get("forced_until")
                if stored is None or abs(float(stored) - float(expected_until)) > 1e-3:
                    return False
            tx.execute(
                "update account_active set forced = false, forced_until = null,"
                " updated_at = now()"
                " where host = %s and harness = %s", (host, harness))
            tx.execute(
                "insert into account_switches (host, harness, from_account, to_account,"
                " kind, reason) values (%s, %s, %s, %s, 'auto', %s)",
                (host, harness, rows[0]["account"], rows[0]["account"], reason))
        return True

    def holds(self, host, harness) -> dict:
        rows = self.db.query(
            "select account, until_ts, reason from account_holds"
            " where host = %s and harness = %s", (host, harness))
        return {r["account"]: {"until_ts": r["until_ts"], "reason": r["reason"]} for r in rows}

    def hold(self, host, harness, account, until_ts, reason) -> None:
        """#1883 : toute publication de retenue prend le verrou de placement,
        pour qu'aucune lecture d'état (`placement_state`) ne puisse manquer une
        retenue publiée pendant qu'elle lit."""
        with self.db.transaction() as tx:
            _verrou_placement(tx, host, harness)
            tx.execute(
                "insert into account_holds (host, harness, account, until_ts, reason)"
                " values (%s, %s, %s, %s, %s)"
                " on conflict (host, harness, account) do update"
                " set until_ts = excluded.until_ts, reason = excluded.reason,"
                " created_at = now()",
                (host, harness, account, until_ts, reason))

    def release(self, host, harness, account) -> None:
        self.db.execute(
            "delete from account_holds where host = %s and harness = %s and account = %s",
            (host, harness, account))

    def identities(self, host, harness, since) -> dict:
        rows = self.db.query(
            "select account, identity, extract(epoch from last_seen)::float8 as last_ts"
            " from account_identities where host = %s and harness = %s"
            " and extract(epoch from last_seen) >= %s", (host, harness, since))
        vues: dict = {}
        for r in rows:
            vues.setdefault(r["account"], []).append(
                {"identity": r["identity"], "last_ts": r["last_ts"]})
        return vues

    def declared(self) -> list:
        return self.db.query(
            "select host, harness, account,"
            " extract(epoch from max(last_seen))::float8 as last_ts"
            " from account_identities group by host, harness, account"
            " order by host, harness, account")

    def publish_identity(self, host, harness, account, identity) -> None:
        self.db.execute(
            "insert into account_identities (host, harness, account, identity)"
            " values (%s, %s, %s, %s)"
            " on conflict (host, harness, account, identity) do update"
            " set last_seen = now()", (host, harness, account, identity))

    def publish_provider_identity(self, host, harness, account, identity) -> None:
        self.db.execute(
            "insert into account_provider_identities (host, harness, account, identity)"
            " values (%s, %s, %s, %s)"
            " on conflict (host, harness, account) do update set identity = excluded.identity, last_seen = now()",
            (host, harness, account, identity))

    def provider_identities(self, since) -> list:
        return self.db.query(
            "select host, harness, account, identity from account_provider_identities"
            " where identity is not null and last_seen >= to_timestamp(%s)", (since,))

    def placement_state(self, host, harness, since) -> dict:
        """#1883 (R3 auditeur, B1) : retenues et identités, en UNE transaction
        sous le verrou de placement.

        Les deux SELECT voient le même état vis-à-vis des publications de
        retenue : `switch_guarded` et `hold` prennent le même verrou, donc une
        retenue publiée pendant cette lecture est antérieure (visible) ou
        postérieure (elle attend le commit)."""
        with self.db.transaction() as tx:
            _verrou_placement(tx, host, harness)
            retenues = {
                r["account"]: {"until_ts": r["until_ts"], "reason": r["reason"]}
                for r in tx.query(
                    "select account, until_ts, reason from account_holds"
                    " where host = %s and harness = %s", (host, harness))}
            vues: dict = {}
            for r in tx.query(
                    "select account, identity,"
                    " extract(epoch from last_seen)::float8 as last_ts"
                    " from account_identities where host = %s and harness = %s"
                    " and extract(epoch from last_seen) >= %s",
                    (host, harness, since)):
                vues.setdefault(r["account"], []).append(
                    {"identity": r["identity"], "last_ts": r["last_ts"]})
        return {"holds": retenues, "identities": vues}

    def switches(self, host, harness, limit) -> list:
        clauses = ["host = %s"]
        params: list = [host]
        if harness:
            clauses.append("harness = %s")
            params.append(harness)
        params.append(int(limit))
        return self.db.query(
            "select id, harness, from_account, to_account, kind, reason, agent, wave_id, wave_epoch,"
            " extract(epoch from at)::float8 as at_ts from account_switches where "
            + " and ".join(clauses) + " order by at desc, id desc limit %s", tuple(params))

    # -- #6961 : pause partagée par compte --------------------------------

    def account_pauses(self, harness) -> dict:
        rows = self.db.query(
            "select account, until_ts, observed_at, reason, source"
            " from account_pauses where harness = %s", (harness,))
        return {r["account"]: {"until_ts": r["until_ts"],
                               "observed_at": r["observed_at"],
                               "reason": r["reason"], "source": r["source"]}
                for r in rows}

    def publish_account_pause(self, harness, account, until_ts, observed_at,
                              reason, source="") -> None:
        """#6961 : la publication la plus RÉCENTE gagne.

        `observed_at` est comparé dans la même instruction que l'écriture :
        une lecture ancienne qui arrive après une plus fraîche (deux hôtes,
        deux threads) ne raccourcit ni ne déplace la pause. Une pause de la
        même fenêtre garde son échéance ; l'échéance ne peut qu'être portée
        par un relevé plus récent (fenêtre suivante)."""
        self.db.execute(
            "insert into account_pauses"
            " (harness, account, until_ts, observed_at, reason, source)"
            " values (%s, %s, %s, %s, %s, %s)"
            " on conflict (harness, account) do update"
            " set until_ts = excluded.until_ts,"
            " observed_at = excluded.observed_at,"
            " reason = excluded.reason, source = excluded.source,"
            " updated_at = now()"
            " where excluded.observed_at >= account_pauses.observed_at",
            (harness, account, float(until_ts), float(observed_at),
             reason or "", source or ""))

    def release_account_pause(self, harness, account, observed_at) -> bool:
        """#6961 (B codex) : compare et supprime dans la même instruction.

        `observed_at` est l'observation de la pause que la décision a lue.
        Une publication concurrente plus récente (observed_at supérieur) est
        conservée : sans cette garde, deux agents pouvaient lire une pause
        ancienne, l'un publiait un plafond dur plus récent, l'autre le
        supprimait sans condition et la relecture finale, vide, plaçait le
        compte au plafond. Rend True si la ligne a été supprimée."""
        rows = self.db.query(
            "delete from account_pauses where harness = %s and account = %s"
            " and observed_at <= %s returning observed_at",
            (harness, account, float(observed_at)))
        return bool(rows)

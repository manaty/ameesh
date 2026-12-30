# SPDX-License-Identifier: AGPL-3.0-only
"""Explicit #1467 ports, without an enabled executor configuration.

Admissions is a mandatory trusted provider: complete current queue facts,
dependencies, historical review proofs and quarantine under the target lease.
There is no fallback to a current registry, last verdict or journal note.
"""
from __future__ import annotations

import time

from . import land, merge_queue, radar, train, train_ci, train_diagnosis, work_lifecycle
from .train import (DispatchNotSent, MemberDeferred, SCHEMA, TrainError,
                    TrainObjectMissing, digest, evidence, identity, consistent)


class Runtime:
    def __init__(self, *, ledger, repository, ci, fires, admissions, target,
                 policy, notify, inventory=None, enrollment=None, migrations=None,
                 settlement=None, prevalidation=None):
        target = merge_queue._remote_branch(target)
        if ledger.key != land.lock_key(repository.project, target) or fires.ledger is not ledger:
            raise TrainError("runtime adapters must share the exact target reservation")
        if admissions is None:
            raise TrainError("trusted historical admission provider required")
        if ci.slug != radar.github_slug(repository.project):
            raise TrainError("CI contract must name the runtime repository")
        if (inventory is None) != (enrollment is None):
            raise TrainError("candidate inventory and enrollment must be supplied together")
        if enrollment is not None and (enrollment.admissions is not admissions
                or enrollment.preparation.repository is not repository
                or inventory.project is not repository.project):
            raise TrainError("candidate intake must share the runtime's exact qualification ports")
        self.ledger, self.repository, self.ci_adapter = ledger, repository, ci
        self.fires, self.admissions = fires, admissions
        self.target_branch, self.policy, self.notify = target, policy, notify
        self.inventory, self.enrollment = inventory, enrollment
        self.migrations = migrations
        #: #11542 : livraison des membres sur la tête promue (port optionnel,
        #: même contrat secondaire que `migrations` : jamais révocatoire).
        self.settlement = settlement
        self.settles_members = settlement is not None
        #: #2644 : la prévalidation de la composition, appelée avant toute
        #: publication ; None = pas d'accroche (banc, mode sans train).
        if prevalidation is not None and not callable(prevalidation):
            raise TrainError("explicit train prevalidation port required")
        self.prevalidation = prevalidation
        self.enrollment_result = None

    def enroll(self, epoch):
        """Intake only before a new manifest, under its target reservation."""
        if self.enrollment is None:
            return
        self._held(epoch)
        candidates = self.inventory.read()["candidates"]
        self.enrollment_result = self.enrollment.enroll_many(candidates, self.target(),
            actor=self.ledger.owner, lease=(self.ledger.key, self.ledger.owner, epoch))
        self._held(epoch)
        deferred = self.enrollment_result["deferred"]
        # #3139: a refusal is a fact about a lot, not a generic notice. Persist
        # it in the train document and journal it lot by lot, or the pilot sees
        # only "candidate enrollment deferred" and cannot tell why a ready lot
        # never entered the packet.
        self._record_enrollment(deferred, epoch)
        for row in deferred:
            self.notify(
                "candidate enrollment deferred: lot #%s (gel %s) — %s"
                % (row.get("work_item_id"), (row.get("frozen_sha") or "?")[:12],
                   row.get("reason") or "no reason"), row)

    def _record_enrollment(self, deferred, epoch):
        """Persist this pass's refusals in the exact target train document.

        A train with no document yet still needs the record: an empty
        enrollment is precisely why a cutoff had nothing to compose. The
        container is a terminal ("empty") state, so the next pass reads it,
        enrolls again and replaces the record; a composed packet keeps the
        current record with its plan. An empty list clears stale refusals.
        """
        state = self.load()
        if state is None and not deferred:
            return
        checked = time.time()
        rows = [dict(lot=row.get("work_item_id"),
                     branch=row.get("branch") or "",
                     frozen_sha=row.get("frozen_sha") or "",
                     frozen_id=row.get("frozen_id"),
                     candidate_sha=row.get("candidate_sha") or "",
                     candidate_origin=row.get("candidate_origin") or "",
                     reason=row.get("reason") or "",
                     checked_ts=checked) for row in deferred]
        expected = 0
        if state is None:
            state = dict(schema=SCHEMA, source=self.repository.source,
                         target=self.target_branch, phase="empty")
        else:
            expected = int(state.get("revision", 0))
        # #10333 : les reports de la composition courante restent nommés
        # jusqu'à la suivante ; un refus d'inscription du même lot prime.
        lots = {row["lot"] for row in rows}
        rows += [row for row in state.get("enrollment_deferred") or ()
                 if row.get("stage") and row.get("lot") not in lots]
        state = dict(state, enrollment_deferred=rows,
                     enrollment_checked_ts=checked)
        try:
            self.save(state, expected, epoch)
        except TrainError as exc:
            # The refusal itself is still true and already qualified; losing
            # the record must not hide it from the journal.
            self.notify("candidate enrollment record not persisted: %s" % exc, state)

    def acquire(self, epoch):
        return self.ledger.acquire(epoch)

    def release(self, epoch):
        self.ledger.release(epoch)

    def load(self):
        return self.ledger.load()

    def save(self, state, expected, epoch):
        return self.ledger.save(state, expected, epoch)

    def abandon(self, state, expected, epoch):
        return self.ledger.abandon(state, expected, epoch)

    def target(self):
        return self.repository.target(self.target_branch)

    def entries(self):
        rows = [row for row in self.admissions.entries()
                if row["source"] == self.repository.source
                and merge_queue._remote_branch(row["target"]) == self.target_branch]
        if any(land.lock_key(self.repository.project, row["target"]) != self.ledger.key
               for row in rows):
            raise TrainError("queue target alias does not share the canonical train reservation")
        return rows

    def dependencies(self, rows):
        """Declared prerequisites, plus #10854: a lot whose freeze embeds
        another member's freeze is composed after it."""
        edges = list(self.admissions.dependencies(rows))
        embedded = getattr(self.repository, "embedded", None)
        pairs = embedded(self.target_branch, rows) if callable(embedded) else ()
        if isinstance(pairs, list):
            edges += [dict(work_item_id=lot, blocker_id=blocker, blocking=True)
                      for lot, blocker in pairs]
        return edges

    def cede(self, holder):
        """#10854: a later member that depends on the lot it blocks cedes the
        number at the next composition of this passage."""
        self.__dict__.setdefault("_ceded", set()).add(int(holder))

    def wave(self):
        """#10854: lots of this train renumbered at their own composition."""
        reader = getattr(self.admissions, "wave", None)
        rows = reader() if callable(reader) else ()
        if not isinstance(rows, list):
            return frozenset()
        return frozenset(int(row["work_item_id"]) for row in rows
                         if row["source"] == self.repository.source
                         and merge_queue._remote_branch(row["target"]) == self.target_branch)

    def plan_faults(self, plan):
        """#8096 : fautifs explicitement nommés pour ce plan paused (journal)."""
        return self.admissions.plan_faults(plan)

    def plan_fault_declaration(self, plan):
        """#11541 : dernière déclaration complète, liste vide et motif compris."""
        return self.admissions.plan_fault_declaration(plan)

    def admitted(self, rows, slot):
        """#2965: rows admissible at the cutoff, dated by their admission.

        The proofs of this pass's enrollment are the fast path; a packet row
        replayed from storage reads the same gate instant. A manual admission
        is never re-dated by its freeze/verdicts and stays late when queued
        after the cutoff.
        """
        return self.admissions.admitted(rows, slot, self.target(),
                                        proofs=self.enrollment_result)

    def qualify(self, rows, base, mode):
        if mode != self.policy.ci_mode:
            raise TrainError("runtime and engine CI policy differ")
        # A new runner clone may know only the target. Fetch the exact lot
        # branches before the historical reader traverses their commits.
        self.repository.check_members(self.target_branch, rows)
        proof = self.admissions.qualify(rows, base, mode)
        if not isinstance(proof, dict) or not proof:
            raise TrainError("missing structured historical admission evidence")
        return proof

    def precheck(self, rows, base):
        """#10879 : reporter un membre bloqué par une réservation de migration
        avant le balayage d'auteurs de ``qualify``.

        Le chemin normal (``reserve``) reste seul juge des écritures et des
        créneaux nommés : toute lecture impossible ou non prise en charge rend
        la main à ``qualify``/``compose``. Les motifs levés sont identiques à
        ceux du compose pour l'alerte groupée #10728. Seul le premier membre
        du plan qui ajoute des migrations est prédit : les numéros des suivants
        supposeraient sa composition, qui peut être refusée plus tard.
        """
        precheck = getattr(self.migrations, "precheck", None)
        if not callable(precheck) or not rows:
            return
        from . import train_migrations
        try:
            layout = train_migrations.layout(self.repository.project)
        except Exception:
            return
        if layout is None:
            return
        path = getattr(getattr(self.repository, "clone", None), "path", "")
        if not path:
            return
        try:
            if any(not train_migrations.commit_present(path, row.get("frozen_sha") or "")
                   for row in rows):
                self.repository.check_members(self.target_branch, rows)
        except Exception:
            return
        try:
            base = base or self.target()
            # #11412 : timestamp mode reserves nothing, so nothing to predict
            if train_migrations.with_numbering(layout, path, base).stamped:
                return
            top = train_migrations.maximum(path, base, layout)
            lots = [int(row["work_item_id"]) for row in rows]
            wave = self.wave()
            ceded = frozenset(self.__dict__.get("_ceded", ()))
        except Exception:
            return
        for index, row in enumerate(rows):
            try:
                added = train_migrations.precheck_additions(
                    path, base, row.get("frozen_sha") or "", layout)
            except Exception:
                return
            if added is None:
                return
            if not added:
                continue
            first = top + 1
            if first + len(added) - 1 > train_migrations.MAX_NUMBER:
                return
            try:
                self.migrations.scope(before=lots[:index], after=lots[index + 1:],
                                      wave=wave, ceded=ceded)
            except Exception:
                return
            try:
                for offset, (old, _name) in enumerate(added):
                    if precheck(row, old, first + offset, layout) is False:
                        return
            except MemberDeferred:
                raise
            except Exception:
                return
            # #10879 (revue) : seul le premier membre porteur de migration est
            # prédit. Les suivants dépendraient de sa composition (conflit,
            # refus de qualify, preflight) : les prédire décalerait leur
            # numéro et pourrait en reporter un à tort. L'Engine retire un
            # membre refusé puis rappelle precheck sur le plan réduit.
            return

    def sync(self, base):
        return self.repository.main_sync(self.target_branch, base)

    def compose(self, base, rows, nonce, sync=None):
        # #10854 : the wave and the cessions, only when the passage has some
        context = {key: value for key, value in (
            ("wave", self.wave()), ("ceded", frozenset(self.__dict__.get("_ceded", ()))))
            if value}
        return self.repository.compose(self.target_branch, base, rows, nonce, sync=sync,
                                       **context)

    def preflight(self, plan):
        """#8305/#10599/#10893: defer the lot whose composed delta breaks CI or privacy.

        The attribution is read from exact Git tree values and the audited
        contract; it never names a member on an inherited base mismatch, a
        mechanical main sync or an unreadable read. The lot keeps its journal
        trace even while the rest of the packet is published. A privacy check
        whose proof stays incomplete (even after its single timeout retry)
        holds the whole composition without naming a lot: it never cascades
        deferrals onto innocent members, and no lot is published without its
        green proof. An unattributable novel finding stops the composition
        without naming a lot.
        """
        self._belongs(plan)
        self._materialize(plan)
        rows = plan.get("members") or ()
        found = train_ci.deferred_source_member(
            self.repository.clone.path, plan, self.ci_adapter.workflows, rows)
        if found is not None:
            self._defer_member(found[0], found[1], plan.get("created_ts"))
        row, reason, status = train_ci.privacy_preflight(
            self.repository.clone.path, plan, self.ci_adapter.workflows, rows)
        if status == "faults":
            self._defer_member(row, reason, plan.get("created_ts"))
        if status == "unattributable":
            raise TrainError("train privacy preflight: %s" % (reason or status))
        if status == "incomplete":
            self.notify("train privacy preflight incomplete, no lot deferred: %s"
                        % (reason or "preuve incomplète"), plan)
            raise TrainError("train privacy preflight incomplete: %s"
                             % (reason or "preuve incomplète"))

    def _defer_member(self, row, reason, attempt=None):
        """Journal the deferral once and raise it for the composing engine."""
        note = getattr(self.admissions, "note_deferred", None)
        if callable(note):
            suffix = " [composition %s]" % attempt if attempt is not None else ""
            problem = note(row, reason + suffix)
            if problem:
                self.notify("deferred lot #%s note not written: %s"
                            % (row.get("work_item_id"), problem), row)
        deferred = MemberDeferred(row, reason)
        # #10333 : déjà journalisé sur le lot ; l'Engine ne le répète pas.
        deferred.noted = callable(note)
        raise deferred

    def note_deferred(self, row, reason):
        """#10143 : la trace d'un report d'avant publication, sur le lot."""
        note = getattr(self.admissions, "note_deferred", None)
        return note(row, reason) if callable(note) else ""

    def validate_transports(self, plan):
        self._belongs(plan)
        return self.repository.validate_transports(plan)

    def _held(self, epoch):
        if epoch is None or self.ledger.acquire(epoch) != epoch:
            raise TrainError("target reservation lost before train effect")

    def _belongs(self, plan):
        if (plan["source"], plan["target"]) != (self.repository.source, self.target_branch):
            raise TrainError("plan belongs to another runtime source or target")

    def _current(self, plan):
        self._belongs(plan)
        if self.target() != plan["base"]:
            raise TrainError("target changed before train effect")
        rows = self.entries()
        current = {row["work_item_id"]: row for row in rows}
        if len(current) != len(rows):
            raise TrainError("ambiguous current train admissions")
        for row in plan["members"]:
            other = current.get(row["work_item_id"])
            if other is None or identity(other) != identity(row):
                raise TrainError("member withdrawn, refrozen or requeued before train effect")
        # #10854 : the composition may have tried a holder before the lots it
        # blocked: the order follows the prerequisites, not the queue rank
        if not consistent(plan["members"], self.dependencies(plan["members"])):
            raise TrainError("prerequisites changed before train effect")
        self.repository.check_members(self.target_branch, plan["members"])
        # JSON persistence changes tuples to arrays; their semantic proof is
        # identical, unlike a changed receipt, verdict or review requirement.
        # The canon commit is provenance: a pin move that leaves the
        # requirement identical (a `packets.cutoffs`-only change) keeps the
        # frozen packet (#8067).
        if digest(evidence(self.qualify(plan["members"], plan["base"], self.policy.ci_mode))) \
                != digest(evidence(plan["proof"])):
            raise TrainError("admission evidence changed before train effect")
        if plan.get("transports"):
            self.validate_transports(plan)

    def publish(self, plan, epoch):
        # #2644 : la prévalidation passe avant la publication, donc avant de
        # tenir le bail et de renouveler la réservation : un run long ne fait
        # pas expirer l'époque. Un rouge lève avant tout effet distant ; une
        # indisponibilité est signalée par le port et la CI reste la preuve.
        if self.prevalidation is not None:
            self.prevalidation(plan["head"], plan["base"])
        self._current(plan)
        self._held(epoch)
        if hasattr(self.ledger, "before_publish"):
            self.ledger.before_publish(plan, epoch)
        state = self.ledger.load()
        if not state or train.digest(state.get("plan")) != train.digest(plan):
            raise TrainError("persisted plan changed before remote publication")
        if state.get("abandon_request") and not state["abandon_request"].get("refused"):
            raise train.AbandonPending("abandon requested before remote publication")
        self.repository.publish(plan, key=self.ledger.key, epoch=epoch,
                                owner=self.ledger.owner, workflows=self.ci_adapter.workflows)

    def cancel_ci(self, plan, *, dispatch_unsent=False):
        """Cancel the exact published plan and wait for its runs to stop."""
        return self.ci_adapter.cancel(plan, dispatch_unsent=dispatch_unsent)

    def published(self, plan):
        """#6978 : la tête que nomme la référence distante du plan ("" : absente)."""
        return self.repository.published(plan)

    def remote_head(self, plan):
        """#11051 : la même référence distante, lue sans matérialiser la tête."""
        self._belongs(plan)
        return self.repository.remote_head(plan)

    def delivered(self, plan):
        """#7885 : chaque membre a-t-il déjà une livraison terminale hors train ?

        `delivered`, `merged`, `promoted` et `closed` sont des faits de cycle
        de vie du lot. Un membre absent de la file est donc distingué d'un
        membre simplement retiré ou refigé : seul le premier rend le plan
        définitivement sans effet. Lecture seule, sous la réservation déjà
        tenue par l'appelant."""
        self._belongs(plan)
        members = plan.get("members")
        if not isinstance(members, list) or not members:
            return False
        complete = set(work_lifecycle.COMPLETED)
        for row in members:
            if not isinstance(row, dict):
                return False
            item = self.ledger.ops.get(row.get("work_item_id"))
            if not isinstance(item, dict) or item.get("state") not in complete:
                return False
        return True

    def _materialize(self, plan):
        """#8480 : la tête et la base du plan dans le clone, avant de les lire."""
        if hasattr(self.repository, "materialize"):
            self.repository.materialize(plan)

    def start_ci(self, plan):
        try:
            self._materialize(plan)
        except TrainObjectMissing:
            raise
        except TrainError as exc:
            # #10691 : rien n'est dispatché tant que le clone n'a pas le plan.
            raise DispatchNotSent("train CI not dispatched: %s" % exc) from exc
        self.ci_adapter.start(plan)

    def ci_owes_runs(self, plan):
        """#8541 : faux seulement si l'adaptateur prouve qu'aucun run n'est dû."""
        owes = getattr(self.ci_adapter, "owes_runs", None)
        if not callable(owes):
            return True
        self._materialize(plan)
        return owes(plan)

    def retract(self, plan, epoch):
        """#10823 : neutralise un plan « run introuvable » : sa référence
        d'intégration est supprimée sous le verrou du dépôt et le bail."""
        self._held(epoch)
        self.repository.retract(plan, key=self.ledger.key, epoch=epoch,
                                owner=self.ledger.owner)

    def cancel_late_runs(self, head):
        """#10823 : annule les runs apparus pour une tête neutralisée."""
        return self.ci_adapter.cancel_head(head)

    def ci(self, plan):
        self._materialize(plan)
        evidence = self.ci_adapter.read(plan)
        if evidence.get("status") == "red" and evidence.get("complete") is True:
            evidence = dict(evidence, diagnosis=train_diagnosis.unresolved(plan, evidence))
        return evidence

    def authorize(self, plan):
        return self.fires.authorize(plan)

    def promote(self, plan, fire, epoch):
        def validate():
            self._current(plan)
            ci = self.ci(plan)
            if ci.get("head") != plan["head"] or ci.get("tree") != plan["tree"] \
                    or ci.get("complete") is not True or ci.get("status") != "green":
                raise TrainError("current exact complete train CI is not green")

        self.fires.promote(plan, fire, epoch, validate=validate,
                           effect=lambda: self.repository.promote(
                               plan, key=self.ledger.key, epoch=epoch, owner=self.ledger.owner))
        self._migrations_landed(plan)

    def reconcile(self, plan, fire, epoch):
        self._belongs(plan)
        self._held(epoch)
        receipt = self.fires.reconcile(plan, fire["id"], epoch, target=self.target)
        if receipt is not None:
            self._migrations_landed(plan)
        return receipt

    def _migrations_landed(self, plan):
        """Secondary bookkeeping after a confirmed promotion; never revokes it."""
        if self.migrations is None or not plan.get("migrations"):
            return
        try:
            errors = self.migrations.landed(plan, path=self.repository.clone.path)
        except Exception as exc:  # noqa: BLE001 - the merge fact stays written
            errors = [str(exc)]
        if errors:
            self.notify("migration landing record incomplete: " + "; ".join(errors), plan)

    def settle_pending(self, entries, *, now=None):
        """#11542 : une passe de livraison durable des membres non soldés.

        Le moteur garde la file `settlement_pending` dans l'état du train et
        rappelle ce port à chaque passage (promotion, plan déjà `landed`,
        échec antérieur). Une exception du port est rendue au moteur sans
        défaire la promotion."""
        if self.settlement is None:
            return list(entries or ()), []
        return self.settlement.reconcile(entries, path=self.repository.clone.path, now=now)

    def quarantine(self, rows, reason, epoch):
        self._held(epoch)
        self.admissions.quarantine(rows, reason,
                                   lease=(self.ledger.key, self.ledger.owner, epoch))

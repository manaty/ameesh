# SPDX-License-Identifier: AGPL-3.0-only
"""QA inventory, qualification and explicit packet enrollment through #1756.

A candidate is neither a queue generation nor historical review/CI evidence.
The published branch, exact provenance and policy still need qualification
before enrollment; no provider or live runner profile is selected here.

#6993 : a lot already composed in an open packet has exactly one landing path,
the packet (§11 bis/§12). The inventory refuses it (`packet-member`) and the
preparation rechecks the link before enrollment, from the recorded composition
(`work_packet_members`, written by `work packet record`), never from a guessed
manifest. A missing or unreadable link refuses the list rather than silently
enrolling a second landing.
"""
from __future__ import annotations

from ameesh import work_lifecycle as lifecycle

import copy
from dataclasses import asdict

from . import decisions, lot_class, merge_queue, packet_guard, storage, train_policy
from .train import TrainError
from .train_admissions import hold_refusal, pilot_holds, refuse_held, requirement_of

#: #6993 : stable cause of a lot already carried by an open packet.
PACKET_MEMBER = "packet-member"


def packet_member_causes(db, ids) -> dict[int, str]:
    """`{lot: cause}` of the lots already composed in an open packet (§11 bis).

    The link is the one `work packet record` writes (`work_packet_members`,
    #2443): a composition replaces the whole unit set, so a lot removed from
    the vehicle no longer appears. A completed carrier (`delivered`, `closed`)
    carries nothing any more. A carried lot keeps a single landing path, its
    packet: the train must not enroll it a second time (#6993). An unreadable
    table refuses the list, never a lot declared free.
    """
    lots = sorted({int(lot) for lot in ids})
    if not lots:
        return {}
    try:
        members = storage.of(db).work.packet_members(item_ids=lots)
    except Exception as exc:  # noqa: BLE001 - unreadable link: incomplete list
        raise TrainError("cannot read the packet memberships: %s" % exc) from exc
    out: dict[int, str] = {}
    for member in members or ():
        if not isinstance(member, dict):
            raise TrainError("malformed packet membership reading")
        try:
            lot = int(member["work_item_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TrainError("malformed packet membership reading") from exc
        if lot not in lots:
            continue
        if str(member.get("package_state") or "") in lifecycle.COMPLETED:
            continue
        branch = str(member.get("package_branch")
                     or member.get("carrier_branch") or "")
        if not packet_guard.is_packet_branch(branch):
            continue
        out.setdefault(lot, "%s: #%s %s carries the lot; the packet is its "
                            "landing path" % (PACKET_MEMBER,
                                              member.get("package_id"), branch))
    return out


def refuse_packet_member(db, lot) -> None:
    """#6993 : refuse enrollment of a lot already carried by an open packet."""
    cause = packet_member_causes(db, [lot]).get(int(lot))
    if cause:
        raise TrainError(cause)


class Inventory:
    def __init__(self, db, project, *, candidate):
        if not callable(candidate):
            raise TrainError("explicit freeze_candidate reader required")
        target = merge_queue._remote_branch(project.target)
        if not target:
            raise TrainError("explicit candidate inventory target required")
        self.db, self.ops, self.project = db, storage.of(db).work, project
        self.candidate, self.target = candidate, target

    def read(self):
        # Le lecteur de gel reçoit la dispense `-none` du pilote (#2681), lue
        # par la même fonction que la porte ; il ne recopie pas la règle.
        candidates = []
        # A UI page limit would silently omit ready lots at the cutoff.
        for item in (row for state in (*lifecycle.TO_VALIDATE, lifecycle.WAITING_HUMAN)
                     for row in self.ops.items(state=state, assignee=None, limit=None)):
            if item["app"] != self.project.name:
                continue
            waiting = []
            if item.get("state") == lifecycle.WAITING_HUMAN:
                waiting = [decisions.view_of(row) for row in
                           storage.of(self.db).decisions.pending_for_lot(str(item["id"]))]
                if not waiting or any(not row.get("needs_signature") for row in waiting):
                    continue
            target = merge_queue._remote_branch(item.get("branch_target") or self.target)
            marks = self.ops.milestones(item["id"], None)
            candidate = self.candidate(marks, waived=merge_queue.is_waived(item))
            if not isinstance(candidate, dict) or not isinstance(candidate.get("sha"), str) \
                    or not isinstance(candidate.get("causes"), list):
                raise TrainError("candidate reader returned no diagnostic for lot #%s" % item["id"])
            if waiting and (candidate.get("origin") != "frozen" or not candidate["sha"]
                            or candidate["causes"]):
                continue
            candidate = copy.deepcopy(candidate)
            causes = list(candidate["causes"])
            causes.extend("retenu : décision #%s non signée" % row["id"]
                          for row in waiting)
            if not item.get("branch"):
                causes.append("missing-branch")
            elif packet_guard.is_packet_branch(item["branch"]):
                # #2908 : le porteur d'un paquet (`integration/**`) est le
                # véhicule, jamais une unité d'un autre paquet (même refus
                # que le composeur, packet_candidates).
                causes.append("packet-vehicle")
            if target != self.target:
                causes.append("target-mismatch")
            release = lot_class.release_reason(item, target)
            if release:
                causes.append("release: " + release)
            candidates.append(dict(work_item_id=item["id"], branch=item.get("branch") or "",
                                   target=target, candidate=candidate, causes=causes))
        # #6972 : le hold de pilote, par le lecteur de paquet-candidats (#3375).
        holds = pilot_holds(self.db, [row["work_item_id"] for row in candidates])
        for row in candidates:
            if row["work_item_id"] in holds:
                row["causes"].append(hold_refusal(holds[row["work_item_id"]]))
        # #6993 : un lot déjà composé dans un paquet ouvert garde cette unique
        # voie d'atterrissage ; le train ne l'inscrit pas une seconde fois.
        carried = packet_member_causes(
            self.db, [row["work_item_id"] for row in candidates])
        for row in candidates:
            cause = carried.get(row["work_item_id"])
            if cause:
                row["causes"].append(cause)
        return dict(schema="ameesh-train-candidates/1", project=self.project.name,
                    source=merge_queue.source_of(self.project.repo), target=self.target,
                    candidates=candidates)


class Preparation:
    """Read-only qualification before enrollment in the existing queue.

    No queue generation is fabricated, and a verdict-derived candidate cannot
    substitute for a declared freeze. The result is not a train admission.
    """

    def __init__(self, db, project, *, repository, history, policy):
        if history.db is not db or history.path != repository.clone.path:
            raise TrainError("candidate history must share storage and fetched Git objects")
        if repository.project is not project or not callable(policy):
            raise TrainError("explicit candidate repository and review policy required")
        self.ops, self.project = storage.of(db).work, project
        self.repository, self.history, self.policy = repository, history, policy

    def prepare(self, candidate, base):
        if candidate["causes"]:
            raise TrainError("candidate refused: " + "; ".join(candidate["causes"]))
        origin = candidate["candidate"]
        declared = origin.get("declared")
        if origin.get("origin") != "frozen" or not isinstance(declared, dict) \
                or declared.get("kind") != "frozen" or type(declared.get("id")) is not int:
            raise TrainError("candidate requires a real declared freeze before enrollment")
        item = self.ops.get(candidate["work_item_id"])
        target = merge_queue._remote_branch(self.project.target)
        if item is None or item["state"] not in lifecycle.TO_VALIDATE or item["app"] != self.project.name \
                or not item.get("branch") or item["branch"] != candidate["branch"] \
                or candidate["target"] != target \
                or merge_queue._remote_branch(item.get("branch_target") or target) != target:
            raise TrainError("candidate no longer belongs to this QA branch, project or target")
        if lot_class.release_reason(item, target):
            raise TrainError("release lots cannot enter an automatic train")
        refuse_held(self.history.db, item["id"])
        # #6993 : la composition du paquet peut être enregistrée entre
        # l'inventaire et l'enrôlement ; la liaison est revérifiée ici, comme
        # le hold (#6972), pour ne jamais ouvrir un second atterrissage.
        refuse_packet_member(self.history.db, item["id"])
        subject = dict(work_item_id=item["id"], branch=item["branch"], target=target,
                       source=self.repository.source, frozen_id=declared["id"],
                       frozen_sha=origin["sha"])
        if self.repository.target(target) != base:
            raise TrainError("candidate preparation requires the exact current target base")
        try:
            published, path = merge_queue.branch_tip(
                self.project.repo, subject["branch"], self.repository.clone)
        except merge_queue.QueueError as exc:
            raise TrainError(str(exc)) from exc
        head = merge_queue.pinned(path, subject["frozen_sha"])
        if head is None or head != published:
            raise TrainError("candidate #%s branch=%s frozen=%s published=%s" % (
                item["id"], item["branch"], origin["sha"], published or "missing"))
        # #11528 : un gel sans fichier ne sera jamais classé ni composé ; le
        # refus nomme la validation refusée sans livraison avant toute autre
        # lecture.
        train_policy.refuse_empty_delta(path, base, head, item["id"], target)
        # #11409 : rien n'entre dans la branche d'intégration sans l'accord
        # que la porte de staging exigera (réglage `sign_at_freeze` du projet).
        from . import migration_signature
        refusal = migration_signature.candidate_refusal(
            path, base, head, self.project, connection=self.history.db)
        if refusal:
            raise TrainError("candidate #%s refused: %s" % (item["id"], refusal))
        subject["frozen_sha"] = head
        requirement = requirement_of(self.history.db, self.policy, item, subject,
                                     base, self.history.path)
        historical = self.history.qualify_subject(
            subject, base, required=requirement.reviews, klass=requirement.klass())
        return dict(schema="ameesh-train-candidate-preparation/1", subject=subject,
                    item=dict({key: item.get(key) for key in ("app", "branch", "branch_target", "type")},
                              resolved_target=target),
                    policy=asdict(requirement), history=historical)


def _deferred(candidate, error):
    """A refused candidate with the facts an operator needs (#3139).

    The reason alone cannot tell a pilot which freeze or branch was refused
    once the enrollment result is journaled without its state. Every field is
    read from the inventory candidate, never guessed from the work item. The
    declared freeze and the effective candidate are both kept: a verdict on a
    remise can name another head than the freeze the train requires.
    """
    origin = candidate.get("candidate") if isinstance(candidate.get("candidate"), dict) else {}
    declared = origin.get("declared") if isinstance(origin.get("declared"), dict) else {}
    frozen_id = declared.get("id")
    return dict(
        work_item_id=candidate.get("work_item_id"),
        branch=candidate.get("branch") or "",
        frozen_sha=declared.get("sha") or origin.get("sha") or "",
        frozen_id=frozen_id if type(frozen_id) is int else None,
        candidate_sha=origin.get("sha") or "",
        candidate_origin=origin.get("origin") or "",
        reason=str(error),
    )


def _recoverable(row, subject) -> bool:
    """#3560: the radar queue ejected this freeze's packet allocation for want
    of a lot CI. `queue_add` requeues it under the same locks; this read-only
    mirror lets the shadow plan present it as the active enrollment would."""
    if row is None or not row.get("packet_allocated") \
            or not storage.interface.ci_required_ejection(row):
        return False
    keys = ("target", "frozen_id", "frozen_sha", "source")
    return all(row.get(key) == subject.get(key) for key in keys)


class Enrollment:
    """Explicit packet enrollment; no runner or live queue is installed."""

    def __init__(self, preparation, admissions, *, initial=None):
        if admissions.history is not preparation.history or admissions.project is not preparation.project \
                or admissions.policy is not preparation.policy:
            raise TrainError("enrollment and admission must share exact qualification providers")
        self.preparation, self.admissions = preparation, admissions
        if initial is not None and not callable(initial):
            raise TrainError("explicit initial queue-history qualification reader required")
        self.initial = initial

    def _refuse_empty(self, candidate, error, base, *, actor):
        """#11528 : le lot à delta vide quitte la validation, jamais livré.

        Il passe en `blocked` (hors de l'inventaire des candidats, relancé au
        pilote s'il ne bouge pas) avec le motif ; son porteur clôt avec sa
        preuve ou gèle une tête qui porte ses fichiers. Le déplacement n'est
        fait que si le constat tient encore : même état, même gel (dernier
        jalon `frozen`, identifiant et tête), même lot (`app`, branche, cible),
        relus sous le verrou de la ligne dans la transaction du mouvement, et
        même base de cible relue juste avant (hors transaction, jamais de fetch
        sous verrou, #7677). Un gel non vide ou une base déplacés entre la
        détection et le geste laissent le lot poursuivre sa validation. Rend
        le problème, ou "" ; un lot déjà sorti de la validation n'est pas
        retouché.
        """
        from . import work
        lot = int(error.lot)
        try:
            if int(candidate.get("work_item_id") or 0) != lot:
                return "candidate #%s is not lot #%s" % (candidate.get("work_item_id"), lot)
            origin = candidate.get("candidate")
            declared = origin.get("declared") if isinstance(origin, dict) else None
            if not isinstance(declared, dict) or type(declared.get("id")) is not int \
                    or not str(declared.get("sha") or "").strip():
                return "candidate #%s carries no observed freeze" % lot
            target = merge_queue._remote_branch(self.preparation.project.target)
            if candidate.get("target") != target:
                return ("observed target %s is no longer the project target %s"
                        % (candidate.get("target"), target))
            current = self.preparation.ops.get(lot)
            if current is None or current.get("state") not in lifecycle.TO_VALIDATE:
                return ""
            observed_state = current.get("state")
            # La base de cible se relit hors transaction : la règle #7677
            # interdit un fetch sous le verrou du lot. Le déplacement ci-dessous
            # reste conditionné au gel et à la cible relus dans sa transaction.
            try:
                current_base = self.preparation.repository.target(target)
            except Exception as exc:  # noqa: BLE001 - sans cible relue, pas de blocage
                return "cannot re-read target base: %s" % exc
            if current_base != base:
                return ("observed target base %s is no longer current (%s)"
                        % (str(base)[:12], str(current_base)[:12]))
            frozen_id = int(declared["id"])
            frozen_sha = str(declared["sha"]).strip().lower()
            db = self.preparation.history.db
            with db.transaction() as tx:
                locked = storage.of(tx).work.lock(lot)
                if locked is None or locked.get("state") not in lifecycle.TO_VALIDATE:
                    return ""
                if locked.get("state") != observed_state:
                    return ("lot state changed from %s to %s"
                            % (observed_state, locked.get("state")))
                if ((locked.get("app") or "") != self.preparation.project.name
                        or (locked.get("branch") or "") != (candidate.get("branch") or "")
                        or merge_queue._remote_branch(
                            locked.get("branch_target") or target) != target):
                    return ("lot branch, project or target changed since the observed "
                            "freeze #%s" % frozen_id)
                marks = storage.of(tx).work.milestones(lot, None)
                freezes = [mark for mark in marks if mark.get("kind") == "frozen"]
                latest = max(freezes, key=lambda mark: (
                    float(mark.get("at_ts") or 0), int(mark.get("id") or 0)),
                    default=None)
                if (latest is None or int(latest.get("id") or 0) != frozen_id
                        or str(latest.get("sha") or "").strip().lower() != frozen_sha):
                    return ("observed freeze #%s at %s is no longer the latest freeze"
                            % (frozen_id, frozen_sha[:12]))
                work.move(tx, lot, lifecycle.BLOCKED, note="train: " + str(error),
                          actor=actor or work.SYSTEM_SENDER)
        except Exception as exc:  # noqa: BLE001 - le refus reste nommé
            return str(exc)
        return ""

    def enroll_many(self, candidates, base, *, actor, lease=None):
        ids = [row["work_item_id"] for row in candidates]
        if len(ids) != len(set(ids)):
            raise TrainError("ambiguous candidate enrollment batch")
        admitted, deferred = [], []
        for candidate in candidates:
            try:
                admitted.append(self.enroll(candidate, base, actor=actor, lease=lease))
            except train_policy.EmptyDelta as exc:
                # #11528 : un delta vide ne prouve aucun geste d'exploitation ;
                # jamais une livraison automatique. Le refus est nommé et noté
                # au lot (l'échec de la note est joint au motif, jamais avalé).
                entry = _deferred(candidate, exc)
                problem = self._refuse_empty(candidate, exc, base, actor=actor)
                if problem:
                    entry["reason"] += " (lot not moved to blocked: %s)" % problem
                note = getattr(self.admissions, "note_deferred", None)
                if callable(note):
                    try:
                        problem = note(candidate, entry["reason"])
                    except Exception as caught:  # noqa: BLE001
                        problem = str(caught)
                    if problem:
                        entry["reason"] += (" (deferral note not written: %s)"
                                            % problem)
                deferred.append(entry)
            except TrainError as exc:
                deferred.append(_deferred(candidate, exc))
        return dict(admitted=admitted, deferred=deferred)

    def decide(self, candidate, base):
        """Read-only preparation and initial-history decision; no allocation.

        The shadow mode uses the same decision as the active enrollment: a
        candidate refused here (withdrawn freeze, unknown legacy history,
        moved branch, incomplete reviews) can never be presented as a packet
        member the train would enroll. ``enroll`` performs the write with the
        returned prepared subject and decision.
        """
        prepared = self.preparation.prepare(candidate, base)
        subject = prepared["subject"]
        # Historical queue_remove deleted its row without a typed receipt.
        # A qualified reader must resolve that legacy ambiguity; an absent
        # reader/unknown answer only permits replay of a recorded allocation.
        initial = (self.initial(self.preparation.history.db, subject=copy.deepcopy(subject))
                   if self.initial is not None else None)
        # `queue_add` can only replay a row that matches a recorded packet
        # allocation. Without that receipt, any existing row (e.g. an
        # ejection) makes the active enrollment refuse; mirror that here so
        # the shadow plan never presents it as a member.
        current = next((row for row in self.preparation.ops.queue(None)
                        if row["work_item_id"] == subject["work_item_id"]), None)
        if current is not None:
            initial = False
        return dict(prepared=prepared, initial=initial,
                    recover=_recoverable(current, subject))

    def _refusal(self, subject, initial):
        """#3560 (b): the exact cause of a refused enrollment, read after the
        refusal (`queue_add` only returns None). An existing row comes first:
        it forces `initial=False`, and an ejected one blocks every later
        enrollment until it is removed and the lot is frozen again, unless
        it is this freeze's allocation ejected for want of a lot CI, which
        `queue_add` requeues."""
        lot = subject["work_item_id"]
        # #10575 : la promesse « freeze again » doit nommer le geste exact et
        # distinguer un regel d'un déplacement d'état : `work move` vers
        # qa/validated ne crée aucun jalon `frozen` (#5481).
        frozen_sha = str(subject.get("frozen_sha") or "").strip()
        gesture = ("`ameesh work milestone %s frozen --sha %s`" % (lot, frozen_sha)
                   if frozen_sha else
                   "`ameesh work milestone %s frozen --sha <head>`" % lot)
        caveat = "moving the lot to qa or validated does not create a new freeze"
        try:
            current = next((row for row in self.preparation.ops.queue(None)
                            if row["work_item_id"] == lot), None)
        except Exception:  # noqa: BLE001 - the cause stays generic, the refusal holds
            current = None
        if current is not None:
            reason = str(current.get("reason") or "").strip()
            return ("an existing queue row blocks it (state %s, generation %s, freeze %s%s): "
                    "`ameesh work queue remove %s`, then freeze again on the same head with "
                    "%s (%s)"
                    % (current.get("state") or "?", current.get("generation"),
                       str(current.get("frozen_sha") or "")[:12],
                       ", reason: " + reason[:160] if reason else "", lot, gesture, caveat))
        try:
            # #7650 : les reçus de file sont une table du module `dev`.
            kinds = set(storage.of(self.preparation.history.db).work
                        .train_receipt_kinds(int(lot), subject.get("frozen_id"),
                                             exact=True))
        except Exception:  # noqa: BLE001 - unreadable receipts: the generic cause
            kinds = None
        if kinds:
            return ("the train's allocation of this freeze was withdrawn (#%s, %s receipt): "
                    "freeze again to enroll it with %s (%s)"
                    % (subject.get("frozen_id"), "/".join(sorted(kinds)),
                       gesture, caveat))
        if kinds is not None and initial is not True:
            return ("queue-history-unknown (no receipt for this freeze and no qualified "
                    "initial absence)")
        return ("reservation lost, or the subject or freeze changed, or queue-history-unknown")

    def enroll(self, candidate, base, *, actor, lease=None):
        decision = self.decide(candidate, base)
        prepared, initial = decision["prepared"], decision["initial"]
        subject = prepared["subject"]
        row = self.preparation.ops.queue_add(subject["work_item_id"], target=subject["target"],
            frozen_sha=subject["frozen_sha"], frozen_id=subject["frozen_id"], source=subject["source"],
            packet=prepared["item"], packet_initial=initial is True,
            actor=actor, note="packet enrollment; complete packet CI remains due", lease=lease)
        if row is None:
            raise TrainError("packet enrollment #%s refused: %s"
                             % (subject["work_item_id"], self._refusal(subject, initial)))
        self.preparation.repository.check_members(subject["target"], [row])
        # This rereads the real generation and complete evidence after the
        # allocation transaction. The runtime repeats it before any effect.
        proof = self.admissions.qualify([row], base, "packet")
        return dict(entry=row, proof=proof)

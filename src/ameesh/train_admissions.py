# SPDX-License-Identifier: AGPL-3.0-only
"""Current queue facts plus exact historical evidence for #1467.

The reviewed policy provider is mandatory: the canon's path classification
alone does not encode the review count for SQL/security/production. Neither
a journal note nor a caller-supplied receipt is used as a policy decision.
The provider also supplies its classified reading of the exact frozen diff;
admission rechecks the declared class and count against that same reading, so
a critical SQL/security/production path that no `train_reviews` rule names
cannot enter with one family and be withdrawn after the freeze (#3542 : a
rule that names the path is authoritative, `**` never lowers the floor). No
provider, runner hook or configuration is enabled by importing this module.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import re

from . import (land, lot_class, merge_queue, packet_guard, review, review_floor,
               storage, work)
from .train import MemberDeferred, TrainError, identity
from .train_review import SHA

UNAVAILABLE = set(work.MERGED_STATES) | {"closed"} | work.WAITING
_RISKS = ("light", "normal", "sensitive")


def _classified(files):
    """Validate the classified files of the exact frozen diff.

    The policy reads the diff itself; admission rechecks that its declared
    class and review count cannot be weaker than that same reading. A missing
    or malformed reading refuses: an absent classification is never a light
    one.
    """
    if not isinstance(files, (tuple, list)) or not files:
        raise TrainError("classified frozen paths required")
    out = []
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "class", "rule"}:
            raise TrainError("malformed classified frozen path")
        path, cls, rule = entry["path"], entry["class"], entry["rule"]
        if not isinstance(path, str) or not path or cls not in _RISKS:
            raise TrainError("malformed classified frozen path")
        if rule is not None and (not isinstance(rule, (list, tuple)) or not rule
                                 or any(not isinstance(p, str) or not p for p in rule)):
            raise TrainError("malformed classified frozen path")
        out.append({"path": path, "class": cls, "rule": rule})
    if len({entry["path"] for entry in out}) != len(out):
        raise TrainError("duplicate classified frozen path")
    return out


@dataclass(frozen=True)
class Requirement:
    lot: int
    base: str
    head: str
    risk: str
    reviews: int
    policy_commit: str
    #: the policy's reading of the exact frozen diff: [{path, class, rule}].
    #: Admission recomputes the class minimum (critical SQL/security/prod
    #: paths need two distinct families) instead of trusting the count alone.
    files: tuple = ()
    #: #3542 : la lecture par chemin du canon, portée avec le besoin pour que
    #: l'admission relise exactement la porte de fusion (règle qui nomme le
    #: chemin, et attrape-tout `**` qui ne baisse jamais le plancher).
    project: str = ""
    #: #10048 : la cible nommée du sujet. La porte des avis lit la provenance
    #: par commit depuis la base **exacte** (`base`) et borne ses exclusions à
    #: cette cible. Sans ces deux faits dans la classe, `_attribution_on_freeze`
    #: rend `None` et la porte retombe sur la règle « tête entière » : la
    #: famille de tout auteur de la tête est alors exclue, et un lot écrit par
    #: deux familles sur des deltas disjoints ne peut plus entrer au train
    #: (#6625, #7745).
    target: str = ""
    train_reviews_paths: dict = field(default_factory=dict)
    train_reviews_wide: int = 0
    #: #6972 : le plancher de pilote du lot (#3183), lu par `floored` avec le
    #: lecteur de la classe (`review_floor.apply`) ; illisible vaut deux avis.
    reviews_floor: int = 0
    reviews_floor_unreadable: str = ""
    production_reviews_floor: int = 0

    def klass(self) -> dict:
        """La classe et les chemins classés, lus par la porte des avis (#2681),
        avec la lecture par chemin du canon (#3542) et le plancher (#3183).

        #10048 : la classe porte la base gelée **exacte** et la cible, comme
        celle de la porte de fusion. `_attribution_on_freeze` peut alors lire
        les familles par commit et appliquer la règle par delta (#7745) au
        train, au lieu de la règle historique « famille de tout auteur de la
        tête » qui fermait le lot à deux familles d'auteurs (#6625)."""
        klass = {"class": self.risk, "files": list(self.files),
                 "project": self.project,
                 "base_sha": self.base, "target": self.target,
                 "train_reviews_paths": dict(self.train_reviews_paths),
                 "train_reviews_wide": self.train_reviews_wide}
        if self.reviews_floor:
            klass["reviews_floor"] = self.reviews_floor
        if self.reviews_floor_unreadable:
            klass["reviews_floor_unreadable"] = self.reviews_floor_unreadable
        if self.production_reviews_floor:
            klass["production_reviews_floor"] = self.production_reviews_floor
        return klass

    def check(self, row, base):
        if (self.lot, self.base, self.head) != (row["work_item_id"], base, row["frozen_sha"]):
            raise TrainError("review policy covers another lot, base or frozen head")
        if not isinstance(self.policy_commit, str) or not SHA.fullmatch(self.policy_commit):
            raise TrainError("versioned review policy required")
        if not isinstance(self.project, str) \
                or not isinstance(self.train_reviews_paths, dict) \
                or any(not isinstance(path, str) or not path
                       or type(count) is not int or count not in (1, 2)
                       for path, count in self.train_reviews_paths.items()) \
                or type(self.train_reviews_wide) is not int \
                or self.train_reviews_wide not in (0, 1, 2):
            raise TrainError("malformed review path reading")
        if type(self.reviews_floor) is not int \
                or not 0 <= self.reviews_floor <= review_floor.MAX_FLOOR \
                or self.production_reviews_floor not in (0, 2) \
                or not isinstance(self.reviews_floor_unreadable, str):
            raise TrainError("malformed review floor reading")
        if type(self.reviews) is not int or self.risk not in _RISKS \
                or self.reviews not in ({0, 1, 2} if self.risk == "light" else {1, 2}):
            raise TrainError("explicit known non-release review requirement expected")
        files = _classified(self.files)
        worst = max((entry["class"] for entry in files), key=review.RANK.__getitem__)
        if review.RANK[worst] > review.RANK[self.risk]:
            raise TrainError("review policy understates the class of the frozen content")
        minimum = merge_queue.required_verdicts(self.klass())
        if self.reviews < minimum:
            raise TrainError("review policy requires %d independent review(s) for the frozen "
                             "class, not %d" % (minimum, self.reviews))


def floored(db, requirement):
    """#6972 : le besoin relevé au plancher de pilote du lot (#3183).

    Même lecture que la porte, la désignation et `paquet-candidats`
    (`review_floor.apply` sur la classe) : le compte devient
    `max(barème, plancher)`, jamais moins ; un journal illisible vaut deux
    avis (`merge_queue.required_verdicts`)."""
    klass = review_floor.apply({}, db, requirement.lot)
    floor = int(klass.get("reviews_floor") or 0)
    unreadable = str(klass.get("reviews_floor_unreadable") or "")
    if not floor and not unreadable:
        return requirement
    raised = replace(requirement, reviews_floor=floor,
                     reviews_floor_unreadable=unreadable,
                     production_reviews_floor=int(klass.get("production_reviews_floor") or 0))
    return replace(raised, reviews=max(requirement.reviews,
                                       merge_queue.required_verdicts(raised.klass())))


def requirement_of(db, policy, item, row, base, path):
    """Le besoin d'avis d'un sujet : politique versionnée, puis plancher."""
    requirement = policy(item, row, base, path)
    if not isinstance(requirement, Requirement):
        raise TrainError("trusted policy returned no structured review requirement")
    requirement = floored(db, requirement)
    requirement.check(row, base)
    return requirement


def pilot_holds(db, ids) -> dict:
    """#6972 : `{lot: hold}` des holds de pilote actifs, par le lecteur de
    `paquet-candidats` (#3375, lecture stricte) ; illisible : refus."""
    from . import packet_candidates   # import tardif : composeur lourd
    try:
        return packet_candidates._pilot_holds(db, ids)
    except packet_candidates.CandidateError as exc:
        raise TrainError(str(exc)) from exc


def hold_refusal(hold) -> str:
    """La cause `pilot-hold`, au texte de `paquet-candidats`."""
    from . import packet_candidates
    return "pilot-hold: hold pilote (par %s, depuis %s) : %s" % (
        hold.get("by") or "auteur inconnu",
        packet_candidates._hold_moment(hold.get("since")),
        hold.get("note") or "motif non consigné")


def refuse_held(db, lot):
    hold = pilot_holds(db, [lot]).get(int(lot))
    if hold:
        raise TrainError(hold_refusal(hold))


class Admissions:
    def __init__(self, db, project, history, *, policy, targeted_ci=None):
        if policy is None:
            raise TrainError("trusted versioned review policy provider required")
        if history.db is not db:
            raise TrainError("queue and historical proofs must use the same storage")
        self.db, self.project, self.history = db, project, history
        self.ops = storage.of(db).work
        self.source = merge_queue.source_of(project.repo)
        self.policy, self.targeted_ci = policy, targeted_ci

    def entries(self):
        # Read all targets: filtering SQL on 'main' would hide 'origin/main'.
        # The runtime verifies their shared canonical target reservation.
        # #8096 : une ligne de file ne vaut que pour un lot encore en qa ou
        # validated. Un lot revenu en build (ou en intake) n'est pas un membre
        # de paquet, même si une ligne de file périmée subsistait.
        return [row for row in self.ops.queue(None)
                if row["state"] == "queued" and row["source"] == self.source
                and row["item_state"] in work.TO_VALIDATE]

    def wave(self):
        """#10854 : les lignes de file (en file ou éjectées) des lots encore en
        qa ou validated ; le train les renumérote à leur propre composition."""
        return [row for row in self.ops.queue(None)
                if row["state"] in ("queued", "ejected") and row["source"] == self.source
                and row["item_state"] in work.TO_VALIDATE]

    def dependencies(self, rows):
        return storage.of(self.db).work_dependencies.for_items(
            [int(row["work_item_id"]) for row in rows]) if rows else []

    #: #8096 : déclaration COMPLÈTE et atomique des fautifs d'un plan paused,
    #: en tête de la note d'un de ses membres :
    #: `train-faults: <identifiant du plan> lots=[<id>,<id>...]; <motif libre>`.
    #: #11541 : la liste vide `lots=[]; <motif>` est une déclaration valide
    #: (aucun lot fautif : rouge instable, infra, §3) ; elle lève la pause et
    #: le moteur invalide le plan sans promotion en journalisant le motif.
    #: Un marqueur posé lot par lot est partiel par construction : une passe
    #: entre deux retours verrait un ensemble incomplet et lèverait la pause
    #: alors qu'un fautif reste (B cx2 #231037). La déclaration donne d'un seul
    #: geste l'ensemble clos ; la plus récente pour ce plan fait foi.
    FAULT_PREFIX = "train-faults:"
    _FAULTS = re.compile(
        r"^\s*" + re.escape(FAULT_PREFIX)
        + r"\s*([0-9a-f]{8,64})(?![0-9a-f])"
        + r"\s+lots=\[\s*([0-9]+(?:\s*,\s*[0-9]+)*)?\s*\]\s*;"
        + r"[ \t]*(.*)", re.I)

    def plan_fault_declaration(self, plan) -> dict | None:
        """#8096/#11541 : dernière déclaration complète des fautifs du plan.

        Le journal des membres est persistant ; seule une note commençant par
        `train-faults: <plan> lots=[<id>,...]; <motif>` déclare l'ensemble,
        atomiquement (la liste est close entre crochets et `;` : une liste
        mal formée est ignorée, jamais interprétée partiellement). Une liste
        vide `lots=[]` est valide et rend `lots: set()` avec son motif : le
        moteur lève alors la pause et recompose.
        Une note qui cite seulement l'identifiant (retrait pour dépendance,
        note ordinaire) ou un marqueur par lot ne prouve rien : une passe entre
        deux retours invoquerait la pause sur un ensemble incomplet (B cx2
        #45468, #231037). La déclaration la plus récente pour ce plan fait foi ;
        une déclaration plus récente mais illisible qui nomme le plan ne
        retombe jamais sur l'ancienne.
        """
        if not isinstance(plan, dict) or not isinstance(plan.get("id"), str):
            return None
        plan_id = plan["id"].lower()
        if len(plan_id) < 12:
            return None
        members = plan.get("members")
        if not isinstance(members, list):
            return None
        best = None
        for row in members:
            lot = row.get("work_item_id") if isinstance(row, dict) else None
            if not isinstance(lot, int) or isinstance(lot, bool):
                continue
            try:
                events = self.ops.events(lot, 200)
            except Exception as exc:  # noqa: BLE001 - unreadable proof = no proof
                raise TrainError("fault declaration unreadable: %s" % exc) from exc
            for event in events:
                note = str(event.get("note") or "")
                if not note.lstrip().lower().startswith(self.FAULT_PREFIX.lower()):
                    continue
                key = int(event.get("id") or 0)
                match = self._FAULTS.match(note)
                if not match:
                    # Une déclaration illisible qui nomme ce plan ne prouve
                    # rien et ne retombe jamais sur une déclaration antérieure.
                    if plan_id[:8] in note.lower() and (best is None or key > best[0]):
                        best = (key, None)
                    continue
                if not plan_id.startswith(match.group(1).lower()):
                    continue
                raw = (match.group(2) or "").strip()
                declared = {int(part) for part in
                            re.split(r"\s*,\s*", raw)} if raw else set()
                if best is None or key > best[0]:
                    best = (key, {
                        "plan": plan_id,
                        "lots": declared,
                        "reason": (match.group(3) or "").strip(),
                        "event": key,
                        "lot": lot,
                    })
        if best is None or best[1] is None:
            return None
        declaration = best[1]
        return dict(declaration, lots=set(declaration["lots"]))

    def plan_faults(self, plan) -> set:
        """#8096 : ensemble complet des fautifs déclaré pour CE plan paused.

        Même lecture que `plan_fault_declaration` ; la liste vide rend
        l'ensemble vide (aucun lot fautif). L'ensemble rendu contient les
        fautifs déclarés, partis ou non : le moteur n'invalide que si TOUS
        sont membres du plan et ont quitté.
        """
        declaration = self.plan_fault_declaration(plan)
        return set(declaration["lots"]) if declaration else set()

    # -- packet-cutoff admission (#2965) -------------------------------------

    def _packet_generations(self, rows) -> set:
        """(lot, generation, frozen_id) the train itself allocated."""
        ids = sorted({int(row["work_item_id"]) for row in rows})
        if not ids:
            return set()
        # #7650 : les reçus de file sont une table du module `dev`.
        receipts = storage.of(self.db).work.train_receipts(ids)
        return {(int(receipt["work_item_id"]), int(receipt["generation"]),
                 receipt["frozen_id"])
                for receipt in receipts if receipt["kind"] == "packet"}

    def _admission_instant(self, row, base):
        """The candidate's admissibility instant, read by its own admission.

        Same policy, same review gate and same historical proof as
        `_member_proof`; only the queue insertion is left out.
        """
        item = self.ops.get(row["work_item_id"])
        if item is None:
            return None
        requirement = requirement_of(self.db, self.policy, item, row, base,
                                     self.history.path)
        historical = self.history.qualify(
            row, base, required=requirement.reviews, klass=requirement.klass())
        value = ((historical or {}).get("reviews") or {}).get("admitted_ts")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def admitted(self, rows, slot, base, *, proofs=None):
        """Rows admissible at the packet cutoff (#2965).

        A row this train enrolled (a packet allocation receipt) is dated by
        the instant its admission became complete: effective freeze and
        verdicts that complete the gate, read by the same admission reader.
        Any other (manual) queue insertion keeps its own instant, so an
        admission placed by hand after the cutoff stays late. `proofs` is the
        enrollment result of the current pass, a fast path over the same
        persisted facts; an absent or unreadable instant keeps the queue
        timestamp, never an inferred one.
        """
        try:
            cutoff = float(slot)
        except (TypeError, ValueError) as exc:
            raise TrainError("numeric packet cutoff required") from exc
        if isinstance(slot, bool):
            raise TrainError("numeric packet cutoff required")
        instant = {}
        for item in (proofs or {}).get("admitted") or ():
            entry = item.get("entry") or {}
            try:
                value = item["proof"]["members"][0]["history"]["reviews"]["admitted_ts"]
            except (KeyError, IndexError, TypeError):
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            instant[identity(entry)] = float(value)
        allocated = self._packet_generations(rows)
        out = []
        for row in rows:
            stamp = instant.get(identity(row))
            packet = (int(row["work_item_id"]), int(row["generation"]), row["frozen_id"])
            if stamp is None and packet in allocated:
                try:
                    stamp = self._admission_instant(row, base)
                except TrainError:
                    # An unreadable admission is not an earlier admission.
                    stamp = None
            if stamp is None:
                stamp = float(row["queued_ts"])
            if stamp <= cutoff:
                out.append(row)
        return out

    def _current(self, row, current):
        fresh = current.get(row["work_item_id"])
        if fresh is None or identity(fresh) != identity(row) or fresh["branch"] != row["branch"]:
            raise TrainError("admission withdrawn, moved, refrozen or requeued")
        item = self.ops.get(row["work_item_id"])
        if item is None or item["state"] in UNAVAILABLE:
            raise TrainError("lot no longer open for train admission")
        if item["app"] != self.project.name or item["branch"] != row["branch"]:
            raise TrainError("admission no longer belongs to this project or branch")
        target = item.get("branch_target") or self.project.target
        if not target or merge_queue._remote_branch(target) != merge_queue._remote_branch(row["target"]):
            raise TrainError("lot target changed since admission")
        if lot_class.release_reason(item, row["target"]):
            raise TrainError("release lots cannot enter an automatic train")
        if packet_guard.is_packet_branch(item["branch"]):
            # #2908 : un paquet en file est un véhicule, jamais un membre.
            raise TrainError("packet-vehicle: branch %s is itself a package, never a unit"
                             % item["branch"])
        return item

    def qualify(self, rows, base, mode):
        if mode not in ("packet", "targeted") or not rows:
            raise TrainError("nonempty train and explicit CI mode required")
        entries = self.entries()
        current = {row["work_item_id"]: row for row in entries}
        if len(current) != len(entries) or len({r["work_item_id"] for r in rows}) != len(rows):
            raise TrainError("ambiguous train admissions")
        proofs = []
        for row in rows:
            try:
                proof = self._member_proof(row, current, base, mode)
            except TrainError as exc:
                # The engine defers this admission and its dependents only
                # while composing. The same refusal after publication must
                # still drain the immutable packet, never shrink its plan.
                raise MemberDeferred(row, "admission #%s frozen=%s: %s" % (
                    row["work_item_id"], row["frozen_sha"], exc)) from exc
            proofs.append(proof)
        return dict(schema="ameesh-train-admissions/1", source=self.source,
                    base=base, mode=mode, members=proofs)

    def _member_proof(self, row, current, base, mode):
        item = self._current(row, current)
        # #6972 : les refus de `paquet-candidats` que la file ne porte pas.
        # Pas dans `_current` : la quarantaine d'un lot retenu reste possible.
        refuse_held(self.db, item["id"])
        requirement = requirement_of(self.db, self.policy, item, row, base,
                                     self.history.path)
        historical = self.history.qualify(row, base, required=requirement.reviews,
                                          klass=requirement.klass())
        proof = dict(admission=identity(row), policy=asdict(requirement), history=historical)
        if mode == "targeted":
            ci = self.targeted_ci(row) if self.targeted_ci is not None else None
            if not isinstance(ci, dict) or ci.get("head") != row["frozen_sha"] \
                    or ci.get("status") != "green" or ci.get("complete") is not True \
                    or not ci.get("runs"):
                raise TrainError("exact targeted lot CI evidence required")
            proof["targeted_ci"] = ci
        return proof

    def note_deferred(self, row, reason):
        """#8305: journal a train deferral on the lot, once, best effort.

        The deferral itself is a composition fact and must stand even when
        the journal is unavailable; the caller reports the returned problem
        without turning it into a publication refusal.
        """
        try:
            work.note(self.db, int(row["work_item_id"]), "train: deferred: " + reason,
                      actor="ameesh train", once=True)
        except Exception as exc:  # noqa: BLE001 - the deferral is the fact
            return str(exc)
        return ""

    def quarantine(self, rows, reason, *, lease):
        current = {row["work_item_id"]: row for row in self.entries()}
        # Validate the entire request before any mutation. The storage CAS
        # then checks generation/latest freeze and locks the live target lease.
        for row in rows:
            self._current(row, current)
            if lease[0] != land.lock_key(self.project, row["target"]):
                raise TrainError("exclusion requires this admission's target reservation")
        for row in rows:
            result = self.ops.queue_update(
                row["work_item_id"], state="ejected", reason=reason, lease=lease,
                entry=(row["generation"], row["target"], row["frozen_id"], row["frozen_sha"]),
                note="integration train: " + reason, actor=lease[1])
            if result is None:
                raise TrainError("exclusion refused: admission or target reservation changed")

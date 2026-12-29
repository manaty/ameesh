# SPDX-License-Identifier: AGPL-3.0-only
"""Git side of #1467, reusing land's merge and remote epoch fence.

No live configuration, dispatch or executor hook is installed by this module.
The caller supplies a private Replayer and holds the existing target lease.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from . import (land, merge_queue, plan_git, radar, resolutions, staging_migrations,
               staging_union, train_ci, train_migrations, train_transports)
from .canon import FETCH_TIMEOUT, GitError
from .train import MemberDeferred, TrainError, TrainObjectMissing, digest, identity


def _stacked_on(stacked, files) -> str:
    """#10854 : the composed members of this stack that changed a conflicting
    file, or the target base when none did (the reason names the culprit)."""
    files = set(files or ())
    if not stacked:
        return ""
    culprits = ["#%s" % lot for lot, changed in stacked if files & set(changed)]
    return ("; stacked on %s" % ", ".join(culprits) if culprits
            else "; no stacked member changed these files")


class Repository:
    def __init__(self, project, replayer, *, transports=None, migrations=None):
        self.project, self.clone = project, replayer
        self.source = merge_queue.source_of(project.repo)
        self.transports = transports
        # #2400: composition-time migration numbering; None keeps Git-only use.
        self.migrations = migrations

    def _guard(self, target):
        branch = merge_queue._remote_branch(target)
        plan_git.check_ref(branch, "train target")
        if radar.protected_target(self.project, branch):
            raise TrainError("train target is protected")
        if branch == "release" or branch.startswith("release/"):
            raise TrainError("release targets cannot enter an automatic train")
        if branch.startswith("integration/"):
            raise TrainError("a train cannot target another integration branch")
        if merge_queue.source_of(self.project.repo) != self.source:
            raise TrainError("repository origin changed")
        return branch

    def target(self, target):
        self._guard(target)
        self.clone.ensure()
        return land.fresh_target(self.clone, self.project, target)

    def _ancestor(self, sha, base):
        proc = resolutions._run(self.clone.path, "merge-base", "--is-ancestor", sha, base)
        if proc.returncode not in (0, 1):
            raise TrainError("cannot compare main with the target base")
        return proc.returncode == 0

    def embedded(self, target, rows):
        """#10854 : (lot, embedded lot) for each member whose freeze contains
        another member's freeze; the embedding lot is composed after it.

        Ordering runs before qualification: a frozen commit absent from this
        clone (a cold or stale clone) is fetched first with the exact member
        check; one still unreadable, or an ancestry git cannot tell, refuses
        the passage rather than drop the edge (fail closed)."""
        def missing():
            return [row for row in rows if resolutions._run(
                self.clone.path, "cat-file", "-e", row["frozen_sha"] + "^{commit}").returncode]
        if rows and missing():
            self.check_members(target, rows)
            absent = missing()
            if absent:
                raise TrainError("frozen commit of %s unreadable in the train clone" % ", ".join(
                    "#%s (%s)" % (row["work_item_id"], row["frozen_sha"]) for row in absent))
        pairs = []
        for row in rows:
            for other in rows:
                if other is row or other["frozen_sha"] == row["frozen_sha"]:
                    continue
                proc = resolutions._run(self.clone.path, "merge-base", "--is-ancestor",
                                        other["frozen_sha"], row["frozen_sha"])
                if proc.returncode not in (0, 1):
                    raise TrainError("cannot compare the freezes of #%s and #%s" % (
                        row["work_item_id"], other["work_item_id"]))
                if proc.returncode == 0:
                    pairs.append((int(row["work_item_id"]), int(other["work_item_id"])))
        return pairs

    def _fresh_main(self):
        try:
            tips, _ = merge_queue.fetch_fresh(self.project.repo, ["main"], self.clone)
        except merge_queue.QueueError as exc:
            raise TrainError(str(exc)) from exc
        sha = tips.get("main")
        if not sha:
            raise TrainError("main sync source missing: origin has no main branch")
        return sha

    @staticmethod
    def _sync_shape(sync):
        if not isinstance(sync, dict) or sync.get("ref") != "main" \
                or not isinstance(sync.get("sha"), str) \
                or not merge_queue._HEX.fullmatch(sync["sha"]) \
                or len(sync["sha"]) not in (40, 64):
            raise TrainError("mechanical main sync requires ref=main and an exact commit")
        return sync["sha"]

    def main_sync(self, target, base):
        """The mechanical ``main`` member of a packet, or None (#2727).

        A target other than ``main`` receives the commits main has that it
        lacks, before every admitted member. The decision is read fresh here;
        the caller persists the exact sha and :meth:`compose` replays that sha,
        so a later move of main cannot rewrite a persisted intent.
        """
        branch = self._guard(target)
        if branch == "main":
            return None
        sha = self._fresh_main()
        if self._ancestor(sha, base):
            return None
        return dict(ref="main", sha=sha)

    def validate_sync(self, sync):
        """The persisted main sha is still on main; a force-push refuses."""
        if sync is None:
            return None
        sha = self._sync_shape(sync)
        tip = self._fresh_main()
        if sha != tip and not self._ancestor(sha, tip):
            raise TrainError("persisted main sync %s is no longer on main (%s)" % (sha, tip))
        return sync

    def check_members(self, target, rows):
        branch = self._guard(target)
        if not rows or any(r["source"] != self.source or
                           merge_queue._remote_branch(r["target"]) != branch for r in rows):
            raise TrainError("train members belong to another source or target")
        tips, _ = merge_queue.fetch_fresh(self.project.repo, [r["branch"] for r in rows],
                                         self.clone, base=target)
        moved = ["#%s branch=%s frozen=%s published=%s" % (
                    r["work_item_id"], r["branch"], r["frozen_sha"],
                    tips.get(r["branch"]) or "missing")
                 for r in rows if tips.get(r["branch"]) != r["frozen_sha"]]
        if moved:
            raise TrainError("member moved beyond its exact freeze: " + "; ".join(moved))

    def _transport(self, target, row, base, *, expected=None):
        try:
            receipt = train_transports.lookup(self.transports, source=self.source,
                target=target, row=row, base=base, path=self.clone.path, expected=expected)
            if receipt is None:
                return None
            if plan_git._commit(self.clone.path, receipt["head"]) != receipt["head"]:
                ref = "refs/ameesh/train-transports/" + digest(receipt)
                source = land._origin(self.project) or self.project.repo
                proc = resolutions._run(self.clone.path, "fetch", "--quiet", "--no-tags",
                    source, "+%s:%s" % (receipt["ref"], ref), timeout=FETCH_TIMEOUT)
                if proc.returncode or plan_git._commit(self.clone.path, ref) != receipt["head"]:
                    raise TrainError("qualified transport object unavailable or ref moved")
            train_transports.verify(self.clone.path, receipt, row)
            return receipt
        except (TrainError, GitError) as exc:
            raise MemberDeferred(row, "transport #%s base=%s: %s" % (
                row["work_item_id"], base, exc)) from exc

    def validate_transports(self, plan):
        members = {row["work_item_id"]: row for row in plan["members"]}
        receipts = train_transports.for_plan(plan)
        for lot, receipt in receipts.items():
            self._transport(plan["target"], members[lot], receipt.get("base"), expected=receipt)
        return list(receipts.values())

    def _merge_sync(self, base, sha):
        """The clean tree of ``main`` merged into ``base``, or a named refusal.

        Generated files are never taken from the merge: a conflict on them is
        not a refusal, they are regenerated on the merged tree like
        :func:`land.merge` does. Any other conflict still refuses the packet.
        """
        generated = tuple(getattr(self.project, "generated", ()))
        paths = {item.path for item in generated}
        resolutions._check(resolutions._run(
            self.clone.path, "checkout", "-q", "-f", "--detach", base),
            "checkout main sync base")
        proc = resolutions._run(
            self.clone.path, "-c", "rerere.enabled=false", "-c", "rerere.autoUpdate=false",
            "merge", "--no-ff", "--no-commit", "--quiet", sha)
        files = resolutions.unmerged(self.clone.path) if proc.returncode else []
        try:
            # #10651: the keyed staging file is merged key by key
            unioned = staging_union.resolve_index(self.clone.path, files)
        except staging_union.UnionRefused as exc:
            resolutions._run(self.clone.path, "merge", "--abort")
            raise TrainError("main sync conflict main=%s base=%s: %s"
                             % (sha, base, exc)) from exc
        if proc.returncode:
            resolutions.exclude_generated(self.clone.path, files, paths)
            others = [name for name in files if name not in paths and name not in unioned]
            if not files or others:
                resolutions._run(self.clone.path, "merge", "--abort")
                raise TrainError("main sync conflict main=%s base=%s files=%s" % (
                    sha, base, ", ".join(others or files) or "unknown"))
        if paths:
            made = land._regenerate(self.clone.path, generated, paths)
            if not made["ok"]:
                resolutions._run(self.clone.path, "merge", "--abort")
                raise TrainError("main sync generated file %s: %s" % (
                    made["file"], made["output"]))
        tree = plan_git._out(self.clone.path, "write-tree")
        if not tree:
            raise TrainError("cannot write the main sync tree")
        return tree

    def compose(self, target, base, rows, nonce="", *, transports=None,
                migrations=None, sync=None, wave=None, ceded=()):
        branch = self._guard(target)
        if not rows or self.target(branch) != base:
            raise TrainError("composition requires members and the exact current base")
        self.check_members(branch, rows)
        if transports is not None and not isinstance(transports, list):
            raise TrainError("persisted transport list required for reconstruction")
        if sync is not None:
            sha = self._sync_shape(sync)
            if sync.get("base") not in (None, base):
                raise TrainError("persisted main sync belongs to another base")
            self.validate_sync(sync)
            sync = dict(sync, base=base)
        pending = list(transports or [])
        pending_migrations = list(migrations) if migrations is not None else None
        # #11412 : the numbering mode is the one the target declares at base
        migration_layout = train_migrations.with_numbering(
            train_migrations.layout(self.project), self.clone.path, base)
        recorded_migrations = []
        head, receipts = base, []
        # #10854 : what each composed member changed, to name the one a later
        # conflict comes from
        stacked = []
        lots = [int(row["work_item_id"]) for row in rows]
        if sync is not None:
            tree = self._merge_sync(base, sync["sha"])
            sync_head = self._commit(tree, [base, sync["sha"]],
                "Train main sync\n\n" + json.dumps(dict(ref="main", base=base,
                    sha=sync["sha"]), sort_keys=True))
            if sync.get("head") not in (None, sync_head) \
                    or sync.get("tree") not in (None, tree):
                raise TrainError("reconstructed main sync differs from persisted intent")
            sync = dict(sync, head=sync_head, tree=tree)
            head = sync_head
        for index, row in enumerate(rows):
            scope = getattr(self.migrations, "scope", None)
            if callable(scope):
                scope(before=lots[:index], after=lots[index + 1:], wave=wave or (),
                      ceded=ceded)
            before_member = head
            expected = next((r for r in pending if isinstance(r, dict) and
                             digest(r.get("admission")) == digest(identity(row))), None)
            receipt = (self._transport(branch, row, head, expected=expected)
                       if transports is None or expected is not None else None)
            if receipt is not None:
                # #2400: a transport freezes its tree and reviewed delta, so
                # composition cannot renumber the migration it carries.
                if self.migrations is not None and migration_layout is not None:
                    train_migrations.guard_transport(
                        self.clone.path, head, receipt["head"], migration_layout, row)
                head = receipt["head"]
                stacked.append((row["work_item_id"], land.changed(
                    self.clone.path, before_member, head) or []))
                receipts.append(receipt)
                if expected is not None:
                    pending.remove(expected)
                continue
            merged = land.merge(self.clone, head, row, [],
                                generated=getattr(self.project, "generated", ()))
            if merged["state"] != "clean":
                # A resolution needs exact-delta qualification before the
                # adapter can accept it; never inherit a pair's old approval.
                raise MemberDeferred(row, "train conflict needs a reviewed delta: "
                                 "#%s base=%s frozen=%s state=%s files=%s%s%s" % (
                                     row["work_item_id"], head, row["frozen_sha"],
                                     merged["state"], ", ".join(merged.get("files", ())),
                                     _stacked_on(stacked, merged.get("files", ())),
                                     ": " + merged["error"] if merged.get("error") else ""))
            # Stable intermediate identities let an exact transport context
            # survive reconstruction after the first publication was lost.
            tree = plan_git._out(self.clone.path, "rev-parse", merged["sha"] + "^{tree}")
            if self.migrations is not None and migration_layout is not None:
                # #2481 : un lot peut ajouter plusieurs migrations ; le plan
                # persiste une entrée par numéro, toutes pour le même lot.
                expected = [entry for entry in (pending_migrations or ())
                            if entry.get("work_item_id") == row["work_item_id"]]
                renumbered = train_migrations.rewrite(
                    self.clone.path, head, merged["sha"], migration_layout, row,
                    expected=(expected or None),
                    allocator=(self.migrations if pending_migrations is None else None))
                if renumbered is not None and pending_migrations is not None \
                        and not expected:
                    raise TrainError("persisted migration mapping missing for lot #%s"
                                     % row["work_item_id"])
                if renumbered is not None:
                    tree = renumbered["tree"]
                    recorded_migrations.extend(renumbered["migrations"])
                    for entry in expected:
                        pending_migrations.remove(entry)
            head = self._commit(tree, list(dict.fromkeys([head, row["frozen_sha"]])),
                "Train intermediate\n\n" + json.dumps(dict(source=self.source,
                    target=branch, base=head, admission=identity(row)), sort_keys=True))
            stacked.append((row["work_item_id"],
                            land.changed(self.clone.path, before_member, head) or []))
        if pending:
            raise TrainError("persisted transport no longer belongs to this composition")
        if pending_migrations:
            raise TrainError("persisted migration mapping no longer belongs to this composition")
        resolutions._check(resolutions._run(self.clone.path, "checkout", "-q", "-f", "--detach", head),
                           "checkout composed train")
        checked = land.gates(self.project, self.clone.path,
                             files=land.changed(self.clone.path, base, head))
        if not checked["ok"]:
            raise TrainError("train gate failed: %s" % checked["gate"])
        # Gates are checks, never unreviewed edits to the merged tree.
        dirty = resolutions._run(self.clone.path, "status", "--porcelain", "--untracked-files=no")
        if dirty.returncode or resolutions._text(dirty).strip():
            raise TrainError("train gate changed tracked files")
        tree = resolutions._check(resolutions._run(self.clone.path, "rev-parse", head + "^{tree}"),
                                   "train tree")
        # One deterministic final commit allows another host to reconstruct
        # an intent saved just before publication without inventing a new SHA.
        message = "Integration train\n\n" + json.dumps(
            dict(source=self.source, target=branch, base=base, nonce=nonce,
                 members=[identity(r) for r in rows]), sort_keys=True) + "\n\n"
        if sync is not None:
            message += "ameesh-sync: main %s\n" % sync["sha"]
        if receipts:
            message += "transport-proof: " + digest(receipts) + "\n\n"
        if migration_layout is not None and self.migrations is not None:
            train_migrations.audit(self.clone.path, base, tree, migration_layout)
        message += "".join("ameesh-migration: %d %d %d\n" % (
            entry["work_item_id"], entry["reserved"], entry["landed"])
            for entry in recorded_migrations)
        message += "".join(
            staging_migrations.trace_line(moved["from"], moved["to"],
                                          entry["work_item_id"]) + "\n"
            for entry in recorded_migrations
            for moved in entry.get("files", ()))
        message += "".join("ameesh-work: %d\n" % r["work_item_id"] for r in rows)
        parents = list(dict.fromkeys([base] + ([sync["sha"]] if sync is not None else [])
                                     + [r["frozen_sha"] for r in rows]
                                     + [r["head"] for r in receipts]))
        result = dict(head=self._commit(tree, parents, message), tree=tree)
        if sync is not None:
            result["sync"] = sync
        if receipts:
            result["transports"] = receipts
        if recorded_migrations:
            result["migrations"] = recorded_migrations
        return result

    def _commit(self, tree, parents, message):
        if not isinstance(tree, str) or not merge_queue._HEX.fullmatch(tree) \
                or len(tree) not in (40, 64):
            raise TrainError("exact composed tree required")
        # #9600 : une date fixe (2000-01-01) rendait le commit de train plus
        # ancien que ses parents. Git ordonne alors mal la fermeture dans
        # `rev-list --not` (cas de bord documenté) et un lot validé pouvait
        # rester « auteur inconnu ». La date reste déterministe (donc le SHA
        # rejoué est stable) mais strictement postérieure à tous les parents.
        if not parents:
            raise TrainError("train commit requires at least one parent")
        stamps = []
        for parent in parents:
            proc = subprocess.run(["git", "-C", self.clone.path, "show", "-s",
                                   "--format=%ct", parent],
                                  capture_output=True, text=True,
                                  timeout=FETCH_TIMEOUT, check=False)
            if proc.returncode:
                raise TrainError("cannot read the date of train parent %s" % parent)
            try:
                stamps.append(int(proc.stdout.strip().splitlines()[0]))
            except (IndexError, ValueError) as exc:
                raise TrainError("cannot read the date of train parent %s" % parent) from exc
        date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(stamps) + 1))
        env = dict(os.environ, GIT_AUTHOR_NAME="ameesh train",
                   GIT_AUTHOR_EMAIL="train@ameesh.invalid", GIT_COMMITTER_NAME="ameesh train",
                   GIT_COMMITTER_EMAIL="train@ameesh.invalid",
                   GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        proc = subprocess.run(["git", "-C", self.clone.path, "commit-tree", tree,
                               *(arg for p in parents for arg in ("-p", p))],
                              input=message, text=True, capture_output=True, env=env,
                              timeout=FETCH_TIMEOUT, check=False)
        if proc.returncode:
            raise TrainError("cannot create deterministic train commit")
        return proc.stdout.strip()

    def _present(self, sha):
        try:
            return plan_git._commit(self.clone.path, sha) == sha
        except (GitError, OSError):
            return False

    def materialize(self, plan, *, require_head=True):
        """#8480 : la tête gelée et la base du plan, lisibles dans ce clone.

        Le clone est propre au propriétaire de la réservation : un plan composé
        et publié par un autre runner (relève du bail, adoption #3142) n'y a
        jamais été écrit. Avant toute lecture d'un commit du plan (preuve des
        parts, contrat CI), un commit absent déclenche un fetch borné de la
        branche d'intégration du plan et de la cible, puis une relecture.
        Encore absent : `TrainObjectMissing`, l'incident nommé."""
        branch = self._guard(plan["target"])
        wanted = [sha for sha in (plan["head"], plan["base"]) if not self._present(sha)]
        if not wanted:
            return
        train = plan.get("branch") or ""
        if not train.startswith("integration/train-"):
            raise TrainError("plan branch outside the train namespace")
        plan_git.check_ref("refs/heads/" + train, "train branch")
        self.clone.ensure()
        source = land._origin(self.project) or self.project.repo
        fetched = []
        for refspec in ("+refs/heads/%s:refs/ameesh/trains/%s" % (train, train),
                        "+refs/heads/%s:%s" % (branch, land.FRESH_REF)):
            proc = resolutions._run(self.clone.path, "fetch", "--quiet", "--no-tags",
                                    source, refspec, timeout=FETCH_TIMEOUT)
            if proc.returncode:
                fetched.append(resolutions._err(proc)[-200:])
        missing = [sha for sha in wanted if (require_head or sha != plan["head"])
                   and not self._present(sha)]
        if missing:
            raise TrainObjectMissing(plan.get("id"), missing[0],
                "train object missing after fetch: %s of plan %s is not in %s even after "
                "fetching %s and %s from %s%s" % (
                    missing[0][:12], (plan.get("id") or "?")[:8], self.clone.path,
                    train, branch, source,
                    " (fetch failed: %s)" % fetched[0] if fetched else ""))

    def _validate(self, plan):
        branch = self._guard(plan["target"])
        self.clone.ensure()
        if plan["source"] != self.source:
            raise TrainError("plan source does not match repository")
        ref = "refs/heads/" + plan["branch"]
        if not plan["branch"].startswith("integration/train-"):
            raise TrainError("publication outside the train namespace")
        plan_git.check_ref(ref, "train branch")
        sync = plan.get("sync")
        self.validate_sync(sync)
        receipts = self.validate_transports(plan)
        if not plan_git._commit(self.clone.path, plan["head"]):
            rebuilt = self.compose(branch, plan["base"], plan["members"], plan.get("nonce", ""),
                                   transports=receipts,
                                   migrations=plan.get("migrations", []),
                                   sync=sync)
            if "sync" in plan:
                if digest(rebuilt.get("sync")) != digest(plan["sync"]):
                    raise TrainError("reconstructed main sync differs from persisted intent")
            elif rebuilt.get("sync") is not None:
                raise TrainError("reconstructed composition added an unplanned main sync")
            rebuilt = {key: rebuilt[key] for key in ("head", "tree")}
            if rebuilt != {"head": plan["head"], "tree": plan["tree"]}:
                raise TrainObjectMissing(plan.get("id"), plan["head"],
                                         "reconstructed train differs from persisted intent")
        tree = plan_git._out(self.clone.path, "rev-parse", plan["head"] + "^{tree}")
        if tree != plan["tree"]:
            raise TrainError("train head does not contain the recorded tree")
        if resolutions._run(self.clone.path, "merge-base", "--is-ancestor",
                             plan["base"], plan["head"]).returncode:
            raise TrainError("train is not a descendant of its exact base")
        parents = (plan_git._out(self.clone.path, "rev-list", "--parents", "-n", "1", plan["head"])
                   or "").split()[1:]
        if any(receipt["head"] not in parents for receipt in receipts):
            raise TrainError("packet lost a qualified transport parent")
        if sync is not None and sync["sha"] not in parents:
            raise TrainError("packet lost its mechanical main parent")
        return branch, ref

    def _lease(self, plan, key, epoch, owner):
        branch, ref = self._validate(plan)
        url = land._origin(self.project) or self.project.repo
        lease_ref = self.project.lease_ref + branch
        if radar.lease_collides(self.project.lease_ref, branch):
            raise TrainError("lease namespace collides with target")
        mine = land.take_remote_lease(self.clone.path, url, lease_ref, key, epoch, owner)
        return branch, ref, url, lease_ref, mine

    def _read(self, url, ref):
        proc = resolutions._run(self.clone.path, "ls-remote", url, ref, timeout=FETCH_TIMEOUT)
        if proc.returncode:
            raise TrainError("cannot read remote train or target")
        rows = resolutions._text(proc).split()
        return rows[0] if rows else ""

    def published(self, plan):
        """#6978 : la tête que nomme la référence immuable du plan sur le dépôt
        distant, "" si elle est absente ; `TrainError` si elle est illisible."""
        # #10371 : le ménage ne retire un clone d'état que sous ce même verrou
        # de worktree ; la lecture distante le tient, donc les objets d'un
        # clone inactif ne sont pas supprimés sous elle.
        with self.clone.locked():
            self.materialize(plan, require_head=False)
            _branch, ref = self._validate(plan)
            return self._read(land._origin(self.project) or self.project.repo, ref)

    def remote_head(self, plan):
        """#11051 : la référence distante du plan comme `published`, sans
        `materialize` ni `_validate` : une tête absente du clone n'empêche pas
        de prouver qu'elle n'a jamais été poussée. `TrainError` si illisible."""
        self._guard(plan["target"])
        if plan["source"] != self.source:
            raise TrainError("plan source does not match repository")
        if not (plan.get("branch") or "").startswith("integration/train-"):
            raise TrainError("plan branch outside the train namespace")
        ref = "refs/heads/" + plan["branch"]
        plan_git.check_ref(ref, "train branch")
        with self.clone.locked():
            self.clone.ensure()
            return self._read(land._origin(self.project) or self.project.repo, ref)

    def publish(self, plan, *, key, epoch, owner, workflows):
        # Publication itself triggers push workflows. Reject a known stale
        # contract locally, before even updating the remote lease reference.
        # #10371 : le verrou de worktree couvre tout l'effet distant, comme
        # pour le ménage des clones d'état.
        with self.clone.locked():
            self.materialize(plan, require_head=False)
            self._validate(plan)
            train_ci.verify_local(self.clone.path, plan, workflows)
            branch, ref, url, lease_ref, mine = self._lease(plan, key, epoch, owner)
            if self._read(url, "refs/heads/" + branch) != plan["base"]:
                raise TrainError("target changed before train publication")
            old = self._read(url, ref)
            if old == plan["head"]:
                return
            if old:
                raise TrainError("immutable train ref already names another head")
            after = land.lease_commit(self.clone.path, key, epoch, owner, parent=mine)
            proc = resolutions._run(self.clone.path, "push", "--quiet", "--no-verify", "--atomic",
                                     "--force-with-lease=%s:" % ref,
                                     "--force-with-lease=%s:%s" % (lease_ref, mine), url,
                                     "%s:%s" % (plan["head"], ref), "%s:%s" % (after, lease_ref),
                                     timeout=FETCH_TIMEOUT)
            if proc.returncode:
                raise TrainError("atomic train publication refused")

    def retract(self, plan, *, key, epoch, owner):
        """#10823 : supprime la référence d'intégration d'un plan neutralisé.

        Sous le verrou de worktree et le bail distant, comme la publication :
        suppression atomique, refusée si la référence nomme une autre tête.
        Absente, rien à faire (réponse perdue d'une passe antérieure). Ni la
        tête ni la base ne sont matérialisées (B ameesh-cx2 sur 9c3341947596) :
        après une suppression interrompue, un clone neuf ne peut plus les
        lire, et la reprise doit pourtant conclure."""
        branch = self._guard(plan["target"])
        if not plan["branch"].startswith("integration/train-"):
            raise TrainError("retraction outside the train namespace")
        ref = "refs/heads/" + plan["branch"]
        plan_git.check_ref(ref, "train branch")
        with self.clone.locked():
            self.clone.ensure()
            url = land._origin(self.project) or self.project.repo
            lease_ref = self.project.lease_ref + branch
            if radar.lease_collides(self.project.lease_ref, branch):
                raise TrainError("lease namespace collides with target")
            mine = land.take_remote_lease(self.clone.path, url, lease_ref, key, epoch, owner)
            old = self._read(url, ref)
            if not old:
                return
            if old != plan["head"]:
                raise TrainError("train ref names another head: not retracted")
            after = land.lease_commit(self.clone.path, key, epoch, owner, parent=mine)
            proc = resolutions._run(self.clone.path, "push", "--quiet", "--no-verify", "--atomic",
                                     "--force-with-lease=%s:%s" % (ref, plan["head"]),
                                     "--force-with-lease=%s:%s" % (lease_ref, mine), url,
                                     ":%s" % ref, "%s:%s" % (after, lease_ref),
                                     timeout=FETCH_TIMEOUT)
            if proc.returncode:
                raise TrainError("atomic train ref retraction refused")

    def promote(self, plan, *, key, epoch, owner):
        # #10371 : même verrou que le ménage des clones d'état (voir `publish`).
        with self.clone.locked():
            branch, ref, url, lease_ref, mine = self._lease(plan, key, epoch, owner)
            if self._read(url, ref) != plan["head"]:
                raise TrainError("train ref moved before promotion")
            target_ref = "refs/heads/" + branch
            old = self._read(url, target_ref)
            if old == plan["head"]:
                return  # reconcile an acknowledged or lost response
            if old != plan["base"]:
                raise TrainError("target moved: complete CI and fire no longer cover this merge")
            after = land.lease_commit(self.clone.path, key, epoch, owner, parent=mine)
            proc = resolutions._run(self.clone.path, "push", "--quiet", "--no-verify", "--atomic",
                                     "--force-with-lease=%s:%s" % (target_ref, plan["base"]),
                                     "--force-with-lease=%s:%s" % (lease_ref, mine), url,
                                     "%s:%s" % (plan["head"], target_ref),
                                     "%s:%s" % (after, lease_ref), timeout=FETCH_TIMEOUT)
            if proc.returncode:
                raise TrainError("atomic train promotion refused; reconcile remote outcome")

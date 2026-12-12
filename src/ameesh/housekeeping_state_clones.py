# SPDX-License-Identifier: AGPL-3.0-only
"""#10371: regenerable state clones of the trains and of the radar.

`<state_dir>/trains/<digest>.clone`, `<state_dir>/trains/shadow/<digest>.clone`
and `<state_dir>/radar/<project>.clone` are private working clones of the
merge train and of the radar. They are caches, not the only copy of anything:

* `resolutions.Replayer.ensure()` recreates a missing clone (and resets an
  existing one) from the project's repository;
* a train's composition is rebuilt from the persisted intent
  (`integration_trains`) and compared with the recorded head and tree
  (`train_git.Repository._validate`); its published head is an immutable
  remote ref;
* a prepared resolution is pushed to the forge
  (`refs/ameesh/resolutions/...`, `resolutions`), so the radar clone holds
  no resolution of its own.

Until #10371 they were never reported nor removed, so they accumulated one
0.3-1 GiB clone per train digest (and per radar project). A clone is removed
only when ALL of this is proved:

* it is a direct child of one of the three state directories, named
  `*.clone`, and marked as a clone (`.git` is a directory); a linked
  worktree or a plain directory is kept;
* no activity for `CLONE_IDLE_S` (24 h) by the complete `scan_activity`
  walk, within the pass budget. The ctime and the mtimes of directories are
  not used: a plain read (`git status`) refreshes the index and creates a
  transient lock, and a `git merge-tree` read writes derived objects; every
  real write (checkout, commit, fetch) moves a worktree file, the index or a
  ref. The objects of `.git/objects` are therefore sized but not dated;
* no process of the user works inside it (`worktree_holders`, fail-closed),
  and its `<clone>.worktree.lock` is free: the pass takes that flock and
  keeps it through the removal, so a passage that holds it (radar, and train
  publication/promotion since #10371) either finished before, or waits and
  finds the clone gone (`Replayer.ensure` re-clones); any other process is
  caught by the holder check re-run under the lock just before the rename;
* the working tree is clean and readable, has no stash, no submodule, no
  other linked worktree and no ignored file outside the build artifacts
  (an ignored `.env` would go with it);
* no nested Git copy (a nested clone with its own work would go with it);
* the inventory is complete and the budget not spent (else nothing is
  removed and the reason is reported).

Everything else is reported with the reason and kept. The pass is a dry run
by default; a removal goes through the host lock and trash journal of
`build_artifacts`, exactly like an ad-hoc clone.
"""
from __future__ import annotations

import fcntl
import os
import stat
import time

from . import build_artifacts
from . import housekeeping as hk
from .housekeeping_discovery import _marker

#: inactivity (seconds) before a state clone is regenerated
CLONE_IDLE_S = 24 * 3600.0
#: bound of the state-clone inventory (same order as `housekeeping_clones`)
CLONE_LIMIT = 2000
#: never start a removal under this much remaining pass time
REMOVAL_MIN_S = 30.0

#: (source, path parts under the state directory) of the cache clones
ROOTS = (("train", ("trains",)),
         ("shadow", ("trains", "shadow")),
         ("radar", ("radar",)))


def _real(path: str) -> str:
    return hk._real(path)


def _inventory(root: str) -> tuple[list[str], bool, str]:
    """The `*.clone` directories directly under `root`: (paths, complete, why).

    Neither a symbolic link nor a file is a candidate; a clone is a real
    directory whose `.git` is a directory (`housekeeping_discovery._marker`).
    The listing is bounded; a bound reached is an incomplete inventory.
    """
    out: list[str] = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                if len(out) >= CLONE_LIMIT:
                    return out, False, "more than %d entries" % CLONE_LIMIT
                if not entry.name.endswith(".clone"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    return out, False, "unreadable entry: %s" % entry.path
                if stat.S_ISDIR(st.st_mode):
                    out.append(entry.path)
    except OSError as exc:
        return out, False, "root unreadable (%s)" % (exc.strerror or exc)
    return sorted(out), True, ""


def _lock_clone(path: str, *, create: bool):
    """`(state, handle)` of the clone's own worktree lock.

    `state` is `held` (the flock is ours), `free` (no lock file, or acquired),
    `busy` (another process holds it) or `unreadable` (a doubt). The caller
    releases `handle`. A dry run never creates the lock file."""
    lock_path = path + ".worktree.lock"
    try:
        handle = open(lock_path, "a+" if create else "r")
    except FileNotFoundError:
        return "free", None
    except OSError:
        return "unreadable", None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return "busy", None
    return "held", handle


def _saved_guards(path: str, *, rules, budget) -> str:
    """Why the clone still holds work or an unreadable state, empty if not.

    Everything `housekeeping._git_copy_work` proves for a clone except the
    refs rule: a train clone's local refs and detached HEAD are the engine's
    derived state (the persisted intent and the immutable remote train ref
    are the authority, `train_git.Repository._validate`), and a radar clone's
    prepared resolutions are pushed. Cleanliness, stash, submodules, linked
    worktrees and ignored files keep their full meaning.

    One `git status --ignored` read proves both the clean state and the
    ignored leftovers (the #2743 guard uses the same function); the pushed /
    integrated checks of `worktree_state` are irrelevant here and would run
    `git cherry` and `merge-tree` on a clone that is not a lot worktree.
    """
    gitdir = hk._git(["rev-parse", "--absolute-git-dir"], path, budget=budget)
    if gitdir is None or gitdir.returncode != 0 or not gitdir.stdout.strip():
        return "git metadata unreadable"
    gitdir = gitdir.stdout.strip()
    if os.path.exists(os.path.join(gitdir, "locked")):
        return "locked (git worktree lock)"
    submodules = hk.submodules(path, gitdir)
    if submodules:
        return "submodules (%s)" % submodules
    leftovers = hk.ignored_leftovers(path, rules, budget=budget)
    if leftovers is None:
        return "git status unreadable"
    if leftovers:
        return "%d file(s) modified, untracked or ignored outside build " \
               "artifacts (%s)" % (len(leftovers), leftovers[0])
    stash = hk._git(["rev-parse", "-q", "--verify", "refs/stash"], path,
                    budget=budget)
    if stash is None or stash.returncode not in (0, 1):
        return "stash unreadable"
    if stash.returncode == 0:
        return "has a stash"
    linked = hk._git(["worktree", "list", "--porcelain"], path, budget=budget)
    if linked is None or linked.returncode != 0:
        return "linked worktrees unreadable"
    if sum(line.startswith("worktree ") for line in linked.stdout.splitlines()) > 1:
        return "the clone has other linked worktrees"
    copies, doubt = hk._git_copies_report(path)
    if doubt:
        return "nested Git copies not fully inspected (%s)" % doubt
    nested = [copy for copy in copies if _real(copy) != _real(path)]
    if nested:
        return "nested Git copy (%s)" % nested[0]
    return ""

def _removal_check(path: str, *, rules, allow) -> str:
    """Re-run the cheap proofs right before the rename (under the clone lock).

    The activity walk is not repeated: a clone that was idle a moment ago is
    not made busy by waiting. The holder and Git checks are, so a process that
    came in after the plan stops the removal here. The removal budget bounds
    the deletion, not these few Git reads."""
    in_use, detail = hk.worktree_holders(path, allow=allow)
    if in_use:
        return detail
    return _saved_guards(path, rules=rules, budget=None)


def _remove(path: str, *, rules, allow, lock_path, journal_path,
            state_dir: str, budget) -> tuple[str, int, str]:
    """Remove one clone under the host lock and trash journal."""
    if not lock_path or not journal_path:
        return "garde", 0, "neither lock nor housekeeping journal"
    lock = build_artifacts._lock(lock_path)
    if lock is None:
        return "attend", 0, "another pass is deleting on the host"
    try:
        journal = build_artifacts.Journal(journal_path)
        seconds = build_artifacts.PASS_BUDGET_S if budget is None \
            else max(0.0, min(build_artifacts.PASS_BUDGET_S, float(budget)))
        removal_budget = build_artifacts.Budget(seconds)
        real = _real(path)
        ident = build_artifacts.identity(real)
        parent_id = build_artifacts.identity(os.path.dirname(real))
        avoid = build_artifacts._identities(
            [p for p in (_real(state_dir),) if p])
        if ident is None:
            return "garde", 0, "directory unreadable"
        try:
            done = build_artifacts.remove_worktree_dir(
                path, (real, ident), parent_id, journal=journal, avoid=avoid,
                budget=removal_budget,
                check=lambda: _removal_check(path, rules=rules, allow=allow),
                kind="clone")
        except (OSError, ValueError) as exc:
            return "garde", 0, "removal refused: %s" % exc
        freed = done["bytes"]
        more = done["left"][:3] + done["errors"][:3]
        if done["stopped"]:
            more.append("time budget reached")
        if more:
            return "partial", freed, "left in %s: %s" % (done["trash"], "; ".join(more))
        return "removed", freed, ""
    finally:
        lock.close()


def reap(cfg, *, dry_run: bool, now: float, lock_path: str | None = None,
         journal_path: str | None = None, rules=(), allow=(),
         protected=(), budget=None) -> tuple[list[dict], list[dict], list[str]]:
    """Report and remove the idle state clones: (entries, plan, skipped).

    `budget` is the pass slice (`housekeeping.PassBudget`): the activity
    walk, the Git proofs and the removals stop at its deadline, and an
    incomplete inventory or a spent budget removes nothing and says why.
    `protected` holds paths never removed (agent working directories and
    the managed roots); a clone whose path is one of them is kept."""
    if not cfg or not getattr(cfg, "state_dir", ""):
        return [], [], ["state clones: no state directory"]
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    state_dir = os.path.abspath(cfg.state_dir)
    protected_real = {_real(path) for path in protected or () if path}
    inspected = 0
    for source, parts in ROOTS:
        root = os.path.join(state_dir, *parts)
        if not os.path.isdir(root):
            continue
        if budget is not None and budget.expired():
            skipped.append("state clones: pass budget reached, nothing removed")
            return entries, plan, skipped
        paths, complete, why = _inventory(root)
        if not complete:
            skipped.append("state clones: %s inventory incomplete (%s); nothing "
                           "removed there" % (source, why))
            continue
        for path in paths:
            inspected += 1
            base = {"kind": "state-clone", "path": path, "agent": None, "lot": None,
                    "data": {"source": source}}
            if _real(path) in protected_real:
                detail = "protected path; kept"
                plan.append(dict(base, action="garde", detail=detail))
                continue
            if budget is not None and budget.expired():
                skipped.append("state clones: pass budget reached after %d clone(s), "
                               "nothing else removed" % inspected)
                return entries, plan, skipped
            if _marker(path) != "clone":
                detail = "not a Git clone; kept"
                plan.append(dict(base, action="garde", detail=detail))
                continue
            activity = hk.scan_activity(
                path, budget=budget, now=now, use_ctime=False,
                mtime_scope="files", mtime_skip=(".git/objects",))
            size = activity["bytes"]
            if not activity["complete"]:
                detail = "activity not verifiable (%s); kept" % activity["why"]
                plan.append(dict(base, action="garde", detail=detail))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            latest = activity["latest"]
            if latest is None:
                detail = "activity unreadable; kept"
                plan.append(dict(base, action="garde", detail=detail))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            if now - latest < CLONE_IDLE_S:
                detail = "active %s ago; kept" % hk.fmt_idle(now - latest)
                plan.append(dict(base, action="garde", detail=detail, bytes=size))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            in_use, holder = hk.worktree_holders(path, allow=allow)
            if in_use:
                detail = "%s; kept" % holder
                plan.append(dict(base, action="garde", detail=detail, bytes=size))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            saved = _saved_guards(path, rules=rules, budget=budget)
            if saved:
                detail = "%s; kept" % saved
                plan.append(dict(base, action="garde", detail=detail, bytes=size))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            lock_state, handle = _lock_clone(path, create=not dry_run)
            if lock_state == "busy":
                detail = "clone worktree lock held; kept"
                plan.append(dict(base, action="garde", detail=detail, bytes=size))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            if lock_state == "unreadable":
                detail = "clone worktree lock unreadable; kept"
                plan.append(dict(base, action="garde", detail=detail, bytes=size))
                if not dry_run:
                    entries.append(dict(base, action="signaled", detail=detail))
                continue
            try:
                detail = ("idle %s, clean, no holder, no dependent; %s"
                          % (hk.fmt_idle(now - latest), source))
                if dry_run:
                    plan.append(dict(base, action="retrait", detail=detail, bytes=size))
                    continue
                remaining = budget.remaining() if budget is not None else None
                if remaining is not None and remaining < REMOVAL_MIN_S:
                    detail = "pass budget too short for a removal; kept"
                    plan.append(dict(base, action="garde", detail=detail, bytes=size))
                    entries.append(dict(base, action="signaled", detail=detail))
                    continue
                outcome, freed, note = _remove(
                    path, rules=rules, allow=allow, lock_path=lock_path,
                    journal_path=journal_path, state_dir=state_dir,
                    budget=None if remaining is None else min(remaining,
                                                              build_artifacts.PASS_BUDGET_S))
                if outcome in ("removed", "partial"):
                    detail = "%s: %s" % (
                        detail, "removed (logged trash)" if outcome == "removed"
                        else "partly removed")
                    entries.append(dict(base, action=outcome, detail=detail,
                                        bytes=freed))
                    plan.append(dict(base, action="retrait", detail=detail,
                                     bytes=freed))
                else:
                    detail = "%s; %s" % (detail, note)
                    entries.append(dict(base, action="signaled", detail=detail))
                    plan.append(dict(base, action=outcome, detail=detail,
                                     bytes=size))
            finally:
                if handle is not None:
                    handle.close()
    return entries, plan, skipped

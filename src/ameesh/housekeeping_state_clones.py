# SPDX-License-Identifier: AGPL-3.0-only
"""#10371: regenerable state clones of the trains and of the radar.

`<state_dir>/trains/<digest>.clone`, `<state_dir>/trains/shadow/<digest>.clone`
and `<state_dir>/radar/<project>.clone` are private working clones of the
merge train and of the radar. They are meant to be caches, because:

* `resolutions.Replayer.ensure()` recreates a missing clone (and resets an
  existing one) from the project's repository;
* a train's composition is rebuilt from the persisted intent
  (`integration_trains`) and compared with the recorded head and tree
  (`train_git.Repository._validate`); its published head is an immutable
  remote ref;
* a prepared resolution is pushed to the forge
  (`refs/ameesh/resolutions/...`, `resolutions`); a local
  `refs/ameesh/candidates/*` draft is checked by the refs guard below, so a
  draft that is not on the forge keeps the clone.

A clone can still hold the only copy of a ref that origin no longer names.
The refs guard below therefore keeps it unless every local ref is proved
preserved off-host now.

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
* every local ref and a detached HEAD is proved preserved off-host right
  now (or the clone stays). The proof is the live origin, read again by
  `git ls-remote` (one bounded read per origin, cached for the pass) and
  only when that origin is a declared forge (`forge_hosts`, `github.com`
  by default; an SSH host must resolve to one through `ssh -G`). Any other
  origin is a doubt (#10377): a local path, `file://`, an IP address or a
  name of this machine would prove nothing off-host, and a name cannot be
  shown to be another machine without trusting a resolver: an
  object named exactly by a live origin ref, a commit reachable from one
  of the commits a live ref names and present in the clone (`git
  rev-list`), or a derived train commit whose parents are proved and whose
  tree is exactly a clean `git merge-tree --write-tree` of them (no manual
  edit, no hidden resolution; the proof of `ci._composition_chain`,
  #8156). The cached `refs/remotes/*` and the `refs/ameesh/*` fetch refs
  (`merge_queue.fetch_fresh`, `train_git.materialize`,
  `land.fresh_target`, `land.remote_lease`) are **not** proof on their
  own: the remote branch they were fetched from may have been deleted or
  force-pushed since, leaving its commit only in this clone. A fetch cache
  is therefore a subject like any other local ref; an unproved ref keeps
  the clone, named;
* the inventory is complete and the budget not spent (else nothing is
  removed and the reason is reported).

Everything else is reported with the reason and kept. The pass is a dry run
by default; a removal goes through the host lock and trash journal of
`build_artifacts`, exactly like an ad-hoc clone.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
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

#: bound of one origin ref listing; above it the listing is a doubt
ORIGIN_REF_LIMIT = 50_000
#: delay of one origin listing; a silent forge keeps the clone
ORIGIN_TIMEOUT_S = 10.0
#: depth of a derived-commit chain; deeper is a doubt
DERIVED_DEPTH = 64
#: a full commit id
_SHA = re.compile(r"\A[0-9a-f]{40,64}\Z")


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
    # The same lock file as `resolutions._clone_lock`, which keys it on the
    # real path: a state directory behind a symbolic link must not split the
    # exclusion between the radar and this pass (auditeur N, #10371).
    lock_path = _real(path) + ".worktree.lock"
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


def _git_input(args: list[str], path: str, text: str, *, budget):
    """`hk._git` with standard input (the origin ids of one `rev-list` read).

    `rev-list --stdin` avoids one argument per live origin ref: a busy forge
    advertises more ids than a command line can carry. None when Git cannot
    run or the budget is spent."""
    timeout = hk.GIT_TIMEOUT
    if budget is not None:
        timeout = budget.timeout(timeout)
        if timeout <= 0.0:
            return None
    try:
        return subprocess.run(["git", "-C", path, *args], input=text,
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _local_refs(path: str, budget) -> list[tuple[str, str, str]] | None:
    """`(refname, object, commit)` of every local ref and of a detached HEAD.

    `refs/remotes/*` is a subject like any other local ref (cx2 #10371): a
    branch deleted or force-pushed on the forge may survive only in this
    cached ref, so it is proved or it keeps the clone. `commit` is empty for
    an object that is not a commit (a tag whose peeled commit is unreadable,
    a tree): its ref cannot be proved by reachability and the caller keeps
    the clone. None when Git cannot list them."""
    proc = hk._git(["for-each-ref",
                    "--format=%(refname) %(objectname) %(objecttype) %(*objectname)"],
                   path, budget=budget)
    if proc is None or proc.returncode != 0:
        return None
    rows: list[tuple[str, str, str]] = []
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) < 3 or not _SHA.match(fields[1]):
            return None
        ref, obj, kind = fields[0], fields[1], fields[2]
        commit = obj if kind == "commit" else (fields[3] if len(fields) > 3 else "")
        if not ref.startswith("refs/"):
            return None
        rows.append((ref, obj, commit if _SHA.match(commit) else ""))
    head = hk._git(["rev-parse", "--verify", "HEAD"], path, budget=budget)
    branch = hk._git(["symbolic-ref", "-q", "HEAD"], path, budget=budget)
    if head is None or branch is None or branch.returncode not in (0, 1):
        return None
    if branch.returncode == 0:
        return rows if head.returncode == 0 else None
    sha = head.stdout.strip() if head.returncode == 0 else ""
    if not _SHA.match(sha):
        return None
    rows.append(("HEAD", sha, sha))
    return rows


def _reachable(path: str, origin, budget) -> set | None:
    """The commits reachable from the ids a live origin names now, or None.

    `origin` is the `git ls-remote` id set of the pass (a superset that also
    names tag objects, trees and objects the clone does not have);
    `--ignore-missing` drops the ids absent from the clone and the ones that
    are not commits. The base is the live listing, never a cached
    remote-tracking ref: a branch deleted or force-pushed after the last
    fetch no longer preserves the commits only it named (module docstring).
    """
    if budget is not None and budget.expired():
        return None
    if not origin:
        return set()
    proc = _git_input(["rev-list", "--ignore-missing", "--stdin"], path,
                      "".join("%s\n" % sha for sha in sorted(origin)),
                      budget=budget)
    if proc is None or proc.returncode != 0:
        return None
    return set(proc.stdout.split())


def _json_body(message: str) -> dict | None:
    """The JSON object a train commit carries under its subject line."""
    body = "\n".join(message.splitlines()[1:]).strip()
    if not body:
        return None
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _derived(path: str, sha: str, reachable, memo: dict, budget,
             depth: int = 0) -> bool:
    """True when `sha` is a train commit derived from proved parents.

    A train intermediate, a main sync and a `land.merge` commit are clean
    merges written by the train, never a hand resolution: their tree is
    exactly `git merge-tree --write-tree` of the two parents they name, and
    every parent is itself preserved (reachable or derived). This is the
    proof `ci._composition_chain` (#8156) already uses for a carrier: no
    manual edit, no hidden resolution. Anything else is a doubt."""
    if not sha or depth > DERIVED_DEPTH or not _SHA.match(sha):
        return False
    if sha in memo:
        return memo[sha]
    memo[sha] = False                 # a cycle is never a proof
    proc = hk._git(["cat-file", "commit", sha], path, budget=budget)
    if proc is None or proc.returncode != 0:
        return False
    header, _, message = proc.stdout.partition("\n\n")
    tree, parents = "", []
    for line in header.splitlines():
        if line.startswith("tree ") and _SHA.match(line[5:].strip()):
            tree = line[5:].strip()
        elif line.startswith("parent "):
            parent = line[7:].strip()
            if not _SHA.match(parent):
                return False
            parents.append(parent)
    if not tree or not parents:
        return False
    subject = message.splitlines()[0] if message else ""
    base = frozen = ""
    if subject in ("Train intermediate", "Train main sync"):
        body = _json_body(message)
        if body is None:
            return False
        base = body.get("base") if isinstance(body.get("base"), str) else ""
        if subject == "Train main sync":
            frozen = body.get("sha") if isinstance(body.get("sha"), str) else ""
        else:
            admission = body.get("admission")
            values = admission if isinstance(admission, list) else [admission]
            frozen = next((value for value in values
                           if isinstance(value, str) and value in parents), "")
    elif subject.startswith("Merge #") and len(parents) == 2:
        base, frozen = parents
    if not base or not frozen or base == frozen \
            or base not in parents or frozen not in parents:
        return False
    merged = hk._git(["merge-tree", "--write-tree", base, frozen], path,
                     budget=budget)
    if merged is None or merged.returncode != 0 or not merged.stdout.strip():
        return False
    if merged.stdout.splitlines()[0].strip() != tree:
        return False
    if not all(parent in reachable
               or _derived(path, parent, reachable, memo, budget, depth + 1)
               for parent in parents):
        return False
    memo[sha] = True
    return True


#: an URL with a scheme (`https://host/...`), its host captured
_SCHEME_URL = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)")
#: the scp-like form `[user@]host:path` (no slash before the colon, as Git)
_SCP_URL = re.compile(r"^(?:[^@/]+@)?([^:/\[\]]+):")
#: the transports that reach another machine
_NETWORK_SCHEMES = {"https", "http", "ssh", "git", "git+ssh", "ssh+git"}
_SSH_SCHEMES = {"ssh", "git+ssh", "ssh+git"}
#: forges trusted when the configuration names none (`Config.forge_hosts`)
DEFAULT_FORGES = ("github.com",)
SSH_RESOLVE_TIMEOUT_S = 5.0


def _ssh_hostname(host: str) -> str | None:
    """The host `ssh` really connects to for `host` (`HostName` of the SSH
    configuration, aliases applied), or None if unreadable. `ssh -G` reads
    the configuration only, it opens no connection."""
    if host.startswith("-"):
        return None
    try:
        proc = subprocess.run(["ssh", "-G", host], capture_output=True, text=True,
                              timeout=SSH_RESOLVE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key.lower() == "hostname" and value.strip():
            return value.strip().lower().rstrip(".")
    return None


def _off_host(url: str, forges=DEFAULT_FORGES) -> bool:
    """True when `url` reaches a declared forge, another machine (#10377).

    Only a forge of `forges` (`Config.forge_hosts`) proves off-host: a local
    path, a `file://` URL, a foreign transport (`ext::`, a remote helper), an
    IP address or any other name is a doubt. A name or an address may be
    this machine under another form (a network address of the host, a DNS or
    SSH alias, ameesh-cx2 on #10377) and the clone of a train whose origin
    is a repository of the host (an observed
    `origin=/home/ameesh/work/ameesh-train`) would otherwise be removed on
    the word of another copy on the same disk. An SSH transport goes where
    the SSH configuration sends it: its resolved `HostName` must be a forge
    too. Doubt keeps the clone."""
    match = _SCHEME_URL.match(url)
    if match:
        scheme = match.group(1).lower()
        if scheme not in _NETWORK_SCHEMES:
            return False
        ssh = scheme in _SSH_SCHEMES
        host = match.group(2).rsplit("@", 1)[-1]
        if host.startswith("["):
            return False  # an IP address literal
        host = host.split(":", 1)[0]
    else:
        # `<transport>::<address>` is a remote helper, not a network host
        match = None if "::" in url else _SCP_URL.match(url)
        if not match:
            return False
        ssh, host = True, match.group(1)
    trusted = {str(f).strip().lower().rstrip(".") for f in forges or () if str(f).strip()}
    host = host.lower().rstrip(".")
    if host not in trusted:
        return False
    return not ssh or _ssh_hostname(host) in trusted


def _origin_url(path: str, budget) -> str | None:
    """The fetch URL of origin as Git resolves it (`insteadOf` applied)."""
    remote = hk._git(["remote", "get-url", "origin"], path, budget=budget)
    if remote is None or remote.returncode != 0 or not remote.stdout.strip():
        return None
    return remote.stdout.strip()


def _origin_refs(path: str, url: str, cache: dict, budget) -> set | None:
    """Every object id a live origin names right now, or None if unreadable.

    One `git ls-remote` per origin URL and pass (`cache`); a bound refuses an
    unreasonable listing, and a silent or unreadable forge is a doubt: the
    caller then keeps the clone. The listing is both the exact-name proof and
    the only base of the reachability proof; a cached remote-tracking ref is
    never one (module docstring). `url` is off-host (`_off_host`)."""
    if url in cache:
        return cache[url]
    if budget is not None and budget.expired():
        cache[url] = None
        return None
    proc = hk._git(["ls-remote", "origin"], path,
                   timeout=ORIGIN_TIMEOUT_S, budget=budget)
    if proc is None or proc.returncode != 0:
        cache[url] = None
        return None
    lines = proc.stdout.splitlines()
    if len(lines) > ORIGIN_REF_LIMIT:
        cache[url] = None
        return None
    refs = set()
    for line in lines:
        parts = line.split("\t")
        if len(parts) != 2 or not _SHA.match(parts[0].strip()):
            cache[url] = None
            return None
        refs.add(parts[0].strip())
    cache[url] = refs
    return refs


def _refs_guards(path: str, *, budget, remote: dict,
                 forges=DEFAULT_FORGES) -> str:
    """Why a local ref is not proved preserved off-host, empty when all are.

    No local ref is exempt, including the fetch caches and the
    `refs/remotes/*` copies: the branch a cache was fetched from may have
    been deleted or force-pushed since, and the stale copy may then be the
    last one naming its commit. Every ref and a detached HEAD needs one of
    three proofs: reachable from a commit a live origin ref names now (the
    commit survives there), named exactly by a live origin ref (a branch
    tip, an annotated tag object), or a derived train commit whose parents
    are proved (module docstring). The first unproved ref is the reason; the
    clone stays."""
    rows = _local_refs(path, budget)
    if rows is None:
        return "local refs unreadable"
    if not rows:
        return ""
    url = _origin_url(path, budget)
    if url is not None and not _off_host(url, forges):
        ref, obj, _commit = rows[0]
        return ("local ref %s (%s) not proved off-host (origin %s is not a "
                "declared forge)" % (ref, obj[:12], url))
    origin = None if url is None else _origin_refs(path, url, remote, budget)
    if origin is None:
        ref, obj, _commit = rows[0]
        return "local ref %s (%s) not proved on origin (origin unreadable)" % (
            ref, obj[:12])
    reachable = _reachable(path, origin, budget)
    if reachable is None:
        return "commit graph not verifiable (git rev-list)"
    memo: dict = {}
    for ref, obj, commit in rows:
        # A tag names its own object (the message and signature of an
        # annotated tag); only the live origin proves that object survived,
        # never a branch that happens to point to the same commit.
        if ref.startswith("refs/tags/"):
            if obj not in origin:
                return "local ref %s (%s) not proved on origin" % (ref, obj[:12])
            continue
        if commit and (commit in reachable
                       or _derived(path, commit, reachable, memo, budget)):
            continue
        if obj in origin:
            continue
        return "local ref %s (%s) not proved on origin" % (ref, obj[:12])
    return ""


def _saved_guards(path: str, *, rules, budget, remote: dict,
                  forges=DEFAULT_FORGES) -> str:
    """Why the clone still holds work or an unreadable state, empty if not.

    Everything `housekeeping._git_copy_work` proves for a clone, plus the
    refs rule of #10371 (`_refs_guards`): a local ref or a detached HEAD that
    neither came from the forge nor is a mechanically derived train commit is
    a doubt and keeps the clone. Cleanliness, stash, submodules, linked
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
    refs = _refs_guards(path, budget=budget, remote=remote, forges=forges)
    if refs:
        return refs
    return ""

def _removal_check(path: str, *, rules, allow, forges=DEFAULT_FORGES) -> str:
    """Re-run the cheap proofs right before the rename (under the clone lock).

    The activity walk is not repeated: a clone that was idle a moment ago is
    not made busy by waiting. The holder and Git checks are, so a process that
    came in after the plan stops the removal here. The removal budget bounds
    the deletion, not these few Git reads."""
    in_use, detail = hk.worktree_holders(path, allow=allow)
    if in_use:
        return detail
    # A fresh origin cache: the proof is re-read under the lock, never reused
    # from the plan.
    return _saved_guards(path, rules=rules, budget=None, remote={},
                         forges=forges)


def _remove(path: str, *, rules, allow, lock_path, journal_path,
            state_dir: str, budget, forges=DEFAULT_FORGES) -> tuple[str, int, str]:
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
                check=lambda: _removal_check(path, rules=rules, allow=allow,
                                             forges=forges),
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
    walk, the Git proofs (including one `git ls-remote` per origin, cached
    for the pass) and the removals stop at its deadline, and an incomplete
    inventory or a spent budget removes nothing and says why. `protected`
    holds paths never removed (agent working directories and the managed
    roots); a clone whose path is one of them is kept."""
    if not cfg or not getattr(cfg, "state_dir", ""):
        return [], [], ["state clones: no state directory"]
    entries: list[dict] = []
    plan: list[dict] = []
    skipped: list[str] = []
    state_dir = os.path.abspath(cfg.state_dir)
    protected_real = {_real(path) for path in protected or () if path}
    # one `git ls-remote` per origin URL for the whole pass (the train clones
    # of a project share it); a failed listing is cached as a doubt
    remote: dict = {}
    forges = tuple(getattr(cfg, "forge_hosts", None) or DEFAULT_FORGES)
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
            saved = _saved_guards(path, rules=rules, budget=budget,
                                  remote=remote, forges=forges)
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
                                                              build_artifacts.PASS_BUDGET_S),
                    forges=forges)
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

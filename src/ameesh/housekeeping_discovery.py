# SPDX-License-Identifier: AGPL-3.0-only
"""#2180: find work copies outside the before/after window of a turn.

Only linked worktrees of a local agent's repository enter the existing
cleanup lifecycle. Main checkouts, unknown repositories and plain folders
are reported. Ad-hoc clones are left to `housekeeping_clones` (#2743),
which attributes them to a lot and reports or removes them under its own
guards; this module does not report them twice. Discovery itself never
removes anything or revives old lot metadata: a reused path gets a fresh
registration and age guard.
"""
from __future__ import annotations

import hashlib
import os
import stat
import time

from . import housekeeping as hk
from . import storage

DISCOVERY_LIMIT = 2000
DISCOVERY_BUDGET_S = 30.0


def _marker(path: str) -> str:
    """Inspect only the directory and its marker, without following links."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode) or os.path.realpath(path) != path:
            return "unsafe"
        mode = os.lstat(os.path.join(path, ".git")).st_mode
    except FileNotFoundError:
        return "plain"
    except OSError:
        return "unsafe"
    if stat.S_ISREG(mode):
        return "linked"
    return "clone" if stat.S_ISDIR(mode) else "unsafe"


def _deploy_snapshot(path: str) -> bool:
    """#10260 : l'instantané `snap-<sha8>` que `staging.sh` extrait sur une VM.

    Le dossier ne porte aucun marqueur Git : sans cette preuve il restait
    « directory without a Git marker; never removed automatically » et
    s'accumulait (161 dossiers, 5,24 Go sur ameesh-agents-2 le 11/12).
    Reconnu par son nom exact et, pour les instantanés écrits depuis #10260,
    par `.ameesh-snapshot` ; les anciens par l'arbre `git archive` (deux
    fichiers du paquet, aucun `.git`). Ce n'est qu'un signalement : le retrait
    appartient à la séquence de staging qui les crée.
    """
    name = os.path.basename(path)
    if len(name) != 13 or not name.startswith("snap-") \
            or any(c not in "0123456789abcdef" for c in name[5:]):
        return False
    if os.path.lexists(os.path.join(path, ".git")):
        return False
    marker = os.path.join(path, ".ameesh-snapshot")
    if os.path.isfile(marker) and not os.path.islink(marker):
        return True
    return os.path.isfile(os.path.join(path, "src", "ameesh", "__init__.py")) \
        and os.path.isfile(os.path.join(path, "src", "ameesh", "db.py"))


def _directory_size(path: str, *, seconds: float = 0.05, limit: int = 2000):
    """Count allocated bytes without following links; flag a partial reading."""
    deadline = time.monotonic() + seconds
    try:
        device = os.lstat(path).st_dev
        total, count, pending, seen = 0, 0, [path], set()
        while pending:
            if time.monotonic() >= deadline:
                return total, False
            with os.scandir(pending.pop()) as children:
                for child in children:
                    count += 1
                    if count > limit or time.monotonic() >= deadline:
                        return total, False
                    st = child.stat(follow_symlinks=False)
                    identity = (st.st_dev, st.st_ino)
                    if identity not in seen:
                        total += st.st_blocks * 512
                        seen.add(identity)
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev != device:
                            return total, False
                        pending.append(child.path)
        return total, True
    except OSError:
        return 0, False


def _git_inventory(path: str, *, budget=None, deadline=None) -> dict:
    """Read an unknown worktree without registering or authorizing its removal.

    Remote-tracking refs are a local snapshot, not proof of the server state.
    Missing or incomplete Git readings remain explicitly unknown.
    """
    result = {"repository": None, "branch": None, "head": None,
              "unpushed_commits": None, "git_complete": False,
              "remote_refs_source": "local snapshot"}
    commands = (
        ("repository", ["rev-parse", "--path-format=absolute", "--git-common-dir"]),
        ("head", ["rev-parse", "--verify", "HEAD"]),
        ("branch", ["symbolic-ref", "-q", "--short", "HEAD"]),
        ("unpushed_commits", ["rev-list", "--max-count=1001", "HEAD", "--not", "--remotes"]),
    )
    for key, args in commands:
        remaining = 0.5 if deadline is None else min(0.5, deadline - time.monotonic())
        if remaining <= 0:
            return result
        proc = hk._git(args, path, timeout=remaining, budget=budget)
        if proc is None or (proc.returncode != 0 and not (key == "branch" and proc.returncode == 1)):
            return result
        value = proc.stdout.strip()
        if key == "unpushed_commits":
            commits = value.splitlines() if value else []
            if len(commits) > 1000:
                result["unpushed_commits_truncated"] = True
                commits = commits[:1000]
            result[key] = commits
        else:
            result[key] = value or None
    result["git_complete"] = True
    return result


def _attribution(db, path: str, branch: str, agents: dict, witness: str):
    nested = [(name, cwd) for name, cwd in agents.items()
              if hk._under(path, hk._real(cwd))]
    if nested:
        nearest = max(len(hk._real(cwd)) for _name, cwd in nested)
        owners = [name for name, cwd in nested if len(hk._real(cwd)) == nearest]
        if len(owners) == 1:
            name = owners[0]
            return name, hk.lot_of_worktree(db, name, path, branch, agents=agents)
        return witness, None
    # #3266: the folder may name an agent (`nexlink-<agent>-<lot>`, `.wt<lot>`)
    # and its lot. The named agent stays the owner (#3266 relecture): a lot
    # assigned elsewhere is not attributed to it. The lot is proved only when
    # branch and folder name exactly one, assigned to that owner; several
    # named lots are a doubt — the pass verifies every candidate before a
    # removal (`wt-432-433` must not follow #433 alone).
    owner, named = hk.worktree_named_lots(path, agents)
    if owner:
        if owner not in agents:
            return witness, None
        branch_owner = hk.branch_agent(branch, agents) or owner
        idents = list(dict.fromkeys(hk.cited_lots(branch, agent=branch_owner) + named))
        if len(idents) == 1:
            row = storage.of(db).work.get(idents[0])
            if row and row.get("assignee") == owner:
                return owner, str(idents[0])
        return owner, None
    candidates = hk.cited_lots(branch)
    if not candidates:
        for name in agents:
            ident = hk.named_lot(os.path.basename(path), name)
            if ident is not None:
                candidates.append(ident)
                witness = name
    for ident in candidates:
        row = storage.of(db).work.get(ident)
        if row and row.get("assignee") in agents:
            return row["assignee"], str(ident)
    return witness, None


def discover(db, host: str, agents: dict, roots, *, dry_run: bool,
             budget=None, inventory_only: bool = False) -> dict:
    """Bounded, shallow inventory; dry run performs no registration or log.

    `agents` contains only this host's registered working directories.
    `roots` comes from its Host card, never from a guess about HOME. Git
    lists each known repository once, including siblings outside the roots.
    `inventory_only` reports root entries without enumerating repositories or
    registering worktrees; it is suitable for the frequent runner pass.
    `budget` (#3802), a `housekeeping.PassBudget`: the inventory stops at its
    next step when the pass budget is spent.
    """
    entries, plan, skipped = [], [], []
    deadline = time.monotonic() + DISCOVERY_BUDGET_S
    seen, candidates = set(), {}
    inspected = 0
    store = storage.of(db).housekeeping
    # Frequent inventories must not add the same warning on every pass.
    # The plan still shows all current findings; the journal refreshes daily.
    recent = {}
    # A dry run must use the same observation history as an applied pass:
    # reading the journal has no side effects and is needed to show the true
    # age of a previously signaled entry.
    if hasattr(store, "latest_by_path"):
        recent = {row["path"]: row for row in store.latest_by_path(
            host, "workcopy", only_paths_with=("signaled",))}

    def exhausted():
        return (inspected >= DISCOVERY_LIMIT or time.monotonic() >= deadline
                or (budget is not None and budget.expired()))

    def signal(path, detail, **metadata):
        agent = metadata.pop("agent", None)
        previous = recent.get(path) or {}
        prior_data = previous.get("data") or {}
        try:
            st = os.lstat(path)
            identity = [st.st_dev, st.st_ino]
        except OSError:
            identity = None
        same = bool(identity and prior_data.get("identity") == identity
                    and previous.get("action") == "signaled")
        now = time.time()
        data = dict(metadata.pop("data", {}) or {})
        data.update(identity=identity, first_seen=(prior_data.get("first_seen") if same else now))
        if same and prior_data.get("notice_agent") == agent:
            data.update(notice_agent=agent, notice_at=prior_data.get("notice_at"),
                        notice_id=prior_data.get("notice_id"))
        line = dict(kind="workcopy", path=path, agent=agent, lot=None, detail=detail,
                    data=data, **metadata)
        plan.append(dict(line, action="garde"))
        if not dry_run and (not same or previous.get("detail") != detail
                            or now - float(previous.get("at_ts") or 0) >= 24 * 3600):
            entries.append(dict(line, action="signaled"))

    for name, cwd in (() if inventory_only else sorted(agents.items())):
        if exhausted():
            break
        cwd = hk._expand(cwd)
        if cwd in seen or _marker(cwd) not in ("clone", "linked"):
            continue
        listed = hk.list_worktrees(cwd, budget=budget)
        inspected += 1
        if not listed:
            continue
        repo = hk.common_dir(cwd, budget=budget)
        if not repo:
            continue
        for index, row in enumerate(listed):
            path = row["path"]
            seen.add(path)
            if index and not row.get("bare"):
                candidates[path] = (row, repo, name)

    protected = {hk._real(cwd) for cwd in agents.values()}
    tracked = {row["path"] for row in store.worktrees(host, ("active", "kept"), None)}
    remaining = [item for item in sorted(candidates.items())
                 if item[0] not in protected and item[0] not in tracked]
    for path, (row, repo, witness) in remaining[:DISCOVERY_LIMIT]:
        # #3802 B2 : le budget du passage peut être épuisé depuis
        # l'inventaire ; `_git` rendrait alors None et le doute se lirait à
        # tort « no longer matches its repository » pour chaque candidat.
        if exhausted():
            break
        if _marker(path) != "linked" or not hk.same_repository(path, repo,
                                                                budget=budget):
            signal(path, "linked worktree no longer matches its repository; kept")
            continue
        # A checkout or recreation can happen after the repository listing.
        # Attribute the current branch, never the old snapshot's lot.
        head = hk._git(["rev-parse", "--verify", "HEAD"], path, budget=budget)
        branch = hk._git(["symbolic-ref", "-q", "--short", "HEAD"], path,
                         budget=budget)
        if head is None or head.returncode != 0 or branch is None \
                or branch.returncode not in (0, 1):
            signal(path, "current worktree references unreadable; kept")
            continue
        branch_name = branch.stdout.strip() if branch.returncode == 0 else ""
        agent, lot = _attribution(db, path, branch_name, agents, witness)
        detail = ("discovered linked worktree; fresh age guard and normal cleanup checks"
                  if lot else "%s: discovered linked worktree; normal orphan checks"
                  % hk.UNATTRIBUTED)
        # Report the same inventory for adoptable worktrees as for unknown
        # repositories; adoption itself still uses the checked values above.
        size, complete = _directory_size(path)
        git_data = _git_inventory(path, budget=budget, deadline=deadline)
        try:
            modified_ts = os.lstat(path).st_mtime
        except OSError:
            modified_ts = None
        git_data.update(modified_ts=modified_ts, size_complete=complete)
        line = dict(kind="worktree", path=path, agent=agent, lot=lot, detail=detail,
                    bytes=size if complete else None, modified_ts=modified_ts, data=git_data)
        plan.append(dict(line, action="register"))
        if dry_run:
            continue
        fresh = store.register_worktree(host=host, path=path, repo=repo, agent=agent,
            lot=lot, turn_id=None, branch=branch_name, head=head.stdout.strip())
        if fresh is not None:
            store.set_worktree_status(fresh["id"], "active", detail)
            entries.append(dict(line, action="registered"))

    # Reporting comes after adoption so a large container directory cannot
    # starve registration. Never recurse through source trees or links.
    for root in sorted(set(roots)):
        root = hk._expand(root)
        if exhausted():
            break
        if _marker(root) != "plain" or not os.path.isdir(root):
            continue
        try:
            with os.scandir(root) as children:
                for child in sorted(children, key=lambda entry: entry.name):
                    if exhausted():
                        break
                    inspected += 1
                    path = child.path
                    # A name is a clue, not proof of who created the entry.
                    # Expose it for follow-up; it must never authorize removal.
                    named_agent, _ = hk.worktree_named_lots(path, agents)
                    attribution = {"agent": named_agent or None}
                    if not child.is_dir(follow_symlinks=False):
                        try:
                            st = child.stat(follow_symlinks=False)
                        except OSError:
                            signal(path, "entry unreadable; kept")
                            continue
                        if stat.S_ISREG(st.st_mode):
                            signal(path, "file outside a registered worktree; kept",
                                   bytes=st.st_size, modified_ts=st.st_mtime,
                                   data={"modified_ts": st.st_mtime, "size_complete": True,
                                         "agent_source": "name" if named_agent else None},
                                   **attribution)
                        else:
                            signal(path, "non-regular entry outside a registered worktree; kept",
                                   bytes=st.st_size, modified_ts=st.st_mtime,
                                   data={"modified_ts": st.st_mtime, "size_complete": True})
                        continue
                    if path in protected or path in candidates or path in tracked:
                        continue
                    kind = _marker(path)
                    if kind == "clone":
                        # The deep clone pass owns removal and the full report.
                        # It does not run on frequent inventories, which must
                        # nevertheless show a newly created top-level clone.
                        if inventory_only:
                            try:
                                modified_ts = child.stat(follow_symlinks=False).st_mtime
                            except OSError:
                                modified_ts = None
                            size, complete = _directory_size(path)
                            git_data = _git_inventory(path, budget=budget, deadline=deadline)
                            git_data.update(modified_ts=modified_ts, size_complete=complete,
                                            agent_source="name" if named_agent else None)
                            signal(path, "clone outside a registered worktree; kept",
                                   bytes=size if complete else None, modified_ts=modified_ts,
                                   data=git_data, **attribution)
                        continue
                    elif kind == "plain":
                        try:
                            modified_ts = child.stat(follow_symlinks=False).st_mtime
                        except OSError:
                            signal(path, "directory metadata unreadable; kept")
                        else:
                            # Limit each size reading so one large scratch tree cannot
                            # consume the worktree phase; incomplete readings are
                            # explicitly marked as such.
                            size, complete = _directory_size(path)
                            snapshot = _deploy_snapshot(path)
                            detail = ("deploy snapshot (staging.sh): a later sequence "
                                      "removes it after 24 h" if snapshot else
                                      "directory without a Git marker; kept pending recovery checks")
                            signal(path, detail,
                                   bytes=size if complete else None, modified_ts=modified_ts,
                                   data={"modified_ts": modified_ts, "size_complete": complete,
                                         "agent_source": "name" if named_agent else None,
                                         "deploy_snapshot": snapshot},
                                   **attribution)
                    elif kind == "linked":
                        try:
                            modified_ts = child.stat(follow_symlinks=False).st_mtime
                        except OSError:
                            modified_ts = None
                        size, complete = _directory_size(path)
                        git_data = _git_inventory(path, budget=budget, deadline=deadline)
                        git_data.update(modified_ts=modified_ts, size_complete=complete,
                                        agent_source="name" if named_agent else None)
                        # A linked tree may belong to a repository outside the
                        # local agents' own checkouts. Adopt it only if Git's
                        # worktree list proves this exact path and the common
                        # directory still matches; normal lot and activity
                        # guards then apply, starting with a fresh age.
                        repo = git_data.get("repository")
                        if not inventory_only and named_agent and git_data.get("git_complete") \
                                and repo and not exhausted():
                            listed = hk.list_worktrees(path, budget=budget)
                            if any(hk._real(item.get("path") or "") == hk._real(path)
                                   and not item.get("bare") for item in listed) \
                                    and hk.same_repository(path, repo, budget=budget):
                                agent, lot = _attribution(db, path, git_data.get("branch") or "",
                                                          agents, named_agent)
                                line = dict(kind="worktree", path=path, agent=agent, lot=lot,
                                            detail="discovered linked worktree in another repository; fresh age guard",
                                            bytes=size if complete else None, modified_ts=modified_ts,
                                            data=git_data)
                                plan.append(dict(line, action="register"))
                                if not dry_run:
                                    fresh = store.register_worktree(
                                        host=host, path=path, repo=repo, agent=agent, lot=lot,
                                        turn_id=None, branch=git_data.get("branch") or "",
                                        head=git_data["head"])
                                    if fresh is not None:
                                        store.set_worktree_status(fresh["id"], "active", line["detail"])
                                        entries.append(dict(line, action="registered"))
                                continue
                        signal(path, "linked worktree outside the known local repositories; kept",
                               bytes=size if complete else None, modified_ts=modified_ts,
                               data=git_data, **attribution)
                    else:
                        signal(path, "unreadable directory or symbolic Git marker; kept")
        except OSError:
            skipped.append("work copy discovery: root unreadable (%s)" % root)
    if exhausted() or len(remaining) > DISCOVERY_LIMIT:
        skipped.append("work copy discovery: bounded inventory incomplete")
    return {"entries": entries, "plan": plan, "skipped": skipped}


def notify_workcopies(db, host: str, report: dict, *, now: float, dry_run: bool,
                      budget=None) -> None:
    """Inform named agents of newly discovered loose entries in bounded batches.

    A name is only a clue, which the message makes explicit. A successful
    notice is journaled with the entry identity; an unreadable mailbox leaves
    the entry unnotified and cannot start its recovery delay.
    """
    if dry_run:
        return
    from . import mail

    grouped = {}
    for row in report["plan"]:
        data = row.get("data") or {}
        agent = row.get("agent")
        if (row.get("kind") != "workcopy" or not agent or not data.get("identity")
                or data.get("agent_source") != "name" or data.get("notice_id")):
            continue
        grouped.setdefault(agent, []).append(row)
    for agent, rows in sorted(grouped.items()):
        if budget is not None and budget.expired():
            report["skipped"].append("workcopy notices: pass budget reached")
            break
        rows = rows[:50]
        paths = "\n".join("- " + row["path"] for row in rows)
        body = ("Le ménage a repéré sur %s des entrées dont le nom vous cite. "
                "Cette attribution est indicative. Vérifiez-les et placez le travail "
                "à conserver dans un worktree enregistré ; le ménage pourra récupérer "
                "les entrées éligibles après 24 h.\n\n%s" % (host, paths))
        identity = repr([(row["path"], row["data"]["identity"],
                          row["data"]["first_seen"]) for row in rows])
        key = "workcopy-" + hashlib.sha256((host + agent + identity).encode()).hexdigest()
        try:
            notice_id = mail.send(db, "ameesh", agent, body, host=host,
                                  kind="notify", idempotency_key=key)
            if not notice_id:
                raise ValueError("mail not delivered")
        except Exception as exc:  # no notice, no recovery clock
            report["skipped"].append("workcopy notice to %s failed (%s)" %
                                     (agent, type(exc).__name__))
            continue
        for row in rows:
            data = dict(row["data"], notice_agent=agent, notice_at=now,
                        notice_id=notice_id)
            report["entries"].append(dict(row, action="signaled", data=data))

# SPDX-License-Identifier: AGPL-3.0-only
"""#3728 — archive, then removal, of a worktree of an ended lot kept only for
modified or untracked files (#3734: or for ignored files only; #4442: or for
commits absent from the forge).

The housekeeping keeps such a worktree for good (`kept — modified or
untracked files`, `kept — commits not pushed`): 137 on ameesh-agents-2 and 147
on ameesh-agents-1 on 26/10/2026, most of them of lots merged days before,
and nothing ever removed them; #4442 counted 491 kept worktrees. Past
`policy.housekeeping.dirty_worktree_after` (a duration of the Host card,
compiled from the canon; undeclared: nothing is archived), the pass archives
what removing it would lose, then removes it like a kept merged worktree
(`housekeeping._remove_kept_worktree`):

- `staged.patch` (`git diff --cached --binary HEAD`: HEAD → index) and
  `unstaged.patch` (`git diff --binary`: index → working copy), two layers so
  that a file staged then modified again (`MM`) keeps both contents
  (cx2, B/P1 on b5195435: `git diff HEAD` lost the staged one); restored by
  `git apply --index` of the first, then `git apply` of the second, on the
  recorded HEAD;
- `conflicts/` (#10954) when the index has unmerged entries: those paths are
  left out of both patches and archived whole — `blobs/<sha>` holds the stage
  blobs 1/2/3 listed by `git ls-files -u`, `files.tar.gz` a raw copy of the
  conflicted working-tree files (markers included), `paths` and `index-info`
  the unmerged entries, and `restore.sh` writes the blobs back and restores
  the index stages (called by the restore command). Past the archive delay
  the rule removes the worktree instead of keeping it forever;
- `untracked.tar.gz`: the untracked files and the ignored ones, outside the
  regenerable build output (`artifacts` rules: node_modules, target) and the
  cache directories (`EXCLUDED_NAMES`; #3734: a file or a link so named is
  archived); symbolic links stored as links, never followed;
- `HEAD.bundle` (#4442): `git bundle create … HEAD --not --remotes`, so the
  commits no remote holds survive the removal; absent when every commit of
  HEAD is on a remote (an empty bundle is refused by git). Fetched back with
  `git fetch <archive>/HEAD.bundle HEAD:refs/heads/<name>`;
- `manifest.json`: path, branch, HEAD, lot, `git status`, the archived files
  and conflicts (paths, stages, raw copies), sizes, the bundle and its commit
  count, and `retain_until_ts`
  (`policy.housekeeping.dirty_archive_retention`).

Archives live under `<state>/.menage/worktree-archives/` (mode 0700: an
ignored `.env` may hold a secret), are written under a `.partial-` name then
renamed, and go once their `retain_until_ts` is past (`prune`). The guards of
the removal (lot ended, no process, no git lock, no turn in progress, idle)
are the caller's; this module refuses (`ArchiveRefused`) whatever it cannot
archive whole: in doubt, the worktree stays."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import time
from datetime import datetime, timezone

#: directory of the archives, under the managed directory of the state
ARCHIVE_DIR = "worktree-archives"
#: prefix of an archive being written (deleted by `prune` once old)
PARTIAL_PREFIX = ".partial-"
#: an archive directory: `<UTC time>-lot<id>-<worktree name>-<random>`
ARCHIVE_RE = re.compile(r"\A\d{8}T\d{6}Z-lot[0-9A-Za-z#]*-.+-[0-9a-f]{8}\Z")
#: `git status` codes of an unmerged (conflicted) index entry
UNMERGED = frozenset(("DD", "AU", "UD", "UA", "DU", "AA", "UU"))
#: caches never archived (regenerable), besides the build output rules
EXCLUDED_NAMES = frozenset((
    ".cache", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".gradle", ".turbo", ".next", ".parcel-cache", ".venv", ".tox", ".nox"))
# #6605/#10954: the default ceiling bounds copied untracked/ignored files and
# conflicted working copies and stage blobs only. Bundle and patches preserve
# large tracked trees without copying them whole. An explicit max_bytes still
# bounds the entire archive payload.
MAX_BYTES = 512 * 1024 ** 2
MAX_FILES = 20_000
#: a `.partial-` directory older than this is a crashed pass: deleted
PARTIAL_GRACE_S = 24 * 3600.0
GIT_TIMEOUT = 60.0


class ArchiveRefused(Exception):
    """The worktree cannot be archived whole: it is kept (the message says why)."""


def require_offsite_commits(path: str, head: str) -> None:
    """Require verified off-host preservation before deleting unpushed commits.

    No destination is configured yet: callers must keep the worktree. A
    future backend must refuse an unreadable head and verify the exact head at
    an approved private destination before returning; a local bundle is not
    such proof.
    """
    raise ArchiveRefused("off-host commit archive destination not configured")


def head_on_origin(path: str, head: str, *, timeout: float = 10.0) -> bool:
    """Prove HEAD is reachable from a live origin branch, not a stale local ref."""
    if not re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    def read_git(*args, cap: float | None = 3.0):
        left = deadline - time.monotonic()
        if left <= 0:
            raise ArchiveRefused("origin proof budget exhausted")
        return _git(path, *args, timeout=left if cap is None else min(cap, left))
    try:
        url = read_git("remote", "get-url", "origin").stdout.decode("utf-8", "strict").strip()
        if not re.fullmatch(r"(?:https://github\.com/|git@github\.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", url):
            return False
        raw = read_git("ls-remote", "--heads", "origin").stdout.decode("ascii", "strict")
        remote = {}
        for line in raw.splitlines():
            parts = line.split("\t")
            if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                return False
            if parts[0] == head:
                return True
            remote[parts[1]] = parts[0]
        if not remote:
            return False
        # The origin may carry thousands of lot/integration branches (5140
        # on ameesh on 22/12/2026): never enumerate one merge-base per ref.
        # Ask locally which remote-tracking branches already contain HEAD,
        # then prove one of them still has the same live tip on origin.
        # #11028: without a commit-graph, that containment scan takes more
        # than 3 s on ~5000 tracking refs (4.2 s measured on AG3): it gets
        # the rest of the proof budget instead of the per-call 3 s cap.
        tracking = read_git("for-each-ref", "--format=%(refname)%00%(objectname)",
                            "--contains", head, "refs/remotes/origin", cap=None)
        prefix = "refs/remotes/origin/"
        for line in tracking.stdout.decode("utf-8", "strict").splitlines():
            parts = line.split("\0")
            if len(parts) != 2 or not parts[0].startswith(prefix):
                continue
            live = remote.get("refs/heads/" + parts[0][len(prefix):])
            if live is None:
                continue
            if live == parts[1]:
                return True
            # The live branch moved past the local tracking ref: its new
            # tip may still contain HEAD when that commit is available.
            try:
                read_git("merge-base", "--is-ancestor", head, live)
            except ArchiveRefused:
                continue
            return True
    except (OSError, ValueError, UnicodeError, ArchiveRefused):
        pass
    return False


def archive_private_origin(path: str, head: str, host: str, agent: str) -> dict:
    """Push and verify a commit archive on a positively identified private GitHub repo.

    Call only after all removal eligibility checks, never in a dry run. Refuse
    uncertainty, including URL rewrites that could send a push elsewhere.
    """
    if not re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
        raise ArchiveRefused("unreadable archive HEAD")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", x or "") for x in (host, agent)):
        raise ArchiveRefused("archive host or agent is unknown or unsafe")
    def output(*args):
        return _git(path, *args).stdout.decode("utf-8", "strict").strip()
    try:
        fetch_url = output("remote", "get-url", "origin")
        push_url = output("remote", "get-url", "--push", "--all", "origin")
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", fetch_url)
        if not match or push_url != fetch_url:
            raise ArchiveRefused("origin is not an unambiguous GitHub push destination")
        repo = "/".join(match.groups())
        proc = subprocess.run(["gh", "api", "--hostname", "github.com", "repos/" + repo], capture_output=True,
                              timeout=GIT_TIMEOUT, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        if proc.returncode or json.loads(proc.stdout).get("private") is not True:
            raise ArchiveRefused("origin privacy is public or unreadable")
        current = output("rev-parse", "--verify", "HEAD")
        if current != head:
            raise ArchiveRefused("HEAD changed before archive")
        # Shared branch refs survive removal of a linked worktree. Only its
        # private refs disappear with it; a standalone repository loses all
        # refs and therefore requires the stronger whole-repository check.
        gitdir = output("rev-parse", "--path-format=absolute", "--git-dir")
        common = output("rev-parse", "--path-format=absolute", "--git-common-dir")
        if os.path.realpath(gitdir) == os.path.realpath(common):
            commits = output("rev-list", "--all", "--not", "--remotes").splitlines()
        else:
            commits = []
            for namespace in ("worktree", "bisect", "rewritten"):
                directory = os.path.join(gitdir, "refs", namespace)
                if os.path.islink(directory):
                    raise ArchiveRefused("private ref directory is a symlink")
                if not os.path.lexists(directory):
                    continue
                def onerror(exc):
                    raise ArchiveRefused("private refs unreadable") from exc
                for root, dirs, files in os.walk(directory, onerror=onerror):
                    if any(os.path.islink(os.path.join(root, name)) for name in dirs + files):
                        raise ArchiveRefused("private ref is a symlink")
                    for name in files:
                        ref = os.path.relpath(os.path.join(root, name), gitdir)
                        commits.append(output("rev-parse", "--verify", ref + "^{commit}"))
        for commit in commits:
            _git(path, "merge-base", "--is-ancestor", commit, head)
        date = datetime.now(timezone.utc).strftime("%Y%m%d")
        ref = "refs/archive/%s/%s/%s-%s" % (host, agent, date, head[:12])
        existing = output("ls-remote", "origin", ref).splitlines()
        if existing and existing != [head + "\t" + ref]:
            raise ArchiveRefused("archive ref already points to a different commit")
        if not existing:
            _git(path, "push", "origin", "%s:%s" % (head, ref))
        remote = output("ls-remote", "origin", ref).splitlines()
        if remote != [head + "\t" + ref]:
            raise ArchiveRefused("remote archive ref does not match HEAD")
        if output("rev-parse", "--verify", "HEAD") != head:
            raise ArchiveRefused("HEAD changed during archive")
        return {"repository": repo, "ref": ref, "sha": head,
                "timestamp": datetime.now(timezone.utc).isoformat(), "verified": True}
    except ArchiveRefused:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError) as exc:
        raise ArchiveRefused("origin archive verification failed (%s)" % exc) from exc


def _branch_part(value: str, what: str) -> str:
    """A safe single branch component for a preserve ref (never a path trick)."""
    raw = str(value or "").strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw).strip(".-")
    if not text or ".." in text or text.endswith(".lock"):
        raise ArchiveRefused("preserve %s is unknown or unsafe" % what)
    return text[:120]


def preserve_on_origin(path: str, head: str, host: str, name: str, *,
                       timeout: float = GIT_TIMEOUT) -> dict:
    """Push and verify `preserve/<host>/<name>` on origin before deleting a
    worktree whose commits are not on the remote.

    A commit that is already on origin needs no preserve branch; this helper
    is the mechanical proof for the others. It refuses ambiguity (push URL
    different from fetch URL), an unreadable HEAD, and an existing preserve ref
    pointing to another commit: it never overwrites a divergent ref.
    """
    if not re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
        raise ArchiveRefused("unreadable archive HEAD")
    ref = "refs/heads/preserve/%s/%s" % (_branch_part(host, "host"),
                                          _branch_part(name, "worktree"))

    def output(*args: str) -> str:
        return _git(path, *args, timeout=timeout).stdout.decode("utf-8", "strict").strip()

    try:
        fetch_url = output("remote", "get-url", "origin")
        push_url = output("remote", "get-url", "--push", "--all", "origin")
        if not fetch_url or push_url != fetch_url:
            raise ArchiveRefused("origin is not an unambiguous push destination")
        if output("rev-parse", "--verify", "HEAD") != head:
            raise ArchiveRefused("HEAD changed before preserve")
        existing = output("ls-remote", "origin", ref).splitlines()
        expected = "%s\t%s" % (head, ref)
        if existing and existing != [expected]:
            raise ArchiveRefused("preserve ref already points to a different commit")
        if not existing:
            _git(path, "push", "origin", "%s:%s" % (head, ref), timeout=timeout)
        remote = output("ls-remote", "origin", ref).splitlines()
        if remote != [expected]:
            raise ArchiveRefused("remote preserve ref does not match HEAD")
        if output("rev-parse", "--verify", "HEAD") != head:
            raise ArchiveRefused("HEAD changed during preserve")
        return {"repository": fetch_url, "ref": ref, "sha": head,
                "timestamp": datetime.now(timezone.utc).isoformat(), "verified": True}
    except ArchiveRefused:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError) as exc:
        raise ArchiveRefused("origin preserve verification failed (%s)" % exc) from exc


def root_of(state_dir: str, managed_dir: str) -> str:
    return os.path.join(state_dir, managed_dir, ARCHIVE_DIR)


def _git(path: str, *args: str, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(["git", "-C", path, "--no-optional-locks", *args],
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArchiveRefused("git %s failed (%s)" % (args[0], exc)) from exc
    if proc.returncode != 0:
        raise ArchiveRefused("git %s failed (%s)" % (
            args[0], proc.stderr.decode("utf-8", "replace").strip()[:200]))
    return proc


def _names(raw: bytes) -> list[str]:
    return [os.fsdecode(item) for item in raw.split(b"\0") if item]


def status_entries(path: str, *, timeout: float = GIT_TIMEOUT) -> list[str]:
    """`git status --porcelain -z` as `XY path` lines; a rename or copy
    carries its origin (`XY path <- origin`), the next field of `-z`."""
    fields = _names(_git(path, "status", "--porcelain=v1", "-z",
                         "--untracked-files=normal", timeout=timeout).stdout)
    out: list[str] = []
    it = iter(fields)
    for field in it:
        if field[:1] in ("R", "C") or field[1:2] in ("R", "C"):
            field = "%s <- %s" % (field, next(it, "?"))
        out.append(field)
    return out


def _safe_conflict_path(rel: str) -> bool:
    """A conflicted path is a safe tar/update-index name: relative, no empty,
    `.` or `..` component and never inside `.git`."""
    if not rel or rel.startswith("/") or "\0" in rel:
        return False
    parts = rel.split("/")
    return all(part not in ("", ".", "..", ".git") for part in parts)


#: restores the conflicted index stages and raw copies of `conflicts/` into
#: the worktree given as `$1`; the blob file names are their Git SHA so a
#: differing hash refuses instead of writing a wrong stage.
_CONFLICT_RESTORE = """#!/usr/bin/env bash
set -euo pipefail
target="$1"
here="$(cd "$(dirname "$0")" && pwd)"
for blob in "$here"/blobs/*; do
    [ -f "$blob" ] || continue
    sha="$(basename "$blob")"
    got="$(git -C "$target" hash-object -w "$blob")"
    if [ "$got" != "$sha" ]; then
        echo "conflicted blob $sha hashes to $got" >&2
        exit 1
    fi
done
if [ -f "$here/files.tar.gz" ]; then
    tar -xzf "$here/files.tar.gz" -C "$target"
fi
if [ -s "$here/paths" ]; then
    git -C "$target" update-index --force-remove -z --stdin < "$here/paths"
fi
if [ -s "$here/index-info" ]; then
    git -C "$target" update-index -z --index-info < "$here/index-info"
fi
"""


def unmerged_stage_entries(path: str, *, timeout: float = GIT_TIMEOUT) -> list[dict]:
    """`git ls-files -u -z` parsed as `path`, `mode`, `sha`, `stage` (1/2/3)
    records; a malformed entry, an unsafe path or a gitlink refuses (#10954)."""
    raw = _git(path, "ls-files", "-u", "-z", timeout=timeout).stdout
    out: list[dict] = []
    for field in raw.split(b"\0"):
        if not field:
            continue
        meta, sep, name = field.partition(b"\t")
        parts = meta.decode("ascii", "replace").split(" ") if sep else []
        if len(parts) != 3 or not re.fullmatch(r"[0-7]{6}", parts[0]) \
                or not re.fullmatch(r"[0-9a-f]{40,64}", parts[1]) \
                or parts[2] not in ("1", "2", "3"):
            raise ArchiveRefused("unmerged index entry unreadable (%r)" % field[:120])
        rel = os.fsdecode(name)
        if not _safe_conflict_path(rel):
            raise ArchiveRefused("unsafe unmerged path (%r)" % rel[:120])
        if parts[0] == "160000":
            raise ArchiveRefused("unmerged gitlink cannot be archived (%s)" % rel)
        out.append({"path": rel, "mode": parts[0], "sha": parts[1],
                    "stage": int(parts[2])})
    return out


def _conflicts_plan(path: str, status_codes: dict[str, str], records: list[dict],
                    *, timeout, check) -> tuple[list[dict], dict[str, int],
                                                list[str], int]:
    """Describes the unmerged paths to archive: their stage blobs 1/2/3, the
    raw working-tree copy when the path exists (file or link), and the total
    bytes to copy (unique stage blobs plus raw regular files). Refuses rather
    than losing an unreadable or non-regular conflicted path."""
    grouped: dict[str, list[dict]] = {}
    seen: set[tuple[str, int]] = set()
    for rec in records:
        key = (rec["path"], rec["stage"])
        if key in seen:
            raise ArchiveRefused("duplicate unmerged stage %d (%s)" % (
                rec["stage"], rec["path"]))
        seen.add(key)
        grouped.setdefault(rec["path"], []).append(rec)
    paths = sorted(set(status_codes) | set(grouped))
    blob_sizes: dict[str, int] = {}
    conflicts: list[dict] = []
    raw_files: list[str] = []
    raw_bytes = 0
    for rel in paths:
        if not _safe_conflict_path(rel):
            raise ArchiveRefused("unsafe unmerged path (%r)" % rel[:120])
        stages = sorted(grouped.get(rel, ()), key=lambda rec: rec["stage"])
        for rec in stages:
            sha = rec["sha"]
            if sha in blob_sizes:
                continue
            check()
            raw_size = _git(path, "cat-file", "-s", sha, timeout=timeout()).stdout.strip()
            try:
                blob_sizes[sha] = int(raw_size)
            except ValueError as exc:
                raise ArchiveRefused("unmerged blob size unreadable (%s: %r)" % (
                    sha[:12], raw_size[:40])) from exc
        full = os.path.join(path, rel)
        try:
            present = os.lstat(full)
        except (FileNotFoundError, NotADirectoryError):
            kind = "missing"
        except OSError as exc:
            raise ArchiveRefused("%s unreadable (%s)" % (
                rel, exc.strerror or exc)) from exc
        else:
            if stat.S_ISLNK(present.st_mode):
                kind = "symlink"
            elif stat.S_ISREG(present.st_mode):
                kind = "file"
                raw_bytes += present.st_size
            elif stat.S_ISDIR(present.st_mode):
                raise ArchiveRefused("unmerged path %s is a directory" % rel)
            else:
                raise ArchiveRefused("%s is neither a file nor a link" % rel)
        if kind != "missing":
            raw_files.append(rel)
        conflicts.append({
            "path": rel,
            "status": status_codes.get(rel, ""),
            "stages": [{
                "stage": rec["stage"], "mode": rec["mode"], "sha": rec["sha"],
                "blob": "conflicts/blobs/" + rec["sha"],
            } for rec in stages],
            "working_copy": kind,
            "raw": rel if kind != "missing" else None,
        })
    return conflicts, blob_sizes, raw_files, sum(blob_sizes.values()) + raw_bytes


def _excluded(top: str, rel: str, rules) -> bool:
    """`rel` (relative to `top`) is inside a cache or a build output dir."""
    parts = rel.rstrip("/").split("/")
    parent = top
    for name in parts:
        here = os.path.join(parent, name)
        # #3734: a cache name excludes a directory only; a file or a link so
        # named (a `.cache` note, a link to a cache) is archived
        if (name in EXCLUDED_NAMES or name.startswith(".ameesh-trash-")) \
                and os.path.isdir(here) and not os.path.islink(here):
            return True
        if any(rule.matches(parent, name) for rule in rules) and os.path.isdir(here):
            return True
        parent = here
    return False


def _walk(top: str, rel: str, rules, out: set[str], *, check=None,
          limit: int | None = None) -> None:
    """Files under the ignored directory `rel`, outside the exclusions; a
    symbolic link is one entry, never followed.

    `check` is called while walking, at every directory and entry: a large
    ignored tree cannot outlive the pass budget (#3802 B1, cx2). `limit`
    stops the walk as soon as more than that many distinct entries are
    found, so the caller's `max_files` refusal does not wait for the whole
    tree either."""
    pending = [rel]
    while pending:
        crel = pending.pop()
        try:
            with os.scandir(os.path.join(top, crel)) as entries:
                for entry in entries:
                    if check is not None:
                        check()
                    name = entry.name
                    sub = os.path.join(crel, name)
                    try:
                        link = entry.is_symlink()
                        is_dir = entry.is_dir(follow_symlinks=False)
                        target_dir = link and entry.is_dir(follow_symlinks=True)
                    except OSError:
                        link, is_dir, target_dir = False, False, False
                    if is_dir and not link:
                        if not _excluded(top, sub, rules):
                            pending.append(sub)
                    elif link and target_dir:
                        # a symbolic link is one entry, never followed
                        out.add(sub)
                    elif not _excluded(top, sub, rules):
                        out.add(sub)
                    if limit is not None and len(out) > limit:
                        raise ArchiveRefused(
                            "%d untracked file(s) to archive (limit %d)"
                            % (len(out), limit))
        except OSError:
            continue
        if check is not None:
            check()


def untracked_files(path: str, rules, *, timeout=GIT_TIMEOUT, check=None,
                    max_files: int | None = None) -> list[str]:
    """Untracked and ignored files of the worktree `path`, relative, outside
    the build output `rules` and `EXCLUDED_NAMES`.

    `timeout` is a delay or a callable returning the delay, evaluated before
    each `git` call: a slow `git ls-files` never gets the delay already spent
    by the previous one (#3802 B1, cx2). `check` and `max_files` bound the
    walk of the ignored directories the same way."""
    def _delay() -> float:
        return float(timeout() if callable(timeout) else timeout)

    found = _names(_git(path, "ls-files", "-z", "--others", "--exclude-standard",
                        timeout=_delay()).stdout)
    ignored = _names(_git(path, "ls-files", "-z", "--others", "--ignored",
                          "--exclude-standard", "--directory",
                          timeout=_delay()).stdout)
    out: set[str] = set()
    for rel in found:
        if check is not None:
            check()
        if not _excluded(path, rel, rules):
            out.add(rel)
    if max_files is not None and len(out) > max_files:
        raise ArchiveRefused("%d untracked file(s) to archive (limit %d)" % (
            len(out), max_files))
    for rel in ignored:
        if check is not None:
            check()
        if _excluded(path, rel, rules):
            continue
        if rel.endswith("/") and not os.path.islink(os.path.join(path, rel.rstrip("/"))):
            _walk(path, rel.rstrip("/"), rules, out, check=check, limit=max_files)
        else:
            out.add(rel.rstrip("/"))
    return sorted(out)


def _size(path: str, files: list[str], *, check=None) -> int:
    total = 0
    for rel in files:
        if check is not None:
            check()
        try:
            st = os.lstat(os.path.join(path, rel))
        except OSError as exc:
            raise ArchiveRefused("%s unreadable (%s)" % (rel, exc.strerror or exc)) from exc
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
        elif not stat.S_ISLNK(st.st_mode):
            raise ArchiveRefused("%s is neither a file nor a link" % rel)
    return total


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def unpushed_commits(path: str, *, timeout=GIT_TIMEOUT) -> int:
    """#4442 : commits de HEAD qu'aucune branche distante ne porte (0 : tout
    est sur la forge). Un Git illisible est un refus : sans ce compte, on ne
    peut pas prouver que les commits seront archivés."""
    raw = _git(path, "rev-list", "--count", "HEAD", "--not", "--remotes",
               timeout=timeout).stdout.strip()
    try:
        return int(raw or b"0")
    except ValueError as exc:
        raise ArchiveRefused("git rev-list count unreadable (%r)" % raw[:40]) from exc


def _restore_ref(name: str) -> str:
    return "ameesh-archive-" + re.sub(r"[^0-9A-Za-z._-]", "-", name)


def archive(path: str, root: str, *, rules=(), lot=None, state: str = "",
            branch: str = "", head: str = "", repo: str = "",
            now: float | None = None, retention_s: float,
            max_bytes: int | None = None, max_files: int | None = None,
            deadline: float | None = None) -> dict:
    """Archives the worktree `path` under `root` (created 0700). Returns
    `archive` (its directory), `bytes` (on disk), `patch_bytes`, `files`
    (untracked archived), `tracked` (tracked entries changed), `conflicts`
    (#10954: unmerged index paths archived whole), `conflict_bytes`, `commits`
    (#4442: commits of HEAD absent from every remote, bundled) and
    `retain_until_ts`. `ArchiveRefused` when it cannot be whole: nothing is
    left behind (the partial directory is deleted)."""
    now = time.time() if now is None else now
    total_limit = max_bytes
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    max_files = MAX_FILES if max_files is None else max_files

    # #3802 B1 (cx2) : `deadline` est l'échéance monotone du passage, réserve
    # déduite. Ce qui reste à archiver attend le passage suivant : jamais un
    # archivage à moitié (le dossier partiel est retiré par le `except`).
    def _left() -> float | None:
        return None if deadline is None else deadline - time.monotonic()

    def _check() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise ArchiveRefused("pass budget reached: archive left for the next pass")

    def _timeout() -> float:
        left = _left()
        if left is None:
            return GIT_TIMEOUT
        _check()
        return min(GIT_TIMEOUT, max(0.1, left))

    _check()
    entries = status_entries(path, timeout=_timeout())
    tracked = [e for e in entries if not e.startswith("?? ")]
    unmerged = [e for e in tracked if e[:2] in UNMERGED]
    # #10954: a conflicted index is archived whole (stage blobs 1/2/3 and raw
    # working copies) instead of refusing the worktree forever. Those paths
    # are excluded from both patch layers, which cannot represent them.
    conflicts: list[dict] = []
    blob_sizes: dict[str, int] = {}
    raw_files: list[str] = []
    conflict_bytes = 0
    if unmerged:
        records = unmerged_stage_entries(path, timeout=_timeout())
        conflicts, blob_sizes, raw_files, conflict_bytes = _conflicts_plan(
            path, {e[3:]: e[:2] for e in unmerged}, records,
            timeout=_timeout, check=_check)
    exclude: tuple[str, ...] = ()
    if conflicts:
        exclude = ("--", ".", *(":(exclude,literal)" + item["path"]
                                for item in conflicts))
    normal = [e for e in tracked if e[:2] not in UNMERGED]
    diff = ("diff", "--binary", "--no-ext-diff", "--no-textconv")
    staged = _git(path, *diff, "--cached", "HEAD", *exclude,
                  timeout=_timeout()).stdout
    unstaged = _git(path, *diff, *exclude, timeout=_timeout()).stdout
    # every change of a layer must show in that layer's patch: else git says
    # something we do not understand, and the worktree stays
    for layer, column, patch in (("staged", 0, staged), ("unstaged", 1, unstaged)):
        changed = [e for e in normal if e[column] not in " ?"]
        if changed and not patch:
            raise ArchiveRefused("%s changes absent from their patch (%s)" % (
                layer, changed[0]))
    files = untracked_files(path, rules, timeout=_timeout, check=_check,
                            max_files=max_files)
    if len(files) > max_files:
        raise ArchiveRefused("%d untracked file(s) to archive (limit %d)" % (
            len(files), max_files))
    size = _size(path, files, check=_check)
    if size > max_bytes:
        raise ArchiveRefused("%d untracked bytes to archive (limit %d)" % (size, max_bytes))
    if size + conflict_bytes > max_bytes:
        raise ArchiveRefused("%d bytes to archive (limit %d)" % (
            size + conflict_bytes, max_bytes))
    # Explicit caller limits retain their whole-payload semantics.
    if total_limit is not None and (size + conflict_bytes + len(staged)
                                    + len(unstaged) > total_limit):
        raise ArchiveRefused("%d bytes to archive (limit %d)" % (
            size + conflict_bytes + len(staged) + len(unstaged), total_limit))
    # #4442 : les commits qu'aucune branche distante ne porte partent dans
    # `HEAD.bundle`, sinon retirer le worktree perdrait ce travail. Le compte
    # est lu avant de créer le dossier partiel (un bundle vide est refusé par
    # git, et un worktree sans commit non poussé n'en a pas besoin).
    commits = unpushed_commits(path, timeout=_timeout()) if head else 0
    bundle_bytes = 0
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    label = re.sub(r"[^0-9A-Za-z._-]", "_", os.path.basename(path.rstrip("/")))[:80] or "wt"
    name = "%s-lot%s-%s-%s" % (stamp, re.sub(r"[^0-9A-Za-z]", "", str(lot or "")),
                               label, secrets.token_hex(4))
    partial = os.path.join(root, PARTIAL_PREFIX + name)
    final = os.path.join(root, name)
    # dev3 B1: creating the root or the partial directory may fail (ENOSPC,
    # EACCES, a file in the way): a refusal, never an aborted pass
    _check()
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        os.mkdir(partial, 0o700)
    except OSError as exc:
        raise ArchiveRefused("archive directory not created (%s)" % exc) from exc
    try:
        _write(os.path.join(partial, "staged.patch"), staged)
        _write(os.path.join(partial, "unstaged.patch"), unstaged)
        if files:
            tar_path = os.path.join(partial, "untracked.tar.gz")
            with tarfile.open(tar_path, "w:gz") as tar:
                for rel in files:
                    _check()
                    tar.add(os.path.join(path, rel), arcname=rel, recursive=False)
            with open(tar_path, "rb") as fh:
                os.fsync(fh.fileno())
            with tarfile.open(tar_path, "r:gz") as tar:
                if sorted(m.name for m in tar.getmembers()) != sorted(
                        os.path.normpath(rel) for rel in files):
                    raise ArchiveRefused("untracked.tar.gz does not hold every file")
        if conflicts:
            cdir = os.path.join(partial, "conflicts")
            bdir = os.path.join(cdir, "blobs")
            os.makedirs(bdir, mode=0o700)
            for sha in sorted(blob_sizes):
                _check()
                data = _git(path, "cat-file", "blob", sha, timeout=_timeout()).stdout
                if len(data) != blob_sizes[sha]:
                    raise ArchiveRefused("unmerged blob %s changed size" % sha[:12])
                _write(os.path.join(bdir, sha), data)
            if raw_files:
                tar_path = os.path.join(cdir, "files.tar.gz")
                with tarfile.open(tar_path, "w:gz") as tar:
                    for rel in raw_files:
                        _check()
                        tar.add(os.path.join(path, rel), arcname=rel, recursive=False)
                with open(tar_path, "rb") as fh:
                    os.fsync(fh.fileno())
                with tarfile.open(tar_path, "r:gz") as tar:
                    if sorted(m.name for m in tar.getmembers()) != sorted(
                            os.path.normpath(rel) for rel in raw_files):
                        raise ArchiveRefused(
                            "conflicts/files.tar.gz does not hold every conflicted file")
            index_info = b"".join(
                ("%s %s %d\t" % (stage["mode"], stage["sha"], stage["stage"])).encode("ascii")
                + os.fsencode(item["path"]) + b"\0"
                for item in conflicts for stage in item["stages"])
            paths_file = b"".join(os.fsencode(item["path"]) + b"\0"
                                  for item in conflicts)
            _write(os.path.join(cdir, "index-info"), index_info)
            _write(os.path.join(cdir, "paths"), paths_file)
            _write(os.path.join(cdir, "restore.sh"), _CONFLICT_RESTORE.encode())
        if commits:
            bundle_path = os.path.join(partial, "HEAD.bundle")
            _check()
            _git(path, "bundle", "create", bundle_path, "HEAD", "--not", "--remotes",
                 timeout=_timeout())
            try:
                bundle_bytes = os.stat(bundle_path).st_size
            except OSError as exc:
                raise ArchiveRefused("HEAD.bundle not written (%s)" % exc) from exc
            _check()
            _git(path, "bundle", "verify", bundle_path, timeout=_timeout())
            if total_limit is not None and (
                    size + conflict_bytes + len(staged) + len(unstaged)
                    + bundle_bytes > total_limit):
                raise ArchiveRefused("%d bytes to archive (limit %d)" % (
                    size + conflict_bytes + len(staged) + len(unstaged) + bundle_bytes,
                    total_limit))
        ref = _restore_ref(name)
        restore = (["git -C %s fetch %s/HEAD.bundle HEAD:refs/heads/%s"
                    % (repo or "<repo>", final, ref)]
                   if commits else []) + [
            "git worktree add --detach <path> %s" % (ref if commits else head or "<HEAD>")]
        restore_parts = restore \
            + (["git -C <path> apply --index --binary %s/staged.patch" % final]
               if staged else []) \
            + (["git -C <path> apply --binary %s/unstaged.patch" % final]
               if unstaged else []) \
            + (["tar -xzf %s/untracked.tar.gz -C <path>" % final] if files else [])
        if conflicts:
            restore_parts.append("bash %s/conflicts/restore.sh <path>" % final)
        manifest = {
            "schema": "ameesh-worktree-archive/1", "path": path, "branch": branch,
            "head": head, "repo": repo, "lot": lot, "lot_state": state,
            "archived_ts": now, "retain_until_ts": now + float(retention_s),
            "status": entries, "untracked": files, "untracked_bytes": size,
            "patch_bytes": len(staged) + len(unstaged),
            "conflicts": conflicts, "conflict_files": raw_files,
            "conflict_blobs": sorted(blob_sizes), "conflict_bytes": conflict_bytes,
            "commits": commits, "bundle": "HEAD.bundle" if commits else None,
            "bundle_bytes": bundle_bytes, "restore_ref": ref if commits else None,
            # dev3 B2: `git apply` refuses an empty patch (exit 128): only
            # the layers that hold something are in the command
            "restore": " && ".join(restore_parts)}
        _write(os.path.join(partial, "manifest.json"),
               (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode())
        _fsync_dir(partial)
        os.rename(partial, final)
        _fsync_dir(root)
    except BaseException as exc:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(exc, ArchiveRefused):
            raise
        if isinstance(exc, (OSError, tarfile.TarError, ValueError)):
            raise ArchiveRefused("archive not written (%s)" % exc) from exc
        raise
    return {"archive": final, "bytes": disk_bytes(final),
            "patch_bytes": len(staged) + len(unstaged),
            "conflicts": len(conflicts), "conflict_bytes": conflict_bytes,
            "files": len(files), "tracked": len(tracked),
            "commits": commits, "bundle_bytes": bundle_bytes,
            "retain_until_ts": manifest["retain_until_ts"]}


def _opaque_files(top: str, rules, *, check=None,
                  max_files: int | None = None) -> tuple[list[str], list[str], int]:
    """Rel paths of every file and link under `top`, outside the build output
    `rules` and the caches; the excluded directories; the number of top-level
    `.git` directories left out. An opaque archive has no git to tell tracked
    from untracked: everything that is not known regenerable goes in, so an
    unreadable entry, a mount point, a NESTED `.git` directory (a standalone
    repository's objects and unpushed commits are not in the work tree: its
    files alone would not restore them) or too many files refuses (the
    worktree stays) rather than producing a partial archive."""
    try:
        device = os.lstat(top).st_dev
    except OSError as exc:
        raise ArchiveRefused("worktree unreadable (%s)" % (exc.strerror or exc)) from exc
    files: list[str] = []
    excluded: list[str] = []
    git_dirs = 0
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        if check is not None:
            check()
        full = os.path.join(top, rel_dir) if rel_dir else top
        try:
            with os.scandir(full) as entries:
                listed = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            raise ArchiveRefused("unreadable directory %s (%s)" % (
                rel_dir or ".", exc.strerror or exc)) from exc
        for entry in listed:
            if check is not None:
                check()
            rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ArchiveRefused("unreadable entry %s (%s)" % (
                    rel, exc.strerror or exc)) from exc
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != device:
                    raise ArchiveRefused("mount point inside: %s" % rel)
                if _excluded(top, rel, rules):
                    excluded.append(rel)
                    continue
                if entry.name == ".git":
                    if rel_dir:
                        # #8516 (B impl-11) : un dépôt autonome imbriqué garde
                        # ses objets et ses commits non poussés dans `.git` ;
                        # archiver ses seuls fichiers ne les restaure pas.
                        raise ArchiveRefused(
                            "nested git repository (%s): its objects and unpushed "
                            "commits are not in the tree archive" % rel)
                    git_dirs += 1  # metadata of the worktree: recorded, never copied
                    continue
                stack.append(rel)
            elif stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                if _excluded(top, rel, rules):
                    continue
                files.append(rel)
            else:
                raise ArchiveRefused("%s is neither a file nor a link" % rel)
            if max_files is not None and len(files) > max_files:
                raise ArchiveRefused("%d file(s) to archive (limit %d)" % (
                    len(files), max_files))
    files.sort()
    excluded.sort()
    return files, excluded, git_dirs


def _opaque_size(top: str, files: list[str], *, check=None) -> int:
    total = 0
    for rel in files:
        if check is not None:
            check()
        try:
            st = os.lstat(os.path.join(top, rel))
        except OSError as exc:
            raise ArchiveRefused("%s unreadable (%s)" % (rel, exc.strerror or exc)) from exc
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
        elif not stat.S_ISLNK(st.st_mode):
            raise ArchiveRefused("%s is neither a file nor a link" % rel)
    return total


def archive_opaque(path: str, root: str, *, rules=(), lot=None, state: str = "",
                   branch: str = "", head: str = "", repo: str = "",
                   now: float | None = None, retention_s: float,
                   reason: str = "git status unreadable",
                   max_bytes: int | None = None, max_files: int | None = None,
                   deadline: float | None = None) -> dict:
    """Archives a worktree whose git state cannot be read (`git status`
    fails: broken `.git` pointer, missing administrative directory): the
    whole tree, minus caches and build output, goes to `tree.tar.gz` with a
    manifest; no patch nor bundle is claimed. A nested `.git` directory
    refuses (its objects and unpushed commits are not in the tree), as does
    any entry that cannot be archived whole. Returns the same shape as
    `archive()` with `mode = "opaque"`; `ArchiveRefused` when the tree cannot
    be archived whole (nothing is left behind)."""
    now = time.time() if now is None else now
    total_limit = max_bytes
    max_bytes = MAX_BYTES if max_bytes is None else max_bytes
    max_files = MAX_FILES if max_files is None else max_files

    def _check() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise ArchiveRefused("pass budget reached: archive left for the next pass")

    _check()
    files, excluded, git_dirs = _opaque_files(
        path, rules, check=_check, max_files=max_files)
    size = _opaque_size(path, files, check=_check)
    if size > max_bytes:
        raise ArchiveRefused("%d bytes to archive (limit %d)" % (size, max_bytes))
    if total_limit is not None and size > total_limit:
        raise ArchiveRefused("%d bytes to archive (limit %d)" % (size, total_limit))
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    label = re.sub(r"[^0-9A-Za-z._-]", "_", os.path.basename(path.rstrip("/")))[:80] or "wt"
    name = "%s-lot%s-%s-%s" % (stamp, re.sub(r"[^0-9A-Za-z]", "", str(lot or "")),
                               label, secrets.token_hex(4))
    partial = os.path.join(root, PARTIAL_PREFIX + name)
    final = os.path.join(root, name)
    _check()
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        os.mkdir(partial, 0o700)
    except OSError as exc:
        raise ArchiveRefused("archive directory not created (%s)" % exc) from exc
    try:
        tar_path = os.path.join(partial, "tree.tar.gz")
        with tarfile.open(tar_path, "w:gz") as tar:
            for rel in files:
                _check()
                tar.add(os.path.join(path, rel), arcname=rel, recursive=False)
        with open(tar_path, "rb") as fh:
            os.fsync(fh.fileno())
        with tarfile.open(tar_path, "r:gz") as tar:
            if sorted(m.name for m in tar.getmembers()) != sorted(
                    os.path.normpath(rel) for rel in files):
                raise ArchiveRefused("tree.tar.gz does not hold every file")
        manifest = {
            "schema": "ameesh-worktree-archive/2", "mode": "opaque",
            "path": path, "branch": branch, "head": head, "repo": repo,
            "lot": lot, "lot_state": state,
            "archived_ts": now, "retain_until_ts": now + float(retention_s),
            "reason": reason, "files": files, "file_count": len(files),
            "bytes": size, "excluded": excluded, "skipped_git_dirs": git_dirs,
            "restore": "mkdir -p <path> && tar -xzf %s/tree.tar.gz -C <path>" % final}
        _write(os.path.join(partial, "manifest.json"),
               (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode())
        _fsync_dir(partial)
        os.rename(partial, final)
        _fsync_dir(root)
    except BaseException as exc:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(exc, ArchiveRefused):
            raise
        if isinstance(exc, (OSError, tarfile.TarError, ValueError)):
            raise ArchiveRefused("archive not written (%s)" % exc) from exc
        raise
    return {"archive": final, "bytes": disk_bytes(final), "patch_bytes": 0,
            "files": len(files), "tracked": 0, "commits": 0, "bundle_bytes": 0,
            "retain_until_ts": manifest["retain_until_ts"], "mode": "opaque"}


def disk_bytes(top: str) -> int:
    total = 0
    for current, _dirs, files in os.walk(top):
        for name in files:
            try:
                total += os.lstat(os.path.join(current, name)).st_blocks * 512
            except OSError:
                pass
    return total


def _manifest(directory: str) -> dict | None:
    try:
        with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def survey(root: str) -> dict:
    """`count` and `bytes` of the archives kept under `root`."""
    out = {"root": root, "count": 0, "bytes": 0}
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        full = os.path.join(root, name)
        if ARCHIVE_RE.match(name) and os.path.isdir(full) and not os.path.islink(full):
            out["count"] += 1
            out["bytes"] += disk_bytes(full)
    return out


def prune(root: str, *, now: float | None = None, dry_run: bool = False) -> list[dict]:
    """The archives past their `retain_until_ts`, and partial ones older than
    `PARTIAL_GRACE_S`, deleted (journal lines: kind `archive`, action
    `expired`). An archive without a readable manifest is never deleted."""
    now = time.time() if now is None else now
    out: list[dict] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        full = os.path.join(root, name)
        if os.path.islink(full) or not os.path.isdir(full):
            continue
        if name.startswith(PARTIAL_PREFIX) and ARCHIVE_RE.match(name[len(PARTIAL_PREFIX):]):
            try:
                old = now - os.lstat(full).st_mtime >= PARTIAL_GRACE_S
            except OSError:
                continue
            why = "partial archive of a crashed pass"
        elif ARCHIVE_RE.match(name):
            data = _manifest(full)
            until = data.get("retain_until_ts") if data else None
            if not isinstance(until, (int, float)) or isinstance(until, bool):
                continue
            old = now >= until
            why = "retention over (archived %s)" % time.strftime(
                "%Y-%m-%d %H:%MZ", time.gmtime(float(data.get("archived_ts") or 0)))
        else:
            continue
        if not old:
            continue
        size = disk_bytes(full)
        if not dry_run:
            shutil.rmtree(full, ignore_errors=True)
            if os.path.lexists(full):
                continue
        out.append({"kind": "archive", "action": "expired", "path": full, "bytes": size,
                    "detail": why})
    return out

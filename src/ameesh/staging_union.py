# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic union of `.ameesh/staging-migrations.json` (#10651).

Each lot that declares a staging migration appends one entry to the
`declarations` object: two neighbour lots then conflict at the end of the
file, and the train, the radar and `work resolve` used to hold them for a
reviewed resolution (up to 15 h per lot on Nexlink, #10591). The file is a
keyed object, so git's line merge is the wrong tool: this module merges it
key by key, three ways (base, ours, theirs).

- a key added, changed or removed on one side only: that side wins;
- a key identical on both sides: kept;
- a key changed differently on both sides: a named refusal, never a choice.

Other top-level keys (`schema`, `exceptions`) follow the same three-way rule
as whole values. Every version must load as schema v1 (`load_policy`);
a malformed side is refused. The output is stable: declarations sorted by
key, entries kept verbatim, written as the file is (indent 2, UTF-8).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile

from .staging_migrations import POLICY_PATH, Refused, load_policy

PATH = POLICY_PATH

_ABSENT = object()


class UnionRefused(Refused):
    """The union cannot be decided mechanically: a real conflict."""


def _load(text: bytes | None, side: str) -> dict | None:
    if text is None:
        return None
    try:
        data = json.loads(text.decode("utf-8"))
        load_policy(json.dumps(data))
    except (UnicodeDecodeError, ValueError, Refused) as exc:
        raise UnionRefused("%s union refused: %s side malformed (%s)"
                           % (PATH, side, exc)) from exc
    return data


def _three_way(base, ours, theirs, what: str):
    if ours == theirs:
        return ours
    if base == ours:
        return theirs
    if base == theirs:
        return ours
    raise UnionRefused("%s union refused: %s changed differently on both sides"
                       % (PATH, what))


def merge(base: bytes | None, ours: bytes | None, theirs: bytes | None) -> bytes:
    """The merged file from the three versions (`None`: absent on that side).
    Raises `UnionRefused` on a malformed side or a divergent key."""
    if ours is None or theirs is None:
        raise UnionRefused("%s union refused: file deleted on one side" % PATH)
    b = _load(base, "base") or {}
    o, t = _load(ours, "ours"), _load(theirs, "theirs")
    out = {}
    for key in list(o) + [k for k in t if k not in o]:
        if key == "declarations":
            bd, od, td = (d.get(key, {}) for d in (b, o, t))
            value = {}
            for name in sorted(set(bd) | set(od) | set(td)):
                entry = _three_way(bd.get(name, _ABSENT), od.get(name, _ABSENT),
                                   td.get(name, _ABSENT), "declaration %r" % name)
                if entry is not _ABSENT:
                    value[name] = entry
        else:
            value = _three_way(b.get(key, _ABSENT), o.get(key, _ABSENT),
                               t.get(key, _ABSENT), "key %r" % key)
        if value is not _ABSENT:
            out[key] = value
    text = json.dumps(out, indent=2, ensure_ascii=False) + "\n"
    load_policy(text)
    return text.encode("utf-8")


def verify(base: bytes | None, ours: bytes | None, theirs: bytes | None,
           merged: bytes | None) -> None:
    """A merge git found clean: a result that changes the target's file must
    load as schema v1, even when only one side changed it (a lot bringing a
    malformed file); when both sides changed it, git's line merge must mean
    what the key union means. A divergent key on distinct lines, or a
    malformed result, is refused like a conflict would be. A result equal to
    the target brings nothing: an already malformed target is not the lot's."""
    if merged is not None and merged != ours:
        _load(merged, "merged")
    if ours == theirs or ours == base or theirs == base:
        return
    union = merge(base, ours, theirs)
    try:
        same = merged is not None and json.loads(merged) == json.loads(union)
    except ValueError:
        same = False
    if not same:
        raise UnionRefused("%s union refused: git's clean line merge differs from "
                           "the key union" % PATH)


class Git:
    """git in `repo`, with an optional environment and leading `-c` options
    (the radar's scratch object store, `attr.tree`)."""

    def __init__(self, repo: str, *, env: dict | None = None, config=()):
        self.repo, self.env, self.config = repo, env, list(config)

    def __call__(self, *args: str, stdin: bytes | None = None, env: dict | None = None):
        full = dict(self.env if self.env is not None else os.environ)
        full.update(env or {})
        return subprocess.run(["git", "-C", self.repo, *self.config, *args], input=stdin,
                              capture_output=True, timeout=300, env=full, check=False)

    def blob(self, rev: str) -> bytes | None:
        proc = self("cat-file", "blob", rev)
        return proc.stdout if proc.returncode == 0 else None

    def bases(self, a: str, b: str) -> list[str]:
        proc = self("merge-base", "--all", a, b)
        return proc.stdout.decode().split() if proc.returncode == 0 else []


def _verify_commits(git: Git, a: str, b: str, merged: bytes | None,
                    base: str | None = None) -> None:
    ours, theirs = git.blob("%s:%s" % (a, PATH)), git.blob("%s:%s" % (b, PATH))
    if ours == theirs:
        verify(ours, ours, theirs, merged)   # only checks the result
        return
    if base is None:
        bases = git.bases(a, b)
        if len(bases) > 1:
            # #10854 : a lot that embeds another lot's freeze and later merged
            # the target (criss-cross) has two bases with the composed prefix
            verify(_virtual_base(git, bases), ours, theirs, merged)
            return
        base_commit = bases[0] if bases else None
    else:
        base_commit = base
    base_blob = git.blob("%s:%s" % (base_commit, PATH)) if base_commit else None
    verify(base_blob, ours, theirs, merged)


def _virtual_base(git: Git, bases: list[str], depth: int = 0) -> bytes | None:
    """#10854 : the file at the virtual base of two merge bases, as git's
    recursive strategy builds it: the key union of both bases over their own
    base. More than two bases, a deep recursion, a side deleting the file or
    a key divergent between the bases is refused, never chosen."""
    if len(bases) != 2 or depth > 4:
        raise UnionRefused("%s union refused: %d merge bases, both sides changed "
                           "the file" % (PATH, len(bases)))
    first, second = (git.blob("%s:%s" % (commit, PATH)) for commit in bases)
    if first == second:
        return first
    inner = git.bases(*bases)
    if len(inner) > 1:
        under = _virtual_base(git, inner, depth + 1)
    else:
        under = git.blob("%s:%s" % (inner[0], PATH)) if inner else None
    if first is None or second is None:
        if under is None and first is None and second is None:
            return None
        raise UnionRefused("%s union refused: file absent from one merge base" % PATH)
    return merge(under, first, second)


def merge_tree(repo: str, a: str, b: str, *, env: dict | None = None,
               config=(), base: str | None = None,
               favor: str | None = None) -> dict:
    """`git merge-tree --write-tree` of `b` into `a`, this file merged key by
    key: `{tree, conflicts, refused, written}`. `tree` is the merged tree
    (None while a conflict remains), `written` the tree git wrote, markers
    included, the union applied when it holds; `conflicts` the paths still
    conflicted (`None`: git could not merge), `refused` the named refusal of
    the union, if any. `base` imposes the merge base (a cherry-pick replay)
    and `favor` (`ours` = `a`, `theirs` = `b`) passes git's `-X` option; the
    key union is still verified against that explicit base (#10825). Every
    gate that recomputes a merge tree uses this, so the train's commit, the
    packet's and the CI composition's trees are the same."""
    git = Git(repo, env=env, config=config)
    args = ["merge-tree", "--write-tree", "-z", "--no-messages"]
    if base:
        args += ["--merge-base", base]
    if favor:
        if favor not in ("ours", "theirs"):
            raise ValueError("favor: ours or theirs")
        args += ["-X", favor]
    proc = git(*args, a, b)
    if proc.returncode not in (0, 1):
        return {"tree": None, "conflicts": None, "refused": None,
                "error": proc.stderr.decode("utf-8", "replace").strip()[-300:]
                or "git merge-tree rc=%d" % proc.returncode}
    out = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    tree = out[0] if out else ""
    stages: dict[str, dict[int, tuple[str, str]]] = {}
    for entry in out[1:] if proc.returncode == 1 else ():
        info, _, path = entry.partition("\t")
        parts = info.split()
        if len(parts) != 3 or not path:
            return {"tree": None, "conflicts": None, "refused": None,
                    "error": "unreadable merge-tree entry: %s" % entry[:200]}
        stages.setdefault(path, {})[int(parts[2])] = (parts[0], parts[1])
    conflicts, refused = sorted(stages), None
    try:
        if PATH not in stages:
            _verify_commits(git, a, b, git.blob("%s:%s" % (tree, PATH)), base=base)
        else:
            one = stages[PATH]
            union = merge(*(git.blob(one[n][1]) if n in one else None for n in (1, 2, 3)))
            tree = _replace(git, tree, one[2][0], union)
            conflicts.remove(PATH)
    except UnionRefused as exc:
        refused = str(exc)
        conflicts = sorted(set(conflicts) | {PATH})
    return {"tree": None if conflicts else tree, "conflicts": conflicts,
            "refused": refused, "written": tree}


def _replace(git: Git, tree: str, mode: str, content: bytes) -> str:
    """`tree` with `PATH` set to `content`, through a private index."""
    blob = git("hash-object", "-w", "--stdin", stdin=content)
    if blob.returncode:
        raise UnionRefused("%s union refused: cannot write the union" % PATH)
    with tempfile.TemporaryDirectory(prefix="ameesh-union-") as scratch:
        env = {"GIT_INDEX_FILE": os.path.join(scratch, "index")}
        steps = (("read-tree", tree),
                 ("update-index", "--add", "--cacheinfo",
                  "%s,%s,%s" % (mode, blob.stdout.decode().strip(), PATH)),
                 ("write-tree",))
        for step in steps:
            proc = git(*step, env=env)
            if proc.returncode:
                raise UnionRefused("%s union refused: cannot write the union tree (%s)"
                                   % (PATH, proc.stderr.decode("utf-8", "replace")
                                      .strip()[:200]))
    return proc.stdout.decode().strip()


def _stage(cwd: str, n: int) -> bytes | None:
    return Git(cwd).blob(":%d:%s" % (n, PATH))


def resolve_index(cwd: str, files) -> list[str]:
    """In a worktree where `git merge` (into HEAD, from MERGE_HEAD) stopped:
    when `PATH` is among the unmerged `files`, writes and stages its union;
    when git merged it cleanly while both sides changed it, checks that the
    line merge means the key union. Returns the paths it resolved (`[]` or
    `[PATH]`). Raises `UnionRefused`; the caller aborts the merge before any
    rerere, so a recorded resolution never hides a divergent key."""
    git = Git(cwd)
    if PATH not in files:
        if git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            _verify_commits(git, "HEAD", "MERGE_HEAD", git.blob(":0:%s" % PATH))
        return []
    merged = merge(_stage(cwd, 1), _stage(cwd, 2), _stage(cwd, 3))
    with open(os.path.join(cwd, PATH), "wb") as fh:
        fh.write(merged)
    proc = git("add", "--", PATH)
    if proc.returncode:
        raise UnionRefused("%s union refused: cannot stage the union (%s)" % (
            PATH, proc.stderr.decode("utf-8", "replace").strip()[:200]))
    return [PATH]

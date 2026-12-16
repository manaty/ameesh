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


def _git(cwd: str, *args: str, stdin: bytes | None = None):
    return subprocess.run(["git", "-C", cwd, *args], input=stdin,
                          capture_output=True, timeout=120, check=False)


def _stage(cwd: str, n: int) -> bytes | None:
    proc = _git(cwd, "show", ":%d:%s" % (n, PATH))
    return proc.stdout if proc.returncode == 0 else None


def resolve_index(cwd: str, files) -> list[str]:
    """In a worktree left by a conflicted `git merge`: when `PATH` is among
    the unmerged `files`, writes and stages its union. Returns the paths it
    resolved (`[]` or `[PATH]`). Raises `UnionRefused` (the file is left
    as git rendered it)."""
    if PATH not in files:
        return []
    merged = merge(_stage(cwd, 1), _stage(cwd, 2), _stage(cwd, 3))
    with open(os.path.join(cwd, PATH), "wb") as fh:
        fh.write(merged)
    proc = _git(cwd, "add", "--", PATH)
    if proc.returncode:
        raise UnionRefused("%s union refused: cannot stage the union (%s)" % (
            PATH, proc.stderr.decode("utf-8", "replace").strip()[:200]))
    return [PATH]

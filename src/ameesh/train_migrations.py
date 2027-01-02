# SPDX-License-Identifier: AGPL-3.0-only
"""#2400: land-time migration numbering in the train composition.

The frozen head of a member and its verdicts are never rewritten. The train
merges that head, then continues the target's migration numbering with the
files the merge adds (#702). Historical migrations are never touched: a member
that modifies or deletes one is deferred for an explicit reviewed delta.

The transform is deterministic and local to the train's private clone. It
executes no SQL and writes no remote ref. L122 reservations are moved before
publication and released after landing by ``Allocator``; the mapping itself
travels in the immutable train plan and in the final commit message.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass

from . import migrations, plan_git, resolutions, staging_migrations
from .db import DbError, is_unique_violation
from .train import HolderFirst, MemberDeferred, TrainError

#: a numbered migration file, any width (Nexlink 3, ameesh 4)
MIGRATION = re.compile(r"^(\d+)_(.+)\.sql$")
#: a companion of a migration: same numeric prefix, `_` or `-` separator
COMPANION = re.compile(r"^(\d+)([_-])(.*)$")
MAX_NUMBER = 9999
#: modes Git may report for a regular file; a symlink or submodule is refused
REGULAR = ("100644", "100755")
#: #10845 : suffix of a slot the train derived from a named slot
_CARRIED = re.compile(r"\.train-\d+$")


@dataclass(frozen=True)
class Layout:
    """Where a project keeps its migrations and how wide its numbers are."""

    directory: str
    width: int
    #: #11412 : `numbered` (réservation L122, contiguïté) ou `timestamp`
    #: (horodatage posé ici, à la composition ; aucune réservation)
    numbering: str = migrations.NUMBERED

    @property
    def stamped(self) -> bool:
        return self.numbering == migrations.TIMESTAMP

    def label(self, number: int) -> str:
        return str(int(number)).zfill(self.width)

    def under(self, path: str) -> bool:
        return path.startswith(self.directory + "/")


def layout(project) -> Layout | None:
    """The migration layout of a radar project, or None when it has none.

    #7795: the width is declared (`migrations_width`) or read from the
    project's own migration files; no repository slug is compiled.

    #10301: a project built for a train composition may not name the
    directory (`train.projects` declares no migrations, unlike the radar); its
    own clone names it then, with the same reader. An explicit declaration
    still wins; a clone with no migrations directory stays without one.
    """
    directory = (getattr(project, "migrations", "") or "").strip().strip("/")
    if not directory:
        inferred = migrations.inferred_layout(
            str(getattr(project, "repo", "") or ""),
            str(getattr(project, "github", "") or ""))
        return None if inferred is None else Layout(inferred.directory, inferred.width)
    return Layout(directory, migrations.width_of(project))


def with_numbering(target: Layout | None, path: str, ref: str) -> Layout | None:
    """#11412 : ``target`` avec le mode de numérotation que la cible déclare.

    Lu une fois au commit ``ref`` (la base du train) : un membre qui change le
    réglage ne vaut qu'au paquet suivant. Un réglage illisible refuse la
    composition (jamais un repli sur la numérotation)."""
    if target is None:
        return None
    try:
        mode = migrations.numbering_at(path, ref)
    except migrations.NumberingError as exc:
        raise TrainError(str(exc)) from exc
    if mode == target.numbering:
        return target
    return Layout(target.directory, target.width, mode)


def _run(path: str, *args: str):
    return resolutions._run(path, *args)


def _git_out(path: str, *args: str) -> str:
    return plan_git._out(path, *args)


def _diff(path: str, base: str, head: str) -> list[tuple[str, str]]:
    """(status, path) of the changed files, NUL-safe and rename-free.

    ``--no-renames`` keeps a rename as a deletion plus an addition: a
    historical migration can never hide behind a rename.
    """
    proc = _run(path, "diff", "--name-status", "-z", "--no-renames",
                "--no-ext-diff", base, head, "--")
    if proc.returncode:
        raise TrainError("cannot read migration diff %s..%s" % (base, head))
    fields = proc.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise TrainError("unreadable migration diff")
    return [(os.fsdecode(fields[i]), os.fsdecode(fields[i + 1]))
            for i in range(0, len(fields), 2)]


def _numbered(path: str, ref: str, target: Layout) -> dict[int, list[str]]:
    proc = _run(path, "ls-tree", "-r", "--name-only", ref, "--", target.directory + "/")
    if proc.returncode:
        raise TrainError("cannot read migrations at %s" % ref)
    found: dict[int, list[str]] = {}
    for name in resolutions._text(proc).splitlines():
        match = MIGRATION.match(os.path.basename(name))
        if match:
            found.setdefault(int(match.group(1)), []).append(name)
    return found


def maximum(path: str, ref: str, target: Layout) -> int:
    """The highest migration number already present in ``ref`` (0 if none)."""
    return max(_numbered(path, ref, target), default=0)


def _mode(path: str, ref: str, name: str) -> str:
    proc = _run(path, "ls-tree", ref, "--", name)
    if proc.returncode:
        raise TrainError("cannot read %s at %s" % (name, ref))
    line = resolutions._text(proc).strip()
    if not line:
        return ""
    fields = line.split(None, 3)
    return fields[0] if fields else ""


def _read(path: str, ref: str, name: str) -> bytes:
    proc = _run(path, "cat-file", "blob", "%s:%s" % (ref, name))
    if proc.returncode:
        raise TrainError("cannot read %s at %s" % (name, ref))
    return proc.stdout


def _write(path: str, ref: str, name: str, content: bytes) -> None:
    """Write one blob into the checked-out tree, never a symlink or submodule."""
    mode = _mode(path, ref, name)
    if mode not in REGULAR:
        raise TrainError("migration artifact %s is not a regular file" % name)
    destination = os.path.join(path, name)
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    with open(destination, "wb") as fh:
        fh.write(content)
    if mode == "100755":
        os.chmod(destination, 0o755)


def _decode(data: bytes, name: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TrainError("migration artifact %s is not UTF-8" % name) from exc


def _comment_numbers(text: str, old: int, new: int) -> str:
    """Rewrite the old number only in comment lines of a renamed artifact.

    A SQL/script comment that names the migration is a trace, not a literal:
    code, strings and test fixtures keep their bytes so an incidental number
    can never change behavior. Path references are handled separately by their
    exact file name. Shared with the staging gate since #10865.
    """
    return migrations.comment_number_rewrite(text, old, new)


def _rename(row: dict, name: str, reason: str) -> MemberDeferred:
    return MemberDeferred(row, "migration %s: %s" % (name, reason))


def _optional_read(path: str, ref: str, name: str) -> bytes | None:
    mode = _mode(path, ref, name)
    if not mode:
        return None
    if mode not in REGULAR:
        raise TrainError("staging artifact %s is not a regular file" % name)
    return _read(path, ref, name)


def _substitute_names(value, names: dict[str, str], pattern):
    """Rewrite renumbered basenames in a declaration entry (its restore path)."""
    if pattern is None:
        return value
    if isinstance(value, str):
        return pattern.sub(lambda match: names[match.group()], value)
    if isinstance(value, list):
        return [_substitute_names(item, names, pattern) for item in value]
    if isinstance(value, dict):
        return {key: _substitute_names(item, names, pattern)
                for key, item in value.items()}
    return value


#: sentinel: the staging policy is unreadable (not a schema-v1-like object)
_UNREADABLE_POLICY = object()


def _rewrite_staging_policy(text: bytes, renames: dict[str, str],
                            names: dict[str, str], old_bytes: dict[str, bytes],
                            new_bytes: dict[str, bytes], row: dict):
    """#10710, #10865: move the staging declaration key with its migration.

    A declaration is keyed by migration path and carries the SQL checksum. When
    the renumbering leaves the migration bytes (and so its checksum) identical,
    or transforms them by the deterministic renumbering only (comment numbers
    and renamed basenames, #10865), and the declaration is bound to the old
    checksum, its key, restore path and other string path references follow the
    path correspondence; its checksum follows the new bytes. Any other content
    change is never silently re-bound: the declaration stays untouched under
    its old key, so the staging gate keeps refusing it. Returns None when the
    file is not a readable policy or no declaration moves.
    """
    try:
        data = json.loads(text.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _UNREADABLE_POLICY
    if not isinstance(data, dict) or not isinstance(data.get("declarations"), dict):
        return _UNREADABLE_POLICY
    declarations = data["declarations"]
    pattern = None
    if names:
        pattern = re.compile("|".join(re.escape(name) for name in
                                     sorted(names, key=len, reverse=True)))
    moves: dict[str, tuple[str, dict]] = {}
    for old_path, new_path in sorted(renames.items()):
        if old_path not in old_bytes or old_path not in new_bytes:
            continue
        entry = declarations.get(old_path)
        if not isinstance(entry, dict):
            continue
        old_data, new_data = old_bytes[old_path], new_bytes[old_path]
        old_sum = hashlib.sha256(old_data).hexdigest()
        new_sum = hashlib.sha256(new_data).hexdigest()
        if entry.get("checksum") != old_sum:
            continue
        old_number = migrations.numbered_basename_number(old_path)
        new_number = migrations.numbered_basename_number(new_path)
        moved_only = old_sum == new_sum or (
            old_number is not None and new_number is not None
            and migrations.renumber_equivalent(
                old_data, new_data, old_number, new_number, names))
        if not moved_only:
            continue
        moved_entry = dict(_substitute_names(entry, names, pattern))
        if new_sum != old_sum:
            moved_entry["checksum"] = new_sum
        moves[old_path] = (new_path, moved_entry)
    if not moves:
        return None
    staying = set(declarations) - set(moves)
    destinations = set()
    for old_path, (new_path, _entry) in sorted(moves.items()):
        if new_path in destinations:
            raise _rename(row, old_path, "two declarations would share %s" % new_path)
        destinations.add(new_path)
        if new_path in staying:
            raise _rename(row, old_path,
                          "staging declaration destination %s already exists" % new_path)
    updated = {key: value for key, value in declarations.items() if key not in moves}
    for _old_path, (new_path, entry) in sorted(moves.items(),
                                               key=lambda item: item[1][0]):
        updated[new_path] = entry
    data = dict(data)
    data["declarations"] = {key: updated[key] for key in sorted(updated)}
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _rebind_declaration_file(text: bytes, old_path: str, old_data: bytes,
                             new_data: bytes, renames: dict[str, str],
                             names: dict[str, str]) -> bytes | None:
    """#11412 : the own-file declaration with its checksum on the new bytes.

    Only a declaration bound to the old bytes, whose SQL changed by the
    deterministic renumbering alone, is re-bound; anything else is left for
    the staging gate to refuse. None when nothing changes."""
    old_sum = hashlib.sha256(old_data).hexdigest()
    new_sum = hashlib.sha256(new_data).hexdigest()
    if old_sum == new_sum:
        return None
    try:
        entry = json.loads(text.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(entry, dict) or entry.get("checksum") != old_sum:
        return None
    old_number = migrations.numbered_basename_number(old_path)
    new_number = migrations.numbered_basename_number(renames[old_path])
    if (old_number is None or new_number is None
            or not migrations.renumber_equivalent(old_data, new_data, old_number,
                                                  new_number, names)):
        return None
    entry = dict(entry, checksum=new_sum)
    return (json.dumps(entry, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _signed_migrations(path: str, head: str, renames: dict[str, str],
                       target: Layout, policy_path: str) -> set[str]:
    """#11840 : renamed migrations whose bytes an owner signature binds.

    A migration whose staging declaration (own file or common policy) binds
    its exact checksum to a signed decision (`decision`), or any migration of
    a project that signs at freeze (`sign_at_freeze`, sums by logical name,
    #11421), is renamed with its bytes unchanged: rewriting its own number in
    a comment would change the sum the owner signed (`approved_sha256`). Its
    declaration keeps that checksum and follows the new path."""
    candidates = [name for name in renames if target.under(name)
                  and MIGRATION.match(os.path.basename(name))]
    if not candidates:
        return set()
    policy = {}
    data = _optional_read(path, head, policy_path)
    if data is not None:
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            value = json.loads(data.decode("utf-8"))
            if isinstance(value, dict):
                policy = value
    declarations = policy.get("declarations")
    declarations = declarations if isinstance(declarations, dict) else {}
    at_freeze = policy.get(staging_migrations.SIGN_AT_FREEZE) is True
    signed = set()
    for name in candidates:
        if at_freeze:
            signed.add(name)
            continue
        entry = declarations.get(name)
        own = _optional_read(path, head, staging_migrations.declaration_file(name))
        if own is not None:
            with contextlib.suppress(UnicodeDecodeError, ValueError):
                entry = json.loads(own.decode("utf-8"))
        if not isinstance(entry, dict) or type(entry.get("decision")) is not int:
            continue
        if entry.get("checksum") == hashlib.sha256(_read(path, head, name)).hexdigest():
            signed.add(name)
    return signed


def commit_present(path: str, sha: str) -> bool:
    """#10879 : le commit exact est-il lisible dans le clone ?"""
    if not sha or not isinstance(sha, str):
        return False
    return _run(path, "cat-file", "-e", sha + "^{commit}").returncode == 0


def precheck_additions(path: str, base: str, head: str,
                       target: Layout) -> list[tuple[int, str]] | None:
    """#10879 : migrations numérotées que la fusion de ``head`` sur ``base``
    ajoute, lues sans toucher l'arbre de travail ni les réservations.

    None quand la composition normale doit trancher : fusion en conflit,
    lecture impossible, nom de migration invalide ou numéro hors bornes.
    La fusion est calculée par ``git merge-tree`` : une base plus récente que
    le gel du lot n'apparaît pas comme une suppression, et les ajouts sont
    ceux de la fusion réelle (même quand ``base`` contient déjà le fichier).
    """
    proc = _run(path, "merge-tree", "--write-tree", "--no-messages", base, head)
    if proc.returncode:
        return None
    lines = resolutions._text(proc).splitlines()
    tree = lines[0].strip() if lines else ""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        return None
    try:
        changes = _diff(path, base, tree)
    except TrainError:
        return None
    numbered = []
    for status, name in changes:
        if status != "A" or not target.under(name) or not name.endswith(".sql"):
            continue
        match = MIGRATION.match(os.path.basename(name))
        if match is None:
            return None
        number = int(match.group(1))
        if not 1 <= number <= MAX_NUMBER:
            return None
        numbered.append((number, name))
    numbered.sort()
    return numbered


def rewrite(path: str, base: str, head: str, target: Layout, row: dict, *,
            expected: dict | list | None = None, allocator=None,
            now=None) -> dict | None:
    """Renumber the migrations one clean merge adds, and return the new tree.

    ``base`` is the composed prefix, ``head`` the merge commit of ``row``.
    The member's frozen commit is untouched. ``expected`` (the persisted plan
    entries of this lot) makes a reconstruction verify the same old and new
    numbers instead of allocating again; one dict is accepted for a lot with a
    single migration. Without it, ``allocator`` reserves each new number
    before the tree is written. #2481 : a lot may add several migrations; they
    take the next contiguous numbers in file order, and each keeps its own
    ``reserved``/``landed`` mapping and companion files.

    #11412 : in timestamp mode (``target.stamped``) each added migration
    takes a composition timestamp strictly above the composed prefix
    (``now``, the clock by default), never a reserved number: ``allocator``
    is not called and nothing waits for another lot's number.

    Returns ``{"tree", "migrations"}`` when the merge adds a migration, else
    None.
    """
    changes = _diff(path, base, head)
    historical = [name for status, name in changes
                  if status in ("M", "D", "T") and target.under(name)]
    if historical:
        raise _rename(row, historical[0],
                      "a historical migration cannot be changed by composition")
    added = [(status, name) for status, name in changes if status == "A"]
    numbered = []
    for status, name in added:
        if not target.under(name) or not name.endswith(".sql"):
            continue
        match = MIGRATION.match(os.path.basename(name))
        if match is None:
            raise _rename(row, name, "a migration file must be <number>_<name>.sql")
        number = int(match.group(1))
        if target.stamped:
            # #11412 : l'horodatage de l'auteur est provisoire ; même largeur
            # que celui de la composition, pour que la trace de renommage se
            # lise au gel de staging (`_train_mapping`)
            if len(match.group(1)) != migrations.STAMP_WIDTH or not migrations.is_stamp(number):
                raise _rename(row, name, "timestamp numbering: a migration file must be "
                                         "<YYYYMMDDHHMMSS>_<name>.sql")
        elif not 1 <= number <= MAX_NUMBER:
            raise _rename(row, name, "migration number outside 0001-9999")
        numbered.append((number, name, match.group(1)))
    if not numbered:
        if expected:
            raise TrainError("persisted migration mapping names lot #%s but the merge "
                             "adds no migration" % row["work_item_id"])
        return None
    numbered.sort(key=lambda entry: (entry[0], entry[1]))
    prefixes = {old: prefix for old, _, prefix in numbered}
    # The member's own additions are already in ``head``: the target's
    # numbering is the one of the composed prefix before this merge.
    if target.stamped:
        if len({old for old, _name, _prefix in numbered}) != len(numbered):
            raise _rename(row, numbered[-1][1],
                          "two migrations of the lot share one timestamp")
        if expected is not None:
            # a reconstruction replays the persisted stamps, never the clock
            entries = [expected] if isinstance(expected, dict) else list(expected)
            landed = sorted(entry.get("landed") for entry in entries
                            if isinstance(entry, dict))
        else:
            try:
                landed = migrations.next_stamps(maximum(path, base, target),
                                                len(numbered), now)
            except migrations.NumberingError as exc:
                raise _rename(row, numbered[-1][1], str(exc))
        if len(landed) != len(numbered):
            raise TrainError("persisted migration mapping no longer belongs to lot #%s"
                             % row["work_item_id"])
        assigned = [(old, new, name)
                    for (old, name, _prefix), new in zip(numbered, landed)]
    else:
        first = maximum(path, base, target) + 1
        if first + len(numbered) - 1 > MAX_NUMBER:
            raise _rename(row, numbered[-1][1], "no migration number left")
        assigned = [(old, first + offset, name)
                    for offset, (old, name, _prefix) in enumerate(numbered)]
    new_for_old = {old: new for old, new, _name in assigned}
    expected_by_reserved = None
    if expected is not None:
        entries = [expected] if isinstance(expected, dict) else list(expected)
        if not entries or not all(isinstance(entry, dict) for entry in entries):
            raise TrainError("persisted migration mapping no longer belongs to lot #%s"
                             % row["work_item_id"])
        expected_by_reserved = {}
        for entry in entries:
            if (entry.get("work_item_id") != row["work_item_id"]
                    or not isinstance(entry.get("reserved"), int)
                    or not isinstance(entry.get("landed"), int)
                    or entry["reserved"] in expected_by_reserved):
                raise TrainError("persisted migration mapping no longer belongs to lot #%s"
                                 % row["work_item_id"])
            expected_by_reserved[entry["reserved"]] = entry
        if set(expected_by_reserved) != set(new_for_old) or any(
                expected_by_reserved[old]["landed"] != new
                for old, new, _name in assigned):
            raise TrainError("persisted migration mapping no longer belongs to lot #%s"
                             % row["work_item_id"])
    source_old = {}
    for status, name in added:
        base_name = os.path.basename(name)
        match = COMPANION.match(base_name)
        if match is None or match.group(2) not in ("_", "-"):
            continue
        old = int(match.group(1))
        if old not in new_for_old or new_for_old[old] == old:
            continue
        source_old[name] = old
    renames: dict[str, str] = {}
    for name, old in sorted(source_old.items()):
        base_name = os.path.basename(name)
        old_prefix = prefixes[old]
        new = new_for_old[old]
        new_prefix = str(new).zfill(len(old_prefix))
        destination = os.path.join(os.path.dirname(name),
                                   new_prefix + base_name[len(old_prefix):])
        if destination == name:
            continue
        if destination in renames.values():
            raise _rename(row, name, "two companions would share %s" % destination)
        renames[name] = destination
    for name, destination in sorted(renames.items()):
        if destination not in renames and _mode(path, head, destination):
            raise _rename(row, name, "destination %s already exists" % destination)
    files_by_old: dict[int, list[dict]] = {old: [] for old, new, _name in assigned
                                           if new != old}
    for old_name, new_name in sorted(renames.items()):
        files_by_old[source_old[old_name]].append({"from": old_name, "to": new_name})
    for old, new, name in assigned:
        if new != old and name not in renames:
            raise _rename(row, name, "the added migration itself is missing")
    entries = [dict(work_item_id=row["work_item_id"], reserved=old, landed=new,
                    files=files_by_old.get(old, []))
               for old, new, _name in assigned]
    if expected_by_reserved is not None:
        for entry in entries:
            if expected_by_reserved[entry["reserved"]].get("files") != entry["files"]:
                raise TrainError("persisted migration files changed for lot #%s"
                                 % row["work_item_id"])
    if allocator is not None and expected is None and not target.stamped:
        for old, new, _name in assigned:
            allocator.reserve(row, path, old, new, target, base=base)
    if not renames:
        # The member already continues the target: no byte changes, but the
        # reservations are still moved before publication.
        return dict(tree=_git_out(path, "rev-parse", head + "^{tree}"),
                    migrations=entries)
    names = migrations.renumber_basenames(sorted(renames.items()))
    rewritten: dict[str, bytes] = {}
    policy_path = staging_migrations.POLICY_PATH
    signed = _signed_migrations(path, head, renames, target, policy_path)
    for status, name in changes:
        if status not in ("A", "M") or name == policy_path or name in signed:
            continue
        data = _read(path, head, name)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            if name in renames:
                raise _rename(row, name, "a renamed artifact must be UTF-8")
            continue
        if name in renames:
            changed = migrations.renumber_artifact_text(
                text, source_old[name], new_for_old[source_old[name]], names)
        else:
            changed = migrations.substitute_renamed_basenames(text, names)
        if changed != text:
            rewritten[name] = changed.encode("utf-8")
    old_bytes = {old_name: _read(path, head, old_name) for old_name in renames}
    new_bytes = {old_name: rewritten.get(old_name, data)
                 for old_name, data in old_bytes.items()}
    for old_name, declaration_name in sorted(
            (old_name, staging_migrations.declaration_file(old_name))
            for old_name in renames):
        if declaration_name not in renames:
            continue
        # #11412 : an own-file declaration is a companion (same prefix): it is
        # renamed and its paths substituted above; its checksum follows the
        # deterministic renumbering of its SQL, like the common file's entry
        rebound = _rebind_declaration_file(
            rewritten.get(declaration_name, _read(path, head, declaration_name)),
            old_name, old_bytes[old_name], new_bytes[old_name], renames, names)
        if rebound is not None:
            rewritten[declaration_name] = rebound
    policy_data = _optional_read(path, head, policy_path)
    if policy_data is not None:
        policy_text = _rewrite_staging_policy(
            policy_data, renames, names, old_bytes, new_bytes, row)
        if policy_text is _UNREADABLE_POLICY and any(
                status in ("A", "M") and name == policy_path
                for status, name in changes):
            # Unreadable policy: keep the previous textual path substitution;
            # the staging gate will still refuse a malformed policy.
            try:
                policy_source = policy_data.decode("utf-8")
            except UnicodeDecodeError:
                policy_source = None
            policy_text = None
            if policy_source is not None:
                changed = migrations.substitute_renamed_basenames(
                    policy_source, names)
                if changed != policy_source:
                    policy_text = changed.encode("utf-8")
        elif policy_text is _UNREADABLE_POLICY:
            policy_text = None
        if policy_text is not None and policy_text != policy_data:
            rewritten[policy_path] = policy_text
    resolutions._check(_run(path, "checkout", "-q", "-f", "--detach", head),
                       "checkout migration composition")
    for name, content in rewritten.items():
        _write(path, "HEAD", name, content)
    # Stage every source before writing destinations: one destination may
    # still be another migration's source. Moving preserves executable modes.
    with tempfile.TemporaryDirectory(prefix=".migration-renames-", dir=path) as tmp:
        staged = []
        for index, (old_name, new_name) in enumerate(renames.items()):
            source = os.path.join(tmp, str(index))
            os.replace(os.path.join(path, old_name), source)
            staged.append((source, new_name))
        for source, new_name in staged:
            destination = os.path.join(path, new_name)
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            os.replace(source, destination)
    touched = sorted(set(rewritten) | set(renames) | set(renames.values()))
    proc = _run(path, "add", "-A", "--", *touched)
    if proc.returncode:
        raise TrainError("cannot stage migration renumbering: %s"
                         % resolutions._err(proc)[:300])
    tree = _git_out(path, "write-tree")
    return dict(tree=tree, migrations=entries)


def audit(path: str, base: str, head: str, target: Layout) -> None:
    """Fail closed unless the additions continue the base's numbering exactly.

    Historical migrations stay byte-identical; every addition is numbered
    ``maximum+1 … maximum+n`` without a gap or a duplicate (#702).
    """
    changes = _diff(path, base, head)
    historical = [name for status, name in changes
                  if status in ("M", "D", "T") and target.under(name)]
    if historical:
        raise TrainError("train changed a historical migration: %s" % historical[0])
    added = []
    for status, name in changes:
        if status != "A" or not target.under(name) or not name.endswith(".sql"):
            continue
        match = MIGRATION.match(os.path.basename(name))
        if match is None:
            raise TrainError("train added an invalid migration name: %s" % name)
        added.append(int(match.group(1)))
    if not added:
        return
    floor = maximum(path, base, target)
    if target.stamped:
        # #11412 : strictly increasing composition stamps above the base, no
        # contiguity (a stamp leaves no gap to fill)
        ordered = sorted(added)
        if (len(set(ordered)) != len(ordered) or ordered[0] <= floor
                or not all(migrations.is_stamp(number) for number in ordered)):
            raise TrainError("train migration timestamps are not strictly above %d: %s"
                             % (floor, ordered))
        return
    expected = list(range(floor + 1, floor + 1 + len(added)))
    if sorted(added) != expected:
        raise TrainError("train migration numbering is not contiguous: %s (expected %s)"
                         % (sorted(added), expected))


def guard_transport(path: str, base: str, head: str, target: Layout, row: dict) -> None:
    """Refuse a qualified transport that carries an unrenumbered migration.

    A transport receipt freezes its tree and delta, so composition cannot
    renumber it without invalidating the qualification it was reviewed under.
    The member is deferred: its migration must be renumbered before the
    transport is qualified (or it takes the direct-merge path).
    """
    changes = _diff(path, base, head)
    historical = [name for status, name in changes
                  if status in ("M", "D", "T") and target.under(name)]
    if historical:
        raise _rename(row, historical[0],
                      "a historical migration cannot be changed by composition")
    added = [name for status, name in changes
             if status == "A" and target.under(name) and name.endswith(".sql")]
    if added:
        raise _rename(row, added[0],
                      "a qualified transport cannot carry an unrenumbered migration")


#: raison du report d'un membre dont `Allocator.reserve` est refusé
_DEFERRED = "migration %s -> %s: %s"


def reservation_holder(reason) -> tuple[str, str] | None:
    """#10728 : (numéro, détenteur) d'un report pour numéro déjà réservé.

    Lit la raison écrite par `Allocator.reserve` autour du refus
    `work.MIGRATION_HELD`, ancrée au début : un report par dépendance
    (« depends on deferred #… ») ne compte pas. Détenteur « ? » : réservation
    concurrente au détenteur illisible. None pour toute autre raison.
    """
    from . import work

    match = re.match(r"migration \S+ -> \S+: " + work.MIGRATION_HELD_RE.pattern,
                     reason or "")
    return (match.group(1), match.group(3)) if match else None


class Allocator:
    """L122 side of the composition: add the new slots, release all at landing.

    The caller must hold the target reservation. ``reserve`` runs before the
    train branch is published; a refusal names the member and defers it rather
    than publishing a package whose number is not reserved.

    #2481 : a lot may hold several reservations, so ``reserve`` ADDS the
    composition number to the lot's slots instead of replacing its previous
    one. The old number stays reserved until landing (a failed or superseded
    package therefore leaves its slots on the lot, and a retry can add more);
    ``landed`` releases every slot at once, and the plan carries the
    authoritative old -> new mapping. Releasing the previous number earlier
    would require a batch release after all the lot's new numbers are taken,
    which the one-number contract of ``work.reserve_migration`` does not
    express.
    """

    def __init__(self, db, cfg=None, *, actor: str = "ameesh train", pilot=None):
        self.db, self.cfg, self.actor = db, cfg, actor
        # #10724 : the project pilot reader, read once and before any transfer
        # transaction (the registry is never read under the repository lock).
        self._pilot_reader, self._pilot = pilot, None
        self._before = self._after = self._wave = self._ceded = frozenset()

    def scope(self, *, before=(), after=(), wave=(), ceded=()) -> None:
        """#10854 : the member being composed sits after the lots ``before``
        and ahead of ``after`` in this plan; ``wave`` are the lots of this
        train (queued or ejected) that the train renumbers at their own
        composition. A legacy number held by a lot ``before`` (a stale slot of
        an earlier pass) or by a lot of the wave absent from this plan
        (deferred in this pass) is ceded to the member; a number held by a
        lot ``after`` makes the composition try that lot first, unless the
        composition already asked it to cede (``ceded``: it depends on the
        member it blocks)."""
        self._ceded = frozenset(int(lot) for lot in ceded)
        self._before = frozenset(int(lot) for lot in before)
        self._after = frozenset(int(lot) for lot in after)
        self._wave = frozenset(int(lot) for lot in wave)

    def pilot(self) -> str:
        if self._pilot is None:
            self._pilot = ""
            if self._pilot_reader is not None:
                with contextlib.suppress(Exception):
                    self._pilot = self._pilot_reader(self.db) or ""
        return self._pilot

    def reserve(self, row: dict, path: str, old: int, number: int,
                target: Layout, *, base: str | None = None) -> None:
        """Reserve ``number`` for the member, keeping its previous slots.

        The reservation is added before the rewritten tree is published; a
        refusal is a member deferral, never a package with an unreserved
        number. The previous number (``old``) is not released here: the plan's
        mapping keeps it meaningful until the lot lands and ``landed`` frees
        the whole set.

        #10582, #10845 : a lot holding named slots (L122 ``--slot``) is
        covered by them (``_named``), never through the legacy path (which
        refuses named lots). ``base`` is the composed prefix.
        """
        from . import work

        if self._named(row, path, old, number, target, base):
            return
        pilot = self.pilot()
        lot = int(row["work_item_id"])
        ready = (self._before | (self._wave - self._after) | self._ceded) - {lot}
        try:
            work.reserve_migration(
                self.db, row["work_item_id"], number, repo=path, cfg=self.cfg,
                actor=self.actor, skip_branches=(row.get("branch") or "",),
                skip_worktree=True, target=row.get("target"),
                preempt=lambda tx, holder, member, after: self._notify_transfer(
                    tx, holder, member, after, target.label(number), pilot,
                    row.get("frozen_sha") or ""),
                preempt_context="frozen %s" % (row.get("frozen_sha") or "unknown"),
                preempt_wave=ready)
        except work.WorkError as exc:
            reason = _DEFERRED % (target.label(old), target.label(number), exc)
            held = reservation_holder(reason)
            if held and held[1].isdigit() and int(held[1]) in self._after:
                raise HolderFirst(row, reason, int(held[1])) from exc
            raise MemberDeferred(row, reason) from exc
        except Exception as exc:
            raise TrainError("cannot reserve migration %s -> %s for lot #%s: %s" % (
                target.label(old), target.label(number), row["work_item_id"], exc)) from exc

    def _named_slots(self, lot: int):
        """#10879 : créneaux nommés actifs du lot, None si illisibles."""
        from . import storage

        try:
            rows = storage.of(self.db).migration_reservations.for_lot(int(lot))
        except Exception:
            return None
        return [slot for slot in rows
                if slot["status"] == "reserved" and slot["slot"] != "default"
                and not (slot["slot"] == "legacy-%d" % int(slot["number"])
                         and slot.get("target_sha") is None)]

    def precheck(self, row: dict, old: int, number: int, target: Layout) -> bool:
        """#10879 : prédit le refus de ``reserve`` pour ce numéro, sans écrire
        ni scanner les auteurs.

        True si le numéro est libre, déjà tenu par le lot, ou serait cédé par
        le transfert ; False quand seul le chemin normal peut trancher
        (créneaux nommés, lecture impossible, état inattendu). Un refus avéré
        lève le même ``MemberDeferred``/``HolderFirst`` et le même motif que
        ``reserve``, pour que l'alerte groupée #10728 reste unique.
        """
        from . import storage, work

        lot = int(row["work_item_id"])
        named = self._named_slots(lot)
        if named is None or named:
            # #10582 : les créneaux nommés décident (pose ou refus) dans
            # `_named` ; on ne reproduit pas leurs écritures ici.
            return False
        try:
            item = work.get(self.db, lot)
        except Exception:
            return False
        if item is None or item["state"] in work.lifecycle.COMPLETED:
            return False
        try:
            held = {int(entry["number"]) for entry in work.reserved_migrations(item)}
        except Exception:
            return False
        if int(number) in held:
            return True
        try:
            slug = work.lot_repository(item, self.cfg)
            holder = storage.of(self.db).work.migration_holder(int(number), slug)
        except Exception:
            return False
        if holder is None or int(holder["id"]) == lot:
            return True
        ready = (self._before | (self._wave - self._after) | self._ceded) - {lot}
        try:
            moved = storage.of(self.db).work.transfer_migration(
                lot, slug, int(number), note="", actor=self.actor,
                issue_ref=item.get("issue_ref"), wave=ready, dry_run=True)
        except Exception:
            return False
        if not isinstance(moved, dict):
            return False
        if moved.get("would_transfer") or moved.get("row") is not None:
            return True
        holder = moved.get("holder") or holder
        refusal = "; not preempted: %s" % moved.get("refused")
        reason = _DEFERRED % (
            target.label(old), target.label(number), work.MIGRATION_HELD % (
                target.label(number), slug, holder["id"] if holder else "?",
                holder["title"] if holder else "concurrent reservation", refusal))
        parsed = reservation_holder(reason)
        if parsed and parsed[1].isdigit() and int(parsed[1]) in self._after:
            raise HolderFirst(row, reason, int(parsed[1]))
        raise MemberDeferred(row, reason)

    @staticmethod
    def _notify_transfer(tx, holder: dict, member: dict, after: list, label: str,
                         pilot: str, frozen: str = "") -> None:
        """#10724 : the durable notice of a transfer, written in its transaction.

        The holder's assignee and the project pilot are told; without either
        recipient the transfer is refused (rolled back), never silent."""
        from . import mail

        recipients = list(dict.fromkeys(name for name in (holder.get("assignee"), pilot)
                                        if name))
        if not recipients:
            raise TrainError("no recipient for the transfer notice of lot #%s" % holder["id"])
        # #10854 : un détenteur validé est un lot du même train, pas un lot non prêt
        body = ("Train : la migration %s réservée par le lot #%s (P%s, %s, %s) est cédée "
                "au lot prêt #%s (P%s, gel %s), sous le verrou du dépôt. Le lot #%s sera "
                "renuméroté à sa propre composition par le train ; aucun geste n'est requis "
                "(#10724)."
                % (label, holder["id"], holder["priority"], holder["state"],
                   "en file du même train" if holder["state"] == "validated" else "non prêt",
                   member["id"],
                   member["priority"], frozen or "inconnu", holder["id"]))
        for recipient in recipients:
            # #10957 : le corps dit « aucun geste n'est requis » — avis passif,
            # lu au tour suivant sans réveiller un agent endormi.
            mail.send(tx, "ameesh", recipient, body, work_item_id=str(holder["id"]),
                      payload={"info": True},
                      after_commit=after,
                      idempotency_key="train-migration-transfer:%s:%s:%s:%s" % (
                          label, holder["id"], member["id"], recipient))

    def _named(self, row: dict, path: str, old: int, number: int,
               target: Layout, base: str | None) -> bool:
        """#10582, #10845 : True when the lot's named slots cover ``number``
        for this composition; False only for a lot without an active named
        slot, which keeps the legacy path and its guard. A named lot never
        reaches the legacy path: it is covered here or deferred.

        The slot is the one holding ``old`` (the frozen file's number), else
        the lot's only original named slot, whatever the file's number. It must
        concord with the composed repository and target branch, its
        ``targetSha`` must be an ancestor of ``base`` and ``number`` must be
        free there. A ``number`` the lot already holds on that target is
        covered as is; otherwise ``number`` is reserved
        on the derived slot ``<slot>.train-<number>`` (same target and
        targetSha), under the repository lock and journaled; the slot keeps its
        number until landing releases the whole set (#2481). A replay finds
        the derived slot and writes nothing.
        """
        from . import merge_queue, storage, work

        lot = int(row["work_item_id"])
        try:
            rows = storage.of(self.db).migration_reservations.for_lot(lot)
        except Exception as exc:
            raise TrainError("cannot read migration slots of lot #%s: %s" % (lot, exc)) from exc
        named = [slot for slot in rows
                 if slot["status"] == "reserved" and slot["slot"] != "default"
                 and not (slot["slot"] == "legacy-%d" % int(slot["number"])
                          and slot.get("target_sha") is None)]
        if not named:
            return False
        if any(int(slot["work_item_id"]) != lot for slot in named):
            raise TrainError("migration slots of lot #%s read from another lot" % lot)
        holding = [slot for slot in named if int(slot["number"]) == int(old)]
        origins = [slot for slot in named if not _CARRIED.search(slot["slot"])]
        if holding:
            slot = holding[0]
        elif len(origins) == 1:
            slot = origins[0]
        else:
            raise MemberDeferred(row, "migration %s -> %s: lot #%s holds named slots %s, none "
                                 "at %s: rename the frozen file to its slot's number, or "
                                 "release the slots (`ameesh work migration %s --slot <slot> "
                                 "--release --target-branch <branch> --target-sha <sha>`)" % (
                                     target.label(old), target.label(number), lot,
                                     ", ".join("%s (%s)" % (s["slot"], target.label(s["number"]))
                                               for s in origins or named),
                                     target.label(old), lot))
        where = "migration %s -> %s: named slot %s of lot #%s" % (
            target.label(old), target.label(number), slot["slot"], lot)
        host, _, repo = merge_queue.source_of(path).partition("/")
        composed = "github.com/" + repo.lower() if (
            host.split(":", 1)[0].lower() == "github.com") else host + "/" + repo
        if (slot["target_repo"] or "").lower() != composed:
            raise MemberDeferred(row, "%s targets %s, not the composed repository %s" % (
                where, slot["target_repo"], composed))
        branch = merge_queue._remote_branch((row.get("target") or "").strip())
        if not branch or slot["target_branch"] != branch:
            raise MemberDeferred(row, "%s targets branch %s, not the composed target %s" % (
                where, slot["target_branch"] or "unknown", branch or "unknown"))
        if not base or not slot.get("target_sha"):
            raise MemberDeferred(row, "%s: no target SHA or composed base to check" % where)
        ancestry = _run(path, "merge-base", "--is-ancestor", slot["target_sha"], base)
        if ancestry.returncode == 1:
            raise MemberDeferred(row, "%s was reserved at %s, not an ancestor of the "
                                 "composed base %s: requalify the slot" % (
                                     where, slot["target_sha"][:12], base[:12]))
        if ancestry.returncode:
            raise TrainError("%s: ancestry of %s unreadable: %s" % (
                where, slot["target_sha"][:12], resolutions._err(ancestry)[:300]))
        present = _numbered(path, base, target).get(int(number))
        if present:
            raise MemberDeferred(row, "%s: %s already on the composed base (%s)" % (
                where, target.label(number), ", ".join(sorted(present)[:3])))
        # A mixed lot may also hold a legacy default slot. Its unknown
        # target covers all branches; do not collide with our own reservation.
        if any(held["status"] == "reserved"
               and int(held["work_item_id"]) == lot
               and int(held["number"]) == int(number)
               and (held["target_repo"] or "").lower().removeprefix("github.com/")
               == composed.lower().removeprefix("github.com/")
               and held["target_branch"] in (None, branch)
               for held in rows):
            return True
        carried = "%s.train-%04d" % (_CARRIED.sub("", slot["slot"]), int(number))
        try:
            result = storage.of(self.db).migration_reservations.carry(
                lot, slot, carried, int(number), actor=self.actor)
        except DbError as exc:
            if not is_unique_violation(exc, "work_migration_reservations_active_idx"):
                raise TrainError("%s: cannot reserve %s: %s" % (
                    where, target.label(number), exc)) from exc
            slug = slot["target_repo"].split("/", 1)[-1]
            holder = storage.of(self.db).work.migration_holder(int(number), slug)
            raise MemberDeferred(row, _DEFERRED % (
                target.label(old), target.label(number), work.MIGRATION_HELD % (
                    target.label(number), slug, holder["id"] if holder else "?",
                    holder["title"] if holder else "concurrent reservation",
                    "; named slot %s of lot #%s not carried" % (slot["slot"], lot)))) from exc
        if isinstance(result, dict) and "error" in result:
            raise MemberDeferred(row, "%s: %s" % (where, result["error"]))
        return True

    def landed(self, plan: dict, *, path: str | None = None) -> list[str]:
        """Record the landed number and free the reservations, after promotion.

        The target already carries the plan's head, so ``work.merged`` can
        verify the exact commit. A failure never revokes the landing; it is
        returned so the passage can notify the pilot and retry later.
        #2481 : the plan carries one entry per migration; the lot is closed
        once with all its mappings in the journal, then every reservation is
        released.
        """
        from . import work

        self._align_target(plan, path)
        errors = []
        by_lot: dict[int, list[dict]] = {}
        for entry in plan.get("migrations", ()):
            by_lot.setdefault(int(entry["work_item_id"]), []).append(entry)
        for lot, entries in sorted(by_lot.items()):
            entries.sort(key=lambda entry: (int(entry["landed"]),
                                            int(entry["reserved"])))
            numbers = [int(entry["landed"]) for entry in entries]
            reserved = [int(entry["reserved"]) for entry in entries]
            note = ""
            # #11412 : a composition timestamp is no L122 number (0001-9999
            # in `work_items.migration_landed`): the journal note carries it
            stamped = numbers[0] > MAX_NUMBER
            if len(entries) > 1 or stamped:
                note = "migration mapping %s -> %s" % (
                    ", ".join(str(number) for number in reserved),
                    ", ".join(str(number) for number in numbers))
            try:
                work.merged(self.db, lot, sha=plan["head"], actor=self.actor,
                            repo=path, migration_landed=(None if stamped else numbers[0]),
                            note=note, cfg=self.cfg)
            except Exception as exc:
                errors.append("lot #%s landed migration not recorded: %s" % (lot, exc))
                continue
            try:
                work.reserve_migration(self.db, lot, release=True,
                                       actor=self.actor, cfg=self.cfg)
            except Exception as exc:
                errors.append("lot #%s reservations %s not released: %s" % (
                    lot, ", ".join(str(number) for number in reserved), exc))
        return errors

    def _align_target(self, plan: dict, path: str | None) -> None:
        """Point the private clone's local target at the proven promotion.

        ``promote`` pushes to the remote and may leave the clone's local branch
        on the base; ``work.merged`` proves the merge against that local branch.
        The runtime calls this only after promotion or reconcile observed the
        exact head, so the update cannot turn an unproven merge into a proof.
        """
        from . import merge_queue

        if not path:
            return
        branch = merge_queue._remote_branch((plan.get("target") or "").strip())
        if not branch:
            return
        ref = "refs/heads/" + branch
        current = _run(path, "rev-parse", "--verify", "--quiet", ref)
        if current.returncode == 0:
            sha = resolutions._text(current).strip()
            if sha == plan["head"]:
                return
            if sha != plan.get("base"):
                # An unexpected local branch is never rewound; work.merged
                # decides from the actual ref and reports a refusal.
                return
        old = () if current.returncode else (plan.get("base") or "",)
        proc = _run(path, "update-ref", ref, plan["head"], *old)
        if proc.returncode:
            raise TrainError("cannot align local target %s on %s: %s" % (
                branch, plan["head"], resolutions._err(proc)[:300]))

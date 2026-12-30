# SPDX-License-Identifier: AGPL-3.0-only
"""Conservative SQL gate on a frozen applicator inventory (#7364).

This module only reads Git objects and proofs. It never executes SQL.
"""
from __future__ import annotations

import hashlib
import datetime
import inspect
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
import copy
import subprocess
import argparse
import sys

from . import migrations

POLICY_PATH = ".ameesh/staging-migrations.json"
#: #11412 : one staging declaration per migration, in its own file named after
#: the migration (`<migration stem>.json`, its `path` inside). Two lots never
#: touch the same file, and the train renames it with its migration (same
#: numeric prefix). The common file above stays read during the transition;
#: one migration declared on both sides is refused.
DECLARATIONS_DIR = ".ameesh/staging-migrations"
#: #10710: final train commit trace of a migration path renumbered by the
#: train. Each line is `ameesh-migration-path: {json}` with `from`, `to` and
#: the carrier `lot`; the staging gate reads it to resolve an old-path
#: declaration whose key moved with the migration.
TRACE_PREFIX = "ameesh-migration-path:"
#: #11409/#11421 (§17.4): project policy key; when exactly `true`, the gate
#: finds the carrier lot's signed decision from the file's sum, and the frozen
#: declaration carries no `decision`.
SIGN_AT_FREEZE = "sign_at_freeze"
_MIGRATION_PREFIX = re.compile(r"^\d+_")


def logical_name(path):
    """#11421: a migration's path without the numeric (timestamp) prefix of
    its file name; a renumbering by the train keeps it."""
    directory, _, name = str(path).rpartition("/")
    name = _MIGRATION_PREFIX.sub("", name, count=1)
    return directory + "/" + name if directory else name


@dataclass(frozen=True)
class Renumbering:
    """One authenticated train file rename, from a member parent to the tree."""
    old: str
    new: str
    lot: int
    commit: str
    frozen: str
    base: str
    parents: tuple[str, ...]
    blob: str


def trace_line(old: str, new: str, lot: int) -> str:
    """One deterministic final-commit trace line for the old -> new path."""
    return TRACE_PREFIX + " " + json.dumps(
        {"from": old, "to": new, "lot": int(lot)}, sort_keys=True,
        separators=(",", ":"))


def parse_migration_trace(text: str) -> dict[str, str]:
    """`{old path: new path}` read from the commit message trace lines.

    A malformed or conflicting line is ignored (it can never grant an
    acceptance); only non-empty repository-relative distinct paths count.
    """
    mapping: dict[str, str] = {}
    if not isinstance(text, str):
        return mapping
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(TRACE_PREFIX):
            continue
        payload = stripped[len(TRACE_PREFIX):].strip()
        try:
            value = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        old, new = value.get("from"), value.get("to")
        if (not isinstance(old, str) or not isinstance(new, str)
                or not old or not new or old == new
                or "\n" in old or "\r" in old or "\n" in new or "\r" in new):
            continue
        if old in mapping and mapping[old] != new:
            mapping.pop(old, None)
            continue
        mapping[old] = new
    return mapping

# A domain's implicit cast may reject a constant on an N-1 insert. Restrict
# both the column type and explicit casts to known built-ins.
_BUILTIN_TYPES = (r"text|varchar|bool|boolean|int|integer|int2|int4|"
                  r"int8|bigint|smallint|numeric|decimal|real|float4|float8|"
                  r"json|jsonb|uuid")
_BUILTIN = r"(?:pg_catalog\.)?(?:" + _BUILTIN_TYPES + r")"
# A domain may carry `NOT NULL` or its own DEFAULT: a plain type name does not
# prove that an omitted value is NULL. Only PostgreSQL's scalar built-ins
# (with no implicit constraint or default) keep the nullable-column shortcut
# (#7655).
_PLAIN_TYPE = (r"(?:pg_catalog\.)?(?:" + _BUILTIN_TYPES +
               r"|timestamptz|timetz|timestamp|time|date|interval|bytea|inet|"
               r"cidr|macaddr|macaddr8|money|xml|tsvector|tsquery|oid|name|"
               r"regclass|regtype)")

_DEFAULT_RULES = {
    'additive': [
        {"pattern": r'(?:begin|commit)', "reason": 'transaction'},
        {"pattern": r'set local (?:search_path|lock_timeout)\s*=.*', "reason": 'settings'},
        {"pattern": r'create table (?:if not exists )?[\w.\"]+\s*\([^;]*\)', "reason": 'new table'},
        {"pattern": r'create (?:unique )?index (?:concurrently )?(?:if not exists )?[\w.\"]+ on [^;]+', "reason": 'new index'},
        {"pattern": r'alter table [\w.\"]+ add column (?:if not exists )?[\w\"]+ '
                    + _PLAIN_TYPE + r'(?:\[\])?(?: null)?', "reason": 'new column'},
        {"pattern": r'comment on [^;]+ is\s*', "reason": 'documentation'},
        {"pattern": r'create (?:function|procedure)\s+[^;]+', "reason": 'new routine'},
        {"pattern": r'grant\s+[^;]+', "reason": 'privilege added'},
    ],
    'relaxation': [
        {"pattern": r'create (?:constraint )?trigger\s+[^;]+', "reason": 'new trigger may reject previous-version writes'},
        {"pattern": r'alter table [\w.\"]+ drop constraint (?:if exists )?[\w\"]+', "reason": 'constraint removed'},
        {"pattern": r'create or replace (?:function|procedure)\s+[^;]+', "reason": 'routine replaced'},
        {"pattern": r'create or replace (?:trigger|rule|view)\s+[^;]+', "reason": 'guard or view replaced'},
    ],
    'destructive': [
        {"pattern": r'drop (?:table|schema|type|view|function|procedure|trigger|policy)\s+[^;]+', "reason": 'object removed'},
        {"pattern": r'alter table [^;]*\bdrop column\b[^;]*', "reason": 'column removed'},
        {"pattern": r'revoke\s+[^;]+', "reason": 'privilege removed'},
        {"pattern": r'alter type\s+[^;]+', "reason": 'type changed'},
        {"pattern": r'(?:delete from|update|truncate)\s+[^;]+', "reason": 'data changed'},
        {"pattern": r'alter table [^;]*\bset not null\b[^;]*', "reason": 'column mandatory'},
        {"pattern": r'alter table [^;]*\badd (?:constraint|primary key|foreign key|unique|check)\b[^;]*', "reason": 'constraint added'},
        {"pattern": r'alter table [^;]*\balter column\b[^;]*\btype\b[^;]*', "reason": 'column type changed'},
        {"pattern": r'alter table [^;]*\badd column\b[^;]*\bnot null\b[^;]*', "reason": 'mandatory column'},
    ],
}


class Refused(ValueError):
    pass


@dataclass(frozen=True)
class Classification:
    kind: str
    reasons: tuple[str, ...]
    #: A trigger creation that is not proven harmless for N-1 writes. A new
    #: trigger on a table created by the same migration, or one declared
    #: compatible with previous code, does not set it (#7655).
    creates_trigger: bool = False
    #: #10710: old path of the declaration actually matched through the train
    #: path trace, or None when the declaration is keyed by `path` directly.
    declaration_path: str | None = None


def load_policy(text=None):
    """Absent project policy means SQL defaults, with no declarations/exceptions."""
    try:
        policy = ({"schema": "ameesh-staging-migrations/1"} if text is None
                  else json.loads(text))
        if not isinstance(policy, dict) or policy.get("schema") != "ameesh-staging-migrations/1":
            raise ValueError("unsupported schema")
        rules = copy.deepcopy(_DEFAULT_RULES)
        exceptions = policy.get("exceptions", {})
        if not isinstance(exceptions, dict) or set(exceptions) - set(rules):
            raise ValueError("invalid exception classes")
        for kind, entries in exceptions.items():
            if not isinstance(entries, list):
                raise ValueError("exception rules must be a list")
            for entry in entries:
                if (not isinstance(entry, dict) or set(entry) != {"pattern", "reason"}
                        or not isinstance(entry["reason"], str) or not entry["reason"].strip()
                        or not isinstance(entry["pattern"], str) or not entry["pattern"]):
                    raise ValueError("rule needs pattern and reason")
                re.compile(entry["pattern"], re.I | re.S)
            rules[kind].extend(entries)
        if "rules" in policy:
            raise ValueError("SQL defaults live in ameesh; use project exceptions")
        if not isinstance(policy.get("declarations", {}), dict):
            raise ValueError("declarations must be an object")
        registries = policy.get("registries", [])
        identifier = r"[a-z_][a-z0-9_$]*"
        if not isinstance(registries, list):
            raise ValueError("registries must be a list")
        seen = set()
        for entry in registries:
            if (not isinstance(entry, dict) or set(entry) != {"table", "key_column", "reason"}
                    or not isinstance(entry["table"], str)
                    or not re.fullmatch(identifier + r"(?:\." + identifier + r")?", entry["table"])
                    or not isinstance(entry["key_column"], str)
                    or not re.fullmatch(identifier, entry["key_column"])
                    or not isinstance(entry["reason"], str) or not entry["reason"].strip()
                    or entry["table"] in seen):
                raise ValueError("invalid registry declaration")
            seen.add(entry["table"])
        if policy.get("created_here", "bare") not in ("bare", "history"):
            # #11409: "history" also proves new a table absent from every
            # earlier migration; "bare" (default) keeps CREATE TABLE only.
            raise ValueError("created_here must be bare or history")
        return dict(policy, declarations=policy.get("declarations", {}),
                    registries=registries, rules=rules)
    except (ValueError, TypeError, KeyError, re.error) as exc:
        raise Refused("staging migration policy unreadable: %s" % exc) from exc


def declaration_file(path):
    """#11412 : the own declaration file of migration `path`."""
    return DECLARATIONS_DIR + "/" + PurePosixPath(path).stem + ".json"


def load_declaration_file(name, data):
    """#11412 : `(migration path, declaration entry)` read from `name`.

    The entry is the common-file entry plus its `path`; the file must be the
    migration's own one ([`declaration_file`]). Anything else refuses."""
    try:
        value = json.loads(data.decode("utf-8") if isinstance(data, bytes) else data)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refused("%s: staging declaration unreadable: %s" % (name, exc)) from exc
    if not isinstance(value, dict) or not _valid_repo_path(value.get("path")):
        raise Refused("%s: staging declaration needs the migration `path`" % name)
    if declaration_file(value["path"]) != name:
        raise Refused("%s: staging declaration of %s belongs in %s"
                      % (name, value["path"], declaration_file(value["path"])))
    return value["path"], {key: item for key, item in value.items() if key != "path"}


def merge_declaration_files(policy, files):
    """#11412 : `policy` with the own-file declarations `{name: bytes}` added.

    A migration declared both in the common file and in its own file is
    refused: two sources would let one silently win."""
    common = policy.get("declarations", {})
    declarations = dict(common)
    for name in sorted(files):
        path, entry = load_declaration_file(name, files[name])
        if path in common:
            raise Refused("%s: declared both in %s and %s" % (path, POLICY_PATH, name))
        declarations[path] = entry
    return dict(policy, declarations=declarations)


_LITERAL = r"__staging_lit_\d+__"
_LITERAL_RE = re.compile(_LITERAL)


def _code(sql, *, procedural=False, depth=0, literals=None, opaque_do=None):
    """Normalized SQL code, string literals as opaque tokens.

    With `opaque_do` (a list), each top-level DO block is neither expanded
    nor analysed: it becomes the statement ``__staging_do_<i>__`` and its raw
    body is appended to the list, for a caller that judges it whole (#10926).
    """
    if depth > 20:
        raise Refused("procedural nesting exceeds lexical analysis")
    literals = {} if literals is None else literals
    bodies = []

    def body_token(literal):
        tag = migrations._DOLLAR_TAG.match(literal).group()
        bodies.append(literal[len(tag):-len(tag)])
        return " __staging_body_%d__ " % (len(bodies) - 1)

    def string_token(literal):
        # Un jeton unique par littéral : le classeur range parfois une colonne
        # d'après le défaut, et doit alors comparer de vraies valeurs sans
        # jamais réintroduire le contenu d'une chaîne dans le code analysé.
        token = "__staging_lit_%d__" % len(literals)
        literals[token] = literal
        return " " + token + " "

    _, code, sure, _ = migrations._lex(sql, dollar_handler=body_token, allow_inline_comments=True,
                                        string_handler=string_token)
    if not sure:
        raise Refused("SQL lexical analysis incomplete")
    code = re.sub(r"\s+", " ", code.lower()).strip()
    if opaque_do is not None:
        # A DO body may also be a SQL string, not just a dollar literal.
        pattern = (r"\bdo\s+(?:language\s+plpgsql\s+)?"
                   r"(" + _LITERAL + r")(?:\s+language\s+plpgsql)?")
        def capture_do(match):
            opaque_do.append(literals[match.group(1)])
            return " __staging_do_%d__ " % (len(opaque_do) - 1)
        code = re.sub(pattern, capture_do, code)
        # Do not discard unexplained strings from a DO statement: they may
        # be a language name or part of a concatenated body.
        for part in code.split(";"):
            if (re.search(r"\bdo\b|__staging_do_\d+__", part)
                    and _LITERAL_RE.search(part)):
                raise Refused("unexplained literal in DO statement")
    code = ";".join(part if (re.match(r"\s*alter table\b.*\badd column\b", part)
                             or re.match(r"\s*insert\s+into\b", part))
                    else _LITERAL_RE.sub(" ", part)
                    for part in code.split(";"))
    for i, body in enumerate(bodies):
        token = "__staging_body_%d__" % i
        pattern = r"\bdo\s+(?:language\s+plpgsql\s+)?" + token + r"(?:\s+language\s+plpgsql)?"
        if opaque_do is not None and re.search(pattern, code):
            opaque_do.append(body)
            marker = " __staging_do_%d__ " % (len(opaque_do) - 1)
            code = re.sub(pattern, lambda m: marker, code, count=1)
        elif re.search(pattern, code):
            expanded = _code(body, procedural=True, depth=depth + 1, literals=literals)
            code = re.sub(pattern, lambda m: expanded, code, count=1)
        else:
            # Function definitions store their bodies; they do not execute them.
            # Other dollar literals are not admitted as executable statements.
            statements = [part for part in code.split(";") if token in part]
            if not all(re.search(r"\bcreate\s+(?:or\s+replace\s+)?(?:function|procedure)\b", part)
                       for part in statements):
                raise Refused("dollar body outside a routine definition or DO")
            code = code.replace(token, " ")
    if opaque_do is not None:
        for part in code.split(";"):
            if (re.search(r"__staging_do_\d+__", part)
                    and not re.fullmatch(r"\s*__staging_do_\d+__\s*", part)):
                raise Refused("unexplained DO statement remainder")
    if not procedural:
        return code
    # Only understood control structures are stripped. All branch SQL remains
    # in the output, so a guard never hides a destructive operation.
    stack, result = [], []
    for statement in code.split(";"):
        statement = statement.strip()
        while statement:
            match = re.match(r"begin\b\s*", statement)
            if match:
                stack.append("begin")
            elif re.match(r"if\b", statement):
                match = re.match(r"if\s+(?:not\s+)?to_reg(?:class|namespace)\s*\(\s*\)"
                                 r"\s+is\s+(?:not\s+)?null\s+then\b\s*", statement)
                if not match:
                    raise Refused("procedural condition not analysed")
                stack.append("if")
            elif re.match(r"end\b", statement):
                match = re.match(r"end(?:\s+(if))?\b\s*", statement)
                expected = "if" if match.group(1) else "begin"
                if not stack or stack.pop() != expected:
                    raise Refused("unbalanced procedural block")
            elif re.match(r"else\b", statement):
                if not stack or stack[-1] != "if":
                    raise Refused("ELSE outside understood IF")
                match = re.match(r"else\b\s*", statement)
            else:
                break
            statement = statement[match.end():].strip()
        if statement and statement not in ("return", "null") and not re.fullmatch(r"raise notice\s*", statement):
            result.append(statement)
    if stack:
        raise Refused("unclosed procedural block")
    return "; ".join(result)


# A routine whose newness or privilege state is proven must be a simple
# identifier in `public` (an unqualified name resolves there): platform
# schemas (storage, auth, extensions) never appear in migrations, so their
# absence proves nothing, and quoted identifiers become one neutral token in
# the lexer (#10921).
_ROUTINE_NAME = re.compile(r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*")
_CREATE_ROUTINE = re.compile(
    r"create (?:(?P<replace>or replace) )?(?P<kind>function|procedure) "
    r"(?P<name>[\w.\"]+)\s*\((?P<params>[^)]*)\)", re.I)
_DROP_ROUTINE = re.compile(
    r"drop (?:function|procedure|routine) (?:if exists )?(?P<name>[\w.\"]+)", re.I)
_BROAD_ROUTINE = re.compile(
    r"(?P<action>grant|revoke)\s+.+?\s+on\s+all\s+"
    r"(?:functions|routines|procedures)\s+in\s+schema\s+(?P<schema>[\w.\"]+)\s+"
    r"(?P<to>to|from)\s+(?P<roles>.+?)"
    r"(?:\s+with\s+grant\s+option)?(?:\s+(?:cascade|restrict))?", re.I)
_BROAD_ROUTINE_ACL_GREP = (
    r"(functions|routines|procedures)|drop[[:space:]]+schema"
    # A DO block or top-level CALL may change any routine's ACL
    # without naming it: the replay must read it (#10926).
    r"|(^|[^[:alnum:]_])(do|call)([^[:alnum:]_]|$)")


def _routine_base_name(name):
    if not isinstance(name, str) or not _ROUTINE_NAME.fullmatch(name):
        return None
    return name.rsplit(".", 1)[-1]


def _routine_proof_name(name):
    """Base name of a simple routine in `public` (unqualified = public).

    Returns None for quoted, malformed or other-schema names: neither absence
    from migrations nor an earlier migration proves anything about them.
    """
    if not isinstance(name, str) or not _ROUTINE_NAME.fullmatch(name):
        return None
    if "." not in name:
        return name
    schema, base = name.rsplit(".", 1)
    return base if schema == "public" else None


def _routine_qualified(name):
    """``schema.name`` of a simple routine name (unqualified = public)."""
    if not isinstance(name, str) or not _ROUTINE_NAME.fullmatch(name):
        return None
    parts = name.split(".")
    if len(parts) == 1:
        return "public." + name
    return name if len(parts) == 2 else None


def _routine_comment(statement):
    """``COMMENT ON FUNCTION ... IS`` documents a routine, never its ACL."""
    match = re.fullmatch(r"comment\s+on\s+(?:function|procedure|routine)\s+(.+?)\s+is\b.*",
                         statement)
    return match is not None and _routine_targets(match.group(1)) is not None


def _opaque_inert(text, base):
    # Only an empty block or a literal NOTICE has a proven absence of SQL
    # side effects. Unknown procedural calls and expressions are not inert.
    literal = r"'(?:[^']|'')*'"
    return bool(re.fullmatch(r"\s*begin\s+(?:null|raise\s+notice\s+" + literal +
                             r")\s*;\s*end\s*;?\s*", text, re.I))


def _routine_mentions(statement, base):
    return re.search(r"(?<![\w$])%s(?![\w$])" % re.escape(base), statement) is not None


def _broad_routine_acl(statement):
    """``(action, schema, roles)`` of GRANT/REVOKE ... ON ALL FUNCTIONS ... .

    A quoted schema or unparseable role list returns None so the caller
    refuses the proof; a simple schema other than public is returned so the
    caller ignores a statement that cannot touch a public routine.
    """
    match = _BROAD_ROUTINE.fullmatch(statement)
    if match is None:
        return None
    action, schema, direction = (match.group("action"), match.group("schema"),
                                 match.group("to"))
    if (action == "grant") != (direction == "to"):
        return None
    roles = _routine_roles(match.group("roles"))
    if roles is None:
        return None
    if schema != "public" and not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        return None
    return action, schema, roles


def _routine_param_types(params, *, named):
    params = re.sub(r"\s+", " ", params.strip())
    if not params:
        return ()
    return tuple(" ".join(part.split())
                 for part in migrations._param_types(params, named=named))


def _routine_targets(text):
    """Parse ``fn(types), schema.fn(types)`` into ``(name, types)`` pairs."""
    targets, end = [], 0
    for target in re.finditer(r"([\w.]+)\s*\(([^()]*)\)", text):
        if text[end:target.start()].strip(" ,"):
            return None
        name = target.group(1)
        if _routine_base_name(name) is None:
            return None
        targets.append((name, _routine_param_types(target.group(2), named=False)))
        end = target.end()
    if not targets or text[end:].strip():
        return None
    return targets


def _routine_roles(text):
    roles = [role.strip() for role in text.split(",")]
    if not roles or any(not re.fullmatch(r"[a-z_][a-z0-9_]*", role) for role in roles):
        return None
    return frozenset(roles)


def _routine_revoke_targets(statement):
    """``(targets, roles)`` of ``REVOKE ALL ON FUNCTION ... FROM ...``."""
    match = re.fullmatch(r"revoke\s+all\s+on\s+function\s+(.+?)\s+from\s+([\w, ]+)", statement)
    if not match:
        return None
    targets = _routine_targets(match.group(1))
    roles = _routine_roles(match.group(2))
    if targets is None or roles is None:
        return None
    return targets, roles


def _routine_grant_targets(statement):
    """``(targets, roles)`` of ``GRANT ... ON FUNCTION ... TO ...``."""
    match = re.fullmatch(
        r"grant\s+.+?\s+on\s+function\s+(.+?)\s+to\s+([\w, ]+)"
        r"(?:\s+with\s+grant\s+option)?", statement)
    if not match:
        return None
    targets = _routine_targets(match.group(1))
    roles = _routine_roles(match.group(2))
    if targets is None or roles is None:
        return None
    return targets, roles


def _routine_created_here(prefix, name, signature, proves_new, history=None,
                          *, unqualified_ambiguous=False):
    """Prove ``name(signature)`` was created earlier in this migration.

    A bare ``CREATE FUNCTION`` always creates a new object. A ``CREATE OR
    REPLACE FUNCTION`` proves it only when the frozen history shows the name
    absent from every earlier migration: ``OR REPLACE`` alone never proves a
    routine new (#10921). A DROP of the base name in the prefix, or any
    unexplained statement naming it (ALTER ... RENAME, ...), keeps it
    doubtful. Under an explicit ``search_path`` an unqualified name may target
    a platform schema (auth, storage, ...): never proven new (#11409).
    """
    if unqualified_ambiguous and "." not in name:
        return False
    qualified = _routine_qualified(name)
    if qualified is None:
        return False
    base = qualified.rsplit(".", 1)[-1]
    found_bare = found_replace = False
    for statement in prefix.split(";"):
        statement = statement.strip()
        if not statement:
            continue
        create = _CREATE_ROUTINE.match(statement)
        if create is not None:
            if (create.group("kind") == "function"
                    and _routine_qualified(create.group("name")) == qualified
                    and _routine_param_types(
                        create.group("params"), named=True) == signature):
                if create.group("replace"):
                    found_replace = True
                else:
                    found_bare = True
            continue
        drop = _DROP_ROUTINE.match(statement)
        if drop is not None:
            if _routine_base_name(drop.group("name")) in (base, None):
                return False
            continue
        if not _routine_mentions(statement, base):
            continue
        if (_routine_revoke_targets(statement) is not None
                or _routine_grant_targets(statement) is not None
                or _routine_comment(statement)):
            continue
        return False
    if not (found_bare or found_replace):
        return False
    if found_bare:
        # A bare CREATE fails on an existing routine: whatever the simple
        # schema, the routine is new with default privileges (#10926).
        return True
    if history is not None:
        # #11409: a project schema is proven by the frozen history itself.
        return bool(history("function", name))
    if _routine_proof_name(name) is None:
        # OR REPLACE outside public is never proven new (platform schemas).
        return False
    return bool(proves_new("function", name, ", ".join(signature)))


def _new_routine_revoke(statement, prefix, proves_new, proves_revoke, history=None,
                        *, unqualified_ambiguous=False):
    """Revoking privileges absent from the proven initial state is additive.

    Either the routine was created new earlier in this file (bare CREATE, or
    CREATE OR REPLACE proven absent from earlier migrations), or frozen
    history proves the same roles already lost all privileges on this exact
    routine signature, with no later grant since (#10921).
    """
    parsed = _routine_revoke_targets(statement)
    if parsed is None:
        return False
    targets, roles = parsed
    for name, signature in targets:
        if _routine_created_here(prefix, name, signature, proves_new, history,
                                 unqualified_ambiguous=unqualified_ambiguous):
            continue
        if (_routine_proof_name(name) is not None
                and proves_revoke(name, signature, roles)):
            continue
        return False
    return True


class _Unsupported(Exception):
    """The inline CHECK cannot be proven to accept the default (#7531)."""


# A constant default, as normalized by `_code`: a string literal is an opaque
# token, so a check is evaluated against the real value, never a placeholder.
_CONSTANT = (r"(?:" + _LITERAL + r"|true|false|"
             r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?|array\s*\[\s*\])")
_CAST = r"(?:\s*::\s*" + _BUILTIN + r"(?:\[\])?)*"
_COLUMN = (r'alter table [\w.\"]+ add column (?:if not exists )?(?P<column>[\w\"]+) '
           + _BUILTIN + r"(?:\[\])?")


def _column_definition(statement):
    """``(default, check, column)`` of an ``ADD COLUMN`` with a constant
    default, else None. ``check`` is the inline CHECK expression, or None.

    Only a CHECK that ends the column definition is read; anything after it
    (another constraint, NOT VALID, …) keeps the statement outside this
    shortcut and therefore destructive.
    """
    head = (_COLUMN + r"(?: not null default (?P<default>" + _CONSTANT + ")" + _CAST
            + r"| default (?P<default2>" + _CONSTANT + ")" + _CAST + r" not null)")
    for tail in ("", r"\s+check\s*\((?P<check>.*)\)"):
        match = re.fullmatch(head + tail, statement, re.I | re.S)
        if match:
            return (match.group("default") or match.group("default2"),
                    match.group("check") if tail else None, match.group("column"))
    return None


def _literal_value(raw):
    if len(raw) < 2 or raw[0] != "'" or raw[-1] != "'":
        raise _Unsupported("literal")
    return raw[1:-1].replace("''", "'")


def _default_value(text, literals):
    """The Python value of a normalized constant default."""
    text = text.strip()
    if _LITERAL_RE.fullmatch(text):
        return _literal_value(literals[text])
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?", low):
        return float(low) if any(ch in low for ch in ".e") else int(low)
    if re.fullmatch(r"array\s*\[\s*\]", low):
        return []
    raise _Unsupported("default")


_COLUMN_REF = object()


def _truth(value):
    """A SQL predicate: True, False or None (NULL); anything else is refused."""
    if value is None or isinstance(value, bool):
        return value
    raise _Unsupported("predicate")


def _same_type(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        if not (isinstance(left, bool) and isinstance(right, bool)):
            raise _Unsupported("types")
    elif isinstance(left, (int, float)):
        if not isinstance(right, (int, float)) or isinstance(right, bool):
            raise _Unsupported("types")
    elif isinstance(left, str):
        if not isinstance(right, str):
            raise _Unsupported("types")
    elif isinstance(left, list):
        if not isinstance(right, list):
            raise _Unsupported("types")
    else:
        raise _Unsupported("types")


def _compare(operator, left, right):
    if left is None or right is None:
        return None
    _same_type(left, right)
    if operator == "=":
        return left == right
    if operator in ("<>", "!="):
        return left != right
    # Text ordering depends on the database collation, and booleans/arrays do
    # not need it here: only numeric order is proven.
    if isinstance(left, (str, bool, list)):
        raise _Unsupported("order")
    if operator == "<":
        return left < right
    if operator == "<=":
        return left <= right
    if operator == ">":
        return left > right
    return left >= right


def _in(value, items):
    if value is None:
        return None
    unknown = False
    for item in items:
        compared = _compare("=", value, item)
        if compared is True:
            return True
        if compared is None:
            unknown = True
    return None if unknown else False


def _sql_not(value):
    return None if value is None else not value


def _sql_and(left, right):
    if left is False or right is False:
        return False
    if left is None or right is None:
        return None
    return True


def _sql_or(left, right):
    if left is True or right is True:
        return True
    if left is None or right is None:
        return None
    return False


_CHECK_TOKEN = re.compile(r"""
    (?P<space>\s+)
  | (?P<literal>__staging_lit_[0-9]+__)
  | (?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?)
  | (?P<word>[a-z_][a-z0-9_$]*)
  | (?P<op><=|>=|<>|!=|=|<|>)
  | (?P<sign>[+-])
  | (?P<punct>[(),])
""", re.X | re.I)


class _CheckParser:
    """A deliberately small, fail-closed evaluator for an inline CHECK.

    Only the added column (bound to its default), literals, comparisons,
    IS [NOT] NULL, IN and the boolean operators are understood. Anything else
    — another column, a function, a cast, another operator — is refused, so
    the caller keeps the statement destructive.
    """

    def __init__(self, expression, column, default, literals):
        self.column = column
        self.default = default
        self.literals = literals
        self.tokens = self._tokenize(expression)
        self.at = 0

    @staticmethod
    def _tokenize(expression):
        tokens, at = [], 0
        while at < len(expression):
            match = _CHECK_TOKEN.match(expression, at)
            if match is None:
                raise _Unsupported("token")
            at = match.end()
            if match.lastgroup != "space":
                tokens.append((match.lastgroup, match.group()))
        return tokens

    def parse(self):
        value = _truth(self._or())
        if self.at != len(self.tokens):
            raise _Unsupported("trailing")
        return value

    def _peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else None

    def _accept(self, kind, text=None):
        token = self._peek()
        if token is None or token[0] != kind or (text is not None and token[1] != text):
            return None
        self.at += 1
        return token

    def _value(self, value):
        return self.default if value is _COLUMN_REF else value

    def _or(self):
        value = self._and()
        while self._accept("word", "or"):
            value = _sql_or(_truth(value), _truth(self._and()))
        return value

    def _and(self):
        value = self._not()
        while self._accept("word", "and"):
            value = _sql_and(_truth(value), _truth(self._not()))
        return value

    def _not(self):
        if self._accept("word", "not"):
            return _sql_not(_truth(self._not()))
        return self._predicate()

    def _predicate(self):
        left = self._primary()
        token = self._peek()
        if token is not None and token[0] == "op":
            self.at += 1
            return _compare(token[1], self._value(left),
                            self._value(self._primary()))
        if self._accept("word", "is"):
            negate = bool(self._accept("word", "not"))
            if not self._accept("word", "null"):
                raise _Unsupported("is")
            value = self._value(left)
            return (value is not None) if negate else (value is None)
        if self._accept("word", "in"):
            if not self._accept("punct", "("):
                raise _Unsupported("in")
            items = [self._primary()]
            while self._accept("punct", ","):
                items.append(self._primary())
            if not self._accept("punct", ")"):
                raise _Unsupported("in")
            return _in(self._value(left), [self._value(item) for item in items])
        return left

    def _primary(self):
        token = self._peek()
        if token is None:
            raise _Unsupported("end")
        self.at += 1
        kind, text = token
        if kind == "literal":
            return _literal_value(self.literals[text])
        if kind == "number":
            return float(text) if any(ch in text for ch in ".e") else int(text)
        if kind == "word":
            if text == "true":
                return True
            if text == "false":
                return False
            if text == "null":
                return None
            if text == self.column:
                return _COLUMN_REF
            raise _Unsupported("identifier")
        if kind == "sign":
            following = self._peek()
            if following is None or following[0] != "number":
                raise _Unsupported("sign")
            number = self._primary()
            return -number if text == "-" else number
        if kind == "punct" and text == "(":
            value = self._or()
            if not self._accept("punct", ")"):
                raise _Unsupported("paren")
            return value
        raise _Unsupported("primary")


def _check_accepts(expression, column, default, literals):
    """True if the CHECK accepts the default, False if it rejects it, None if
    the expression cannot be proven (then the caller keeps it destructive)."""
    try:
        return _CheckParser(expression, column, default, literals).parse() is not False
    except _Unsupported:
        return None


# --- #7655 : preuves déjà revues avec la migration (L151) ------------------
#
# Les marqueurs `-- ameesh: …` sont la déclaration de l'auteur, relue avec la
# migration, que `migrations.non_additive` honore déjà. La porte reprend les
# mêmes marqueurs, sans élargir leur portée :
#   * `constraint not tightened` ne couvre que des CHECK (jamais UNIQUE, PK,
#     FK), et un DROP CONSTRAINT n'est idempotent que si le même nom est
#     rajouté dans la migration ;
#   * `trigger compatible with previous code` couvre la création du trigger et
#     son éventuel DROP IF EXISTS + CREATE du même nom sur la même table.
# Une fonction `CREATE OR REPLACE` n'est additive que si son nom est absent de
# toute migration antérieure du SHA gelé : la preuve se lit dans l'arbre, pas
# dans le fichier.

_ALTER_TABLE_HEAD = re.compile(
    r"alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?(?P<table>[\w.\"]+)\s+", re.I)
_ADD_CONSTRAINT_ACTION = re.compile(
    r"add constraint (?P<name>[\w\"]+) check \((?P<check>.*)\)", re.I | re.S)
_DROP_CONSTRAINT_ACTION = re.compile(
    r"drop constraint (?:if exists )?(?P<name>[\w\"]+)", re.I)
_CREATE_TRIGGER = re.compile(
    r"create (?:or replace )?(?:constraint )?trigger (?P<name>[\w\"]+)\s+"
    r"(?P<rest>.*)", re.I | re.S)
_TRIGGER_TARGET = re.compile(r"\bon (?:only )?([\w.\"]+)", re.I)
_DROP_TRIGGER = re.compile(
    r"drop trigger (if exists )?(?P<name>[\w\"]+) on (?P<table>[\w.\"]+)", re.I)
_CREATE_OR_REPLACE_ROUTINE = re.compile(
    r"create or replace (?P<kind>function|procedure) (?P<name>[\w.\"]+)\s*\(", re.I)
_NULLABLE_COLUMN = (
    r"add column (?:if not exists )?(?P<column>[\w\"]+) "
    + _PLAIN_TYPE + r"(?:\[\])?(?: null)?")
_NULLABLE_CONSTANT = (
    r"add column (?:if not exists )?(?P<column>[\w\"]+) "
    + _BUILTIN + r"(?:\[\])?"
    + r"(?: null)?(?: default (?P<default>" + _CONSTANT + ")" + _CAST + r")")


def _alter_actions(statement):
    """``(table, actions)`` of an ``ALTER TABLE``, splitting top-level commas."""
    match = _ALTER_TABLE_HEAD.match(statement)
    if not match:
        return None
    text, actions, depth, start = statement, [], 0, match.end()
    for at in range(start, len(text)):
        if text[at] == "(":
            depth += 1
        elif text[at] == ")":
            depth -= 1
            if depth < 0:
                return None
        elif text[at] == "," and depth == 0:
            actions.append(text[start:at].strip())
            start = at + 1
    if depth:
        return None
    actions.append(text[start:].strip())
    if not all(actions):
        return None
    return match.group("table"), actions


def _nullable_column(action, literals):
    """A new nullable column. Without a default any simple type is safe (old
    writers omit it, so the value is NULL); with a constant default the type
    must be a built-in, for the same domain-cast reason as a mandatory column,
    and an inline CHECK must accept the value N-1 writers produce."""
    for tail in ("", r"\s+check\s*\((?P<check>.*)\)"):
        match = re.fullmatch(_NULLABLE_COLUMN + tail, action, re.I | re.S)
        if match is not None:
            check = match.group("check") if tail else None
            if check is None or _check_accepts(
                    check, match.group("column"), None, literals) is True:
                return True
    for tail in ("", r"\s+check\s*\((?P<check>.*)\)"):
        match = re.fullmatch(_NULLABLE_CONSTANT + tail, action, re.I | re.S)
        if match is None:
            continue
        check = match.group("check") if tail else None
        if check is None:
            return True
        raw = match.group("default")
        try:
            value = _default_value(raw, literals)
        except _Unsupported:
            continue
        if _check_accepts(check, match.group("column"), value, literals) is True:
            return True
    return False


def _constant_column(definition, literals):
    """A mandatory column is additive only with a constant default the inline
    CHECK provably accepts (#7531)."""
    default, check, column = definition
    if check is None:
        return True
    try:
        value = _default_value(default, literals)
    except _Unsupported:
        return False
    return _check_accepts(check, column, value, literals) is True


def _additive_column_action(action, literals):
    if _nullable_column(action, literals):
        return True
    definition = _column_definition("alter table t " + action)
    return definition is not None and _constant_column(definition, literals)


def _simple_name(value):
    """The lexer replaces every quoted identifier by the same ``"_"`` token, so
    a quoted name cannot be paired or proven without confusing two objects."""
    return bool(value) and '"' not in value


def _table_created_by_migration(code, table, *, history=None):
    """Prove ``table`` is new in this migration.

    A bare ``CREATE TABLE`` proves it: PostgreSQL refuses that statement on an
    existing object. A replayable ``CREATE TABLE IF NOT EXISTS`` (or a guarded
    creation in a DO block) may target a pre-existing table; it proves the
    table new only with `history` (#11409): a callback proving the name absent
    from every earlier migration, enabled by the project policy
    (``created_here``). The creation must then be the first statement naming
    the table, and nothing in this file may drop or rename it. Quoted
    identifiers are never proven.
    """
    if not _simple_name(table):
        return False
    ambiguous = not _unqualified_names_are_public(code)
    if history is None:
        if ambiguous and "." not in table:
            return False
        return migrations._proven_new(code, "table", table)
    for name in _table_aliases(code, table):
        if ambiguous and "." not in name:
            continue
        if migrations._proven_new(code, "table", name):
            return True
        base = name.rsplit(".", 1)[-1]
        quoted = re.escape(name) + r"(?![\w.\"])"
        statements = [part.strip() for part in code.split(";") if part.strip()]
        first = next((at for at, statement in enumerate(statements)
                      if re.search(r"(?<![\w$])%s(?![\w$])" % re.escape(base), statement)),
                     None)
        if first is None or not re.match(
                r"create\s+table\s+if\s+not\s+exists\s+%s\s*\(" % quoted,
                statements[first]):
            continue
        if re.search(r"\bdrop\s+table\s+(?:if\s+exists\s+)?%s" % quoted, code):
            return False
        if re.search(r"\brename\s+to\s+%s(?![\w$])" % re.escape(base), code):
            return False
        if history("table", name):
            return True
    return False


def _explicit_search_path(code):
    """True when the file sets ``search_path`` as a statement.

    An unqualified name may then resolve outside ``public``, to a platform
    schema (auth, storage, ...) whose objects migration history cannot prove
    new (#11409). A routine's own ``SET search_path`` clause is not a
    top-level statement and does not count."""
    return bool(re.search(
        r"(?:^|;)\s*(?:set|reset)\s+(?:(?:local|session)\s+)?search_path\b", code))


def _unqualified_names_are_public(code):
    """Whether unqualified names still resolve to ``public`` in this file.

    An explicit ``search_path`` whose first schema is not ``public`` (or a
    ``RESET``, whose result depends on the role) can make an unqualified name
    designate a platform schema (auth, storage, ...): migration history can
    then never prove it new (#11409)."""
    if not _explicit_search_path(code):
        return True
    for statement in code.split(";"):
        statement = statement.strip()
        match = re.match(
            r"(?:set\s+(?:(?:local|session)\s+)?|reset\s+(?:(?:local|session)\s+)?)"
            r"search_path\b(.*)", statement, re.I | re.S)
        if match is None:
            continue
        if re.match(r"reset\b", statement, re.I):
            return False
        value = re.match(r"(?:=|\bto\b)\s*(.+)$", match.group(1).strip(), re.I | re.S)
        if value is None:
            return False
        first = value.group(1).split(",", 1)[0].strip().strip('"').strip("'").lower()
        if first != "public":
            return False
    return True


def _table_aliases(code, table):
    """Spellings of one table: ``x`` and ``public.x`` are the same object unless
    this file sets the search path, then only the exact spelling counts. A
    routine's own ``SET search_path`` clause does not resolve this file's names."""
    if _explicit_search_path(code):
        return (table,)
    if "." not in table:
        return (table, "public." + table)
    schema, base = table.split(".", 1)
    return (table, base) if schema == "public" else (table,)


def _registry_rows(statement, code, literals, registries):
    """Key values of a multi-row registry INSERT, or None if not one.

    ``INSERT INTO registry (cols) VALUES (lit, ...), (...) [ON CONFLICT (key) DO
    NOTHING]`` on a declared registry; the registry table also matches its
    unqualified ``public`` spelling. #11463: without ON CONFLICT the insert is
    stricter (it fails on a duplicate instead of ignoring it), so it is the
    same proof. Any other shape returns None; an unreadable
    key literal returns an empty list (refused by the caller)."""
    ident = r"[a-z_][a-z0-9_$]*"
    row = r"\(\s*" + _LITERAL + r"(?:\s*,\s*" + _LITERAL + r")*\s*\)"
    match = re.fullmatch(
        r"insert\s+into\s+(?P<table>" + ident + r"(?:\." + ident + r")?)\s*"
        r"\((?P<columns>" + ident + r"(?:\s*,\s*" + ident + r")*)\)\s*"
        r"values\s*(?P<rows>" + row + r"(?:\s*,\s*" + row + r")*)"
        r"(?:\s*on\s+conflict\s*\((?P<conflict>" + ident + r")\)\s+do\s+nothing)?", statement)
    if match is None:
        return None
    columns = [value.strip() for value in match.group("columns").split(",")]
    for registry in registries:
        key = registry["key_column"]
        if (registry["table"] not in _table_aliases(code, match.group("table"))
                or match.group("conflict") not in (None, key) or key not in columns
                or len(set(columns)) != len(columns)):
            continue
        tables = []
        for values in re.findall(r"\(([^()]*)\)", match.group("rows")):
            values = [value.strip() for value in values.split(",")]
            if len(values) != len(columns):
                return []
            try:
                tables.append(_literal_value(literals[values[columns.index(key)]]))
            except (KeyError, _Unsupported):
                return []
        return tables
    return None


def _table_revoke_targets(statement):
    """Tables of ``REVOKE ... ON [TABLE] t[, u] FROM roles``, or None."""
    match = re.fullmatch(
        r"revoke\s+(?:grant\s+option\s+for\s+)?[a-z, ]+?\s+on\s+(?:table\s+)?"
        r"(?P<tables>[\w.]+(?:\s*,\s*[\w.]+)*)\s+from\s+[\w, ]+"
        r"(?:\s+(?:cascade|restrict))?", statement)
    if match is None:
        return None
    tables = [name.strip() for name in match.group("tables").split(",")]
    if any(name in ("function", "functions", "procedure", "routine", "schema", "all",
                    "sequence", "sequences", "type", "domain", "database")
           for name in tables):
        return None
    return tables


def _proven_additive(statement, code, literals, *, proves_new, constraint_marker,
                     trigger_marker, added_constraints, created_triggers,
                     unconditional, registries, history=None):
    """Reasons this statement cannot break N-1 code, or None.

    Only exact shapes are accepted: every ALTER TABLE action is proven on its
    own, so a single DROP COLUMN or an unmarked constraint keeps the statement
    in the generic (worst-class) path. `history` (#11409, project policy
    ``created_here``) also proves a table created by ``CREATE TABLE IF NOT
    EXISTS`` new when no earlier migration names it, and accepts several
    registry rows per INSERT and an unqualified table name (``public``).
    """
    ident = r"[a-z_][a-z0-9_$]*"

    def created(table):
        return _table_created_by_migration(code, table, history=history)

    if history is not None and unconditional:
        rows = _registry_rows(statement, code, literals, registries)
        if rows is not None:
            if rows and all(re.fullmatch(ident + r"(?:\." + ident + r")?", table)
                            and created(table) for table in rows):
                return ("registry entries for tables created by this migration",)
            return None
    if unconditional:
        # #11463 (§17): a privilege revoked on a table this migration creates
        # changes nothing previous code could rely on; the creation must be
        # proven (bare CREATE TABLE, or `created_here` history).
        revoked = _table_revoke_targets(statement)
        if revoked is not None:
            if all(_simple_name(table) and created(table) for table in revoked):
                return ("privileges revoked on a table created by this migration",)
            return None
    insert = re.fullmatch(
        r"insert\s+into\s+(?P<table>" + ident + r"(?:\." + ident + r")?)\s*"
        r"\((?P<columns>" + ident + r"(?:\s*,\s*" + ident + r")*)\)\s*"
        r"values\s*\(\s*(?P<values>" + _LITERAL + r"(?:\s*,\s*" + _LITERAL + r")*)\s*\)"
        r"(?:\s*on\s+conflict\s*\((?P<conflict>" + ident + r")\)\s+do\s+nothing)?", statement)
    if insert and unconditional:
        columns = [v.strip() for v in insert.group("columns").split(",")]
        values = [v.strip() for v in insert.group("values").split(",")]
        for registry in registries:
            key = registry["key_column"]
            if (registry["table"] in _table_aliases(code, insert.group("table"))
                    and insert.group("conflict") in (None, key)
                    and len(columns) == len(values) and len(set(columns)) == len(columns)
                    and key in columns):
                try:
                    table = _literal_value(literals[values[columns.index(key)]])
                except (KeyError, _Unsupported):
                    break
                # #11463: a bare registry value designates the `public` table
                # this migration creates qualified (and the reverse).
                if (re.fullmatch(ident + r"(?:\." + ident + r")?", table)
                        and (_unqualified_names_are_public(code) or "." in table)
                        and any(migrations._proven_new(code, "table", name)
                                for name in _table_aliases(code, table))):
                    return ("registry entry for a table created by this migration",)
        return None
    altered = _alter_actions(statement)
    if altered is not None:
        table, actions = altered
        reasons = []
        for action in actions:
            if action == "enable row level security":
                if unconditional and _simple_name(table) and created(table):
                    reasons.append("row level security enabled on a table created by this migration")
                    continue
                return None
            if _additive_column_action(action, literals):
                reasons.append("additive column: " + action)
                continue
            constraint = _ADD_CONSTRAINT_ACTION.fullmatch(action)
            if (constraint is not None and constraint_marker
                    and _simple_name(table) and _simple_name(constraint.group("name"))):
                reasons.append("constraint %s declared not tightened"
                               % constraint.group("name"))
                continue
            dropped = _DROP_CONSTRAINT_ACTION.fullmatch(action)
            if (dropped is not None and constraint_marker and unconditional
                    and _simple_name(table) and _simple_name(dropped.group("name"))
                    and (table, dropped.group("name")) in added_constraints):
                reasons.append("constraint %s replaced, declared not tightened"
                               % dropped.group("name"))
                continue
            return None
        return tuple(reasons) or None
    trigger = _CREATE_TRIGGER.fullmatch(statement)
    if trigger is not None:
        target = _TRIGGER_TARGET.search(trigger.group("rest"))
        table = target.group(1) if target else None
        if trigger_marker and _simple_name(trigger.group("name")) and _simple_name(table):
            return ("trigger %s declared compatible with previous code"
                    % trigger.group("name"),)
        # A CREATE TABLE flattened out of a DO block may be conditional
        # (to_regclass guard): the table is then not proven new.
        if unconditional and table and _simple_name(table) and created(table):
            return ("trigger %s on a table created by this migration"
                    % trigger.group("name"),)
        return None
    dropped = _DROP_TRIGGER.fullmatch(statement)
    if dropped is not None:
        name, table = dropped.group("name"), dropped.group("table")
        if (dropped.group(1) and unconditional and _simple_name(name)
                and _simple_name(table) and (table, name) in created_triggers
                and (trigger_marker or created(table))):
            return ("trigger %s recreated in this migration" % name,)
        return None
    routine = _CREATE_OR_REPLACE_ROUTINE.match(statement)
    if routine is not None:
        name = routine.group("name")
        if not _unqualified_names_are_public(code) and "." not in name:
            return None
        if history is not None:
            if history(routine.group("kind"), name):
                return ("routine %s absent from earlier migrations" % name,)
            return None
        if _routine_proof_name(name) is not None and proves_new(routine.group("kind"), name):
            return ("routine %s absent from earlier migrations" % name,)
        return None
    return None


def _residual_hits(policy, statement):
    """Project exceptions keep their class, even on a proven-additive shape."""
    hits = []
    for category in ("destructive", "relaxation"):
        for entry in policy["rules"][category]:
            if entry in _DEFAULT_RULES[category]:
                continue
            if re.fullmatch(entry["pattern"], statement, re.I | re.S):
                hits.append(entry["reason"])
    return hits


def classify(sql, policy=None, *, proves_new=None, proves_revoke=None):
    policy = load_policy() if policy is None else policy
    proves_new = (lambda kind, name, signature="": False) if proves_new is None else proves_new
    proves_revoke = (lambda name, signature, roles: False) if proves_revoke is None else proves_revoke
    literals = {}
    try:
        code = _code(sql, literals=literals)
    except Refused as exc:
        return Classification("unknown", (str(exc),))
    ambiguous = not _unqualified_names_are_public(code)
    raw_proves_new, raw_proves_revoke = proves_new, proves_revoke

    def scoped_proves_new(kind, name, signature=""):
        # #11409: under a non-public search_path an unqualified name may
        # designate a platform schema (auth, storage, ...): never proven new.
        if ambiguous and isinstance(name, str) and "." not in name:
            return False
        return raw_proves_new(kind, name, signature)

    def scoped_proves_revoke(name, signature, roles):
        if ambiguous and isinstance(name, str) and "." not in name:
            return False
        return raw_proves_revoke(name, signature, roles)

    proves_new, proves_revoke = scoped_proves_new, scoped_proves_revoke
    history = None
    if policy.get("created_here") == "history":
        def history(kind, name):
            # #11409: tables and routines of `public` or of a schema an
            # earlier migration created, named by no earlier migration.
            if kind == "table":
                return bool(proves_new("table", name))
            if kind in ("function", "procedure"):
                return bool(proves_new("project-" + kind, name))
            return False
    creates_trigger = bool(re.search(
        r"(?:^|;)\s*create\s+(?:or\s+replace\s+)?(?:constraint\s+)?trigger\b", code))
    if not code.strip(" ;"):
        return Classification("unknown", ("no SQL statement",))
    rank = {"additive": 0, "relaxation": 1, "destructive": 2, "unknown": 3}
    # A statement-level DO block may guard its DDL (to_regclass checks);
    # `ON CONFLICT (...) DO NOTHING` is not such a block.
    unconditional = not re.search(r"(?:^|;)\s*do\b", migrations._lex(sql)[1], re.I)
    constraint_marker = bool(migrations._CONSTRAINT_MARKER.search(sql))
    trigger_marker = bool(migrations._TRIGGER_MARKER.search(sql))
    # Names are collected before judging any statement, so a DROP CONSTRAINT
    # or DROP TRIGGER is idempotent only when the same name is recreated.
    added_constraints, created_triggers = set(), set()
    for statement in code.split(";"):
        altered = _alter_actions(statement.strip())
        if altered is not None:
            table, actions = altered
            for action in actions:
                constraint = _ADD_CONSTRAINT_ACTION.fullmatch(action)
                if constraint is not None:
                    added_constraints.add((table, constraint.group("name")))
        trigger = _CREATE_TRIGGER.fullmatch(statement.strip())
        if trigger is not None:
            target = _TRIGGER_TARGET.search(trigger.group("rest"))
            if target is not None:
                created_triggers.add((target.group(1), trigger.group("name")))
    kind, reasons = "additive", []
    unsafe_trigger = False
    seen = []
    for statement in code.split(";"):
        statement = statement.strip()
        if not statement:
            continue
        prefix = "; ".join(seen)
        seen.append(statement)
        if re.match(r"(?:execute|call|do)\b", statement):
            return Classification("unknown", ("dynamic SQL not analysed",), creates_trigger)
        if unconditional and _new_routine_revoke(statement, prefix, proves_new, proves_revoke,
                                                 history,
                                                 unqualified_ambiguous=ambiguous):
            continue
        proof = _proven_additive(
            statement, code, literals, proves_new=proves_new,
            constraint_marker=constraint_marker, trigger_marker=trigger_marker,
            added_constraints=added_constraints, created_triggers=created_triggers,
            unconditional=unconditional, registries=policy.get("registries", []),
            history=history)
        if re.match(r"insert\s+into\b", statement):
            # Preserve the historic exception and fallback matching surface.
            statement = _LITERAL_RE.sub(" ", statement)
        if proof is not None and not _residual_hits(policy, statement):
            # The marker or the frozen proof is the reviewed declaration: an
            # additive file needs no policy entry. Project exceptions keep
            # their class through _residual_hits.
            reasons.extend(proof)
            continue
        if _CREATE_TRIGGER.fullmatch(statement) is not None:
            unsafe_trigger = True
        # Match the entire addition, keeping literal contents opaque. Extra
        # actions, constraints, NULL and computed defaults cannot pass here.
        definition = _column_definition(statement)
        constant_column = False
        if definition is not None:
            default, check, column = definition
            if check is None:
                constant_column = True
            else:
                try:
                    value = _default_value(default, literals)
                except _Unsupported:
                    pass
                else:
                    # A column constraint's CHECK only has to accept the value
                    # N-1 writers produce: the default (they omit the column).
                    # A proven rejection, or an expression we cannot evaluate,
                    # keeps the add destructive (#7531).
                    constant_column = _check_accepts(check, column, value,
                                                     literals) is True
        found = None
        for category in ("destructive", "relaxation", "additive"):
            hits = [entry["reason"] for entry in policy["rules"][category]
                    if re.fullmatch(entry["pattern"], statement, re.I | re.S)
                    and not (constant_column and entry in _DEFAULT_RULES["destructive"]
                             and entry["reason"] == "mandatory column")]
            if category == "additive" and constant_column:
                hits.append("constant default for new mandatory column")
            if hits:
                found = category
                if rank[category] > rank[kind]:
                    kind = category
                reasons.extend(hits if category != "additive" else [])
                break
        if found is None:
            return Classification("unknown", ("statement outside SQL rules: " + statement[:120],), creates_trigger)
    return Classification(kind, tuple(dict.fromkeys(reasons)), unsafe_trigger)


def _valid_repo_path(path):
    return (isinstance(path, str) and bool(path)
            and not PurePosixPath(path).is_absolute()
            and not any(part in ("..", ".", "") for part in path.split("/"))
            and "\n" not in path and "\r" not in path)


def _declaration_for(path, declarations, checksum, renumbered):
    """The declaration entry for `path` and the path it is keyed under.

    A direct entry keyed by `path` is authoritative. Otherwise the train path
    trace resolves old paths that were renumbered into `path`; an entry under
    such an old path is accepted only when its checksum is the current file's
    checksum (the caller still verifies it). Never grants anything by itself.
    """
    if path in declarations:
        return declarations[path], path
    if renumbered:
        pairs = (renumbered.items() if isinstance(renumbered, dict)
                 else renumbered)
        old_paths = sorted({old for old, new in pairs if new == path})
        for old in old_paths:
            entry = declarations.get(old)
            if isinstance(entry, dict) and entry.get("checksum") == checksum:
                return entry, old
        for old in old_paths:
            if old in declarations:
                return declarations[old], old
    return {}, path


def _call_programme_covers(callback, lot, path, checksum, *, declaration,
                           read_file, renumbered):
    """Pass the effective declaration and gated tree reader to a programme
    coverage callback that accepts them; legacy three-argument callbacks keep
    working."""
    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return callback(lot, path, checksum)
    values = {"declaration": declaration, "read_file": read_file,
              "renumbered": renumbered}
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD
           for parameter in parameters.values()):
        kwargs = values
    else:
        kwargs = {name: value for name, value in values.items()
                  if name in parameters and parameters[name].kind in
                  (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                   inspect.Parameter.KEYWORD_ONLY)}
    return callback(lot, path, checksum, **kwargs)


def _call_frozen_bind(binder, path, checksum, verdict, **context):
    """Call a frozen binding with the gate context it accepts; a legacy
    three-argument binder keeps working."""
    try:
        parameters = inspect.signature(binder).parameters
    except (TypeError, ValueError):
        return binder(path, checksum, verdict)
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD
           for parameter in parameters.values()):
        kwargs = context
    else:
        kwargs = {name: value for name, value in context.items()
                  if name in parameters and parameters[name].kind in
                  (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                   inspect.Parameter.KEYWORD_ONLY)}
    return binder(path, checksum, verdict, **kwargs)


def _restore_present(declaration, read_file):
    """The declaration names a nonempty frozen ``*_restore.sql`` file."""
    restore = declaration.get("restore")
    return (isinstance(restore, str) and restore.endswith("_restore.sql")
            and not PurePosixPath(restore).is_absolute()
            and ".." not in PurePosixPath(restore).parts
            and bool(read_file(restore).strip()))


def check(path, data, policy, *, read_file, signed_decision, proves_new=None,
          proves_revoke=None, renumbered=None, bind_declaration=None,
          find_decision=None, programme_covers=None):
    """The frozen policy entry itself is the reviewed migration declaration.

    #11421: with `find_decision(path, checksum, lot, declaration)`, the signed
    owner agreement is found from the file's sum instead of being read from
    the declaration's `decision`.

    #11463 (§11 bis, §17): with `programme_covers(lot, path, checksum)`, a
    migration proven additive whose frozen declaration explicitly accepts
    previous writes (``rejects_previous_writes: false``, an omitted key is
    not covered) and names its restore file needs no
    decision of its own when the carrier lot is covered by a signed
    programme/1 (verdict truthy). Anything else (relaxation, destructive,
    unknown, rejected previous writes, no restore) keeps its decision."""
    try:
        result = classify(data.decode("utf-8"), policy, proves_new=proves_new,
                          proves_revoke=proves_revoke)
    except UnicodeError:
        result = Classification("unknown", ("SQL is not UTF-8",))
    checksum = hashlib.sha256(data).hexdigest()
    declarations = policy.get("declarations", {})
    if not isinstance(declarations, dict):
        declarations = {}
    declaration, declaration_path = _declaration_for(
        path, declarations, checksum, renumbered)
    frozen_checksum = None
    if bind_declaration is not None and isinstance(declaration, dict):
        bound = bind_declaration(path, declaration_path, declaration, data)
        if len(bound) == 3:
            declaration_path, declaration, frozen_checksum = bound
        else:
            declaration_path, declaration = bound
    if (result.kind == "additive" and not result.creates_trigger
            and find_decision is None):
        # Without `sign_at_freeze`, an additive migration needs no declaration;
        # a renumbered declaration is still bound to the carrier lot's frozen
        # one (#10925).
        return result
    reason = "%s: %s (%s)" % (path, result.kind, "; ".join(result.reasons))
    if not isinstance(declaration, dict) or declaration.get("checksum") != checksum:
        raise Refused(reason + "; missing declaration for this checksum")
    if declaration_path != path:
        result = Classification(result.kind, result.reasons, result.creates_trigger,
                                declaration_path)
    lot = declaration.get("lot")
    if type(lot) is not int or lot <= 0:
        raise Refused(reason + "; carrier lot required")
    rejects_previous_writes = False
    if result.creates_trigger:
        rejects_previous_writes = declaration.get("rejects_previous_writes")
        justification = declaration.get("previous_writes_justification")
        if (type(rejects_previous_writes) is not bool
                or not isinstance(justification, str) or not justification.strip()):
            raise Refused(reason + "; trigger requires boolean rejects_previous_writes and previous_writes_justification")
    needs_decision = (result.kind in ("destructive", "unknown")
                      or rejects_previous_writes)
    if find_decision is not None:
        programme_why = ""
        if (programme_covers is not None and result.kind == "additive"
                and declaration.get("rejects_previous_writes", True) is False):
            try:
                restore_ok = _restore_present(declaration, read_file)
            except Refused:
                restore_ok = False
            if not restore_ok:
                programme_why = "programme/1 not applicable: nonempty frozen *_restore.sql required"
            else:
                covered = _call_programme_covers(
                    programme_covers, lot, path, checksum,
                    declaration=declaration, read_file=read_file,
                    renumbered=renumbered)
                if covered:
                    return Classification(
                        result.kind, result.reasons + (
                            getattr(covered, "reason", "") or "covered by a signed programme/1",),
                        result.creates_trigger, result.declaration_path)
                programme_why = ("programme/1 not applicable: %s"
                                 % (getattr(covered, "reason", "") or "lot not covered"))
        # #11421: every migration of the tree, additive ones included, must
        # carry a signed decision matching its logical name and sum.
        verdict = find_decision(path, checksum, lot, declaration)
        if not verdict:
            raise Refused(reason + "; " + (_decision_refusal_detail(verdict) or
                "signed owner agreement attached to carrier lot required")
                + ("; " + programme_why if programme_why else ""))
        if needs_decision or (result.kind == "additive" and not result.creates_trigger):
            return result
    elif needs_decision:
        identifier, option = declaration.get("decision"), declaration.get("approval_option")
        if (type(identifier) is not int or identifier <= 0
                or not isinstance(option, str) or not option):
            raise Refused(reason + "; signed owner agreement attached to carrier lot required")
        verdict = _call_signed_decision(signed_decision, identifier, lot, option,
                                        checksum, frozen_checksum)
        if not verdict:
            detail = _decision_refusal_detail(verdict)
            raise Refused(reason + "; " + (detail or
                "signed owner agreement attached to carrier lot required"))
        return result
    if not _restore_present(declaration, read_file):
        raise Refused(reason + "; nonempty frozen *_restore.sql required")
    return result


class _ProgrammeVerdict:
    """#11463: programme coverage of a carrier lot, truthy when covered; the
    reason is reported either way. `bind(path, checksum, verdict)`, when set,
    rechecks each file against the lot's reviewed frozen head."""
    def __init__(self, covered, reason, decision=None, bind=None):
        self.covered, self.reason, self.decision = bool(covered), reason, decision
        self.bind = bind

    def __bool__(self):
        return self.covered


def _frozen_binding(repo, frozen, carrier_lot=None, *, lot=None):
    """#11463 (B mty-amh-impl-11): the gated file, the declaration it uses and
    the restore file it actually uses must be those of the carrier lot's
    frozen head whose reviews were checked: a migration of the same logical
    name with this exact sum (or its authenticated deterministic train
    renumbering), declared for the controlled carrier lot with this checksum,
    ``rejects_previous_writes: false``, a restore reference and nonempty
    restore bytes that match the reviewed freeze (or its authenticated
    deterministic renumbering). A later edit of the SQL, declaration, restore
    reference or restore bytes is not covered."""
    if carrier_lot is None:
        carrier_lot = lot
    tree = GitTree(repo, frozen)

    def refusal(path, text):
        return _ProgrammeVerdict(False, text)

    def bind(path, checksum, verdict, declaration=None, read_file=None,
             lot=None, renumberings=None):
        expected_lot = carrier_lot if carrier_lot is not None else lot
        if expected_lot is None and isinstance(declaration, dict):
            expected_lot = declaration.get("lot")
        records = list(renumberings or ())
        frozen_paths = tree.logical_sums(logical_name(path))
        exact = [p for p, digest in frozen_paths.items() if digest == checksum]
        matched_path, migration_record = None, None
        if len(exact) == 1:
            matched_path = exact[0]
        elif not exact:
            current_bytes = None
            if read_file is not None:
                try:
                    current_bytes = read_file(path)
                except Exception:  # noqa: BLE001 - unreadable: not covered
                    current_bytes = None
            if (current_bytes is not None
                    and hashlib.sha256(current_bytes).hexdigest() == checksum):
                matches = []
                for frozen_path in sorted(frozen_paths):
                    candidates = [item for item in records
                                  if getattr(item, "old", None) == frozen_path
                                  and getattr(item, "new", None) == path]
                    identities = {(item.old, item.new, item.lot, item.commit,
                                   item.frozen) for item in candidates}
                    if len(identities) != 1:
                        continue
                    record = candidates[0]
                    if expected_lot is not None and record.lot != expected_lot:
                        continue
                    same_train = [item for item in records
                                  if item.commit == record.commit
                                  and item.lot == record.lot]
                    names = migrations.renumber_basenames(sorted(
                        (item.old, item.new) for item in same_train))
                    old_number = migrations.numbered_basename_number(record.old)
                    new_number = migrations.numbered_basename_number(record.new)
                    if (old_number is not None and new_number is not None
                            and migrations.renumber_equivalent(
                                tree.read(frozen_path), current_bytes,
                                old_number, new_number, names)):
                        matches.append((frozen_path, record))
                if len(matches) == 1:
                    matched_path, migration_record = matches[0]
        if matched_path is None:
            return refusal(path, "%s with this sum is not the file reviewed at "
                           "the lot's frozen head %s" % (path, frozen[:12]))
        frozen_sum = hashlib.sha256(tree.read(matched_path)).hexdigest()
        declarations = tree.policy().get("declarations") or {}
        entry = declarations.get(matched_path) if isinstance(declarations, dict) else None
        if (not isinstance(entry, dict) or entry.get("checksum") != frozen_sum
                or entry.get("rejects_previous_writes") is not False):
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s" % (path, frozen[:12]))
        if type(expected_lot) is not int or expected_lot <= 0:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s: carrier lot required"
                           % (path, frozen[:12]))
        entry_lot = entry.get("lot")
        if type(entry_lot) is not int or entry_lot != expected_lot:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s: frozen carrier lot %r is "
                           "not the controlled lot %s"
                           % (path, frozen[:12], entry_lot, expected_lot))
        try:
            frozen_restore_ok = _restore_present(entry, tree.read)
        except Refused:
            frozen_restore_ok = False
        if not frozen_restore_ok:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s" % (path, frozen[:12]))
        if declaration is None:
            return _ProgrammeVerdict(
                True, "%s, file and declaration reviewed at %s"
                % (verdict.reason, frozen[:12]), verdict.decision)
        if not isinstance(declaration, dict):
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s" % (path, frozen[:12]))
        current_lot = declaration.get("lot")
        if type(current_lot) is not int or current_lot != expected_lot:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s: carrier lot %r is not "
                           "the controlled lot %s"
                           % (path, frozen[:12], current_lot, expected_lot))
        if (declaration.get("checksum") != checksum
                or declaration.get("rejects_previous_writes") is not False):
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s" % (path, frozen[:12]))
        if read_file is None:
            return refusal(path, "%s: current restore unreadable" % path)
        try:
            current_restore_ok = _restore_present(declaration, read_file)
        except Refused:
            current_restore_ok = False
        if not current_restore_ok:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s: restore required"
                           % (path, frozen[:12]))
        frozen_restore = entry["restore"]
        current_restore = declaration["restore"]
        selected = [item for item in (migration_record,) if item is not None]
        restore_record = None
        if current_restore != frozen_restore:
            candidates = [item for item in records
                          if getattr(item, "old", None) == frozen_restore
                          and getattr(item, "new", None) == current_restore
                          and (expected_lot is None or item.lot == expected_lot)]
            identities = {(item.old, item.new, item.lot, item.commit,
                           item.frozen) for item in candidates}
            if len(identities) != 1:
                return refusal(path, "%s: declaration differs from the one "
                               "reviewed at the lot's frozen head %s: restore "
                               "reference differs" % (path, frozen[:12]))
            restore_record = candidates[0]
            selected.append(restore_record)
        names = {}
        seen = set()
        for record in selected:
            key = (record.commit, record.lot)
            if key in seen:
                continue
            seen.add(key)
            same_train = [item for item in records
                          if item.commit == record.commit
                          and item.lot == record.lot]
            names.update(migrations.renumber_basenames(sorted(
                (item.old, item.new) for item in same_train)))
        pattern = None
        if names:
            pattern = re.compile("|".join(re.escape(name) for name in
                                          sorted(names, key=len, reverse=True)))
        normalized_entry = _substitute_declaration(entry, pattern, names)

        def core(value):
            return {key: item for key, item in value.items()
                    if key not in ("decision", "approval_option", "checksum")}

        if core(normalized_entry) != core(declaration):
            detail = ""
            if normalized_entry.get("restore") != declaration.get("restore"):
                detail = ": restore reference differs"
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s%s"
                           % (path, frozen[:12], detail))
        frozen_restore_bytes = tree.read(frozen_restore)
        current_restore_bytes = read_file(current_restore)
        old_number = migrations.numbered_basename_number(frozen_restore)
        new_number = migrations.numbered_basename_number(current_restore)
        restore_ok = False
        if current_restore == frozen_restore:
            if frozen_restore_bytes == current_restore_bytes:
                restore_ok = True
            elif old_number is not None and new_number is not None:
                restore_ok = migrations.renumber_equivalent(
                    frozen_restore_bytes, current_restore_bytes,
                    old_number, new_number, names)
        elif (restore_record is not None and old_number is not None
                and new_number is not None):
            restore_ok = migrations.renumber_equivalent(
                frozen_restore_bytes, current_restore_bytes,
                old_number, new_number, names)
        if not restore_ok:
            return refusal(path, "%s: declaration differs from the one reviewed "
                           "at the lot's frozen head %s: restore file %s differs"
                           % (path, frozen[:12], current_restore))
        return _ProgrammeVerdict(True, "%s, file and declaration reviewed at %s"
                                 % (verdict.reason, frozen[:12]), verdict.decision)
    return bind


class GitTree:
    """Read regular files at one exact commit; no checkout or staging access."""
    def __init__(self, repo, sha):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Refused("a full frozen commit SHA is required")
        self.repo, self.sha = repo, sha
        self._grep_cache = {}
        self._renumberings = None
        self._migration_files = None
        self.git("rev-parse", "--verify", sha + "^{commit}")

    def _blob_id(self, commit, path):
        """Regular-file blob OID at `commit:path`, or None."""
        if not _valid_repo_path(path) or not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
            return None
        entries = [entry for entry in
                   self.git("ls-tree", "-z", commit, "--", path).split(b"\0") if entry]
        if len(entries) != 1 or b"\t" not in entries[0]:
            return None
        meta, name = entries[0].split(b"\t", 1)
        parts = meta.split(b" ")
        if (name != path.encode("utf-8") or len(parts) != 3
                or parts[0] not in (b"100644", b"100755") or parts[1] != b"blob"):
            return None
        return parts[2].decode("ascii")

    def _read_at(self, commit, path):
        """Regular-file bytes at `commit:path`, or None when absent/non-regular."""
        if self._blob_id(commit, path) is None:
            return None
        return self.git("show", commit + ":" + path)

    def _blob_bytes(self, oid):
        """Raw bytes of a regular blob OID already listed in a tree."""
        if not re.fullmatch(r"[0-9a-f]{40}", str(oid)):
            return None
        return self.git("cat-file", "blob", oid)

    def _train_mapping(self, commit, parents, message):
        """Authenticated renames of one train composition commit.

        Only a deterministic train commit shape counts: train identity, the
        `Integration train` JSON header with its members, trailer lots, the
        matching `ameesh-migration:` numbering (several migrations per lot are
        allowed, #2481), and the actual rename from a member parent to the
        composed tree. The rename is authenticated when the bytes are identical
        or when the new bytes are exactly the deterministic renumbering of the
        old ones (renamed basenames substituted, own number rewritten in
        comment lines only, #10865); any other byte change grants nothing.
        """
        lines = message.splitlines()
        if (len(lines) < 3 or lines[0] != "Integration train"
                or lines[1].strip()):
            return []
        try:
            header = json.loads(lines[2])
        except ValueError:
            return []
        if (not isinstance(header, dict)
                or not {"source", "target", "base", "nonce", "members"} <= set(header)
                or not isinstance(header.get("base"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", header["base"])
                or not isinstance(header.get("members"), list)
                or not parents or parents[0] != header["base"]):
            return []
        members = {}
        for member in header["members"]:
            if (not isinstance(member, list) or len(member) != 6
                    or type(member[0]) is not int
                    or not isinstance(member[4], str)
                    or not re.fullmatch(r"[0-9a-f]{40}", member[4])):
                return []
            members[member[0]] = member[4]
        numbering, works, traces = {}, set(), []
        for line in lines[3:]:
            if line.startswith("ameesh-migration: "):
                match = re.fullmatch(r"ameesh-migration: (\d+) (\d+) (\d+)", line)
                if not match:
                    return []
                lot, reserved, landed = (int(group) for group in match.groups())
                numbering.setdefault(lot, set()).add((reserved, landed))
            elif line.startswith("ameesh-work: "):
                match = re.fullmatch(r"ameesh-work: (\d+)", line)
                if not match:
                    return []
                works.add(int(match.group(1)))
            elif line.startswith(TRACE_PREFIX):
                try:
                    entry = json.loads(line[len(TRACE_PREFIX):].strip())
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                old, new, lot = entry.get("from"), entry.get("to"), entry.get("lot")
                if (not _valid_repo_path(old) or not _valid_repo_path(new)
                        or old == new or type(lot) is not int or lot <= 0):
                    continue
                traces.append((old, new, lot))
        found = {}
        by_lot: dict[int, list[dict]] = {}
        for old, new, lot in traces:
            if lot not in works or lot not in numbering or lot not in members:
                continue
            frozen = members[lot]
            if frozen not in parents:
                continue
            old_path, new_path = PurePosixPath(old), PurePosixPath(new)
            if old_path.parent != new_path.parent:
                continue
            old_match = re.fullmatch(r"(\d+)([_-].*)", old_path.name)
            new_match = re.fullmatch(r"(\d+)([_-].*)", new_path.name)
            if (old_match is None or new_match is None
                    or old_match.group(2) != new_match.group(2)
                    or len(old_match.group(1)) != len(new_match.group(1))):
                continue
            old_number, new_number = int(old_match.group(1)), int(new_match.group(1))
            pair = (old_number, new_number)
            if pair not in numbering[lot]:
                continue
            old_blob = self._blob_id(frozen, old)
            new_blob = self._blob_id(commit, new)
            # In a chained composition the old path or the new path may be
            # another rename's counterpart in the same train (e.g.
            # 0848_restore -> 0847_restore and 0849_restore -> 0848_restore):
            # the bytes moved if the old blob is no longer left at the old
            # path.
            if (old_blob is None or new_blob is None
                    or self._blob_id(commit, old) == old_blob):
                continue
            by_lot.setdefault(lot, []).append(dict(
                old=old, new=new, frozen=frozen, old_number=old_number,
                new_number=new_number, old_blob=old_blob, new_blob=new_blob))
        for lot, candidates in sorted(by_lot.items()):
            # #10865 : a changed blob is authenticated only as the exact
            # deterministic renumbering of the old one. The basename map comes
            # from the renames of this same train commit and lot; when an entry
            # fails, that map shrinks and the remaining entries are rechecked,
            # so no forged name substitution can grant another file.
            active = candidates
            accepted: list[dict] = []
            while active:
                names = migrations.renumber_basenames(
                    sorted((item["old"], item["new"]) for item in active))
                keep = []
                for item in active:
                    if item["old_blob"] == item["new_blob"]:
                        keep.append(item)
                        continue
                    old_data = self._blob_bytes(item["old_blob"])
                    new_data = self._blob_bytes(item["new_blob"])
                    if (old_data is not None and new_data is not None
                            and migrations.renumber_equivalent(
                                old_data, new_data, item["old_number"],
                                item["new_number"], names)):
                        keep.append(item)
                if len(keep) == len(active):
                    accepted = keep
                    break
                active = keep
            for item in accepted:
                record = Renumbering(item["old"], item["new"], lot, commit,
                                     item["frozen"], header["base"],
                                     tuple(parents), item["old_blob"])
                found[(record.old, record.new, lot)] = record
        return list(found.values())

    def renumberings(self):
        """#10710: every authenticated train rename in the reachable history.

        Each candidate commit is read on its own; only a verified train
        composition commit contributes renames. Records are kept by
        destination and provenance: a path reused by an older train with
        another destination must not erase the current migration's proof.
        Ambiguity is refused by the caller, never treated as no renumbering.
        """
        if self._renumberings is not None:
            return self._renumberings
        # The train commit that renumbered a migration can be arbitrarily far
        # behind the frozen head (later releases and slots add commits): read
        # the whole reachable history, prefiltered on the train subject line.
        raw = self.git(
            "log", "--grep=^Integration train",
            "--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%P%x00%B%x1e",
            self.sha)
        found = {}
        for record in raw.split(b"\x1e"):
            record = record.strip(b"\n")
            if not record:
                continue
            fields = record.split(b"\x00", 6)
            if len(fields) != 7:
                continue
            commit, author, author_mail, committer, committer_mail = (
                field.decode("utf-8", "replace") for field in fields[:5])
            if (author != "ameesh train" or author_mail != "train@ameesh.invalid"
                    or committer != "ameesh train"
                    or committer_mail != "train@ameesh.invalid"):
                continue
            parents = fields[5].decode("ascii", "replace").split()
            message = fields[6].decode("utf-8", "replace")
            for item in self._train_mapping(commit, parents, message):
                found[(item.old, item.new, item.lot, item.commit,
                       item.frozen)] = item
        self._renumberings = list(found.values())
        return self._renumberings

    def logical_sums(self, name):
        """#11421: ``{path: sha256}`` of the migration files of this tree
        whose logical name is `name` (rollbacks excluded)."""
        if self._migration_files is None:
            files = {}
            listing = self.git("ls-tree", "-r", "-z", "--name-only", self.sha)
            for raw in listing.split(b"\0"):
                path = raw.decode("utf-8", "replace")
                lower = path.lower()
                if (lower.endswith(".sql") and not lower.endswith("_restore.sql")
                        and "migrations" in path.split("/")[:-1]):
                    files.setdefault(logical_name(path), []).append(path)
            self._migration_files = files
        return {path: hashlib.sha256(self.read(path)).hexdigest()
                for path in self._migration_files.get(name, ())}

    def migration_paths(self):
        """#10710: authenticated old -> new path map; ambiguous olds refused."""
        mapping = {}
        for item in self.renumberings():
            prior = mapping.get(item.old)
            if prior is not None and prior != item.new:
                raise Refused("ambiguous train renumbering for %s" % item.old)
            mapping[item.old] = item.new
        return mapping

    def git(self, *args):
        try:
            return subprocess.run(["git", "-C", self.repo, *args], capture_output=True,
                                  check=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused("frozen Git read failed: %s" % " ".join(args)) from exc

    def grep(self, word, directory=None):
        """Repository-relative migration paths whose frozen text contains
        `word`, case-insensitively. A fixed-string search: the word is SQL, not
        a pattern. Exit 1 is an honest "no match"; any other failure refuses."""
        directory = migrations.REPO_PATH if directory is None else directory
        key = (word, directory)
        if key in self._grep_cache:
            return self._grep_cache[key]
        try:
            result = subprocess.run(
                ["git", "-C", self.repo, "grep", "-l", "-i", "-w", "-F", "-e",
                 word, self.sha, "--", directory],
                capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused("frozen Git read failed: git grep") from exc
        if result.returncode == 1:
            paths = []
        elif result.returncode != 0:
            raise Refused("frozen Git read failed: git grep")
        else:
            paths = [line.partition(":")[2] for line in
                     result.stdout.decode("utf-8", "replace").splitlines()
                     if line.partition(":")[2]]
        self._grep_cache[key] = paths
        return paths

    def grep_regex(self, pattern, directory=None):
        """Repository-relative paths whose frozen text matches a POSIX
        extended regex, case-insensitively, under `directory`."""
        directory = migrations.REPO_PATH if directory is None else directory
        key = ("re", pattern, directory)
        if key in self._grep_cache:
            return self._grep_cache[key]
        try:
            result = subprocess.run(
                ["git", "-C", self.repo, "grep", "-l", "-i", "-E", "-e",
                 pattern, self.sha, "--", directory],
                capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused("frozen Git read failed: git grep") from exc
        if result.returncode == 1:
            paths = []
        elif result.returncode != 0:
            raise Refused("frozen Git read failed: git grep")
        else:
            paths = [line.partition(":")[2] for line in
                     result.stdout.decode("utf-8", "replace").splitlines()
                     if line.partition(":")[2]]
        self._grep_cache[key] = paths
        return paths

    def read(self, path, *, optional=False):
        if (not isinstance(path, str) or not path or PurePosixPath(path).is_absolute()
                or any(part in ("..", ".", "") for part in path.split("/"))
                or "\n" in path or "\r" in path):
            raise Refused("invalid repository-relative file: %s" % path)
        entries = self.git("ls-tree", "-z", self.sha, "--", path).split(b"\0")
        entries = [entry for entry in entries if entry]
        if not entries and optional:
            return None
        if (len(entries) != 1 or b"\t" not in entries[0]
                or entries[0].split(b"\t", 1)[1] != path.encode()
                or entries[0].split(b" ", 1)[0] not in (b"100644", b"100755")):
            raise Refused("%s: regular frozen file required" % path)
        return self.git("show", self.sha + ":" + path)

    def declaration_files(self, commit=None):
        """#11412 : `{name: bytes}` of the own-file declarations at `commit`.

        Only regular `*.json` files directly under [`DECLARATIONS_DIR`] are
        declarations; any other entry there is refused, never skipped."""
        commit = self.sha if commit is None else commit
        found = {}
        for entry in self.git("ls-tree", "-z", commit, "--",
                              DECLARATIONS_DIR + "/").split(b"\0"):
            if not entry:
                continue
            meta, _, name = entry.partition(b"\t")
            name = name.decode("utf-8", "replace")
            parts = meta.split(b" ")
            if (len(parts) != 3 or parts[0] not in (b"100644", b"100755")
                    or parts[1] != b"blob" or not name.endswith(".json")
                    or PurePosixPath(name).parent != PurePosixPath(DECLARATIONS_DIR)):
                raise Refused("%s: only regular <migration>.json declarations belong here"
                              % name)
            found[name] = self._blob_bytes(parts[2].decode("ascii"))
        return found

    def declarations_at(self, commit):
        """#11412 : `{migration path: entry}` of both declaration sources at
        `commit`, or None when none is readable there."""
        data = self._read_at(commit, POLICY_PATH)
        policy = {"declarations": {}}
        if data is not None:
            try:
                policy = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                policy = None
        if not isinstance(policy, dict) or not isinstance(policy.get("declarations"), dict):
            policy = None
        try:
            files = self.declaration_files(commit)
        except Refused:
            files = {}
        if policy is None and not files:
            return None
        try:
            return merge_declaration_files(policy or {"declarations": {}},
                                           files)["declarations"]
        except Refused:
            return None

    def policy(self):
        data = self.read(POLICY_PATH, optional=True)
        try:
            policy = load_policy(None if data is None else data.decode("utf-8"))
        except UnicodeError as exc:
            raise Refused("staging migration policy is not UTF-8") from exc
        return merge_declaration_files(policy, self.declaration_files())


def _declaration_renames(renumberings):
    return migrations.renumber_basenames(
        sorted((item.old, item.new) for item in renumberings))


def _substitute_declaration(value, pattern, names):
    if pattern is None:
        return value
    if isinstance(value, str):
        return pattern.sub(lambda match: names[match.group()], value)
    if isinstance(value, list):
        return [_substitute_declaration(item, pattern, names) for item in value]
    if isinstance(value, dict):
        return {key: _substitute_declaration(item, pattern, names)
                for key, item in value.items()}
    return value


_TRIGGER_DECLARATION_FIELDS = (
    "rejects_previous_writes", "previous_writes_justification")


def _core_declaration(entry):
    # #10702: decision and approval_option may change mechanically;
    # #10865: the checksum follows a proven deterministic renumbering;
    # #10925: carrier lot and trigger fields have their own check below.
    return {key: value for key, value in entry.items()
            if key not in ("decision", "approval_option", "checksum")}


def _bind_renumbered_declaration(tree, path, data, declaration,
                                 declaration_path, renumberings,
                                 signed_decision=None):
    """#10710, #10865, #10925: link a renumbered declaration to the carrier lot's frozen one.

    Historical declarations outside renumbering keep the reviewed-policy
    contract. When the train moved a file old -> new, the declaration now
    under `path` (new key or old key resolved by the trace) must match the
    declaration frozen in the carrier lot's parent/base policy and the SQL
    bytes must be the frozen migration bytes, or exactly their deterministic
    renumbering (#10865: renamed basenames substituted, own number rewritten
    in comment lines only). Decision fields and approval_option may still
    follow #10702. #10925: the carrier lot may move to the lot of a signed
    owner decision covering the same migration — the new lot is accepted only
    after `signed_decision(decision, lot, approval_option)` proves that
    decision, and the SQL/checksum binding above proves it is the same
    migration — and trigger declaration fields (rejects_previous_writes,
    previous_writes_justification) may be added when the frozen declaration
    does not carry them; existing trigger fields stay fixed. Any other core
    change is refused. The checksum may follow the transformed bytes only
    after that proof. Returns the effective declaration path and declaration
    (with its checksum rebound when the frozen one still carries the old
    bytes' digest).
    """
    if not isinstance(declaration, dict):
        return declaration_path, declaration
    candidates = [item for item in renumberings if item.new == path]
    if not candidates:
        return declaration_path, declaration
    identities = {(item.old, item.lot, item.frozen) for item in candidates}
    if len(identities) != 1:
        raise Refused("%s: ambiguous renumbering trace for this declaration" % path)
    record = candidates[0]
    same_train = [item for item in renumberings
                  if item.commit == record.commit and item.lot == record.lot]
    names = _declaration_renames(same_train)
    pattern = None
    if names:
        pattern = re.compile("|".join(re.escape(name) for name in
                                      sorted(names, key=len, reverse=True)))

    def normalized(value):
        return _substitute_declaration(value, pattern, names)

    current_sum = hashlib.sha256(data).hexdigest()
    frozen_bytes = tree._read_at(record.frozen, record.old)
    frozen_sum = (hashlib.sha256(frozen_bytes).hexdigest()
                  if frozen_bytes is not None else None)
    declared_sum = declaration.get("checksum")
    if not isinstance(declared_sum, str) or declared_sum not in (current_sum, frozen_sum):
        # Neither the frozen authorization nor a declaration re-bound to the
        # current bytes: leave the checksum refusal to `check`.
        return declaration_path, declaration
    # The train already renamed the current declaration's paths: normalize the
    # frozen entry only, once (a current path may be another old name in a
    # chained restore renumbering, e.g. 0701_restore -> 0700_restore while
    # 0700_restore -> 0699_restore).
    current_core = _core_declaration(declaration)
    order = []
    for commit in (record.frozen, record.base, *record.parents):
        if commit and commit not in order:
            order.append(commit)
    frozen_entry = None
    for commit in order:
        # #11412 : the common file or the migration's own declaration file
        declared = tree.declarations_at(commit)
        if declared is None:
            continue
        entry = declared.get(record.old)
        if isinstance(entry, dict):
            frozen_entry = entry
            break
    if frozen_entry is None:
        raise Refused("%s: renumbered declaration absent from the carrier lot's frozen policy" % path)
    if frozen_entry.get("checksum") != frozen_sum:
        raise Refused("%s: renumbered declaration differs from the carrier lot's frozen declaration" % path)
    frozen_core = normalized(_core_declaration(frozen_entry))
    bound = ("lot",) + _TRIGGER_DECLARATION_FIELDS
    if ({key: value for key, value in frozen_core.items() if key not in bound}
            != {key: value for key, value in current_core.items()
                if key not in bound}):
        raise Refused("%s: renumbered declaration differs from the carrier lot's frozen declaration" % path)
    for field in _TRIGGER_DECLARATION_FIELDS:
        if field in frozen_core and (field not in current_core
                                     or current_core[field] != frozen_core[field]):
            raise Refused(
                "%s: renumbered declaration differs from the carrier lot's "
                "frozen declaration" % path)
    lot_changed = current_core.get("lot") != frozen_core.get("lot")
    if lot_changed and (type(current_core.get("lot")) is not int
                        or current_core.get("lot") <= 0):
        raise Refused("%s: carrier lot required" % path)
    old_number = migrations.numbered_basename_number(record.old)
    new_number = migrations.numbered_basename_number(record.new)
    if (frozen_bytes is None or old_number is None or new_number is None
            or not migrations.renumber_equivalent(
                frozen_bytes, data, old_number, new_number, names)):
        raise Refused("%s: renumbered SQL differs from the carrier lot's frozen declaration" % path)
    if lot_changed:
        identifier, option = (declaration.get("decision"),
                              declaration.get("approval_option"))
        if (type(identifier) is not int or identifier <= 0
                or not isinstance(option, str) or not option):
            raise Refused(
                "%s: renumbered declaration changes carrier lot to %s without a "
                "signed owner decision" % (path, current_core["lot"]))
        verdict = (None if signed_decision is None else
                   _call_signed_decision(signed_decision, identifier,
                                         current_core["lot"], option, current_sum,
                                         frozen_sum))
        if not verdict:
            message = ("%s: renumbered declaration carrier lot %s is not authorized by "
                       "signed owner decision %s"
                       % (path, current_core["lot"], identifier))
            detail = _decision_refusal_detail(verdict)
            raise Refused(message + ("; " + detail if detail else ""))
    if declared_sum != current_sum:
        declaration = dict(declaration, checksum=current_sum)
    if declaration_path != path:
        return declaration_path, declaration, frozen_sum
    return record.old, declaration, frozen_sum


class _SignedDecisionRefusal:
    """Falsy verdict whose reason names both checksums on a binding mismatch."""
    def __init__(self, reason):
        self.reason = reason

    def __bool__(self):
        return False

    def __eq__(self, other):
        return other is False or other is self

    def __hash__(self):
        return hash(False)

    def __repr__(self):
        return "_SignedDecisionRefusal(%r)" % self.reason


_APPROVED_SHA256 = re.compile(r"[0-9a-f]{64}")
_FULL_SHA256_TEXT = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")

#: #10946: dated cutoff (2026-12-21T00:30:00Z) between the closed set of
#: legacy decisions -- accepted with exactly one full SHA-256 in their signed
#: textual scope, with a report warning -- and new decisions, which require an
#: explicit structured approved field bound to the selected option (or answer).
#: Dated constant, never a client parameter. expire: 2027-01-20.
LEGACY_TEXT_BINDING_CUTOFF_TS = 1797813000.0
LEGACY_TEXT_BINDING_WARNING = "décision héritée, liaison textuelle"


class _SignedDecisionAcceptance:
    """Truthy accepted verdict carrying an optional report warning."""
    def __init__(self, warning=None, signed_at=None):
        self.warning = warning
        self.signed_at = signed_at

    def __bool__(self):
        return True


def _collect_approved_checksums(source, found, invalid):
    """Collect exact digests from explicit approved-checksum structured fields.

    Only field values that are a full 64-hex SHA-256 (a string, or a list /
    tuple / set / dict of such strings) count. No substring extraction from
    prose, no free-text parsing: an invalid value is recorded for refusal.
    """
    if not isinstance(source, dict):
        return
    from . import decisions
    fields = decisions.APPROVED_CHECKSUM_FIELDS

    def take(value):
        if isinstance(value, str):
            digest = value.strip().lower()
            if _APPROVED_SHA256.fullmatch(digest):
                found.add(digest)
            else:
                invalid.append(value)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                take(item)
        elif isinstance(value, dict):
            for item in value.values():
                take(item)
        else:
            invalid.append(value)

    for key, value in source.items():
        if isinstance(key, str) and key.lower() in fields:
            take(value)


def _approved_decision_checksums(view):
    """Return (explicit approved SHA-256 sums, invalid approved field values).

    #10946: an approval is read exclusively from the selected option's
    explicit structured approved fields -- never from the request as a whole
    nor the answer, so choosing a refusal option cannot approve a sum merely
    present in the request. Only explicit structured approved fields
    (``approved_sha256``, ``approved_checksums``, ``authorized_...``) count;
    free text and generic checksum fields are ignored because their role
    cannot be interpreted without ambiguity. Fields of a rejected option are
    never read.
    """
    found, invalid = set(), []
    if not isinstance(view, dict):
        return (), tuple(invalid)
    answer = view.get("answer")
    selected = answer.get("option") if isinstance(answer, dict) else None
    if selected is not None:
        for option in view.get("options") or []:
            if isinstance(option, dict) and option.get("key") == selected:
                _collect_approved_checksums(option, found, invalid)
    return tuple(sorted(found)), tuple(invalid)


def _sha256_sums_in_value(value, found):
    if isinstance(value, str):
        for match in _FULL_SHA256_TEXT.finditer(value):
            found.add(match.group(0).lower())
    elif isinstance(value, dict):
        for item in value.values():
            _sha256_sums_in_value(item, found)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _sha256_sums_in_value(item, found)


def _legacy_decision_checksums(view):
    """Distinct full SHA-256 sums in a legacy decision's signed scope.

    #10946: the closed historical set (requests created before the dated
    cutoff) is accepted when the signed scope -- question, selected option and
    answer -- contains exactly one distinct full SHA-256 equal to the file.
    No negation heuristic: rejected options and proof metadata are excluded.
    """
    found = set()
    if not isinstance(view, dict):
        return ()
    _sha256_sums_in_value(view.get("question"), found)
    answer = view.get("answer") if isinstance(view.get("answer"), dict) else {}
    selected = answer.get("option")
    if selected is not None:
        for option in view.get("options") or []:
            if isinstance(option, dict) and option.get("key") == selected:
                _sha256_sums_in_value(option, found)
    _sha256_sums_in_value(answer.get("text"), found)
    _sha256_sums_in_value(answer.get("option_label"), found)
    from . import decisions
    for key, value in answer.items():
        if isinstance(key, str) and key.lower() in decisions.SIGNED_CHECKSUM_FIELDS:
            _sha256_sums_in_value(value, found)
    return tuple(sorted(found))


def signed_decision_checksums(view):
    """SHA-256 sums explicitly approved by signed structured fields of a view."""
    return _approved_decision_checksums(view)[0]


def _call_signed_decision(callback, identifier, lot, option, checksum=None,
                          frozen_checksum=None):
    """Call a signed-decision proof callback, passing the file checksum (and,
    for a proven renumbering, the carrier lot's frozen checksum) when it
    accepts them; legacy three-argument callbacks still work."""
    if checksum is None and frozen_checksum is None:
        return callback(identifier, lot, option)
    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return callback(identifier, lot, option)
    named_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                   inspect.Parameter.KEYWORD_ONLY)

    def named(name):
        parameter = parameters.get(name)
        return parameter is not None and parameter.kind in named_kinds

    kwargs = {}
    if checksum is not None and named("checksum"):
        kwargs["checksum"] = checksum
    if frozen_checksum is not None and named("frozen_checksum"):
        kwargs["frozen_checksum"] = frozen_checksum
    if kwargs:
        return callback(identifier, lot, option, **kwargs)
    if checksum is not None:
        positional = [parameter for parameter in parameters.values()
                      if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                            inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        if len(positional) >= 4:
            return callback(identifier, lot, option, checksum)
    return callback(identifier, lot, option)


def _decision_refusal_detail(verdict):
    detail = getattr(verdict, "reason", None)
    return detail if isinstance(detail, str) and detail else None


def _signed_sums_mismatch(identifier, signed, accepted, *, legacy=False):
    """Refusal detail naming the signed sum(s) and the file sum(s)."""
    if len(signed) == 1:
        return ("decision #%d signs sha256 %s, not file sha256 %s"
                % (int(identifier), signed[0], ", ".join(accepted)))
    if legacy:
        return ("decision #%d's signed legacy scope mentions sha256 sums (%s), "
                "none matching file sha256 %s"
                % (int(identifier), ", ".join(signed), ", ".join(accepted)))
    return ("decision #%d signs sha256 sums (%s), none matching file sha256 %s"
            % (int(identifier), ", ".join(signed), ", ".join(accepted)))


def _other_lot_refusal(identifier, lot, view, accepted, *, approved=(),
                       invalid=(), legacy_sums=(), issue=None,
                       checksum_diagnostics=True):
    """Refusal detail for a decision opened on another lot (#10967).

    Always names the decision's lot and the declared carrier lot, and the
    decision's sum(s) and the file sum(s) when they exist. When a structural
    issue already explains the refusal (for example a decision not answered
    yet, #11036), `checksum_diagnostics=False` omits the approved-sum verdict,
    which would wrongly claim the option carries no approved field.
    """
    identifier = int(identifier)
    decision_lot = (view or {}).get("lot")
    parts = [
        "signed owner agreement attached to carrier lot required: "
        "decision #%d is attached to lot %s, not carrier lot %s"
        % (identifier, decision_lot, lot),
    ]
    if issue:
        parts.append(issue)
    if not accepted:
        parts.append("exact file sha256 required to bind a decision opened on "
                     "another lot")
        file_sums = "an exact file sha256"
    else:
        file_sums = ", ".join(accepted)
    if not checksum_diagnostics:
        if accepted:
            parts.append("file sha256 %s" % file_sums)
        return _SignedDecisionRefusal("; ".join(parts))
    if invalid:
        parts.append("decision #%d carries an invalid approved sha256 field, "
                     "not file sha256 %s" % (identifier, file_sums))
    elif approved:
        if accepted and any(item in accepted for item in approved):
            parts.append("decision #%d signs sha256 %s (file sha256 %s)"
                         % (identifier, ", ".join(approved), file_sums))
        elif accepted:
            parts.append(_signed_sums_mismatch(identifier, approved, accepted))
        else:
            parts.append("decision #%d signs sha256 %s"
                         % (identifier, ", ".join(approved)))
    elif legacy_sums:
        signed = ("text cites sha256 %s" % legacy_sums[0] if len(legacy_sums) == 1
                  else "text cites sha256 sums (%s)" % ", ".join(legacy_sums))
        parts.append("decision #%d signs no full sha256 checksum in an explicit "
                     "approved field (free text is not proof; %s), not file sha256 %s"
                     % (identifier, signed, file_sums))
    else:
        parts.append("decision #%d signs no full sha256 checksum in an explicit "
                     "approved field (free text is not proof), not file sha256 %s"
                     % (identifier, file_sums))
    return _SignedDecisionRefusal("; ".join(parts))


def staging_signed_sums(option):
    """#11421: the ``{logical name: sha256}`` map an option signs in
    `approved_sha256`, or None (list form, prose, or any invalid entry)."""
    value = option.get("approved_sha256") if isinstance(option, dict) else None
    if not isinstance(value, dict) or not value:
        return None
    sums = {}
    for name, digest in value.items():
        if (not _valid_repo_path(name) or not isinstance(digest, str)
                or not _APPROVED_SHA256.fullmatch(digest)):
            return None
        sums[name] = digest
    return sums


def decision_finder(db, project, *, public_only=False):
    """#11421 (§17.4): `find(lot) -> (candidates, excluded)`.

    Among the decisions attached to `lot`, those signing a staging migration
    map (an option with ``approved_sha256 = {logical name: sha256}``). A
    candidate ``(id, option, sums)`` is answered on the option carrying the
    map, signature requested and proven, same project and lot, not superseded.
    Every other one is ``(id, reason)`` in `excluded`, cited on a refusal."""
    def find(lot):
        from . import decisions, storage
        candidates, excluded = [], []
        for row in storage.of(db).decisions.for_work_item(str(lot)):
            view = decisions.view_of(row)
            options = [option for option in view.get("options") or ()
                       if isinstance(option, dict)]
            if not any(staging_signed_sums(option) for option in options):
                continue
            identifier = int(view["id"])
            answer = view.get("answer") if isinstance(view.get("answer"), dict) else {}
            selected = answer.get("option")
            sums = next((staging_signed_sums(option) for option in options
                         if option.get("key") == selected), None)
            issue = None
            if view.get("state") != "answered":
                issue = "not answered (state %s)" % (view.get("state") or "unknown")
            elif not view.get("needs_signature"):
                issue = "no owner signature requested"
            elif view.get("project") != project:
                issue = "project %r, not %r" % (view.get("project"), project)
            elif view.get("lot") != lot:
                issue = "attached to lot %s" % view.get("lot")
            elif sums is None:
                issue = "answer selects option %r, which signs no sums" % selected
            else:
                try:
                    decisions.require_current(db, view, public_only=public_only)
                    valid, why = decisions.verify_proof(db, view, public_only=public_only)
                except decisions.DecisionError as exc:
                    valid, why = False, str(exc)
                if not valid:
                    issue = "signature not proven (%s)" % (why or "invalid proof")
            if issue:
                excluded.append((identifier, issue))
            else:
                candidates.append((identifier, selected, sums))
        return candidates, excluded
    return find


def _staging_decision(tree, path, checksum, lot, declaration, candidates, excluded):
    """#11421: the one signed decision of the carrier lot for this file, as
    ``{"id", "option", "sums"}``, or a refusal citing the candidates."""
    name = logical_name(path)
    matches = [entry for entry in candidates if entry[2].get(name) == checksum]

    def cite():
        parts = ["#%d %s" % (identifier, "signs %s" % ", ".join(
                     "%s=%s" % item for item in sorted(sums.items())))
                 for identifier, _option, sums in candidates]
        parts += ["#%d %s" % item for item in excluded]
        return "; candidates: " + (" | ".join(parts) if parts else "none")

    head = "staging signature (%s sha256 %s, carrier lot %s): " % (name, checksum, lot)
    if len(matches) != 1:
        return _SignedDecisionRefusal(head + (
            "no signed decision of the carrier lot signs this sum" if not matches else
            "%d signed decisions sign this sum, exactly one required" % len(matches))
            + cite())
    identifier, option, sums = matches[0]
    for signed_name, digest in sorted(sums.items()):
        found = tree.logical_sums(signed_name)
        if list(found.values()) != [digest]:
            return _SignedDecisionRefusal(head + (
                "decision #%d signs %s sha256 %s, %s in the frozen tree (stale signature)"
                % (identifier, signed_name, digest,
                   "absent" if not found else ", ".join(
                       "%s sha256 %s" % item for item in sorted(found.items())))))
    declared_option = declaration.get("approval_option")
    if declared_option is not None and declared_option != option:
        return _SignedDecisionRefusal(head + "declaration names option %r, decision #%d "
                                      "is answered %r" % (declared_option, identifier, option))
    if "decision" in declaration and declaration.get("decision") != identifier:
        return _SignedDecisionRefusal(head + "declaration names decision %r, the signed "
                                      "decision found is #%d" % (declaration.get("decision"),
                                                                 identifier))
    return {"id": identifier, "option": option, "sums": dict(sorted(sums.items()))}


def decision_verifier(db, project, *, public_only=False, include_date=False):
    """Use full authority before migrations, or public consumed proofs for bureau.

    When the caller supplies the file's SHA-256 (`checksum`), the cited
    decision must prove the exact file:
    * new decisions (request created at or after the dated cutoff
      `LEGACY_TEXT_BINDING_CUTOFF_TS`, 2026-12-21T00:30:00Z): the selected
      option must carry the file's exact sum among the sums of an explicit
      structured approved-checksum field (`approved_sha256`,
      `approved_checksums`, `authorized_...`). A request-level or answer-level
      field never counts: choosing a refusal option must not approve the
      migration. Free text and generic checksum fields are not proof.
    * legacy decisions (created before the cutoff, closed set): the signed
      scope (question, selected option, answer) may contain several full
      SHA-256 sums; the decision is accepted when the file's sum (or the
      carrier lot's frozen sum for a proven renumbering) is one of them, with
      the warning `décision héritée, liaison textuelle` (naming the multiple
      scope when there is more than one sum); when absent the decision is
      accepted with the warning `décision héritée sans somme, liaison non
      vérifiée`; when none of the signed sums matches the file the decision is
      refused naming both sets of sums.
    Since #10967 an answered decision opened on another lot of the same project
    is also accepted, but only when its owner signature is verified and the
    selected option carries the file's exact sum in an explicit structured
    approved-checksum field; otherwise it is refused with a message naming
    both lots and both sums. The same-lot rules are unchanged.
    For a proven renumbering the carrier lot's frozen file sum is accepted as
    well as the renumbered file's current sum. A partial or prefix sum never
    counts; an invalid approved field is refused; mismatch names the file
    sum(s) and the signed sum(s).
    """
    def verify(identifier, lot, option, checksum=None, frozen_checksum=None):
        from . import decisions
        view = decisions.get(db, identifier)
        answer = (view or {}).get("answer") or {}
        if not isinstance(answer, dict):
            return False
        if not view:
            return False
        def accepted_verdict():
            if not include_date:
                return True
            from . import storage
            proof = answer.get("proof") or {}
            rows = storage.of(db).approvals.recent(
                action=decisions.APPROVAL_ACTION, artifact_hash=proof.get("digest"),
                limit=20, proof_only=public_only)
            try:
                row = next(r for r in rows if int(r["id"]) == int(proof["approval_id"]))
                signed = json.loads(row["signed_payload"].split("|", 2)[2])
                stamp = signed["ts"]
                if type(stamp) is not int or stamp <= 0:
                    return False
                when = datetime.datetime.fromtimestamp(stamp / 1_000_000,
                                                        datetime.timezone.utc)
                if when > datetime.datetime.now(datetime.timezone.utc):
                    return False
                return _SignedDecisionAcceptance(signed_at=when)
            except (IndexError, KeyError, TypeError, ValueError, OverflowError,
                    OSError, StopIteration, AttributeError):
                return False
        if view.get("lot") != lot:
            # #10967: a decision opened on another lot of the same project is
            # accepted only with a verified owner signature and the file's
            # exact sum in an explicit structured approved field.
            accepted = list(dict.fromkeys(
                value for value in (checksum, frozen_checksum)
                if isinstance(value, str) and value))
            approved, invalid = _approved_decision_checksums(view)
            legacy_sums = _legacy_decision_checksums(view)

            def refuse(issue=None, **kwargs):
                return _other_lot_refusal(
                    identifier, lot, view, accepted, approved=approved,
                    invalid=invalid, legacy_sums=legacy_sums, issue=issue,
                    **kwargs)

            decision_lot = view.get("lot")
            if type(decision_lot) is not int or decision_lot <= 0:
                return refuse("decision has no valid lot")
            if view.get("state") != "answered":
                return refuse("decision is not answered",
                              checksum_diagnostics=False)
            if view.get("project") != project:
                return refuse("decision project %r is not migration project %r"
                              % (view.get("project"), project))
            if answer.get("option") != option:
                return refuse("answer does not select option %s" % option)
            if option not in {entry.get("key") for entry in (view.get("options") or [])
                              if isinstance(entry, dict)}:
                return refuse("option %s is not one of the decision options" % option)
            try:
                decisions.require_current(db, view, public_only=public_only)
                valid, why = decisions.verify_proof(
                    db, view, public_only=public_only)
            except decisions.DecisionError as exc:
                return refuse("decision proof is not verified (%s)" % exc)
            if not valid:
                return refuse("decision proof is not verified (%s)"
                              % (why or "invalid proof"))
            if not accepted:
                return refuse()
            if invalid:
                return refuse()
            if not approved:
                return refuse()
            if not any(item in accepted for item in approved):
                return refuse()
            return accepted_verdict()
        if view.get("state") != "answered":
            # #11044 : une décision seulement en attente de signature est un
            # refus, nommé avec son état et son numéro.
            return _SignedDecisionRefusal(
                "signed owner agreement attached to carrier lot required: "
                "decision #%d is not answered (state %s)"
                % (int(identifier), view.get("state") or "unknown"))
        if view.get("project") != project:
            return _SignedDecisionRefusal(
                "signed owner agreement attached to carrier lot required: "
                "decision #%d belongs to project %r, not %r"
                % (int(identifier), view.get("project"), project))
        if answer.get("option") != option:
            return _SignedDecisionRefusal(
                "signed owner agreement attached to carrier lot required: "
                "decision #%d answer selects option %r, not %r"
                % (int(identifier), answer.get("option"), option))
        if option not in {entry.get("key") for entry in (view.get("options") or [])
                          if isinstance(entry, dict)}:
            return _SignedDecisionRefusal(
                "signed owner agreement attached to carrier lot required: "
                "decision #%d option %r is not one of the decision options"
                % (int(identifier), option))
        try:
            decisions.require_current(db, view, public_only=public_only)
            valid = decisions.verify_proof(db, view, public_only=public_only)[0]
        except decisions.DecisionError:
            return False
        if not valid:
            return False
        if checksum is not None or frozen_checksum is not None:
            accepted = list(dict.fromkeys(
                value for value in (checksum, frozen_checksum)
                if isinstance(value, str) and value))
            if not accepted:
                return False
            created = view.get("created_ts")
            try:
                created_ts = float(created or 0.0)
            except (TypeError, ValueError):
                created_ts = 0.0
            legacy = created_ts < LEGACY_TEXT_BINDING_CUTOFF_TS
            if not legacy:
                signed, invalid = _approved_decision_checksums(view)
                if invalid:
                    return _SignedDecisionRefusal(
                        "signed owner agreement attached to carrier lot required: "
                        "decision #%d carries an invalid approved sha256 field, not "
                        "file sha256 %s"
                        % (int(identifier), ", ".join(accepted)))
                if not signed:
                    return _SignedDecisionRefusal(
                        "signed owner agreement attached to carrier lot required: "
                        "decision #%d signs no full sha256 checksum in an explicit "
                        "approved field (free text is not proof), not file sha256 %s"
                        % (int(identifier), ", ".join(accepted)))
                if not any(item in accepted for item in signed):
                    return _SignedDecisionRefusal(
                        "signed owner agreement attached to carrier lot required: "
                        + _signed_sums_mismatch(identifier, signed, accepted))
                return accepted_verdict()
            sums = _legacy_decision_checksums(view)
            if not sums:
                return _SignedDecisionAcceptance(
                    "décision héritée sans somme, liaison non vérifiée (decision #%d)"
                    % int(identifier))
            if not any(item in accepted for item in sums):
                return _SignedDecisionRefusal(
                    "signed owner agreement attached to carrier lot required: "
                    + _signed_sums_mismatch(identifier, sums, accepted, legacy=True))
            if len(sums) > 1:
                return _SignedDecisionAcceptance(
                    "%s, portée signée à %d sommes (decision #%d)"
                    % (LEGACY_TEXT_BINDING_WARNING, len(sums), int(identifier)))
            return _SignedDecisionAcceptance(
                "%s (decision #%d)"
                % (LEGACY_TEXT_BINDING_WARNING, int(identifier)))
        return accepted_verdict()
    return verify


def _migration_version(path, directory=None):
    """Version of a top-level frozen migration file, or None for any other path."""
    if not isinstance(path, str):
        return None
    candidate = PurePosixPath(path)
    expected = (PurePosixPath(directory) if directory is not None
                else PurePosixPath(migrations.REPO_PATH))
    if candidate.parent != expected:
        return None
    match = re.fullmatch(r"(\d+)_[A-Za-z0-9._-]+\.sql", candidate.name)
    return int(match.group(1)) if match else None


def _history_prover(tree, path):
    """Frozen-tree proofs for one pending migration path.

    The migration directory and number width come from `path` itself, never a
    project name or hard-coded layout (#10921). Returns two callbacks:

    * ``proves_new(kind, name, signature="")``: the public routine name
      (unqualified or ``public.*``, simple identifiers) is absent from every
      migration of the same directory with a *lower* version. Other schemas,
      quoted or non-simple names are never proven. Mentions in later files,
      rollback files and the migration itself do not count.
    * ``proves_revoke(name, signature, roles)``: earlier migrations of that
      directory created this exact public routine and revoked all privileges
      from every role in `roles`, with no later grant: neither a targeted
      grant nor a broad ``GRANT ... ON ALL FUNCTIONS IN SCHEMA public`` or a
      quoted/dropped/renamed definition grants a proof. The initial privilege
      state is thus proven, and the current REVOKE removes nothing. A DO
      block or CALL stays opaque (#10926): before the routine exists in the
      replay it matters only if it names it (it may then have created it, and
      only a later bare CREATE restores a proven state); afterwards, unless
      it is a proven side-effect-free block, it cancels the proof.
    """
    if not isinstance(path, str) or not path:
        return None, None
    directory = str(PurePosixPath(path).parent)
    version = _migration_version(path, directory)
    if version is None:
        return None, None
    parsed_earlier = {}
    raw_earlier = {}
    revoke_cache = {}
    name_cache = {}
    acl_cache = {}
    broad_cache = []

    def broad_paths():
        if not broad_cache:
            grep_regex = getattr(tree, "grep_regex", None)
            if grep_regex is not None:
                paths = grep_regex(_BROAD_ROUTINE_ACL_GREP, directory)
            else:
                # Any tree reader exposing the original grep contract still
                # yields broad privilege files (plural keywords).
                found = set()
                for word in ("functions", "routines", "procedures", "schema",
                             "do", "call"):
                    found.update(tree.grep(word, directory))
                paths = sorted(found)
            broad_cache.append(list(paths))
        return broad_cache[0]

    def earlier_than_version(candidates):
        found = set()
        for candidate in candidates:
            earlier = _migration_version(candidate, directory)
            if earlier is not None and earlier < version:
                found.add((earlier, candidate))
        return sorted(found)

    def name_paths(base):
        if base not in name_cache:
            name_cache[base] = earlier_than_version(tree.grep(base, directory))
        return name_cache[base]

    def acl_paths(base):
        if base not in acl_cache:
            # A broad GRANT/REVOKE or DROP SCHEMA may change the routine's
            # privileges without naming it: read those files too (#10921).
            candidates = {candidate for _, candidate in name_paths(base)}
            candidates.update(broad_paths())
            acl_cache[base] = earlier_than_version(candidates)
        return acl_cache[base]

    def proves_new(kind, name, signature=""):
        if kind in ("table", "project-function", "project-procedure"):
            # #11409: only called under the project policy created_here.
            return proves_new_project_object(name)
        if kind not in ("function", "procedure"):
            return False
        base = _routine_proof_name(name)
        if base is None:
            return False
        return not name_paths(base)

    def proves_new_project_object(name):
        """#11409: a simple table or routine name in `public`, or in a schema an
        earlier migration effectively created, named by no earlier migration.
        A schema is proven created only by a bare CREATE SCHEMA statement of
        its parsed SQL: ``IF NOT EXISTS`` succeeds even on a pre-existing
        schema, and comments, string literals or opaque DO blocks prove
        nothing. Platform schemas (auth, storage, ...) thus stay unproven;
        any doubt is refused."""
        if not isinstance(name, str) or not re.fullmatch(
                r"[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)?", name):
            return False
        schema, _, base = name.rpartition(".")
        if schema and schema != "public" and not schema_effectively_created(schema):
            return False
        return not name_paths(base)

    def schema_effectively_created(schema):
        pattern = re.compile(
            r"create\s+schema\s+(?!if\s+not\s+exists\b)%s(?![\w$])"
            % re.escape(schema), re.I)
        for _, candidate in name_paths(schema):
            parsed = migration_statements(candidate)
            if parsed is None:
                continue
            statements, _ = parsed
            if any(pattern.match(statement.strip()) for statement in statements):
                return True
        return False

    def raw_text(candidate):
        if candidate not in raw_earlier:
            try:
                raw_earlier[candidate] = tree.read(candidate).decode("utf-8")
            except (Refused, UnicodeError):
                raw_earlier[candidate] = None
        return raw_earlier[candidate]

    def migration_statements(candidate):
        """``(statements, do_bodies)`` of an earlier file, None if unreadable.

        A DO block stays opaque (``__staging_do_<i>__``, body in
        `do_bodies`): its conditions and dynamic SQL are judged whole by the
        replay, never flattened into proven statements (#10926).
        """
        if candidate in parsed_earlier:
            return parsed_earlier[candidate]
        result = None
        text = raw_text(candidate)
        if text is not None:
            try:
                bodies = []
                code = _code(text, opaque_do=bodies)
                parts = [part.strip() for part in code.split(";") if part.strip()]
                result = (parts, bodies)
            except (Refused, UnicodeError, ValueError):
                result = None
        parsed_earlier[candidate] = result
        return result

    def proves_revoke(name, signature, roles):
        base = _routine_proof_name(name)
        if base is None or not roles:
            return False
        key = (name, signature, roles)
        if key in revoke_cache:
            return revoke_cache[key]
        result = False
        # `unknown`: an opaque file or statement may have created the routine
        # or changed its privileges; only a later bare CREATE (which fails on
        # an existing routine, then starts from default privileges) restores
        # a proven state (#10926).
        created, revoked, unknown = False, set(), False
        paths = acl_paths(base)
        if len({number for number, _ in paths}) != len(paths):
            # Two files with the same version have no proven application order.
            revoke_cache[key] = False
            return False
        for _earlier, candidate in paths:
            parsed = migration_statements(candidate)
            text = raw_text(candidate)
            if parsed is None or text is None:
                if created or text is None or _routine_mentions(text.lower(), base):
                    break
                # Unreadable but silent about the routine before it exists in
                # the replay: by the absence contract of proves_new, it
                # cannot have created it (#10926).
                continue
            statements, do_bodies = parsed
            # A quoted identifier naming the routine is hidden by the lexer;
            # refuse the proof rather than guess which object it designates.
            if re.search(r'"[^"\n]*\b%s\b[^"\n]*"' % re.escape(base), text, re.I):
                break
            usable = True
            for statement in statements:
                opaque = re.fullmatch(r"__staging_do_(\d+)__", statement)
                if opaque is not None or re.match(r"(?:do|execute|call)\b", statement):
                    body = statement if opaque is None else do_bodies[int(opaque.group(1))]
                    if _opaque_inert(body, base):
                        continue
                    if created:
                        # Conditional or dynamic SQL may touch this ACL.
                        usable = False
                        break
                    if _routine_mentions(body.lower(), base):
                        # It may create the routine with an unknown ACL.
                        created, revoked, unknown = False, set(), True
                    # Otherwise, before the routine exists, it is silent
                    # about it: it cannot create it (absence contract).
                    continue
                create = _CREATE_ROUTINE.match(statement)
                if create is not None and create.group("kind") == "function":
                    if (_routine_proof_name(create.group("name")) == base
                            and _routine_param_types(
                                create.group("params"), named=True) == signature
                            and (create.group("replace") is None
                                 or not (created or unknown))):
                        # A bare CREATE always creates a new routine; an OR
                        # REPLACE with no routine created yet (first history
                        # definition, or after a DROP) also creates one with
                        # default privileges. Replacing an existing routine
                        # preserves its ACL.
                        created, revoked, unknown = True, set(), False
                    continue
                drop = _DROP_ROUTINE.match(statement)
                if drop is not None:
                    if _routine_proof_name(drop.group("name")) == base:
                        created, revoked = False, set()
                    continue
                if re.match(r"drop\s+schema\b", statement):
                    usable = False
                    break
                broad = _broad_routine_acl(statement)
                if broad is not None:
                    action, schema, grantees = broad
                    if schema == "public":
                        if action == "grant":
                            if "public" in grantees:
                                revoked.clear()
                            else:
                                revoked.difference_update(grantees)
                        else:
                            revoked.update(grantees)
                    continue
                if (re.match(r"(?:grant|revoke)\b", statement)
                        and re.search(r"\bon\s+all\s+"
                                      r"(?:functions|routines|procedures)\b",
                                      statement)):
                    # A broad privilege statement we could not pair safely.
                    usable = False
                    break
                target_parsed = _routine_revoke_targets(statement)
                if target_parsed is not None:
                    targets, affected = target_parsed
                    if created and any(
                            _routine_proof_name(target_name) == base
                            and target_signature == signature
                            for target_name, target_signature in targets):
                        revoked.update(affected)
                    continue
                grant_parsed = _routine_grant_targets(statement)
                if grant_parsed is not None:
                    targets, grantees = grant_parsed
                    if any(_routine_proof_name(target_name) == base
                           and target_signature == signature
                           for target_name, target_signature in targets):
                        if "public" in grantees:
                            revoked.clear()
                        else:
                            revoked.difference_update(grantees)
                    continue
                if _routine_comment(statement):
                    continue
                if _routine_mentions(statement, base):
                    # An unrecognised statement naming the routine (ALTER ...
                    # RENAME, COMMENT, DROP of another schema, ...) cancels
                    # the proof instead of being assumed inert (#10921).
                    usable = False
                    break
            if not usable:
                break
        else:
            result = bool(created and not unknown and roles <= revoked)
        revoke_cache[key] = result
        return result

    return proves_new, proves_revoke

def _deferral(path, data, policy, signed_decision):
    """Validate a staging-only postponement from the frozen candidate policy.

    ``deferrals`` maps exact migration paths to checksum, lot, decision,
    approval_option, reason and expires (inclusive UTC ISO date). The owner
    signature binds the selected option and full checksum; the frozen tree
    binds the remaining fields. Expiry is at most 180 days after signature.
    """
    entries = policy.get("deferrals", {})
    if not isinstance(entries, dict):
        raise Refused("invalid staging deferrals")
    if path not in entries:
        return None
    entry = entries[path]
    checksum = hashlib.sha256(data).hexdigest()
    if not isinstance(entry, dict) or entry.get("checksum") != checksum:
        raise Refused("%s: deferral checksum differs" % path)
    lot, identifier, option = entry.get("lot"), entry.get("decision"), entry.get("approval_option")
    if (type(lot) is not int or lot <= 0 or type(identifier) is not int
            or identifier <= 0 or not isinstance(option, str) or not option.strip()
            or not isinstance(entry.get("reason"), str) or not entry["reason"].strip()):
        raise Refused("%s: deferral needs lot, signed decision, option and reason" % path)
    try:
        expiry = datetime.date.fromisoformat(entry["expires"])
        if expiry.isoformat() != entry["expires"]:
            raise ValueError("noncanonical date")
    except (KeyError, TypeError, ValueError):
        raise Refused("%s: deferral needs an ISO expiry date" % path)
    if expiry < datetime.datetime.now(datetime.timezone.utc).date():
        raise Refused("%s: deferral expired" % path)
    verdict = _call_signed_decision(signed_decision, identifier, lot, option, checksum)
    if not verdict:
        raise Refused("%s: deferral requires a signed owner decision for this checksum" % path)
    signed_at = getattr(verdict, "signed_at", None)
    if (not isinstance(signed_at, datetime.datetime) or signed_at.tzinfo is None
            or expiry < signed_at.date()
            or expiry > signed_at.date() + datetime.timedelta(days=180)):
        raise Refused("%s: deferral expiry must be within 180 days of the signed decision" % path)
    return dict(entry)


def inventory(tree, paths, *, signed_decision, allow_deferrals=False,
              signed_deferral=None, find_candidates=None, programme_covers=None):
    policy, rows, refused = tree.policy(), [], False
    # #11421: the signature is found by the file's sum when the project asks.
    by_sum = find_candidates is not None and policy.get(SIGN_AT_FREEZE) is True
    lots, found = {}, {}
    # #11463: one programme coverage read per carrier lot.
    covers, probe = {}, {}

    def covered(lot, path, checksum, declaration=None, read_file=None,
                renumbered=None):
        # The lot's coverage is read once; its binding to the reviewed frozen
        # head (`bind`, B mty-amh-impl-11) is checked for each file.
        if lot not in covers:
            try:
                covers[lot] = programme_covers(lot)
            except Exception as exc:  # noqa: BLE001 - doubt: not covered
                covers[lot] = _ProgrammeVerdict(False, "coverage unreadable: %s" % exc)
        verdict = covers[lot]
        bind = getattr(verdict, "bind", None)
        if verdict and bind is not None:
            try:
                verdict = _call_frozen_bind(
                    bind, path, checksum, verdict, declaration=declaration,
                    read_file=read_file, lot=lot, renumberings=renumberings)
            except Exception as exc:  # noqa: BLE001 - doubt: not covered
                verdict = _ProgrammeVerdict(False, "frozen binding unreadable: %s" % exc)
        probe["verdict"] = verdict
        return verdict

    def find_decision(path, checksum, lot, declaration):
        if lot not in lots:
            lots[lot] = find_candidates(lot)
        verdict = _staging_decision(tree, path, checksum, lot, declaration, *lots[lot])
        if verdict:
            found[path] = verdict
        return verdict
    renumberings = tree.renumberings()
    renumbered = [(item.old, item.new) for item in renumberings]
    verified = {}
    path_warnings = set()

    def decision(identifier, lot, option, checksum=None, frozen_checksum=None):
        # #10925: a decision proven for the renumbered binding is not proven
        # again for the same file check.
        key = (identifier, lot, option, checksum, frozen_checksum)
        if key not in verified:
            verified[key] = _call_signed_decision(
                signed_decision, identifier, lot, option, checksum,
                frozen_checksum)
        verdict = verified[key]
        warning = getattr(verdict, "warning", None)
        if warning:
            path_warnings.add(warning)
        return verdict

    def bind(path, declaration_path, declaration, data):
        return _bind_renumbered_declaration(
            tree, path, data, declaration, declaration_path, renumberings,
            signed_decision=decision)

    for path in dict.fromkeys(paths):
        verified.clear()
        path_warnings.clear()
        probe.clear()
        try:
            data = tree.read(path)
            deferred = (_deferral(path, data, policy, signed_deferral or decision)
                        if allow_deferrals else None)
            if deferred is not None:
                rows.append(dict(path=path, checksum=hashlib.sha256(data).hexdigest(),
                                 classification="deferred", reasons=[], allowed=True,
                                 deferral=deferred))
                continue
            proves_new, proves_revoke = _history_prover(tree, path)
            classification = check(path, data, policy, read_file=tree.read,
                                   signed_decision=decision,
                                   proves_new=proves_new,
                                   proves_revoke=proves_revoke,
                                   renumbered=renumbered,
                                   bind_declaration=bind,
                                   find_decision=find_decision if by_sum else None,
                                   programme_covers=(covered if by_sum and programme_covers
                                                     is not None else None))
            row = dict(path=path, checksum=hashlib.sha256(data).hexdigest(),
                       classification=classification.kind,
                       reasons=list(classification.reasons), allowed=True)
            if classification.declaration_path:
                row["renumbered_from"] = classification.declaration_path
            if path_warnings:
                row["warnings"] = sorted(path_warnings)
            if path in found:
                row["decision"] = found[path]
            elif probe.get("verdict"):
                # `check` returns on a covering programme before any search.
                verdict = probe["verdict"]
                row["programme"] = {"decision": getattr(verdict, "decision", None),
                                    "reason": getattr(verdict, "reason", "")}
            rows.append(row)
        except Refused as exc:
            refused = True
            rows.append(dict(path=path, allowed=False, reason=str(exc)))
    report = {"schema": "ameesh-staging-migration-check/1", "sha": tree.sha,
              "allowed": not refused, "files": rows}
    warnings = sorted({warning for row in rows
                       for warning in (row.get("warnings") or ())})
    if warnings:
        report["warnings"] = warnings
    return report


def check_inventory(repo, sha, project, paths, *, cfg=None, connection=None, allow_deferrals=False,
                    programme_reviews=True):
    """Classify one explicit frozen inventory, opening the proof reader lazily.

    `cfg` is the ordinary ameesh configuration used for signed decisions; it is
    optional so a caller that already has one (the staging applicator, #7368)
    does not reload the environment. `connection` (#11044) lets a caller that
    already holds the proof database connection (the release cutoff pre-tag
    guard) share the exact same guard without opening another connection; it
    is never closed here. No staging credential is read.

    #11463: under `sign_at_freeze`, an additive migration of a carrier lot
    covered by a signed programme/1 of `project` needs no decision of its own
    (`programme.gate_verdict`); `programme_reviews` (default) also requires
    the lot's review gate to be green; only the request at freeze, before any
    review, reads the coverage without it.
    """
    owned = connection is None
    public_only = None

    def reader():
        nonlocal connection, owned, public_only
        # The usual ameesh proof reader is opened only for destructive SQL.
        # No staging credential, SQL execution, or credential CLI option.
        from . import config, db
        if connection is None:
            connection = db.connect(
                cfg or config.load(register_credentials=False), writer=False)
            owned = True
        if public_only is None:
            # Before 0583 the public view does not exist; after installation
            # consumed proofs support both full and limited bureau connections.
            public_only = bool(connection.query(
                "SELECT to_regclass('ameesh_decision_proofs') IS NOT NULL AS present"
            )[0]["present"])
        return connection

    def find_candidates(lot):
        return decision_finder(reader(), project, public_only=public_only)(lot)

    def verify(identifier, lot, option, checksum=None, frozen_checksum=None,
               *, include_date=False):
        reader()
        return decision_verifier(connection, project, public_only=public_only,
                                 include_date=include_date)(
            identifier, lot, option, checksum=checksum,
            frozen_checksum=frozen_checksum)

    def signed_decision(identifier, lot, option, checksum=None, frozen_checksum=None):
        return verify(identifier, lot, option, checksum, frozen_checksum)

    def signed_deferral(identifier, lot, option, checksum=None):
        return verify(identifier, lot, option, checksum, include_date=True)

    def programme_covers(lot):
        import time
        from . import config, programme
        nonlocal cfg
        if cfg is None:
            cfg = config.load(register_credentials=False)
        out = programme.gate_verdict(cfg, reader(), project, lot, now=time.time(),
                                     require_reviews=programme_reviews)
        if out.get("covered") is not True:
            return _ProgrammeVerdict(False, out.get("reason") or "")
        bind = None
        if programme_reviews:
            # The reviews are those of the lot's frozen head: the gated file
            # and its declaration must be the ones reviewed there.
            from . import migration_signature
            frozen = str(out.get("frozen") or "")
            local = (migration_signature.lot_repository(cfg, project, frozen)
                     if frozen else None)
            if local is None:
                return _ProgrammeVerdict(False, "frozen head %s of #%s not readable here"
                                         % (frozen[:12] or "?", lot))
            bind = _frozen_binding(local, frozen, lot)
        return _ProgrammeVerdict(True, out.get("reason") or "", out.get("decision"), bind)

    try:
        return inventory(GitTree(repo, sha), paths, signed_decision=signed_decision,
                         allow_deferrals=allow_deferrals, signed_deferral=signed_deferral,
                         find_candidates=find_candidates, programme_covers=programme_covers)
    finally:
        if owned and connection is not None:
            connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only check of the applicator's explicit pending SQL inventory")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True, help="full frozen commit SHA")
    parser.add_argument("--project", required=True, help="ameesh project owning carrier lots")
    parser.add_argument("--file", action="append", default=[], help="pending repository-relative SQL file (repeatable)")
    parser.add_argument("--files-from", help="UTF-8 file with one pending path per line")
    args = parser.parse_args(argv)
    try:
        paths = list(args.file)
        if args.files_from:
            from pathlib import Path
            paths.extend(line for line in Path(args.files_from).read_text(encoding="utf-8").splitlines() if line)
        if not paths and args.files_from is None:
            raise Refused("explicit pending inventory required (--file or --files-from)")
        report = check_inventory(args.repo, args.sha, args.project, paths)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["allowed"] else 1
    except (Refused, OSError, UnicodeError, ValueError, migrations.DbError) as exc:
        print(json.dumps({"allowed": False, "reason": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())

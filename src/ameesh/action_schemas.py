# SPDX-License-Identifier: AGPL-3.0-only
"""#9650 (manaty/ameesh#6881): typed operations of the module action connectors.

A module may declare, next to ``ACTION_CONNECTORS``, one ``ACTION_SCHEMAS``
entry per connector and operation::

    ACTION_SCHEMAS = {
        "example-mail": {
            "send": {
                "args": {"type": "object",
                         "properties": {"to": {"type": "string"},
                                        "subject": {"type": "string"}},
                         "required": ["to", "subject"],
                         "additionalProperties": False},
                "target": "mailbox:{to}",
                "class": "irreversible",
                "description": "Send one email from the team mailbox.",
            },
        },
    }

* ``args``: a JSON Schema (object) for the operation's args. Only the subset
  below is accepted; an unknown keyword refuses the module at discovery, so a
  validation is never silently weaker than what the module wrote.
* ``target``: the target pattern; ``{name}`` is replaced by the top-level
  argument ``name``, which the schema must require (string or integer).
* ``class``: the class the module recommends. The canon's ``action_classes``
  stays authoritative; ``describe`` shows both.
* ``description``: one short line for the agent.

Nothing here admits an operation: only the canon's ``action_classes`` does.
``admitted(db, project)`` lists the operations with a canon class in the
project, typed when the serving module declares a schema, untyped otherwise.
"""
from __future__ import annotations

import math
import re
import string

#: module attribute naming the declaration (sibling of ``ACTION_CONNECTORS``)
ATTRIBUTE = "ACTION_SCHEMAS"
ENTRY_KEYS = frozenset(("args", "target", "class", "description"))
DESCRIPTION_MAX = 500
TOOL_NAME_MAX = 64

_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
#: validated keywords; everything else is refused but these annotations
_VALIDATED = frozenset((
    "type", "properties", "required", "additionalProperties", "items", "enum",
    "const", "minLength", "maxLength", "pattern", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "minItems", "maxItems",
    "minProperties", "maxProperties", "uniqueItems"))
#: annotations: carried to the agent, never enforced (``format`` included)
_ANNOTATIONS = frozenset(("title", "description", "default", "examples",
                          "$schema", "$comment", "format"))

#: the free-form input of an operation without a schema
UNTYPED_INPUT = {
    "type": "object",
    "properties": {
        "target": {"type": "string", "minLength": 1, "maxLength": 1024,
                   "description": "targeted account or object"},
        "args": {"type": "object", "description": "operation args (untyped)"},
    },
    "required": ["target", "args"],
    "additionalProperties": False,
}


class SchemaError(ValueError):
    """An ``ACTION_SCHEMAS`` declaration the core refuses (at discovery)."""


class InvalidArgs(ValueError):
    """Args refused by an operation's schema; nothing has been recorded."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


# --------------------------------------------------------------------------
# declaration
# --------------------------------------------------------------------------

def _placeholders(pattern):
    try:
        parsed = list(string.Formatter().parse(pattern))
    except ValueError as exc:
        raise SchemaError("target pattern %r: %s" % (pattern, exc)) from None
    names = []
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", field) or spec or conversion:
            raise SchemaError("target pattern %r: placeholder {%s} must name one "
                              "top-level argument" % (pattern, field))
        names.append(field)
    return names


def _check_schema(schema, where):
    if not isinstance(schema, dict):
        raise SchemaError("%s: a schema object is expected" % where)
    for key, value in schema.items():
        if key in _ANNOTATIONS:
            continue
        if key not in _VALIDATED:
            raise SchemaError("%s: unsupported JSON Schema keyword %r" % (where, key))
        if key == "type":
            kinds = value if isinstance(value, list) else [value]
            if not kinds or any(kind not in _TYPES for kind in kinds):
                raise SchemaError("%s: invalid type %r" % (where, value))
        elif key == "properties":
            if not isinstance(value, dict):
                raise SchemaError("%s: properties must be an object" % where)
            for name, sub in value.items():
                _check_schema(sub, "%s.%s" % (where, name))
        elif key == "required":
            if (not isinstance(value, list) or any(not isinstance(name, str) for name in value)
                    or len(set(value)) != len(value)):
                raise SchemaError("%s: required must list unique names" % where)
        elif key in ("additionalProperties", "items"):
            if not isinstance(value, bool):
                _check_schema(value, "%s.%s" % (where, key))
        elif key == "enum":
            if not isinstance(value, list) or not value:
                raise SchemaError("%s: enum must be a non-empty list" % where)
        elif key == "pattern":
            try:
                re.compile(value)
            except (re.error, TypeError, ValueError, OverflowError):
                raise SchemaError("%s: invalid pattern %r" % (where, value)) from None
        elif key == "uniqueItems":
            if not isinstance(value, bool):
                raise SchemaError("%s: uniqueItems must be a boolean" % where)
        elif key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SchemaError("%s: %s must be a number" % (where, key))
        elif key != "const":
            if type(value) is not int or value < 0:
                raise SchemaError("%s: %s must be an integer >= 0" % (where, key))


def _plain_string(value, where):
    """Refuse a string UTF-8 cannot write: an isolated surrogate would kill
    `describe --json` and the MCP `tools/list` while they write their output,
    instead of refusing the module that declared it."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SchemaError("%s: string is not valid UTF-8 (position %d)"
                          % (where, exc.start)) from None


def _plain_json(value, where):
    """Refuse what JSON cannot carry as is: the entry is printed by
    `describe --json` and sent as an MCP input schema."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise SchemaError("%s: key %r is not a string" % (where, key))
            _plain_string(key, "%s: key" % where)
            _plain_json(item, "%s.%s" % (where, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _plain_json(item, "%s[%d]" % (where, index))
    elif isinstance(value, str):
        _plain_string(value, where)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaError("%s: %r is not a JSON number" % (where, value))
    elif value is not None and not isinstance(value, (str, int, bool)):
        raise SchemaError("%s: %s is not a JSON value" % (where, type(value).__name__))


def check_entry(entry, where):
    """Refuse a malformed operation entry; return it unchanged.

    Total: any malformed value is a `SchemaError` (a refused module), never
    another exception that would stop the discovery of every module."""
    try:
        _plain_json(entry, where)
        return _check_entry(entry, where)
    except SchemaError:
        raise
    except RecursionError:
        raise SchemaError("%s: schema nested too deeply" % where) from None
    except Exception as exc:  # noqa: BLE001 - OverflowError, TypeError…: a refusal
        raise SchemaError("%s: malformed declaration (%s: %s)"
                          % (where, type(exc).__name__, exc)) from None


def _check_entry(entry, where):
    from .connectors import ACTION_CLASSES
    if not isinstance(entry, dict):
        raise SchemaError("%s: an object {args, target, class, description} is expected"
                          % where)
    unknown = set(entry) - ENTRY_KEYS
    missing = ENTRY_KEYS - set(entry)
    if unknown or missing:
        raise SchemaError("%s: keys %s expected (unknown %s, missing %s)" % (
            where, ", ".join(sorted(ENTRY_KEYS)), sorted(unknown) or "none",
            sorted(missing) or "none"))
    schema = entry["args"]
    _check_schema(schema, "%s.args" % where)
    if schema.get("type") != "object":
        raise SchemaError("%s.args: the top-level schema must be of type object" % where)
    if entry["class"] not in ACTION_CLASSES:
        raise SchemaError("%s: class %r (%s)" % (where, entry["class"],
                                                 ", ".join(ACTION_CLASSES)))
    description = entry["description"]
    if (not isinstance(description, str) or not description.strip()
            or len(description) > DESCRIPTION_MAX):
        raise SchemaError("%s: description of 1 to %d characters expected"
                          % (where, DESCRIPTION_MAX))
    pattern = entry["target"]
    if not isinstance(pattern, str) or not 1 <= len(pattern) <= 1024:
        raise SchemaError("%s: target pattern of 1 to 1024 characters expected" % where)
    required = set(schema.get("required") or ())
    properties = schema.get("properties") or {}
    for name in _placeholders(pattern):
        kinds = (properties.get(name) or {}).get("type")
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if name not in required or not kinds or not set(kinds) <= {"string", "integer"}:
            raise SchemaError("%s: target placeholder {%s} must be a required string "
                              "or integer argument" % (where, name))
    return entry


def declared(provider, module):
    """``{connector: {operation: entry}}`` of a module, validated.

    A schema names a connector of the same module and an operation in the
    gate's identifier syntax; anything else refuses the module."""
    from .actions import _IDENT_RE
    schemas = getattr(module, ATTRIBUTE, None)
    if schemas is None:
        return {}
    if not isinstance(schemas, dict):
        raise SchemaError("module %r: %s must be a mapping" % (provider, ATTRIBUTE))
    connectors = getattr(module, "ACTION_CONNECTORS", {}) or {}
    for connector, operations in schemas.items():
        if connector not in connectors or not isinstance(operations, dict):
            raise SchemaError("module %r: %s names %r, not one of its action connectors"
                              % (provider, ATTRIBUTE, connector))
        for operation, entry in operations.items():
            if not isinstance(operation, str) or not _IDENT_RE.fullmatch(operation):
                raise SchemaError("module %r: invalid operation %r for %s"
                                  % (provider, operation, connector))
            check_entry(entry, "module %r: %s/%s" % (provider, connector, operation))
    return schemas


# --------------------------------------------------------------------------
# validation and target
# --------------------------------------------------------------------------

def _is_type(value, kind):
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if kind == "integer":
        return isinstance(value, int) or (math.isfinite(value) and value == int(value))
    return math.isfinite(value) if isinstance(value, float) else True


def _same(left, right):
    """JSON equality: a boolean never equals a number."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def errors(schema, value, path="args"):
    """The violations of ``value`` against a checked schema (empty = valid)."""
    found = []
    kinds = schema.get("type")
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(_is_type(value, kind) for kind in kinds):
            return ["%s: %s expected" % (path, " or ".join(kinds))]
    if "const" in schema and not _same(value, schema["const"]):
        found.append("%s: must equal %r" % (path, schema["const"]))
    if "enum" in schema and not any(_same(value, item) for item in schema["enum"]):
        found.append("%s: must be one of %r" % (path, schema["enum"]))
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            found.append("%s: at least %d characters" % (path, schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            found.append("%s: at most %d characters" % (path, schema["maxLength"]))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            found.append("%s: does not match %s" % (path, schema["pattern"]))
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        for key, test, word in (("minimum", lambda a, b: a < b, ">="),
                                ("maximum", lambda a, b: a > b, "<="),
                                ("exclusiveMinimum", lambda a, b: a <= b, ">"),
                                ("exclusiveMaximum", lambda a, b: a >= b, "<")):
            if key in schema and test(value, schema[key]):
                found.append("%s: must be %s %s" % (path, word, schema[key]))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            found.append("%s: at least %d items" % (path, schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            found.append("%s: at most %d items" % (path, schema["maxItems"]))
        if schema.get("uniqueItems") and any(
                _same(value[i], value[j]) for i in range(len(value))
                for j in range(i + 1, len(value))):
            found.append("%s: items must be unique" % path)
        items = schema.get("items")
        if items is False and value:
            found.append("%s: no item allowed" % path)
        elif isinstance(items, dict):
            for index, item in enumerate(value):
                found.extend(errors(items, item, "%s[%d]" % (path, index)))
    if isinstance(value, dict):
        for name in schema.get("required") or ():
            if name not in value:
                found.append("%s.%s: required" % (path, name))
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            found.append("%s: at least %d properties" % (path, schema["minProperties"]))
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            found.append("%s: at most %d properties" % (path, schema["maxProperties"]))
        properties = schema.get("properties") or {}
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            where = "%s.%s" % (path, name)
            if name in properties:
                found.extend(errors(properties[name], item, where))
            elif extra is False:
                found.append("%s: not allowed" % where)
            elif isinstance(extra, dict):
                found.extend(errors(extra, item, where))
    return found


def derive_target(pattern, args):
    """The action target, from the pattern and validated args."""
    values = {}
    for name in _placeholders(pattern):
        value = args.get(name)
        if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
            raise InvalidArgs(["args.%s: the target needs a non-empty string or integer"
                               % name])
        values[name] = str(value)
    target = pattern.format(**values)
    if not 1 <= len(target) <= 1024:
        raise InvalidArgs(["target %r: 1 to 1024 characters expected" % target[:80]])
    return target


def validate(entry, args):
    """``(args, target)`` for a typed call, or ``InvalidArgs``."""
    problems = errors(entry["args"], args)
    if problems:
        raise InvalidArgs(problems)
    return args, derive_target(entry["target"], args)


def validate_untyped(arguments):
    """``(args, target)`` for a call to an operation without a schema."""
    problems = errors(UNTYPED_INPUT, arguments, "input")
    if problems:
        raise InvalidArgs(problems)
    return arguments["args"], arguments["target"]


#: a `costly` call carries its spend: amount in minor units (>= 1, so a grant
#: is always consumed) and currency; the gate checks both against the grant
SPEND_PROPERTIES = {
    "amount": {"type": "integer", "minimum": 1, "maximum": 2 ** 53 - 1,
               "description": "amount in minor units (cents)"},
    "currency": {"type": "string", "pattern": "^[A-Z]{3}$",
                 "description": "ISO 4217 code"},
}


def tool_input(row):
    """The MCP input schema of an admitted operation.

    Typed: the module's args schema; untyped: ``{target, args}``. A `costly`
    operation adds the required ``amount`` and ``currency``; typed, its args
    move under ``args`` so the module's schema stays exactly as declared."""
    schema = row["schema"]
    if row["class"] != "costly":
        return UNTYPED_INPUT if schema is None else schema["args"]
    if schema is None:
        properties = dict(UNTYPED_INPUT["properties"], **SPEND_PROPERTIES)
        required = [*UNTYPED_INPUT["required"], "amount", "currency"]
    else:
        properties = dict(args=schema["args"], **SPEND_PROPERTIES)
        required = ["args", "amount", "currency"]
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def parse_input(row, arguments):
    """``(args, target, amount, currency)`` of a tool call, or ``InvalidArgs``.

    Nothing is recorded before this returns: the gate then receives the
    amount and currency exactly as `action propose --amount --currency`."""
    if not isinstance(arguments, dict):
        raise InvalidArgs(["input: object expected"])
    if row["class"] != "costly":
        if row["schema"] is None:
            return (*validate_untyped(arguments), None, None)
        return (*validate(row["schema"], arguments), None, None)
    problems = errors(tool_input(row), arguments, "input")
    if problems:
        raise InvalidArgs(problems)
    if row["schema"] is None:
        args, target = arguments["args"], arguments["target"]
    else:
        args = arguments["args"]
        target = derive_target(row["schema"]["target"], args)
    return args, target, arguments["amount"], arguments["currency"]


# --------------------------------------------------------------------------
# admitted operations of a project
# --------------------------------------------------------------------------

_PLAIN = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def tool_name(connector, operation):
    """The MCP tool name of an operation: unique, stable, at most 64 characters.

    A pure function of the pair, never of the other admitted operations:
    `example-mail` + `send` → `example_mail__send`. Readable only when the
    mapping is reversible (both parts are dash-separated alphanumerics, so
    `__` splits them and `_` gives `-` back) and fits; otherwise
    `<prefix>___<16 hex of sha256>`. A readable name never contains `___`,
    so the two forms cannot meet.
    """
    if _PLAIN.fullmatch(connector) and _PLAIN.fullmatch(operation):
        name = "%s__%s" % (connector.replace("-", "_"), operation.replace("-", "_"))
        if len(name) <= TOOL_NAME_MAX:
            return name
    import hashlib
    digest = hashlib.sha256(("%s\0%s" % (connector, operation)).encode("utf-8")).hexdigest()
    prefix = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]", "_", "%s_%s" % (connector, operation)))
    prefix = prefix.strip("_")[:TOOL_NAME_MAX - 19] or "op"
    return "%s___%s" % (prefix.rstrip("_"), digest[:16])


def admitted(db, project):
    """The operations with a canon class in ``project``, sorted.

    One row per operation: connector, operation, provider, canon ``class``,
    module ``schema`` entry (None when untyped) and MCP ``tool`` name. Only
    an installed connector still served by the module whose policy classes
    it is listed: the gate would refuse the others."""
    from . import module_actions
    from .modules import registry
    providers = registry._discover()[0]
    served = registry._action_declarations(providers)
    rows = db.query("SELECT module, rules FROM project_modules WHERE project = %s "
                    "ORDER BY module", (project,))
    found = []
    for row in rows:
        provider = row["module"]
        for rule in row.get("rules") or ():
            if not isinstance(rule, dict) or rule.get("kind") != module_actions.RULE:
                continue
            for connector, operations in sorted((rule.get("connectors") or {}).items()):
                entry = served.get(connector)
                if entry is None or entry[0] != provider:
                    continue
                schemas = declared(provider, providers.get(provider))
                for operation, action_class in sorted(operations.items()):
                    schema = schemas.get(connector, {}).get(operation)
                    found.append({
                        "connector": connector, "operation": operation,
                        "provider": provider, "class": action_class,
                        "schema": schema, "tool": tool_name(connector, operation)})
    return found


def describe_row(row):
    """The public description of one admitted operation (``describe --json``)."""
    schema = row["schema"]
    result = {"connector": row["connector"], "operation": row["operation"],
              "module": row["provider"], "class": row["class"], "tool": row["tool"],
              "typed": schema is not None, "input_schema": tool_input(row)}
    if row["class"] == "costly":
        result["spend"] = "amount (minor units) and currency required"
    if schema is None:
        result["description"] = "untyped: free-form args and explicit target"
    else:
        result.update(args_schema=schema["args"], target=schema["target"],
                      module_class=schema["class"], description=schema["description"])
    return result

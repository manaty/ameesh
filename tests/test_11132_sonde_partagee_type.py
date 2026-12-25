# SPDX-License-Identifier: AGPL-3.0-only
"""#11132 : la sonde partagée `staging.components.probe` est un type d'événement
admis par `ameesh_events_type_check`, et non avalé par `publish_probe`."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import unittest

from ameesh import component_report as cr
from ameesh import events, storage

from .support import PgTestCase

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "ameesh"


def _record_event_constants():
    """``(fichier, nom, valeur)`` des constantes ``*_EVENT`` passées à un
    ``.record()``.

    Les constantes nommées ``EVENT`` des modules qui écrivent leurs événements
    comptent aussi : c'est le type passé à ``events.record``. Les chaînes
    ``*_EVENT`` qui ne sont pas des types d'événement (notes, documents) ne
    sont retenues que si elles sont passées à ``.record()``.
    """
    modules, local, by_name = {}, {}, {}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules[path] = tree
        constants = {}
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)):
                name = node.targets[0].id
                if name == "EVENT" or name.endswith("_EVENT"):
                    constants[name] = node.value.value
                    by_name.setdefault(name, set()).add(node.value.value)
        local[path] = constants

    def resolve(path, arg):
        if isinstance(arg, ast.Name):
            value = local[path].get(arg.id)
            return {(arg.id, value)} if value is not None else set()
        if isinstance(arg, ast.Attribute):
            return {(arg.attr, value)
                    for value in by_name.get(arg.attr, ())}
        if isinstance(arg, ast.IfExp):
            return resolve(path, arg.body) | resolve(path, arg.orelse)
        return set()

    found = set()
    for path, tree in modules.items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "record"):
                continue
            arguments = list(node.args) + [k.value for k in node.keywords]
            for argument in arguments:
                for name, value in resolve(path, argument):
                    found.add((str(path.relative_to(ROOT)), name, value))
    return sorted(found)


class EventTypeContrainteTest(PgTestCase):
    def constraint_pattern(self):
        rows = self.db.query(
            "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint"
            " WHERE conrelid = 'ameesh_events'::regclass"
            " AND conname = 'ameesh_events_type_check'")
        self.assertEqual(1, len(rows))
        definition = rows[0]["definition"]
        match = re.search(r"type ~ '([^']+)'::text", definition)
        self.assertIsNotNone(match, definition)
        return re.compile(match.group(1))

    def test_every_recorded_event_constant_matches_the_constraint(self):
        regex = self.constraint_pattern()
        constants = _record_event_constants()
        values = {value for _, _, value in constants}
        self.assertIn(cr.PROBE_EVENT, values)
        for value in sorted(values | set(events.TYPES)):
            self.assertIsNotNone(regex.fullmatch(value),
                                 "%s n'est pas admis par la contrainte" % value)

    def test_code_and_constraint_accept_the_same_type_shape(self):
        self.assertEqual(self.constraint_pattern().pattern,
                         events._TYPE_RE.pattern)

    def test_probe_event_is_written_through_both_recorders(self):
        first = storage.of(self.db).events.record(
            cr.PROBE_EVENT, "staging-components:test-host", None,
            {"host": "test-host", "readings": {}})
        self.assertGreater(first, 0)
        second = events.record(
            self.db, cr.PROBE_EVENT, "staging-components:test-host-2",
            host="test-host-2")
        self.assertGreater(second, first)


if __name__ == "__main__":
    unittest.main()

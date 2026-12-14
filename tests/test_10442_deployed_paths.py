# SPDX-License-Identifier: AGPL-3.0-only
"""#10442: chemins d'un diff → composants déployés (V5a).

Les témoins portent sur les règles conservatrices (renommage entre deux
composants, suppression, chemin inconnu non concluant), sur un lot qui ne
touche que le staging, sur la carte du dépôt (``deploy/vm-adapter/remote/`` : chaque
helper a son script, ``checks/**`` n'est porté par aucun composant),
sur le refus d'une carte invalide et sur l'absence
de nom d'hôte ou de client dans le moteur (§7). Aucun hold, aucun cycle de
vie : c'est la part de #10439.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from ameesh import deployed_components as dc
from ameesh import deployed_paths as dp
from ameesh.deployed_paths import Change
from tests.test_7660_coeur_sans_noms_manaty import FAMILIES

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "deploy" / "components.json"
MAP_PATH = REPO / "deploy" / "deployed-paths.json"
MODULE_PATH = REPO / "src" / "ameesh" / "deployed_paths.py"


def component(name, placement="staging", executor="staging"):
    return {"name": name, "host_classes": ["agents"], "placement": placement,
            "executor": executor, "proof": "venv-path",
            "probe": ["/bin/true"], "requires": []}


REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [component("runtime"),
                   component("helper", "root", "bureau"),
                   component("poste", "poste", "poste")]}))


def path_map(*rules, registry=REGISTRY):
    return dp.compile_path_map(json.dumps(
        {"schema": dp.SCHEMA, "rules": list(rules)}), registry)


def rule(name, paths, components):
    return {"id": name, "paths": paths, "components": components}


MAP = path_map(rule("code", ["src/*"], ["runtime", "poste"]),
               rule("root", ["root/*"], ["helper"]),
               rule("docs", ["docs/*"], []))


def touched(*changes, mapping=MAP, registry=REGISTRY):
    return dp.components_touched(registry, mapping, changes)


class ConservativeRulesTest(unittest.TestCase):
    def test_rename_between_two_components_touches_both(self):
        impact = touched(Change("R100", "root/a.py", "src/a.py"))
        self.assertTrue(impact.conclusive)
        self.assertEqual(("helper", "poste", "runtime"), impact.components())
        by_name = {touch.component: touch for touch in impact.touches}
        self.assertEqual(("src/a.py",), by_name["runtime"].paths)
        self.assertEqual(("root/a.py",), by_name["helper"].paths)
        self.assertEqual("root", by_name["helper"].placement)
        self.assertEqual("bureau", by_name["helper"].executor)

    def test_bare_rename_status_is_accepted(self):
        impact = touched(Change("R", "root/a.py", "src/a.py"))
        self.assertEqual(("helper", "poste", "runtime"), impact.components())

    def test_copy_counts_both_paths(self):
        impact = touched(Change("C", "docs/a.md", "root/a.py"))
        self.assertEqual(("helper",), impact.components())

    def test_deletion_touches_its_component(self):
        impact = touched(Change("D", "root/helper.py"))
        self.assertTrue(impact.conclusive)
        self.assertEqual(("helper",), impact.components())
        self.assertEqual(("helper",),
                         tuple(t.component for t in impact.off_staging()))

    def test_unknown_path_is_inconclusive_never_outside(self):
        impact = touched(Change("A", "scripts/new.sh"),
                         Change("M", "docs/x.md"))
        self.assertFalse(impact.conclusive)
        self.assertEqual(("scripts/new.sh",), impact.unknown_paths)
        self.assertEqual((), impact.components())
        self.assertFalse(impact.to_dict()["conclusive"])

    def test_unknown_old_path_of_rename_is_kept(self):
        impact = touched(Change("R", "src/a.py", "elsewhere/a.py"))
        self.assertFalse(impact.conclusive)
        self.assertEqual(("elsewhere/a.py",), impact.unknown_paths)
        self.assertEqual(("poste", "runtime"), impact.components())

    def test_staging_only_lot_has_no_off_staging_component(self):
        mapping = path_map(rule("code", ["src/*"], ["runtime"]),
                           rule("docs", ["docs/*"], []))
        impact = touched(Change("M", "src/a.py"), Change("A", "docs/b.md"),
                         mapping=mapping)
        self.assertTrue(impact.conclusive)
        self.assertEqual(("runtime",), impact.components())
        self.assertEqual((), impact.off_staging())

    def test_declared_outside_and_empty_diff_are_conclusive(self):
        self.assertTrue(touched(Change("M", "docs/a.md")).conclusive)
        self.assertEqual((), touched(Change("M", "docs/a.md")).components())
        self.assertTrue(touched().conclusive)

    def test_overlapping_rules_add_up(self):
        mapping = path_map(rule("code", ["src/*"], ["runtime"]),
                           rule("helper", ["src/helper/*"], ["helper"]))
        impact = touched(Change("M", "src/helper/x.py"), mapping=mapping)
        self.assertEqual(("helper", "runtime"), impact.components())

    def test_malformed_change_is_inconclusive(self):
        for change in (Change("X", "src/a.py"), Change("M", "/abs"),
                       Change("M", "../src/a.py"), Change("R", "src/a.py"),
                       "src/a.py"):
            with self.subTest(change=change):
                impact = touched(change)
                self.assertFalse(impact.conclusive)
                self.assertEqual(1, impact.invalid_changes)

    def test_map_from_another_registry_is_refused(self):
        other = dc.compile_registry(json.dumps({
            "schema": dc.SCHEMA, "components": [component("runtime")]}))
        with self.assertRaises(dp.RegistryError):
            dp.components_touched(other, MAP, [])
        with self.assertRaises(dp.RegistryError):
            dp.components_touched(REGISTRY, MAP, "src/a.py")


class InvalidMapTest(unittest.TestCase):
    def assertRefused(self, text):
        with self.assertRaises(dp.RegistryError):
            dp.compile_path_map(text, REGISTRY)

    def test_invalid_maps_are_refused(self):
        good = rule("code", ["src/*"], ["runtime"])
        cases = {
            "not json": "{",
            "wrong schema": json.dumps({"schema": "x/1", "rules": [good]}),
            "no rules": json.dumps({"schema": dp.SCHEMA, "rules": []}),
            "extra key": json.dumps({"schema": dp.SCHEMA, "rules": [good],
                                     "x": 1}),
            "duplicate key": '{"schema": "%s", "schema": "%s", "rules": []}'
                             % (dp.SCHEMA, dp.SCHEMA),
            "unknown component": json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", ["src/*"], ["absent"])]}),
            "no paths": json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", [], ["runtime"])]}),
            "absolute path": json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", ["/src/*"], ["runtime"])]}),
            "parent path": json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", ["../src/*"], ["runtime"])]}),
            "duplicate id": json.dumps({"schema": dp.SCHEMA, "rules": [
                good, rule("code", ["docs/*"], [])]}),
            "duplicate component": json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", ["src/*"], ["runtime", "runtime"])]}),
            "missing components": json.dumps({"schema": dp.SCHEMA, "rules": [
                {"id": "code", "paths": ["src/*"]}]}),
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                self.assertRefused(text)

    def test_uncompiled_registry_is_refused(self):
        with self.assertRaises(dp.RegistryError):
            dp.compile_path_map(json.dumps({"schema": dp.SCHEMA, "rules": [
                rule("code", ["src/*"], [])]}), None)

    def test_unreadable_file_is_refused(self):
        with self.assertRaises(dp.RegistryError):
            dp.load_path_map(REPO / "absent-deployed-paths.json", REGISTRY)


class AmeeshMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = dc.load_registry(REGISTRY_PATH)
        cls.map = dp.load_path_map(MAP_PATH, cls.registry)

    def impact(self, *changes):
        return dp.components_touched(self.registry, self.map, changes)

    def test_each_helper_script_is_its_own_root_component(self):
        # #10488 : la règle « remote/* » rangeait aussi checks/** et les
        # fichiers reposés par le staging ; chaque helper ne porte plus que
        # son propre script, jamais celui de l'autre.
        for path, name in (
                ("deploy/vm-adapter/remote/adapter-catchup.py",
                 "adapter-catchup"),
                ("deploy/vm-adapter/remote/adapter-reinstall.py",
                 "adapter-reinstall")):
            with self.subTest(path=path):
                impact = self.impact(Change("M", path))
                self.assertTrue(impact.conclusive)
                self.assertEqual((name,), impact.components())
                self.assertEqual({"root"},
                                 {t.placement for t in impact.off_staging()})
                self.assertEqual({"bureau"},
                                 {t.executor for t in impact.off_staging()})

    def test_checks_and_staging_root_files_hold_no_component(self):
        # Posés par le staging lui-même (adapter-catchup, #9837), leur retard
        # est suivi par controles-vm ; aucun hold root.
        for path in ("deploy/vm-adapter/remote/checks/health.py",
                     "deploy/vm-adapter/remote/checks/x",
                     "deploy/vm-adapter/remote/vm-remote.py"):
            with self.subTest(path=path):
                impact = self.impact(Change("M", path))
                self.assertTrue(impact.conclusive)
                self.assertEqual((), impact.components())

    def test_vm_adapter_units_keep_the_vm_adapter_component(self):
        for path in ("deploy/vm-adapter/ameesh-vm-adapter.service",
                     "deploy/vm-adapter/ameesh-vm-adapter.timer",
                     "deploy/vm-adapter/commandes/vm-commande.py"):
            with self.subTest(path=path):
                impact = self.impact(Change("M", path))
                self.assertTrue(impact.conclusive)
                self.assertEqual(("vm-adapter",), impact.components())

    def test_package_code_reaches_every_installed_venv(self):
        impact = self.impact(Change("M", "src/ameesh/vm_adapter.py"))
        self.assertTrue(impact.conclusive)
        self.assertIn("vm-adapter", impact.components())
        self.assertIn("runtime", impact.components())

    def test_docs_and_tests_touch_no_component(self):
        impact = self.impact(Change("M", "docs/x.md"),
                             Change("A", "tests/test_x.py"))
        self.assertTrue(impact.conclusive)
        self.assertEqual((), impact.components())

    def test_undeclared_path_stays_inconclusive(self):
        # #10439 : les arbres hors composant (scripts, tests, docs, deploy)
        # sont déclarés dans la carte ; un arbre réellement inconnu reste
        # non concluant, le sens conservateur.
        impact = self.impact(Change("M", "vendor/not-declared/x.py"))
        self.assertFalse(impact.conclusive)
        self.assertEqual(("vendor/not-declared/x.py",), impact.unknown_paths)


class EngineNamesTest(unittest.TestCase):
    def test_engine_carries_no_host_or_client_name(self):
        text = MODULE_PATH.read_text(encoding="utf-8")
        for family, names in FAMILIES.items():
            for name, pattern in names.items():
                with self.subTest(family=family, name=name):
                    self.assertIsNone(re.search(pattern, text),
                                      "engine names %s" % name)


if __name__ == "__main__":
    unittest.main()

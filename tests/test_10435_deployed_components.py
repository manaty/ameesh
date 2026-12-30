# SPDX-License-Identifier: AGPL-3.0-only
"""#10435: registre déclaratif des composants déployés et mesure de départ.

Les témoins portent sur le schéma et le lecteur (registre invalide, composant
sans sonde, dépendance circulaire, plage invalide), sur l'absence de nom
d'hôte ou de client dans le moteur (§7) et sur la mesure de départ jouée sur
un journal d'exemple. Aucun geste d'hôte, aucune porte : observation seule.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from ameesh import deployed_components as dc
from tests.test_7660_coeur_sans_noms_manaty import FAMILIES

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "deploy" / "components.json"
MODULE_PATH = REPO / "src" / "ameesh" / "deployed_components.py"
JOURNAL_PATH = REPO / "tests" / "fixtures" / "10435_journal.jsonl"

A, B, C, D, E, F = (letter * 40 for letter in "abcdef")


def component(**overrides):
    base = {"name": "demo", "host_classes": ["agents"],
            "placement": "staging", "executor": "staging",
            "proof": "venv-path", "probe": ["/bin/true"], "requires": []}
    base.update(overrides)
    return base


def registry(*components):
    return dc.compile_registry(json.dumps(
        {"schema": dc.SCHEMA, "components": list(components)}))


class AmeeshRegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = dc.load_registry(REGISTRY_PATH)

    def test_declares_the_deployed_ameesh_components(self):
        self.assertTrue(set(self.registry.names()) >= {
            "runtime", "runtime-poste", "staging-executor", "vm-adapter",
            "adapter-catchup", "adapter-reinstall"})
        self.assertEqual((), self.registry.missing_probes())
        for name in self.registry.names():
            item = self.registry.get(name)
            self.assertIn(item.placement, dc.PLACEMENTS, name)
            self.assertIn(item.proof, dc.PROOFS, name)
            self.assertTrue(item.host_classes, name)
            self.assertTrue(item.probe, name)
            self.assertTrue(all(isinstance(arg, str) for arg in item.probe))
        # Les venvs se prouvent par leur nom ; les helpers root par leur
        # empreinte de fichier, jamais par un commit (V2 fera la lecture
        # statique qui associe l'empreinte au tag de la release).
        self.assertEqual("venv-path", self.registry.get("vm-adapter").proof)
        self.assertEqual("fingerprint",
                         self.registry.get("adapter-catchup").proof)
        self.assertEqual("fingerprint",
                         self.registry.get("adapter-reinstall").proof)

    def test_host_classes_never_name_a_host(self):
        agents = {item.name for item in self.registry.for_host_class("agents")}
        self.assertTrue({"runtime", "staging-executor",
                         "adapter-catchup"} <= agents)
        # #10479 : le worker de l'adaptateur et son helper R3 vivent sur
        # l'hôte du contrôleur, hors des VM d'agents qu'il pilote
        # #11347 : et l'exécuteur du bureau, prouvé par son processus
        # #11374 : adapter-catchup y fait aussi les mises à jour (#7372),
        # son retard sur le contrôleur doit être vu
        self.assertEqual({"vm-adapter", "adapter-reinstall",
                          "adapter-catchup", "runtime-controleur"},
                         {item.name for item in
                          self.registry.for_host_class("controleur")})
        self.assertEqual({"runtime-poste"},
                         {item.name for item in self.registry.for_host_class("poste")})
        self.assertEqual({"runtime-serveur"},
                         {item.name for item in self.registry.for_host_class("serveur")})

    def test_both_dependency_forms_are_declared(self):
        adapter = self.registry.get("vm-adapter").requirement_on("runtime")
        self.assertEqual(">=2.22.0 <3.0.0", adapter.range.text)
        self.assertIsNone(adapter.min_version)
        catchup = self.registry.get("adapter-catchup").requirement_on("runtime")
        self.assertEqual("2.24.1", catchup.min_version)
        self.assertIsNone(catchup.range)

    def test_digest_is_stable_across_key_order(self):
        text = REGISTRY_PATH.read_text(encoding="utf-8")
        again = dc.compile_registry(text)
        self.assertEqual(self.registry.digest, again.digest)
        self.assertRegex(self.registry.digest, r"^[0-9a-f]{64}$")

    def test_invalid_registries_are_refused(self):
        cases = {
            "schema": json.dumps({"schema": "other", "components": [component()]}),
            "empty": json.dumps({"schema": dc.SCHEMA, "components": []}),
            "unknown-key": json.dumps({"schema": dc.SCHEMA,
                                       "components": [component(extra=True)]}),
            "missing-key": json.dumps({"schema": dc.SCHEMA, "components": [
                {key: value for key, value in component().items()
                 if key != "executor"}]}),
            "duplicate": json.dumps({"schema": dc.SCHEMA,
                                     "components": [component(), component()]}),
            "host-class": json.dumps({"schema": dc.SCHEMA, "components": [
                component(host_classes=["AG1"])]}),
            "placement": json.dumps({"schema": dc.SCHEMA, "components": [
                component(placement="serveur")]}),
            "proof": json.dumps({"schema": dc.SCHEMA, "components": [
                component(proof="path")]}),
            "probe-string": json.dumps({"schema": dc.SCHEMA, "components": [
                component(probe="readlink /x")]}),
            "probe-empty-arg": json.dumps({"schema": dc.SCHEMA, "components": [
                component(probe=["readlink", ""])]}),
            "unknown-dependency": json.dumps({"schema": dc.SCHEMA, "components": [
                component(requires=[{"component": "absent",
                                     "min_version": "1.0.0"}])]}),
            "empty-requirement": json.dumps({"schema": dc.SCHEMA, "components": [
                component(requires=[{"component": "demo"}])]}),
        }
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(dc.RegistryError):
                dc.compile_registry(text)

    def test_duplicate_json_key_is_refused(self):
        text = ('{"schema": "%s", "schema": "%s", "components": [%s]}'
                % (dc.SCHEMA, dc.SCHEMA, json.dumps(component())))
        with self.assertRaisesRegex(dc.RegistryError, "duplicate registry key"):
            dc.compile_registry(text)

    def test_component_without_probe_is_never_up_to_date(self):
        registre = registry(component(name="sans-sonde", probe=None))
        item = registre.get("sans-sonde")
        self.assertEqual((), item.probe)
        self.assertEqual(("sans-sonde",), registre.missing_probes())
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            item, observed=A, expected=A))
        normal = self.registry.get("runtime")
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            normal, observed=None, expected=A))

    def test_dependency_cycle_is_refused(self):
        text = json.dumps({"schema": dc.SCHEMA, "components": [
            component(name="a", requires=[{"component": "b",
                                           "min_version": "1.0.0"}]),
            component(name="b", requires=[{"component": "c",
                                           "min_version": "1.0.0"}]),
            component(name="c", requires=[{"component": "a",
                                           "min_version": "1.0.0"}])]})
        with self.assertRaisesRegex(dc.RegistryError,
                                    "dependency cycle: a -> b -> c -> a"):
            dc.compile_registry(text)

    def test_self_dependency_is_refused(self):
        with self.assertRaisesRegex(dc.RegistryError, "dependency on itself"):
            registry(component(requires=[{"component": "demo",
                                          "min_version": "1.0.0"}]))

    def test_duplicate_dependency_is_refused(self):
        text = json.dumps({"schema": dc.SCHEMA, "components": [
            component(requires=[
                {"component": "runtime", "min_version": "1.0.0"},
                {"component": "runtime", "range": ">=2.0.0"}]),
            component(name="runtime")]})
        with self.assertRaisesRegex(dc.RegistryError,
                                    "duplicate dependency runtime"):
            dc.compile_registry(text)

    def test_invalid_version_range_is_refused(self):
        for bad in (">=2.x", ">=2.22.0 <2.0.0", ">2.22.0 <=2.22.0",
                    ">=2.22.0 || <3", "", "2.22.0 - 3.0.0", ">= 2.22.0"):
            with self.subTest(bad), self.assertRaises(dc.RegistryError):
                dc.parse_range(bad)
        with self.assertRaises(dc.RegistryError):
            registry(component(requires=[{"component": "runtime",
                                          "range": ">=2.22.0 <2.0.0"}]))
        with self.assertRaises(dc.RegistryError):
            registry(component(requires=[{"component": "runtime",
                                          "min_version": "2.24.x"}]),
                     component(name="runtime"))

    def test_version_range_boundaries(self):
        span = dc.parse_range(">=2.22.0 <3.0.0")
        self.assertTrue(span.contains("2.22.0"))
        self.assertTrue(span.contains("2.99.9"))
        self.assertFalse(span.contains("2.21.9"))
        self.assertFalse(span.contains("3.0.0"))
        self.assertTrue(dc.parse_range("2.22.0").contains("2.22.0"))
        self.assertFalse(dc.parse_range("2.22.0").contains("2.22.1"))
        self.assertTrue(dc.parse_range(">=2.22.0, <3.0").contains("2.22"))

    def test_state_never_claims_up_to_date_without_evidence(self):
        adapter = self.registry.get("vm-adapter")
        up_to_date = {"runtime": "2.27.1"}
        self.assertEqual(dc.UP_TO_DATE, dc.component_state(
            adapter, observed="venv-" + A[:12], expected=A,
            versions=up_to_date))
        self.assertEqual(dc.INCOMPATIBLE, dc.component_state(
            adapter, observed="venv-" + A[:12], expected=A,
            versions={"runtime": "2.21.0"}))
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            adapter, observed="venv-" + A[:12], expected=A))
        self.assertEqual(dc.BEHIND, dc.component_state(
            adapter, observed="venv-" + B[:12], expected=A,
            versions=up_to_date))
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            adapter, observed="n/a", expected=A, versions=up_to_date))
        self.assertEqual(dc.DUE_SOON, dc.component_state(
            adapter, observed="venv-" + A[:12], expected=A,
            versions=up_to_date, expires_in_s=3600))

    def test_probe_outputs_follow_the_proof_contract(self):
        """Témoins sur les sorties réelles des sondes et les illisibles."""
        adapter = self.registry.get("vm-adapter")
        # `readlink` peut rendre le chemin complet ou le nom relatif ; le
        # suffixe de build de l'interpréteur (#9685) ne change pas le commit.
        for output in ("/opt/ameesh-vm-adapter/venv-" + A[:12],
                       "venv-" + A[:12],
                       "venv-" + A[:7],
                       "/opt/ameesh-vm-adapter/venv-" + A[:12] + "-1234567"):
            with self.subTest(output=output):
                self.assertEqual(dc.UP_TO_DATE, dc.component_state(
                    adapter, observed=output, expected=A,
                    versions={"runtime": "2.27.1"}))
        for unreadable in ("/opt/ameesh-vm-adapter/current", "venv", "",
                           "venv-not-a-commit"):
            with self.subTest(unreadable=unreadable):
                self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
                    adapter, observed=unreadable, expected=A,
                    versions={"runtime": "2.27.1"}))
        helper = self.registry.get("adapter-catchup")
        digest = "f" * 64
        other = "e" * 64
        path = "/usr/local/sbin/ameesh-vm-adapter-catchup"
        self.assertEqual(dc.UP_TO_DATE, dc.component_state(
            helper, observed=digest + "  " + path, expected=digest,
            versions={"runtime": "2.27.1"}))
        # Forme binaire de sha256sum : premier jeton, marqueur ignoré.
        self.assertEqual(dc.UP_TO_DATE, dc.component_state(
            helper, observed=digest + " *" + path, expected=digest,
            versions={"runtime": "2.27.1"}))
        self.assertEqual(dc.BEHIND, dc.component_state(
            helper, observed=other + "  " + path, expected=digest,
            versions={"runtime": "2.27.1"}))
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            helper, observed="n/a", expected=digest,
            versions={"runtime": "2.27.1"}))
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            helper, observed=digest[:-1] + "  " + path, expected=digest,
            versions={"runtime": "2.27.1"}))
        # Empreinte contre commit : formes incompatibles, jamais un retard.
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            helper, observed=digest, expected=A,
            versions={"runtime": "2.27.1"}))
        # Deux sorties illisibles identiques ne sont pas une preuve.
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            helper, observed="n/a", expected="n/a",
            versions={"runtime": "2.27.1"}))
        self.assertFalse(dc.matches_version("n/a", "n/a"))

    def test_version_proof_compares_values_not_strings(self):
        registre = registry(component(proof="version"))
        item = registre.get("demo")
        self.assertEqual(dc.UP_TO_DATE, dc.component_state(
            item, observed="ameesh 2.27.1", expected="2.27.1"))
        self.assertEqual(dc.UP_TO_DATE, dc.component_state(
            item, observed="2.27", expected="2.27.0"))
        self.assertEqual(dc.BEHIND, dc.component_state(
            item, observed="ameesh 2.26.9", expected="2.27.1"))
        self.assertEqual(dc.INCONCLUSIVE, dc.component_state(
            item, observed="ameesh dev", expected="2.27.1"))
        self.assertTrue(dc.matches_version("2.27.1", "ameesh 2.27.1",
                                           proof="version"))
        self.assertTrue(dc.matches_version("2.27", "2.27.0", proof="version"))
        self.assertFalse(dc.matches_version("2.27.1", "2.27.2",
                                            proof="version"))

    def test_version_identity_accepts_prefix_and_proven_ancestry(self):
        self.assertTrue(dc.matches_version(A, "venv-" + A[:12]))
        self.assertTrue(dc.matches_version("venv-" + A[:12], A))
        self.assertFalse(dc.matches_version(A, B))
        self.assertTrue(dc.matches_version(A, B, descends=lambda a, b: b == B))
        self.assertFalse(dc.matches_version("", A))
        # Une version de release n'est pas une identité de commit.
        self.assertFalse(dc.matches_version("2.27.1", "2.27.2"))
        self.assertFalse(dc.matches_version("2.27.1", "2.27.1"))


class EngineNamesTest(unittest.TestCase):
    def test_engine_carries_no_host_or_client_name(self):
        text = MODULE_PATH.read_text(encoding="utf-8")
        for family, names in FAMILIES.items():
            for name, pattern in names.items():
                with self.subTest(family=family, name=name):
                    self.assertIsNone(re.search(pattern, text),
                                      "engine names %s" % name)


class BaselineMeasureTest(unittest.TestCase):
    def rows(self):
        return [json.loads(line) for line in
                JOURNAL_PATH.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def test_measure_on_sample_journal(self):
        lags = dc.journal_lag_episodes(self.rows())
        self.assertEqual([A, B, C, D, E, F], [lag.release for lag in lags])
        by_release = {lag.release: lag for lag in lags}
        self.assertEqual((dc.POSED, 600.0),
                         (by_release[A].state, by_release[A].age_s))
        self.assertEqual((dc.POSED, 1200.0),
                         (by_release[B].state, by_release[B].age_s))
        self.assertEqual((dc.SUPERSEDED, 1800.0),
                         (by_release[C].state, by_release[C].age_s))
        self.assertEqual((dc.POSED, 600.0),
                         (by_release[D].state, by_release[D].age_s))
        self.assertEqual((dc.POSED, 600.0),
                         (by_release[E].state, by_release[E].age_s))
        self.assertEqual((dc.CURRENT, 0.0),
                         (by_release[F].state, by_release[F].age_s))
        summary = dc.summarize_lags(lags)
        self.assertEqual(6, summary.activations)
        self.assertEqual(1, summary.current)
        self.assertEqual(4, summary.posed)
        self.assertEqual(1, summary.superseded)
        self.assertEqual(0, summary.open)
        self.assertEqual(600.0, summary.median_pose_s)
        self.assertEqual(1200.0, summary.max_pose_s)
        self.assertEqual(1800.0, summary.median_superseded_s)
        self.assertIsNone(summary.open_age_s)

    def test_open_without_observation_has_no_age(self):
        lags = dc.lag_episodes([(10.0, A)], [])
        self.assertEqual(dc.OPEN, lags[0].state)
        self.assertIsNone(lags[0].age_s)
        self.assertIsNone(dc.summarize_lags(lags).open_age_s)

    def test_failed_or_unreadable_worker_tick_proves_no_pose(self):
        rows = [
            {"type": dc.ACTIVATION_EVENT, "ts": 0, "data": {"sha": A}},
            {"type": dc.OBSERVATION_EVENT, "ts": 10,
             "data": {"failure": "absent", "running_venv": "venv-" + A[:12]}},
            {"type": dc.OBSERVATION_EVENT, "ts": 20, "data": {"version": "x"}},
            {"type": dc.OBSERVATION_EVENT, "ts": 30,
             "data": {"running_venv": "venv-" + A[:12]}},
        ]
        lags = dc.journal_lag_episodes(rows)
        self.assertEqual((dc.POSED, 30.0), (lags[0].state, lags[0].age_s))

    def test_re_attestation_of_the_same_release_is_one_activation(self):
        lags = dc.journal_lag_episodes(self.rows())
        self.assertEqual(1, sum(1 for lag in lags if lag.release == A))
        self.assertEqual(0.0, lags[0].activated_at)


if __name__ == "__main__":
    unittest.main()

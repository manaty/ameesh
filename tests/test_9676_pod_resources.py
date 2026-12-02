# SPDX-License-Identifier: AGPL-3.0-only
"""#9676 (source manaty/ameesh#6856) : ressources réglables du pod partagé.

`host.yaml` règle les `requests`/`limits` de chaque conteneur du chart
(tenant, superviseur, init du canon, canon-fetch) ; sans réglage, le rendu
reste celui d'avant. Une `quota.namespace` déclarée fait refuser le rendu
dont la somme des requests ou des limites la dépasse, avec un message qui
nomme le dépassement.
"""
from __future__ import annotations

import copy
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

try:
    import yaml
except ImportError:  # pragma: no cover - dépend de l'environnement
    yaml = None

from ameesh import tenancy

from .support import REPO

POD_DIR = os.path.join(REPO, "deploy", "k8s", "pod-shared")
RENDER = os.path.join(POD_DIR, "render.py")
HOST_YAML = os.path.join(POD_DIR, "host.exemple.yaml")
POD_HOST = "pod-alice-exemple"
ALICE = "human:alice"


def load_module(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(yaml is None, "PyYAML absent : chart non vérifié")
class PodResourcesTest(unittest.TestCase):
    """Réglages par conteneur, défauts inchangés, refus au-delà de la quota."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.render = load_module(RENDER, "pod_resources_render")
        cls.base_yaml = yaml.safe_load(pathlib.Path(HOST_YAML).read_text(
            encoding="utf-8"))
        cls.config = cls.render.load_config(pathlib.Path(HOST_YAML))
        cls.docs = cls.render.render_all(cls.config)
        cls.statefulset = next(d for d in cls.docs
                               if d["kind"] == "StatefulSet")
        cls.pod = cls.statefulset["spec"]["template"]["spec"]
        cls.tmpdir = tempfile.TemporaryDirectory(prefix="lot-9676-")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmpdir.cleanup()

    def write_variant(self, mutate) -> pathlib.Path:
        """Écrit une variante du fichier d'exemple (validation load_config)."""
        base = copy.deepcopy(self.base_yaml)
        mutate(base)
        descriptor, name = tempfile.mkstemp(suffix=".yaml", dir=self.tmpdir.name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            yaml.safe_dump(base, stream, sort_keys=False)
        return pathlib.Path(name)

    def load_variant(self, mutate):
        return self.render.load_config(self.write_variant(mutate))

    def container(self, name: str, docs=None) -> dict:
        pod = (next(d for d in (docs or self.docs)
                    if d["kind"] == "StatefulSet")
               ["spec"]["template"]["spec"])
        for item in pod["containers"] + pod["initContainers"]:
            if item["name"] == name:
                return item
        raise AssertionError("conteneur %r absent" % name)

    def quota(self, config) -> dict:
        return next(d for d in self.render.render_all(config)
                    if d["kind"] == "ResourceQuota")["spec"]["hard"]

    # -- défauts ---------------------------------------------------------
    def test_defauts_inchanges_sans_bloc_resources(self):
        def remove_resources(config):
            config.pop("resources", None)

        config = self.load_variant(remove_resources)
        self.assertEqual(self.render.render_all(config), self.docs)
        defaults = self.render.DEFAULT_RESOURCES
        self.assertEqual(defaults["tenant"], tenancy.POD_TENANT_RESOURCES)
        self.assertEqual(self.container("tenant-alice")["resources"],
                         defaults["tenant"])
        self.assertEqual(self.container("supervisor")["resources"],
                         defaults["supervisor"])
        self.assertEqual(self.container("canon")["resources"],
                         defaults["canon-init"])
        self.assertEqual(self.container("canon-fetch")["resources"],
                         defaults["canon-fetch"])

    def test_reglages_demandes_du_ticket(self):
        """(1) chaque conteneur du ticket a un réglage ; seat-login n'existe pas."""
        self.assertEqual(self.container("tenant-alice")["resources"]
                         ["limits"]["cpu"], "2")
        self.assertEqual(self.container("supervisor")["resources"]
                         ["limits"]["cpu"], "500m")
        self.assertEqual(self.container("canon-fetch")["resources"]
                         ["limits"]["cpu"], "100m")
        # Le conteneur de connexion de siège vit dans pod-login (#7911) : le
        # chart ne l'invente pas, donc son rôle n'est pas réglable ici.
        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(lambda config: config.__setitem__(
                "resources", {"seat-login": {}}))
        self.assertIn("seat-login", str(caught.exception))

    # -- réglages effectifs ---------------------------------------------
    def test_override_de_chaque_conteneur_suit_le_rendu(self):
        overrides = {
            "tenant": {
                "requests": {"cpu": "200m", "memory": "384Mi"},
                "limits": {"cpu": "750m", "memory": "1Gi"},
            },
            "supervisor": {"limits": {"cpu": "300m", "memory": "384Mi"}},
            "canon-init": {"limits": {"cpu": "120m", "memory": "128Mi"}},
            "canon-fetch": {"limits": {"cpu": "50m", "memory": "64Mi"}},
        }

        def mutate(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"cpu": "2", "memory": "6Gi"}}

        config = self.load_variant(mutate)
        docs = self.render.render_all(config)
        for name in ("tenant-alice", "tenant-bruno"):
            self.assertEqual(self.container(name, docs)["resources"],
                             overrides["tenant"])
        # Un champ absent garde le défaut, pas la valeur voisine.
        self.assertEqual(self.container("supervisor", docs)["resources"], {
            "requests": {"cpu": "100m", "memory": "256Mi"},
            "limits": {"cpu": "300m", "memory": "384Mi"},
        })
        self.assertEqual(self.container("canon", docs)["resources"]["limits"],
                         {"cpu": "120m", "memory": "128Mi"})
        self.assertEqual(
            self.container("canon-fetch", docs)["resources"]["limits"],
            {"cpu": "50m", "memory": "64Mi"})
        # Le plan du tenant est la source du conteneur rendu.
        for entry in config["tenants"]:
            self.assertEqual(entry["plan"]["container"]["resources"],
                             overrides["tenant"])

        # (3) la ResourceQuota suit les réglages, pas les constantes.
        quota = self.quota(config)
        self.assertEqual(quota["requests.cpu"], "560m")
        self.assertEqual(quota["requests.memory"], "1120Mi")
        self.assertEqual(quota["limits.cpu"], "1970m")
        self.assertEqual(quota["limits.memory"], "2624Mi")

        # (3) la capacité déclarée du superviseur = somme des limites tenant.
        env = {item["name"]: item.get("value")
               for item in self.container("supervisor", docs)["env"]}
        self.assertEqual(env["AMEESH_POD_CPU_CORES"], "1.5")
        self.assertEqual(env["AMEESH_POD_MEMORY_BYTES"], str(2 * 1024 ** 3))

    def test_valeur_brute_preservee_et_somme_exacte(self):
        def mutate(config):
            config["resources"] = {
                "tenant": {"limits": {"cpu": "1.25", "memory": "1536Mi"}}}

        config = self.load_variant(mutate)
        docs = self.render.render_all(config)
        self.assertEqual(self.container("tenant-alice", docs)["resources"]
                         ["limits"], {"cpu": "1.25", "memory": "1536Mi"})
        quota = self.quota(config)
        # 2 × 1250m + 500m + 250m + 100m ; 2 × 1536Mi + 512 + 256 + 128.
        self.assertEqual(quota["limits.cpu"], "3350m")
        self.assertEqual(quota["limits.memory"], "3968Mi")

    def test_millicores_fractionnaires_comptes_comme_kubernetes(self):
        """1.1m vaut 2m pour l'API : quatre rôles et deux tenants = 10m."""
        overrides = {
            role: {"requests": {"cpu": "0.5m"},
                   "limits": {"cpu": "1.1m"}}
            for role in ("tenant", "supervisor", "canon-init", "canon-fetch")
        }

        def refused(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"cpu": "6m"}}}

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(refused)
        self.assertIn("limits.cpu 10m > 6m", str(caught.exception))

        def accepted(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"cpu": "10m"}}}

        config = self.load_variant(accepted)
        docs = self.render.render_all(config)
        self.assertEqual(self.quota(config)["limits.cpu"], "10m")
        env = {item["name"]: item.get("value")
               for item in self.container("supervisor", docs)["env"]}
        # Deux tenants à 1.1m = 2 × 2m, pas 2.2m.
        self.assertEqual(env["AMEESH_POD_CPU_CORES"], "0.004")

    def test_egalite_au_plafond_sans_flottants(self):
        """1.1 + 2.197 + 3 × 0.001 = 3.3000000000000003 en flottant.

        La somme exacte vaut 3300m et doit passer l'égalité au plafond ;
        l'ancien calcul flottant la refusait.
        """

        def mutate(config):
            config["resources"] = {
                "supervisor": {"requests": {"cpu": "0.001"},
                               "limits": {"cpu": "1.1"}},
                "canon-init": {"requests": {"cpu": "0.001"},
                               "limits": {"cpu": "2.197"}},
                "canon-fetch": {"requests": {"cpu": "0.001"},
                                "limits": {"cpu": "0.001"}},
                "tenant": {"requests": {"cpu": "0.001"},
                           "limits": {"cpu": "0.001"}},
            }
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"cpu": "3.3"}}}

        config = self.load_variant(mutate)
        self.assertEqual(self.quota(config)["limits.cpu"], "3300m")

    def test_memoire_fractionnaire_comptee_en_octets(self):
        """0.1Ki vaut 103 octets pour l'API (102.4 arrondi au-dessus)."""
        overrides = {
            role: {"requests": {"memory": "0.1Ki"},
                   "limits": {"memory": "0.1Ki"}}
            for role in ("tenant", "supervisor", "canon-init", "canon-fetch")
        }

        def refused(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"memory": "514"}}}

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(refused)
        self.assertIn("limits.memory 515 > 514", str(caught.exception))

        def accepted(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"memory": "515"}}}

        config = self.load_variant(accepted)
        quota = self.quota(config)
        # Cinq conteneurs (superviseur, init, sidecar, deux tenants).
        self.assertEqual(quota["requests.memory"], "515")
        self.assertEqual(quota["limits.memory"], "515")

    def test_plafond_cpu_fractionnaire_compare_exactement(self):
        """Un plafond 4.9m ne doit pas accepter 5m (arrondi du plafond interdit)."""
        overrides = {
            role: {"requests": {"cpu": "0.5m"},
                   "limits": {"cpu": "1m"}}
            for role in ("tenant", "supervisor", "canon-init", "canon-fetch")
        }

        def refused(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"cpu": "4.9m"}}}

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(refused)
        self.assertIn("limits.cpu 5m > 4.9m", str(caught.exception))

        def accepted(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"cpu": "5m"}}}

        config = self.load_variant(accepted)
        self.assertEqual(self.quota(config)["limits.cpu"], "5m")

    def test_plafond_memoire_fractionnaire_compare_exactement(self):
        """Un plafond 514.5 octets ne doit pas accepter 515 octets."""
        overrides = {
            role: {"requests": {"memory": "0.1Ki"},
                   "limits": {"memory": "0.1Ki"}}
            for role in ("tenant", "supervisor", "canon-init", "canon-fetch")
        }

        def refused(config):
            config["resources"] = copy.deepcopy(overrides)
            config["quota"] = {"pods": 1,
                               "namespace": {"limits": {"memory": "514.5"}}}

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(refused)
        self.assertIn("limits.memory 515 > 514.5 octets", str(caught.exception))

    def test_arrondis_k8s_des_quantites(self):
        self.assertEqual(self.render._cpu_millicores("1.1m"), 2)
        self.assertEqual(self.render._cpu_millicores("1m"), 1)
        self.assertEqual(self.render._cpu_millicores("0.0001"), 1)
        self.assertEqual(self.render._cpu_millicores("1e3"), 1000000)
        self.assertEqual(self.render._cpu_millicores("1.5e-3"), 2)
        self.assertEqual(self.render._memory_accounted("0.1Ki"), 103)
        self.assertEqual(self.render._memory_accounted("0.0001Mi"), 105)
        with self.assertRaises(self.render.RenderError):
            self.render._cpu_fraction("1/2")
        # Kubernetes ne combine pas exposant et suffixe milli.
        with self.assertRaises(self.render.RenderError):
            self.render._cpu_fraction("1e3m")
        with self.assertRaises(self.render.RenderError):
            self.render._cpu_fraction("1E+3m")

    # -- quota du namespace ---------------------------------------------
    def test_quota_namespace_forme_courte_refuse_et_nomme_le_depassement(self):
        def mutate(config):
            config["quota"] = {"pods": 1,
                               "namespace": {"cpu": "2", "memory": "1Gi"}}

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(mutate)
        message = str(caught.exception)
        self.assertIn("quota.namespace dépassée", message)
        self.assertIn("limits.cpu 4850m > 2000m", message)
        self.assertIn("limits.memory 4992Mi > 1Gi", message)

    def test_cli_check_refuse_la_quota_depassee(self):
        def mutate(config):
            config["quota"] = {"pods": 1,
                               "namespace": {"cpu": "2", "memory": "6Gi"}}

        path = self.write_variant(mutate)
        proc = subprocess.run(
            [sys.executable, RENDER, "--check", "--config", str(path)],
            cwd=REPO, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("rendu refusé", proc.stderr)
        self.assertIn("limits.cpu 4850m > 2000m", proc.stderr)

    def test_quota_namespace_forme_longue_et_precedence(self):
        def distinctes(config):
            config["quota"] = {
                "pods": 1,
                "namespace": {
                    "requests": {"cpu": "1", "memory": "2Gi"},
                    "limits": {"cpu": "5", "memory": "5Gi"},
                },
            }

        config = self.load_variant(distinctes)
        self.assertEqual(self.quota(config)["limits.cpu"], "4850m")

        def precisions(config):
            config["quota"] = {
                "pods": 1,
                "namespace": {"cpu": "10", "memory": "6Gi",
                              "requests": {"cpu": "500m"}},
            }

        with self.assertRaises(self.render.RenderError) as caught:
            self.load_variant(precisions)
        self.assertIn("requests.cpu 660m > 500m", str(caught.exception))
        # La forme longue prime sur le plafond commun de la forme courte.
        self.assertNotIn("limits.cpu", str(caught.exception))

    def test_quota_namespace_invalide_est_refusee(self):
        for namespace in ("2cpu", [], {"cpus": "2"},
                          {"cpu": "deux"}, {"cpu": 0},
                          {"requests": "1"}):
            with self.subTest(namespace=namespace):
                with self.assertRaises(self.render.RenderError):
                    self.load_variant(lambda config: config.__setitem__(
                        "quota", {"namespace": namespace}))

    # -- réglages invalides ---------------------------------------------
    def test_reglages_invalides_sont_refuses(self):
        cases = {
            "rôle inconnu": {"web": {}},
            "bloc non mapping": {"tenant": []},
            "clé inconnue": {"tenant": {"resource": {}}},
            "quantité inconnue": {"tenant": {"limits": {"gpu": "1"}}},
            "cpu nulle": {"tenant": {"limits": {"cpu": 0}}},
            "mémoire négative": {"tenant": {"limits": {"memory": "-1Gi"}}},
            "requests au-dessus": {"tenant": {"requests": {"cpu": "3"}}},
            "mémoire requests au-dessus": {
                "tenant": {"requests": {"memory": "4Gi"}}},
            "quantité illisible": {"supervisor": {"limits": {"cpu": "vite"}}},
            "fraction non Kubernetes": {"tenant": {"limits": {"cpu": "1/2"}}},
            # Kubernetes ne combine pas exposant et suffixe milli.
            "exposant avec m": {"tenant": {"limits": {"cpu": "1e3m"}}},
            # Suffixes valides seulement dans leur casse Kubernetes.
            "mémoire milli": {"tenant": {"limits": {"memory": "500m"}}},
            "mémoire K majuscule": {"tenant": {"limits": {"memory": "1K"}}},
            "mémoire ki minuscule": {"tenant": {"limits": {"memory": "1ki"}}},
            "cpu infinie": {"tenant": {"limits": {"cpu": float("inf")}}},
            "mémoire infinie": {
                "tenant": {"limits": {"memory": float("inf")}}},
            # Exactement au-dessus, alors que l'arrondi K8s donne le même
            # millicœur / le même octet : la comparaison doit rester exacte.
            "millicœur requests au-dessus": {
                "tenant": {"requests": {"cpu": "1.0m"},
                           "limits": {"cpu": "0.9m"}}},
            "octet requests au-dessus": {
                "tenant": {"requests": {"memory": "1.4"},
                           "limits": {"memory": "1.3"}}},
        }
        for label, resources in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(self.render.RenderError):
                    self.load_variant(lambda config: config.__setitem__(
                        "resources", resources))

    # -- plan de tenant --------------------------------------------------
    def test_plan_tenant_accepte_les_ressources_du_chart(self):
        self.assertEqual(tenancy.pod_plan(POD_HOST, ALICE)["container"]
                         ["resources"], tenancy.POD_TENANT_RESOURCES)
        custom = {"requests": {"cpu": "100m", "memory": "128Mi"},
                  "limits": {"cpu": "500m", "memory": "1Gi"}}
        plan = tenancy.pod_plan(POD_HOST, ALICE, resources=custom)
        self.assertEqual(plan["container"]["resources"], custom)
        self.assertIsNot(plan["container"]["resources"], custom)
        with self.assertRaises(tenancy.TenancyError):
            tenancy.pod_plan(POD_HOST, ALICE, resources="500m")

    def test_rendu_de_reference_toujours_a_jour(self):
        proc = subprocess.run([sys.executable, RENDER, "--check"], cwd=REPO,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()

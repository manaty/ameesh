# SPDX-License-Identifier: AGPL-3.0-only
"""#10488 : V5 — holds helpers root restants sur #10452.

Trois défauts laissaient des holds helpers à tort :

1. la carte ``deploy/deployed-paths.json`` rangeait ``remote/checks/**``
   (health.py et ses unités) sous les helpers root, et la règle des unités
   ``deploy/vm-adapter/*`` couvrait tout l'arbre : un lot qui ne touchait que
   les contrôles posait un hold ``adapter-catchup``, ``adapter-reinstall`` et
   ``vm-adapter`` ;
2. une VM d'agents ``burst`` dont l'arrêt est soldé (``host staging-off``,
   ``burst idle-drained``) restait requise, alors que §14 la reporte comme un
   poste éteint ;
3. une retenue existante n'était pas recalculée après un changement de
   registre : elle restait posée avec ses anciens hôtes.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

from ameesh import canon
from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import deployed_paths as dp
from ameesh import mechanics
from ameesh import undeployed_holds as uh

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "deploy" / "components.json"
MAP_PATH = REPO / "deploy" / "deployed-paths.json"
NOW = 2000.0
BOUNDS = mechanics.DeployedBounds(staging_missed_releases=1,
                                  root_age_seconds=24 * 60 * 60,
                                  poste_missed_releases=1, bureau_goal_catchup_age_seconds=9600)


def component(name, *, placement="root", executor="bureau", classes=None):
    return {"name": name, "host_classes": classes or ["agents"],
            "placement": placement, "executor": executor,
            "proof": "version", "probe": ["/bin/true"], "requires": []}


def registry(*components):
    return dc.compile_registry(json.dumps({
        "schema": dc.SCHEMA, "components": list(components)}))


def rule(name, paths, components):
    return {"id": name, "paths": paths, "components": components}


def path_map(reg, *rules):
    return dp.compile_path_map(json.dumps(
        {"schema": dp.SCHEMA, "rules": list(rules)}), reg)


def release(sha="b" * 40, version="2.30.0", activated_at=1000.0):
    return cr.Release(sha, activated_at, 1, version)


def pair(host, name, state, *, required=True, placement="root"):
    return cr.Pair(host=host, component=name, required=required,
                   state=state, placement=placement)


def report(pairs, *, rel=None, now=NOW, digest=""):
    return cr.Report(rel or release(), tuple(pairs), stable=True, now=now,
                     registry_digest=digest)


def touched(reg, mapping, *paths):
    return dp.components_touched(
        reg, mapping, [dp.Change("M", path) for path in paths])


def lot(impact, *, ident=10488, state="delivered", conclusive=None):
    return uh.Lot(ident, "lot %d" % ident, "c" * 40, 1000.0,
                  impact.touches, impact.unknown_paths,
                  impact.invalid_changes, state=state,
                  diff_complete=(impact.conclusive if conclusive is None
                                 else conclusive))


class CarteHelpersTest(unittest.TestCase):
    """Défaut 1 : checks/** n'est plus un helper root."""

    @classmethod
    def setUpClass(cls):
        cls.registry = dc.load_registry(REGISTRY_PATH)
        cls.map = dp.load_path_map(MAP_PATH, cls.registry)

    def impact(self, path):
        return dp.components_touched(
            self.registry, self.map, [dp.Change("M", path)])

    def test_checks_tree_holds_no_component(self):
        # #10452 ne touchait que ces fichiers : aucun hold helper, ni
        # vm-adapter, ne doit être posé.
        for path in (
                "deploy/vm-adapter/remote/checks/health.py",
                "deploy/vm-adapter/remote/checks/ameesh-vm-health.service",
                "deploy/vm-adapter/remote/checks/ameesh-vm-health.timer",
                "deploy/vm-adapter/remote/checks/diagnostics.md",
                "deploy/vm-adapter/remote/checks/x"):
            with self.subTest(path=path):
                impact = self.impact(path)
                self.assertTrue(impact.conclusive)
                self.assertEqual((), impact.components())
                self.assertEqual((), impact.off_staging())

    def test_each_helper_is_its_own_component(self):
        for path, name in (
                ("deploy/vm-adapter/remote/adapter-catchup.py",
                 "adapter-catchup"),
                ("deploy/vm-adapter/remote/adapter-reinstall.py",
                 "adapter-reinstall")):
            with self.subTest(path=path):
                impact = self.impact(path)
                self.assertTrue(impact.conclusive)
                self.assertEqual((name,), impact.components())
                self.assertEqual((name,),
                                 tuple(t.component for t in impact.off_staging()))
                self.assertEqual({"root"},
                                 {t.placement for t in impact.off_staging()})
                self.assertEqual({"bureau"},
                                 {t.executor for t in impact.off_staging()})

    def test_staging_root_files_are_not_helpers(self):
        # Le staging les repose lui-même par adapter-catchup (#9837) ; le
        # retard est suivi par controles-vm, pas par un hold de pose root.
        for path in ("deploy/vm-adapter/remote/vm-remote.py",
                     "deploy/vm-adapter/remote/ci-remote.py",
                     "deploy/vm-adapter/README.md"):
            with self.subTest(path=path):
                impact = self.impact(path)
                self.assertTrue(impact.conclusive)
                self.assertEqual((), impact.components())

    def test_vm_adapter_units_keep_their_component(self):
        for path in ("deploy/vm-adapter/ameesh-vm-adapter.service",
                     "deploy/vm-adapter/ameesh-vm-adapter.timer",
                     "deploy/vm-adapter/ameesh-vm-adapter.service.d/ci.conf",
                     "deploy/vm-adapter/commandes/vm-commande.py"):
            with self.subTest(path=path):
                impact = self.impact(path)
                self.assertTrue(impact.conclusive)
                self.assertEqual(("vm-adapter",), impact.components())


class HoteBurstSoudeTest(unittest.TestCase):
    """Défaut 2 : une VM burst à l'arrêt soldé n'est jamais requise."""

    REGISTRY = registry(component("helper"))

    class FakeCanon:
        def host(self, name):
            return types.SimpleNamespace(
                staging=types.SimpleNamespace(kind="agents"))

    def test_settled_off_entry_is_not_required(self):
        self.assertFalse(cr.HostEntry(
            "vm-1", "agents", "agents", online=False,
            settled_off=True).required)
        self.assertTrue(cr.HostEntry(
            "vm-2", "agents", "agents", online=True).required)
        # Le poste et le serveur restent reportables comme avant.
        self.assertFalse(cr.HostEntry(
            "poste", "workstation", "poste").required)

    def test_report_pairs_exclude_the_settled_off_host(self):
        hosts = [cr.HostEntry("vm-1", "agents", "agents", online=False,
                              settled_off=True),
                 cr.HostEntry("vm-2", "agents", "agents", online=True)]
        report_ = cr.build(
            self.REGISTRY, hosts,
            {("vm-2", "helper"): cr.Observation(
                "2.29.0", "test", NOW)},
            release(), cr.History(), now=NOW)
        by_host = {pair.host: pair for pair in report_.pairs}
        self.assertFalse(by_host["vm-1"].required)
        self.assertTrue(by_host["vm-2"].required)
        # La paire non requise n'entre pas dans les compteurs du staging.
        self.assertEqual(0, report_.counts()[dc.INCONCLUSIVE])

    def test_report_hosts_marks_the_settled_off_burst(self):
        topology = types.SimpleNamespace(hosts=("vm-1", "vm-2"))
        with mock.patch.object(canon, "staging_topology",
                               return_value=topology), \
             mock.patch.object(cr, "settled_off_hosts",
                               return_value=frozenset({"vm-1"})):
            entries = cr.report_hosts(object(), [self.FakeCanon()], None)
        by_name = {entry.name: entry for entry in entries}
        self.assertFalse(by_name["vm-1"].required)
        self.assertTrue(by_name["vm-2"].required)

    def test_settled_off_hosts_reads_the_staging_proof(self):
        with mock.patch(
                "ameesh.staging_executor.staging_off_hosts",
                return_value={"vm-1": "burst idle-drained: stop done"}):
            self.assertEqual(
                frozenset({"vm-1"}),
                cr.settled_off_hosts(object(), [], types.SimpleNamespace()))
        with mock.patch(
                "ameesh.staging_executor.staging_off_hosts",
                side_effect=RuntimeError("base illisible")):
            self.assertEqual(
                frozenset(),
                cr.settled_off_hosts(object(), [], types.SimpleNamespace()))

    def test_hold_is_not_posed_for_a_settled_off_host(self):
        impact = touched(self.REGISTRY, path_map(
            self.REGISTRY, rule("root", ["deploy/root/*"], ["helper"])),
            "deploy/root/x.py")
        hosts = [cr.HostEntry("vm-1", "agents", "agents", online=False,
                              settled_off=True)]
        report_ = cr.build(self.REGISTRY, hosts, {}, release(),
                           cr.History(), now=NOW)
        self.assertFalse(report_.pairs[0].required)
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=self.REGISTRY, current={}, now=NOW)
        self.assertEqual((), plans)


class ReevaluationTest(unittest.TestCase):
    """Défaut 3 : une retenue est recalculée avec le registre en vigueur."""

    V1 = registry(component("helper"))
    V2_STAGING = registry(component("helper", placement="staging",
                                    executor="staging"))
    V2_SERVEUR = registry(component("helper", classes=["serveur"]))
    V2_RETIRED = registry(component("other", placement="staging",
                                    executor="staging"))
    V2_OTHER = registry(component("helper"),
                        component("other", placement="staging",
                                  executor="staging"))
    MAP1 = path_map(V1, rule("root", ["deploy/root/*"], ["helper"]),
                    rule("reste", ["deploy/*"], []))
    MAP2_STAGING = path_map(V2_STAGING,
                            rule("root", ["deploy/root/*"], ["helper"]),
                            rule("reste", ["deploy/*"], []))
    MAP2_SERVEUR = path_map(V2_SERVEUR,
                            rule("root", ["deploy/root/*"], ["helper"]),
                            rule("reste", ["deploy/*"], []))
    MAP2_RETIRED = path_map(
        V2_RETIRED, rule("root", ["deploy/root/*"], []),
        rule("reste", ["deploy/*"], []))
    MAP2_OTHER = path_map(
        V2_OTHER, rule("root", ["deploy/root/*"], ["other"]),
        rule("reste", ["deploy/*"], []))

    def impact(self, reg, mapping, path="deploy/root/x.py"):
        return touched(reg, mapping, path)

    def test_component_moved_to_staging_lifts_the_hold(self):
        impact = self.impact(self.V2_STAGING, self.MAP2_STAGING)
        self.assertEqual({"staging"},
                         {touch.placement for touch in impact.touches})
        plans = uh.assess(
            [lot(impact)], report=report(
                [pair("a", "helper", dc.BEHIND)],
                digest=self.V2_STAGING.digest),
            bounds=BOUNDS, registry=self.V2_STAGING,
            current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual(1, len(plans))
        self.assertEqual("lift", plans[0].action)
        self.assertIn("registre changé", plans[0].reason)
        self.assertIn("staging", plans[0].note)

    def test_component_retired_from_the_registry_lifts_the_hold(self):
        impact = self.impact(self.V2_RETIRED, self.MAP2_RETIRED)
        plans = uh.assess(
            [lot(impact)], report=report(
                [pair("a", "helper", dc.BEHIND)],
                digest=self.V2_RETIRED.digest),
            bounds=BOUNDS, registry=self.V2_RETIRED,
            current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual(1, len(plans))
        self.assertEqual("lift", plans[0].action)
        self.assertIn("registre changé", plans[0].reason)
        self.assertIn("retiré du registre", plans[0].reason)

    def test_retired_component_lifts_even_on_an_unproven_diff(self):
        # Un diff non prouvé reste conservateur pour un composant connu ;
        # un composant retiré du registre n'a plus aucun objet.
        impact = self.impact(self.V2_RETIRED, self.MAP2_RETIRED)
        plans = uh.assess(
            [lot(impact, conclusive=False)], report=report(
                [pair("a", "helper", dc.INCONCLUSIVE)],
                digest=self.V2_RETIRED.digest),
            bounds=BOUNDS, registry=self.V2_RETIRED,
            current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual(1, len(plans))
        self.assertEqual("lift", plans[0].action)

    def test_map_change_that_stops_touching_lifts_the_hold(self):
        # La carte relie désormais le chemin à un autre composant : helper
        # n'est plus touché, sa retenue n'a plus d'objet.
        impact = self.impact(self.V2_OTHER, self.MAP2_OTHER)
        self.assertEqual(("other",), impact.components())
        plans = uh.assess(
            [lot(impact)], report=report(
                [pair("a", "helper", dc.BEHIND)],
                digest=self.V2_OTHER.digest),
            bounds=BOUNDS, registry=self.V2_OTHER,
            current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual(1, len(plans))
        self.assertEqual("lift", plans[0].action)
        self.assertIn("registre changé", plans[0].reason)

    def test_stale_report_does_not_pose_or_lift_on_old_pairs(self):
        # Le rapport a été lu avec le registre V1 ; le registre en vigueur est
        # V2 (classe d'hôte différente). Ses paires ne prouvent plus rien :
        # aucun geste de sonde ce passage, la retenue est conservée.
        impact = self.impact(self.V2_SERVEUR, self.MAP2_SERVEUR)
        stale = report([pair("a", "helper", dc.BEHIND)],
                       digest=self.V1.digest)
        plans = uh.assess([lot(impact)], report=stale, bounds=BOUNDS,
                          registry=self.V2_SERVEUR,
                          current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual((), plans)
        # Sans retenue, aucun hold n'est posé sur ces paires périmées.
        self.assertEqual((), uh.assess(
            [lot(impact)], report=stale, bounds=BOUNDS,
            registry=self.V2_SERVEUR, current={}, now=NOW))

    def test_fresh_report_of_the_new_registry_decides_next_pass(self):
        impact = self.impact(self.V2_SERVEUR, self.MAP2_SERVEUR)
        fresh = report([pair("a", "helper", dc.UP_TO_DATE)],
                       digest=self.V2_SERVEUR.digest)
        plans = uh.assess([lot(impact)], report=fresh, bounds=BOUNDS,
                          registry=self.V2_SERVEUR,
                          current={10488: {"helper": 1000.0}}, now=NOW)
        self.assertEqual(1, len(plans))
        self.assertEqual("lift", plans[0].action)
        self.assertIn("sonde à jour", plans[0].reason)

    def test_reconcile_writes_the_registry_change_lift(self):
        impact = self.impact(self.V2_STAGING, self.MAP2_STAGING)
        document = types.SimpleNamespace(deployed=BOUNDS)
        report_ = report([pair("a", "helper", dc.BEHIND)],
                         digest=self.V2_STAGING.digest)
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=document), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(self.V2_STAGING,
                                             self.MAP2_STAGING)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10488: {"activated_at": 1000.0}}), \
             mock.patch.object(uh, "_lot_inputs",
                               return_value=lot(impact)), \
             mock.patch.object(uh, "_current_holds",
                               return_value={10488: {"helper": 1000.0}}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_deferrals", return_value={}), \
             mock.patch.object(uh, "_write", return_value=True) as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report_, dry_run=False, now=NOW)
        self.assertEqual(1, len(outcome["actions"]))
        self.assertEqual("lift", outcome["actions"][0]["action"])
        self.assertEqual("ameesh:undeployed:helper",
                         write.call_args.args[3])
        self.assertTrue(write.call_args.args[2].startswith("unhold: registre"))


class CarteIncoherenteTest(unittest.TestCase):
    """Une carte qui nomme un composant retiré se dit, sans traceback."""

    def test_registry_and_map_mismatch_is_a_hold_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            deploy.mkdir()
            (deploy / "components.json").write_text(json.dumps({
                "schema": dc.SCHEMA,
                "components": [component("runtime", placement="staging",
                                         executor="staging")]}),
                encoding="utf-8")
            (deploy / "deployed-paths.json").write_text(json.dumps({
                "schema": dp.SCHEMA,
                "rules": [rule("x", ["x/*"], ["retired"])]}),
                encoding="utf-8")
            from ameesh import component_probes
            with mock.patch.object(
                    component_probes, "registry_path",
                    return_value=deploy / "components.json"):
                with self.assertRaises(uh.HoldError) as caught:
                    uh._registry_and_map()
        self.assertIn("carte et registre incohérents", str(caught.exception))
        self.assertIn("retired", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

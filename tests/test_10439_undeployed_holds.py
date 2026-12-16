# SPDX-License-Identifier: AGPL-3.0-only
"""#10439 : holds `hold_undeployed` par composant hors staging (étude #10426 V5).

Les témoins portent sur les quatre issues de levée de l'axe 6 (sonde à jour,
aucun hôte requis, non concluant au-delà de la borne, borne de pose atteinte
avec renvoi au lot de pose), sur le caractère conservateur d'un chemin
inconnu et d'un renommage, sur le lot qui ne touche que le staging, sur la
carte `deploy/deployed-paths.json` (fermeture d'imports de
``ameesh.vm_adapter``, repli ``src/ameesh/*``) et sur le débit (une seule
attente `hold_undeployed` par lot, jamais un `hold_residual`).
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

from ameesh import component_report as cr
from ameesh import debit
from ameesh import deployed_components as dc
from ameesh import deployed_paths as dp
from ameesh import mechanics
from ameesh import undeployed_holds as uh

from tests.test_10410_debit_hold_livre import hold_report
from tests.test_3437_debit_dependance import H, T
from tests.test_3498_hold_externe import event, item

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "deploy" / "components.json"
MAP_PATH = REPO / "deploy" / "deployed-paths.json"
BOUNDS = mechanics.DeployedBounds(staging_missed_releases=1,
                                  root_age_seconds=24 * 60 * 60,
                                  poste_missed_releases=1)


def component(name, placement="staging", executor="staging"):
    return {"name": name, "host_classes": ["agents"], "placement": placement,
            "executor": executor, "proof": "venv-path",
            "probe": ["/bin/true"], "requires": []}


REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [component("runtime"),
                   component("vm-adapter", "root", "bureau"),
                   component("adapter-catchup", "root", "bureau"),
                   component("runtime-poste", "poste", "poste")]}))


def path_map(*rules, root=None):
    return dp.compile_path_map(json.dumps(
        {"schema": dp.SCHEMA, "rules": list(rules)}), REGISTRY, root=root)


def rule(name, paths, components, modules=None):
    value = {"id": name, "paths": paths, "components": components}
    if modules is not None:
        value["modules"] = modules
    return value


MAP = path_map(rule("code", ["src/*"], ["runtime", "runtime-poste"]),
               rule("root", ["deploy/root/*"], ["vm-adapter", "adapter-catchup"]),
               rule("docs", ["docs/*"], []))


def release(sha="a" * 40, version="2.30.0", activated_at=1000.0):
    return cr.Release(sha, activated_at, 1, version)


def pair(host, name, state, *, required=True, placement="root",
         online=None, age_s=None, detail=""):
    return cr.Pair(host=host, component=name, required=required, state=state,
                   detail=detail, age_s=age_s, placement=placement,
                   online=online)


def report(pairs, *, rel=None, now=2000.0, stable=True, previous=()):
    return cr.Report(rel or release(), tuple(pairs), stable=stable,
                     now=now, previous=tuple(previous))


def touched(*paths):
    return dp.components_touched(REGISTRY, MAP,
                                 [dp.Change("M", path) for path in paths])


def lot(impact, *, ident=10439, activated_at=1000.0, state="delivered"):
    return uh.Lot(ident, "lot %d" % ident, "b" * 40, activated_at,
                  impact.touches, impact.unknown_paths,
                  impact.invalid_changes, state=state)


class AssessTest(unittest.TestCase):
    def test_probe_up_to_date_lifts_issue_1(self):
        impact = touched("deploy/root/x.py")
        self.assertEqual(("adapter-catchup", "vm-adapter"),
                         tuple(t.component for t in impact.off_staging()))
        report_ = report([pair("a", "vm-adapter", dc.UP_TO_DATE),
                          pair("a", "adapter-catchup", dc.UP_TO_DATE)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY,
                          current={10439: {"vm-adapter": 1000.0,
                                           "adapter-catchup": 1000.0}},
                          now=2000.0)
        self.assertEqual({"lift"}, {plan.action for plan in plans})
        for plan in plans:
            self.assertIn("déploiement constaté", plan.note)
            self.assertIn("unhold:", plan.note)

    def test_component_without_required_host_has_no_hold_issue_2(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("poste", "vm-adapter", dc.BEHIND,
                               required=False, placement="poste",
                               online=False)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY, current={}, now=2000.0)
        self.assertEqual([], [plan for plan in plans if plan.action == "pose"])

    def test_inconclusive_beyond_bound_lifts_with_trace_issue_3(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.INCONCLUSIVE,
                               detail="aucune observation"),
                          pair("a", "adapter-catchup", dc.INCONCLUSIVE,
                               detail="aucune observation")],
                         now=200000.0)
        plans = uh.assess([lot(impact, activated_at=1000.0)], report=report_,
                          bounds=BOUNDS, registry=REGISTRY,
                          current={10439: {"vm-adapter": 1000.0,
                                           "adapter-catchup": 1000.0}},
                          now=200000.0)
        self.assertEqual(2, len(plans))
        for plan in plans:
            self.assertEqual("lift", plan.action)
            self.assertIn("pose non vérifiée", plan.note)
            self.assertIn("non concluante", plan.reason)

    def test_inconclusive_within_bound_keeps_the_hold(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.INCONCLUSIVE)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY,
                          current={10439: {"vm-adapter": 1000.0}},
                          now=2000.0)
        self.assertEqual((), plans)

    def test_issue_3_without_hold_plans_nothing(self):
        # Au-delà de la borne sans retenue posée : ni unhold (rien à lever)
        # ni pose (le lot de pose reprend le suivi).
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.INCONCLUSIVE,
                               detail="aucune observation")], now=200000.0)
        plans = uh.assess([lot(impact, activated_at=1000.0)], report=report_,
                          bounds=BOUNDS, registry=REGISTRY, current={},
                          now=200000.0)
        self.assertEqual((), plans)

    def test_issue_4_without_hold_plans_nothing(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.BEHIND,
                               age_s=200000.0)], now=200000.0)
        plans = uh.assess([lot(impact, activated_at=1000.0)], report=report_,
                          bounds=BOUNDS, registry=REGISTRY, current={},
                          now=200000.0,
                          footprint_lots={("a", "vm-adapter"): 77})
        self.assertEqual((), plans)

    def test_bound_reached_lifts_and_cites_footprint_lot_issue_4(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.BEHIND, age_s=200000.0)],
                         now=200000.0)
        plans = uh.assess([lot(impact, activated_at=1000.0)], report=report_,
                          bounds=BOUNDS, registry=REGISTRY,
                          current={10439: {"vm-adapter": 1000.0}},
                          now=200000.0,
                          footprint_lots={("a", "vm-adapter"): 77})
        self.assertEqual(1, len(plans))
        plan = plans[0]
        self.assertEqual("lift", plan.action)
        self.assertEqual((77,), plan.footprint_lots)
        self.assertIn("#77", plan.note)
        self.assertIn("borne de pose atteinte", plan.note)

    def test_staging_only_lot_is_unchanged(self):
        staging_map = path_map(rule("code", ["src/*"], ["runtime"]),
                               rule("docs", ["docs/*"], []))
        impact = dp.components_touched(
            REGISTRY, staging_map, [dp.Change("M", "src/ameesh/debit.py")])
        self.assertEqual(("runtime",), impact.components())
        report_ = report([pair("a", "runtime", dc.BEHIND)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY, current={}, now=2000.0)
        self.assertEqual((), plans)

    def test_unknown_path_is_conservative(self):
        impact = touched("vendor/not-declared/x.py")
        self.assertFalse(impact.conclusive)
        report_ = report([pair("a", "vm-adapter", dc.BEHIND),
                          pair("a", "adapter-catchup", dc.UP_TO_DATE)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY, current={}, now=2000.0)
        posed = {plan.component for plan in plans if plan.action == "pose"}
        self.assertEqual({"vm-adapter"}, posed)
        self.assertIn("attente déploiement", plans[0].note)

    def test_incomplete_diff_holds_every_off_staging_component(self):
        # B de cx2 : un diff non prouvé (empreinte absente/périmée) retient
        # tous les composants hors staging, comme un chemin inconnu.
        impact = dp.components_touched(REGISTRY, MAP, [])
        unknown = uh.Lot(10439, "lot", "b" * 40, 1000.0, impact.touches,
                         impact.unknown_paths, impact.invalid_changes,
                         diff_complete=False)
        report_ = report([pair("a", "vm-adapter", dc.BEHIND),
                          pair("a", "adapter-catchup", dc.BEHIND)])
        plans = uh.assess([unknown], report=report_, bounds=BOUNDS,
                          registry=REGISTRY, current={}, now=2000.0)
        posed = {plan.component for plan in plans if plan.action == "pose"}
        self.assertEqual({"vm-adapter", "adapter-catchup"}, posed)

    def test_rename_touches_both_components(self):
        impact = dp.components_touched(
            REGISTRY, MAP, [dp.Change("R100", "deploy/root/a.py",
                                      "src/ameesh/a.py")])
        self.assertEqual(("adapter-catchup", "runtime", "runtime-poste",
                          "vm-adapter"), impact.components())
        report_ = report([pair("a", "vm-adapter", dc.BEHIND),
                          pair("a", "adapter-catchup", dc.BEHIND)])
        plans = uh.assess([lot(impact)], report=report_, bounds=BOUNDS,
                          registry=REGISTRY, current={}, now=2000.0)
        posed = {plan.component for plan in plans if plan.action == "pose"}
        self.assertEqual({"vm-adapter", "adapter-catchup"}, posed)

    def test_unstable_report_does_nothing(self):
        impact = touched("deploy/root/x.py")
        report_ = report([pair("a", "vm-adapter", dc.BEHIND)], stable=False)
        self.assertEqual((), uh.assess(
            [lot(impact)], report=report_, bounds=BOUNDS, registry=REGISTRY,
            current={}, now=2000.0))


class DebitDeliveredHoldTest(unittest.TestCase):
    NOTE = ("hold: attente déploiement — vm-adapter (root, exécutant bureau), "
            "v2.30.0 abcd : non posé sur tous les hôtes requis (a, b) ; "
            "levée par la sonde, la borne de pose, le lot de pose ou un "
            "différé du pilote")

    def test_delivered_lot_with_undeployed_hold_is_read_once(self):
        report_ = hold_report(state="delivered", note=self.NOTE,
                              actor="ameesh:undeployed:vm-adapter")
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report_["slow_waits"]],
                         [(10410, "hold_undeployed")])
        self.assertEqual([], report_["residual_holds"])
        self.assertEqual(1, report_["totals"]["slow_waits"])

    def test_two_actual_component_holds_make_one_wait(self):
        actor_one = "ameesh:undeployed:vm-adapter"
        actor_two = "ameesh:undeployed:adapter-catchup"
        note_two = self.NOTE.replace("vm-adapter", "adapter-catchup")
        item_ = item(10410)
        events = [event(10410, 1, T - 48 * H, "merged", state="merged"),
                  event(10410, 2, T - 47 * H, self.NOTE, actor=actor_one,
                        state="delivered"),
                  event(10410, 3, T - 46 * H, note_two, actor=actor_two,
                        state="delivered")]
        holds = {10410: {
            actor_one: {"what": "hold", "by": actor_one,
                        "since": T - 47 * H, "note": self.NOTE,
                        "pilot": False},
            actor_two: {"what": "hold", "by": actor_two,
                        "since": T - 46 * H, "note": note_two,
                        "pilot": False}}}
        report_ = debit.build(
            items=[item_],
            milestones=[{"work_item_id": 10410, "id": 1, "kind": "merged",
                         "at_ts": T - 48 * H, "sha": "a" * 40,
                         "actor": "pilote", "verdict": None, "note": ""}],
            events=events, holds=holds, agents=[], turns=[], merges=[],
            ci_runs=[], jobs=[], now=T, installed="1.21.0",
            devices={"names": [], "phrases": [], "sources": [],
                     "unreadable": []},
            hours=6, wait_s=2 * H, ci_hours=24, ci_slow_s=30 * 60)
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report_["slow_waits"]],
                         [(10410, "hold_undeployed")])
        row = report_["slow_waits"][0]
        self.assertEqual(1, len(row["other_holds"]))
        self.assertEqual({"vm-adapter", "adapter-catchup"},
                         {row["who"], *(other["who"]
                                        for other in row["other_holds"])})
        self.assertEqual([], report_["residual_holds"])

    def test_delivered_lot_without_undeployed_hold_stays_residual(self):
        report_ = hold_report(state="delivered")
        self.assertEqual([], report_["slow_waits"])
        self.assertEqual([], report_["residual_holds"])


class CandidatesTest(unittest.TestCase):
    """Les lots candidats : acquisition durable, toutes releases (#10439)."""

    SHA = "a" * 40

    def test_all_recent_releases_and_earliest_activation(self):
        older = {"id": 1, "ts": 1000.0,
                 "data": {"sha": self.SHA, "lots": ["10439"],
                          "lots_inactifs": []}}
        newer = {"id": 2, "ts": 2000.0,
                 "data": {"sha": "b" * 40, "lots": ["10440"],
                          "lots_inactifs": ["10441"]}}
        with mock.patch.object(uh, "_mechanical_lots", return_value=[]):
            found = uh._candidates(None, [newer, older])
        self.assertEqual({10439, 10440, 10441}, set(found))
        self.assertEqual(1000.0, found[10439]["activated_at"])
        self.assertEqual(2000.0, found[10440]["activated_at"])

    def test_two_activations_before_reconciliation_keep_the_first_lot(self):
        # B de cx2 : la release B s'atteste avant le passage, sans nommer le
        # lot de la release A ; ce lot n'a aucune note et doit rester candidat.
        first = {"id": 1, "ts": 1000.0,
                 "data": {"sha": "a" * 40, "lots": ["10439"],
                          "lots_inactifs": []}}
        second = {"id": 2, "ts": 2000.0,
                  "data": {"sha": "b" * 40, "lots": [],
                           "lots_inactifs": []}}
        with mock.patch.object(uh, "_mechanical_lots", return_value=[]):
            found = uh._candidates(None, [second, first])
        self.assertIn(10439, found)
        self.assertEqual(1000.0, found[10439]["activated_at"])

    def test_mechanical_lot_is_a_candidate_without_attestation(self):
        # Une levée doit rester possible quand aucune attestation récente ne
        # nomme plus le lot : la note mécanique récente le garde candidat.
        with mock.patch.object(uh, "_mechanical_lots",
                               return_value=[{"work_item_id": 10439}]):
            found = uh._candidates(None, [])
        self.assertEqual({10439: {"activated_at": None}}, found)


class DiffFootprintTest(unittest.TestCase):
    """Reconstruction du diff depuis l'empreinte `diff` (B de cx2, #10439)."""

    HEAD = "c" * 40
    MERGE = "d" * 40

    @staticmethod
    def rows(*heads, source="diff"):
        return [{"work_item_id": 10439, "source": source,
                 "path": "p%d.py" % index, "head": head}
                for index, head in enumerate(heads)]

    def test_complete_snapshot_is_conclusive(self):
        changes, complete = uh._diff_changes(
            self.rows(self.HEAD, self.HEAD),
            frozen_sha=self.HEAD, merge_sha=self.MERGE)
        self.assertTrue(complete)
        self.assertEqual([("M", "p0.py"), ("M", "p1.py")],
                         [(change.operation, change.path)
                          for change in changes])

    def test_missing_diff_rows_are_inconclusive(self):
        self.assertEqual(([], False), uh._diff_changes(
            self.rows(source="manual"),
            frozen_sha=self.HEAD, merge_sha=self.MERGE))

    def test_empty_head_or_mixed_snapshot_is_inconclusive(self):
        self.assertEqual(([], False), uh._diff_changes(
            self.rows("", ""), frozen_sha=self.HEAD))
        self.assertEqual(([], False), uh._diff_changes(
            self.rows(self.HEAD, self.MERGE), frozen_sha=self.HEAD))

    def test_snapshot_of_another_head_is_inconclusive(self):
        stale = self.rows("e" * 40, "e" * 40)
        self.assertEqual(([], False), uh._diff_changes(
            stale, frozen_sha=self.HEAD, merge_sha=self.MERGE))

    def test_rename_is_two_paths_of_the_same_snapshot(self):
        # `--no-renames` écrit les deux extrémités : le mapping reste complet.
        rows = [{"source": "diff", "path": "old.py", "head": self.HEAD},
                {"source": "diff", "path": "new.py", "head": self.HEAD}]
        changes, complete = uh._diff_changes(rows, frozen_sha=self.HEAD)
        self.assertTrue(complete)
        self.assertEqual({"old.py", "new.py"},
                         {change.path for change in changes})


    def test_snapshot_without_milestone_proof_is_inconclusive(self):
        # B de cx2 : une tête non vide ne suffit pas ; sans gel ni fusion qui
        # la prouve, le snapshot peut ne couvrir qu'une partie du diff.
        self.assertEqual(([], False), uh._diff_changes(
            self.rows(self.HEAD, self.HEAD)))


class LotInputsTest(unittest.TestCase):
    """L'intégration : l'empreinte absente ou périmée rend le lot non concluant."""

    HEAD = "c" * 40
    MERGE = "d" * 40

    def call(self, footprints, milestones=None):
        item = {"id": 10439, "title": "lot", "state": "delivered"}
        marks = milestones if milestones is not None else [
            {"kind": "frozen", "sha": self.HEAD, "annulled": False,
             "at_ts": 1000.0},
            {"kind": "merged", "sha": self.MERGE, "annulled": False,
             "at_ts": 1100.0}]
        with mock.patch.object(uh.work, "get", return_value=item), \
             mock.patch.object(uh.storage, "of") as of:
            of.return_value.work.milestones.return_value = marks
            of.return_value.work_footprints.for_items.return_value = footprints
            return uh._lot_inputs(object(), 10439, {"activated_at": 1000.0},
                                  REGISTRY, MAP)

    def test_complete_footprint_maps_the_components(self):
        rows = [{"source": "diff", "path": "deploy/root/x.py",
                 "head": self.HEAD},
                {"source": "diff", "path": "src/ameesh/a.py",
                 "head": self.HEAD}]
        lot_ = self.call(rows)
        self.assertTrue(lot_.conclusive)
        self.assertEqual({"adapter-catchup", "runtime", "runtime-poste",
                          "vm-adapter"},
                         {touch.component for touch in lot_.touches})

    def test_missing_or_stale_footprint_is_inconclusive(self):
        manual = [{"source": "manual", "path": "deploy/mise-a-jour/actif.py",
                   "head": None}]
        self.assertFalse(self.call(manual).conclusive)

    def test_diff_without_milestone_proof_is_inconclusive(self):
        rows = [{"source": "diff", "path": "src/ameesh/a.py",
                 "head": self.HEAD}]
        self.assertFalse(self.call(rows, milestones=[]).conclusive)
        stale = [{"source": "diff", "path": "deploy/root/x.py",
                  "head": "e" * 40}]
        self.assertFalse(self.call(stale).conclusive)


class ReconcileTest(unittest.TestCase):
    """Le passage branché : bornes compilées, plans purs, écriture mécanique."""

    def setUp(self):
        # #10658 : aucun différé de pilote dans ces témoins.
        patcher = mock.patch.object(uh, "_deferrals", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def document(self, bounds):
        return types.SimpleNamespace(deployed=bounds)

    def test_absent_deployed_block_writes_nothing(self):
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=self.document(None)), \
             mock.patch.object(uh, "_write") as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report([pair("a", "vm-adapter", dc.BEHIND)]))
        self.assertIsNone(outcome["bounds"])
        write.assert_not_called()
        self.assertEqual([], outcome["actions"])

    def test_pose_is_written_with_the_component_actor(self):
        impact = touched("deploy/root/x.py")
        candidate = {"activated_at": 1000.0, "release": "a" * 40}
        report_ = report([pair("a", "vm-adapter", dc.BEHIND, age_s=1000.0)])
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=self.document(BOUNDS)), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10439: candidate}), \
             mock.patch.object(uh, "_lot_inputs",
                               return_value=lot(impact)), \
             mock.patch.object(uh, "_current_holds", return_value={}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_write", return_value=True) as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report_, dry_run=False, now=2000.0)
        self.assertEqual(1, len(outcome["actions"]))
        action = outcome["actions"][0]
        self.assertEqual("pose", action["action"])
        self.assertEqual("vm-adapter", action["component"])
        self.assertTrue(write.call_args.args[2].startswith("hold:"))
        self.assertEqual("ameesh:undeployed:vm-adapter",
                         write.call_args.args[3])

    def test_lift_is_written_when_the_probe_is_up_to_date(self):
        impact = touched("deploy/root/x.py")
        candidate = {"activated_at": 1000.0, "release": "a" * 40}
        report_ = report([pair("a", "vm-adapter", dc.UP_TO_DATE)])
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=self.document(BOUNDS)), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10439: candidate}), \
             mock.patch.object(uh, "_lot_inputs",
                               return_value=lot(impact)), \
             mock.patch.object(uh, "_current_holds",
                               return_value={10439: {"vm-adapter": 1000.0}}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_write", return_value=True) as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report_, dry_run=False, now=2000.0)
        self.assertEqual(1, len(outcome["actions"]))
        self.assertEqual("lift", outcome["actions"][0]["action"])
        self.assertTrue(write.call_args.args[2].startswith("unhold:"))

    def test_dry_run_writes_nothing(self):
        impact = touched("deploy/root/x.py")
        candidate = {"activated_at": 1000.0, "release": "a" * 40}
        report_ = report([pair("a", "vm-adapter", dc.BEHIND, age_s=1000.0)])
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=self.document(BOUNDS)), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10439: candidate}), \
             mock.patch.object(uh, "_lot_inputs",
                               return_value=lot(impact)), \
             mock.patch.object(uh, "_current_holds", return_value={}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_write") as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report_, dry_run=True, now=2000.0)
        self.assertTrue(outcome["dry_run"])
        self.assertFalse(outcome["actions"][0]["written"])
        write.assert_not_called()


class MapClosureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = dc.load_registry(REGISTRY_PATH)
        cls.map = dp.load_path_map(MAP_PATH, cls.registry)

    def rule(self, name):
        return next(rule for rule in self.map.rules if rule.id == name)

    def test_vm_adapter_rule_is_the_calculated_import_closure(self):
        rule = self.rule("vm-adapter-code")
        self.assertEqual(("ameesh.vm_adapter",), rule.modules)
        closure = dp.import_closure(REPO, ["ameesh.vm_adapter"])
        self.assertIsNotNone(closure)
        self.assertEqual(closure, rule.paths)
        self.assertIn("src/ameesh/vm_adapter.py", rule.paths)
        self.assertIn("src/ameesh/config.py", rule.paths)
        files = list((REPO / "src" / "ameesh").rglob("*.py"))
        self.assertLess(len(rule.paths), len(files),
                        "la fermeture ne peut pas être tout src/ameesh/*")

    def test_package_code_does_not_hold_vm_adapter_in_bulk(self):
        impact = dp.components_touched(
            self.registry, self.map,
            [dp.Change("M", "src/ameesh/debit.py")])
        self.assertIn("runtime", impact.components())
        self.assertNotIn("vm-adapter", impact.components())

    def test_adapter_module_holds_vm_adapter(self):
        impact = dp.components_touched(
            self.registry, self.map,
            [dp.Change("M", "src/ameesh/vm_adapter.py")])
        self.assertIn("vm-adapter", impact.components())

    def test_uncomputable_closure_keeps_the_declared_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "ameesh").mkdir(parents=True)
            (root / "src" / "ameesh" / "entry.py").write_text(
                "import importlib\nimportlib.import_module('x')\n",
                encoding="utf-8")
            mapping = path_map(
                rule("entry", ["src/ameesh/*"], ["runtime"],
                     modules=["ameesh.entry"]), root=root)
            self.assertEqual(("src/ameesh/*",), mapping.rules[0].paths)
            self.assertEqual(("ameesh.entry",), mapping.rules[0].modules)


class MapFileTest(unittest.TestCase):
    def test_repo_map_declares_the_non_component_trees(self):
        data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
        rule = next(rule for rule in data["rules"]
                    if rule["id"] == "hors-composant")
        for path in ("docs/*", "tests/*", "scripts/*", "deploy/*"):
            with self.subTest(path=path):
                self.assertIn(path, rule["paths"])
        self.assertEqual([], rule["components"])


if __name__ == "__main__":
    unittest.main()

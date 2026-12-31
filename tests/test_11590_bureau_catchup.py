# SPDX-License-Identifier: AGPL-3.0-only
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ameesh import component_drift, component_report, deployed_components as dc, mechanics, vm_adapter
from .test_l1616_mechanics import MECHANICS

REPO = Path(__file__).resolve().parents[1]
SHA = 'a' * 40


class CatchupTest(unittest.TestCase):
    def test_probe_only_publishes_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'receipt.json'
            path.write_text(json.dumps({'schema': 'ameesh-bureau-goal-catchup/1', 'verdict': 'sante-ko', 'sha': SHA,
                                        'at': 42, 'secret': 'private'}))
            with patch.object(vm_adapter.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='active\n')):
                self.assertEqual(vm_adapter.automatic_catchup_probe(path), {
                    'active': True,
                    'receipt': {'verdict': 'sante-ko', 'sha': SHA, 'at': 42}})
            path.write_text(json.dumps({'schema': 'ameesh-bureau-goal-catchup/1', 'verdict': 'refus', 'sha': SHA,
                                        'at': 42}))
            with patch.object(vm_adapter.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='active\n')):
                self.assertEqual(vm_adapter.automatic_catchup_probe(path)['receipt']['verdict'],
                                 'refus')
            with patch.object(vm_adapter.subprocess, 'run', side_effect=OSError):
                self.assertIsNone(vm_adapter.automatic_catchup_probe(path)['active'])

    def test_catchup_components_match_the_registry_placements(self):
        registry = dc.load_registry(REPO / 'deploy' / 'components.json')
        self.assertEqual(registry.get('runtime-controleur').placement, 'staging')
        self.assertEqual(registry.get('vm-adapter').placement, 'root')

    def test_automatic_bound_and_failure(self):
        bounds = mechanics.DeployedBounds(1, 86400, 1, 9600)
        release = component_report.Release(SHA, 100)
        for component, placement in (('runtime-controleur', 'staging'),
                                     ('vm-adapter', 'root')):
            with self.subTest(component=component):
                pair = component_report.Pair('controller', component, True, 'en-retard',
                                             age_s=7000, placement=placement)
                report = component_report.Report(release, (pair,), now=7100,
                    automatic_catchup={'controller': {'active': True, 'receipt': None}})
                with patch.object(component_drift, 'missed_releases', return_value=2):
                    plans = component_drift.assess(report, bounds, open_lots={})
                self.assertFalse(any(plan.action == 'create' for plan in plans))
                self.assertFalse(component_drift._beyond(report, pair, bounds)[0])
                self.assertTrue(component_drift._beyond(report, replace(pair, age_s=9601), bounds)[0])
                failed = replace(report, automatic_catchup={'controller': {'active': True,
                    'receipt': {'sha': SHA, 'verdict': 'sante-ko', 'at': 100}}})
                self.assertTrue(component_drift._beyond(failed, pair, bounds)[0])
                self.assertTrue(any(plan.action == 'create' for plan in
                                    component_drift.assess(failed, bounds, open_lots={})))
                stale = replace(failed, automatic_catchup={'controller': {'active': True,
                    'receipt': {'sha': 'b' * 40, 'verdict': 'sante-ko', 'at': 100}}})
                self.assertFalse(component_drift._beyond(stale, pair, bounds)[0])
                refused = replace(failed, automatic_catchup={'controller': {'active': True,
                    'receipt': {'sha': SHA, 'verdict': 'refus', 'at': 100}}})
                self.assertFalse(component_drift._beyond(refused, pair, bounds)[0])
                self.assertTrue(component_drift._beyond(refused, replace(pair, age_s=9601), bounds)[0])
                untyped = replace(bounds, staging_catchup_age_seconds=None)
                if placement == 'staging':
                    with patch.object(component_drift, 'missed_releases', return_value=2):
                        self.assertTrue(component_drift._beyond(report, pair, untyped)[0])
                else:
                    self.assertFalse(component_drift._beyond(report, pair, untyped)[0])
                    self.assertTrue(component_drift._beyond(report, replace(pair, age_s=86401), untyped)[0])
                unproved = replace(report, automatic_catchup={'controller': {'active': None}})
                if placement == 'staging':
                    with patch.object(component_drift, 'missed_releases', return_value=2):
                        self.assertTrue(component_drift._beyond(unproved, pair, bounds)[0])
                else:
                    self.assertTrue(component_drift._beyond(unproved, replace(pair, age_s=86401), bounds)[0])

    def test_sante_ko_opens_lot_when_only_vm_adapter_root_is_behind(self):
        bounds = mechanics.DeployedBounds(1, 86400, 1, 9600)
        release = component_report.Release(SHA, 100)
        runtime = component_report.Pair('controller', 'runtime-controleur', True,
                                        'a-jour', placement='staging')
        adapter = component_report.Pair('controller', 'vm-adapter', True, 'en-retard',
                                        age_s=7000, placement='root')
        report = component_report.Report(
            release, (runtime, adapter), now=7100,
            automatic_catchup={'controller': {'active': True,
                'receipt': {'sha': SHA, 'verdict': 'sante-ko', 'at': 100}}})
        plans = component_drift.assess(report, bounds, open_lots={})
        self.assertEqual({(p.host, p.component) for p in plans if p.action == 'create'},
                         {('controller', 'vm-adapter')})

    def test_guidance(self):
        automatic = vm_adapter.catchup_guidance('v1', SHA, posed=True, automatic=True)
        self.assertIn('rattrapage automatique attendu (#11573)', automatic)
        self.assertIn('en repli seulement', automatic)
        self.assertNotIn('automatique', vm_adapter.catchup_guidance('v1', SHA, posed=True))

    def test_canon_requires_typed_bound(self):
        base = MECHANICS + ('deployed:\n  staging_missed_releases: 1\n'
                            '  poste_missed_releases: 1\n  root_age_seconds: 3600\n')
        self.assertIsNone(mechanics.compile_document(base).deployed.staging_catchup_age_seconds)
        for suffix in ('  staging_catchup_age_seconds: "9600"\n', '  staging_catchup_age_seconds: null\n', '  staging_catchup_age_seconds: 0\n'):
            with self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(base + suffix)
        self.assertEqual(mechanics.compile_document(base +
            '  staging_catchup_age_seconds: 9600\n').deployed.staging_catchup_age_seconds, 9600)

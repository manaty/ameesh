# SPDX-License-Identifier: AGPL-3.0-only
"""#11795 (manaty/ameesh#8733) : version d'ameesh requise au canon, capacités
publiées du paquet installé, et refus d'attribution avant toute prise.

Le canon d'un mesh déclare `extensions.ameesh.requires_ameesh`, un
spécificateur PEP 440. `ameesh capabilities --json` publie
`ameesh-capabilities/1` (version, commit, capacités nommées, schémas publiés),
sans base ni secret. Un exécuteur dont le paquet installé ne satisfait pas
l'exigence refuse toute attribution — lots, relectures, file d'amélioration —
avant d'assigner quoi que ce soit, et le motif est visible (journal de
l'exécuteur, journal des refus L165).
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import support

from ameesh import (backlog, canon, capabilities, compatibility, pep440,
                    process_identity, runner, take_refusals, version, work)
from tests.test_canon import _TmpMixin, write
from tests.test_l804_prise_executeur import _FauxRunner, _Lots, _Worker
from tests.test_2447_review_designation_activation import FEDERATION, _Canon

HEURE = 3600.0
FEDERATION_BASE = 'federation: "0.1"\nid: acme\nroot: acme\nmembers: []\n'


def requires_block(specifier: str) -> str:
    return ("extensions:\n  ameesh:\n"
            "    requires_ameesh: \"%s\"\n" % specifier)


def federation_requires(specifier: str) -> str:
    return FEDERATION_BASE + requires_block(specifier)


class Pep440Test(unittest.TestCase):
    def test_ordering_and_normalization(self):
        ordered = ["1.0.dev1", "1.0a1", "1.0rc1", "1.0", "1.0.post1",
                   "1.1", "2.0", "10.0"]
        versions = [pep440.parse_version(text) for text in ordered]
        for left, right in zip(versions, versions[1:]):
            self.assertLess(left, right, (str(left), str(right)))
        self.assertEqual(pep440.parse_version("1.0"), pep440.parse_version("1.0.0"))
        self.assertLess(pep440.parse_version("1.0+local"), pep440.parse_version("1.0.post1"))
        self.assertEqual(str(pep440.parse_version("2.66.0")), "2.66.0")

    def test_specifier_operators_match_pep440(self):
        cases = (
            (">=2.66", {"2.65.9": False, "2.66": True, "2.66.0": True, "3.0": True}),
            ("<3", {"2.99": True, "3.0": False, "3.0.0": False}),
            (">=2.66,<3", {"2.66.0": True, "2.99.9": True, "3.0": False,
                            "2.65.0": False}),
            ("~=2.66", {"2.66": True, "2.99": True, "3.0": False}),
            ("~=2.66.0", {"2.66.0": True, "2.66.9": True, "2.67": False}),
            ("==2.66.*", {"2.66": True, "2.66.9": True, "2.67": False}),
            ("!=2.66.1", {"2.66.1": False, "2.66.0": True, "2.67": True}),
            ("===2.66", {"2.66": True, "2.66.0": False}),
        )
        for spec_text, versions in cases:
            spec = pep440.SpecifierSet(spec_text)
            for candidate, expected in versions.items():
                with self.subTest(spec=spec_text, version=candidate):
                    self.assertEqual(
                        spec.contains(pep440.parse_version(candidate)),
                        expected)
        spec = pep440.SpecifierSet(">=2.66")
        self.assertFalse(spec.contains(pep440.parse_version("2.67rc1")))
        self.assertTrue(spec.contains(pep440.parse_version("2.67rc1"),
                                      prereleases=True))

    def test_invalid_inputs_are_refused(self):
        with self.assertRaises(pep440.InvalidVersion):
            pep440.parse_version("not-a-version")
        for bad in (">=two", ">>1.0", ">=1.0,", "~=1"):
            with self.subTest(bad=bad):
                with self.assertRaises(pep440.InvalidSpecifier):
                    pep440.SpecifierSet(bad)


class CanonRequiresTest(_TmpMixin, unittest.TestCase):
    def test_valid_specifier_is_read_and_published(self):
        root = self.make_tmp()
        write(root, "federation.yaml", federation_requires(">=2.66,<3"))
        loaded = canon.load(root, untrusted=True)
        self.assertEqual(loaded.requires_ameesh, ">=2.66,<3")
        self.assertEqual(loaded.requires_ameesh_error, "")
        self.assertEqual(loaded.to_dict()["federation"]["requires_ameesh"],
                         ">=2.66,<3")
        codes_ = {f.code for f in loaded.load_findings}
        self.assertNotIn("requires-ameesh-invalid", codes_)
        self.assertNotIn("ameesh-key-unknown", codes_)
        findings = canon.validate(loaded)
        self.assertEqual(
            {f.code for f in findings if f.severity == canon.ERROR}, set(), findings)

    def test_absent_key_keeps_current_behaviour(self):
        root = self.make_tmp()
        write(root, "federation.yaml", FEDERATION_BASE)
        loaded = canon.load(root, untrusted=True)
        self.assertEqual(loaded.requires_ameesh, "")
        self.assertIsNone(loaded.to_dict()["federation"]["requires_ameesh"])
        self.assertIsNone(compatibility.refusal_for_canons([loaded], installed="0.1"))

    def test_invalid_specifier_is_an_error_and_fails_closed(self):
        bad_values = ("", " \t ", ">=two", ">=2.66,", None, 42)
        for value in bad_values:
            with self.subTest(value=value):
                root = self.make_tmp()
                text = ("federation: \"0.1\"\nid: acme\nroot: acme\nmembers: []\n"
                        "extensions:\n  ameesh:\n    requires_ameesh: %s\n"
                        % json.dumps(value))
                write(root, "federation.yaml", text)
                loaded = canon.load(root, untrusted=True)
                self.assertTrue(loaded.requires_ameesh_error)
                codes_ = {f.code for f in canon.validate(loaded)
                          if f.severity == canon.ERROR}
                self.assertIn("requires-ameesh-invalid", codes_)
                refusal = compatibility.refusal_for_canons(
                    [loaded], installed="2.67.0")
                self.assertIsNotNone(refusal)
                self.assertEqual(refusal["reason"], "version")
                self.assertIn("requires_ameesh", refusal["detail"])

class CapabilitiesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="a11795-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_document_shape_is_versioned_sorted_and_deterministic(self):
        document = capabilities.document()
        self.assertEqual(document["schema"], "ameesh-capabilities/1")
        self.assertEqual(document["version"], version())
        self.assertEqual(document["sha"], process_identity.installed_commit())
        self.assertEqual(document["capabilities"], sorted(capabilities.CAPABILITIES))
        self.assertEqual(document["schemas"], sorted(capabilities.PUBLISHED_SCHEMAS))
        self.assertIn("capabilities", document["capabilities"])
        self.assertIn("requires-ameesh", document["capabilities"])
        self.assertIn("ameesh-capabilities/1", document["schemas"])
        self.assertIn("ameesh-prices/1", document["schemas"])
        self.assertEqual(document, capabilities.document())
        text = json.dumps(document)
        self.assertNotIn("postgresql://", text)

    def test_cli_json_needs_no_database_and_text_runs(self):
        secret = "sk-fake-11795-0123456789abcdef"
        env = support.child_env(
            AMEESH_DSN="postgresql://nobody:%s@127.0.0.1:9/none" % secret,
            AMEESH_CANON=str(self.tmp / "absent-canon"))
        done = subprocess.run(
            [sys.executable, "-m", "ameesh", "capabilities", "--json"],
            env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(secret, done.stdout + done.stderr)
        document = json.loads(done.stdout)
        self.assertEqual(document, capabilities.document())
        done = subprocess.run(
            [sys.executable, "-m", "ameesh", "capabilities"],
            env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("CAPABILITIES", done.stdout)
        self.assertIn(document["version"], done.stdout)
        self.assertIn("requires-ameesh", done.stdout)


class CompatibilityTest(unittest.TestCase):
    def fake_canon(self, spec):
        return mock.Mock(requires_ameesh=spec, requires_ameesh_error="", id="acme")

    def test_compliant_version_is_accepted(self):
        canon_ = self.fake_canon(">=2.66,<3")
        self.assertIsNone(compatibility.refusal_for_canons(
            [canon_], installed="2.66.0"))
        self.assertIsNone(compatibility.refusal_for_canons(
            [canon_], installed="2.99.9"))

    def test_too_old_version_is_refused_with_a_visible_reason(self):
        canon_ = self.fake_canon(">=2.66,<3")
        refusal = compatibility.refusal_for_canons([canon_], installed="2.65.0")
        self.assertEqual(refusal["reason"], "version")
        self.assertEqual(refusal["installed"], "2.65.0")
        self.assertEqual(refusal["required"], ">=2.66,<3")
        self.assertIn("2.65.0", refusal["detail"])
        self.assertIn(">=2.66,<3", refusal["detail"])

    def test_invalid_installed_version_fails_closed(self):
        canon_ = self.fake_canon(">=2.66")
        refusal = compatibility.refusal_for_canons([canon_], installed="inconnue")
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal["reason"], "version")
        self.assertIn("PEP 440", refusal["detail"])

    def test_federation_dict_fallback_ignores_a_serialized_none(self):
        from types import SimpleNamespace as NS
        declared = NS(federation={"extensions": {"ameesh": {
            "requires_ameesh": ">=2.66"}}})
        refusal = compatibility.refusal_for_canons([declared], installed="2.65.0")
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal["required"], ">=2.66")
        absent = NS(federation={"extensions": {"ameesh": {
            "requires_ameesh": None}}})
        self.assertIsNone(compatibility.refusal_for_canons(
            [absent], installed="2.65.0"))


class AttributionRefusalTest(_Lots):
    def use_canon(self, requires: str):
        canon_ = _Canon(str(Path(self.tmp) / ("canon-11795-" + self._testMethodName)),
                        federation=FEDERATION + requires_block(requires))
        self.cfg = dataclasses.replace(self.cfg, canon=canon_.root, canon_ref="HEAD")
        return canon_

    def lot(self, title, *, app="nexlink", age_s=2 * HEURE, **kw):
        item = work.add(self.db, title=title, app=app, **kw)
        self.db.execute("UPDATE work_items SET created_at = created_at - make_interval("
                        "secs => %s) WHERE id = %s", (age_s, item["id"]))
        return item

    def test_too_old_version_refuses_before_any_assignment(self):
        self.use_canon(">=2.66")
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("un")
        refusals = []
        with mock.patch("ameesh.compatibility.installed_version",
                        return_value="2.65.0"):
            out = backlog.auto_take(
                self.cfg, self.db, now=self.now, orchestras=["orchestrateur"],
                paid=("deepseek",), budget_check=lambda agent: "",
                refusals=refusals)
        self.assertEqual(out, [])
        self.assertEqual(len(refusals), 1)
        refusal = refusals[0]
        self.assertEqual(refusal["reason"], "version")
        self.assertIn("2.65.0", refusal["detail"])
        self.assertIn(">=2.66", refusal["detail"])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])
        self.assertFalse(any("par a1" in str(row.get("note") or "")
                             for row in work.events(self.db, lot["id"])))
        # le journal L165 nomme le motif sur le lot, sans réveiller personne
        with mock.patch("ameesh.compatibility.installed_version",
                        return_value="2.65.0"):
            rows = take_refusals.explain(self.cfg, self.db, now=self.now)
            row = next(r for r in rows if r["id"] == int(lot["id"]))
            self.assertEqual(row["reason"], "version")
            self.assertFalse(row["startable"])
            self.assertIn("requires_ameesh", row["detail"])
            with mock.patch.object(take_refusals, "_alert_pilot") as alert:
                take_refusals.journal(self.cfg, self.db, now=self.now)
            alert.assert_not_called()
        notes = [str(event.get("note") or "")
                 for event in work.events(self.db, lot["id"])]
        self.assertTrue(any(
            note.startswith(take_refusals.REFUSAL_PREFIX)
            and " — version :" in note for note in notes), notes)

    def test_compliant_version_is_taken(self):
        self.use_canon(">=2.65,<3")
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("conforme")
        refusals = []
        with mock.patch("ameesh.compatibility.installed_version",
                        return_value="2.65.0"):
            out = backlog.auto_take(
                self.cfg, self.db, now=self.now, orchestras=["orchestrateur"],
                paid=("deepseek",), budget_check=lambda agent: "",
                refusals=refusals)
        self.assertEqual(refusals, [])
        self.assertEqual([(take["item"]["id"], take["agent"]) for take in out],
                         [(int(lot["id"]), "a1")])
        self.assertEqual(work.get(self.db, lot["id"])["assignee"], "a1")

    def test_runner_take_pass_logs_the_refusal_once_and_allows_after_fix(self):
        canon_ = self.use_canon(">=2.66")
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("refusé par l'exécuteur")
        faux = _FauxRunner(self.db, self.cfg, self.settings(), {"a1": _Worker()})
        with mock.patch("ameesh.compatibility.installed_version",
                        return_value="2.65.0"), \
                mock.patch.object(runner, "log_async") as log:
            for _ in range(2):
                self.assertEqual(runner.Runner.take_pass(faux), [])
            messages = [call.args[0] for call in log.call_args_list]
            self.assertEqual(len([m for m in messages
                                  if m.startswith("auto-take refused:")]), 1)
            self.assertIn("2.65.0", messages[0])
            self.assertIn(">=2.66", messages[0])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])
        canon_.update("federation.yaml", FEDERATION + requires_block(">=2.65"))
        faux.cfg = dataclasses.replace(self.cfg,
                                       canon=canon_.root, canon_ref="HEAD")
        self.cfg = faux.cfg
        with mock.patch("ameesh.compatibility.installed_version",
                        return_value="2.65.0"), \
                mock.patch.object(runner, "log_async") as log:
            out = runner.Runner.take_pass(faux)
            self.assertEqual(len(out), 1)
            self.assertEqual(work.get(self.db, lot["id"])["assignee"], "a1")
            messages = [call.args[0] for call in log.call_args_list]
            self.assertTrue(any(m.startswith("auto-take allowed:") for m in messages),
                            messages)



class NotifyVisibilityTest(unittest.TestCase):
    def test_notifier_logs_the_refusal_once_and_the_recovery(self):
        from ameesh import notify

        def refuse(cfg, db, **kw):
            kw["refusals"].append({
                "reason": "version",
                "detail": "installed ameesh 2.65.0 does not satisfy canon "
                          "requires_ameesh '>=2.66'"})
            return []

        fake = mock.Mock()
        fake.cfg = mock.Mock()
        fake.dry_run = True
        fake.take = {}
        fake._hold_tripped.return_value = False
        fake._take_refusal_message = ""
        with mock.patch("ameesh.backlog.auto_take", side_effect=refuse):
            notify.Notifier._auto_take(fake, object(), [], 1000.0)
            notify.Notifier._auto_take(fake, object(), [], 1000.0)
        refused = [c.args[0] for c in fake.log.call_args_list
                   if str(c.args[0]).startswith("auto-take refused:")]
        self.assertEqual(len(refused), 1)
        self.assertIn("2.65.0", refused[0])
        self.assertIn(">=2.66", refused[0])
        with mock.patch("ameesh.backlog.auto_take", return_value=[]):
            notify.Notifier._auto_take(fake, object(), [], 1000.0)
        allowed = [c.args[0] for c in fake.log.call_args_list
                   if str(c.args[0]).startswith("auto-take allowed:")]
        self.assertEqual(len(allowed), 1)


if __name__ == "__main__":
    unittest.main()

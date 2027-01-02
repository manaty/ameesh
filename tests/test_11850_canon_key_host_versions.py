# SPDX-License-Identifier: AGPL-3.0-only
"""#11850 : une clé de canon attend que tous les hôtes inscrits la connaissent.

manaty/home#400 a posé `deployed.staging_catchup_age_seconds` (lue depuis la
v2.60.13) alors que pc-smichea tournait la v2.57.2 : son lecteur strict
refusait tout le document, signature comprise. `canon check` et le gel d'un
lot du canon refusent désormais la clé en nommant l'hôte et la version
minimale ; tous les hôtes à jour, elle passe."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import canon_cli, canon_host_versions, freeze_gate, mechanics

from tests.test_l1616_mechanics import MECHANICS

CATCHUP = MECHANICS.replace("projects: {}\n", """projects: {}
deployed:
  staging_missed_releases: 1
  root_age_seconds: 3600
  poste_missed_releases: 3
  staging_catchup_age_seconds: 9600
""")
DEPLOYED_ONLY = CATCHUP.replace("  staging_catchup_age_seconds: 9600\n", "")

#: les clés que la v2.0.0 admettait déjà : une clé absente d'ici et de
#: `KEYS_SINCE` est une clé nouvelle non datée
BASELINE = {
    "schema", "timezone", "cutoffs", "packets", "build", "ci", "reviews", "merge",
    "prevalidation", "backlog", "staging", "accounts", "paquet", "packet_tests",
    "file", "session", "auto_take", "projects", "prod_go_max_hours",
    "post_incident_bounds",
    "build.max_in_build", "ci.packet", "ci.incident_label", "ci.environment_red",
    "ci.faulty_lot", "reviews.families", "reviews.exclude_author_family",
    "reviews.distinct_families", "reviews.light_reviews",
    "reviews.paused_family_min_hours", "merge.named_fire", "merge.repeat_freeze",
    "merge.on_green_packet", "merge.post_merge_red", "backlog.lot_min_value",
    "staging.waiting_lots_min", "staging.before_cutoff_seconds",
    "staging.before_packet_seconds", "accounts.pace_multipliers",
    "accounts.underused_loss", "paquet.attente_mediane_s", "paquet.max_paquets",
    "packet_tests.unit_timeout_seconds", "packet_tests.parallel",
    "packet_tests.total_timeout_seconds", "packet_tests.contracts_timeout_seconds",
    "file.repos_part", "file.repos_s", "file.wake_mail_s",
    "auto_take.excluded_families", "auto_take.expire", "session.max_tokens",
    "session.max_tokens_by_harness", "session.by_role", "packets.cutoffs",
    "prevalidation.classes", "prevalidation.contracts", "prevalidation.hosts",
    "prevalidation.plan_script", "prevalidation.parts_script",
    "prevalidation.timeout_seconds", "projects.*.timezone", "projects.*.cutoffs",
    "projects.*.packets", "projects.*.build", "projects.*.ci",
    "projects.*.production", "projects.*.contract_selection",
    "projects.*.repair_policy", "projects.*.prevalidation",
}


class KeyTableTest(unittest.TestCase):
    def test_every_accepted_key_is_dated_or_baseline(self):
        # une clé ajoutée au lecteur sans version dans KEYS_SINCE casse ici
        self.assertEqual(mechanics.accepted_paths() - set(mechanics.KEYS_SINCE), BASELINE)
        self.assertLessEqual(set(mechanics.KEYS_SINCE), mechanics.accepted_paths())

    def test_required_version(self):
        self.assertIsNone(mechanics.required_version(MECHANICS))
        self.assertEqual(mechanics.required_version(DEPLOYED_ONLY), "2.29.0")
        self.assertEqual(mechanics.required_version(CATCHUP), "2.60.13")
        self.assertEqual(mechanics.unknown_to(CATCHUP, "2.57.2"),
                         ["deployed.staging_catchup_age_seconds"])
        self.assertEqual(mechanics.unknown_to(CATCHUP, "2.60.13"), [])
        override = MECHANICS.replace(
            "projects: {}\n", "projects:\n  demo:\n    chained_sublots: true\n")
        self.assertEqual(mechanics.unknown_to(override, "2.56.0"),
                         ["projects.*.chained_sublots"])
        # le document compile bien au lecteur courant
        mechanics.compile_document(CATCHUP)


class CheckFindingsTest(unittest.TestCase):
    def test_lagging_host_is_refused_by_name(self):
        out = canon_host_versions.findings(CATCHUP, {
            "ameesh-agents-1": ["2.65.1"], "pc-smichea": ["2.57.2"]})
        self.assertEqual([f.code for f in out], [canon_host_versions.CODE_BEHIND])
        self.assertEqual(out[0].severity, "error")
        self.assertIn("pc-smichea runs 2.57.2", out[0].message)
        self.assertIn(">= 2.60.13", out[0].message)
        self.assertIn("deployed.staging_catchup_age_seconds", out[0].message)
        self.assertNotIn("ameesh-agents-1", out[0].message)
        # la constatation ne bloque aucun agent de l'hôte en retard
        self.assertEqual(out[0].host, "")

    def test_all_hosts_current_is_accepted(self):
        self.assertEqual(canon_host_versions.findings(CATCHUP, {
            "ameesh-agents-1": ["2.65.1"], "pc-smichea": ["2.60.13"]}), [])

    def test_lowest_live_session_counts(self):
        behind, unknown = canon_host_versions.lagging(
            CATCHUP, {"pc-smichea": ["2.65.1", "2.57.2"]})
        self.assertEqual(behind, {"pc-smichea": ("2.57.2",
                                                 ["deployed.staging_catchup_age_seconds"])})
        self.assertEqual(unknown, [])

    def test_unknown_version_warns_without_refusing(self):
        out = canon_host_versions.findings(CATCHUP, {"h1": [], "h2": ["dev"]})
        self.assertEqual([(f.code, f.severity) for f in out],
                         [(canon_host_versions.CODE_UNKNOWN, "warning")])
        self.assertIn("h1, h2", out[0].message)

    def test_no_dated_key_or_no_registry_says_nothing(self):
        self.assertEqual(canon_host_versions.findings(MECHANICS, {"h": ["2.0.0"]}), [])
        self.assertEqual(canon_host_versions.findings(CATCHUP, None), [])


class HostVersionsTest(unittest.TestCase):
    def test_roster_versions(self):
        roster = {
            "enrolled": [{"host": "a"}, {"host": "b"}, {"host": "c"}],
            "sessions": [
                {"host": "a", "last_seen_ts": 10,
                 "active_sessions": [{"version": "2.65.1"}, {"version": "2.64.0"}]},
                {"host": "b", "last_seen_ts": 50, "active_sessions": [],
                 "ameesh_version": "2.57.2"},
                {"host": "gone", "last_seen_ts": 1, "ameesh_version": "1.0.0"}],
            "latest": [{"host": "b", "sampled_ts": 40, "ameesh_version": "2.58.0"}],
        }
        fake = SimpleNamespace(hosts=SimpleNamespace(roster=lambda: roster))
        with mock.patch("ameesh.storage.of", return_value=fake):
            self.assertEqual(canon_host_versions.host_versions(object()),
                             {"a": ["2.65.1", "2.64.0"], "b": ["2.57.2"], "c": []})


class CanonCheckHookTest(unittest.TestCase):
    def test_check_reads_the_canon_document(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "processus"))
            with open(os.path.join(root, mechanics.PATH), "w", encoding="utf-8") as fh:
                fh.write(CATCHUP)
            db = mock.Mock()
            with mock.patch("ameesh.db.connect", return_value=db), \
                    mock.patch.object(canon_host_versions, "host_versions",
                                      return_value={"pc-smichea": ["2.57.2"]}):
                out = canon_cli._host_version_findings(None, SimpleNamespace(root=root))
            db.close.assert_called_once()
        self.assertEqual([f.code for f in out], [canon_host_versions.CODE_BEHIND])


class FreezeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.base = self.commit(DEPLOYED_ONLY)
        self.head = self.commit(CATCHUP)

    def tearDown(self):
        self._tmp.cleanup()

    def git(self, *args) -> str:
        return subprocess.run(["git", "-C", self.root, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text: str) -> str:
        os.makedirs(os.path.join(self.root, "processus"), exist_ok=True)
        with open(os.path.join(self.root, mechanics.PATH), "w", encoding="utf-8") as fh:
            fh.write(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def refusal(self, versions, base=None, head=None):
        with mock.patch.object(canon_host_versions, "host_versions",
                               return_value=versions):
            return canon_host_versions.for_freeze(
                object(), self.root, base or self.base, head or self.head)

    def test_introduced_key_refused_naming_host(self):
        text = self.refusal({"pc-smichea": ["2.57.2"], "vm": ["2.65.1"]})
        self.assertIn("pc-smichea runs 2.57.2", text)
        self.assertIn(">= 2.60.13", text)

    def test_current_hosts_accepted(self):
        self.assertEqual(self.refusal({"pc-smichea": ["2.60.13"]}), "")

    def test_key_already_at_base_does_not_hold_the_lot(self):
        later = self.commit(CATCHUP.replace("9600", "7200"))
        self.assertEqual(self.refusal({"pc-smichea": ["2.57.2"]},
                                      base=self.head, head=later), "")

    def test_unreadable_registry_refuses_a_new_key(self):
        with mock.patch.object(canon_host_versions, "host_versions",
                               side_effect=RuntimeError("db down")):
            text = canon_host_versions.for_freeze(object(), self.root, self.base, self.head)
        self.assertIn("host versions unreadable (db down)", text)
        self.assertIn("deployed.staging_catchup_age_seconds (ameesh >= 2.60.13)", text)

    def test_unknown_host_version_refuses_a_new_key(self):
        text = self.refusal({"vm": ["2.65.1"], "pc-smichea": []})
        self.assertIn("version unknown for enrolled host(s) pc-smichea", text)
        self.assertNotIn("vm", text)

    def test_unknown_session_not_hidden_by_a_lagging_known_one(self):
        # ancienne clé (2.60.13) déjà à la base, nouvelle clé (2.55.0) : la
        # session 2.57.2 ne retient que l'ancienne, la session inconnue
        # ne prouve rien pour la nouvelle
        later = self.commit(CATCHUP.replace("projects: {}\n", """projects:
  nexlink:
    prod_request:
      time: "17:00"
      timezone: Asia/Manila
"""))
        text = self.refusal({"pc-smichea": ["2.57.2", "dev"]},
                            base=self.head, head=later)
        self.assertIn("version unknown for enrolled host(s) pc-smichea", text)
        self.assertNotIn("runs 2.57.2", text)
        behind, unknown = canon_host_versions.lagging(
            CATCHUP, {"pc-smichea": ["2.57.2", "dev"]})
        self.assertEqual(list(behind), ["pc-smichea"])
        self.assertEqual(unknown, ["pc-smichea"])

    def test_unknown_version_without_new_key_passes(self):
        later = self.commit(CATCHUP.replace("9600", "7200"))
        self.assertEqual(self.refusal({"pc-smichea": []}, base=self.head, head=later), "")

    def _gate(self, versions, revision):
        db = SimpleNamespace(cfg=None)
        with mock.patch("ameesh.lot_class._canon_lot", return_value=(True, "")), \
                mock.patch("ameesh.lot_class.canon_clones", return_value=()), \
                mock.patch("ameesh.canon_lowering._revision", **revision), \
                mock.patch.object(canon_host_versions, "host_versions",
                                  return_value=versions):
            freeze_gate._canon_host_versions(
                db, {"branch_target": "main"}, self.head, self.root)

    def test_unreadable_target_judges_every_dated_key(self):
        from ameesh.work import WorkError
        # sans base, la clé déjà posée compte comme introduite : refus
        with self.assertRaises(WorkError) as caught:
            self._gate({"pc-smichea": ["2.57.2"]},
                       {"side_effect": RuntimeError("no target")})
        self.assertIn("pc-smichea runs 2.57.2", str(caught.exception))
        # hôtes à jour : accepté
        self._gate({"pc-smichea": ["2.65.1"]}, {"side_effect": RuntimeError("no target")})

    def test_gate_raises_for_a_canon_lot(self):
        from ameesh.work import WorkError
        db = SimpleNamespace(cfg=None)
        with mock.patch("ameesh.lot_class._canon_lot", return_value=(True, "")), \
                mock.patch("ameesh.lot_class.canon_clones", return_value=()), \
                mock.patch("ameesh.canon_lowering._revision",
                           return_value=("main", self.base)), \
                mock.patch.object(canon_host_versions, "host_versions",
                                  return_value={"pc-smichea": ["2.57.2"]}):
            with self.assertRaises(WorkError) as caught:
                freeze_gate._canon_host_versions(
                    db, {"branch_target": "main"}, self.head, self.root)
        self.assertIn("canon-key-unknown-to-host", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

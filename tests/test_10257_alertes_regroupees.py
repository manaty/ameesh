# SPDX-License-Identifier: AGPL-3.0-only
"""#10257 : une alerte SLO par lot, niveau et destinataire ; aucune quand un
train figé porte déjà la fusion ; aucune à un destinataire en pause ; une
pause de compte forcé par compte ; le report du VM adapter fondu dans le
courrier « Staging actif »."""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import accounts, alert_briefs, exploitation, staging_deferred

SHA = "bd56d80e99e1" + "0" * 28


def _slo(lot, step, level, agent, value, *, project="ameesh", label=None):
    return {"type": "slo_breach", "lot": lot, "step": step,
            "step_label": label or step, "level": level, "agent": agent,
            "value": value, "threshold": 900, "project": project,
            "detail": "work item #%d: step `%s`" % (lot, step), "title": "t",
            "lot_state": "intake"}


class CoalesceTest(unittest.TestCase):
    def test_two_steps_same_lot_level_recipient_make_one_alert(self):
        """10/12 : #10232, `signal_assigned` et `intake_started` à « late by
        0 min » dans la même seconde, deux tours d'auditeur."""
        out = exploitation._coalesce_slo_steps([
            _slo(10232, "intake_started", 1, None, 10),
            _slo(10232, "signal_assigned", 1, None, 10),
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["step"], "signal_assigned")  # ordre du §9 à égalité
        self.assertEqual([a["step"] for a in out[0]["also_steps"]],
                         ["intake_started"])
        self.assertIn("same level also: step `intake_started`", out[0]["detail"])

    def test_the_most_overdue_step_leads_and_stays_stable(self):
        first = exploitation._coalesce_slo_steps([
            _slo(1, "signal_assigned", 1, None, 100),
            _slo(1, "intake_started", 1, None, 400)])
        later = exploitation._coalesce_slo_steps([
            _slo(1, "signal_assigned", 1, None, 700),
            _slo(1, "intake_started", 1, None, 1000)])
        self.assertEqual(first[0]["step"], "intake_started")
        self.assertEqual(exploitation.alert_key(first[0]),
                         exploitation.alert_key(later[0]))

    def test_distinct_levels_recipients_and_lots_stay_apart(self):
        alerts = [_slo(1, "green_verdict", 1, "rev", 10),
                  _slo(1, "build_quiet", 1, "author", 10),
                  _slo(1, "signal_assigned", 2, "author", 10),
                  _slo(2, "signal_assigned", 1, "author", 10),
                  {"type": "lot_unreadable", "lot": 3}]
        out = exploitation._coalesce_slo_steps(alerts)
        self.assertEqual(len(out), 5)
        self.assertEqual(out[-1]["type"], "lot_unreadable")

    def test_brief_names_the_folded_steps(self):
        alert = exploitation._coalesce_slo_steps([
            _slo(7, "signal_assigned", 1, None, 60, label="lot assigned"),
            _slo(7, "intake_started", 1, None, 60, label="lot started")])[0]
        text = alert_briefs._slo_breach(alert)
        self.assertEqual(text.count("SLO breach"), 1)
        self.assertIn("Same level also: step `lot started` late by", text)


class TrainCoverTest(unittest.TestCase):
    def test_a_stuck_train_carries_the_merge_wait_of_its_project(self):
        """10/12 22:42Z : #10207, #10211, #10219 (P1) alertés sur GO → fusion,
        train nexlink en promoting depuis 10:50Z, déjà alerté au pilote."""
        alerts = [
            {"type": "train_stuck", "project": "nexlink", "target": "nexlink:develop"},
            dict(_slo(10219, "verdict_merge", 1, "codex1", 0, project="nexlink"),
                 critical=True, merge_target="nexlink:develop"),
            _slo(10226, "green_verdict", 1, "codex1", 0, project="nexlink"),
            dict(_slo(10243, "verdict_merge", 1, "impl", 0, project="ameesh"),
                 merge_target="ameesh:main"),
        ]
        out = exploitation._slo_covered_by_train(alerts)
        self.assertEqual([(a["type"], a.get("lot")) for a in out],
                         [("train_stuck", None), ("slo_breach", 10226),
                          ("slo_breach", 10243)])

    def test_a_train_covers_only_its_target(self):
        """dev3 : une release P1 (cible `main`), une fusion de canon ou une
        cible illisible gardent l'alerte quand le train tient `develop`."""
        alerts = [
            {"type": "train_stuck", "project": "nexlink", "target": "nexlink:develop"},
            dict(_slo(10301, "verdict_merge", 3, "rel", 0, project="nexlink"),
                 critical=True, merge_target="nexlink:main"),
            dict(_slo(10302, "verdict_merge", 1, "impl", 0, project="nexlink"),
                 merge_target=None),
            _slo(10303, "verdict_merge", 1, "impl", 0, project="nexlink"),
        ]
        out = exploitation._slo_covered_by_train(alerts)
        self.assertEqual([a.get("lot") for a in out], [None, 10301, 10302, 10303])

    def test_merge_target_of_a_lot(self):
        cache = {}
        with mock.patch("ameesh.intake_neighbors.project_target",
                        return_value="origin/develop") as declared:
            self.assertEqual(exploitation._slo_merge_target(
                None, {"app": "nexlink", "branch_target": "main"}, None,
                cache=cache), "nexlink:main")
            self.assertEqual(exploitation._slo_merge_target(
                None, {"app": "nexlink"}, None, cache=cache), "nexlink:develop")
            self.assertEqual(exploitation._slo_merge_target(
                None, {"app": "nexlink"}, {"what": "merge"}, cache=cache),
                "nexlink:develop")
            self.assertIsNone(exploitation._slo_merge_target(
                None, {"app": "nexlink", "branch_target": "develop"},
                {"what": "merge", "canon": True}, cache=cache))
        self.assertEqual(declared.call_count, 1)
        with mock.patch("ameesh.intake_neighbors.project_target", return_value=""):
            self.assertIsNone(exploitation._slo_merge_target(
                None, {"app": "other"}, None, cache={}))

    def test_without_a_train_alert_nothing_changes(self):
        alerts = [_slo(1, "verdict_merge", 1, "a", 0)]
        self.assertIs(exploitation._slo_covered_by_train(alerts), alerts)


class PausedRecipientTest(unittest.TestCase):
    def test_a_blocked_agent_on_exhausted_credits_does_not_take_the_slo(self):
        row = {"name": "impl-11", "status": "blocked", "lease_live": True,
               "status_text": "provider_credits_exhausted: codex secondaire"}
        live, dead = alert_briefs._split_live(
            {"impl-11": "slo"}, {"impl-11": row}, set(), respect_pause=True)
        self.assertEqual(live, {})
        self.assertIn("provider_credits_exhausted", dead["impl-11"])

    def test_other_briefs_keep_their_rule(self):
        row = {"name": "impl-11", "status": "blocked", "lease_live": True,
               "status_text": "provider_credits_exhausted: codex secondaire"}
        live, _ = alert_briefs._split_live({"impl-11": "x"}, {"impl-11": row}, set())
        self.assertEqual(live, {"impl-11": "x"})


class ForcedAccountTest(unittest.TestCase):
    def test_a_forced_account_pause_names_its_account(self):
        """10/12 21:44-21:49Z : 5 agents codex sur `primaire` forcé, une
        alerte par agent faute de compte lu."""
        for text in ("account primaire forced (ameesh accounts use): plan codex "
                     "codex-10080min: 76% used",
                     "critical agent: account primaire forced (ameesh accounts "
                     "use): incomplete Codex account reading"):
            self.assertEqual(accounts.pause_account(text), "primaire")
        self.assertEqual(accounts.pause_account(
            "pause (account secondaire, five_hour 77 %) until 08:30"), "secondaire")
        self.assertIsNone(accounts.pause_account(
            "forced account p: authentication failing on this host"))

    def test_two_agents_of_a_forced_account_share_one_key(self):
        keys = {exploitation.alert_key({
            "type": "budget_pause_long", "agent": name, "host": host,
            "harness": "codex", "account": accounts.pause_account(
                "account primaire forced (ameesh accounts use): x")})
            for name, host in (("codex1", "h1"), ("impl-11", "h3"))}
        self.assertEqual(len(keys), 1)


class VmAdapterCoveredTest(unittest.TestCase):
    def _covered(self, row, message_id=42):
        mailbox = types.SimpleNamespace(get=mock.Mock(return_value=row))
        with mock.patch("ameesh.mail.staging_emission",
                        return_value=message_id) as emission, \
             mock.patch("ameesh.storage.of",
                        return_value=types.SimpleNamespace(mailbox=mailbox)):
            result = staging_deferred.vm_adapter_covered(object(), SHA, "auditeur")
        return result, emission

    def test_the_actif_courier_with_the_deferral_covers_the_alert(self):
        result, emission = self._covered(
            {"payload": {"staging_actif": {"vm_adapter": "reporte"}}})
        self.assertTrue(result)
        self.assertEqual(emission.call_args.args[3], "%s:auditeur" % SHA[:12])

    def test_a_caught_up_adapter_in_the_courier_does_not_cover(self):
        result, _ = self._covered(
            {"payload": {"staging_actif": {"vm_adapter": "rattrape"}}})
        self.assertFalse(result)

    def test_a_courier_before_the_field_is_read_on_its_line(self):
        result, _ = self._covered(
            {"payload": {"staging_actif": {}},
             "body": "Staging actif ...\n- VM adapter : REPORTE — runtime x"})
        self.assertTrue(result)

    def test_no_courier_or_unreadable_keeps_the_alert(self):
        self.assertFalse(self._covered({}, message_id=None)[0])
        with mock.patch("ameesh.mail.staging_emission", side_effect=RuntimeError):
            self.assertFalse(staging_deferred.vm_adapter_covered(object(), SHA, "a"))


if __name__ == "__main__":
    unittest.main()

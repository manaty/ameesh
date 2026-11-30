# SPDX-License-Identifier: AGPL-3.0-only
"""#9604 : contrôles après le COMMIT d'une restauration de la base centrale.

Le témoin reprend le registre réel du dump de 03:38:05Z (R3, #9565) et l'état
d'après COMMIT : toutes les lignes du dump sont arrêtées sauf `bureau` (c'est
ce que R3 a fait), les baux sont vides, les jalons terminaux de la fenêtre
manquent et `veille` est arrêtée. Les cinq contrôles doivent le dire.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import pathlib
import tempfile
import types
import unittest

from ameesh import after_restore as ar

REPO = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests/fixtures/9604_registre_avant.json"


def epoch(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def before_rows() -> list[dict]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [
        {"name": row["name"], "status": row["status"], "mode": row["mode"],
         "host": row["host"]}
        for row in data["rows"]
    ]


def witness_agents(before: list[dict]) -> list[dict]:
    """L'état de 02:15Z : chaque ligne du dump remise à stopped (sauf bureau)."""
    rows = []
    for prior in before:
        name = prior["name"]
        stopped = name != "bureau"
        placed = bool(prior.get("lease")) or name in {
            "mty-amh-impl-13", "mty-amh-impl-18", "mty-nxl-rel-01"}
        rows.append({
            "name": name, "host": prior["host"],
            "status": "stopped" if stopped else "idle", "mode": prior["mode"],
            "placement_ref": "home:placements/%s.md@sha" % name if placed else None,
            "placement_ok": True if placed else None,
            "retired": False,
            # R3 a vidé les baux de toutes les lignes.
            "lease_owner": None, "lease_ts": None,
            "seen_ts": epoch("2026-11-29T17:30:00Z"),
            "runner_seen_host": prior["host"],
            "stop_reason": "manuel" if stopped else None,
            "status_text": ("restauré lot #2 : ligne du dump 03:38Z, arrêtée"
                            if stopped else None),
            "responsible": "human:smichea" if prior["mode"] == "externe" else None,
            "created_by": None,
        })
    return rows


def fast(name: str, host: str, *, status: str = "idle", lease: bool = True,
         seen: str = "2026-11-30T15:59:30Z") -> dict:
    return {
        "name": name, "host": host, "status": status, "mode": "execute",
        "placement_ref": "home:placements/%s.md@sha" % name, "placement_ok": True,
        "retired": False,
        "lease_owner": "runner-%s@%s" % (name, host) if lease else None,
        "lease_ts": epoch("2026-11-30T16:05:00Z") if lease else None,
        "seen_ts": epoch(seen), "runner_seen_host": host,
        "stop_reason": None, "status_text": None,
        "responsible": None, "created_by": None,
    }


class RunnerCheckTest(unittest.TestCase):
    def test_live_runner_and_lease_is_green(self):
        check = ar.check_runners([fast("a", "h1")], None, epoch("2026-11-30T16:00:00Z"), 120)
        self.assertEqual(check.state, "ok")

    def test_missing_lease_is_a_defect(self):
        check = ar.check_runners(
            [fast("mty-amh-impl-13", "ameesh-agents-3", lease=False)],
            None, epoch("2026-11-30T16:00:00Z"), 120)
        self.assertEqual(check.state, "fail")
        self.assertIn("mty-amh-impl-13", "\n".join(check.details))
        self.assertIn("no lease", "\n".join(check.details))

    def test_expired_lease_and_stale_runner_are_defects(self):
        row = fast("a", "h1")
        row["lease_ts"] = epoch("2026-11-30T15:00:00Z")
        row["seen_ts"] = epoch("2026-11-30T14:00:00Z")
        check = ar.check_runners([row], None, epoch("2026-11-30T16:00:00Z"), 120)
        self.assertEqual(check.state, "fail")
        text = "\n".join(check.details)
        self.assertIn("lease expired", text)
        self.assertIn("not seen", text)

    def test_lease_on_another_host_is_a_defect(self):
        row = fast("a", "h1")
        row["lease_owner"] = "runner-a@h2"
        check = ar.check_runners([row], None, epoch("2026-11-30T16:00:00Z"), 120)
        self.assertEqual(check.state, "fail")
        self.assertIn("another host", "\n".join(check.details))

    def test_deliberate_stop_without_before_is_not_a_runner_defect(self):
        check = ar.check_runners(
            [fast("a", "h1", status="stopped", lease=False)],
            None, epoch("2026-11-30T16:00:00Z"), 120)
        self.assertEqual(check.state, "ok")


class RegistryCheckTest(unittest.TestCase):
    def test_restore_stopped_row_alive_before_is_a_defect(self):
        before = [{"name": "veille", "status": "idle", "mode": "externe"}]
        agents = [{"name": "veille", "host": "pc-smichea", "status": "stopped",
                   "mode": "externe", "stop_reason": "manuel",
                   "status_text": "restauré lot #2 : arrêtée", "retired": False,
                   "responsible": None, "created_by": None}]
        check = ar.check_registry(agents, before, "schema x", "", {"smichea"})
        self.assertEqual(check.state, "fail")
        self.assertIn("veille", "\n".join(check.details))
        self.assertIn("was idle before", "\n".join(check.details))

    def test_row_already_stopped_before_is_green(self):
        before = [{"name": "smichea", "status": "stopped", "mode": "externe"}]
        agents = [{"name": "smichea", "host": "pc-smichea", "status": "stopped",
                   "mode": "externe", "stop_reason": "manuel",
                   "status_text": "restauré lot #2 : arrêtée", "retired": False,
                   "responsible": None, "created_by": None}]
        check = ar.check_registry(agents, before, "schema x", "", {"smichea"})
        self.assertEqual(check.state, "ok")

    def test_missing_identity_alive_before_is_a_defect(self):
        before = [{"name": "bureau", "status": "idle", "mode": "externe"}]
        check = ar.check_registry([], before, "schema x", "", set())
        self.assertEqual(check.state, "fail")
        self.assertIn("missing from the restored registry",
                      "\n".join(check.details))

    def test_without_before_a_system_identity_is_a_defect(self):
        agents = [{"name": "veille", "host": "pc-smichea", "status": "stopped",
                   "mode": "externe", "stop_reason": "manuel",
                   "status_text": "restauré lot #2 : arrêtée", "retired": False,
                   "responsible": None, "created_by": None}]
        check = ar.check_registry(agents, None, "", "", {"smichea"})
        self.assertEqual(check.state, "fail")
        self.assertIn("no before registry", "\n".join(check.details))

    def test_human_avatar_read_from_canon_is_a_human_identity(self):
        # #7634 : l'avatar d'un humain se reconnaît à sa fiche, pas à son nom.
        agents = [{"name": "desk-owner", "host": "pc-smichea",
                   "status": "stopped", "mode": "execute",
                   "stop_reason": "manuel",
                   "status_text": "restauré lot #2 : arrêtée", "retired": False,
                   "responsible": None, "created_by": None}]
        check = ar.check_registry(agents, None, "", "", set(), {"desk-owner"})
        self.assertEqual(check.state, "fail")
        self.assertIn("system/human identity", "\n".join(check.details))

    def test_external_identity_is_human_without_being_named(self):
        # La ligne réelle du registre d'avant (fixture R3) est `mode=externe`.
        row = {"name": "bureau", "host": "pc-smichea", "status": "stopped",
               "mode": "externe", "stop_reason": "manuel",
               "status_text": "restauré lot #2 : arrêtée", "retired": False,
               "responsible": None, "created_by": None}
        self.assertTrue(ar._system_or_human(row, set()))

    def test_unreadable_before_is_non_conclusive(self):
        agents = [{"name": "a", "host": "h", "status": "stopped", "mode": "execute",
                   "stop_reason": "manuel", "status_text": "restauré", "retired": False}]
        check = ar.check_registry(agents, None, "schema x", "permission denied", set())
        self.assertEqual(check.state, "unreadable")


class MilestoneCheckTest(unittest.TestCase):
    NOW = epoch("2026-11-30T16:00:00Z")
    SINCE = epoch("2026-11-29T03:38:00Z")

    def lot(self, ident=8524):
        return {"id": ident, "title": "lot restauré", "state": "delivered",
                "journal_state": "delivered", "branch": "",
                "source": "restauration-lot2",
                "updated_ts": epoch("2026-11-29T10:49:47Z"),
                "event_ts": epoch("2026-11-30T02:12:49Z")}

    def test_missing_terminal_after_freeze_is_a_defect(self):
        milestones = [{"work_item_id": 8524, "kind": "frozen",
                       "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "x",
                       "note": "restauré lot #2 depuis un courrier de désignation"}]
        check = ar.check_milestones([self.lot()], milestones, [], self.SINCE)
        self.assertEqual(check.state, "fail")
        self.assertIn("#8524", "\n".join(check.details))

    def test_reposed_terminal_is_green_and_lost_verdict_is_a_warning(self):
        milestones = [
            {"work_item_id": 8524, "kind": "frozen",
             "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "x",
             "note": "restauré lot #2 depuis un courrier de désignation"},
            {"work_item_id": 8524, "kind": "merged",
             "at_ts": epoch("2026-11-29T08:03:09Z"), "actor": "restauration",
             "note": "#9587 : jalon reposé sur preuve"},
        ]
        check = ar.check_milestones([self.lot()], milestones, [], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no proven quorum", "\n".join(check.details))

    def test_validated_event_is_quorum_proof(self):
        milestones = [
            {"work_item_id": 8524, "kind": "frozen",
             "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "x",
             "note": "restauré lot #2 depuis un courrier de désignation"},
            {"work_item_id": 8524, "kind": "merged",
             "at_ts": epoch("2026-11-29T08:03:09Z"), "actor": "restauration",
             "note": "#9587 : jalon reposé sur preuve"},
        ]
        events = [{"work_item_id": 8524, "state": "validated",
                   "created_ts": epoch("2026-11-29T07:00:00Z"), "note": ""}]
        check = ar.check_milestones([self.lot()], milestones, events, self.SINCE)
        self.assertEqual(check.state, "ok")

    def test_old_lot_outside_the_window_is_ignored(self):
        old = dict(self.lot(8153), updated_ts=epoch("2026-11-23T14:04:21Z"),
                   event_ts=epoch("2026-11-23T14:04:21Z"))
        check = ar.check_milestones([old], [], [], self.SINCE)
        self.assertEqual(check.state, "ok")


class WatchCheckTest(unittest.TestCase):
    NOW = epoch("2026-11-30T16:00:00Z")

    def test_stopped_sender_is_a_defect(self):
        agents = [{"name": "veille", "status": "stopped", "mode": "externe"}]
        check = ar.check_watches([], agents, self.NOW)
        self.assertEqual(check.state, "fail")
        self.assertIn("veille", check.summary)

    def test_silent_watch_is_a_defect(self):
        agents = [{"name": "veille", "status": "idle", "mode": "externe"},
                  {"name": "orchestrateur", "status": "idle", "mode": "execute"}]
        watches = [{"agent": "orchestrateur", "every_s": 1800, "host": "h",
                    "enabled_ts": epoch("2026-10-24T11:22:09Z"),
                    "fired_ts": epoch("2026-11-30T02:10:00Z"),
                    "sent_ts": epoch("2026-11-30T02:10:00Z")}]
        check = ar.check_watches(watches, agents, self.NOW)
        self.assertEqual(check.state, "fail")
        self.assertIn("nothing for", "\n".join(check.details))

    def test_recent_watch_is_green(self):
        agents = [{"name": "veille", "status": "idle", "mode": "externe"},
                  {"name": "orchestrateur", "status": "idle", "mode": "execute"}]
        watches = [{"agent": "orchestrateur", "every_s": 1800, "host": "h",
                    "enabled_ts": epoch("2026-10-24T11:22:09Z"),
                    "fired_ts": epoch("2026-11-30T15:55:00Z"),
                    "sent_ts": epoch("2026-11-30T15:55:00Z")}]
        check = ar.check_watches(watches, agents, self.NOW)
        self.assertEqual(check.state, "ok")

    def test_stopped_agent_watch_is_expected_silence(self):
        agents = [{"name": "veille", "status": "idle", "mode": "externe"},
                  {"name": "dev6", "status": "stopped", "mode": "execute"}]
        watches = [{"agent": "dev6", "every_s": 1800, "host": "h",
                    "enabled_ts": epoch("2026-10-24T11:22:09Z"),
                    "fired_ts": epoch("2026-11-30T02:10:00Z"), "sent_ts": None}]
        check = ar.check_watches(watches, agents, self.NOW)
        self.assertEqual(check.state, "ok")


class SequenceCheckTest(unittest.TestCase):
    def sequence(self, **overrides):
        row = {"sequence_name": "agent_mailbox_id_seq", "table_name": "agent_mailbox",
               "column_name": "id", "last_value": 240114,
               "public_max": 239121, "before_max": 239158}
        row.update(overrides)
        return row

    def test_below_restored_max_is_a_defect(self):
        check = ar.check_sequences([self.sequence(last_value=10)], (), "installed", "")
        self.assertEqual(check.state, "fail")
        self.assertIn("below", "\n".join(check.details))

    def test_below_post_incident_max_is_a_defect(self):
        check = ar.check_sequences([self.sequence(last_value=239130)], (), "installed", "")
        self.assertEqual(check.state, "fail")
        self.assertIn("post-incident", "\n".join(check.details))

    def test_post_incident_ids_without_bound_is_a_defect(self):
        check = ar.check_sequences([self.sequence()], (), "absent",
                                   "post-incident reference bound (#9568) is not installed")
        self.assertEqual(check.state, "fail")
        self.assertIn("#9568", "\n".join([check.summary, *check.details]))

    def test_no_post_incident_rows_needs_no_bound(self):
        check = ar.check_sequences(
            [self.sequence(last_value=239121, before_max=239121)], (), "absent",
            "no declared post-incident bound")
        self.assertEqual(check.state, "ok")

    def test_declared_mail_range_is_never_reused(self):
        interval = types.SimpleNamespace(
            event_first=887757, event_last=None, lots=(1, 2, 3, 4),
            mail_ranges=((238122, 239158),), decisions=(20,))
        check = ar.check_sequences([self.sequence(last_value=238130)], (interval,),
                                   "installed", "")
        self.assertEqual(check.state, "fail")
        self.assertIn("mail range", "\n".join(check.details))


class WitnessTest(unittest.TestCase):
    """Le témoin : l'état de 02:15Z doit signaler les quatre défauts de R3."""

    NOW = epoch("2026-11-30T16:00:00Z")
    SINCE = epoch("2026-11-29T03:38:00Z")

    def setUp(self):
        self.before = before_rows()
        self.agents = witness_agents(self.before)
        self.watches = [{"agent": "orchestrateur", "every_s": 1800,
                         "host": "ameesh-agents-1",
                         "enabled_ts": epoch("2026-10-24T11:22:09Z"),
                         "fired_ts": epoch("2026-11-30T02:10:00Z"),
                         "sent_ts": epoch("2026-11-30T02:10:00Z")}]
        self.lots = [
            {"id": 8524, "title": "Attente d'empreinte", "state": "delivered",
             "journal_state": "delivered", "branch": "", "source": "restauration-lot2",
             "updated_ts": epoch("2026-11-29T10:49:47Z"),
             "event_ts": epoch("2026-11-30T02:12:49Z")},
            {"id": 8525, "title": "Composeur horaire", "state": "delivered",
             "journal_state": "delivered", "branch": "", "source": "restauration-lot2",
             "updated_ts": epoch("2026-11-29T08:03:20Z"),
             "event_ts": epoch("2026-11-30T02:12:49Z")},
        ]
        self.milestones = [
            {"work_item_id": 8524, "kind": "frozen",
             "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "mty-amh-impl-03",
             "note": "restauré lot #2 depuis un courrier de désignation au gel"},
            {"work_item_id": 8525, "kind": "frozen",
             "at_ts": epoch("2026-11-29T04:41:14Z"), "actor": "mty-amh-docs-01",
             "note": "restauré lot #2 depuis un courrier de désignation au gel"},
        ]
        self.sequences = [
            {"sequence_name": "agent_mailbox_id_seq", "table_name": "agent_mailbox",
             "column_name": "id", "last_value": 240114,
             "public_max": 239121, "before_max": 239158},
            {"sequence_name": "work_items_id_seq", "table_name": "work_items",
             "column_name": "id", "last_value": 9563,
             "public_max": 8563, "before_max": 4},
        ]

    def test_witness_signals_the_four_defects(self):
        checks = ar.evaluate(
            agents=self.agents, before=self.before, before_source="fixture",
            before_error="", owners={"smichea"}, lots=self.lots,
            milestones=self.milestones, events=[], watches=self.watches,
            sequences=self.sequences, intervals=(), bound_state="absent",
            bound_reason="post-incident reference bound (#9568) is not installed",
            now=self.NOW, since=self.SINCE, liveness_s=120)
        by_id = {check.id: check for check in checks}
        # 1) runners morts, dont les trois agents d'AG3 du constat.
        self.assertEqual(by_id["a"].state, "fail")
        runners = "\n".join(by_id["a"].details)
        for name in ("mty-amh-impl-13", "mty-amh-impl-18", "mty-nxl-rel-01"):
            self.assertIn(name, runners)
        # 2) jalons terminaux perdus.
        self.assertEqual(by_id["c"].state, "fail")
        self.assertIn("#8524", "\n".join(by_id["c"].details))
        # 3) registre : veille et les identités vivantes avant, arrêtées.
        self.assertEqual(by_id["b"].state, "fail")
        registry = "\n".join(by_id["b"].details)
        self.assertIn("veille", registry)
        self.assertIn("chat-smichea", registry)
        # 3 bis) veilles : le sender est arrêté, la veille de l'orchestrateur
        # n'émet plus.
        self.assertEqual(by_id["d"].state, "fail")
        self.assertIn("veille", by_id["d"].summary)
        # 4) ids post-incident sans borne : la séquence est au-dessus, mais
        # les lignes d'après 17:27Z ne peuvent pas être marquées.
        self.assertEqual(by_id["e"].state, "fail")
        self.assertIn("#9568", "\n".join([by_id["e"].summary, *by_id["e"].details]))

    def test_report_verdict_and_format(self):
        def read(cfg, db, **kwargs):
            checks = ar.evaluate(
                agents=self.agents, before=self.before, before_source="fixture",
                before_error="", owners={"smichea"}, lots=self.lots,
                milestones=self.milestones, events=[], watches=self.watches,
                sequences=self.sequences, intervals=(), bound_state="absent",
                bound_reason="post-incident reference bound (#9568) is not installed",
                now=self.NOW, since=self.SINCE, liveness_s=120)
            return {"schema": ar.SCHEMA, "verdict": "fail", "database": "db",
                    "now": "n", "since": "s", "before": {"source": "fixture",
                                                        "rows": 57},
                    "post_incident_bound": {"state": "absent", "reason": None},
                    "checks": [check.to_dict() for check in checks],
                    "defects": sum(1 for c in checks if c.state == "fail"),
                    "warnings": sum(1 for c in checks if c.state == "warn"),
                    "unreadable": sum(1 for c in checks if c.state == "unreadable")}
        text = "\n".join(ar.format_report(read(None, None)))
        self.assertIn("FAIL", text)
        self.assertIn("(a)", text)
        self.assertIn("(e)", text)
        self.assertIn("before registry: fixture", text)

    def test_green_state(self):
        agents = [fast("mty-amh-impl-13", "ameesh-agents-3"),
                  {"name": "veille", "host": "pc-smichea", "status": "idle",
                   "mode": "externe", "retired": False, "placement_ref": None,
                   "placement_ok": None, "lease_owner": None, "lease_ts": None,
                   "seen_ts": None, "runner_seen_host": None, "stop_reason": None,
                   "status_text": None, "responsible": None, "created_by": None}]
        watches = [{"agent": "mty-amh-impl-13", "every_s": 1800, "host": "h",
                    "enabled_ts": epoch("2026-10-24T11:22:09Z"),
                    "fired_ts": epoch("2026-11-30T15:55:00Z"),
                    "sent_ts": epoch("2026-11-30T15:55:00Z")}]
        sha = "c" * 40
        milestones = [
            {"id": 1, "work_item_id": 8524, "kind": "frozen", "sha": sha,
             "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "x", "note": "gel"},
            {"id": 2, "work_item_id": 8524, "kind": "merged", "sha": sha,
             "at_ts": epoch("2026-11-29T08:03:09Z"), "actor": "restauration",
             "note": "reposé"},
            {"id": 3, "work_item_id": 8524, "kind": "verdict", "sha": sha,
             "at_ts": epoch("2026-11-29T07:00:00Z"), "actor": "reviewer",
             "verdict": "ok", "note": "ok"},
        ]
        payload = {"required": 1,
                   "reviewers": [{"name": "reviewer", "family": "codex"}],
                   "authors": [{"name": "x", "family": "deepseek"}]}
        events = [{"work_item_id": 8524, "state": "qa",
                   "created_ts": epoch("2026-11-29T04:31:00Z"),
                   "actor": "ameesh",
                   "note": "review-designation:8524:1: " + json.dumps(payload)}]
        checks = ar.evaluate(
            agents=agents, before=[{"name": "mty-amh-impl-13", "status": "idle",
                                    "mode": "execute"}], before_source="fixture",
            before_error="", owners=set(), lots=[{
                "id": 8524, "title": "lot", "state": "delivered",
                "journal_state": "delivered", "branch": "",
                "source": "restauration-lot2",
                "updated_ts": epoch("2026-11-29T08:03:20Z"),
                "event_ts": epoch("2026-11-29T08:03:20Z")}],
            milestones=milestones, events=events, watches=watches,
            sequences=[{"sequence_name": "work_items_id_seq",
                        "table_name": "work_items", "column_name": "id",
                        "last_value": 10000, "public_max": 9000, "before_max": 4}],
            intervals=(), bound_state="absent", bound_reason="", now=self.NOW,
            since=self.SINCE, liveness_s=120)
        self.assertEqual([c.state for c in checks], ["ok"] * 5)


class ArgumentTest(unittest.TestCase):
    def test_invalid_now_is_refused(self):
        with self.assertRaises(Exception):
            ar._stamp("hier", field="--now")

    def test_naive_stamp_is_utc(self):
        self.assertEqual(ar._stamp("2026-11-30T16:00:00"), epoch("2026-11-30T16:00:00Z"))

    def test_report_schema_is_stable(self):
        self.assertEqual(ar.SCHEMA, "ameesh-after-restore/1")


if __name__ == "__main__":
    unittest.main()


class RunnerPhaseTest(unittest.TestCase):
    """Le contrôle (a) est différé avant relance, vivant après (#9604, B1)."""

    NOW = epoch("2026-11-30T16:00:00Z")

    def test_pre_restart_defers_liveness(self):
        row = fast("a", "h1", lease=False)
        row["seen_ts"] = None
        check = ar.check_runners([row], None, self.NOW, 120, live=False)
        self.assertEqual(check.state, "ok")
        self.assertIn("after restart", check.summary)

    def test_pre_restart_requires_a_host(self):
        check = ar.check_runners([fast("a", "")], None, self.NOW, 120, live=False)
        self.assertEqual(check.state, "fail")
        self.assertIn("no host", "\n".join(check.details))

    def test_post_restart_still_requires_a_live_runner(self):
        row = fast("a", "h1", lease=False)
        row["seen_ts"] = None
        check = ar.check_runners([row], None, self.NOW, 120, live=True)
        self.assertEqual(check.state, "fail")
        self.assertIn("no lease", "\n".join(check.details))


class SequenceFloorTest(unittest.TestCase):
    """Sans maxima d'avant prouvés, (e) ne conclut pas (#9604, B1)."""

    def sequence(self, **overrides):
        row = {"sequence_name": "agent_mailbox_id_seq", "table_name": "agent_mailbox",
               "column_name": "id", "last_value": 240114,
               "public_max": 239121, "before_max": 239121}
        row.update(overrides)
        return row

    def test_absent_floors_are_non_conclusive(self):
        check = ar.check_sequences([self.sequence()], (), "installed", "",
                                   "absent", "no before export")
        self.assertEqual(check.state, "unreadable")
        self.assertIn("before maxima unproven", check.summary)

    def test_partial_floors_are_non_conclusive(self):
        check = ar.check_sequences([self.sequence()], (), "installed", "",
                                   "partial", "before schema lacks work_items")
        self.assertEqual(check.state, "unreadable")
        self.assertIn("partial", check.summary)

    def test_unreadable_bound_is_non_conclusive(self):
        check = ar.check_sequences([self.sequence()], (), "unreadable",
                                   "permission denied", "proven", "")
        self.assertEqual(check.state, "unreadable")
        self.assertIn("bound unreadable", check.summary)

    def test_a_floor_violation_still_fails_without_floors(self):
        check = ar.check_sequences([self.sequence(last_value=10)], (), "installed", "",
                                   "absent", "no before export")
        self.assertEqual(check.state, "fail")

    def test_before_file_carries_sequence_maxima(self):
        payload = {"rows": [{"name": "veille", "status": "idle"}],
                   "sequences": [{"table_name": "agent_mailbox",
                                  "column_name": "id", "max": 239158}]}
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "avant.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            rows, maxima = ar._read_before_file(str(path))
        self.assertEqual(rows[0]["name"], "veille")
        self.assertEqual(maxima, {"agent_mailbox#id": 239158})

    def test_an_incomplete_export_is_not_a_proof(self):
        rows = [{"table_name": "agent_mailbox", "column_name": "id"},
                {"table_name": "work_items", "column_name": "id"}]
        self.assertEqual(ar._missing_bindings(rows, {}),
                         ["agent_mailbox#id", "work_items#id"])
        self.assertEqual(ar._missing_bindings(
            rows, {"agent_mailbox#id": 12}), ["work_items#id"])
        self.assertEqual(ar._missing_bindings(
            rows, {"agent_mailbox#id": 12, "work_items#id": 9}), [])

    def test_a_registry_only_export_has_no_maxima(self):
        payload = [{"name": "veille", "status": "idle"}]
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "avant.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            _rows, maxima = ar._read_before_file(str(path))
        self.assertIsNone(maxima)


class QuorumCheckTest(unittest.TestCase):
    """Les verdicts perdus se voient sans marque de restauration (#9604, B2)."""

    NOW = epoch("2026-11-30T16:00:00Z")
    SINCE = epoch("2026-11-29T03:38:00Z")
    FREEZE_SHA = "a" * 40

    def lot(self, *, source="equipe", branch=""):
        return {"id": 8600, "title": "lot livré", "state": "delivered",
                "journal_state": "delivered", "branch": branch, "source": source,
                "updated_ts": epoch("2026-11-29T10:49:47Z"),
                "event_ts": epoch("2026-11-30T02:12:49Z")}

    def freeze(self):
        return {"id": 7, "work_item_id": 8600, "kind": "frozen",
                "sha": self.FREEZE_SHA,
                "at_ts": epoch("2026-11-29T04:30:54Z"), "actor": "x", "note": "gel"}

    def merged(self):
        return {"id": 8, "work_item_id": 8600, "kind": "merged",
                "sha": self.FREEZE_SHA,
                "at_ts": epoch("2026-11-29T08:03:09Z"), "actor": "pilote",
                "note": "fusion"}

    def verdict(self, actor="relecteur", verdict="ok", sha=None):
        return {"id": 9, "work_item_id": 8600, "kind": "verdict",
                "sha": self.FREEZE_SHA if sha is None else sha,
                "at_ts": epoch("2026-11-29T07:00:00Z"), "actor": actor,
                "verdict": verdict, "note": "avis"}

    def designation(self, required, seats, freeze_id=7, authors=True):
        payload = {"state": "designated", "required": required,
                   "reviewers": [{"name": name, "family": family}
                                 for name, family in seats]}
        if authors:
            payload["authors"] = [{"name": "dev", "family": "deepseek"}]
        return {"id": 10, "work_item_id": 8600, "state": "qa",
                "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                "note": "review-designation:8600:%d: %s"
                        % (freeze_id, json.dumps(payload))}

    def test_lost_verdict_without_a_restore_mark_is_warned(self):
        check = ar.check_milestones([self.lot()], [self.freeze(), self.merged()],
                                    [], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no proven quorum", "\n".join(check.details))

    def test_no_freeze_milestone_is_warned(self):
        check = ar.check_milestones([self.lot()], [self.merged()], [], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no freeze milestone", "\n".join(check.details))

    def test_the_designation_required_count_is_the_quorum(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [self.designation(2, [("a", "codex"), ("b", "claude")])], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("1 designated seat(s) covered, 2 required",
                      "\n".join(check.details))

    def test_two_distinct_verdicts_reach_the_quorum(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a"),
                           self.verdict("b")],
            [self.designation(2, [("a", "codex"), ("b", "claude")])], self.SINCE)
        self.assertEqual(check.state, "ok")

    def test_a_blocked_verdict_does_not_prove_the_quorum(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(),
                           self.verdict("a", verdict="blocked")],
            [self.designation(1, [("a", "codex")])], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no ok verdict on the frozen head", "\n".join(check.details))

    def test_a_verdict_on_another_head_does_not_prove_the_quorum(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(),
                           self.verdict("a", sha="b" * 40)],
            [self.designation(1, [("a", "codex")])], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no ok verdict on the frozen head", "\n".join(check.details))

    def test_a_known_reviewer_family_does_not_prove_a_missing_designation(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")], [],
            self.SINCE, {"a": "codex"})
        self.assertEqual(check.state, "warn")
        self.assertIn("no designation mark", "\n".join(check.details))

    def test_an_empty_designation_is_not_no_review(self):
        event = {"id": 12, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                 "note": "review-designation:8600:7: "
                         + json.dumps({"reviewers": []})}
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged()], [event], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no proven quorum", "\n".join(check.details))

    def test_two_reviews_need_two_families_other_than_the_author(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a"),
                           self.verdict("b")],
            [self.designation(2, [("a", "deepseek"), ("b", "codex")])],
            self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("1 designated seat(s) covered, 2 required",
                      "\n".join(check.details))

    def test_a_reviewer_from_the_author_family_alone_is_not_enough(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [self.designation(1, [("a", "deepseek")])], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("no reviewer family other than the author family",
                      "\n".join(check.details))

    def test_a_missing_author_family_is_not_proven(self):
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [self.designation(1, [("a", "codex")], authors=False)], self.SINCE)
        self.assertEqual(check.state, "warn")
        self.assertIn("author family unknown", "\n".join(check.details))

    def test_a_manual_designation_does_not_prove_the_seats(self):
        event = {"id": 13, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "pilote",
                 "note": "review-designation-manual:8600:7: sieges a la main"}
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [event], self.SINCE, {"x": "deepseek", "a": "codex"})
        self.assertEqual(check.state, "warn")
        self.assertIn("incomplete designation", "\n".join(check.details))

    def test_an_unreadable_designation_is_not_a_proof(self):
        event = {"id": 14, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                 "note": "review-designation:8600:7: {pas du json}"}
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [event], self.SINCE, {"x": "deepseek", "a": "codex"})
        self.assertEqual(check.state, "warn")
        self.assertIn("incomplete designation", "\n".join(check.details))

    def test_a_positive_required_without_seats_is_incomplete(self):
        event = {"id": 15, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                 "note": "review-designation:8600:7: "
                         + json.dumps({"required": 1, "reviewers": [],
                                       "authors": [{"family": "deepseek"}]})}
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [event], self.SINCE, {"x": "deepseek", "a": "codex"})
        self.assertEqual(check.state, "warn")
        self.assertIn("designation without seats", "\n".join(check.details))

    def test_a_missing_required_with_seats_is_incomplete(self):
        event = {"id": 16, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                 "note": "review-designation:8600:7: "
                         + json.dumps({"reviewers": [{"name": "a",
                                                      "family": "codex"}],
                                       "authors": [{"family": "deepseek"}]})}
        check = ar.check_milestones(
            [self.lot()], [self.freeze(), self.merged(), self.verdict("a")],
            [event], self.SINCE, {"x": "deepseek", "a": "codex"})
        self.assertEqual(check.state, "warn")
        self.assertIn("designation without required", "\n".join(check.details))

    def test_a_review_not_required_mark_closes_the_check(self):
        event = {"id": 11, "work_item_id": 8600, "state": "qa",
                 "created_ts": epoch("2026-11-29T04:31:00Z"), "actor": "ameesh",
                 "note": "review-designation-none:8600:7:"}
        check = ar.check_milestones([self.lot()], [self.freeze(), self.merged()],
                                    [event], self.SINCE)
        self.assertEqual(check.state, "ok")

    def test_a_packet_vehicle_without_freeze_is_exempt(self):
        check = ar.check_milestones(
            [self.lot(branch="integration/paquet-1")], [self.merged()], [],
            self.SINCE)
        self.assertEqual(check.state, "ok")

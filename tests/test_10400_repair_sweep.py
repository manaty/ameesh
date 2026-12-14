# SPDX-License-Identifier: AGPL-3.0-only
"""#10400 (étude #6308, U18/R7) — passe quotidienne A12 de l'auditeur.

Témoins demandés par le lot :

* une seule synthèse par fenêtre, même rejouée ou après une relève du bail ;
* reprise du curseur à la relève : la fenêtre suivante, jamais un doublon ;
* bail perdu : l'écriture de la synthèse est refusée, rien n'est déposé ;
* source défaillante : nommée dans la synthèse, ses compteurs restent
  inconnus (jamais zéro) et le constat est quand même écrit ;
* pagination bornée : un regroupement tronqué est déclaré `tronque` ;
* regroupement par clé de cause R2, type d'alerte en repli pour un N-1 ;
* aucune ouverture de lot automatique : la passe ne crée aucun `work_item`.

Le livrable est visible dans `ameesh repair-report` (A12).
"""
from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from ameesh import (pilot_gesture, registry, repair_report, repair_sweep,
                    role_timers)

from .support import PgTestCase

#: un minuit UTC complet, borne de fin des fenêtres des témoins
END = datetime(2026, 12, 13, tzinfo=timezone.utc).timestamp()
START = END - 7 * 86400
# la synthèse est datée par l'horloge de la base (created_at = now()) : la
# fenêtre du rapport couvre l'horloge réelle, sinon le test casse à minuit.
REPORT_END = repair_report.iso_z(max(END + 86400, time.time() + 86400))


def iso(value: float) -> str:
    return repair_report.iso_z(value)


def payload(row):
    data = row.get("data")
    if isinstance(data, str):
        return json.loads(data)
    return data


class WindowTest(unittest.TestCase):
    def test_day_end_is_the_last_complete_utc_midnight(self):
        self.assertEqual(repair_sweep.day_end(END + 12 * 3600), END)
        self.assertEqual(repair_sweep.day_end(END), END)
        self.assertEqual(repair_sweep.day_end(END - 1), END - 86400)

    def test_window_is_fixed_exclusive_and_seven_days(self):
        start, end = repair_sweep.window_bounds(END, 7)
        self.assertEqual((iso(start), iso(end)),
                         ("2026-12-06T00:00:00Z", "2026-12-13T00:00:00Z"))

    def test_an_invalid_window_is_refused(self):
        with self.assertRaises(repair_sweep.SweepError):
            repair_sweep.window_bounds(END, 0)
        with self.assertRaises(repair_sweep.SweepError):
            repair_sweep.window_bounds(END, repair_sweep.MAX_DAYS + 1)


class GroupingTest(unittest.TestCase):
    def test_cause_key_r2_and_type_fallback_for_a_n_minus_one_event(self):
        rows = [
            {"id": 1, "alerte": "auth_blocked",
             "cle_cause": "auth_blocked:agents-3", "lot": None},
            {"id": 2, "alerte": "auth_blocked",
             "cle_cause": "auth_blocked:agents-3", "lot": None},
            # N-1 : pas de clé de cause, le type est le groupe, compté à part
            {"id": 3, "alerte": "auth_blocked", "cle_cause": "", "lot": None},
            {"id": 4, "alerte": "decision_pending",
             "cle_cause": "decision_pending:lot:7636", "lot": None},
            # une alerte rattachée à un lot n'entre jamais dans ce groupe
            {"id": 5, "alerte": "dead_runner", "cle_cause": "", "lot": "12"},
        ]
        groups = repair_sweep.group_alerts(rows)
        self.assertEqual(groups["total"], 4)
        self.assertEqual(groups["sans_cle_cause"], 1)
        by_key = {entry["cle"]: entry for entry in groups["par_cle"]}
        self.assertEqual(by_key["auth_blocked:agents-3"]["alertes"], 2)
        self.assertEqual(by_key["auth_blocked:agents-3"]["source"], "cause")
        self.assertEqual(by_key["auth_blocked"]["alertes"], 1)
        self.assertEqual(by_key["auth_blocked"]["source"], "type")
        self.assertEqual(by_key["decision_pending:lot:7636"]["source"], "cause")

    def test_a_mixed_key_is_declared_mixte(self):
        rows = [{"id": 1, "alerte": "auth_blocked", "cle_cause": "auth_blocked",
                 "lot": None},
                {"id": 2, "alerte": "auth_blocked", "cle_cause": "", "lot": None}]
        groups = repair_sweep.group_alerts(rows)
        self.assertEqual(groups["par_cle"][0]["cle"], "auth_blocked")
        self.assertEqual(groups["par_cle"][0]["source"], "mixte")


class SynthesisTest(unittest.TestCase):
    def report(self, pending=2):
        return {"capabilities": [
            {"id": "A1", "counters": {
                "signaux_recus": 4, "signaux_occurrences": 6,
                "journal_groupes": [
                    {"outcome": "pending", "signals": pending},
                    {"outcome": "unknown", "signals": 1},
                    {"outcome": "lot", "signals": 9},
                    {"outcome": "refused", "signals": 7}]}},
            {"id": "A2", "counters": {"alertes_levees": 99,
                                      "alertes_sans_reference_lot": 98}},
            {"id": "A12", "counters": {"alertes_levees": 5,
                                       "alertes_sans_reference_lot": 3}},
            {"id": "A6", "counters": {"plans_reproduction": 2}},
            {"id": "A8", "counters": {"preuves_verification": 1,
                                      "lots_sans_preuve": 1}},
        ]}

    def synthesize(self, **overrides):
        values = dict(project="ameesh", start=START, end=END, at=END + 3600,
                      report=self.report(), alerts=repair_sweep.group_alerts([]),
                      previous_digest=None)
        values.update(overrides)
        return repair_sweep.synthesise(**values)

    def test_counts_and_signals_without_outcome(self):
        body = self.synthesize()
        self.assertTrue(body["observation_only"])
        # le B de revue : les alertes sont lues dans A12, pas dans A2
        self.assertEqual(body["counts"]["alertes_levees"], 5)
        self.assertEqual(body["counts"]["alertes_sans_reference_lot"], 3)
        self.assertEqual(body["counts"]["signaux_sans_issue"], 3)
        self.assertEqual(body["counts"]["plans_reproduction"], 2)
        self.assertEqual(body["sources_defaillantes"], [])
        self.assertEqual(body["window_end"], iso(END))

    def test_digest_ignores_the_clock_and_the_window(self):
        first = self.synthesize()
        second = self.synthesize(end=END + 86400, start=START + 86400,
                                 at=END + 86400 + 3600,
                                 previous_digest=first["digest"])
        self.assertEqual(first["digest"], second["digest"])
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        third = self.synthesize(previous_digest=first["digest"],
                                report=self.report(pending=3))
        self.assertNotEqual(first["digest"], third["digest"])
        self.assertTrue(third["changed"])

    def test_a_failing_source_is_named_and_stays_unknown(self):
        body = self.synthesize(report=None, report_error="DbError")
        self.assertEqual(body["sources_defaillantes"], ["report"])
        self.assertIsNone(body["counts"]["alertes_levees"])
        self.assertIn("DbError", body["sources_raisons"]["report"])
        body = self.synthesize(alerts=None, alerts_error="Timeout")
        self.assertEqual(body["sources_defaillantes"], ["alerts"])
        self.assertIsNone(body["alertes_sans_lot"])
        self.assertIn("Timeout", body["sources_raisons"]["alerts"])

    def test_end_of_cursor_is_bounded(self):
        self.assertEqual(repair_sweep._ends_to_play(None, END, 3), [END])
        self.assertEqual(repair_sweep._ends_to_play(END, END, 3), [])
        self.assertEqual(repair_sweep._ends_to_play(END, END + 5 * 86400, 2),
                         [END + 86400, END + 2 * 86400])


class _Fence:
    """Une porte de bail déjà franchie : les témoins de contenu, hors autorité."""

    def hold(self, tx):
        return 0


FENCE = _Fence()


class RepairSweepDatabaseTest(PgTestCase):
    """La passe contre le schéma réel : unicité, curseur, sources, rapport."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE ameesh_events, ameesh_events_pruned")

    def play(self, **kwargs):
        kwargs.setdefault("fence", FENCE)
        return repair_sweep.sweep(self.db, **kwargs)

    def raised(self, alert, created, *, cause_key="", lot=None,
               project="ameesh"):
        data = {"alert": alert, "key": json.dumps([alert, str(created)])}
        if cause_key:
            data["cause_key"] = cause_key
        if lot is not None:
            data["lot"] = lot
        self.db.execute(
            "INSERT INTO ameesh_events (type, object, project, data, created_at)"
            " VALUES ('alert.raised', %s, %s, %s::jsonb, to_timestamp(%s))",
            ("alert:" + alert, project, json.dumps(data), created))

    def sweeps(self):
        return self.db.query(
            "SELECT id, data FROM ameesh_events WHERE type='repair.sweep'"
            " ORDER BY id")

    def test_a_write_without_the_lease_gate_is_refused(self):
        # le B de revue : aucune écriture hors de la porte du bail, même par un
        # appelant qui ne passe pas par la CLI
        with self.assertRaises(repair_sweep.SweepRefused):
            repair_sweep.sweep(self.db, now=END + 3600)
        self.assertEqual(self.sweeps(), [])

    def test_one_synthesis_per_window_even_when_replayed(self):
        self.raised("auth_blocked", END - 3600)
        self.raised("auth_blocked", END - 1800)
        self.raised("decision_pending", END - 900,
                    cause_key="decision_pending:lot:7636")
        before = self.db.query("SELECT count(*) AS n FROM work_items")[0]["n"]
        first = self.play(now=END + 3600)
        self.assertEqual(first["decision"], "written")
        self.assertEqual(first["syntheses_ecrites"], 1)
        rows = self.sweeps()
        self.assertEqual(len(rows), 1)
        body = payload(rows[0])
        self.assertEqual(body["window_end"], iso(END))
        self.assertEqual(body["counts"]["alertes_sans_reference_lot"], 3)
        self.assertEqual(body["alertes_sans_lot"]["total"], 3)
        self.assertEqual(body["alertes_sans_lot"]["sans_cle_cause"], 2)
        by_key = {entry["cle"]: entry["alertes"]
                  for entry in body["alertes_sans_lot"]["par_cle"]}
        self.assertEqual(by_key, {"auth_blocked": 2,
                                  "decision_pending:lot:7636": 1})
        # rejouer la même fenêtre n'écrit rien
        second = self.play(now=END + 7200)
        self.assertEqual(second["decision"], "current")
        self.assertEqual(len(self.sweeps()), 1)
        # aucune ouverture de lot, aucun `work fingerprint`
        self.assertEqual(
            self.db.query("SELECT count(*) AS n FROM work_items")[0]["n"], before)

    def test_cursor_resumes_from_the_last_synthesis(self):
        self.raised("auth_blocked", END - 60)
        self.play(now=END + 3600)
        second = self.play(now=END + 86400 + 3600,
                                    max_windows=1)
        self.assertEqual(second["decision"], "written")
        self.assertEqual([item["window_end"] for item in second["windows"]],
                         [iso(END + 86400)])
        third = self.play(now=END + 3 * 86400 + 3600,
                                   max_windows=2)
        self.assertEqual([item["window_end"] for item in third["windows"]],
                         [iso(END + 2 * 86400), iso(END + 3 * 86400)])
        self.assertEqual([payload(row)["window_end"] for row in self.sweeps()],
                         [iso(END), iso(END + 86400), iso(END + 2 * 86400),
                          iso(END + 3 * 86400)])
        self.assertEqual(self.play(
            now=END + 3 * 86400 + 7200)["decision"], "current")

    def test_a_failing_alert_source_is_named_and_the_constat_is_written(self):
        self.raised("auth_blocked", END - 60)
        with mock.patch.object(repair_sweep, "_alert_page",
                               side_effect=RuntimeError("boom")):
            result = self.play(now=END + 3600)
        self.assertEqual(result["decision"], "written")
        body = payload(self.sweeps()[0])
        self.assertEqual(body["sources_defaillantes"], ["alerts"])
        self.assertIsNone(body["alertes_sans_lot"])
        # la lecture U1 a réussi : ses compteurs restent mesurés
        self.assertEqual(body["counts"]["alertes_sans_reference_lot"], 1)

    def test_pagination_is_bounded_and_declared(self):
        for index in range(5):
            self.raised("auth_blocked", END - 600 + index)
        partial = repair_sweep.collect_alerts(
            self.db, project="ameesh", start=START, end=END, page=2, max_pages=2)
        self.assertEqual(partial["pages_lues"], 2)
        self.assertTrue(partial["tronque"])
        self.assertEqual(partial["total"], 4)
        complete = repair_sweep.collect_alerts(
            self.db, project="ameesh", start=START, end=END, page=2, max_pages=3)
        self.assertFalse(complete["tronque"])
        self.assertEqual(complete["total"], 5)

    def test_report_publishes_the_last_synthesis_in_a12(self):
        self.raised("auth_blocked", END - 3600)
        self.raised("auth_blocked", END - 1800)
        self.play(now=END + 3600)
        report = repair_report.read(
            self.db, project="ameesh", now=END + 7200,
            start=iso(START), end=REPORT_END)
        a12 = next(cap for cap in report["capabilities"] if cap["id"] == "A12")
        self.assertEqual(a12["counters"]["syntheses"], 1)
        self.assertEqual(a12["counters"]["derniere_synthese_fenetre"], iso(END))
        self.assertEqual(a12["counters"]["derniere_synthese_alertes_sans_lot"], 2)
        self.assertEqual(a12["counters"]["alertes_sans_lot_par_cle"],
                         {"auth_blocked": 2})
        self.assertEqual(a12["counters"]["synthese_sources_defaillantes"], [])
        # sans synthèse, `syntheses` est un zéro mesuré, le regroupement inconnu
        self.db.execute("TRUNCATE ameesh_events, ameesh_events_pruned")
        empty = repair_report.read(
            self.db, project="ameesh", now=END + 7200,
            start=iso(START), end=REPORT_END)
        a12 = next(cap for cap in empty["capabilities"] if cap["id"] == "A12")
        self.assertEqual(a12["counters"]["syntheses"], 0)
        self.assertIsNone(a12["counters"]["alertes_sans_lot_par_cle"])
        self.assertIn("alertes_sans_lot_par_cle", a12["unknown"])

    def test_a_lost_lease_refuses_the_write(self):
        name = "auditeur-10400"
        registry.upsert(self.db, name, harness="claude", host=self.cfg.host,
                        cwd=self.tmp, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET releve='election', candidats=ARRAY[%s],"
            " roles=ARRAY['auditeur'] WHERE name=%s", (self.cfg.host, name))
        lease = registry.claim(self.db, name, "runner-10400", 600,
                               host=self.cfg.host)
        epoch = int(lease["lease_epoch"])
        fence = pilot_gesture.Gate(name, "runner-10400", epoch, "sweep",
                                   "repair-sweep", role=name)
        original = repair_sweep.read_report

        def takeover(*args, **kwargs):
            body = original(*args, **kwargs)
            registry.release(self.db, name, "runner-10400", epoch)
            registry.claim(self.db, name, "runner-2", 600, host=self.cfg.host)
            return body

        with mock.patch.object(repair_sweep, "read_report",
                               side_effect=takeover):
            with self.assertRaises(pilot_gesture.GestureRefused):
                self.play(now=END + 3600, fence=fence)
        self.assertEqual(self.sweeps(), [])
        gestures = self.db.query(
            "SELECT id FROM ameesh_events WHERE type='pilot.gesture'")
        self.assertEqual(gestures, [])


class RepairSweepRoleTest(PgTestCase):
    """La commande sous `role run` : geste journalisé, époque vérifiée."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE ameesh_events, ameesh_events_pruned")
        self.name = "auditeur-10400-cli"
        registry.upsert(self.db, self.name, harness="claude",
                        host=self.cfg.host, cwd=self.tmp, status="idle")
        self.db.execute(
            "UPDATE agent_registry SET releve='election', candidats=ARRAY[%s],"
            " roles=ARRAY['auditeur'] WHERE name=%s", (self.cfg.host, self.name))
        lease = registry.claim(self.db, self.name, "runner-10400", 600,
                               host=self.cfg.host)
        self.epoch = int(lease["lease_epoch"])
        self.db.execute(
            "INSERT INTO ameesh_events (type, object, project, data, created_at)"
            " VALUES ('alert.raised', 'alert:auth_blocked', 'ameesh',"
            " %s::jsonb, to_timestamp(%s))",
            (json.dumps({"alert": "auth_blocked", "key": '["auth_blocked"]'}),
             END - 3600))

    def role_env(self, **extra):
        return super().env(AMEESH_ROLE=self.name,
                           AMEESH_LEASE_EPOCH=str(self.epoch),
                           AMEESH_LEASE_OWNER="runner-10400", **extra)

    def events(self, kind):
        return self.db.query(
            "SELECT data FROM ameesh_events WHERE type=%s ORDER BY id", (kind,))

    def test_the_role_writes_once_and_journals_the_sweep_gesture(self):
        proc = self.mesh("repair-sweep", "--json", "--at", iso(END + 3600),
                         env=self.role_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["decision"], "written")
        self.assertEqual(result["syntheses_ecrites"], 1)
        self.assertEqual(len(self.events("repair.sweep")), 1)
        gestures = self.events("pilot.gesture")
        self.assertEqual(len(gestures), 1)
        self.assertEqual(gestures[0]["data"]["gesture"], "sweep")
        self.assertEqual(gestures[0]["data"]["epoch"], self.epoch)
        # la fenêtre est déjà écrite : aucune seconde synthèse, aucun geste
        second = self.mesh("repair-sweep", "--json", "--at", iso(END + 7200),
                           env=self.role_env())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["decision"], "current")
        self.assertEqual(len(self.events("repair.sweep")), 1)
        self.assertEqual(len(self.events("pilot.gesture")), 1)

    def test_a_stale_epoch_is_refused_without_a_synthesis(self):
        env = self.role_env()
        env["AMEESH_LEASE_EPOCH"] = str(self.epoch + 1)
        proc = self.mesh("repair-sweep", "--json", "--at", iso(END + 3600),
                         env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("epoch", proc.stderr)
        self.assertEqual(self.events("repair.sweep"), [])
        self.assertEqual(self.events("pilot.gesture"), [])

    def test_a_non_auditor_role_is_refused(self):
        self.db.execute(
            "UPDATE agent_registry SET roles=ARRAY['conception'] WHERE name=%s",
            (self.name,))
        proc = self.mesh("repair-sweep", "--json", "--at", iso(END + 3600),
                         env=self.role_env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("not the auditor", proc.stderr)
        self.assertEqual(self.events("repair.sweep"), [])

    def test_dry_run_reads_without_authority_or_write(self):
        proc = self.mesh("repair-sweep", "--json", "--dry-run",
                         "--at", iso(END + 3600), env=self.env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["decision"], "dry-run")
        self.assertEqual(self.events("repair.sweep"), [])

    def bound_env(self, **extra):
        """Une session liée au runner, sans `AMEESH_ROLE` (B de revue)."""
        return super().env(AGENT_MAIL_NAME=self.name,
                           AMEESH_RUNNER_ID="runner-10400",
                           AMEESH_LEASE_EPOCH=str(self.epoch), **extra)

    def test_a_bound_auditor_session_writes_through_the_lease_gate(self):
        proc = self.mesh("repair-sweep", "--json", "--at", iso(END + 3600),
                         env=self.bound_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["syntheses_ecrites"], 1)
        gestures = self.events("pilot.gesture")
        self.assertEqual(len(gestures), 1)
        self.assertEqual(gestures[0]["data"]["gesture"], "sweep")
        self.assertEqual(gestures[0]["data"]["epoch"], self.epoch)

    def test_a_bound_session_with_a_stale_epoch_writes_nothing(self):
        env = self.bound_env()
        env["AMEESH_LEASE_EPOCH"] = str(self.epoch + 1)
        proc = self.mesh("repair-sweep", "--json", "--at", iso(END + 3600),
                         env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("epoch", proc.stderr)
        self.assertEqual(self.events("repair.sweep"), [])
        self.assertEqual(self.events("pilot.gesture"), [])


class TimerTest(unittest.TestCase):
    def auditor_row(self, candidates=("agents-a", "agents-b")):
        return {"name": "auditeur", "roles": ["auditeur"], "releve": "election",
                "host": "agents-a", "candidats": list(candidates)}

    def test_the_auditor_card_gets_the_daily_a12_pass(self):
        report = role_timers.plan(host="agents-a", role="auditeur",
                                  row=self.auditor_row(), settings=None,
                                  watch_intervals=())
        specs = {item["name"]: item for item in report["timers"]}
        self.assertEqual(specs["repair-sweep"]["unit"],
                         "ameesh-repair-sweep")
        self.assertEqual(specs["repair-sweep"]["interval_s"], 24 * 3600)
        self.assertIn("auditeur-court", specs)
        self.assertIn("estimates", specs)

    def test_the_timer_is_daily_and_under_the_role_lease(self):
        spec = role_timers.TimerSpec("repair-sweep", "repair-sweep",
                                     24 * 3600, "d")
        timer = role_timers.render_timer(spec)
        self.assertIn("OnCalendar=*-*-* 03:30:00 UTC\n", timer)
        self.assertIn("Persistent=true", timer)
        service = role_timers.render_service(spec, role="auditeur")
        self.assertIn(
            "ExecStart=%h/.local/share/ameesh/venv/bin/ameesh role run auditeur -- "
            "%h/.local/share/ameesh/venv/bin/ameesh repair-sweep\n", service)

    def test_a_mesh_without_the_auditor_installs_nothing(self):
        report = role_timers.plan(
            host="agents-a", role="mesh-design",
            row={"name": "mesh-design", "roles": ["conception"],
                 "releve": "election", "host": "agents-a",
                 "candidats": ["agents-a"]},
            settings=None, watch_intervals=())
        names = {item["name"] for item in report["timers"]}
        self.assertNotIn("repair-sweep", names)


class HelpTest(unittest.TestCase):
    def test_help_names_the_observation_only_pass(self):
        text = repair_sweep.build_parser().format_help()
        self.assertIn("repair-sweep", text)
        self.assertIn("Observation seule", text)

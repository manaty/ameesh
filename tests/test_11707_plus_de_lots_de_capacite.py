# SPDX-License-Identifier: AGPL-3.0-only
"""#11707 — plus aucun lot ouvert pour occuper la capacité (canon §4).

Témoins :
* un forfait sous-utilisé et des agents libres n'ouvrent aucun lot : ni
  lot de découpage, ni tâche de sous-usage, ni repli de l'auditeur ;
* un plan de projet absent (ou un canon illisible) donne l'alerte
  `roadmap_plan_missing` à l'owner, et aucun lot ;
* le relevé hebdomadaire de l'auditeur part une seule fois par semaine ;
* aucun passage horaire de l'auditeur : le relevé part de sa propre commande
  (`ameesh auditor hebdo`), jamais du tick (pilotage sur événement seulement).
"""
from __future__ import annotations

import datetime as dt
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import auditor_weekly as weekly
from ameesh import debit, file_decoupage as fd, mechanics, registry

from .support import PgTestCase

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


def agent(name, *, idle=True, project="ameesh"):
    return {"name": name, "mode": "execute", "status": "idle", "lease_live": True,
            "lease_owner": "runner:h1", "unread": 0, "assigned_lot_id": None,
            "active_lots": 0, "actionable_lots": 0 if idle else 1,
            "projects": [project], "responsible": "human:alice"}


def canon_with(*paths):
    packages = [SimpleNamespace(fiche=SimpleNamespace(path=p, bundle_path=""))
                for p in paths]
    return SimpleNamespace(packages=packages)


class IdleCapacityOpensNoLotTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1", "auditeur"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host,
                            cwd=self.tmp)
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        underused = mock.patch(
            "ameesh.sous_utilisation.plan_underused",
            return_value=[{"type": "plan_underused", "harness": "claude",
                           "account": "primaire", "gauge": "seven_day",
                           "resets_at": 1_900_000_000.0, "value": 73}])
        underused.start()
        self.addCleanup(underused.stop)

    def test_underused_plan_and_idle_agents_open_no_lot_nor_mail(self):
        state: dict = {}
        t0 = time.time()
        listing = [agent("dev0"), agent("dev1")]
        for offset in (0, 1800, 3600 + 1800, 4 * 3600):
            out = fd.run(None, self.db, now=t0 + offset, state=state,
                         listing=listing, canons=[], settings=SETTINGS)
            self.assertEqual([g for g in out if g["kind"] != "wake"], [], out)
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM work_items")[0]["n"], 0)
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM agent_mailbox"
            " WHERE recipient IN ('pilote', 'auditeur')")[0]["n"], 0)

    def test_the_fallback_and_underuse_paths_are_gone(self):
        for name in ("fallbacks_from_capacity", "underuse_task", "_create",
                     "body_of", "refuse_exhaustion", "date_hold"):
            self.assertFalse(hasattr(fd, name), name)

    def test_idle_capacity_without_waiting_work_raises_no_capacity_alert(self):
        entry = {"idle": 2, "basket_lots": [], "startable_lots": [],
                 "footprint_lots": [], "prerequisite_lots": [], "decoupage": None}
        gesture = debit._capacity_gesture("ameesh", entry)
        self.assertNotIn("l'ouvrir au pilote", gesture)
        self.assertNotIn("crée les lots", gesture)


class PlanAlertTest(unittest.TestCase):
    LISTING = [agent("dev0"), agent("nx0", project="nexlink")]

    def test_missing_plan_is_one_owner_alert_per_project_never_a_lot(self):
        alerts = fd.plan_alerts(None, self.LISTING,
                                [canon_with("plan/ameesh/ameesh-1.md")])
        self.assertEqual([(a["type"], a["project"]) for a in alerts],
                         [("roadmap_plan_missing", "nexlink")])
        self.assertEqual(alerts[0]["responsible"], "human:alice")
        self.assertIn("absent", alerts[0]["detail"])
        self.assertIn("plan/nexlink/", alerts[0]["detail"])

    def test_nested_bundle_path_counts_as_a_plan(self):
        alerts = fd.plan_alerts(None, self.LISTING,
                                [canon_with("plan/ameesh/a.md",
                                            "knowledge/plan/nexlink/b.md")])
        self.assertEqual(alerts, [])

    def test_unreadable_canon_alerts_every_project(self):
        alerts = fd.plan_alerts(None, self.LISTING, [], canon_error="OSError: boom")
        self.assertEqual(sorted(a["project"] for a in alerts), ["ameesh", "nexlink"])
        self.assertTrue(all("unreadable" in a["detail"] for a in alerts))

    def test_an_index_document_under_plan_is_a_plan(self):
        # #11707 (mty-amh-impl-08) : plan/nexlink/ ne tient qu'un index.md de
        # type Index ; le lire au commit de la source, pas seulement les fiches.
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            (Path(tmp) / "plan" / "nexlink").mkdir(parents=True)
            (Path(tmp) / "plan" / "nexlink" / "index.md").write_text(
                "---\ntype: Index\n---\n", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "plan")
            source = SimpleNamespace(member="home", mode="git", repo=tmp,
                                     directory=tmp, prefix="", commit=git("rev-parse", "HEAD"))
            canon = SimpleNamespace(packages=[], sources=[source])
            self.assertEqual(fd.plan_state([canon], "nexlink"), ("present", ""))
            self.assertEqual(fd.plan_state([canon], "ameesh"), ("absent", ""))
            alerts = fd.plan_alerts(None, self.LISTING, [canon])
            self.assertEqual([a["project"] for a in alerts], ["ameesh"])

    def test_an_unreadable_source_is_said_unreadable(self):
        source = SimpleNamespace(member="home", mode="git", repo="/nonexistent/canon",
                                 directory="", prefix="", commit="0" * 40)
        canon = SimpleNamespace(packages=[], sources=[source])
        state, detail = fd.plan_state([canon], "nexlink")
        self.assertEqual(state, "unreadable")
        self.assertIn("home:", detail)

    def test_no_canon_configured_says_nothing(self):
        self.assertEqual(fd.plan_alerts(None, self.LISTING, []), [])


class WeeklyFiguresTest(unittest.TestCase):
    def test_week_of_is_the_iso_week_and_its_monday(self):
        now = dt.datetime(2027, 1, 1, 17, 0, tzinfo=dt.timezone.utc).timestamp()
        week, start = weekly.week_of(now)
        self.assertEqual(week, "2026-W53")
        self.assertEqual(start, dt.datetime(2026, 12, 28,
                                            tzinfo=dt.timezone.utc).timestamp())

    def test_idle_hours_count_only_runs_of_30_minutes(self):
        s = weekly.SLOT_S
        slots = ([(i * s, False) for i in range(2)] + [(2 * s, True)]
                 + [(i * s, False) for i in range(3, 9)]
                 # un trou de publication coupe la série
                 + [(20 * s, False), (21 * s, False)])
        self.assertAlmostEqual(weekly.idle_runs_hours(slots), 1.0)

    FIG = {"week": "2026-W53", "since": 0.0, "until": 7 * 86400.0,
           "plan_in_prod": {"source": None, "pending_lot": 11734},
           "delivered": {"alpha": 75, "beta": 25},
           "idle_host_hours": {"h1": 2.5, "h2": 0.0}, "idle_host_hours_total": 2.5,
           "pilot_turns_without_lot": {"by_agent": {"p1": 30.0, "p2": 4.0},
                                       "usd": 34.0, "total_usd": 100.0,
                                       "share": 0.34}}

    def test_body_names_the_canon_figures_and_pilot_turns(self):
        body = weekly.body_of(dict(self.FIG, project=None))
        self.assertIn("source à venir (#11734)", body)
        self.assertIn("alpha 75 % (75), beta 25 % (25) (total 100)", body)
        self.assertIn("2.5 h (h1 2.5 h)", body)
        self.assertIn("34.00 USD, 34 % du coût des tours (100.00 USD) : p1 30.00, "
                      "p2 4.00", body)

    def test_the_followed_project_comes_first_and_is_never_hard_coded(self):
        body = weekly.body_of(dict(self.FIG, project="beta"))
        self.assertIn("beta 25 % (25), alpha 75 % (75)", body)
        body = weekly.body_of(dict(self.FIG, project="gamma"))
        self.assertIn("gamma 0 % (0), alpha 75 % (75)", body)

    def test_service_hosts_are_shown_apart_not_counted(self):
        body = weekly.body_of(dict(self.FIG, project=None,
                                   service_host_hours={"hub": 160.0}))
        self.assertIn("sans tour (séries de 30 min ou plus) : 2.5 h", body)
        self.assertIn("Services, allumés par règle (non comptés) : hub 160.0 h", body)

    def test_the_followed_project_is_read_from_the_canon_federation(self):
        canon = SimpleNamespace(federation={"extensions": {"ameesh": {
            "weekly_report": {"project": "beta"}}}})
        self.assertEqual(weekly.followed_project([SimpleNamespace(federation={}),
                                                  canon]), "beta")
        bad = SimpleNamespace(federation={"extensions": {"ameesh": {
            "weekly_report": {"project": "a b"}}}})
        self.assertIsNone(weekly.followed_project([bad]))
        self.assertIsNone(weekly.followed_project([]))

    def test_delivered_lots_skip_follow_ups_and_packet_vehicles(self):
        lots = [{"id": 1, "app": "alpha"}, {"id": 2, "app": "alpha", "type": "follow-up"},
                {"id": 3, "app": "beta", "branch": "integration/paquet-h-1"},
                {"id": 4, "app": "beta"}]
        self.assertEqual(weekly.delivered_by_project(lots), {"alpha": 1, "beta": 1})


class WeeklySendTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("auditeur", "bureau"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host,
                            cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        self.db.execute("UPDATE agent_registry SET releve = 'preference'"
                        " WHERE name = 'bureau'")

    def sent(self):
        return self.db.query("SELECT recipient, body FROM agent_mailbox"
                             " WHERE sender = 'auditeur' ORDER BY id")

    def test_sent_once_per_week_to_the_owner_avatar(self):
        monday = dt.datetime(2027, 1, 4, 8, tzinfo=dt.timezone.utc).timestamp()
        first = weekly.send(self.db, auditor="auditeur", now=monday)
        self.assertEqual(first["week"], "2027-W01")
        self.assertEqual(first["recipient"], "bureau")
        for hours in (1, 30, 6 * 24):
            self.assertIsNone(weekly.send(self.db, auditor="auditeur",
                                          now=monday + hours * 3600))
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("Relevé hebdomadaire 2027-W01", self.sent()[0]["body"])
        nxt = weekly.send(self.db, auditor="auditeur", now=monday + 7 * 86400)
        self.assertEqual(nxt["week"], "2027-W02")
        self.assertEqual(len(self.sent()), 2)

    def test_dry_run_sends_nothing(self):
        out = weekly.send(self.db, auditor="auditeur", now=time.time(), dry_run=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual(self.sent(), [])


class EventDrivenAuditorTest(unittest.TestCase):
    def test_the_tick_no_longer_sends_the_weekly_figures(self):
        import inspect
        from ameesh import auditor_pass
        self.assertNotIn("auditor_weekly", inspect.getsource(auditor_pass.main))

    def test_the_weekly_command_sends_through_send(self):
        db = mock.Mock()
        db.query.return_value = [{"ts": 1.0}]
        with mock.patch("ameesh.config.load"), \
                mock.patch("ameesh.db.connect", return_value=db), \
                mock.patch("ameesh.db.require_schema"), \
                mock.patch("ameesh.canon.load_configured", return_value=[]), \
                mock.patch.dict("os.environ", {"AMEESH_WEEKLY_PROJECT": ""}), \
                mock.patch.object(weekly, "send", return_value={
                    "week": "2027-W01", "recipient": "bureau", "mail_id": 7}) as send:
            self.assertEqual(weekly.main(["--agent", "auditeur"]), 0)
        send.assert_called_once_with(db, auditor="auditeur", now=1.0, project=None,
                                     services=set(), dry_run=False)


if __name__ == "__main__":
    unittest.main()

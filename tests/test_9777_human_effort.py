# SPDX-License-Identifier: AGPL-3.0-only
"""#9777 — effort humain déduit des traces, profil par personne.

Calcul pur des séances (écart, première trace, calendrier, jours), puis sur
Postgres réel : collecte depuis le journal et le courrier, visibilité (la
personne, le responsable du projet pour ce projet, un tiers refusé) et
conservation (au-delà de 12 mois : agrégé sans le nom, détail effacé).
"""
from __future__ import annotations

import inspect
import pathlib
import unittest
from unittest import mock

from ameesh import human_effort as he, runner, storage, work

from .support import PgTestCase

T0 = 1764763200.0  # 2025-12-03T12:00:00Z
ANNA, BOB, OWNER = "human:anna", "human:bob", "human:owner"


def trace(person, lot, minutes, **extra):
    return dict({"person": person, "lot": lot, "ts": T0 + minutes * 60}, **extra)


class EffortTest(unittest.TestCase):
    """Le temps entre deux traces proches va au lot de la seconde."""

    def test_session_split_by_gap_and_lead_for_first_trace(self):
        out = he.effort([trace(ANNA, 1, 0), trace(ANNA, 1, 20), trace(ANNA, 2, 25),
                         trace(ANNA, 2, 120)])
        rows = {(r["lot"]): r for r in out["rows"]}
        # lot 1 : 10 (première trace) + 20 ; lot 2 : 5 + 10 (nouvelle séance)
        self.assertEqual(rows[1]["minutes"], 30.0)
        self.assertEqual(rows[1]["traces"], 2)
        self.assertEqual(rows[2]["minutes"], 15.0)
        self.assertFalse(out["bounded"])
        self.assertFalse(rows[1]["bounded"])

    def test_people_never_share_a_session(self):
        out = he.effort([trace(ANNA, 1, 0), trace(BOB, 1, 5)])
        self.assertEqual([(r["person"], r["minutes"]) for r in out["rows"]],
                         [(ANNA, 10.0), (BOB, 10.0)])

    def test_unreadable_traces_are_skipped_never_guessed(self):
        out = he.effort([trace("human:?", 1, 0), trace("anna", 1, 0),
                         trace(ANNA, 0, 0), trace(ANNA, "x", 0),
                         trace(ANNA, 1, float("nan")), {"person": ANNA, "lot": 1},
                         trace(ANNA, True, 0), trace(ANNA, 3, 0)])
        self.assertEqual(out["skipped"], 7)
        self.assertEqual([r["lot"] for r in out["rows"]], [3])

    def test_calendar_bounds_each_interval(self):
        class HalfDay:
            calls = []

            def working_seconds(self, person, start, end):
                self.calls.append(person)
                return (end - start) / 2 if end < T0 + 3600 else 10 ** 9

        out = he.effort([trace(ANNA, 1, 0), trace(ANNA, 1, 20), trace(ANNA, 1, 70),
                         trace(ANNA, 1, 80)], calendar=HalfDay())
        # 5 + 10 (bornés de moitié), puis 10 + 10 (plafonnés à l'intervalle réel)
        self.assertEqual(out["rows"][0]["minutes"], 35.0)
        self.assertTrue(out["bounded"])
        self.assertTrue(out["rows"][0]["bounded"])
        self.assertEqual(set(HalfDay.calls), {ANNA})

    def test_interval_goes_to_the_day_of_its_trace(self):
        midnight = 1764806400.0  # 2025-12-04T00:00:00Z
        out = he.effort([{"person": ANNA, "lot": 1, "ts": midnight - 300},
                         {"person": ANNA, "lot": 1, "ts": midnight + 300}])
        self.assertEqual([(r["day"], r["minutes"]) for r in out["rows"]],
                         [("2025-12-03", 10.0), ("2025-12-04", 10.0)])

    def test_lead_must_fit_in_gap(self):
        with self.assertRaises(ValueError):
            he.effort([], lead_s=3600, gap_s=60)


class HumanEffortPgTest(PgTestCase):

    def setUp(self):
        super().setUp()
        self.acme = work.add(self.db, title="acme lot", type="evolution", app="acme")["id"]
        self.beta = work.add(self.db, title="beta lot", type="evolution", app="beta")["id"]
        self.store = storage.of(self.db).human_effort
        self.responsible = {"acme": OWNER, "beta": "human:other"}.get
        self.switch(True)  # éteint par défaut : chaque test qui l'attend l'éteint

    def switch(self, on):
        self.db.execute(
            "INSERT INTO human_effort_settings (singleton, collection_enabled)"
            " VALUES (true, %s) ON CONFLICT (singleton) DO UPDATE"
            " SET collection_enabled = excluded.collection_enabled", (bool(on),))

    # -- interrupteur (arbitrage pilote, B #50756) ----------------------------
    def test_migration_leaves_the_collection_off(self):
        # ligne absente (banc vidé) : éteint
        self.db.execute("TRUNCATE human_effort_settings")
        self.assertFalse(self.store.collection_enabled())
        # la valeur par défaut de la colonne est « éteint »
        self.db.execute("INSERT INTO human_effort_settings (singleton) VALUES (true)")
        self.assertFalse(self.store.collection_enabled())
        # et la migration pose explicitement la ligne éteinte
        sql = (pathlib.Path(he.__file__).parent / "migrations"
               / "0641_human_effort.sql").read_text()
        self.assertIn("values (true, false)", sql)

    def test_switch_off_collects_and_writes_nothing(self):
        self.switch(False)
        self.event(self.acme, ANNA, "20 minutes")
        self.event(self.acme, ANNA, "10 minutes")
        with mock.patch.object(type(self.store), "traces",
                               side_effect=AssertionError("traces read")):
            for days in (None, 0, 7):
                done = he.collect(self.db, host_enabled=True, days=days)
                self.assertFalse(done["enabled"])
                self.assertEqual(done["written"], 0)
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM human_effort"),
                         [{"n": 0}])
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM human_effort_state"),
                         [{"n": 0}])

    def test_database_switch_alone_never_collects_without_the_host_flag(self):
        # B ameesh-dev5/cx2 : la base est inscriptible par le rôle applicatif ;
        # l'allumer ne suffit pas, le réglage déployé de l'hôte reste requis.
        self.event(self.acme, ANNA, "20 minutes")
        with mock.patch.object(type(self.store), "traces",
                               side_effect=AssertionError("traces read")):
            done = he.collect(self.db, days=1)  # host_enabled : faux par défaut
            self.assertFalse(done["enabled"])
            fake = mock.Mock(dry_run=False, mediated=False, db=self.db,
                             cfg=mock.Mock(human_effort_collection=False),
                             _human_effort_at=None, _human_effort_error=None)
            shared = self.db

            class Unclosed:  # la connexion du banc, que la passe ne ferme pas
                def __getattr__(self, name):
                    return getattr(shared, name)

                def close(self):
                    pass

            with mock.patch.object(runner.db_mod, "open_db", return_value=Unclosed()):
                ran = runner.Runner.human_effort_once.__wrapped__(fake, now=1000.0)
            self.assertFalse(ran["enabled"])
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM human_effort"),
                         [{"n": 0}])

    def test_host_flag_is_off_by_default_in_the_configuration(self):
        from ameesh import config as config_mod
        self.assertFalse(config_mod.Config.__dataclass_fields__[
            "human_effort_collection"].default)

    def test_switch_off_the_database_refuses_any_nominative_write(self):
        self.switch(False)
        with self.assertRaises(Exception) as caught:
            self.seed(ANNA, self.acme, self.months_ago(1), 30)
        self.assertIn("éteinte", str(caught.exception))
        with self.assertRaises(Exception):
            self.store.replace(since_day=self.months_ago(0, 1), rows=[{
                "person": ANNA, "lot": self.acme, "day": self.months_ago(0),
                "minutes": 5, "traces": 1, "bounded": False}])
        self.db.execute("TRUNCATE human_effort_settings")  # ligne absente : refus
        with self.assertRaises(Exception):
            self.seed(ANNA, self.acme, self.months_ago(1), 30)
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM human_effort"),
                         [{"n": 0}])

    def test_runner_pass_with_switch_off_still_purges(self):
        self.seed(ANNA, self.acme, self.months_ago(13), 5)
        self.switch(False)
        fake = mock.Mock(dry_run=False, mediated=False, db=self.db, cfg=None,
                         _human_effort_at=None, _human_effort_error=None)
        done = runner.Runner.human_effort_once.__wrapped__(fake, now=1000.0)
        self.assertFalse(done["enabled"])
        self.assertEqual(done["purged"], 1)

    def event(self, lot, actor, ago):
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, 'intake', 'note', %s, now() - %s::interval)",
            (lot, actor, ago))

    def seed(self, person, lot, day, minutes, team="acme", lot_type="fix"):
        project = "beta" if lot == self.beta else "acme"
        self.db.execute(
            "INSERT INTO human_effort (person, work_item_id, day, project, team,"
            " lot_type, minutes, traces) VALUES (%s, %s, %s::date, %s, %s, %s, %s, 1)",
            (person, lot, day, project, team, lot_type, minutes))

    def months_ago(self, months, days=0):
        return self.db.query(
            "SELECT (((now() AT TIME ZONE 'UTC')::date - %s::interval)::date"
            " - %s::int)::text AS d", ("%d months" % months, days))[0]["d"]

    # -- collecte -----------------------------------------------------------
    def test_collect_reads_journal_and_mail_of_humans_only(self):
        self.event(self.acme, ANNA, "20 minutes")
        self.event(self.acme, ANNA, "10 minutes")
        self.event(self.acme, "mesh-design", "5 minutes")
        self.event(self.acme, "human:?", "5 minutes")
        self.db.execute(
            "INSERT INTO agent_mailbox (sender, recipient, body, work_item_id, created_at)"
            " VALUES (%s, 'mesh-design', 'ok', %s, now() - interval '5 minutes')",
            (ANNA, str(self.beta)))
        done = he.collect(self.db, host_enabled=True, days=1)
        self.assertGreaterEqual(done["written"], 2)
        self.assertFalse(done["bounded"])
        rows = self.store.detail(person=ANNA)["rows"]
        per_lot = {}
        for row in rows:
            per_lot[row["lot"]] = per_lot.get(row["lot"], 0) + row["minutes"]
        self.assertAlmostEqual(per_lot[self.acme], 20.0, places=0)
        self.assertAlmostEqual(per_lot[self.beta], 5.0, places=0)
        self.assertEqual({r["project"] for r in rows}, {"acme", "beta"})
        self.assertEqual(self.store.detail(person="human:?")["rows"], [])
        # idempotent : un recalcul remplace, il n'ajoute pas
        he.collect(self.db, host_enabled=True, days=1)
        self.assertEqual(self.store.detail(person=ANNA)["rows"], rows)

    def test_collect_reads_human_messages_in_an_agent_session_on_a_lot(self):
        self.db.execute("INSERT INTO conversation_heads (agent) VALUES ('dev1')")
        self.db.execute(
            "INSERT INTO persona_sessions (persona, session_id, work_item, started_at)"
            " VALUES ('dev1', 's1', %s, now() - interval '1 hour')", (str(self.beta),))
        for seq, ago in ((1, "30 minutes"), (2, "20 minutes")):
            self.db.execute(
                "INSERT INTO conversation_log (agent, seq, kind, author, text, project,"
                " created_at) VALUES ('dev1', %s, 'human_message', %s, 'go', 'beta',"
                " now() - %s::interval)", (seq, ANNA, ago))
        he.collect(self.db, host_enabled=True, days=1)
        rows = self.store.detail(person=ANNA)["rows"]
        self.assertEqual([(r["lot"], r["traces"]) for r in rows], [(self.beta, 2)])
        self.assertAlmostEqual(rows[0]["minutes"], 20.0, places=0)

    def test_collect_resumes_from_the_last_collected_day(self):
        # Premier passage : tout l'historique conservé, pas seulement hier.
        self.event(self.acme, ANNA, "40 days")
        first = he.collect(self.db, host_enabled=True)
        self.assertEqual(first["since_day"], self.months_ago(12))
        self.assertEqual(len(self.store.detail(person=ANNA)["rows"]), 1)
        # Ensuite : la veille du dernier jour collecté (reprise d'interruption).
        self.db.execute("UPDATE human_effort_state SET collected_through ="
                        " (now() AT TIME ZONE 'UTC')::date - 5")
        self.assertEqual(he.collect(self.db, host_enabled=True)["since_day"], self.months_ago(0, 6))
        self.assertEqual(he.collect(self.db, host_enabled=True)["since_day"], self.months_ago(0, 1))
        # le détail hors fenêtre n'est pas touché
        self.assertEqual(len(self.store.detail(person=ANNA)["rows"]), 1)

    def cursor_late(self):
        rows = self.db.query("SELECT (now() AT TIME ZONE 'UTC')::date - collected_through"
                             " AS late FROM human_effort_state")
        return rows[0]["late"] if rows else None

    def test_short_explicit_window_never_moves_the_cursor_past_a_gap(self):
        # Base neuve : `collect --days 7` ne couvre pas la conservation entière.
        self.event(self.acme, ANNA, "40 days")
        he.collect(self.db, host_enabled=True, days=7)
        self.assertIsNone(self.cursor_late())
        self.assertEqual(he.collect(self.db, host_enabled=True)["since_day"], self.months_ago(12))
        self.assertEqual(self.cursor_late(), 0)
        self.assertEqual(len(self.store.detail(person=ANNA)["rows"]), 1)

    def test_resume_after_a_long_interruption_is_not_lost_to_a_short_window(self):
        self.db.execute("INSERT INTO human_effort_state VALUES"
                        " (true, (now() AT TIME ZONE 'UTC')::date - 30)")
        he.collect(self.db, host_enabled=True, days=7)  # [J-7, J] : [J-31, J-7) reste à faire
        self.assertEqual(self.cursor_late(), 30)
        self.assertEqual(he.collect(self.db, host_enabled=True)["since_day"], self.months_ago(0, 31))
        self.assertEqual(self.cursor_late(), 0)
        he.collect(self.db, host_enabled=True, days=40)  # une fenêtre plus large avance aussi
        self.assertEqual(self.cursor_late(), 0)

    def test_recompute_never_recreates_purged_detail(self):
        old = self.months_ago(12, 3)
        written = self.store.replace(since_day=old, rows=[{
            "person": ANNA, "lot": self.acme, "day": old, "minutes": 5,
            "traces": 1, "bounded": False}])
        self.assertEqual(written, 0)

    # -- visibilité ---------------------------------------------------------
    def read(self, viewer, *, person=None, project=None, responsible=None, agent=None,
             host=True):
        """`profile` tel qu'un humain le lance : qui lit vient de l'uid, le
        responsable du canon, la session d'agent de l'ascendance."""
        with mock.patch.object(he, "unix_human", return_value=viewer), \
                mock.patch.object(he, "canon_responsible",
                                  return_value=responsible or self.responsible), \
                mock.patch("ameesh.decisions.agent_session_reason", return_value=agent):
            return he.profile(mock.Mock(human_effort_collection=host), self.db,
                              person=person, project=project)

    def test_caller_never_supplies_the_viewer_nor_the_responsible(self):
        params = set(inspect.signature(he.profile).parameters)
        self.assertEqual(params, {"cfg", "db", "person", "project"})

    def test_person_sees_her_whole_profile(self):
        self.seed(ANNA, self.acme, self.months_ago(1), 30)
        self.seed(ANNA, self.beta, self.months_ago(1), 15)
        out = self.read(ANNA)
        self.assertEqual(out["schema"], he.SCHEMA)
        self.assertEqual(out["person"], ANNA)
        self.assertEqual(out["total_minutes"], 45.0)
        self.assertEqual([lot["lot"] for lot in out["lots"]], [self.acme, self.beta])
        self.assertEqual(out["retention"]["months"], 12)
        self.assertFalse(out["calendar"]["bounded"])
        self.assertIn("#7029", out["calendar"]["note"])
        self.assertEqual(out["sources"], {"used": ["journal", "mail", "session"],
                                          "missing": ["commits"]})
        self.assertEqual(out["collection"], {"enabled": True})
        # les deux interrupteurs sont requis : l'hôte éteint, le profil le dit
        self.assertEqual(self.read(ANNA, host=False)["collection"], {"enabled": False})

    def test_responsible_sees_only_the_project_he_is_responsible_of(self):
        self.seed(ANNA, self.acme, self.months_ago(1), 30)
        self.seed(ANNA, self.beta, self.months_ago(1), 15)
        out = self.read(OWNER, person=ANNA, project="acme")
        self.assertEqual(out["total_minutes"], 30.0)
        self.assertEqual([lot["lot"] for lot in out["lots"]], [self.acme])
        with self.assertRaises(he.Refused):
            self.read(OWNER, person=ANNA, project="beta")
        with self.assertRaises(he.Refused):  # sans projet : jamais tout le profil
            self.read(OWNER, person=ANNA)

    def test_third_party_is_refused_without_any_read(self):
        self.seed(ANNA, self.acme, self.months_ago(1), 30)
        with mock.patch.object(type(self.store), "detail",
                               side_effect=AssertionError("read")):
            for viewer, project in ((BOB, None), (BOB, "acme"), ("bob", "acme"),
                                    ("human:?", "acme"), ("", None)):
                with self.subTest(viewer=viewer, project=project):
                    with self.assertRaises(he.Refused):
                        self.read(viewer, person=ANNA, project=project)
            with self.assertRaises(he.Refused):  # responsable inconnu : refus
                self.read(OWNER, person=ANNA, project="acme",
                          responsible=lambda project: None)
            with self.assertRaises(he.Refused):  # un agent, même pour soi
                self.read(ANNA, agent="process 1: agent dev1")

    def test_no_read_returns_several_people(self):
        self.seed(ANNA, self.acme, self.months_ago(1), 30)
        self.seed(BOB, self.acme, self.months_ago(1), 60)
        out = self.read(OWNER, person=ANNA, project="acme")
        self.assertEqual(out["total_minutes"], 30.0)
        self.assertNotIn(BOB, repr(out))

    # -- conservation -------------------------------------------------------
    def test_purge_aggregates_without_the_name_and_erases_after_12_months(self):
        old_a, old_b = self.months_ago(12, 2), self.months_ago(13)
        kept = self.months_ago(11, 20)
        self.seed(ANNA, self.acme, old_a, 30, team="acme", lot_type="fix")
        self.seed(BOB, self.acme, old_a, 10, team="acme", lot_type="fix")
        self.seed(ANNA, self.acme, old_b, 5, team="acme", lot_type="fix")
        self.seed(ANNA, self.acme, kept, 7, team="acme", lot_type="fix")
        # une purge en retard ne rend jamais le détail expiré
        self.assertEqual([r["day"] for r in self.store.detail(person=ANNA)["rows"]],
                         [kept])
        out = he.purge(self.db)
        self.assertEqual(out["deleted"], 3)
        left = self.db.query("SELECT person, day::text AS day FROM human_effort")
        self.assertEqual(left, [{"person": ANNA, "day": kept}])
        aggregates = self.store.aggregates()
        self.assertEqual(sum(a["minutes"] for a in aggregates), 45.0)
        self.assertEqual(sum(a["entries"] for a in aggregates), 3)
        self.assertEqual({(a["team"], a["lot_type"]) for a in aggregates}, {("acme", "fix")})
        columns = {r["column_name"] for r in self.db.query(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'human_effort_aggregates'")}
        self.assertEqual(columns, {"team", "lot_type", "month", "minutes", "entries"})
        # une seconde purge n'agrège rien deux fois
        self.assertEqual(he.purge(self.db)["deleted"], 0)
        self.assertEqual(sum(a["minutes"] for a in self.store.aggregates()), 45.0)

    def test_runner_pass_collects_and_purges_once_an_hour(self):
        self.seed(ANNA, self.acme, self.months_ago(13), 5)
        self.event(self.acme, ANNA, "20 minutes")
        self.event(self.acme, ANNA, "10 minutes")
        fake = mock.Mock(dry_run=False, mediated=False, db=self.db, cfg=None,
                         _human_effort_at=None, _human_effort_error=None)
        shared = self.db

        class Unclosed:  # la connexion du banc, que la passe ne ferme pas
            def __getattr__(self, name):
                return getattr(shared, name)

            def close(self):
                pass

        fake.cfg = mock.Mock(human_effort_collection=True)
        with mock.patch.object(runner.db_mod, "open_db", return_value=Unclosed()):
            done = runner.Runner.human_effort_once.__wrapped__(fake, now=1000.0)
        self.assertTrue(done["enabled"])
        self.assertGreaterEqual(done["written"], 1)
        self.assertEqual(done["purged"], 1)
        rows = self.store.detail(person=ANNA)["rows"]
        self.assertAlmostEqual(sum(r["minutes"] for r in rows), 20.0, places=0)
        self.assertIsNone(runner.Runner.human_effort_once.__wrapped__(fake, now=1500.0))


if __name__ == "__main__":
    unittest.main()

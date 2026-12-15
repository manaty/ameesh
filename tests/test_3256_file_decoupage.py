# SPDX-License-Identifier: AGPL-3.0-only
"""#3256 A — remplir la file : le lot de découpage (spec
docs/design/3256-debit-file.md §2.4).

Témoins : aucun déclenchement sous 20 % ni sous 30 min, aucun quand un lot
démarrable existe, un seul lot de découpage ouvert par projet ; le repli de
l'auditeur après une heure sans lot démarrable créé ; une feuille de route
notée épuisée endort les agents d'exécution au repos (jamais un critique),
lève une alerte à l'owner, et le premier lot démarrable les réveille ; les
paramètres viennent du bloc `file` du canon.
"""
from __future__ import annotations

import time
import types
import unittest
from unittest import mock

from ameesh import file_decoupage as fd
from ameesh import mechanics, registry, storage, work

from .support import PgTestCase
from .test_l1616_mechanics import MECHANICS

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


def agent(name, *, idle=True, project="ameesh", **extra):
    row = {"name": name, "mode": "execute", "status": "idle", "lease_live": True,
           "lease_owner": "runner:h1", "unread": 0, "assigned_lot_id": None,
           "active_lots": 0, "actionable_lots": 0 if idle else 1,
           "projects": [project], "responsible": "human:alice",
           # #4779 : profil de relecteur prouvé (capacité `propose`, un rôle).
           "capabilities": ["read", "report-drift", "propose"],
           "roles": ["implementation"]}
    row.update(extra)
    return row


def team(idle: int, busy: int, project="ameesh", prefix="dev"):
    return ([agent("%s%d" % (prefix, i), project=project) for i in range(idle)]
            + [agent("%sb%d" % (prefix, i), idle=False, project=project)
               for i in range(busy)])


class _Canon:
    """Canon minimal (#7661) : les fiches des agents, rôles déclarés."""

    readable = True
    federation: dict = {}

    def __init__(self, cards):
        self.agents = [
            types.SimpleNamespace(
                title=name, fiche=types.SimpleNamespace(data={"roles": roles}))
            for name, roles in cards.items()]


def _footprint(db, item, *paths):
    """#4717 : l'empreinte déclarée du lot, comme `work assign` la lit."""
    storage.of(db).work_footprints.replace(int(item["id"]), "manual",
                                           list(paths), actor="test")


class MeasureTest(unittest.TestCase):
    def measures(self, listing, lots=(), waits=None, footprint=None, *,
                 canons=(), configured=False):
        return fd.measure(listing, list(lots), waits or {}, 1000.0, list(canons),
                          configured=configured, footprint=footprint)

    def test_critical_external_and_ephemeral_agents_are_not_wakeable(self):
        # #7661 : la criticité se lit sur le rôle déclaré, pas sur le nom ;
        # une persona nommée `auditeur` sans ce rôle reste une capacité.
        listing = team(1, 1) + [agent("auditeur"),
                                agent("veille", roles=["auditeur"]),
                                agent("chat", mode="externe"),
                                agent("probe", ephemeral=True),
                                agent("dormeur", operator_paused=True),
                                agent("retraite", retired_ts=900.0),
                                agent("sans_executeur", lease_live=False)]
        item = self.measures(listing, canons=[_Canon({"veille": ["auditeur"]})],
                             configured=True)["ameesh"]
        self.assertEqual(item.wakeable, ["auditeur", "dev0", "devb0"])
        self.assertEqual(item.idle, ["auditeur", "dev0"])

    def test_startable_lots_are_counted_per_project_and_waits_excluded(self):
        lots = [{"id": 1, "state": "intake", "app": "ameesh", "type": "evolution"},
                {"id": 2, "state": "intake", "app": "ameesh", "type": "evolution"},
                {"id": 3, "state": "intake", "app": "nexlink", "type": "evolution"},
                {"id": 4, "state": "intake", "app": "ameesh", "type": "evolution",
                 "assignee": "devb0"}]
        out = self.measures(team(1, 0) + team(1, 0, "nexlink", "nx"), lots,
                            waits={2: {"what": "dependency", "lots": [9]}})
        self.assertEqual(out["ameesh"].startable, [1])
        self.assertEqual(out["nexlink"].startable, [3])

    def test_a_lot_held_by_the_footprint_is_not_startable(self):
        # #4717 : la garde d'empreinte (#3185) s'applique au déclencheur de
        # découpage comme au débit (#4561) : un lot recouvert par un lot en
        # cours n'est pas un lot démarrable offert aux agents au repos.
        lots = [{"id": 1, "state": "intake", "app": "ameesh", "type": "evolution"},
                {"id": 2, "state": "intake", "app": "ameesh", "type": "evolution"}]
        out = self.measures(team(1, 0), lots,
                            footprint={2: [{"id": 9, "state": "build"}]})
        self.assertEqual(out["ameesh"].startable, [1])


class HeldTest(unittest.TestCase):
    def run_held(self, idle, busy, *, since=None, now=4000.0, startable=()):
        item = fd.Measure("ameesh", wakeable=["a%d" % i for i in range(idle + busy)],
                          idle=["a%d" % i for i in range(idle)], startable=list(startable))
        return fd.held({"ameesh": item}, since or {}, now, 0.20, 1800)

    def test_no_trigger_under_twenty_percent(self):
        due, state = self.run_held(1, 9, since={"ameesh": 0.0})   # 10 % < 20 %
        self.assertEqual(due, [])
        self.assertEqual(state, {})

    def test_no_trigger_under_thirty_minutes(self):
        due, state = self.run_held(2, 8, since={"ameesh": 3000.0})   # 1000 s
        self.assertEqual(due, [])
        self.assertEqual(state, {"ameesh": 3000.0})

    def test_no_trigger_when_a_startable_lot_exists(self):
        due, state = self.run_held(10, 0, since={"ameesh": 0.0}, startable=[7])
        self.assertEqual((due, state), ([], {}))

    def test_trigger_at_twenty_percent_for_thirty_minutes(self):
        due, _ = self.run_held(2, 8, since={"ameesh": 4000.0 - 1800})
        self.assertEqual(due, ["ameesh"])

    def test_first_observation_starts_the_clock(self):
        due, state = self.run_held(5, 0)
        self.assertEqual((due, state), ([], {"ameesh": 4000.0}))


class ExhaustedNoteTest(unittest.TestCase):
    def test_the_note_names_its_project(self):
        self.assertTrue(fd.exhausted([{"note": "roadmap: épuisée ameesh (ROADMAP.md)"}],
                                     "ameesh"))
        self.assertFalse(fd.exhausted([{"note": "roadmap: épuisée nexlink"}], "ameesh"))
        self.assertFalse(fd.exhausted([{"note": "la roadmap: épuisée ameesh"}], "ameesh"))


class BodyTest(unittest.TestCase):
    def test_the_roadmap_source_is_the_project_plan_in_the_canon(self):
        # #7177 : docs/ROADMAP.md n'existe dans aucun dépôt ; la source est le
        # plan du canon, propre au projet du lot
        item = fd.Measure("nexlink", wakeable=["a", "b"], idle=["a"])
        body = fd.body_of("nexlink", item, 0.0, 1800.0, [])
        self.assertIn("`plan/nexlink/`", body)
        self.assertNotIn("ROADMAP.md", body)


class MechanicsBlockTest(unittest.TestCase):
    BASE = MECHANICS

    def test_the_file_block_compiles(self):
        doc = mechanics.compile_document(self.BASE + "file:\n  repos_part: 0.20\n"
                                         "  repos_s: 1800\n")
        self.assertEqual(doc.queue_fill, SETTINGS)
        self.assertEqual(doc.to_dict()["file"], {"repos_part": 0.2, "repos_s": 1800})
        self.assertEqual(doc.queue_fill.mail_window(), 1800.0)

    def test_the_mail_window_is_its_own_key_and_defaults_to_repos_s(self):
        # #4610 : la fenêtre du courrier récent se règle à part ; sans clé,
        # elle vaut `repos_s` (le bloc `file` existant garde son sens).
        doc = mechanics.compile_document(self.BASE + "file:\n  repos_part: 0.20\n"
                                         "  repos_s: 1800\n  wake_mail_s: 3600\n")
        self.assertEqual(doc.queue_fill.wake_mail_s, 3600)
        self.assertEqual(doc.queue_fill.mail_window(), 3600.0)
        self.assertEqual(doc.to_dict()["file"],
                         {"repos_part": 0.2, "repos_s": 1800, "wake_mail_s": 3600})

    def test_absent_block_means_no_trigger(self):
        self.assertIsNone(mechanics.compile_document(self.BASE).queue_fill)
        self.assertEqual(fd.run(None, None, settings=None), [])

    def test_bad_values_are_refused(self):
        for block in ("file:\n  repos_part: 0\n  repos_s: 1800\n",
                      "file:\n  repos_part: 1.5\n  repos_s: 1800\n",
                      "file:\n  repos_part: 0.2\n",
                      "file:\n  repos_part: 0.2\n  repos_s: 1800\n  wake_mail_s: 0\n",
                      "file:\n  repos_part: 0.2\n  repos_s: 1800\n  other: 1\n"):
            with self.assertRaises(mechanics.MechanicsError, msg=block):
                mechanics.compile_document(self.BASE + block)


class PassTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1", "devb0", "devb1", "devb2"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host,
                            cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots", return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.state: dict = {}
        self.t0 = time.time()

    def listing(self, idle=2, busy=3):
        return team(idle, busy)

    def run_pass(self, offset, listing=None):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=listing if listing is not None else self.listing(),
                      canons=[], settings=SETTINGS)

    def split_lots(self):
        return self.db.query("SELECT id, assignee, priority, type, title, body, state"
                             " FROM work_items WHERE source = %s ORDER BY id",
                             ("file-decoupage:ameesh",))

    def notes(self, lot):
        return [r["note"] for r in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (int(lot),))]

    def test_one_split_lot_assigned_to_the_pilot_and_never_a_second(self):
        self.assertEqual(self.run_pass(0), [])
        self.assertEqual(self.split_lots(), [])
        out = self.run_pass(1800)
        self.assertEqual([g["kind"] for g in out], ["split"])
        rows = self.split_lots()
        self.assertEqual(len(rows), 1)
        lot = rows[0]
        self.assertEqual((lot["assignee"], lot["priority"], lot["type"]),
                         ("pilote", 1, "evolution"))
        self.assertIn("ameesh", lot["title"])
        self.assertIn("2 agent(s)", lot["title"])
        self.assertIn("dev0, dev1", lot["body"])
        self.assertEqual(self.run_pass(2400), [])
        self.assertEqual(len(self.split_lots()), 1)

    def test_no_split_when_a_startable_lot_exists(self):
        work.add(self.db, title="lot prêt", app="ameesh", actor="test")
        self.run_pass(0)
        self.assertEqual(self.run_pass(3600), [])
        self.assertEqual(self.split_lots(), [])

    def test_a_covered_lot_does_not_hold_the_split(self):
        # #4717, témoin de bout en bout : un lot d'intake recouvert par un lot
        # en cours n'est pas démarrable ; le projet n'a donc aucun lot
        # démarrable et le découpage se déclenche comme si la file était vide.
        occupe = work.add(self.db, title="occupe", app="ameesh", actor="test")
        self.db.execute("UPDATE work_items SET state = 'build', assignee = 'devb0'"
                        " WHERE id = %s", (occupe["id"],))
        recouvert = work.add(self.db, title="recouvert", app="ameesh", actor="test")
        _footprint(self.db, occupe, "src/ameesh/x.py")
        _footprint(self.db, recouvert, "src/ameesh/x.py")
        self.run_pass(0)
        out = self.run_pass(1800)
        self.assertEqual([g["kind"] for g in out], ["split"])
        self.assertEqual(len(self.split_lots()), 1)

    def test_no_split_under_twenty_percent(self):
        listing = team(1, 9)
        self.run_pass(0, listing)
        self.assertEqual(self.run_pass(3600, listing), [])
        self.assertEqual(self.split_lots(), [])

    def test_fallback_mails_the_auditor_once_after_an_hour(self):
        # #7661 : le repli vise l'agent dont la fiche déclare le rôle.
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        self.assertEqual(self.run_pass(1800 + 1200, listing), [])
        out = self.run_pass(1800 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])
        mails = self.db.query("SELECT recipient FROM agent_mailbox WHERE work_item_id = %s",
                              (str(lot),))
        self.assertEqual([m["recipient"] for m in mails], ["auditeur"])
        self.assertTrue(any(n.startswith(fd.FALLBACK_MARK) for n in self.notes(lot)))
        self.assertEqual(self.run_pass(1800 + 4000, listing), [])

    def test_no_fallback_when_a_startable_lot_was_created(self):
        self.run_pass(0)
        self.run_pass(1800)
        made = work.add(self.db, title="découpé", app="ameesh", actor="pilote")
        work.assign(self.db, int(made["id"]), "devb0", actor="pilote")
        out = self.run_pass(1800 + 3700)
        self.assertNotIn("fallback", [g["kind"] for g in out])

    def test_a_lot_created_already_assigned_is_not_a_startable_arrival(self):
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        registry.upsert(self.db, "devb9", harness="deepseek", host=self.cfg.host, cwd=self.tmp)
        with mock.patch("ameesh.pilot_gesture.gate", return_value=None):
            work.add(self.db, title="déjà confié", app="ameesh", actor="pilote",
                     assignee="devb9")
        out = self.run_pass(1800 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])

    def post_note(self, lot, text, *, actor="pilote", at=None):
        """Écrit une note, puis la date dans le temps du passage si demandé.

        Le journal prend l'heure de la base ; les témoins qui simulent un
        `now` lointain doivent donc poser la date de la note, sinon la note
        paraît antérieure à la passe suivante."""
        work.note(self.db, int(lot), text, actor=actor)
        row = self.db.query(
            "SELECT id, extract(epoch from created_at)::float8 AS ts"
            "  FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id DESC LIMIT 1", (int(lot),))[0]
        if at is not None:
            self.db.execute(
                "UPDATE work_item_events SET created_at = to_timestamp(%s)"
                " WHERE id = %s", (float(at), int(row["id"])))
            row["ts"] = float(at)
        return row

    def test_a_lot_held_by_footprint_does_not_hold_the_fallback(self):
        # #8388, témoin de l'incident #8035 : un lot créé après le découpage
        # mais retenu par l'empreinte n'est pas du découpage produit ; le
        # repli part quand même après une heure de silence.
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        # le sentinelle de l'incident : ouvert depuis six jours
        self.db.execute("UPDATE work_items SET created_at = now() - interval '6 days'"
                        " WHERE id = %s", (lot,))
        occupe = work.add(self.db, title="occupe", app="ameesh", actor="pilote")
        self.db.execute("UPDATE work_items SET state = 'build', assignee = 'devb0'"
                        " WHERE id = %s", (occupe["id"],))
        retenu = work.add(self.db, title="retenu", app="ameesh", actor="pilote")
        _footprint(self.db, occupe, "src/ameesh/x.py")
        _footprint(self.db, retenu, "src/ameesh/x.py")
        out = self.run_pass(1800 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s", (str(lot),))
        self.assertEqual([m["recipient"] for m in mails], ["auditeur"])
        self.assertTrue(any(n.startswith(fd.FALLBACK_MARK) for n in self.notes(lot)))

    def test_a_reopening_rearms_the_fallback(self):
        # #8388 : la marque du repli se réarme à chaque « roadmap: rouverte » ;
        # un second silence après la réouverture produit un nouveau courrier.
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        out = self.run_pass(1800 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])
        self.post_note(lot, "roadmap: rouverte ameesh (reprise)",
                       at=self.t0 + 5600)
        out = self.run_pass(5600 + 100, listing)
        self.assertNotIn("fallback", [g["kind"] for g in out])
        out = self.run_pass(5600 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s ORDER BY id", (str(lot),))
        self.assertEqual([m["recipient"] for m in mails],
                         ["auditeur", "auditeur"])
        # une troisième passe ne redouble pas le second courrier
        self.assertEqual(self.run_pass(5600 + 4000, listing), [])

    def test_a_roadmap_move_restarts_the_fallback_clock(self):
        # #8388 : le délai court depuis le dernier mouvement utile, pas
        # depuis la création du sentinelle.
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        self.post_note(lot, "roadmap: point du 27/11, rien à découper",
                       at=self.t0 + 1800 + 2000)
        out = self.run_pass(1800 + 2000 + 100, listing)
        self.assertNotIn("fallback", [g["kind"] for g in out])
        out = self.run_pass(1800 + 2000 + 3700, listing)
        self.assertEqual([g["kind"] for g in out], ["fallback"])

    def test_a_capacity_alert_persisting_sends_the_same_fallback_mail(self):
        # #8388 : l'alerte de capacité qui dure au-delà de FALLBACK_S déclenche
        # le courrier de repli, avec la même marque que la passe de découpage.
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        # un lot créé depuis mais retenu par l'empreinte ne compte pas non
        # plus par cette voie (#8388).
        occupe = work.add(self.db, title="occupe", app="ameesh", actor="pilote")
        self.db.execute("UPDATE work_items SET state = 'build', assignee = 'devb0'"
                        " WHERE id = %s", (occupe["id"],))
        retenu = work.add(self.db, title="retenu", app="ameesh", actor="pilote")
        _footprint(self.db, occupe, "src/ameesh/x.py")
        _footprint(self.db, retenu, "src/ameesh/x.py")
        report = {"capacity": {"alerts": [{
            "project": "ameesh", "fallback": True,
            "decoupage": {"lot": lot, "quiet_s": 4000.0}}]}}
        out = fd.fallbacks_from_capacity(self.db, report, self.t0 + 5500,
                                         auditor="auditeur")
        self.assertEqual([g["lot"] for g in out], [lot])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s", (str(lot),))
        self.assertEqual([m["recipient"] for m in mails], ["auditeur"])
        self.assertTrue(any(n.startswith(fd.FALLBACK_MARK) for n in self.notes(lot)))
        # la passe de découpage ne redouble pas le même courrier
        self.assertEqual(self.run_pass(5500, listing), [])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s", (str(lot),))
        self.assertEqual(len(mails), 1)

    def test_an_exhausted_route_does_not_send_the_capacity_fallback(self):
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        self.post_note(lot, "roadmap: épuisée ameesh (feuille de route)",
                       at=self.t0 + 2000)
        report = {"capacity": {"alerts": [{
            "project": "ameesh", "fallback": True,
            "decoupage": {"lot": lot, "quiet_s": 4000.0}}]}}
        self.assertEqual(fd.fallbacks_from_capacity(
            self.db, report, self.t0 + 5500, auditor="auditeur"), [])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s", (str(lot),))
        self.assertEqual(mails, [])

    def test_a_capacity_alert_without_fallback_does_not_send(self):
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        self.run_pass(0, listing)
        self.run_pass(1800, listing)
        lot = int(self.split_lots()[0]["id"])
        report = {"capacity": {"alerts": [{
            "project": "ameesh", "fallback": False,
            "decoupage": {"lot": lot, "quiet_s": 4000.0}}]}}
        self.assertEqual(fd.fallbacks_from_capacity(
            self.db, report, self.t0 + 5500, auditor="auditeur"), [])
        mails = self.db.query("SELECT recipient FROM agent_mailbox"
                              " WHERE work_item_id = %s", (str(lot),))
        self.assertEqual(mails, [])

    def test_exhausted_roadmap_sleeps_idle_executors_alerts_and_wakes(self):
        self.run_pass(0)
        self.run_pass(1800)
        lot = int(self.split_lots()[0]["id"])
        work.note(self.db, lot, "roadmap: épuisée ameesh (docs/ROADMAP.md)", actor="pilote")
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        out = self.run_pass(1900, listing)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(sorted(a["agent"] for a in out[0]["agents"] if a["slept"]),
                         ["dev0", "dev1"])
        for name in ("dev0", "dev1"):
            row = registry.get(self.db, name)
            self.assertTrue(row["operator_paused"])
            self.assertEqual(row["operator_pause_reason"], fd.SLEEP_REASON % "ameesh")
        self.assertFalse(registry.get(self.db, "devb0")["operator_paused"])
        alerts = fd.exhausted_alerts(self.db, listing)
        self.assertEqual(len(alerts), 1)
        self.assertEqual((alerts[0]["type"], alerts[0]["lot"], alerts[0]["responsible"]),
                         ("roadmap_exhausted", lot, "human:alice"))
        # #10570 : sans lot en intake (hors le découpage), l'action d'avant
        self.assertIn("add roadmap items", alerts[0]["detail"])
        # le premier lot démarrable réveille les dormeurs
        work.add(self.db, title="nouvelle étape", app="ameesh", actor="owner")
        asleep = [dict(registry.get(self.db, n), projects=["ameesh"], mode="execute")
                  for n in ("dev0", "dev1")]
        out = self.run_pass(2000, asleep + team(0, 3))
        woken = [g for g in out if g["kind"] == "wake"]
        self.assertEqual(woken[0]["agents"], ["dev0", "dev1"])
        self.assertFalse(registry.get(self.db, "dev0")["operator_paused"])

    def test_exhausted_alert_names_intake_lots_and_their_blocker(self):
        # #10570 : l'alerte nomme les lots en intake et ce qui les retient, au
        # lieu de « add roadmap items » quand du travail attend déjà.
        self.run_pass(0)
        self.run_pass(1800)
        split = int(self.split_lots()[0]["id"])
        work.note(self.db, split, "roadmap: épuisée ameesh (docs/ROADMAP.md)",
                  actor="pilote")
        held = int(work.add(self.db, title="étape confiée", app="ameesh",
                            actor="owner")["id"])
        self.db.execute("UPDATE work_items SET assignee = 'dev4' WHERE id = %s",
                        (held,))
        listing = self.listing() + [agent("auditeur", roles=["auditeur"])]
        alerts = fd.exhausted_alerts(self.db, listing)
        self.assertEqual(len(alerts), 1)
        message = alerts[0]["detail"]
        self.assertIn("1 lot(s) in intake", message)
        self.assertIn("#%d assigned to dev4" % held, message)
        self.assertNotIn("#%d " % split, message.split("Action:")[1].split("close")[0])
        self.assertNotIn("add roadmap items", message)


if __name__ == "__main__":
    unittest.main()

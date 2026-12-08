# SPDX-License-Identifier: AGPL-3.0-only
"""#254: the owner holds a host's runners on purpose (`ameesh hosts HOST
--hold --until … --reason …`, table `host_holds`, 0392). While it lasts, the
alerts that would advise waking, resuming or reassigning its agents stay
quiet — one `host_hold` line says what was muted — and the hold always ends
(`--until`, 24 h at most). Independently, `idle_capacity` never suggests the
idle agents of a host under pressure.

#10012: a hold can name the lot it waits on (`--lot N`, `work_id`, 0652):
`host_hold_expiring` from one hour before its end, then
`host_hold_expired_cause_open` when the end passes while the lot is still
neither delivered nor closed."""
from __future__ import annotations

import json
import time
import unittest

from ameesh import backlog, exploitation, host_holds, mail, registry, relocation, storage, work

from . import test_l119_backlog
from .test_l31_relocation import _MoveCase
from .test_l94_underuse import HEURE, JOUR, _Base, _seuils, _types


class ParseUntilTest(unittest.TestCase):
    def test_a_hold_always_ends_and_soon(self):
        self.assertEqual(host_holds.parse_until("90m"), (5400.0, None))
        self.assertEqual(host_holds.parse_until("2h"), (7200.0, None))
        self.assertEqual(host_holds.parse_until("1d"), (86400.0, None))
        for bad in ("", "soon", "0m", "25h", "2d"):
            with self.assertRaises(host_holds.HoldError, msg=bad):
                host_holds.parse_until(bad)
        # an instant is the database's to judge, on its own clock
        later = time.time() + 3600
        iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(later))
        seconds, until = host_holds.parse_until(iso)
        self.assertIsNone(seconds)
        self.assertAlmostEqual(until, later, delta=1)


class HostHoldTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_holds, host_hold_events")
        self.hosts = storage.of(self.db).hosts

    def hold(self, host, hours=2.0):
        return self.hosts.hold(host, seconds=hours * HEURE, reason="disk migration",
                               author="human:proprio")

    def expire(self):
        self.db.execute("UPDATE host_holds SET created_at = now() - interval '2 hours', "
                        "until = now() - interval '1 second'")

    def alerts(self, **kw):
        return exploitation.alerts(self.cfg, self.db, now=time.time(), **_seuils(**kw))

    def night(self):
        """The night of 2026-10-12: runners stopped on `pc`, one left on `vm`."""
        for name, host in (("a-dead", "pc"), ("a-mail", "pc"), ("a-lot", "pc"),
                           ("b-dead", "vm")):
            self.agent(name, host=host)
        self.db.execute("UPDATE agent_registry SET lease_expires_at = now() - interval "
                        "'5 minutes' WHERE name IN ('a-dead', 'b-dead')")
        self.db.execute("UPDATE agent_registry SET lease_owner = NULL, "
                        "lease_expires_at = NULL WHERE name = 'a-mail'")
        mail.send(self.db, "orch", "a-mail", "à lire")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '10 minutes'")
        lot = work.add(self.db, title="Lot du soir", assignee="a-lot", app="p")
        work.move(self.db, lot["id"], "build")
        for sql in ("UPDATE work_items SET created_at = now() - interval '8 hours',"
                    " updated_at = now() - interval '7 hours'",
                    "UPDATE work_item_events SET created_at = now() - interval '7 hours'",
                    "UPDATE work_item_milestones SET at = now() - interval '7 hours'"):
            self.db.execute(sql)
        return lot

    def seen(self, alerts):
        return {(a["type"], a.get("agent")) for a in alerts
                if a["type"] in host_holds.MUTED_TYPES + ("host_hold", "dead_runner")}

    def test_a_hold_mutes_its_agents_and_says_so(self):
        self.night()
        before = self.seen(self.alerts())
        self.assertLessEqual({("dead_runner", "a-dead"), ("idle_with_mail", "a-mail"),
                              ("stale_lot", "a-lot"), ("dead_runner", "b-dead")}, before)
        self.hold("pc")
        out = self.alerts()
        # r2 (P1): a lost lease stays loud, hold or not
        self.assertEqual(self.seen(out), {("dead_runner", "a-dead"), ("dead_runner", "b-dead"),
                                          ("host_hold", None)})
        line = _types(out, "host_hold")[0]
        self.assertEqual((line["host"], line["author"], line["reason"], line["agents"]),
                         ("pc", "human:proprio", "disk migration", ["a-dead", "a-lot", "a-mail"]))
        self.assertEqual(line["muted"], {"idle_with_mail": 1, "stale_lot": 1})
        self.assertEqual(line["value"], 2)
        self.assertIn("ameesh hosts pc --release", line["detail"])
        # past its end, the hold is ignored: everything is back, without cleanup
        self.expire()
        self.assertEqual(self.seen(self.alerts()), before)
        self.assertTrue(self.db.query("SELECT 1 FROM host_holds"))
        # lifted
        self.hold("pc")
        self.assertTrue(self.hosts.release("pc", author="human:proprio"))
        self.assertFalse(self.hosts.release("pc", author="human:proprio"))
        self.assertEqual(self.seen(self.alerts()), before)

    def test_an_agent_is_held_when_every_admitted_host_is(self):
        self.agent("multi", host="pc")
        self.agent("ailleurs", host="vm")
        self.db.execute("UPDATE agent_registry SET admitted_hosts = ARRAY['pc', 'vm'] "
                        "WHERE name = 'multi'")
        self.db.execute("UPDATE agent_registry SET admitted_hosts = ARRAY['pc'] "
                        "WHERE name = 'ailleurs'")
        self.db.execute("UPDATE agent_registry SET lease_owner = NULL, lease_expires_at = NULL")
        for name in ("multi", "ailleurs"):
            mail.send(self.db, "orch", name, "à lire")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '10 minutes'")
        self.hold("pc")
        waiting = {a["agent"] for a in _types(self.alerts(), "idle_with_mail")}
        self.assertEqual(waiting, {"multi"})       # it can still run on vm
        self.hold("vm")
        self.assertEqual(_types(self.alerts(), "idle_with_mail"), [])

    def test_idle_capacity_and_plan_leave_held_agents_out(self):
        self.agent("pc1", host="pc")
        self.agent("pc-orch", host="pc", status="stopped", owner="")
        self.agent("vm1", host="vm")
        # admitted on vm too, but running on the held host: never suggested
        self.agent("pc2", host="pc")
        self.db.execute("UPDATE agent_registry SET admitted_hosts = ARRAY['pc', 'vm'] "
                        "WHERE name = 'pc2'")
        work.add(self.db, title="à prendre")
        self.hold("pc")
        out = _types(self.alerts(orchestrators_declared=("pc-orch",)), "idle_capacity")
        self.assertEqual(out[0]["agents"], ["vm1"])
        self.assertIn("left out, their host on hold: pc2 on pc", out[0]["detail"])
        self.assertNotIn("wake the orchestrator pc-orch", out[0]["detail"])
        self.hold("vm")
        self.assertEqual(_types(self.alerts(), "idle_capacity"), [])
        # a plan whose agents are all held loses nothing by negligence
        # #2648 : 3/7 écoulés, rythme 53 % − 10 points de réserve = 43 % ;
        # 10 % utilisés laissent l'écart de 25 points qui alerte.
        self.jauge("claude", "seven_day", 0.10, 4 * JOUR, 7 * JOUR, account="primaire")
        self.assertEqual(_types(self.alerts(), "plan_underused"), [])
        self.hosts.release("vm", author="human:proprio")
        self.assertEqual(len(_types(self.alerts(), "plan_underused")), 1)

    def test_cli_hold_and_release(self):
        # as for `work set-app`: a human, an orchestrator or a design agent
        proc = self.mesh("hosts", "pc", "--hold", "--until", "2h", "--reason", "migration")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("say who holds", proc.stderr)
        self.agent("pc1", host="pc")
        proc = self.mesh("hosts", "pc", "--hold", "--until", "2h", "--reason", "migration",
                         "--actor", "pc1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("hold refused: pc1 is neither a human", proc.stderr)
        self.assertEqual(host_holds.live(self.db), {})
        proc = self.mesh("hosts", "pc", "--hold", "--until", "2h", "--reason", "migration",
                         "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("host pc on hold until", proc.stdout)
        hold = host_holds.live(self.db)["pc"]
        self.assertEqual((hold["reason"], hold["author"]), ("migration", "human:proprio"))
        self.assertAlmostEqual(hold["until_ts"], time.time() + 2 * HEURE, delta=60)
        proc = self.mesh("hosts", "pc", "--json")
        self.assertEqual(json.loads(proc.stdout.splitlines()[0])["hold"]["reason"], "migration")
        self.assertIn("ON HOLD", self.mesh("hosts", "pc").stdout)
        for args in (("pc", "--hold", "--reason", "x"),                 # no end
                     ("pc", "--hold", "--until", "2h"),                 # no reason
                     ("pc", "--hold", "--until", "3d", "--reason", "x"),
                     ("--hold", "--until", "2h", "--reason", "x"),       # no host
                     ("pc", "--until", "2h")):
            proc = self.mesh("hosts", *args)
            self.assertEqual(proc.returncode, 2, args)
        proc = self.mesh("hosts", "pc", "--release", "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hold lifted", proc.stdout)
        self.assertEqual(self.mesh("hosts", "pc", "--release", "--actor",
                                   "human:proprio").returncode, 1)
        self.assertEqual(host_holds.live(self.db), {})
        # r2 (P5): every gesture is kept, in the same transaction as the change
        self.assertEqual([(e["host"], e["action"], e["author"], e["reason"])
                          for e in self.hosts.hold_events()],
                         [("pc", "hold", "human:proprio", "migration"),
                          ("pc", "release", "human:proprio", None)])

    def test_cli_refuses_an_unknown_host(self):
        # r2 (P4): neither a Host of the canon nor a host of the registry
        proc = self.mesh("hosts", "does-not-exist", "--hold", "--until", "2h", "--reason",
                         "x", "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("neither a Host of the canon nor a host of the registry", proc.stderr)
        self.assertEqual(host_holds.live(self.db), {})
        self.assertNotIn("does-not-exist", self.mesh("hosts").stdout)

    def test_a_replaced_or_lifted_hold_keeps_its_history(self):
        # r2 (P5)
        self.hold("pc", hours=1)
        self.hosts.hold("pc", seconds=HEURE, reason="second", author="human:autre")
        self.hosts.release("pc", author="human:proprio")
        self.assertEqual([(e["action"], e["author"], e["reason"])
                          for e in self.hosts.hold_events("pc")],
                         [("hold", "human:proprio", "disk migration"),
                          ("hold", "human:autre", "second"),
                          ("release", "human:proprio", None)])

    def test_the_end_is_bounded_on_database_time(self):
        # r2 (P3): the caller's clock decides nothing
        db_now = float(self.db.query("SELECT extract(epoch from now())::float8 AS db_now")
                       [0]["db_now"])
        hold = self.hosts.hold("pc", seconds=2 * HEURE, reason="r", author="human:proprio")
        self.assertAlmostEqual(hold["until_ts"] - hold["created_ts"], 2 * HEURE, delta=0.01)
        self.assertAlmostEqual(hold["created_ts"], db_now, delta=60)
        # an instant past or beyond 24 h of database time is refused
        for until in (db_now - 60, db_now + 24 * HEURE + 120, db_now + 26 * HEURE):
            self.assertIsNone(self.hosts.hold("pc", until_ts=until, reason="r",
                                              author="human:proprio"), until)
        self.assertIsNone(self.hosts.hold("pc", seconds=25 * HEURE, reason="r",
                                          author="human:proprio"))
        self.assertAlmostEqual(host_holds.live(self.db)["pc"]["until_ts"],
                               hold["until_ts"], delta=0.01)
        # and the table itself refuses a longer one, whoever writes it
        with self.assertRaises(Exception):
            self.db.execute("INSERT INTO host_holds (host, reason, author, until) "
                            "VALUES ('vm', 'r', 'human:x', now() + interval '26 hours')")
        self.agent("pc1", host="pc")
        proc = self.mesh("hosts", "pc", "--hold", "--reason", "x", "--actor", "human:proprio",
                         "--until", time.strftime("%Y-%m-%dT%H:%M:%S",
                                                  time.localtime(db_now + 26 * HEURE)))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("database time", proc.stderr)


class PressureTest(_Base):
    def reading(self, host, *, mem):
        self.db.execute(
            "INSERT INTO host_resources (host, sampled_at, mem_available_bytes, "
            "swap_used_bytes, load1, cpu_count, disk_free_bytes, turns_in_progress) "
            "VALUES (%s, now(), %s, 0, 0.1, 4, %s, 0)", (host, mem, 50 * 1024 ** 3))

    def test_idle_capacity_never_suggests_a_host_under_pressure(self):
        self.agent("chaud1", host="chaud")
        self.agent("frais1", host="frais")
        self.reading("chaud", mem=100 * 1024 ** 2)
        self.reading("frais", mem=8 * 1024 ** 3)
        work.add(self.db, title="à prendre")
        out = _types(exploitation.alerts(self.cfg, self.db, now=time.time(), **_seuils()),
                     "idle_capacity")
        self.assertEqual(out[0]["agents"], ["frais1"])
        self.assertIn("left out, their host under pressure: chaud1 on chaud", out[0]["detail"])
        # a stale reading says nothing about the host now
        self.db.execute("UPDATE host_resources SET sampled_at = now() - interval '1 hour' "
                        "WHERE host = 'chaud'")
        out = _types(exploitation.alerts(self.cfg, self.db, now=time.time(), **_seuils()),
                     "idle_capacity")
        self.assertEqual(out[0]["agents"], ["chaud1", "frais1"])
        # every idle agent's host under pressure: nothing to suggest
        self.db.execute("DELETE FROM host_resources")
        self.reading("chaud", mem=100 * 1024 ** 2)
        self.reading("frais", mem=100 * 1024 ** 2)
        self.assertEqual(_types(exploitation.alerts(self.cfg, self.db, now=time.time(),
                                                    **_seuils()), "idle_capacity"), [])


class HeldHostTakesNoWorkTest(_MoveCase):
    """r2 (P2): a held host takes no lease, receives no relocated agent."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_holds, host_hold_events")
        self.hosts = storage.of(self.db).hosts

    def test_no_new_lease_on_a_held_host_the_live_one_renews(self):
        self._prepare()
        self.hosts.hold("atelier", seconds=HEURE, reason="r", author="human:proprio")
        self.assertEqual(registry.claimable(self.db, "atelier", require_responsible=False), [])
        self.assertIsNone(registry.claim(self.db, "ouvrier", "runner-a", 600))
        self.hosts.release("atelier", author="human:proprio")
        lease = registry.claim(self.db, "ouvrier", "runner-a", 600)
        self.assertIsNotNone(lease)
        # held meanwhile: the runner renews the lease it holds, takes no other
        self.hosts.hold("atelier", seconds=HEURE, reason="r", author="human:proprio")
        self.assertIsNotNone(registry.claim(self.db, "ouvrier", "runner-a", 600))
        self.assertIsNone(registry.claim(self.db, "ouvrier", "runner-b", 600))

    def test_nothing_moves_onto_a_held_host(self):
        _row, owner, epoch = self._pret()
        plan = self._plan()
        self.assertEqual(plan["target"], "banc")
        self.hosts.hold("banc", seconds=HEURE, reason="r", author="human:proprio")
        # the healthy, held host is no candidate
        self.assertIsNone(self._plan())
        # and the write refuses it, even from a plan made before the hold
        self.assertIsNone(relocation.move(self.db, registry.get(self.db, "ouvrier"), plan,
                                          current_host="atelier", owner=owner, epoch=epoch))
        self.assertEqual(registry.get(self.db, "ouvrier")["host"], "atelier")


class HeldHostIntakeTest(test_l119_backlog._Base):
    def test_automatic_intake_skips_a_held_host(self):
        # r2 (P2): its live idle agents stay out of automatic work
        self.agent("pc1", host="pc")
        self.element("dette", 80)
        hosts = storage.of(self.db).hosts
        hosts.hold("pc", seconds=HEURE, reason="r", author="human:proprio")
        self.assertEqual(self.take(dry_run=True), [])
        hosts.release("pc", author="human:proprio")
        self.assertEqual([t["agent"] for t in self.take(dry_run=True)], ["pc1"])


class HeldHostAttachTest(_MoveCase):
    def test_no_interactive_lease_on_a_held_host(self):
        # r3 (P2): `ameesh attach` takes no new lease on a held host either
        self._prepare()
        hosts = storage.of(self.db).hosts
        hosts.hold("atelier", seconds=HEURE, reason="r", author="human:proprio")
        self.assertIsNone(registry.attach_claim(self.db, "ouvrier", "attach-a", 600))
        hosts.release("atelier", author="human:proprio")
        self.assertIsNotNone(registry.attach_claim(self.db, "ouvrier", "attach-a", 600))


class HoldMigrationTest(_Base):
    #: 0392 as applied by r1: an applied migration is immutable
    R1_0392 = "83939c7cd42cbd0347ca12c8a4c3265ec7ee2bc65067494c2fd527e44ddf4c56"

    def test_a_base_that_applied_r1_upgrades(self):
        # r3 (P2): 0392 is r1's, byte for byte; 0398 upgrades it, repeatably
        from ameesh import migrations
        found = {m.version: m for m in migrations.discover()}
        self.assertEqual(found[392].checksum, self.R1_0392)
        # a base in r1's state: no history, no bound, one hold set by r1
        self.db.execute("DROP TABLE host_hold_events")
        self.db.execute("ALTER TABLE host_holds DROP CONSTRAINT host_holds_until_bounded")
        self.db.execute("TRUNCATE host_holds")
        self.db.execute("INSERT INTO host_holds (host, reason, author, until) VALUES "
                        "('pc', 'r1', 'human:x', now() + interval '30 hours'), "
                        "('vm', 'r1', 'human:x', now() + interval '2 hours')")
        for _ in range(2):
            self.db.script(found[398].sql)
        holds = host_holds.live(self.db)
        self.assertAlmostEqual(holds["pc"]["until_ts"] - holds["pc"]["created_ts"],
                               24 * HEURE, delta=1)
        self.assertAlmostEqual(holds["vm"]["until_ts"] - holds["vm"]["created_ts"],
                               2 * HEURE, delta=1)
        with self.assertRaises(Exception):
            self.db.execute("UPDATE host_holds SET until = created_at + interval '25 hours'")
        hosts = storage.of(self.db).hosts
        self.assertTrue(hosts.release("pc", author="human:proprio"))
        self.assertEqual([e["action"] for e in hosts.hold_events()], ["release"])


class LinkedHoldTest(_Base):
    """#10012: a hold tied to a lot — reminder before its end, alert after it
    while the lot is still open."""

    TYPES = ("host_hold_expiring", "host_hold_expired_cause_open")

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_holds, host_hold_events")
        self.hosts = storage.of(self.db).hosts

    def a_lot(self, state="build"):
        item = work.add(self.db, title="The lot the hold waits on", app="p",
                        source="test-10012")
        if state != "intake":
            work.move(self.db, item["id"], state)
        return item["id"]

    def hold(self, lot, *, host="pc", hours=2.0, author="human:proprio"):
        return self.hosts.hold(host, seconds=hours * HEURE,
                               reason="waiting for the lot", author=author,
                               work_id=lot)

    def expire(self):
        self.db.execute("UPDATE host_holds SET created_at = now() - interval '2 hours', "
                        "until = now() - interval '1 second'")

    def alerts(self):
        return exploitation.alerts(self.cfg, self.db, now=time.time(), **_seuils())

    def linked(self, kind):
        return [a for a in self.alerts() if a["type"] == kind]

    def test_tied_hold_expired_with_an_open_lot_alerts(self):
        lot = self.a_lot()
        self.assertIsNotNone(self.hold(lot))
        self.expire()
        out = self.linked("host_hold_expired_cause_open")
        self.assertEqual(len(out), 1)
        alert = out[0]
        self.assertEqual((alert["host"], alert["lot"], alert["author"]),
                         ("pc", lot, "human:proprio"))
        self.assertEqual(alert["lot_state"], "build")
        self.assertIn("still build", alert["detail"])
        self.assertIn("--lot %d" % lot, alert["detail"])
        self.assertIn("ameesh hosts pc --hold", alert["detail"])

    def test_a_delivered_or_closed_lot_raises_nothing(self):
        lot = self.a_lot()
        self.hold(lot)
        self.expire()
        self.assertEqual(len(self.linked("host_hold_expired_cause_open")), 1)
        # "merged" is the pre-0518 spelling: the trigger records the
        # development delivery stage and persists `delivered`.
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s", (lot,))
        self.assertEqual(self.linked("host_hold_expired_cause_open"), [])
        self.db.execute("UPDATE work_items SET state = 'closed', close_reason = 'done' "
                        "WHERE id = %s", (lot,))
        self.assertEqual(self.linked("host_hold_expired_cause_open"), [])

    def test_only_the_last_hour_before_the_end_reminds(self):
        lot = self.a_lot()
        self.hold(lot)
        self.db.execute("UPDATE host_holds SET until = now() + interval '2 hours'")
        self.assertEqual(self.linked("host_hold_expiring"), [])
        self.db.execute("UPDATE host_holds SET until = now() + interval '30 minutes'")
        out = self.linked("host_hold_expiring")
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["host"], out[0]["lot"], out[0]["author"]),
                         ("pc", lot, "human:proprio"))
        self.assertEqual(out[0]["lot_state"], "build")
        self.assertAlmostEqual(out[0]["value"], 1800, delta=90)
        # the remaining seconds are rendered as minutes, not as seconds
        self.assertIn("(in 30 min)", out[0]["detail"])
        self.assertNotIn("1800 min", out[0]["detail"])
        # the end passing replaces the reminder with the expiry alert
        self.expire()
        self.assertEqual(self.linked("host_hold_expiring"), [])
        self.assertEqual(len(self.linked("host_hold_expired_cause_open")), 1)

    def test_a_hold_without_a_lot_is_unchanged(self):
        self.hosts.hold("pc", seconds=HEURE, reason="r", author="human:proprio")
        self.assertIsNone(host_holds.live(self.db)["pc"]["work_id"])
        self.expire()
        types = {a["type"] for a in self.alerts()}
        for kind in self.TYPES:
            self.assertNotIn(kind, types)

    def test_the_previous_writer_still_writes_and_the_link_stays_null(self):
        # 0652 adds a nullable column: the N-1 writer (which never names it)
        # is accepted, the new reader keeps that hold and does not alert.
        self.previous_write(
            "INSERT INTO host_holds (host, reason, author, until) VALUES "
            "('vm', 'old writer', 'human:x', now() + interval '2 hours')",
            added=("work_id",))
        self.assertIsNone(host_holds.live(self.db)["vm"]["work_id"])
        self.assertEqual(storage.of(self.db).hosts.linked_holds(), [])
        self.assertEqual([a for a in self.alerts() if a["type"] in self.TYPES], [])

    def test_cli_links_a_lot(self):
        self.agent("pc1", host="pc")            # known host: canon or registry
        lot = self.a_lot()
        proc = self.mesh("hosts", "pc", "--hold", "--until", "2h", "--reason", "r",
                         "--lot", str(lot), "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tied to lot #%d" % lot, proc.stdout)
        hold = host_holds.live(self.db)["pc"]
        self.assertEqual(hold["work_id"], lot)
        self.assertIn("lot #%d" % lot, self.mesh("hosts", "pc").stdout)
        # an unknown lot is refused, nothing is held
        proc = self.mesh("hosts", "pc", "--hold", "--until", "2h", "--reason", "r",
                         "--lot", "999999999", "--actor", "human:proprio")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no lot #999999999", proc.stderr)
        self.assertEqual(host_holds.live(self.db)["pc"]["work_id"], lot)
        # --lot goes with --hold, never with --release or alone
        for args in (("pc", "--release", "--actor", "human:proprio", "--lot", str(lot)),
                     ("pc", "--lot", str(lot))):
            proc = self.mesh("hosts", *args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertIn("with --hold", proc.stderr)

    def test_the_brief_reaches_the_hold_author(self):
        from ameesh import alert_briefs
        lot = self.a_lot()
        self.agent("holder", host="pc")
        self.hold(lot, author="holder")
        self.db.execute("UPDATE host_holds SET until = now() + interval '30 minutes'")
        alerts = self.linked("host_hold_expiring")
        self.assertEqual(len(alerts), 1)
        self.assertIsNone(alerts[0].get("responsible"))   # an agent: the brief
        listing = storage.of(self.db).operations.listing()
        briefs = alert_briefs.briefs(alerts[0], listing)
        self.assertIn("holder", briefs)
        self.assertIn("hold expires", briefs["holder"])

    def test_a_human_author_is_the_push_recipient(self):
        from ameesh import notify
        # the two types are mandatory (MANDATORY_TYPES), so an explicit
        # `notify.types` cannot silence them; the human author is the alert's
        # `responsible`, so the reminder does not depend on the agent registry
        # to reach them.
        self.assertIn("host_hold_expiring", notify.MANDATORY_TYPES)
        self.assertIn("host_hold_expired_cause_open", notify.MANDATORY_TYPES)
        lot = self.a_lot()
        self.hold(lot, author="human:proprio")
        self.db.execute("UPDATE host_holds SET until = now() + interval '30 minutes'")
        alert = self.linked("host_hold_expiring")[0]
        self.assertEqual(alert.get("responsible"), "human:proprio")
        router = notify.Router(self.cfg, self.db,
                               notify.NotifyConfig(default_human="human:defaut"))
        self.assertEqual(router.resolve(alert), ("human:proprio", "alerte"))
        self.expire()
        expired = self.linked("host_hold_expired_cause_open")[0]
        self.assertEqual(expired.get("responsible"), "human:proprio")

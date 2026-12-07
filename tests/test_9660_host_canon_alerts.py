# SPDX-License-Identifier: AGPL-3.0-only
"""#9660 (manaty/ameesh#6891): the host-canon pass — a canon refused or a gate
closed on a host whose runner still publishes (mac-ellietpk, 14 silent days)."""
import json
import time
import unittest

from ameesh import exploitation, host_canon_alerts as subject, notify, storage

from .support import PgTestCase

NOW = 2_000_000.0
GRACE = subject.DEFAULT_GRACE_S
DAY = 86400.0


def state(**extra):
    return dict(dict(host="mac", canon="contoso", status="invalid",
                     diagnostic="project-modules-invalid (home:federation.yaml): "
                                "unknown installed module: contoso",
                     refused_commit=None, last_good_commit="a" * 40,
                     status_since_ts=NOW - GRACE - 60), **extra)


def agent(**extra):
    return dict(dict(name="contoso-dev", host="mac", canon="contoso", mode="execute",
                     status="idle", lease_expires_ts=NOW - 600,
                     last_turn_ts=NOW - 3600), **extra)


class ProjectTest(unittest.TestCase):
    def alerts(self, states=None, agents=None, readings=None, **kw):
        kw.setdefault("responsibles", {"mac": "human:ellie"})
        return subject.project(
            [state()] if states is None else states,
            {"mac": {"sampled_ts": NOW - 30}} if readings is None else readings,
            [agent()] if agents is None else agents, NOW, **kw)

    def test_invalid_after_grace_alerts_the_responsible_with_reason_and_commit(self):
        alert, = self.alerts()
        self.assertEqual(alert["type"], "host_canon_invalid")
        self.assertEqual((alert["host"], alert["canon"]), ("mac", "contoso"))
        self.assertEqual(alert["responsible"], "human:ellie")
        self.assertEqual(alert["reason"], "project-modules-invalid")
        self.assertEqual(alert["commit"], "a" * 40)
        self.assertEqual(alert["agents"], ["contoso-dev"])
        for text in ("project-modules-invalid", "aaaaaaaaaaaa", "contoso-dev", "ameesh hosts mac"):
            self.assertIn(text, alert["detail"])

    def test_nothing_before_the_grace(self):
        self.assertEqual(self.alerts([state(status_since_ts=NOW - GRACE + 60)]), [])
        self.assertEqual(self.alerts([state(status_since_ts=None)]), [])

    def test_back_to_ok_clears(self):
        self.assertEqual(self.alerts([state(status="ok", diagnostic="")]), [])

    def test_host_without_admitted_agent_raises_nothing(self):
        for agents in ([], [agent(host="other")], [agent(mode="externe")],
                       [agent(status="stopped")], [agent(retired_ts=NOW - 10)],
                       [agent(operator_paused=True)]):
            with self.subTest(agents=agents):
                self.assertEqual(self.alerts(agents=agents,
                                             states=[state(status_since_ts=NOW - 30 * DAY)]),
                                 [])

    def test_canon_of_no_admitted_agent_is_ignored(self):
        self.assertEqual(self.alerts([state(canon="other")]), [])

    def test_refused_by_a_module_carries_the_refused_commit(self):
        alert, = self.alerts([state(refused_commit="b" * 40)])
        self.assertEqual((alert["reason"], alert["commit"]), ("refused", "b" * 40))

    def test_canon_alert_needs_no_fresh_reading(self):
        """B cx (#9660): a runner gone silent does not hide a refused canon."""
        for readings in ({"mac": {"sampled_ts": NOW - 3600}}, {}):
            with self.subTest(readings=readings):
                alert, = self.alerts(readings=readings)
                self.assertEqual(alert["type"], "host_canon_invalid")
                self.assertIn("no fresh reading", alert["detail"])

    def test_held_or_drained_host_is_quiet(self):
        self.assertEqual(self.alerts(excluded={"mac"}), [])

    def test_fleet_operator_gets_its_own_alert(self):
        host, operator = self.alerts(operator="human:smichea")
        self.assertEqual((host["responsible"], host["recipient"]), ("human:ellie", "host"))
        self.assertEqual((operator["responsible"], operator["recipient"]),
                         ("human:smichea", "operator"))
        self.assertNotEqual(exploitation.alert_key(host), exploitation.alert_key(operator))
        # the operator who is the host's responsible is told once
        self.assertEqual(len(self.alerts(operator="human:ellie")), 1)

    def test_gate_closed_after_no_lease_for_a_day(self):
        silent = agent(lease_expires_ts=NOW - DAY - 60, last_turn_ts=NOW - 2 * DAY)
        alert, = self.alerts(states=[], agents=[silent])
        self.assertEqual(alert["type"], "host_gate_closed")
        self.assertEqual(alert["since"], NOW - DAY - 60)
        self.assertEqual(alert["responsible"], "human:ellie")
        # the gate case needs a living runner: a silent host is host_unsampled
        self.assertEqual(self.alerts(states=[], agents=[silent],
                                     readings={"mac": {"sampled_ts": NOW - 3600}}), [])
        recent = agent(lease_expires_ts=NOW - DAY + 60)
        self.assertEqual(self.alerts(states=[], agents=[silent, recent]), [])
        # a live lease (expiry in the future) is a lease held now
        self.assertEqual(self.alerts(states=[], agents=[agent(lease_expires_ts=NOW + 60,
                                                              last_turn_ts=None)]), [])
        # nothing known about the leases: no guess
        self.assertEqual(self.alerts(states=[], agents=[agent(lease_expires_ts=None,
                                                              last_turn_ts=None)]), [])

    def test_one_cause_one_alert(self):
        silent = agent(lease_expires_ts=NOW - 14 * DAY, last_turn_ts=NOW - 14 * DAY)
        alert, = self.alerts(agents=[silent])
        self.assertEqual(alert["type"], "host_canon_invalid")

    def test_key_is_stable_while_the_episode_lasts(self):
        first, = self.alerts()
        later, = subject.project([state(diagnostic="project-modules-invalid: other")],
                                 {"mac": {"sampled_ts": NOW + 3570}}, [agent()], NOW + 3600,
                                 responsibles={"mac": "human:ellie"})
        self.assertEqual(exploitation.alert_key(first), exploitation.alert_key(later))

    def test_types_are_declared_and_pushed_by_default(self):
        for kind in subject.TYPES:
            self.assertIn(kind, exploitation.ALERT_TYPES)
            self.assertIn(kind, notify.DEFAULT_TYPES)
            self.assertIn(kind, notify.TYPE_LABELS)

    def test_hosts_after_the_bound_are_examined(self):
        """B cx (#9660): hosts without agents, earlier by name, never hide a
        later host."""
        many = {"h%03d" % i: {"sampled_ts": NOW} for i in range(subject.MAX_HOSTS + 10)}
        late = sorted(many)[-1]
        alert, = self.alerts([state(host=late, canon="")],
                             [agent(host=late, canon="")], many, responsibles={})
        self.assertEqual(alert["host"], late)

    def fleet(self, extra=10):
        many = {"h%03d" % i: {"sampled_ts": NOW} for i in range(subject.MAX_HOSTS + extra)}
        agents = [agent(name="a%03d" % i, host=h, canon="")
                  for i, h in enumerate(sorted(many))]
        # later names have the oldest episodes: they are alerted one by one
        states = [state(host=h, canon="", status_since_ts=NOW - 10 * DAY + i)
                  for i, h in enumerate(sorted(many, reverse=True))]
        # two responsible humans share the fleet
        responsibles = {h: "human:resp-%d" % (i % 2) for i, h in enumerate(sorted(many))}
        return many, agents, states, responsibles

    def test_overflow_reaches_each_responsible_with_reason_and_commit(self):
        """B cx/ds (#9660): beyond the bound, every responsible human gets its
        hosts, each with its reason and commit; the operator gets them all."""
        many, agents, states, responsibles = self.fleet()
        out = self.alerts(states, agents, many, responsibles=responsibles,
                          operator="human:smichea")
        single = [a for a in out if a.get("host") and a["recipient"] == "host"]
        self.assertEqual(len(single), subject.MAX_HOSTS)
        self.assertIn(sorted(many)[-1], {a["host"] for a in single})
        overflow = [a for a in out if a["recipient"] == "overflow"]
        self.assertEqual({a["responsible"] for a in overflow},
                         {"human:resp-0", "human:resp-1"})
        beyond = set(sorted(many)[:10])
        for alert in overflow:
            self.assertEqual(set(alert["hosts"]),
                             {h for h in beyond if responsibles[h] == alert["responsible"]})
            for cause in alert["causes"]:
                self.assertEqual((cause["reason"], cause["commit"]),
                                 ("project-modules-invalid", "a" * 40))
            self.assertIn("project-modules-invalid", alert["detail"])
        operator, = [a for a in out if a["recipient"] == "overflow-operator"]
        self.assertEqual(set(operator["hosts"]), beyond)
        self.assertFalse(beyond & {a["host"] for a in single})
        # stable: the same causes give the same alerts at the next pass
        again = self.alerts(states, agents, many, responsibles=responsibles,
                            operator="human:smichea")
        self.assertEqual([exploitation.alert_key(a) for a in out],
                         [exploitation.alert_key(a) for a in again])

    def test_a_host_entering_the_overflow_makes_a_new_mail(self):
        many, agents, states, responsibles = self.fleet(extra=0)
        before = {exploitation.alert_key(a) for a in self.alerts(
            states, agents, many, responsibles=responsibles, operator="human:smichea")}
        self.assertEqual(len(before), subject.MAX_HOSTS * 2)
        many["h999"] = {"sampled_ts": NOW}
        agents.append(agent(name="a999", host="h999", canon=""))
        states.append(state(host="h999", canon="", status_since_ts=NOW - DAY))
        responsibles["h999"] = "human:resp-0"
        after = self.alerts(states, agents, many, responsibles=responsibles,
                            operator="human:smichea")
        new = [a for a in after if exploitation.alert_key(a) not in before]
        self.assertEqual({(a["recipient"], a["responsible"]) for a in new},
                         {("overflow", "human:resp-0"),
                          ("overflow-operator", "human:smichea")})
        for alert in new:
            self.assertEqual(alert["hosts"], ["h999"])
        # one more host in an already sent overflow changes its key too
        many["h998"] = {"sampled_ts": NOW}
        agents.append(agent(name="a998", host="h998", canon=""))
        states.append(state(host="h998", canon="", status_since_ts=NOW - DAY + 1))
        responsibles["h998"] = "human:resp-0"
        keys = {exploitation.alert_key(a) for a in after}
        later = self.alerts(states, agents, many, responsibles=responsibles)
        grown, = [a for a in later if a["recipient"] == "overflow"]
        self.assertEqual(grown["hosts"], ["h998", "h999"])
        self.assertNotIn(exploitation.alert_key(grown), keys)

    def test_overflow_key_follows_each_cause(self):
        """B cx (#9660): a second canon refused on a host already in the
        overflow, or a refused commit that changes, is a new mail; unchanged
        causes keep their key."""
        many, agents, states, responsibles = self.fleet(extra=1)
        late = sorted(many)[0]                  # newest episode: in the overflow
        agents.append(agent(name="b-late", host=late, canon="other"))

        def overflow(states):
            out = self.alerts(states, agents, many, responsibles=responsibles,
                              operator="human:smichea")
            return {a["recipient"]: exploitation.alert_key(a) for a in out
                    if a["recipient"].startswith("overflow")}

        first = overflow(states)
        self.assertEqual(set(first), {"overflow", "overflow-operator"})
        self.assertEqual(overflow(list(states)), first)          # unchanged: same key
        second = states + [state(host=late, canon="other",
                                 status_since_ts=NOW - 2 * DAY)]
        added = overflow(second)
        for role in first:
            self.assertNotEqual(added[role], first[role])
        refused = [dict(s, refused_commit="c" * 40) if s["host"] == late
                   and s["canon"] == "other" else s for s in second]
        changed = overflow(refused)
        for role in first:
            self.assertNotEqual(changed[role], added[role])

    def test_overflow_cause_changing_type_is_a_new_mail(self):
        """B ds (#9660, repro dev3): a host of the overflow whose canon comes
        back ok while its gate stays closed keeps hosts and the oldest start,
        yet its new cause is a new mail."""
        hosts = ["h%03d" % i for i in range(subject.MAX_HOSTS + 2)]
        readings = {h: {"sampled_ts": NOW} for h in hosts}
        kept = [state(host=h, canon="", status_since_ts=NOW - 20 * DAY + i)
                for i, h in enumerate(hosts[:subject.MAX_HOSTS])]
        h064, h065 = hosts[subject.MAX_HOSTS:]
        agents = [agent(name="a" + h, host=h, canon="") for h in hosts]
        responsibles = {h: "human:r" for h in hosts}

        def key(states, agents):
            overflow, = [a for a in self.alerts(states, agents, readings,
                                                responsibles=responsibles)
                         if a["recipient"] == "overflow"]
            return overflow["hosts"], exploitation.alert_key(overflow)

        hosts_before, before = key(
            kept + [state(host=h064, canon="", status_since_ts=NOW - 9 * DAY),
                    state(host=h065, canon="", status_since_ts=NOW - 10 * DAY)], agents)
        closed = [agent(name="a" + h, host=h, canon="", lease_expires_ts=None,
                        last_turn_ts=None, created_ts=NOW - 2 * DAY)
                  if h == h064 else a for h, a in zip(hosts, agents)]
        hosts_after, after = key(
            kept + [state(host=h065, canon="", status_since_ts=NOW - 10 * DAY)], closed)
        self.assertEqual(hosts_before, hosts_after)
        self.assertNotEqual(before, after)

    def test_refused_commit_change_is_a_new_mail(self):
        first, = self.alerts([state(refused_commit="b" * 40)])
        second, = self.alerts([state(refused_commit="c" * 40)])
        self.assertNotEqual(exploitation.alert_key(first), exploitation.alert_key(second))

    def test_never_leased_agent_falls_back_on_its_creation(self):
        """B ds (#9660): an admitted agent that never held a lease nor ran a
        turn is dated by its creation, so the closed gate is seen."""
        fresh = agent(lease_expires_ts=None, last_turn_ts=None, created_ts=NOW - 2 * DAY)
        alert, = self.alerts(states=[], agents=[fresh])
        self.assertEqual((alert["type"], alert["since"]), ("host_gate_closed", NOW - 2 * DAY))


class StatusSinceDbTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM canon_state WHERE host = 'mac'")

    def since(self):
        row, = storage.of(self.db).canon.status_rows("mac")
        return row["status_since_ts"]

    def record(self, status):
        storage.of(self.db).canon.record_state(
            "mac", status, root="/c", source="git", commit=None, good=False,
            diagnostic="project-modules-invalid: x" if status != "ok" else "", canon="contoso")

    def test_since_moves_only_with_the_status(self):
        self.record("invalid")
        first = self.since()
        self.assertIsNotNone(first)
        self.db.execute("UPDATE canon_state SET status_since = now() - interval '2 hours' "
                        "WHERE host = 'mac'")
        old = self.since()
        self.record("invalid")              # same status: the episode goes on
        self.assertEqual(self.since(), old)
        self.record("unreadable")           # another status: a new instant
        self.assertGreater(self.since(), old + 3600)

    def test_previous_writer_moves_it_too(self):
        self.record("invalid")
        self.db.execute("UPDATE canon_state SET status_since = now() - interval '2 hours' "
                        "WHERE host = 'mac'")
        old = self.since()
        self.previous_update("canon_state", {"status": "ok", "diagnostic": ""},
                             where={"host": "mac", "canon": "contoso"}, added=("status_since",))
        self.assertGreater(self.since(), old + 3600)

    def test_pass_and_hosts_view_over_the_base(self):
        self.record("invalid")
        self.db.execute("UPDATE canon_state SET status_since = now() - interval '2 hours' "
                        "WHERE host = 'mac'")
        now = time.time()
        listing = [agent(lease_expires_ts=now - 600, last_turn_ts=now - 3600)]
        alert, = subject.alerts(self.cfg, self.db, listing, now, canons=[],
                                readings={"mac": {"sampled_ts": now - 10}})
        self.assertEqual(alert["type"], "host_canon_invalid")
        self.assertGreaterEqual(alert["value"], 7000)
        # back to ok: nothing
        self.record("ok")
        self.assertEqual(subject.alerts(self.cfg, self.db, listing, now, canons=[],
                                        readings={"mac": {"sampled_ts": now - 10}}), [])

    def test_listing_carries_the_creation(self):
        self.db.execute("INSERT INTO agent_registry (name, host, status) VALUES "
                        "('contoso-new-9660', 'mac', 'idle') ON CONFLICT (name) DO NOTHING")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = 'contoso-new-9660'")
        row, = [r for r in storage.of(self.db).operations.listing()
                if r["name"] == "contoso-new-9660"]
        self.assertIsNotNone(row["created_ts"])

    def test_hosts_shows_canon_state_and_last_lease(self):
        self.record("invalid")
        self.db.execute(
            "INSERT INTO agent_registry (name, host, canon, status, lease_owner, "
            " lease_expires_at, created_at) VALUES ('contoso-dev-9660', 'mac', 'contoso', 'idle', "
            " 'r', now() - interval '3 hours', now() - interval '5 days') "
            "ON CONFLICT (name) DO NOTHING")
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = 'contoso-dev-9660'")
        text = self.mesh("hosts", "mac")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("canon      contoso invalid since", text.stdout)
        self.assertIn("project-modules-invalid", text.stdout)
        self.assertIn("leases     last lease 3h ago (contoso-dev-9660)", text.stdout)
        proc = self.mesh("hosts", "mac", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view, = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(view["canon_states"][0]["status"], "invalid")
        self.assertEqual(view["leases"]["agents"], ["contoso-dev-9660"])


if __name__ == "__main__":
    unittest.main()

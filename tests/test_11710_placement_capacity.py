# SPDX-License-Identifier: AGPL-3.0-only
"""#11710 — placement priority, drain guard, capacity target and resident loops."""
from __future__ import annotations

import contextlib
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from ameesh import capacity_plan as plan
from ameesh import capacity_target, host_priority, host_release, notify
from ameesh import prevalidation_calls, review_designation as rd
from ameesh import role_run, role_timers, storage
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto


class HostPriorityTest(unittest.TestCase):
    def test_governance_first_then_default_then_burst(self):
        key = host_priority.ranker(
            governance={"ag2"}, burst={"ag3"}, loads={})
        ordered = sorted(["ag3", "ag1", "ag2"], key=key)
        self.assertEqual(ordered, ["ag2", "ag1", "ag3"])
        self.assertEqual(key("ag2")[0], host_priority.GOVERNANCE_RANK)
        self.assertEqual(key("ag1")[0], host_priority.DEFAULT_RANK)
        self.assertEqual(key("ag3")[0], host_priority.BURST_RANK)

    def test_load_score_uses_load_per_core_and_psi(self):
        light = host_priority.load_score(
            {"load1": 1.0, "cpu_count": 4, "psi_cpu_some": 5.0,
             "psi_mem_some": 2.0})
        heavy = host_priority.load_score(
            {"load1": 8.0, "cpu_count": 4, "psi_cpu_some": 40.0,
             "psi_mem_some": 10.0})
        self.assertIsNotNone(light)
        self.assertLess(light, heavy)
        self.assertIsNone(host_priority.load_score({}))
        self.assertIsNone(host_priority.load_score(None))

    def test_lighter_host_wins_tie_inside_the_same_class(self):
        key = host_priority.ranker(
            governance=(), burst=(), loads={"a": 0.9, "b": 0.1})
        self.assertEqual(sorted(["a", "b"], key=key), ["b", "a"])

    def test_burst_hosts_are_only_the_declared_burst_cards(self):
        canon = SimpleNamespace(hosts=[
            SimpleNamespace(title="ag2",
                            fiche=SimpleNamespace(data={"capacity": "baseline"})),
            SimpleNamespace(title="ag3",
                            fiche=SimpleNamespace(data={"capacity": "burst"})),
        ])
        self.assertEqual(host_priority.burst_hosts(
            canons=[canon], hosts=["ag2", "ag3"]), {"ag3"})
        # sans carte, aucun hôte n'est déclaré burst (pas de classification
        # par défaut dans l'ordre de placement)
        self.assertEqual(host_priority.burst_hosts(
            canons=[], hosts=["ag2", "ag3"]), set())

    def test_governance_from_listing_ignores_preference_retired_and_stopped(self):
        rows = [
            {"name": "a", "host": "ag2", "releve": "election"},
            {"name": "b", "host": "ag3", "releve": "preference"},
            {"name": "c", "host": "ag4", "releve": "election", "retired_ts": 1},
            {"name": "d", "host": "ag5", "releve": "election", "status": "stopped"},
        ]
        self.assertEqual(host_priority.governance_hosts_from_listing(rows), {"ag2"})


def _agent(name, host, **over):
    row = dict(name=name, host=host, admitted_hosts=[host], releve="hote",
               mode="execute", status="idle", actionable_lots=0, unread=0,
               has_pending_prompt=False, restart_requested_ts=None,
               projects=["ameesh"])
    row.update(over)
    return row


def _control(host, **over):
    row = dict(host=host, mode="draining", claims_open=False, automatic=True)
    row.update(over)
    return row


def _wake_lot(ident=1):
    return {"id": ident, "state": "requested", "type": "evolution",
            "app": "ameesh", "assignee": None}


class WakePriorityTest(unittest.TestCase):
    def test_startable_lot_wakes_governance_host_before_a_bigger_burst(self):
        listing = [
            _agent("b1", "ag3"), _agent("b2", "ag3"),
            _agent("g1", "ag2"),
        ]
        controls = {"hub": {"host": "hub", "mode": "available"},
                    "ag2": _control("ag2"), "ag3": _control("ag3")}
        chosen = host_release._unassigned_wake_hosts(
            listing, controls, [_wake_lot()], known_hosts=set(controls), holds={},
            governance={"ag2"}, burst={"ag3"}, loads={})
        self.assertEqual(chosen, {"ameesh": "ag2"})

    def test_burst_host_is_woken_last(self):
        listing = [_agent("b1", "ag3"), _agent("b2", "ag3"),
                   _agent("d1", "ag1")]
        controls = {"hub": {"host": "hub", "mode": "available"},
                    "ag1": _control("ag1"), "ag3": _control("ag3")}
        chosen = host_release._unassigned_wake_hosts(
            listing, controls, [_wake_lot()], known_hosts=set(controls), holds={},
            governance=(), burst={"ag3"}, loads={})
        self.assertEqual(chosen, {"ameesh": "ag1"})
        # with only the burst host left it is still woken (a startable lot
        # wakes one host; burst last is a preference, never a refusal)
        only_burst = {"hub": {"host": "hub", "mode": "available"},
                      "ag3": _control("ag3")}
        chosen = host_release._unassigned_wake_hosts(
            listing, only_burst, [_wake_lot()], known_hosts=set(only_burst), holds={},
            governance=(), burst={"ag3"}, loads={})
        self.assertEqual(chosen, {"ameesh": "ag3"})

    def test_lighter_host_wins_a_same_class_tie(self):
        listing = [_agent("a", "ag1"), _agent("b", "ag2")]
        controls = {"hub": {"host": "hub", "mode": "available"},
                    "ag1": _control("ag1"), "ag2": _control("ag2")}
        chosen = host_release._unassigned_wake_hosts(
            listing, controls, [_wake_lot()], known_hosts=set(controls), holds={},
            governance=(), burst=(), loads={"ag1": 0.8, "ag2": 0.2})
        self.assertEqual(chosen, {"ameesh": "ag2"})

    def test_free_burst_agent_does_not_block_drain_and_a_lot_wakes_it(self):
        # point 4 de la consigne owner (#276649) : un agent libre sur un hôte
        # burst ne le retient pas allumé, et un lot démarrable le réveille
        # avec le courrier en attente.
        footprint = {"state": "idle", "capacity": "burst",
                     "baseline_guard": False, "unknown": [], "runs": 0,
                     "runs_source": "host measure"}
        self.assertIsNone(host_release.auto_drain_blocker(
            footprint, None, hook="/hook"))
        control = {"host": "ag3", "mode": "draining", "automatic": True,
                   "claims_open": False}
        free = _agent("b1", "ag3")
        listing_free = [free]
        controls = {"hub": {"host": "hub", "mode": "available"},
                    "ag3": control}
        chosen = host_release._unassigned_wake_hosts(
            listing_free, controls, [_wake_lot()], known_hosts=set(controls),
            holds={}, governance=(), burst={"ag3"}, loads={})
        self.assertEqual(chosen, {"ameesh": "ag3"})
        self.assertEqual(host_release.return_targets(
            control, listing_free, controls, known_hosts=set(controls), holds={},
            startable=[_wake_lot()], governance=(), burst={"ag3"}, loads={}),
            ["b1"])
        # le courrier en attente (tenu par le hub) réveille aussi l'hôte
        with_mail = [_agent("b1", "ag3", unread=1)]
        self.assertEqual(host_release.return_targets(
            control, with_mail, controls, known_hosts=set(controls), holds={},
            startable=[], governance=(), burst={"ag3"}, loads={}), ["b1"])


def _canon(*agents):
    return SimpleNamespace(agents=[
        SimpleNamespace(title=name, roles=list(roles or ()),
                        capabilities=list(caps or ()))
        for name, roles, caps in agents])


class UniqueDrainGuardTest(unittest.TestCase):
    def test_unique_role_and_capability_on_the_host_block_the_drain(self):
        listing = [
            {"name": "composer", "host": "AG1", "roles": ["composition"],
             "capabilities": ["integrate", "read"]},
            {"name": "other", "host": "AG2", "roles": ["implementation"],
             "capabilities": ["read"]},
        ]
        canons = [_canon(("composer", ["composition"], ["integrate", "read"]),
                         ("other", ["implementation"], ["read"]))]
        reason = host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=listing, canons=canons)
        self.assertTrue(reason.startswith(host_release.UNIQUE_CAPACITY_BLOCKED_PREFIX))
        self.assertIn("composition=composer", reason)
        self.assertIn("integrate=composer", reason)
        # the same role declared on another active agent lifts its uniqueness
        listing.append({"name": "composer2", "host": "AG2",
                        "roles": ["composition"], "capabilities": []})
        canons = [_canon(("composer", ["composition"], ["integrate", "read"]),
                         ("other", ["implementation"], ["read"]),
                         ("composer2", ["composition"], []))]
        reason = host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=listing, canons=canons)
        self.assertIn("integrate=composer", reason)
        self.assertNotIn("composition=", reason)
        # unique on another host does not block this drain
        self.assertIsNone(host_release.unique_capacity_drain_blocker(
            None, "AG3", listing=listing, canons=canons))

    def test_retired_or_stopped_holder_does_not_block(self):
        canons = [_canon(("composer", ["composition"], ["integrate"]))]
        for over in ({"retired_ts": 1.0}, {"ephemeral": True},
                     {"status": "stopped"}):
            with self.subTest(over=over):
                listing = [dict({"name": "composer", "host": "AG1",
                                 "roles": ["composition"],
                                 "capabilities": ["integrate"]}, **over)]
                self.assertIsNone(host_release.unique_capacity_drain_blocker(
                    None, "AG1", listing=listing, canons=canons))

    def test_admission_elsewhere_is_not_a_move_and_a_stopped_host_does_not_relay(self):
        canons = [_canon(("composer", ["composition"], ["integrate"]))]
        listing = [{"name": "composer", "host": "AG1",
                    "admitted_hosts": ["AG1", "AG3"],
                    "roles": ["composition"], "capabilities": ["integrate"]}]
        controls = {"AG1": {"host": "AG1", "mode": "available"},
                    "AG3": {"host": "AG3", "mode": "draining",
                            "release_state": "idle-drained"}}
        reason = host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=listing, canons=canons,
            controls=controls, holds={})
        self.assertTrue(reason.startswith(
            host_release.UNIQUE_CAPACITY_BLOCKED_PREFIX))
        self.assertIn("composition=composer", reason)

    def test_effective_relay_on_another_open_host_lifts_the_unique_guard(self):
        canons = [_canon(("composer", ["composition"], ["integrate"]))]
        listing = [{"name": "composer", "host": "AG3",
                    "admitted_hosts": ["AG1", "AG3"],
                    "roles": ["composition"], "capabilities": ["integrate"]}]
        controls = {"AG1": {"host": "AG1", "mode": "available"},
                    "AG3": {"host": "AG3", "mode": "available"}}
        self.assertIsNone(host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=listing, canons=canons,
            controls=controls, holds={}))

    def test_relay_on_a_stopped_or_held_host_is_not_an_available_relay(self):
        canons = [_canon(("composer", ["composition"], ["integrate"]))]
        rows = [
            {"name": "composer", "host": "AG1",
             "admitted_hosts": ["AG1", "AG3"],
             "roles": ["composition"], "capabilities": ["integrate"]},
            {"name": "composer", "host": "AG3",
             "admitted_hosts": ["AG1", "AG3"],
             "roles": ["composition"], "capabilities": ["integrate"]},
        ]
        controls = {"AG1": {"host": "AG1", "mode": "available"},
                    "AG3": {"host": "AG3", "mode": "draining"}}
        self.assertIsNotNone(host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=rows, canons=canons,
            controls=controls, holds={}))
        controls["AG3"] = {"host": "AG3", "mode": "available"}
        self.assertIsNotNone(host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=rows, canons=canons,
            controls=controls, holds={"AG3": {"reason": "hold"}}))
        self.assertIsNone(host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=rows, canons=canons,
            controls=controls, holds={}))

    def test_idle_holder_of_an_incidental_unique_token_does_not_block_burst_drain(self):
        # auditeur #11710 : release-notes=mty-nxl-rel-01 (AG3) ou bureau=bureau
        # libres ne doivent pas empêcher le retrait d'un hôte burst au repos.
        canons = [_canon(("rel", ["release-notes"], ["read"]),
                         ("impl", ["implementation"], ["read"]))]
        listing = [{"name": "rel", "host": "AG3",
                    "admitted_hosts": ["AG3"],
                    "roles": ["release-notes"], "capabilities": ["read"],
                    "actionable_lots": 0}]
        controls = {"AG3": {"host": "AG3", "mode": "available"}}
        self.assertIsNone(host_release.unique_capacity_drain_blocker(
            None, "AG3", listing=listing, canons=canons,
            controls=controls, holds={}))

    def test_due_work_of_an_incidental_unique_holder_holds_the_drain(self):
        canons = [_canon(("rel", ["release-notes"], ["read"]),
                         ("impl", ["implementation"], ["read"]))]
        listing = [{"name": "rel", "host": "AG3",
                    "admitted_hosts": ["AG3"],
                    "roles": ["release-notes"], "capabilities": ["read"],
                    "actionable_lots": 1}]
        controls = {"AG3": {"host": "AG3", "mode": "available"}}
        reason = host_release.unique_capacity_drain_blocker(
            None, "AG3", listing=listing, canons=canons,
            controls=controls, holds={})
        self.assertTrue(reason.startswith(
            host_release.UNIQUE_CAPACITY_BLOCKED_PREFIX))
        self.assertIn("release-notes=rel", reason)

    def test_auto_drain_due_for_burst_with_an_idle_unique_holder(self):
        canons = [_canon(("rel", ["release-notes"], ["read"]),
                         ("impl", ["implementation"], ["read"]))]
        listing = [{"name": "rel", "host": "AG3",
                    "admitted_hosts": ["AG3"],
                    "roles": ["release-notes"], "capabilities": ["read"],
                    "actionable_lots": 0}]
        footprint = dict(state="idle", capacity="burst", baseline_guard=False,
                         unknown=[], runs=0, runs_source="host measure",
                         idle_since=0.0, idle_after_s=60.0)
        cfg = SimpleNamespace(idle_after_s=60.0, host_release_settle=60.0)
        with mock.patch.object(host_release, "_fresh_reading",
                               return_value={"sampled_ts": 1000.0}), \
                mock.patch.object(host_release.host_idle, "snapshot",
                                  return_value={"AG3": footprint}), \
                mock.patch.object(host_release, "governance_drain_blocker",
                                  return_value=None):
            self.assertTrue(host_release._auto_drain_due(
                cfg, None, canons, "AG3", hook="hook", control=None,
                listing=listing, holds={}, now=1010.0,
                controls={"AG3": {"host": "AG3", "mode": "available"}}))

    def test_without_canon_agent_cards_no_token_is_declared_unique(self):
        # test fixtures write registry projections without any canon card
        listing = [{"name": "worker", "host": "AG1",
                    "roles": ["implementation"], "capabilities": ["propose"]}]
        self.assertIsNone(host_release.unique_capacity_drain_blocker(
            None, "AG1", listing=listing, canons=[]))


class ReviewHostLoadTest(unittest.TestCase):
    def test_less_loaded_host_tie_breaks_reviewer_choice(self):
        rows = [
            {"name": "a", "team": "ameesh", "harness": "claude",
             "capabilities": ["propose"], "roles": ["relecture"],
             "host": "ag2", "status": "idle", "mode": "execute"},
            {"name": "b", "team": "ameesh", "harness": "claude",
             "capabilities": ["propose"], "roles": ["relecture"],
             "host": "ag3", "status": "idle", "mode": "execute"},
        ]
        pool = rd.candidates_from_registry(
            rows, families=("claude", "codex", "deepseek"), project="ameesh",
            loads={"a": 0, "b": 0},
            host_loads={"ag2": 1.2, "ag3": 0.2})
        self.assertEqual({c.name: c.host_load for c in pool},
                         {"a": 1.2, "b": 0.2})
        picked = rd.select(families=("claude", "codex", "deepseek"), required=1,
                           authors=[{"name": "author", "family": "codex"}],
                           candidates=pool)
        self.assertEqual([row["name"] for row in picked["reviewers"]], ["b"])


class DrainGuardTest(unittest.TestCase):
    def test_drain_guard_is_wired_before_the_stop(self):
        # the blocker is called by the automatic withdrawal path and by the
        # manual drain entry point (source checks keep the contract explicit)
        import inspect
        from ameesh import host_lifecycle
        self.assertIn("unique_capacity_drain_blocker",
                      inspect.getsource(host_lifecycle.drain))
        self.assertIn("unique_capacity_drain_blocker",
                      inspect.getsource(host_release._auto_drain_due))


UTC = timezone.utc
NOW = datetime(2026, 12, 4, 20, 0, tzinfo=UTC).timestamp()


def _lot(i):
    return dict(id=i, estimate_minutes=60, created_ts=i, project="acme",
                repository="acme/repo", footprint_paths=["src/module%s" % i],
                package_id="phase-1", executor_host="gov",
                executor_harness="deepseek", type="evolution",
                change_size="m")


REFERENCE = {
    "schema": "ameesh-estimate-reference/1",
    "min_lots": 1,
    "groups": [{"level": "type,size,host,harness", "type": "evolution",
                "size": "m", "host": "gov", "harness": "deepseek",
                "median_minutes": 60, "p80_minutes": 120, "lots": 5}],
}
PACKAGES = [
    {"id": "phase-1", "kind": "milestone", "title": "Phase 1",
     "responsible": "human:alice"},
]


class CapacityTargetTest(unittest.TestCase):
    def snapshot(self, hosts, lots, target="2026-12-04"):
        return dict(
            now=NOW, hosts=hosts, lots=lots, reference=REFERENCE,
            packages=PACKAGES, project="acme",
            roadmap={"id": "acme/snap", "revision": "canon:projects/snap.md@abc",
                     "version": 1,
                     "milestones": [{"id": "phase-1", "title": "Phase 1",
                                     "initial_target": {"precision": "day",
                                                        "value": target}}],
                     "delivery_milestone": "phase-1"})

    def test_smallest_prefix_holds_the_accepted_date_and_burst_is_last(self):
        hosts = [{"name": "gov", "slots": 1},
                 {"name": "base", "slots": 1},
                 {"name": "burst", "slots": 1}]
        out = plan.forecast(self.snapshot(hosts, [_lot(1), _lot(2)]))
        target = out["capacity_target"]
        self.assertEqual(target["status"], "found")
        self.assertTrue(target["found"])
        self.assertEqual([h["name"] for h in target["target"]["hosts"]],
                         ["gov", "base"])
        self.assertEqual(target["target"]["hosts_count"], 2)
        self.assertEqual(target["target"]["agents"], 2)

    def test_full_capacity_not_holding_the_date_is_reported_not_lowered(self):
        hosts = [{"name": "gov", "slots": 1}]
        out = plan.forecast(self.snapshot(hosts, [_lot(1), _lot(2)]))
        target = out["capacity_target"]
        self.assertEqual(target["status"], "over-capacity")
        self.assertFalse(target["found"])
        self.assertEqual(target["late"][0]["milestone"], "phase-1")
        self.assertEqual(target["late"][0]["p80"], "2026-12-05")

    def test_without_accepted_initial_target_there_is_no_target(self):
        hosts = [{"name": "gov", "slots": 1}]
        data = self.snapshot(hosts, [_lot(1)])
        data["roadmap"]["milestones"][0].pop("initial_target")
        target = plan.forecast(data)["capacity_target"]
        self.assertEqual(target["status"], "no-accepted-date")
        self.assertFalse(target["found"])


class ResidentLoopTest(unittest.TestCase):
    def test_notify_only_loops_when_not_once(self):
        args = notify.build_parser().parse_args(
            ["--only", "ci", "--interval", "0.05", "--dry-run"])
        self.assertFalse(args.once)
        self.assertIsNone(args.role_lease)
        fake_notifier = mock.Mock()
        fake_db = mock.Mock()
        fake_db.query.return_value = []
        cfg = mock.Mock(state_dir="/tmp/11710-loop", notify={})
        ticks = {"n": 0}

        def sleep(_seconds):
            ticks["n"] += 1
            if ticks["n"] >= 2:
                raise KeyboardInterrupt
        with mock.patch.object(notify, "Notifier",
                               return_value=fake_notifier) as ctor, \
                mock.patch.object(notify.db_mod, "connect", return_value=fake_db), \
                mock.patch.object(notify.db_mod, "require_schema"), \
                mock.patch.object(notify.migrations, "require_compatible_writer"), \
                mock.patch.object(notify, "load_state", return_value=notify.empty_state()), \
                mock.patch.object(notify, "load_shared_state", return_value=None), \
                mock.patch.object(notify.time, "sleep", side_effect=sleep):
            rc = notify.cmd_notify(cfg, mock.Mock(configured=True), args)
        self.assertEqual(rc, 0)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(fake_notifier.run_pass.call_count, 2)
        self.assertEqual(ctor.call_args.kwargs["only"], frozenset({"ci"}))

    def test_role_lease_lost_exits_before_the_pass(self):
        args = notify.build_parser().parse_args(
            ["--only", "ci", "--interval", "0.05", "--dry-run",
                          "--role-lease", "mesh-design"])
        fake_notifier = mock.Mock()
        fake_db = mock.Mock()
        fake_db.query.return_value = []
        cfg = mock.Mock(state_dir="/tmp/11710-role", notify={}, host="ag2")
        with mock.patch.object(notify, "Notifier",
                               return_value=fake_notifier), \
                mock.patch.object(notify.db_mod, "connect", return_value=fake_db), \
                mock.patch.object(notify.db_mod, "require_schema"), \
                mock.patch.object(notify.migrations, "require_compatible_writer"), \
                mock.patch.object(notify, "load_state", return_value=notify.empty_state()), \
                mock.patch.object(notify, "load_shared_state", return_value=None), \
                mock.patch.object(role_run, "entitled", return_value=False):
            rc = notify.cmd_notify(cfg, mock.Mock(configured=True), args)
        self.assertEqual(rc, 0)
        fake_notifier.run_pass.assert_not_called()

    def test_short_observation_pass_is_resident_long_pass_stays_oneshot(self):
        short = role_timers.TimerSpec("ci", "ci", 60, "ci")
        long = role_timers.TimerSpec("coherence", "coherence",
                                     role_timers.COHERENCE_INTERVAL_S, "coherence")
        self.assertTrue(role_timers.resident(short))
        self.assertFalse(role_timers.resident(long))
        text = role_timers.render_service(short, role="mesh-design",
                                          bin_path="/opt/ameesh/bin/ameesh")
        self.assertIn("Type=simple", text)
        self.assertIn("role run mesh-design --loop 15 --", text)
        self.assertIn("--role-lease mesh-design", text)
        self.assertIn("--interval 60 --only ci", text)


SYSTEMCTL_ROLE = r'''#!@@SHEBANG@@
import json, os, signal, sys, time
from pathlib import Path
state = Path(os.environ['FAKE_ROLE_STATE'])
args = sys.argv[1:]
assert args[0] == '--user', args
with (state / 'systemctl.log').open('a') as f:
    f.write(' '.join(args) + '\n')
unit = args[-1] if args else ''

def alive(pid):
    if not pid or pid <= 0:
        return False
    try:
        stat = Path('/proc/%d/stat' % pid).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return False
    clos = stat.rfind(')')
    if clos >= 0 and stat[clos + 2:clos + 3] == 'Z':
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

def load():
    p = state / 'roles.json'
    return json.loads(p.read_text()) if p.exists() else {}

def save(data):
    (state / 'roles.json').write_text(json.dumps(data))

if 'list-units' in args:
    for u, rec in sorted(load().items()):
        act = rec.get('active', True) and alive(rec.get('pid', 0))
        print('%s loaded %s' % (u, 'active running' if act else 'inactive dead'))
elif 'show' in args and 'MainPID' in args:
    rec = load().get(unit, {})
    print(rec.get('pid', 0) if rec.get('active') and alive(rec.get('pid', 0)) else 0)
elif 'stop' in args:
    if (state / 'stop-refuse').exists():
        print('stop refused (test)', file=sys.stderr)
        sys.exit(1)
    data = load()
    rec = data[unit]
    pid = rec.get('pid', 0)
    if rec.get('active') and alive(pid):
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            if not alive(pid):
                break
            time.sleep(0.02)
    rec['active'] = False
    data[unit] = rec
    save(data)
elif 'start' in args:
    rec = load().get(unit, {})
    pid = rec.get('pid', 0)
    if rec.get('active') and alive(pid):
        print('%s: active resident loop blocks oneshot' % unit, file=sys.stderr)
        sys.exit(1)
    (state / ('started-' + unit)).write_text('1')
else:
    sys.exit('unexpected systemctl call: %r' % (args,))
'''


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "le helper lit /proc")
class BouclesResidentesTest(unittest.TestCase):
    """#11710 : au retour N-1, arrêter les boucles résidentes de N, prouver la
    mort du processus et la reprise des passages N-1 (mty-amh-impl-11)."""

    SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/mise-a-jour/boucles-residentes.py'
    RESIDENTE = ("# generated by `ameesh role timers`\n[Unit]\nDescription=ci\n\n"
                 "[Service]\nType=simple\n"
                 "ExecStart=/opt/ameesh/bin/ameesh role run mesh-design --loop 15 "
                 "-- /opt/ameesh/bin/ameesh notify --interval 60 --only ci "
                 "--role-lease mesh-design\n")
    ONESHOT = ("# generated by `ameesh role timers`\n[Unit]\nDescription=ci\n\n"
               "[Service]\nType=oneshot\n"
               "ExecStart=/opt/ameesh/bin/ameesh role run mesh-design -- "
               "/opt/ameesh/bin/ameesh notify --once --only ci\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='boucles-11710-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.units = self.root / 'units'
        self.units.mkdir()
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.state = self.root / 'state'
        self.state.mkdir()
        systemctl = self.bin / 'systemctl'
        systemctl.write_text(SYSTEMCTL_ROLE.replace('@@SHEBANG@@', sys.executable))
        systemctl.chmod(0o755)
        self.env = dict(os.environ, AMEESH_SYSTEMD_DIR=str(self.units),
                        FAKE_ROLE_STATE=str(self.state),
                        PATH=str(self.bin) + os.pathsep + os.environ['PATH'])

    def _processus(self, *args):
        child = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)', *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.addCleanup(self._arreter, child)
        return child

    @staticmethod
    def _arreter(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

    @staticmethod
    def _vivant(pid):
        try:
            stat = Path('/proc/%d/stat' % pid).read_text(encoding='utf-8',
                                                         errors='replace')
        except OSError:
            return False
        clos = stat.rfind(')')
        return clos < 0 or stat[clos + 2:clos + 3] != 'Z'

    def _unite(self, nom, texte):
        (self.units / nom).write_text(texte)

    def _roles(self, data):
        (self.state / 'roles.json').write_text(json.dumps(data))

    def _journal(self):
        p = self.state / 'systemctl.log'
        return p.read_text() if p.exists() else ''

    def _jouer(self):
        return subprocess.run([sys.executable, str(self.SCRIPT)], env=self.env,
                              capture_output=True, text=True, timeout=15)

    def _systemctl(self, *args):
        return subprocess.run([str(self.bin / 'systemctl'), '--user', *args],
                              env=self.env, capture_output=True, text=True,
                              timeout=15)

    def test_la_boucle_residente_est_arretee_et_le_passage_n_1_reprend(self):
        unite = 'ameesh-role-ci.service'
        self._unite(unite, self.ONESHOT)
        child = self._processus('ameesh', 'role', 'run', '--loop', '15')
        self._roles({unite: {'pid': child.pid, 'active': True}})
        # Avant l'arrêt, la minuterie N-1 ne peut pas démarrer son oneshot.
        bloque = self._systemctl('start', unite)
        self.assertNotEqual(bloque.returncode, 0)
        self.assertIn('active resident loop blocks oneshot', bloque.stderr)
        self.assertFalse((self.state / ('started-' + unite)).exists())
        p = self._jouer()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('boucle résidente arrêtée : %s (pid %d)'
                      % (unite, child.pid), p.stdout)
        self.assertIn('stop %s' % unite, self._journal())
        child.wait(timeout=5)
        self.assertFalse(self._vivant(child.pid))
        # Une fois le processus N mort, le passage N-1 peut reprendre.
        reprise = self._systemctl('start', unite)
        self.assertEqual(reprise.returncode, 0, reprise.stderr)
        self.assertTrue((self.state / ('started-' + unite)).exists())

    def test_une_unite_encore_residente_n_est_pas_touchee(self):
        unite = 'ameesh-role-ci.service'
        self._unite(unite, self.RESIDENTE)
        child = self._processus('ameesh', 'role', 'run', '--loop', '15')
        self._roles({unite: {'pid': child.pid, 'active': True}})
        p = self._jouer()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('aucune à arrêter', p.stdout)
        self.assertIsNone(child.poll())
        self.assertNotIn('stop %s' % unite, self._journal())

    def test_un_oneshot_n_1_sans_boucle_n_est_pas_touche(self):
        unite = 'ameesh-role-ci.service'
        self._unite(unite, self.ONESHOT)
        child = self._processus('ameesh', 'role', 'run', '--once')
        self._roles({unite: {'pid': child.pid, 'active': True}})
        p = self._jouer()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('aucune à arrêter', p.stdout)
        self.assertIsNone(child.poll())

    def test_un_arret_impossible_rend_le_controle_rouge(self):
        unite = 'ameesh-role-ci.service'
        self._unite(unite, self.ONESHOT)
        child = self._processus('ameesh', 'role', 'run', '--loop', '15')
        self._roles({unite: {'pid': child.pid, 'active': True}})
        (self.state / 'stop-refuse').write_text('1')
        p = self._jouer()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn('arrêt impossible', p.stderr)
        self.assertIsNone(child.poll())


class ComposerHostChoiceTest(unittest.TestCase):
    """#11710 : le composeur déporte vers l'hôte en ligne le moins chargé
    (interface invité du canon, pas seulement le bloc de prévalidation) et
    relance aussitôt une série refusée sur le candidat suivant."""

    def setUp(self):
        auto._OFFLOAD.update(at=None, host="", down=set(), why="")
        self.addCleanup(auto._OFFLOAD.update, at=None, host="", down=set(), why="")

    def reading(self, load1):
        return {"now_ts": 1001.0, "sampled_ts": 1000.0, "load1": load1,
                "cpu_count": 8, "gate_state": "available"}

    def test_guest_hosts_of_the_canon_add_offload_candidates(self):
        canon = SimpleNamespace(hosts=[
            SimpleNamespace(title="ag1", policy=SimpleNamespace(runs_interface="guest")),
            SimpleNamespace(title="ag2", policy=SimpleNamespace(runs_interface="none")),
            SimpleNamespace(title="ag3", policy=SimpleNamespace(runs_interface="lending")),
        ])
        cfg = SimpleNamespace(runs_interfaces={})
        self.assertEqual(prevalidation_calls._guest_hosts(cfg, canon),
                         ("ag1", "ag3"))

    def test_least_loaded_online_guest_host_wins_over_block_list_only(self):
        tooling = auto.Tooling(project="ameesh", hosts=("ag3",),
                               guest_hosts=("ag1",))
        readings = {"ag3": self.reading(12.0), "ag1": self.reading(0.2)}
        with mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh"), \
                mock.patch.object(auto, "_offload_readings",
                                  side_effect=lambda hosts: {
                                      h: readings[h] for h in hosts}) as read:
            host = auto.offload_host(tooling)
        self.assertEqual(host, "ag1")
        self.assertEqual(read.call_args.args[0], ["ag3", "ag1"])

    def test_a_refused_series_relaunches_on_the_next_host(self):
        calls = []
        green = auto.TestRun("unité #1", ["tests.test_a"], 0, "OK\n", 0.1)

        def offloaded(worktree, label, modules, *, host, **kwargs):
            calls.append(host)
            return None if host == "ag3" else green

        with mock.patch.object(auto, "guest_excluded", return_value=[]), \
                mock.patch.object(auto, "offload_down"), \
                mock.patch.object(auto, "offload_host",
                                  side_effect=["ag3", "ag1"]), \
                mock.patch.object(auto, "run_tests_offloaded",
                                  side_effect=offloaded):
            run = auto.run_tests(Path("."), "unité #1", ["tests.test_a"],
                                 timeout=60, heavy=True, wall=600)
        self.assertEqual(calls, ["ag3", "ag1"])
        self.assertIs(run, green)

    def test_a_series_not_started_on_one_host_restarts_on_the_next(self):
        calls = []
        green = auto.TestRun("unité #1", ["tests.test_a"], 0, "OK\n", 0.1)
        not_started = auto.TestRun(
            "unité #1", ["tests.test_a"], None,
            "créneau/start du guest non obtenu avant l'échéance", 0.1,
            timed_out=True,
            not_started="créneau/start du guest non obtenu avant l'échéance globale")

        def offloaded(worktree, label, modules, *, host, **kwargs):
            calls.append(host)
            return not_started if host == "ag3" else green

        with mock.patch.object(auto, "guest_excluded", return_value=[]), \
                mock.patch.object(auto, "offload_down") as down, \
                mock.patch.object(auto, "offload_host",
                                  side_effect=["ag3", "ag1"]), \
                mock.patch.object(auto, "run_tests_offloaded",
                                  side_effect=offloaded):
            run = auto.run_tests(Path("."), "unité #1", ["tests.test_a"],
                                 timeout=60, heavy=True, wall=600)
        self.assertEqual(calls, ["ag3", "ag1"])
        down.assert_called_once_with("ag3", not_started.not_started)
        self.assertIs(run, green)


class CapacityTargetDocumentTest(unittest.TestCase):
    def snapshot(self, hosts, target="2026-12-04", card_target=None,
                 delivery="phase-1"):
        roadmap = {"id": "acme/snap",
                   "revision": "canon:projects/snap.md@abc", "version": 1,
                   "milestones": [{"id": "phase-1", "title": "Phase 1",
                                   "initial_target": {
                                       "precision": "day", "value": target}}],
                   "delivery_milestone": delivery}
        if card_target is not None:
            roadmap["card_target"] = card_target
        if delivery is None:
            roadmap["milestones"][0].pop("initial_target", None)
        return dict(
            now=NOW, hosts=hosts, lots=[_lot(1), _lot(2)],
            reference=REFERENCE, packages=PACKAGES, project="acme",
            roadmap=roadmap)

    def test_document_keeps_governance_first_ci_apart_and_underuse(self):
        hosts = [{"name": "burst", "slots": 1},
                 {"name": "gov", "slots": 1},
                 {"name": "base", "slots": 1}]
        runners = [{"name": "ameesh-ci-1-1", "online": True, "busy": False,
                    "labels": ["self-hosted", "ameesh-ci"]},
                   {"name": "ameesh-ci-1-2", "online": True, "busy": False,
                    "labels": ["self-hosted", "ameesh-ci"]}]
        report = capacity_target.evaluate(
            [{"project": "acme",
              "snapshot": self.snapshot(hosts)}],
            hosts=hosts, governance={"gov"}, burst={"burst"},
            loads={"gov": 2.0, "base": 1.0, "burst": 0.1},
            agent_rows=[_agent("a", "gov")], ci_runners=runners,
            gauges={("deepseek", "principal"): [
                SimpleNamespace(used=20.0)]}, now=NOW)
        self.assertEqual(report["schema"], "ameesh-capacity-target/1")
        self.assertEqual(report["status"], "found")
        self.assertTrue(report["found"])
        self.assertEqual([row["name"] for row in report["hosts"]],
                         ["gov", "base"])
        self.assertEqual([row["tier"] for row in report["hosts"]],
                         ["governance", "default"])
        self.assertEqual(report["agents"], 2)
        self.assertEqual(report["p80"]["acme"]["p80"], "2026-12-04")
        self.assertTrue(report["p80"]["acme"]["holds"])
        self.assertEqual(report["p80"]["acme"]["source"], "accept-target")
        self.assertEqual(len(report["ci_runners"]), 2)
        self.assertEqual(report["ci"]["runners"], 2)
        self.assertEqual(report["ci"]["hosts"][0]["host"], "ameesh-ci-1")
        resources = {row["resource"] for row in report["under_utilisation"]}
        self.assertIn("host:base", resources)
        self.assertIn("ci:ameesh-ci-1", resources)
        self.assertIn("account:deepseek/principal", resources)
        # l'empreinte ne change pas sur la seule utilisation (agents/jobs)
        same = capacity_target.evaluate(
            [{"project": "acme", "snapshot": self.snapshot(hosts)}],
            hosts=hosts, governance={"gov"}, burst={"burst"},
            loads={"gov": 0.1, "base": 2.0, "burst": 3.0},
            agent_rows=[_agent("b", "base")],
            ci_runners=[dict(runner, busy=True) for runner in runners],
            now=NOW + 60)
        self.assertEqual(report["fingerprint"], same["fingerprint"])

    def test_card_target_is_used_when_delivery_milestone_is_missing(self):
        hosts = [{"name": "gov", "slots": 1}, {"name": "base", "slots": 1}]
        report = capacity_target.evaluate(
            [{"project": "acme",
              "snapshot": self.snapshot(hosts, card_target="2026-12-04",
                                        delivery=None)}],
            hosts=hosts, governance={"gov"}, now=NOW)
        self.assertEqual(report["status"], "found")
        entry = report["p80"]["acme"]
        self.assertEqual(entry["source"], "card")
        self.assertEqual(entry["p80"], "2026-12-04")
        self.assertIn("card target 2026-12-04 used", report["reason"])

    def test_over_capacity_keeps_the_full_capacity_and_reports_the_late_date(self):
        hosts = [{"name": "gov", "slots": 1}]
        report = capacity_target.evaluate(
            [{"project": "acme",
              "snapshot": self.snapshot(hosts)}],
            hosts=hosts, governance={"gov"}, now=NOW)
        self.assertEqual(report["status"], "over-capacity")
        self.assertFalse(report["found"])
        self.assertEqual([row["name"] for row in report["hosts"]], ["gov"])
        self.assertFalse(report["p80"]["acme"]["holds"])
        self.assertIn("capacité maximale", report["reason"])
        self.assertIn("2026-12-05", report["reason"])

    def test_capacity_target_event_is_written_only_when_the_target_changes(self):
        hosts = [{"name": "gov", "slots": 1}, {"name": "base", "slots": 1}]
        report = capacity_target.evaluate(
            [{"project": "acme", "snapshot": self.snapshot(hosts)}],
            hosts=hosts, governance={"gov"}, now=NOW)
        saved = []
        store = mock.Mock()
        store.events.recent_type.side_effect = (
            lambda *a, **k: [{"data": deepcopy(saved[-1])}] if saved else [])
        store.events.record.side_effect = (
            lambda kind, obj, project, data: saved.append(deepcopy(data)))
        cfg = SimpleNamespace(project_planning={
            "acme": {"capacity_plan": "/tmp/acme-capacity.json"}})
        with mock.patch.object(capacity_target, "build", return_value=report), \
                mock.patch.object(storage, "of", return_value=store):
            capacity_target.tick(cfg, mock.Mock(), now=NOW)
            capacity_target.tick(cfg, mock.Mock(), now=NOW + 60)
            self.assertEqual(len(saved), 1)
            changed = deepcopy(report)
            changed["status"] = "over-capacity"
            changed["found"] = False
            changed["fingerprint"] = capacity_target._fingerprint(changed)
            with mock.patch.object(capacity_target, "build",
                                   return_value=changed):
                capacity_target.tick(cfg, mock.Mock(), now=NOW + 120)
        self.assertEqual(len(saved), 2)
        self.assertEqual(store.events.record.call_args.args[0],
                         "capacity.target")
        self.assertEqual(store.events.record.call_args.args[1],
                         "capacity-target")
        # sans projet configuré, la passe est un no-op (aucune lecture)
        store.reset_mock()
        with mock.patch.object(capacity_target, "build") as build:
            capacity_target.tick(SimpleNamespace(project_planning={}),
                                 mock.Mock(), now=NOW)
        build.assert_not_called()
        store.events.record.assert_not_called()

    def test_cli_target_json_outputs_the_document(self):
        hosts = [{"name": "gov", "slots": 2}]
        report = capacity_target.evaluate(
            [{"project": "acme", "snapshot": self.snapshot(hosts)}],
            hosts=hosts, governance={"gov"}, now=NOW)
        output = io.StringIO()
        db = mock.Mock()
        with mock.patch("ameesh.config.load",
                        return_value=SimpleNamespace()), \
                mock.patch("ameesh.db.connect", return_value=db), \
                mock.patch("ameesh.db.require_schema"), \
                mock.patch.object(capacity_target, "build",
                                  return_value=report), \
                contextlib.redirect_stdout(output):
            rc = capacity_target.main(["target", "--json", "--now", str(NOW)])
        self.assertEqual(rc, 0)
        parsed = json.loads(output.getvalue())
        self.assertEqual(parsed["schema"], "ameesh-capacity-target/1")
        self.assertEqual(parsed["hosts"][0]["name"], "gov")
        db.close.assert_called_once()

    def test_saved_forecast_keeps_the_same_target_without_replanning(self):
        from tempfile import TemporaryDirectory
        from ameesh import capacity_replan
        hosts = [{"name": "gov", "slots": 1}, {"name": "base", "slots": 1}]
        snapshot = self.snapshot(hosts)
        forecast = plan.forecast(deepcopy(snapshot))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capacity.json"
            path.write_text(json.dumps(snapshot))
            cfg = SimpleNamespace(project_planning={
                "acme": {"capacity_plan": str(path)}})
            with mock.patch.object(capacity_replan, "latest",
                                   return_value={"forecast": forecast}), \
                    mock.patch.object(capacity_replan,
                                      "live_snapshot") as live:
                report = capacity_target.build(
                    cfg, mock.Mock(), now=NOW, canons=[], listing=[],
                    ci_runners=[], gauges={}, use_saved=True)
        live.assert_not_called()
        expected = capacity_target.evaluate(
            [{"project": "acme", "snapshot": snapshot}],
            hosts=hosts, now=NOW)
        self.assertEqual(report["fingerprint"], expected["fingerprint"])
        self.assertEqual(report["status"], "found")

    def test_project_snapshot_records_the_card_target(self):
        with mock.patch("ameesh.roadmap_projects.get_definition",
                        return_value={"revision": "r1",
                                      "target": "2026-12-04"}), \
                mock.patch("ameesh.roadmap_project_lifecycle.read",
                           return_value={"version": 1, "milestones": [],
                                         "delivery_milestone": None}):
            out, error = plan._roadmap_project(
                mock.Mock(), SimpleNamespace(project_planning={
                    "acme": {"roadmap_project": "acme/snap"}}), "acme")
        self.assertIsNone(error)
        self.assertEqual(out["card_target"], "2026-12-04")


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10479 : couverture de staging-components — porteurs et sondes partagées.

Constat (2.29.4) : 10 paires requises sur 16 non concluantes. Le registre
exigeait des VM d'agents le worker de l'adaptateur et son helper R3, qui
vivent sur l'hôte du contrôleur ; l'exécutant de staging, élu, était exigé de
chaque VM ; et le helper de rattrapage n'était lu que par la sonde locale de
l'hôte qui lance le rapport.
"""
import json
from pathlib import Path
import re
import unittest
from unittest import mock

from ameesh import component_probes as cp
from ameesh import component_report as cr
from ameesh import deployed_components as dc

ROOT = Path(__file__).resolve().parents[1]
REAL = dc.load_registry(ROOT / "deploy" / "components.json")
B = "b" * 40
NOW = 2_000_000_000.0


class History(cr.History):
    def resolve(self, prefix):
        return B if B.startswith(prefix) else None

    def descends(self, ancestor, descendant):
        return ancestor == descendant

    def blob_fingerprint(self, sha, path):
        return "f" * 64 if sha == B else None


ACTIVE = cr.Release(B, NOW - 3600, 10, "2.29.4")
HOSTS = [cr.HostEntry("vm-1", "agents", "agents"),
         cr.HostEntry("vm-2", "agents", "agents"),
         cr.HostEntry("vm-3", "agents", "agents")]


def obs(identity, **fields):
    return cr.Observation(identity, "test", NOW, **fields)


def pair(report, host, component):
    found = [p for p in report.pairs
             if p.host == host and p.component == component]
    return found[0] if found else None


def tick(host, ident, *, role="pilote", candidates=("vm-1", "vm-2")):
    return {"id": ident, "ts": NOW - 60, "data": {
        "host": host, "role": role, "candidates": list(candidates),
        "executor_venv": {"running": B[:7]}}}


class Registre(unittest.TestCase):
    """(a) aucun hôte requis à tort."""

    def test_worker_and_r3_helper_live_with_the_controller(self):
        agents = {c.name for c in REAL.for_host_class("agents")}
        self.assertNotIn("vm-adapter", agents)
        self.assertNotIn("adapter-reinstall", agents)
        # #11374 : adapter-catchup suit aussi le contrôleur (bureau-goal).
        self.assertEqual({"vm-adapter", "adapter-reinstall",
                          "adapter-catchup", "runtime-controleur"},
                         {c.name for c in REAL.for_host_class("controleur")})

    def test_catchup_helper_stays_on_agent_vms(self):
        self.assertIn("adapter-catchup",
                      {c.name for c in REAL.for_host_class("agents")})

    def test_registry_names_no_host(self):
        text = (ROOT / "deploy" / "components.json").read_text()
        for name in ("bureau-goal", "ameesh-agents", "pc-smichea",
                     "manaty-mesh-1"):
            self.assertNotIn(name, text)


class SondeDuHelper(unittest.TestCase):
    """(b) chaque helper est lu au chemin où son outil se pose."""

    def test_probe_path_is_the_installed_path_of_its_source(self):
        for name in ("adapter-catchup", "adapter-reinstall"):
            component = REAL.get(name)
            source = (ROOT / component.source).read_text()
            match = re.search(r"^SELF = Path\('([^']+)'\)", source, re.M)
            self.assertIsNotNone(match, name)
            self.assertEqual(match.group(1), cp._installed_path(component))

    def test_static_reader_opens_that_path(self):
        seen = []

        def reader(path):
            seen.append(path)
            return cp.HelperReading(path, None, reason="helper illisible")

        cp.probe_component(REAL.get("adapter-catchup"), helper_reader=reader)
        self.assertEqual(["/usr/local/sbin/ameesh-vm-adapter-catchup"], seen)


class ExecutantElu(unittest.TestCase):
    """L'exécutant de staging n'est exigé que du détenteur du bail."""

    def report(self, holder, observations=None):
        ticks = {("k", "vm-1"): tick("vm-1", 1), ("k", "vm-2"): tick("vm-2", 2)}
        roles = []

        def holder_of(role):
            roles.append(role)
            if holder is RuntimeError:
                raise RuntimeError("base illisible")
            return holder

        carriers = cr.executor_carriers(ticks, REAL, holder_of)
        self.assertEqual(["pilote"], roles)
        return cr.build(REAL, HOSTS, observations or {}, ACTIVE, History(),
                        now=NOW, carriers=carriers)

    def test_required_only_on_lease_holder(self):
        report = self.report("vm-2")
        self.assertTrue(pair(report, "vm-2", "staging-executor").required)
        standby = pair(report, "vm-1", "staging-executor")
        self.assertFalse(standby.required)
        self.assertTrue(standby.standby)
        self.assertIsNone(pair(report, "vm-3", "staging-executor"))

    def test_standby_is_reported_not_counted(self):
        report = self.report("vm-2", {
            ("vm-1", "staging-executor"): obs(None, reason="tick périmé")})
        # la réserve est la seule paire rapportée sans être comptée
        self.assertEqual(1, report.counts(required_only=False)[dc.INCONCLUSIVE]
                         - report.counts()[dc.INCONCLUSIVE])
        line = next(line for line in cr.format_report(report)
                    if line.startswith("vm-1 × staging-executor"))
        self.assertIn("candidat hors bail, non compté", line)
        self.assertNotIn("reportable", line)

    def test_unreadable_holder_keeps_every_candidate_required(self):
        for holder in (None, RuntimeError, "vm-3"):
            report = self.report(holder)
            for host in ("vm-1", "vm-2"):
                self.assertTrue(pair(report, host, "staging-executor").required)
            self.assertIsNone(pair(report, "vm-3", "staging-executor"))

    def test_without_tick_the_class_rule_stays(self):
        self.assertEqual({}, cr.executor_carriers({}, REAL, lambda role: "vm-1"))


class HoteObserveSeul(unittest.TestCase):
    def test_controller_takes_the_shared_class_and_its_helper(self):
        report = cr.build(REAL, HOSTS, {("ctl", "vm-adapter"): obs(B[:12])},
                          ACTIVE, History(), now=NOW)
        self.assertEqual(dc.UP_TO_DATE, pair(report, "ctl", "vm-adapter").state)
        helper = pair(report, "ctl", "adapter-reinstall")
        self.assertEqual(dc.INCONCLUSIVE, helper.state)
        self.assertIn("sonde locale seule", helper.detail)
        for host in ("vm-1", "vm-2", "vm-3"):
            self.assertIsNone(pair(report, host, "vm-adapter"))
            self.assertIsNone(pair(report, host, "adapter-reinstall"))

    def test_absent_host_is_motivated(self):
        hosts = [cr.HostEntry("vm-1", "agents", "agents", online=False)]
        report = cr.build(REAL, hosts, {}, ACTIVE, History(), now=NOW)
        self.assertIn("absent de la dernière attestation",
                      pair(report, "vm-1", "adapter-catchup").detail)


class FakeEvents:
    def __init__(self):
        self.rows = []

    def recent_type(self, type, days, limit, object=None):
        rows = [row for row in self.rows if row["type"] == type
                and (object is None or row["object"] == object)]
        return sorted(rows, key=lambda r: -r["id"])[:limit]

    def record(self, type, object, project, data):
        self.rows.append({"id": len(self.rows) + 1, "type": type,
                          "object": object, "ts": self.now,
                          "data": json.loads(json.dumps(data))})
        return len(self.rows)


class SondesPubliees(unittest.TestCase):
    """Le passage d'une VM publie sa sonde ; les autres la relisent."""

    def readings(self):
        return {"adapter-catchup": obs("v2.29.4", fingerprint="f" * 64,
                                       version="2.29.4")}

    def test_publish_is_rate_limited_and_republished_on_change(self):
        events = FakeEvents()
        events.now = NOW
        payload = cr.probe_payload("vm-2", "agents", REAL, self.readings())
        self.assertTrue(cr.publish_probe(events, payload, now=NOW))
        self.assertFalse(cr.publish_probe(events, payload, now=NOW + 600))
        changed = cr.probe_payload("vm-2", "agents", REAL, {
            "adapter-catchup": obs(None, reason="helper illisible")})
        self.assertTrue(cr.publish_probe(events, changed, now=NOW + 700))
        events.now = NOW + 700 + cr.PROBE_REPORT_S
        self.assertTrue(cr.publish_probe(events, changed,
                                         now=NOW + 700 + cr.PROBE_REPORT_S))

    def shared(self, *, age=60, host_class="agents"):
        events = FakeEvents()
        events.now = NOW - age
        cr.publish_probe(events, cr.probe_payload(
            "vm-2", host_class, REAL, dict(self.readings(), **{
                "vm-adapter": obs(B[:12])})), now=NOW - age)
        topology = {entry.name: entry for entry in HOSTS}
        return cr.shared_observations(
            events.recent_type(cr.PROBE_EVENT, 1, 10), REAL, topology, now=NOW)

    def test_fresh_probe_fills_another_host(self):
        shared = self.shared()
        # vm-adapter n'est pas porté par la classe agents de ce registre
        self.assertEqual({"adapter-catchup"}, set(shared["vm-2"]))
        # le helper dépend d'un runtime prouvé sur le même hôte
        runtime = ({("vm-2", "runtime"): obs(B[:12])},
                   {("vm-2", "runtime"): "2.29.4"})
        report = cr.collect(
            REAL, lambda: (ACTIVE, ()), lambda: runtime, History(),
            hosts=HOSTS, now=NOW, shared=shared,
            local=("vm-3", {"adapter-catchup": obs(
                None, reason="helper illisible (FileNotFoundError)")}))
        self.assertEqual(dc.UP_TO_DATE,
                         pair(report, "vm-2", "adapter-catchup").state)
        self.assertEqual(dc.INCONCLUSIVE,
                         pair(report, "vm-3", "adapter-catchup").state)
        self.assertEqual(dc.INCONCLUSIVE,
                         pair(report, "vm-1", "adapter-catchup").state)

    def test_stale_probe_proves_nothing(self):
        self.assertEqual({}, self.shared(age=cr.PROBE_FRESH_S + 1))

    def test_local_probe_wins_over_its_own_publication(self):
        shared = self.shared()
        report = cr.collect(
            REAL, lambda: (ACTIVE, ()), lambda: ({}, {}), History(),
            hosts=HOSTS, now=NOW, shared=shared,
            local=("vm-2", {"adapter-catchup": obs(
                None, reason="helper illisible")}))
        self.assertEqual(dc.INCONCLUSIVE,
                         pair(report, "vm-2", "adapter-catchup").state)

    def test_payload_carries_no_raw_output(self):
        payload = cr.probe_payload("vm-2", "agents", REAL, {
            "runtime": cr.Observation(B[:12], "sonde locale", NOW,
                                      reason="x" * 500)})
        item = payload["readings"]["runtime"]
        self.assertNotIn("output", item)
        self.assertLessEqual(len(item["reason"]), 160)

    def test_publish_failure_is_logged_and_non_blocking(self):
        events = FakeEvents()
        events.now = NOW
        payload = cr.probe_payload("vm-2", "agents", REAL, self.readings())
        events.record = mock.Mock(side_effect=RuntimeError(
            "violates check constraint ameesh_events_type_check"))
        with self.assertLogs("ameesh.component_report", level="WARNING") as logs:
            self.assertFalse(cr.publish_probe(events, payload, now=NOW))
        output = "\n".join(logs.output)
        self.assertIn("vm-2", output)
        self.assertIn("ameesh_events_type_check", output)

    def test_only_the_periodic_pass_publishes(self):
        text = (ROOT / "src" / "ameesh" / "component_report.py").read_text()
        self.assertIn("publish=args.reconcile and not args.dry_run", text)
        self.assertEqual(1, text.count("publish_probe(events, probe_payload("))
        # #11377 : seule autre publication, celle d'un hôte hors séquence
        self.assertEqual(2, text.count("publish_probe("
                                       ) - text.count("def publish_probe("))


if __name__ == "__main__":
    unittest.main()

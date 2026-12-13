# SPDX-License-Identifier: AGPL-3.0-only
"""#10437 (étude #10426 V3) : rapport hôte × composant en observation."""
import json
from pathlib import Path
import unittest

from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import staging_watch

ROOT = Path(__file__).resolve().parents[1]
A = "a" * 40   # release précédente
B = "b" * 40   # release active, descend de A
C = "c" * 40   # hors de la lignée (ne contient ni A ni B)
D = "d" * 40   # descend de B
NOW = 2_000_000_000.0
DAY = 86400.0

REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [
        {"name": "runtime", "host_classes": ["agents", "serveur", "poste"],
         "placement": "staging", "executor": "staging", "proof": "venv-path",
         "evidence": "attestation", "probe": ["/usr/bin/readlink", "/x"]},
        {"name": "adapter", "host_classes": ["agents"], "placement": "root",
         "executor": "bureau", "proof": "venv-path", "evidence": "adapter-tick",
         "probe": ["/usr/bin/readlink", "/y"],
         "requires": [{"component": "runtime", "range": ">=2.22.0 <3.0.0"}]},
        {"name": "helper", "host_classes": ["agents"], "placement": "root",
         "executor": "bureau", "proof": "fingerprint",
         "probe": ["/usr/bin/sha256sum", "/usr/local/sbin/h"],
         "source": "deploy/h.py"},
    ]}))


class FakeHistory(cr.History):
    """A ← B ← D ; C ailleurs ; tout autre SHA est hors de l'histoire."""
    parents = {B: A, D: B}

    def resolve(self, prefix):
        hits = [sha for sha in (A, B, C, D) if sha.startswith(prefix)]
        return hits[0] if len(hits) == 1 else None

    def descends(self, ancestor, descendant):
        cursor = descendant
        while cursor:
            if cursor == ancestor:
                return True
            cursor = self.parents.get(cursor)
        return False

    def blob_fingerprint(self, sha, path):
        return {B: "f" * 64, D: "f" * 64, A: "e" * 64}.get(sha)


ACTIVE = cr.Release(B, NOW - 3 * 3600, 10, "2.27.3")
OLDER = (cr.Release(A, NOW - 2 * DAY, 5, "2.27.2"),)
HOSTS = [cr.HostEntry("vm-1", "agents", "agents"),
         cr.HostEntry("srv", "server", "serveur"),
         cr.HostEntry("poste", "workstation", "poste")]


def obs(identity, **fields):
    return cr.Observation(identity, "test", NOW, **fields)


def state_of(report, host, component):
    return next(p for p in report.pairs
                if p.host == host and p.component == component)


class FiveStates(unittest.TestCase):
    def build(self, observations, versions=None, **kw):
        return cr.build(REGISTRY, HOSTS, observations, ACTIVE, FakeHistory(),
                        now=NOW, releases=OLDER, versions=versions, **kw)

    def test_up_to_date_by_ancestry(self):
        report = self.build({("vm-1", "runtime"): obs(D[:12])})
        self.assertEqual(state_of(report, "vm-1", "runtime").state, dc.UP_TO_DATE)

    def test_behind_with_age_from_oldest_missing_release(self):
        report = self.build({("vm-1", "runtime"): obs(C[:12])})
        pair = state_of(report, "vm-1", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)
        # C contient ni B ni A : le retard court depuis l'activation de A.
        self.assertAlmostEqual(pair.age_s, 2 * DAY)

    def test_behind_age_from_active_when_previous_is_contained(self):
        report = self.build({("vm-1", "runtime"): obs(A[:12])})
        pair = state_of(report, "vm-1", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertAlmostEqual(pair.age_s, 3 * 3600)

    def test_incompatible_dependency(self):
        report = self.build(
            {("vm-1", "runtime"): obs(B), ("vm-1", "adapter"): obs(B)},
            versions={("vm-1", "runtime"): "3.1.0"})
        self.assertEqual(state_of(report, "vm-1", "adapter").state,
                         dc.INCOMPATIBLE)

    def test_due_soon_and_expired(self):
        for expires in (NOW + 3600, NOW - 60):
            report = self.build({("vm-1", "helper"): obs(
                "v2.27.3", fingerprint="f" * 64, expires_at=expires)})
            self.assertEqual(state_of(report, "vm-1", "helper").state,
                             dc.DUE_SOON)

    def test_helper_fingerprint_against_release_tree(self):
        report = self.build({("vm-1", "helper"): obs(
            "v2.27.3", fingerprint="f" * 64, expires_at=NOW + 30 * DAY)})
        self.assertEqual(state_of(report, "vm-1", "helper").state, dc.UP_TO_DATE)
        report = self.build({("vm-1", "helper"): obs(
            "v2.22.0", fingerprint="e" * 64)})
        self.assertEqual(state_of(report, "vm-1", "helper").state, dc.BEHIND)
        report = self.build({("vm-1", "helper"): obs(
            None, fingerprint="9" * 64, reason="empreinte sans tag de release")})
        self.assertEqual(state_of(report, "vm-1", "helper").state,
                         dc.INCONCLUSIVE)

    def test_inconclusive_without_observation(self):
        report = self.build({})
        self.assertEqual(state_of(report, "vm-1", "runtime").state,
                         dc.INCONCLUSIVE)

    def test_sha_outside_history_is_inconclusive(self):
        report = self.build({("vm-1", "runtime"): obs("0123456789ab")})
        pair = state_of(report, "vm-1", "runtime")
        self.assertEqual(pair.state, dc.INCONCLUSIVE)
        self.assertIn("hors de l'histoire", pair.detail)

    def test_unproven_dependency_never_up_to_date(self):
        report = self.build({("vm-1", "adapter"): obs(B)})
        self.assertEqual(state_of(report, "vm-1", "adapter").state,
                         dc.INCONCLUSIVE)
        # Un retard reste un retard, même sans preuve de la dépendance.
        report = self.build({("vm-1", "adapter"): obs(A)})
        self.assertEqual(state_of(report, "vm-1", "adapter").state, dc.BEHIND)

    def test_installed_venv_also_checked(self):
        report = self.build({("vm-1", "runtime"): obs(B, also=(A,))})
        self.assertEqual(state_of(report, "vm-1", "runtime").state, dc.BEHIND)


class RequiredHosts(unittest.TestCase):
    def test_deferrable_hosts_reported_not_counted(self):
        report = cr.build(REGISTRY, HOSTS, {
            ("vm-1", "runtime"): obs(B), ("srv", "runtime"): obs(A),
            ("poste", "runtime"): obs(A)}, ACTIVE, FakeHistory(), now=NOW)
        self.assertTrue(state_of(report, "vm-1", "runtime").required)
        for host in ("srv", "poste"):
            pair = state_of(report, host, "runtime")
            self.assertFalse(pair.required)
            self.assertEqual(pair.state, dc.BEHIND)
        counts = report.counts()
        self.assertEqual(counts[dc.BEHIND], 0)
        self.assertEqual(report.counts(required_only=False)[dc.BEHIND], 2)
        # Les composants d'une autre classe ne sont pas attendus du poste.
        self.assertFalse(any(p.host == "poste" and p.component != "runtime"
                             for p in report.pairs))

    def test_host_outside_topology_is_reported(self):
        report = cr.build(REGISTRY, HOSTS, {("worker", "adapter"): obs(A)},
                          ACTIVE, FakeHistory(), now=NOW)
        pair = state_of(report, "worker", "adapter")
        self.assertTrue(pair.required)
        self.assertEqual(pair.state, dc.BEHIND)


class ReleaseChangedDuringRead(unittest.TestCase):
    def test_changed_release_makes_report_inconclusive(self):
        answers = iter([(ACTIVE, OLDER),
                        (cr.Release(D, NOW, 11, "2.27.4"), (ACTIVE,) + OLDER)])
        report = cr.collect(
            REGISTRY, lambda: next(answers),
            lambda: ({("vm-1", "runtime"): obs(B)}, {}), FakeHistory(),
            hosts=HOSTS, now=NOW)
        self.assertFalse(report.stable)
        self.assertTrue(all(p.state == dc.INCONCLUSIVE for p in report.pairs))
        self.assertIn("changée pendant la lecture", report.reason)

    def test_same_release_is_stable(self):
        report = cr.collect(
            REGISTRY, lambda: (ACTIVE, OLDER),
            lambda: ({("vm-1", "runtime"): obs(B)}, {}), FakeHistory(),
            hosts=HOSTS, now=NOW)
        self.assertTrue(report.stable)
        self.assertEqual(state_of(report, "vm-1", "runtime").state, dc.UP_TO_DATE)

    def test_local_probe_fills_this_host(self):
        report = cr.collect(
            REGISTRY, lambda: (ACTIVE, OLDER),
            lambda: ({("vm-1", "helper"): obs(None, reason="aucune preuve")}, {}),
            FakeHistory(), hosts=HOSTS, now=NOW,
            local=("vm-1", {"helper": obs("v2.27.3", fingerprint="f" * 64)}))
        self.assertEqual(state_of(report, "vm-1", "helper").state, dc.UP_TO_DATE)


class SharedEvidence(unittest.TestCase):
    def test_releases_from_attestations(self):
        rows = [{"id": 3, "ts": 30, "data": {"sha": B,
                                              "vm_adapter": {"tag": "v2.27.3"}}},
                {"id": 2, "ts": 20, "data": {"sha": B}},
                {"id": 1, "ts": 10, "data": {"sha": A}},
                {"id": 4, "ts": 40, "data": {"sha": "court"}}]
        active, older = cr.releases_from(rows)
        self.assertEqual(active.sha, B)
        self.assertEqual(active.version, "2.27.3")
        # Réattesté : l'activation est la première attestation du commit.
        self.assertEqual(active.activated_at, 20)
        self.assertEqual([r.sha for r in older], [A])

    def test_attestation_keeps_last_active_commit_of_deferred_host(self):
        topology = {h.name: h for h in HOSTS}
        rows = [{"id": 2, "ts": 20, "data": {
                    "sha": B, "hotes": {"vm-1": {"actif": B}},
                    "reportes": {"poste": {"raison": "poste absent"}}}},
                {"id": 1, "ts": 10, "data": {
                    "sha": A, "hotes": {"vm-1": {"actif": A},
                                        "poste": {"actif": A}}}}]
        out = cr.attestation_observations(rows, REGISTRY, topology)
        self.assertEqual(out[("vm-1", "runtime")].identity, B)
        self.assertEqual(out[("poste", "runtime")].identity, A)
        self.assertIn("reporté", out[("poste", "runtime")].reason)
        self.assertNotIn(("srv", "runtime"), out)

    def test_adapter_case_follows_vm_adapter_status(self):
        """Le cas adaptateur est lu par la preuve de l'alerte et la nomme."""
        tick = {"id": 7, "ts": NOW - 60, "data": {
            "host": "worker", "venv": "venv-" + A[:12],
            "running_venv": "venv-" + A[:12], "version": "2.22.0",
            "canon_ref": "x", "failure": None}}
        out = cr.adapter_observations([tick], REGISTRY, sha=B, canon_ref="x",
                                      now=NOW)
        observation = out[("worker", "adapter")]
        self.assertEqual(observation.alert, "vm_adapter_drift")
        status = staging_watch.vm_adapter_status(tick, B, "x", now=NOW)
        self.assertEqual(status["state"], "reporte")
        report = cr.build(REGISTRY, HOSTS, out, ACTIVE, FakeHistory(), now=NOW)
        pair = state_of(report, "worker", "adapter")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertEqual(pair.alert, "vm_adapter_drift")
        # Rattrapé : ni alerte nommée ni retard.
        caught = dict(tick, data=dict(tick["data"], venv="venv-" + B[:12],
                                      running_venv="venv-" + B[:12]))
        out = cr.adapter_observations([caught], REGISTRY, sha=B,
                                      canon_ref="x", now=NOW)
        self.assertIsNone(out[("worker", "adapter")].alert)

    def test_stale_adapter_tick_is_inconclusive(self):
        tick = {"id": 7, "ts": NOW - 2 * DAY, "data": {
            "host": "worker", "running_venv": "venv-" + B[:12],
            "venv": "venv-" + B[:12]}}
        out = cr.adapter_observations([tick], REGISTRY, sha=B, canon_ref="x",
                                      now=NOW)
        report = cr.build(REGISTRY, HOSTS, out, ACTIVE, FakeHistory(), now=NOW)
        self.assertEqual(state_of(report, "worker", "adapter").state,
                         dc.INCONCLUSIVE)


PROCESS_REGISTRY = dc.compile_registry(json.dumps({
    "schema": dc.SCHEMA,
    "components": [
        {"name": "executor", "host_classes": ["agents"], "placement": "staging",
         "executor": "staging", "proof": "venv-path", "evidence": "executor-tick",
         "probe": ["/usr/bin/readlink", "/z"]},
        {"name": "adapter", "host_classes": ["agents"], "placement": "root",
         "executor": "bureau", "proof": "venv-path", "evidence": "adapter-tick",
         "probe": ["/usr/bin/readlink", "/y"]},
    ]}))


class ProcessAgainstInstalledLink(unittest.TestCase):
    """Relecture cx2 de 75dc24d8a9eb : un lien installé récent ne masque
    jamais un processus resté sur l'ancienne release, ni son alerte."""

    def report(self, observations, local):
        return cr.collect(
            PROCESS_REGISTRY, lambda: (ACTIVE, OLDER),
            lambda: (observations, {}), FakeHistory(), hosts=HOSTS, now=NOW,
            local=("vm-1", local))

    def adapter_tick(self, running, *, ts=NOW - 60):
        tick = {"id": 7, "ts": ts, "data": {
            "host": "vm-1", "venv": "venv-" + running[:12],
            "running_venv": "venv-" + running[:12], "version": "2.27.2",
            "canon_ref": "x", "failure": None}}
        return cr.adapter_observations([tick], PROCESS_REGISTRY, sha=B,
                                       canon_ref="x", now=NOW)

    def test_adapter_recent_link_old_worker_stays_behind_with_alert(self):
        report = self.report(self.adapter_tick(A), {"adapter": obs(B)})
        pair = state_of(report, "vm-1", "adapter")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertEqual(pair.alert, "vm_adapter_drift")
        self.assertEqual(pair.observed, A[:12])
        self.assertIn("sonde locale", pair.source)

    def test_executor_recent_link_old_process_stays_behind(self):
        ticks = {("k", "vm-1"): {"id": 3, "ts": NOW - 60, "data": {
            "executor_venv": {"running": "venv-" + A[:12]}}}}
        shared = cr.executor_observations(ticks, PROCESS_REGISTRY, now=NOW)
        report = self.report(shared, {"executor": obs(B)})
        pair = state_of(report, "vm-1", "executor")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertEqual(pair.observed, A[:12])

    def test_old_link_behind_running_process_is_behind(self):
        ticks = {("k", "vm-1"): {"id": 3, "ts": NOW - 60, "data": {
            "executor_venv": {"running": "venv-" + B[:12]}}}}
        shared = cr.executor_observations(ticks, PROCESS_REGISTRY, now=NOW)
        report = self.report(shared, {"executor": obs(A)})
        self.assertEqual(state_of(report, "vm-1", "executor").state, dc.BEHIND)

    def test_stale_tick_stays_inconclusive_whatever_the_link(self):
        report = self.report(self.adapter_tick(B, ts=NOW - 2 * DAY),
                             {"adapter": obs(B)})
        pair = state_of(report, "vm-1", "adapter")
        self.assertEqual(pair.state, dc.INCONCLUSIVE)
        self.assertIn("lien installé", pair.detail)

    def test_no_tick_link_alone_proves_nothing(self):
        report = self.report({}, {"executor": obs(B), "adapter": obs(B)})
        for name in ("executor", "adapter"):
            pair = state_of(report, "vm-1", name)
            self.assertEqual(pair.state, dc.INCONCLUSIVE, name)
            self.assertIn("aucun tick", pair.detail)

    def test_both_current_is_up_to_date(self):
        ticks = {("k", "vm-1"): {"id": 3, "ts": NOW - 60, "data": {
            "executor_venv": {"running": "venv-" + D[:12]}}}}
        shared = cr.executor_observations(ticks, PROCESS_REGISTRY, now=NOW)
        report = self.report(shared, {"executor": obs(B)})
        self.assertEqual(state_of(report, "vm-1", "executor").state,
                         dc.UP_TO_DATE)


class ObservationOnly(unittest.TestCase):
    def test_module_writes_nothing_and_raises_no_alert(self):
        text = (ROOT / "src" / "ameesh" / "component_report.py").read_text()
        for forbidden in ("events.add", ".emit(", "ameesh-alert/1",
                          "hold_", "subprocess.run(", "sudo"):
            self.assertNotIn(forbidden, text)

    def test_registry_declares_evidence_and_rejects_unknown(self):
        registry = dc.load_registry(ROOT / "deploy" / "components.json")
        self.assertEqual(registry.get("vm-adapter").evidence, "adapter-tick")
        self.assertEqual(registry.get("runtime").evidence, "attestation")
        self.assertIsNone(registry.get("adapter-reinstall").evidence)
        bad = json.loads((ROOT / "deploy" / "components.json").read_text())
        bad["components"][0]["evidence"] = "rumeur"
        with self.assertRaises(dc.RegistryError):
            dc.compile_registry(json.dumps(bad))

    def test_no_host_name_in_engine(self):
        text = (ROOT / "src" / "ameesh" / "component_report.py").read_text()
        for name in ("pc-smichea", "manaty-mesh-1", "ameesh-agents",
                     "bureau-goal"):
            self.assertNotIn(name, text)

    def test_format_marks_deferrable_and_alert(self):
        report = cr.build(REGISTRY, HOSTS, {("poste", "runtime"): obs(A)},
                          ACTIVE, FakeHistory(), now=NOW)
        lines = cr.format_report(report)
        self.assertTrue(any("poste × runtime = en-retard" in line
                            and "reportable" in line for line in lines))
        self.assertTrue(lines[-1].startswith("hôtes requis"))


if __name__ == "__main__":
    unittest.main()

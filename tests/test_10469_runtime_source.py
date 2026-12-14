# SPDX-License-Identifier: AGPL-3.0-only
"""#10469 : un hôte hors de l'attestation lu sur la source la plus récente et
la plus forte (présence vivante, rattrapage déclaré, attestation)."""
import time
import unittest

from ameesh import component_drift as cd
from ameesh import component_report as cr
from ameesh import deployed_components as dc

from .test_10437_component_report import (
    A, ACTIVE, B, DAY, HOSTS, NOW, OLDER, REGISTRY, FakeHistory, state_of)
from .test_10438_component_drift import BOUNDS

TOPOLOGY = {h.name: h for h in HOSTS}
# La dernière attestation nomme vm-1 ; srv est reporté depuis 39 jours et
# garde l'attestation qui le nommait encore (commit A).
ATTESTED = [
    {"id": 20, "ts": ACTIVE.activated_at, "data": {
        "sha": B, "hotes": {"vm-1": {"actif": B}},
        "reportes": {"srv": {"raison": "serveur sans exécutant"},
                     "poste": {"raison": "poste absent"}}}},
    {"id": 1, "ts": NOW - 39 * DAY, "data": {
        "sha": A, "hotes": {"vm-1": {"actif": A}, "srv": {"actif": A}}}},
]


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def view(host, commit, *, online=True, seen=NOW - 60):
    return {"host": host, "online": online, "ameesh_commit": commit,
            "ameesh_version": "2.27.3", "last_seen_ts": seen}


def declaration(host, sha, *, result="ok", at=NOW - 3600):
    return {host: {"host": host, "sha": sha, "result": result,
                   "date": iso(at), "actor": "avatar", "tag": "v2.27.3"}}


def report(views=(), declarations=None):
    observations = cr.attestation_observations(ATTESTED, REGISTRY, TOPOLOGY)
    observations = cr.off_attestation(
        observations, ATTESTED, REGISTRY, TOPOLOGY,
        presence=cr.presence_observations(views),
        declared=cr.catchup_observations(declarations or {}))
    return cr.build(REGISTRY, HOSTS, observations, ACTIVE, FakeHistory(),
                    now=NOW, releases=OLDER)


class SourceOrder(unittest.TestCase):
    def test_live_presence_newer_than_attestation_is_up_to_date(self):
        pair = state_of(report([view("srv", B[:7])]), "srv", "runtime")
        self.assertEqual(pair.state, dc.UP_TO_DATE)
        self.assertEqual(pair.source, cr.PRESENCE)
        self.assertFalse(pair.declared)

    def test_declared_catchup_alone_is_up_to_date_but_declared(self):
        pair = state_of(report(declarations=declaration("srv", B)),
                        "srv", "runtime")
        self.assertEqual(pair.state, dc.UP_TO_DATE)
        self.assertTrue(pair.declared)
        self.assertEqual(pair.detail, cr.DECLARED)
        self.assertTrue(pair.to_dict()["declared"])

    def test_offline_presence_with_old_attestation_is_behind(self):
        pair = state_of(report([view("srv", B[:7], online=False)]),
                        "srv", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertTrue(pair.source.startswith("attestation"))

    def test_no_source_is_inconclusive(self):
        rows = [row for row in ATTESTED if row["id"] == 20]
        observations = cr.off_attestation(
            cr.attestation_observations(rows, REGISTRY, {}), rows, REGISTRY,
            {"srv": TOPOLOGY["srv"]}, presence={}, declared={})
        rep = cr.build(REGISTRY, HOSTS, observations, ACTIVE, FakeHistory(),
                       now=NOW, releases=OLDER)
        self.assertEqual(state_of(rep, "srv", "runtime").state,
                         dc.INCONCLUSIVE)

    def test_presence_beats_declaration(self):
        pair = state_of(report([view("srv", A[:7])],
                               declaration("srv", B)), "srv", "runtime")
        # la présence vivante dit A : la déclaration ne la couvre pas
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertEqual(pair.source, cr.PRESENCE)

    def test_older_declaration_never_beats_newer_attestation(self):
        stale = declaration("srv", B, at=NOW - 40 * DAY)
        pair = state_of(report(declarations=stale), "srv", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertFalse(pair.declared)

    def test_failed_declaration_says_nothing(self):
        pair = state_of(report(declarations=declaration(
            "srv", B, result="failed")), "srv", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)

    def test_host_named_by_latest_attestation_without_newer_source(self):
        pair = state_of(report(), "vm-1", "runtime")
        self.assertEqual(pair.state, dc.UP_TO_DATE)
        self.assertTrue(pair.source.startswith("attestation"))

    def test_named_with_old_active_then_newer_presence_is_up_to_date(self):
        # relecture cx2 : la dernière attestation nomme srv avec un actif
        # ancien (hors ligne à l'attestation) ; la présence postérieure dit B
        rows = [dict(ATTESTED[0], data=dict(
            ATTESTED[0]["data"], hotes={"vm-1": {"actif": B},
                                        "srv": {"actif": A, "online": False}},
            reportes={}))] + ATTESTED[1:]
        observations = cr.off_attestation(
            cr.attestation_observations(rows, REGISTRY, TOPOLOGY), rows,
            REGISTRY, TOPOLOGY,
            presence=cr.presence_observations([view("srv", B[:7])]),
            declared={})
        rep = cr.build(REGISTRY, HOSTS, observations, ACTIVE, FakeHistory(),
                       now=NOW, releases=OLDER)
        pair = state_of(rep, "srv", "runtime")
        self.assertEqual(pair.state, dc.UP_TO_DATE)
        self.assertEqual(pair.source, cr.PRESENCE)
        # sans présence, l'actif ancien de l'attestation reste en retard
        alone = cr.build(REGISTRY, HOSTS, cr.attestation_observations(
            rows, REGISTRY, TOPOLOGY), ACTIVE, FakeHistory(), now=NOW,
            releases=OLDER)
        self.assertEqual(state_of(alone, "srv", "runtime").state, dc.BEHIND)

    def test_named_with_old_active_then_later_catchup_is_declared(self):
        rows = [dict(ATTESTED[0], data=dict(
            ATTESTED[0]["data"], hotes={"vm-1": {"actif": B},
                                        "srv": {"actif": A}},
            reportes={}))] + ATTESTED[1:]
        observations = cr.off_attestation(
            cr.attestation_observations(rows, REGISTRY, TOPOLOGY), rows,
            REGISTRY, TOPOLOGY, presence={},
            declared=cr.catchup_observations(declaration("srv", B)))
        rep = cr.build(REGISTRY, HOSTS, observations, ACTIVE, FakeHistory(),
                       now=NOW, releases=OLDER)
        pair = state_of(rep, "srv", "runtime")
        self.assertEqual(pair.state, dc.UP_TO_DATE)
        self.assertTrue(pair.declared)

    def test_newer_presence_wins_over_a_current_attestation(self):
        # la source la plus récente l'emporte aussi quand elle dit moins bien
        pair = state_of(report([view("vm-1", A[:7])]), "vm-1", "runtime")
        self.assertEqual(pair.state, dc.BEHIND)
        self.assertEqual(pair.source, cr.PRESENCE)

    def test_format_names_presence(self):
        lines = cr.format_report(report([view("srv", B[:7])]))
        line = next(l for l in lines if l.startswith("srv × runtime"))
        self.assertIn("[source : %s]" % cr.PRESENCE, line)


class DeclaredNeverCloses(unittest.TestCase):
    def test_declared_up_to_date_keeps_the_lot(self):
        rep = report(declarations=declaration("srv", B))
        open_lots = {cd.source_for("srv", "runtime"): {"id": 42}}
        plans = cd.assess(rep, BOUNDS, open_lots=open_lots, pilot="pilote",
                          agents={})
        plan = next(p for p in plans
                    if p.host == "srv" and p.component == "runtime")
        self.assertEqual(plan.action, "none")
        self.assertIn("non prouvé", plan.reason)


if __name__ == "__main__":
    unittest.main()

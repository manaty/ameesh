# SPDX-License-Identifier: AGPL-3.0-only
"""#11345 — une exception de paquet `incident` tombe au retour au vert de la cible.

#11305 (28/12) : validé 13:53Z, `main` redevenu vert à 15:01Z, fusionné
16:22Z hors feu ; l'exception `incident` restait déclarée (`declared_in`
sans levée) et `packet_candidates` excluait le lot de tout paquet jusqu'à un
nouveau gel. La veille, #11270 (26 courriers). L'exception `incident` (cible
rouge, canon §11 bis) ne vaut que tant que la cible est rouge : une exécution
complète verte de la cible après la déclaration la lève.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import packet_guard, storage, work

SHA = "a" * 40
TARGET = "b" * 40
REPO = "owner/produit"


def _event(kind="incident", ts=1000.0, sha=SHA):
    return {"id": 7, "note": packet_guard.marker(kind, sha, "cible rouge"),
            "created_ts": ts}


def _run(status="success", ts=2000.0, workflow="tests.yml", run_id=42):
    return {"repo": REPO, "branch": "main", "head_sha": TARGET, "status": status,
            "workflow": workflow, "run_id": run_id, "concluded_ts": ts}


class LiftedTest(unittest.TestCase):
    def declaration(self, **kw):
        return packet_guard.declared_in([_event(**kw)], SHA)

    def test_green_target_after_declaration_lifts_incident(self):
        lift = packet_guard.lifted(self.declaration(), [_run(), _run(
            workflow="contract.yml", run_id=43, ts=2100.0)])
        self.assertIsNotNone(lift)
        self.assertEqual(lift["head_sha"], TARGET)
        self.assertEqual(lift["run_id"], 43)
        self.assertEqual(lift["concluded_ts"], 2100.0)

    def test_green_before_declaration_does_not_lift(self):
        self.assertIsNone(packet_guard.lifted(self.declaration(ts=3000.0), [_run()]))

    def test_one_red_or_unconcluded_workflow_keeps_the_exception(self):
        for other in (_run(status="failure", workflow="contract.yml"),
                      dict(_run(workflow="contract.yml"), concluded_ts=None)):
            with self.subTest(other=other):
                self.assertIsNone(packet_guard.lifted(self.declaration(),
                                                      [_run(), other]))

    def test_no_reading_keeps_the_exception(self):
        self.assertIsNone(packet_guard.lifted(self.declaration(), None))
        self.assertIsNone(packet_guard.lifted(self.declaration(), []))
        undated = dict(self.declaration(), created_ts=None)
        self.assertIsNone(packet_guard.lifted(undated, [_run()]))

    def test_unblock_never_expires_on_target_color(self):
        self.assertIsNone(packet_guard.lifted(self.declaration(kind="unblock"), [_run()]))

    def test_target_runs_reads_only_this_repository(self):
        st = mock.Mock()
        st.ci.latest_concluded.return_value = [
            _run(), dict(_run(), repo="owner/autre", status="failure")]
        with mock.patch.object(storage, "of", return_value=st):
            rows = packet_guard.target_runs(object(), "Owner/Produit", "origin/main")
        st.ci.latest_concluded.assert_called_once_with(["main"])
        self.assertEqual([row["repo"] for row in rows], [REPO])

    def test_target_runs_unreadable_or_unknown_repo_is_none(self):
        st = mock.Mock()
        st.ci.latest_concluded.side_effect = RuntimeError("offline")
        with mock.patch.object(storage, "of", return_value=st):
            self.assertIsNone(packet_guard.target_runs(object(), REPO, "main"))
            self.assertIsNone(packet_guard.target_runs(object(), "", "main"))


class CheckMergeTest(unittest.TestCase):
    """La garde de fusion relit la même fin de validité : un lot dont
    l'incident est levé ne fusionne plus hors paquet."""

    def check(self, runs, kind="incident"):
        st = mock.Mock()
        st.ci.latest_concluded.return_value = runs
        with mock.patch.object(storage, "of", return_value=st), \
                mock.patch.object(work, "events", return_value=[_event(kind=kind)]):
            return packet_guard.check_merge(object(), 7, "auditeur/x", "main", SHA,
                                            repo=REPO)

    def test_lifted_incident_refuses_the_direct_merge(self):
        with self.assertRaisesRegex(packet_guard.PacketGuardError,
                                    "lifted: target green again"):
            self.check([_run()])

    def test_red_target_keeps_the_incident_merge(self):
        out = self.check([_run(status="failure")])
        self.assertTrue(out["allowed"])
        self.assertEqual(out["exception"], "incident")

    def test_unblock_stays_allowed_on_green_target(self):
        self.assertTrue(self.check([_run()], kind="unblock")["allowed"])


if __name__ == "__main__":
    unittest.main()

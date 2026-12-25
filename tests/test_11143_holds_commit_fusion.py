# SPDX-License-Identifier: AGPL-3.0-only
"""#11143 : l'issue 1 compare la sonde au commit de fusion du lot.

Témoin : histoire linéaire c0..c10, lot fusionné en c0, sonde observant c5,
release active c10 → aucun hold (et la retenue existante est levée) ; un
lot fusionné en c8, même sonde → hold. Le doute (histoire absente, commit
inconnu, lien installé en retard, sonde non concluante) garde la retenue.
"""
from __future__ import annotations

import unittest

from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import undeployed_holds as uh

from tests.test_10439_undeployed_holds import BOUNDS, REGISTRY, touched

C = ["%040x" % (0xc0 + n) for n in range(11)]


class LinearHistory(cr.History):
    def resolve(self, prefix):
        found = [sha for sha in C if sha.startswith(str(prefix or ""))]
        return found[0] if prefix and len(found) == 1 else None

    def descends(self, ancestor, descendant):
        return C.index(ancestor) <= C.index(descendant)


def probe(observed, state=dc.BEHIND, also=()):
    return cr.Pair(host="a", component="vm-adapter", required=True,
                   state=state, age_s=60.0, placement="root",
                   observed=observed, also=tuple(also))


def assess(merged, pair, *, held=False, history=LinearHistory()):
    impact = touched("deploy/root/x.py")
    lot = uh.Lot(9931, "lot", merged, 1000.0, impact.touches,
                 impact.unknown_paths, impact.invalid_changes)
    report = cr.Report(cr.Release(C[10], 1900.0, 1, "2.48.3"),
                       (pair, cr.Pair(host="a", component="adapter-catchup",
                                      required=True, state=dc.UP_TO_DATE,
                                      placement="root")),
                       now=2000.0)
    current = {9931: {"vm-adapter": 1000.0}} if held else {}
    return [plan for plan in uh.assess(
        [lot], report=report, bounds=BOUNDS, registry=REGISTRY,
        current=current, now=2000.0, history=history)
        if plan.component == "vm-adapter"]


class CommitDeFusionTest(unittest.TestCase):
    def test_old_lot_already_posed_is_not_held_again(self):
        self.assertEqual([], assess(C[0], probe(C[5])))

    def test_old_lot_held_is_lifted_citing_its_commit(self):
        plans = assess(C[0], probe(C[5]), held=True)
        self.assertEqual(["lift"], [plan.action for plan in plans])
        self.assertIn("déploiement constaté", plans[0].note)
        self.assertIn(C[0][:12], plans[0].note)

    def test_recent_lot_not_yet_posed_is_held(self):
        plans = assess(C[8], probe(C[5]))
        self.assertEqual(["pose"], [plan.action for plan in plans])

    def test_installed_link_behind_the_lot_keeps_the_hold(self):
        plans = assess(C[3], probe(C[5], also=[C[2]]))
        self.assertEqual(["pose"], [plan.action for plan in plans])

    def test_doubt_keeps_the_release_as_proxy(self):
        self.assertEqual(["pose"], [p.action for p in assess(
            C[0], probe(C[5]), history=None)])
        self.assertEqual(["pose"], [p.action for p in assess(
            "f" * 40, probe(C[5]))])
        self.assertEqual(["pose"], [p.action for p in assess(
            C[0], probe("e" * 40))])
        self.assertEqual(["pose"], [p.action for p in assess(
            C[0], probe(C[5], state=dc.INCOMPATIBLE))])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11663 : l'estimation d'un porteur « Paquet horaire h-… » est posée d'office
par `scripts/paquet-horaire.py` au nom du pilote ; son biais est rattaché à
l'outil (`estimates.PACKET_ESTIMATOR`), jamais au pilote, et l'alerte dit de
corriger la constante de l'outil."""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import alert_briefs, estimates, exploitation

NOW = 1_800_000_000.0


def _row(i, actual, est, *, title, by="mesh-design"):
    merged = NOW + i
    return {"id": i, "type": "evolution", "change_size": None, "assignee": "dev1",
            "title": title, "started_ts": merged - actual * 60, "merged_ts": merged,
            "estimate_minutes": est, "estimate_by": by, "late": False}


def _packet(i, actual=50):
    return _row(i, actual, 165, title="Paquet horaire h-20270101-%02d — composition "
                "automatique (§11 bis, §12)" % i)


def _judged(i, actual=150):
    return _row(100 + i, actual, 120, title="lot découpé %d" % i)


def _alerts(body):
    with mock.patch.object(estimates, "current_reference",
                           return_value={"id": 7, "published_ts": NOW, "body": body}):
        return exploitation._estimate_bias(types.SimpleNamespace(), object(), [], [])


class PacketEstimatorTest(unittest.TestCase):

    def test_estimateur_d_un_porteur_est_l_outil(self):
        self.assertEqual(estimates.estimator_of(_packet(1)), estimates.PACKET_ESTIMATOR)
        self.assertEqual(estimates.estimator_of(_judged(1)), "mesh-design")
        # un titre qui cite un paquet sans en être le porteur reste au pilote
        row = _row(2, 10, 10, title="Corriger le Paquet horaire h-20270101-01")
        self.assertEqual(estimates.estimator_of(row), "mesh-design")
        row = _row(3, 10, 10, title="x", by=None)
        self.assertEqual(estimates.estimator_of(row), estimates.work_mod.UNKNOWN_ACTOR)

    def test_les_porteurs_ne_font_plus_le_biais_du_pilote(self):
        # cas du 01/01 : les porteurs (×0,30) dominaient, le pilote
        # paraissait surestimer alors que ses estimations jugées sont à ×1,25
        rows = [_packet(i) for i in range(1, 7)] + [_judged(i) for i in range(1, 5)]
        body = estimates.build_reference(rows, {}, now=NOW)
        by = {e["estimator"]: e for e in body["estimators"]}
        self.assertEqual(by["mesh-design"]["lots"], 4)
        self.assertAlmostEqual(by["mesh-design"]["median_ratio"], 1.25)
        self.assertFalse(by["mesh-design"]["biased"])
        self.assertEqual(by[estimates.PACKET_ESTIMATOR]["lots"], 6)
        self.assertTrue(by[estimates.PACKET_ESTIMATOR]["biased"])
        self.assertEqual([e["estimator"] for e in body["bias"]],
                         [estimates.PACKET_ESTIMATOR])
        self.assertEqual([a["agent"] for a in _alerts(body)],
                         [estimates.PACKET_ESTIMATOR])

    def test_le_courrier_de_l_outil_nomme_sa_constante(self):
        body = estimates.build_reference([_packet(i) for i in range(1, 5)], {}, now=NOW)
        (alert,) = _alerts(body)
        text = alert_briefs._estimate_bias(alert)
        self.assertIn("CARRIER_ESTIMATE", text)
        self.assertIn("scripts/paquet-horaire.py", text)
        self.assertNotIn("--estimate-source", text)
        # témoin : un agent garde la consigne de la référence
        judged = estimates.build_reference(
            [_row(i, 50, 165, title="lot %d" % i) for i in range(1, 5)], {}, now=NOW)
        (alert,) = _alerts(judged)
        self.assertIn("--estimate-source", alert_briefs._estimate_bias(alert))


if __name__ == "__main__":
    unittest.main()

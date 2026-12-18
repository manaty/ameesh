# SPDX-License-Identifier: AGPL-3.0-only
"""#10413 : un train en pause dont le projet est suspendu par un hold de pilote
(gel de l'owner consigné, fenêtre d'observation non échue) est une attente
voulue : ni alerte `train_paused`, ni relance de 6 h, jusqu'à la levée ou
l'échéance. Une lecture du hold impossible ne tait rien.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import exploitation

NOW = 1000.0 + 25 * 3600


class Db:
    def query(self, *args, **kwargs):
        return [{"target_key": "nexlink:develop", "revision": 133,
                 "document": {"phase": "paused", "started_ts": 1000.0,
                              "failures": 1}}]


class TrainPausedUnderHoldTest(unittest.TestCase):
    def test_projet_suspendu_sans_alerte(self):
        seen = []
        hold = {"what": "hold", "by": "orchestrateur", "pilot": True,
                "until": NOW + 3600}
        alerts = exploitation._train_paused(
            Db(), NOW, hold_of=lambda project: seen.append(project) or hold)
        self.assertEqual(alerts, [])
        self.assertEqual(seen, ["nexlink"])

    def test_sans_hold_l_alerte_part(self):
        alerts = exploitation._train_paused(Db(), NOW, hold_of=lambda project: None)
        self.assertEqual([a["type"] for a in alerts], ["train_paused"])

    def test_hold_illisible_ne_tait_rien(self):
        with mock.patch("ameesh.creation_gate.project_hold",
                        side_effect=RuntimeError("journal illisible")):
            alerts = exploitation._train_paused(Db(), NOW)
        self.assertEqual(len(alerts), 1)

    def test_lecture_reelle_du_hold_de_projet(self):
        hold = {"what": "hold", "pilot": True}
        with mock.patch("ameesh.creation_gate.project_hold",
                        return_value=hold) as read:
            self.assertEqual(exploitation._train_paused(Db(), NOW, cfg="cfg"), [])
        self.assertEqual(read.call_args.args[1], "nexlink")
        self.assertEqual(read.call_args.kwargs, {"cfg": "cfg", "now": NOW})


if __name__ == "__main__":
    unittest.main()

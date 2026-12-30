# SPDX-License-Identifier: AGPL-3.0-only
"""#11490 : une alerte SLO à plusieurs gardiens nomme un seul relanceur.

Constat (nuit du 30/12, H2) : #11414 et #11407, deux P1, ont été relancés dans
la même minute par le bureau et par l'auditeur (14 courriers, la cible répond
deux fois). Le relanceur suit l'ordre fixe de l'escalade du §9 : porteur, puis
pilote, puis route humaine (bureau), puis auditeur ; un vivant d'abord dans
chaque rang. Les autres gardiens reçoivent l'alerte en `info`, sans urgence,
avec le nom du relanceur et l'échéance du palier suivant.
"""
from __future__ import annotations

import time
import unittest

from ameesh import alert_briefs, mail


def _row(name, live=True):
    return {"name": name, "team": "ameesh", "lease_live": live, "status": "idle",
            "lease_owner": "runner-" + name if live else None}


BY_NAME = {name: _row(name) for name in ("dev1", "orch", "bureau", "auditeur")}
SINCE = 1_767_000_000.0


def _alert(**delta):
    alert = {"type": "slo_breach", "agent": "dev1", "lot": 11414, "level": 3,
             "since": SINCE, "threshold": 600.0, "urgent": True, "critical": True,
             "targets": ["avatar", "auditeur"], "orchestrators": ["orch"],
             "step": "verdict_merge"}
    alert.update(delta)
    return alert


def _modes(alert, names, by_name=BY_NAME):
    return alert_briefs.quiet_modes(alert, {n: "brief" for n in names}, by_name,
                                    avatar_names=("bureau",))


class SloRelauncherTest(unittest.TestCase):
    def test_p1_bureau_et_auditeur_un_seul_reveille(self):
        modes = _modes(_alert(agent=None), ["bureau", "auditeur"])
        # ordre §9 : la route humaine (bureau) avant l'auditeur
        self.assertEqual(set(modes), {"auditeur"})
        payload = modes["auditeur"]["payload"]
        self.assertEqual(payload["relauncher"], "bureau")
        self.assertIs(payload["urgent"], False)
        self.assertEqual(mail.passive_reason({"payload": payload}), "info")
        # échéance : le palier suivant (départ + 4 × délai au niveau 3)
        self.assertEqual(payload["relaunch_due_ts"], SINCE + 4 * 600.0)

    def test_ordre_fixe_du_paragraphe_9(self):
        names = ["auditeur", "bureau", "orch", "dev1"]
        self.assertEqual(alert_briefs.slo_relauncher(
            _alert(), names, BY_NAME, avatar_names=("bureau",)), "dev1")
        self.assertEqual(alert_briefs.slo_relauncher(
            _alert(agent=None), names, BY_NAME, avatar_names=("bureau",)), "orch")
        self.assertEqual(alert_briefs.slo_relauncher(
            _alert(agent=None), ["auditeur", "bureau"], BY_NAME,
            avatar_names=("bureau",)), "bureau")

    def test_stable_d_une_passe_a_l_autre(self):
        names = ["auditeur", "bureau"]
        self.assertEqual(_modes(_alert(agent=None), names),
                         _modes(_alert(agent=None), names))

    def test_rang_sans_vivant_cede_au_suivant(self):
        by_name = dict(BY_NAME, orch=_row("orch", live=False))
        self.assertEqual(alert_briefs.slo_relauncher(
            _alert(agent=None), ["orch", "bureau", "auditeur"], by_name,
            avatar_names=("bureau",)), "bureau")

    def test_non_urgent_aussi(self):
        modes = _modes(_alert(agent=None, urgent=False, critical=False, level=2,
                              step="build_quiet"), ["orch", "auditeur"])
        self.assertEqual(set(modes), {"auditeur"})
        self.assertEqual(modes["auditeur"]["payload"]["relauncher"], "orch")

    def test_seul_gardien_garde_son_reveil(self):
        self.assertEqual(_modes(_alert(agent=None), ["bureau"]), {})
        self.assertEqual(_modes(_alert(agent=None), ["thread:bureau", "auditeur"]), {})

    def test_le_texte_nomme_le_relanceur_et_l_echeance(self):
        payload = _modes(_alert(agent=None), ["bureau", "auditeur"])["auditeur"]["payload"]
        text = alert_briefs.with_relauncher("SLO breach #11414.\n", payload)
        due = time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(SINCE + 2400.0))
        self.assertIn("Relauncher: bureau", text)
        self.assertIn("do not relaunch", text)
        self.assertIn(due, text)
        self.assertTrue(text.startswith("SLO breach #11414."))
        # sans relanceur, le texte est inchangé
        self.assertEqual(alert_briefs.with_relauncher("x", {"info": True}), "x")


if __name__ == "__main__":
    unittest.main()

"""#11346 : le brief SLO P1 nomme le pilote pour le feu et la fusion.

`work fire` refuse l'auditeur et l'avatar (fire.py) ; un brief qui leur confie
le geste les fait tenter le feu, être refusés, puis fusionner sans feu
(alerte #270278 sur #11305, 28/12)."""
import unittest

from ameesh import alert_briefs


def _alert(level: int) -> dict:
    return {"type": "slo_breach", "lot": 11346, "agent": "worker",
            "level": level, "step": "blocked_freeze",
            "targets": ["avatar", "auditeur"], "critical": True,
            "title": "un titre", "lot_state": "qa",
            "value": 9000, "threshold": 3600}


class BriefP1FireExecutantTest(unittest.TestCase):
    def test_le_pilote_donne_le_feu_et_fusionne(self):
        for level in (1, 2, 3):
            text = alert_briefs._slo_breach(_alert(level), desk="bureau")
            self.assertIn("the pilot gives the fire and merges", text)
            self.assertIn("the bureau and the auditor chase the pilot", text)
            self.assertIn("do not fire or merge themselves", text)
            self.assertNotIn("handles it with the auditor", text)


if __name__ == "__main__":
    unittest.main()

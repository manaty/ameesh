# SPDX-License-Identifier: AGPL-3.0-only
"""#11163 et #11172 : seul un avatar externe est irremplaçable."""
from __future__ import annotations

import time
import unittest

from ameesh import alert_briefs, registry, slo, storage, work

from .test_789_slo_alerts import HEURE, _Base


class AssigneeUnreplaceableTest(unittest.TestCase):
    """La lecture pure : qui peut remplacer l'assigné ?"""

    def test_avatar_externe_est_sans_remplacant(self):
        rows = {
            "bureau": {"name": "bureau", "host": "bureau-goal",
                       "mode": "externe"},
            "dev1": {"name": "dev1", "host": "bureau-goal"},
        }
        self.assertTrue(slo.assignee_unreplaceable("bureau", rows))

    def test_seul_agent_admis_sur_son_hote_est_remplacable(self):
        rows = {
            "dev1": {"name": "dev1", "host": "solo",
                     "admitted_hosts": ["solo"]},
            "dev2": {"name": "dev2", "host": "autre",
                     "admitted_hosts": ["autre"]},
        }
        self.assertFalse(slo.assignee_unreplaceable("dev1", rows))

    def test_un_autre_agent_admis_sur_le_meme_hote_est_un_remplacant(self):
        rows = {
            "dev1": {"name": "dev1", "host": "solo",
                     "admitted_hosts": ["solo"]},
            "dev2": {"name": "dev2", "host": "autre",
                     "admitted_hosts": ["autre", "solo"]},
        }
        self.assertFalse(slo.assignee_unreplaceable("dev1", rows))

    def test_retire_et_externe_ne_comptent_pas_comme_remplacants(self):
        rows = {
            "dev1": {"name": "dev1", "host": "solo",
                     "admitted_hosts": ["solo"]},
            "ancien": {"name": "ancien", "host": "solo",
                       "admitted_hosts": ["solo"], "retired_ts": 123.0},
            "session": {"name": "session", "host": "solo",
                        "admitted_hosts": ["solo"], "mode": "externe"},
        }
        self.assertFalse(slo.assignee_unreplaceable("dev1", rows))

    def test_hote_de_la_ligne_quand_admitted_hosts_est_absent(self):
        rows = {
            "dev1": {"name": "dev1", "host": "solo"},
            "dev2": {"name": "dev2", "host": "autre"},
        }
        self.assertFalse(slo.assignee_unreplaceable("dev1", rows))
        rows["dev2"]["host"] = "solo"
        self.assertFalse(slo.assignee_unreplaceable("dev1", rows))

    def test_assigné_inconnu_ou_vide(self):
        self.assertFalse(slo.assignee_unreplaceable("", {"dev1": {"host": "x"}}))
        self.assertFalse(slo.assignee_unreplaceable("absente", {"dev1": {"host": "x"}}))


class SloBreachUnreplaceableTest(unittest.TestCase):
    """Le texte des niveaux 2 et 3 ne prescrit jamais de réaffecter."""

    def alert(self, level):
        return {
            "type": "slo_breach", "lot": 11156,
            "title": "geste sur bureau-goal", "lot_state": "intake",
            "step": "intake_started", "step_label": "start", "level": level,
            "agent": "bureau", "value": 3600, "threshold": 900,
            "critical": True, "assignee_unreplaceable": True,
            "targets": ["pilot"], "orchestrators": ["orch"], "waiting": {},
        }

    def test_niveaux_2_et_3_sans_reaffectation(self):
        for level in (2, 3):
            with self.subTest(level=level):
                text = alert_briefs._slo_breach(self.alert(level), level=level)
                self.assertNotIn("reassign", text.lower())
                self.assertNotIn("work assign", text)
                self.assertIn("hold: attente externe", text)
                self.assertIn("work set-priority", text)

    def test_lecture_depuis_le_registre_sans_champ_dans_l_alerte(self):
        listing = [
            {"name": "bureau", "team": "", "host": "bureau-goal",
             "mode": "externe", "lease_live": False},
            {"name": "orch", "team": "", "host": "h1", "mode": "execute",
             "lease_live": True},
        ]
        alert = self.alert(2)
        alert.pop("assignee_unreplaceable")
        text = alert_briefs.briefs(
            alert, listing, orchestrator_names=("orch",))["orch"]
        self.assertNotIn("reassign", text.lower())
        self.assertNotIn("work assign", text)
        self.assertIn("hold: attente externe", text)


class SloExterneReassignTest(_Base):
    """La passe SLO réelle marque l'assigné sans remplaçant."""

    def test_p1_avatar_externe_niveaux_2_et_3(self):
        registry.upsert(self.db, "bureau_ext", harness="codex",
                        host="bureau-goal", mode="externe")
        self.db.execute(
            "UPDATE agent_registry SET responsible = 'human:proprio',"
            " admitted_hosts = ARRAY['bureau-goal'] WHERE name = 'bureau_ext'")
        lot = work.add(self.db, title="geste réservé", assignee="bureau_ext",
                       externe=True, cfg=self.cfg, priority=1,
                       actor="human:proprio")
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s", (20 * 60.0, lot["id"]))
        for offset_s, expected_level in ((40 * 60.0, 2), (50 * 60.0, 3)):
            with self.subTest(level=expected_level):
                self.db.execute(
                    "UPDATE work_items SET created_at = now()"
                    " - make_interval(secs => %s) WHERE id = %s",
                    (offset_s, lot["id"]))
                self.now = time.time()
                alerts = [a for a in self.slo() if a["lot"] == lot["id"]]
                self.assertEqual(
                    [(a["step"], a["level"]) for a in alerts],
                    [("intake_started", expected_level)])
                alert = alerts[0]
                self.assertTrue(alert.get("assignee_unreplaceable"))
                text = alert_briefs._slo_breach(alert, level=expected_level)
                listing = storage.of(self.db).operations.listing()
                briefs = alert_briefs.briefs(
                    alert, listing, orchestrator_names=("orch",),
                    auditor_names=("auditeur",),
                    avatar_names=("bureau_ext",))
                self.assertTrue(briefs)
                for body in [text] + list(briefs.values()):
                    self.assertNotIn("reassign", body.lower())
                    self.assertNotIn("work assign", body)
                    self.assertIn("hold: attente externe", body)
                    self.assertIn("work set-priority", body)

    def test_seul_agent_admis_sur_son_hote(self):
        registry.upsert(self.db, "dev_solo", harness="claude", host="solo-h")
        self.db.execute(
            "UPDATE agent_registry SET admitted_hosts = ARRAY['solo-h']"
            " WHERE name = 'dev_solo'")
        lot = work.add(self.db, title="lot sur hôte solo", assignee="dev_solo",
                       cfg=self.cfg)
        self.age(2.5 * HEURE, lot)
        self.now = time.time()
        alerts = [a for a in self.slo() if a["lot"] == lot["id"]]
        self.assertEqual([(a["step"], a["level"]) for a in alerts],
                         [("intake_started", 2)])
        alert = alerts[0]
        self.assertFalse(alert.get("assignee_unreplaceable", False))
        for level in (2, 3):
            text = alert_briefs._slo_breach(alert, level=level)
            self.assertIn("reassign", text.lower())
            self.assertNotIn("hold: attente externe", text)

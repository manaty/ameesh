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


# --------------------------------------------------------------------------
# B impl-11 (#60255) : remise partielle, gardien revenu à la passe suivante
# --------------------------------------------------------------------------

from unittest import mock as _mock  # noqa: E402

from ameesh import notify  # noqa: E402

from . import test_789_slo_alerts as _slo_bench  # noqa: E402
from . import test_789_slo_alerts_notify as _notify_bench  # noqa: E402


class SloRelauncherAcrossPassesTest(_slo_bench._Base):
    """Le relanceur se garde d'une passe à l'autre : le gardien servi plus tard
    lit en `info`, jamais un second réveil au même palier (P1, niveau 3 :
    bureau et auditeur, le scénario de #11414/#11407). Banc de #789 t2, sans
    en rejouer les cas."""

    def setUp(self):
        super().setUp()
        self.desk = "%s/desktop-11490-%s.log" % (self.tmp, self._testMethodName)
        self.logs: list = []
        self.now = time.time()

    notifier = _notify_bench.NotifyLivreTest.notifier
    p1 = _notify_bench.NotifyLivreTest.p1

    def lease(self, name, live):
        self.db.execute(
            "UPDATE agent_registry SET lease_expires_at = now() + %s * interval '1 hour'"
            " WHERE name = %s", (1 if live else -1, name))

    def deliver(self):
        # un seul notificateur d'une passe à l'autre : son registre de remise
        # est celui d'un exécuteur réel
        if getattr(self, "_notifier", None) is None:
            self._notifier = self.notifier(types=["long_turn"])
        with _mock.patch.object(notify.avatars, "from_canons",
                                return_value={"human:owner": "bureau"}):
            self._notifier.run_pass(self.db, current=self.slo())

    def mails(self):
        return [(r["recipient"], r["payload"] or {}) for r in self.db.query(
            "SELECT recipient, payload FROM agent_mailbox ORDER BY id")]

    def woken(self):
        return [name for name, payload in self.mails()
                if name in ("bureau", "auditeur") and not payload.get("info")]

    def test_une_passe_un_seul_reveil(self):
        self.p1()
        self.deliver()
        self.assertEqual(self.woken(), ["bureau"])
        info = dict(self.mails())["auditeur"]
        self.assertEqual(info["relauncher"], "bureau")

    def test_auditeur_revenu_lit_en_info(self):
        self.p1()
        self.lease("auditeur", False)
        self.deliver()
        self.assertEqual(self.woken(), ["bureau"])
        self.lease("auditeur", True)
        self.deliver()
        self.assertEqual(self.woken(), ["bureau"])
        self.assertEqual(dict(self.mails())["auditeur"].get("relauncher"), "bureau")

    def test_bureau_revenu_apres_l_auditeur_lit_en_info(self):
        # l'ordre §9 nommerait le bureau ; l'auditeur déjà réveillé le reste
        self.p1()
        self.lease("bureau", False)
        self.deliver()
        self.assertEqual(self.woken(), ["auditeur"])
        self.lease("bureau", True)
        self.deliver()
        self.assertEqual(self.woken(), ["auditeur"])
        self.assertEqual(dict(self.mails())["bureau"].get("relauncher"), "auditeur")

    def test_simulation_sans_keyerror(self):
        # #11502 : en `dry_run`, aucune remise ne crée l'entrée du registre ;
        # le relanceur calculé ne doit pas y écrire (KeyError).
        self.p1()
        dry = self.notifier(types=["long_turn"])
        dry.dry_run, dry.sender = True, notify.DrySender()
        with _mock.patch.object(notify.avatars, "from_canons",
                                return_value={"human:owner": "bureau"}):
            dry.run_pass(self.db, current=self.slo())
        self.assertEqual(self.woken(), [])
        self.assertFalse([line for line in self.logs if "KeyError" in line])


class PalierRelauncherTest(unittest.TestCase):
    def test_le_relanceur_retenu_reste_tant_qu_il_est_gardien(self):
        alert = _alert(agent=None)
        self.assertEqual(alert_briefs.slo_palier_relauncher(
            alert, {"bureau", "auditeur"}, BY_NAME, kept="auditeur",
            avatar_names=("bureau",)), "auditeur")
        self.assertEqual(alert_briefs.slo_palier_relauncher(
            alert, {"bureau", "auditeur"}, BY_NAME, kept="parti",
            avatar_names=("bureau",)), "bureau")
        self.assertIsNone(alert_briefs.slo_palier_relauncher(
            alert, {"bureau"}, BY_NAME, avatar_names=("bureau",)))

    def test_relanceur_fixe_vaut_pour_un_seul_gardien_a_servir(self):
        modes = alert_briefs.quiet_modes(_alert(agent=None), {"auditeur": "b"}, BY_NAME,
                                         relauncher="bureau")
        self.assertEqual(modes["auditeur"]["payload"]["relauncher"], "bureau")

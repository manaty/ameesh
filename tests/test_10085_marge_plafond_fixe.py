# SPDX-License-Identifier: AGPL-3.0-only
"""#10085 — la marge de résumé vaut aussi sous un plafond fixe du compte.

Séquence des rotations sans résumé du 09/12 (auditeur, orchestrateur) : un
agent critique tourne sur un compte déclaré `cap: 0.9`. La continuité le
gardait jusqu'à 90 %, la bascule partait au plafond, et
`account_turn.summary_possible` refusait alors le tour de résumé sous l'ancien
compte (« account cap 90 % ») : la session repartait du brief déterministe.
La marge de résumé (#7006) se mesure désormais depuis la limite dure la plus
basse — 100 % ou un plafond fixe — : le critique quitte le compte à 88 %, quand
le résumé y est encore possible. Aucun plafond n'est relevé.
"""
from __future__ import annotations

from ameesh import accounts

from .test_7006_summary_margin import _MargeBase


class MargeSousPlafondFixeTest(_MargeBase):
    def _summary_possible_on(self, name: str):
        from ameesh import account_turn
        old = accounts.by_name(self.items, name)
        return account_turn.summary_possible(old, self.book, self.items, now=self.now)

    def test_sequence_bascule_avant_le_plafond_fixe_resume_possible(self):
        # primaire : `cap: 0.9` ; le secondaire, libre, peut accueillir la session
        self.gauges = {"primaire": self._reading(0.885),
                       "secondaire": self._reading(0.30)}
        self.assertTrue(self._summary_possible_on("primaire")[0],
                        "témoin : à 88,5 %% le résumé sous primaire est possible")

        choix = self._choose(critical=True, session_account="primaire")
        self.assertEqual(getattr(choix.profile, "name", None), "secondaire")
        self.assertFalse(choix.kept)
        self.assertEqual((choix.switched["from"], choix.switched["to"]),
                         ("primaire", "secondaire"))
        self.assertIn("summary margin", choix.why)

        # La séquence d'avant : bascule au plafond, résumé refusé — ce que la
        # marge évite ; le plafond n'est pas relevé.
        self.gauges["primaire"] = self._reading(0.90)
        possible, raison = self._summary_possible_on("primaire")
        self.assertFalse(possible)
        self.assertIn("account cap", raison)

    def test_sous_la_marge_du_plafond_la_continuite_tient(self):
        self.gauges = {"primaire": self._reading(0.85),
                       "secondaire": self._reading(0.30)}
        choix = self._choose(critical=True, session_account="primaire")
        self.assertEqual(getattr(choix.profile, "name", None), "primaire")
        self.assertTrue(choix.kept)

    def test_sans_autre_compte_arret_dans_la_marge_du_plafond(self):
        self.items = [accounts.by_name(self.items, "primaire")]
        self.gauges = {"primaire": self._reading(0.885)}
        choix = self._choose(critical=True, session_account="primaire")
        self.assertIsNone(choix.profile)
        self.assertIn("summary margin", choix.reason)
        self.assertTrue(self._summary_possible_on("primaire")[0])

    def test_la_marge_prime_le_maintien_apres_une_bascule_recente(self):
        # revue #52424 : le runner passe `agent` ; une bascule vers primaire il
        # y a 30 min ouvrait le maintien #7441, qui retenait primaire dans la
        # marge jusqu'à 90 %, où le résumé n'est plus possible
        self.db.execute("TRUNCATE account_switches")
        store = accounts.storage.of(self.db).accounts
        store.record_agent_switch(self.cfg.host, "claude", from_account="secondaire",
                                  to_account="primaire", reason="previous switch",
                                  agent="pilote")
        row = store.last_agent_switch("claude", "pilote")
        self.db.execute("UPDATE account_switches SET at = to_timestamp(%s) WHERE id = %s",
                        (self.now - 1800, row["id"]))
        self.gauges = {"primaire": self._reading(0.885),
                       "secondaire": self._reading(0.30)}
        choix = self._choose(critical=True, session_account="primaire", agent="pilote")
        self.assertEqual(getattr(choix.profile, "name", None), "secondaire", choix.why)
        self.assertFalse(choix.retained)
        self.assertIn("summary margin", choix.why)
        self.assertTrue(self._summary_possible_on("primaire")[0])
        # sous la marge, le maintien tient toujours (#7441 inchangé)
        self.gauges["primaire"] = self._reading(0.85)
        choix = self._choose(critical=True, session_account="primaire", agent="pilote")
        self.assertEqual(getattr(choix.profile, "name", None), "primaire")

    def test_non_critique_inchange(self):
        # la marge reste propre aux critiques (#7006) : un non-critique sous
        # son rythme n'est pas déplacé par elle
        self.gauges = {"primaire": self._reading(0.885),
                       "secondaire": self._reading(0.30)}
        choix = self._choose(critical=False, session_account="primaire")
        self.assertNotIn("summary margin", choix.why or "")

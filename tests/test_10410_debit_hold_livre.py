# SPDX-License-Identifier: AGPL-3.0-only
"""#10410 : un hold ancien sur un lot livré n'est plus une attente d'agent.

Constat de l'auditeur, 13/12 04:16Z : cinq lots Nexlink livrés (#960, #2196,
#1377, #598, #3828) sont apparus en `slow_waits` kind=hold, avec des holds de
47 à 58 jours. Le déclencheur est extérieur au débit (v2.24.0, #10382 : un
agent retiré n'est plus pilote, donc les `unhold:` de l'orchestrateur, retiré
le 12/12, ne lèvent plus ces retenues) ; la racine est dans le débit : un hold
sur un lot dont la livraison est enregistrée n'a plus d'objet et ne doit pas
compter comme attente d'agent.

Témoin : un lot `merged` (livraison enregistrée, orthographe historique de
`delivered`) avec un hold ancien ne produit pas de `slow_wait` ; le hold est
listé à part (`residual_holds`), hors `--check`. Un lot `intake` garde la
lecture ordinaire. Un hold de déploiement (`hold_undeployed`) sur un lot
`merged` garde son signal : le contenu est livré, pas encore déployé
(canon §11 bis).
"""
from __future__ import annotations

import unittest

from ameesh import debit

from .test_3437_debit_dependance import H, T
from .test_3498_hold_externe import event, item, run

LOT = 10410


def hold_report(*, state="merged", note="hold: attend le paquet suivant",
                actor="deepseek3", since=None, pilot=False, merged=True,
                milestones=None, events=None, holds=None):
    since = T - 47 * 24 * H if since is None else since
    if milestones is None:
        milestones = ([{"work_item_id": LOT, "id": 1, "kind": "merged",
                        "at_ts": since - 24 * H, "sha": "a" * 40,
                        "actor": "pilote", "verdict": None, "note": ""}]
                      if merged else [])
    if events is None:
        events = [event(LOT, 1, since - 25 * H, "merged", state="merged"),
                  event(LOT, 2, since, note, actor=actor, state=state)]
    if holds is None:
        holds = {LOT: {actor: {"what": "hold", "by": actor, "since": since,
                               "note": note, "pilot": pilot}}}
    return run(items=[item(LOT)], milestones=milestones, events=events,
               holds=holds)


class HoldLivreTest(unittest.TestCase):
    def test_lot_livre_hold_ancien_n_est_pas_une_attente(self):
        report = hold_report()
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["human_waits"], [])
        self.assertEqual(report["external_waits"], [])
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report["residual_holds"]],
                         [(LOT, "hold_residual")])
        self.assertEqual(report["totals"]["slow_waits"], 0)
        self.assertEqual(report["totals"]["residual_holds"], 1)
        self.assertIn("unhold", report["residual_holds"][0]["gesture"])

    def test_le_hold_residuel_est_liste_a_part_dans_le_texte(self):
        text = debit.format_text(hold_report())
        self.assertIn("Holds résiduels sur lots livrés", text)
        self.assertIn("#%d" % LOT, text)
        self.assertNotIn("Attentes de plus de 2 h hors humain (1)", text)

    def test_lot_intake_hold_inchange(self):
        report = hold_report(state="intake", merged=False, milestones=[])
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report["slow_waits"]],
                         [(LOT, "hold")])
        self.assertEqual(report["residual_holds"], [])
        self.assertEqual(report["totals"]["residual_holds"], 0)

    def test_hold_de_deploiement_sur_lot_livre_garde_son_signal(self):
        note = ("hold: correctif fusionné non déployé en staging : attendre "
                "le déploiement")
        report = hold_report(note=note)
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report["slow_waits"]],
                         [(LOT, "hold_undeployed")])
        self.assertEqual(report["residual_holds"], [])

    def test_attente_externe_pilote_sur_lot_livre_reste_externe(self):
        note = "hold: attente owner : signer le go de release"
        report = hold_report(note=note, actor="mesh-design", pilot=True)
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["residual_holds"], [])
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report["external_waits"]],
                         [(LOT, "hold_external")])

    def test_lot_delivered_au_journal_deja_ecarte(self):
        """`delivered`/`promoted` sont terminaux : rien à lister, rien à compter."""
        report = hold_report(state="delivered")
        self.assertEqual(report["slow_waits"], [])
        self.assertEqual(report["human_waits"], [])
        self.assertEqual(report["residual_holds"], [])


if __name__ == "__main__":
    unittest.main()

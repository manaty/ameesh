# SPDX-License-Identifier: AGPL-3.0-only
"""#10357 — un lot qa retenu par une attente owner n'est pas un avis dû.

Constat (auditeur, 12/12) : #10314 (nexlink, qa) est gelé par l'arrêt Nexlink
de l'owner ; mesh-design y a posé `hold: attente owner : reprise Nexlink …`.
`debit --json` le comptait pourtant dans `slow_waits` — `kind=qa`, `level=1`,
`human=false`, geste « relancer le relecteur … » — et `--check` sortait 2 alors
qu'aucun agent ne doit agir.

Mécanisme (lignes 2494-2495 de `src/ameesh/debit.py` avant ce lot) : quand la
provenance de la désignation est consignée et que la voie owner est déclarée,
la ligne qa n'est plus sautée sous la retenue (#7804) ; elle tombait ensuite
dans le chemin des `pending_reviewers`, qui ajoutait une attente ordinaire de
niveau 1, non humaine. Le #7804 voulait dire l'attente humaine de désignation,
pas un avis de relecteur.

Correctif : un lot retenu par une attente owner, avatar ou externe déclarée ne
produit pas d'attente de relecteur ordinaire ; sa ligne est humaine
(`qa_designation`, hors `--check`) ou externe (`hold_external`, avec sa relance
au bureau). Le négatif reste l'avis de relecteur ordinaire sans retenue.
"""
from __future__ import annotations

import json
import unittest

from tests.test_3292_debit import H, T, event, frozen, item, run
from tests.test_9888_hold_assigne import check

HEAD = "42e3a5a734a9cc4fad9782e90946c7a0a4c18994"
LOT = 7678
FREEZE = 43120
OWNER_HOLD = ("hold: attente owner : reprise Nexlink (arrêt owner du "
              "12/12 ~06:40Z, bureau #253510)")
AVATAR_HOLD = "hold: attente avatar : signer le go de reprise"
EXTERNAL_HOLD = "hold: attente externe : revue Apple"
PROVENANCE = ("author provenance unknown for 6 commit(s) of the frozen "
              "range: 92875edbb726, a81efdfbf694")


def waiting_mark(ident=LOT, freeze_id=FREEZE):
    """Le gel désigne deux relecteurs et attend encore leur provenance."""
    return "review-designation:%d:%d: %s" % (ident, freeze_id, json.dumps({
        "state": "waiting", "required": 2, "missing": 2,
        "reviewers": [{"family": "claude", "name": "mty-nxl-rel-01"},
                      {"family": "codex", "name": "codex3"}],
        "authors": [{"family": "deepseek", "name": "deepseek5"}],
        "why": PROVENANCE,
        "freeze": {"id": freeze_id, "sha": HEAD},
        "sent": [], "unknown_authors": ["92875edbb726", "a81efdfbf694"],
        "policy_ref": ""}, sort_keys=True))


def pilot_hold(note, since=T - 6 * H, by="mesh-design"):
    return {by: {"by": by, "since": since, "note": note, "pilot": True}}


def report_with(note=None):
    """Le lot qa du témoin #10314, avec ou sans la retenue déclarée."""
    return run(
        items=[item(LOT, assignee="deepseek5", app="nexlink")],
        milestones=[frozen(LOT, FREEZE, T - 8 * H, sha=HEAD)],
        events=[event(LOT, 1, T - 8 * H + 60, waiting_mark())],
        families=("claude", "codex", "deepseek"),
        holds={LOT: pilot_hold(note)} if note else None)


def lots(rows):
    return [row for row in rows if int(row.get("lot") or 0) == LOT]


class AttenteOwnerSousRetenueTest(unittest.TestCase):
    def test_temoin_10314_n_est_pas_une_attente_de_relecteur(self):
        report = report_with(OWNER_HOLD)
        row = report["qa"][0]
        # Préconditions du chemin : deux avis dus et une désignation en
        # attente de provenance (c'est ce qui faisait passer la retenue).
        self.assertTrue(row["held"])
        self.assertEqual(row["pending_reviewers"],
                         ["mty-nxl-rel-01", "codex3"])
        self.assertTrue(row["designation_wait"]["provenance"])
        # Aucun geste de relecteur n'est dû : la retenue porte l'attente.
        self.assertEqual(lots(report["slow_waits"]), [])
        self.assertEqual(report["totals"]["slow_waits"], 0)
        self.assertEqual(check(report), 0)
        # La ligne humaine dit la désignation suspendue, hors `--check`.
        human = lots(report["human_waits"])
        self.assertEqual([entry["kind"] for entry in human], ["qa_designation"])
        self.assertTrue(human[0]["human"])
        self.assertEqual(human[0]["who"], "owner")
        self.assertIn("reprise Nexlink", human[0]["gesture"])
        # La retenue reste rangée en attente externe, avec sa relance due.
        external = lots(report["external_waits"])
        self.assertEqual([entry["kind"] for entry in external],
                         ["hold_external"])
        self.assertEqual(external[0]["who"], "owner")
        self.assertTrue(external[0]["reminder_due"])

    def test_sans_retenue_le_meme_lot_garde_l_avis_ordinaire(self):
        """Le négatif : sans hold, l'avis de relecteur redevient dû."""
        report = report_with()
        row = report["qa"][0]
        self.assertFalse(row["held"])
        self.assertEqual(row["pending_reviewers"],
                         ["mty-nxl-rel-01", "codex3"])
        slow = lots(report["slow_waits"])
        self.assertEqual([entry["kind"] for entry in slow], ["qa"])
        self.assertEqual(slow[0]["level"], 1)
        self.assertFalse(slow[0]["human"])
        self.assertEqual(lots(report["human_waits"]), [])
        self.assertEqual(check(report), 2)

    def test_attente_avatar_suit_la_meme_regle(self):
        report = report_with(AVATAR_HOLD)
        self.assertEqual(lots(report["slow_waits"]), [])
        self.assertEqual(check(report), 0)
        human = lots(report["human_waits"])
        self.assertEqual([entry["kind"] for entry in human], ["qa_designation"])
        external = lots(report["external_waits"])
        self.assertEqual([entry["who"] for entry in external], ["avatar"])

    def test_attente_externe_reste_hors_check(self):
        report = report_with(EXTERNAL_HOLD)
        self.assertEqual(lots(report["slow_waits"]), [])
        self.assertEqual(check(report), 0)
        self.assertEqual(lots(report["human_waits"]), [])
        external = lots(report["external_waits"])
        self.assertEqual([entry["kind"] for entry in external],
                         ["hold_external"])
        self.assertEqual([entry["who"] for entry in external], ["externe"])

    def test_une_retenue_ordinaire_ne_produit_pas_non_plus_d_avis_ordinaire(self):
        """Une retenue qui ne déclare ni owner, ni avatar, ni externe : l'avis
        de relecteur n'est pas dû tant que le hold tient (comportement #3498
        inchangé) ; son geste reste celui du hold."""
        report = report_with("hold: migration à rejouer")
        self.assertEqual([entry["kind"] for entry in lots(report["slow_waits"])],
                         ["hold"])
        self.assertEqual(lots(report["human_waits"]), [])
        self.assertEqual(lots(report["external_waits"]), [])
        self.assertEqual(len(lots(report["holds"])), 1)


if __name__ == "__main__":
    unittest.main()

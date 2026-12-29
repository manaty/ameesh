# SPDX-License-Identifier: AGPL-3.0-only
"""#11462 — le journal local d'une série dit pourquoi un test du flux est rouge.

Constat (29/12, paquets #11447 et #11459) : `tests.test_events_attach` sortait
rouge dans la passe contrats déportée, mais le journal local de la série ne
gardait que les 40 dernières lignes de la sortie (`_tail`) : le nom du test
rouge, sans son extrait, resté sur l'hôte du déport. Les extraits du flux vont
désormais au journal (`log_detail`), jamais dans `output`, que les classements
relisent.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto


def event(**fields):
    return json.dumps(dict(schema="ameesh-test-event/1", **fields))


ROUGE = "tests.test_x.T.test_rouge"
FLUX = "\n".join([
    event(type="debut"),
    event(type="test", module="test_x", test="tests.test_x.T.test_vert", statut="succes"),
    event(type="test", module="test_x", test=ROUGE, statut="echec", duree_s=2.1,
          ts="2026-12-29T19:41:00Z", extrait="AssertionError: 3 != 0"),
    event(type="test", module="test_y", test="tests.test_y.T.test_casse", statut="erreur"),
    event(type="fin", statut="interrompu", raison="echeance", restants=["test_x"]),
]) + "\n"


class JournalExtraitsTest(unittest.TestCase):
    def test_extraits_des_seuls_tests_rouges(self):
        detail = auto.flow_failure_detail(FLUX)
        self.assertIn("--- %s (echec, 2.1 s, 2026-12-29T19:41:00Z)" % ROUGE, detail)
        self.assertIn("AssertionError: 3 != 0", detail)
        self.assertIn("tests.test_y.T.test_casse (erreur", detail)
        self.assertIn("(sans extrait)", detail)
        self.assertNotIn("test_vert", detail)
        self.assertEqual(auto.flow_failure_detail(FLUX, limit=1).count("--- "), 1)
        self.assertEqual(auto.flow_failure_detail("pas de flux\n"), "")

    def test_split_flow_ecrit_l_extrait_au_journal_pas_dans_output(self):
        with tempfile.TemporaryDirectory() as etat, \
                mock.patch.object(auto, "_state_dir", return_value=etat):
            runs = auto.split_flow(FLUX, {"test_x": "tests.test_x"}, host="guest",
                                   seconds=1.0, returncode=1, timed_out=False,
                                   output="sortie tronquée")
            self.assertEqual(len(runs), 1)
            run = runs[0]
            self.assertNotIn("AssertionError", run.output)
            journal = Path(run.log_path).read_text(encoding="utf-8")
        self.assertIn("échecs (flux) : %s" % ROUGE, journal)
        self.assertIn("AssertionError: 3 != 0", journal)
        # les événements d'un autre module ne vont pas à ce journal
        self.assertNotIn("test_casse", journal)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11541 : note train-faults lots=[] et alerte de pause au seuil déclaré.

Constat du 30/12 : le train Nexlink est resté en pause de 10:27Z à 12:54Z.
La note `train-faults: <plan> lots=[]; <motif>` (aucun lot fautif, test
instable) ne levait pas la pause — le format n'admettait pas la liste vide et
le moteur n'invalidait que sur le départ d'un fautif nommé. Aucune alerte ne
l'a signalé : `_train_paused` attendait 24 h au lieu de la cadence déclarée
du projet.
"""
from __future__ import annotations

import math
import unittest
from unittest import mock

from ameesh import alert_briefs, exploitation, train, train_admissions
from .test_1467_train import MemoryPorts, row
from .test_1467_train_cutoffs import admitted, stamp


class FakeOps:
    def __init__(self, events):
        self.by_lot = {int(lot): list(items) for lot, items in events.items()}

    def events(self, lot, limit=200):
        return list(self.by_lot.get(int(lot), ()))[-limit:]


def admissions(events):
    reader = object.__new__(train_admissions.Admissions)
    reader.ops = FakeOps(events)
    return reader


class EmptyFaultNoteTest(unittest.TestCase):
    """Witness (1) : une note à liste vide lève la pause, motif journalisé."""

    def test_note_lots_vide_leve_la_pause_et_journalise_le_motif(self):
        ports = MemoryPorts([admitted(1), admitted(2)])
        engine = train.Engine(ports, source="github.com/o/r", target="main",
                              policy=train.Policy(enabled=True))
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        # Lecture illisible du journal : la pause tient (fail-closed).
        original = ports.plan_fault_declaration
        ports.plan_fault_declaration = mock.Mock(
            side_effect=train.TrainError("journal illisible"))
        self.assertEqual(engine.step(stamp("2026-10-15T11:06:00"))["result"], "paused")
        self.assertEqual(ports.document["phase"], "paused")
        ports.plan_fault_declaration = original
        ports.fault_declaration = {
            "lots": set(), "reason": "instable : test de course sans lien",
            "event": 42, "lot": 1}
        # Aucun membre ne quitte la file : la liste vide déclare zéro fautif.
        result = engine.step(stamp("2026-10-15T11:15:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(result["invalidated"]["previous_phase"], "paused")
        self.assertIn("instable : test de course sans lien", result["error"])
        self.assertIn("lots=[]", result["error"])
        self.assertEqual(ports.document["phase"], "invalidated")
        self.assertIsInstance(ports.document.get("recompose"), dict)
        self.assertIn("instable : test de course sans lien", ports.notices[-1])
        self.assertNotIn("promote", [effect[0] for effect in ports.effects])
        # La passe suivante recompose aussitôt la même file.
        again = engine.step(stamp("2026-10-15T11:15:01"))
        self.assertEqual(again["result"], "ci", again)
        self.assertEqual([r["work_item_id"] for r in again["plan"]["members"]], [1, 2])
        self.assertNotEqual(again["plan"]["id"], first["id"])
        self.assertEqual([effect[0] for effect in ports.effects].count("ci"), 2)

    def test_le_journal_lit_la_liste_vide_le_motif_et_la_declaration_la_plus_recente(self):
        plan_id = "0e1083e0" + "b" * 56
        plan = {"id": plan_id, "members": [{"work_item_id": 1}, {"work_item_id": 2}]}
        reader = admissions({1: [dict(id=10, note="train-faults: %s lots=[1]; ancien"
                                               % plan_id[:8])],
                             2: [dict(id=20, note="train-faults: %s lots=[]; instable : "
                                                   "seul rouge sans lien" % plan_id[:8])]})
        declaration = reader.plan_fault_declaration(plan)
        self.assertEqual(declaration["lots"], set())
        self.assertEqual(declaration["reason"], "instable : seul rouge sans lien")
        self.assertEqual(declaration["event"], 20)
        self.assertEqual(reader.plan_faults(plan), set())
        # Une déclaration plus récente mal formée ne retombe pas sur l'ancienne.
        reader.ops.by_lot[1].append(dict(id=30, note="train-faults: %s lots=[] sans clôture"
                                                 % plan_id[:8]))
        self.assertIsNone(reader.plan_fault_declaration(plan))
        self.assertEqual(reader.plan_faults(plan), set())
        # Une déclaration non vide reste lue comme avant.
        reader.ops.by_lot[2].append(dict(id=40, note="train-faults: %s lots=[2]; fautif"
                                                 % plan_id[:8]))
        declaration = reader.plan_fault_declaration(plan)
        self.assertEqual(declaration["lots"], {2})
        self.assertEqual(declaration["reason"], "fautif")


class DeclaredPauseThresholdTest(unittest.TestCase):
    """Witness (2) : la pause prolongée alerte le pilote au seuil déclaré."""

    class Db:
        def __init__(self, document):
            self.rows = [{"target_key": "nexlink:develop", "revision": 140,
                          "document": document}]

        def query(self, *args, **kwargs):
            return self.rows

    class Rules:
        def next_packet(self, at):
            return (math.floor(float(at) / 7200.0) + 1) * 7200.0

    def document(self, **kw):
        return dict({"phase": "paused", "started_ts": 1000.0,
                     "phase_started_ts": 1000.0, "failures": 1,
                     "plan": {"id": "plan-1"}}, **kw)

    def test_au_dela_de_la_cadence_declaree_alerte_le_pilote(self):
        db = self.Db(self.document())
        with mock.patch.object(exploitation, "_packet_calendar",
                               return_value=self.Rules()):
            self.assertEqual(exploitation._train_paused(
                db, 1000.0 + 3600.0, cfg=object()), [])
            alerts = exploitation._train_paused(db, 1000.0 + 7200.0 + 1,
                                                cfg=object())
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["type"], "train_paused")
        self.assertEqual(alert["project"], "nexlink")
        self.assertEqual(alert["threshold"], 2)
        self.assertEqual(alert["value"], 2)
        self.assertIn("still paused", alert["detail"])
        # Le pilote du projet est briefé, pas un autre projet.
        alert["orchestrators"] = ["nx-pilote", "amh-pilote"]
        briefs = alert_briefs.briefs(alert, [
            {"name": "nx-pilote", "team": "nexlink"},
            {"name": "amh-pilote", "team": "ameesh"}])
        self.assertIn("nx-pilote", briefs)
        self.assertNotIn("amh-pilote", briefs)
        self.assertIn("still paused", briefs["nx-pilote"])

    def test_sans_cadence_lisible_repli_horaire(self):
        db = self.Db(self.document())
        self.assertEqual(exploitation._train_paused(db, 1000.0 + 59 * 60), [])
        alerts = exploitation._train_paused(db, 1000.0 + 61 * 60)
        self.assertEqual([a["type"] for a in alerts], ["train_paused"])
        self.assertEqual(alerts[0]["threshold"], 1)

    def test_l_age_est_compte_depuis_le_debut_de_la_pause(self):
        # Le plan a tourné avant de se mettre en pause : le seuil court depuis
        # `phase_started_ts`, pas depuis la création du plan.
        db = self.Db(self.document(started_ts=1000.0, phase_started_ts=10000.0))
        with mock.patch.object(exploitation, "_packet_calendar",
                               return_value=self.Rules()):
            self.assertEqual(exploitation._train_paused(
                db, 10000.0 + 3600.0, cfg=object()), [])
            alerts = exploitation._train_paused(db, 10000.0 + 7200.0 + 1,
                                                cfg=object())
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["since"], 10000.0)


if __name__ == "__main__":
    unittest.main()

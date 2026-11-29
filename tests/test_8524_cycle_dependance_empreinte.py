# SPDX-License-Identifier: AGPL-3.0-only
"""#8524 — un cycle dépendance–empreinte n'est ni détecté ni signalé.

Constat du 29/11 : #8507 est resté « en attente d'empreinte : #8029 » alors
que #8029 dépend de #8507. Le détenteur ne peut pas avancer avant le lot
retenu : son empreinte ne doit donc pas retenir le démarrage. Le marqueur de
départ est #8507/#8029 (A attend l'empreinte de B, B dépend de A).

Témoins : A démarre malgré l'empreinte de B quand B dépend de A, directement
ou par une chaîne ; une arête satisfaite ne transmet pas la dépendance, et un
détenteur sans dépendance retient toujours.
"""
from __future__ import annotations

import unittest

from ameesh import slo, storage, work, work_dependencies

from .test_4561_slo_empreinte import _Base


class RegleTest(unittest.TestCase):
    """Le moteur : parcours transitif borné aux arêtes encore bloquantes."""

    def test_dependance_directe_et_transitive(self):
        edges = {2: [{"blocker_id": 1, "blocking": True}],
                 3: [{"blocker_id": 2, "blocking": True}]}
        self.assertTrue(slo.depends_transitively(edges, 2, 1))
        self.assertTrue(slo.depends_transitively(edges, 3, 1))
        self.assertFalse(slo.depends_transitively(edges, 1, 3))

    def test_une_arete_satisfaite_ne_transmet_pas_la_dependance(self):
        edges = {2: [{"blocker_id": 1, "blocking": False}],
                 3: [{"blocker_id": 2, "blocking": True}]}
        self.assertFalse(slo.depends_transitively(edges, 2, 1))
        self.assertFalse(slo.depends_transitively(edges, 3, 1))

    def test_un_cycle_de_dependances_ne_boucle_pas(self):
        # L'édition refuse les cycles ; la lecture reste bornée si une base
        # ancienne en porte un.
        edges = {1: [{"blocker_id": 2, "blocking": True}],
                 2: [{"blocker_id": 1, "blocking": True}]}
        self.assertFalse(slo.depends_transitively(edges, 1, 1))
        self.assertTrue(slo.depends_transitively(edges, 1, 2))

    def test_footprint_blockers_ignore_le_detenteur_qui_depend(self):
        item = {"id": 1, "state": "intake", "assignee": None, "app": "ameesh"}
        holder = {"id": 2, "state": "intake", "assignee": "dev1", "app": "ameesh"}
        paths = {1: ["f.py"], 2: ["f.py"]}
        edges = {2: [{"blocker_id": 1, "blocking": True}]}
        self.assertEqual(
            [row["id"] for row in slo.footprint_blockers(item, [holder], paths)],
            [holder["id"]])
        self.assertEqual(
            [row["id"] for row in slo.footprint_blockers(
                item, [holder], paths, dependencies=edges)], [])

    def test_footprint_blockers_garde_un_detenteur_sans_dependance(self):
        item = {"id": 1, "state": "intake", "assignee": None, "app": "ameesh"}
        holder = {"id": 2, "state": "qa", "assignee": "dev1", "app": "ameesh"}
        paths = {1: ["f.py"], 2: ["f.py"]}
        other = {2: [{"blocker_id": 3, "blocking": True}]}
        self.assertEqual(
            [row["id"] for row in slo.footprint_blockers(
                item, [holder], paths, dependencies=other)], [holder["id"]])


class CycleEmpreinteTest(_Base):
    """La garde réelle : prise, attribution et note SLO."""

    def lot(self, title, **kw):
        kw.setdefault("app", "ameesh")
        return work.add(self.db, title=title, **kw)

    def test_le_detenteur_qui_depend_du_lot_ne_le_retient_pas(self):
        # L'ordre du constat : A libre, B libre, B est pris ; l'empreinte
        # manuelle de B devient alors occupante et A attendait.
        a = self.lot("A attend f.py")
        b = self.lot("B depend de A")
        self.footprint(a, "f.py")
        self.footprint(b, "f.py")
        work_dependencies.add(self.db, b["id"], a["id"], actor="test")
        work.assign(self.db, b["id"], "dev1", actor="test")

        # L'affichage garde le chevauchement visible.
        overlapping = storage.of(self.db).work_footprints.overlapping(a["id"])
        self.assertEqual([row["id"] for row in overlapping], [b["id"]])

        # A est démarrable, et la passe SLO ne l'inscrit pas en attente.
        self.assertIn(a["id"], [row["id"] for row in
                                storage.of(self.db).work.unassigned_lots(10)])
        self.assertEqual(self.slo(), [])
        self.assertFalse(any(note.startswith(slo.FOOTPRINT_WAIT_NOTE)
                             for note in self.journal(a)))
        self.assertIsNotNone(work.assign(self.db, a["id"], "human:autre", actor="test"))

    def test_l_episode_ouvert_se_clot_quand_le_detenteur_devient_dependant(self):
        # Le cas du constat après coup : l'attente est ouverte, puis B devient
        # dépendant de A. La passe suivante lève l'attente (note datée) et A
        # redevient démarrable.
        a = self.lot("A attend f.py")
        b = self.lot("B occupe f.py")
        self.footprint(a, "f.py")
        self.footprint(b, "f.py")
        work.assign(self.db, b["id"], "dev1", actor="test")
        self.slo()
        self.assertTrue(any(note.startswith(slo.FOOTPRINT_WAIT_NOTE)
                            for note in self.journal(a)))

        work_dependencies.add(self.db, b["id"], a["id"], actor="test")
        self.assertEqual(self.slo(), [])
        self.assertTrue(any(
            note.startswith(slo.FOOTPRINT_RELEASE_NOTE + "#%d" % b["id"])
            for note in self.journal(a)))
        self.assertIn(a["id"], [row["id"] for row in
                                storage.of(self.db).work.unassigned_lots(10)])

    def test_la_chaine_transitive_est_suivie(self):
        a = self.lot("A attend f.py")
        c = self.lot("C intermediaire")
        b = self.lot("B depend de C")
        self.footprint(a, "f.py")
        self.footprint(b, "f.py")
        work_dependencies.add(self.db, b["id"], c["id"], actor="test")
        work_dependencies.add(self.db, c["id"], a["id"], actor="test")
        work.assign(self.db, b["id"], "dev1", actor="test")

        self.assertEqual(self.slo(), [])
        self.assertFalse(any(note.startswith(slo.FOOTPRINT_WAIT_NOTE)
                             for note in self.journal(a)))
        self.assertIn(a["id"], [row["id"] for row in
                                storage.of(self.db).work.unassigned_lots(10)])

    def test_une_arete_satisfaite_ne_transmet_pas_la_dependance(self):
        # C est fusionné : la dépendance de B envers C est satisfaite, donc
        # B ne dépend plus de A par C. B retient A normalement.
        a = self.lot("A attend f.py")
        c = self.lot("C fusionne")
        b = self.lot("B depend de C")
        self.footprint(a, "f.py")
        self.footprint(b, "f.py")
        work_dependencies.add(self.db, b["id"], c["id"], actor="test")
        work_dependencies.add(self.db, c["id"], a["id"], actor="test")
        work.assign(self.db, b["id"], "dev1", actor="test")
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (c["id"],))

        self.assertNotIn(a["id"], [row["id"] for row in
                                   storage.of(self.db).work.unassigned_lots(10)])
        with self.assertRaises(work.WorkError) as ctx:
            work.assign(self.db, a["id"], "human:autre", actor="test")
        self.assertIn("#%d" % b["id"], str(ctx.exception))
        self.assertIsNone(work.get(self.db, a["id"])["assignee"])

    def test_un_detenteur_sans_dependance_retient_toujours(self):
        a = self.lot("A attend f.py")
        b = self.lot("B occupe f.py")
        self.footprint(a, "f.py")
        self.footprint(b, "f.py")
        work.assign(self.db, b["id"], "dev1", actor="test")

        self.assertNotIn(a["id"], [row["id"] for row in
                                   storage.of(self.db).work.unassigned_lots(10)])
        with self.assertRaises(work.WorkError):
            work.assign(self.db, a["id"], "human:autre", actor="test")


if __name__ == "__main__":
    unittest.main()

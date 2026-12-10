# SPDX-License-Identifier: AGPL-3.0-only
"""#10164 : le lot retiré d'un paquet repasse en build, sous `ameesh role run`.

Constat du 09/12 : #10116, retiré du paquet h-20261209-07 par la
recomposition du pilote, restait `validated`. Deux causes : la recomposition
du pilote n'appelait pas `exclude()`, et `exclude()` passait par `ameesh work
move --package-exclusion`, que `work.corrector` refuse à une session non liée
(`role run` retire AGENT_MAIL_NAME, B de mty-amh-docs-01). Témoins :

- `move_excluded` déplace le lot en processus, sans AGENT_MAIL_NAME, sous le
  rôle : `validated` → build, sans boucle d'auteur, trace et acteur gardés ;
- un état hors revue est rendu comme motif, jamais levé ; un lot déjà en build
  est un geste fait ;
- `exclude()` (tic et pilote) passe par ce geste quand il est câblé, jamais
  par la CLI ; un refus laisse la trace en note.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.support import PgTestCase
from tests.test_3845_paquet_horaire import HEAD, NOW, ph
from tests.test_4237_paquet_reprise import HoraireBase, carrier


class _KeepOpen:
    """La connexion du banc survit à la fermeture de `move_excluded`."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


class MoveExcludedTest(PgTestCase):
    def _lot(self, state: str) -> int:
        return self.db.query(
            "INSERT INTO work_items (title, state) VALUES (%s, %s) RETURNING id",
            ("retiré du paquet", state))[0]["id"]

    def _move(self, lot: int) -> str:
        env = {k: v for k, v in os.environ.items() if k != "AGENT_MAIL_NAME"}
        env["AMEESH_ROLE"] = "mesh-design"
        with mock.patch.dict(os.environ, env, clear=True):
            return ph.move_excluded(lot, ph.MARK_EXCLUDED + "h-x porteur=#4000 run=pilote",
                                    actor="mesh-design",
                                    connect=lambda: _KeepOpen(self.db))

    def test_validated_repasse_en_build_sans_session_liee(self):
        from ameesh import work
        lot = self._lot("validated")
        self.assertEqual(self._move(lot), "")
        item = work.get(self.db, lot)
        self.assertEqual((item["state"], int(item["loops"])), ("build", 0))
        event = work.events(self.db, lot)[0]
        self.assertTrue(event["note"].startswith(ph.MARK_EXCLUDED + "h-x porteur=#4000"))
        self.assertEqual(event["actor"], "mesh-design")

    def test_deja_en_build_est_un_geste_fait(self):
        lot = self._lot("build")
        self.assertEqual(self._move(lot), "")

    def test_etat_hors_revue_rendu_comme_motif(self):
        from ameesh import work
        lot = self._lot("blocked")
        self.assertIn("not in qa", self._move(lot))
        self.assertEqual(work.get(self.db, lot)["state"], "blocked")


class ExcludeWiringTest(HoraireBase):
    def setUp(self):
        super().setUp()
        self.moved: list[tuple[int, str]] = []
        self.refusal = ""

        def mover(lot, trace):
            self.moved.append((lot, trace))
            return self.refusal

        self.ctx.exclusion_move = mover
        self.ctx.epoch = 0
        item = carrier(sha=HEAD, created=NOW - 3600)
        item["events"] = [{"note": ph.MARK_CI + HEAD, "created_ts": NOW - 3000}]
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        self.shell.items[3801] = {"id": 3801, "state": "validated"}

    def test_retrait_du_pilote_par_le_geste_en_processus(self):
        ph.pilot_recompose(self.ctx, 4000, [3801], ["test_5947 rouge"])
        self.assertEqual([lot for lot, _ in self.moved], [3801])
        self.assertIn("run=pilote motif=test_5947 rouge : ", self.moved[0][1])
        self.assertEqual(self.shell.ran("work", "move"), [])

    def test_refus_laisse_la_trace_en_note(self):
        self.refusal = "lot 3801 is in blocked"
        self.assertTrue(ph.exclude(self.ctx, 3801, 4000, "h-x", "77", ["t.a"]))
        notes = ph.marks(self.shell.items[3801])
        self.assertTrue(any(n.startswith(ph.MARK_EXCLUDED + "h-x porteur=#4000 run=77 "
                                         "tests=t.a") for n in notes), notes)
        self.assertIn("#3801 non repassé en build : lot 3801 is in blocked", self.ctx.log)


if __name__ == "__main__":
    unittest.main()

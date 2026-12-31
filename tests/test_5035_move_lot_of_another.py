# SPDX-License-Identifier: AGPL-3.0-only
"""#5035 : `work move` n'avance pas le lot d'un autre.

Le 31/10, `mty-amh-impl-05` a fait passer #5029 d'intake à build juste après le
refus de sa prise : le lot était à `ameesh-dev3`, le journal a dit un démarrage
qui n'en était pas un.
"""
from __future__ import annotations

import os
import shutil
import tempfile

from ameesh import registry, work

from .support import PgTestCase


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class MoveLotOfAnotherTest(PgTestCase):
    def setUp(self):
        super().setUp()
        # #11558 : fiches posées en processus, comme `register` (support) les
        # laisse ; six sous-processus par cas coûtaient 80 % du module. Seul
        # `work move` passe par la CLI : c'est l'autorité qu'on y témoigne.
        for name in ("porteur", "tiers", "relecteur", "pilote", "auditeur", "bureau"):
            self.assertTrue(registry.upsert(self.db, name, harness="codex",
                                            host=self.cfg.host))
        self.db.execute("UPDATE agent_registry SET capabilities ="
                        " ARRAY['read','report-drift','propose'],"
                        " roles = ARRAY['implementation']")
        # #7661 : le titre `auditeur` ne suffit pas, la fiche déclare le rôle.
        self.db.execute("UPDATE agent_registry SET roles = ARRAY['auditeur']"
                        " WHERE name = 'auditeur'")
        self.lot = work.add(self.db, title="lot du porteur", assignee="porteur")["id"]
        # #7634 : « bureau » ne tire plus aucun droit de son nom. Sa fiche
        # d'avatar au canon (#7647) le fait route humaine de l'owner ; c'est
        # cette fiche que le déplacement lit désormais.
        self.canon = tempfile.mkdtemp(prefix="canon-5035-")
        self.addCleanup(shutil.rmtree, self.canon, True)
        _write(os.path.join(self.canon, "membres", "smichea.md"),
               "---\ntype: Member\ntitle: smichea\n---\n")
        _write(os.path.join(self.canon, "agents", "bureau.md"),
               "---\ntype: Agent\ntitle: bureau\n"
               "responsible: human:smichea\n"
               "avatar:\n  conversation: portable\n---\n")
        # #7661 : le canon chargé fait foi ; l'auditeur y déclare son rôle,
        # comme sur le canon réel (le titre seul ne donne plus le droit).
        _write(os.path.join(self.canon, "agents", "auditeur.md"),
               "---\ntype: Agent\ntitle: auditeur\n"
               "responsible: human:smichea\nroles: [auditeur]\n---\n")

    def _env(self, name=None, **extra):
        env = self.env(**extra)
        env.pop("AGENT_MAIL_NAME", None)
        # le canon du test tient la fiche d'avatar du bureau (#7634)
        env["AMEESH_CANON"] = self.canon
        env["AMEESH_CANON_UNTRUSTED"] = "1"
        if name:
            env["AGENT_MAIL_NAME"] = name
        return env

    def move(self, state, *args, session=None, lot=None, **extra):
        return self.mesh("work", "move", str(lot or self.lot), state, *args,
                         env=self._env(session, **extra))

    def lot_state(self, lot=None):
        return work.get(self.db, lot or self.lot)["state"]

    def _freeze(self):
        # #5993 : `work move … qa` exige un gel de la tête ; ces tests
        # vérifient l'identité du déplacement, et le gel n'est que la
        # condition d'entrée en revue. Jalon direct : aucune désignation.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor)"
            " VALUES (%s, 'frozen', %s, 'porteur')", (self.lot, "a" * 40))

    def test_un_tiers_est_refuse_et_rien_ne_change(self):
        proc = self.move("build", session="tiers")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("held by porteur", proc.stderr)
        self.assertEqual(self.lot_state(), "intake")

    def test_actor_ne_prete_pas_l_identite_du_porteur(self):
        for actor in ("porteur", "human:quelqu-un"):
            proc = self.move("build", "--actor", actor, session="tiers")
            self.assertNotEqual(proc.returncode, 0, actor)
        self.assertEqual(self.lot_state(), "intake")

    def test_le_porteur_avance_son_lot(self):
        proc = self.move("build", session="porteur")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.lot_state(), "build")

    def test_le_move_journalise_l_identite_liee_malgre_actor(self):
        for state, actor in (("build", "tiers"), ("qa", "human:owner")):
            if state == "qa":
                self._freeze()  # #5993 : le move vers qa exige un gel
            proc = self.move(state, "--actor", actor, session="porteur")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(work.events(self.db, self.lot)[0]["actor"], "porteur")

    def test_le_delegant_avec_echeance_peut_deplacer_le_lot(self):
        self.db.execute("UPDATE work_items SET delegated_by = 'tiers', "
                        "due_at = now() + interval '1 hour' WHERE id = %s",
                        (self.lot,))
        proc = self.move("build", "--actor", "porteur", session="tiers")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        item = work.get(self.db, self.lot)
        self.assertEqual(item["state"], "build")
        self.assertEqual(work.events(self.db, self.lot)[0]["actor"], "tiers")

    def test_le_delegant_sans_echeance_est_refuse(self):
        self.db.execute("UPDATE work_items SET delegated_by = 'tiers' WHERE id = %s",
                        (self.lot,))
        proc = self.move("build", session="tiers")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("held by porteur", proc.stderr)
        self.assertEqual(self.lot_state(), "intake")

    def test_humain_et_session_sans_identite_passent(self):
        proc = self.move("build", "--actor", "human:owner")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._freeze()  # #5993 : le move vers qa exige un gel
        proc = self.move("qa")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_pilote_bureau_auditeur_passent(self):
        # #7634 : le bureau passe par sa fiche d'avatar au canon, pas par son
        # nom — sans cette fiche, le nom seul ne lui donne plus le droit de
        # déplacer un lot d'autrui.
        proc = self.move("build", session="pilote",
                         AMEESH_ALERT_ORCHESTRATORS="pilote")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.move("blocked", session="bureau")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.move("build", session="auditeur")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_le_relecteur_designe_rend_un_lot_en_revue(self):
        work.move(self.db, self.lot, "build", actor="porteur")
        work.move(self.db, self.lot, "qa", actor="porteur")
        proc = self.move("build", session="relecteur")
        self.assertNotEqual(proc.returncode, 0)
        self.db.execute("UPDATE work_items SET reviewer = 'relecteur', "
                        "reviewers = ARRAY['relecteur'] WHERE id = %s", (self.lot,))
        proc = self.move("build", session="relecteur")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.lot_state(), "build")

    def test_la_porte_du_quorum_garde_son_propre_refus(self):
        work.move(self.db, self.lot, "build", actor="porteur")
        work.move(self.db, self.lot, "qa", actor="porteur")
        proc = self.move("validated", session="tiers")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("held by", proc.stderr)
        self.assertIn("review quorum", proc.stderr)

    def test_un_lot_sans_porteur_reste_deplacable(self):
        free = work.add(self.db, title="lot libre")["id"]
        proc = self.move("build", session="tiers", lot=free)
        self.assertEqual(proc.returncode, 0, proc.stderr)

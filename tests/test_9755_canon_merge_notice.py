# SPDX-License-Identifier: AGPL-3.0-only
"""#9755 — au GO d'un lot de canon, un courrier de fusion à un fusionneur joignable.

Constat (auditeur, 04/12) : #9733 est validé à 22:24Z et n'est toujours pas
fusionné à 01:10Z. L'escalade SLO `verdict_merge` désignait le bureau, une
session `externe` que l'exécuteur ne peut pas réveiller ; aucun courrier
« fusionner » n'était parti au GO. Attendu : le courrier part au fusionneur
déclaré au canon (pilote, ou avatar seulement s'il est joignable), avec la
commande `gh pr merge --match-head-commit`, et l'escalade saute la session
externe.

Témoins : le courrier au GO porte la commande et la tête gelée, idempotent par
tête ; le bureau `externe` ne le reçoit pas, et un avatar `execute` prend le
relais quand le pilote n'est pas réveillable ; sans aucun réveillable, une note
le dit et le SLO relaie.
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
import unittest
from unittest import mock

from ameesh import canon_merge_notice, mail, registry, storage, work

from .support import PgTestCase

SHA = "a" * 40
BRANCH = "canon/9755-fusionneur"
REPO = "manaty/home"


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _canon(root: str) -> None:
    """Un canon minimal : l'humain, le pilote (rôle) et l'avatar (bureau)."""
    _write(os.path.join(root, "membres", "smichea.md"),
           "---\ntype: Member\ntitle: smichea\n---\n")
    _write(os.path.join(root, "agents", "mesh-design.md"),
           "---\ntype: Agent\ntitle: mesh-design\n"
           "responsible: human:smichea\nroles: [orchestrateur]\n---\n")
    _write(os.path.join(root, "agents", "bureau.md"),
           "---\ntype: Agent\ntitle: bureau\n"
           "responsible: human:smichea\navatar:\n  conversation: portable\n---\n")


class CanonMergeCommandTest(unittest.TestCase):
    """La commande du canon est liée à la tête, sans `--admin` ni `--force`."""

    def test_commande_liee_a_la_tete_gelee(self):
        command = canon_merge_notice.merge_command(
            {"branch": BRANCH}, SHA, REPO)
        self.assertEqual(
            command,
            "gh pr merge %s --repo %s --merge --match-head-commit %s"
            % (BRANCH, REPO, SHA))
        self.assertNotIn("--admin", command)
        self.assertNotIn("--force", command)

    def test_sans_depot_connu_la_commande_ne_devine_rien(self):
        self.assertEqual(
            canon_merge_notice.merge_command({"branch": BRANCH}, SHA),
            "gh pr merge %s --merge --match-head-commit %s" % (BRANCH, SHA))


class CanonRepoFallbackTest(unittest.TestCase):
    """Sans marque de dépôt au gel, le repli lit les clones par le registre (L97).

    Le noyau ne doit jamais importer `modules.dev` : le parcours passe par
    ``registry.get("dev").canon_clones(cfg)``. Plusieurs canons lisibles sans
    marque de gel ne se devinent pas ; un profil nu ou une lecture ratée non
    plus.
    """

    @staticmethod
    def _dev(clones):
        dev = mock.Mock()
        dev.canon_clones.return_value = clones
        return dev

    def test_un_seul_canon_lisible_nomme_le_depot(self):
        cfg = object()
        dev = self._dev([("/home/ameesh/canon", "manaty/home")])
        with mock.patch("ameesh.modules.registry.get", return_value=dev):
            self.assertEqual(canon_merge_notice._repo(cfg, None), "manaty/home")
        dev.canon_clones.assert_called_once_with(cfg)

    def test_plusieurs_canons_sans_marque_ne_devinent_aucun_depot(self):
        dev = self._dev([("/a", "manaty/home"), ("/b", "manaty/other")])
        with mock.patch("ameesh.modules.registry.get", return_value=dev):
            self.assertEqual(canon_merge_notice._repo(object(), None), "")

    def test_profil_nu_ou_lecture_ratee_ne_devine_aucun_depot(self):
        with mock.patch("ameesh.modules.registry.get", return_value=None):
            self.assertEqual(canon_merge_notice._repo(object(), None), "")
        dev = mock.Mock()
        dev.canon_clones.side_effect = OSError("clones illisibles")
        with mock.patch("ameesh.modules.registry.get", return_value=dev):
            self.assertEqual(canon_merge_notice._repo(object(), None), "")


class CanonMergeGoTest(PgTestCase):
    """Le courrier au GO et le choix du fusionneur réveillable."""

    def setUp(self) -> None:
        super().setUp()
        self.root = tempfile.mkdtemp(prefix="canon-9755-")
        self.addCleanup(shutil.rmtree, self.root, True)
        _canon(self.root)
        self.cfg = dataclasses.replace(
            self.cfg, canon=self.root, canon_untrusted=True, canon_ref="",
            project="ameesh", notify={"default_human": "human:smichea"})
        self.db.cfg = self.cfg
        for name in ("author", "mesh-design", "bureau", "auditeur"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET lease_owner = 'runner-' || name,"
            " lease_expires_at = now() + interval '1 hour',"
            " responsible = 'human:smichea'")
        # le bureau est la session humaine externe du poste : non réveillable
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name = 'bureau'")
        self.lot = work.add(
            self.db, title="un lot de canon", app="ameesh", assignee="author",
            branch=BRANCH, branch_target="main",
            issue_ref="manaty/ameesh#7050")["id"]
        work.move(self.db, self.lot, "build")
        work.move(self.db, self.lot, "qa")
        self.ops = storage.of(self.db).work
        self.ops.add_milestone(
            self.lot, "frozen", sha=SHA, actor="author", verdict=None,
            note="ameesh-freeze-repo: %s" % REPO)
        patcher = mock.patch("ameesh.merge_queue.review_gate_for_item",
                            return_value={"ok": True})
        patcher.start()
        self.addCleanup(patcher.stop)

    def go(self) -> None:
        self.ops.add_milestone(self.lot, "verdict", sha=SHA, actor="reader",
                               verdict="ok", note="relu")

    def notices(self, who: str) -> list:
        return [row for row in mail.unread(self.db, who)
                if (row.get("payload") or {}).get(canon_merge_notice.PAYLOAD_KEY)]

    def test_go_envoie_la_commande_au_pilote_et_saute_le_bureau_externe(self):
        self.go()
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        [notice] = self.notices("mesh-design")
        payload = notice["payload"][canon_merge_notice.PAYLOAD_KEY]
        self.assertEqual((payload["lot"], payload["sha"], payload["role"]),
                         (self.lot, SHA, "pilot"))
        self.assertIn("gh pr merge %s --repo %s --merge --match-head-commit %s"
                      % (BRANCH, REPO, SHA), notice["body"])
        self.assertIn("review GO", notice["body"])
        # une demande de geste, pas une information passive (L125)
        self.assertEqual(mail.passive_reason(notice), "")
        # le bureau `externe` ne reçoit aucun courrier de ce geste
        self.assertEqual(self.notices("bureau"), [])
        # idempotent par (lot, tête, destinataire)
        self.assertEqual(canon_merge_notice.notify(self.db, self.lot),
                         ["mesh-design"])
        self.assertEqual(len(self.notices("mesh-design")), 1)

    def test_le_bureau_execute_prend_le_relais_si_le_pilote_est_externe(self):
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name = 'mesh-design'")
        self.db.execute("UPDATE agent_registry SET mode = 'execute',"
                        " lease_owner = 'runner-bureau',"
                        " lease_expires_at = now() + interval '1 hour'"
                        " WHERE name = 'bureau'")
        self.go()
        [notice] = self.notices("bureau")
        payload = notice["payload"][canon_merge_notice.PAYLOAD_KEY]
        self.assertEqual(payload["role"], "avatar")
        self.assertEqual(self.notices("mesh-design"), [])

    def test_sans_fusionneur_reveillable_une_note_et_rien_d_autre(self):
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name IN ('mesh-design', 'bureau')")
        self.go()
        self.assertEqual(self.notices("mesh-design"), [])
        self.assertEqual(self.notices("bureau"), [])
        notes = [row["note"] for row in work.events(self.db, self.lot)
                 if "no wakeable canon merger" in str(row.get("note") or "")]
        self.assertEqual(len(notes), 1)

    def test_avatar_reachable_suit_le_mode_et_la_pause(self):
        self.assertFalse(canon_merge_notice.avatar_reachable(self.cfg, self.db))
        self.db.execute("UPDATE agent_registry SET mode = 'execute',"
                        " lease_owner = 'runner-bureau',"
                        " lease_expires_at = now() + interval '1 hour'"
                        " WHERE name = 'bureau'")
        self.assertTrue(canon_merge_notice.avatar_reachable(self.cfg, self.db))
        self.db.execute(
            "UPDATE agent_registry SET status = 'blocked',"
            " status_text = 'budget : pause (account secondaire, five_hour 77 %)"
            " until 05/12 06:00' WHERE name = 'bureau'")
        self.assertFalse(canon_merge_notice.avatar_reachable(self.cfg, self.db))


if __name__ == "__main__":
    unittest.main()

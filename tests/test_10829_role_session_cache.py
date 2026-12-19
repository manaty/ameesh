# SPDX-License-Identifier: AGPL-3.0-only
"""#10829 : une session de rôle Claude n'est plus reprise après plus de 55 min
de silence pour du courrier non urgent : son cache de prompt (TTL d'une heure)
a expiré, la reprendre le réécrirait en entier. Le tour ouvre une session
neuve sur le brief déterministe ; le seuil est `session.role_resume_idle_seconds`
du canon. Une session de lot n'est pas concernée."""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import mechanics, registry, work

from .test_4448_rotation_par_harnais import document
from . import test_l165c_sessions_par_lot as l165c

SESSION = "session:\n  max_tokens: 150000\n"


class LecteurTest(unittest.TestCase):
    def test_cle_absente_defaut_55_min(self):
        bloc = document(SESSION).session
        self.assertIsNone(bloc.role_resume_idle_seconds)
        self.assertNotIn("role_resume_idle_seconds", bloc.to_dict())
        self.assertEqual(mechanics.ROLE_RESUME_IDLE_SECONDS, 3300)
        with mock.patch.object(mechanics, "session_block", return_value=bloc):
            self.assertEqual(mechanics.role_resume_idle_seconds(None), 3300)
        with mock.patch.object(mechanics, "session_block", return_value=None):
            self.assertEqual(mechanics.role_resume_idle_seconds(None), 3300)

    def test_cle_lue(self):
        for valeur in (0, 1800):
            with self.subTest(valeur=valeur):
                bloc = document(SESSION + "  role_resume_idle_seconds: %d\n"
                                % valeur).session
                self.assertEqual(bloc.to_dict()["role_resume_idle_seconds"], valeur)
                with mock.patch.object(mechanics, "session_block", return_value=bloc):
                    self.assertEqual(mechanics.role_resume_idle_seconds(None), valeur)

    def test_refus(self):
        for fautif in ("-1", "1.5", "true", "'3300'"):
            with self.subTest(fautif=fautif):
                with self.assertRaises(mechanics.MechanicsError):
                    document(SESSION + "  role_resume_idle_seconds: %s\n" % fautif)


class RepriseOuBriefTest(l165c._Base):
    # le banc de routage, sans rejouer ses tests
    _worker = l165c.RoutageTest._worker
    _env = l165c.RoutageTest._env
    tour = l165c.RoutageTest.tour
    _tour_sans_lot = l165c.RoutageTest._tour_sans_lot

    def _silence(self, name: str, session: str, minutes: int) -> None:
        """Le dernier tour de `session` au grand livre date de `minutes`."""
        self.db.execute("DELETE FROM turn_costs WHERE agent = %s AND session = %s",
                        (name, session))
        self.db.execute(
            "INSERT INTO turn_costs(agent,harness,session,input_tokens,output_tokens,"
            "cached_input_tokens,recorded_at) VALUES (%s,'claude',%s,10,1,0,"
            " now() - make_interval(mins => %s))", (name, session, minutes))

    def test_session_de_role_mise_de_cote_froide_brief_neuf(self):
        worker = self._worker("w10829a")
        try:
            a = work.add(self.db, title="A", assignee="w10829a", force=l165c._FORCE)["id"]
            work.move(self.db, a, "build")
            self._tour_sans_lot(worker, "sess-role")
            self.tour(worker, a, "commence A", session="sess-A")
            self.assertEqual(self.role("w10829a"), "sess-role")
            self._silence("w10829a", "sess-role", 120)
            argv = self._tour_sans_lot(worker, "sess-role-neuve")
            self.assertNotIn("--resume", argv)
            # le brief posé par la mise de côté de la session du lot est gardé
            self.assertIn("deterministic brief", " ".join(argv))
            agent = registry.get(self.db, "w10829a")
            self.assertEqual((agent["session_id"], self.role("w10829a")),
                             ("sess-role-neuve", None))
        finally:
            worker.watchdog_stop.set()

    def test_session_de_role_active_selon_le_silence(self):
        for minutes, reprise in ((50, True), (56, False)):
            with self.subTest(minutes=minutes):
                name = "w10829b%d" % minutes
                worker = self._worker(name)
                try:
                    self._tour_sans_lot(worker, "sess-1")
                    self._silence(name, "sess-1", minutes)
                    argv = self._tour_sans_lot(worker, "sess-2")
                    if reprise:
                        self.assertEqual(argv[argv.index("--resume") + 1], "sess-1")
                    else:
                        self.assertNotIn("--resume", argv)
                        self.assertIn("role session was not resumed", " ".join(argv))
                        self.assertEqual(registry.get(self.db, name)["session_id"],
                                         "sess-2")
                finally:
                    worker.watchdog_stop.set()

    def test_politique_taille_session_de_role_froide_brief_neuf(self):
        """Hors `par-lot` (`taille`), le tour sans lot ne passe pas par la
        bascule : sa session de rôle froide ouvre aussi un brief neuf ; une
        session notée pour un lot reste reprise."""
        from ameesh import storage
        for minutes, reprise in ((50, True), (120, False)):
            with self.subTest(minutes=minutes):
                name = "w10829t%d" % minutes
                worker = self._worker(name)
                try:
                    storage.of(self.db).operations.set_settings(
                        name, {"session_policy": "taille"})
                    worker.agent = registry.get(self.db, name)
                    self._tour_sans_lot(worker, "sess-1")
                    self._silence(name, "sess-1", minutes)
                    argv = self._tour_sans_lot(worker, "sess-2")
                    if reprise:
                        self.assertEqual(argv[argv.index("--resume") + 1], "sess-1")
                    else:
                        self.assertNotIn("--resume", argv)
                        self.assertIn("role session was not resumed", " ".join(argv))
                        self.assertEqual(registry.get(self.db, name)["session_id"],
                                         "sess-2")
                finally:
                    worker.watchdog_stop.set()
        name = "w10829tlot"
        worker = self._worker(name)
        try:
            storage.of(self.db).operations.set_settings(
                name, {"session_policy": "taille"})
            worker.agent = dict(registry.get(self.db, name),
                                session_work_item="42")
            with mock.patch.object(worker, "current_session", return_value="s"), \
                    mock.patch.object(worker, "_role_session_idle") as idle:
                spec = {"kind": "mail", "lotless": True}
                self.assertIs(worker.rotate_for_lot(spec), spec)
                idle.assert_not_called()
        finally:
            worker.watchdog_stop.set()

    def test_courrier_urgent_harnais_et_seuil_reprennent(self):
        worker = self._worker("w10829c")
        try:
            self._silence("w10829c", "s", 120)
            self.assertTrue(worker._role_session_idle({"kind": "mail"}, "s"))
            self.assertEqual(worker._role_session_idle({"kind": "urgent"}, "s"), "")
            self.assertEqual(worker._role_session_idle(
                {"kind": "urgent", "human": True}, "s"), "")
            # le courrier humain ordinaire n'est pas exempté
            self.assertTrue(worker._role_session_idle(
                {"kind": "mail", "human": True}, "s"))
            self.assertEqual(worker._role_session_idle({"kind": "mail"}, "inconnue"), "")
            with mock.patch.object(worker, "turn_harness", return_value="codex"):
                self.assertEqual(worker._role_session_idle({"kind": "mail"}, "s"), "")
            with mock.patch.object(worker, "_attached_human", return_value="human:x"):
                self.assertEqual(worker._role_session_idle({"kind": "mail"}, "s"), "")
            with mock.patch.object(mechanics, "role_resume_idle_seconds", return_value=0):
                self.assertEqual(worker._role_session_idle({"kind": "mail"}, "s"), "")
            with mock.patch.object(mechanics, "role_resume_idle_seconds",
                                   return_value=3 * 3600):
                self.assertEqual(worker._role_session_idle({"kind": "mail"}, "s"), "")
        finally:
            worker.watchdog_stop.set()

if __name__ == "__main__":
    unittest.main()

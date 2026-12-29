# SPDX-License-Identifier: AGPL-3.0-only
"""#10829 : une session de rôle Claude n'est plus reprise après plus de 55 min
de silence pour du courrier non urgent : son cache de prompt (TTL d'une heure)
a expiré, la reprendre le réécrirait en entier. Le tour ouvre une session
neuve sur le brief déterministe ; le seuil est `session.role_resume_idle_seconds`
du canon (#11073 : 59 min). Une session de lot suit la même règle sur le
brief du lot : le lot de découpage permanent (#11073), puis tout lot (#11388)."""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import mechanics, registry, work

from .test_4448_rotation_par_harnais import document
from . import test_l165c_sessions_par_lot as l165c

SESSION = "session:\n  max_tokens: 150000\n"


class LecteurTest(unittest.TestCase):
    def test_cle_absente_defaut_59_min(self):
        """#11073 : 59 min, la passe horaire arrivant après 56 à 58 min."""
        bloc = document(SESSION).session
        self.assertIsNone(bloc.role_resume_idle_seconds)
        self.assertNotIn("role_resume_idle_seconds", bloc.to_dict())
        self.assertEqual(mechanics.ROLE_RESUME_IDLE_SECONDS, 3540)
        with mock.patch.object(mechanics, "session_block", return_value=bloc):
            self.assertEqual(mechanics.role_resume_idle_seconds(None), 3540)
        with mock.patch.object(mechanics, "session_block", return_value=None):
            self.assertEqual(mechanics.role_resume_idle_seconds(None), 3540)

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
        for minutes, reprise in ((50, True), (57, True), (61, False)):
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


class SessionDeDecoupageTest(RepriseOuBriefTest):
    """#11073 : la session d'un lot de découpage permanent suit le même seuil :
    froide, elle n'est pas reprise pour un courrier non urgent (une alerte
    « note périmée ») et le tour ouvre une session neuve sur le brief du lot.
    #11388 : un lot ordinaire suit la même règle (sessions de lot Opus
    reprises après plus de 59 min, 116 à 128 k jetons réécrits)."""

    def _lot(self, name: str, *, decoupage: bool) -> int:
        from ameesh import file_decoupage
        if decoupage:
            ident = work.add(self.db, title=file_decoupage.title_of("ameesh", 3),
                             assignee=name, source=file_decoupage.source_of("ameesh"),
                             force=l165c._FORCE)["id"]
        else:
            ident = work.add(self.db, title="A", assignee=name, force=l165c._FORCE)["id"]
        work.move(self.db, ident, "build")
        return ident

    def test_active_froide_brief_du_lot(self):
        for decoupage, minutes, reprise in ((True, 57, True), (True, 180, False),
                                            (False, 57, True), (False, 180, False)):
            with self.subTest(decoupage=decoupage, minutes=minutes):
                name = "w11073a%d%d" % (decoupage, minutes)
                worker = self._worker(name)
                try:
                    lot = self._lot(name, decoupage=decoupage)
                    self.tour(worker, lot, "commence", session="sess-1")
                    self._silence(name, "sess-1", minutes)
                    argv = self.tour(worker, lot, "note périmée", session="sess-2")
                    if reprise:
                        self.assertEqual(argv[argv.index("--resume") + 1], "sess-1")
                    else:
                        self.assertNotIn("--resume", argv)
                        self.assertIn("dedicated to lot #%d" % lot, " ".join(argv))
                        agent = registry.get(self.db, name)
                        self.assertEqual((agent["session_id"], agent["session_work_item"]),
                                         ("sess-2", str(lot)))
                finally:
                    worker.watchdog_stop.set()

    def test_mise_de_cote_froide_brief_du_lot(self):
        """La session du lot de découpage mise de côté par un passage horaire,
        reprise par la bascule, est oubliée si elle est froide."""
        name = "w11073b"
        worker = self._worker(name)
        try:
            lot = self._lot(name, decoupage=True)
            self.tour(worker, lot, "commence", session="sess-lot")
            self._tour_sans_lot(worker, "sess-role")
            self._silence(name, "sess-lot", 180)
            argv = self.tour(worker, lot, "note périmée", session="sess-neuve")
            self.assertNotIn("--resume", argv)
            self.assertIn("dedicated to lot #%d" % lot, " ".join(argv))
            self.assertEqual(registry.get(self.db, name)["session_id"], "sess-neuve")
        finally:
            worker.watchdog_stop.set()

    def test_lot_ordinaire_mis_de_cote_froid_brief_du_lot(self):
        """#11388 : la session d'un lot ordinaire mise de côté par un passage
        horaire, reprise par la bascule, est oubliée si elle est froide."""
        name = "w11388a"
        worker = self._worker(name)
        try:
            lot = self._lot(name, decoupage=False)
            self.tour(worker, lot, "commence", session="sess-lot")
            self._tour_sans_lot(worker, "sess-role")
            self._silence(name, "sess-lot", 82)
            argv = self.tour(worker, lot, "avis du relecteur", session="sess-neuve")
            self.assertNotIn("--resume", argv)
            self.assertIn("dedicated to lot #%d" % lot, " ".join(argv))
            agent = registry.get(self.db, name)
            self.assertEqual((agent["session_id"], agent["session_work_item"]),
                             ("sess-neuve", str(lot)))
        finally:
            worker.watchdog_stop.set()

    def test_urgent_reprend(self):
        name = "w11073c"
        worker = self._worker(name)
        try:
            lot = self._lot(name, decoupage=True)
            self.tour(worker, lot, "commence", session="sess-1")
            self._silence(name, "sess-1", 180)
            with mock.patch.object(worker, "_role_session_idle", return_value="") as idle:
                self.assertFalse(worker._expire_idle_lot_session(
                    {"kind": "urgent"}, str(lot)))
                idle.assert_called_once()
            self.assertEqual(registry.get(self.db, name)["session_id"], "sess-1")
        finally:
            worker.watchdog_stop.set()


if __name__ == "__main__":
    unittest.main()

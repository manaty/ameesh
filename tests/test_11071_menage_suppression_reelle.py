# SPDX-License-Identifier: AGPL-3.0-only
"""#11071 : le ménage ne journalise « deleted » qu'une fois le chemin absent.

Incident AG2 du 23/12 : `housekeeping_log` comptait 12 Go « supprimés » pour
40 chemins seulement, les mêmes à chaque passage (un dossier de lot avec un
venv en lecture seule restait sur disque). La suppression doit rendre nos
entrées inscriptibles (chmod u+w) avant le retrait, journaliser l'échec avec
sa cause quand le chemin reste, et ne jamais écrire deux « deleted » du même
chemin.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from ameesh import housekeeping as menage


class _Cfg:
    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        self.host = "pc"
        self.dsn = ""
        self.schema = "public"


def _force_remove(path: str) -> None:
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    try:
        names = os.listdir(path)
    except OSError:
        return
    for name in names:
        _force_remove(os.path.join(path, name))
    try:
        os.rmdir(path)
    except OSError:
        pass


class MenageSuppressionReelleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="ameesh-11071-")
        self.addCleanup(_force_remove, self.base)
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = _Cfg(os.path.join(self.base, "state"))
        self.pol = menage.Policy()
        self.troot = menage.tmp_root(self.cfg, self.pol)
        menage._ensure_root(self.troot)
        key = menage.mesh_key(self.cfg)
        self.agent = "a1"
        os.makedirs(os.path.join(self.troot, self.agent), exist_ok=True)
        menage._write_owner(self.troot, self.agent, key, menage.ORIGIN_CREATED)
        patcher = mock.patch.object(menage, "tmp_holder", lambda *a, **k: "")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lot = os.path.join(self.troot, self.agent, "ameesh-lot-11071")

    def _cleanup(self) -> dict:
        return menage.cleanup_lot_dirs(
            self.cfg, self.pol, agents=[self.agent], host="pc",
            lot_state=lambda ident: "closed")

    def test_arbre_lecture_seule_est_retire_journalise_une_seule_fois(self):
        """Fichier 0444 dans dossier 0555 : la passe retire l'arbre entier,
        journalise un seul « deleted » avec les octets réellement libérés, et
        la passe suivante n'en écrit aucun autre."""
        venv = os.path.join(self.lot, "venv", "lib", "site-packages")
        os.makedirs(venv)
        with open(os.path.join(venv, "module.py"), "w", encoding="utf-8") as fh:
            fh.write("x" * 4096)
        os.chmod(os.path.join(venv, "module.py"), 0o444)
        os.chmod(venv, 0o555)
        before = menage.size_of(self.lot)
        first = self._cleanup()
        self.assertFalse(os.path.lexists(self.lot))
        deleted = [e for e in first["entries"]
                   if e.get("path") == self.lot and e.get("action") == "deleted"]
        self.assertEqual(len(deleted), 1, first["entries"])
        self.assertEqual(deleted[0]["bytes"], before)
        self.assertEqual(first["bytes"], before)
        self.assertEqual([d["lot"] for d in first["dirs"]], ["11071"])
        second = self._cleanup()
        self.assertEqual([e for e in second["entries"]
                          if e.get("path") == self.lot], [])
        self.assertEqual([e for e in second["entries"]
                          if e.get("action") == "deleted"], [])

    def test_echec_permission_journalise_cause_sans_deleted(self):
        """Un échec de permission est journalisé comme tel avec sa cause et
        les seuls octets réellement libérés ; jamais « deleted » tant que le
        chemin est présent, même après deux passes."""
        blocked = os.path.join(self.lot, "bloque")
        os.makedirs(blocked)
        stuck = os.path.join(blocked, "garde")
        with open(stuck, "w", encoding="utf-8") as fh:
            fh.write("y" * 2048)
        free = os.path.join(self.lot, "libre")
        with open(free, "w", encoding="utf-8") as fh:
            fh.write("z" * 4096)
        before = menage.size_of(self.lot)
        real_unlink = os.unlink

        def refuse(path, *args, **kwargs):
            if os.path.basename(os.fspath(path)) == "garde":
                raise PermissionError(13, "Permission denied", path)
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(menage.os, "unlink", side_effect=refuse):
            first = self._cleanup()
            second = self._cleanup()
        self.assertTrue(os.path.lexists(stuck))
        left = menage.size_of(self.lot)
        self.assertLess(left, before)
        deleted = [e for e in first["entries"] + second["entries"]
                   if e.get("path") == self.lot and e.get("action") == "deleted"]
        self.assertEqual(deleted, [])
        failed = [e for e in first["entries"]
                  if e.get("path") == self.lot and e.get("action") == "failed"]
        self.assertEqual(len(failed), 1, first["entries"])
        self.assertIn("Permission denied", failed[0]["detail"])
        self.assertEqual(failed[0]["bytes"], before - left)
        self.assertTrue(any("Permission denied" in note
                            for note in first["skipped"]), first["skipped"])
        self.assertEqual([d for d in first["dirs"] if d["lot"] == "11071"], [])
        again = [e for e in second["entries"]
                 if e.get("path") == self.lot and e.get("action") == "failed"]
        self.assertEqual(len(again), 1, second["entries"])
        self.assertIn("Permission denied", again[0]["detail"])

    def test_remplacement_par_lien_pendant_retrait_ne_touche_pas_dehors(self):
        """Un dossier remplacé par un lien vers dehors pendant le retrait ne
        propage pas la suppression hors de l'arbre : la descente reste ancrée
        sur les descripteurs de dossier ouverts."""
        course = os.path.join(self.lot, "course")
        os.makedirs(course)
        with open(os.path.join(course, "interieur"), "w", encoding="utf-8") as fh:
            fh.write("dans le lot")
        dehors = os.path.join(self.base, "dehors")
        os.makedirs(dehors)
        with open(os.path.join(dehors, "interieur"), "w", encoding="utf-8") as fh:
            fh.write("precieux")
        vrai_listdir = os.listdir
        deplace = os.path.join(self.lot, "course.vrai")
        remplace = []

        def lister(arg):
            noms = vrai_listdir(arg)
            if not remplace and "interieur" in noms:
                remplace.append(1)
                os.rename(course, deplace)
                os.symlink(dehors, course)
            return noms

        with mock.patch.object(menage.os, "listdir", side_effect=lister):
            report = self._cleanup()
        self.assertTrue(remplace)
        self.assertTrue(os.path.isfile(os.path.join(dehors, "interieur")))
        self.assertTrue(os.path.islink(course))
        self.assertFalse(any(e.get("action") == "deleted"
                             and e.get("path") == self.lot
                             for e in report["entries"]))
        self.assertTrue(any(e.get("action") == "failed"
                            and e.get("path") == self.lot
                            for e in report["entries"]))


if __name__ == "__main__":
    unittest.main()

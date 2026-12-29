# SPDX-License-Identifier: AGPL-3.0-only
"""#11372 : purge du cache pip à racine explicite. Le passage ne purge
`<home>/.cache/pip` que si l'appelant nomme `user_home` (jamais `HOME` lu
par le passage) et que le contrat de propriété tient ; seuls les fichiers de
plus de 30 jours partent. Chaque test a son dossier personnel factice : le
cache réel de l'hôte n'est jamais lu."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from ameesh import menage, workspaces

from .support import PgTestCase

DAY = 86400.0


class _Cfg:
    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        self.host = "pc"


def _write(path: str, size: int, age_s: float = 0.0) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"p" * size)
    if age_s:
        moment = time.time() - age_s
        os.utime(path, (moment, moment))


def _home(test: unittest.TestCase) -> str:
    home = os.path.realpath(tempfile.mkdtemp(prefix="ameesh-11372-"))
    test.addCleanup(shutil.rmtree, home, True)
    os.makedirs(os.path.join(home, ".cache", "pip"), mode=0o700)
    os.chmod(os.path.join(home, ".cache"), 0o700)
    return home


class ContratTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = _home(self)
        self.pip = os.path.join(self.home, ".cache", "pip")

    def test_racine_conforme(self):
        self.assertEqual(menage.user_cache_refusal(self.pip), "")

    def test_racine_relative_ou_non_normalisee(self):
        self.assertIn("absolute", menage.user_cache_refusal(".cache/pip"))
        self.assertIn("absolute", menage.user_cache_refusal(
            os.path.join(self.home, ".cache", "x", "..", "pip")))

    def test_nom_inconnu_ou_hors_cache(self):
        autre = os.path.join(self.home, ".cache", "npm")
        os.makedirs(autre, mode=0o700)
        self.assertIn("known user cache", menage.user_cache_refusal(autre))
        ailleurs = os.path.join(self.home, "pip")
        os.makedirs(ailleurs, mode=0o700)
        self.assertIn(".cache", menage.user_cache_refusal(ailleurs))

    def test_lien_symbolique_refuse(self):
        cible = os.path.join(self.home, "vrai")
        os.makedirs(os.path.join(cible, ".cache", "pip"), mode=0o700)
        lien = os.path.join(self.home, "lien")
        os.symlink(cible, lien)
        self.assertIn("symbolic link", menage.user_cache_refusal(
            os.path.join(lien, ".cache", "pip")))

    def test_ecriture_du_groupe_refusee(self):
        os.chmod(os.path.join(self.home, ".cache"), 0o770)
        self.assertIn("writable", menage.user_cache_refusal(self.pip))

    def test_autre_proprietaire_refuse(self):
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.assertIn("owned by uid", menage.user_cache_refusal(self.pip))

    def test_evict_lru_relit_le_contrat_avant_de_supprimer(self):
        _write(os.path.join(self.pip, "http-v2", "a"), 4096, age_s=40 * DAY)
        os.chmod(os.path.join(self.home, ".cache"), 0o777)
        with self.assertRaises(menage.RefusedDeletion):
            menage.evict_lru([self.pip], self.pip, 0, min_age=30 * DAY,
                             user_cache=True)
        self.assertTrue(os.path.exists(os.path.join(self.pip, "http-v2", "a")))

    def test_sans_option_une_racine_non_marquee_reste_refusee(self):
        _write(os.path.join(self.pip, "http-v2", "a"), 4096, age_s=40 * DAY)
        with self.assertRaises(menage.RefusedDeletion):
            menage.evict_lru([self.pip], self.pip, 0, min_age=30 * DAY)


class FacadeTest(unittest.TestCase):
    def test_la_facade_ne_nomme_la_racine_que_si_on_la_lui_donne(self):
        cfg, db, pol = object(), object(), menage.Policy()
        with mock.patch.object(workspaces, "dev_module", return_value=object()), \
                mock.patch.object(workspaces.housekeeping, "run_pass",
                                  return_value={}) as run:
            workspaces.periodic_pass(cfg, db, pol, host="pc", actor="r", user_home="/h")
            workspaces.periodic_pass(cfg, db, pol, host="pc", actor="r")
        self.assertEqual(run.call_args_list[0].kwargs.get("user_home"), "/h")
        self.assertNotIn("user_home", run.call_args_list[1].kwargs)


class PassageTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM %s" % table)
        self.cfgl = _Cfg(os.path.join(self.tmp, "state-%s" % self._testMethodName))
        self.cfgl.host = self.cfg.host
        self.home = _home(self)
        self.pip = os.path.join(self.home, ".cache", "pip")
        self.ancien = os.path.join(self.pip, "http-v2", "a", "ancien")
        self.recent = os.path.join(self.pip, "wheels", "b", "recent")
        _write(self.ancien, 8192, age_s=40 * DAY)
        _write(self.recent, 4096, age_s=2 * DAY)

    def _rapport(self, **kw):
        return menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                               actor="t", now=time.time(), **kw)

    def test_sans_racine_explicite_rien_n_est_touche(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            rapport = self._rapport()
        self.assertTrue(os.path.exists(self.ancien))
        self.assertFalse(any(p.get("kind") == "user_cache" for p in rapport["plan"]))

    def test_essai_annonce_le_gain_sans_supprimer(self):
        rapport = self._rapport(dry_run=True, user_home=self.home)
        plan = [p for p in rapport["plan"] if p.get("kind") == "user_cache"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["path"], self.pip)
        self.assertEqual(plan[0]["bytes"], 8192)
        self.assertTrue(os.path.exists(self.ancien))

    def test_passage_purge_les_seuls_fichiers_de_plus_de_30_jours(self):
        rapport = self._rapport(user_home=self.home)
        self.assertFalse(os.path.exists(self.ancien))
        self.assertTrue(os.path.exists(self.recent))
        purged = [e for e in rapport["entries"]
                  if e.get("kind") == "user_cache" and e.get("action") == "purged"]
        self.assertEqual(len(purged), 1)
        self.assertEqual(purged[0]["bytes"], 8192)

    def test_contrat_manque_le_cache_est_garde_et_dit(self):
        os.chmod(os.path.join(self.home, ".cache"), 0o777)
        rapport = self._rapport(user_home=self.home)
        self.assertTrue(os.path.exists(self.ancien))
        self.assertTrue(any(s.startswith("user cache pip kept:")
                            for s in rapport["skipped"]))


if __name__ == "__main__":
    unittest.main()

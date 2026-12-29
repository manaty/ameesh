# SPDX-License-Identifier: AGPL-3.0-only
"""#11371 : purge du cache pip utilisateur à racine explicite — fichiers à
notre UID plus vieux que `pip_cache_age`, racine sous contrat de propriété
(vrai dossier, à nous, sans écriture groupe/autres), jamais déduite du HOME :
un passage sans `pip_cache_root` ne touche rien. Racines isolées sous un
dossier temporaire, jamais le cache réel de l'hôte."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from ameesh import housekeeping as hk

from .support import PgTestCase

DAY = 24 * 3600.0


def _write(path: str, size: int, age_s: float = 0.0) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"p" * size)
    if age_s:
        moment = time.time() - age_s
        os.utime(path, (moment, moment))


class PurgeUserCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="ameesh-11371-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.root = os.path.join(self.base, "pip")
        os.makedirs(self.root, mode=0o700)

    def test_seuls_les_fichiers_plus_vieux_que_l_age_partent(self):
        ancien = os.path.join(self.root, "http-v2", "a", "ancien")
        recent = os.path.join(self.root, "http-v2", "b", "recent")
        _write(ancien, 4096, age_s=31 * DAY)
        _write(recent, 4096, age_s=29 * DAY)
        result = hk.purge_user_cache(self.root, min_age=30 * DAY)
        self.assertFalse(os.path.exists(ancien))
        self.assertTrue(os.path.exists(recent))
        self.assertEqual(result["files"], 1)
        self.assertGreater(result["bytes"], 0)
        self.assertEqual(result["refused"], "")

    def test_dry_run_ne_supprime_rien_et_annonce_le_gain(self):
        ancien = os.path.join(self.root, "wheels", "ancien")
        _write(ancien, 4096, age_s=40 * DAY)
        result = hk.purge_user_cache(self.root, min_age=30 * DAY, dry_run=True)
        self.assertTrue(os.path.exists(ancien))
        self.assertEqual(result["files"], 1)
        self.assertGreater(result["bytes"], 0)

    def test_racine_lien_symbolique_refusee(self):
        _write(os.path.join(self.root, "ancien"), 4096, age_s=40 * DAY)
        lien = os.path.join(self.base, "lien")
        os.symlink(self.root, lien)
        result = hk.purge_user_cache(lien, min_age=30 * DAY)
        self.assertIn("not a directory", result["refused"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "ancien")))

    def test_racine_ecrivable_par_le_groupe_refusee(self):
        _write(os.path.join(self.root, "ancien"), 4096, age_s=40 * DAY)
        os.chmod(self.root, 0o770)
        result = hk.purge_user_cache(self.root, min_age=30 * DAY)
        self.assertIn("writable by group", result["refused"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "ancien")))

    def test_racine_d_un_autre_uid_refusee(self):
        _write(os.path.join(self.root, "ancien"), 4096, age_s=40 * DAY)
        with mock.patch.object(hk.os, "getuid", return_value=os.getuid() + 1):
            result = hk.purge_user_cache(self.root, min_age=30 * DAY)
        self.assertIn("not by this user", result["refused"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "ancien")))

    def test_racine_absente_rien(self):
        result = hk.purge_user_cache(os.path.join(self.base, "absent"), min_age=DAY)
        self.assertEqual(result["refused"], "absent")

    def test_lien_sous_la_racine_jamais_suivi(self):
        dehors = os.path.join(self.base, "dehors", "f")
        _write(dehors, 4096, age_s=40 * DAY)
        os.symlink(os.path.dirname(dehors), os.path.join(self.root, "vers-dehors"))
        hk.purge_user_cache(self.root, min_age=30 * DAY)
        self.assertTrue(os.path.exists(dehors))

    def test_listage_tronque_ne_supprime_rien(self):
        ancien = os.path.join(self.root, "ancien")
        _write(ancien, 4096, age_s=40 * DAY)
        with mock.patch.object(hk, "WALK_LIMIT", 1):
            result = hk.purge_user_cache(self.root, min_age=30 * DAY)
        self.assertTrue(result["truncated"])
        self.assertTrue(os.path.exists(ancien))


class PolicyTest(unittest.TestCase):
    def test_cles_lues_et_age_par_defaut_trente_jours(self):
        parsed, problems, unknown = hk.parse_policy(
            {"pip_cache_root": "~/.cache/pip", "pip_cache_age": "45d"})
        self.assertEqual((problems, unknown), ([], []))
        self.assertEqual(parsed["pip_cache_root"], "~/.cache/pip")
        self.assertEqual(parsed["pip_cache_age"], 45 * DAY)
        self.assertIsNone(hk.Policy().pip_cache_root)
        self.assertEqual(hk.Policy().pip_cache_age, 30 * DAY)

    def test_racine_partagee_refusee(self):
        _parsed, problems, _unknown = hk.parse_policy({"pip_cache_root": "/tmp"})
        self.assertTrue(any("pip_cache_root" in p for p in problems))


class RunPassPipCacheTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM %s" % table)
        self.base = tempfile.mkdtemp(prefix="ameesh-11371-pass-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.cfgl = type("Cfg", (), {})()
        self.cfgl.state_dir = os.path.join(self.base, "state")
        self.cfgl.host = self.cfg.host
        self.pip = os.path.join(self.base, "pip")
        os.makedirs(self.pip, mode=0o700)
        self.ancien = os.path.join(self.pip, "http-v2", "ancien")
        _write(self.ancien, 8192, age_s=31 * DAY)

    def _rapport(self, policy, **kw):
        return hk.run_pass(self.cfgl, self.db, policy, host="pc", actor="t",
                           now=time.time(), **kw)

    def test_sans_racine_declaree_rien_n_est_touche(self):
        with mock.patch.object(hk, "purge_user_cache") as purge:
            self._rapport(hk.Policy())
        purge.assert_not_called()
        self.assertTrue(os.path.exists(self.ancien))

    def test_racine_declaree_purgee_et_journalisee(self):
        rapport = self._rapport(hk.Policy(pip_cache_root=self.pip))
        self.assertFalse(os.path.exists(self.ancien))
        purged = [e for e in rapport["entries"] if e.get("kind") == "pip_cache"]
        self.assertEqual(len(purged), 1)
        self.assertEqual(purged[0]["path"], self.pip)
        self.assertGreater(purged[0]["bytes"], 0)

    def test_dry_run_annonce_le_gain_sans_supprimer(self):
        rapport = self._rapport(hk.Policy(pip_cache_root=self.pip), dry_run=True)
        self.assertTrue(os.path.exists(self.ancien))
        plan = [p for p in rapport["plan"] if p.get("kind") == "pip_cache"]
        self.assertEqual(len(plan), 1)
        self.assertGreater(plan[0]["bytes"], 0)


if __name__ == "__main__":
    unittest.main()

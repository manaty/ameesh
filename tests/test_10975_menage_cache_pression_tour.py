# SPDX-License-Identifier: AGPL-3.0-only
"""#10975 : sous pression disque, les caches partagés non-npm (store pnpm,
yarn, XDG) s'évinent aussi pendant un tour — fichiers non ouverts et vieux
de plus d'une heure seulement ; un fichier tenu par un processus reste
protégé, et hors pression rien ne part pendant un tour."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import menage, platform

from .support import PgTestCase


class _Cfg:
    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        self.host = "pc"


def _write(path: str, size: int, age_s: float = 0.0) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"z" * size)
    if age_s:
        moment = time.time() - age_s
        os.utime(path, (moment, moment))


class EvictHeldTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="ameesh-10975-")
        self.addCleanup(shutil.rmtree, self.base)
        menage._ensure_root(self.base)

    def test_un_fichier_tenu_est_saute_et_compte(self):
        tenu = os.path.join(self.base, "tenu")
        libre = os.path.join(self.base, "libre")
        _write(tenu, 8192, age_s=7200)
        _write(libre, 8192, age_s=7200)
        result = menage.evict_lru(
            [self.base], self.base, 100_000, evict_at_least=100_000,
            is_held=lambda path: "123 pnpm" if path == tenu else "")
        self.assertTrue(os.path.exists(tenu))
        self.assertFalse(os.path.exists(libre))
        self.assertEqual(result["files"], 1)
        self.assertEqual(result["evicted"], 8192)
        self.assertEqual(result["held"], 8192)
        self.assertEqual(result["held_files"], 1)


class CachePressionTourTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM %s" % table)
        self.cfgl = _Cfg(os.path.join(self.tmp, "state-%s" % self._testMethodName))
        self.cfgl.host = self.cfg.host
        self.free = 10 * 1024 ** 3
        patcher = mock.patch.object(
            shutil, "disk_usage",
            return_value=SimpleNamespace(total=self.free * 2, used=self.free,
                                         free=self.free))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cache(self, nom: str) -> str:
        menage.turn_env(self.cfgl, menage.Policy(), "a1", {})
        return os.path.join(menage.cache_root(self.cfgl, menage.Policy()), nom)

    def _sans_processus(self, paths=None, available=True):
        up = platform.UserPaths(available=available)
        for path, who in (paths or {}).items():
            up.paths[path] = who
        table = [{"pid": 10, "name": "node"}]
        for name, answer in (
                ("process_table", lambda *a, **k: table),
                ("user_paths", lambda *a, **k: up)):
            patcher = mock.patch.object(platform, name, answer)
            patcher.start()
            self.addCleanup(patcher.stop)
        return up

    def _pression(self) -> int:
        return self.free + 4096

    def _rapport(self, **kw):
        return menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                               actor="t", now=time.time(), **kw)

    def test_pnpm_evince_sous_pression_meme_pendant_un_tour(self):
        pnpm = self._cache("pnpm")
        fichier = os.path.join(pnpm, "v3", "f")
        _write(fichier, 8192, age_s=7200)
        self._sans_processus()
        rapport = self._rapport(busy=True, free_target=self._pression())
        self.assertFalse(os.path.exists(fichier))
        evicted = [e for e in rapport["entries"]
                   if e.get("kind") == "cache" and e.get("action") == "evicted"]
        self.assertEqual(len(evicted), 1)
        self.assertEqual(evicted[0]["bytes"], 8192)
        self.assertFalse(any("eviction postponed" in s for s in rapport["skipped"]))

    def test_sans_pression_le_store_reste_garde_pendant_un_tour(self):
        pnpm = self._cache("pnpm")
        fichier = os.path.join(pnpm, "v3", "f")
        _write(fichier, 8192, age_s=7200)
        self._sans_processus()
        rapport = self._rapport(busy=True)
        self.assertTrue(os.path.exists(fichier))
        self.assertTrue(any("turn is in progress" in s for s in rapport["skipped"]))

    def test_fichier_ouvert_reste_protege_sous_pression_pendant_un_tour(self):
        pnpm = self._cache("pnpm")
        tenu = os.path.join(pnpm, "v3", "tenu")
        libre = os.path.join(pnpm, "v3", "libre")
        _write(tenu, 8192, age_s=7200)
        _write(libre, 8192, age_s=7200)
        self._sans_processus(paths={tenu: "123 pnpm"})
        rapport = self._rapport(busy=True, free_target=self._pression())
        self.assertTrue(os.path.exists(tenu))
        self.assertFalse(os.path.exists(libre))
        self.assertTrue(any("held by a process" in s for s in rapport["skipped"]))

    def test_fichier_recent_reste_garde_sous_pression_pendant_un_tour(self):
        pnpm = self._cache("pnpm")
        ancien = os.path.join(pnpm, "v3", "ancien")
        recent = os.path.join(pnpm, "v3", "recent")
        _write(ancien, 8192, age_s=7200)
        _write(recent, 8192, age_s=1800)
        self._sans_processus()
        rapport = self._rapport(busy=True, free_target=self._pression())
        self.assertFalse(os.path.exists(ancien))
        self.assertTrue(os.path.exists(recent))

    def test_cache_tenu_comme_dossier_courant_reste_protege(self):
        pnpm = self._cache("pnpm")
        fichier = os.path.join(pnpm, "v3", "f")
        _write(fichier, 8192, age_s=7200)
        self._sans_processus(paths={pnpm: "123 shell"})
        self._rapport(busy=True, free_target=self._pression())
        self.assertTrue(os.path.exists(fichier))

    def test_releve_des_processus_illisible_garde_le_cache_non_npm(self):
        pnpm = self._cache("pnpm")
        fichier = os.path.join(pnpm, "v3", "f")
        _write(fichier, 8192, age_s=7200)
        self._sans_processus(available=False)
        rapport = self._rapport(busy=True, free_target=self._pression())
        self.assertTrue(os.path.exists(fichier))
        self.assertTrue(any("process paths unreadable" in s for s in rapport["skipped"]))

    def test_essai_sous_pression_pendant_un_tour_ne_supprime_rien(self):
        pnpm = self._cache("pnpm")
        fichier = os.path.join(pnpm, "v3", "f")
        _write(fichier, 8192, age_s=7200)
        self._sans_processus()
        rapport = self._rapport(busy=True, free_target=self._pression(), dry_run=True)
        self.assertTrue(os.path.exists(fichier))
        self.assertTrue(any(p.get("kind") == "cache" and p.get("action") == "éviction"
                            for p in rapport["plan"]))


if __name__ == "__main__":
    unittest.main()

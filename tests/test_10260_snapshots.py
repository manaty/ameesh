# SPDX-License-Identifier: AGPL-3.0-only
"""#10260 : les instantanés `snap-<sha8>` du staging ne restent pas sur l'hôte.

`deploy/mise-a-jour/staging.sh` extrait `git archive` du commit dans
`<work root>/snap-<sha8>` pour les migrations et les outils distants de la
séquence. Le dossier ne servait qu'à cette séquence et n'était jamais retiré :
161 dossiers, 5,24 Go mesurés sous /home/ameesh/work sur ameesh-agents-2 le
11/12/2026. Le correctif purge en fin de séquence les instantanés de plus de
24 h (séquence précédente ou interrompue), sans jamais toucher au dossier
récent qu'une autre séquence pourrait lire. Ce module vérifie le geste distant
lui-même, sans ssh ni VM.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "deploy/mise-a-jour/staging.sh"


def _remote_cleanup() -> str:
    """Le script distant de `nettoyer_snapshots`, tel qu'il part sur la VM."""
    text = STAGING.read_text(encoding="utf-8")
    start = text.index("nettoyer_snapshots() {")
    opening = text.index("<<'REMOTE'", start) + len("<<'REMOTE'")
    closing = text.index("\nREMOTE\n", opening)
    return text[opening:closing]


def _run_cleanup(work: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-s", "--", str(work)],
        input=_remote_cleanup(), text=True, capture_output=True, timeout=60)


class SnapshotCleanupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()

    def make(self, name: str) -> Path:
        path = self.work / name
        path.mkdir()
        return path

    def make_old(self, name: str) -> Path:
        path = self.make(name)
        old = time.time() - 2 * 86400
        os.utime(path, (old, old))
        return path

    def test_purge_les_anciens_et_garde_le_recent(self):
        """Plus de 24 h part ; le récent, un intrus et un lien restent."""
        recent = self.make("snap-aaaaaaaa")
        old = self.make_old("snap-bbbbbbbb")
        other_recent = self.make("snap-cccccccc")
        not_hex = self.make("snap-nothex")
        sentinel = self.work / "sentinel"
        sentinel.write_text("x", encoding="utf-8")
        link = self.work / "snap-dddddddd"
        link.symlink_to(other_recent)

        done = _run_cleanup(self.work)

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(recent.exists())
        self.assertFalse(old.exists())
        self.assertTrue(other_recent.exists())
        self.assertTrue(not_hex.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(sentinel.exists())

    def test_une_racine_relative_ne_supprime_rien(self):
        sentinel = self.make_old("snap-eeeeeeee")

        done = subprocess.run(
            ["bash", "-s", "--", "work"], input=_remote_cleanup(), text=True,
            capture_output=True, timeout=60, cwd=self._tmp.name)

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(sentinel.exists())


class StagingWiringTest(unittest.TestCase):
    def setUp(self):
        self.text = STAGING.read_text(encoding="utf-8")

    def test_nettoyer_appelle_le_menage_des_instantanes(self):
        start = self.text.index("nettoyer() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertIn("nettoyer_snapshots || true", body)

    def test_les_deux_instantanes_portent_leur_marque(self):
        """.ameesh-snapshot dit ce qu'est le dossier, d'où il vient et quand."""
        self.assertEqual(self.text.count(".ameesh-snapshot"), 2)
        self.assertEqual(self.text.count('printf \'sha=%s\\ncreated=%s\\n\''), 2)

    def test_le_menage_ne_tourne_pas_a_blanc(self):
        start = self.text.index("nettoyer_snapshots() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertIn('[ "$A_BLANC" != 1 ] || return 0', body)


class DeploySnapshotRecognitionTest(unittest.TestCase):
    """`ameesh menage` nomme l'instantané, au lieu d'un dossier inconnu."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.snapshot = self.root / "snap-0123abcd"
        self.snapshot.mkdir()

    def test_marqueur_ecrit_par_le_staging(self):
        from ameesh import housekeeping_discovery
        (self.snapshot / ".ameesh-snapshot").write_text("sha=x\n", encoding="utf-8")
        self.assertTrue(housekeeping_discovery._deploy_snapshot(str(self.snapshot)))

    def test_ancien_instantane_reconnu_par_l_arbre_extrait(self):
        from ameesh import housekeeping_discovery
        package = self.snapshot / "src/ameesh"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "db.py").write_text("", encoding="utf-8")
        self.assertTrue(housekeeping_discovery._deploy_snapshot(str(self.snapshot)))

    def test_un_nom_hors_modele_ou_un_git_ne_sont_pas_des_instantanes(self):
        from ameesh import housekeeping_discovery
        self.assertFalse(housekeeping_discovery._deploy_snapshot(str(self.snapshot)))
        (self.snapshot / ".ameesh-snapshot").write_text("sha=x\n", encoding="utf-8")
        (self.snapshot / ".git").write_text("gitdir: ailleurs\n", encoding="utf-8")
        self.assertFalse(housekeeping_discovery._deploy_snapshot(str(self.snapshot)))
        (self.snapshot / ".git").unlink()
        other = self.root / "snap-0123abcg"
        other.mkdir()
        (other / ".ameesh-snapshot").write_text("sha=x\n", encoding="utf-8")
        self.assertFalse(housekeeping_discovery._deploy_snapshot(str(other)))


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10260 : les instantanés `snap-<sha8>` du staging ne restent pas sur l'hôte.

`deploy/mise-a-jour/staging.sh` extrait `git archive` du commit dans
`<work root>/snap-<sha8>` pour les migrations et les outils distants de la
séquence. Le dossier ne servait qu'à cette séquence et n'était jamais retiré :
161 dossiers, 5,24 Go mesurés sous /home/ameesh/work sur ameesh-agents-2 le
11/12/2026. Le correctif marque la fin de la séquence dans `.ameesh-snapshot`
puis retire, au passage suivant, les seuls instantanés terminés depuis plus de
24 h qui prouvent leur appartenance (nom exact `snap-<8 hex>`, SHA complet du
marqueur cohérent, aucun `.git`, jamais le SHA courant). Création, usage et
purge partagent un verrou `flock` sur l'hôte : le contrôle du marqueur et le
`rm` sont atomiques vis-à-vis d'une recréation concurrente. Ce module vérifie
le geste distant lui-même, sans ssh ni VM.
"""
from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "deploy/mise-a-jour/staging.sh"
OLD = time.time() - 2 * 86400


def _remote_cleanup() -> str:
    """Le script distant de `nettoyer_snapshots`, tel qu'il part sur la VM."""
    text = STAGING.read_text(encoding="utf-8")
    start = text.index("nettoyer_snapshots() {")
    opening = text.index("<<'REMOTE'", start) + len("<<'REMOTE'")
    closing = text.index("\nREMOTE\n", opening)
    return text[opening:closing]


def _run_cleanup(work: Path, sha: str, seq: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-s", "--", str(work), sha, seq],
        input=_remote_cleanup(), text=True, capture_output=True, timeout=60)


def _start_cleanup(work: Path, sha: str, seq: str) -> subprocess.Popen:
    proc = subprocess.Popen(
        ["bash", "-s", "--", str(work), sha, seq],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True)
    proc.stdin.write(_remote_cleanup())
    proc.stdin.close()
    return proc


class SnapshotCleanupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name) / "work"
        self.work.mkdir()

    def make(self, sha: str, seq: str, *, done: bool = False,
             age: float | None = None) -> Path:
        path = self.work / ("snap-" + sha[:8])
        path.mkdir()
        lines = ["sha=" + sha, "created=2026-12-11T01:00:00Z", "sequence=" + seq]
        if done:
            lines.append("done=2026-12-11T01:30:00Z")
        marker = path / ".ameesh-snapshot"
        marker.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if age is not None:
            os.utime(marker, (age, age))
        return path

    def test_marque_la_sequence_courante_sans_la_retirer(self):
        sha = "a" * 40
        current = self.make(sha, "seq-1")
        done = _run_cleanup(self.work, sha, "seq-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(current.exists())
        self.assertIn("done=", (current / ".ameesh-snapshot").read_text())

    def test_retire_un_instantane_termine_de_plus_de_24h(self):
        sha = "b" * 40
        old = self.make(sha, "seq-old", done=True, age=OLD)
        current = self.make("a" * 40, "seq-new")
        done = _run_cleanup(self.work, "a" * 40, "seq-new")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())

    def test_ne_retire_pas_un_instantane_encore_en_cours(self):
        old = self.make("c" * 40, "seq-live", done=False, age=OLD)
        done = _run_cleanup(self.work, "a" * 40, "seq-new")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(old.exists())

    def test_ne_retire_jamais_le_sha_courant(self):
        sha = "d" * 40
        current = self.make(sha, "seq-1", done=True, age=OLD)
        done = _run_cleanup(self.work, sha, "seq-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(current.exists())

    def test_refuse_les_preuves_incompletes(self):
        # nom hors modele (pas 8 hex)
        not_hex = self.work / "snap-nothex1"
        not_hex.mkdir()
        (not_hex / ".ameesh-snapshot").write_text(
            "sha=" + "e" * 40 + "\ndone=2026-12-11T01:30:00Z\n", encoding="utf-8")
        os.utime(not_hex / ".ameesh-snapshot", (OLD, OLD))
        # SHA du marqueur incoherent avec le nom
        mismatch = self.make("f" * 40, "seq-old", done=True, age=OLD)
        (mismatch / ".ameesh-snapshot").write_text(
            "sha=" + "e" * 40 + "\ndone=2026-12-11T01:30:00Z\n", encoding="utf-8")
        os.utime(mismatch / ".ameesh-snapshot", (OLD, OLD))
        # un .git, meme avec un marqueur valide
        with_git = self.make("1" * 40, "seq-old", done=True, age=OLD)
        (with_git / ".git").write_text("gitdir: ailleurs\n", encoding="utf-8")
        # sans marqueur
        no_marker = self.work / ("snap-" + "2" * 8)
        no_marker.mkdir()
        os.utime(no_marker, (OLD, OLD))
        # marqueur symbolique
        symlink = self.make("3" * 40, "seq-old", done=False, age=OLD)
        target = self.work / "hors-work"
        target.write_text("sha=" + "3" * 40 + "\ndone=2026-12-11T01:30:00Z\n",
                          encoding="utf-8")
        (symlink / ".ameesh-snapshot").unlink()
        (symlink / ".ameesh-snapshot").symlink_to(target)
        os.utime(target, (OLD, OLD))
        # dossier lui-meme symbolique
        real = self.work / "reel"
        real.mkdir()
        (real / ".ameesh-snapshot").write_text(
            "sha=" + "4" * 40 + "\ndone=2026-12-11T01:30:00Z\n", encoding="utf-8")
        os.utime(real / ".ameesh-snapshot", (OLD, OLD))
        (self.work / ("snap-" + "4" * 8)).symlink_to(real)

        done = _run_cleanup(self.work, "a" * 40, "seq-new")

        self.assertEqual(done.returncode, 0, done.stderr)
        for kept in (not_hex, mismatch, with_git, no_marker, symlink, real):
            self.assertTrue(kept.exists(), kept)

    def test_done_ecrit_une_seule_fois(self):
        sha = "a" * 40
        current = self.make(sha, "seq-1")
        for _ in range(2):
            done = _run_cleanup(self.work, sha, "seq-1")
            self.assertEqual(done.returncode, 0, done.stderr)
        text = (current / ".ameesh-snapshot").read_text()
        self.assertEqual(text.count("done="), 1)

    def test_un_sha_invalide_ne_touche_rien(self):
        old = self.make("b" * 40, "seq-old", done=True, age=OLD)
        done = _run_cleanup(self.work, "pas-un-sha", "seq-new")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(old.exists())

    def test_le_verrou_bloque_le_rm_pendant_une_recreation(self):
        """Témoin de concurrence : le contrôle et le rm sont sous le verrou."""
        old = self.make("b" * 40, "seq-old", done=True, age=OLD)
        lock = open(self.work / ".ameesh-snapshots.lock", "w")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = _start_cleanup(self.work, "a" * 40, "seq-new")
        time.sleep(0.3)
        self.assertTrue(old.exists(), "le ménage a purgé sans le verrou")
        fcntl.flock(lock, fcntl.LOCK_UN)
        proc.wait(timeout=10)
        self.assertFalse(old.exists(), "le ménage n'a pas purgé après le verrou")

    def test_une_racine_relative_ne_supprime_rien(self):
        old = self.make("b" * 40, "seq-old", done=True, age=OLD)
        done = subprocess.run(
            ["bash", "-s", "--", "work", "a" * 40, "seq-new"],
            input=_remote_cleanup(), text=True, capture_output=True, timeout=60,
            cwd=self._tmp.name)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(old.exists())


class StagingWiringTest(unittest.TestCase):
    def setUp(self):
        self.text = STAGING.read_text(encoding="utf-8")

    def test_nettoyer_appelle_le_menage_des_instantanes(self):
        start = self.text.index("nettoyer() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertIn("nettoyer_snapshots || true", body)

    def test_les_deux_instantanes_portent_leur_sequence(self):
        """.ameesh-snapshot dit ce qu'est le dossier, d'où il vient et qui l'a fait."""
        self.assertEqual(
            self.text.count("printf 'sha=%s\\ncreated=%s\\nsequence=%s\\n'"), 2)

    def test_le_menage_transmet_le_sha_et_l_identite(self):
        start = self.text.index("nettoyer_snapshots() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertIn("$snap_q $sha_q $id_q", body)

    def test_le_menage_passe_avant_la_publication_du_suivi(self):
        start = self.text.index("nettoyer() {")
        body = self.text[start:self.text.index("\n}\n", start)]
        self.assertLess(body.index("nettoyer_snapshots"),
                        body.index("publier_suivi"))

    def test_creation_et_purge_partagent_le_verrou(self):
        self.assertEqual(self.text.count("flock -w 30 9"), 3)
        self.assertEqual(
            self.text.count('exec 9>"$snap/.ameesh-snapshots.'), 3)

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

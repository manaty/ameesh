# SPDX-License-Identifier: AGPL-3.0-only
"""#8516 : le ménage ouvre une voie d'archivage aux worktrees orphelins sales
ou non poussés (aucun lot ne les nomme) et aux worktrees dont l'état Git ne
se lit plus (`.git` dont le répertoire administratif a disparu) : archive de
l'arbre entier quand Git ne peut plus rien prouver, puis retrait ; les octets
irrécupérables d'un autre propriétaire ne sont plus redits à chaque passage,
et une suppression partielle de /tmp n'est pas retentée avant 12 h."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import time
from unittest import mock

from ameesh import menage, registry, storage

from .support import PgTestCase
from .test_l230_build_artifacts import _write as _write_text
from .test_l73_housekeeping import (_Cfg, _age_tree, _git, _pose_system_tmp, _repo,
                                   _sans_processus)

#: la politique de la fiche Host (deux durées déclarées : l'archivage existe)
AFTER = 6 * 3600.0
RETENTION = 14 * 24 * 3600.0
LATER = 30 * 24 * 3600.0


class OrphelinsArchiveTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM " + table)
        self.cfgl = _Cfg(self.state)
        self.cfgl.host = self.cfg.host
        os.makedirs(os.path.join(self.tmp, "system-tmp"), exist_ok=True)
        _pose_system_tmp(self, os.path.join(self.tmp, "system-tmp"))
        _sans_processus(self)
        # The disposable origin is local; model a verified off-host HEAD.
        proof = mock.patch("ameesh.housekeeping_archive.head_on_origin", return_value=True)
        proof.start()
        self.addCleanup(proof.stop)
        self.policy = menage.Policy(dirty_worktree_after=AFTER,
                                    dirty_archive_retention=RETENTION)
        self.archives = os.path.join(self.state, ".menage", "worktree-archives")
        registry.upsert(self.db, "a1", harness="claude", host="pc",
                        cwd=os.path.join(self.tmp, "a1"))

    def _suivi(self, main: str, name: str, *, lot=None, agent: str = "a1",
               branch: str = "") -> str:
        wt = os.path.join(self.tmp, name)
        _git("worktree", "add", "-q", wt, "-b", branch or name, cwd=main)
        row = storage.of(self.db).housekeeping.register_worktree(
            host="pc", path=wt, repo=menage.common_dir(main), agent=agent,
            lot=str(lot) if lot is not None else None, turn_id="t",
            branch=branch or name, head="")
        storage.of(self.db).housekeeping.set_worktree_status(row["id"], "active", "")
        return wt

    def _pass(self, now: float, *, dry_run: bool = False, policy=None) -> dict:
        return menage.run_pass(self.cfgl, self.db, policy or self.policy, host="pc",
                               actor="t", dry_run=dry_run, now=now)

    @staticmethod
    def _plan(report: dict) -> dict:
        return {p["path"]: p for p in report["plan"] if p.get("kind") == "worktree"}

    def _manifest(self, report: dict) -> tuple[dict, str]:
        archived, = [e for e in report["entries"] if e["action"] == "archived"]
        self.assertEqual(archived["data"]["mode"], "patches")
        folder = archived["data"]["archive"]
        with open(os.path.join(folder, "manifest.json")) as fh:
            return json.load(fh), folder

    def test_orphelin_sale_archive_puis_retire(self):
        """Un orphelin modifié (aucun lot) est archivé après 24 h
        d'inactivité, puis retiré ; son fichier non suivi se restaure."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-sale", branch="brouillon-sans-lot")
        _write_text(os.path.join(wt, "notes", "brouillon.md"), text="travail local\n")
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)

        essai = self._pass(now, dry_run=True)
        self.assertEqual(self._plan(essai)[wt]["action"], "archivage")
        self.assertIn("orphan", self._plan(essai)[wt]["detail"])
        self.assertEqual(self._plan(essai)[wt]["lot"], None)
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

        report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "retrait")
        self.assertFalse(os.path.exists(wt))
        manifest, folder = self._manifest(report)
        self.assertEqual(manifest["schema"], "ameesh-worktree-archive/1")
        self.assertIn("notes/brouillon.md", manifest["untracked"])
        target = os.path.join(self.tmp, "restaure-orphelin")
        proc = subprocess.run(
            ["bash", "-c", manifest["restore"].replace("<path>", target)],
            cwd=main, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(os.path.join(target, "notes", "brouillon.md")) as fh:
            self.assertEqual(fh.read(), "travail local\n")
        self.assertTrue(os.path.isdir(folder))
        self.assertEqual(storage.of(self.db).housekeeping.worktrees("pc")[0]["status"],
                         "removed")

    def test_orphelin_conflit_uu_plus_48h_archive_puis_retire(self):
        """#10954 : un orphelin à index en conflit (UU) âgé de plus de 48 h
        est archivé (étapes 1/2/3 + copie brute) puis retiré ; la
        restauration reproduit l'index non fusionné."""
        main = _repo(self.tmp)
        _write_text(os.path.join(main, "f.txt"), text="base\n")
        _git("add", "f.txt", cwd=main)
        _git("commit", "-q", "-m", "base", cwd=main)
        _git("push", "-q", "origin", "main", cwd=main)
        wt = self._suivi(main, "orphelin-conflit", branch="brouillon-conflit")
        _write_text(os.path.join(wt, "f.txt"), text="côté lot\n")
        _git("add", "f.txt", cwd=wt)
        _git("commit", "-q", "-m", "côté lot", cwd=wt)
        _git("push", "-q", "origin", "brouillon-conflit", cwd=wt)
        _write_text(os.path.join(main, "f.txt"), text="côté main\n")
        _git("add", "f.txt", cwd=main)
        _git("commit", "-q", "-m", "côté main", cwd=main)
        merge = subprocess.run(
            ["git", "-C", wt, "merge", "main"], capture_output=True,
            env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                     GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
        self.assertNotEqual(merge.returncode, 0)
        self.assertIn("UU f.txt", _git("status", "--porcelain", cwd=wt))
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)
        policy = menage.Policy(dirty_worktree_after=48 * 3600.0,
                               dirty_archive_retention=RETENTION)

        essai = self._pass(now, dry_run=True, policy=policy)
        self.assertEqual(self._plan(essai)[wt]["action"], "archivage")
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

        report = self._pass(now, policy=policy)
        self.assertEqual(self._plan(report)[wt]["action"], "retrait")
        self.assertFalse(os.path.exists(wt))
        manifest, folder = self._manifest(report)
        conflict, = manifest["conflicts"]
        self.assertEqual((conflict["path"], conflict["status"]), ("f.txt", "UU"))
        self.assertEqual([stage["stage"] for stage in conflict["stages"]], [1, 2, 3])
        target = os.path.join(self.tmp, "restaure-conflit")
        proc = subprocess.run(
            ["bash", "-c", manifest["restore"].replace("<path>", target)],
            cwd=main, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_git("status", "--porcelain", cwd=target), "UU f.txt\n")
        with open(os.path.join(target, "f.txt")) as fh:
            self.assertIn("<<<<<<<", fh.read())
        self.assertEqual(storage.of(self.db).housekeeping.worktrees("pc")[0]["status"],
                         "removed")

    @mock.patch("ameesh.housekeeping_archive.archive_private_origin", return_value={"verified": True})
    def test_orphelin_non_pousse_bundle_puis_retrait(self, _offsite_proof):
        """Un orphelin dont le seul travail est un commit non poussé part dans
        `HEAD.bundle` avant le retrait."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-non-pousse", branch="topic-sans-lot")
        _write_text(os.path.join(wt, "rattrape.txt"), text="commit local\n")
        _git("add", "rattrape.txt", cwd=wt)
        _git("commit", "-q", "-m", "travail local", cwd=wt)
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)

        report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "retrait")
        self.assertFalse(os.path.exists(wt))
        manifest, folder = self._manifest(report)
        self.assertGreaterEqual(manifest["commits"], 1)
        self.assertEqual(manifest["bundle"], "HEAD.bundle")
        self.assertTrue(os.path.isfile(os.path.join(folder, "HEAD.bundle")))

    def test_orphelin_recent_garde(self):
        """Un orphelin modifié depuis moins de 24 h attend, même si la
        politique d'archivage est plus courte : la règle des orphelins
        s'applique."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-recent", branch="brouillon-recent")
        _write_text(os.path.join(wt, "notes.md"), text="en cours\n")
        now = time.time() + 3600
        _age_tree(wt, 3600)

        report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "attend")
        self.assertIn("24 h", self._plan(report)[wt]["detail"])
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

    def test_orphelin_git_illisible_reste_garde(self):
        """An unreadable HEAD cannot prove preservation of its commits."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-casse", branch="brouillon-casse")
        _write_text(os.path.join(wt, "suivi.txt"), text="modifié\n")
        shutil.rmtree(os.path.join(main, ".git", "worktrees", "orphelin-casse"))
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)
        for dry_run in (True, False):
            report = self._pass(now, dry_run=dry_run)
            self.assertEqual(self._plan(report)[wt]["action"], "garde")
            self.assertIn("unreadable HEAD", self._plan(report)[wt]["detail"])
            self.assertTrue(os.path.isdir(wt))

    def test_travail_illisible_mais_git_lisible_reste_garde(self):
        """Une branche illisible sur un état Git lisible reste un doute : le
        worktree est gardé, l'archive opaque ne s'applique pas."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "branche-cassee", branch="brouillon-branche")
        _write_text(os.path.join(wt, "notes.md"), text="travail\n")
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)
        with mock.patch.object(menage, "current_branch", return_value=(False, "")):
            report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "garde")
        self.assertIn("current branch unreadable", self._plan(report)[wt]["detail"])
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

    def test_status_illisible_avec_repertoire_administratif_reste_garde(self):
        """Un `git status` en échec alors que le répertoire administratif
        existe (délai dépassé sous charge, `safe.directory`, verrou) est un
        doute : ni archive opaque ni retrait (#3266)."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "status-lent", branch="brouillon-status")
        _write_text(os.path.join(wt, "notes.md"), text="travail\n")
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)
        real = menage.worktree_state

        def unreadable(path, *args, **kwargs):
            out = real(path, *args, **kwargs)
            if path == wt:
                out = dict(out, status_readable=False, clean=False,
                           reason="git status unreadable")
            return out

        with mock.patch.object(menage, "worktree_state", side_effect=unreadable):
            report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "garde")
        self.assertIn("git status unreadable", self._plan(report)[wt]["detail"])
        self.assertTrue(os.path.isdir(wt))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

    @mock.patch("ameesh.housekeeping_archive.require_offsite_commits", return_value=None)
    def test_git_imbrique_refuse_l_archive_opaque(self, _offsite_proof):
        """B impl-11 : un dépôt autonome imbriqué garde ses objets et ses
        commits non poussés dans son `.git` ; l'archive opaque de ses seuls
        fichiers ne les restaurerait pas. Le retrait est refusé, le worktree
        reste."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-imbrique", branch="brouillon-imbrique")
        nested = os.path.join(wt, "nested")
        os.makedirs(nested, exist_ok=True)
        _git("init", "-q", cwd=nested)
        _write_text(os.path.join(nested, "objet.txt"), text="commit imbriqué\n")
        _git("add", "objet.txt", cwd=nested)
        _git("commit", "-q", "-m", "travail imbriqué", cwd=nested)
        gitdir = os.path.join(main, ".git", "worktrees", "orphelin-imbrique")
        shutil.rmtree(gitdir)
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)

        report = self._pass(now)
        self.assertEqual(self._plan(report)[wt]["action"], "garde")
        self.assertIn("unreadable HEAD", self._plan(report)[wt]["detail"])
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(os.path.isdir(os.path.join(nested, ".git")))
        self.assertFalse(os.path.exists(self.archives) and os.listdir(self.archives))

    def test_gitdir_broken_seulement_si_le_repertoire_a_disparu(self):
        """B impl-11 : `os.path.isdir` rend faux aussi sur un accès refusé ;
        seule une disparition prouvée (`ENOENT`) ouvre la voie opaque."""
        main = _repo(self.tmp)
        wt = self._suivi(main, "gitdir-preuve", branch="brouillon-preuve")
        gitdir = menage.gitdir_pointer(wt)
        self.assertTrue(os.path.isdir(gitdir))
        self.assertFalse(menage.gitdir_broken(wt))
        real_stat = os.stat

        def refused(path, *args, **kwargs):
            if os.path.abspath(path) == os.path.abspath(gitdir):
                raise PermissionError(13, "Permission denied", path)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(menage.os, "stat", side_effect=refused):
            self.assertFalse(menage.gitdir_broken(wt))
        shutil.rmtree(gitdir)
        self.assertTrue(menage.gitdir_broken(wt))


class UnremovableRefreshTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("DELETE FROM housekeeping_log")

    @staticmethod
    def _result(bytes_: int, *, files: int = 0, blocked: bool = False) -> dict:
        return {"before": bytes_, "after": bytes_, "evicted": 0, "files": files,
                "over_quota": blocked, "unremovable": bytes_,
                "unremovable_uid": 4242, "unremovable_path": "/s/.menage/tmp/codex3",
                "worktrees": [], "worktree_symlinks": [], "truncated": False,
                "truncated_paths": [], "failed": [], "blocked": blocked,
                "mounts_unreadable": False, "budget_reached": False}

    def _entries(self, result: dict, now: float) -> list[dict]:
        return menage.eviction_entries(result, kind="tmp", path="/s/.menage/tmp",
                                       quota=10, db=self.db, host="pc", now=now)

    def _log(self, entries: list[dict]) -> None:
        storage.of(self.db).housekeeping.log("pc", entries, actor="t")

    def test_octets_irrecuperables_redits_apres_refresh_seulement(self):
        """#8516 : la même signature d'octets irrécupérables n'est pas
        réécrite à chaque passage ; elle l'est après 12 h ou si elle change."""
        t0 = time.time()
        first = self._entries(self._result(1000), t0)
        self.assertEqual([e["action"] for e in first], ["unremovable"])
        self.assertEqual(first[0]["data"]["unremovable_at"], t0)
        self.assertEqual(first[0]["data"]["unremovable_uid"], 4242)
        self._log(first)

        self.assertEqual(self._entries(self._result(1000), t0 + 3600), [])
        changed = self._entries(self._result(1500), t0 + 3600)
        self.assertEqual([e["action"] for e in changed], ["unremovable"])
        self.assertEqual(changed[0]["data"]["unremovable_at"], t0 + 3600)
        self._log(changed)

        # la signature de 1500 est maintenant la dernière ligne connue
        self.assertEqual(self._entries(self._result(1500), t0 + 2 * 3600), [])
        after = self._entries(self._result(1500), t0 + 13 * 3600)
        self.assertEqual([e["action"] for e in after], ["unremovable"])
        self.assertEqual(after[0]["data"]["unremovable_at"], t0 + 13 * 3600)
        self.assertIn("owner", after[0]["detail"])

    def test_ligne_evicted_porte_le_refresh_des_octets_irrecuperables(self):
        """Un passage qui évince des fichiers ET laisse des octets étrangers
        garde l'instant du refresh sur la ligne `evicted`, sinon le passage
        suivant le lirait comme un nouvel événement."""
        t0 = time.time()
        result = self._result(500, files=2)
        result.update(evicted=700, before=1700, after=1000)
        lines = self._entries(result, t0)
        self.assertEqual([e["action"] for e in lines], ["evicted", "unremovable"])
        self.assertEqual(lines[0]["data"]["unremovable_at"], t0)
        self.assertEqual(lines[1]["data"]["unremovable_at"], t0)
        self._log(lines)
        # le passage suivant n'évince plus rien : la même signature
        # d'octets étrangers n'est pas redite
        self.assertEqual(self._entries(self._result(500), t0 + 3600), [])


class OrphanPartialRetryTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("DELETE FROM housekeeping_log")
        self.base = os.path.join(self.tmp, "system-tmp")
        os.makedirs(self.base, exist_ok=True)
        _pose_system_tmp(self, self.base)
        _sans_processus(self)
        registry.upsert(self.db, "a1", harness="claude", host="pc",
                        cwd=os.path.join(self.tmp, "a1"))
        self.policy = menage.Policy(orphan_idle=0.0)

    def _partial(self, path: str, *, ino: int, dev: int) -> None:
        storage.of(self.db).housekeeping.log("pc", [{
            "kind": "orphan", "action": "partial", "path": path, "bytes": 4,
            "agent": "a1", "detail": "partial deletion",
            "data": {"ino": ino, "dev": dev, "command": "rm -rf -- %s" % path}}],
            actor="t")

    def _backdate(self, path: str, hours: int) -> None:
        self.db.execute(
            "UPDATE housekeeping_log SET at = now() - make_interval(hours => %s)"
            " WHERE kind = 'orphan' AND path = %s", (hours, path))

    def test_suppression_partielle_pas_retentee_avant_douze_heures(self):
        """#8516 : une suppression partielle du même inode n'est pas retentée
        à chaque passage ; après 12 h elle l'est."""
        path = os.path.join(self.base, "reste")
        _write_text(path, text="reste\n")
        st = os.lstat(path)
        self._partial(path, ino=st.st_ino, dev=st.st_dev)
        now = time.time()

        with mock.patch.object(menage, "_remove_tmp_entry") as removed:
            entries, plan, present = menage.orphan_pass(
                self.db, "pc", self.policy, registered={"a1"}, protected=set(),
                running=set(), dry_run=False, now=now)
            removed.assert_not_called()
        self.assertEqual([e for e in entries], [])
        self.assertEqual(plan[0]["action"], "garde")
        self.assertIn("not retried before", plan[0]["detail"])
        self.assertEqual(present[0]["status"], "garde")

        self._backdate(path, 13)
        with mock.patch.object(menage, "_remove_tmp_entry", return_value=0) as removed:
            entries, plan, present = menage.orphan_pass(
                self.db, "pc", self.policy, registered={"a1"}, protected=set(),
                running=set(), dry_run=False, now=now)
            removed.assert_called_once()
        self.assertEqual(plan[0]["action"], "suppression")
        partial, = [e for e in entries if e["action"] == "partial"]
        self.assertIn("not retried before", partial["detail"])
        self.assertEqual(present[0]["status"], "garde")


if __name__ == "__main__":
    import unittest
    unittest.main()

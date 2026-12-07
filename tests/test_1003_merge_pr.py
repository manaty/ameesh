# SPDX-License-Identifier: AGPL-3.0-only
"""#1003 REL-11 : fusion hors API gh d'une PR touchant `.github/workflows/**`.

Le geste est testé sur de vrais dépôts git (un `origin` nu, `refs/pull/<pr>/head`
comme GitHub) et un faux `gh` : gardes (gel, cible non déplacée, arbre, PR hors
workflow refusée, mergeabilité et checks), commit de fusion à deux parents,
push compare-and-swap refusé quand la cible bouge, relecture PR MERGED,
`--dry-run`, et chemins « déjà fusionnée ».
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from ameesh import merge_pr, merge_queue, radar, work

from .support import patch_families
from .test_l160b_radar import _git, git_env


def _write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


class FakeGh:
    """`gh pr view` : la vue initiale, puis `fresh` (la garde fraîche juste
    avant l'écriture, la vue initiale par défaut), puis `later()` pour chaque
    relecture d'après le push."""

    def __init__(self, first: dict, fresh=None, later=None):
        self.first, self.fresh, self.later, self.calls = first, fresh, later, []

    def __call__(self, args, *, timeout=60.0, input=None):
        self.calls.append(list(args))
        rank = len(self.calls)
        if rank == 1:
            data = self.first
        elif rank == 2:
            data = self.fresh if self.fresh is not None else self.first
        elif self.later is not None:
            data = self.later()
        else:
            data = self.first
        return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(data), "")


def view(**over):
    data = {"number": 7, "state": "OPEN", "isDraft": False, "baseRefName": "main",
            "baseRefOid": "", "headRefOid": "", "headRefName": "lot/7-work",
            "mergeStateStatus": "CLEAN", "mergeCommit": None, "url": "https://x/7",
            "title": "le lot", "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS"}]}
    data.update(over)
    return data


class ApiGh(FakeGh):
    """#9972 : le `gh` de la voie API atomique. `pr view` ouvre la PR ; l'API
    crée le commit de fusion à deux parents dans l'origin (`git/commits`),
    puis la mise à jour non forcée de la réf (`git/refs`) le fait atterrir :
    seule cette seconde écriture rend `pr view` `MERGED`.

    `move_before_patch` avance `main` entre la garde fraîche (dernière lecture
    de la cible) et la mise à jour de la réf — le cas du B cx2 : l'API doit
    refuser la mise à jour non forcée. `move_after_patch` la déplace après
    l'atterrissage (relecture non concluante). `merge_error` / `patch_error`
    simulent un refus de l'API à l'une ou l'autre écriture."""

    def __init__(self, origin, tip, head, *, first=None, fresh=None, later=None,
                 merge_error="", patch_error="", move_before_patch=False,
                 move_after_patch=False):
        super().__init__(first or view(headRefOid=head), fresh=fresh, later=later)
        self.origin, self.tip_sha, self.head = origin, tip, head
        self.merge_error, self.patch_error = merge_error, patch_error
        self.move_before_patch = move_before_patch
        self.move_after_patch = move_after_patch
        self.commit_sha = ""
        self.landed = False
        self.moved_tip = ""
        self.api_calls: list[dict] = []
        self.view_calls = 0

    def _advance(self, message):
        """Un commit de plus sur `main`, hors du gel (même arbre)."""
        current = _git(self.origin, "rev-parse", "refs/heads/main")
        tree = _git(self.origin, "rev-parse", "%s^{tree}" % current)
        sha = subprocess.run(
            ["git", "-C", self.origin, "commit-tree", tree, "-p", current, "-m", message],
            check=True, capture_output=True, text=True, env=git_env()).stdout.strip()
        _git(self.origin, "update-ref", "refs/heads/main", sha)
        self.moved_tip = sha
        return sha

    def __call__(self, args, *, timeout=60.0, input=None):
        if args[:2] == ["api", "-X"]:
            self.calls.append(list(args))
            method, path, payload = args[2].upper(), args[3], json.loads(input or "{}")
            self.api_calls.append({"method": method, "path": path, "payload": payload})
            if path.endswith("/git/commits") and method == "POST":
                if self.merge_error:
                    return subprocess.CompletedProcess(["gh", *args], 1, "",
                                                       self.merge_error)
                tree, parents = payload["tree"], payload["parents"]
                exists = subprocess.run(
                    ["git", "-C", self.origin, "cat-file", "-e", tree],
                    capture_output=True, env=git_env())
                if exists.returncode != 0:
                    return subprocess.CompletedProcess(
                        ["gh", *args], 1, "", "tree %s not found (HTTP 422)" % tree)
                command = ["git", "-C", self.origin, "commit-tree", tree]
                for parent in parents:
                    command += ["-p", parent]
                command += ["-m", payload["message"]]
                self.commit_sha = subprocess.run(
                    command, check=True, capture_output=True, text=True,
                    env=git_env()).stdout.strip()
                return subprocess.CompletedProcess(
                    ["gh", *args], 0,
                    json.dumps({"sha": self.commit_sha, "tree": {"sha": tree},
                                "parents": [{"sha": parent} for parent in parents]}), "")
            if "/git/refs/heads/" in path and method == "PATCH":
                if self.patch_error:
                    return subprocess.CompletedProcess(["gh", *args], 1, "",
                                                       self.patch_error)
                if self.move_before_patch:
                    self.move_before_patch = False
                    self._advance("moved before the ref update %f" % time.time())
                sha = payload["sha"]
                current = _git(self.origin, "rev-parse", "refs/heads/main")
                if not payload.get("force"):
                    ff = subprocess.run(
                        ["git", "-C", self.origin, "merge-base", "--is-ancestor",
                         current, sha], capture_output=True, env=git_env())
                    if ff.returncode != 0:
                        return subprocess.CompletedProcess(
                            ["gh", *args], 1, "",
                            "gh: Update is not a fast forward (HTTP 422)")
                _git(self.origin, "update-ref", "refs/heads/main", sha)
                self.landed = True
                if self.move_after_patch:
                    self.move_after_patch = False
                    self._advance("moved after the ref update %f" % time.time())
                return subprocess.CompletedProcess(
                    ["gh", *args], 0,
                    json.dumps({"ref": "refs/heads/main",
                                "object": {"sha": sha, "type": "commit"}}), "")
            return subprocess.CompletedProcess(["gh", *args], 1, "",
                                               "unexpected api call")
        if args[:2] == ["pr", "view"]:
            self.calls.append(list(args))
            self.view_calls += 1
            data = dict(self.first if self.view_calls == 1 or self.fresh is None
                        else self.fresh)
            if self.landed:
                data.update(state="MERGED", headRefOid=self.head,
                            mergeCommit={"oid": self.commit_sha})
            return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(data), "")
        return super().__call__(args, timeout=timeout)


class _Base(unittest.TestCase):
    LOT = 1003
    BRANCH = "lot/7-work"
    #: familles simulées : ces bancs n'ont pas de base (`db=None`) et la porte
    #: lit le registre ; l'indépendance des avis reste vérifiée, sur ce
    #: dictionnaire (#1374 : la classe est un doute ici, deux avis distincts).
    FAMILIES = {"aut1": "deepseek", "rev1": "codex", "rev2": "claude"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-1003-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # #2664 : banc sans canon ; familles compilées épinglées.
        patch_families(self)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")
        _write(self.repo, ".github/workflows/ci.yml", "on: push\n")
        _write(self.repo, "src/app.py", "print('base')\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        _git(self.repo, "branch", "-M", "main")
        self.base = _git(self.repo, "rev-parse", "main")
        self.origin = os.path.join(self.tmp, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, self.origin],
                       check=True, capture_output=True, env=git_env())
        # la branche de la PR : un fichier de workflow ET un fichier de code
        _git(self.repo, "checkout", "-q", "-b", "lot/7-work")
        _write(self.repo, ".github/workflows/ci.yml", "on: push\njobs:\n  t:\n    steps: []\n")
        _write(self.repo, "src/app.py", "print('head')\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "head")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "remote", "add", "origin", self.origin)
        _git(self.repo, "push", "-q", "origin", "lot/7-work")
        _git(self.origin, "update-ref", "refs/pull/7/head", self.head)
        self.slug = self.origin
        # le banc transporte par chemins locaux : l'identité de la PR est ce
        # même chemin ; un slug GitHub ne se lierait pas à ce transport (R1
        # delta cx3)
        # le lot : gelé et relu sur la tête courante — l'admission de la file
        # (`readiness`) est la vraie garde, ses lectures de base sont simulées.
        self.lot = self.LOT
        self.lot_branch = self.BRANCH
        self.lot_target = "main"
        self.lot_marks = []
        self.ready_marks()
        # #2333 : le journal du lot (déclaration d'exception du paquet) est en
        # mémoire ; `merge_queue.readiness` relit la déclaration écrite par la
        # garde de `direct_merge` au dernier geste d'admission.
        self.db = object()
        self.journal: list[dict] = []
        # These Git/PR fixtures simulate storage. #1680's real shared-lease
        # exclusion and fencing are exercised by test_1680_packet_reservation.
        self.writer = mock.Mock()
        for patch in (
                mock.patch("ameesh.packet_reservation.WriterLease", return_value=self.writer),
                mock.patch.object(work, "get", side_effect=self._lot_row),
                mock.patch.object(work, "milestones",
                                  side_effect=lambda db, n, *a, **kw: list(self.lot_marks)),
                mock.patch.object(work, "note", side_effect=self._note),
                mock.patch.object(work, "events", side_effect=self._events),
                mock.patch.object(merge_queue, "actor_family",
                                  side_effect=lambda db, n, **_: self.FAMILIES.get(
                                      str(n or "").strip(), "")),
                # #1515/#2739/#2726 : `db` est un factice sans stockage, et
                # ce dépôt de banc n'a pas de provenance d'agent : la lecture
                # de plage de la porte échouerait en échec fermé. Ces témoins
                # portent sur les gardes de `merge_pr`, pas sur les auteurs/
                # correcteurs ; l'échec fermé garde ses témoins dédiés
                # (test_1374_fire, test_2739_review_correction).
                # #2808 : None = plage non lue ; (None, []) serait une lecture
                # vide, qui ne prouve plus le titulaire auteur.
                # #1515/cx2 : la liste rendue est **complète**
                # (`authors_complete=True`) : elle nomme l'assigné, sinon la
                # porte conclut qu'il n'a rien écrit et refuse faute de famille.
                mock.patch.object(merge_queue, "_complete_authors",
                                  side_effect=lambda db, item, *a, **kw: (
                                      [{"name": item.get("assignee"),
                                        "family": self.FAMILIES.get(
                                            str(item.get("assignee") or ""), "")}],
                                      # #3578 : les familles compilées, comme
                                      # la lecture réelle (jamais vides)
                                      ("claude", "codex", "deepseek"))),
                mock.patch.object(merge_queue, "_attribution_on_freeze",
                                  return_value=None),
                # #2928 : en classe sensible, un verdict ne compte que sur son
                # reçu exact. Ce banc simule tout le stockage (pas de base
                # réelle) : les avis de `ready_marks` portent leur reçu.
                mock.patch.object(merge_queue, "_exact_verdict_receipt",
                                  side_effect=self._verdict_receipt)):
            patch.start()
            self.addCleanup(patch.stop)

    def _note(self, db, item_id, text, **kw):
        self.journal.append({"id": len(self.journal) + 1, "note": text})
        return True

    def _events(self, db, item_id, limit=100):
        return list(reversed(self.journal))

    def _verdict_receipt(self, db, mark):
        """#2928 : le reçu exact synthétique d'un avis de `ready_marks`."""
        marker = int((mark or {}).get("id") or 0)
        for known in self.lot_marks:
            if int(known.get("id") or 0) != marker:
                continue
            actor = str(known.get("actor") or "")
            return {"subject": "milestone:%d" % marker, "actor": actor,
                    "session": "s-" + self.FAMILIES.get(actor, ""),
                    "turn": "t", "harness": self.FAMILIES.get(actor, "")}
        return None

    def _lot_row(self, db, lot, *a, **kw):
        row = {"id": int(lot), "state": "build", "branch": self.lot_branch,
               "branch_target": self.lot_target, "title": "le lot", "app": "ameesh",
               "assignee": "aut1"}
        if getattr(self, "lot_state", None):
            row["state"] = self.lot_state
            row["close_reason"] = "abandoned"
        return row

    def ready_marks(self, head=None, *, verdict="ok", sha=None):
        """Le lot gelé sur `head` et ses deux avis indépendants (`verdict` porte
        sur le premier, `sha` déplace les deux) : la classe est un doute ici
        (cfg absent), donc deux avis de familles distinctes (#1374)."""
        head = head or self.head
        self.lot_marks = [
            {"id": 1, "kind": "frozen", "sha": head, "at_ts": 1.0},
            {"id": 2, "kind": "verdict", "verdict": verdict, "sha": sha or head,
             "at_ts": 2.0, "actor": "rev1"},
            {"id": 3, "kind": "verdict", "verdict": "ok", "sha": sha or head,
             "at_ts": 3.0, "actor": "rev2"},
        ]

    def tip(self, ref="main"):
        return _git(self.origin, "rev-parse", ref).lower()

    def gh(self, later=None, fresh=None, **over):
        over.setdefault("headRefOid", self.head)
        return FakeGh(view(**over), fresh=fresh, later=later)

    def merge(self, gh, slug=None, **kw):
        kw.setdefault("target", "main")
        kw.setdefault("fetch_url", self.origin)
        kw.setdefault("push_url", self.origin)
        kw.setdefault("attempts", 2)
        kw.setdefault("poll_s", 0)
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("lot", self.lot)
        kw.setdefault("repo", self.repo)
        kw.setdefault("db", self.db)
        kw.setdefault("cfg", None)
        # #2333 : ces bancs simulent la fusion d'un paquet ; une exception
        # incident est la déclaration qui autorise un lot hors paquet. Les
        # témoins de la garde elle-même passent exception="" explicitement.
        kw.setdefault("exception", "incident")
        kw.setdefault("reason", "test: lot merge fixture outside the packet")
        return merge_pr.direct_merge(slug or self.slug, 7, self.head, gh=gh, **kw)

    def move_main(self):
        """Un commit de plus sur `main` dans l'origin, hors du gel."""
        mover = os.path.join(self.tmp, "mover")
        if not os.path.isdir(mover):
            subprocess.run(["git", "clone", "-q", self.origin, mover], check=True,
                           capture_output=True, env=git_env())
        _write(mover, "README.md", "moved %f\n" % time.time())
        _git(mover, "add", "-A")
        _git(mover, "commit", "-q", "-m", "moved")
        _git(mover, "push", "-q", "origin", "main")
        return _git(self.origin, "rev-parse", "main").lower()


class PacketGuardTest(_Base):
    """#2333/canon §11 bis : une tête `lot/**` ne se fusionne pas hors paquet ;
    `integration/**` passe ; l'exception est déclarée et journalisée."""

    def test_a_lot_branch_is_refused_outside_the_packet(self):
        gh = self.gh()
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(gh, exception="", reason="")
        message = str(caught.exception)
        self.assertIn("§11 bis", message)
        self.assertIn("integration/**", message)
        self.assertEqual(len(gh.calls), 1, "le refus précède toute autre lecture")
        self.assertEqual(self.tip(), self.base, "rien n'a été écrit")

    def test_an_integration_packet_passes_without_exception(self):
        from ameesh import packet_guard
        out = packet_guard.check_merge(None, self.lot, "integration/paquet-2333", "main",
                                       self.head, exception="", reason="")
        self.assertTrue(out["allowed"])
        self.assertEqual(out["exception"], "")

    def test_the_exception_is_written_to_the_lot_journal(self):
        from ameesh import packet_guard
        head = self.head.lower()
        db = mock.Mock()

        def note(_db, lot, text, **kw):
            declared["note"] = (int(lot), text, kw.get("actor"))
            return True

        declared = {}
        events = []
        with mock.patch.object(work, "note", side_effect=note), \
                mock.patch.object(work, "events", return_value=events):
            out = packet_guard.check_merge(db, self.lot, "lot/7-work", "main", head,
                                           exception="incident",
                                           reason="cible rouge 18/10",
                                           actor="human:pilote")
        self.assertTrue(out["allowed"])
        self.assertTrue(out["journaled"])
        self.assertEqual(declared["note"][0], self.lot)
        self.assertIn("packet-exception incident sha=%s" % head, declared["note"][1])
        self.assertIn("cible rouge 18/10", declared["note"][1])
        self.assertEqual(declared["note"][2], "human:pilote")


    def test_any_head_but_a_packet_is_a_lot_branch(self):
        """Relecture #2333 (B1) : le doute refuse. Une tête `fix/**`,
        `auditeur/**`, `remise/**` ou illisible n'est pas un paquet ; seuls
        `integration/**` et une ref d'intégration (`release/*`) passent."""
        from ameesh import packet_guard
        for source in ("fix/974-x", "auditeur/autoprise", "remise/1770-rebase", "canon/2329",
                       "lot/7-work", "agent/a-1", "review/r-1", ""):
            with self.subTest(source=source), self.assertRaises(packet_guard.PacketGuardError):
                packet_guard.check_merge(None, self.lot, source, "main", self.head)
        for source in ("integration/paquet-62", "origin/integration/p"):
            with self.subTest(source=source):
                self.assertTrue(packet_guard.check_merge(None, self.lot, source, "main",
                                                         self.head)["allowed"])

    def test_a_dry_run_does_not_journal_the_exception(self):
        """Relecture #2333 (N1 #1003) : `--dry-run` valide l'exception sans
        l'écrire au journal du lot."""
        from ameesh import packet_guard
        db = mock.Mock()
        # #9939 : la porte relit le journal du lot (exclusion de famille) ;
        # ce faux DB n'a aucune ligne, comme un journal vide.
        db.query.return_value = []
        with mock.patch.object(work, "note") as note, \
                mock.patch.object(work, "events", return_value=[]):
            out = self.merge(self.gh(), db=db, dry_run=True, exception="incident",
                             reason="cible rouge")
        self.assertEqual(out["state"], "dry-run")
        note.assert_not_called()
        with mock.patch.object(work, "note") as note:
            packet_guard.check_merge(db, self.lot, "lot/7-work", "main", self.head.lower(),
                                     exception="incident", reason="cible rouge")
        note.assert_called_once()


class GuardTest(_Base):
    def test_reserved_packet_target_prevents_merge_construction(self):
        from ameesh.packet_reservation import ReservationError
        self.writer.acquire.side_effect = ReservationError("target reserved")
        with mock.patch.object(merge_pr, "_fetch") as fetch:
            with self.assertRaisesRegex(merge_pr.MergePrError, "reserved"):
                self.merge(self.gh())
        fetch.assert_not_called()
        self.assertEqual(self.tip(), self.base)

    def test_lost_target_lease_prevents_the_remote_push(self):
        from ameesh.packet_reservation import ReservationError
        self.writer.refresh.side_effect = ReservationError("reservation lost before push")
        with self.assertRaisesRegex(merge_pr.MergePrError, "lost before push"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)
        self.writer.release.assert_called_once()

    def test_dry_run_takes_no_writer_lease_and_succeeds_while_reserved(self):
        # #1703 N1: the dry run writes nothing (it stops before the push); it
        # must neither take, hold nor refuse on the target lease, so it runs
        # while a packet train holds that lease.
        from ameesh.packet_reservation import ReservationError
        self.writer.acquire.side_effect = ReservationError("target main is reserved")
        out = self.merge(self.gh(), dry_run=True)
        self.assertEqual(out["state"], "dry-run", out)
        self.assertEqual(out["reservation"], "not taken (dry-run)")
        self.writer.acquire.assert_not_called()
        self.writer.release.assert_not_called()
        self.assertEqual(self.tip(), self.base)

    def test_the_held_reservation_is_visible_in_the_evidence(self):
        # #1703 N2: the identity actually held is readable, so an operator can
        # compare it with the key the train holds on the same target.
        out = self.merge(self.gh())
        self.assertEqual(out["reservation"], self.writer.key)

    def test_dry_run_builds_the_merge_commit_without_pushing(self):
        gh = self.gh()
        out = self.merge(gh, dry_run=True)
        self.assertEqual(out["state"], "dry-run", out)
        self.assertEqual(self.tip(), self.base)          # rien n'a bougé
        self.assertEqual(out["tree"], out["frozen_tree"])
        self.assertEqual(out["workflow_files"], [".github/workflows/ci.yml"])
        self.assertIn("ameesh-work: %d" % self.lot, out["message"])
        # la vue initiale puis la garde fraîche, aucune relecture d'après push
        self.assertEqual([c[:2] for c in gh.calls], [["pr", "view"], ["pr", "view"]])

    def test_head_moved_is_refused_before_anything(self):
        gh = self.gh(headRefOid="a" * 40)
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(gh)
        self.assertIn("head moved", str(caught.exception))
        self.assertEqual(self.tip(), self.base)

    def test_a_base_already_merged_into_the_default_is_refused(self):
        """#2603 : canon/2452 est déjà un ancêtre de main ; fusionner une PR
        qui la vise poserait son contenu sur une branche morte (home#112/#113
        après la fusion de canon/2452)."""
        _git(self.origin, "branch", "canon/2452", self.base)
        before = self.tip()
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(baseRefName="canon/2452"), target="canon/2452")
        message = str(caught.exception)
        self.assertIn("already merged into main", message)
        self.assertIn("gh pr edit --base main", message)
        self.assertEqual(self.tip(), before)
        self.assertEqual(self.tip("canon/2452"), self.base)

    def test_an_unreadable_ancestry_comparison_is_refused(self):
        from ameesh import plan_git
        with mock.patch.object(plan_git, "default_target", return_value="main"), \
                mock.patch.object(merge_pr, "_run", side_effect=[
                    subprocess.CompletedProcess(["git"], 0, "", ""),
                    subprocess.CompletedProcess(["git"], 128, "", "bad object")]):
            with self.assertRaisesRegex(merge_pr.MergePrError, "comparison.*unreadable"):
                merge_pr._stacked_base_guard(self.repo, "unused", self.repo,
                    {"number": 7, "baseRefName": "canon/2452"}, "canon/2452")

    def test_a_work_branch_not_yet_merged_is_not_refused(self):
        """#2603 : la garde ne vise que la base morte ; une branche de travail
        absente de la cible par défaut reste une base de fusion légitime."""
        first = self.head
        _write(self.repo, ".github/workflows/ci.yml",
               "on: push\njobs:\n  t:\n    steps: []\n# stack\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "stack")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-q", "origin", "lot/7-work")
        _git(self.origin, "update-ref", "refs/pull/7/head", self.head)
        _git(self.origin, "branch", "canon/2453", first)
        self.ready_marks(self.head)
        self.lot_target = "canon/2453"
        out = self.merge(self.gh(baseRefName="canon/2453"), target="canon/2453",
                         dry_run=True)
        self.assertEqual(out["state"], "dry-run", out)

    def test_a_pr_without_workflow_is_refused(self):
        # une tête qui ne touche pas .github/workflows/** : une branche montée
        # depuis main, déclarée comme branche du lot (gelée et relue)
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "checkout", "-q", "-b", "lot/7-code")
        _write(self.repo, "src/app.py", "print('code only')\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "code only")
        head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-q", "origin", "lot/7-code")
        _git(self.origin, "update-ref", "refs/pull/7/head", head)
        self.head = head
        self.lot_branch = "lot/7-code"
        self.ready_marks(head)
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(headRefName="lot/7-code"))
        self.assertIn("does not touch .github/workflows/**", str(caught.exception))
        self.assertEqual(self.tip(), self.base)

    def test_a_blocked_pr_is_refused(self):
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(mergeStateStatus="BLOCKED"))
        self.assertIn("mergeStateStatus BLOCKED", str(caught.exception))

    def test_checks_not_green_are_refused(self):
        rollup = [{"__typename": "CheckRun", "name": "tests", "status": "IN_PROGRESS",
                   "conclusion": ""}]
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(statusCheckRollup=rollup))
        self.assertIn("not all concluded and green", str(caught.exception))

    def test_draft_is_refused(self):
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(isDraft=True))
        self.assertIn("draft", str(caught.exception))

    def test_target_moved_since_the_freeze_is_refused(self):
        moved = self.move_main()
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh())
        self.assertIn("moved since the freeze", str(caught.exception))
        self.assertEqual(self.tip(), moved)   # le commit de plus est intact

    def test_a_target_that_moves_before_the_fresh_guard_is_refused(self):
        gh = self.gh()
        original = merge_pr.message
        moved = []

        def side_effect(*a, **kw):
            moved.append(self.move_main())
            return original(*a, **kw)

        with mock.patch.object(merge_pr, "message", side_effect=side_effect):
            with self.assertRaises(merge_pr.MergePrError) as caught:
                self.merge(gh)
        self.assertTrue(moved)
        self.assertIn("during the gesture", str(caught.exception))
        self.assertEqual(self.tip(), moved[-1])   # rien n'a été écrasé

    def test_a_target_that_moves_after_the_fresh_guard_is_refused_by_the_lease(self):
        gh = self.gh()
        original, moved = merge_pr._run, []

        def side_effect(cwd, *args, **kw):
            if args and args[0] == "push":
                moved.append(self.move_main())
            return original(cwd, *args, **kw)

        with mock.patch.object(merge_pr, "_run", side_effect=side_effect):
            with self.assertRaises(merge_pr.MergePrError) as caught:
                self.merge(gh)
        self.assertTrue(moved)
        self.assertIn("push refused", str(caught.exception))
        self.assertEqual(self.tip(), moved[-1])   # rien n'a été écrasé

    def test_the_push_url_must_not_be_the_token_path(self):
        for url in ("https://github.com/o/r.git", "http://github.com/o/r.git"):
            with self.subTest(url=url):
                with self.assertRaises(merge_pr.MergePrError) as caught:
                    merge_pr.check_push_url(url)
                self.assertIn("token", str(caught.exception))
        self.assertEqual(merge_pr.check_push_url("git@github.com:o/r.git"),
                         "git@github.com:o/r.git")
        self.assertEqual(merge_pr.check_push_url(self.origin), self.origin)

    def test_the_frozen_commit_must_be_a_full_sha(self):
        for bad in ("", "abc", self.head[:12], "z" * 40):
            with self.subTest(bad=bad):
                with self.assertRaises(merge_pr.MergePrError):
                    merge_pr.check_head(bad)
        self.assertEqual(merge_pr.check_head(self.head.upper()), self.head)

    def test_the_target_branch_is_validated(self):
        with self.assertRaises(merge_pr.MergePrError):
            self.merge(self.gh(), target="..bad")


class IdentityTest(_Base):
    """#1003 B/P1 (R1 delta) : une seule identité de dépôt pour la PR lue, le
    lot, l'admission, la lecture et le push. Le négatif A/B reprend le témoin
    de l'auditeur : deux dépôts qui partagent la base et le gel, B protégé
    (`protected=[main]`) et les remotes du geste sur B — A ne peut pas être
    admis par les conditions de B, ni l'inverse."""

    def _twin(self):
        """Un dépôt B avec les MÊMES commits (base et gel) que A."""
        twin = os.path.join(self.tmp, "twin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, twin],
                       check=True, capture_output=True, env=git_env())
        _git(twin, "update-ref", "refs/pull/7/head", self.head)
        return twin

    def test_remotes_of_another_repository_are_refused(self):
        twin = self._twin()
        before = _git(twin, "rev-parse", "main").lower()
        gh = self.gh()
        with mock.patch.object(merge_pr, "_project_of",
                               side_effect=AssertionError("admission reached")):
            with self.assertRaisesRegex(merge_pr.MergePrError, "not the same repository"):
                self.merge(gh, fetch_url=twin, push_url=twin)
        self.assertEqual(gh.calls, [])                   # rien n'a été lu
        self.assertEqual(before, _git(twin, "rev-parse", "main").lower())
        self.assertEqual(self.tip(), self.base)          # rien n'a bougé non plus

    def test_a_local_origin_with_a_github_slug_is_refused_before_any_read(self):
        """Le cas inverse du témoin R1 (cx3) : une PR de B, protégée, et les
        remotes de A — refus avant gh, avant la résolution radar et avant
        toute admission ou écriture."""
        gh = self.gh()
        protected_b = radar.Project(name="b", repo=self.repo, github="b/repo",
                                    protected=("main",))
        with mock.patch.object(merge_pr.merge_queue, "radar_project",
                               return_value=protected_b) as resolved, \
                mock.patch.object(merge_pr.merge_queue, "readiness",
                                  side_effect=AssertionError("admission reached")):
            with self.assertRaisesRegex(merge_pr.MergePrError, "not the same repository"):
                self.merge(gh, slug="b/repo")
        self.assertEqual(gh.calls, [])
        self.assertEqual(resolved.call_count, 0)
        self.assertEqual(self.tip(), self.base)

    def test_a_pr_of_another_repository_is_refused(self):
        _git(self.repo, "remote", "set-url", "origin", "https://github.com/a/repo.git")
        with self.assertRaisesRegex(merge_pr.MergePrError, "not the same repository"):
            self.merge(self.gh(), slug="b/repo",
                       fetch_url="https://github.com/a/repo.git",
                       push_url="git@github.com:a/repo.git")

    def test_a_checkout_without_a_readable_origin_is_refused(self):
        _git(self.repo, "remote", "remove", "origin")
        with self.assertRaisesRegex(merge_pr.MergePrError, "cannot verify"):
            self.merge(self.gh())

    def test_an_unverifiable_remote_is_refused(self):
        with self.assertRaisesRegex(merge_pr.MergePrError, "cannot verify"):
            self.merge(self.gh(), fetch_url="somewhere/else")

    def test_the_same_repository_under_another_form_is_accepted(self):
        out = self.merge(self.gh(), dry_run=True, fetch_url=self.origin + "/")
        self.assertEqual(out["state"], "dry-run", out)


class MergeTest(_Base):
    def test_merge_pushes_a_two_parent_commit_at_the_frozen_tree(self):
        gh = self.gh(later=lambda: view(
            state="MERGED", headRefOid=self.head,
            mergeCommit={"oid": self.tip()}))
        out = self.merge(gh)
        self.assertEqual(out["state"], "merged", out)
        tip = self.tip()
        self.assertEqual(tip, out["merge"])
        self.assertEqual(_git(self.origin, "rev-parse", "main^1").lower(), self.base)
        self.assertEqual(_git(self.origin, "rev-parse", "main^2").lower(), self.head)
        self.assertEqual(_git(self.origin, "rev-parse", "main^{tree}").lower(),
                         out["frozen_tree"])
        self.assertIn("#1003/REL-11",
                      _git(self.origin, "log", "-1", "--format=%B", "main"))
        self.assertTrue(all(c[:2] == ["pr", "view"] for c in gh.calls), gh.calls)

    def test_the_evidence_names_the_fetched_target_tip(self):
        # #3314 : #3308 avait rempli `api_base` (toujours vide auparavant) avec
        # le tip rapatrié ; le nom dit maintenant ce qu'il est, et l'évidence
        # ne fait plus passer une copie de `tip` pour une lecture d'API.
        out = self.merge(self.gh(), dry_run=True)
        self.assertEqual(out["target_tip"], self.base)
        self.assertEqual(out["target_tip"], out["tip"])
        self.assertNotIn("api_base", out)

    def test_the_lot_trailer_names_the_lot(self):
        gh = self.gh()
        out = self.merge(gh, dry_run=True, lot=1003)
        self.assertIn("ameesh-work: 1003", out["message"])

    def test_a_read_back_that_stays_open_is_reported_pushed_unverified(self):
        gh = self.gh(later=lambda: view(headRefOid=self.head))
        out = self.merge(gh)
        self.assertEqual(out["state"], "pushed-unverified", out)
        self.assertTrue(out["pushed"])
        self.assertIn("check the PR and the branch by hand", out["why"])
        self.assertEqual(self.tip(), out["merge"])   # le push a bien eu lieu

    def test_the_read_back_must_name_the_pushed_commit(self):
        gh = self.gh(later=lambda: view(state="MERGED", headRefOid=self.head,
                                        mergeCommit={"oid": "b" * 40}))
        out = self.merge(gh)
        self.assertEqual(out["state"], "pushed-unverified", out)
        self.assertEqual(out["pr_merge"], "b" * 40)

    def test_an_already_merged_pr_is_verified_without_pushing(self):
        _git(self.origin, "update-ref", "refs/heads/main", self.head)
        gh = self.gh(state="MERGED", mergeCommit={"oid": self.head})
        out = self.merge(gh)
        self.assertEqual(out["state"], "already", out)
        self.assertTrue(out["content_verified"])
        self.assertEqual(self.tip(), self.head)
        self.assertEqual([c[:2] for c in gh.calls], [["pr", "view"]])

    def test_an_already_merged_pr_whose_head_is_not_in_the_target_is_unverified(self):
        gh = self.gh(state="MERGED", mergeCommit={"oid": "c" * 40})
        out = self.merge(gh)
        self.assertEqual(out["state"], "already-unverified", out)
        self.assertFalse(out["content_verified"])
        self.assertEqual(self.tip(), self.base)

    def test_an_already_merged_pr_without_a_freeze_on_its_head_is_refused(self):
        # N1 (#1003): without the lot's freeze on this head nothing is declared
        # — a wrong `--lot` does not close an unrelated lot.
        for marks, needle in (
                ([], "has no frozen commit"),
                ([{"id": 1, "kind": "frozen", "sha": "d" * 40, "at_ts": 1.0}],
                 "is frozen on")):
            with self.subTest(needle=needle):
                self.lot_marks = marks
                with self.assertRaises(merge_pr.MergePrError) as caught:
                    self.merge(self.gh(state="MERGED", mergeCommit={"oid": self.head}))
                self.assertIn(needle, str(caught.exception))
        self.assertEqual(self.tip(), self.base)

    def test_an_already_merged_pr_of_another_lot_is_refused(self):
        # the lot's branch must be the PR's one: two lots do not share a head
        # by accident.
        self.lot_branch = "lot/other"
        with self.assertRaisesRegex(merge_pr.MergePrError, "on branch"):
            self.merge(self.gh(state="MERGED", mergeCommit={"oid": self.head}))

    def test_an_already_merged_pr_on_another_target_is_refused(self):
        self.lot_target = "release/1"
        with self.assertRaisesRegex(merge_pr.MergePrError, "targets release/1"):
            self.merge(self.gh(state="MERGED", mergeCommit={"oid": self.head}))

    def test_a_target_written_refs_remotes_origin_names_the_same_branch(self):
        # #1253 (cx3): `refs/remotes/origin/main` must name `main`, like
        # `origin/main` does (merge_queue's normalization); the guard used to
        # refuse it and declare nothing.
        self.lot_target = "refs/remotes/origin/main"
        _git(self.origin, "update-ref", "refs/heads/main", self.head)
        out = self.merge(self.gh(state="MERGED", mergeCommit={"oid": self.head}))
        self.assertEqual(out["state"], "already", out)

    def test_an_already_merged_view_that_does_not_name_the_head_is_refused(self):
        with self.assertRaisesRegex(merge_pr.MergePrError, "head is"):
            self.merge(self.gh(state="MERGED", headRefOid="a" * 40,
                              mergeCommit={"oid": self.head}))

    def test_an_already_merged_pr_on_a_closed_lot_is_refused(self):
        # a closed lot is never reopened by an already-MERGED PR: the refusal
        # precedes `work.merged`, which is not called.
        self.lot_state = "closed"
        with self.assertRaisesRegex(merge_pr.MergePrError, "is closed"):
            self.merge(self.gh(state="MERGED", mergeCommit={"oid": self.head}))

    def test_a_closed_pr_is_refused(self):
        with self.assertRaises(merge_pr.MergePrError) as caught:
            self.merge(self.gh(state="CLOSED"))
        self.assertIn("not open", str(caught.exception))


class ApiMergeTest(_Base):
    """#9972 : `--via-api` fusionne par l'API atomique (commit à deux parents
    créé par `git/commits`, puis mise à jour non forcée de `git/refs`) —
    mêmes gardes, aucun push, cible liée au moment de l'écriture."""

    def api_gh(self, **kw):
        return ApiGh(self.origin, self.base, self.head, **kw)

    def merge_api(self, gh, **kw):
        kw.setdefault("push_url", None)
        return self.merge(gh, via_api=True, **kw)

    def test_the_api_merge_lands_a_two_parent_commit_without_a_push(self):
        gh = self.api_gh()
        out = self.merge_api(gh)
        self.assertEqual(out["state"], "merged", out)
        self.assertTrue(out["via_api"])
        self.assertEqual(out["mode"], "api")
        self.assertEqual(out["method"], "merge")
        self.assertFalse(out["pushed"])
        self.assertEqual(out["api_commit"], gh.commit_sha)
        self.assertEqual(out["merge"], gh.commit_sha)
        self.assertEqual(out["merged_tree"], out["frozen_tree"])
        self.assertEqual(self.tip(), gh.commit_sha)
        self.assertEqual(_git(self.origin, "rev-parse", "main^{tree}").lower(),
                         out["frozen_tree"])
        # the local merge commit built for the tree proof was never pushed
        proc = subprocess.run(["git", "-C", self.origin, "cat-file", "-e",
                               out["local_merge"]], capture_output=True, env=git_env())
        self.assertNotEqual(proc.returncode, 0, "the local merge commit reached the origin")
        commit_call, ref_call = gh.api_calls
        self.assertEqual(commit_call["method"], "POST")
        self.assertTrue(commit_call["path"].endswith("/git/commits"))
        self.assertEqual(commit_call["payload"]["tree"], out["frozen_tree"])
        self.assertEqual(commit_call["payload"]["parents"], [self.base, self.head])
        self.assertEqual(ref_call["method"], "PATCH")
        self.assertTrue(ref_call["path"].endswith("/git/refs/heads/main"))
        # the single visible write is unforced: GitHub's fast-forward check is
        # the compare-and-swap (#9972, B cx2)
        self.assertEqual(ref_call["payload"], {"sha": gh.commit_sha, "force": False})

    def test_the_api_path_refuses_a_merge_method_it_cannot_reproduce(self):
        project = radar.Project(name="p", repo=self.repo, github="o/r",
                                merge_method="squash")
        gh = self.api_gh()
        with self.assertRaisesRegex(merge_pr.MergePrError, "two-parent|squash"):
            self.merge_api(gh, project=project)
        self.assertEqual(gh.api_calls, [])
        self.assertEqual(self.tip(), self.base)

    def test_a_dry_run_never_calls_the_api(self):
        gh = self.api_gh()
        out = self.merge_api(gh, dry_run=True)
        self.assertEqual(out["state"], "dry-run", out)
        self.assertEqual(out["mode"], "api")
        self.assertIn("not called", out["api_merge"])
        self.assertEqual(gh.api_calls, [])
        self.assertEqual(self.tip(), self.base)

    def test_the_api_path_replays_the_fresh_guard_before_the_call(self):
        gh = self.api_gh(fresh=view(headRefOid="b" * 40))
        with self.assertRaisesRegex(merge_pr.MergePrError, "head moved"):
            self.merge_api(gh)
        self.assertEqual(gh.api_calls, [])
        self.assertEqual(self.tip(), self.base)

    def test_the_api_path_replays_the_admission(self):
        self.lot_marks = [{"id": 1, "kind": "frozen", "sha": self.head, "at_ts": 1.0}]
        gh = self.api_gh()
        with self.assertRaisesRegex(merge_pr.MergePrError, "no review verdict ok"):
            self.merge_api(gh)
        self.assertEqual(gh.api_calls, [])
        self.assertEqual(self.tip(), self.base)

    def test_a_token_without_the_workflow_scope_refuses_and_writes_nothing(self):
        gh = self.api_gh(
            merge_error="refusing to allow a Personal Access Token to create or update "
                        "workflow files")
        with self.assertRaisesRegex(merge_pr.MergePrError, "workflow.*scope"):
            self.merge_api(gh)
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(len(gh.api_calls), 1)
        self.assertEqual(gh.api_calls[0]["method"], "POST")

    def test_a_ref_update_refusal_writes_nothing_and_names_the_scope(self):
        gh = self.api_gh(
            patch_error="refusing to allow a Personal Access Token to create or update "
                        "workflow files (HTTP 422)")
        with self.assertRaisesRegex(merge_pr.MergePrError, "workflow.*scope"):
            self.merge_api(gh)
        self.assertFalse(gh.landed)
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(len(gh.api_calls), 2)

    def test_a_target_moving_before_the_ref_update_is_refused_atomically(self):
        """Le B de cx2 (#9972) : la cible avance entre la dernière lecture et
        l'écriture ; la mise à jour non forcée de la réf est refusée par l'API
        au moment même de l'écriture, aucun arbre hors gel n'atterrit."""
        gh = self.api_gh(move_before_patch=True)
        with self.assertRaisesRegex(merge_pr.MergePrError, "not a fast-forward|moved"):
            self.merge_api(gh)
        self.assertFalse(gh.landed)
        self.assertNotEqual(gh.moved_tip, self.base, "the target did not move")
        self.assertEqual(self.tip(), gh.moved_tip, "the merge commit reached the target")
        self.assertEqual(gh.api_calls[-1]["method"], "PATCH")
        self.assertFalse(gh.api_calls[-1]["payload"]["force"])

    def test_a_target_moved_right_after_the_landing_is_unverified(self):
        gh = self.api_gh(move_after_patch=True)
        out = self.merge_api(gh)
        self.assertEqual(out["state"], "merged-unverified", out)
        self.assertIn("did not take this merge", out["why"])
        self.assertNotEqual(self.tip(), gh.commit_sha)

    def test_the_api_path_refuses_a_push_url(self):
        with self.assertRaisesRegex(merge_pr.MergePrError, "pushes nothing"):
            self.merge_api(self.api_gh(), push_url=self.origin)
        self.assertEqual(self.tip(), self.base)

    def test_an_api_merge_of_a_non_workflow_pr_is_refused_before_the_call(self):
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "checkout", "-q", "-b", "lot/7-code")
        _write(self.repo, "src/app.py", "print('code only')\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "code only")
        head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-q", "origin", "lot/7-code")
        _git(self.origin, "update-ref", "refs/pull/7/head", head)
        self.head, self.lot_branch = head, "lot/7-code"
        self.ready_marks(head)
        gh = self.api_gh(first=view(headRefName="lot/7-code", headRefOid=head))
        with self.assertRaisesRegex(merge_pr.MergePrError, "does not touch"):
            self.merge_api(gh)
        self.assertEqual(gh.api_calls, [])
        self.assertEqual(self.tip(), self.base)


class AdmissionGuardTest(_Base):
    """#1003 B1 : l'admission de la file (`readiness`) est rejouée telle quelle
    — lot gelé, verdict `ok` sur la tête, cible protégée, cible du lot,
    `ci_required` — et rien n'est écrit quand elle refuse."""

    def test_the_lot_is_required(self):
        with self.assertRaisesRegex(merge_pr.MergePrError, "lot is required"):
            self.merge(self.gh(), lot=None)

    def test_no_verdict_on_the_freeze_is_refused(self):
        self.lot_marks = [{"id": 1, "kind": "frozen", "sha": self.head, "at_ts": 1.0}]
        with self.assertRaisesRegex(merge_pr.MergePrError, "no review verdict ok"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)

    def test_a_blocked_verdict_is_refused(self):
        # #1630 : le témoin vise le blocage lui-même — le préfixe commun
        # « no review verdict ok » passerait aussi sur un simple manque d'avis.
        self.ready_marks(verdict="blocked")
        with self.assertRaisesRegex(merge_pr.MergePrError,
                                    r"blocked verdict\(s\) not lifted: rev1"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)

    def test_a_verdict_on_another_commit_is_refused(self):
        self.ready_marks(sha=self.base)
        with self.assertRaisesRegex(merge_pr.MergePrError, "no review verdict ok"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)

    def test_a_branch_that_moved_after_the_freeze_is_refused(self):
        _write(self.repo, "src/more.py", "x\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "after freeze")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-q", "origin", self.lot_branch)
        _git(self.origin, "update-ref", "refs/pull/7/head", self.head)
        with self.assertRaisesRegex(merge_pr.MergePrError, "not at its freeze"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)

    def test_a_protected_target_is_refused(self):
        project = radar.Project(name="p", repo=self.repo, github="o/r",
                                protected=("main",))
        with self.assertRaisesRegex(merge_pr.MergePrError, "protected target"):
            self.merge(self.gh(), project=project)
        self.assertEqual(self.tip(), self.base)

    def test_a_target_the_lot_is_not_queued_for_is_refused(self):
        # #2278 : la cible visée doit exister pour que l'admission passe ;
        # c'est ensuite le garde « queued for » qui refuse le lot.
        _git(self.repo, "push", "-q", "origin", "main:develop")
        self.lot_target = "develop"
        with self.assertRaisesRegex(merge_pr.MergePrError, "queued for"):
            self.merge(self.gh())
        self.assertEqual(self.tip(), self.base)

    def test_ci_required_red_on_the_frozen_commit_is_refused(self):
        project = radar.Project(name="p", repo=self.repo, github="o/r", ci_required=True)
        red = {"runs": 1, "green": False, "pending": [], "failed": ["tests"]}
        with mock.patch.object(merge_pr.radar, "commit_ci", return_value=red):
            with self.assertRaisesRegex(merge_pr.MergePrError, "is red"):
                self.merge(self.gh(), project=project)
        self.assertEqual(self.tip(), self.base)


class FreshGuardTest(_Base):
    """#1003 B2 : la garde fraîche juste avant l'écriture — toute mutation
    depuis la construction du commit de fusion arrête sans pousser."""

    def test_a_head_that_moves_after_the_merge_commit_is_refused_before_the_push(self):
        gh = self.gh(fresh=view(headRefOid="b" * 40))
        with self.assertRaisesRegex(merge_pr.MergePrError, "head moved"):
            self.merge(gh)
        self.assertEqual(self.tip(), self.base)

    def test_a_check_that_turns_red_is_refused_before_the_push(self):
        fresh = view(headRefOid=self.head, statusCheckRollup=[
            {"__typename": "CheckRun", "name": "tests", "status": "COMPLETED",
             "conclusion": "FAILURE"}])
        with self.assertRaisesRegex(merge_pr.MergePrError, "not all concluded and green"):
            self.merge(self.gh(fresh=fresh))
        self.assertEqual(self.tip(), self.base)

    def test_a_pr_closed_after_the_merge_commit_is_refused_before_the_push(self):
        with self.assertRaisesRegex(merge_pr.MergePrError, "not open"):
            self.merge(self.gh(fresh=view(state="CLOSED")))
        self.assertEqual(self.tip(), self.base)

    def test_a_verdict_withdrawn_after_the_merge_commit_is_refused_before_the_push(self):
        gh = self.gh()
        original = merge_pr.message

        def side_effect(*a, **kw):
            self.ready_marks(verdict="blocked")
            return original(*a, **kw)

        with mock.patch.object(merge_pr, "message", side_effect=side_effect):
            with self.assertRaisesRegex(merge_pr.MergePrError,
                                        r"blocked verdict\(s\) not lifted: rev1"):
                self.merge(gh)
        self.assertEqual(self.tip(), self.base)


class RunTest(unittest.TestCase):
    """La ligne de commande : constat, enregistrement du lot, codes de sortie."""

    def args(self, **over):
        import argparse
        data = dict(repo="o/r", fetch_url="", push_url="git@github.com:o/r.git",
                    target=None, pr=7, head="a" * 40, dry_run=False, lot=1003, json=True,
                    exception="", reason="", actor="impl-03", via_api=False)
        data.update(over)
        return argparse.Namespace(**data)

    def run_with(self, out, args=None, db=None, **patches):
        import contextlib
        import io
        args = args or self.args()
        buf = io.StringIO()
        with mock.patch.object(merge_pr, "direct_merge", return_value=dict(out)), \
             mock.patch.object(merge_pr.plan_git, "_out", return_value=""), \
             mock.patch.object(merge_pr.migrations, "origin_repo", return_value="o/r"), \
             contextlib.redirect_stdout(buf):
            code = merge_pr.run(None, db, args)
        return code, buf.getvalue()

    def test_a_verified_merge_is_declared_on_the_lot(self):
        out = {"state": "merged", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tree": "c" * 40, "frozen_tree": "c" * 40, "target": "main",
               "tip": "d" * 40}
        with mock.patch.object(merge_pr.work, "close_merged",
                               return_value={"result": "merged"}) as recorded:
            code, text = self.run_with(out, args=self.args(lot=1003, json=False))
        self.assertEqual(code, 0)
        self.assertIn("declared merged", text)
        self.assertEqual(recorded.call_args.kwargs["sha"], "b" * 40)
        self.assertEqual(recorded.call_args.kwargs["actor"], "impl-03")

    def test_a_lot_that_cannot_be_declared_does_not_undo_the_merge(self):
        out = {"state": "merged", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tree": "c" * 40, "frozen_tree": "c" * 40, "target": "main",
               "tip": "d" * 40}
        patcher = mock.patch.object(merge_pr.work, "close_merged",
                                    side_effect=RuntimeError("lot closed"))
        patcher.start()
        self.addCleanup(patcher.stop)
        code, text = self.run_with(out, args=self.args(lot=1003, json=False))
        self.assertEqual(code, 0)
        self.assertIn("WARNING lot not declared", text)

    def test_a_lot_refused_or_refrozen_by_the_recorder_keeps_the_merge(self):
        # #1400 (complément #1292) : un constat `refused` ou `refrozen` de
        # close_merged ne défait pas la fusion ; `recorded` reste absent et
        # `record_warning` porte le détail, sans code d'erreur.
        out = {"state": "merged", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tree": "c" * 40, "frozen_tree": "c" * 40, "target": "main",
               "tip": "d" * 40}
        details = {
            "refused": "lot pinned to workflow wf: transitions go through process_registry",
            "refrozen": "new freeze declared in the meantime: not closed, review again",
        }
        for result, detail in details.items():
            with self.subTest(result=result):
                with mock.patch.object(merge_pr.work, "close_merged",
                                       return_value={"result": result, "detail": detail,
                                                     "item": {"id": 1003, "state": "qa"}}):
                    code, text = self.run_with(out, args=self.args(lot=1003, json=True))
                self.assertEqual(code, 0)
                data = json.loads(text)
                self.assertEqual(data["state"], "merged")   # la fusion est un fait
                self.assertNotIn("recorded", data)
                self.assertIn(detail, data["record_warning"])
                # le constat humain dit la fusion et l'avertissement, pas un échec
                with mock.patch.object(merge_pr.work, "close_merged",
                                       return_value={"result": result, "detail": detail,
                                                     "item": {"id": 1003, "state": "qa"}}):
                    code, text = self.run_with(out, args=self.args(lot=1003, json=False))
                self.assertEqual(code, 0)
                self.assertIn("PR #7 merged", text)
                self.assertIn("WARNING lot not declared", text)
                self.assertIn(detail, text)

    def test_an_unknown_actor_declares_nothing(self):
        # N2 (#1253): the merged milestone is never attributed to
        # UNKNOWN_ACTOR — the merge is a fact that is kept, the declaration is
        # skipped and the warning names the fix.
        out = {"state": "merged", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tree": "c" * 40, "frozen_tree": "c" * 40, "target": "main",
               "tip": "d" * 40}
        for actor in ("", work.UNKNOWN_ACTOR):
            with self.subTest(actor=actor):
                # #2094: intercept the function the #1286 path really records
                # with, `work.close_merged` — mocking `work.merged` left
                # `assert_not_called` trivially true.
                with mock.patch.object(merge_pr.work, "close_merged") as recorded:
                    code, text = self.run_with(out, args=self.args(actor=actor, json=False))
                self.assertEqual(code, 0)
                recorded.assert_not_called()
                self.assertIn("WARNING lot not declared", text)
                self.assertIn("unknown actor", text)

    def test_an_already_merged_pr_is_declared_on_its_lot(self):
        out = {"state": "already", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tip": "d" * 40, "target": "main"}
        with mock.patch.object(merge_pr.work, "close_merged",
                               return_value={"result": "merged"}) as recorded:
            code, _ = self.run_with(out, args=self.args(lot=1003, json=True))
        self.assertEqual(code, 0)
        self.assertEqual(recorded.call_args.kwargs["sha"], "b" * 40)

    def test_dry_run_declares_nothing_even_on_an_already_merged_pr(self):
        # N1 (#1003): `--dry-run` never declares, `already` included.
        out = {"state": "already", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tip": "d" * 40, "target": "main"}
        with mock.patch.object(merge_pr.work, "close_merged") as recorded:
            code, _ = self.run_with(out, args=self.args(dry_run=True, json=True))
        self.assertEqual(code, 0)
        recorded.assert_not_called()

    def test_verified_remote_merge_records_without_a_local_commit_or_issue(self):
        # #1286: direct_merge removed its scratch clone. Neither an issue_ref
        # nor the merge object in the caller's checkout is needed to record
        # the result it already proved. Exercise the real close_merged path.
        from types import SimpleNamespace
        item = {"id": 1003, "state": "qa", "app": "ameesh",
                "title": "reviewed workflow", "issue_ref": None}
        done = dict(item, state="merged")
        store_close = mock.Mock(return_value=done)
        # #3022 : la garde de porte de production lit la marque du lot sous
        # son verrou de ligne ; un lot sans marque ne lit rien d'autre.
        store = SimpleNamespace(
            work=SimpleNamespace(close_merged=store_close,
                                 lock=mock.Mock(return_value=item)),
            progress=SimpleNamespace(lot_hold_events=mock.Mock(return_value=[])))
        # Current main closes the lot and wakes its dependents in one
        # transaction. Keep those unrelated DB ports explicit in this unit
        # witness; close_merged itself still runs, without any Git proof.
        database = mock.MagicMock()
        from ameesh import work_dependencies
        for state in ("merged", "already"):
            with self.subTest(state=state):
                store_close.reset_mock()
                out = {"state": state, "pr": 7, "merge": "b" * 40,
                       "frozen": "a" * 40, "tree": "c" * 40,
                       "frozen_tree": "c" * 40, "target": "main", "tip": "d" * 40}
                with mock.patch.object(work, "get", return_value=item), \
                     mock.patch.object(work.storage, "of", return_value=store), \
                     mock.patch.object(work_dependencies, "lock"), \
                     mock.patch.object(work, "_notify_released"):
                    code, text = self.run_with(out, db=database)
                self.assertEqual(code, 0)
                self.assertNotIn("record_warning", text)
                self.assertEqual(json.loads(text)["recorded"]["result"], "merged")
                self.assertEqual(store_close.call_args.kwargs["sha"], "b" * 40)
                self.assertEqual(store_close.call_args.kwargs["pr_ref"], "o/r#7")
                self.assertIn("merge seen by merge-pr", store_close.call_args.kwargs["note"])

    def test_exit_codes_name_the_uncertainty(self):
        for state, expected in (("pushed-unverified", 2), ("merged-unverified", 2),
                                ("already-unverified", 1)):
            with self.subTest(state=state):
                code, _ = self.run_with({"state": state, "pr": 7, "merge": "b" * 40,
                                         "frozen": "a" * 40, "tip": "d" * 40,
                                         "target": "main", "why": "x"})
                self.assertEqual(code, expected)

    def test_via_api_asks_direct_merge_for_the_api_path_without_a_push_url(self):
        # #9972 : la ligne de commande ne fabrique pas de remote de push ;
        # `direct_merge` reçoit via_api=True et push_url=None.
        out = {"state": "merged", "pr": 7, "merge": "b" * 40, "frozen": "a" * 40,
               "tree": "c" * 40, "frozen_tree": "c" * 40, "target": "main",
               "tip": "d" * 40, "via_api": True, "mode": "api", "method": "merge"}
        import contextlib
        import io
        with mock.patch.object(merge_pr, "direct_merge", return_value=dict(out)) as called, \
                mock.patch.object(merge_pr.plan_git, "_out", return_value=""), \
                mock.patch.object(merge_pr.migrations, "origin_repo", return_value="o/r"), \
                mock.patch.object(merge_pr.work, "close_merged",
                                  return_value={"result": "merged"}), \
                contextlib.redirect_stdout(io.StringIO()):
            code = merge_pr.run(None, None, self.args(via_api=True, push_url=""))
        self.assertEqual(code, 0)
        self.assertTrue(called.call_args.kwargs["via_api"])
        self.assertIsNone(called.call_args.kwargs["push_url"])

    def test_via_api_refuses_a_push_url(self):
        import contextlib
        import io
        err = io.StringIO()
        with mock.patch.object(merge_pr, "direct_merge") as called, \
                contextlib.redirect_stderr(err):
            code = merge_pr.run(None, None, self.args(via_api=True))
        self.assertEqual(code, 1)
        self.assertIn("pushes nothing", err.getvalue())
        called.assert_not_called()

    def test_a_refusal_exits_one(self):
        patcher = mock.patch.object(merge_pr, "direct_merge",
                                    side_effect=merge_pr.MergePrError("refusé"))
        patcher.start()
        self.addCleanup(patcher.stop)
        import contextlib
        import io
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            code = merge_pr.run(None, None, self.args())
        self.assertEqual(code, 1)
        self.assertIn("refusé", err.getvalue())

    def test_the_operator_command_refuses_a_local_transport(self):
        """La voie opérateur ne fusionne qu'une PR GitHub : un chemin local
        est refusé avant tout appel, `direct_merge` n'est pas atteint."""
        import contextlib
        import io
        for repo, needle in ((os.getcwd(), "local transport"),
                             ("not-a-repo", "cannot verify")):
            with self.subTest(repo=repo):
                called = []
                err = io.StringIO()
                with mock.patch.object(merge_pr, "direct_merge",
                                       side_effect=lambda *a, **kw: called.append(a)), \
                        contextlib.redirect_stderr(err):
                    code = merge_pr.run(None, None, self.args(repo=repo))
                self.assertEqual(code, 1)
                self.assertEqual(called, [])
                self.assertIn(needle, err.getvalue())

    def test_credentials_are_never_printed(self):
        self.assertEqual(merge_pr._redact("https://user:tok3n@github.com/o/r.git"),
                         "https://***@github.com/o/r.git")
        self.assertEqual(merge_pr._redact("git@github.com:o/r.git"),
                         "git@github.com:o/r.git")

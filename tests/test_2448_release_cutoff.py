# SPDX-License-Identifier: AGPL-3.0-only
"""#2448: release at the compiled canon cutoffs, without an agent.

The Git fixture is a real bare origin and a real clone; CI and GitHub are
explicit fakes, and the staging script only writes an attestation under a
temporary HOME. No network, no host, no database.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest

from ameesh import platform
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from ameesh import config, registry, release_cutoff
from tests import canon_staging

FEDERATION = """federation: "0.1"
id: manaty
review_policies:
  risk_classes:
    default: normal
    projects:
      ameesh:
        default: light
        rules:
          - paths: ["src/ameesh/migrations/**", "**/*.sql"]
            class: sensitive
  train_reviews:
    schema: ameesh-train-reviews-policy/1
    projects:
      ameesh:
        rules:
          - paths: ["src/ameesh/migrations/**", "**/*.sql"]
            reviews: 2
"""

MECHANICS = """schema: ameesh-mechanics/1
timezone: Europe/Paris
cutoffs: ["11:00", "23:00"]
build:
  max_in_build: 2
ci:
  packet: full
  incident_label: ci-full
  environment_red: does_not_block
  faulty_lot: removed_without_new_review
reviews:
  families: [claude, codex, deepseek]
  exclude_author_family: true
  distinct_families: true
merge:
  named_fire: false
  repeat_freeze: false
  on_green_packet: true
  post_merge_red: forward_or_revert
projects: {}
"""

STAGING = """#!/usr/bin/env bash
set -euo pipefail
for a in "$@"; do last="$a"; done
root="$(cd "$(dirname "$0")/../.." && pwd)"
git -C "$root" merge-base --is-ancestor "$last" origin/main
mkdir -p "$HOME/.local/state/ameesh/mise-a-jour"
python3 - "$last" <<'EOF'
import json, os, sys
sha = sys.argv[1]
path = os.path.expanduser("~/.local/state/ameesh/mise-a-jour/actif-%s.json" % sha[:12])
json.dump({"sha": sha, "hotes": {name: {"actif": sha} for name in
          ("ameesh-agents-1", "ameesh-agents-2", "ameesh-agents-3", "manaty-mesh-1",
           "pc-smichea")}},
          open(path, "w"))
EOF
echo "staged $last"
"""

MANIFEST = """# Paquet integration/paquet-h-test — composition

## Composition (2 unités)

| unité | lot(s) | source | commit | note |
|---|---|---|---|---|
| 1 | #2000 | `aaaa` | `bbbb` | ok |
| 2 | #2002, #2003 | `cccc` | `dddd` | stacked |

## Écartés (ce véhicule)

| lot | motif |
|---|---|
| #2001 | avis manquant |
| #2212 | déjà `merged` |
| #2004 | lot bien composé, non retiré |
"""


def _paris(hour: int, minute: int = 0, day: int = 18) -> float:
    return datetime(2026, 10, day, hour, minute, tzinfo=ZoneInfo("Europe/Paris")).timestamp()


class FakeGh:
    calls: list = []

    def __init__(self, *args, **kwargs):
        pass

    def run(self, argv, stdin=None):
        FakeGh.calls.append(argv)
        if argv[:2] == ["release", "view"]:
            return 1, "", "not found"
        return 0, "", ""


class ReleaseFixtureMixin:
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-2448-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_DATE": "2026-10-18T10:00:00+0200",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.origin = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.clone = self.root / "clone"
        self.canon = self.root / "canon"
        for folder in (self.seed, self.canon):
            folder.mkdir()
        self.git(self.root, "init", "--bare", "-q", str(self.origin))
        self.git(self.seed, "init", "-q", "-b", "main")
        self.write("pyproject.toml", '[project]\nname = "x"\nversion = "1.11.7"\n')
        (self.seed / "docs/versions").mkdir(parents=True)
        (self.seed / "docs/versions/1.11.7.md").write_text("old\n")
        (self.seed / "deploy/mise-a-jour").mkdir(parents=True)
        # The fixture changes HOME: a python3 shim (mise, pyenv) would then
        # resolve a different installation or wait for a network download.
        # Run the test interpreter, as the parent process already does.
        (self.seed / "deploy/mise-a-jour/staging.sh").write_text(
            STAGING.replace("\npython3 -", "\n%s -" % shlex.quote(sys.executable)))
        (self.seed / "scripts").mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/version-level.py",
                        self.seed / "scripts/version-level.py")
        os.chmod(self.seed / "deploy/mise-a-jour/staging.sh", 0o755)
        self.commit("base")
        self.git(self.seed, "tag", "-a", "v1.11.7", "-m", "ameesh 1.11.7")
        self.git(self.seed, "remote", "add", "origin", str(self.origin))
        self.git(self.seed, "push", "-q", "origin", "main", "--tags")
        self.git(self.seed, "checkout", "-qb", "integration/paquet-h-test")
        (self.seed / "reviews").mkdir()
        (self.seed / "reviews/integration-paquet-h-test.md").write_text(MANIFEST)
        (self.seed / "change.txt").write_text("new\n")
        self.commit("paquet")
        self.git(self.seed, "push", "-q", "origin", "integration/paquet-h-test")
        self.git(self.seed, "checkout", "-q", "main")
        self.git(self.seed, "merge", "--no-ff", "-q", "integration/paquet-h-test",
                 "-m", "Merge pull request #100 from manaty/integration/paquet-h-test\n\n"
                       "Paquet h-test — 2 unités (#2000, #2002)")
        self.head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")
        (self.canon / "processus").mkdir()
        (self.canon / "processus/mecanique.yaml").write_text(MECHANICS)
        (self.canon / "federation.yaml").write_text(FEDERATION)
        self.git(self.canon, "init", "-q")
        self.canon_commit = self.commit("canon", repo=self.canon)
        self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.root, "clone", "-q", str(self.origin), str(self.clone))
        fake_canon = types.SimpleNamespace(
            sources=[types.SimpleNamespace(
                mode="git", repo=str(self.canon), commit=self.canon_commit)],
            hosts=canon_staging.host_cards())
        self.load_canon = mock.patch.object(
            release_cutoff.canon_mod, "load_configured", return_value=[fake_canon])
        self.load_canon.start()
        self.addCleanup(self.load_canon.stop)
        self.project = release_cutoff.ProjectRelease(
            name="ameesh", repo=str(self.clone), target="main", report="smichea",
            github="manaty/ameesh")
        self.cfg = config.Config(
            host="pc-smichea", humans="smichea", state_dir=str(self.state),
            canon=str(self.canon), canon_ref="HEAD",
            release={"host": "pc-smichea",
                     "projects": {"ameesh": {"repo": str(self.clone), "target": "main",
                                             "github": "manaty/ameesh"}}})
        # #7662 : la coupure lit la séquence staging du canon, jamais un nom
        # d'hôte codé dans le cœur.
        self.project = release_cutoff.with_staging_topology(self.cfg, self.project)
        FakeGh.calls = []
        self.gh = mock.patch.object(release_cutoff.plan_github, "Gh", FakeGh)
        self.gh.start()
        self.addCleanup(self.gh.stop)

    def git(self, repo, *args):
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              text=True)
        if proc.returncode:
            raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr))
        return proc.stdout.strip()

    def commit(self, message, repo=None):
        repo = self.seed if repo is None else repo
        self.git(repo, "add", "-A")
        self.git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-qm", message)
        return self.git(repo, "rev-parse", "HEAD")

    def write(self, path, text):
        target = self.seed / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def execute(self, *, now=None, ci=True, green=None, force=False):
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": ci}), \
             mock.patch.object(release_cutoff, "last_green",
                               return_value=green or self.head):
            return release_cutoff.execute(self.cfg, None, self.project,
                                          now=now or _paris(11, 5), force=force)

class ReleaseFixture(ReleaseFixtureMixin, unittest.TestCase):

    def test_roadmap_added_in_release_commit_without_private_titles(self):
        self.write('site/docs/roadmap.md', '## Generated release entries\n\n<!-- generated releases: begin -->\n<!-- generated releases: end -->\n\n## In progress\nmanual\n')
        self.head = self.commit('roadmap block')
        self.git(self.seed, 'push', '-q', 'origin', 'main')
        report = self.execute()
        self.assertEqual(report['result'], 'released', report)
        page = self.git(self.clone, 'show', 'origin/main:site/docs/roadmap.md')
        self.assertIn('- **v1.11.8** (2026-10-18): +3 internal lots.', page)
        self.assertIn('## In progress\nmanual', page)
        notes = self.git(self.clone, 'show', 'origin/main:docs/versions/1.11.8.md')
        self.assertIn('[Roadmap]', notes)


    def test_release_tags_green_head_generates_notes_and_runs_staging(self):
        report = self.execute()
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(report["version"], "1.11.8")
        self.assertEqual(report["tag"], "v1.11.8")
        release_sha = report["release_sha"]
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"), release_sha)
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"), release_sha)
        self.assertEqual(release_cutoff.remote_tag(self.clone, "origin", "v1.11.8"),
                         release_sha)
        notes = self.git(self.clone, "show", "origin/main:docs/versions/1.11.8.md")
        self.assertIn("#2000", notes)
        self.assertIn("#2002", notes)
        self.assertIn("#2003", notes)
        self.assertIn("#2001", notes)
        self.assertNotIn("#2212", notes)
        self.assertNotIn("#2004", notes)
        self.assertEqual(report["staging"]["exit"], 0)
        attestation = self.home / ".local/state/ameesh/mise-a-jour" / (
            "actif-%s.json" % release_sha[:12])
        self.assertTrue(attestation.exists(), report)
        self.assertTrue(Path(report["report_path"]).exists())
        state = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertEqual(state["last_result"], "released")
        self.assertEqual(state["last_cutoff"], _paris(11))
        self.assertTrue(any(call[:2] == ["release", "create"] for call in FakeGh.calls))

    def test_second_tick_is_already_recorded(self):
        first = self.execute()
        second = self.execute(now=_paris(11, 6))
        self.assertEqual(first["result"], "released")
        self.assertEqual(second["result"], "already-recorded")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         first["release_sha"])

    def test_reported_poste_attestation_is_complete_but_reruns_staging(self):
        """#3848 : trois VM + poste reporte = attestation complete, et une
        release ne relance le staging que sur le poste revenu, pour qu'il
        rattrape le commit actif (relecture dev1, #3853)."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        folder = self.home / ".local/state/ameesh/mise-a-jour"
        folder.mkdir(parents=True)
        path = folder / ("actif-%s.json" % sha[:12])
        data = {"sha": sha, "date": "2026-10-18T09:00:00Z",
                "hotes": {hote: {"actif": sha} for hote in canon_staging.VMS},
                "reportes": {canon_staging.WORKSTATION: {
                    "raison": "poste absent", "mise_a_jour": "a son retour"}}}
        path.write_text(json.dumps(data))
        self.assertEqual(release_cutoff.read_attestation(
            sha, topology=canon_staging.topology())["reportes"],
                         data["reportes"])
        # depuis une VM, le poste serait encore reporte : pas de relance a vide
        with mock.patch.dict(os.environ, {"HOTE_LOCAL": "ameesh-agents-1"}), \
                mock.patch.object(release_cutoff, "run_staging") as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [], self.cfg.state_dir)
        stage.assert_not_called()
        self.assertEqual(out["skipped"], "already attested")
        # le poste revenu (la sequence tourne sur lui) : relance pour le rattraper
        with mock.patch.dict(os.environ, {"HOTE_LOCAL": "pc-smichea"}), \
                mock.patch.object(release_cutoff, "run_staging",
                                  return_value={"exit": 0}) as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [], self.cfg.state_dir)
        stage.assert_called_once()
        self.assertEqual(out["exit"], 0)
        # les quatre hotes prouves : plus de relance
        data["hotes"]["pc-smichea"] = {"actif": sha}
        data.pop("reportes")
        path.write_text(json.dumps(data))
        with mock.patch.object(release_cutoff, "run_staging") as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [], self.cfg.state_dir)
        stage.assert_not_called()
        self.assertEqual(out["skipped"], "already attested")

    def test_shared_attestation_is_read_and_materialised(self):
        """#3981 : une sequence lancee d'une VM ecrit sa preuve dans le journal
        du mesh ; le poste la relit sans ssh et la materialise pour ses
        lecteurs locaux (`staging_pending`, chemin du rapport)."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        data = {"sha": sha, "date": "2026-10-18T09:00:00Z",
                "hotes": {hote: {"actif": sha} for hote in canon_staging.VMS},
                "reportes": {canon_staging.WORKSTATION: {
                    "raison": "poste absent", "mise_a_jour": "a son retour"}}}

        class FakeDb:
            def __init__(self, rows):
                self.rows = rows
                self.sql = ""
                self.params = ()

            def query(self, sql, params):
                self.sql, self.params = sql, params
                return self.rows

        db = FakeDb([{"data": data}])
        path = Path(release_cutoff.attestation_path(sha))
        self.assertFalse(path.exists())
        self.assertEqual(release_cutoff.read_attestation(
            sha, db, canon_staging.topology())["reportes"], data["reportes"])
        self.assertIn("ameesh_staging_attestations", db.sql)
        self.assertEqual(db.params[0], release_cutoff.STAGING_EVENT)
        self.assertEqual(db.params[2], "staging:%s" % sha)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["sha"], sha)
        # sur une VM, la preuve partagee suffit : le poste serait encore
        # reporte, aucune relance a vide
        path.unlink()
        with mock.patch.dict(os.environ, {"HOTE_LOCAL": "ameesh-agents-1"}), \
                mock.patch.object(release_cutoff, "run_staging") as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [],
                                               self.cfg.state_dir, db=db)
        stage.assert_not_called()
        self.assertEqual(out["skipped"], "already attested")
        # sur le poste, la sequence rattrape le poste au meme commit
        path.unlink()
        with mock.patch.dict(os.environ, {"HOTE_LOCAL": "pc-smichea"}), \
                mock.patch.object(release_cutoff, "run_staging",
                                  return_value={"exit": 0}) as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [],
                                               self.cfg.state_dir, db=db)
        stage.assert_called_once()
        self.assertEqual(out["exit"], 0)

    def test_shared_attestation_invalid_or_older_never_wins(self):
        """#3981 : la preuve locale complete prime sur une preuve partagee
        moins complete ; une preuve partagee invalide est ignoree."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        folder = Path(release_cutoff.attestation_path(sha)).parent
        folder.mkdir(parents=True, exist_ok=True)
        local = {"sha": sha, "date": "2026-10-18T10:00:00Z",
                 "hotes": {hote: {"actif": sha} for hote in canon_staging.HOSTS}}
        Path(release_cutoff.attestation_path(sha)).write_text(json.dumps(local))
        shared = {"sha": sha, "date": "2026-10-18T11:00:00Z",
                  "hotes": {hote: {"actif": sha} for hote in canon_staging.VMS},
                  "reportes": {canon_staging.WORKSTATION: {"raison": "poste absent"}}}
        with mock.patch.object(release_cutoff, "stored_attestations",
                               return_value=[shared, {"sha": "b" * 40}]):
            attestation = release_cutoff.read_attestation(
                sha, db=object(), topology=canon_staging.topology())
        self.assertNotIn("reportes", attestation)
        self.assertEqual(set(attestation["hotes"]), set(canon_staging.HOSTS))

    def test_a_reported_local_proof_does_not_mask_a_complete_shared_one(self):
        """#7662 B : seule une preuve locale sans report prime.

        Une preuve locale au poste reporte ne prouve pas toute la sequence ;
        l'evenement du meme SHA qui prouve tous les hotes gagne et remplace
        le fichier local, comme avant que la sequence vienne du canon."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        folder = self.home / ".local/state/ameesh/mise-a-jour"
        folder.mkdir(parents=True)
        path = folder / ("actif-%s.json" % sha[:12])
        local = {"sha": sha, "date": "2026-10-18T09:00:00Z",
                 "hotes": {hote: {"actif": sha} for hote in canon_staging.VMS},
                 "reportes": {canon_staging.WORKSTATION: {"raison": "poste absent"}}}
        path.write_text(json.dumps(local))
        shared = {"sha": sha, "date": "2026-10-18T10:00:00Z",
                  "hotes": {hote: {"actif": sha} for hote in canon_staging.HOSTS}}
        with mock.patch.object(release_cutoff, "stored_attestations",
                               return_value=[shared]):
            attestation = release_cutoff.read_attestation(
                sha, db=object(), topology=canon_staging.topology())
        self.assertEqual(set(attestation["hotes"]), set(canon_staging.HOSTS))
        self.assertNotIn("reportes", attestation)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), shared)

    def test_materialised_copy_names_its_shared_event(self):
        """#9845 B (dev5 on aadf902a0): the copy of a shared attestation
        carries `evenement_id`, so at the same date the activation view keeps
        that event (and its id) instead of the anonymous copy."""
        from ameesh import staging_pending
        sha = self.git(self.clone, "rev-parse", "origin/main")
        path = (self.home / ".local/state/ameesh/mise-a-jour"
                / ("actif-%s.json" % sha[:12]))
        shared = {"sha": sha, "date": "2026-10-18T10:00:00Z", "reportes": {},
                  "hotes": {hote: {"actif": sha} for hote in canon_staging.HOSTS}}
        with mock.patch.object(release_cutoff, "stored_attestations",
                               return_value=[(77, shared)]):
            attestation = release_cutoff.read_attestation(
                sha, db=object(), topology=canon_staging.topology())
            self.assertEqual(attestation, shared)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             dict(shared, evenement_id=77))
            with mock.patch("ameesh.release_cutoff.attestation_path",
                            return_value=str(path)):
                hosts = staging_pending.active_hosts(db=object())
        self.assertEqual({e.get("event_id") for e in hosts.values()}, {77})

    def test_reported_server_attestation_is_complete(self):
        """#147558 : sans acces root, le serveur peut etre reporte ; les deux
        VM d'agents restent requises et le poste prouve fait sauter la relance."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        folder = self.home / ".local/state/ameesh/mise-a-jour"
        folder.mkdir(parents=True)
        path = folder / ("actif-%s.json" % sha[:12])
        data = {"sha": sha, "date": "2026-10-18T09:00:00Z",
                "hotes": {hote: {"actif": sha} for hote in (
                    *canon_staging.AGENTS, canon_staging.WORKSTATION)},
                "reportes": {canon_staging.SERVER: {"raison": "sans-acces root"}}}
        path.write_text(json.dumps(data))
        self.assertIsNotNone(release_cutoff.read_attestation(
            sha, topology=canon_staging.topology()))
        with mock.patch.object(release_cutoff, "run_staging") as stage:
            out = release_cutoff.maybe_staging(self.project, sha, [], self.cfg.state_dir)
        stage.assert_not_called()
        self.assertEqual(out["skipped"], "already attested")
        # poste reporte en plus : la relance reste due pour son retour
        data["reportes"][canon_staging.WORKSTATION] = {"raison": "poste absent"}
        data["hotes"].pop(canon_staging.WORKSTATION)
        path.write_text(json.dumps(data))
        self.assertIsNotNone(release_cutoff.read_attestation(
            sha, topology=canon_staging.topology()))
        with mock.patch.dict(os.environ, {"HOTE_LOCAL": "pc-smichea"}), \
                mock.patch.object(release_cutoff, "run_staging",
                                  return_value={"exit": 0}) as stage:
            release_cutoff.maybe_staging(self.project, sha, [], self.cfg.state_dir)
        stage.assert_called_once()

    def test_staging_local_host_follows_staging_sh(self):
        """Meme ordre que staging.sh : HOTE_LOCAL, AMEESH_HOST, config, nom court."""
        config = self.root / "config-hote.json"
        config.write_text(json.dumps({"host": "PC-Smichea"}))
        propre = {k: v for k, v in os.environ.items()
                  if k not in ("HOTE_LOCAL", "AMEESH_HOST", "AGENT_MESH_HOST",
                               "AGENT_MESH_CONFIG")}
        cas = [({"HOTE_LOCAL": "ameesh-agents-1", "AMEESH_HOST": "pc-smichea"},
                "ameesh-agents-1"),
               ({"AMEESH_HOST": "Ameesh-Agents-2"}, "ameesh-agents-2"),
               ({"AMEESH_CONFIG": str(config)}, "pc-smichea"),
               ({"AMEESH_CONFIG": str(config) + ".absent"},
                os.uname().nodename.split(".")[0].lower())]
        for env, attendu in cas:
            with self.subTest(env), mock.patch.dict(os.environ, dict(propre, **env),
                                                    clear=True):
                self.assertEqual(release_cutoff.staging_local_host(), attendu)

    def test_reported_poste_attestation_must_be_exact(self):
        sha = self.git(self.clone, "rev-parse", "origin/main")
        folder = self.home / ".local/state/ameesh/mise-a-jour"
        folder.mkdir(parents=True)
        path = folder / ("actif-%s.json" % sha[:12])
        vms = {hote: {"actif": sha} for hote in canon_staging.VMS}
        cas = {
            'trois VM sans report': {"sha": sha, "hotes": vms},
            'deux VM seulement': {"sha": sha,
                                  "hotes": {k: vms[k] for k in list(vms)[:2]},
                                  "reportes": {canon_staging.WORKSTATION:
                                               {"raison": "absent"}}},
            'hote reporte inconnu': {"sha": sha, "hotes": vms,
                                     "reportes": {"ailleurs": {"raison": "absent"}}},
            'raison vide': {"sha": sha, "hotes": vms,
                            "reportes": {canon_staging.WORKSTATION:
                                         {"raison": ""}}},
            'actif sans rapport': {"sha": sha,
                                   "hotes": {**vms, canon_staging.WORKSTATION:
                                             {"actif": "b" * 40}},
                                   "reportes": {canon_staging.WORKSTATION:
                                                {"raison": "absent"}}},
        }
        for nom, contenu in cas.items():
            with self.subTest(nom):
                path.write_text(json.dumps(contenu))
                self.assertIsNone(release_cutoff.read_attestation(
                    sha, topology=canon_staging.topology()))

    def test_partial_attestation_is_not_a_complete_proof(self):
        """#10564 : une attestation marquee `partiel` ne prouve jamais la
        sequence complete, meme si elle porte tous les hotes."""
        sha = self.git(self.clone, "rev-parse", "origin/main")
        complete = {"sha": sha, "partiel": True,
                    "hotes": {hote: {"actif": sha} for hote in canon_staging.HOSTS}}
        self.assertFalse(release_cutoff._attestation_valid(
            complete, sha, canon_staging.topology()))
        partial = {"sha": sha, "partiel": True,
                   "hotes": {hote: {"actif": sha}
                             for hote in canon_staging.VMS[:2]},
                   "reportes": {canon_staging.WORKSTATION: {"raison": "poste absent"}},
                   "non_attestes": {
                       "ameesh-agents-3": {"raison": "ko", "etat": "ko"},
                       canon_staging.SERVER: {"raison": "hors sequence",
                                              "etat": "non-atteste"}}}
        with mock.patch.object(release_cutoff, "stored_attestations",
                               return_value=[partial]):
            self.assertIsNone(release_cutoff.read_attestation(
                sha, db=object(), topology=canon_staging.topology()))

    def test_tag_recent_is_reconciled_without_second_version(self):
        first = self.execute()
        release_cutoff.save_state(self.cfg, {"schema": release_cutoff.SCHEMA,
                                             "projects": {}})
        # The annotated tag carries the test's real committer date; move the
        # simulated cutoff close to it so the durable recent-tag guard applies.
        tag_at = float(self.git(self.clone, "for-each-ref", "--format=%(taggerdate:unix)",
                                "refs/tags/v1.11.8"))
        second = self.execute(now=tag_at + 10)
        self.assertEqual(second["result"], "reconciled", second)
        self.assertEqual(second["version"], "1.11.8")
        self.assertEqual(second["release_sha"], first["release_sha"])
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         first["release_sha"])
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.8"), "v1.11.8")

    def test_published_tag_after_the_window_is_reconciled_not_missed(self):
        """Staging busy (75) after the push, window over: staged late, not "missed"."""
        with mock.patch.object(release_cutoff, "maybe_staging",
                               return_value={"exit": 75}):
            with self.assertRaises(release_cutoff.ReleaseBusy):
                self.execute()
        later = self.execute(now=_paris(11, 45))
        self.assertEqual(later["result"], "reconciled", later)
        self.assertEqual(later["version"], "1.11.8")
        self.assertEqual(later["staging"]["exit"], 0)

    def _red_cutoff(self, green):
        """A green B, a red commit on main, then the 11:00 cutoff: V and M."""
        self.write("red.txt", "red\n")
        self.commit("red change")
        self.git(self.seed, "push", "-q", "origin", "main")

        def reading(project, sha):
            return {"green": sha == green}

        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "released", report)
        self.assertNotEqual(report["landing_sha"], report["release_sha"])
        return report

    def test_green_landing_merge_is_green_content(self):
        """B1: CI green on the landing M itself must be trusted, not skipped."""
        green = self.head
        first = self._red_cutoff(green)
        landing = first["landing_sha"]
        self.assertTrue(release_cutoff.commit_is_green(
            self.clone, self.project, landing, reading={"green": True}))

        def reading(project, sha):
            return {"green": sha in (green, landing)}

        with mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(23, 5))
        self.assertTrue(plan.ci["green"], plan.ci)
        self.assertTrue(plan.green)
        self.assertEqual(plan.base, landing)
        self.assertEqual(plan.last_green, landing)
        self.assertEqual(plan.version, "1.11.9")
        self.assertEqual(self.git(self.clone, "show", "%s:red.txt" % plan.base), "red")
        # The tagged content follows the validated landing: red.txt is in it.
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T23:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            second = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(23, 5))
        self.assertEqual(second["result"], "released", second)
        self.assertEqual(self.git(self.clone, "rev-parse", "%s^" % second["release_sha"]),
                         landing)
        self.assertEqual(self.git(self.clone, "show",
                                  "%s:red.txt" % second["release_sha"]), "red")

    def test_red_child_of_a_green_landing_keeps_the_landing_as_base(self):
        """B1: a red child of a green landing M still finds M as last green."""
        green = self.head
        first = self._red_cutoff(green)
        landing = first["landing_sha"]
        self.git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        self.write("later.txt", "later\n")
        self.commit("later red change")
        self.git(self.seed, "push", "-q", "origin", "main")
        with mock.patch.object(release_cutoff, "ci_reading",
                               side_effect=lambda project, sha:
                               {"green": sha in (green, landing)}):
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(23, 5))
        self.assertFalse(plan.ci["green"], plan.ci)
        self.assertFalse(plan.green)
        self.assertEqual(plan.last_green, landing)
        self.assertEqual(plan.base, landing)

    def test_red_head_releases_last_green_with_a_landing_merge(self):
        green = self.head
        self.write("red.txt", "red\n")
        self.commit("red change")
        red = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")

        def reading(project, sha):
            return {"green": sha == green}

        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(report["target_head"], red)
        self.assertNotEqual(report["release_sha"], report["landing_sha"])
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         report["landing_sha"])
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"),
                         report["release_sha"])
        # The tag names the green content and is reachable from main through M.
        self.git(self.clone, "merge-base", "--is-ancestor", report["release_sha"],
                 "origin/main")
        notes = self.git(self.clone, "show", "origin/main:docs/versions/1.11.8.md")
        self.assertIn("#2000", notes)
        self.assertTrue(any("non verte" in text for text in report["deviations"]))
        attestation = self.home / ".local/state/ameesh/mise-a-jour" / (
            "actif-%s.json" % report["release_sha"][:12])
        self.assertTrue(attestation.exists(), report)

    def test_red_landing_next_cutoff_is_a_no_op(self):
        """B1/N4: a red landing neither replays v1.11.8 nor tags an empty 1.11.9."""
        green = self.head
        self.write("red.txt", "red\n")
        self.commit("red change")
        self.git(self.seed, "push", "-q", "origin", "main")

        def reading(project, sha):
            return {"green": sha == green}

        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            first = release_cutoff.execute(self.cfg, None, self.project,
                                           now=_paris(11, 5))
        self.assertEqual(first["result"], "released", first)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T23:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            second = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(23, 5))
        self.assertEqual(second["result"], "nothing-new", second)
        self.assertEqual(second["version"], "1.11.8")
        self.assertEqual(second["base"], first["release_sha"])
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.9"), "")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         first["landing_sha"])
        state = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertEqual(state["last_result"], "nothing-new")
        self.assertEqual(state["last_cutoff"], _paris(23))

    def test_seven_red_cutoffs_release_once_then_no_op(self):
        """B1/N4: a main that stays red is released once, then each cutoff is a no-op."""
        green = self.head
        self.write("red.txt", "red\n")
        self.commit("red change")
        self.git(self.seed, "push", "-q", "origin", "main")

        def reading(project, sha):
            return {"green": sha == green}

        slots = [_paris(11, day=18), _paris(23, day=18),
                 _paris(11, day=19), _paris(23, day=19),
                 _paris(11, day=20), _paris(23, day=20),
                 _paris(11, day=21)]
        results = []
        with mock.patch.object(release_cutoff, "ci_reading", side_effect=reading):
            for slot in slots:
                report = release_cutoff.execute(self.cfg, None, self.project, now=slot)
                results.append((report["result"], report["version"]))
        self.assertEqual(results, [("released", "1.11.8")] + [("nothing-new", "1.11.8")] * 6)
        self.assertEqual(sorted(self.git(self.clone, "tag", "--list", "v1.11.*").split()),
                         ["v1.11.7", "v1.11.8"])

    def test_green_head_already_tagged_is_a_no_op(self):
        """N4: nothing merged since the last release: no empty release."""
        first = self.execute()
        self.assertEqual(first["result"], "released", first)
        second = self.execute(now=_paris(23, 5))
        self.assertEqual(second["result"], "nothing-new", second)
        self.assertEqual(second["tag"], "v1.11.8")
        self.assertIsNone(second.get("staging"))
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.9"), "")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         first["release_sha"])

    def test_last_green_returns_none_without_any_green(self):
        """N5: no green in the walk means refuse, never fall back silently."""
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": False}):
            self.assertIsNone(release_cutoff.last_green(
                self.clone, self.head, self.project))

    def test_red_head_without_green_refuses(self):
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": False}), \
             mock.patch.object(release_cutoff, "last_green", return_value=None):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "refused-no-green", report)
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.8"), "")
        self.assertTrue(Path(report["report_path"]).exists())

    def test_red_history_without_green_refuses_end_to_end(self):
        """N5: the real last_green walk finds no green and never uses v1.11.7."""
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": False}):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "refused-no-green", report)
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.8"), "")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"), self.head)

    def test_explicit_version_below_the_floor_is_refused(self):
        """N6: `--version` below the content's minor floor, without a bump on main."""
        self.write("src/ameesh/migrations/0499_test.sql",
                   "alter table example add column extra integer;\n")
        self.commit("new migration")
        self.git(self.seed, "push", "-q", "origin", "main")
        head = self.git(self.seed, "rev-parse", "HEAD")
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            with self.assertRaisesRegex(release_cutoff.ReleaseError, "minor floor"):
                release_cutoff.execute(self.cfg, None, self.project, now=_paris(11, 5),
                                       version="1.11.8")
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5),
                                             version="1.12.0")
        self.assertEqual(plan.version, "1.12.0")
        self.assertEqual(self.git(self.clone, "tag", "--list", "v1.11.8"), "")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"), head)

    def test_version_level_minor_is_used(self):
        self.write("src/ameesh/migrations/0499_test.sql",
                   "alter table example add column extra integer;\n")
        self.commit("new migration")
        self.git(self.seed, "push", "-q", "origin", "main")
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5))
        self.assertEqual(plan.floor, "minor", plan.floor_reason)
        self.assertEqual(plan.version, "1.12.0")

    def test_untagged_patch_is_raised_to_the_minor_floor(self):
        """B4: an untagged version bump cannot bypass the content's floor."""
        self.write("src/ameesh/migrations/0499_test.sql",
                   "alter table example add column extra integer;\n")
        self.write("pyproject.toml", '[project]\nname = "x"\nversion = "1.11.8"\n')
        self.commit("patch bump with a migration")
        self.git(self.seed, "push", "-q", "origin", "main")
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5))
            self.assertEqual(plan.floor, "minor", plan.floor_reason)
            self.assertEqual(plan.version, "1.12.0")
            self.assertIn("follows that floor", plan.notes)
            self.assertNotIn("patch by the build/beta rhythm", plan.notes)
            with self.assertRaises(release_cutoff.ReleaseError):
                release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5),
                                          version="1.11.8")
            with self.assertRaises(release_cutoff.ReleaseError):
                release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5),
                                          version="2.0.0")

    def test_patch_override_still_refuses_major_and_unknown(self):
        """B4: the override never authorises a major or an unknown floor."""
        project = dataclasses.replace(self.project, version_bump="patch")
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            with self.assertRaises(release_cutoff.ReleaseError):
                release_cutoff.build_plan(self.cfg, project, now=_paris(11, 5),
                                          version="2.0.0")
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.next_version("1.11.7", bump="patch", floor="major")
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.next_version("1.11.7", bump="patch", floor="unknown")

    def test_a_version_level_timeout_is_named_in_the_refusal(self):
        """#8455: a run past the bound says so, not a bare unknown level."""
        self.write("src/ameesh/migrations/0499_test.sql",
                   "alter table example add column extra integer;\n")
        self.commit("new migration")
        self.git(self.seed, "push", "-q", "origin", "main")
        real = subprocess.run

        def run(argv, *args, **kwargs):
            if "level" in argv:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return real(argv, *args, **kwargs)

        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}), \
                mock.patch.object(release_cutoff.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(release_cutoff.ReleaseError,
                                        r"level is unknown \(version-level.py: 300 s "
                                        r"timeout exceeded\): no release"):
                release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5))

    def test_patch_override_refuses_an_untagged_major_bump(self):
        """B4: an untagged major bump is refused even under a patch override."""
        project = dataclasses.replace(self.project, version_bump="patch")
        self.write("pyproject.toml", '[project]\nname = "x"\nversion = "2.0.0"\n')
        self.commit("major bump")
        self.git(self.seed, "push", "-q", "origin", "main")
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            with self.assertRaises(release_cutoff.ReleaseError):
                release_cutoff.build_plan(self.cfg, project, now=_paris(11, 5))

    def test_manifest_parser_keeps_composition_and_drops_non_exclusions(self):
        parsed = release_cutoff.parse_manifest(MANIFEST)
        self.assertEqual(parsed["included"], [2000, 2002, 2003])
        self.assertEqual([lot for lot, _ in parsed["excluded"]], [2001])

    def test_notes_are_generated_from_the_merged_packet(self):
        with mock.patch.object(release_cutoff, "ci_reading",
                               return_value={"green": True}):
            plan = release_cutoff.build_plan(self.cfg, self.project, now=_paris(11, 5))
        self.assertEqual(plan.version, "1.11.8")
        self.assertIn("#2000", plan.notes)
        self.assertIn("#2001", plan.notes)
        self.assertNotIn("#2212", plan.notes)
        self.assertEqual(plan.packets[0].package, "paquet-h-test")


def _job(name, conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


def _run(run_id, jobs, *, event="push", workflow="tests", conclusion="success"):
    return {"id": run_id,
            "url": "https://github.com/manaty/ameesh/actions/runs/%d" % run_id,
            "workflow": workflow, "event": event, "conclusion": conclusion,
            "jobs": jobs}


class PacketTreeGreenTest(ReleaseFixtureMixin, unittest.TestCase):
    """#2692: a packet merge whose tree is the green packet head is green.

    The target's CI is still in progress; the packet head's full suite was
    validated before the merge, under the same jobs. These are the three
    witnesses of the lot, plus the two guards (red target, red packet head)
    and the evidence cited in the release notes.
    """

    def reference_run(self):
        return _run(500, [
            _job("plan"),
            _job("psycopg 1/8"),
            _job("psql 1/16"),
            _job("plateforme macOS"),
            _job("bilan des impactés"),
            _job("tests"),
            _job("version number", "skipped"),
        ])

    def packet_runs(self, *, missing=None):
        """Two runs: the PR run (matrix) and the packet gate (flow checks)."""
        jobs = [
            _job("plan"),
            _job("psycopg 1/8"),
            _job("psql 1/16"),
            _job("plateforme macOS"),
            _job("bilan des impactés"),
            _job("tests"),
        ]
        if missing:
            jobs = [job for job in jobs if job["name"] != missing]
        flows = [
            _job("tests (flux) psql 1/16"),
            _job("tests (flux) psycopg 1/8"),
        ]
        if missing:
            flows = [job for job in flows if not job["name"].endswith(" " + missing)]
        return [
            _run(501, jobs, event="pull_request"),
            _run(502, [
                _job("couverture (PR ouverte sur cette tête)"),
                _job("suite complète du paquet", "skipped"),
                *flows,
            ], workflow="paquet"),
        ]

    def second_packet(self, *, conflict=False, subject=(
            "Merge pull request #101 from manaty/integration/paquet-h-2692")):
        """A green main commit, then a packet head merged as a packet merge."""
        self.write("main-2.txt", "main\n")
        base = self.commit("main green base")
        self.git(self.seed, "push", "-q", "origin", "main")
        self.git(self.seed, "checkout", "-qb", "integration/paquet-h-2692")
        self.write("packet-2.txt", "packet\n")
        self.write("main-2.txt", "packet\n")
        head = self.commit("packet head")
        self.git(self.seed, "push", "-q", "origin", "integration/paquet-h-2692")
        self.git(self.seed, "checkout", "-q", "main")
        if not conflict:
            self.git(self.seed, "merge", "--no-ff", "-q",
                     "integration/paquet-h-2692", "-m", subject)
            merge = self.git(self.seed, "rev-parse", "HEAD")
            self.git(self.seed, "push", "-q", "origin", "main")
            return base, base, head, merge
        self.write("main-2.txt", "main edited\n")
        second = self.commit("main green second")
        proc = subprocess.run(["git", "-C", str(self.seed), "merge", "--no-ff",
                               "integration/paquet-h-2692"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0, "a conflict is expected")
        self.write("main-2.txt", "resolved\n")
        self.commit(subject)
        merge = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")
        return base, second, head, merge

    def ci(self, *, green=(), pending=(), failed=()):
        def reading(project, sha):
            if sha in failed:
                return {"green": False, "pending": [], "failed": ["tests [main]"],
                        "missing": []}
            if sha in pending:
                return {"green": False, "pending": ["tests [main]"], "failed": [],
                        "missing": []}
            return {"green": sha in green}
        return reading

    def suites(self, reference, head, *, missing=None):
        def reading(project, sha):
            if sha == head:
                return {"head": sha, "runs": self.packet_runs(missing=missing)}
            if sha == reference:
                return {"head": sha, "runs": [self.reference_run()]}
            return {"head": sha, "runs": []}
        return reading

    def plan(self, reading, suites):
        with mock.patch.object(release_cutoff, "ci_reading", side_effect=reading), \
             mock.patch.object(release_cutoff, "suite_reading", side_effect=suites):
            return release_cutoff.build_plan(self.cfg, self.project,
                                             now=_paris(11, 5))

    def test_equal_tree_with_a_green_packet_and_running_target_is_green(self):
        """Witness 1: arbre égal + paquet vert + main en cours → vert."""
        base, _second, head, merge = self.second_packet()
        plan = self.plan(self.ci(green=(base, head), pending=(merge,)),
                         self.suites(base, head))
        self.assertTrue(plan.ci.get("pending"), plan.ci)
        self.assertFalse(plan.ci.get("green"))
        self.assertTrue(plan.green)
        self.assertEqual(plan.base, merge)
        self.assertEqual(plan.last_green, merge)
        self.assertEqual(plan.tree_green["head"], head)
        self.assertEqual(plan.tree_green["reference"], base)
        self.assertEqual(plan.tree_green["tree"],
                         self.git(self.clone, "rev-parse", "%s^{tree}" % merge))
        self.assertIn("tree of %s" % merge[:12], plan.notes)
        self.assertIn(head[:12], plan.notes)
        self.assertIn("actions/runs/501", plan.notes)
        self.assertIn("reference run", plan.notes)
        self.assertIn("#2000", plan.notes)

    def test_equal_tree_with_a_red_target_inherits(self):
        """Witness 2, #3633 (décision owner #141353 a) : arbre égal + paquet
        vert + main rouge → vert. Avant, un rouge conclu restait rouge."""
        base, _second, head, merge = self.second_packet()
        plan = self.plan(self.ci(green=(base, head), failed=(merge,)),
                         self.suites(base, head))
        self.assertTrue(plan.ci.get("failed"), plan.ci)
        self.assertTrue(plan.green)
        self.assertEqual(plan.base, merge)
        self.assertEqual(plan.last_green, merge)
        self.assertEqual(plan.tree_green["head"], head)
        self.assertEqual(plan.tree_green["reference"], base)
        self.assertIn("tree of %s" % merge[:12], plan.notes)

    def test_equal_tree_with_a_target_without_ci_inherits(self):
        """#3633 : une tête sans aucune lecture de CI (annulée, jamais lancée)
        hérite de la même façon."""
        base, _second, head, merge = self.second_packet()

        def reading(project, sha):
            if sha in (base, head):
                return {"green": True}
            return {"green": False, "pending": [], "failed": [],
                    "missing": ["tests"]}

        plan = self.plan(reading, self.suites(base, head))
        self.assertTrue(plan.green)
        self.assertEqual(plan.base, merge)
        self.assertEqual(plan.tree_green["head"], head)

    def test_a_red_target_with_a_red_packet_head_stays_red(self):
        """#3633 : l'héritage exige une tête de paquet entièrement verte."""
        base, _second, head, merge = self.second_packet()
        plan = self.plan(self.ci(green=(base,), failed=(merge, head)),
                         self.suites(base, head))
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_a_red_target_with_a_different_tree_stays_red(self):
        """#3633 : une résolution de conflit rend l'arbre différent ; le rouge
        de la cible reste alors rouge."""
        base, second, head, merge = self.second_packet(conflict=True)
        plan = self.plan(self.ci(green=(base, second, head), failed=(merge,)),
                         self.suites(second, head))
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, second)
        self.assertNotIn("tree of %s" % merge[:12], plan.notes)

    def test_different_tree_never_inherits(self):
        """Witness 3: arbre différent (résolution de conflit) → pas d'héritage."""
        base, second, head, merge = self.second_packet(conflict=True)
        self.assertFalse(release_cutoff.same_tree(
            self.clone, merge, head))
        plan = self.plan(self.ci(green=(base, second, head), pending=(merge,)),
                         self.suites(second, head))
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, second)

    def test_a_red_packet_head_never_inherits(self):
        """Guard: a red on main stays red only while the packet head is green."""
        base, _second, head, merge = self.second_packet()
        plan = self.plan(self.ci(green=(base,), pending=(merge,), failed=(head,)),
                         self.suites(base, head))
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_a_different_job_set_never_inherits(self):
        """Same tree is not enough: the packet's jobs must be the target's."""
        base, _second, head, merge = self.second_packet()
        plan = self.plan(self.ci(green=(base, head), pending=(merge,)),
                         self.suites(base, head, missing="psql 1/16"))
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_a_smaller_ancestor_suite_cannot_replace_the_last_green_suite(self):
        base, _second, head, merge = self.second_packet()
        older = self.git(self.seed, "rev-parse", base + "^1")

        def suites(project, sha):
            if sha == head:
                return {"head": sha, "runs": self.packet_runs(missing="psql 1/16")}
            run = self.reference_run()
            if sha == older:
                run["jobs"] = [job for job in run["jobs"]
                               if job["name"] != "psql 1/16"]
            return {"head": sha, "runs": [run]}

        plan = self.plan(self.ci(green=(base, head), pending=(merge,)), suites)
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_a_failed_required_job_never_inherits(self):
        """A green run cannot hide a required job that actually failed."""
        base, _second, head, merge = self.second_packet()

        def suites(project, sha):
            runs = self.packet_runs()
            if sha == head:
                runs[0]["jobs"][1]["conclusion"] = "failure"
                return {"head": sha, "runs": runs}
            return {"head": sha, "runs": [self.reference_run()]}

        plan = self.plan(self.ci(green=(base, head), pending=(merge,)), suites)
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_a_similarly_named_job_never_stands_in_for_a_required_one(self):
        """Only an exact job, a caller prefix or a flow run proves it."""
        base, _second, head, merge = self.second_packet()

        def suites(project, sha):
            runs = self.packet_runs()
            if sha == head:
                runs[0]["jobs"] = [job for job in runs[0]["jobs"]
                                   if job["name"] != "tests"]
                runs[0]["jobs"].append(_job("sommaire des tests"))
                return {"head": sha, "runs": runs}
            return {"head": sha, "runs": [self.reference_run()]}

        plan = self.plan(self.ci(green=(base, head), pending=(merge,)), suites)
        self.assertFalse(plan.green)
        self.assertIsNone(plan.tree_green)
        self.assertEqual(plan.base, base)

    def test_execute_releases_the_packet_tree_and_cites_the_runs(self):
        """The release tags the packet merge's content, not the previous green."""
        base, _second, head, merge = self.second_packet()
        reading = self.ci(green=(base, head), pending=(merge,))
        suites = self.suites(base, head)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading), \
             mock.patch.object(release_cutoff, "suite_reading", side_effect=suites):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(report["version"], "1.11.8")
        self.assertEqual(report["target_head"], merge)
        self.assertEqual(report["release_sha"], report["landing_sha"])
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"),
                         report["release_sha"])
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"),
                         report["release_sha"])
        self.assertEqual(report["tree_green"]["head"], head)
        notes = self.git(self.clone, "show", "origin/main:docs/versions/1.11.8.md")
        self.assertIn("tree of %s" % merge[:12], notes)
        self.assertIn(head[:12], notes)
        self.assertIn("actions/runs/501", notes)
        self.assertTrue(any("arbre identique" in text for text in report["deviations"]),
                        report["deviations"])

    def test_next_cutoff_starts_from_the_release_on_a_green_tree(self):
        """#3641 : V, release sur M rouge à arbre vert, est le dernier vert.

        La coupe suivante doit repartir de V (déjà taguée), pas du vert B
        antérieur : sinon `staging_pending.regressions(B)` voit V actif et
        retient le paquet suivant (`kept_active` vide de release).
        """
        base, _second, head, merge = self.second_packet()
        reading = self.ci(green=(base, head), failed=(merge,))
        suites = self.suites(base, head)
        planned = self.plan(reading, suites)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading), \
             mock.patch.object(release_cutoff, "suite_reading", side_effect=suites):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "released", report)
        release_sha = report["release_sha"]
        self.assertEqual(self.git(self.clone, "rev-parse", "%s^1" % release_sha), merge)
        # #3641 : la tête est rouge, pas « en cours » ; la preuve d'arbre
        # reste citée à part dans le rapport et dans l'écart.
        self.assertTrue(any("CI rouge" in text for text in report["deviations"]),
                        report["deviations"])
        body = release_cutoff._report_body(
            self.project, planned, result="released", version=planned.version,
            tag="v1.11.8", release_sha=release_sha, staging=None,
            deviations=report["deviations"], previous=planned.previous,
            cutoff_at=planned.cutoff_at, cutoff_label=planned.cutoff_label,
            rules=types.SimpleNamespace(zone=lambda: ZoneInfo("Europe/Paris")))
        self.assertIn("CI tête: rouge", body)

        plan = self.plan(reading, suites)

        self.assertEqual(plan.head, release_sha)
        self.assertEqual(plan.base, release_sha)
        self.assertTrue(plan.empty, plan)
        self.assertEqual(plan.previous["tag"], "v1.11.8")
        self.assertFalse(plan.kept_active, plan.kept_active)

    def test_third_packet_on_a_release_on_a_green_tree_is_cut(self):
        """#3641, B P1 de la revue : un 3e paquet fusionné sur V est coupé.

        V (release sur M rouge à arbre vert) reste la base de coupe, mais
        `tree_green` ne peut pas prouver la suite contre V, qui n'a pas de
        suite propre. La preuve se rejoue contre B, le vert qui a validé
        l'arbre de M : sans cela le plan est vide, « nothing new since
        v1.11.8 », et le paquet P3 n'est jamais coupé.
        """
        base, _second, head, merge = self.second_packet()
        reading = self.ci(green=(base, head), failed=(merge,))
        suites = self.suites(base, head)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T11:04:00+0200"}), \
             mock.patch.object(release_cutoff, "ci_reading", side_effect=reading), \
             mock.patch.object(release_cutoff, "suite_reading", side_effect=suites):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(11, 5))
        self.assertEqual(report["result"], "released", report)
        release_sha = report["release_sha"]

        # 3e paquet : tête verte fusionnée --no-ff sur V (la cible est rouge,
        # son arbre est celui de la tête du paquet).
        self.git(self.seed, "fetch", "-q", "origin")
        self.git(self.seed, "checkout", "-q", "-B", "main", "origin/main")
        self.git(self.seed, "checkout", "-qb", "integration/paquet-h-3")
        self.write("packet-3.txt", "packet 3\n")
        head3 = self.commit("packet head 3")
        self.git(self.seed, "push", "-q", "origin", "integration/paquet-h-3")
        self.git(self.seed, "checkout", "-q", "main")
        self.git(self.seed, "merge", "--no-ff", "-q", "integration/paquet-h-3",
                 "-m", "Merge pull request #102 from manaty/integration/paquet-h-3")
        merge3 = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")

        def reading3(project, sha):
            if sha in (base, head, head3):
                return {"green": True}
            if sha in (merge, merge3):
                return {"green": False, "pending": [],
                        "failed": ["tests [main]"], "missing": []}
            return {"green": False}

        def suites3(project, sha):
            if sha in (head, head3):
                return {"head": sha, "runs": self.packet_runs()}
            if sha == base:
                return {"head": sha, "runs": [self.reference_run()]}
            return {"head": sha, "runs": []}

        plan = self.plan(reading3, suites3)
        self.assertTrue(plan.green, plan)
        self.assertIsNotNone(plan.tree_green, plan)
        self.assertEqual(plan.tree_green["head"], head3)
        self.assertEqual(plan.tree_green["reference"], base)
        self.assertEqual(plan.base, merge3)
        self.assertFalse(plan.empty, plan)
        self.assertEqual(plan.last_green, merge3)
        self.assertIn("tree of %s" % merge3[:12], plan.notes)
        self.assertIn(head3[:12], plan.notes)


class HeadCiStateTextTest(unittest.TestCase):
    """#3641 : le rapport dit l'état lu de la CI de la tête."""

    def test_red_running_cancelled_and_absent_are_named(self):
        self.assertEqual(release_cutoff.ci_state_text({"green": True}), "verte")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "failed": ["tests [main]"]}), "rouge")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "negative": ["tests"]}), "rouge")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "pending": ["tests [main]"]}), "en cours")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "unconcluded": [{"check": "tests"}]}), "non conclue")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "inconclusive": ["tests"], "failed": ["tests"]}),
            "non concluante")
        self.assertEqual(release_cutoff.ci_state_text(
            {"green": False, "missing": ["tests"]}), "absente")
        self.assertEqual(release_cutoff.ci_state_text({"green": False, "runs": 0}),
                         "absente")
        self.assertEqual(release_cutoff.ci_state_text(None), "absente")


class StagedStop:
    """#5450: a monitor that stops on its first check, without the 15 min wait."""

    last = None

    def __init__(self, *args, **kwargs):
        self.reason = "délai dépassé : figé"
        self.stop_calls = []
        StagedStop.last = self

    def check(self, now=None):
        return self.reason

    def stop(self, reason):
        self.stopped = reason
        self.stop_calls.append(reason)


class StagingTimeoutTest(unittest.TestCase):
    def test_timeout_accepts_bytes_and_kills_the_process_group(self):
        """B2: partial bytes output must not break the report, children die."""
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-2448-timeout-")
        self.addCleanup(tmp.cleanup)
        worktree = Path(tmp.name) / "worktree"
        script = worktree / "deploy/mise-a-jour/staging.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\n")

        class FakeProc:
            pid = 424242
            returncode = -15

            def __init__(self):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("bash", timeout,
                                                    output=b"partial output\n")
                # as Popen: a retried communicate returns the whole output
                return "partial output\nrest\n", ""

        proc = FakeProc()
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=str(Path(tmp.name) / "repo"), target="main",
            staging="deploy/mise-a-jour/staging.sh", github="manaty/ameesh",
            staging_topology=canon_staging.topology())
        with mock.patch.object(release_cutoff, "_worktree",
                               return_value=(tmp.name, str(worktree))), \
             mock.patch.object(release_cutoff, "_drop_worktree"), \
             mock.patch.object(release_cutoff.subprocess, "Popen",
                               return_value=proc) as popen, \
             mock.patch.object(release_cutoff, "_poste_units", return_value=[]), \
             mock.patch.object(release_cutoff, "_kill_group") as kill, \
             mock.patch.object(release_cutoff.staging_watch, "Monitor", StagedStop):
            with self.assertRaises(release_cutoff.TransientReleaseError) as caught:
                release_cutoff.run_staging(project, "a" * 40, [],
                                           state_dir=tmp.name, timeout_s=1)
        self.assertIn("staging stopped", str(caught.exception))
        self.assertGreaterEqual(kill.call_count, 1)
        self.assertTrue(popen.call_args.kwargs.get("start_new_session"))
        log = next((Path(tmp.name) / "release").glob("staging-*.log"))
        self.assertIn("partial output", log.read_text())

    def test_the_real_monitor_stops_a_frozen_sequence_after_the_delay(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-2448-monitor-")
        self.addCleanup(tmp.cleanup)
        worktree = Path(tmp.name) / "worktree"
        script = worktree / "deploy/mise-a-jour/staging.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\n")
        frozen = dict(run="run-a", sha="a" * 40, state="running", started=1,
                      deadline=10 ** 9, beat=1000, progress=1000,
                      silence_s=900, stall_s=2700, hosts={})

        class FakeProc:
            pid = 424243
            returncode = -15

            def __init__(self):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls <= 2:
                    raise subprocess.TimeoutExpired("bash", timeout, output=b"x")
                return "x", ""

        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=str(Path(tmp.name) / "repo"), target="main",
            staging="deploy/mise-a-jour/staging.sh", github="manaty/ameesh",
            staging_topology=canon_staging.topology())
        with mock.patch.object(release_cutoff, "_worktree",
                               return_value=(tmp.name, str(worktree))), \
             mock.patch.object(release_cutoff, "_drop_worktree"), \
             mock.patch.object(release_cutoff.subprocess, "Popen",
                               return_value=FakeProc()), \
             mock.patch.object(release_cutoff, "_poste_units", return_value=[]), \
             mock.patch.object(release_cutoff, "_kill_group"), \
             mock.patch.object(release_cutoff.staging_watch, "latest_snapshot",
                               return_value=frozen), \
             mock.patch.object(release_cutoff.staging_watch,
                               "STOP_AFTER_ALERT_S", 0), \
             mock.patch.object(release_cutoff.staging_watch,
                               "WATCH_INTERVAL_S", 0.01):
            with self.assertRaises(release_cutoff.TransientReleaseError) as caught:
                release_cutoff.run_staging(project, "a" * 40, [],
                                           state_dir=tmp.name, db=object())
        self.assertIn("ni battement ni progrès", str(caught.exception))



# Fake `systemctl --user`: the transient units live in $UNITES_ETAT ("name
# state pid" lines), alive while their pid is (a zombie is not); `stop` kills them unless
# STOP_SANS_EFFET=1. LIST_KO=1 makes every read fail, LIST_KO_APRES_STOP=1
# every read after a stop. Every call is appended to $UNITES_ETAT.calls.
FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
etat=$UNITES_ETAT
shift
cmd=$1; shift
echo "$cmd $*" >> "$etat.calls"
case $cmd in
  list-units)
    [ "${LIST_KO:-0}" = 1 ] && exit 1
    [ "${LIST_KO_APRES_STOP:-0}" = 1 ] && [ -e "$etat.stopped" ] && exit 1
    pat=${@: -1}
    while read -r u st pid; do
      etat_pid=$(ps -o stat= -p "$pid" 2>/dev/null) || continue
      [[ $u == $pat && $etat_pid != Z* ]] && echo "$u loaded $st running [systemd-run] poste.sh"
    done < "$etat" ;;
  stop)
    : > "$etat.stopped"
    if [ "${STOP_SANS_EFFET:-0}" != 1 ]; then
      while read -r u st pid; do kill "$pid" 2>/dev/null; done < "$etat"
    fi ;;
esac
exit 0
"""

# A staging run that hands the workstation restart to a detached writer (as
# systemd-run --pipe does, the "unit" keeps the staging stdout), then outlives
# its timeout.
SLOW_STAGING = """#!/usr/bin/env bash
# #5450: the supervisor's return step reuses this worktree script.
if [ "$1" = "--retour-sur-arret" ]; then
  echo "retour apres arret: ok"
  exit 0
fi
printf 'ameesh-agents-2\\tinstaller\\t0123456789abcdef\\tvm.sh agents retour\\t/tmp/journal.jsonl\\t%s\\n' 'a'*40 > "$(dirname "$0")/../../.retour-apres-arret"
setsid sleep "$DUREE_UNITE" &
echo "$!" >> "$UNITES_ETAT.pids"
# #11535: printed before the unit is recorded, so a stop on the record finds it
echo "restart handed to poste-maj-staging-$$-redemarrer"
echo "poste-maj-staging-$$-redemarrer.service active $!" > "$UNITES_ETAT"
sleep 30
"""


class StopOnceUnitStarted(StagedStop):
    """#11535: stops on the first check after the fake unit is recorded.

    Stopping on a wall-clock delay raced the fake staging under CI load: no
    unit was started yet, the worktree was dropped, and the test proved
    nothing about a live unit.
    """

    state = None

    def check(self, now=None):
        if not Path(str(self.state) + ".pids").exists() or not self.state.read_text():
            return None
        return self.reason


@unittest.skipUnless(platform.is_linux(), "unités systemd et état /proc : Linux")
class StagingTimeoutUnitsTest(unittest.TestCase):
    """#3049: a timed-out staging never drops the worktree under a live unit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-3049-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.worktree = self.root / "worktree"
        script = self.worktree / "deploy/mise-a-jour/staging.sh"
        script.parent.mkdir(parents=True)
        script.write_text(SLOW_STAGING)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "systemctl").write_text(FAKE_SYSTEMCTL)
        os.chmod(bin_dir / "systemctl", 0o755)
        self.state = self.root / "units"
        self.state.write_text("")
        self.env = {"PATH": "%s:%s" % (bin_dir, os.environ.get("PATH", "")),
                    "UNITES_ETAT": str(self.state), "DUREE_UNITE": "30"}
        self.addCleanup(self.kill_units)

    def kill_units(self):
        pids = Path(str(self.state) + ".pids")
        for pid in (pids.read_text().split() if pids.exists() else ()):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass

    def run_timeout(self, grace=0.6, **env):
        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=str(self.root / "repo"), target="main",
            staging="deploy/mise-a-jour/staging.sh", github="manaty/ameesh",
            staging_topology=canon_staging.topology())
        at_drop = []
        started = time.monotonic()
        with mock.patch.dict(os.environ, {**self.env, **env}), \
             mock.patch.object(release_cutoff, "STAGING_UNIT_GRACE_S", grace), \
             mock.patch.object(release_cutoff, "STAGING_UNIT_POLL_S", 0.05), \
             mock.patch.object(release_cutoff, "STAGING_KILL_GRACE_S", 0.2), \
             mock.patch.object(release_cutoff, "STAGING_DRAIN_S", 0.3), \
             mock.patch.object(release_cutoff.staging_watch, "WATCH_INTERVAL_S", 0.2), \
             mock.patch.object(release_cutoff, "_worktree",
                               return_value=(str(self.root), str(self.worktree))), \
             mock.patch.object(release_cutoff, "_drop_worktree",
                               side_effect=lambda *a: at_drop.append(self.live())), \
             mock.patch.object(StopOnceUnitStarted, "state", self.state), \
             mock.patch.object(release_cutoff.staging_watch, "Monitor",
                               StopOnceUnitStarted):
            with self.assertRaises(release_cutoff.TransientReleaseError) as caught:
                release_cutoff.run_staging(project, "a" * 40, [],
                                           state_dir=str(self.root), timeout_s=0.5)
        # bounded: neither the held pipe nor the 30 s unit is waited for
        self.assertLess(time.monotonic() - started, 10)
        calls = Path(str(self.state) + ".calls").read_text().splitlines()
        log = next((self.root / "release").glob("staging-*.log")).read_text()
        self.assertIn("restart handed to", log)
        return str(caught.exception), at_drop, calls

    def live(self):
        """pids of the fake units still alive"""
        pids = Path(str(self.state) + ".pids")
        alive = []
        for pid in (pids.read_text().split() if pids.exists() else ()):
            try:
                stat = Path("/proc/%s/stat" % pid).read_text()
            except OSError:
                continue
            if stat.rsplit(")", 1)[1].split()[0] != "Z":
                alive.append(pid)
        return alive

    def stops(self, calls):
        return [call for call in calls if call.startswith("stop")]

    def test_the_worktree_is_dropped_once_the_unit_ended(self):
        message, at_drop, calls = self.run_timeout(grace=5, DUREE_UNITE="2")
        self.assertIn("staging stopped", message)
        self.assertIn("retour apres arret: ok", message)
        # seen alive while it held stdout, not after it ended
        self.assertIn("ended before the worktree was dropped", message)
        self.assertRegex(message, r"poste-maj-staging-\d+-redemarrer\.service")
        self.assertEqual(at_drop, [[]])
        self.assertEqual(self.stops(calls), [])
        # Quiescence and the return are proved: the terminal is published.
        self.assertEqual(StagedStop.last.stop_calls, [StagedStop.last.reason])

    def test_a_unit_past_its_grace_is_stopped_before_the_drop(self):
        message, at_drop, calls = self.run_timeout()
        self.assertIn("stopped: the workstation may be half restarted", message)
        self.assertEqual(at_drop, [[]])
        self.assertRegex(self.stops(calls)[0], r"^stop poste-maj-staging-\d+-\*$")
        self.assertEqual(StagedStop.last.stop_calls, [StagedStop.last.reason])

    def test_a_unit_that_survives_its_stop_keeps_the_worktree(self):
        message, at_drop, _ = self.run_timeout(STOP_SANS_EFFET="1")
        self.assertIn("still running", message)
        self.assertIn("worktree kept", message)
        # #5450: no terminal while the unit is alive; the guard stays.
        self.assertIn("garde partagee laissee running", message)
        self.assertEqual(StagedStop.last.stop_calls, [])
        self.assertEqual(at_drop, [])

    def test_an_unreadable_state_keeps_the_worktree(self):
        message, at_drop, calls = self.run_timeout(LIST_KO="1")
        self.assertIn("unreadable state", message)
        self.assertIn("worktree kept", message)
        self.assertIn("garde partagee laissee running", message)
        self.assertEqual(StagedStop.last.stop_calls, [])
        self.assertEqual(at_drop, [])
        self.assertEqual(len(self.stops(calls)), 1, calls)

    def test_an_unprovable_stop_keeps_the_worktree(self):
        message, at_drop, _ = self.run_timeout(LIST_KO_APRES_STOP="1")
        self.assertNotIn("stopped:", message)
        self.assertIn("unreadable state", message)
        self.assertIn("garde partagee laissee running", message)
        self.assertEqual(StagedStop.last.stop_calls, [])
        self.assertEqual(at_drop, [])

    def test_without_systemctl_there_is_no_unit(self):
        with mock.patch.object(release_cutoff.shutil, "which", return_value=None):
            self.assertEqual(release_cutoff._poste_units(1), [])
            self.assertEqual(release_cutoff._settle_poste_units(1, time.sleep), ("", True))

    def test_the_status_bullet_and_dead_units_are_not_live(self):
        out = ("● poste-maj-staging-7-retour.service loaded failed failed x\n"
               "poste-maj-staging-7-redemarrer.service loaded active running x\n"
               "poste-maj-staging-7-vieux.service loaded inactive dead x\n")
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with mock.patch.object(release_cutoff.shutil, "which", return_value="systemctl"), \
             mock.patch.object(release_cutoff, "_systemctl", return_value=done) as call:
            self.assertEqual(release_cutoff._poste_units(7),
                             ["poste-maj-staging-7-redemarrer.service"])
        self.assertEqual(call.call_args.args[-1], "poste-maj-staging-7-*")
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="no bus")
        with mock.patch.object(release_cutoff.shutil, "which", return_value="systemctl"), \
             mock.patch.object(release_cutoff, "_systemctl", return_value=failed):
            self.assertIsNone(release_cutoff._poste_units(7))


class ReturnAfterStopTest(unittest.TestCase):
    """#5450: the return of the stopped host is a new bounded step.

    It runs after the group kill, so `STOP_GRACE_S`/`STAGING_KILL_GRACE_S`
    do not bound it; the caller's budget does.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-5450-retour-")
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name) / "worktree"
        (self.tree / "deploy/mise-a-jour").mkdir(parents=True)
        self.script = self.tree / "deploy/mise-a-jour/staging.sh"
        self.state = self.tree / release_cutoff.STAGING_RETURN_STATE
        self.state.write_text(
            "ameesh-agents-2\tinstaller\t0123456789abcdef\t"
            "vm.sh agents retour\t/tmp/journal.jsonl\t" + "a" * 40 + "\n")
        self.env = dict(os.environ)
        # #5478: several tests call _return_after_stop directly; the return
        # then settles its units. Never read the runner's real
        # `systemctl --user`, unreadable in CI (drop=False, test red).
        patch = mock.patch.object(release_cutoff, "_poste_units", return_value=[])
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, body):
        self.script.write_text("#!/usr/bin/env bash\n" + body + "\n")
        self.script.chmod(0o755)

    def run_step(self, budget=120, **patches):
        with mock.patch.object(release_cutoff, "_poste_units", return_value=[]):
            with mock.patch.multiple(release_cutoff, **patches) if patches else \
                    mock.patch.object(release_cutoff, "STAGING_RETURN_MIN_S", 60.0):
                return release_cutoff._return_after_stop(
                    str(self.tree), "a" * 40, env=self.env, budget=budget)

    def test_a_return_longer_than_the_stop_grace_is_carried_to_the_end(self):
        self.write('sleep 0.4; echo "retour ok"; exit 0')
        with mock.patch.object(release_cutoff, "STAGING_RETURN_MIN_S", 0.1), \
             mock.patch.object(release_cutoff, "STAGING_KILL_GRACE_S", 0.1), \
             mock.patch.object(release_cutoff.staging_watch, "STOP_GRACE_S", 0.1):
            result = release_cutoff._return_after_stop(
                str(self.tree), "a" * 40, env=self.env, budget=120)
        self.assertTrue(result["ran"], result)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["drop"], result)
        self.assertIn("retour ok", result["note"])

    def test_a_failed_return_is_mailed_by_the_step(self):
        self.write('echo "retour apres arret en echec (marche manuelle remise au pilote)"; exit 1')
        result = self.run_step()
        self.assertTrue(result["ran"], result)
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["mailed"], result)
        self.assertTrue(result["drop"], result)

    def test_a_timed_out_return_is_left_to_the_manual_fallback(self):
        self.write("sleep 5")
        with mock.patch.object(release_cutoff, "STAGING_RETURN_MIN_S", 0.1):
            started = time.monotonic()
            result = release_cutoff._return_after_stop(
                str(self.tree), "a" * 40, env=self.env, budget=0.5)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3, "the bounded return must not hang")
        self.assertTrue(result["ran"], result)
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["mailed"], result)
        self.assertTrue(result["drop"], result)
        self.assertIn("depassement de la borne", result["note"])

    def test_absent_state_is_not_a_return(self):
        self.state.unlink()
        result = release_cutoff._return_after_stop(
            str(self.tree), "a" * 40, env=self.env, budget=120)
        self.assertFalse(result["ran"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["drop"])

    def test_a_restart_state_names_the_resume_not_a_return(self):
        """#11285 : l'etat d'une etape redemarrer interrompue est une reprise,
        pas un retour previous-sha."""
        self.state.write_text(
            "ameesh-agents-2\tredemarrer\t0123456789abcdef\t"
            "vm.sh agents redemarrer\t/tmp/journal.jsonl\t"
            + "a" * 40 + "\n")
        self.write('echo "reprise du redemarrage apres arret effectuee"; exit 0')
        result = self.run_step()
        self.assertTrue(result["ran"], result)
        self.assertTrue(result["ok"], result)
        self.assertIn("reprise apres arret: ok", result["note"])
        self.assertNotIn("retour apres arret", result["note"])

    def test_too_little_room_before_timeoutstart_mails(self):
        result = release_cutoff._return_after_stop(
            str(self.tree), "a" * 40, env=self.env, budget=1)
        self.assertFalse(result["ran"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["mailed"])
        self.assertIn("TimeoutStartSec", result["note"])


class SynchronousStopGuardTest(unittest.TestCase):
    """#5450: run_staging publishes `failed` only once the stop is proved.

    Otherwise the launcher's `running` snapshot keeps the shared guard, as in
    the elected executor: a second start (manual or elected) is refused.
    """

    RUN = "deadbeef"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-5450-garde-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.worktree = self.root / "worktree"
        script = self.worktree / "deploy/mise-a-jour/staging.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\n")
        from tests.test_4885_staging_exclusive import SharedLog
        self.log = SharedLog()
        store = types.SimpleNamespace(
            events=types.SimpleNamespace(record=self.log.record))
        patch = mock.patch.object(release_cutoff.staging_watch.storage, "of",
                                  return_value=store)
        patch.start()
        self.addCleanup(patch.stop)
        # The launcher's exclusive start, as staging.sh publishes it.
        release_cutoff.staging_watch.record(
            self.log, self.snapshot(self.RUN, "running"), exclusive=True)

    @staticmethod
    def snapshot(run, state):
        return dict(run=run, sha="a" * 40, state=state,
                    started=1, deadline=time.time() + 600)

    def run_stop(self, *, settle, retour):
        published = []

        class FakeProc:
            pid = 424244
            returncode = -15

            def __init__(self):
                self.calls = 0

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("bash", timeout, output=b"x")
                return "x", ""

        class Monitor:
            def __init__(self, db, run, **kwargs):
                self.db = db
                self.run = run

            def check(self, now=None):
                return "délai dépassé : figé"

            def stop(self, reason):
                published.append(reason)
                release_cutoff.staging_watch.record(
                    self.db, self.snapshot(self.run, "failed"))

        project = release_cutoff.ProjectRelease(
            name="ameesh", repo=str(self.root / "repo"), target="main",
            staging="deploy/mise-a-jour/staging.sh", github="manaty/ameesh",
            staging_topology=canon_staging.topology())
        with mock.patch.object(release_cutoff, "_worktree",
                               return_value=(str(self.root), str(self.worktree))), \
             mock.patch.object(release_cutoff, "_drop_worktree"), \
             mock.patch.object(release_cutoff, "_kill_group"), \
             mock.patch.object(release_cutoff.subprocess, "Popen",
                               return_value=FakeProc()), \
             mock.patch.object(release_cutoff, "_settle_poste_units",
                               return_value=settle), \
             mock.patch.object(release_cutoff, "_return_after_stop",
                               return_value=retour) as retour_call, \
             mock.patch.object(release_cutoff, "_manual_return_mail"), \
             mock.patch.object(release_cutoff.uuid, "uuid4",
                               return_value=types.SimpleNamespace(hex=self.RUN)), \
             mock.patch.object(release_cutoff.staging_watch, "Monitor", Monitor):
            with self.assertRaises(release_cutoff.TransientReleaseError) as caught:
                release_cutoff.run_staging(project, "a" * 40, [],
                                           state_dir=str(self.root),
                                           timeout_s=1, db=self.log)
        return str(caught.exception), retour_call, published

    def states(self):
        return {row["data"]["run"]: row["data"]["state"]
                for row in self.log.latest_type()}

    def assert_second_start_refused(self):
        with self.assertRaises(release_cutoff.staging_watch.Busy):
            release_cutoff.staging_watch.record(
                self.log, self.snapshot("second", "running"), exclusive=True)

    def test_unproved_units_keep_the_guard_and_refuse_a_second_start(self):
        message, retour, published = self.run_stop(
            settle=("... still running", False), retour=None)
        self.assertIn("garde partagee laissee running", message)
        self.assertEqual(published, [])
        self.assertFalse(retour.called)
        self.assertEqual(self.states()[self.RUN], "running")
        self.assert_second_start_refused()

    def test_unproved_return_keeps_the_guard_and_refuses_a_second_start(self):
        message, retour, published = self.run_stop(
            settle=("", True),
            retour=dict(ran=True, ok=False,
                        note="retour apres arret: echec", mailed=False,
                        drop=False, pid=424245))
        self.assertIn("garde partagee laissee running", message)
        self.assertIn("retour apres arret: echec", message)
        self.assertEqual(published, [])
        self.assertTrue(retour.called)
        self.assertEqual(self.states()[self.RUN], "running")
        self.assert_second_start_refused()


class PureReleaseTest(unittest.TestCase):
    def test_a_rerun_of_the_same_suite_is_not_ambiguous(self):
        same = {"runs": [_run(2, [_job("plan"), _job("tests")]),
                         _run(1, [_job("plan"), _job("tests")])]}
        self.assertIsNotNone(release_cutoff._full_suite_run(same))
        other = {"runs": [_run(2, [_job("plan")]), _run(1, [_job("tests")])]}
        self.assertIsNone(release_cutoff._full_suite_run(other))
        empty = {"runs": [_run(3, [])]}
        self.assertIsNone(release_cutoff._full_suite_run(empty))

    def test_version_bumps(self):
        self.assertEqual(release_cutoff.next_version("1.11.7"), "1.11.8")
        self.assertEqual(release_cutoff.next_version("1.11.7", bump="level", floor="minor"),
                         "1.12.0")
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.next_version("1.11.7", bump="level", floor="major")
        with self.assertRaises(release_cutoff.ReleaseError):
            release_cutoff.version_tuple("1.11")

    def test_due_window_and_recorded_cutoff(self):
        class Rules:
            timezone = "Europe/Paris"
            cutoffs = ("11:00", "23:00")

            def zone(self):
                return ZoneInfo(self.timezone)

            def cutoff(self, now):
                return _paris(11) if now >= _paris(11) else _paris(23, day=17)

        self.assertEqual(release_cutoff.due(Rules(), _paris(11, 5), {})["label"], "11:00")
        self.assertIsNone(release_cutoff.due(Rules(), _paris(11, 5),
                                             {"last_cutoff": _paris(11)}))
        self.assertTrue(release_cutoff.due(Rules(), _paris(12, 0), {})["missed"])
        self.assertIsNone(release_cutoff.due(Rules(), _paris(10, 59), {}))
        self.assertIsNone(release_cutoff.due(Rules(), _paris(18, 0), {}))

    def test_cutoff_slot_uses_the_compiled_label(self):
        class Rules:
            timezone = "Europe/Paris"
            cutoffs = ("11:00", "23:00")

            def zone(self):
                return ZoneInfo(self.timezone)

            def cutoff(self, now):
                return _paris(11)

        at, label = release_cutoff.cutoff_slot(Rules(), _paris(12))
        self.assertEqual((at, label), (_paris(11), "11:00"))


class ManualReturnRecipientTest(unittest.TestCase):
    """#7792 B : le courrier de marche manuelle, sans nom de persona.

    Le rôle se lit au registre : conception, puis orchestrateur ; sans porteur,
    la trace est écrite et l'échec n'est pas silencieux."""

    def test_design_role_absent_falls_back_to_the_orchestrator(self):
        listing = [{"name": "pilote-x", "roles": ["orchestrateur"]}]
        with mock.patch.object(registry, "overview", return_value=listing), \
             mock.patch.object(release_cutoff, "_return_state", return_value={}), \
             mock.patch.object(release_cutoff.mail, "send") as send:
            sent = release_cutoff._manual_return_mail(
                object(), "/nonexistent", None, "retour non conclu")
        self.assertTrue(sent)
        self.assertEqual(send.call_args.args[2], "pilote-x")

    def test_design_holder_wins_over_the_orchestrator(self):
        listing = [{"name": "conception-x", "roles": ["conception"]},
                   {"name": "pilote-x", "roles": ["orchestrateur"]}]
        with mock.patch.object(registry, "overview", return_value=listing), \
             mock.patch.object(release_cutoff, "_return_state", return_value={}), \
             mock.patch.object(release_cutoff.mail, "send") as send:
            sent = release_cutoff._manual_return_mail(
                object(), "/nonexistent", None, "retour non conclu")
        self.assertTrue(sent)
        self.assertEqual(send.call_args.args[2], "conception-x")

    def test_no_declared_holder_writes_a_trace_without_mail(self):
        with tempfile.TemporaryDirectory() as root:
            journal = os.path.join(root, "journal")
            with mock.patch.object(registry, "overview", return_value=[]), \
                 mock.patch.object(release_cutoff, "_return_state",
                                   return_value={"journal": journal}), \
                 mock.patch.object(release_cutoff.mail, "send") as send, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                sent = release_cutoff._manual_return_mail(
                    object(), "/nonexistent", None, "retour non conclu")
            with open(journal, encoding="utf-8") as fh:
                trace = fh.read()
        self.assertFalse(sent)
        send.assert_not_called()
        self.assertIn("marche manuelle non remise", trace)
        self.assertIn("marche manuelle non remise", err.getvalue())


class _VehicleDb:
    """Read-only DB double for #11019: packet vehicle marks, empty elsewhere."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def query(self, sql, params=()):
        self.calls.append((sql, params))
        if "work_items w" in sql and "work_item_events" in sql:
            return list(self.rows)
        return []


def _vehicle_row(pr, branch, head, *, repo="manaty/ameesh", note=None,
                 issue_ref=None, carrier_id=None, event_id=1, merged_sha=""):
    if note is None:
        note = ("auto-merge armed repo=%s pr=%d sha=%s base=main "
                "method=merge" % (repo, pr, head))
    return {"carrier_id": carrier_id or 20000 + pr,
            "branch": branch, "branch_head": head,
            "issue_ref": issue_ref, "event_id": event_id, "note": note,
            "merged_sha": merged_sha}


class SquashPacketTest(ReleaseFixtureMixin, unittest.TestCase):
    """#11019: a packet squash-merged on the target is seen by its PR number.

    The registry knows the packet carriers (`integration/paquet*` work items)
    and the PR number pinned by their journal marks. A subject ending `(#N)`
    is a packet only when N is such a carrier of this repository AND the
    detected commit SHA equals the carrier's recorded merge SHA (proof of
    merge of that PR); a later ordinary commit that merely cites `(#N)` or a
    PR of another repository is never counted (B cx2, gel 57774)."""

    def setUp(self):
        super().setUp()
        self.base_sha = self.git(self.seed, "rev-parse", "v1.11.7^{commit}")

    def packet_rules(self):
        return types.SimpleNamespace(
            on_packet_merge=True, release_debounce_seconds=300, cutoffs=(),
            zone=lambda: ZoneInfo("Europe/Paris"))

    def squash(self, subject, *, at="2026-10-18T12:00:00+0200", filename=None):
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": at}):
            self.write(filename or "squash-change.txt", subject + "\n")
            sha = self.commit(subject)
        self.git(self.seed, "push", "-q", "origin", "main")
        self.git(self.clone, "fetch", "-q", "origin")
        return sha, datetime.fromisoformat(at).timestamp()

    def test_squash_without_packet_in_subject_is_recognized_from_registry(self):
        sha, at = self.squash(
            "Fix dated basket branch cleanup attribution (#8085)",
            filename="squash-8085.txt")
        # a real squash is a single-parent commit, not a merge commit
        self.assertEqual(
            len(self.git(self.seed, "rev-list", "--parents", "-n", "1", sha).split()), 2)
        head = "b9ab57bd8faf1b2f6f0f88f1c278f617a7b36787"
        db = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", head, merged_sha=sha)])
        merge = release_cutoff.last_packet_merge(
            str(self.clone), "origin/main", db=db, repository="manaty/ameesh")
        self.assertEqual(merge, {"sha": sha, "at": at, "pr": 8085})
        slot = release_cutoff.release_slot(
            self.project, self.packet_rules(), at + 301, fetched=True, db=db)
        self.assertEqual(slot, (at, "paquet #8085"))

    def test_squash_with_packet_title_is_recognized_from_registry(self):
        sha, at = self.squash(
            "Paquet h-20261222-04 — 4 unités sur main 3b10e8b5cfc7 (#8089)",
            filename="squash-8089.txt")
        head = "d39e2b3c46dd47b9277c08334cbfae493dfba18a"
        db = _VehicleDb([_vehicle_row(
            8089, "integration/paquet-h-20261222-04", head, merged_sha=sha)])
        merge = release_cutoff.last_packet_merge(
            str(self.clone), "origin/main", db=db, repository="manaty/ameesh")
        self.assertEqual(merge, {"sha": sha, "at": at, "pr": 8089})
        slot = release_cutoff.release_slot(
            self.project, self.packet_rules(), at + 301, fetched=True, db=db)
        self.assertEqual(slot, (at, "paquet #8089"))

    def test_a_non_packet_squash_is_never_counted(self):
        base = self.base_sha
        self.git(self.seed, "checkout", "-q", "-b", "only-squash", base)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T12:00:00+0200"}):
            self.write("squash-unknown.txt", "x\n")
            self.commit("Paquet h-inconnu — 2 unités (#9999)")
        db = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", "a" * 40)])
        self.assertIsNone(release_cutoff.last_packet_merge(
            str(self.seed), "only-squash", db=db, repository="manaty/ameesh"))
        self.git(self.seed, "checkout", "-q", "-b", "mismatch", base)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T13:00:00+0200"}):
            self.write("squash-mismatch.txt", "x\n")
            self.commit("Fix something (#8085)")
        mismatch = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", "a" * 40,
            repo="manaty/other")])
        self.assertIsNone(release_cutoff.last_packet_merge(
            str(self.seed), "mismatch", db=mismatch,
            repository="manaty/ameesh"))
        # a known packet PR is not enough: the SHA must match its recorded merge
        self.git(self.seed, "checkout", "-q", "-b", "noproof", base)
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T14:00:00+0200"}):
            self.write("squash-noproof.txt", "x\n")
            self.commit("Fix citing packet (#8085)")
        for merged_sha in ("", "b" * 40):
            with self.subTest(merged_sha=merged_sha):
                noproof = _VehicleDb([_vehicle_row(
                    8085, "integration/paquet-h-20261222-03", "a" * 40,
                    merged_sha=merged_sha)])
                self.assertIsNone(release_cutoff.last_packet_merge(
                    str(self.seed), "noproof", db=noproof,
                    repository="manaty/ameesh"))

    def test_a_later_ordinary_commit_citing_the_pr_is_not_a_new_packet(self):
        sha, at = self.squash(
            "Fix dated basket branch cleanup attribution (#8085)",
            filename="squash-real-8085.txt")
        ordinary, at2 = self.squash(
            "Follow-up docs citing #8085 (#8085)",
            at="2026-10-18T13:00:00+0200", filename="squash-later-8085.txt")
        head = "b9ab57bd8faf1b2f6f0f88f1c278f617a7b36787"
        db = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", head, merged_sha=sha)])
        merge = release_cutoff.last_packet_merge(
            str(self.clone), "origin/main", db=db, repository="manaty/ameesh")
        self.assertEqual(merge, {"sha": sha, "at": at, "pr": 8085})
        slot = release_cutoff.release_slot(
            self.project, self.packet_rules(), at2 + 301, fetched=True, db=db)
        self.assertEqual(slot, (at, "paquet #8085"))
        gate = release_cutoff._packet_gate(
            self.cfg, db, self.project, self.packet_rules(), now=at2 + 301,
            force=False, state={}, state_slot={"last_cutoff": at}, leased=True)
        self.assertEqual(gate["result"], "already-recorded")
        self.assertEqual(gate["packet_merge"], sha)
        self.assertEqual(gate["cutoff_at"], at)
        # the later ordinary commit gets no packet and no manifest
        with mock.patch("ameesh.packet_snapshot.lookup", return_value=None):
            packets, direct = release_cutoff.packets_between(
                str(self.clone), sha, ordinary, db=db, target_branch="main",
                repository="manaty/ameesh")
        self.assertEqual(packets, [])
        self.assertEqual(direct, [])

    def test_auto_merge_merged_commit_mark_is_a_merge_proof(self):
        sha, at = self.squash(
            "Fix dated basket branch cleanup attribution (#8085)",
            filename="squash-marker-8085.txt")
        head = "b9ab57bd8faf1b2f6f0f88f1c278f617a7b36787"
        note = ("auto-merge merged repo=manaty/ameesh pr=8085 sha=%s base=main "
                "commit=%s — merged by ameesh into main at its published head, "
                "gates green" % (head, sha))
        db = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", head, note=note)])
        merge = release_cutoff.last_packet_merge(
            str(self.clone), "origin/main", db=db, repository="manaty/ameesh")
        self.assertEqual(merge, {"sha": sha, "at": at, "pr": 8085})

    def test_packets_between_reads_a_squash_packet_receipt_and_units(self):
        sha, _at = self.squash(
            "Fix dated basket branch cleanup attribution (#8085)",
            filename="squash-receipt.txt")
        latest, _at2 = self.squash(
            "Paquet h-inconnu — 1 unité (#9999)",
            at="2026-10-18T13:00:00+0200", filename="squash-unknown2.txt")
        head = "b9ab57bd8faf1b2f6f0f88f1c278f617a7b36787"
        db = _VehicleDb([_vehicle_row(
            8085, "integration/paquet-h-20261222-03", head, merged_sha=sha)])
        receipt = {
            "id": 1708, "head_sha": head, "base_sha": "c" * 40,
            "payload": {
                "version": 1, "manifest": MANIFEST,
                "units": [{"work_item_id": 2000, "unit_sha": "d" * 40},
                          {"work_item_id": 2002, "unit_sha": "e" * 40}],
            },
        }
        calls = []

        def lookup(**kwargs):
            calls.append(kwargs)
            return receipt if kwargs.get("head") == head else None

        with mock.patch("ameesh.packet_snapshot.lookup", side_effect=lookup):
            packets, direct = release_cutoff.packets_between(
                str(self.clone), self.base_sha, latest, db=db,
                target_branch="main", repository="manaty/ameesh")
        by_pr = {packet.pr: packet for packet in packets}
        self.assertIn(8085, by_pr)
        packet = by_pr[8085]
        self.assertEqual(packet.branch, "integration/paquet-h-20261222-03")
        self.assertEqual(packet.units, [2000, 2002])
        self.assertEqual(packet.manifest, "packet-snapshot:1708")
        self.assertNotIn(9999, by_pr)
        self.assertEqual(by_pr[100].branch, "integration/paquet-h-test")
        called = [kwargs for kwargs in calls if kwargs.get("head") == head]
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["db"], db)
        self.assertEqual(called[0]["repository"], "manaty/ameesh")
        self.assertEqual(called[0]["branch"],
                         "integration/paquet-h-20261222-03")
        self.assertEqual(called[0]["target"], "main")

    def test_packet_gate_opens_a_slot_on_a_known_squash_packet(self):
        sha, at = self.squash(
            "Paquet h-20261222-04 — 4 unités sur main 3b10e8b5cfc7 (#8089)",
            filename="squash-gate.txt")
        head = "d39e2b3c46dd47b9277c08334cbfae493dfba18a"
        db = _VehicleDb([_vehicle_row(
            8089, "integration/paquet-h-20261222-04", head, merged_sha=sha)])
        gate = release_cutoff._packet_gate(
            self.cfg, db, self.project, self.packet_rules(), now=at + 301,
            force=False, state={}, state_slot={}, leased=True)
        self.assertEqual(gate["at"], at)
        self.assertEqual(gate["label"], "paquet #8089")
        self.assertEqual(gate["merge"], sha)
        self.assertEqual(gate["head"], sha)

    def test_ci_label_mark_without_repo_is_attributed_by_issue_ref(self):
        head = "a" * 40
        row = _vehicle_row(
            8089, "integration/paquet-h-20261222-04", head,
            note=("ci-label reserve pr=8089 label=ci-full-%s sha=%s base=%s "
                  "mode=full" % (head, head, "0" * 40)),
            issue_ref="manaty/ameesh#8090", event_id=5)
        db = _VehicleDb([row])
        vehicles = release_cutoff._packet_vehicles(db, "manaty/ameesh")
        self.assertEqual(set(vehicles), {8089})
        self.assertEqual(vehicles[8089]["branch"],
                         "integration/paquet-h-20261222-04")
        self.assertEqual(vehicles[8089]["head"], head)
        self.assertEqual(vehicles[8089]["merged_shas"], frozenset())
        self.assertEqual(
            release_cutoff._packet_vehicles(db, "manaty/nexlink"), {})


if __name__ == "__main__":
    unittest.main()

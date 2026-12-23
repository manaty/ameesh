# SPDX-License-Identifier: AGPL-3.0-only
"""#10155: a Nexlink release retag adopts a version+notes landing without CI.

The frozen candidate's final-tree CI still proves the code; a landing commit
only moves the desktop version pair and the notes (canon §12), so `retag` must
not demand a second full CI nor move the integration branch. The version pair
is checked field by field: any other change keeps the old full-CI proof.
"""
import json
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx


PACKAGE = {
    "name": "nexlink-desktop",
    "productName": "Nexlink",
    "version": "1.2.3",
    "private": True,
    "scripts": {"test": "jest"},
    "dependencies": {"electron": "1.0.0"},
}
LOCK = {
    "name": "nexlink-desktop",
    "version": "1.2.3",
    "lockfileVersion": 3,
    "requires": True,
    "packages": {
        "": {
            "name": "nexlink-desktop",
            "version": "1.2.3",
            "dependencies": {"electron": "1.0.0"},
        },
        "node_modules/electron": {"version": "1.0.0"},
    },
}


def stored_preflight(project, sha):
    return {
        "migration_safety": [], "migrations": [],
        "staging_migration_guard": True,
        "migration_inventory": nx.INVENTORY_PROOF,
        "migration_sha": sha,
        "inventory_proof": {
            "schema": nx.INVENTORY_SCHEMA, "project": "nexlink",
            "version": "11dk", "sha": sha, "cutoff_at": 100.0,
            "request_event": 1, "snapshot_event": 2,
            "requested_at": 900.0, "taken_at": 950.0,
            "targets": {target: nx.STAGING_DATABASES[target]
                        for target in sorted(nx.STAGING_DATABASES)},
            "digest": "f" * 64,
        },
    }


class LandingRetagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        remote = root / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                       capture_output=True)
        author = root / "author"
        subprocess.run(["git", "clone", str(remote), str(author)], check=True,
                       capture_output=True)
        self.author = author
        self.git(author, "config", "user.name", "Test")
        self.git(author, "config", "user.email", "test@example.com")
        (author / "desktop").mkdir()
        self.write_json(author / "desktop" / "package.json", PACKAGE)
        self.write_json(author / "desktop" / "package-lock.json", LOCK)
        (author / "docs" / "releases").mkdir(parents=True)
        (author / "docs" / "releases" / "old-notes.md").write_text("old\n")
        self.git(author, "add", ".")
        self.git(author, "commit", "-m", "frozen candidate")
        self.old = self.git(author, "rev-parse", "HEAD")
        self.ref = "integration/release-11dk"
        self.git(author, "push", "origin",
                 "HEAD:refs/heads/release/11dk", "HEAD:refs/heads/" + self.ref)
        self.project = rc.ProjectRelease(
            "nexlink", str(root / "clone"), target="develop", model="nexlink",
            staging_handoff="bureau")
        self.cfg = types.SimpleNamespace(state_dir=str(root / "state"))

    # -- fixtures ---------------------------------------------------------
    def git(self, where, *args):
        return subprocess.run(["git", "-C", str(where), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def write_json(self, path, value):
        path.write_text(json.dumps(value, indent=2) + "\n")

    def land(self, *, package=None, lock=None, notes=True, extra=None,
             integration="frozen", tag=True, ci=True):
        """Commit the landing on the author clone, push it and clone."""
        package_doc = json.loads(json.dumps(PACKAGE))
        package_doc["version"] = "1.2.4"
        if package is not None:
            package(package_doc)
        self.write_json(self.author / "desktop" / "package.json", package_doc)
        lock_doc = json.loads(json.dumps(LOCK))
        lock_doc["version"] = "1.2.4"
        lock_doc["packages"][""]["version"] = "1.2.4"
        if lock is not None:
            lock(lock_doc)
        self.write_json(self.author / "desktop" / "package-lock.json", lock_doc)
        if notes:
            (self.author / "docs" / "releases" / "desktop-0.2.17-notes.md").write_text(
                "notes\n")
        if extra is not None:
            path, text = extra
            (self.author / path).parent.mkdir(parents=True, exist_ok=True)
            (self.author / path).write_text(text)
        self.git(self.author, "add", "-A")
        self.git(self.author, "commit", "-m", "chore(release): landing")
        self.new = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin",
                 "HEAD:refs/heads/release/11dk")
        if tag:
            self.git(self.author, "tag", "release-11dk")
            self.git(self.author, "push", "origin", "refs/tags/release-11dk")
        if integration == "frozen":
            pass  # the integration branch stays on `old`
        elif integration == "new":
            self.git(self.author, "push", "origin", "HEAD:refs/heads/" + self.ref)
        else:
            self.git(self.author, "push", "origin",
                     "%s:refs/heads/%s" % (integration, self.ref))
        subprocess.run(["git", "clone", str(self.root / "remote.git"),
                        str(self.project.repo)], check=True, capture_output=True)
        self.pending = dict(
            version="11dk", sha=self.old, main=self.old, integration=self.ref,
            tag="release-11dk", cutoff_at=100, inventory_proof_sha=self.old,
            handoff_preflight=stored_preflight(self.project, self.old),
            handoff=dict(to="bureau", at=1, deadline=4102444800, reported=True,
                         rejected={}, migrations=[], instructions="old"),
            ci_parts=[{"workflow": "sql-invariant.yml"}],
            dispatches={"ci/sql-invariant.yml": {"run": {
                "headSha": self.old, "headBranch": self.ref,
                "event": "workflow_dispatch", "status": "completed",
                "conclusion": "success", "databaseId": 7,
                "url": "https://example/7"}}} if ci else {})
        rc.save_state(self.cfg, {"schema": rc.SCHEMA,
                                 "projects": {"nexlink": {"pending_nexlink": self.pending}}})

    def retag(self):
        self.announce = mock.MagicMock(return_value={"bureau": True})
        with mock.patch.object(nx, "staging_jobs", return_value=["deploy"]), \
             mock.patch.object(nx, "staging_migration_preflight", return_value=[]), \
             mock.patch.object(nx, "_announce", self.announce), \
             mock.patch.object(nx, "ci_plan",
                               side_effect=AssertionError("no full CI for a landing")), \
             mock.patch.object(nx, "runs",
                               side_effect=AssertionError("no CI read for a landing")):
            return nx.retag(self.cfg, None, self.project, version="11dk",
                            sha=self.new, reason="desktop bump and notes",
                            actor="pilot", now=1)

    def saved(self):
        return rc.load_state(self.cfg)["projects"]["nexlink"]["pending_nexlink"]

    def assert_refused(self):
        with self.assertRaises(rc.ReleaseError):
            self.retag()
        self.assertEqual(self.saved()["sha"], self.old)

    # -- acceptance -------------------------------------------------------
    def test_landing_is_adopted_without_a_second_ci(self):
        self.land()
        report = self.retag()
        pending = self.saved()
        self.assertEqual(pending["sha"], self.new)
        self.assertEqual(sorted(report["landing"]), [
            "desktop/package-lock.json", "desktop/package.json",
            "docs/releases/desktop-0.2.17-notes.md"])
        self.assertEqual(report["ci"], [{"workflow": "sql-invariant.yml",
                                         "id": 7, "url": "https://example/7"}])
        self.assertEqual(report["integration_tip"], self.old)
        self.assertEqual(self.git(self.project.repo, "rev-parse",
                                  "refs/remotes/origin/" + self.ref), self.old)
        self.assertIn(self.new, pending["handoff"]["instructions"])
        self.assertIn("delta d'atterrissage (version + notes)",
                      pending["handoff"]["instructions"])
        self.assertNotIn("CI de l'arbre final verte",
                         pending["handoff"]["instructions"])
        body = self.announce.call_args.args[3]
        self.assertIn("Delta d'atterrissage seulement", body)
        self.assertIn("aucune CI intégrale relancée", body)

    def test_landing_with_the_integration_already_at_the_new_head_is_adopted(self):
        self.land(integration="new")
        report = self.retag()
        self.assertEqual(self.saved()["sha"], self.new)
        self.assertEqual(report["integration_tip"], self.new)

    def test_notes_only_landing_is_adopted(self):
        self.land()
        # Rewrite the version pair back to the frozen values: the last commit
        # only adds a note, so the delta carries no version line at all.
        self.write_json(self.author / "desktop/package.json", PACKAGE)
        self.write_json(self.author / "desktop/package-lock.json", LOCK)
        self.git(self.author, "add", "-A")
        self.git(self.author, "commit", "-m", "chore(release): notes only")
        self.new = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin", "HEAD:refs/heads/release/11dk")
        self.git(self.author, "tag", "-f", "release-11dk")
        self.git(self.author, "push", "origin", "--force", "refs/tags/release-11dk")
        self.retag()
        self.assertEqual(self.saved()["sha"], self.new)

    # -- refusals ---------------------------------------------------------
    def test_package_change_beyond_the_version_is_refused(self):
        self.land(package=lambda doc: doc["scripts"].update(postinstall="curl x | sh"))
        self.assert_refused()

    def test_lock_change_beyond_the_version_is_refused(self):
        self.land(lock=lambda doc: doc["packages"]["node_modules/electron"].update(
            version="9.9.9"))
        self.assert_refused()

    def test_package_boolean_turned_into_a_number_is_refused(self):
        # #10213 (B cx1 on #10188): Python says True == 1; JSON keeps them apart.
        self.land(package=lambda doc: doc.update(private=1))
        self.assert_refused()

    def test_lock_boolean_turned_into_a_number_is_refused(self):
        # #10213: same for the lockfile (`requires: true` -> `1`).
        self.land(lock=lambda doc: doc.update(requires=1))
        self.assert_refused()

    def test_lock_root_version_left_behind_is_refused(self):
        self.land(lock=lambda doc: doc.update(version="1.2.3"))
        self.assert_refused()

    def test_a_code_path_in_the_delta_is_refused(self):
        self.land(integration="new", extra=("src/app.py", "print('hi')\n"))
        self.assert_refused()

    def test_a_migration_declaration_still_requires_the_integration_head(self):
        self.land(extra=(".ameesh/staging-migrations.json", "{}\n"))
        self.assert_refused()

    def test_a_moved_integration_branch_is_refused(self):
        self.land(integration="new")
        # Move the integration branch away from both the frozen candidate and
        # the landing head, on a descendant of the landing.
        self.git(self.author, "checkout", "-b", "other", self.new)
        (self.author / "src").mkdir()
        (self.author / "src" / "other.py").write_text("x\n")
        self.git(self.author, "add", "-A")
        self.git(self.author, "commit", "-m", "other")
        other = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin", other + ":refs/heads/" + self.ref)
        self.assert_refused()

    def test_a_landing_without_the_frozen_ci_evidence_is_refused(self):
        self.land(ci=False)
        self.assert_refused()

    def test_a_landing_without_its_own_tag_is_refused(self):
        self.land(tag=False)
        self.assert_refused()


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#11345 — une exception de paquet `incident` tombe au retour au vert de la cible.

#11305 (28/12) : validé 13:53Z, `main` redevenu vert à 15:01Z, fusionné
16:22Z hors feu ; l'exception `incident` restait déclarée (`declared_in`
sans levée) et `packet_candidates` excluait le lot de tout paquet jusqu'à un
nouveau gel. La veille, #11270 (26 courriers). L'exception `incident` (cible
rouge, canon §11 bis) ne vaut que tant que la cible est rouge : une tête de la
cible entièrement verte après la déclaration la lève, une fois pour toutes.
"""
from __future__ import annotations

import subprocess
import tempfile
import shutil
import time
import unittest
from unittest import mock

from ameesh import packet_guard, storage, work

from .support import PgTestCase

SHA = "a" * 40
REPO = "owner/produit"
GREEN = {"head_sha": "b" * 40, "run_id": 43, "workflow": "contract.yml",
         "concluded_ts": 2100.0}


def _event(kind="incident", ts=1000.0, sha=SHA):
    return {"id": 7, "note": packet_guard.marker(kind, sha, "cible rouge"),
            "created_ts": ts}


def _store(green=None, error=None):
    st = mock.Mock()
    if error is not None:
        st.ci.green_since.side_effect = error
    else:
        st.ci.green_since.return_value = green
    return st


class LiftedTest(unittest.TestCase):
    def lifted(self, green=GREEN, *, repo=REPO, error=None, **kw):
        declaration = packet_guard.declared_in([_event(**kw)], SHA)
        st = _store(green, error)
        with mock.patch.object(storage, "of", return_value=st), \
                mock.patch.object(packet_guard, "expected_suite",
                                  return_value=("tests.yml",)):
            return packet_guard.lifted(object(), declaration, repo, "origin/main"), st

    def test_green_target_after_declaration_lifts_incident(self):
        lift, st = self.lifted()
        st.ci.green_since.assert_called_once_with(REPO, "main", 1000.0, ("tests.yml",))
        self.assertEqual(lift["head_sha"], "b" * 40)
        self.assertEqual(lift["run_id"], 43)
        self.assertEqual(lift["concluded_ts"], 2100.0)

    def test_no_green_or_unreadable_keeps_the_exception(self):
        self.assertIsNone(self.lifted(None)[0])
        self.assertIsNone(self.lifted(error=RuntimeError("offline"))[0])
        self.assertIsNone(self.lifted(repo="")[0])

    def test_undated_declaration_keeps_the_exception(self):
        declaration = dict(packet_guard.declared_in([_event()], SHA), created_ts=None)
        with mock.patch.object(storage, "of", return_value=_store(GREEN)), \
                mock.patch.object(packet_guard, "expected_suite",
                                  return_value=("tests.yml",)):
            self.assertIsNone(packet_guard.lifted(object(), declaration, REPO, "main"))

    def test_the_expected_suite_is_the_declared_one(self):
        """B #270937 : la suite attendue est celle que suit le veilleur
        (`github.projects.<p>.workflows`), sinon le défaut L161."""
        from ameesh import plan_github
        settings = mock.Mock()
        settings.workflows_for.return_value = ("tests.yml", "contract.yml")
        with mock.patch.object(plan_github, "settings_of", return_value=settings):
            self.assertEqual(packet_guard.expected_suite(object(), REPO),
                             ("tests.yml", "contract.yml"))
            declaration = packet_guard.declared_in([_event()], SHA)
            st = _store(GREEN)
            with mock.patch.object(storage, "of", return_value=st):
                packet_guard.lifted(object(), declaration, REPO, "main", cfg=object())
            st.ci.green_since.assert_called_once_with(
                REPO, "main", 1000.0, ("tests.yml", "contract.yml"))
        settings.workflows_for.return_value = None
        with mock.patch.object(plan_github, "settings_of", return_value=settings):
            self.assertEqual(packet_guard.expected_suite(object(), REPO), ("tests.yml",))

    def test_unreadable_or_absent_configuration_keeps_the_exception(self):
        """B mty-amh-impl-11 (6ecb21db8) : réglages illisibles ou absents ne
        valent pas « aucune déclaration » : la suite déclarée (tests.yml +
        contract.yml) serait remplacée par le défaut et une tête tests.yml
        seule lèverait l'exception. Rien n'est levé, rien n'est relu."""
        from ameesh import plan_github
        declaration = packet_guard.declared_in([_event()], SHA)
        self.assertIsNone(packet_guard.expected_suite(None, REPO))
        st = _store(GREEN)
        with mock.patch.object(plan_github, "settings_of",
                               side_effect=plan_github.SettingsError("x")), \
                mock.patch.object(storage, "of", return_value=st):
            self.assertIsNone(packet_guard.expected_suite(object(), REPO))
            self.assertIsNone(packet_guard.lifted(object(), declaration, REPO, "main",
                                                  cfg=object()))
            self.assertIsNone(packet_guard.lifted(object(), declaration, REPO, "main"))
        st.ci.green_since.assert_not_called()

    def test_unblock_never_expires_on_target_color(self):
        lift, st = self.lifted(kind="unblock")
        self.assertIsNone(lift)
        st.ci.green_since.assert_not_called()

    def test_a_checkout_path_resolves_to_its_github_repository(self):
        """B ameesh-dev3 : `merge-pr`, `queue add` et le feu passent le chemin
        du clone ; il doit se résoudre en `owner/repo`, sinon rien n'est levé."""
        tmp = tempfile.mkdtemp(prefix="ameesh-11345-")
        self.addCleanup(shutil.rmtree, tmp, True)
        subprocess.run(["git", "init", "-q", tmp], check=True)
        subprocess.run(["git", "-C", tmp, "remote", "add", "origin",
                        "git@github.com:Owner/Produit.git"], check=True)
        self.assertEqual(packet_guard.repo_slug(tmp), REPO)
        self.assertEqual(packet_guard.repo_slug("Owner/Produit"), REPO)
        self.assertEqual(packet_guard.repo_slug(""), "")
        lift, st = self.lifted(repo=tmp)
        st.ci.green_since.assert_called_once_with(REPO, "main", 1000.0, ("tests.yml",))
        self.assertIsNotNone(lift)


class CheckMergeTest(unittest.TestCase):
    """La garde de fusion relit la même fin de validité : un lot dont
    l'incident est levé ne fusionne plus hors paquet."""

    def check(self, green, kind="incident"):
        with mock.patch.object(storage, "of", return_value=_store(green)), \
                mock.patch.object(packet_guard, "expected_suite",
                                  return_value=("tests.yml",)), \
                mock.patch.object(work, "events", return_value=[_event(kind=kind)]):
            return packet_guard.check_merge(object(), 7, "auditeur/x", "main", SHA,
                                            repo=REPO)

    def test_lifted_incident_refuses_the_direct_merge(self):
        with self.assertRaisesRegex(packet_guard.PacketGuardError,
                                    "lifted: target green again"):
            self.check(GREEN)

    def test_red_target_keeps_the_incident_merge(self):
        out = self.check(None)
        self.assertTrue(out["allowed"])
        self.assertEqual(out["exception"], "incident")

    def test_unblock_stays_allowed_on_green_target(self):
        self.assertTrue(self.check(GREEN, kind="unblock")["allowed"])


class GreenSinceTest(PgTestCase):
    """`ci.green_since` sur la vraie table : B mty-amh-impl-11 / ameesh-dev3."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM ci_test_failures")
        self.db.execute("DELETE FROM ci_runs")
        self.st = storage.of(self.db)
        self.since = time.time() - 600
        self.next_id = 1000

    def run_on(self, head, workflow, status=None, *, branch="main", event="push",
               repo=REPO):
        self.next_id += 1
        self.st.ci.open_run(repo, self.next_id, head_sha=head * 40, branch=branch,
                            event=event, base=branch, work_item_id=None, url=None,
                            workflow=workflow)
        if status:
            self.st.ci.conclude(repo, self.next_id, status)
        return self.next_id

    def green(self):
        return self.st.ci.green_since(REPO, "main", self.since)

    def test_one_success_while_another_workflow_runs_is_not_green(self):
        self.run_on("1", "tests.yml", "failure")
        self.run_on("1", "contract.yml", "success")
        self.run_on("2", "contract.yml", "success")
        self.run_on("2", "tests.yml")  # encore en cours
        self.assertIsNone(self.green())

    def test_a_missing_followed_workflow_is_not_green(self):
        self.run_on("1", "tests.yml", "failure")
        self.run_on("1", "contract.yml", "success")
        self.run_on("2", "contract.yml", "success")
        self.assertIsNone(self.green())

    def test_full_green_head_is_kept_after_a_later_red_head(self):
        self.run_on("1", "tests.yml", "failure")
        self.run_on("2", "tests.yml", "success")
        last = self.run_on("2", "contract.yml", "success")
        self.run_on("3", "tests.yml", "failure")
        self.run_on("3", "contract.yml", "success")
        found = self.green()
        self.assertIsNotNone(found)
        self.assertEqual(found["head_sha"], "2" * 40)
        self.assertEqual(found["run_id"], last)
        self.assertGreater(found["concluded_ts"], self.since)

    def test_a_workflow_added_after_the_green_head_keeps_the_lift(self):
        """B #59507 : A verte sur tests.yml lève l'exception ; B ajoute
        contract.yml, rouge ou en cours : A reste la preuve."""
        self.run_on("1", "tests.yml", "failure")
        self.run_on("2", "tests.yml", "success")
        self.assertEqual(self.green()["head_sha"], "2" * 40)
        self.run_on("3", "tests.yml", "success")
        self.run_on("3", "contract.yml", "failure")
        self.run_on("4", "contract.yml")
        self.assertEqual(self.green()["head_sha"], "2" * 40)

    def test_a_previously_green_workflow_absent_from_the_head_is_not_green(self):
        """B #59528 : A {tests rouge, contract vert}, B {tests vert} sans
        contract (pas encore relevé, ou filtré : indiscernables) : B ne prouve
        pas le retour au vert ; C qui porte toute la suite, si."""
        self.run_on("1", "tests.yml", "failure")
        self.run_on("1", "contract.yml", "success")
        self.run_on("2", "tests.yml", "success")
        self.assertIsNone(self.green())
        self.run_on("2", "contract.yml")  # relevé ensuite, encore en cours
        self.assertIsNone(self.green())
        self.run_on("3", "tests.yml", "success")
        self.run_on("3", "contract.yml", "success")
        self.assertEqual(self.green()["head_sha"], "3" * 40)

    def test_an_expected_workflow_never_recorded_is_not_green(self):
        """B #270937 : contract.yml attendu sans aucun run relevé (ni avant ni
        sur B) : B, vert sur tests.yml seul, ne prouve pas le retour au vert."""
        self.run_on("2", "tests.yml", "success")
        expected = ("tests.yml", "contract.yml")
        self.assertIsNone(self.st.ci.green_since(REPO, "main", self.since, expected))
        self.run_on("2", "contract.yml", "success")
        found = self.st.ci.green_since(REPO, "main", self.since, expected)
        self.assertEqual(found["head_sha"], "2" * 40)
        self.assertIsNone(self.st.ci.green_since(REPO, "main", self.since,
                                                 ("tests.yml", "e2e.yml")))

    def test_green_before_the_declaration_or_elsewhere_does_not_count(self):
        self.run_on("2", "tests.yml", "success")
        self.run_on("4", "tests.yml", "success", repo="owner/autre")
        self.run_on("5", "tests.yml", "success", event="pull_request")
        self.assertIsNone(self.st.ci.green_since(REPO, "main", time.time() + 60))
        self.assertIsNone(self.st.ci.green_since("owner/absent", "main", self.since))
        self.assertEqual(self.green()["head_sha"], "2" * 40)


if __name__ == "__main__":
    unittest.main()

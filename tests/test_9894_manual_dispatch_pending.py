# SPDX-License-Identifier: AGPL-3.0-only
"""#9894 — un workflow lancé à la main en cours ne retient pas la release.

main @ 2a539560a (06/12 01:46Z) : « tests » vert, mais « carte » (mesure
psycopg) et « disque CI » (job en file), tous deux `workflow_dispatch`,
étaient en cours ; `ci_reading` rendait `green=False`. Canon §3 : un check
facultatif en attente ne retient pas la release.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import radar, release_cutoff

from . import test_2448_release_cutoff as fixture
from . import test_l160g_nexlink as l160g
from .test_3530_ci_nonconclusive_dedup import rollup


def green_suite(*extra):
    return {"runs": [fixture._run(600, [fixture._job("plan"), fixture._job("tests")]),
                     *extra]}


class ManualDispatchTest(unittest.TestCase):

    project = release_cutoff.ProjectRelease("ameesh", "/unused", github="acme/project")

    def read(self, data, reading, required=()):
        with mock.patch.object(release_cutoff, "required_checks", return_value=required), \
                mock.patch.object(release_cutoff.radar, "commit_ci", return_value=reading), \
                mock.patch.object(release_cutoff, "suite_reading", return_value=data):
            return release_cutoff.ci_reading(self.project, "a" * 40)

    def test_a_queued_manual_dispatch_leaves_a_green_head_green(self):
        data = green_suite(
            fixture._run(601, [fixture._job("psycopg 3/16", None, "in_progress")],
                         workflow="carte", event="workflow_dispatch", conclusion=""),
            fixture._run(602, [fixture._job("ameesh-ci-3", None, "queued")],
                         workflow="disque CI", event="workflow_dispatch", conclusion=""))
        reading = self.read(data, rollup(pending=["carte", "disque CI"], events={
            "carte": "workflow_dispatch", "disque CI": "workflow_dispatch"}))
        self.assertTrue(reading["green"], reading)
        self.assertTrue(release_cutoff.reading_is_green(reading))
        self.assertEqual(reading["pending"], [])
        self.assertEqual(reading["inconclusive"], [])
        self.assertEqual(reading["manual_pending"], ["carte", "disque CI"])

    def test_a_dispatch_after_a_scheduled_or_pr_run_leaves_the_head_green(self):
        # Avis B d'ameesh-dev3 : carte et disque CI ont aussi `schedule` (et
        # carte `pull_request`) ; la tête d'incident a reçu le schedule
        # disque CI 47597945610 après le dispatch 47594116901.
        data = green_suite(
            fixture._run(601, [fixture._job("psycopg 1/16")],
                         workflow="carte", event="pull_request"),
            fixture._run(603, [fixture._job("psycopg 3/16", None, "in_progress")],
                         workflow="carte", event="workflow_dispatch", conclusion=""),
            fixture._run(602, [fixture._job("ameesh-ci-3")],
                         workflow="disque CI", event="schedule"),
            fixture._run(604, [fixture._job("ameesh-ci-3", None, "queued")],
                         workflow="disque CI", event="workflow_dispatch", conclusion=""))
        reading = self.read(data, rollup(pending=["carte", "disque CI"], events={
            "carte": "workflow_dispatch", "disque CI": "workflow_dispatch"}))
        self.assertTrue(reading["green"], reading)
        self.assertEqual(reading["manual_pending"], ["carte", "disque CI"])

    def test_a_queued_scheduled_run_leaves_the_head_green(self):
        data = green_suite(
            fixture._run(602, [fixture._job("ameesh-ci-3")], workflow="disque CI",
                         event="workflow_dispatch"),
            fixture._run(604, [fixture._job("ameesh-ci-3", None, "queued")],
                         workflow="disque CI", event="schedule", conclusion=""))
        reading = self.read(data, rollup(pending=["disque CI"],
                                          events={"disque CI": "schedule"}))
        self.assertTrue(reading["green"], reading)
        self.assertEqual(reading["manual_pending"], ["disque CI"])

    def test_a_queued_pr_run_still_waits(self):
        data = green_suite(
            fixture._run(604, [fixture._job("psycopg 1/16", None, "queued")],
                         workflow="carte", event="pull_request", conclusion=""))
        reading = self.read(data, rollup(pending=["carte"],
                                          events={"carte": "pull_request"}))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])

    def test_a_red_manual_dispatch_stays_negative(self):
        data = green_suite(fixture._run(601, [fixture._job("mesure", "failure")],
                                        workflow="carte", event="workflow_dispatch",
                                        conclusion="failure"))
        reading = self.read(data, rollup(negative=["carte"], failed=["carte"],
                                          events={"carte": "workflow_dispatch"}))
        self.assertFalse(reading["green"])
        self.assertIn("carte", reading["negative"])

    def test_a_push_workflow_rerun_by_hand_still_waits(self):
        data = green_suite(
            fixture._run(601, [fixture._job("contrats")], workflow="contrats"),
            fixture._run(605, [fixture._job("contrats", None, "in_progress")],
                         workflow="contrats", event="workflow_dispatch", conclusion=""))
        reading = self.read(data, rollup(pending=["contrats"],
                                          events={"contrats": "workflow_dispatch"}))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["contrats"])
        self.assertEqual(reading["manual_pending"], [])

    def test_a_required_dispatch_still_waits(self):
        data = green_suite(fixture._run(601, [fixture._job("carte", None, "in_progress")],
                                        workflow="carte", event="workflow_dispatch",
                                        conclusion=""))
        reading = self.read(data, rollup(pending=["carte"], events={"carte": "workflow_dispatch"}),
                            required=(("carte", None),))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])

    def test_without_the_rollup_event_a_pending_dispatch_still_waits(self):
        data = green_suite(fixture._run(601, [fixture._job("psycopg 3/16", None, "in_progress")],
                                        workflow="carte", event="workflow_dispatch",
                                        conclusion=""))
        reading = self.read(data, rollup(pending=["carte"]))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])


def gh_run(workflow_id, name, event, *, created, updated, status="completed",
           conclusion="success"):
    return {"workflowName": name, "name": name, "event": event, "status": status,
            "conclusion": conclusion, "createdAt": created, "startedAt": created,
            "updatedAt": updated, "headSha": "a" * 40, "workflowDatabaseId": workflow_id}


class RollupIdentityTest(unittest.TestCase):
    """Avis B d'impl-11 : la porte classe le run même que retient le rollup
    (la dernière activité), jamais le plus grand identifiant de run."""

    project = release_cutoff.ProjectRelease("ameesh", "/unused", github="acme/project")
    #: un ancien run `pull_request` de carte toujours en cours, actualisé à
    #: 09:10 ; un dispatch plus récent (identifiant plus grand) fini à 09:05.
    rows = [gh_run(7, "carte", "pull_request", created="2026-12-06T08:00:00Z",
                   updated="2026-12-06T09:10:00Z", status="in_progress", conclusion=""),
            gh_run(7, "carte", "workflow_dispatch", created="2026-12-06T09:00:00Z",
                   updated="2026-12-06T09:05:00Z")]

    def test_commit_ci_names_the_event_of_the_latest_activity(self):
        out = radar.commit_ci(radar.Project("ameesh", "/r", github="acme/project"),
                              "a" * 40, gh=l160g._Gh(self.rows))
        self.assertEqual(out["pending"], ["carte"])
        self.assertEqual(out["events"], {"carte": "pull_request"})

    def test_a_pending_pr_run_outliving_a_newer_dispatch_still_waits(self):
        real = radar.commit_ci
        data = green_suite(
            fixture._run(601, [fixture._job("psycopg 1/16", None, "in_progress")],
                         workflow="carte", event="pull_request", conclusion=""),
            fixture._run(603, [fixture._job("psycopg 3/16")],
                         workflow="carte", event="workflow_dispatch"))
        with mock.patch.object(release_cutoff, "required_checks", return_value=()), \
                mock.patch.object(release_cutoff.radar, "commit_ci",
                                  lambda target, sha, required=(): real(
                                      target, sha, gh=l160g._Gh(self.rows),
                                      required=required)), \
                mock.patch.object(release_cutoff, "suite_reading", return_value=data):
            reading = release_cutoff.ci_reading(self.project, "a" * 40)
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])
        self.assertEqual(reading["manual_pending"], [])


if __name__ == "__main__":
    unittest.main()

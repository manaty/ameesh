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

from ameesh import release_cutoff

from . import test_2448_release_cutoff as fixture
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
        reading = self.read(data, rollup(pending=["carte", "disque CI"]))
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
        reading = self.read(data, rollup(pending=["carte", "disque CI"]))
        self.assertTrue(reading["green"], reading)
        self.assertEqual(reading["manual_pending"], ["carte", "disque CI"])

    def test_a_queued_scheduled_run_leaves_the_head_green(self):
        data = green_suite(
            fixture._run(602, [fixture._job("ameesh-ci-3")], workflow="disque CI",
                         event="workflow_dispatch"),
            fixture._run(604, [fixture._job("ameesh-ci-3", None, "queued")],
                         workflow="disque CI", event="schedule", conclusion=""))
        reading = self.read(data, rollup(pending=["disque CI"]))
        self.assertTrue(reading["green"], reading)
        self.assertEqual(reading["manual_pending"], ["disque CI"])

    def test_a_queued_pr_run_still_waits(self):
        data = green_suite(
            fixture._run(604, [fixture._job("psycopg 1/16", None, "queued")],
                         workflow="carte", event="pull_request", conclusion=""))
        reading = self.read(data, rollup(pending=["carte"]))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])

    def test_a_red_manual_dispatch_stays_negative(self):
        data = green_suite(fixture._run(601, [fixture._job("mesure", "failure")],
                                        workflow="carte", event="workflow_dispatch",
                                        conclusion="failure"))
        reading = self.read(data, rollup(negative=["carte"], failed=["carte"]))
        self.assertFalse(reading["green"])
        self.assertIn("carte", reading["negative"])

    def test_a_push_workflow_rerun_by_hand_still_waits(self):
        data = green_suite(
            fixture._run(601, [fixture._job("contrats")], workflow="contrats"),
            fixture._run(605, [fixture._job("contrats", None, "in_progress")],
                         workflow="contrats", event="workflow_dispatch", conclusion=""))
        reading = self.read(data, rollup(pending=["contrats"]))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["contrats"])
        self.assertEqual(reading["manual_pending"], [])

    def test_a_required_dispatch_still_waits(self):
        data = green_suite(fixture._run(601, [fixture._job("carte", None, "in_progress")],
                                        workflow="carte", event="workflow_dispatch",
                                        conclusion=""))
        reading = self.read(data, rollup(pending=["carte"]), required=(("carte", None),))
        self.assertFalse(reading["green"])
        self.assertEqual(reading["pending"], ["carte"])


if __name__ == "__main__":
    unittest.main()

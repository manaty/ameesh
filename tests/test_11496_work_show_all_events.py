# SPDX-License-Identifier: AGPL-3.0-only
"""#11496 — `work show --json` : tout le journal (--all) ou une fenêtre (--events N),
et une mention explicite quand la liste est tronquée (audit de nuit 30/12)."""
from __future__ import annotations

import argparse
import unittest

from ameesh import mesh_cli, work

from .support import PgTestCase


class ShowEventsLimitTest(unittest.TestCase):

    def test_options(self):
        lim = mesh_cli._show_events_limit
        self.assertEqual(lim(argparse.Namespace(all=False, events=None)),
                         mesh_cli.WORK_SHOW_EVENTS)
        self.assertIsNone(lim(argparse.Namespace(all=True, events=None)))
        self.assertEqual(lim(argparse.Namespace(all=False, events=5)), 5)
        self.assertEqual(lim(argparse.Namespace()), mesh_cli.WORK_SHOW_EVENTS)


class WorkShowAllEventsTest(PgTestCase):

    def setUp(self):
        super().setUp()
        self.lot = int(work.add(self.db, title="lot long", app="p")["id"])
        for i in range(12):
            work.note(self.db, self.lot, "note %d" % i, actor="t")
        self.total = len(work.events(self.db, self.lot, None))

    def test_fenetre_tronquee_le_dit(self):
        item = mesh_cli.work_detail(self.cfg, self.db, self.lot, events_limit=5)
        self.assertEqual(len(item["events"]), 5)
        self.assertTrue(item["events_truncated"])
        self.assertEqual(item["events_limit"], 5)
        self.assertEqual(item["events"][0]["note"], "note 11")

    def test_all_rend_tout(self):
        item = mesh_cli.work_detail(self.cfg, self.db, self.lot, events_limit=None)
        self.assertEqual(len(item["events"]), self.total)
        self.assertFalse(item["events_truncated"])
        self.assertIsNone(item["events_limit"])
        self.assertTrue(any(e["note"].startswith("created") for e in item["events"]))

    def test_fenetre_exacte_non_tronquee(self):
        item = mesh_cli.work_detail(self.cfg, self.db, self.lot, events_limit=self.total)
        self.assertEqual(len(item["events"]), self.total)
        self.assertFalse(item["events_truncated"])
        item = mesh_cli.work_detail(self.cfg, self.db, self.lot)
        self.assertFalse(item["events_truncated"])


if __name__ == "__main__":
    unittest.main()

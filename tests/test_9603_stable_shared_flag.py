# SPDX-License-Identifier: AGPL-3.0-only
"""#9603: the elected release host publishes the stable without a local flag.

W49 was skipped on 30/11: the tick ran the stable step only where
`release.projects.ameesh.stable_channel` was set locally, and the elected
host had no flag. The open channel is now read on the remote (`stable/*`), and
a due week still missing after `D(W)` is reported, never skipped silently.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import release
from ameesh import release_cutoff as rc
from ameesh import stable_channel as sc
from tests import test_7666_stable_channel as base
from tests.test_7666_stable_channel import W47, W48, Rules


class SharedChannelTest(unittest.TestCase):
    """The #7666 fixture (repository, remote, tags), not its tests."""

    def setUp(self):
        base.StableChannelTest.setUp(self)
        self.addCleanup(self.tmp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=os.path.join(self.tmp.name, "state"),
                                         host="ameesh-agents-2")
        # W47 opened by the owner's gesture from a host that carries the flag
        sc.tick(None, None, self.project, now=W47 + 60, rules=Rules(), decision=7)
        self.elected = types.SimpleNamespace(**dict(vars(self.project), stable_channel=False))

    def watch(self, now, project=None):
        return sc.watch(self.cfg, None, project or self.elected, now=now, rules=Rules())

    def test_elected_host_without_local_flag_still_publishes_the_week(self):
        with mock.patch.object(rc, "send_report") as send:
            report = self.watch(W48 + 60)
        self.assertEqual((report["result"], report["manifest"]["tag"]),
                         ("designated", "v1.3.0"))
        self.assertEqual(sc.remote_weeks(self.repo, "origin"), ["2026-W47", "2026-W48"])
        send.assert_not_called()

    def test_a_channel_never_opened_stays_closed_without_flag(self):
        with mock.patch.object(sc, "remote_weeks", return_value=[]), \
                mock.patch.object(rc, "send_report") as send:
            self.assertEqual(self.watch(W48 + 2 * sc.ALERT_AFTER_S)["result"], "closed")
            # the closed reading is cached like the other settled results
            self.assertEqual(self.watch(W48 + 2 * sc.ALERT_AFTER_S + 60).get("cached"), True)
        send.assert_not_called()

    def test_a_missing_week_of_an_open_channel_is_reported_once(self):
        # a newly elected host: no state of its own, its first publication fails
        refused = sc.StableError("git push: refused")
        with mock.patch.object(sc, "publish", side_effect=refused), \
                mock.patch.object(rc, "send_report", return_value={"pilote": True}) as send:
            early = self.watch(W48 + 60)
            self.assertEqual(early["result"], "error")
            send.assert_not_called()  # within the grace, the tick retries
            late = self.watch(W48 + sc.ALERT_AFTER_S + 60)
            self.assertIn("alert", late)
            self.watch(W48 + sc.ALERT_AFTER_S + 120)
        send.assert_called_once()
        self.assertIn("2026-W48", send.call_args.args[3])
        self.assertIn("git push: refused", send.call_args.args[3])
        self.assertEqual(send.call_args.args[4]["kind"], "stable.missing")
        self.assertTrue(send.call_args.kwargs["urgent"])

    def test_an_unreadable_remote_on_a_new_host_is_alerted_not_presumed_closed(self):
        down = rc.TransientReleaseError("git ls-remote origin: unreachable")
        with mock.patch.object(sc, "remote_weeks", side_effect=down), \
                mock.patch.object(rc, "send_report", return_value={"pilote": True}) as send:
            report = self.watch(W48 + sc.ALERT_AFTER_S + 60)
        self.assertEqual(report["result"], "error")
        send.assert_called_once()
        self.assertIn("unreachable", send.call_args.args[3])
        self.assertEqual(send.call_args.args[4]["channel"], "unknown")

    def test_a_stale_closed_reading_does_not_hide_an_opening_elsewhere(self):
        # this host read a remote without stable during W46 ...
        self.cfg.state_dir = os.path.join(self.tmp.name, "state-elected")
        w46 = W47 - 7 * 86400
        with mock.patch.object(sc, "remote_weeks", return_value=[]):
            self.assertEqual(self.watch(w46 + 60)["result"], "closed")
        # ... W47 was then opened by another host (setUp), and the remote
        # is unreachable from here when W48 is due
        down = rc.TransientReleaseError("git ls-remote origin: unreachable")
        with mock.patch.object(sc, "remote_weeks", side_effect=down), \
                mock.patch.object(rc, "send_report", return_value={"pilote": True}) as send:
            self.assertEqual(self.watch(W48 + sc.ALERT_AFTER_S + 60)["result"], "error")
        send.assert_called_once()
        self.assertEqual(send.call_args.args[4]["channel"], "unknown")

    def test_an_undelivered_alert_is_sent_again_until_delivered(self):
        refused = sc.StableError("git push: refused")
        late = W48 + sc.ALERT_AFTER_S + 60
        with mock.patch.object(sc, "publish", side_effect=refused), \
                mock.patch.object(rc, "send_report",
                                  side_effect=[{"pilote": False}, {}, {"pilote": True},
                                               AssertionError("sent twice")]) as send:
            self.watch(late)          # mail down
            self.watch(late + 60)     # no recipient
            self.watch(late + 120)    # delivered
            self.watch(late + 180)    # recorded: not sent again
        self.assertEqual(send.call_count, 3)

    def test_a_carried_week_is_published_without_alert(self):
        self.green.clear()  # nothing eligible in W48: W47 is carried
        with mock.patch.object(rc, "send_report") as send:
            report = self.watch(W48 + 2 * sc.ALERT_AFTER_S)
        self.assertEqual((report["result"], report["manifest"]["carried"]), ("carried", True))
        self.assertEqual(sc.remote_weeks(self.repo, "origin"), ["2026-W47", "2026-W48"])
        send.assert_not_called()


class ReleaseTickTest(unittest.TestCase):

    def test_tick_runs_the_stable_step_for_a_semver_project_without_flag(self):
        project = rc.ProjectRelease("ameesh", repo="/unused", target="main", github="")
        self.assertFalse(project.stable_channel)
        args = types.SimpleNamespace(project="ameesh", now=W48 + 60, dry_run=False,
                                     json=False, release_command="tick", force=False,
                                     no_staging=False, version=None)
        fake_db = types.SimpleNamespace(close=lambda: None)
        watched = []
        with mock.patch("ameesh.db.open_db", return_value=fake_db), \
                mock.patch.object(release, "_project_names", return_value=["ameesh"]), \
                mock.patch.object(rc, "execute", return_value={"result": "not-due"}), \
                mock.patch("ameesh.release_progress.record_report"), \
                mock.patch("ameesh.release_progress.observe"), \
                mock.patch("ameesh.staging_pending.tick", return_value={}), \
                mock.patch("ameesh.staging_deferred.tick", return_value={}), \
                mock.patch.object(sc, "watch", side_effect=lambda cfg, db, p, now:
                                  watched.append(p.name) or {"result": "published"}):
            status = release._release_tick(types.SimpleNamespace(), args, {"ameesh": project})
        self.assertEqual((status, watched), (0, ["ameesh"]))


if __name__ == "__main__":
    unittest.main()

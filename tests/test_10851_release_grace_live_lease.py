# SPDX-License-Identifier: AGPL-3.0-only
"""#10851: the grace of a busy staging follows the holder's live lease.

19/12 (2.43.3, 2.43.4): every cutoff landing during the previous staging
(~45 min) sent an urgent alarm at each tick about two minutes in, the grace
being frozen at the first lease seen + 60 s while the same holder renewed its
short lease (#6584). The grace now follows the current lease of the same
holder (host, execution); the closing of that sequence (held right after
exit 0) is tolerated within the margin.
"""
from __future__ import annotations

import unittest

from ameesh import release
from tests import test_10733_release_busy_transient as base
from tests import test_6992_release_busy_start_window as real
from tests.test_10733_release_busy_transient import NOW, holder, iso


class GraceFollowsLiveLeaseTest(base.ReportTest):
    """Reuses the #10733 harness; every inherited case still holds."""

    def assert_urgent(self, send):
        send.assert_called_once()
        self.assertIs(send.call_args.kwargs.get("urgent"), True)
        self.assertNotIn("transitoire", send.call_args.args[3])

    def test_legacy_episode_recovers_identity_and_renews(self):
        original = holder()
        key = release._alarm_key("staging execution busy", [original], None)
        slot = {"staging_transient_cutoff": 100.0,
                "staging_transient_key": key,
                "staging_transient_until": NOW + 90.0}
        renewed = holder(expires_at=iso(NOW + 145.0))
        until, changed = release._transient_until(
            slot, key, 100.0, NOW + 145.0, NOW + 100.0, [renewed])
        self.assertTrue(changed)
        self.assertEqual(until, NOW + 205.0)
        self.assertEqual(slot["staging_transient_anchor"], [[base.AG1, "exec-1"]])

    def test_legacy_episode_closes_only_for_original_holder(self):
        key = release._alarm_key("staging execution busy", [holder()], None)
        slot = {"staging_transient_cutoff": 100.0,
                "staging_transient_key": key,
                "staging_transient_until": NOW + 90.0}
        closing = holder(active=False, state="held", sha="")
        self.assertEqual(release._closing_staging_lock(
            slot, 100.0, [closing], NOW + 20.0, base.AG1), NOW + 90.0)
        closing["execution"] = "other"
        self.assertIsNone(release._closing_staging_lock(
            slot, 100.0, [closing], NOW + 20.0, base.AG1))
        self.assertIsNone(release._closing_staging_lock(
            slot, 100.0, [holder(active=False, state="held")], NOW + 91.0, base.AG1))

    def test_legacy_episode_does_not_adopt_another_holder(self):
        key = release._alarm_key("staging execution busy", [holder()], None)
        slot = {"staging_transient_cutoff": 100.0,
                "staging_transient_key": key,
                "staging_transient_until": NOW + 90.0}
        other = holder(execution="other")
        other_key = release._alarm_key("staging execution busy", [other], None)
        until, _ = release._transient_until(
            slot, other_key, 100.0, NOW + 145.0, NOW + 20.0, [other])
        self.assertEqual(until, NOW + 90.0)
        until, _ = release._transient_until(
            slot, other_key, 100.0, NOW + 155.0, NOW + 30.0, [other])
        self.assertEqual(until, NOW + 90.0)

    def test_45_minute_sequence_renewing_its_lease_is_never_urgent(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        # One tick a minute, the lease renewed every ~20 s with a 60 s TTL.
        for minute in range(1, 46):
            now = NOW + 60.0 * minute
            with self.subTest(minute=minute):
                self.report(cfg=cfg, now=now, holders=[
                    holder(expires_at=iso(now + 45.0))]).assert_not_called()

    def test_lease_expired_beyond_the_margin_sends_one_notice(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        last = NOW + 600.0
        stale = holder(expires_at=iso(last + 45.0))
        self.report(cfg=cfg, now=last, holders=[stale]).assert_not_called()
        # The lease stops being renewed: tolerated up to 645 + 60 = 705.
        self.report(cfg=cfg, now=last + 100.0, holders=[stale]).assert_not_called()
        self.report(cfg=cfg, now=last + 105.0, holders=[stale]).assert_not_called()
        # #11584: one notice per version and recipient; no second alert.
        self.report(cfg=cfg, now=last + 106.0, holders=[stale]).assert_not_called()

    def test_held_closing_within_the_margin_then_released_is_not_urgent(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        live = NOW + 1200.0
        self.report(cfg=cfg, now=live, holders=[
            holder(expires_at=iso(live + 45.0))]).assert_not_called()
        # exit 0: the request is terminal, the lease not yet returned.
        closing = holder(active=False, state="held", sha="",
                         expires_at=iso(live + 45.0))
        for delay in (5.0, 20.0, 60.0):
            with self.subTest(delay=delay):
                self.report(cfg=cfg, now=live + delay,
                            holders=[closing]).assert_not_called()
        # The door is released: the next tick runs the cutoff's staging.
        self.assertEqual(release._closing_staging_lock(
            {}, 100.0, [closing], live, base.AG1), None)

    def test_held_closing_beyond_the_margin_sends_one_notice(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        closing = holder(active=False, state="held", sha="",
                         expires_at=iso(NOW + 30.0))
        self.report(cfg=cfg, now=NOW + 90.0, holders=[closing]).assert_not_called()
        # #11584: one notice per version and recipient; no second alert.
        self.report(cfg=cfg, now=NOW + 91.0, holders=[closing]).assert_not_called()

    def test_held_lease_of_another_execution_sends_no_second_notice(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[holder()]))
        orphan = holder(active=False, state="held", sha="",
                        execution="previous-execution")
        self.report(cfg=cfg, now=NOW + 10.0, holders=[orphan]).assert_not_called()

    def test_pending_without_execution_adopts_its_execution(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW, holders=[
            holder(state="pending", execution="")]))
        for minute in range(1, 6):
            now = NOW + 60.0 * minute
            self.report(cfg=cfg, now=now, holders=[
                holder(expires_at=iso(now + 45.0))]).assert_not_called()


def real_shape(data, held, sequences=(), *, expires):
    """#10851 review: a holder as `staging_holders` really builds it."""
    found = real.holders(data, held, sequences)
    for entry in found:
        entry["expires_at"] = iso(expires)
    return found


def preparing(expires):
    """Pending under its lease (the previous release's staging): the elected holder is named by the lease."""
    return real_shape(real.pending(execution=real.OWNER, sha=real.OTHER),
                      real.lease(), expires=expires)


def running(expires):
    """Running: the elected holder is named by the attempt's run."""
    return real_shape(real.request(execution=real.OWNER, sha=real.OTHER),
                      real.lease(), [real.sequence(sha=real.OTHER)],
                      expires=expires)


def closing(expires):
    """Terminal request, lease not yet returned: an orphan `held` entry."""
    return real_shape(real.request(state="succeeded", execution=real.OWNER,
                                   sha=real.OTHER),
                      real.lease(), expires=expires)


class RealHolderShapesTest(base.ReportTest):
    """#10851 review (mty-amh-docs-01): the anchor survives the executor's
    real pending → running → held shapes, whose `execution` changes."""

    assert_urgent = GraceFollowsLiveLeaseTest.assert_urgent

    def test_the_real_shapes_name_one_stable_lease(self):
        shapes = [preparing(NOW + 30.0), running(NOW + 30.0),
                  closing(NOW + 30.0)]
        executions = {entry["execution"] for shape in shapes for entry in shape}
        self.assertEqual(len(executions), 2)  # the run differs from the lease
        for shape in shapes:
            self.assertEqual(len(shape), 1)
            self.assertEqual(release._holder_anchor(shape),
                             [[real.AG1, real.OWNER.split(":")[2]]])

    def test_preparing_then_running_keeps_following_the_lease(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW,
                                          holders=preparing(NOW + 30.0)))
        for minute in range(1, 46):
            now = NOW + 60.0 * minute
            with self.subTest(minute=minute):
                self.report(cfg=cfg, now=now, holders=running(
                    now + 45.0)).assert_not_called()

    def test_running_then_held_after_exit_0_is_not_urgent(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW,
                                          holders=running(NOW + 45.0)))
        live = NOW + 1200.0
        self.report(cfg=cfg, now=live, holders=running(
            live + 45.0)).assert_not_called()
        for delay in (5.0, 20.0, 60.0):
            with self.subTest(delay=delay):
                self.report(cfg=cfg, now=live + delay, holders=closing(
                    live + 45.0)).assert_not_called()

    def test_held_of_another_lease_after_running_sends_no_second_notice(self):
        cfg = self.cfg()
        self.assert_transient(self.report(cfg=cfg, now=NOW,
                                          holders=running(NOW + 45.0)))
        other = real_shape(
            real.request(state="succeeded", execution=real.OWNER,
                                   sha=real.OTHER),
            real.lease("staging-execution:%s:%s" % (real.AG1, "f" * 32)),
            expires=NOW + 45.0)
        # #11584: one notice per version and recipient; no second alert.
        self.report(cfg=cfg, now=NOW + 10.0, holders=other).assert_not_called()

    def test_an_anchor_stored_under_the_run_still_matches(self):
        slot = {"staging_transient_anchor": [[real.AG1, real.RUN]]}
        self.assertIsNotNone(release._same_anchor(slot, running(NOW)))


if __name__ == "__main__":
    unittest.main()

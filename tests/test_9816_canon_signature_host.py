# SPDX-License-Identifier: AGPL-3.0-only
"""#9816 (manaty/ameesh#7113): the host gate signs the canon read, not the
host's checkout.

The periodic sync signature hashed every loader finding, text included:
`canon-local-divergence` names the checkout HEAD, `member-absent` a local
path, `canon-fetch-failed` a transient error. Two reads of the same snapshot
then differed (a fast-forward of the checkout changed the signature) and the
host gate logged a snapshot mismatch every pass while `canon check` was
green. Those observations are no longer signed; a content finding still is.

B cx2 on fbe53d94c: the divergence itself must reach `notify`, not only a
gate with no lease for 24 h (the incident had every lease held). The runner
records the episode in the event log; the host-canon pass raises
`host_canon_diverged` after the grace period.

#11061: an episode is published only after 60 s (`EPISODE_SETTLE_S`) of
continuous incompleteness, keeping its first-pass `since`: the burst of
`shared-sync-too-old` episodes raised then resolved 30 s later at every burst
host wake leaves no event.

Sensitive class (canon, host gate): review by another family.
"""
from __future__ import annotations

import os
import types
import unittest
from unittest import mock

from ameesh import canon, canon_sync, exploitation, notify, storage
from ameesh import host_canon_alerts as hca
from ameesh import runner as runner_mod

from .support import PgTestCase

from .test_canon import EXAMPLE, _TmpMixin, commit_all, fiche, git, publish, write


def _signature(loaded) -> str:
    with mock.patch.object(canon_sync, "configured_ref", return_value="origin/main"):
        return canon_sync._sync_signature(None, loaded)


def _canon(findings) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id="team", is_default=True, load_findings=list(findings),
        sources=[types.SimpleNamespace(member="home", commit="abc", mode="git")])


class HostObservationTest(_TmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.make_tmp()
        _bare, self.upstream = publish(workspace, "acme", EXAMPLE)
        self.clone = os.path.join(workspace, "host-clone")
        git(workspace, "clone", "-q", os.path.join(workspace, "remotes", "acme.git"),
            self.clone)

    def test_a_checkout_behind_the_read_commit_signs_like_an_aligned_one(self):
        # the canon moves upstream; this host fetched it but its checkout did
        # not follow: only origin/main is read, HEAD is merely observed
        write(self.upstream, "agents/ouvrier.md", fiche(
            type="Agent", title="ouvrier", responsible="human:bruno"))
        commit_all(self.upstream)
        git(self.clone, "fetch", "-q", "origin")
        behind = canon.load(self.clone)
        self.assertIn("canon-local-divergence", {f.code for f in behind.load_findings})
        git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        aligned = canon.load(self.clone)
        self.assertNotIn("canon-local-divergence", {f.code for f in aligned.load_findings})
        self.assertEqual([s.commit for s in behind.sources],
                         [s.commit for s in aligned.sources])
        self.assertEqual(_signature(behind), _signature(aligned))

    def test_uncommitted_local_files_do_not_change_the_signature(self):
        clean = canon.load(self.clone)
        write(self.clone, "agents/intrus.md", fiche(type="Agent", title="intrus"))
        dirty = canon.load(self.clone)
        self.assertIn("canon-worktree-dirty", {f.code for f in dirty.load_findings})
        self.assertEqual(_signature(clean), _signature(dirty))

    def test_a_new_canon_commit_still_changes_the_signature(self):
        before = _signature(canon.load(self.clone))
        write(self.upstream, "agents/ouvrier.md", fiche(
            type="Agent", title="ouvrier", responsible="human:bruno"))
        commit_all(self.upstream)
        git(self.clone, "pull", "-q", "--ff-only")
        self.assertNotEqual(before, _signature(canon.load(self.clone)))


class SignedFindingsTest(unittest.TestCase):
    def test_host_observations_are_not_signed(self):
        observed = [
            canon.Finding("member-absent", canon.WARNING,
                          "member api-gw without workspace_path: not read", member="api-gw"),
            canon.Finding("member-absent", canon.WARNING,
                          "member dw missing locally (/Users/x/dev/dw): not read",
                          member="dw"),
            canon.Finding("canon-local-divergence", canon.WARNING,
                          "the local clone (HEAD 0123456789ab) differs", member="home"),
            canon.Finding("canon-fetch-failed", canon.WARNING, "timeout", member="home"),
        ]
        self.assertEqual(_signature(_canon([])), _signature(_canon(observed)))

    def test_a_content_finding_is_still_signed(self):
        content = canon.Finding("fiche-invalid", canon.ERROR, "bad card",
                                member="home", path="agents/x.md")
        self.assertNotEqual(_signature(_canon([])), _signature(_canon([content])))


class IncompleteLogTest(unittest.TestCase):
    """The runner logs an incomplete pass once per reason, not every 30 s."""

    def test_same_reason_logged_once_until_recovery(self):
        host = types.SimpleNamespace()
        log = runner_mod.Runner._canon_incomplete
        with mock.patch.object(runner_mod, "log_async") as log_async:
            for _ in range(3):
                log(host, "team", "canon team: snapshot mismatch: local a, shared b")
            self.assertEqual(log_async.call_count, 1)
            log(host, "team", "canon team: snapshot mismatch: local a, shared c")
            self.assertEqual(log_async.call_count, 2)
            # a result too old: its age moves each pass, the reason does not
            log(host, "team", "canon team: too old (age 61.0s, max 60.0s)")
            log(host, "team", "canon team: too old (age 91.5s, max 60.0s)")
            self.assertEqual(log_async.call_count, 3)
            log(host, "other", "canon other: snapshot mismatch: local a, shared b")
            self.assertEqual(log_async.call_count, 4)
            log(host, "team", None)          # the pass completed: rearmed
            log(host, "team", "canon team: too old (age 61.0s, max 60.0s)")
            self.assertEqual(log_async.call_count, 5)
        self.assertIn("host gate: canon sync incomplete: canon team",
                      log_async.call_args.args[0])



MISMATCH = "canon team at /c: snapshot mismatch: local signature a, shared signature b"
NOW = 2_000_000.0


class _Events:
    """The event log, in memory (newest first, as `recent_type`)."""

    def __init__(self, rows=()):
        self.rows = list(rows)

    def record(self, type, object, project, data):
        self.rows.insert(0, {"type": type, "object": object, "data": dict(data),
                             "ts": self.now})
        return len(self.rows)

    def recent_type(self, type, days, limit, object=None):
        return [r for r in self.rows if r["type"] == type
                and (object is None or r["object"] == object)][:limit]


def _runner(runner_id="r1"):
    return types.SimpleNamespace(host="mac", cfg=types.SimpleNamespace(runner=runner_id))


class EpisodePublicationTest(unittest.TestCase):
    """The runner publishes the episode: opened, renewed, resolved."""

    SETTLE = runner_mod.EPISODE_SETTLE_S

    def setUp(self):
        self.log = _Events()
        self.db = object()
        patch = mock.patch.object(storage, "of",
                                  return_value=types.SimpleNamespace(events=self.log))
        patch.start()
        self.addCleanup(patch.stop)
        quiet = mock.patch.object(runner_mod, "log_async")
        quiet.start()
        self.addCleanup(quiet.stop)

    def call(self, runner, why, now):
        self.log.now = now
        runner_mod.Runner._canon_incomplete(runner, "team", why, db=self.db, now=now)

    def states(self):
        return [(r["data"]["state"], r["data"]["kind"], r["data"]["since"])
                for r in reversed(self.log.rows)]

    def test_open_once_renewed_then_resolved(self):
        runner = _runner()
        self.call(runner, MISMATCH, NOW)
        for i in range(5):                      # every 30 s: one record
            self.call(runner, MISMATCH, NOW + self.SETTLE + 30 * i)
        self.assertEqual(self.states(), [("open", "snapshot-mismatch", NOW)])
        renewed_at = NOW + self.SETTLE + hca.RENEW_S + 1
        self.call(runner, MISMATCH, renewed_at)
        self.assertEqual(len(self.log.rows), 2)
        self.call(runner, None, renewed_at + 30)
        self.assertEqual(self.states()[-1], ("resolved", "snapshot-mismatch", NOW))
        self.assertEqual(self.log.rows[0]["object"], hca.object_key("mac", "team", "r1"))
        self.assertEqual(hca.open_divergences(self.log.rows, renewed_at + 60), [])

    def test_a_burst_wake_leaves_no_episode(self):
        # #11061: at a burst host wake every runner starts unsettled; one takes
        # the shared sync and the others see the stale result until their next
        # 30 s retry. None of those 30 s blips is published, open or resolved.
        too_old = ("canon team at /c: completed shared sync too old to settle "
                   "the host gate (age 4000.0s, max 900.0s)")
        runners = [_runner("r%d" % i) for i in range(10)]
        for runner in runners:
            self.call(runner, too_old, NOW)
        self.assertEqual(self.log.rows, [])
        for runner in runners:
            self.call(runner, None, NOW + 30)
        self.assertEqual(self.log.rows, [])

    def test_a_lasting_incomplete_is_published_with_its_start(self):
        runner = _runner()
        too_old = "canon team at /c: completed shared sync too old to settle the host gate"
        self.call(runner, too_old, NOW)
        self.call(runner, too_old, NOW + self.SETTLE)
        self.assertEqual(self.states(), [("open", "shared-sync-too-old", NOW)])
        self.call(runner, None, NOW + self.SETTLE + 30)
        self.assertEqual(self.states()[-1], ("resolved", "shared-sync-too-old", NOW))

    def test_a_restarted_runner_keeps_the_episode_start(self):
        runner = _runner()
        self.call(runner, MISMATCH, NOW)
        self.call(runner, MISMATCH, NOW + self.SETTLE)
        self.call(_runner(), MISMATCH, NOW + 600)  # a new process, same episode
        self.assertEqual([s[2] for s in self.states()], [NOW, NOW])

    def test_a_runner_restarted_after_the_divergence_closes_it(self):
        runner = _runner()
        self.call(runner, MISMATCH, NOW)
        self.call(runner, MISMATCH, NOW + self.SETTLE)
        restarted = _runner()
        self.call(restarted, None, NOW + 600)
        self.assertEqual(self.states()[-1][0], "resolved")
        self.call(restarted, None, NOW + 630)   # checked once per process
        self.assertEqual(len(self.log.rows), 2)

    def test_a_refused_record_is_retried_and_never_raises(self):
        runner = _runner()
        self.call(runner, MISMATCH, NOW)
        with mock.patch.object(self.log, "record", side_effect=RuntimeError("denied")):
            self.call(runner, MISMATCH, NOW + self.SETTLE)
        self.assertEqual(self.log.rows, [])
        self.call(runner, MISMATCH, NOW + self.SETTLE + 30)
        self.assertEqual(self.states(), [("open", "snapshot-mismatch", NOW)])


def _agent(**extra):
    return dict(dict(name="contoso-dev", host="mac", canon="", mode="execute", status="idle",
                     lease_expires_ts=NOW - 60, last_turn_ts=NOW - 600), **extra)


def _episode(**extra):
    data = dict(host="mac", canon="team", runner="r1", state="open",
                kind="snapshot-mismatch", since=NOW - hca.DEFAULT_GRACE_S - 60,
                detail=MISMATCH)
    data.update(extra)
    return data


class DivergedAlertTest(unittest.TestCase):
    def alerts(self, episodes, agents=None, readings=None, states=()):
        return hca.project(
            list(states), {"mac": {"sampled_ts": NOW - 30}} if readings is None else readings,
            [_agent()] if agents is None else agents, NOW,
            responsibles={"mac": "human:ellie"}, divergences=episodes)

    def test_a_lasting_divergence_alerts_while_leases_are_held(self):
        alert, = self.alerts([_episode()])
        self.assertEqual((alert["type"], alert["host"], alert["canon"], alert["reason"]),
                         ("host_canon_diverged", "mac", "team", "snapshot-mismatch"))
        self.assertEqual(alert["responsible"], "human:ellie")
        self.assertIn("snapshot mismatch", alert["detail"])
        self.assertIn("host_canon_diverged", exploitation.ALERT_TYPES)
        self.assertIn("host_canon_diverged", notify.TYPE_LABELS)

    def test_nothing_before_the_grace_or_without_fresh_reading(self):
        self.assertEqual(self.alerts([_episode(since=NOW - 60)]), [])
        self.assertEqual(self.alerts([_episode()], readings={}), [])
        self.assertEqual(self.alerts([_episode()], agents=[]), [])

    def test_one_alert_per_canon_over_runners_oldest_start(self):
        alert, = self.alerts([_episode(), _episode(runner="r2", since=NOW - 9000)])
        self.assertEqual(alert["since"], NOW - 9000)

    def test_replaces_the_closed_gate_and_yields_to_a_refused_canon(self):
        closed = [_agent(lease_expires_ts=NOW - 2 * 86400, last_turn_ts=None)]
        alert, = self.alerts([_episode()], agents=closed)
        self.assertEqual(alert["type"], "host_canon_diverged")
        refused = dict(host="mac", canon="", status="invalid", diagnostic="x",
                       status_since_ts=NOW - 2 * hca.DEFAULT_GRACE_S)
        alert, = self.alerts([_episode()], states=[refused])
        self.assertEqual(alert["type"], "host_canon_invalid")

    def test_key_holds_while_the_episode_lasts(self):
        first, = self.alerts([_episode(detail="local a")])
        later, = hca.project([], {"mac": {"sampled_ts": NOW + 3570}}, [_agent()], NOW + 3600,
                             responsibles={"mac": "human:ellie"},
                             divergences=[_episode(detail="local c")])
        self.assertEqual(exploitation.alert_key(first), exploitation.alert_key(later))
        other, = self.alerts([_episode(kind="shared-sync-too-old")])
        self.assertNotEqual(exploitation.alert_key(first), exploitation.alert_key(other))

    def test_latest_state_wins_and_stale_is_ignored(self):
        rows = [{"object": "o", "ts": NOW, "data": _episode(state="resolved")},
                {"object": "o", "ts": NOW - 60, "data": _episode()}]
        self.assertEqual(hca.open_divergences(rows, NOW), [])
        stale = [{"object": "o", "ts": NOW - hca.STALE_S - 1, "data": _episode()}]
        self.assertEqual(hca.open_divergences(stale, NOW), [])
        self.assertEqual(len(hca.open_divergences(rows[1:], NOW)), 1)


class DivergedDbTest(PgTestCase):
    def test_runner_record_reaches_the_pass(self):
        import time
        runner = types.SimpleNamespace(host="mac-9816", cfg=types.SimpleNamespace(
            runner="r-9816"))
        now = time.time()
        with mock.patch.object(runner_mod, "log_async"):
            runner_mod.Runner._canon_incomplete(runner, "team", MISMATCH, db=self.db,
                                                now=now - 3600)
            runner_mod.Runner._canon_incomplete(
                runner, "team", MISMATCH, db=self.db,
                now=now - 3600 + runner_mod.EPISODE_SETTLE_S)
        listing = [_agent(host="mac-9816", lease_expires_ts=now - 60, last_turn_ts=now)]
        readings = {"mac-9816": {"sampled_ts": now - 10}}
        alerts = [a for a in hca.alerts(self.cfg, self.db, listing, now, canons=[],
                                        readings=readings)
                  if a["host"] == "mac-9816"]
        alert, = alerts
        self.assertEqual(alert["type"], "host_canon_diverged")
        with mock.patch.object(runner_mod, "log_async"):
            runner_mod.Runner._canon_incomplete(runner, "team", None, db=self.db, now=now)
        self.assertEqual([a for a in hca.alerts(self.cfg, self.db, listing, now, canons=[],
                                                readings=readings)
                          if a["host"] == "mac-9816"], [])


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10854 : selection deadlock of the train.

Nexlink 19/12 : the ready lots of ranks 1-4 were deferred because their
renumbered migration (848) was reserved by #10534 (rank 6, validated, never
preempted), and #10534 itself was deferred at the stacked trial: it embeds the
freeze of #10137 and later merged the target, so its merge with the composed
prefix has two merge bases, which the staging union refused.

Expected: (1) a ready holder is tried before the lots it blocks, a lot that
embeds another lot's freeze after it; (2) a member deferred in this pass, or
composed earlier in this plan, cedes its number to the following members;
(3) a conflict names the stacked member responsible.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import staging_union, train, train_git, train_migrations, train_runtime, work

from . import test_10724_train_migration_alert as transfer_10724
from .test_1467_train import MemoryPorts, row
from .test_l160b_radar import git_env


class WavePorts(MemoryPorts):
    """Reservations as the database keeps them across compositions, and the
    allocator's rule: a holder before the member, deferred in this pass or
    ceded gives the number; a holder after the member is tried first."""

    def __init__(self, rows, *, slots, migrations, conflicts=()):
        super().__init__(rows)
        self.slots = dict(slots)               # number -> lot
        self.migrations = set(migrations)      # lots adding one migration
        self.conflicts = set(conflicts)        # lots refused at their merge
        self.ceded = set()
        self.landed = {}

    def cede(self, holder):
        self.ceded.add(int(holder))

    def compose(self, base, rows, nonce, sync=None):
        ids = [r["work_item_id"] for r in rows]
        wave = {r["work_item_id"] for r in self.rows}
        top, landed = 847, {}
        for index, member in enumerate(rows):
            lot = member["work_item_id"]
            if lot in self.conflicts:
                raise train.MemberDeferred(member, "train conflict needs a reviewed delta: #%s"
                                           % lot)
            if lot not in self.migrations:
                continue
            number, holder = top + 1, self.slots.get(top + 1)
            after = set(ids[index + 1:])
            ready = set(ids[:index]) | (wave - after) | self.ceded
            if holder not in (None, lot) and holder not in ready:
                reason = "migration %s held by lot #%s" % (number, holder)
                if holder in after:
                    raise train.HolderFirst(member, reason, holder)
                raise train.MemberDeferred(member, reason)
            self.slots[number] = lot
            top, landed[lot] = number, number
        self.landed = landed
        return super().compose(base, rows, nonce, sync)


class SelectionTest(unittest.TestCase):
    def compose(self, ports):
        engine = train.Engine(ports, source="github.com/o/r", target="main",
                              policy=train.Policy(enabled=True))
        result = engine.step(1000.0)
        return result, ports.load()

    def wave(self, **kw):
        # five lots: ranks 1-3 ready, #4 a validated holder of 848 ranked low
        # that embeds the freeze of #5 (rank 5, its prerequisite)
        rows = [row(lot, rank=lot) for lot in (1, 2, 3, 4, 5)]
        ports = WavePorts(rows, slots={848: 4}, migrations={1, 2, 3, 4, 5}, **kw)
        ports.edges = [dict(work_item_id=4, blocker_id=5, blocking=True)]
        return ports

    def test_wave_composes_without_pilot_gesture(self):
        ports = self.wave()
        result, state = self.compose(ports)
        self.assertEqual(result["result"], "ci", result)
        members = [r["work_item_id"] for r in state["plan"]["members"]]
        # the holder and its prerequisite are tried first, embedded before embedding
        self.assertEqual(members, [5, 4, 1, 2, 3])
        self.assertEqual(ports.landed, {5: 848, 4: 849, 1: 850, 2: 851, 3: 852})
        self.assertEqual(state["deferred"], [])
        steps = [{k: v for k, v in s.items() if k in ("first", "cede")}
                 for s in state["selection"]]
        self.assertEqual(steps, [{"first": 4}, {"cede": 4}])

    def test_deferred_holder_leaves_no_effect_on_the_followers(self):
        ports = self.wave(conflicts={4})
        result, state = self.compose(ports)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [5, 1, 2, 3])
        self.assertEqual(ports.landed, {5: 848, 1: 849, 2: 850, 3: 851})
        self.assertEqual([r["work_item_id"] for r in state["deferred"]], [4])

    def test_a_later_deferral_keeps_the_holder_first_order(self):
        ports = self.wave(conflicts={2})
        result, state = self.compose(ports)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [5, 4, 1, 3])
        self.assertEqual([r["work_item_id"] for r in state["deferred"]], [2])

    def test_holder_without_prerequisite_is_moved_then_composed(self):
        rows = [row(lot, rank=lot) for lot in (1, 2, 3)]
        ports = WavePorts(rows, slots={848: 3}, migrations={1, 3})
        result, state = self.compose(ports)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [3, 1, 2])
        self.assertEqual(ports.landed, {3: 848, 1: 849})
        self.assertEqual(ports.ceded, set())

    def test_without_cession_port_the_blocked_lot_is_deferred_once(self):
        ports = self.wave()
        ports.cede = None
        result, state = self.compose(ports)
        # 5 blocked by its dependent holder: deferred with it, the rest composed
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [1, 2, 3])
        self.assertEqual(sorted(r["work_item_id"] for r in state["deferred"]), [4, 5])


class CurrentPlanTest(unittest.TestCase):
    """The runtime check before publication and promotion accepts the order
    the composition chose, as long as prerequisites come first."""

    def runtime(self, members, edges):
        runtime = object.__new__(train_runtime.Runtime)
        runtime.repository = mock.Mock(source="github.com/o/r", embedded=lambda *a: [])
        runtime.target_branch = "main"
        runtime.target = lambda: "a" * 40
        runtime.entries = lambda: members
        runtime.admissions = SimpleNamespace(dependencies=lambda rows: edges)
        runtime.policy = train.Policy(enabled=True)
        runtime.qualify = lambda rows, base, mode: {"members": [train.identity(r) for r in rows]}
        return runtime

    def plan(self, order):
        members = [row(lot, rank=lot) for lot in order]
        return members, dict(source="github.com/o/r", target="main", base="a" * 40,
                             members=members,
                             proof={"members": [train.identity(r) for r in members]})

    def test_moved_holder_is_still_current(self):
        members, plan = self.plan([5, 4, 1, 2, 3])
        edges = [dict(work_item_id=4, blocker_id=5, blocking=True)]
        self.runtime(members, edges)._current(plan)   # no refusal

    def test_prerequisite_after_its_dependent_is_refused(self):
        members, plan = self.plan([4, 5, 1, 2, 3])
        edges = [dict(work_item_id=4, blocker_id=5, blocking=True)]
        with self.assertRaisesRegex(train.TrainError, "prerequisites changed"):
            self.runtime(members, edges)._current(plan)

    def test_open_prerequisite_outside_the_plan_is_refused(self):
        members, plan = self.plan([5, 4, 1])
        edges = [dict(work_item_id=1, blocker_id=9, blocking=True)]
        with self.assertRaisesRegex(train.TrainError, "prerequisites changed"):
            self.runtime(members, edges)._current(plan)


class AllocatorScopeTest(unittest.TestCase):
    HELD = ("migration 0848 of manaty/nexlink already reserved by lot #%s (title); "
            "not preempted: holder #%s is validated")

    def reserve(self, holder, **scope):
        allocator = train_migrations.Allocator(object())
        allocator._named = lambda *args: False
        allocator.scope(**scope)
        member = row(1)
        target = train_migrations.Layout("supabase/migrations", 4)
        with mock.patch.object(work, "reserve_migration",
                               side_effect=work.WorkError(self.HELD % (holder, holder))) as call:
            with self.assertRaises(train.MemberDeferred) as caught:
                allocator.reserve(member, "/x", 900, 848, target)
        return caught.exception, call.call_args.kwargs["preempt_wave"]

    def test_wave_passed_to_the_transfer(self):
        _, ready = self.reserve(9, before=[7], after=[3, 4], wave=[1, 3, 4, 7, 8, 9], ceded=[4])
        self.assertEqual(ready, {7, 8, 9, 4})

    def test_holder_after_is_tried_first(self):
        exc, _ = self.reserve(4, after=[4], wave=[4])
        self.assertIsInstance(exc, train.HolderFirst)
        self.assertEqual(exc.holder, 4)
        self.assertEqual(train_migrations.reservation_holder(str(exc)), ("0848", "4"))

    def test_holder_outside_the_plan_is_an_ordinary_deferral(self):
        exc, _ = self.reserve(9, after=[4])
        self.assertNotIsInstance(exc, train.HolderFirst)


class WaveTransferTest(transfer_10724.TransferTest):
    """The storage side: a ready holder of the same train cedes its number.
    The #10724 witnesses run in their own module, not again here."""

    def take(self, wave):
        return work.reserve_migration(self.db, self.member["id"], 847, repo=self.repo,
                                      actor="ameesh train", target="develop",
                                      preempt=self.notify, preempt_context="frozen " + "f" * 40,
                                      preempt_wave=wave)

    def test_validated_holder_of_the_wave_cedes_whatever_its_priority(self):
        self.db.execute("UPDATE work_items SET state = 'validated', priority = 1 WHERE id = %s",
                        (self.holder["id"],))
        self.take({self.holder["id"]})
        self.assertEqual(self.numbers(self.holder), [])
        self.assertEqual(self.numbers(self.member), [847, 850])
        self.assertIn("queued in the same train", self.events(self.holder)[-1])
        mails = self.db.query("SELECT body FROM agent_mailbox WHERE work_item_id = %s",
                              (str(self.holder["id"]),))
        self.assertIn("en file du même train", mails[0]["body"])

    def test_validated_holder_outside_the_wave_keeps_its_number(self):
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.db.execute("INSERT INTO merge_queue (work_item_id, target, frozen_sha, queued_by)"
                        " VALUES (%s, %s, %s, %s)",
                        (self.holder["id"], "develop", "a" * 40, "test"))
        with self.assertRaisesRegex(work.WorkError, "not preempted: holder #%s is queued"
                                    % self.holder["id"]):
            self.take({self.member["id"] + 100})
        self.assertEqual(self.numbers(self.holder), [847])

    def test_unready_holder_of_the_wave_is_not_a_queued_lot(self):
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (self.holder["id"],))
        with self.assertRaisesRegex(work.WorkError, "is build, not queued"):
            self.take({self.holder["id"]})


for _name in [name for name in vars(transfer_10724.TransferTest) if name.startswith("test_")]:
    setattr(WaveTransferTest, _name, None)


def _git(path, *args):
    # hermetic to the host's git configuration (merge.ff, rerere…, #1943)
    return subprocess.run(["git", "-C", path, *args], check=True, capture_output=True,
                          text=True, env=git_env()).stdout.strip()


def _policy(*names, decision="auto"):
    import json
    return json.dumps({"schema": "ameesh-staging-migrations/1", "declarations": {name: {
        "decision": decision if name == "0846_base" else "auto",
        "sql": "supabase/migrations/%s.sql" % name, "sha256": "0" * 64}
        for name in names}}, indent=2) + "\n"


class GitTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="t10854-")
        self.addCleanup(subprocess.run, ["rm", "-rf", self.repo])
        _git(self.repo, "init", "-q", "-b", "develop")

    def commit(self, message, files):
        for name, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(self.repo, name)) or self.repo,
                        exist_ok=True)
            with open(os.path.join(self.repo, name), "w") as fh:
                fh.write(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", message)
        return _git(self.repo, "rev-parse", "HEAD")


class CrissCrossUnionTest(GitTest):
    """#10534 : embeds the freeze of #10137, then merged the target; the
    stacked prefix already has #10137, so the merge has two bases."""

    def merge(self, rev, files):
        subprocess.run(["git", "-C", self.repo, "merge", "-q", "--no-ff", "--no-commit", rev],
                       capture_output=True, check=False, env=git_env())
        self.commit("merge " + rev[:7], files)

    def history(self, changed="auto", target="auto"):
        path = staging_union.PATH
        self.commit("base", {path: _policy("0846_base")})
        _git(self.repo, "checkout", "-q", "-b", "a")            # lot A (#10137)
        a = self.commit("A", {path: _policy("0846_base", "0847_a", decision=changed)})
        _git(self.repo, "checkout", "-q", "develop")
        t = self.commit("T", {path: _policy("0846_base", "0847_t", decision=target)})
        _git(self.repo, "checkout", "-q", "-b", "b", a)         # lot B (#10534) embeds A
        self.merge(t, {path: _policy("0846_base", "0847_a", "0847_t")})
        b = self.commit("B", {path: _policy("0846_base", "0847_a", "0847_t", "0848_b")})
        _git(self.repo, "checkout", "-q", "develop")
        self.commit("T2", {path: _policy("0846_base", "0847_t", "0848_t2")})
        self.merge(a, {path: _policy("0846_base", "0847_a", "0847_t", "0848_t2")})
        prefix = _git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(len(_git(self.repo, "merge-base", "--all", prefix, b).split()), 2)
        return prefix, b

    def test_two_bases_verified_against_the_virtual_base(self):
        prefix, b = self.history()
        union = _policy("0846_base", "0847_a", "0847_t", "0848_t2", "0848_b").encode()
        git = staging_union.Git(self.repo, env=git_env())
        staging_union._verify_commits(git, prefix, b, union)    # no refusal
        with self.assertRaisesRegex(staging_union.UnionRefused, "differs from the key union"):
            staging_union._verify_commits(git, prefix, b, _policy(
                "0846_base", "0847_a", "0847_t", "0848_b").encode())   # 0848_t2 lost

    def test_bases_divergent_on_a_key_still_refuse(self):
        # A and the target changed one declaration differently: the two bases
        # cannot be united, whatever each merge chose
        prefix, b = self.history(changed="manual", target="review")
        with self.assertRaisesRegex(staging_union.UnionRefused, "changed differently"):
            staging_union._verify_commits(staging_union.Git(self.repo, env=git_env()), prefix, b, _policy(
                "0846_base", "0847_a", "0847_t", "0848_t2", "0848_b").encode())


class EmbeddedOrderTest(GitTest):
    def history(self):
        self.commit("base", {"x": "0\n"})
        a = self.commit("A", {"a": "a\n"})
        b = self.commit("B", {"b": "b\n"})
        _git(self.repo, "checkout", "-q", "-b", "c", "HEAD~2")
        c = self.commit("C", {"c": "c\n"})
        return [dict(work_item_id=2, frozen_sha=b), dict(work_item_id=1, frozen_sha=a),
                dict(work_item_id=3, frozen_sha=c)]

    def repository(self, path, fetch=None):
        repository = object.__new__(train_git.Repository)
        repository.clone = SimpleNamespace(path=path)
        repository.check_members = mock.Mock(side_effect=fetch)
        return repository

    def test_embedding_lot_follows_the_embedded_freeze(self):
        rows = self.history()
        repository = self.repository(self.repo)
        self.assertEqual(repository.embedded("main", rows), [(2, 1)])
        repository.check_members.assert_not_called()          # every freeze is here
        runtime = object.__new__(train_runtime.Runtime)
        runtime.repository, runtime.target_branch = repository, "main"
        runtime.admissions = SimpleNamespace(dependencies=lambda rows: [
            dict(work_item_id=3, blocker_id=1, blocking=True)])
        self.assertEqual(runtime.dependencies(rows), [
            dict(work_item_id=3, blocker_id=1, blocking=True),
            dict(work_item_id=2, blocker_id=1, blocking=True)])
        ranks = {2: 1, 1: 2, 3: 3}                            # the embedding lot ranks first
        ordered = train.ordered([dict(r, rank=ranks[r["work_item_id"]]) for r in rows],
                                runtime.dependencies(rows))
        self.assertEqual([r["work_item_id"] for r in ordered], [1, 2, 3])

    def test_cold_clone_fetches_the_freezes_before_ordering(self):
        rows = self.history()
        cold = tempfile.mkdtemp(prefix="t10854-cold-")
        self.addCleanup(subprocess.run, ["rm", "-rf", cold])
        _git(cold, "init", "-q")

        def fetch(target, members):
            self.assertEqual(target, "main")
            _git(cold, "fetch", "-q", self.repo, "develop", "c")
        repository = self.repository(cold, fetch)
        self.assertEqual(repository.embedded("main", rows), [(2, 1)])
        repository.check_members.assert_called_once_with("main", rows)

    def test_freeze_still_unreadable_refuses_the_passage(self):
        rows = self.history() + [dict(work_item_id=4, frozen_sha="f" * 40)]
        repository = self.repository(self.repo)
        with self.assertRaisesRegex(train.TrainError, "#4 .* unreadable"):
            repository.embedded("main", rows)
        repository.check_members.assert_called_once_with("main", rows)


class StackedCulpritTest(unittest.TestCase):
    def test_reason_names_the_stacked_member(self):
        stacked = [(5, ["a.py"]), (6, [staging_union.PATH, "b.py"])]
        self.assertEqual(train_git._stacked_on(stacked, [staging_union.PATH]),
                         "; stacked on #6")
        self.assertEqual(train_git._stacked_on(stacked, ["z.py"]),
                         "; no stacked member changed these files")
        self.assertEqual(train_git._stacked_on([], ["z.py"]), "")


if __name__ == "__main__":
    unittest.main()

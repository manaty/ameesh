# SPDX-License-Identifier: AGPL-3.0-only
"""#10879 : la réservation de migration bloque un candidat avant le balayage
d'auteurs ; N candidats bloqués par la même réservation sont reportés en
secondes, motif inchangé, sans courrier en double (#10728)."""
from __future__ import annotations

import dataclasses
import os
import subprocess
import time
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import storage, train, train_migrations, train_runner, train_runtime, work

from .support import PgTestCase
from .test_1467_train import MemoryPorts
from .test_l122_numeros_de_migration import NEXLINK, _declare, _depot


def _sha(repo, ref):
    return subprocess.run(["git", "-C", repo, "rev-parse", ref], check=True,
                          capture_output=True, text=True).stdout.strip()


class _PrecheckPorts(MemoryPorts):
    """Un port qui branche le vrai `Runtime.precheck` et refuse toute
    qualification : les candidats bloqués ne doivent jamais y arriver."""

    def __init__(self, rows, runtime):
        super().__init__(rows)
        self.runtime = runtime
        self.qualify_calls = []
        self.compose_calls = []

    def precheck(self, rows, base):
        return self.runtime.precheck(rows, base)

    def qualify(self, rows, base, mode):
        self.qualify_calls.append([r["work_item_id"] for r in rows])
        raise AssertionError("qualify/author scan must not run for a blocked lot")

    def compose(self, base, rows, nonce, sync=None):
        self.compose_calls.append([r["work_item_id"] for r in rows])
        raise AssertionError("compose must not run for a blocked lot")


class PrecheckPassTest(PgTestCase):
    """Rejeu : N candidats ajoutent une migration, un lot validé tient le
    numéro 848 (migration 847 sur la cible)."""

    def setUp(self):
        super().setUp()
        self.tmpdepot = os.path.join(self.tmp, "nexlink")
        branches = {"lot/c%d" % n: ["850_c%d.sql" % n] for n in range(1, 5)}
        self.repo = _depot(self.tmpdepot, "manaty/nexlink", NEXLINK.directory,
                           ["847_base.sql"], branches)
        self.cfg = _declare(self.db, self.cfg,
                            nexlink=(self.repo, "manaty/nexlink", NEXLINK.directory))
        self.base = _sha(self.repo, "develop")
        self.holder = self.lot("holder", "lot/holder")
        work.reserve_migration(self.db, self.holder["id"], 848, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.db.execute("INSERT INTO merge_queue (work_item_id, target, frozen_sha, queued_by)"
                        " VALUES (%s, %s, %s, %s)",
                        (self.holder["id"], "develop", self.base, "test"))
        self.candidates = []
        for n in range(1, 5):
            row = self.lot("c%d" % n, "lot/c%d" % n)
            frozen = _sha(self.repo, "lot/c%d" % n)
            self.candidates.append((row, frozen))

    def lot(self, title, branch):
        lot = work.add(self.db, title=title, issue_ref="manaty/nexlink#1",
                       app="nexlink", actor="mesh-design", branch=branch,
                       branch_target="develop")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (lot["id"],))
        return lot

    def rows(self):
        return [dict(work_item_id=lot["id"], generation=lot["id"], frozen_id=lot["id"],
                     frozen_sha=sha, target="develop",
                     source="github.com/manaty/nexlink", branch=lot["branch"],
                     queued_ts=0)
                for lot, sha in self.candidates]

    def runtime(self):
        allocator = train_migrations.Allocator(self.db, cfg=self.cfg, actor="ameesh train")
        runtime = object.__new__(train_runtime.Runtime)
        runtime.migrations = allocator
        runtime.repository = SimpleNamespace(
            project=SimpleNamespace(name="nexlink", github="manaty/nexlink",
                                    repo=self.repo, migrations=NEXLINK.directory),
            clone=SimpleNamespace(path=self.repo),
            source="github.com/manaty/nexlink", target_branch="develop")
        runtime.admissions = SimpleNamespace(wave=lambda: [])
        return runtime

    def expected_reason(self, holder):
        return ("migration %s -> %s: migration %s of manaty/nexlink already reserved "
                "by lot #%s (%s); not preempted: holder #%s is queued" % (
                    NEXLINK.label(850), NEXLINK.label(848), NEXLINK.label(848),
                    holder["id"], holder["title"], holder["id"]))

    def test_n_candidates_same_reservation_deferred_in_seconds_without_scan(self):
        ports = _PrecheckPorts(self.rows(), self.runtime())
        ports.base = self.base
        engine = train.Engine(ports, source="github.com/manaty/nexlink",
                              target="develop", policy=train.Policy(enabled=True))
        started = time.monotonic()
        result = engine.step(3600.0)
        elapsed = time.monotonic() - started
        self.assertEqual(result["result"], "empty", result)
        self.assertEqual(ports.qualify_calls, [])
        self.assertEqual(ports.compose_calls, [])
        self.assertLess(elapsed, 10.0, "precheck must report N lots in seconds")
        state = engine.ports.load()
        self.assertEqual(sorted(r["work_item_id"] for r in state["deferred"]),
                         sorted(lot["id"] for lot, _sha_ in self.candidates))
        reason = self.expected_reason(self.holder)
        deferred = [row for row in state["enrollment_deferred"]
                    if row.get("stage") == "composition"]
        self.assertEqual(len(deferred), 4, deferred)
        for row in deferred:
            self.assertEqual(row["reason"], reason)
            self.assertEqual(train_migrations.reservation_holder(row["reason"]),
                             (NEXLINK.label(848), str(self.holder["id"])))
        # Aucune réservation n'a été écrite par la prélecture.
        for lot, _sha_ in self.candidates:
            self.assertEqual(work.get(self.db, lot["id"])["migrations"], [])
        held = storage.of(self.db).work.migration_holder(848, "manaty/nexlink")
        self.assertEqual(int(held["id"]), self.holder["id"])

    def test_one_grouped_mail_for_all_candidates_and_same_idempotency_key(self):
        ports = _PrecheckPorts(self.rows(), self.runtime())
        ports.base = self.base
        engine = train.Engine(ports, source="github.com/manaty/nexlink",
                              target="develop", policy=train.Policy(enabled=True))
        engine.step(3600.0)
        state = engine.ports.load()
        passage = object.__new__(train_runner.Passage)
        passage.cfg = self.cfg
        passage.project = SimpleNamespace(name="nexlink", target="develop")
        passage.notify = mock.Mock()
        runtime = mock.Mock()
        runtime.load.return_value = state
        with mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: "pilot"), \
             mock.patch("ameesh.mail.send") as send:
            passage._notify_migration_blocked(self.db, runtime)
            self.assertEqual(send.call_count, 1)
            first = send.call_args
            passage._notify_migration_blocked(self.db, runtime)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(first, send.call_args)
        self.assertTrue(first.kwargs["idempotency_key"].startswith(
            "train-migration-blocked:nexlink:848:"))  # clé stable, un seul courrier groupé
        body = first.args[3]
        self.assertIn("lot #%s" % self.holder["id"], body)
        for lot, _sha_ in self.candidates:
            self.assertIn("#%s" % lot["id"], body)


class PrecheckShiftTest(PgTestCase):
    """Revue #10879 : le numéro d'un membre ne se prédit pas après un membre
    antérieur à migration non encore composé. Ici 101 est libre, 102 réservé :
    B ne doit pas être reporté (102) parce que A ajoute une migration avant lui
    — A pourrait être reporté par qualify/conflit/preflight et B prendrait 101."""

    def setUp(self):
        super().setUp()
        self.repo = _depot(os.path.join(self.tmp, "nexlink"), "manaty/nexlink",
                           NEXLINK.directory, ["100_base.sql"],
                           {"lot/a": ["150_a.sql"], "lot/b": ["151_b.sql"]})
        self.cfg = _declare(self.db, self.cfg,
                            nexlink=(self.repo, "manaty/nexlink", NEXLINK.directory))
        self.base = _sha(self.repo, "develop")
        holder = work.add(self.db, title="holder", issue_ref="manaty/nexlink#1",
                          app="nexlink", actor="mesh-design", branch="lot/holder",
                          branch_target="develop")
        work.reserve_migration(self.db, holder["id"], 102, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (holder["id"],))
        self.rows = []
        for n, title in enumerate(("a", "b"), start=1):
            lot = work.add(self.db, title=title, issue_ref="manaty/nexlink#%d" % n,
                           app="nexlink", actor="mesh-design", branch="lot/" + title,
                           branch_target="develop")
            self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                            (lot["id"],))
            self.rows.append(dict(
                work_item_id=lot["id"], generation=lot["id"], frozen_id=lot["id"],
                frozen_sha=_sha(self.repo, "lot/" + title), target="develop",
                source="github.com/manaty/nexlink", branch="lot/" + title,
                queued_ts=0))

    def test_second_member_is_not_predicted_after_an_uncomposed_first(self):
        allocator = train_migrations.Allocator(self.db, cfg=self.cfg, actor="ameesh train")
        runtime = object.__new__(train_runtime.Runtime)
        runtime.migrations = allocator
        runtime.repository = SimpleNamespace(
            project=SimpleNamespace(name="nexlink", github="manaty/nexlink",
                                    repo=self.repo, migrations=NEXLINK.directory),
            clone=SimpleNamespace(path=self.repo),
            source="github.com/manaty/nexlink", target_branch="develop")
        runtime.admissions = SimpleNamespace(wave=lambda: [])
        # Sans la revue, B était prédit en 102 (réservé) et levait MemberDeferred.
        runtime.precheck(self.rows, self.base)
        for row in self.rows:
            self.assertEqual(work.get(self.db, row["work_item_id"])["migrations"], [])


class PrecheckHolderFirstTest(PgTestCase):
    """#10854 conserve son ordre : un détenteur validé placé après le lot
    bloqué est essayé d'abord (HolderFirst), pas reporté comme un conflit."""

    def setUp(self):
        super().setUp()
        self.repo = _depot(os.path.join(self.tmp, "nexlink"), "manaty/nexlink",
                           NEXLINK.directory, ["847_base.sql"],
                           {"lot/ready": ["850_ready.sql"]})
        self.cfg = _declare(self.db, self.cfg,
                            nexlink=(self.repo, "manaty/nexlink", NEXLINK.directory))
        self.holder = work.add(self.db, title="holder", issue_ref="manaty/nexlink#1",
                               app="nexlink", actor="mesh-design", branch="lot/holder",
                               branch_target="develop")
        work.reserve_migration(self.db, self.holder["id"], 848, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.member = work.add(self.db, title="ready", issue_ref="manaty/nexlink#2",
                               app="nexlink", actor="mesh-design", branch="lot/ready",
                               branch_target="develop")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.member["id"],))
        self.frozen = _sha(self.repo, "lot/ready")

    def allocator(self, after, wave=()):
        allocator = train_migrations.Allocator(self.db, cfg=self.cfg, actor="ameesh train")
        allocator.scope(before=[], after=after, wave=wave, ceded=[])
        return allocator

    def test_holder_after_is_holder_first_and_after_cession_succeeds(self):
        section = dict(work_item_id=self.member["id"], generation=1, frozen_id=1,
                       frozen_sha=self.frozen, target="develop",
                       source="github.com/manaty/nexlink", branch="lot/ready")
        self.db.execute("INSERT INTO merge_queue (work_item_id, target, frozen_sha, queued_by)"
                        " VALUES (%s, %s, %s, %s)",
                        (self.holder["id"], "develop", self.frozen, "test"))
        allocator = self.allocator(after=[self.holder["id"]])
        old = 850
        with self.assertRaises(train.HolderFirst) as caught:
            allocator.precheck(section, old, 848, NEXLINK)
        self.assertEqual(caught.exception.holder, self.holder["id"])
        reason = str(caught.exception)
        self.assertEqual(reason, (
            "migration 850 -> 848: migration 848 of manaty/nexlink already reserved "
            "by lot #%s (holder); not preempted: holder #%s is queued"
            % (self.holder["id"], self.holder["id"])))
        self.assertEqual(work.get(self.db, self.member["id"])["migrations"], [])
        # Une fois le détenteur passé avant (ou cédé), le transfert est permis :
        # la prélecture n'écrit toujours rien.
        allocator = self.allocator(after=[], wave=[self.holder["id"]])
        self.assertTrue(allocator.precheck(section, old, 848, NEXLINK))
        self.assertEqual(work.reserved_migrations(work.get(self.db, self.holder["id"])),
                         [{"number": 848, "repo": "manaty/nexlink", "slot": "default"}])
        self.assertEqual(work.get(self.db, self.member["id"])["migrations"], [])

    def test_named_slot_lot_is_left_to_the_normal_path(self):
        from ameesh import migration_reservations as reservations

        work.reserve_migration(self.db, self.member["id"], release=True, repo=self.repo)
        tip = _sha(self.repo, "develop")
        reservations.update(self.db, self.holder["id"], ["hub"], repo=self.repo,
                            target_branch="develop", target_sha=tip, actor="dev")
        section = dict(work_item_id=self.holder["id"], generation=1, frozen_id=1,
                       frozen_sha=self.frozen, target="develop",
                       source="github.com/manaty/nexlink", branch="lot/holder")
        allocator = self.allocator(after=[])
        self.assertFalse(allocator.precheck(section, 850, 848, NEXLINK))


class DryRunTransferTest(PgTestCase):
    """`dry_run` partage exactement les validations du transfert, sans écrire."""

    def setUp(self):
        super().setUp()
        self.repo = _depot(os.path.join(self.tmp, "nexlink"), "manaty/nexlink",
                           NEXLINK.directory, ["847_base.sql"])
        self.cfg = _declare(self.db, self.cfg,
                            nexlink=(self.repo, "manaty/nexlink", NEXLINK.directory))
        self.holder = work.add(self.db, title="holder", issue_ref="manaty/nexlink#1",
                               app="nexlink", actor="mesh-design", branch="lot/holder",
                               branch_target="develop")
        work.reserve_migration(self.db, self.holder["id"], 848, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (self.holder["id"],))
        self.member = work.add(self.db, title="member", issue_ref="manaty/nexlink#2",
                               app="nexlink", actor="mesh-design", branch="lot/member",
                               branch_target="develop")
        work.reserve_migration(self.db, self.member["id"], 849, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.member["id"],))

    def numbers(self, lot):
        return [row["number"] for row in work.get(self.db, lot["id"])["migrations"]]

    def test_dry_run_would_transfer_but_writes_nothing(self):
        storage_work = storage.of(self.db).work
        events = self.db.query(
            "SELECT count(*) AS n FROM work_item_events WHERE work_item_id IN (%s, %s)",
            (self.holder["id"], self.member["id"]))[0]["n"]
        moved = storage_work.transfer_migration(
            self.member["id"], "manaty/nexlink", 848, note="", actor="ameesh train",
            issue_ref=self.member["issue_ref"], dry_run=True)
        self.assertTrue(moved.get("would_transfer"), moved)
        self.assertEqual(self.numbers(self.holder), [848])
        self.assertEqual(self.numbers(self.member), [849])
        after = self.db.query(
            "SELECT count(*) AS n FROM work_item_events WHERE work_item_id IN (%s, %s)",
            (self.holder["id"], self.member["id"]))[0]["n"]
        self.assertEqual(after, events)
        # Le même appel sans dry_run transfère bien le numéro.
        moved = storage_work.transfer_migration(
            self.member["id"], "manaty/nexlink", 848, note="", actor="ameesh train",
            issue_ref=self.member["issue_ref"])
        self.assertEqual(int(moved["holder"]["id"]), self.holder["id"])
        self.assertEqual(self.numbers(self.member), [848, 849])
        self.assertEqual(self.numbers(self.holder), [])

    def test_dry_run_refusal_matches_real_refusal(self):
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.db.execute("INSERT INTO merge_queue (work_item_id, target, frozen_sha, queued_by)"
                        " VALUES (%s, %s, %s, %s)",
                        (self.holder["id"], "develop", "a" * 40, "test"))
        storage_work = storage.of(self.db).work
        dry = storage_work.transfer_migration(
            self.member["id"], "manaty/nexlink", 848, note="", actor="ameesh train",
            issue_ref=self.member["issue_ref"], dry_run=True)
        real = storage_work.transfer_migration(
            self.member["id"], "manaty/nexlink", 848, note="", actor="ameesh train",
            issue_ref=self.member["issue_ref"])
        self.assertEqual(dry["refused"], real["refused"])
        self.assertEqual(int(dry["holder"]["id"]), self.holder["id"])
        self.assertEqual(self.numbers(self.holder), [848])
        self.assertEqual(self.numbers(self.member), [849])

    def test_removed_validated_holder_cedes_number(self):
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.db.execute("INSERT INTO merge_queue (work_item_id, target, frozen_sha, queued_by)"
                        " VALUES (%s, %s, %s, %s)",
                        (self.holder["id"], "develop", "a" * 40, "test"))
        self.db.execute("DELETE FROM merge_queue WHERE work_item_id = %s", (self.holder["id"],))
        for kind, verdict in (("frozen", None), ("verdict", "ok")):
            self.db.execute("INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, verdict)"
                            " VALUES (%s, %s, %s, %s, %s)",
                            (self.holder["id"], kind, "a" * 40, "test", verdict))
        storage_work = storage.of(self.db).work
        args = (self.member["id"], "manaty/nexlink", 848)
        kwargs = dict(note="", actor="ameesh train", issue_ref=self.member["issue_ref"])
        self.assertTrue(storage_work.transfer_migration(*args, **kwargs, dry_run=True).get("would_transfer"))
        moved = storage_work.transfer_migration(*args, **kwargs)
        self.assertEqual(int(moved["holder"]["id"]), self.holder["id"])
        self.assertEqual(self.numbers(self.holder), [])
        self.assertEqual(self.numbers(self.member), [848, 849])

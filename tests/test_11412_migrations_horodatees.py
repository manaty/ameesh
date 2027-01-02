# SPDX-License-Identifier: AGPL-3.0-only
"""#11412 : migrations horodatées à la composition (mode de projet).

Un projet qui déclare `{"numbering": "timestamp"}` dans `.ameesh/migrations.json`
ne réserve plus de numéro : la composition du paquet pose à chaque migration
ajoutée un horodatage strictement croissant au-dessus de la cible, dans l'ordre
de composition. Aucun lot n'attend le numéro d'un autre, aucun trou n'est à
combler ; la déclaration de staging suit le fichier renommé. Un projet sans ce
réglage garde la numérotation contiguë.
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from ameesh import migrations, packet_candidates, train_migrations
from ameesh import staging_migrations as sm
from ameesh.train import TrainError
from ameesh.train import MemberDeferred

from .test_l160b_radar import MIG, _git, _write
from .test_10710_train_declarations import (
    POLICY, _commit_tree, _declaration, _member, _policy, _sha, _train_commit)

SETTING = json.dumps({"schema": "ameesh-migrations/1", "numbering": "timestamp"}) + "\n"
NOW = datetime.datetime(2026, 12, 29, 12, 30, 0, tzinfo=datetime.timezone.utc)


class NumberingSettingTest(unittest.TestCase):
    def test_absent_setting_is_numbered(self):
        self.assertEqual(migrations.parse_numbering(None), migrations.NUMBERED)

    def test_declared_modes(self):
        self.assertEqual(migrations.parse_numbering(SETTING), migrations.TIMESTAMP)
        self.assertEqual(migrations.parse_numbering(
            b'{"schema": "ameesh-migrations/1", "numbering": "numbered"}'),
            migrations.NUMBERED)

    def test_unreadable_setting_refuses(self):
        for data in (b"{", b'{"numbering": "timestamp"}',
                     b'{"schema": "ameesh-migrations/1", "numbering": "date"}',
                     b'{"schema": "ameesh-migrations/1", "other": 1}'):
            with self.subTest(data=data), self.assertRaises(migrations.NumberingError):
                migrations.parse_numbering(data)

    def test_stamps_follow_the_clock_above_a_numbered_history(self):
        self.assertEqual(migrations.next_stamps(846, 2, NOW),
                         [20261229123000, 20261229123001])

    def test_stamps_stay_strictly_above_a_later_floor(self):
        # another host's clock is ahead, or two members in the same second
        self.assertEqual(migrations.next_stamps(20261229123000, 1, NOW), [20261229123001])
        self.assertEqual(migrations.next_stamps(20261229235959, 1, NOW), [20261230000000])

    def test_stamp_shape(self):
        self.assertTrue(migrations.is_stamp(20261229123000))
        self.assertFalse(migrations.is_stamp(20261229126000))
        self.assertFalse(migrations.is_stamp(847))


class _Repo(unittest.TestCase):
    stamped = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-11412-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@localhost")
        _write(self.repo, MIG + "/0846_base.sql", "-- 846 base\n")
        _write(self.repo, POLICY, _policy({}))
        if self.stamped:
            _write(self.repo, migrations.NUMBERING_PATH, SETTING)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.layout = train_migrations.with_numbering(
            train_migrations.Layout(MIG, 4), self.repo, self.base)

    def lot(self, branch, files):
        _git(self.repo, "checkout", "-q", "-b", branch, self.base)
        for path, text in files.items():
            _write(self.repo, path, text)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", branch)
        frozen = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        return frozen

    def compose(self, order, frozen, allocator=None):
        """Merge each lot on the composed prefix and stamp it, in `order`."""
        prefix, entries = self.base, []
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", prefix)
        for lot in order:
            _git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge %s" % lot, frozen[lot])
            merged = _git(self.repo, "rev-parse", "HEAD")
            row = dict(work_item_id=lot, branch="lot/%d" % lot, generation=1,
                       target="main", frozen_id=1, frozen_sha=frozen[lot],
                       source="github.com/o/r")
            out = train_migrations.rewrite(self.repo, prefix, merged, self.layout, row,
                                           allocator=allocator, now=NOW)
            entries.extend(out["migrations"])
            prefix = _commit_tree(self.repo, out["tree"], [merged], "composed %d" % lot)
            _git(self.repo, "checkout", "-q", "-f", "-B", "main", prefix)
        return prefix, entries


class _NoAllocator:
    def reserve(self, *args, **kwargs):
        raise AssertionError("timestamp mode reserves nothing")


class StampedCompositionTest(_Repo):
    def lots(self):
        # lot 2 wrote its file first: the writing time never orders anything
        return {
            1: self.lot("lot/1", {MIG + "/20261229120000_a.sql": "create table a (id int);\n"}),
            2: self.lot("lot/2", {MIG + "/20261229110000_b.sql": "create table b (id int);\n"}),
        }

    def test_both_orders_compose_without_waiting_and_in_composition_order(self):
        frozen = self.lots()
        for order in ((1, 2), (2, 1)):
            with self.subTest(order=order):
                head, entries = self.compose(order, frozen, allocator=_NoAllocator())
                self.assertEqual([(entry["work_item_id"], entry["landed"]) for entry in entries],
                                 [(order[0], 20261229123000), (order[1], 20261229123001)])
                train_migrations.audit(self.repo, self.base, head, self.layout)
                names = sorted(os.path.basename(name) for name in _git(
                    self.repo, "ls-tree", "-r", "--name-only", head, "--", MIG).splitlines())
                first = "a" if order[0] == 1 else "b"
                second = "b" if first == "a" else "a"
                self.assertEqual(names, ["0846_base.sql",
                                         "20261229123000_%s.sql" % first,
                                         "20261229123001_%s.sql" % second])

    def test_reconstruction_replays_the_persisted_stamps(self):
        frozen = self.lots()
        _head, entries = self.compose((1,), frozen)
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "again", frozen[1])
        merged = _git(self.repo, "rev-parse", "HEAD")
        row = dict(work_item_id=1, frozen_sha=frozen[1])
        later = NOW + datetime.timedelta(hours=3)
        out = train_migrations.rewrite(self.repo, self.base, merged, self.layout, row,
                                       expected=entries, now=later)
        self.assertEqual(out["migrations"], entries)

    def test_audit_refuses_a_stamp_not_above_the_base(self):
        frozen = {1: self.lot("lot/1", {MIG + "/0847_a.sql": "create table a (id int);\n"})}
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "m", frozen[1])
        with self.assertRaises(TrainError):
            train_migrations.audit(self.repo, self.base,
                                   _git(self.repo, "rev-parse", "HEAD"), self.layout)

    def test_a_numbered_file_is_deferred_with_its_remedy(self):
        frozen = {1: self.lot("lot/1", {MIG + "/0847_a.sql": "create table a (id int);\n"})}
        with self.assertRaises(MemberDeferred) as caught:
            self.compose((1,), frozen)
        self.assertIn("<YYYYMMDDHHMMSS>_<name>.sql", str(caught.exception))

    def test_declaration_and_restore_follow_the_stamp(self):
        sql = "DROP TABLE legacy;\n"
        old_sql = MIG + "/20261229120000_drop.sql"
        new_sql = MIG + "/20261229123000_drop.sql"
        old_restore = "src/ameesh/rollback/20261229120000_restore.sql"
        new_restore = "src/ameesh/rollback/20261229123000_restore.sql"
        declaration = dict(_declaration(sql, 1, old_restore),
                           decision=42, approval_option="a")
        frozen = {1: self.lot("lot/1", {old_sql: sql, old_restore: "-- restore\n",
                                        POLICY: _policy({old_sql: declaration})})}
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "m", frozen[1])
        merged = _git(self.repo, "rev-parse", "HEAD")
        out = train_migrations.rewrite(self.repo, self.base, merged, self.layout,
                                       dict(work_item_id=1, frozen_sha=frozen[1]), now=NOW)
        moved = json.loads(_git(self.repo, "show", out["tree"] + ":" + POLICY))
        self.assertEqual(list(moved["declarations"]), [new_sql])
        self.assertEqual(moved["declarations"][new_sql]["restore"], new_restore)
        self.assertEqual(moved["declarations"][new_sql]["checksum"], _sha(sql))
        sha = _train_commit(self.repo, out["tree"], self.base, [_member(1, frozen[1])],
                            [(1, 20261229120000, 20261229123000)],
                            [(old_sql, new_sql, 1), (old_restore, new_restore, 1)])
        calls = []
        report = sm.inventory(sm.GitTree(self.repo, sha), [new_sql],
                              signed_decision=lambda *args: calls.append(args) or True)
        # same SQL, same decision: nothing to sign again
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a")])

    def test_packet_candidates_hold_nobody_on_a_shared_stamp(self):
        frozen = {1: self.lot("lot/1", {MIG + "/20261229120000_a.sql": "create table a (id int);\n"}),
                  2: self.lot("lot/2", {MIG + "/20261229120000_b.sql": "create table b (id int);\n"}),
                  3: self.lot("lot/3", {MIG + "/0847_c.sql": "create table c (id int);\n"})}
        candidates = [dict(work_item=lot, source=sha, ready=True, error="", causes=[],
                           priority=2, created_ts=lot)
                      for lot, sha in sorted(frozen.items())]
        packet_candidates._migration_collisions(
            None, candidates, where=self.repo, package_base=self.base, directory=MIG,
            slug="o/r", target_branch="main")
        self.assertEqual([entry["ready"] for entry in candidates], [True, True, False])
        self.assertEqual(candidates[2]["causes"][0]["case"], "name")


class OwnDeclarationFileTest(_Repo):
    """#11412 : une déclaration de staging par migration, dans son fichier."""

    SQL = "-- 20261229120000 : retrait\nDROP TABLE legacy;\n"
    OLD = MIG + "/20261229120000_drop.sql"
    NEW = MIG + "/20261229123000_drop.sql"
    OLD_RESTORE = "src/ameesh/rollback/20261229120000_restore.sql"
    NEW_RESTORE = "src/ameesh/rollback/20261229123000_restore.sql"

    def own(self, path, sql, restore, **extra):
        entry = dict(_declaration(sql, 1, restore, decision=42, approval_option="a"),
                     path=path, **extra)
        return {sm.declaration_file(path): json.dumps(entry, indent=2) + "\n"}

    def frozen_tree(self, files):
        frozen = self.lot("lot/1", files)
        return sm.GitTree(self.repo, frozen), frozen

    def test_own_file_is_read_with_the_common_file(self):
        tree, _ = self.frozen_tree(dict({self.OLD: self.SQL, self.OLD_RESTORE: "-- r\n"},
                                        **self.own(self.OLD, self.SQL, self.OLD_RESTORE)))
        declared = tree.policy()["declarations"]
        self.assertEqual(declared[self.OLD]["restore"], self.OLD_RESTORE)
        self.assertNotIn("path", declared[self.OLD])
        report = sm.inventory(tree, [self.OLD], signed_decision=lambda *args: True)
        self.assertTrue(report["allowed"], report)

    def test_same_migration_declared_on_both_sides_is_refused(self):
        common = {self.OLD: _declaration(self.SQL, 1, self.OLD_RESTORE)}
        tree, _ = self.frozen_tree(dict({self.OLD: self.SQL, self.OLD_RESTORE: "-- r\n",
                                         POLICY: _policy(common)},
                                        **self.own(self.OLD, self.SQL, self.OLD_RESTORE)))
        with self.assertRaises(sm.Refused) as caught:
            tree.policy()
        self.assertIn("declared both", str(caught.exception))

    def test_a_file_named_after_another_migration_is_refused(self):
        entry = dict(_declaration(self.SQL, 1, self.OLD_RESTORE), path=self.OLD)
        tree, _ = self.frozen_tree({self.OLD: self.SQL,
                                    sm.DECLARATIONS_DIR + "/other.json": json.dumps(entry)})
        with self.assertRaises(sm.Refused):
            tree.policy()

    def test_own_file_follows_the_stamp_and_needs_no_new_signature(self):
        # #11840 : une déclaration liée à une décision signée garde les octets
        # de sa migration (la somme signée reste exacte) et suit le chemin
        frozen = self.lot("lot/1", dict({self.OLD: self.SQL, self.OLD_RESTORE: "-- r\n"},
                                        **self.own(self.OLD, self.SQL, self.OLD_RESTORE)))
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "m", frozen)
        merged = _git(self.repo, "rev-parse", "HEAD")
        out = train_migrations.rewrite(self.repo, self.base, merged, self.layout,
                                       dict(work_item_id=1, frozen_sha=frozen), now=NOW)
        old_file, new_file = sm.declaration_file(self.OLD), sm.declaration_file(self.NEW)
        self.assertIn({"from": old_file, "to": new_file}, out["migrations"][0]["files"])
        moved = json.loads(_git(self.repo, "show", out["tree"] + ":" + new_file))
        new_sql = _git(self.repo, "show", out["tree"] + ":" + self.NEW) + "\n"
        # #11840 : signed sum, so the bytes (and their comment) stay as frozen
        self.assertEqual(new_sql, self.SQL)
        self.assertEqual((moved["path"], moved["restore"], moved["checksum"]),
                         (self.NEW, self.NEW_RESTORE, _sha(self.SQL)))
        traces = [(item["from"], item["to"], 1) for item in out["migrations"][0]["files"]]
        sha = _train_commit(self.repo, out["tree"], self.base, [_member(1, frozen)],
                            [(1, 20261229120000, 20261229123000)], traces)
        calls = []
        report = sm.inventory(sm.GitTree(self.repo, sha), [self.NEW],
                              signed_decision=lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual([call[:3] for call in calls], [(42, 1, "a")])

    def test_unsigned_own_file_follows_the_stamp_in_comments(self):
        # #10865 unchanged without a signed decision: the own stamp in the
        # comment follows and the checksum is re-bound to the new bytes
        entry = dict(_declaration(self.SQL, 1, self.OLD_RESTORE), path=self.OLD)
        frozen = self.lot("lot/1", {self.OLD: self.SQL, self.OLD_RESTORE: "-- r\n",
                                    sm.declaration_file(self.OLD): json.dumps(entry) + "\n"})
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "m", frozen)
        merged = _git(self.repo, "rev-parse", "HEAD")
        out = train_migrations.rewrite(self.repo, self.base, merged, self.layout,
                                       dict(work_item_id=1, frozen_sha=frozen), now=NOW)
        new_sql = _git(self.repo, "show", out["tree"] + ":" + self.NEW) + "\n"
        self.assertIn("20261229123000", new_sql)
        moved = json.loads(_git(self.repo, "show", "%s:%s" % (
            out["tree"], sm.declaration_file(self.NEW))))
        self.assertEqual(moved["checksum"], _sha(new_sql))

    def test_a_changed_sql_is_not_rebound(self):
        frozen = self.lot("lot/1", dict({self.OLD: self.SQL, self.OLD_RESTORE: "-- r\n"},
                                        **self.own(self.OLD, self.SQL, self.OLD_RESTORE)))
        _git(self.repo, "checkout", "-q", "-f", "-B", "main", self.base)
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "m", frozen)
        merged = _git(self.repo, "rev-parse", "HEAD")
        out = train_migrations.rewrite(self.repo, self.base, merged, self.layout,
                                       dict(work_item_id=1, frozen_sha=frozen), now=NOW)
        tree = _git(self.repo, "rev-parse", out["tree"])
        _git(self.repo, "checkout", "-q", "-f", "--detach", merged)
        _git(self.repo, "read-tree", tree)
        _git(self.repo, "checkout-index", "-a", "-f")
        _write(self.repo, self.NEW, "DROP TABLE other;\n")
        _git(self.repo, "add", "-A")
        forged = _git(self.repo, "write-tree")
        traces = [(item["from"], item["to"], 1) for item in out["migrations"][0]["files"]]
        sha = _train_commit(self.repo, forged, self.base, [_member(1, frozen)],
                            [(1, 20261229120000, 20261229123000)], traces)
        report = sm.inventory(sm.GitTree(self.repo, sha), [self.NEW],
                              signed_decision=lambda *args: True)
        self.assertFalse(report["allowed"], report)


class NumberedProjectUnchangedTest(_Repo):
    stamped = False

    def test_numbered_mode_still_renumbers_contiguously_and_reserves(self):
        self.assertFalse(self.layout.stamped)
        frozen = {1: self.lot("lot/1", {MIG + "/0848_a.sql": "create table a (id int);\n"})}
        reserved = []

        class Allocator:
            def reserve(self, row, path, old, new, target, base=None):
                reserved.append((old, new))

        head, entries = self.compose((1,), frozen, allocator=Allocator())
        self.assertEqual([(entry["reserved"], entry["landed"]) for entry in entries],
                         [(848, 847)])
        self.assertEqual(reserved, [(848, 847)])
        train_migrations.audit(self.repo, self.base, head, self.layout)

    def test_unreadable_setting_refuses_the_composition(self):
        _write(self.repo, migrations.NUMBERING_PATH, "{")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "broken setting")
        broken = _git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(TrainError):
            train_migrations.with_numbering(self.layout, self.repo, broken)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""#10700: a corrected packet head keeps its exact composition receipts.

The packet of v2.38.2 had its composition receipt at 572878071d, then two
test-only corrections were pushed, then the merge of the corrected head
01ba54f15 had no explicit receipt. Release notes must still name the three
shipped lots and never turn merge prose (auto-merge #2813) into delivered
lots; a delta composing a unit without an exact receipt is signalled as
missing (#11686: an in-place `src/` correction composes none).
"""
from __future__ import annotations

import datetime
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import packet_snapshot, release_cutoff, storage

UNITS = [(10682, "unit-10682"), (10683, "unit-10683"), (10686, "unit-10686")]


class _Rules:
    def zone(self):
        return datetime.timezone.utc


class ReleaseCorrectionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.repo = temp.name
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        Path(self.repo, "src").mkdir()
        Path(self.repo, "tests").mkdir()
        Path(self.repo, "src/base.py").write_text("base\n", encoding="utf-8")
        Path(self.repo, "tests/test_base.py").write_text("base\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.rev("HEAD")
        branch = "integration/paquet-h-test"
        self.git("checkout", "-q", "-b", branch)
        units = []
        for lot, name in UNITS:
            self.git("checkout", "-q", "-b", name, self.base)
            path = "src/%s.py" % name
            Path(self.repo, path).write_text("value = %d\n" % lot, encoding="utf-8")
            self.git("add", path)
            self.git("commit", "-q", "-m", "source #%d" % lot)
            source = self.rev("HEAD")
            self.git("checkout", "-q", branch)
            self.git("merge", "--no-ff", "-q", name, "-m",
                     "composition : #%d %s\n\namesh-work: %d"
                     % (lot, source[:12], lot))
            units.append({"work_item_id": lot, "unit_sha": self.rev("HEAD"),
                          "source_sha": source})
        self.snapshot_head = self.rev("HEAD")
        rows = []
        for index, ((lot, _name), unit) in enumerate(zip(UNITS, units), 1):
            rows.append("| %d | #%d | `%s` | `%s` | composition |"
                        % (index, lot, unit["source_sha"][:12],
                           unit["unit_sha"][:12]))
        manifest = (
            "# Paquet integration/paquet-h-test — composition\n\n"
            "## Composition (3 unités, 3 lots)\n\n"
            "| unité | lot(s) | source | commit | note |\n"
            "|---|---|---|---|---|\n"
            + "\n".join(rows) + "\n"
        )
        self.receipt = {
            "id": 1615,
            "repository": "manaty/ameesh",
            "target": "main",
            "branch": branch,
            "head_sha": self.snapshot_head,
            "base_sha": self.base,
            "payload": {"version": 1, "units": units,
                        "manifest": manifest, "tests": {"status": "parallel"}},
        }
        self.branch = branch

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True).stdout

    def rev(self, ref):
        return self.git("rev-parse", ref).strip()

    def deliver(self, corrections: list[dict[str, str]], trailer: int = 0,
                subject: str = "") -> str:
        """Push corrections on the carrier, then merge it into main; a
        `trailer` lot or a `composition :` `subject` makes them composition
        commits, not corrections."""
        for index, files in enumerate(corrections):
            for path, content in files.items():
                target = Path(self.repo, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as stream:
                    stream.write(content)
                self.git("add", path)
            message = subject or "test(#10692): correction %d" % index
            if trailer:
                message += "\n\nameesh-work: %d" % trailer
            self.git("commit", "-q", "-m", message)
        tested = self.rev("HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-q", self.branch, "-m",
                 "Merge pull request #7774 from manaty/%s\n\n"
                 "Paquet h-test — 3 unités sur main %s\n\n"
                 "Merged by ameesh at the published head %s into main "
                 "(packet auto-merge, #2813)."
                 % (self.branch, self.base[:12], tested))
        return self.rev("HEAD")

    def packets(self, merge_head: str, receipt=None):
        def lookup(**kwargs):
            if receipt is None:
                return None
            return receipt if kwargs.get("head") == self.snapshot_head else None
        receipts = [] if receipt is None else [receipt]
        with mock.patch.object(packet_snapshot, "lookup", side_effect=lookup), \
             mock.patch.object(packet_snapshot, "branch_receipts",
                               return_value=receipts):
            return release_cutoff.packets_between(
                self.repo, self.base, merge_head, db=object(),
                target_branch="main")

    def notes(self, merge_head: str, packets, direct) -> tuple[str, list[int]]:
        text, included, _excluded = release_cutoff.generate_notes(
            project=SimpleNamespace(name="ameesh"), repo=self.repo,
            since=self.base, target=merge_head, version="2.38.2",
            cutoff_label="paquet #7774", cutoff_at=0.0, rules=_Rules(),
            previous={"version": "2.38.1", "tag": "v2.38.1", "commit": self.base},
            floor="patch", floor_reason="", packets=packets, direct=direct,
            migrations=[])
        return text, included

    def test_test_only_corrections_keep_the_receipted_composition(self):
        merge = self.deliver([
            {"tests/test_base.py": "correction 1\n"},
            {"tests/test_correction.py": "correction 2\n"},
        ])
        packets, direct = self.packets(merge, self.receipt)
        self.assertEqual(1, len(packets))
        packet = packets[0]
        self.assertEqual([10682, 10683, 10686], packet.units)
        self.assertEqual("packet-snapshot:1615", packet.manifest)
        self.assertEqual("2 in-place corrections after the receipted head %s"
                         % self.snapshot_head[:12], packet.note)
        self.assertEqual([], direct)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([10682, 10683, 10686], included)
        self.assertIn("#10682", text)
        self.assertIn("#10683", text)
        self.assertIn("#10686", text)
        self.assertNotIn("#2813", text)
        self.assertIn("packet-snapshot:1615", text)

    def test_in_place_src_corrections_keep_the_receipted_composition(self):
        # #11686, v2.61.0 (PR #8659): receipt at the composition head, then
        # two review corrections in `src/` on the carrier; the notes said
        # "Lots inclus : aucun".
        merge = self.deliver([
            {"src/main.py": "help order\n"},
            {"src/notify.py": "channels optional\n"},
        ])
        packets, direct = self.packets(merge, self.receipt)
        packet = packets[0]
        self.assertEqual([10682, 10683, 10686], packet.units)
        self.assertEqual("packet-snapshot:1615", packet.manifest)
        self.assertEqual("2 in-place corrections after the receipted head %s"
                         % self.snapshot_head[:12], packet.note)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([10682, 10683, 10686], included)
        self.assertIn("#10686", text)
        self.assertNotIn("(units not named)", text)
        self.assertNotIn("#2813", text)

    def test_a_composing_delta_without_exact_receipt_signals_the_gap(self):
        merge = self.deliver([{"src/release_fix.py": "fix = True\n"}], trailer=9999)
        packets, direct = self.packets(merge, self.receipt)
        packet = packets[0]
        self.assertEqual([], packet.units)
        self.assertEqual("", packet.manifest)
        self.assertIn("exact composition missing", packet.note)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([], included)
        self.assertIn("(units not named)", text)
        self.assertIn("exact composition missing", text)
        self.assertNotIn("#2813", text)

    def test_a_single_parent_composition_header_is_not_a_correction(self):
        # #11686 review (ameesh-cx2): no trailer, but the `composition :`
        # header cites #9999, whether or not it is a receipted unit.
        for lot in (9999, 10686):
            with self.subTest(lot=lot):
                self.setUp()
                merge = self.deliver([{"src/release_fix.py": "fix = True\n"}],
                                     subject="composition : #%d 137e2ad67c1d" % lot)
                packets, direct = self.packets(merge, self.receipt)
                packet = packets[0]
                self.assertEqual([], packet.units)
                self.assertEqual("", packet.manifest)
                self.assertIn("exact composition missing", packet.note)
                text, included = self.notes(merge, packets, direct)
                self.assertEqual([], included)
                self.assertNotIn("#9999", text)

    def test_no_receipt_never_takes_merge_prose_as_delivered_lots(self):
        merge = self.deliver([{"tests/test_base.py": "correction\n"}])
        packets, direct = self.packets(merge, receipt=None)
        packet = packets[0]
        self.assertEqual([], packet.units)
        self.assertIn("exact composition missing", packet.note)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([], included)
        self.assertNotIn("#2813", text)

    def test_a_committed_manifest_is_still_the_historical_authority(self):
        Path(self.repo, "reviews").mkdir()
        Path(self.repo, "reviews/integration-paquet-h-test.md").write_text(
            self.receipt["payload"]["manifest"], encoding="utf-8")
        self.git("add", "reviews/integration-paquet-h-test.md")
        self.git("commit", "-q", "-m", "manifest")
        merge = self.deliver([{"tests/test_base.py": "correction\n"}])
        packets, direct = self.packets(merge, receipt=None)
        packet = packets[0]
        self.assertEqual([10682, 10683, 10686], packet.units)
        self.assertEqual("reviews/integration-paquet-h-test.md", packet.manifest)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([10682, 10683, 10686], included)
        self.assertNotIn("#2813", text)

    def test_a_stale_manifest_with_composing_delta_after_receipt_is_not_exact(self):
        # The manifest was committed before the receipt, then the carrier
        # composed another unit with no exact receipt: the manifest is
        # stale, so notes must signal the missing composition instead.
        self.git("checkout", "-q", "main")
        Path(self.repo, "reviews").mkdir()
        Path(self.repo, "reviews/integration-paquet-h-test.md").write_text(
            self.receipt["payload"]["manifest"], encoding="utf-8")
        self.git("add", "reviews/integration-paquet-h-test.md")
        self.git("commit", "-q", "-m", "manifest")
        self.git("checkout", "-q", self.branch)
        merge = self.deliver([{"src/release_fix.py": "fix = True\n"}], trailer=9999)
        packets, direct = self.packets(merge, self.receipt)
        packet = packets[0]
        self.assertEqual([], packet.units)
        self.assertEqual("", packet.manifest)
        self.assertIn("exact composition missing", packet.note)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([], included)
        self.assertIn("(units not named)", text)
        self.assertNotIn("#2813", text)
        self.assertNotIn("#10682", text)


class BranchReceiptsTest(unittest.TestCase):
    def test_branch_receipts_validates_and_normalizes_the_branch_filter(self):
        receipt = {
            "id": 7, "head_sha": "a" * 40, "base_sha": "b" * 40,
            "payload": {"version": 1, "manifest": "",
                        "units": [{"work_item_id": 12, "unit_sha": "c" * 40}]},
        }
        st = mock.Mock()
        st.work.packet_snapshots.return_value = [receipt]
        with mock.patch.object(storage, "of", return_value=st):
            rows = packet_snapshot.branch_receipts(
                db=object(), repository="Acme/App",
                branch="integration/paquet-x", target="origin/main")
        self.assertEqual([receipt], rows)
        st.work.packet_snapshots.assert_called_once_with(
            repository="acme/app", target="main", package_id=None,
            branch="integration/paquet-x")


if __name__ == "__main__":
    unittest.main()

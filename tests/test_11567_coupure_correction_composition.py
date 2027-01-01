# SPDX-License-Identifier: AGPL-3.0-only
"""#11567: a pilot's forward test-only composition merge keeps the receipt.

Packet h-20261230-17 (PR #8544, release 2.60.4) had its composition receipt
at e7652a884f for #11557 and #11564. A test-only correction commit was then
merged into the carrier with a `composition : #11557 ...` merge (404dc3072),
without a new receipt. The cutoff announced no lots and the staging request
carried no `--lots`.

A composition merge of a member's correction keeps the receipted
composition when the lot it cites is already one of the receipt's units
(#11686: whatever the paths it touches). The receipt remains the
only source of the delivered units; merge prose never adds a lot.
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

from ameesh import packet_snapshot, release_cutoff

UNITS = [(10682, "unit-10682"), (10683, "unit-10683"), (10686, "unit-10686")]
RECEIPT_ID = 1831


class _Rules:
    def zone(self):
        return datetime.timezone.utc


class ForwardCompositionCorrectionTest(unittest.TestCase):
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
        self.branch = "integration/paquet-h-test"
        self.git("checkout", "-q", "-b", self.branch)
        self.sources = {}
        units = []
        for lot, name in UNITS:
            self.git("checkout", "-q", "-b", name, self.base)
            path = "src/%s.py" % name
            Path(self.repo, path).write_text("value = %d\n" % lot, encoding="utf-8")
            self.git("add", path)
            self.git("commit", "-q", "-m", "source #%d" % lot)
            source = self.rev("HEAD")
            self.sources[lot] = source
            self.git("checkout", "-q", self.branch)
            self.git("merge", "--no-ff", "-q", name, "-m",
                     "composition : #%d %s\n\nameesh-work: %d"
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
            "id": RECEIPT_ID,
            "repository": "manaty/ameesh",
            "target": "main",
            "branch": self.branch,
            "head_sha": self.snapshot_head,
            "base_sha": self.base,
            "payload": {"version": 1, "units": units,
                        "manifest": manifest, "tests": {"status": "parallel"}},
        }

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True).stdout

    def rev(self, ref):
        return self.git("rev-parse", ref).strip()

    def forward_merge(self, lot: int, files: dict[str, str], *,
                      subject: str | None = None, trailer: bool = True) -> str:
        """A test-only correction branch merged onto the receipted carrier."""
        branch = "fix-%d" % lot
        self.git("checkout", "-q", "-b", branch, self.sources[lot])
        for path, content in files.items():
            target = Path(self.repo, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as stream:
                stream.write(content)
            self.git("add", path)
        self.git("commit", "-q", "-m", "test(#%d): correction" % lot)
        fix = self.rev("HEAD")
        self.git("checkout", "-q", self.branch)
        title = subject or "composition : #%d %s" % (lot, fix[:12])
        message = title + ("\n\nameesh-work: %d" % lot if trailer else "") + "\n"
        self.git("merge", "--no-ff", "-q", branch, "-m", message)
        return self.rev("HEAD")

    def deliver(self) -> str:
        """Merge the carrier into main as the packet auto-merge would."""
        head = self.rev("HEAD")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-q", self.branch, "-m",
                 "Merge pull request #7774 from manaty/%s\n\n"
                 "Paquet h-test — 3 unités sur main %s\n\n"
                 "Merged by ameesh at the published head %s into main "
                 "(packet auto-merge, #2813)."
                 % (self.branch, self.base[:12], head))
        return self.rev("HEAD")

    def packets(self, merge_head: str):
        def lookup(**kwargs):
            return self.receipt if kwargs.get("head") == self.snapshot_head else None
        with mock.patch.object(packet_snapshot, "lookup", side_effect=lookup), \
             mock.patch.object(packet_snapshot, "branch_receipts",
                               return_value=[self.receipt]):
            return release_cutoff.packets_between(
                self.repo, self.base, merge_head, db=object(),
                target_branch="main")

    def notes(self, merge_head: str, packets, direct) -> tuple[str, list[int]]:
        text, included, _excluded = release_cutoff.generate_notes(
            project=SimpleNamespace(name="ameesh"), repo=self.repo,
            since=self.base, target=merge_head, version="2.60.5",
            cutoff_label="paquet #7774", cutoff_at=0.0, rules=_Rules(),
            previous={"version": "2.60.4", "tag": "v2.60.4", "commit": self.base},
            floor="patch", floor_reason="", packets=packets, direct=direct,
            migrations=[])
        return text, included

    def test_h17_forward_composition_merge_keeps_receipted_units(self):
        # h-17: receipt at A, test-only correction commit, then the pilot's
        # "composition : #N" merge to B, delivered as PR #8544.
        self.forward_merge(10682, {"tests/test_base.py": "correction\n"})
        merge = self.deliver()
        packets, direct = self.packets(merge)
        self.assertEqual(1, len(packets))
        packet = packets[0]
        self.assertEqual([10682, 10683, 10686], packet.units)
        self.assertEqual("packet-snapshot:%d" % RECEIPT_ID, packet.manifest)
        self.assertIn("in-place correction", packet.note)
        self.assertEqual([], direct)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([10682, 10683, 10686], included)
        self.assertIn("#10682", text)
        self.assertIn("#10683", text)
        self.assertIn("#10686", text)
        self.assertIn("packet-snapshot:%d" % RECEIPT_ID, text)
        self.assertNotIn("#2813", text)

    def test_composition_subject_without_trailer_still_cites_the_receipt_unit(self):
        self.forward_merge(10682, {"tests/test_base.py": "correction\n"},
                           trailer=False)
        merge = self.deliver()
        packets, _direct = self.packets(merge)
        self.assertEqual([10682, 10683, 10686], packets[0].units)
        self.assertEqual("packet-snapshot:%d" % RECEIPT_ID, packets[0].manifest)

    def test_forward_merge_of_a_member_src_correction_keeps_the_units(self):
        # #11686: the member's correction touches `src/`; it composes no
        # new unit, so the receipt still names the delivered lots.
        self.forward_merge(10682, {"src/release_fix.py": "fix = True\n",
                                   "tests/test_base.py": "correction\n"})
        merge = self.deliver()
        packets, direct = self.packets(merge)
        packet = packets[0]
        self.assertEqual([10682, 10683, 10686], packet.units)
        self.assertEqual("packet-snapshot:%d" % RECEIPT_ID, packet.manifest)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([10682, 10683, 10686], included)
        self.assertNotIn("#2813", text)

    def test_composition_merge_citing_a_lot_absent_from_the_receipt_is_not_exact(self):
        # Even a tests-only merge does not make a new lot a member of the
        # receipt: the cited lot must already be a receipt unit.
        self.git("checkout", "-q", "-b", "new-lot", self.sources[10682])
        Path(self.repo, "tests/test_new.py").write_text("new\n", encoding="utf-8")
        self.git("add", "tests/test_new.py")
        self.git("commit", "-q", "-m", "test: new lot")
        self.git("checkout", "-q", self.branch)
        self.git("merge", "--no-ff", "-q", "new-lot", "-m",
                 "composition : #9999 new-lot\n\nameesh-work: 9999")
        merge = self.deliver()
        packets, direct = self.packets(merge)
        packet = packets[0]
        self.assertEqual([], packet.units)
        self.assertIn("exact composition missing", packet.note)
        text, included = self.notes(merge, packets, direct)
        self.assertEqual([], included)
        self.assertNotIn("#9999", text)

    def test_plain_tests_only_merge_without_composition_citation_is_not_exact(self):
        self.git("checkout", "-q", "-b", "ad-hoc", self.sources[10682])
        Path(self.repo, "tests/test_adhoc.py").write_text("x\n", encoding="utf-8")
        self.git("add", "tests/test_adhoc.py")
        self.git("commit", "-q", "-m", "tests only")
        self.git("checkout", "-q", self.branch)
        self.git("merge", "--no-ff", "-q", "ad-hoc", "-m", "Merge branch 'ad-hoc'")
        merge = self.deliver()
        packets, _direct = self.packets(merge)
        self.assertEqual([], packets[0].units)
        self.assertIn("exact composition missing", packets[0].note)


if __name__ == "__main__":
    unittest.main()

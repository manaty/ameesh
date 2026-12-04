# SPDX-License-Identifier: AGPL-3.0-only
import os
import tempfile
import unittest

from ameesh import canon, member_absence_import


class MemberAbsenceImportTest(unittest.TestCase):
    def test_import_accepts_every_block_style(self):
        styles = {
            'flow': 'absences: [{start: "2026-12-01", end: "2026-12-02", reason: holiday}]\n',
            'indented': 'absences:\n  - start: "2026-12-01"\n    end: "2026-12-02"\n    reason: holiday\n',
            'indentless': 'absences:\n- start: "2026-12-01"\n  end: "2026-12-02"\n  reason: holiday\n',
        }
        for name, field in styles.items():
            with self.subTest(style=name), tempfile.TemporaryDirectory() as root:
                card, source = os.path.join(root, 'member.md'), os.path.join(root, 'absences.csv')
                with open(card, 'w') as handle:
                    handle.write('---\ntype: Member\ntitle: ada\ntimezone: UTC\n'
                                 + field + '---\n# Body\n')
                with open(source, 'w') as handle:
                    handle.write('start,end,reason\n2026-12-07,2026-12-08,private\n')
                self.assertEqual(member_absence_import.import_csv(card, source), 1)
                with open(card) as handle:
                    text = handle.read()
                data = canon.load_yaml(canon.split_frontmatter(text))
                self.assertEqual(data['absences'], [
                    {'start': '2026-12-01', 'end': '2026-12-02', 'reason': 'holiday'},
                    {'start': '2026-12-07', 'end': '2026-12-08', 'reason': 'private'},
                ])
                self.assertTrue(text.endswith('# Body\n'))

    def test_duplicate_range_with_another_reason_is_not_added(self):
        original = ('---\ntype: Member\ntitle: ada\ntimezone: UTC\n'
                    'absences:\n- start: 2026-12-01\n  end: 2026-12-02\n'
                    '  reason: holiday\n---\n# Body\n')
        with tempfile.TemporaryDirectory() as root:
            card, source = os.path.join(root, 'member.md'), os.path.join(root, 'absences.csv')
            with open(card, 'w') as handle:
                handle.write(original)
            with open(source, 'w') as handle:
                handle.write('start,end,reason\n2026-12-01,2026-12-02,other\n')
            self.assertEqual(member_absence_import.import_csv(card, source), 0)
            with open(card) as handle:
                self.assertEqual(handle.read(), original)
            with open(source, 'w') as handle:
                handle.write('start,end,reason\n2026-12-01,2026-12-02,other\n'
                             '2026-12-07,2026-12-08,private\n')
            self.assertEqual(member_absence_import.import_csv(card, source), 1)
            with open(card) as handle:
                data = canon.load_yaml(canon.split_frontmatter(handle.read()))
            self.assertEqual(data['absences'], [
                {'start': '2026-12-01', 'end': '2026-12-02', 'reason': 'holiday'},
                {'start': '2026-12-07', 'end': '2026-12-08', 'reason': 'private'},
            ])

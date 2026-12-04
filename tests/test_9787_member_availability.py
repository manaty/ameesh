# SPDX-License-Identifier: AGPL-3.0-only
import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

from ameesh import canon, incident_routing, member_absence_import, member_availability


class CalendarTest(unittest.TestCase):
    def test_schedule_and_absence_in_local_time(self):
        hours = member_availability.working_hours({'monday': ['09:30-12:00', '13:00-17:00']})
        dates = member_availability.absences([{'start': '2026-12-07', 'end': '2026-12-07', 'reason': 'private'}])
        member = SimpleNamespace(timezone='Europe/Paris', working_hours=hours, absences=dates)
        signals = incident_routing.NoSignals()
        monday = dt.datetime(2026, 12, 7, 9, tzinfo=dt.timezone.utc)
        self.assertFalse(incident_routing.availability(member, signals, monday)[0].available)
        member.absences = []
        self.assertTrue(incident_routing.availability(member, signals, monday)[0].available)
        self.assertFalse(incident_routing.availability(member, signals, monday.replace(hour=11))[0].available)
        self.assertFalse(incident_routing.availability(member, signals, monday + dt.timedelta(days=1))[0].available)

    def test_invalid_calendar(self):
        for value in ({'monday': ['10:00-09:00']}, {'monday': ['09:00-12:00', '11:00-13:00']}, {'funday': []}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                member_availability.working_hours(value)
        for value in (True, -1, 101):
            with self.subTest(value=value), self.assertRaises(ValueError):
                member_availability.capacity(value)
        with self.assertRaises(ValueError):
            member_availability.absences([{'start': '2026-12-08', 'end': '2026-12-07'}])
        self.assertFalse(member_availability.available(
            'Europe/Paris', dt.datetime.max.replace(tzinfo=dt.timezone.utc), None, []))

    def test_canon_checks_and_does_not_publish_calendar(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, 'members'))
            path = os.path.join(root, 'members', 'ada.md')
            with open(path, 'w') as f:
                f.write('---\ntype: Member\ntitle: ada\ntimezone: Europe/Paris\nworking_hours:\n  monday: ["09:00-17:00"]\ncapacity: 50\nabsences: [{start: "2026-12-07", end: "2026-12-08", reason: private}]\n---\n')
            loaded = canon.load(root, untrusted=True)
            member = loaded.members[0]
            self.assertEqual(member.capacity, 50)
            self.assertEqual(member.working_hours['monday'], [(540, 1020)])
            self.assertNotIn('private', str(loaded.to_dict()['members']))
            with open(path) as f:
                text = f.read().replace('capacity: 50', 'capacity: 150')
            with open(path, 'w') as f:
                f.write(text)
            loaded = canon.load(root, untrusted=True)
            self.assertIn('member-capacity-invalid', {x.code for x in canon.validate(loaded)})
            self.assertEqual(loaded.members[0].working_hours, {})
            with open(path, 'w') as f:
                f.write('---\ntype: Member\ntitle: ada\nworking_hours:\n  monday: ["09:00-17:00"]\n---\n')
            loaded = canon.load(root, untrusted=True)
            self.assertIn('member-working-hours-invalid', {x.code for x in canon.validate(loaded)})

    def test_import_respects_real_frontmatter_delimiters(self):
        with tempfile.TemporaryDirectory() as root:
            card, source = os.path.join(root, 'member.md'), os.path.join(root, 'absence.csv')
            body = '# Body\n---\ntext\n'
            header = '---\ntype: Member\ntitle: ada\ntimezone: UTC\nnote: |\n  ---\n...\n'
            with open(card, 'w') as f:
                f.write(header + body)
            with open(source, 'w') as f:
                f.write('start,end\n')
            self.assertEqual(member_absence_import.import_csv(card, source), 0)
            with open(card) as f:
                self.assertEqual(f.read(), header + body)
            with open(source, 'w') as f:
                f.write('start,end\n2026-12-07,2026-12-08\n')
            self.assertEqual(member_absence_import.import_csv(card, source), 1)
            with open(card) as f:
                text = f.read()
            self.assertTrue(text.endswith(body))
            self.assertIn('absences: [{"start": "2026-12-07"', text)

    def test_import_idempotent_and_invalid_input_does_not_write(self):
        with tempfile.TemporaryDirectory() as root:
            card, source = os.path.join(root, 'member.md'), os.path.join(root, 'absence.csv')
            with open(card, 'w') as f:
                f.write('---\ntype: Member\ntitle: ada\ntimezone: UTC\n---\n# Body\n')
            with open(source, 'w') as f:
                f.write('start,end,reason\n2026-12-07,2026-12-08,holiday\n')
            run = subprocess.run([sys.executable, '-m', 'ameesh', 'canon', 'import-absences', card, source], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertNotIn('holiday', run.stdout)
            self.assertEqual(member_absence_import.import_csv(card, source), 0)
            with open(card) as f:
                before = f.read()
            self.assertTrue(before.endswith('# Body\n'))
            with open(source, 'w') as f:
                f.write('start,end\nwrong,2026-12-08\n')
            with self.assertRaises(ValueError):
                member_absence_import.import_csv(card, source)
            with open(card) as f:
                self.assertEqual(f.read(), before)

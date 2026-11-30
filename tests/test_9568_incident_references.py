# SPDX-License-Identifier: AGPL-3.0-only
import json
import io
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ameesh import events, fil, github_stage_comments, incident_references, serve


class IncidentReferencesTest(unittest.TestCase):
    def test_fil_show_suppresses_ambiguous_metadata(self):
        interval = incident_references.Interval(887757, 900384, 10, 20)
        entries = [fil.Entry(author='agent:a', recipient='tous', text='ancien', ts=10,
                             meta={'ids': [2]}),
                   fil.Entry(author='agent:a', recipient='tous', text='nouveau', ts=21,
                             meta={'ids': [3]})]
        transport = types.SimpleNamespace(exists=lambda _: True, read=lambda _: entries)
        args = types.SimpleNamespace(project='ameesh', lot='2', last=None, meta=True)
        with mock.patch.object(fil, 'transport_for', return_value=transport), \
             mock.patch.object(incident_references, 'load', return_value=(interval,)), \
             redirect_stdout(io.StringIO()) as out:
            fil.cmd_show(types.SimpleNamespace(state_dir='unused'), args)
        result = out.getvalue()
        self.assertIn('non rattaché', result)
        self.assertNotIn('"ids": [2]', result)
        self.assertIn('"ids": [3]', result)

    def test_github_projection_skips_affected_lot_history_only(self):
        interval = incident_references.Interval(887757, 900384, 10, 20, (1, 2, 3, 4))
        history = [{'id': 7, 'created_ts': 10, 'state': 'blocked', 'note': ''}]
        affected = list(github_stage_comments.stages({'id': 2}, [], history,
                                                       incident_intervals=(interval,)))
        other = list(github_stage_comments.stages({'id': 5}, [], history,
                                                    incident_intervals=(interval,)))
        self.assertFalse(any(key == 'event-7' for key, _ in affected))
        self.assertTrue(any(key == 'event-7' for key, _ in other))
        history[0]['created_ts'] = 21
        after = list(github_stage_comments.stages({'id': 2}, [], history,
                                                    incident_intervals=(interval,)))
        self.assertTrue(any(key == 'event-7' for key, _ in after))

    def test_affected_event_does_not_expose_a_structured_lot_reference(self):
        interval = incident_references.Interval(887757, 900384, 0, 1)
        row = {'id': 887757, 'tx': 42, 'type': 'lot.updated', 'object': 'lot:2',
               'project': 'ameesh', 'data': {'lot': 2, 'state': 'done'}}
        detached = incident_references.detach_event(row, (interval,))
        self.assertEqual(detached['type'], 'incident.detached')
        self.assertEqual(detached['object'], 'incident:unattached')
        self.assertNotIn('lot', detached['data'])
        self.assertIn('lot:2', detached['data']['historical'])
        self.assertEqual(detached['tx'], 42)
        self.assertEqual(row['object'], 'lot:2')
        self.assertIs(incident_references.detach_event({**row, 'id': 900385}, (interval,))['data'],
                      row['data'])

    def test_declared_intervals_are_inclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'incident-references.json'
            path.write_text(json.dumps({'schema': 'ameesh-incident-references/1',
                'intervals': [{'event_first': 887757, 'event_last': 900384,
                    'time_first': '2026-11-29T17:27:19.810Z',
                    'time_last': '2026-11-30T02:14:08Z'}]}))
            interval, = incident_references.load(directory)
            self.assertFalse(interval.contains_event(887756))
            self.assertTrue(interval.contains_event(887757))
            self.assertTrue(interval.contains_event(900384))
            self.assertFalse(interval.contains_event(900385))
            self.assertTrue(interval.contains_time(interval.time_first))
            self.assertTrue(interval.contains_time(interval.time_last))
            self.assertFalse(interval.contains_time(interval.time_last + 0.001))

    def test_missing_is_empty_invalid_is_not_silent(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(incident_references.load(directory), ())
            (Path(directory) / 'incident-references.json').write_text('{}')
            with self.assertRaises(ValueError):
                incident_references.load(directory)

    def test_cli_and_sse_render_detached_event(self):
        interval = incident_references.Interval(887757, 900384, 0, 1)
        row = {'id': 887757, 'tx': 42, 'type': 'lot.updated', 'object': 'lot:2',
               'project': 'ameesh', 'data': {'lot': 2}}
        store = types.SimpleNamespace(after=lambda *_: [row])
        with mock.patch.object(events.storage, 'of', return_value=types.SimpleNamespace(events=store)), \
             mock.patch.object(incident_references, 'load', return_value=(interval,)), \
             redirect_stdout(io.StringIO()) as out:
            events._main_list(types.SimpleNamespace(state_dir='unused'), None,
                              types.SimpleNamespace(after=0, limit=10, json=True))
        item = json.loads(out.getvalue())['events'][0]
        self.assertEqual(item['object'], 'incident:unattached')
        wire = serve.event_message(incident_references.detach_event(row, (interval,)), 'none')
        self.assertIn('event: incident.detached', wire)
        self.assertIn('id: 42-887757-none', wire)

    def test_thread_api_marks_history_and_does_not_return_structured_ids(self):
        entry = fil.Entry(author='agent:a', recipient='tous', text='lot 2', ts=1,
                          meta={'ids': [2]}, id='entry')
        transport = types.SimpleNamespace(exists=lambda _: True, read=lambda *a, **kw: [entry])
        interval = incident_references.Interval(887757, 900384, 0, 1)
        ctx = types.SimpleNamespace(cfg=types.SimpleNamespace(state_dir='unused'))
        with mock.patch.object(fil, 'transport_for', return_value=transport), \
             mock.patch.object(incident_references, 'load', return_value=(interval,)):
            result = serve._thread(ctx, None, {'project': 'ameesh', 'lot': '2'}, {})
        self.assertEqual(result['entries'][0]['meta'], {})
        self.assertIn('non rattaché', result['entries'][0]['reference_status'])
        self.assertEqual(json.loads(result['entries'][0]['historical_meta']), {'ids': [2]})

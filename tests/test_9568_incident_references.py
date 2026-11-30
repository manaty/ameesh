# SPDX-License-Identifier: AGPL-3.0-only
import json
import io
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from ameesh import events, fil, github_stage_comments, incident_references, reprise, serve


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

    def declaration(self):
        return {'event_first': 887757, 'event_last': 900384,
                'time_first': '2026-11-29T17:27:19Z', 'time_last': '2026-11-30T02:14:08Z',
                'lots': [1, 2, 3, 4], 'mail_ranges': [[1, 222], [238122, 239158]],
                'decisions': [20], 'source': 'incident 9565', 'expire': '2026-12-31'}

    def test_declared_intervals_are_inclusive(self):
        interval = incident_references.compile_bounds(self.declaration(), 'test')
        self.assertFalse(interval.contains_event(887756))
        self.assertTrue(interval.contains_event(887757))
        self.assertTrue(interval.contains_event(900384))
        self.assertFalse(interval.contains_event(900385))
        self.assertTrue(interval.contains_time(interval.time_first))
        self.assertTrue(interval.contains_time(interval.time_last))
        self.assertFalse(interval.contains_time(interval.time_last + 0.001))

    def test_absent_expired_and_malformed(self):
        from ameesh import mechanics
        doc = types.SimpleNamespace(post_incident_bounds=None, timezone='UTC')
        with mock.patch.object(mechanics, 'configured', return_value=doc):
            self.assertEqual(incident_references.load(None), ())
            doc.post_incident_bounds = incident_references.compile_bounds(self.declaration(), 'test')
            self.assertEqual(len(incident_references.load(None, now=1798761599)), 1)
            self.assertEqual(incident_references.load(None, now=1798761600), ())
        for field, value in [('event_first', True), ('time_first', '2026-11-29'),
                             ('mail_ranges', [[2, 1]]), ('expire', 'bad'), ('lots', [2, 2])]:
            data = self.declaration()
            data[field] = value
            with self.subTest(field=field), self.assertRaises(mechanics.MechanicsError):
                incident_references.compile_bounds(data, 'test')
        data = self.declaration()
        data['unknown'] = 1
        with self.assertRaises(mechanics.MechanicsError):
            incident_references.compile_bounds(data, 'test')

    def test_unreadable_configured_mechanics_warns_and_keeps_reads_available(self):
        from ameesh import mechanics
        cfg = types.SimpleNamespace(canon='/configured/canon')
        with mock.patch.object(mechanics, 'configured', side_effect=mechanics.MechanicsError('invalid canon')), \
             redirect_stderr(io.StringIO()) as err:
            self.assertEqual(incident_references.load(cfg), ())
        self.assertIn('post-incident reference bounds unavailable', err.getvalue())
        self.assertIn('invalid canon', err.getvalue())

    def test_mechanics_compiles_and_rejects_invalid_block(self):
        from ameesh import mechanics
        from tests.test_l1616_mechanics import MECHANICS, _Repo
        block = """
post_incident_bounds:
  event_first: 887757
  event_last: null
  time_first: "2026-11-29T17:27:19Z"
  time_last: null
  lots: [1, 2, 3, 4]
  mail_ranges: [[1, 222], [238122, 239158]]
  decisions: [20]
  source: "incident 9565"
  expire: "2026-12-31"
"""
        doc = mechanics.compile_document(MECHANICS + block)
        self.assertTrue(doc.post_incident_bounds.contains_event(999999))
        self.assertTrue(doc.post_incident_bounds.contains_time(9999999999))
        self.assertEqual(doc.to_dict()['post_incident_bounds']['event_last'], None)
        with self.assertRaises(mechanics.MechanicsError):
            mechanics.compile_document(MECHANICS + block.replace('event_first: 887757', 'event_first: true'))
        self.assertIsNone(mechanics.compile_document(MECHANICS).post_incident_bounds)
        with tempfile.TemporaryDirectory() as directory:
            repo = _Repo(directory, mechanics_text=MECHANICS + block)
            head = repo.git('rev-parse', 'HEAD')
            self.assertEqual(mechanics.load(repo.root, head, 'ameesh').post_incident_bounds,
                             doc.post_incident_bounds)

    def test_lot_brief_does_not_attach_ambiguous_messages(self):
        bounds = incident_references.Interval(10, 20, 100, 200, (2,),
                                               ((1, 10),), (20,))
        decisions = types.SimpleNamespace(pending_for_lot=lambda _: [
            {'id': 20, 'created_ts': 150, 'body': 'ambiguous decision'},
            {'id': 20, 'created_ts': 50, 'body': 'restored decision'}])
        mails = [dict(id=2, work_item_id='2', created_ts=150, body='ambiguous mail'),
                 dict(id=2, work_item_id='2', created_ts=50, body='restored mail')]
        with mock.patch.object(reprise.storage, 'of', return_value=types.SimpleNamespace(decisions=decisions)), \
             mock.patch.object(reprise.mail, 'unread', return_value=mails), \
             mock.patch.object(reprise.mail, 'delivered_for_lot', return_value=[]):
            result = '\n'.join(reprise._lot_thread(None, 'agent', '2', intervals=(bounds,)))
        self.assertNotIn('ambiguous', result)
        self.assertIn('restored decision', result)
        self.assertIn('restored mail', result)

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

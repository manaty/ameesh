# SPDX-License-Identifier: AGPL-3.0-only
import datetime
import hashlib
import json
import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest import mock

from ameesh import staging_migrations as sm
from ameesh import decisions, storage
from ameesh.modules.nexlink import release as nx
from tests.test_11044_cutoff_staging_guard import journal_request, journal_proof


class DeferralTests(unittest.TestCase):
    def setUp(self):
        self.path = 'supabase/migrations/178_example.sql'
        self.data = b'DROP TABLE legacy;'
        self.entry = dict(checksum=hashlib.sha256(self.data).hexdigest(), lot=11093,
                          decision=266286, approval_option='a', reason='known debt',
                          expires=(datetime.date.today() + datetime.timedelta(days=2)).isoformat())
        self.policy = {'deferrals': {self.path: self.entry}}

    def check(self, verifier=lambda *args: sm._SignedDecisionAcceptance(
            signed_at=datetime.datetime.now(datetime.timezone.utc))):
        return sm._deferral(self.path, self.data, self.policy, verifier)

    def test_exact_signed_deferral_and_invalid_variants(self):
        verifier = mock.Mock(spec=lambda identifier, lot, option, checksum=None: True,
                             return_value=sm._SignedDecisionAcceptance(
                                 signed_at=datetime.datetime.now(datetime.timezone.utc)))
        def verify(identifier, lot, option, checksum=None):
            return verifier(identifier, lot, option, checksum)
        self.assertEqual(self.check(verify), self.entry)
        self.assertIn(self.entry['checksum'], verifier.call_args.args)
        for change in ({'checksum': '0' * 64}, {'expires': '2000-01-01'},
                       {'decision': None}, {'reason': ''}):
            with self.subTest(change=change), mock.patch.dict(self.entry, change):
                with self.assertRaises(sm.Refused):
                    self.check()
        with self.assertRaises(sm.Refused):
            self.check(lambda *args: False)
        with mock.patch.dict(self.entry, {'expires': (datetime.date.today() +
                                                       datetime.timedelta(days=181)).isoformat()}):
            with self.assertRaises(sm.Refused):
                self.check()

    def test_inventory_default_refuses_even_a_valid_signed_deferral(self):
        tree = mock.Mock()
        tree.sha = 'frozen'
        tree.policy.return_value = sm.load_policy(json.dumps(
            {'schema': 'ameesh-staging-migrations/1', **self.policy}))
        tree.renumberings.return_value = []
        tree.read.return_value = self.data
        signed = mock.Mock(return_value=sm._SignedDecisionAcceptance(
            signed_at=datetime.datetime.now(datetime.timezone.utc)))
        enabled = sm.inventory(tree, [self.path], signed_decision=lambda *args: False,
                               signed_deferral=signed, allow_deferrals=True)
        self.assertTrue(enabled['allowed'])
        self.assertEqual(enabled['files'][0]['classification'], 'deferred')
        signed.assert_called_once()
        signed.reset_mock()
        default = sm.inventory(tree, [self.path], signed_decision=lambda *args: False,
                               signed_deferral=signed)
        self.assertFalse(default['allowed'])
        self.assertIn('destructive', default['files'][0]['reason'])
        self.assertNotEqual(default['files'][0].get('classification'), 'deferred')
        signed.assert_not_called()

    def test_cli_never_enables_deferrals_for_file_or_files_from(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as tmp:
            inventory_file = os.path.join(tmp, 'inventory.txt')
            with open(inventory_file, 'w', encoding='utf-8') as stream:
                stream.write(self.path + '\n')
            for selection in (['--file', self.path], ['--files-from', inventory_file],
                              ['--file', self.path, '--files-from', inventory_file]):
                with self.subTest(selection=selection), \
                     mock.patch.object(sm, 'check_inventory', return_value={'allowed': False}) as check, \
                     contextlib.redirect_stdout(io.StringIO()):
                    result = sm.main(['--repo', 'repo', '--sha', 'sha',
                                      '--project', 'nexlink'] + selection)
                self.assertEqual(result, 1)
                self.assertNotIn('allow_deferrals', check.call_args.kwargs)

    def test_payload_excludes_and_traces_deferred_migration(self):
        row = dict(version=178, name='178_example', checksum=self.entry['checksum'])
        classification = dict(path=self.path, checksum=row['checksum'],
                              classification='deferred', deferral=self.entry)
        payload = nx._preflight_payload({'hub': [row]}, [classification],
                                        inventory=nx.INVENTORY_PROOF)
        self.assertEqual(payload['migrations'], [])
        self.assertEqual(payload['deferred_migrations'][0]['deferral'], self.entry)
        self.assertEqual(payload['deferred_migrations'][0]['target'], 'hub')

    def test_decision_date_is_read_from_the_verified_signed_approval(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        signed = {'ts': int(now.timestamp() * 1_000_000)}
        view = {'lot': 11093, 'state': 'answered', 'project': 'nexlink',
                'created_ts': sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 1,
                'answer': {'option': 'a', 'proof': {'digest': 'd', 'approval_id': 12}},
                'options': [{'key': 'a', 'approved_sha256': self.entry['checksum']}]}
        approvals = types.SimpleNamespace(recent=lambda **kw: [
            {'id': 12, 'signed_payload': 'domain|approval|' + json.dumps(signed)}])
        with mock.patch.object(decisions, 'get', return_value=view), \
             mock.patch.object(decisions, 'require_current'), \
             mock.patch.object(decisions, 'verify_proof', return_value=(True, 'ok')), \
             mock.patch.object(storage, 'of', return_value=types.SimpleNamespace(approvals=approvals)):
            verdict = sm.decision_verifier(object(), 'nexlink', include_date=True)(
                266286, 11093, 'a', checksum=self.entry['checksum'])
        self.assertTrue(verdict)
        self.assertEqual(verdict.signed_at.date(), now.date())

    def test_attestation_rejects_deferred_migration_in_live_ledger(self):
        row = dict(version=178, name='178_example', checksum=self.entry['checksum'])
        pending = {'sha': 'a' * 40, 'version': '11fh', 'handoff': {'at': 100},
                   'handoff_preflight': {'inventory_proof': {'snapshot_event': 1},
            'migrations': [], 'deferred_migrations': [dict(row, target='hub')]}}
        project = types.SimpleNamespace(name='nexlink')
        with mock.patch.object(nx, '_preflight_valid', return_value=True), \
             mock.patch.object(nx, 'candidate_migration_requirements',
                               return_value={'hub': [row]}), \
             mock.patch.object(nx, 'read_inventory_proof', return_value={
                 'snapshot_event': 2, 'taken_at': 101,
                 'rows': {'hub': [row], 'content': []}}):
            verdict, detail = nx.verify_attestation(project, pending,
                                                    {'sha': pending['sha']}, attested_at=102)
        self.assertEqual(verdict, 'reject')
        self.assertIn('ALERT', detail)

    def test_stale_post_staging_proof_alerts_only_once(self):
        from ameesh import work
        row = dict(version=178, name='178_example', checksum=self.entry['checksum'])
        pending = {'sha': 'a' * 40, 'version': '11fh', 'cutoff_at': 100,
                   'handoff': {'at': 960, 'to': 'bureau', 'lot': 42},
                   'handoff_preflight': {'inventory_proof': {'snapshot_event': 2},
                       'migrations': [], 'deferred_migrations': [dict(row, target='hub')]}}
        project = types.SimpleNamespace(name='nexlink', staging_handoff='bureau')
        events = [journal_request(1, version='11fh'),
                  journal_proof(2, version='11fh', created_ts=950),
                  journal_proof(3, version='11fh', created_ts=980)]
        attestation = [{'id': 5, 'actor': 'bureau', 'note': 'release-attested',
                        'created_ts': 4640}]
        with mock.patch.object(nx, '_preflight_valid', return_value=True), \
             mock.patch.object(nx, 'candidate_migration_requirements', return_value={'hub': [row]}), \
             mock.patch.object(nx, '_preflight_lot_events', return_value=(1, events)), \
             mock.patch.object(work, 'events_noted', return_value=attestation), \
             mock.patch.object(nx, 'read_decision', return_value=('attested', {'sha': pending['sha']})), \
             mock.patch.object(nx, 'decision_authentic', return_value=True), \
             mock.patch.object(nx, '_announce') as announce, \
             mock.patch.object(nx.time, 'time', side_effect=[4640, 4700]):
            nx._handoff_resolution(None, object(), project, pending, lambda: None)
            nx._handoff_resolution(None, object(), project, pending, lambda: None)
        announce.assert_called_once()
        self.assertTrue(announce.call_args.kwargs['urgent'])
        self.assertIn('stale', pending['handoff']['waiting'])

    def test_attestation_remains_valid_when_evaluated_late(self):
        from ameesh import work
        row = dict(version=178, name='178_example', checksum=self.entry['checksum'])
        pending = {'sha': 'a' * 40, 'version': '11fh', 'cutoff_at': 100,
                   'handoff': {'at': 960, 'to': 'bureau', 'lot': 42},
                   'handoff_preflight': {'inventory_proof': {'snapshot_event': 2},
                       'migrations': [], 'deferred_migrations': [dict(row, target='hub')]}}
        project = types.SimpleNamespace(name='nexlink', staging_handoff='bureau')
        events = [journal_request(1, version='11fh'),
                  journal_proof(2, version='11fh', created_ts=950),
                  journal_proof(3, version='11fh', created_ts=980)]
        attestation = [{'id': 5, 'actor': 'bureau', 'note': 'release-attested',
                        'created_ts': 1000}]
        with mock.patch.object(nx, '_preflight_valid', return_value=True), \
             mock.patch.object(nx, 'candidate_migration_requirements', return_value={'hub': [row]}), \
             mock.patch.object(nx, '_preflight_lot_events', return_value=(1, events)), \
             mock.patch.object(work, 'events_noted', return_value=attestation), \
             mock.patch.object(nx, 'read_decision', return_value=('attested', {'sha': pending['sha']})), \
             mock.patch.object(nx, 'decision_authentic', return_value=True), \
             mock.patch.object(nx.rc, 'github_slug', return_value='owner/repo'), \
             mock.patch.object(nx, 'STAGING_WORKFLOWS', ()), \
             mock.patch.object(nx.time, 'time', return_value=5000):
            result = nx._handoff_resolution(None, object(), project, pending, lambda: None)
        self.assertEqual(result[0], 'attested')

    def test_attestation_waits_for_a_fresh_post_handoff_proof(self):
        row = dict(version=178, name='178_example', checksum=self.entry['checksum'])
        pending = {'sha': 'a' * 40, 'version': '11fh', 'cutoff_at': 100,
                   'handoff': {'at': 960, 'to': 'bureau'},
                   'handoff_preflight': {'inventory_proof': {'snapshot_event': 2},
                       'migrations': [], 'deferred_migrations': [dict(row, target='hub')]}}
        project = types.SimpleNamespace(name='nexlink', staging_handoff='bureau')
        events = [journal_request(1, version='11fh'),
                  journal_proof(2, version='11fh', created_ts=950)]
        patches = (mock.patch.object(nx, '_preflight_valid', return_value=True),
                   mock.patch.object(nx, 'candidate_migration_requirements',
                                     return_value={'hub': [row]}),
                   mock.patch.object(nx, '_preflight_lot_events', return_value=(1, events)),
                   mock.patch.object(nx.time, 'time', return_value=1000))
        with patches[0], patches[1], patches[2], patches[3]:
            verdict, detail = nx.verify_attestation(project, pending, {'sha': pending['sha']}, db=object(), attested_at=1000)
            self.assertEqual(verdict, 'wait')
            self.assertIn('ALERT', detail)
            events.append(journal_proof(3, version='11fh', created_ts=980,
                                         rows={'hub': [row]}))
            verdict, detail = nx.verify_attestation(project, pending, {'sha': pending['sha']}, db=object(), attested_at=1000)
            self.assertEqual(verdict, 'reject')
            self.assertIn('appeared', detail)
            verdict, detail = nx.verify_attestation(project, pending, {'sha': pending['sha']}, db=object(), attested_at=975)
            self.assertEqual(verdict, 'wait')

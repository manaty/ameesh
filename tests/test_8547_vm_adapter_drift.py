# SPDX-License-Identifier: AGPL-3.0-only
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from ameesh import alert_briefs, events, exploitation, notify, staging_watch, vm_adapter
from tests.test_1323_actif import charger_actif


NOW = 10000
SHA = 'a' * 40
#: #10000 : R3 est bornée à la fin du 31/01/2027 UTC (renouvelée par #254462 a,
#: #10401) ; le helper refuse dès le 01/02/2027 00:00 UTC.
R3_LAST_SECOND = datetime(2027, 1, 31, 23, 59, 59,
                          tzinfo=timezone.utc).timestamp()
R3_EXPIRED = datetime(2027, 2, 1, tzinfo=timezone.utc).timestamp()


def tick(**data):
    return {'id': 10, 'ts': NOW, 'data': {
        'host': 'controller', 'venv': 'venv-' + SHA[:12],
        'running_venv': 'venv-' + SHA[:12], 'canon_ref': 'same', **data}}


class WorkerDriftTest(unittest.TestCase):
    def findings(self, evidence, *, now=NOW, **kwargs):
        return staging_watch.vm_adapter_findings(
            evidence, [{'id': 1, 'data': {'sha': SHA}}], 'same', now=now, **kwargs)

    def test_event_type_passes_record_validation(self):
        store = mock.Mock()
        with mock.patch.object(events.storage, 'of', return_value=store):
            events.record(mock.Mock(), vm_adapter.WORKER_TICK_EVENT, 'vm-adapter:worker')
        self.assertIn(vm_adapter.WORKER_TICK_EVENT, events.TYPES)
        store.events.record.assert_called_once()

    def test_ahead_venv_prefix_with_real_git_history(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-m', 'staging')
            old = git('rev-parse', 'HEAD')
            git('commit', '--allow-empty', '-m', 'worker')
            new = git('rev-parse', 'HEAD')
            descends = staging_watch.vm_adapter_descends([repo])
            evidence = tick(venv='venv-' + new[:12], running_venv='venv-' + new[:12])
            self.assertEqual('rattrape', staging_watch.vm_adapter_status(
                evidence, old, 'same', now=NOW, descends=descends)['state'])
            self.assertFalse(descends(new, old[:12]))
            self.assertFalse(descends(old, 'f' * 12))

    def test_release_tag_at_staging_commit(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args],
                                               stderr=subprocess.DEVNULL, text=True).strip()
            git('init')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-m', 'release')
            tagged = git('rev-parse', 'HEAD')
            git('tag', 'v1.2.3')
            self.assertEqual('v1.2.3',
                             staging_watch.release_tag_of([repo], tagged))
            git('commit', '--allow-empty', '-m', 'head')
            untagged = git('rev-parse', 'HEAD')
            self.assertIsNone(staging_watch.release_tag_of([repo], untagged))
            git('tag', '-a', 'v1.2.4', '-m', 'release', untagged)
            self.assertEqual('v1.2.4',
                             staging_watch.release_tag_of([repo], untagged))
            git('tag', 'v1.2.5', untagged)
            self.assertIsNone(staging_watch.release_tag_of([repo], untagged))
            self.assertIsNone(staging_watch.release_tag_of([repo], 'f' * 40))

    def test_forge_read_names_the_tag_a_no_tags_clone_lacks(self):
        # #9979 : l'exécuteur de staging fetch son clone avec --no-tags ; le
        # tag de release n'y est jamais. La lecture `forge` le lit à distance,
        # sans toucher au clone, et garde la règle d'unicité.
        with tempfile.TemporaryDirectory() as root:
            origin = os.path.join(root, 'origin')
            os.makedirs(origin)

            def git(*args, cwd=origin):
                return subprocess.check_output(
                    ['git', '-C', cwd, *args],
                    stderr=subprocess.DEVNULL, text=True).strip()

            git('init')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-m', 'release')
            sha = git('rev-parse', 'HEAD')
            git('tag', '-a', 'v2.7.0', '-m', 'release', sha)
            clone = os.path.join(root, 'clone')
            subprocess.check_call(
                ['git', 'clone', '--quiet', '--no-tags', origin, clone],
                stderr=subprocess.DEVNULL)
            self.assertIsNone(staging_watch.release_tag_of([clone], sha))
            self.assertEqual('v2.7.0', staging_watch.release_tag_of(
                [clone], sha, forge=True))
            # Deux étiquettes de release : ambigu, rien n'est nommé.
            git('tag', 'v2.7.1', sha)
            self.assertIsNone(staging_watch.release_tag_of(
                [clone], sha, forge=True))
            # Une étiquette hors grammaire ne compte pas.
            git('tag', '-d', 'v2.7.1')
            git('tag', 'release-2.7.2', sha)
            self.assertEqual('v2.7.0', staging_watch.release_tag_of(
                [clone], sha, forge=True))

    def test_runtime_and_canon_drift_are_visible(self):
        alert, = self.findings(tick(running_venv='venv-123456789abc', canon_ref='old'))
        self.assertIn('123456789abc', alert['detail'])
        self.assertIn('canon worker old, scanner same', alert['detail'])

    def test_matching_versions_are_quiet(self):
        self.assertEqual([], self.findings(tick()))

    def test_tagged_staging_names_the_tag_and_the_office_gesture(self):
        alert, = self.findings(tick(canon_ref='old'), tag='v2.5.1')
        self.assertIn('taguée v2.5.1', alert['detail'])
        self.assertIn('ameesh-vm-adapter-reinstall v2.5.1', alert['detail'])
        self.assertNotIn('ameesh-vm-adapter-catchup', alert['detail'])
        self.assertNotIn('attend tag', alert['detail'])

    def test_tagged_staging_after_r3_expiry_names_the_owner_fallback(self):
        # #10000 : après le 01/02/2027 00:00 UTC, ne jamais prescrire le helper R3 expiré ;
        # le repli est la réinstallation root par l'owner en séance.
        alert, = self.findings(tick(canon_ref='old'), tag='v2.5.1',
                               now=R3_EXPIRED)
        self.assertIn('taguée v2.5.1', alert['detail'])
        self.assertIn('R3 a expiré à la fin du 31/01/2027', alert['detail'])
        self.assertIn('#221906', alert['detail'])
        self.assertIn("réinstallation root par l'owner en séance", alert['detail'])
        self.assertNotIn('ameesh-vm-adapter-reinstall', alert['detail'])
        self.assertNotIn('deploy/vm-adapter/remote/R3.md', alert['detail'])
        self.assertNotIn('ameesh-vm-adapter-catchup', alert['detail'])

    def test_r3_guidance_changes_at_the_deadline(self):
        before = vm_adapter.r3_reinstall_guidance('v2.5.1', now=R3_LAST_SECOND)
        self.assertIn('ameesh-vm-adapter-reinstall v2.5.1', before)
        self.assertNotIn('expiré', before)
        after = vm_adapter.r3_reinstall_guidance('v2.5.1', now=R3_EXPIRED)
        self.assertIn('R3 a expiré à la fin du 31/01/2027', after)
        self.assertIn('#221906', after)
        self.assertNotIn('ameesh-vm-adapter-reinstall', after)
        self.assertNotIn('R3.md', after)

    def test_posed_catchup_is_prescribed_with_tag_and_commit(self):
        # #11110 : outil de rattrapage posé (sonde du worker) : le prescrire
        # avec l'étiquette et le commit complet, R3 en repli seulement.
        alert, = self.findings(tick(canon_ref='old', catchup_helper=True),
                               tag='v2.5.1')
        detail = alert['detail']
        self.assertIn('sudo -n /usr/local/sbin/ameesh-vm-adapter-catchup '
                      'v2.5.1 ' + SHA, detail)
        self.assertIn('en repli seulement, R3', detail)
        self.assertLess(detail.index('ameesh-vm-adapter-catchup'),
                        detail.index('ameesh-vm-adapter-reinstall v2.5.1'))

    def test_automatic_timer_changes_release_guidance_only_when_proven(self):
        evidence = tick(canon_ref='old', catchup_helper=True)
        evidence['data']['automatic_catchup'] = {'active': True, 'receipt': None}
        alert, = self.findings(evidence, tag='v2.5.1')
        self.assertIn('rattrapage automatique attendu (#11573)', alert['detail'])
        self.assertLess(alert['detail'].index('automatique attendu'),
                        alert['detail'].index('en repli seulement'))
        evidence['data']['automatic_catchup']['active'] = None
        alert, = self.findings(evidence, tag='v2.5.1')
        self.assertNotIn('automatique attendu', alert['detail'])
        self.assertIn('sudo -n /usr/local/sbin/ameesh-vm-adapter-catchup',
                      alert['detail'])

    def test_unproven_catchup_keeps_r3(self):
        # Sonde absente (ancien worker), négative ou illisible : R3 seul.
        for value in (None, False, 'true'):
            evidence = tick(canon_ref='old')
            if value is not None:
                evidence['data']['catchup_helper'] = value
            alert, = self.findings(evidence, tag='v2.5.1')
            self.assertIn('ameesh-vm-adapter-reinstall v2.5.1', alert['detail'])
            self.assertNotIn('ameesh-vm-adapter-catchup', alert['detail'])

    def test_catchup_guidance_after_r3_expiry_keeps_catchup(self):
        text = vm_adapter.catchup_guidance('v2.5.1', SHA, posed=True,
                                           now=R3_EXPIRED)
        self.assertIn('ameesh-vm-adapter-catchup v2.5.1 ' + SHA, text)
        self.assertIn('R3 a expiré', text)
        self.assertNotIn('ameesh-vm-adapter-reinstall', text)
        # Sans commit complet, la règle sudoers refuserait : R3 seul.
        self.assertNotIn('catchup', vm_adapter.catchup_guidance(
            'v2.5.1', SHA[:12], posed=True, now=NOW))

    def test_catchup_probe_reads_metadata_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catchup'
            self.assertIs(False, vm_adapter.catchup_posed(path))
            path.write_text('#!/bin/sh\n')
            path.chmod(0o755)
            # Propriétaire non root dans le banc : pas une pose.
            self.assertEqual(os.getuid() == 0 and os.getgid() == 0,
                             vm_adapter.catchup_posed(path))
            with mock.patch.object(vm_adapter.os, 'lstat',
                                   side_effect=PermissionError):
                self.assertIsNone(vm_adapter.catchup_posed(path))
            root = os.stat_result((0o100755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch.object(vm_adapter.os, 'lstat', return_value=root):
                self.assertIs(True, vm_adapter.catchup_posed(path))
            loose = os.stat_result((0o100775, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch.object(vm_adapter.os, 'lstat', return_value=loose):
                self.assertIs(False, vm_adapter.catchup_posed(path))

    def test_untagged_staging_waits_for_a_tag(self):
        alert, = self.findings(tick(canon_ref='old'))
        self.assertIn('sans tag: en retard, attend tag', alert['detail'])
        self.assertNotIn('ameesh-vm-adapter-catchup', alert['detail'])

    def test_symlink_update_does_not_hide_old_running_worker(self):
        self.assertTrue(self.findings(tick(running_venv='venv-' + 'b' * 12)))

    def test_old_installation_link_remains_a_debt(self):
        self.assertTrue(self.findings(tick(venv='venv-' + 'b' * 12)))

    def test_ahead_worker_needs_ancestry_proof(self):
        evidence = tick(running_venv='venv-' + 'b' * 12)
        self.assertTrue(self.findings(evidence, descends=lambda a, b: False))
        check = mock.Mock(return_value=True)
        self.assertEqual([], self.findings(evidence, descends=check))
        check.assert_called_once_with(SHA, 'b' * 12)

    def test_missing_stale_and_failed_ticks_alert(self):
        stale = tick()
        stale['ts'] = NOW - staging_watch.EXECUTOR_TICK_MAX_S - 1
        for evidence in (None, stale, tick(failure='credentials: FileNotFoundError')):
            with self.subTest(evidence=evidence):
                self.assertTrue(self.findings(evidence))

    def test_tick_records_results_and_runtime(self):
        store = mock.Mock()
        with mock.patch.object(vm_adapter.storage, 'of', return_value=store), \
                mock.patch('ameesh.staging_executor.canon_commit', return_value='abc'), \
                mock.patch.object(vm_adapter, 'RUNNING_VENV', 'venv-123'), \
                mock.patch.object(vm_adapter.os.path, 'realpath', side_effect=lambda path: path):
            vm_adapter.publish_worker_tick(mock.Mock(host='controller'), mock.Mock(),
                                           {'vm': 'refused: busy'})
        payload = store.events.record.call_args.args[3]
        self.assertEqual({'vm': 'refused: busy'}, payload['results'])
        self.assertEqual('abc', payload['canon_ref'])
        self.assertEqual('venv-123', payload['running_venv'])
        self.assertTrue(payload['version'])

    def test_publication_failure_is_visible(self):
        with mock.patch.object(vm_adapter.storage, 'of', side_effect=RuntimeError), \
                mock.patch('ameesh.staging_executor.canon_commit', return_value='abc'), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            vm_adapter.publish_worker_tick(mock.Mock(), mock.Mock(), {})
        self.assertIn('publication unavailable: RuntimeError', output.getvalue())

    def test_failure_before_target_loop_is_published(self):
        db = mock.Mock()
        with mock.patch.object(vm_adapter.config, 'load', return_value=mock.Mock()), \
                mock.patch.object(vm_adapter.db_mod, 'connect', return_value=db), \
                mock.patch.object(vm_adapter, 'private_json', side_effect=FileNotFoundError), \
                mock.patch.object(vm_adapter, 'publish_worker_tick') as publish, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(1, vm_adapter.main(['worker', '--enrollment', 'unused']))
        self.assertEqual('enrollment: FileNotFoundError', publish.call_args.kwargs['failure'])
        db.close.assert_called_once()

    def test_each_staging_requests_catchup_once(self):
        alert, = self.findings(None)
        self.assertEqual(exploitation.alert_key(alert),
                         exploitation.alert_key(dict(alert, since=NOW + 100)))
        self.assertNotEqual(exploitation.alert_key(alert),
                            exploitation.alert_key(dict(alert, sha='b' * 40)))

    def test_optional_adapter_without_history_is_quiet(self):
        store = mock.Mock()
        store.events.recent_type.return_value = []
        with mock.patch.object(staging_watch.storage, 'of', return_value=store), \
                mock.patch.object(vm_adapter.Queue, 'observations', return_value=[]):
            self.assertEqual([], staging_watch.vm_adapter_alerts(
                mock.Mock(), cfg=mock.Mock(), now=NOW))

    def test_alert_reaches_pilot_and_desk(self):
        alert, = self.findings(tick(canon_ref='old'))
        listing = [dict(name='pilot', chantier='tool', host='vm', lease_live=True),
                   dict(name='desk', chantier=None, host='controller', lease_live=True)]
        destinations = alert_briefs.briefs(alert, listing,
            orchestrator_names=['pilot'], avatar_names=['desk'])
        self.assertEqual({'pilot', 'desk'}, set(destinations))
        self.assertIn('rattrapage', destinations['desk'])

    def test_alert_is_registered_and_unreadable_evidence_keeps_it_open(self):
        self.assertIn('vm_adapter_drift', exploitation.ALERT_TYPES)
        self.assertIn('vm_adapter_drift', alert_briefs.BRIEFED_TYPES)
        self.assertIn('vm_adapter_drift', notify.TYPE_LABELS)
        alert, = self.findings(None)
        self.assertTrue(exploitation._resolution_unobservable(
            alert, ['vmadapter.worker'], mock.Mock()))

    def test_unavailable_report_is_deferred(self):
        actif = charger_actif()
        with mock.patch.object(actif.db_mod, 'connect', side_effect=RuntimeError):
            report = actif.rapport_worker(SHA)
        self.assertEqual('reporte', report['state'])
        self.assertIn('RuntimeError', report['detail'])

    def test_report_connection_cleanup_cannot_block_staging(self):
        actif = charger_actif()
        db = mock.Mock()
        db.close.side_effect = RuntimeError
        with mock.patch.object(actif.db_mod, 'connect', return_value=db), \
                mock.patch.object(staging_watch, 'vm_adapter_report',
                                  return_value={'state': 'rattrape'}):
            self.assertEqual('rattrape', actif.rapport_worker(SHA)['state'])

    def test_report_reads_the_tag_from_the_staging_commit(self):
        store = mock.Mock()
        store.events.recent_type.return_value = [tick()]
        with mock.patch.object(staging_watch.storage, 'of', return_value=store), \
                mock.patch.object(staging_watch, 'ancestry_repos',
                                  return_value=['repo']), \
                mock.patch.object(staging_watch, 'release_tag_of',
                                  return_value='v2.5.1') as tag_of, \
                mock.patch.object(staging_watch, 'vm_adapter_descends',
                                  return_value=lambda a, b: False), \
                mock.patch('ameesh.staging_executor.canon_commit',
                           return_value='same'):
            report = staging_watch.vm_adapter_report(
                mock.Mock(), cfg=mock.Mock(), sha=SHA, now=NOW)
        self.assertEqual('v2.5.1', report['tag'])
        tag_of.assert_called_once_with(['repo'], SHA, forge=True)

    def test_report_is_shared_and_appears_in_staging_mail(self):
        actif = charger_actif()
        report = staging_watch.vm_adapter_status(
            tick(), SHA, 'same', now=NOW, tag='')
        attestation = dict(sha=SHA, hotes={}, reportes={}, lots=[], journal='journal',
                           vm_adapter=report)
        self.assertEqual(report, actif.attestation_partagee(attestation)['vm_adapter'])
        self.assertIn('RATTRAPE', actif.corps_courrier(attestation, 'proof',
                                                       now=NOW))
        self.assertIn('instantane du staging a date inconnue',
                      actif.corps_courrier(attestation, 'proof', now=NOW))
        attestation['date'] = '2026-12-24T19:35:00Z'
        report['state'] = 'reporte'
        corps = actif.corps_courrier(attestation, 'proof', now=NOW)
        self.assertIn('instantane du staging a 2026-12-24T19:35:00Z', corps)
        self.assertIn('etat courant : `ameesh alerts` (vm_adapter_drift)', corps)
        self.assertIn('en retard, attend tag', corps)
        self.assertNotIn('ameesh-vm-adapter-catchup', corps)
        report['tag'] = 'v2.5.1'
        corps = actif.corps_courrier(attestation, 'proof', now=NOW)
        self.assertIn('taguée v2.5.1', corps)
        self.assertIn('ameesh-vm-adapter-reinstall v2.5.1', corps)
        self.assertNotIn('ameesh-vm-adapter-catchup', corps)
        self.assertNotIn('attend tag', corps)

    def test_staging_mail_prescribes_posed_catchup(self):
        # #11110 : le courrier de staging nomme catchup (tag + commit) quand
        # le worker prouve sa pose, R3 en repli.
        actif = charger_actif()
        report = staging_watch.vm_adapter_status(
            tick(catchup_helper=True), SHA, 'same', now=NOW, tag='v2.5.1')
        self.assertIs(True, report['catchup'])
        report['state'] = 'reporte'
        attestation = dict(sha=SHA, hotes={}, reportes={}, lots=[], journal='journal',
                           vm_adapter=report)
        corps = actif.corps_courrier(attestation, 'proof', now=NOW)
        self.assertIn('sudo -n /usr/local/sbin/ameesh-vm-adapter-catchup '
                      'v2.5.1 ' + SHA, corps)
        self.assertIn('en repli seulement, R3', corps)

    def test_staging_mail_announces_proven_automatic_catchup(self):
        actif = charger_actif()
        evidence = tick(canon_ref='old', catchup_helper=True,
                        automatic_catchup={'active': True, 'receipt': None})
        report = staging_watch.vm_adapter_status(
            evidence, SHA, 'same', now=NOW, tag='v2.5.1')
        self.assertNotEqual('rattrape', report['state'])
        self.assertIs(True, report['automatic_catchup'])
        attestation = dict(sha=SHA, hotes={}, reportes={}, lots=[], journal='journal',
                           vm_adapter=report)
        corps = actif.corps_courrier(attestation, 'proof', now=NOW)
        self.assertIn('rattrapage automatique attendu (#11573)', corps)
        self.assertIn('en repli seulement', corps)

    def test_staging_mail_after_r3_expiry_names_the_owner_fallback(self):
        # #10000 : le courrier de staging suit la même échéance que l'alerte.
        actif = charger_actif()
        report = staging_watch.vm_adapter_status(
            tick(), SHA, 'same', now=NOW, tag='v2.5.1')
        report['state'] = 'reporte'
        attestation = dict(sha=SHA, hotes={}, reportes={}, lots=[], journal='journal',
                           vm_adapter=report)
        corps = actif.corps_courrier(attestation, 'proof', now=R3_EXPIRED)
        self.assertIn('taguée v2.5.1', corps)
        self.assertIn('R3 a expiré à la fin du 31/01/2027', corps)
        self.assertIn('#221906', corps)
        self.assertIn("réinstallation root par l'owner en séance", corps)
        self.assertNotIn('ameesh-vm-adapter-reinstall', corps)
        self.assertNotIn('deploy/vm-adapter/remote/R3.md', corps)

# SPDX-License-Identifier: AGPL-3.0-only
"""#9845: re-read the root VM controls after a declared root gesture."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import activation, staging_pending, staging_watch, vm_checks_reread

ROOT = Path(__file__).resolve().parents[1]
SHA = 'b' * 40
HEALTH = '/opt/ameesh-vm-adapter/checks/health.py'
CONFIG = '/opt/ameesh-vm-adapter/venv/lib/python3.12/site-packages/ameesh/config.py'


def stale(lots, chemin=HEALTH):
    return {'verdict': 'retard', 'detail': '%s: retard' % chemin,
            'lots': list(lots), 'lots_complets': True,
            'fichiers': {chemin: {'verdict': 'retard', 'lots': list(lots)}}}


def controles(**hotes):
    lien = {}
    for hote, fiche in hotes.items():
        for lot in fiche.get('lots') or ():
            lien.setdefault(lot, {'lot': lot, 'hotes': [], 'fichiers': []})
            lien[lot]['hotes'].append(hote)
            lien[lot]['fichiers'] += list(fiche['fichiers'])
    return {'verdict': 'retard', 'hotes': hotes,
            'lots_inactifs': list(lien.values()), 'lots_complets': True}


def attestation(ident, ctrl, *, date='2026-12-05T10:00:00Z', sha=SHA):
    return dict(id=ident, object='staging:%s' % sha,
                data=dict(sha=sha, date=date, hotes={}, reportes={},
                          controles_vm=ctrl))


def reread(hote, verdict, *, debut_id=10, sha=SHA, lots=(),
           date='2026-12-05T13:00:00Z'):
    rapport = stale(lots) if verdict == 'retard' else {
        'verdict': verdict, 'detail': '', 'fichiers': {
            HEALTH: {'verdict': 'ok', 'lots': []}}, 'lots': [],
        'lots_complets': True}
    return {'schema': vm_checks_reread.SCHEMA, 'sha': sha, 'hote': hote,
            'debut_id': debut_id, 'attestation_id': 4, 'date': date,
            'declencheur': '#9841', 'rapport': rapport}


class OverlayAlertTest(unittest.TestCase):

    def setUp(self):
        self.rows = [attestation(4, controles(**{
            'ameesh-agents-1': stale(['#9777']),
            'ameesh-agents-2': stale(['#9801'], CONFIG),
            'ameesh-agents-3': {'verdict': 'ok', 'detail': ''}}))]

    def test_sans_relecture_l_alerte_reste(self):
        found = staging_watch.vm_checks_findings(self.rows)
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_relecture_conforme_efface_l_alerte(self):
        found = staging_watch.vm_checks_findings(self.rows, [
            reread('ameesh-agents-1', 'ok'), reread('ameesh-agents-2', 'ok')])
        self.assertEqual(found, [])

    def test_hote_encore_en_retard_garde_l_alerte(self):
        found = staging_watch.vm_checks_findings(self.rows, [
            reread('ameesh-agents-1', 'ok')])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-2'])
        self.assertEqual(found[0]['lots'], ['#9801'])
        self.assertEqual([e['lot'] for e in found[0]['lots_inactifs']], ['#9801'])
        self.assertIn('staging-vm-reread', found[0]['detail'])

    def test_relecture_en_retard_remplace_le_verdict(self):
        found = staging_watch.vm_checks_findings(self.rows, [
            reread('ameesh-agents-1', 'ok'), reread('ameesh-agents-2', 'ok'),
            reread('ameesh-agents-3', 'retard', lots=['#9900'])])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-3'])
        self.assertEqual(found[0]['lots'], ['#9900'])

    def test_jamais_efface_sans_relecture_fraiche(self):
        for relues in (
                # started before this attestation was inserted (or with it)
                [reread(h, 'ok', debut_id=i)
                 for h in ('ameesh-agents-1', 'ameesh-agents-2') for i in (3, 4)],
                # a read without its start event (never written by reread())
                [dict(reread(h, 'ok'), debut_id=None)
                 for h in ('ameesh-agents-1', 'ameesh-agents-2')],
                [dict(reread(h, 'ok'), debut_id=True)
                 for h in ('ameesh-agents-1', 'ameesh-agents-2')],
                # another commit: never below (nor above) the deployed one
                [reread(h, 'ok', sha='c' * 40)
                 for h in ('ameesh-agents-1', 'ameesh-agents-2')],
                # a doubt or an absent tree is not "everything matches"
                [reread('ameesh-agents-1', 'non-concluant'),
                 reread('ameesh-agents-2', 'absent')],
                # a host the attestation does not cover
                [reread('ameesh-agents-9', 'ok')]):
            found = staging_watch.vm_checks_findings(self.rows, relues)
            self.assertEqual(found[0]['hosts'],
                             ['ameesh-agents-1', 'ameesh-agents-2'], relues)

    def test_la_relecture_commencee_la_plus_tard_gagne(self):
        # Whatever the order of the history and the dates.
        for relues in (
                [reread('ameesh-agents-1', 'ok', debut_id=10),
                 reread('ameesh-agents-1', 'retard', lots=['#9777'], debut_id=11)],
                [reread('ameesh-agents-1', 'retard', lots=['#9777'], debut_id=11,
                        date='2026-12-05T12:00:00Z'),
                 reread('ameesh-agents-1', 'ok', debut_id=10,
                        date='2026-12-05T14:00:00Z')]):
            found = staging_watch.vm_checks_findings(
                self.rows, relues + [reread('ameesh-agents-2', 'ok')])
            self.assertEqual(found[0]['hosts'], ['ameesh-agents-1'], relues)

    def test_runs_de_meme_seconde_ordonnes_par_la_sequence(self):
        # #9845 B (cx2, impl-11, cx1): A (id 5) and B (id 7) of the same
        # commit, same date; a read started between them (start event id 6),
        # whatever its dates or the hosts' clocks, never clears B.
        ctrl = self.rows[0]['data']['controles_vm']
        a = attestation(5, ctrl, date='2026-12-05T13:00:00Z')
        b = attestation(7, ctrl, date='2026-12-05T13:00:00Z')
        relues = [reread(h, 'ok', debut_id=6, date='2026-12-05T13:01:00Z')
                  for h in ('ameesh-agents-1', 'ameesh-agents-2')]
        self.assertEqual(staging_watch.vm_checks_findings([a], relues), [])
        found = staging_watch.vm_checks_findings([a, b], relues)
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])
        # A read started after B (id 8) clears it.
        self.assertEqual(staging_watch.vm_checks_findings([a, b], [
            reread(h, 'ok', debut_id=8)
            for h in ('ameesh-agents-1', 'ameesh-agents-2')]), [])

    def test_attestation_sans_identifiant_jamais_effacee(self):
        rows = [dict(self.rows[0], id=None)]
        found = staging_watch.vm_checks_findings(rows, [
            reread('ameesh-agents-1', 'ok'), reread('ameesh-agents-2', 'ok')])
        self.assertEqual(len(found), 1)


class ActivationTest(unittest.TestCase):
    """The lots hidden by the stale copy are active again after the read."""

    def hosts(self, event_id=4):
        ctrl = controles(**{'ameesh-agents-1': stale(['#9777']),
                            'ameesh-agents-2': stale(['#9801'], CONFIG)})
        stamp = vm_checks_reread.stamp('2026-12-05T10:00:00Z')
        out = {h: {'sha': SHA, 'absent': False, 'at': stamp,
                   'controles_vm': ctrl}
               for h in ('ameesh-agents-1', 'ameesh-agents-2')}
        if event_id is not None:
            for entry in out.values():
                entry['event_id'] = event_id
        return out

    def apply(self, rereads, event_id=4):
        hosts = self.hosts(event_id)
        with mock.patch.object(vm_checks_reread, 'stored', return_value=rereads):
            staging_pending._apply_rereads(hosts, db=object())
        return activation.root_copy_exclusions(hosts)

    def test_relecture_partielle(self):
        self.assertEqual(self.apply([])[0], {9777, 9801})
        self.assertEqual(self.apply([reread('ameesh-agents-1', 'ok')])[0], {9801})
        self.assertEqual(self.apply([reread('ameesh-agents-1', 'ok'),
                                     reread('ameesh-agents-2', 'ok')])[0], set())

    def test_attestation_du_seul_fichier_local_jamais_effacee(self):
        both = [reread('ameesh-agents-1', 'ok'), reread('ameesh-agents-2', 'ok')]
        self.assertEqual(self.apply(both, event_id=None)[0], {9777, 9801})

    def test_l_identifiant_partage_suit_l_attestation(self):
        rows = [(41, {'sha': SHA, 'date': '2026-12-05T10:00:00Z',
                      'hotes': {'ameesh-agents-1': {'actif': SHA}},
                      'reportes': {}, 'controles_vm': None})]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch('ameesh.release_cutoff.attestation_path',
                           return_value=str(Path(tmp) / 'actif-x.json')), \
                mock.patch('ameesh.release_cutoff.stored_attestations',
                           return_value=rows):
            hosts = staging_pending.active_hosts(db=object())
        self.assertEqual(hosts['ameesh-agents-1']['event_id'], 41)

    def test_runs_de_meme_seconde_la_vue_activation_retient_le_plus_grand_id(self):
        # #9845 B (cx1, dev5): shared attestations read newest first (7 then
        # 5), same host and date; a read started between them (6) must not
        # make the lot of the newer one (7, stale) active.
        ctrl = controles(**{'ameesh-agents-1': stale(['#9777'])})
        data = {'sha': SHA, 'date': '2026-12-05T13:00:00Z',
                'hotes': {'ameesh-agents-1': {'actif': SHA}},
                'reportes': {}, 'controles_vm': ctrl}
        for rows in ([(7, data), (5, data)], [(5, data), (7, data)]):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch('ameesh.release_cutoff.attestation_path',
                               return_value=str(Path(tmp) / 'actif-x.json')), \
                    mock.patch('ameesh.release_cutoff.stored_attestations',
                               return_value=rows), \
                    mock.patch.object(vm_checks_reread, 'stored', return_value=[
                        reread('ameesh-agents-1', 'ok', debut_id=6)]):
                hosts = staging_pending.active_hosts(db=object())
            self.assertEqual(hosts['ameesh-agents-1']['event_id'], 7, rows)
            self.assertEqual(activation.root_copy_exclusions(hosts)[0], {9777}, rows)
            # ...and the alert agrees (it takes the greatest id).
            found = staging_watch.vm_checks_findings(
                [attestation(i, ctrl, date=data['date']) for i, _ in rows],
                [reread('ameesh-agents-1', 'ok', debut_id=6)])
            self.assertEqual(found[0]['lots'], ['#9777'])

    def test_a_date_egale_seul_le_fichier_qui_nomme_l_evenement_le_cede(self):
        # #9845 B (cx1, dev5 on f1616d717): a local file proves its identity
        # with the shared event only through `evenement_id`.
        data = {'sha': SHA, 'hotes': {'h': {'actif': SHA}}, 'reportes': {}}
        for order in (('fichier', 'events'), ('events', 'fichier')):
            out = {}
            for source in order:
                if source == 'fichier':
                    staging_pending._merge_attestation(out, data, 10.0, 'fichier')
                else:
                    staging_pending._merge_attestation(out, data, 10.0, 'events', 3)
            self.assertNotIn('event_id', out['h'], order)
            out = {}
            for source in order:
                staging_pending._merge_attestation(out, data, 10.0, source, 3)
            self.assertEqual(out['h']['event_id'], 3, order)

    def test_fichier_local_non_partage_de_meme_seconde_garde_le_retard(self):
        # cx1's case: A shared id 10 at 13:00:00, ok read started at 11, then
        # B (stale, same commit and second) written only locally.
        ctrl = controles(**{'ameesh-agents-1': stale(['#9777'])})
        data = {'sha': SHA, 'date': '2026-12-05T13:00:00Z',
                'hotes': {'ameesh-agents-1': {'actif': SHA}},
                'reportes': {}, 'controles_vm': ctrl}
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ('actif-%s.json' % SHA[:12])).write_text(json.dumps(data))
            with mock.patch('ameesh.release_cutoff.attestation_path',
                            return_value=str(Path(tmp) / 'actif-x.json')), \
                    mock.patch('ameesh.release_cutoff.stored_attestations',
                               return_value=[(10, data)]), \
                    mock.patch.object(vm_checks_reread, 'stored', return_value=[
                        reread('ameesh-agents-1', 'ok', debut_id=11)]):
                hosts = staging_pending.active_hosts(db=object())
                self.assertNotIn('event_id', hosts['ameesh-agents-1'])
                self.assertEqual(activation.root_copy_exclusions(hosts)[0], {9777})
                # the same file naming event 10 is that event: the read applies
                (Path(tmp) / ('actif-%s.json' % SHA[:12])).write_text(
                    json.dumps(dict(data, evenement_id=10)))
                hosts = staging_pending.active_hosts(db=object())
                self.assertEqual(hosts['ameesh-agents-1']['event_id'], 10)
                self.assertEqual(activation.root_copy_exclusions(hosts)[0], set())

    def test_historique_illisible_garde_l_attestation(self):
        hosts = self.hosts()
        with mock.patch.object(vm_checks_reread, 'stored',
                               side_effect=RuntimeError('db')):
            staging_pending._apply_rereads(hosts, db=object())
        self.assertEqual(activation.root_copy_exclusions(hosts)[0], {9777, 9801})


class ReadLocalTest(unittest.TestCase):
    """The attested commit's own tool, read-only, on this host's /opt copy."""

    SOURCES = {
        'deploy/vm-adapter/remote/checks/health.py': b'health v2\n',
        'deploy/mise-a-jour/venv-processus.py': b'venv v1\n',
        'deploy/vm-adapter/remote/vm-remote.py': b'remote v1\n',
        'src/ameesh/db.py': b'db v1\n',
        'src/ameesh/config.py': b'config v1\n',
    }
    INSTALLED = {
        'checks/health.py': 'deploy/vm-adapter/remote/checks/health.py',
        'checks/venv-processus.py': 'deploy/mise-a-jour/venv-processus.py',
        'remote/vm-remote.py': 'deploy/vm-adapter/remote/vm-remote.py',
        'venv/lib/python3.12/site-packages/ameesh/db.py': 'src/ameesh/db.py',
        'venv/lib/python3.12/site-packages/ameesh/config.py': 'src/ameesh/config.py',
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ameesh-9845-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        files = dict(self.SOURCES)
        files[vm_checks_reread.TOOL] = (ROOT / vm_checks_reread.TOOL).read_bytes()
        for source, contenu in files.items():
            (self.repo / source).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / source).write_bytes(contenu)
        run = lambda *a: subprocess.run(['git', '-C', str(self.repo), *a],
                                        check=True, capture_output=True, text=True)
        run('init', '-q')
        run('add', '.')
        run('-c', 'user.email=t@invalid', '-c', 'user.name=t', 'commit', '-qm', 'x')
        self.sha = run('rev-parse', 'HEAD').stdout.strip()
        self.adapter = self.root / 'adapter'
        for relatif, source in self.INSTALLED.items():
            (self.adapter / relatif).parent.mkdir(parents=True, exist_ok=True)
            (self.adapter / relatif).write_bytes(self.SOURCES[source])

    def read(self, repos=None):
        return vm_checks_reread.read_local(
            self.sha, 'ameesh-agents-1', repos or [self.repo],
            adapter=str(self.adapter))

    def test_copies_conformes_ok(self):
        self.assertEqual(self.read()['verdict'], 'ok')

    def test_copie_ancienne_retard(self):
        (self.adapter / 'checks/health.py').write_bytes(b'health v1\n')
        self.assertEqual(self.read()['verdict'], 'retard')

    def test_commit_inconnu_non_concluant(self):
        other = self.root / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        self.assertEqual(self.read([other])['verdict'], 'non-concluant')

    def test_reread_enregistre_le_debut_avant_la_lecture(self):
        # #9845 B (cx1): the start event is recorded BEFORE the files are
        # read, and its id is the read's order proof.
        cfg = mock.Mock(host='ameesh-agents-1')
        order = []
        events = mock.Mock()
        ids = iter([41, 42])
        events.record.side_effect = lambda *a: order.append(a[0]) or next(ids)
        active = {'ameesh-agents-1': {
            'sha': self.sha, 'absent': False, 'event_id': 40,
            'at': vm_checks_reread.stamp('2026-12-05T10:00:00Z')}}
        real = vm_checks_reread.read_local

        def read(*a, **k):
            order.append('read')
            return real(*a, **k)
        with mock.patch.object(staging_pending, 'active_hosts', return_value=active), \
                mock.patch.object(staging_watch, 'ancestry_repos',
                                  return_value=[self.repo]), \
                mock.patch.object(vm_checks_reread, 'read_local', side_effect=read), \
                mock.patch.object(vm_checks_reread.storage, 'of',
                                  return_value=mock.Mock(events=events)):
            data = vm_checks_reread.reread(object(), cfg, reason='#9841',
                                           adapter=str(self.adapter), now=0)
        self.assertEqual(order, [vm_checks_reread.START_EVENT, 'read',
                                 vm_checks_reread.EVENT])
        self.assertEqual(data['id'], 42)
        kind, obj, project, payload = events.record.call_args.args
        self.assertEqual((kind, obj), (vm_checks_reread.EVENT,
                                       'vm-checks:ameesh-agents-1'))
        self.assertEqual(payload['sha'], self.sha)
        self.assertEqual(payload['rapport']['verdict'], 'ok')
        self.assertEqual((payload['debut_id'], payload['attestation_id']), (41, 40))

    def test_attestation_hors_historique_partage_refuse(self):
        for event_id in (None, True, '40'):
            active = {'x': {'sha': self.sha, 'absent': False, 'at': 1.0,
                            'event_id': event_id}}
            with mock.patch.object(staging_pending, 'active_hosts',
                                   return_value=active):
                with self.assertRaises(ValueError):
                    vm_checks_reread.reread(object(), mock.Mock(host='x'),
                                            reason='r')

    def test_hote_sans_attestation_refuse(self):
        with mock.patch.object(staging_pending, 'active_hosts', return_value={}):
            with self.assertRaises(ValueError):
                vm_checks_reread.reread(object(), mock.Mock(host='x'), reason='r')


if __name__ == '__main__':
    unittest.main()

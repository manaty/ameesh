# SPDX-License-Identifier: AGPL-3.0-only
"""#9845: re-read the root VM controls after a declared root gesture."""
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


def reread(hote, verdict, *, date='2026-12-05T13:00:00Z', sha=SHA, lots=(),
           bound='2026-12-05T10:00:00Z', debut=None):
    rapport = stale(lots) if verdict == 'retard' else {
        'verdict': verdict, 'detail': '', 'fichiers': {
            HEALTH: {'verdict': 'ok', 'lots': []}}, 'lots': [],
        'lots_complets': True}
    return {'schema': vm_checks_reread.SCHEMA, 'sha': sha, 'hote': hote,
            'debut': debut or date, 'date': date, 'attestation': bound, 'declencheur': '#9841',
            'rapport': rapport}


class OverlayAlertTest(unittest.TestCase):

    def setUp(self):
        self.rows = [attestation(4, controles(**{
            'ameesh-agents-1': stale(['#9777']),
            'ameesh-agents-2': stale(['#9801'], CONFIG),
            'ameesh-agents-3': {'verdict': 'ok', 'detail': ''}}))]

    def test_a_la_meme_seconde_la_relecture_la_plus_recente_l_emporte(self):
        # stored() rend les relectures de la plus récente à la plus ancienne.
        rows = [reread('ameesh-agents-1', 'retard', lots=['#9900']),
                reread('ameesh-agents-1', 'ok')]
        found = staging_watch.vm_checks_findings(self.rows, rows)
        self.assertIn('ameesh-agents-1', found[0]['hosts'])
        self.assertIn('#9900', found[0]['lots'])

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
                # bound to an earlier staging run: this one supersedes it
                [reread(h, 'ok', bound='2026-12-05T08:00:00Z')
                 for h in ('ameesh-agents-1', 'ameesh-agents-2')],
                # a read without its binding (never written by reread())
                [dict(reread(h, 'ok'), attestation=None)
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

    def test_la_plus_recente_relecture_de_l_hote_gagne(self):
        found = staging_watch.vm_checks_findings(self.rows, [
            reread('ameesh-agents-1', 'ok', date='2026-12-05T12:00:00Z'),
            reread('ameesh-agents-1', 'retard', lots=['#9777'],
                   date='2026-12-05T14:00:00Z'),
            reread('ameesh-agents-2', 'ok')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1'])

    def test_meme_seconde_relecture_puis_nouvelle_attestation_garde(self):
        # #9845 B (cx2): ok read at 13:00:00 against the 10:00 run, then a new
        # stale run attested within the same second: the read proves nothing
        # about the new run.
        rows = [attestation(5, self.rows[0]['data']['controles_vm'],
                            date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', date='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_meme_seconde_que_l_attestation_la_relecture_ne_compte_pas(self):
        # A read in the run's own second is ignored (conservative): it cannot
        # be ordered against another run of the same commit and second.
        rows = [attestation(5, self.rows[0]['data']['controles_vm'],
                            date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', date='2026-12-05T13:00:00Z',
                   bound='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_deux_attestations_meme_seconde_relecture_liee_a_la_premiere(self):
        # #9845 B (impl-11): run A at 13:00:00, ok read bound to A at
        # 13:00:00, then stale run B of the same commit at 13:00:00: B keeps
        # its alert (same sha and date, the binding cannot tell A from B).
        ctrl = self.rows[0]['data']['controles_vm']
        rows = [attestation(5, ctrl, date='2026-12-05T13:00:00Z'),
                attestation(6, ctrl, date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', date='2026-12-05T13:00:00Z',
                   bound='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_relecture_commencee_avant_la_seconde_attestation_garde(self):
        # #9845 B (cx1): A at 13:00:00, the read starts at 13:00:00 and reads
        # compliant files, B (same sha) is attested stale at 13:00:00, the
        # read ends at 13:00:01: its end proves nothing, its start counts.
        ctrl = self.rows[0]['data']['controles_vm']
        rows = [attestation(5, ctrl, date='2026-12-05T13:00:00Z'),
                attestation(6, ctrl, date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', debut='2026-12-05T13:00:00Z',
                   date='2026-12-05T13:00:01Z', bound='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_relecture_commencee_dans_la_marge_d_horloge_garde(self):
        rows = [attestation(5, self.rows[0]['data']['controles_vm'],
                            date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', debut='2026-12-05T13:00:59Z',
                   date='2026-12-05T13:01:30Z', bound='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found[0]['hosts'], ['ameesh-agents-1', 'ameesh-agents-2'])

    def test_relecture_commencee_apres_la_marge_efface(self):
        # Started SKEW_S after the run: after every run of that second.
        rows = [attestation(5, self.rows[0]['data']['controles_vm'],
                            date='2026-12-05T13:00:00Z')]
        found = staging_watch.vm_checks_findings(rows, [
            reread(h, 'ok', debut='2026-12-05T13:01:00Z',
                   date='2026-12-05T13:01:02Z', bound='2026-12-05T13:00:00Z')
            for h in ('ameesh-agents-1', 'ameesh-agents-2')])
        self.assertEqual(found, [])

    def test_relecture_sans_debut_ne_compte_pas(self):
        row = reread('ameesh-agents-1', 'ok')
        del row['debut']
        found = staging_watch.vm_checks_findings(self.rows, [row])
        self.assertIn('ameesh-agents-1', found[0]['hosts'])

    def test_attestation_non_datee_jamais_effacee(self):
        rows = [dict(self.rows[0], data=dict(self.rows[0]['data'], date=None))]
        found = staging_watch.vm_checks_findings(rows, [
            reread('ameesh-agents-1', 'ok'), reread('ameesh-agents-2', 'ok')])
        self.assertEqual(len(found), 1)


class ActivationTest(unittest.TestCase):
    """The lots hidden by the stale copy are active again after the read."""

    def hosts(self):
        ctrl = controles(**{'ameesh-agents-1': stale(['#9777']),
                            'ameesh-agents-2': stale(['#9801'], CONFIG)})
        stamp = vm_checks_reread.stamp('2026-12-05T10:00:00Z')
        return {h: {'sha': SHA, 'absent': False, 'at': stamp,
                    'controles_vm': ctrl}
                for h in ('ameesh-agents-1', 'ameesh-agents-2')}

    def apply(self, rereads):
        hosts = self.hosts()
        with mock.patch.object(vm_checks_reread, 'stored', return_value=rereads):
            staging_pending._apply_rereads(hosts, db=object())
        return activation.root_copy_exclusions(hosts)

    def test_relecture_partielle(self):
        self.assertEqual(self.apply([])[0], {9777, 9801})
        self.assertEqual(self.apply([reread('ameesh-agents-1', 'ok')])[0], {9801})
        self.assertEqual(self.apply([reread('ameesh-agents-1', 'ok'),
                                     reread('ameesh-agents-2', 'ok')])[0], set())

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

    def test_reread_enregistre_le_commit_atteste_de_l_hote(self):
        cfg = mock.Mock(host='ameesh-agents-1')
        events = mock.Mock()
        events.record.return_value = 42
        active = {'ameesh-agents-1': {
            'sha': self.sha, 'absent': False,
            'at': vm_checks_reread.stamp('2026-12-05T10:00:00Z')}}
        with mock.patch.object(staging_pending, 'active_hosts', return_value=active), \
                mock.patch.object(staging_watch, 'ancestry_repos',
                                  return_value=[self.repo]), \
                mock.patch.object(vm_checks_reread.storage, 'of',
                                  return_value=mock.Mock(events=events)):
            data = vm_checks_reread.reread(object(), cfg, reason='#9841',
                                           adapter=str(self.adapter), now=0)
        self.assertEqual(data['id'], 42)
        kind, obj, project, payload = events.record.call_args.args
        self.assertEqual((kind, obj), (vm_checks_reread.EVENT,
                                       'vm-checks:ameesh-agents-1'))
        self.assertEqual(payload['sha'], self.sha)
        self.assertEqual(payload['rapport']['verdict'], 'ok')
        self.assertEqual(payload['attestation'], '2026-12-05T10:00:00Z')

    def test_debut_pris_avant_la_lecture_des_fichiers(self):
        # #9845 B (cx1): the order proof is the start of the read.
        clock = iter([1796470000.0, 1796470090.0])
        events = mock.Mock()
        events.record.return_value = 1
        active = {'ameesh-agents-1': {
            'sha': self.sha, 'absent': False,
            'at': vm_checks_reread.stamp('2026-12-05T10:00:00Z')}}
        with mock.patch.object(staging_pending, 'active_hosts', return_value=active), \
                mock.patch.object(vm_checks_reread, 'read_local',
                                  return_value={'verdict': 'ok'}), \
                mock.patch.object(staging_watch, 'ancestry_repos', return_value=[]), \
                mock.patch.object(vm_checks_reread.time, 'time',
                                  side_effect=lambda: next(clock)), \
                mock.patch.object(vm_checks_reread.storage, 'of',
                                  return_value=mock.Mock(events=events)):
            data = vm_checks_reread.reread(object(), mock.Mock(host='ameesh-agents-1'),
                                           reason='#9841')
        self.assertEqual(vm_checks_reread.stamp(data['debut']), 1796470000.0)
        self.assertEqual(vm_checks_reread.stamp(data['date']), 1796470090.0)

    def test_attestation_non_datee_refuse(self):
        active = {'x': {'sha': self.sha, 'absent': False, 'at': None}}
        with mock.patch.object(staging_pending, 'active_hosts', return_value=active):
            with self.assertRaises(ValueError):
                vm_checks_reread.reread(object(), mock.Mock(host='x'), reason='r')

    def test_hote_sans_attestation_refuse(self):
        with mock.patch.object(staging_pending, 'active_hosts', return_value={}):
            with self.assertRaises(ValueError):
                vm_checks_reread.reread(object(), mock.Mock(host='x'), reason='r')


if __name__ == '__main__':
    unittest.main()

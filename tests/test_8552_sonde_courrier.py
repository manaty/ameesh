# SPDX-License-Identifier: AGPL-3.0-only
"""#8552 : la sonde d'un retour prises fermées ne remet que son courrier.

Constat du 29/11 : AG3 arrêté par l'adaptateur, réveillé en `returning` prises
fermées avec `return_probe = mty-amh-impl-15`. Une relance ordinaire, déposée
avant le nonce de santé, a ouvert un long tour ; le nonce n'a plus été remis
avant `health_deadline` (« health deadline passed ») alors que l'hôte et le
runner étaient sains.

Attendu : pendant la fenêtre, le runner de la sonde ne remet que le courrier
de sonde (`payload.vm_probe`), remet celui-ci en premier, et ne tient aucun
autre tour avant l'accusé `VM-PROBE-ACK` ; les autres messages restent non lus
jusqu'à la réouverture des prises. Le témoin rejoue le scénario complet :
courrier actif déposé avant le nonce, retour réussi.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.support import FAKEBIN, PgTestCase
from tests.test_5925_vm_adapter import policy
from . import exec_fake
from ameesh import (account_turn, accounts, cost, events_rotation, mail,
                    registry, reprise, storage, vm_adapter as vm)
from ameesh.mediated_executor import contract as C
from ameesh.runner import AgentWorker, Runner
from ameesh.storage.postgres.vm_adapter import Queue

HOST = 'burst'
PROBE = 'burst-probe'
NONCE = 'a8e33c5c' + '0' * 24
FRESH = mock.patch('ameesh.vm_adapter.host_release._fresh_reading',
                   return_value={'sampled_ts': 1})


def probe_body(nonce=NONCE):
    return ('VM return health probe. Acknowledge this nonce with agent-mail '
            'send %s --ack "VM-PROBE-ACK %s" then end this turn. No other '
            'work is requested.' % (PROBE, nonce))


def probe_payload(nonce=NONCE, *, generation=1, epoch=1):
    return {'vm_probe': {'host': HOST, 'probe_agent': PROBE,
                         'generation': generation, 'release_epoch': epoch,
                         'nonce': nonce},
            'idempotency_key': 'vm-probe-' + nonce}


class ProbeMailBase(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute('DELETE FROM vm_adapter_requests')
        self.db.execute('DELETE FROM vm_adapter_observations')
        self.db.execute('DELETE FROM host_lifecycle')
        self.db.execute("INSERT INTO host_lifecycle(host,mode,actor,claims_open,"
                        "release_state,hook_state) VALUES (%s,'draining','tester',"
                        "false,'draining','draining')", (HOST,))
        cwd = os.path.join(self.tmp, 'work', PROBE)
        os.makedirs(cwd, exist_ok=True)
        registry.upsert(self.db, PROBE, harness='claude', host=HOST, cwd=cwd,
                        chantier='ameesh')
        registry.upsert(self.db, 'burst-other', harness='claude', host=HOST,
                        cwd=cwd, chantier='ameesh')

    def returning(self, probe=PROBE):
        self.db.execute("UPDATE host_lifecycle SET mode='returning',"
                        "return_probe=%s WHERE host=%s", (probe, HOST))

    def open_claims(self):
        self.db.execute("UPDATE host_lifecycle SET claims_open=true "
                        "WHERE host=%s", (HOST,))

    def ordinary(self, body='relance du pilote sur le lot 8533'):
        return mail.send(self.db, 'dev1', PROBE, body)

    def probe(self, *, nonce=NONCE, generation=1, epoch=1, body=None):
        # Même dépôt que `vm_probe_send` (#6298), sans dépendre du rôle SQL
        # d'installation : la marque qui compte pour le runner est la charge
        # utile `vm_probe`.
        self.db.execute(
            "INSERT INTO agent_mailbox(sender,recipient,body,host,kind,payload,"
            "created_at) VALUES ('vm-adapter',%s,%s,%s,'request',%s::jsonb,"
            "clock_timestamp())",
            (PROBE, body or probe_body(nonce), HOST,
             json.dumps(probe_payload(nonce, generation=generation, epoch=epoch))))
        return int(self.db.query(
            "SELECT max(id) AS id FROM agent_mailbox WHERE sender='vm-adapter' "
            "AND recipient=%s", (PROBE,))[0]['id'])

    def unread_ids(self):
        return [int(row['id']) for row in mail.unread(self.db, PROBE)]

    def worker(self, name=PROBE):
        cfg = dataclasses.replace(self.cfg, host=HOST)
        runner = Runner(cfg, self.db, once=True)
        runner.mail_batch = 0.0
        runner.event_coalesce = 120.0
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return runner, worker


class ProbeMailReadTest(ProbeMailBase):
    def test_unread_probe_is_the_exact_payload_mail(self):
        ordinary = self.ordinary()
        probe = self.probe()
        self.assertEqual([int(row['id']) for row in
                          mail.unread_probe(self.db, PROBE)], [probe])
        self.assertNotIn(probe, [int(row['id']) for row in
                                 mail.unread_probe(self.db, 'burst-other')])
        self.assertIn(ordinary, self.unread_ids())

    def test_the_exact_read_is_not_hidden_behind_200_active_mails(self):
        # La page active (200 premiers par id) ne doit pas masquer le nonce :
        # c'est le défaut que la lecture exacte du contrat 1.19 corrige.
        self.db.execute(
            "INSERT INTO agent_mailbox(sender,recipient,body,host,kind,payload,"
            "created_at) SELECT 'dev1',%s,'stock '||g,%s,'request','{}'::jsonb,"
            "clock_timestamp() FROM generate_series(1,200) g", (PROBE, HOST))
        probe = self.probe()
        self.assertEqual([int(row['id']) for row in
                          mail.unread_probe(self.db, PROBE)], [probe])

    def test_reserve_leaves_ordinary_mail_pending_during_the_return(self):
        ordinary = self.ordinary()
        probe = self.probe()
        self.returning()
        jeton = mail.new_token()
        rows = mail.reserve(self.db, PROBE, None, None, jeton,
                            ids=[ordinary, probe], porteur='test', ttl_seconds=60)
        self.assertEqual([int(row['id']) for row in rows], [probe])
        mail.release(self.db, PROBE, jeton, [probe])
        # Une réservation sans ids (le chemin du hook) applique la même garde.
        jeton = mail.new_token()
        rows = mail.reserve(self.db, PROBE, None, None, jeton, porteur='hook',
                            ttl_seconds=60)
        self.assertEqual([int(row['id']) for row in rows], [probe])
        self.assertIn(ordinary, self.unread_ids())

    def test_claims_reopened_make_ordinary_mail_reservable_again(self):
        ordinary = self.ordinary()
        probe = self.probe()
        self.returning()
        self.open_claims()
        jeton = mail.new_token()
        rows = mail.reserve(self.db, PROBE, None, None, jeton, porteur='test',
                            ttl_seconds=60)
        self.assertEqual(sorted(int(row['id']) for row in rows),
                         sorted([ordinary, probe]))


class ProbeTurnSelectionTest(ProbeMailBase):
    def test_ordinary_mail_alone_opens_no_turn_while_returning(self):
        self.ordinary()
        self.returning()
        _runner, worker = self.worker()
        self.assertTrue(worker.probe_return_window())
        self.assertIsNone(worker.pick())
        # Le courrier ordinaire est resté non lu : personne ne l'a réservé.
        self.assertEqual(len(self.unread_ids()), 1)

    def test_the_probe_mail_is_the_only_content_of_its_turn(self):
        ordinary = self.ordinary()
        self.returning()
        _runner, worker = self.worker()
        self.assertIsNone(worker.pick())
        probe = self.probe()
        spec = worker.pick()
        self.assertIsNotNone(spec)
        self.assertEqual(spec['kind'], 'mail')
        self.assertEqual(spec['ids'], [probe])
        self.assertIn('VM return health probe', spec['prompt'])
        self.assertNotIn('relance du pilote', spec['prompt'])
        self.assertIn(ordinary, self.unread_ids())
        # Le tour réservé ne peut réserver que le courrier de sonde.
        jeton = mail.new_token()
        rows = mail.reserve(self.db, PROBE, worker.runner.runner_id, worker.epoch,
                            jeton, ids=spec['ids'], porteur='consigne',
                            ttl_seconds=60, turn_id='turn-8552')
        self.assertEqual([int(row['id']) for row in rows], [probe])

    def test_the_window_ends_and_ordinary_mail_resumes(self):
        ordinary = self.ordinary()
        self.returning()
        _runner, worker = self.worker()
        self.assertIsNone(worker.pick())
        self.open_claims()
        self.assertFalse(worker.probe_return_window())
        spec = worker.pick()
        self.assertIsNotNone(spec)
        self.assertIn(ordinary, spec['ids'])

    def test_a_pending_account_change_does_not_rotate_before_the_probe(self):
        # Une bascule de compte est due (session ouverte sous `primaire`,
        # compte choisi `secondaire`) et du courrier ordinaire attend :
        # sans la garde, `continuity` lancerait le résumé de rotation sous
        # l'ancien compte dans la fenêtre, avant le nonce, et le retour
        # expirerait (« health deadline passed »).
        ordinary = self.ordinary()
        self.returning()
        _runner, worker = self.worker()
        registry.set_session_account(self.db, PROBE, 'primaire')
        worker.agent = registry.get(self.db, PROBE)
        comptes = []
        for nom in ('primaire', 'secondaire'):
            chemin = os.path.join(self.tmp, 'compte-' + nom)
            os.makedirs(chemin, mode=0o700, exist_ok=True)
            with open(os.path.join(chemin, '.credentials.json'), 'w',
                      encoding='utf-8'):
                pass
            comptes.append(accounts.Profile(harness='claude', name=nom,
                                            path=chemin,
                                            check_credentials=False))
        items = comptes
        with mock.patch('ameesh.account_turn.accounts.profiles',
                        return_value=items), \
                mock.patch('ameesh.account_turn.for_turn',
                           return_value=items[1]), \
                mock.patch('ameesh.account_turn.accounts.session_portable',
                           return_value=False), \
                mock.patch.object(worker, 'current_session',
                                  return_value='sess-1'), \
                mock.patch('ameesh.account_turn.rotate',
                           return_value=False) as rotate:
            # Fenêtre ouverte : aucun tour, aucune rotation.
            self.assertIsNone(worker.pick())
            rotate.assert_not_called()
            # Seul le courrier de sonde est servi, toujours sans rotation.
            probe = self.probe()
            spec = worker.pick()
            self.assertEqual(spec['ids'], [probe])
            rotate.assert_not_called()
            # Témoin de la bascule en attente : hors fenêtre, elle est due.
            self.open_claims()
            self.assertIsNone(worker.pick())
            rotate.assert_called_once()
        self.assertIn(ordinary, self.unread_ids())

    def accounts(self):
        comptes = []
        for nom in ('primaire', 'secondaire'):
            chemin = os.path.join(self.tmp, 'compte-' + nom)
            os.makedirs(chemin, mode=0o700, exist_ok=True)
            with open(os.path.join(chemin, '.credentials.json'), 'w',
                      encoding='utf-8'):
                pass
            comptes.append(accounts.Profile(harness='claude', name=nom,
                                            path=chemin,
                                            check_credentials=False))
        return comptes

    @contextlib.contextmanager
    def pending_switch(self, worker, *, turn_account='secondaire'):
        """La session `sess-1` de la persona vit sous `primaire` ; son
        stockage connaît l'id, celui de `secondaire` ne le connaît pas. Le
        tour part sous `turn_account` (#8552, bascule non portable)."""
        comptes = self.accounts()
        primaire = comptes[0]
        registry.set_session(self.db, PROBE, 'sess-1', 'primaire',
                             harness='claude', cwd=worker.agent['cwd'])
        worker.write_session_file('sess-1')
        worker.agent = registry.get(self.db, PROBE)
        dossier = os.path.join(reprise.session_root('claude', primaire.home()),
                               'probe')
        os.makedirs(dossier, exist_ok=True)
        with open(os.path.join(dossier, 'sess-1.jsonl'), 'w',
                  encoding='utf-8') as fh:
            fh.write('{}\n')
        env = {
            'AMEESH_BIN_DIR': FAKEBIN,
            'AMEESH_TEST_LOG': self.turns_log,
            # le stockage est ici réel : c'est lui qui ferait écarter la
            # session si le tour de sonde reprenait l'id sous `secondaire`
            'AMEESH_SESSION_STORE_CHECK': '1',
            'AMEESH_TEST_NEW_SESSION': 'sess-sonde',
        }
        tour = {c.name: c for c in comptes}[turn_account]
        with mock.patch('ameesh.account_turn.accounts.profiles',
                        return_value=comptes), \
                mock.patch('ameesh.account_turn.for_turn', return_value=tour), \
                mock.patch('ameesh.account_turn.accounts.session_portable',
                           return_value=False), \
                mock.patch.dict(os.environ, env, clear=False):
            yield comptes

    def assert_session_kept(self, worker):
        self.assertNotIn('--resume', self.turns()[-1]['argv'])
        self.assertEqual(registry.get(self.db, PROBE)['session_id'], 'sess-1')
        self.assertEqual(registry.get(self.db, PROBE)['session_account'],
                         'primaire')
        self.assertEqual(worker.read_session_file(), 'sess-1')

    def test_the_probe_turn_keeps_the_session_a_pending_switch_must_rotate(self):
        # B auditeur (#8552) : le tour de sonde ne doit pas partir sous le
        # nouveau compte en reprenant un id inconnu de son stockage — L224
        # l'écarterait, puis `continuity` n'aurait plus de session à tourner.
        # Témoin qui exécute réellement le tour : aucun `--resume`, session
        # et fichier intacts, et la bascule appelée une fois les prises
        # rouvertes.
        ordinary = self.ordinary()
        self.returning()
        _runner, worker = self.worker()
        comptes = []
        for nom in ('primaire', 'secondaire'):
            chemin = os.path.join(self.tmp, 'compte-' + nom)
            os.makedirs(chemin, mode=0o700, exist_ok=True)
            with open(os.path.join(chemin, '.credentials.json'), 'w',
                      encoding='utf-8'):
                pass
            comptes.append(accounts.Profile(harness='claude', name=nom,
                                            path=chemin,
                                            check_credentials=False))
        primaire, secondaire = comptes
        # La session de la persona vit sous `primaire` ; son stockage connaît
        # l'id, celui du compte du tour ne le connaît pas. Session ancienne
        # sans `session_account` au registre (B cx2) : seul le dernier
        # marqueur du flux la rattache à `primaire`.
        registry.set_session(self.db, PROBE, 'sess-1', 'primaire',
                             harness='claude', cwd=worker.agent['cwd'])
        registry.set_session_account(self.db, PROBE, None)
        worker.write_session_file('sess-1')
        worker.agent = registry.get(self.db, PROBE)
        with open(os.path.join(worker.state_dir, 'events.jsonl'), 'a',
                  encoding='utf-8') as fh:
            fh.write(json.dumps({
                'type': cost.ACCOUNT_MARKER, 'harness': 'claude',
                'account': 'primaire', 'ts': 1.0, 'agent': PROBE}) + '\n')
        dossier = os.path.join(reprise.session_root('claude', primaire.home()),
                               'probe')
        os.makedirs(dossier, exist_ok=True)
        with open(os.path.join(dossier, 'sess-1.jsonl'), 'w',
                  encoding='utf-8') as fh:
            fh.write('{}\n')
        probe = self.probe()
        env = {
            'AMEESH_BIN_DIR': FAKEBIN,
            'AMEESH_TEST_LOG': self.turns_log,
            # le stockage est ici réel : c'est lui qui ferait écarter la
            # session si le tour de sonde reprenait l'id sous `secondaire`
            'AMEESH_SESSION_STORE_CHECK': '1',
            'AMEESH_TEST_NEW_SESSION': 'sess-sonde',
        }
        with mock.patch('ameesh.account_turn.accounts.profiles',
                        return_value=comptes), \
                mock.patch('ameesh.account_turn.for_turn',
                           return_value=secondaire), \
                mock.patch('ameesh.account_turn.accounts.session_portable',
                           return_value=False), \
                mock.patch.dict(os.environ, env, clear=False):
            spec = worker.pick()
            self.assertEqual(spec['ids'], [probe])
            self.assertTrue(spec.get('probe_window'))
            # #10086 : témoin du repli (cible en erreur, exécuteur médié…) —
            # le tour de sonde part alors au harnais, sans `--resume`.
            spec = dict(spec, executor_ack=False)
            self.assertTrue(worker.run_turn(spec))
            self.assertNotIn('--resume', self.turns()[-1]['argv'])
            # La session de la persona et son fichier n'ont pas bougé.
            ligne = registry.get(self.db, PROBE)
            self.assertEqual(ligne['session_id'], 'sess-1')
            self.assertFalse(ligne['session_account'])
            self.assertEqual(worker.read_session_file(), 'sess-1')
            # Le marqueur du tour de sonde est durablement exclu du compte de
            # la session : un worker redémarré (cache perdu) relit `primaire`,
            # pas le compte du tour, et la bascule reste due.
            with open(os.path.join(worker.state_dir, 'events.jsonl'),
                      encoding='utf-8') as fh:
                marqueurs = [json.loads(ligne) for ligne in fh
                             if cost.ACCOUNT_MARKER in ligne]
            self.assertEqual(marqueurs[-1]['account'], 'secondaire')
            self.assertTrue(marqueurs[-1].get('sessionless'))
            self.assertEqual(marqueurs[-1].get('session_account'), 'primaire')
            # Témoin du redémarrage : worker neuf, sans le cache
            # `_compte_session`, le compte d'origine se relit du flux.
            rene = SimpleNamespace(cfg=self.cfg, name=PROBE,
                                   agent=registry.get(self.db, PROBE))
            self.assertEqual(account_turn._session_account(rene), 'primaire')
            # Il y survit même quand une rotation du flux ne reprend que le
            # dernier marqueur de compte (celui de la sonde) : l'origine est
            # portée par ce marqueur, pas seulement par le précédent.
            self.assertIsNotNone(events_rotation.rotate(
                os.path.join(worker.state_dir, 'events.jsonl'), 1))
            redemarre = SimpleNamespace(cfg=self.cfg, name=PROBE,
                                        agent=registry.get(self.db, PROBE))
            self.assertEqual(account_turn._session_account(redemarre), 'primaire')
            # Après l'accusé, la bascule reste due et tourne avec son résumé.
            self.open_claims()
            with mock.patch('ameesh.account_turn.rotate',
                            return_value=False) as rotate:
                self.assertIsNone(worker.pick())
                rotate.assert_called_once()
        self.assertIn(ordinary, self.unread_ids())

    def test_the_probe_turn_trusts_its_mark_when_the_window_closes(self):
        # #9572 : l'accusé ou la réouverture des prises tombe entre `_pick`
        # et le tour. Relire la fenêtre ferait reprendre `sess-1` sous
        # `secondaire`, que L224 écarterait avec le résumé de rotation.
        self.returning()
        _runner, worker = self.worker()
        probe = self.probe()
        with self.pending_switch(worker):
            spec = worker.pick()
            self.assertEqual(spec['ids'], [probe])
            self.open_claims()
            # #10086 : repli (cible en erreur) — le harnais sert la sonde.
            spec = dict(spec, executor_ack=False)
            self.assertTrue(worker.run_turn(spec))
            self.assert_session_kept(worker)

    def test_the_ephemeral_probe_turn_does_not_count_in_the_session(self):
        # #9572 : le tour sans session n'est pas un tour de `sess-1` : ni
        # compteurs de rotation, ni mesure de contexte remplacée.
        self.returning()
        _runner, worker = self.worker()
        self.probe()
        with self.pending_switch(worker):
            spec = dict(worker.pick(), executor_ack=False)  # #10086 : repli harnais
            worker.session_turns, worker.session_tokens = 4, 12345.0
            worker.last_turn_seconds = 42.0
            worker.last_turn_context = 90000
            worker.last_turn_context_session = 'sess-1'
            self.assertTrue(worker.run_turn(spec))
            self.assert_session_kept(worker)
        self.assertEqual((worker.session_turns, worker.session_tokens,
                          worker.last_turn_seconds), (4, 12345.0, 42.0))
        self.assertEqual((worker.last_turn_context,
                          worker.last_turn_context_session),
                         (90000, 'sess-1'))
        self.assertFalse(worker._probe_sessionless)
        # La garde de l'exécuteur relancé porte la même mesure.
        from ameesh.runner import LAST_CONTEXT_STATE
        self.assertEqual(worker._state_read(LAST_CONTEXT_STATE), '90000 sess-1')

    def test_a_pending_harness_switch_keeps_the_session_too(self):
        # #9572 (témoin harnais) : même compte, mais la session a tourné sous
        # un autre harnais — le tour de sonde part sans elle, et le harnais
        # noté de la session reste celui à résumer après l'accusé.
        self.returning()
        _runner, worker = self.worker()
        self.probe()
        with self.pending_switch(worker, turn_account='primaire'):
            worker._state_note('session_harness', 'codex')
            spec = worker.pick()
            self.assertTrue(spec.get('probe_window'))
            # #10086 : repli harnais (compte/harnais en bascule).
            spec = dict(spec, executor_ack=False)
            self.assertTrue(worker.run_turn(spec))
            self.assert_session_kept(worker)
        self.assertEqual(worker._state_read('session_harness'), 'codex')

    def test_the_read_is_the_named_probe_not_the_whole_host(self):
        self.returning()
        _runner, worker = self.worker()
        other_runner = Runner(dataclasses.replace(self.cfg, host=HOST),
                              self.db, once=True)
        other = AgentWorker(other_runner,
                            registry.get(self.db, 'burst-other'),
                            {'lease_epoch': 1})
        self.addCleanup(other.watchdog_stop.set)
        self.assertTrue(worker.probe_return_window())
        self.assertFalse(other.probe_return_window())
        self.open_claims()
        self.assertFalse(worker.probe_return_window())

    def test_a_suite_turn_waits_until_claims_reopen(self):
        # Aucun courrier : même une suite après plafond ne doit pas ouvrir un
        # tour avant l'accusé du retour.
        self.returning()
        _runner, worker = self.worker()
        worker.suite = 'plafond de tours atteint'
        self.assertIsNone(worker.pick())
        self.assertEqual(worker.suite, 'plafond de tours atteint')
        self.open_claims()
        spec = worker.pick()
        self.assertIsNotNone(spec)
        self.assertEqual(spec['kind'], 'suite')


class ReturnWitnessTest(ProbeMailBase):
    """AG3 du 29/11 : le courrier actif arrive avant le nonce, le retour passe."""

    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(self.cfg, idle_after_s=1800)
        self.q = Queue(self.db)
        self.provider = mock.Mock()
        self.provider.state.return_value = 'running'
        operations = mock.Mock()
        operations.listing.return_value = []
        operations.open_lots_activity.return_value = []
        hosts = mock.Mock()
        hosts.holds.return_value = []
        self.store = SimpleNamespace(
            host_lifecycle=storage.of(self.db).host_lifecycle,
            events=storage.of(self.db).events,
            operations=operations, hosts=hosts)
        played = []
        self.played = played

        def health(argv, timeout, pending=False):
            if argv == ['/health']:
                # La commande de santé réelle attend le reçu d'un tour.
                return True if played else 'pending'
            return True

        self.health = health
        control = self.q.control(HOST)
        self.q.request(HOST, control['generation'], control['release_epoch'],
                       'busy')
        self.q.observe(HOST, 'running', 90)
        self.db.execute("UPDATE vm_adapter_observations SET "
                        "on_since=clock_timestamp()-interval '2 hours',"
                        "off_since=clock_timestamp()-interval '2 hours'")

    def tick(self):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store), \
                FRESH:
            return vm.tick_host(self.cfg, self.db, policy(), HOST, self.provider,
                                probe=self.health,
                                evidence=lambda *a, **k: {})

    def control(self):
        control = self.q.control(HOST)
        return control['mode'], control['claims_open'], self.q.return_probe(HOST)

    def test_an_active_mail_before_the_nonce_does_not_fail_the_return(self):
        # 14:28Z : la relance ordinaire, cause du réveil, est déjà là.
        ordinary = self.ordinary()
        # 14:30Z : l'adaptateur admet la sonde du retour.
        self.assertEqual(self.tick(), 'probe admitted')
        self.assertEqual(self.control(), ('returning', False, PROBE))
        _runner, worker = self.worker()
        # Le runner ne tient pas de tour sur le courrier ordinaire arrivé avant
        # le nonce : il reste en attente jusqu'à la réouverture des prises.
        self.assertIsNone(worker.pick())
        # 14:36:53Z : le nonce de santé est déposé.
        probe = self.probe()
        spec = worker.pick()
        self.assertEqual(spec['ids'], [probe])
        # Le tour de sonde : bail, remise du seul courrier de sonde, accusé.
        self.assertTrue(registry.begin_turn(self.db, PROBE, worker.runner.runner_id,
                                            worker.epoch, 'health probe'))
        jeton = mail.new_token()
        rows = mail.reserve(self.db, PROBE, worker.runner.runner_id, worker.epoch,
                            jeton, ids=spec['ids'], porteur='consigne',
                            ttl_seconds=300, turn_id='turn-8552')
        self.assertEqual([int(row['id']) for row in rows], [probe])
        mail.deliver(self.db, PROBE, worker.runner.runner_id, worker.epoch, jeton,
                     [probe])
        mail.send(self.db, PROBE, PROBE, 'VM-PROBE-ACK ' + NONCE, host=HOST,
                  payload={'ack': True}, thread=False)
        self.played.append(True)
        # Le retour atteint `ready` (preuve de santé et réconciliation) alors
        # que le courrier ordinaire attend encore : il reste non lu jusqu'à la
        # réouverture des prises.
        self.assertEqual(self.tick(), 'ready')
        busy = self.db.query(
            "SELECT status,result FROM vm_adapter_requests WHERE host=%s "
            "AND state='busy' ORDER BY generation DESC LIMIT 1", (HOST,))[0]
        self.assertEqual((busy['status'], busy['result']),
                         ('done', 'healthy and reconciled'))
        self.assertEqual(self.control(), ('returning', False, PROBE))
        self.assertIn(ordinary, self.unread_ids())


class ReturnProbeContractTest(unittest.TestCase):
    """Fenêtre et lecture exacte servies au runner médié (contrats 1.18/1.19)."""

    def test_the_mediated_contract_serves_the_return_probe_read(self):
        op = C.load().get('host_lifecycle.return_probe')
        self.assertFalse(op.write)
        self.assertEqual(op.transport, 'op')
        self.assertIsNone(op.agent_param)
        self.assertEqual(op.forced, {'host': 'executor_host'})
        self.assertEqual(set(op.scope), {'H'})
        self.assertEqual(op.result, {'type': ['string', 'null']})

    def test_the_mediated_contract_serves_the_exact_probe_read(self):
        op = C.load().get('mailbox.unread_probe')
        self.assertFalse(op.write)
        self.assertEqual(op.transport, 'op')
        self.assertEqual(op.agent_param, 'recipient')
        self.assertEqual(set(op.scope), {'A'})
        self.assertEqual({p.name for p in op.params},
                         {'recipient', 'limit', 'since'})
        self.assertEqual(op.result, {'type': 'array',
                                     'items': {'type': 'object'}})


class MediatedProbeTest(unittest.TestCase):
    """Témoin médié : fenêtre, lecture exacte et choix du tour par le contrat."""

    def worker(self, value):
        transport = exec_fake.GoldenTransport()
        transport.responder.script['host_lifecycle.return_probe'] = value
        worker = object.__new__(AgentWorker)
        threading.Thread.__init__(worker, name=PROBE)
        worker.db = exec_fake.make_db(transport)
        worker.runner = SimpleNamespace(host=HOST, mediated=True)
        return worker, transport

    def picking_worker(self):
        """Un worker médié réduit au choix du tour (aucune base réelle)."""
        worker, transport = self.worker(PROBE)
        worker.runner = SimpleNamespace(
            host=HOST, mediated=True, gate_holds=lambda: False,
            host_pressure=lambda: None,
            pressure_holds_turn=lambda *args: False)
        worker._session_en_attente = None
        worker._attach_pending = lambda: False
        worker.maybe_relocate = lambda spec: False
        worker.budget_ok = lambda: True
        worker.host_ready = lambda: True
        worker.workdir_ready = lambda: True
        worker.auth_ready = lambda: True
        worker.credits_ready = lambda: True
        worker._conversation_move_open = lambda: False
        worker._courrier_spec = lambda kind, messages: {
            'kind': kind, 'ids': [int(m['id']) for m in messages]}
        worker.turn_lot = lambda spec: None
        worker._lot_workdir_blocked = lambda lot: False
        worker._reservation_fits = lambda lot: True
        worker._credits_claim = lambda: True
        transport.responder.script['agents.get'] = {
            'name': PROBE, 'harness': 'claude', 'status': 'idle'}
        transport.responder.script['agents.resolve_name'] = PROBE
        return worker, transport

    def test_the_mediated_runner_reads_the_probe_window(self):
        worker, transport = self.worker(PROBE)
        self.assertTrue(worker.probe_return_window())
        self.assertEqual(transport.ops()[-1], 'host_lifecycle.return_probe')
        self.assertEqual(transport.calls[-1][1]['args'], [HOST])

    def test_another_agent_and_an_open_return_are_not_the_window(self):
        worker, _transport = self.worker('burst-other')
        self.assertFalse(worker.probe_return_window())
        worker, _transport = self.worker(None)
        self.assertFalse(worker.probe_return_window())

    def test_an_old_server_does_not_make_the_worker_conclude(self):
        worker, _transport = self.worker(
            C.NotSupportedRemotely('old server'))
        with mock.patch('ameesh.runner.log_async') as journal:
            self.assertFalse(worker.probe_return_window())
            self.assertFalse(worker.probe_return_window())
        journal.assert_called_once()
        self.assertIn('old executor server', journal.call_args.args[0])

    def test_a_mediated_runner_uses_the_exact_probe_read(self):
        transport = exec_fake.GoldenTransport()
        transport.responder.script['agents.resolve_name'] = PROBE
        transport.responder.script['mailbox.unread_probe'] = [
            {'id': 2, 'payload': probe_payload()},
        ]
        rows = mail.unread_probe(exec_fake.make_db(transport), PROBE)
        self.assertEqual([int(row['id']) for row in rows], [2])
        self.assertEqual(transport.ops()[-1], 'mailbox.unread_probe')

    def test_pick_serves_only_the_probe_despite_waiting_priority_mail(self):
        # Courrier prioritaire déjà déposé (le cas du 29/11) : la garde de
        # fenêtre passe par le contrat et ne lit jamais le courrier ordinaire.
        worker, transport = self.picking_worker()
        transport.responder.script['mailbox.unread_probe'] = []
        transport.responder.script['mailbox.unread_priority'] = [
            {'id': 1, 'body': 'relance du pilote',
             'payload': {'priority': True}}]
        self.assertIsNone(worker.pick())
        self.assertNotIn('mailbox.unread_priority', transport.ops())
        # Le nonce est déposé : seul son courrier ouvre le tour.
        transport.responder.script['mailbox.unread_probe'] = [
            {'id': 2, 'body': 'VM return health probe',
             'payload': probe_payload()}]
        spec = worker.pick()
        self.assertEqual(spec['ids'], [2])
        self.assertEqual(spec['kind'], 'mail')
        self.assertNotIn('mailbox.unread_priority', transport.ops())

    def test_an_old_server_falls_back_to_the_active_page(self):
        transport = exec_fake.GoldenTransport()
        transport.responder.script['agents.resolve_name'] = PROBE
        transport.responder.script['mailbox.unread_probe'] = (
            C.NotSupportedRemotely('old server'))
        transport.responder.script['mailbox.unread_priority'] = [
            {'id': 1, 'payload': {'ordinary': True}},
            {'id': 2, 'payload': probe_payload()},
        ]
        rows = mail.unread_probe(exec_fake.make_db(transport), PROBE)
        self.assertEqual([int(row['id']) for row in rows], [2])
        self.assertEqual(transport.ops()[-2:],
                         ['mailbox.unread_probe', 'mailbox.unread_priority'])


if __name__ == '__main__':
    unittest.main()

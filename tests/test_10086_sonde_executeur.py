# SPDX-License-Identifier: AGPL-3.0-only
"""#10086 : les sondes de santé se soldent sans tour de modèle.

La sonde du retour VM (#6298) et la sonde staging (#1155) n'ont qu'un accusé
à demander. L'exécuteur le dépose lui-même : message remis, accusé de la
persona sur son hôte, ressource de tour terminée, `last_turn_ts` à jour, aucun
`last_error`. Les faits que vérifient `vm_probe_receipt` et
`sante-courrier.py` restent donc exactement ceux d'avant — sans lancer de
harnais, donc sans coût de modèle.

Un lot mixte (sonde + courrier ordinaire), un exécuteur médié ou une cible en
erreur gardent le tour de modèle : l'accusé automatique ne masque jamais un
message qu'il faudrait lire.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest import mock

from tests.support import FAKEBIN, PgTestCase
from ameesh import db as db_mod
from ameesh import mail, registry, storage
from ameesh.runner import AgentWorker, Runner

HOST = 'sondes'
PROBE = 'sondes-probe'
NONCE = 'b' * 32
JETON = 'sonde-staging-abcdef123456'


def probe_body(nonce=NONCE):
    return ('VM return health probe. Acknowledge this nonce with agent-mail '
            'send %s --ack "VM-PROBE-ACK %s" then end this turn. No other '
            'work is requested.' % (PROBE, nonce))


def probe_payload(nonce=NONCE):
    return {'vm_probe': {'host': HOST, 'probe_agent': PROBE, 'generation': 1,
                         'release_epoch': 1, 'nonce': nonce},
            'idempotency_key': 'vm-probe-' + nonce}


def staging_body(jeton=JETON, nom=PROBE):
    return ('Sonde de sante staging (#1155), hote %s, commit abcdef123.\n'
            'Message automatique du systeme : il verifie qu\'un tour reel '
            's\'execute sur cet\nhote, outils compris. Seule action attendue : '
            'lance exactement la commande\nci-dessous (accuse sans reveil, a '
            'toi-meme), puis termine ton tour sans rien\nfaire d\'autre :\n\n'
            'agent-mail send %s --ack %s\n' % (HOST, nom, jeton))


class SondeExecuteurTest(PgTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.test_6298_vm_probe import install_for_native_test
        install_for_native_test(cls)

    def setUp(self):
        super().setUp()
        self.db.execute('DELETE FROM host_lifecycle')
        self.db.execute(
            "INSERT INTO host_lifecycle(host,mode,actor,claims_open,"
            "release_state,hook_state) VALUES (%s,'draining','tester',"
            "false,'draining','draining')", (HOST,))
        cwd = os.path.join(self.tmp, 'work', PROBE)
        os.makedirs(cwd, exist_ok=True)
        registry.upsert(self.db, PROBE, harness='claude', host=HOST, cwd=cwd,
                        chantier='ameesh')

    def returning(self):
        self.db.execute("UPDATE host_lifecycle SET mode='returning',"
                        "return_probe=%s WHERE host=%s", (PROBE, HOST))

    def worker(self):
        cfg = dataclasses.replace(self.cfg, host=HOST)
        runner = Runner(cfg, self.db, once=True)
        runner.mail_batch = 0.0
        runner.event_coalesce = 0.0
        lease = registry.claim(self.db, PROBE, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, PROBE), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return runner, worker

    def vm_probe(self):
        self.db.execute(
            "INSERT INTO agent_mailbox(sender,recipient,body,host,kind,payload,"
            "created_at) VALUES ('vm-adapter',%s,%s,%s,'request',%s::jsonb,"
            "clock_timestamp())",
            (PROBE, probe_body(), HOST, json.dumps(probe_payload())))
        return int(self.db.query(
            "SELECT max(id) AS id FROM agent_mailbox WHERE sender='vm-adapter' "
            "AND recipient=%s", (PROBE,))[0]['id'])

    def staging_probe(self, *, payload=True):
        charge = {"staging": {"hote": HOST, "sha": 'abcdef123',
                              "destinataire_hote": HOST}}
        if payload:
            charge["sonde_staging"] = {"jeton": JETON}
        message = mail.send(self.db, 'ameesh', PROBE, staging_body(),
                            host=HOST, kind='event', payload=charge)
        return int(message)

    def turns(self):
        if not os.path.exists(self.turns_log):
            return []
        with open(self.turns_log, encoding='utf-8') as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def facts(self, probe, spec, attendu):
        ligne = self.db.query(
            "SELECT delivered_at IS NOT NULL AS delivered,"
            " extract(epoch from delivered_at) AS ts,"
            " meta->'consigne'->>'turn' AS turn"
            " FROM agent_mailbox WHERE id=%s", (probe,))[0]
        self.assertTrue(ligne['delivered'])
        turn_id = ligne['turn']
        if spec.get('turn_id'):
            self.assertEqual(turn_id, spec['turn_id'])
        ack = self.db.query(
            "SELECT host, body, payload FROM agent_mailbox "
            "WHERE sender=%s AND recipient=%s AND payload @> "
            "'{\"ack\":true}'::jsonb"
            " AND created_at >= (SELECT delivered_at FROM agent_mailbox WHERE id=%s)"
            " ORDER BY id DESC LIMIT 1", (PROBE, PROBE, probe))[0]
        self.assertIn(attendu, ack['body'])
        self.assertTrue(ack['payload']['executeur'])
        self.assertEqual(ack['host'], HOST)
        ressource = self.db.query(
            "SELECT agent, host, status, ended_at, pgid FROM turn_resources "
            "WHERE turn_id=%s", (turn_id,))[0]
        self.assertEqual((ressource['agent'], ressource['host']),
                         (PROBE, HOST))
        self.assertEqual(ressource['status'], 'done')
        self.assertIsNotNone(ressource['ended_at'])
        self.assertIsNone(ressource['pgid'])
        etat = registry.get(self.db, PROBE)
        self.assertEqual(etat['status'], 'idle')
        self.assertIsNone(etat['last_error'])
        self.assertGreaterEqual(float(etat['last_turn_ts']), float(ligne['ts']))
        self.assertEqual(self.turns(), [])
        # #10647 : l'accusé de sonde est un tour inscrit au grand livre, à
        # coût nul explicite (aucun modèle appelé), relié à sa ressource et
        # à ses messages servis.
        ledger = self.db.query(
            "SELECT harness, turn, model, session, usd::float8 AS usd,"
            " input_tokens, cached_input_tokens, output_tokens,"
            " inputs @> %s::jsonb AS linked, spend_key"
            " FROM turn_costs WHERE turn_id=%s",
            (json.dumps([str(probe)]), turn_id))
        self.assertEqual(len(ledger), 1)
        trace = ledger[0]
        self.assertEqual((trace['harness'], trace['turn']),
                         ('claude', 'sonde-executeur'))
        self.assertIsNone(trace['model'])
        self.assertIsNone(trace['session'])
        self.assertEqual(float(trace['usd']), 0.0)
        self.assertEqual((int(trace['input_tokens']),
                          int(trace['cached_input_tokens']),
                          int(trace['output_tokens'])), (0, 0, 0))
        self.assertTrue(trace['linked'])
        self.assertTrue(trace['spend_key'])
        return ack

    def test_the_vm_return_probe_is_acknowledged_without_a_harness_turn(self):
        self.returning()
        probe = self.vm_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertEqual(spec['ids'], [probe])
        self.assertTrue(spec.get('probe_window'))
        self.assertTrue(spec.get('executor_ack'))
        self.assertTrue(worker.run_turn(spec))
        self.facts(probe, spec, 'VM-PROBE-ACK ' + NONCE)
        # La sonde n'est plus non remise ; l'accusé passif attend un tour
        # ordinaire, sans en ouvrir un.
        non_lus = [int(row['id']) for row in mail.unread(self.db, PROBE)]
        self.assertNotIn(probe, non_lus)
        self.assertEqual(runner.turns, 0)

    def test_the_executor_ack_is_accepted_by_vm_probe_receipt(self):
        # Contrat réel du retour VM (#6298) : l'accusé déposé par l'exécuteur
        # doit être daté après la remise pour que vm_probe_receipt le voie.
        self.returning()
        self.db.execute(
            "UPDATE host_lifecycle SET generation=1, release_epoch=1"
            " WHERE host=%s", (HOST,))
        self.db.execute(
            "INSERT INTO vm_adapter_requests(host,generation,release_epoch,"
            "state,status,result,updated_at) VALUES (%s,1,1,'busy','pending',"
            "'probe admitted',clock_timestamp()-interval '1 second')", (HOST,))
        probe = self.vm_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertEqual(spec['ids'], [probe])
        self.assertTrue(worker.run_turn(spec))
        turn_id = self.db.query(
            "SELECT meta->'consigne'->>'turn' AS turn FROM agent_mailbox"
            " WHERE id=%s", (probe,))[0]['turn']
        recu = self.db.query(
            "SELECT delivered, turn_id, acknowledged FROM vm_probe_receipt("
            "%s,%s,1,1,%s,%s)", (HOST, PROBE, NONCE, probe))[0]
        self.assertEqual(
            (recu['delivered'], recu['turn_id'], recu['acknowledged']),
            (True, turn_id, True))
        self.assertEqual(runner.turns, 0)

    def normal_host(self):
        # Pas de cycle de vie fermé : le runner réclame normalement la cible.
        self.db.execute("DELETE FROM host_lifecycle")

    def test_the_probe_turn_does_not_rotate_the_lot_session(self):
        self.normal_host()
        self.staging_probe()
        _runner, worker = self.worker()
        with mock.patch.object(worker, 'rotate_for_lot',
                               side_effect=AssertionError('rotated')):
            spec = worker._pick_for_turn()
        self.assertTrue(spec.get('executor_ack'))

    def test_the_staging_probe_is_acknowledged_without_a_harness_turn(self):
        self.normal_host()
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertEqual(spec['ids'], [probe])
        self.assertTrue(spec.get('executor_ack'))
        self.assertTrue(worker.run_turn(spec))
        ack = self.facts(probe, spec, JETON)
        self.assertTrue(ack['payload']['executeur'])
        self.assertEqual(runner.turns, 0)

    def test_an_old_staging_probe_is_recognized_by_its_body(self):
        self.normal_host()
        probe = self.staging_probe(payload=False)
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertTrue(spec.get('executor_ack'))
        self.assertTrue(worker.run_turn(spec))
        self.facts(probe, spec, JETON)
        self.assertEqual(runner.turns, 0)

    def test_the_probe_ledger_trace_is_idempotent_and_not_a_model_turn(self):
        self.normal_host()
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertTrue(worker.run_turn(spec))
        self.facts(probe, spec, JETON)
        turn_id = self.db.query(
            "SELECT meta->'consigne'->>'turn' AS turn FROM agent_mailbox"
            " WHERE id=%s", (probe,))[0]['turn']
        # Rejouer l'écriture du même tour (même clé) ne duplique pas la ligne.
        self.assertTrue(worker._compta_sonde(spec, turn_id, spec['ids']))
        lignes = self.db.query(
            "SELECT count(*) AS n FROM turn_costs WHERE turn_id=%s",
            (turn_id,))[0]
        self.assertEqual(int(lignes['n']), 1)
        # La ligne d'accusé (0/0, sans modèle) n'est pas un tour de modèle :
        # elle ne fausse ni la surveillance des tours, ni la série 0/0, ni le
        # harnais relu autour d'un gel.
        book = storage.of(self.db).turn_costs
        self.assertEqual(book.count_since(PROBE, 0.0), 0)
        self.assertEqual(book.last_turns([PROBE], count=2), [])
        self.assertIsNone(book.last_before(PROBE, 9e9))
        self.assertIsNone(book.first_after(PROBE, 0.0))

    def _pending_probe(self, probe):
        row = self.db.query(
            "SELECT delivered_at IS NULL AS pending, status,"
            " coalesce((meta->>'deja_consigne')::boolean, false) AS deja,"
            " meta->'consigne' IS NOT NULL AS reserved"
            " FROM agent_mailbox WHERE id=%s", (probe,))[0]
        ack = self.db.query(
            "SELECT count(*) AS n FROM agent_mailbox WHERE sender=%s"
            " AND recipient=%s AND payload @> '{\"executeur\":true}'::jsonb",
            (PROBE, PROBE))[0]
        return row, int(ack['n'])

    def test_a_ledger_failure_leaves_the_probe_for_a_later_turn(self):
        self.normal_host()
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        # Panne transitoire du registre au moment d'écrire la ligne de coût :
        # la transaction annule aussi la remise, la sonde n'est pas perdue.
        with mock.patch(
                'ameesh.storage.postgres.costs.TurnCosts.insert',
                side_effect=db_mod.DbError('registre indisponible')):
            self.assertFalse(worker.run_turn(spec))
        row, ack = self._pending_probe(probe)
        self.assertTrue(row['pending'])
        self.assertEqual(row['status'], 'pending')
        self.assertFalse(row['reserved'])
        self.assertEqual(ack, 0)
        rows = self.db.query(
            "SELECT count(*) AS n FROM turn_resources WHERE agent=%s"
            " AND ended_at IS NOT NULL", (PROBE,))[0]
        self.assertEqual(int(rows['n']), 1)
        self.assertEqual(runner.turns, 0)
        # Le tour suivant reprend la sonde et la solde normalement.
        spec2 = worker.pick()
        self.assertEqual(spec2['ids'], [probe])
        self.assertTrue(spec2.get('executor_ack'))
        self.assertTrue(worker.run_turn(spec2))
        self.facts(probe, spec2, JETON)
        self.assertEqual(runner.turns, 0)

    def test_an_acknowledgement_failure_requeues_the_probe(self):
        self.normal_host()
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        # L'accusé est déposé dans la même transaction que la remise et la
        # trace : une panne du dépôt annule tout, la sonde reste en attente
        # intacte et le tour suivant la solde normalement.
        with mock.patch.object(mail, 'send', side_effect=db_mod.DbError('panne')):
            self.assertFalse(worker.run_turn(spec))
        row, ack = self._pending_probe(probe)
        self.assertTrue(row['pending'])
        self.assertEqual(row['status'], 'pending')
        self.assertFalse(row['deja'])
        self.assertFalse(row['reserved'])
        self.assertEqual(ack, 0)
        ledger = self.db.query(
            "SELECT count(*) AS n FROM turn_costs WHERE agent=%s"
            " AND turn=%s", (PROBE, 'sonde-executeur'))[0]
        self.assertEqual(int(ledger['n']), 0)
        spec2 = worker.pick()
        self.assertEqual(spec2['ids'], [probe])
        self.assertTrue(worker.run_turn(spec2))
        self.facts(probe, spec2, JETON)
        self.assertEqual(runner.turns, 0)

    def test_a_refused_acknowledgement_keeps_the_probe_pending(self):
        self.normal_host()
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        # Un refus de dépôt (ValueError) après la remise : même transaction,
        # même annulation, aucune sonde livrée sans accusé ni trace.
        with mock.patch.object(mail, 'send',
                               side_effect=ValueError('idempotency key reused')):
            self.assertFalse(worker.run_turn(spec))
        row, ack = self._pending_probe(probe)
        self.assertTrue(row['pending'])
        self.assertEqual(row['status'], 'pending')
        self.assertFalse(row['deja'])
        self.assertFalse(row['reserved'])
        self.assertEqual(ack, 0)
        ledger = self.db.query(
            "SELECT count(*) AS n FROM turn_costs WHERE agent=%s"
            " AND turn=%s", (PROBE, 'sonde-executeur'))[0]
        self.assertEqual(int(ledger['n']), 0)
        spec2 = worker.pick()
        self.assertEqual(spec2['ids'], [probe])
        self.assertTrue(worker.run_turn(spec2))
        self.facts(probe, spec2, JETON)
        self.assertEqual(runner.turns, 0)

    def test_a_blocked_target_keeps_the_model_turn(self):
        self.normal_host()
        self.staging_probe()
        _runner, worker = self.worker()
        spec = dict(worker.pick(), turn_id='turn-10086-test')
        self.db.execute("UPDATE agent_registry SET status='blocked',"
                        " last_error='boom' WHERE name=%s", (PROBE,))
        self.assertFalse(worker._sonde_sans_tour(spec))

    def test_a_probe_is_settled_before_ordinary_mail(self):
        # #10911 : la sonde mêlée à du courrier ordinaire est soldée seule,
        # par l'exécuteur, avant lui ; le courrier passe au tour suivant par
        # le modèle (avant : un seul tour de modèle servait les deux, et la
        # sonde attendait la fin de ce tour).
        self.normal_host()
        ordinary = int(mail.send(self.db, 'dev1', PROBE,
                                 'relance du pilote sur le lot 10086', host=HOST))
        probe = self.staging_probe()
        runner, worker = self.worker()
        spec = worker.pick()
        self.assertTrue(spec.get('executor_ack'))
        self.assertEqual(spec['ids'], [probe])
        self.assertTrue(worker.run_turn(spec))
        self.facts(probe, spec, JETON)
        self.assertEqual(runner.turns, 0)
        non_lus = [int(row['id']) for row in mail.unread(self.db, PROBE)]
        self.assertIn(ordinary, non_lus)
        suite = worker.pick()
        self.assertFalse(suite.get('executor_ack'))
        # Le courrier ordinaire (et l'accusé passif de l'exécuteur) ; la
        # sonde, elle, est déjà remise.
        self.assertIn(ordinary, suite['ids'])
        self.assertNotIn(probe, suite['ids'])
        with mock.patch.dict(os.environ, {'AMEESH_BIN_DIR': FAKEBIN,
                                         'AMEESH_TEST_LOG': self.turns_log},
                            clear=False):
            self.assertTrue(worker.run_turn(suite))
        self.assertEqual(runner.turns, 1)

    def test_an_older_lot_request_does_not_hold_the_probe(self):
        # #10911 (staging 2.43.17, agents-3) : une demande de relecture d'un
        # lot, déposée avant la sonde, ouvrait un tour de modèle de 5 min ; la
        # sonde n'était accusée qu'après son délai de 300 s.
        self.normal_host()
        mail.send(self.db, 'ameesh', PROBE, 'Automatic designation at freeze: '
                  'review 1/2 of lot #10695.', host=HOST, kind='request',
                  work_item_id='10695')
        probe = self.staging_probe()
        _runner, worker = self.worker()
        spec = worker.pick()
        self.assertTrue(spec.get('executor_ack'))
        self.assertEqual(spec['ids'], [probe])


class ExecutorProbeReadTest(unittest.TestCase):
    """La reconnaissance est exacte : une consigne citée n'est pas un accusé."""

    def test_a_vm_probe_requires_the_adapter_and_a_valid_nonce(self):
        row = {'sender': 'vm-adapter', 'recipient': PROBE,
               'payload': {'vm_probe': {'nonce': NONCE}}}
        self.assertEqual(mail.executor_probe(row, PROBE)['genre'], 'vm')
        self.assertIsNone(mail.executor_probe(dict(row, sender='dev1'), PROBE))
        self.assertIsNone(mail.executor_probe(
            {'sender': 'vm-adapter', 'recipient': PROBE,
             'payload': {'vm_probe': {'nonce': 'pas-un-nonce'}}}, PROBE))

    def test_a_staging_probe_payload_requires_the_system_sender(self):
        row = {'sender': 'ameesh', 'recipient': PROBE,
               'payload': {'sonde_staging': {'jeton': JETON}}}
        self.assertEqual(mail.executor_probe(row, PROBE)['jeton'], JETON)
        self.assertIsNone(mail.executor_probe(dict(row, sender='dev1'), PROBE))

    def test_a_quoted_probe_line_is_not_an_executor_probe(self):
        row = {'sender': 'dev1', 'recipient': PROBE,
               'body': 'the probe says:\nagent-mail send %s --ack %s\n'
                       % (PROBE, JETON), 'payload': {}}
        self.assertIsNone(mail.executor_probe(row, PROBE))
        # Même expéditeur système, mais une autre cible : rien à accuser ici.
        autre = {'sender': 'ameesh', 'recipient': PROBE,
                 'body': staging_body(nom='autre'), 'payload': {}}
        self.assertIsNone(mail.executor_probe(autre, PROBE))


if __name__ == '__main__':
    unittest.main()

# SPDX-License-Identifier: AGPL-3.0-only
"""L243-4: project directories and per-lot resume on real Postgres."""
import io
import json
import os
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import backlog, canon, cli, lot_workdir, mail, rate_limit, registry, storage, work
from ameesh.runner import AgentWorker

from . import test_l165c_sessions_par_lot as sessions
from . import test_810_multi_project_consumers as consumers


def card(policy):
    return SimpleNamespace(owns=lambda value: value is None,
                           host=lambda name: SimpleNamespace(policy=policy))


#: #540 : plusieurs lots non démarrés au même agent, forcés (comme test_l165c)
_FORCE = "test: several lots for one agent (#540)"


class DestinationTest(unittest.TestCase):
    def setUp(self):
        self.agent = dict(name='worker', projects=['alpha', 'beta'], cwd='/primary', host='banc')
        self.cfg = SimpleNamespace(host='banc')

    def path(self, policy, project='beta'):
        return lot_workdir.destination(self.cfg, self.agent, project, canons=[card(policy)])

    def test_primary_keeps_registry_cwd(self):
        self.assertEqual(self.path(canon.HostPolicy(), 'alpha'), '/primary')

    def test_secondary_uses_project_root_not_agent_override(self):
        policy = canon.HostPolicy(work_dirs={'worker': '/primary'},
                                  work_roots={'beta': '/secondary/{agent}'})
        self.assertEqual(self.path(policy), '/secondary/worker')

    def test_work_root_and_template(self):
        self.assertEqual(self.path(canon.HostPolicy(work_root='/roots/{agent}')),
                         '/roots/worker/beta')

    def test_missing_root_and_undeclared_project_refused(self):
        with self.assertRaises(lot_workdir.WorkdirError):
            self.path(canon.HostPolicy())
        with self.assertRaises(lot_workdir.WorkdirError):
            self.path(canon.HostPolicy(work_root='/roots'), 'gamma')

    def test_primary_directory_cannot_serve_secondary(self):
        with self.assertRaises(lot_workdir.WorkdirError):
            self.path(canon.HostPolicy(work_roots={'beta': '/primary'}))

    def test_conflicting_host_roots_refused(self):
        with self.assertRaises(lot_workdir.WorkdirError):
            lot_workdir.destination(self.cfg, self.agent, 'beta', canons=[
                card(canon.HostPolicy(work_root='/one')),
                card(canon.HostPolicy(work_root='/two'))])


class HookReservationPagingTest(unittest.TestCase):
    def test_reserved_prefix_does_not_hide_available_mail(self):
        for projects, reserved, bound, cap in [(['alpha'], 2, 2, None),
                                              (['alpha', 'beta'], 200, 2, None),
                                              (['alpha'], 199, 2, None),
                                              (['alpha', 'beta'], 200, 2, 200)]:
            with self.subTest(projects=projects, reserved=reserved, cap=cap):
                rows = [dict(id=i, work_item_id='') for i in range(1, reserved + 3)]
                active = set(range(1, reserved + 1))

                def reserve(*args, ids, limit, **kwargs):
                    selected = [row for row in rows
                                if row['id'] in ids and row['id'] not in active][:limit]
                    active.update(row['id'] for row in selected)
                    return selected

                bk = SimpleNamespace(kind='pg', db=object())
                binding = SimpleNamespace(bound_to_lease=False)
                remise = cli._Remise(None, bk, 'worker', binding)
                with mock.patch.object(registry, 'get', return_value=dict(
                        name='worker', projects=projects)), \
                        mock.patch.object(canon, 'load_configured', return_value=[]), \
                        mock.patch.object(mail, 'unread', side_effect=lambda db, name, limit:
                                          rows[:min(limit, cap or limit)]), \
                        mock.patch.object(mail, 'reserve', side_effect=reserve), \
                        mock.patch.object(mail, 'normalize', side_effect=lambda row: row):
                    self.assertEqual([row['id'] for row in remise.prendre(bound)],
                                     [] if cap else [reserved + 1, reserved + 2])
                self.assertEqual(remise.ouverte, cap is None)


class RoutingTest(sessions._Base):
    _env = sessions.RoutageTest._env
    tour = sessions.RoutageTest.tour

    def setUp(self):
        super().setUp()
        runner, lease = self.bail('worker')
        self.primary = self._cwd('worker')
        self.secondary = self._cwd('beta-worker')
        self.db.execute("UPDATE agent_registry SET team='alpha', projects='{alpha,beta}'"
                        " WHERE name='worker'")
        self.worker = AgentWorker(runner, registry.get(self.db, 'worker'), lease)
        self.addCleanup(self.worker.watchdog_stop.set)
        self.policy = canon.HostPolicy(work_dirs={'worker': self.primary},
                                        work_roots={'beta': self.secondary})
        patcher = mock.patch('ameesh.canon.load_configured', return_value=[card(self.policy)])
        patcher.start()
        self.addCleanup(patcher.stop)
        # #540 : deux lots non démarrés au même agent — le second irait à la
        # file d'équipe sans forçage motivé (même convention que test_l165c).
        self.a = work.add(self.db, title='A', app='alpha', assignee='worker',
                          force=_FORCE)['id']
        self.b = work.add(self.db, title='B', app='beta', assignee='worker',
                          force=_FORCE)['id']

    def test_switch_and_resume_use_destination_cwd(self):
        self.tour(self.worker, self.a, 'start A', session='session-A')
        self.tour(self.worker, self.b, 'start B', session='session-B')
        row = registry.get(self.db, 'worker')
        self.assertEqual(row['cwd'], self.primary)
        self.assertEqual(row['session_cwd'], self.secondary)
        parked = storage.of(self.db).lot_sessions.listing('worker')[0]
        self.assertEqual(parked['cwd'], self.primary)
        argv = self.tour(self.worker, self.a, 'return A')
        self.assertEqual(argv[argv.index('--resume') + 1], 'session-A')
        parked = {r['work_item_id']: r for r in storage.of(self.db).lot_sessions.listing('worker')}
        self.assertEqual(parked[self.b]['cwd'], self.secondary)
        argv = self.tour(self.worker, self.b, 'return B')
        self.assertEqual(argv[argv.index('--resume') + 1], 'session-B')
        self.assertEqual(registry.get(self.db, 'worker')['cwd'], self.primary)

    def test_first_secondary_turn_without_previous_lot(self):
        self.tour(self.worker, self.b, 'start B', session='session-B')
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self.secondary)
        self.assertEqual(registry.get(self.db, 'worker')['cwd'], self.primary)

    def test_missing_secondary_does_not_switch_or_resume_primary(self):
        self.tour(self.worker, self.a, 'start A', session='session-A')
        os.rmdir(self.secondary)
        spec = self.worker.rotate_for_lot({'kind': 'event', 'prompt': 'B', 'lot': str(self.b)})
        self.assertTrue(spec['lot_switch_failed'])
        self.assertFalse(self.worker.run_turn(spec))
        self.assertEqual(registry.get(self.db, 'worker')['session_id'], 'session-A')
        self.assertEqual(registry.get(self.db, 'worker')['session_work_item'], str(self.a))
        # #811 B1 : aucun blocage global — seul le lot B attend son dossier
        self.assertTrue(self.worker.workdir_ready())
        self.assertTrue(self.worker._lot_deferred(str(self.b)))
        os.mkdir(self.secondary)
        self.assertFalse(self.worker._lot_deferred(str(self.b)))  # dossier revenu
        self.tour(self.worker, self.b, 'retry B', session='session-B')
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self.secondary)

    def test_foreign_or_unknown_lot_never_blocks_the_agent(self):
        """#811 B1 : un lot d'un projet NON déclaré par l'agent, ou inconnu,
        tourne dans le cwd primaire comme avant L243-4 — jamais le blocage
        « dossier absent »."""
        os.rmdir(self.secondary)
        self.assertEqual(self.worker._resolve_workdir(lot='999999'), self.primary)
        self.assertFalse(self.worker._lot_workdir_secondary)
        self.db.execute("UPDATE agent_registry SET projects='{alpha}' WHERE name='worker'")
        self.tour(self.worker, self.b, 'B chez le primaire', session='session-B')
        row = registry.get(self.db, 'worker')
        self.assertEqual(row['session_cwd'], self.primary)
        self.assertNotEqual(row['status'], 'blocked')

    def test_missing_secondary_mail_waits_primary_mail_passes(self):
        """#811 B1 : dossier secondaire absent — le courrier de B n'ouvre même
        pas de tour (règle partagée exécuteur/hook) ; il reste non lu, aucun
        blocage global, et le courrier primaire passe."""
        os.rmdir(self.secondary)
        mail.send(self.db, 'orch', 'worker', 'B plus tard', work_item_id=str(self.b))
        self.assertIsNone(self.worker.pick())                 # rien à faire pour B
        self.assertTrue(self.worker.workdir_ready())          # aucun blocage global
        self.assertEqual(len(mail.unread(self.db, 'worker')), 1)  # B reste non lu
        self.tour(self.worker, self.a, 'A maintenant', session='session-A')
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self.primary)

    def test_pending_prompt_for_missing_secondary_keeps_primary_mail(self):
        """#811 B1/B2 : la consigne qui serait rattachée au lot sans dossier est
        tenue (règle partagée, sans tour perdu) ; le courrier primaire passe
        dans le même pick."""
        os.rmdir(self.secondary)
        # B est le seul lot assigné ouvert : la consigne lui serait rattachée.
        self.db.execute('UPDATE work_items SET assignee = NULL WHERE id = %s', (self.a,))
        self.db.execute("UPDATE agent_registry SET pending_prompt = 'consigne'"
                        " WHERE name = 'worker'")
        mail.send(self.db, 'orch', 'worker', 'A maintenant', work_item_id=str(self.a))
        spec = self.worker.pick()
        self.assertIsNotNone(spec)
        self.assertEqual(spec.get('lot'), str(self.a))
        self.assertIn('A maintenant', spec['prompt'])
        agent = registry.get(self.db, 'worker')
        self.assertIn('consigne', agent.get('pending_prompt') or '')   # non consommée

    def test_hook_holds_a_blocked_secondary_message_during_a_primary_turn(self):
        """#811 B1 : le hook ne remet pas le courrier d'un lot sans dossier —
        l'état de différé du worker vit en mémoire et lui est invisible ; le
        message doit rester non lu pour le lot, pas être livré dans A."""
        os.rmdir(self.secondary)
        mid_a = mail.send(self.db, 'orch', 'worker', 'A pendant le tour A',
                          work_item_id=str(self.a))
        mid_b = mail.send(self.db, 'orch', 'worker', 'B retenu', work_item_id=str(self.b))
        env = {'AGENT_MAIL_NAME': 'worker',
               'AMEESH_RUNNER_ID': self.worker.runner.runner_id,
               'AMEESH_LEASE_EPOCH': str(self.worker.epoch),
               'AMEESH_TURN_ID': ''}
        payload = json.dumps({'hook_event_name': 'PostToolUse', 'cwd': self.primary,
                              'session_id': 'session-A'})
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(sys, 'stdin', io.StringIO(payload)), \
                mock.patch.object(sys, 'stdout', out):
            self.assertEqual(cli.cmd_hook(self.cfg, 'claude'), 0)
        texte = out.getvalue()
        self.assertIn('A pendant le tour A', texte)
        self.assertNotIn('B retenu', texte)
        restants = [int(m['id']) for m in mail.unread(self.db, 'worker') if m.get('id')]
        self.assertEqual(restants, [mid_b])                   # A remis, B intact
        self.assertNotEqual(mid_a, mid_b)

    def _hook_env(self) -> dict:
        return {'AGENT_MAIL_NAME': 'worker',
                'AMEESH_RUNNER_ID': self.worker.runner.runner_id,
                'AMEESH_LEASE_EPOCH': str(self.worker.epoch),
                'AMEESH_TURN_ID': ''}

    def _hook(self, out) -> str:
        payload = json.dumps({'hook_event_name': 'PostToolUse', 'cwd': self.primary,
                              'session_id': 'session-A'})
        with mock.patch.dict(os.environ, self._hook_env()), \
                mock.patch.object(sys, 'stdin', io.StringIO(payload)), \
                mock.patch.object(sys, 'stdout', out):
            self.assertEqual(cli.cmd_hook(self.cfg, 'claude'), 0)
        return out.getvalue()

    def test_hook_and_pick_reach_a_message_behind_a_held_prefix(self):
        """#811 R3 : deux cents messages d'un lot sans dossier ne masquent plus
        le message remisable qui les suit — au pick de l'exécuteur comme au
        hook, qui le remet sans toucher B."""
        os.rmdir(self.secondary)
        for n in range(200):
            mail.send(self.db, 'orch', 'worker', 'B retenu %d' % n,
                      work_item_id=str(self.b))
        mid_a = mail.send(self.db, 'orch', 'worker', 'A derrière le préfixe',
                          work_item_id=str(self.a))
        spec = self.worker.pick()
        self.assertIsNotNone(spec)
        self.assertEqual(spec.get('lot'), str(self.a))
        self.assertIn('A derrière le préfixe', spec['prompt'])
        texte = self._hook(io.StringIO())
        self.assertIn('A derrière le préfixe', texte)
        self.assertNotIn('B retenu 0', texte)
        restants = [int(m['id']) for m in mail.unread(self.db, 'worker', limit=300)
                    if m.get('id')]
        self.assertNotIn(mid_a, restants)                     # A remis
        self.assertEqual(len(restants), 200)                  # les B intacts

    def test_active_reservations_do_not_eat_the_hook_bound(self):
        """#811 R3 : les candidats lus sont passés entiers ; une réservation
        active (autre jeton) est écartée par le SQL avant sa borne, elle ne
        vide pas la borne du tour."""
        from ameesh import backend as backend_mod, identity
        ids = [mail.send(self.db, 'orch', 'worker', 'A%d' % n, work_item_id=str(self.a))
               for n in range(4)]
        # réservation active du bail courant, jamais soldée (panne) : un autre
        # jeton la porte, la nôtre doit l'écarter sans perdre sa borne
        mail.reserve(self.db, 'worker', self.worker.runner.runner_id, self.worker.epoch,
                     'jeton-etranger', ids=ids[:2], porteur='consigne',
                     ttl_seconds=mail.RESERVATION_TTL)
        with mock.patch.dict(os.environ, self._hook_env()):
            bk, _ = backend_mod.open_backend(self.cfg)
            self.addCleanup(bk.close)
            binding = identity.resolve_binding(self.cfg, bk.db, harness='claude',
                                               session_id='session-A')
            self.assertTrue(binding.bound_to_lease)
            remise = cli._Remise(self.cfg, bk, 'worker', binding)
            self.addCleanup(remise.abandonner)
            msgs = remise.prendre(2)
        self.assertEqual([int(m['id']) for m in msgs], ids[2:])

    def test_lot_wake_skips_a_blocked_lot_and_wakes_the_ready_one(self):
        """#811 B2 : le réveil du lot sans dossier n'est pas consommé ; le lot
        actionnable prêt, derrière lui, est réveillé à sa place."""
        self.db.execute('UPDATE work_items SET priority = 1 WHERE id = %s', (self.b,))
        os.rmdir(self.secondary)
        self.worker._lot_workdir_deferred(str(self.b))        # B est différé
        self.worker.last_activity = time.monotonic() - 10_000.0
        self.worker._lot_wake_checked = float('-inf')
        spec = self.worker._lot_wake_spec()
        self.assertIsNotNone(spec)
        self.assertEqual(spec['lot'], str(self.a))
        rows = {int(r['id']): r for r in storage.of(self.db).lot_sessions.actionable('worker')}
        self.assertEqual(int(rows[self.b]['wakes']), 0)       # réveil de B intact
        self.assertEqual(int(rows[self.a]['wakes']), 1)

    def test_mediated_secondary_cannot_use_primary_depot(self):
        self.worker.runner.mediated = True
        self.assertIsNone(self.worker._resolve_workdir(lot=str(self.b)))
        self.assertIn('no per-project depot', self.worker._lot_workdir_error)

    def test_multi_project_switch_also_rotates_a_continuous_session(self):
        self.db.execute("UPDATE agent_registry SET session_policy='jamais' WHERE name='worker'")
        self.tour(self.worker, self.a, 'start A', session='session-A')
        argv = self.tour(self.worker, self.b, 'start B', session='session-B')
        self.assertNotIn('--resume', argv)
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self.secondary)

    def test_same_lot_changed_secondary_root_starts_a_new_session(self):
        self.tour(self.worker, self.b, 'start B', session='session-B')
        self.policy.work_roots['beta'] = self._cwd('beta-new')
        argv = self.tour(self.worker, self.b, 'B at new root', session='session-B2')
        self.assertNotIn('--resume', argv)
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self._cwd('beta-new'))

    def test_originless_session_same_lot_primary_root_is_adopted(self):
        """#1900 N1 : session d'avant 0384 (origine inconnue) sur son propre
        lot, dans le dossier de l'agent : la bascule forcée vers ce même lot
        la perdrait ; elle est adoptée (origine notée) et le tour la reprend."""
        self.tour(self.worker, self.a, 'start A', session='session-A')
        self.db.execute("UPDATE agent_registry SET session_origin = NULL, session_cwd = NULL"
                        " WHERE name = 'worker'")
        argv = self.tour(self.worker, self.a, 'A after deployment', session='session-A')
        self.assertEqual(argv[argv.index('--resume') + 1], 'session-A')
        row = registry.get(self.db, 'worker')
        self.assertEqual((row['session_origin'], row['session_cwd']),
                         ('session-A', self.primary))

    def test_originless_session_secondary_root_starts_a_new_session(self):
        """#1900 N1 (frontière) : au dossier secondaire, la session d'origine
        inconnue ne peut pas être reprise (elle a été ouverte dans le dossier
        de l'agent) ; le tour repart neuf, comportement conservé."""
        self.tour(self.worker, self.b, 'start B', session='session-B')
        self.db.execute("UPDATE agent_registry SET session_origin = NULL, session_cwd = NULL"
                        " WHERE name = 'worker'")
        argv = self.tour(self.worker, self.b, 'B after deployment', session='session-B2')
        self.assertNotIn('--resume', argv)
        self.assertEqual(registry.get(self.db, 'worker')['session_cwd'], self.secondary)

    def test_adoption_refuse_bail_perdu_et_session_remplacee(self):
        """#1900 B1 : un remplaçant a réclamé l'agent (epoch suivant) et noté sa
        session ; le worker dépassé, dont l'instantané porte encore la sienne,
        ne la réécrit pas en adoptant."""
        self.tour(self.worker, self.a, 'start A', session='session-A')
        self.db.execute("UPDATE agent_registry SET session_origin = NULL, session_cwd = NULL"
                        " WHERE name = 'worker'")
        self.assertTrue(registry.release(self.db, 'worker', self.worker.runner.runner_id,
                                        self.worker.epoch))
        remplacant = registry.claim(self.db, 'worker', 'runner-remplacant', 3600)
        self.assertIsNotNone(remplacant)
        registry.set_session(self.db, 'worker', 'session-remplacante', None,
                            harness='claude', cwd=self.primary)
        self.assertFalse(self.worker._adopt_originless_session('session-A', self.primary))
        row = registry.get(self.db, 'worker')
        self.assertEqual(row['session_id'], 'session-remplacante')
        # l'origine du remplaçant, pas celle du worker dépassé
        self.assertEqual(row['session_origin'], 'session-remplacante')

    def test_adoption_refuse_session_remplacee_sous_notre_bail(self):
        """#1900 B1 : même sous notre bail vivant, une session remplacée entre
        l'instantané du worker et l'adoption n'est jamais réécrite."""
        self.tour(self.worker, self.a, 'start A', session='session-A')
        self.db.execute("UPDATE agent_registry SET session_origin = NULL, session_cwd = NULL"
                        " WHERE name = 'worker'")
        registry.set_session(self.db, 'worker', 'session-remplacante', None,
                            harness='claude', cwd=self.primary)
        self.assertFalse(self.worker._adopt_originless_session('session-A', self.primary))
        row = registry.get(self.db, 'worker')
        self.assertEqual(row['session_id'], 'session-remplacante')
        # l'origine du remplaçant, pas celle du worker dépassé
        self.assertEqual(row['session_origin'], 'session-remplacante')

    def test_adoption_attendant_le_verrou_au_dela_de_l_echeance_refuse(self):
        """#1900 B1 : l'échéance du bail est recontrôlée APRÈS l'attente du
        verrou — une adoption bloquée au-delà de l'échéance refuse et ne touche
        rien."""
        self.tour(self.worker, self.a, 'start A', session='session-A')
        self.db.execute(
            "UPDATE agent_registry SET session_origin = NULL, session_cwd = NULL,"
            " lease_expires_at = clock_timestamp() + interval '0.4 second'"
            " WHERE name = 'worker'")
        verrou = self.connect()
        self.addCleanup(verrou.close)
        pret = threading.Event()

        def tenir():
            with verrou.transaction() as tx:
                tx.query("SELECT 1 FROM agent_registry WHERE name = 'worker' FOR UPDATE")
                pret.set()
                time.sleep(1.0)      # détient le verrou au-delà de l'échéance

        fil = threading.Thread(target=tenir, daemon=True)
        fil.start()
        self.assertTrue(pret.wait(10))
        resultat = []
        adoptant = threading.Thread(
            target=lambda: resultat.append(
                self.worker._adopt_originless_session('session-A', self.primary)),
            daemon=True)
        adoptant.start()
        fil.join(10)
        adoptant.join(10)
        self.assertEqual(resultat, [False])
        row = registry.get(self.db, 'worker')
        self.assertIsNone(row['session_origin'])
        self.assertEqual(row['session_id'], 'session-A')


class PickupTest(consumers.PriseMultiProjetsTest):
    """Existing primary-only tests still cover hosts without secondary roots."""
    def test_secondary_ready_lot_wins_existing_priority_order(self):
        self.multi()
        primary = self.lot('primary', app='ameesh', priority=2)
        secondary = self.lot('secondary', app='nexlink', priority=1)
        with mock.patch('ameesh.lot_workdir.destination', return_value=self.tmp):
            result = self.take()
        self.assertEqual([r['item']['id'] for r in result], [secondary['id']])
        self.assertIsNone(work.get(self.db, primary['id'])['assignee'])

    def test_ready_secondary_backlog_is_taken(self):
        self.multi()
        item = self.element('secondary improvement', 90, team='nexlink')
        with mock.patch('ameesh.lot_workdir.destination', return_value=self.tmp):
            result = self.take()
        self.assertEqual([r['item']['id'] for r in result], [item['id']])

    def test_missing_policy_leaves_lot_unassigned_with_one_reason(self):
        self.multi()
        item = self.lot('secondary', app='nexlink')
        self.assertEqual(self.take(), [])
        self.assertEqual(self.take(), [])
        self.assertIsNone(work.get(self.db, item['id'])['assignee'])
        reasons = [e['note'] for e in work.events(self.db, item['id'])
                   if (e.get('note') or '').startswith('L243-4:')]
        self.assertEqual(len(reasons), 1)
        self.assertIn('Host work root', reasons[0])

    def test_missing_dir_note_is_deduced_from_one_bounded_read_per_pass(self):
        """#1900 N2 : la note L243-4 déjà écrite se déduit d'une lecture
        bornée des notes (une par passe d'auto_take), plus des 100 derniers
        événements du lot relus à chaque passe."""
        self.multi()
        item = self.lot('secondary', app='nexlink')
        from ameesh.storage.postgres import work as work_store
        lues = []
        vrai = work_store.WorkItems.events_noted

        def notes(store, prefix, since_ts, ids=None):
            # #10369 : L165 lit aussi les rendus (RETURNED_NOTE) ; seule la
            # lecture des notes L243-4 est comptée ici.
            if prefix == backlog.DIRECTORY_NOTE_PREFIX:
                lues.append((prefix, ids))
            return vrai(store, prefix, since_ts, ids=ids)

        def interdit(*args, **kwargs):
            raise AssertionError('work.events relu par lot à chaque passe')

        with mock.patch.object(work_store.WorkItems, 'events_noted', notes), \
                mock.patch.object(work, 'events', interdit):
            self.assertEqual(self.take(), [])
            self.assertEqual(self.take(), [])
        self.assertEqual([prefix for prefix, _ in lues],
                         [backlog.DIRECTORY_NOTE_PREFIX] * 2)
        self.assertEqual([ids for _, ids in lues], [[item['id']]] * 2)
        raisons = [e['note'] for e in work.events(self.db, item['id'])
                   if (e.get('note') or '').startswith('L243-4:')]
        self.assertEqual(len(raisons), 1)

    def test_notes_read_is_bounded_to_candidates_not_to_journal(self):
        """#2162 : la lecture des notes L243-4 est bornée aux ids candidats de
        la passe, pas au journal des lots clos ; la déduplication reste
        exacte — une note ancienne du candidat est reconnue (pas de fenêtre
        temporelle), donc pas de seconde note."""
        self.multi()
        item = self.lot('secondary', app='nexlink')
        closed = self.lot('closed elsewhere', app='ameesh')
        work.note(self.db, closed['id'],
                  '%s autre agent cannot pick up project ameesh: gone'
                  % backlog.DIRECTORY_NOTE_PREFIX, actor='test')
        work.close(self.db, closed['id'], abandoned=True)
        from ameesh.storage.postgres import work as work_store
        ids_lus = []
        vrai = work_store.WorkItems.events_noted

        def notes(store, prefix, since_ts, ids=None):
            if prefix == backlog.DIRECTORY_NOTE_PREFIX:   # #10369
                ids_lus.append(ids)
            return vrai(store, prefix, since_ts, ids=ids)

        with mock.patch.object(work_store.WorkItems, 'events_noted', notes):
            self.assertEqual(self.take(), [])
            # la note du candidat vieillit de 90 jours : sans fenêtre
            # temporelle, elle reste reconnue et n'est pas réécrite.
            self.db.execute(
                "UPDATE work_item_events SET created_at = now() - interval '90 days'"
                " WHERE work_item_id = %s", (item['id'],))
            self.assertEqual(self.take(), [])
        self.assertEqual(ids_lus, [[item['id']], [item['id']]])
        raisons = [e['note'] for e in work.events(self.db, item['id'])
                   if (e.get('note') or '').startswith('L243-4:')]
        self.assertEqual(len(raisons), 1)

    def test_events_noted_bounds_the_storage_read_to_ids(self):
        """#2162 : le filtre `ids` de la lecture de stockage exclut les autres
        éléments ; sans lui, la lecture reste celle de tous les lots."""
        a = work.add(self.db, title='a', app='ameesh')
        b = work.add(self.db, title='b', app='ameesh')
        for item in (a, b):
            work.note(self.db, item['id'],
                      '%s x cannot pick up project ameesh: gone'
                      % backlog.DIRECTORY_NOTE_PREFIX, actor='test')
        store = storage.of(self.db).work
        borne = store.events_noted(backlog.DIRECTORY_NOTE_PREFIX, 0.0, ids=[a['id']])
        self.assertEqual([row['work_item_id'] for row in borne], [a['id']])
        self.assertEqual(store.events_noted(backlog.DIRECTORY_NOTE_PREFIX, 0.0, ids=[]), [])
        tout = store.events_noted(backlog.DIRECTORY_NOTE_PREFIX, 0.0)
        self.assertEqual(sorted(row['work_item_id'] for row in tout),
                         sorted([a['id'], b['id']]))

    def test_two_agents_note_the_refusal_once(self):
        """#1538 : le refus de dossier se note une fois par ÉLÉMENT, pas une
        fois par (agent, élément) — deux agents et deux passages ne laissent
        qu'une seule note L243-4 sur le lot."""
        self.multi('m1')
        self.multi('m2')
        item = self.lot('secondary', app='nexlink')
        self.assertEqual(self.take(), [])
        self.assertEqual(self.take(), [])
        self.assertIsNone(work.get(self.db, item['id'])['assignee'])
        reasons = [e['note'] for e in work.events(self.db, item['id'])
                   if (e.get('note') or '').startswith('L243-4:')]
        self.assertEqual(len(reasons), 1)
        self.assertIn('Host work root', reasons[0])

    def test_notes_are_read_once_per_pass_not_per_element(self):
        """#1538 + #1900 N2 : deux agents butent sur le même lot dans la même
        passe ; le journal n'est lu ni par couple (agent, élément) ni par
        élément, mais une seule fois par le relevé borné des notes."""
        self.multi('m1')
        self.multi('m2')
        self.lot('secondary', app='nexlink')
        from ameesh.storage.postgres import work as work_store
        lues = []
        vrai = work_store.WorkItems.events_noted

        def notes(store, prefix, since_ts, ids=None):
            if prefix == backlog.DIRECTORY_NOTE_PREFIX:   # #10369
                lues.append(prefix)
            return vrai(store, prefix, since_ts, ids=ids)

        with mock.patch.object(work_store.WorkItems, 'events_noted', notes), \
                mock.patch('ameesh.lot_workdir.problem',
                           wraps=lot_workdir.problem) as problem, \
                mock.patch.object(work, 'events', wraps=work.events) as events:
            self.assertEqual(self.take(), [])
        self.assertEqual(problem.call_count, 2)   # m1 puis m2 ont été évalués
        self.assertEqual(len(lues), 1)            # une seule lecture bornée
        self.assertEqual(events.call_count, 0)    # aucun journal par élément

    def test_dry_run_missing_policy_does_not_write_reason(self):
        self.multi()
        item = self.lot('secondary', app='nexlink')
        self.assertEqual(self.take(dry_run=True), [])
        self.assertFalse(any((e.get('note') or '').startswith('L243-4:')
                             for e in work.events(self.db, item['id'])))

    def test_undeclared_project_is_not_noted(self):
        """#811 N1 : un lot hors du périmètre déclaré de l'agent est écarté
        sans note L243-4 — pas une note par agent sur chaque élément."""
        self.multi()
        item = self.lot('hors périmètre', app='nexlink')
        agent = {'name': 'm1', 'projects': ['ameesh'], 'cwd': self.tmp}
        self.assertFalse(backlog._directory_ready(self.cfg, self.db, agent, item,
                                                  'nexlink', canons=[], dry_run=False))
        self.assertEqual([e['note'] for e in work.events(self.db, item['id'])
                          if (e.get('note') or '').startswith('L243-4:')], [])


class FitTest(unittest.TestCase):
    def test_lot_fits_lit_le_projet_du_dossier(self):
        """#811 N2 : une équipe déclarée ne fait pas passer un lot d'un autre
        dépôt — `lot_fits` lit le même projet que le dossier (`app`)."""
        multi = {'team': 'ameesh', 'projects': ['ameesh', 'nexlink'],
                 'capabilities': [], 'harness': 'deepseek'}
        self.assertTrue(backlog.lot_fits({'app': 'nexlink', 'lot_team': 'ameesh'}, multi))
        self.assertFalse(backlog.lot_fits({'app': 'autre', 'lot_team': 'ameesh'}, multi))
        self.assertTrue(backlog.lot_fits({'lot_team': 'ameesh'}, multi))   # sans app


class DoublurePartielleSansCfgTest(unittest.TestCase):
    """#811 x #1270 (paquet 1700) : `_pick` ne doit pas exiger `cfg`.

    La classe documente les constructions partielles (`__new__` sans
    `__init__`, doublures de test) : sans `cfg`, la lecture du courrier reste
    simple — aucun canon à charger, donc rien à retenir. Rouge avant le
    correctif (AttributeError `cfg` sur la doublure de `TourDeRepriseTest`)."""

    def _worker(self) -> AgentWorker:
        w = AgentWorker.__new__(AgentWorker)
        threading.Thread.__init__(w, name="rlx", daemon=True)  # jamais démarré
        w.db, w.epoch = object(), 1
        w.runner = SimpleNamespace(runner_id="r", idle_nudge=1200.0,
                                   gate_holds=lambda: False, host_pressure=lambda: {})
        w.rate_limit, w.rate_limit_streak = rate_limit.RATE_LIMITED, 1
        w.rate_limit_since, w.rate_limit_retry_at = time.time() - 60, time.time() + 60
        w.nudged, w.last_activity = True, time.monotonic()
        w._session_en_attente, w.suite, w._reprise_attach = None, None, False
        return w

    def test_pick_sans_cfg_lit_le_courrier_simplement(self):
        w = self._worker()
        oui, non = mock.Mock(return_value=True), mock.Mock(return_value=False)
        with mock.patch.multiple(w, _marque_base=non, maybe_relocate=non, budget_ok=oui,
                                 _held_by_pressure=non, _host_pressure_release=mock.Mock(),
                                 host_ready=oui, workdir_ready=oui, auth_ready=oui,
                                 _lot_wake_spec=mock.Mock(return_value=None),
                                 _scheduled_wake_spec=mock.Mock(return_value=None)), \
                mock.patch("ameesh.runner.registry.get", return_value={"status": "blocked"}), \
                mock.patch("ameesh.runner.registry.take_pending_prompt", return_value=None), \
                mock.patch("ameesh.runner.mail.unread_urgent", return_value=[]), \
                mock.patch("ameesh.runner.mail.unread", return_value=[]), \
                mock.patch("ameesh.runner.account_turn.continuity", return_value=True):
            self.assertIsNone(w._pick())

# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded owner proofs and immutable authority during the signed window."""
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from unittest import mock
import unittest

from ameesh import decisions, mechanics, prod_go
from .test_l1616_mechanics import MECHANICS
from . import test_l124_decisions as fixtures

SHA = 'a' * 40
OPTIONS = [{'key': 'a', 'label': 'Full production'}, {'key': 'b', 'label': 'Refuse'}, {'key': 'c', 'label': 'Migrations'}]


def question(now, *, hours=1):
    until = datetime.fromtimestamp(now + hours * 3600, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return ('Production acme\nprod-go/1 project=acme sha=%s version=release-11x '
            'deploy=a migrations=a,c merge=a until=%s\nrollback=api:revision' % (SHA, until))


class ContractTest(unittest.TestCase):
    def test_latest_answer_controls_each_target_and_replacement_lock(self):
        now = 1_800_000_000
        old = {'id': 1, 'project': 'acme', 'question': question(now),
               'options': OPTIONS, 'state': 'answered',
               'answer': {'option': None, 'text': 'a — approved', 'ts': 1}}
        later = {**old, 'id': 2, 'answer': {'option': 'b', 'text': 'b', 'ts': 2}}
        store = mock.Mock()
        store.decisions.answered_prod_go.return_value = [later]
        with mock.patch.object(prod_go.storage, 'of', return_value=store), \
             mock.patch.object(decisions, 'view_of', side_effect=lambda row: row), \
             mock.patch.object(decisions, 'verify_proof', return_value=(True, 'ok')):
            rule = prod_go.parse(old['question'], old['options'])
            self.assertEqual(prod_go._newer_for_operation(object(), old, rule, 'deploy'), 2)
            prod_go.require_unlocked(old, now=now, db=object())
            with self.assertRaises(prod_go.ProdGoError):
                prod_go.require_unlocked(old, now=now, db=object(), exclude_id=2)
            later['answer'] = {'option': 'a', 'text': 'a', 'ts': 2}
            self.assertEqual(prod_go._newer_for_operation(object(), old, rule, 'deploy'), 2)
            prod_go.require_unlocked(old, now=now, db=object())
            with self.assertRaises(prod_go.ProdGoError):
                prod_go.require_unlocked(later, now=now, db=object())
            later['question'] = question(now).replace('migrations=a,c', 'migrations=-').replace('merge=a', 'merge=-')
            self.assertEqual(prod_go._newer_for_operation(object(), old, rule, 'deploy'), 2)
            self.assertIsNone(prod_go._newer_for_operation(object(), old, rule, 'migrate'))
            self.assertIsNone(prod_go._newer_for_operation(object(), old, rule, 'release'))
            later['question'] = question(now).replace(SHA, 'b' * 40).replace('release-11x', 'release-11y')
            self.assertIsNone(prod_go._newer_for_operation(object(), old, rule, 'deploy'))
            self.assertIsNone(prod_go._newer_for_operation(object(), old, rule, 'release'))
            with self.assertRaises(prod_go.ProdGoError):
                prod_go.require_unlocked(old, now=now, db=object())

    def test_prod_op_requires_exact_line_and_matching_lot(self):
        now = 1_800_000_000
        until = datetime.fromtimestamp(now + 3600, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        line = 'prod-op/1 project=acme lot=123 sha=%s until=%s' % (SHA, until)
        with mock.patch.object(mechanics, 'configured', return_value=SimpleNamespace(prod_go_max_hours=24)):
            self.assertEqual(prod_go.validate_op_request(None, line, 'acme', 123, now=now)['sha'], SHA)
            for value, project, lot in ((line + '\n' + line, 'acme', 123),
                                        (line.replace(SHA, 'abc'), 'acme', 123),
                                        (line, 'other', 123), (line, 'acme', 124)):
                with self.subTest(value=value, project=project, lot=lot), self.assertRaises(prod_go.ProdGoError):
                    prod_go.validate_op_request(None, value, project, lot, now=now)

    def test_parse_is_exact_and_each_operation_has_explicit_options(self):
        rule = prod_go.parse(question(1_800_000_000), OPTIONS)
        self.assertEqual(rule['allowed'], {'deploy': ('a',), 'migrate': ('a', 'c'), 'release': ('a',)})
        self.assertIsNone(prod_go.parse('Historical yes', OPTIONS))
        for value in (question(1_800_000_000) * 2,
                      question(1_800_000_000).replace('deploy=a', 'deploy=z'),
                      question(1_800_000_000).replace('deploy=a', 'deploy=a,a'),
                      question(1_800_000_000).replace('sha=' + SHA, 'sha=abc'),
                      question(1_800_000_000).replace('prod-go/1', 'prod-go/2')):
            with self.subTest(value=value), self.assertRaises(prod_go.ProdGoError):
                prod_go.parse(value, OPTIONS)

    def test_window_and_project_are_validated_against_compiled_canon(self):
        now = 1_800_000_000
        with mock.patch.object(mechanics, 'configured', return_value=SimpleNamespace(prod_go_max_hours=24)):
            self.assertIsNotNone(prod_go.validate_request(None, question(now), OPTIONS, 'acme', now=now))
            for q, project in ((question(now, hours=-1), 'acme'), (question(now, hours=25), 'acme'), (question(now), 'other')):
                with self.subTest(q=q, project=project), self.assertRaises(prod_go.ProdGoError):
                    prod_go.validate_request(None, q, OPTIONS, project, now=now)
        with mock.patch.object(mechanics, 'configured', return_value=SimpleNamespace(prod_go_max_hours=None)):
            with self.assertRaisesRegex(prod_go.ProdGoError, 'not compiled'):
                prod_go.validate_request(None, question(now), OPTIONS, 'acme', now=now)

    def test_go_lot_title_selects_the_requirement(self):
        rule = {'version': 'release-11x'}
        go = prod_go.require_for_go_lot
        go({'title': 'Fix the login page', 'source': 'decision'}, None)
        go({'title': 'Release ameesh 2.1 : go owner signé', 'source': 'decision'}, None)
        go({'title': 'Fix', 'source': 'releases'}, None)
        go({'title': 'prod acme 11x : go owner'}, rule)
        go({'title': 'Prod acme release-11x: go owner'}, rule)
        with self.assertRaisesRegex(prod_go.ProdGoError, 'needs one line prod-go/1'):
            go({'title': 'prod acme 11x : go owner (org/acme#1)'}, None)
        with self.assertRaisesRegex(prod_go.ProdGoError, 'differs'):
            go({'title': 'prod acme 11y : go owner'}, rule)
        # provenance release : déclaration exigée quel que soit le titre
        for source in ('release', 'Release:acme 11x', 'release/acme'):
            with self.subTest(source=source):
                with self.assertRaisesRegex(prod_go.ProdGoError, 'needs one line prod-go/1'):
                    go({'title': 'Mise en production acme', 'source': source}, None)
                go({'title': 'Mise en production acme', 'source': source}, rule)

    def test_answered_window_cannot_be_revoked_but_pending_can(self):
        now = 1_800_000_000
        view = {'id': 42, 'question': question(now), 'options': OPTIONS, 'state': 'answered',
                'answer': {'option': 'a', 'text': 'a'}}
        with self.assertRaisesRegex(prod_go.ProdGoError, 'cancel the production run'):
            prod_go.require_unlocked(view, now=now)
        prod_go.require_unlocked(view, now=now + 7200)
        prod_go.require_unlocked({**view, 'state': 'pending'}, now=now)

    def test_lock_uses_effective_authorizing_option(self):
        now = 1_800_000_000
        view = {'id': 42, 'question': question(now), 'options': OPTIONS,
                'state': 'answered', 'answer': {'option': None, 'text': 'a — approved'}}
        with self.assertRaises(prod_go.ProdGoError):
            prod_go.require_unlocked(view, now=now)
        view['answer'] = {'option': 'b', 'text': 'b'}
        prod_go.require_unlocked(view, now=now)

    def test_compiler_exports_optional_positive_bound_without_a_default(self):
        self.assertIsNone(mechanics.compile_document(MECHANICS).prod_go_max_hours)
        d = mechanics.compile_document(MECHANICS + '\nprod_go_max_hours: 17\n')
        self.assertEqual(d.to_dict()['prod_go_max_hours'], 17)
        for value in ('0', '-1', 'true', '1.5'):
            with self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(MECHANICS + '\nprod_go_max_hours: %s\n' % value)


class SignedExportTest(fixtures._Base):
    owner_key = fixtures.SignatureTest.owner_key

    def setUp(self):
        super().setUp()
        import time
        self.now = time.time()
        self.db.execute("UPDATE work_items SET app = 'acme' WHERE id = %s", (self.lot['id'],))
        patch = mock.patch.object(mechanics, 'configured', return_value=SimpleNamespace(prod_go_max_hours=24))
        patch.start()
        self.addCleanup(patch.stop)
        self.key = self.owner_key()

    def production(self):
        return self.ask(question=question(self.now), options=['%s=%s' % (o['key'], o['label']) for o in OPTIONS])

    def test_ask_rejects_missing_rollback_and_pending_duplicate(self):
        options = ['%s=%s' % (o['key'], o['label']) for o in OPTIONS]
        with self.assertRaisesRegex(decisions.DecisionError, 'rollback='):
            self.ask(question=question(self.now).split('\nrollback=')[0], options=options)
        first = self.production()
        with self.assertRaisesRegex(decisions.DecisionError, 'already pending.*#%s' % first['id']):
            self.production()

    def test_second_open_prod_go_supersedes_the_first_with_a_structurally_linked_request(self):
        # #11406 : une seule demande prod-go/1 ouverte par projet, quel que
        # soit le SHA ; le remplacement passe par `supersedes` et le retrait
        # atomique de la précédente.
        options = ['%s=%s' % (o['key'], o['label']) for o in OPTIONS]
        first = self.production()
        other = question(self.now).replace(SHA, 'b' * 40)
        with self.assertRaisesRegex(decisions.DecisionError,
                                    'already pending.*#%s' % first['id']):
            self.ask(question=other, options=options)
        rows = self.db.query(
            "SELECT id FROM agent_mailbox WHERE kind = 'request' AND delivered_at IS NULL")
        self.assertEqual([row['id'] for row in rows], [first['id']])
        second = self.ask(question=other, options=options, supersedes=first['id'])
        self.assertEqual((second['state'], second['supersedes']), ('pending', first['id']))
        previous = decisions.get(self.db, first['id'])
        self.assertEqual(previous['state'], 'withdrawn')
        self.assertEqual(previous['withdrawn']['replaced_by'], second['id'])
        self.assertIsNone(previous['superseded_by'])
        self.assertEqual(self.db.query('SELECT * FROM decision_supersessions'), [])
        rows = self.db.query(
            "SELECT id FROM agent_mailbox WHERE kind = 'request' AND delivered_at IS NULL")
        self.assertEqual([row['id'] for row in rows], [second['id']])
        # aucune autre demande prod-go/1 ouverte ne peut être déposée sans
        # supersedes ou retrait
        with self.assertRaisesRegex(decisions.DecisionError,
                                    'already pending.*#%s' % second['id']):
            self.ask(question=question(self.now).replace(SHA, 'c' * 40),
                     options=options)
        # la réponse signée de la remplaçante reste une autorité prod-go/1
        # valide ; la demande retirée n'a pas d'événement de supersession signé
        self.answer(second['id'], 'a', key_path=self.key)
        prod_go.authorize(self.cfg, self.db, second['id'], project='acme',
                          sha='b' * 40, operation='release')
        self.assertEqual(self.db.query('SELECT * FROM decision_supersessions'), [])

    def test_go_lot_requires_a_valid_declaration_at_ask(self):
        # #11164 : refusé au dépôt, jamais après la signature (#267347)
        options = ['%s=%s' % (o['key'], o['label']) for o in OPTIONS]
        self.db.execute("UPDATE work_items SET title = %s WHERE id = %s",
                        ('prod acme 11x : go owner (org/acme#1)', self.lot['id']))
        with self.assertRaisesRegex(decisions.DecisionError, 'production go.*prod-go/1 project='):
            self.ask(question='Go prod acme 11x ? rollback=api:revision', options=options)
        with self.assertRaisesRegex(decisions.DecisionError, 'prod_go_max_hours'):
            self.ask(question=question(self.now, hours=25), options=options)
        with self.assertRaisesRegex(decisions.DecisionError, 'differs from the work item'):
            self.ask(question=question(self.now).replace('release-11x', 'release-11y'), options=options)
        self.assertTrue(self.production()['needs_signature'])

    def test_release_source_lot_requires_a_declaration_at_ask(self):
        # #11164 (relecture) : la provenance release suffit, titre hors gabarit
        options = ['%s=%s' % (o['key'], o['label']) for o in OPTIONS]
        self.db.execute("UPDATE work_items SET title = %s, source = %s WHERE id = %s",
                        ('Mise en production acme 11x', 'release', self.lot['id']))
        with self.assertRaisesRegex(decisions.DecisionError, 'production go.*prod-go/1 project='):
            self.ask(question='Go prod acme 11x ? rollback=api:revision', options=options)
        self.assertTrue(self.production()['needs_signature'])

    def test_ask_forces_owner_signature_and_export_binds_exact_document(self):
        view = self.production()
        self.assertTrue(view['needs_signature'])
        with self.assertRaisesRegex(decisions.DecisionError, 'signed answer'):
            self.answer(view['id'], 'a')
        self.answer(view['id'], 'a', key_path=self.key)
        proof = prod_go.export_proof(self.cfg, self.db, view['id'])
        self.assertEqual(proof['schema'], 'ameesh-prod-go-proof/1')
        signed = json.loads(proof['signed_payload'].split('|', 2)[2])
        data = json.dumps(proof['answer_document'], sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
        self.assertEqual(signed['artifact_hash'], hashlib.sha256(data).hexdigest())
        from ameesh import signing, authority
        self.assertTrue(signing.verify(authority.unb64(proof['public_key']), proof['signed_payload'].encode(), authority.unb64(proof['signature'])))
        prod_go.authorize(self.cfg, self.db, view['id'], project='acme', sha=SHA, operation='release')
        for kw in ({'project': 'other', 'sha': SHA, 'operation': 'release'},
                   {'project': 'acme', 'sha': 'b' * 40, 'operation': 'deploy'}):
            with self.assertRaises(prod_go.ProdGoError):
                prod_go.authorize(self.cfg, self.db, view['id'], **kw)
        with self.assertRaises(prod_go.ProdGoError):
            prod_go.export_proof(self.cfg, self.db, view['id'], now=self.now + 7200)

    def test_production_signature_covers_until_and_short_presign_is_refused(self):
        from ameesh import authority
        view = self.ask(question=question(self.now, hours=2), options=['%s=%s' % (o['key'], o['label']) for o in OPTIONS])
        self.answer(view['id'], 'a', key_path=self.key)
        proof = prod_go.export_proof(self.cfg, self.db, view['id'])
        signed = json.loads(proof['signed_payload'].split('|', 2)[2])
        self.assertGreaterEqual(signed['expires'] / 1e6, prod_go.parse(view['question'], view['options'])['until'])
        other = self.production()
        create = authority.create_approval
        def short(*args, **kwargs):
            return create(*args, **{**kwargs, 'ttl': 60})
        with mock.patch.object(authority, 'create_approval', side_effect=short):
            with self.assertRaisesRegex(decisions.DecisionError, 'exceeds signed approval expiry'):
                self.answer(other['id'], 'a', key_path=self.key)

    def test_signed_migration_only_answer_cannot_deploy_or_merge(self):
        view = self.production()
        self.answer(view['id'], 'c', key_path=self.key)
        prod_go.authorize(self.cfg, self.db, view['id'], project='acme', sha=SHA, operation='migrate')
        for operation in ('deploy', 'release'):
            with self.assertRaisesRegex(prod_go.ProdGoError, 'does not authorize'):
                prod_go.authorize(self.cfg, self.db, view['id'], project='acme', sha=SHA, operation=operation)

    def test_supersession_under_storage_lock_cannot_revoke_an_exported_window(self):
        view = self.production()
        self.answer(view['id'], 'a', key_path=self.key)
        replacement = self.ask(question='Replace current production authority?', supersedes=view['id'], supersedes_option='a')
        with self.assertRaisesRegex(decisions.DecisionError, 'cannot be withdrawn or replaced'):
            self.answer(replacement['id'], 'a', key_path=self.key)
        self.assertEqual(decisions.get(self.db, replacement['id'])['state'], 'pending')
        self.assertIsNone(decisions.get(self.db, view['id'])['superseded_by'])
        prod_go.export_proof(self.cfg, self.db, view['id'])

    def test_pending_and_unsigned_historical_decisions_cannot_be_exported(self):
        view = self.production()
        with self.assertRaises(prod_go.ProdGoError):
            prod_go.export_proof(self.cfg, self.db, view['id'])
        ordinary = self.ask(question='Historical release approval?')
        self.answer(ordinary['id'], 'a')
        with self.assertRaisesRegex(prod_go.ProdGoError, 'not VALID'):
            prod_go.export_proof(self.cfg, self.db, ordinary['id'])

    def test_open_lot_without_pr_ref_signed_decision_allows_release_merge(self):
        from ameesh import work, packet_guard, land
        self.db.execute("UPDATE work_items SET app = 'nexlink' WHERE id = %s", (self.lot['id'],))
        view = self.ask(question=question(self.now).replace('project=acme', 'project=nexlink'), options=['%s=%s' % (o['key'], o['label']) for o in OPTIONS])
        self.answer(view['id'], 'a', key_path=self.key)
        self.assertIsNone(work.get(self.db, self.lot['id']).get('pr_ref'))
        cfg = replace(self.cfg, radar={'projects': {'nexlink': {'repo': '/fixture/acme', 'github': 'manaty/nexlink'}}})
        # home#300 at a3095957ce94c4f19d1d9ba40b48f406abc734b3.
        document = mechanics.compile_document((Path(__file__).parent / 'fixtures/home-300-mecanique.yaml').read_text())
        pr = {'body': 'Production decision: #%d' % view['id'], 'headRefOid': SHA,
              'headRefName': 'release/11x', 'baseRefName': 'main'}
        with mock.patch.object(mechanics, 'configured', return_value=document), mock.patch.object(
                land, '_gh', return_value=SimpleNamespace(returncode=0, stdout=json.dumps([pr]))) as gh:
            result = packet_guard.check_merge(self.db, self.lot['id'], 'release/11x', 'main', SHA,
                                              cfg=cfg, repo='manaty/nexlink')
            self.assertTrue(result['allowed'])
            self.assertEqual(gh.call_args.args[0][:4], ['pr', 'list', '--repo', 'manaty/nexlink'])
            self.assertTrue(packet_guard.check_merge(
                self.db, self.lot['id'], 'release/11x', 'main', SHA,
                cfg=cfg, repo='/fixture/acme')['allowed'])
            with mock.patch.object(land, '_gh', return_value=SimpleNamespace(returncode=0, stdout=json.dumps([{**pr, 'body': ''}]))):
                with self.assertRaisesRegex(packet_guard.PacketGuardError, 'Production decision'):
                    packet_guard.check_merge(self.db, self.lot['id'], 'release/11x', 'main', SHA,
                                             cfg=cfg, repo='manaty/nexlink')
            self.db.execute("UPDATE work_items SET app = 'wrong' WHERE id = %s", (self.lot['id'],))
            # Even a wrongly labelled project with no prod branch must not exempt this repo.
            with self.assertRaisesRegex(packet_guard.PacketGuardError, 'differs from repository'):
                packet_guard.check_merge(self.db, self.lot['id'], 'release/11x', 'main', SHA,
                                         cfg=cfg, repo='manaty/nexlink')


class ReleaseMergeTest(unittest.TestCase):
    def test_packet_exception_cannot_bypass_production_authorization(self):
        from ameesh import packet_guard
        with mock.patch.object(prod_go, 'check_release_merge', side_effect=prod_go.ProdGoError('missing proof')):
            with self.assertRaisesRegex(packet_guard.PacketGuardError, 'missing proof'):
                packet_guard.check_merge(None, 7, 'release/11x', 'main', SHA,
                                         exception='incident', reason='target red')

    def test_radar_cannot_replace_missing_canon(self):
        from ameesh import work
        cfg = SimpleNamespace(radar={'projects': {'acme': {
            'repo': '/fixture/acme', 'github': 'acme/app', 'production_branch': 'main'}}})
        document = mechanics.compile_document(MECHANICS)
        with mock.patch.object(work, 'get', return_value={'app': 'acme'}), mock.patch.object(mechanics, 'configured', return_value=document):
            with self.assertRaisesRegex(prod_go.ProdGoError, 'projects.acme.production.branch'):
                prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA, repo='acme/app')

    def test_radar_divergence_and_canon_without_branch_refuse(self):
        from ameesh import work
        document = mechanics.compile_document((Path(__file__).parent / 'fixtures/home-300-mecanique.yaml').read_text())
        cfg = SimpleNamespace(radar={'projects': {'nexlink': {
            'repo': '/fixture/nexlink', 'github': 'manaty/nexlink', 'production_branch': 'develop'}}})
        missing = mechanics.compile_document(MECHANICS.replace('projects: {}', 'projects:\n  nexlink: {}'))
        for canon, error in ((document, 'differs from compiled canon'), (missing, 'missing projects.nexlink.production.branch')):
            with self.subTest(error=error), mock.patch.object(work, 'get', return_value={'app': 'nexlink'}), mock.patch.object(mechanics, 'configured', return_value=canon), mock.patch.object(prod_go, 'authorize') as authorize:
                with self.assertRaisesRegex(prod_go.ProdGoError, error):
                    prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA, repo='manaty/nexlink')
                authorize.assert_not_called()

    def test_ameesh_release_without_production_is_explicitly_exempt(self):
        from ameesh import work
        document = mechanics.compile_document((Path(__file__).parent / 'fixtures/home-300-mecanique.yaml').read_text())
        self.assertEqual(document.override('ameesh').production_branch, '')
        cfg = SimpleNamespace(radar={'projects': {'ameesh': {
            'repo': '/fixture/ameesh', 'github': 'manaty/ameesh'}}})
        with mock.patch.object(work, 'get', return_value={'app': 'ameesh'}), mock.patch.object(mechanics, 'configured', return_value=document), mock.patch.object(prod_go, 'authorize') as authorize:
            prod_go.check_release_merge(cfg, object(), 7, 'release/1.2.3-coupure-1', 'main', SHA, repo='manaty/ameesh')
            authorize.assert_not_called()
        for value in ('null', 'false', '""', '{}'):
            with self.subTest(value=value), self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(MECHANICS.replace('projects: {}', 'projects:\n  ameesh:\n    production: ' + value))

    def test_missing_production_configuration_refuses_without_authorizing(self):
        from ameesh import work
        cfg = SimpleNamespace(radar={'projects': {'acme': {
            'repo': '/fixture/acme', 'github': 'acme/app'}}})
        document = mechanics.compile_document(MECHANICS)
        with mock.patch.object(work, 'get', return_value={'app': 'acme'}), mock.patch.object(mechanics, 'configured', return_value=document), mock.patch.object(prod_go, 'authorize') as authorize:
            with self.assertRaisesRegex(prod_go.ProdGoError, 'projects.acme.production.branch'):
                prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA,
                                            repo='acme/app')
            authorize.assert_not_called()

    def test_missing_or_ambiguous_open_pr_refuses(self):
        from ameesh import work
        cfg = SimpleNamespace(radar={'projects': {'acme': {'repo': '/fixture/acme', 'github': 'acme/app'}}})
        document = SimpleNamespace(override=lambda project: SimpleNamespace(production_branch='main'))
        with mock.patch.object(work, 'get', return_value={'app': 'acme'}), mock.patch.object(mechanics, 'configured', return_value=document):
            for views in ([], [{}, {}]):
                gh = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(views)))
                with self.subTest(views=views), self.assertRaisesRegex(prod_go.ProdGoError, 'exactly one open'):
                    prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA, repo='acme/app', gh=gh)

    def test_exact_pr_context_is_required(self):
        from ameesh import work
        item = {'app': 'acme', 'pr_ref': None}
        cfg = SimpleNamespace(radar={'projects': {'acme': {'repo': '/fixture/acme', 'github': 'acme/app'}}})
        document = SimpleNamespace(override=lambda project: SimpleNamespace(production_branch='main'))
        pr = {'body': 'Production decision: #123', 'headRefOid': SHA,
              'headRefName': 'release/11x', 'baseRefName': 'main'}
        cases = ({}, {'body': ''}, {'body': 'Production decision: #123\nProduction decision: #456'},
                 {'headRefOid': 'b' * 40}, {'headRefName': 'release/other'}, {'baseRefName': 'develop'})
        for changes in cases:
            gh = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps([{**pr, **changes}])))
            with self.subTest(changes=changes), mock.patch.object(work, 'get', return_value=item), mock.patch.object(mechanics, 'configured', return_value=document), mock.patch.object(prod_go, 'authorize') as authorize:
                if changes:
                    with self.assertRaises(prod_go.ProdGoError):
                        prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA, repo='acme/app', gh=gh)
                    authorize.assert_not_called()
                else:
                    prod_go.check_release_merge(cfg, object(), 7, 'release/11x', 'main', SHA, repo='acme/app', gh=gh)
                    self.assertEqual(authorize.call_args.args[2], '123')
                    self.assertEqual(authorize.call_args.kwargs, dict(project='acme', sha=SHA, operation='release'))

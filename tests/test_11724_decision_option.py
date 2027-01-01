import json
from pathlib import Path
import unittest
from unittest import mock

from ameesh import decisions, freeze_gate, prod_go, work


class DecisionOptionTest(unittest.TestCase):
    def setUp(self):
        self.view = {'id': 42, 'owner': None, 'state': 'pending',
                     'question': 'Autoriser ?', 'project': 'p',
                     'options': [{'key': 'a'}, {'key': 'b'}]}

    def test_shared_request_digest_vectors(self):
        path = Path(__file__).parent / 'vectors' / 'decision_request_digest.json'
        vectors = json.loads(path.read_text(encoding='utf-8'))
        for vector in vectors:
            with self.subTest(id=vector['view']['id']):
                self.assertEqual(decisions.request_digest(vector['view']),
                                 vector['request_digest'])
        reordered = dict(vectors[1]['view'])
        reordered['options'] = list(reversed(reordered['options']))
        self.assertNotEqual(decisions.request_digest(reordered), vectors[1]['request_digest'])

    def test_recorded_unresolved_gate_requires_its_declaration(self):
        sha = 'a' * 40
        template = 'provenance-exit/1 lot=42 sha=%s freeze=next grant=<options>' % sha
        event = {'note': 'validation pending (#6257): ' + json.dumps({
            'gate': 'refused', 'why': 'signed owner decision carrying `%s`' % template})}
        options = [{'key': 'a'}]
        with mock.patch.object(decisions.work, 'events', return_value=[event]):
            with self.assertRaisesRegex(decisions.DecisionError, sha):
                decisions._require_recorded_gate_declaration(object(), {'id': 42}, 'Question ?', options)
            decisions._require_recorded_gate_declaration(
                object(), {'id': 42}, template.replace('<options>', 'a'), options)
            with self.assertRaises(decisions.DecisionError):
                decisions._require_recorded_gate_declaration(
                    object(), {'id': 42}, template.replace('<options>', 'a').replace(sha, 'b' * 40), options)
        with mock.patch.object(decisions.work, 'events', return_value=[]):
            decisions._require_recorded_gate_declaration(object(), {'id': 42}, 'Question ?', options)
        with mock.patch.object(decisions.work, 'events', return_value=[
                {'note': 'qa → validated — review quorum (#4423)'}, event]):
            decisions._require_recorded_gate_declaration(object(), {'id': 42}, 'Question ?', options)

    def test_freeze_refusal_is_recorded_and_success_clears_it(self):
        sha = 'a' * 40
        declaration = 'provenance-exit/1 lot=42 sha=%s freeze=next grant=<options>' % sha
        reason = 'freeze refused: signed decision carrying `%s`' % declaration
        store = mock.MagicMock()
        store.work.get.return_value = {'state': 'build'}
        with mock.patch.object(freeze_gate, '_milestone', side_effect=work.WorkError(reason)), \
             mock.patch.object(freeze_gate.storage, 'of', return_value=store):
            with self.assertRaises(work.WorkError):
                freeze_gate.milestone(object(), 42, 'frozen', sha=sha, actor='agent')
        args = store.work.note.call_args.args
        self.assertEqual(json.loads(args[2].split(': ', 1)[1])['sha'], sha)
        refusal = {'note': args[2]}
        with mock.patch.object(decisions.work, 'events', return_value=[refusal]):
            with self.assertRaises(decisions.DecisionError):
                decisions._require_recorded_gate_declaration(object(), {'id': 42}, 'Question ?', [])
        with mock.patch.object(decisions.work, 'events', return_value=[
                {'note': 'freeze succeeded (#11724)'}, refusal]):
            decisions._require_recorded_gate_declaration(object(), {'id': 42}, 'Question ?', [])

    def test_option_shaped_free_answer_refused_before_signing(self):
        with mock.patch.object(decisions, 'get', return_value=self.view), \
             mock.patch.object(decisions, '_sign') as sign:
            for answer in ('a — texte', 'a) texte', 'a: texte'):
                with self.subTest(answer=answer), self.assertRaisesRegex(
                        decisions.DecisionError, 'utiliser l.option : ameesh decide 42 a'):
                    decisions.answer(None, object(), 42, answer, human='human:x',
                                     channel='cli', signed=True)
            sign.assert_not_called()

    def test_other_free_answers_are_not_mistaken_for_options(self):
        with mock.patch.object(decisions, 'get', return_value=self.view), \
             mock.patch.object(prod_go, 'validate_request', side_effect=RuntimeError('next step')):
            for answer in ('ab', 'non a'):
                with self.subTest(answer=answer), self.assertRaisesRegex(RuntimeError, 'next step'):
                    decisions.answer(None, object(), 42, answer, human='human:x',
                                     channel='cli')

    def test_expect_rechecked_under_lock_before_signing(self):
        view = {**self.view, 'lot': None, 'needs_signature': True}
        changed = {**view, 'question': 'Question modifiée ?'}
        db = mock.MagicMock()
        tx = db.transaction.return_value.__enter__.return_value
        with mock.patch.object(decisions, 'get', side_effect=[view, changed]), \
             mock.patch.object(decisions.storage, 'is_remote', return_value=False), \
             mock.patch.object(decisions, '_refresh_return_gate'), \
             mock.patch.object(decisions, 'human_account_proof', return_value=None), \
             mock.patch.object(decisions, '_sign') as sign, \
             mock.patch.object(prod_go, 'validate_request', return_value=None), \
             mock.patch.object(prod_go, 'validate_op_request', return_value=None):
            with self.assertRaisesRegex(decisions.DecisionError, '--expect digest differs'):
                decisions.answer(None, db, 42, 'a', human='human:x', channel='cli',
                                 signed=True, expect=decisions.request_digest(view))
            tx.query.assert_called_once()
            sign.assert_not_called()

    def test_matching_expect_reaches_signing(self):
        view = {**self.view, 'lot': None, 'needs_signature': True}
        db = mock.MagicMock()
        with mock.patch.object(decisions, 'get', return_value=view), \
             mock.patch.object(decisions.storage, 'is_remote', return_value=False), \
             mock.patch.object(decisions, '_refresh_return_gate'), \
             mock.patch.object(decisions, 'human_account_proof', return_value=None), \
             mock.patch.object(decisions, '_sign', side_effect=RuntimeError('sign')) as sign, \
             mock.patch.object(prod_go, 'validate_request', return_value=None), \
             mock.patch.object(prod_go, 'validate_op_request', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'sign'):
                decisions.answer(None, db, 42, 'a', human='human:x', channel='cli',
                                 signed=True, expect=decisions.request_digest(view))
            sign.assert_called_once()

    def test_free_answer_does_not_release_waiting_lot(self):
        view = {**self.view, 'state': 'answered', 'lot': 17,
                'answer': {'option': None, 'text': 'autre réponse'}}
        with mock.patch.object(decisions.work, 'get', return_value={'state': 'waiting_human'}), \
             mock.patch.object(decisions.work, 'move') as move:
            result = decisions._release_lot(object(), view, actor='human:x', note='answer')
            self.assertFalse(result['moved'])
            self.assertEqual(result['state'], 'waiting_human')
            move.assert_not_called()


if __name__ == '__main__':
    unittest.main()

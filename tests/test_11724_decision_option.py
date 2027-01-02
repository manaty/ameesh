import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import unittest
from unittest import mock

from ameesh import decisions, prod_go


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

    def test_free_answer_releases_waiting_lot_including_replay(self):
        view = {**self.view, 'state': 'answered', 'lot': 17, 'previous_state': 'build',
                'answer': {'option': None, 'text': 'autre réponse'}}
        for replay in (False, True):
            with self.subTest(replay=replay), \
                 mock.patch.object(decisions.work, 'get', return_value={'state': 'waiting_human'}), \
                 mock.patch.object(decisions.storage, 'of') as storage, \
                 mock.patch.object(decisions.work, 'development_transitions', return_value={'waiting_human': ['build']}), \
                 mock.patch.object(decisions.work, 'move') as move:
                storage.return_value.decisions.pending_for_lot.return_value = []
                result = decisions._release_lot(object(), view, actor='human:x', note='answer', replay=replay)
                self.assertTrue(result['moved'])
                self.assertEqual(result['state'], 'build')
                move.assert_called_once()

    def test_cli_reports_free_answer_and_release(self):
        view = {**self.view, 'state': 'answered', 'answer': {
            'option': None, 'text': 'autre réponse', 'by': 'human:x', 'channel': 'cli'}}
        result = {'decision': view, 'lot': {'lot': 17, 'state': 'build', 'moved': True}}
        output = io.StringIO()
        with mock.patch.object(decisions, '_open'), \
             mock.patch.object(decisions, 'answering_human') as who, \
             mock.patch.object(decisions, 'answer', return_value=result), \
             redirect_stdout(output):
            who.return_value.human = 'human:x'
            who.return_value.channel = 'cli'
            self.assertEqual(decisions.cmd_answer(object(), ['42', 'autre réponse']), 0)
        self.assertIn('decision #42 answered in free text (no option); work item #17 returns to build', output.getvalue())


if __name__ == '__main__':
    unittest.main()

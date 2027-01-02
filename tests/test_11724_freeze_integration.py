import json

from ameesh import decisions, work
from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class FreezeDecisionIntegrationTest(_ActivationFixture, PgTestCase):
    def test_refusal_then_success_releases_signed_request(self):
        declaration = ('provenance-exit/1 lot=%s sha=%s freeze=next grant=<options>'
                       % (self.lot, self.frozen))

        def refused(tx, milestone, after_commit):
            raise work.WorkError('freeze refused: signed decision carrying `%s`' % declaration)

        with self.assertRaises(work.WorkError):
            self.freeze(hook=refused)
        events = work.events(self.db, self.lot, limit=None)
        refusal = next(e for e in events if e['note'].startswith('validation pending (#6257): '))
        self.assertFalse(any(e['note'] == 'freeze succeeded (#11724)' for e in events))
        detail = json.loads(refusal['note'].split(': ', 1)[1])
        self.assertEqual(detail['sha'], self.frozen)
        self.assertFalse([m for m in work.milestones(self.db, self.lot) if m['kind'] == 'frozen'])
        args = dict(requester='author', lot=str(self.lot), question='Autoriser ?',
                    options=['a=Oui', 'b=Non'], needs_signature=True)
        with self.assertRaisesRegex(decisions.DecisionError, 'recorded review gate'):
            decisions.ask(self.cfg, self.db, **args)
        self.freeze(hook=lambda tx, milestone, after_commit: None)
        events = work.events(self.db, self.lot, limit=None)
        success = next(e for e in events if e['note'] == 'freeze succeeded (#11724)')
        self.assertGreater(success['id'], refusal['id'])
        result = decisions.ask(self.cfg, self.db, **args)
        self.assertTrue(result['needs_signature'])

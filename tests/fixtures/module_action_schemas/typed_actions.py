# SPDX-License-Identifier: AGPL-3.0-only
"""#9650 fixture: a module whose action connector declares ``ACTION_SCHEMAS``.

Imports only the public connector surface. The outbox directory is read
from ``TYPED_ACTIONS_OUTBOX`` (the connector takes no option); a subject
``fail`` is a certain failure, so the gate settles it ``failed``.
"""
import json
import os
from pathlib import Path

from ameesh.public.connectors import Outcome

NAME = 'typed-actions'
TYPES = ()


def descriptor(options=None):
    return dict(types=[], schemas={}, rules=[])


class MailConnector:
    name = 'typed-mail'
    dedupe = 'guaranteed'

    def classify(self, operation, args):
        raise AssertionError('the canon must classify module operations')

    def _path(self, action):
        return Path(os.environ['TYPED_ACTIONS_OUTBOX']) / action.action_id

    def execute(self, action, idempotency_key):
        if action.args.get('subject') == 'fail':
            return Outcome.failed('mailbox refused the message')
        path = self._path(action)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(action.args, target=action.target,
                                        operation=action.operation)), encoding='utf-8')
        return Outcome.confirmed(str(path))

    def reconcile(self, action):
        path = self._path(action)
        return Outcome.confirmed(str(path)) if path.exists() else None


ACTION_CONNECTORS = {'typed-mail': MailConnector}

ACTION_SCHEMAS = {
    'typed-mail': {
        'send': {
            'args': {
                'type': 'object',
                'properties': {
                    'to': {'type': 'string', 'pattern': '^[^@ ]+@[^@ ]+$'},
                    'subject': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                    'body': {'type': 'string'},
                    'cc': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 5},
                },
                'required': ['to', 'subject'],
                'additionalProperties': False,
            },
            'target': 'mailbox:{to}',
            'class': 'reversible',
            'description': 'Send one email from the team mailbox.',
        },
        'archive': {
            'args': {
                'type': 'object',
                'properties': {'message': {'type': 'integer', 'minimum': 1}},
                'required': ['message'],
                'additionalProperties': False,
            },
            'target': 'message:{message}',
            'class': 'reversible',
            'description': 'Archive one received message.',
        },
    },
}

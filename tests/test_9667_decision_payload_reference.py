# SPDX-License-Identifier: AGPL-3.0-only
"""#9667 : une référence entière sous `payload.decision` n'est pas une décision.

La restauration du lot #2 a recopié la référence de fil (`meta.decision`) sous
la clé de l'objet décision, dans quatre courriers. `dict(237657)` levait
`'int' object is not iterable` et `ameesh debit` perdait tout l'historique des
décisions (`owner decisions unreadable`).
"""
from __future__ import annotations

import json

from ameesh import decisions

from .test_l124_decisions import _Base


class PayloadReferenceTest(_Base):
    def test_a_reference_is_not_read_as_a_decision(self):
        view = decisions.view_of({'id': 1, 'closed_ts': 10,
                                  'payload': {'lot': '8531', 'decision': 237657}})
        self.assertEqual(view['state'], 'closed')
        self.assertEqual(view['question'], '')
        self.assertEqual(view['options'], [])
        self.assertIsNone(view['answer'])

    def test_history_still_returns_the_other_decisions(self):
        broken = self.ask()
        healthy = self.ask(question='Et la date de livraison ?', options=[])
        self.answer(broken['id'], 'a')
        self.answer(healthy['id'], 'b')
        # La forme restaurée : une référence entière, pas l'objet de la demande.
        self.db.execute(
            "UPDATE agent_mailbox SET payload = %s::jsonb WHERE id = %s",
            (json.dumps({'lot': str(self.lot['id']), 'decision': broken['id']}),
             broken['id']))
        closed = decisions.history(self.db)
        self.assertEqual([row['id'] for row in closed], [healthy['id']])
        self.assertEqual([row['state'] for row in closed], ['answered'])

# SPDX-License-Identifier: AGPL-3.0-only
"""An unplaced human session gets its responsible without a runner."""
import os

from ameesh import registry, work
from .test_canon import commit_all
from .test_l42_plusieurs_canons import _DeuxCanons


class ExternalResponsibleTest(_DeuxCanons):
    def test_unplaced_external_sync_and_assignment(self):
        os.remove(os.path.join(self.a, 'placements/a1.md'))
        os.remove(os.path.join(self.a, 'placements/a2.md'))
        commit_all(self.a, 'unplaced sessions')
        registry.upsert(self.db, 'a1', host='other-host', mode='externe')
        registry.upsert(self.db, 'a2', host='other-host', mode='execute')
        before = self.row('a1')
        self.sync_a()
        external = self.row('a1')
        self.assertEqual(external['responsible'], 'human:alice')
        for field in ('host', 'mode', 'placement_ok', 'placement_ref', 'status'):
            self.assertEqual(external[field], before[field])
        self.assertIsNone(self.row('a2')['responsible'])
        lot = work.add(self.db, title='external assignment')
        assigned = work.assign(self.db, lot['id'], 'a1', externe=True)
        self.assertEqual(assigned['item']['assignee'], 'a1')

# SPDX-License-Identifier: AGPL-3.0-only
"""#11716 : l'exécutant de staging publie son tick pendant une étape longue.

Le 01/01/2027, l'étape « agents redemarrer » a attendu la borne de drainage
d'un runner d'AG3 ; le tick d'exécutant (un service oneshot du minuteur) ne
repartait pas, et staging-components lisait un « tick périmé ».
"""
from __future__ import annotations

import inspect
import threading
import time
import unittest
from unittest import mock

from tests import support  # noqa: F401 — isole l'environnement du poste
from ameesh import staging_executor as se


class ReadinessHeartbeatTest(unittest.TestCase):
    def test_republishes_until_stopped(self):
        stop = threading.Event()
        calls = []
        with mock.patch.object(se, 'publish_sequence_readiness',
                               side_effect=lambda *a, **k: calls.append(a)):
            # période plancher d'1 s : deux publications en ~2,5 s
            t = threading.Thread(target=se._readiness_heartbeat,
                                 args=('db', 'cfg', {'role': 'r'}, None,
                                       {'d': 1}, stop, 0.01))
            t.start()
            time.sleep(2.5)
            stop.set()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[0], ('db', 'cfg', {'role': 'r'}, None, {'d': 1}))
        n = len(calls)
        time.sleep(1.2)
        self.assertEqual(len(calls), n)  # plus rien après l'arrêt

    def test_default_period_is_the_report_period(self):
        stop = threading.Event()
        waits = []
        stop.wait = lambda timeout: waits.append(timeout) or True
        se._readiness_heartbeat('db', 'cfg', {}, None, {}, stop)
        self.assertEqual(waits, [se.SEQUENCE_REPORT_S])
        self.assertLess(se.SEQUENCE_REPORT_S, 3600.0)  # EXECUTOR_TICK_MAX_S

    def test_attempt_runs_and_joins_the_heartbeat(self):
        source = inspect.getsource(se.tick)
        self.assertIn('target=_readiness_heartbeat', source)
        self.assertIn('renewal_stop),', source)
        self.assertIn('heartbeat.join()', source)


if __name__ == '__main__':
    unittest.main()

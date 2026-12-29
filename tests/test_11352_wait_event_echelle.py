# SPDX-License-Identifier: AGPL-3.0-only
"""#11352 : la borne d'attente de `GateWrapperTest.wait_event/wait_count` est
assez large pour le job psycopg de la CI (`scaled` = 1) et suit l'échelle du
banc sous psql (`scaled`, #5629)."""
from __future__ import annotations

import unittest
from unittest import mock

from . import support
from . import test_1256_ci_runners as runners


class WaitEventScaleTest(unittest.TestCase):
    def test_wait_event_deadline_scales_with_the_bench(self):
        # L'événement n'arrive qu'après l'ancienne borne fixe de 6 s, mais
        # avant la nouvelle borne de 30 s, à l'échelle réelle du job psycopg
        # de la CI (`AMEESH_TEST_TIME_SCALE` absent : `scaled` = 1).
        now = [0.0]

        class Clock:
            @staticmethod
            def monotonic():
                return now[0]

            @staticmethod
            def sleep(delay):
                now[0] += delay

        def events():
            return "start\n" if now[0] >= 7.0 else ""

        wrapper = runners.GateWrapperTest()
        with mock.patch.object(runners, "time", Clock), \
                mock.patch.object(support, "TIME_SCALE", 1.0), \
                mock.patch.object(wrapper, "events_now", events):
            self.assertTrue(wrapper.wait_event("start"))

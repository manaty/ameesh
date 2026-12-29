# SPDX-License-Identifier: AGPL-3.0-only
"""#11352 : la borne d'attente de `GateWrapperTest.wait_event/wait_count` est
mise à l'échelle du banc (`scaled`, #5629), comme les autres attentes de
sous-processus des tests."""
from __future__ import annotations

import unittest
from unittest import mock

from . import support
from . import test_1256_ci_runners as runners


class WaitEventScaleTest(unittest.TestCase):
    def test_wait_event_deadline_scales_with_the_bench(self):
        # L'événement n'arrive qu'après la borne fixe de 6 s, mais avant la
        # borne échelonnée (30 s sous psql) : vert seulement si wait_event
        # passe par `scaled`.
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
                mock.patch.object(support, "TIME_SCALE", 5.0), \
                mock.patch.object(wrapper, "events_now", events):
            self.assertTrue(wrapper.wait_event("start"))

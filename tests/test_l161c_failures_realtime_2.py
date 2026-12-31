# SPDX-License-Identifier: AGPL-3.0-only
"""L161c, part 2 des cas du veilleur (#11558) : voir `WATCHER_MODULES`."""
from __future__ import annotations

import unittest

from . import test_l161c_failures_realtime as l161c
from .support import PgTestCase


class WatcherTest(l161c.Veille, PgTestCase):
    part = 1


if __name__ == "__main__":
    unittest.main()

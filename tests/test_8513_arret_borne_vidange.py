# SPDX-License-Identifier: AGPL-3.0-only
"""#8513 : la borne d'arrêt des redémarrages roulants suit la borne annoncée.

Au premier SIGTERM, le runner annonce « at most <drain_seconds>s » : c'est la
borne de `Config.drain_seconds` (1800 s par défaut), sous le `TimeoutStopSec`
de l'unité. Les défauts de 300 s par unité et 900 s pour l'étape (#6528/#6537)
faisaient envoyer le second signal — arrêt immédiat du tour — bien avant cette
annonce : le 28/11 à 10:29Z, deux tours ont été perdus à 301 s.
"""
from __future__ import annotations

from pathlib import Path
import re
import unittest

from tests import support  # noqa: F401 — isole l'environnement du poste
from ameesh.config import Config

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = (ROOT / 'deploy/mise-a-jour/vm.sh',
           ROOT / 'deploy/mise-a-jour/poste.sh')


def _default(source: str, name: str) -> int:
    pattern = (r'^' + re.escape(name) + r'=\$\{' + re.escape(name)
               + r':-(\d+)\}$')
    match = re.search(pattern, source, re.MULTILINE)
    if match is None:
        raise AssertionError('%s sans défaut littéral' % name)
    return int(match.group(1))


class StopBoundTest(unittest.TestCase):
    def test_default_bound_is_the_announced_drain(self):
        announced = int(Config().drain_seconds)
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                source = script.read_text(encoding='utf-8')
                self.assertEqual(_default(source, 'ARRET_BORNE'), announced)
                # L'ancien défaut de 300 s coupait un tour encore en drainage.
                self.assertGreater(announced, 300)

    def test_no_default_budget_below_the_announced_bound(self):
        """0 = pas de plafond d'étape ; un plafond plus court que la borne
        annoncée couperait encore un tour en drainage sur la deuxième unité."""
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                source = script.read_text(encoding='utf-8')
                self.assertEqual(_default(source, 'ARRET_BUDGET'), 0)

    def test_unit_timeout_leaves_room_above_the_bound(self):
        unit = (ROOT / 'deploy/systemd/ameesh-runner-agent@.service'
                ).read_text(encoding='utf-8')
        timeout = re.search(r'^TimeoutStopSec=(\d+)min$', unit, re.MULTILINE)
        self.assertIsNotNone(timeout)
        self.assertGreaterEqual(int(timeout.group(1)) * 60,
                                int(Config().drain_seconds) + 300)


if __name__ == '__main__':
    unittest.main()

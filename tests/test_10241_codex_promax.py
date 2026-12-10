# SPDX-License-Identifier: AGPL-3.0-only
"""#10241 — forfait Codex « promax » : semaine seule, comme pro.

Relevé réel (AG2, 2026-12-10 20:42Z) : primary 2 %/10080 min, secondary null,
plan_type "promax". La garde #2843 n'exemptait que {"pro"} : l'échantillon
tronqué levait IncompleteCodexGauges (« short window ») et le compte restait
en limite.
"""
from __future__ import annotations

import os
import unittest

from ameesh import accounts, codex_gauges

from .test_cost import Sandbox
from .test_2839_codex_account_gauges import journal
from .test_3044_codex_at_rest import declared_codex
from datetime import datetime, timezone


def week_only(now, plan, used=2):
    return {"timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "payload": {"rate_limits": {
                "plan_type": plan, "credits": {"has_credits": True},
                "primary": {"used_percent": used, "window_minutes": 10080,
                            "resets_at": now + 7 * 86400},
                "secondary": None}}}


class PromaxTest(Sandbox, unittest.TestCase):
    def _evaluate(self, plan):
        home = os.path.join(self.tmp_cost, "compte-codex")
        sessions = os.path.join(home, "sessions")
        declared_codex(home, plan)
        profile = accounts.parse(
            {"codex": [{"name": "primaire", "path": home}]})["codex"][0]
        for i in range(codex_gauges.MAX_FILES + 2):
            journal(sessions, "s-%d" % i, week_only(self.now, plan),
                    mtime=self.now - i)
        return accounts.evaluate(self.book(), profile, [profile], self.now,
                                 record=False)

    def test_promax_week_only_truncated_sample_is_usable(self):
        result = self._evaluate("promax")
        self.assertTrue(result.ok, result.reason)
        self.assertFalse(result.hard)
        self.assertEqual({g.key: g.used for g in result.gauges},
                         {"codex-10080min": 0.02})

    def test_team_week_only_truncated_sample_is_still_refused(self):
        result = self._evaluate("team")
        self.assertFalse(result.ok)
        self.assertIn("short window", result.reason)


if __name__ == "__main__":
    unittest.main()

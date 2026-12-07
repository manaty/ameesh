# SPDX-License-Identifier: AGPL-3.0-only
"""#9966 — an exhausted GitHub quota is never read as an invalid gh token.

`gh auth status` says « The token in … is invalid » whenever its /user call
fails, a 403 of quota included: the sentinel confirms with
`gh api rate_limit` (outside the quota) before a `failing` verdict.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import sentinel

NOW = 1_800_000_000.0
INVALID = ("github.com\n  X Failed to log in to github.com account x (/h/.config/gh/hosts.yml)\n"
           "  - The token in /h/.config/gh/hosts.yml is invalid.\n"
           "  - To re-authenticate, run: gh auth login -h github.com")
CFG = SimpleNamespace(host="h1", accounts={}, credential_sentinel={"probes": ["gh"]})


def _gh(rate_limit):
    calls = []

    def run(argv, output=False):
        calls.append(argv)
        if argv[:3] == ["gh", "auth", "status"]:
            return 1, INVALID
        return rate_limit
    return run, calls


class GhQuotaTest(unittest.TestCase):
    def setUp(self):
        which = mock.patch.object(sentinel.shutil, "which", return_value="/bin/gh")
        which.start()
        self.addCleanup(which.stop)

    def test_invalid_wording_with_quota_exhausted_is_unknown(self):
        run, calls = _gh((0, '{"resources": {"core": {"remaining": 0}}}'))
        v = sentinel.probe_all(CFG, NOW, run, environ={"GH_TOKEN": "T"})[0]
        self.assertEqual(v.state, "unknown")
        self.assertIn("quota", v.reason)
        self.assertNotIn("gh auth login", v.text())
        self.assertEqual(calls[-1], ["gh", "api", "--hostname", "github.com", "rate_limit"])

    def test_a_real_invalid_token_stays_failing(self):
        run, _ = _gh((1, "gh: Bad credentials (HTTP 401)"))
        v = sentinel.probe_all(CFG, NOW, run, environ={"GH_TOKEN": "T"})[0]
        self.assertEqual(v.state, "failing")
        self.assertIn("gh auth login -h github.com", v.text())

    def test_output_speaking_of_quota_is_never_a_refusal(self):
        for out in ("HTTP 403: API rate limit exceeded for user ID 16659140.",
                    "You have exceeded a secondary rate limit",
                    "HTTP 401: Bad credentials\nX-RateLimit-Remaining: 0",
                    "HTTP 429: Too Many Requests"):
            self.assertIsNone(sentinel.refused(out), out)
            v = sentinel.probe_cli("gh", ["gh", "auth", "status"], "fix",
                                   mock.Mock(return_value=(1, out)))
            self.assertEqual(v.state, "unknown", out)
        self.assertEqual(sentinel.refused("HTTP 401: Bad credentials"), "http 401")

    def test_healthy_probe_does_not_run_the_confirmation(self):
        run = mock.Mock(return_value=(0, "Logged in"))
        v = sentinel.probe_all(CFG, NOW, run, environ={"GH_TOKEN": "T"})[0]
        self.assertEqual(v.state, "healthy")
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()

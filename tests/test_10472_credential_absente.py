# SPDX-License-Identifier: AGPL-3.0-only
"""#10472 — un login neuf après une absence de credential lève l'échec.

Incident AG3 du 14/12 : codex/primaire en échec (401, empreinte A) ; pendant
le nouveau login, `auth.json` absent : la sonde écrit « no credentials file »
sans empreinte, ce qui efface A. Le fichier neuf (B) ne pouvait plus prouver
qu'il était neuf : « no new credential since the last failure », agent
`auth_blocked` jusqu'au geste manuel. Un échec sans credential porte désormais
l'empreinte `ABSENT`, et toute credential présente ensuite la lève.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import accounts, sentinel

NOW = 1_800_000_000.0


def _failing(fp):
    return {"state": "failing", "source": "sentinel", "failures": 2,
            "failing_since_ts": NOW - 900, "checked_ts": NOW - 300,
            "last_failure_ts": NOW - 300, "failing_fingerprint": fp}


def _check(current, verdict):
    cfg = SimpleNamespace(host="h1", accounts={}, credential_sentinel={})
    creds = mock.Mock()
    creds.health.return_value = current
    creds.report.return_value = {"state": "healthy", "previous": "failing"}
    with mock.patch.object(sentinel, "probe_all", return_value=[verdict]), \
            mock.patch("ameesh.storage.of", return_value=SimpleNamespace(credentials=creds)):
        return sentinel.check(cfg, object(), now=NOW), creds


class AbsentCredentialTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ameesh-10472-")
        self.profile = accounts.Profile("codex", "primaire", path=self.home)

    def _write(self, auth):
        with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as fh:
            json.dump(auth, fh)

    def test_missing_file_failure_carries_absent(self):
        v = sentinel.probe_codex(self.profile, NOW)
        self.assertEqual((v.state, v.fingerprint), ("failing", sentinel.ABSENT))
        self._write({"tokens": {}})
        v = sentinel.probe_codex(self.profile, NOW)
        self.assertEqual((v.state, v.fingerprint), ("failing", sentinel.ABSENT))

    def test_fresh_login_after_absence_clears(self):
        missing = sentinel.probe_codex(self.profile, NOW)
        _rows, creds = _check({"primaire": _failing(sentinel._digest("A"))}, missing)
        # the failing report records ABSENT, not None
        self.assertEqual(creds.report.call_args[1]["fingerprint"], sentinel.ABSENT)
        self._write({"tokens": {"refresh_token": "B"}})
        fresh = sentinel.probe_codex(self.profile, NOW)
        rows, creds = _check({"primaire": _failing(sentinel.ABSENT)}, fresh)
        self.assertEqual(creds.report.call_args[0][3], "healthy")
        self.assertEqual(rows[0]["state"], "healthy")
        self.assertNotIn("kept", rows[0])

    def test_healthy_without_fingerprint_still_no_proof(self):
        rows, creds = _check({"primaire": _failing(sentinel.ABSENT)},
                             sentinel.Verdict("codex", "primaire", "healthy", "ok"))
        creds.report.assert_not_called()
        self.assertIn("no new credential", rows[0]["kept"])

    def test_claude_missing_store_not_logged_in_carries_absent(self):
        profile = accounts.Profile("claude", "a", path=self.home)
        with mock.patch.object(sentinel.shutil, "which", return_value="/bin/claude"):
            v = sentinel.probe_claude(profile, NOW, run=lambda *a, **k: (
                1, json.dumps({"loggedIn": False})))
        self.assertEqual((v.state, v.fingerprint), ("failing", sentinel.ABSENT))

    def test_missing_api_key_carries_absent(self):
        profile = accounts.Profile("codex", "k", kind="api_key_env", env="K_10472")
        v = sentinel.probe_codex(profile, NOW, environ={})
        self.assertEqual((v.state, v.fingerprint), ("failing", sentinel.ABSENT))


if __name__ == "__main__":
    unittest.main()

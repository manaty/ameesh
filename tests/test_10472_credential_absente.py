# SPDX-License-Identifier: AGPL-3.0-only
"""#10472 — un login neuf après une absence de credential lève l'échec.

Incident AG3 du 14/12 : codex/primaire en échec (401, empreinte A) ; pendant
le nouveau login, `auth.json` absent : la sonde écrit « no credentials file »
sans empreinte, ce qui efface A. Le fichier neuf (B) ne pouvait plus prouver
qu'il était neuf : « no new credential since the last failure », agent
`auth_blocked` jusqu'au geste manuel. Un échec sans credential porte désormais
l'empreinte `ABSENT` ; le stockage garde celle d'une credential déjà refusée
(revue ameesh-cx2 #255377) : A → absence → A reste en échec, A → absence → B
guérit. Une ligne `failing` sans empreinte (ancienne sonde, comptes déjà
touchés) ne se lève pas sur un jugement local : le geste `ameesh accounts
login` (empreinte avant ≠ après) la lève (revue #255385, option b).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import accounts, login_cli, sentinel
from ameesh.storage.postgres import credentials as pg_credentials
from tests.support import PgTestCase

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


class AbsenceKeepsRefusedFingerprintTest(PgTestCase):
    """Le stockage : une absence ne remplace jamais l'empreinte refusée."""

    def setUp(self):
        super().setUp()
        self.db.execute("delete from credential_health")
        self.creds = pg_credentials.Credentials(self.db)
        self.home = tempfile.mkdtemp(prefix="ameesh-10472-pg-")
        self.profile = accounts.Profile("codex", "primaire", path=self.home)
        self.cfg = SimpleNamespace(host="h1", accounts={}, credential_sentinel={})

    def _probe(self, token=None):
        path = os.path.join(self.home, "auth.json")
        if token is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"tokens": {"refresh_token": token}}, fh)
        verdict = sentinel.probe_codex(self.profile, NOW)
        with mock.patch.object(sentinel, "probe_all", return_value=[verdict]), \
                mock.patch("ameesh.storage.of",
                           return_value=SimpleNamespace(credentials=self.creds)), \
                mock.patch("ameesh.relay.probe_credentials", return_value=[]):
            return sentinel.check(self.cfg, self.db, now=NOW)[0]

    def _refused(self, token):
        self.creds.report("h1", "codex", "primaire", "failing", reason="http 401",
                          source="turn", fingerprint=sentinel._digest(token))

    def _fingerprint(self):
        return self.creds.health("h1", "codex")["primaire"]["failing_fingerprint"]

    def test_constant_matches_the_sentinel(self):
        self.assertEqual(pg_credentials.ABSENT, sentinel.ABSENT)

    def test_refused_then_absent_then_restored_stays_failing(self):
        self._refused("A")
        self.assertEqual(self._probe(None)["state"], "failing")
        self.assertEqual(self._fingerprint(), sentinel._digest("A"))
        row = self._probe("A")
        self.assertEqual(row["state"], "failing")
        self.assertIn("no new credential", row["kept"])

    def test_refused_then_absent_then_fresh_login_clears(self):
        self._refused("A")
        self._probe(None)
        self.assertEqual(self._probe("B")["state"], "healthy")
        self.assertEqual(self.creds.health("h1", "codex")["primaire"]["state"], "healthy")

    def test_first_failure_absent_then_any_credential_clears(self):
        self.assertEqual(self._probe(None)["state"], "failing")
        self.assertEqual(self._fingerprint(), sentinel.ABSENT)
        self.assertEqual(self._probe("A")["state"], "healthy")

    def test_a_refusal_after_an_absence_records_its_fingerprint(self):
        self._probe(None)
        self._refused("B")
        self.assertEqual(self._fingerprint(), sentinel._digest("B"))

    def test_null_failure_then_absence_then_login(self):
        # ligne laissée par l'ancienne sonde : failing, sans empreinte
        self.creds.report("h1", "codex", "primaire", "failing",
                          reason="no credentials file", source="sentinel")
        self.assertIsNone(self._fingerprint())
        self._probe(None)
        self.assertIsNone(self._fingerprint())
        # un login B hors `ameesh accounts login` : la sonde locale ne lève rien
        row = self._probe("B")
        self.assertEqual(row["state"], "failing")
        self.assertIn("no new credential", row["kept"])
        # le geste `ameesh accounts login` (avant : absent, après : B) le lève
        cfg = SimpleNamespace(host="h1", accounts={})
        request = SimpleNamespace(harness="codex", account="primaire")
        verdict = sentinel.probe_codex(self.profile, NOW)
        with mock.patch("ameesh.storage.of",
                        return_value=SimpleNamespace(credentials=self.creds)), \
                mock.patch.object(login_cli, "probe_health", return_value=verdict):
            state = login_cli.health_report(self.db, cfg, self.profile, request,
                                            credential_before=None)
        self.assertEqual(state, "healthy")
        self.assertEqual(self.creds.health("h1", "codex")["primaire"]["state"], "healthy")

    def test_login_reinstalling_the_refused_credential_stays_failing(self):
        self._refused("A")
        self._probe(None)
        self._probe("A")
        cfg = SimpleNamespace(host="h1", accounts={})
        request = SimpleNamespace(harness="codex", account="primaire")
        verdict = sentinel.probe_codex(self.profile, NOW)
        with mock.patch("ameesh.storage.of",
                        return_value=SimpleNamespace(credentials=self.creds)), \
                mock.patch.object(login_cli, "probe_health", return_value=verdict):
            state = login_cli.health_report(self.db, cfg, self.profile, request,
                                            credential_before=None)
        self.assertEqual(state, "failing")
        self.assertEqual(self.creds.health("h1", "codex")["primaire"]["state"], "failing")


if __name__ == "__main__":
    unittest.main()

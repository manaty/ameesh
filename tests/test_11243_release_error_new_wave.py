# SPDX-License-Identifier: AGPL-3.0-only
"""#11243 : une nouvelle vague de libération ouvre un nouvel épisode d'échec.

Constat (relecture #11233) : `finish_transition` gardait `release_error_since`
pour le même état, mais `undrain`, `expire_returns` et `reopen_return`
avançaient `release_epoch` sans effacer l'erreur de l'époque précédente. Une
séquence échec(busy) → nouvelle vague → échec(busy) gardait donc le début de
l'ancienne vague (et l'alerte affichait un âge qui courait depuis celle-ci).
Attendu : la nouvelle vague efface l'erreur d'époque précédente et le début ;
le nouvel échec obtient un `release_error_since` strictement postérieur.
"""
from __future__ import annotations

import unittest

from ameesh import storage

from tests.support import PgTestCase


class ReleaseErrorNewWaveTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM host_lifecycle")
        self.api = storage.of(self.db).host_lifecycle
        self.api.drain("vm", actor="human:op", close_claims=True)

    def fail_busy(self):
        control = self.api.get("vm")
        return self.api.finish_transition(
            "vm", control["generation"], "busy",
            release_epoch=control["release_epoch"], actor="worker",
            detail={}, error="DbError: server closed the connection (pid 1)")

    def assert_cleared(self, control):
        self.assertIsNone(control["release_error"])
        self.assertIsNone(control["release_error_state"])
        self.assertIsNone(control["release_error_ts"])
        self.assertIsNone(control["release_error_since_ts"])

    def assert_new_failure_since(self, start):
        again = self.fail_busy()
        self.assertIsNotNone(again["release_error_since_ts"])
        self.assertGreater(again["release_error_since_ts"], start)

    def test_undrain_starts_a_new_failure_episode(self):
        start = self.fail_busy()["release_error_since_ts"]
        self.assertIsNotNone(start)
        cleared = self.api.undrain("vm", actor="human:op")
        self.assertEqual(cleared["mode"], "returning")
        self.assert_cleared(cleared)
        self.assert_new_failure_since(start)

    def test_expire_returns_starts_a_new_failure_episode(self):
        self.db.execute("UPDATE host_lifecycle SET return_at="
                        "clock_timestamp()-interval '1 second' WHERE host='vm'")
        start = self.fail_busy()["release_error_since_ts"]
        self.assertIsNotNone(start)
        cleared, = self.api.expire_returns(open_claims=True)
        self.assertEqual(cleared["mode"], "returning")
        self.assert_cleared(cleared)
        self.assert_new_failure_since(start)

    def test_reopen_return_starts_a_new_failure_episode(self):
        self.db.execute("UPDATE host_lifecycle SET hook_state='busy' "
                        "WHERE host='vm'")
        start = self.fail_busy()["release_error_since_ts"]
        self.assertIsNotNone(start)
        control = self.api.get("vm")
        cleared = self.api.reopen_return(
            "vm", generation=control["generation"],
            release_epoch=control["release_epoch"], actor="human:op")
        self.assertIsNotNone(cleared)
        self.assertEqual(cleared["mode"], "returning")
        self.assertTrue(cleared["claims_open"])
        self.assert_cleared(cleared)
        self.assert_new_failure_since(start)


if __name__ == "__main__":
    unittest.main()

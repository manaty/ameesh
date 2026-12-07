# SPDX-License-Identifier: AGPL-3.0-only
"""#9937 : le verrou de worker de l'adaptateur VM, cloisonné par schéma au banc.

Paquet h-20261207-02 : les séries parallèles du composeur partagent la base
(un schéma par série) ; la clé consultative `vm-adapter:burst` d'une série
refusait le verrou à l'autre (« worker busy »). `support.patch_adapter_lock`
préfixe la clé par le schéma de la classe. Témoins : le verrou reste exclusif
entre deux connexions du même test, et libre quand une autre série (ou un
processus non patché) tient la clé de la même base.
"""
from __future__ import annotations

from tests.support import PgTestCase
from ameesh.storage.postgres.vm_adapter import Queue


class AdapterLockTest(PgTestCase):
    def hold(self, key):
        """Une autre connexion tient `key` jusqu'à la fin du test."""
        other = self.connect()
        self.addCleanup(other.close)
        tx = other.transaction()
        held = tx.__enter__()
        self.addCleanup(tx.__exit__, None, None, None)
        held.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))

    def test_the_lock_stays_exclusive_within_the_same_test(self):
        other = self.connect()
        self.addCleanup(other.close)
        with self.db.transaction() as tx, other.transaction() as rival:
            self.assertTrue(Queue(tx).worker_lock("burst"))
            self.assertFalse(Queue(rival).worker_lock("burst"))

    def test_another_series_holding_the_production_key_does_not_block(self):
        self.hold("vm-adapter:burst")
        with self.db.transaction() as tx:
            self.assertTrue(Queue(tx).worker_lock("burst"))

    def test_another_schema_holding_its_key_does_not_block(self):
        self.hold("vm-adapter:t_autre_serie:burst")
        with self.db.transaction() as tx:
            self.assertTrue(Queue(tx).worker_lock("burst"))

# SPDX-License-Identifier: AGPL-3.0-only
"""#9566 : le banc ne TRUNCATE que dans son schéma, et refuse un DSN du mesh.

Cause racine de l'incident #9565 : le `TRUNCATE` de `PgTestCase.setUp` n'était
pas qualifié par le schéma du test, et un `AMEESH_TEST_DSN` hérité a fait
tourner le banc contre la base centrale (10.78.0.10/ameesh), vidant 41 tables
de public le 29/11 à 17:26Z.

Trois gardes : noms qualifiés, `current_schema()` vérifié avant tout
`TRUNCATE`, DSN du mesh refusé avant la première connexion. Un schéma `t_*`
nommé par le DSN n'est pas une exception : le banc crée ses propres schémas et
rôles et applique ses migrations à l'échelle de la base.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import unittest
from unittest import mock

from tests import support
from tests.support import PgTestCase


class DsnDeBancTest(unittest.TestCase):
    """La garde de DSN, sans serveur : elle refuse sur le DSN seul."""

    def assert_refuse(self, dsn: str) -> str:
        raison = support.refus_dsn_de_banc(dsn)
        self.assertIsNotNone(raison, dsn)
        self.assertIn("DSN de banc refusé", raison)
        self.assertIn("Aucune requête n'a été envoyée", raison)
        return raison

    def test_la_base_centrale_le_pgbouncer_et_les_hotes_du_mesh_sont_refuses(self):
        for dsn in (
            "postgresql://ameesh@10.78.0.10:5432/ameesh",
            "postgresql://ameesh@10.78.0.10:6432/ameesh",
            "postgresql://ameesh@ameesh-agents-1:5432/ameesh",
            "postgresql://ameesh@78.232.60.1:5432/ameesh",
            "host=/home/ameesh/.local/state/pgbouncer/socket port=6432 dbname=ameesh",
            "host=10.78.0.10 port=5432 dbname=ameesh",
            "dbname=ameesh",
        ):
            with self.subTest(dsn=dsn):
                self.assert_refuse(dsn)

    def test_hostaddr_prime_sur_host_et_ne_contourne_pas_la_garde(self):
        """B/P1 #9566 : libpq joint hostaddr, pas le host qui l'accompagne."""
        for dsn in (
            "host=localhost hostaddr=10.78.0.10 port=55432 dbname=ameesh",
            "host=127.0.0.1 hostaddr=10.78.0.10 port=55432 dbname=ameesh",
            "postgresql://localhost:55432/ameesh?hostaddr=10.78.0.10",
            "postgresql://127.0.0.1:55432/ameesh?hostaddr=10.78.0.10",
        ):
            with self.subTest(dsn=dsn):
                self.assertIn("10.78.0.10", self.assert_refuse(dsn))

    def test_un_service_est_refuse_meme_avec_un_hote_local(self):
        """service= (ou PGSERVICE) peut fournir hostaddr hors du DSN."""
        for dsn in (
            "postgresql://127.0.0.1:55432/ameesh?service=central",
            "service=central dbname=ameesh",
            "host=127.0.0.1 port=55432 dbname=ameesh service=central",
        ):
            with self.subTest(dsn=dsn):
                self.assertIn("service=", self.assert_refuse(dsn))

    def test_les_parametres_repetes_sont_tous_controles(self):
        """Une occurrence locale ne masque pas une occurrence du mesh."""
        for dsn in (
            "host=10.78.0.10 host=localhost port=55432 dbname=ameesh",
            "host=localhost host=10.78.0.10 port=55432 dbname=ameesh",
            "postgresql://localhost:55432/ameesh?host=10.78.0.10&host=localhost",
            "port=55432,6432 host=127.0.0.1 dbname=ameesh",
        ):
            with self.subTest(dsn=dsn):
                self.assert_refuse(dsn)

    def test_les_variables_pg_heritees_sont_controlees(self):
        with mock.patch.dict(os.environ, {"PGHOSTADDR": "10.78.0.10"}, clear=False):
            self.assertIn("10.78.0.10", self.assert_refuse(
                "host=127.0.0.1 port=55432 dbname=ameesh"))
        with mock.patch.dict(os.environ, {"PGPORT": "6432"}, clear=False):
            self.assertIn("6432", self.assert_refuse(
                "host=127.0.0.1 dbname=ameesh"))
        with mock.patch.dict(os.environ, {"PGPORT": "06432"}, clear=False):
            self.assertIn("6432", self.assert_refuse(
                "host=127.0.0.1 dbname=ameesh"))
        with mock.patch.dict(os.environ, {"PGSERVICE": "central"}, clear=False):
            self.assertIn("service=", self.assert_refuse(
                "host=127.0.0.1 port=55432 dbname=ameesh"))

    def test_une_base_qui_est_une_chaine_de_connexion_est_refusee(self):
        """libpq étend dbname= : la cible ne doit pas échapper au contrôle."""
        for dsn in (
            "dbname='host=10.78.0.10 dbname=ameesh' host=127.0.0.1",
            "postgresql://127.0.0.1:55432/host%3D10.78.0.10",
        ):
            with self.subTest(dsn=dsn):
                self.assertIn("chaîne de connexion", self.assert_refuse(dsn))

    def test_un_schema_t_dedie_ne_suffit_pas(self):
        """Le banc crée ses schémas et rôles : un t_* ne l'isole pas."""
        base = "postgresql://ameesh@10.78.0.10:6432/ameesh"
        for dsn in (
            base + "?options=-csearch_path%3Dt_banc_9566",
            "host=10.78.0.10 port=6432 dbname=ameesh "
            "options='-c search_path=t_banc_9566'",
        ):
            with self.subTest(dsn=dsn):
                self.assertIn("même avec un schéma t_*", self.assert_refuse(dsn))

    def test_le_mot_de_passe_ne_fuit_jamais_dans_le_refus(self):
        raison = self.assert_refuse(
            "postgresql://ameesh:secret-9566@10.78.0.10:5432/ameesh")
        self.assertNotIn("secret-9566", raison)
        self.assertIn("10.78.0.10", raison)

    def test_le_banc_local_reste_admis(self):
        for dsn in (
            "postgresql://agent_mesh@127.0.0.1:55432/agent_mesh",
            "host=127.0.0.1 port=55432 dbname=agent_mesh",
            "host=localhost hostaddr=127.0.0.1 port=55432 dbname=agent_mesh",
            "postgresql://agent_mesh@127.0.0.1:55432/agent_mesh"
            "?options=-csearch_path%3Dt_banc_9566",
        ):
            with self.subTest(dsn=dsn):
                self.assertIsNone(support.refus_dsn_de_banc(dsn))

    def test_le_postgres_local_d_un_hote_du_mesh_est_refuse(self):
        dsn = "postgresql://ameesh@127.0.0.1:5432/ameesh"
        with mock.patch.object(support, "_hote_local_du_mesh", return_value=True):
            self.assertIsNotNone(support.refus_dsn_de_banc(dsn))
        with mock.patch.object(support, "_hote_local_du_mesh", return_value=False):
            self.assertIsNone(support.refus_dsn_de_banc(dsn))

    def test_un_dsn_herite_arrete_le_banc_avant_toute_connexion(self):
        """Le refus précède la connexion : le faux serveur ne voit rien.

        Le port 6432 est refusé sur le DSN seul ; un socket en écoute sur ce
        port prouve qu'aucune connexion n'est tentée, donc aucune requête
        (l'incident avait écrit 41 tables).
        """
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(("127.0.0.1", 6432))
            except OSError:
                self.skipTest("port 6432 occupé : témoin de non-connexion sauté")
            listener.listen(1)
            listener.settimeout(0.5)
            env = support.child_env(
                AMEESH_TEST_DSN="postgresql://ameesh@127.0.0.1:6432/ameesh",
                PGCONNECT_TIMEOUT="2")
            proc = subprocess.run(
                [sys.executable, "-c", "import tests.support"],
                cwd=support.REPO, env=env, capture_output=True, text=True,
                timeout=20)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("DSN de banc refusé", proc.stderr)
            with self.assertRaises(socket.timeout):
                listener.accept()


class TroncatureTest(PgTestCase):
    """Le setUp ne vide que le schéma de la classe, et vérifie qu'il le vise."""

    def test_chaque_table_est_qualifiee_par_le_schema_du_test(self):
        prefix = "TRUNCATE "
        suffix = " RESTART IDENTITY CASCADE"
        sql = support._troncature_sql(self.schema)
        self.assertTrue(sql.startswith(prefix), sql)
        self.assertTrue(sql.endswith(suffix), sql)
        self.assertEqual(
            sql[len(prefix):-len(suffix)].split(", "),
            ['"%s"."%s"' % (self.schema, table)
             for table in support.TRUNCATE_TABLES])
        self.assertNotIn("TRUNCATE agent_registry", sql)

    def test_une_troncature_hors_du_schema_du_test_est_refusee_avant_ecriture(self):
        self.db.execute(
            "INSERT INTO notify_liveness (host, human) VALUES ('h', 'human:9566')")
        with self.assertRaisesRegex(AssertionError, "TRUNCATE refusé"):
            support._tronquer_tables(self.db, "public")
        row = self.db.query("SELECT count(*) AS n FROM notify_liveness")[0]
        self.assertEqual(row["n"], 1)

    def test_la_troncature_dans_le_schema_du_test_vide_les_tables(self):
        self.db.execute(
            "INSERT INTO notify_liveness (host, human) VALUES ('h', 'human:9566')")
        support._tronquer_tables(self.db, self.schema)
        row = self.db.query("SELECT count(*) AS n FROM notify_liveness")[0]
        self.assertEqual(row["n"], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

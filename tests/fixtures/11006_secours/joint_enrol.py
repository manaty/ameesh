import unittest
import psycopg
from psycopg.conninfo import make_conninfo
from tests import test_5162_controller_identities as t
class Joint(t.RealIdentityTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.dsns[0] = make_conninfo(host='127.0.0.1', port=5432, dbname='postgres', user='postgres', password='fixture-only-password')
        with psycopg.connect(cls.dsns[0]) as conn:
            print('enroller_source_cluster=' + str(conn.execute('SELECT system_identifier FROM pg_control_system()').fetchone()[0]), flush=True)
if __name__ == '__main__':
    unittest.main(defaultTest='Joint.test_real_identity_contract_idempotency_and_no_output_credentials', verbosity=2)

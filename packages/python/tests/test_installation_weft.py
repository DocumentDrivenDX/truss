# SPDX-License-Identifier: MIT OR Apache-2.0
"""Python host over Weft: CONTRACT-015 installation.inspect.

Needs a Weft binding with the truss-host operation pair, psycopg 3 and
TRUSS_TEST_DATABASE_URL (scripts/with-host-test-cluster.py). Skipped otherwise.
"""
import os
import unittest
import uuid
from urllib.parse import urlsplit, urlunsplit

from truss import host_operations

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

ADMIN = os.environ.get('TRUSS_TEST_DATABASE_URL')
WEFT = host_operations._weft_pair('installation.inspect') is not None


@unittest.skipUnless(psycopg and ADMIN and WEFT, 'needs psycopg, Weft truss_host and TRUSS_TEST_DATABASE_URL')
class InstallationOverWeftTests(unittest.TestCase):
    def setUp(self):
        self.database = 'truss_py_' + uuid.uuid4().hex[:12]
        with psycopg.connect(ADMIN, autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE {self.database}')
        parts = urlsplit(ADMIN)
        self.connection = psycopg.connect(
            urlunsplit(parts._replace(path='/' + self.database)), autocommit=False)

    def tearDown(self):
        self.connection.close()
        with psycopg.connect(ADMIN, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS {self.database}')

    def inspect(self):
        return host_operations.run_operation(self.connection, 'installation.inspect', {})

    def kinds(self, outcome):
        return {r['name']: r['kind'] for r in outcome['value']['relations']}

    # @covers CONTRACT-015-AC1
    def test_inspect_empty_database(self):
        outcome = self.inspect()
        self.assertEqual(outcome['outcome'], 'ok')
        self.assertFalse(outcome['value']['namespace_present'])
        self.assertEqual(set(self.kinds(outcome).values()), {None})
        self.assertEqual(len(outcome['value']['relations']), 6)

    # @covers CONTRACT-015-AC1
    def test_decoy_schema_is_not_reported(self):
        self.connection.execute('CREATE SCHEMA other')
        self.connection.execute('CREATE TABLE other.schema_head(rev text)')
        outcome = self.inspect()
        self.assertFalse(outcome['value']['namespace_present'])

    # @covers CONTRACT-015-AC2
    def test_inspect_partial_installation(self):
        self.connection.execute('CREATE SCHEMA truss')
        self.connection.execute('CREATE TABLE truss.schema_head(rev text)')
        self.connection.execute('CREATE VIEW truss.object AS SELECT 1 AS id')
        outcome = self.inspect()
        self.assertTrue(outcome['value']['namespace_present'])
        kinds = self.kinds(outcome)
        self.assertEqual((kinds['schema_head'], kinds['object']), ('r', 'v'))
        self.assertIsNone(kinds['schema_rev'])

    # @covers CONTRACT-015-AC5
    def test_inspect_preserves_caller_transaction(self):
        self.connection.execute('CREATE TEMP TABLE host_work(value text)')
        self.connection.execute("INSERT INTO host_work VALUES ('preserve')")
        self.assertEqual(self.inspect()['outcome'], 'ok')
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        self.assertEqual(self.connection.execute('SELECT value FROM host_work').fetchall(), [('preserve',)])
        self.connection.rollback()
        with self.assertRaises(psycopg.errors.UndefinedTable):
            self.connection.execute('SELECT value FROM host_work')

    def test_native_error_is_contained_in_the_operation_savepoint(self):
        self.connection.execute('CREATE TEMP TABLE host_work(value text)')
        self.connection.execute("INSERT INTO host_work VALUES ('preserve')")
        self.connection.execute('CREATE ROLE truss_py_denied_' + self.database[-12:])
        self.connection.execute('REVOKE SELECT ON pg_catalog.pg_class FROM PUBLIC')
        self.connection.execute('GRANT SELECT ON host_work TO truss_py_denied_' + self.database[-12:])
        self.connection.execute('SET LOCAL ROLE truss_py_denied_' + self.database[-12:])
        outcome = self.inspect()
        self.assertEqual((outcome['outcome'], outcome['class'], outcome.get('sqlstate')),
                         ('error', 'native', '42501'))
        self.assertEqual(self.connection.execute('SELECT value FROM host_work').fetchall(), [('preserve',)])
        self.connection.rollback()

    def test_refused_input_executes_nothing(self):
        outcome = host_operations.run_operation(self.connection, 'installation.inspect', {'unexpected': 1})
        self.assertEqual(outcome['outcome'], 'refused')
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.IDLE)


if __name__ == '__main__':
    unittest.main()
